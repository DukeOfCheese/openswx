"""Writing STEP and 3MF files that are checked before they are handed over, and STL meshes.

A STEP reader in this kernel (and in others built on it) does not make an offset surface whose basis has a knot
repeated as often as its degree: the face is left out without a message and the solid opens as loose surfaces, with no
volume. A circle or a cone made as a B-spline has such knots, as the reducer of a SOLIDWORKS piping sample has.
`write_step` reads the file back before it replaces anything. When something is missing it writes once more, with
`readable`: such faces get a B-spline surface of their own, with the same parameters. A face can also be lost for a
reason nobody knows yet: then nothing is replaced.
Reading takes two to eight times as long as writing, so of a file over READ_BACK_LIMIT only the faces on offset surfaces
are read, from a file of their own: of the large file nothing else is checked.
"""

from __future__ import annotations

import contextlib
import errno
import os
import re
import shutil
import stat
import tempfile
import time
from copy import deepcopy
from pathlib import Path
from uuid import uuid4

from openswx.core.document import DocumentError

__all__ = ["readable", "write_step", "write_3mf", "write_stl", "remove_left_overs"]

READ_BACK_LIMIT = 10_000_000  # bytes of a STEP file (about two seconds to read)
FIT = 1e-4  # mm: how close a surface made for the file stays to the one it stands for
# The kernel's volume of a body with free-form faces is itself only good to about half a percent: a smaller difference
# between the body and the file says nothing.
VOLUME_TOLERANCE = 0.01


def _surface(face):
    """The surface that `face` holds (not a moved copy of it)."""
    from nanocct.BRep import BRep_Tool
    from nanocct.TopLoc import TopLoc_Location
    return BRep_Tool.Surface_s(face.wrapped, TopLoc_Location())


def _refused(surface) -> bool:
    """Whether a STEP reader does not make `surface`: an offset of a surface that has a knot as often as its degree
    (only C0 by its knots; on a periodic one the knot at the seam counts too)."""
    from nanocct.Geom import Geom_BSplineSurface, Geom_OffsetSurface, Geom_RectangularTrimmedSurface
    from nanocct.GeomAbs import GeomAbs_Shape
    offset = False
    while isinstance(surface, (Geom_OffsetSurface, Geom_RectangularTrimmedSurface)):
        offset = offset or isinstance(surface, Geom_OffsetSurface)
        surface = surface.BasisSurface()
    if not offset:
        return False
    if isinstance(surface, Geom_BSplineSurface):
        for axis, periodic in (("U", surface.IsUPeriodic()), ("V", surface.IsVPeriodic())):
            degree, times = getattr(surface, f"{axis}Degree")(), getattr(surface, f"{axis}Multiplicity")
            if periodic and any(times(i) >= degree for i in range(1, getattr(surface, f"Nb{axis}Knots")() + 1)):
                return True
    return surface.Continuity() == GeomAbs_Shape.GeomAbs_C0


def _as_bspline(surface):
    """A B-spline that stays within FIT mm of `surface`, with the same parameters, or None when none is found."""
    from nanocct.GeomAbs import GeomAbs_Shape
    from nanocct.GeomConvert import GeomConvert_ApproxSurface
    c1 = GeomAbs_Shape.GeomAbs_C1
    try:
        made = GeomConvert_ApproxSurface(surface, FIT, c1, c1, 14, 14, 1000, 1)
    except Exception:  # noqa: BLE001 - whatever the fitter raises: the face stays as it is, and the file is checked
        return None
    if not (made.IsDone() and made.HasResult()):
        return None
    new = made.Surface()
    u0, u1, v0, v1 = surface.Bounds()
    for i in range(21):  # (the fitter's own word is not taken for it)
        for j in range(21):
            u, v = u0 + (u1 - u0) * i / 20, v0 + (v1 - v0) * j / 20
            if surface.Value(u, v).Distance(new.Value(u, v)) > FIT:
                return None
    return new


def _give_surface(face, new) -> None:
    """Put `new`, a surface with the same parameters, under `face`, its edges keeping their curves in them."""
    from build123d import Shape
    from nanocct.BRep import BRep_Builder, BRep_Tool
    from nanocct.TopAbs import TopAbs_Orientation
    from nanocct.TopLoc import TopLoc_Location
    place = TopLoc_Location()
    BRep_Tool.Surface_s(face.wrapped, place)

    def forward(shape):  # (turned, and still of its own type)
        return Shape.cast(shape.Oriented(TopAbs_Orientation.TopAbs_FORWARD)).wrapped
    on = forward(face.wrapped)
    curves = {}
    for edge in Shape.cast(on).edges():
        e = forward(edge.wrapped)
        sides = [e, Shape.cast(e.Reversed()).wrapped] if BRep_Tool.IsClosed_s(e, on) else [e]  # (a seam has two curves)
        curves[edge] = (e, [BRep_Tool.CurveOnSurface_s(x, on)[0] for x in sides], BRep_Tool.Tolerance_s(e))
    builder = BRep_Builder()
    builder.UpdateFace(face.wrapped, new, place, BRep_Tool.Tolerance_s(face.wrapped))
    for e, pcurves, tolerance in curves.values():
        builder.UpdateEdge(e, *pcurves, face.wrapped, max(tolerance, FIT))


def readable(shape):
    """`shape`, or a copy of it, face for face, whose surfaces a STEP reader can make. The shape given is not changed."""
    if not any(_refused(_surface(f)) for f in shape.faces()):
        return shape
    out = deepcopy(shape)
    for face in out.faces():  # (a face used twice is changed once: then it has nothing to refuse)
        if _refused(_surface(face)) and (new := _as_bspline(_surface(face))) is not None:
            _give_surface(face, new)
    return out


def _offset(face) -> bool:
    """Whether the surface of `face` is an offset, trimmed or not: the kind a reader is known to leave out."""
    from nanocct.Geom import Geom_OffsetSurface, Geom_RectangularTrimmedSurface
    s = _surface(face)
    while isinstance(s, Geom_RectangularTrimmedSurface):
        s = s.BasisSurface()
    return isinstance(s, Geom_OffsetSurface)


def _read(path: Path):
    """The shape in the STEP file just written, or None when nothing can be read from it."""
    from build123d import Shape
    from nanocct.IFSelect import IFSelect_RetDone
    from nanocct.STEPControl import STEPControl_Reader
    try:
        reader = STEPControl_Reader()
        if reader.ReadFile(str(path)) != IFSelect_RetDone:
            return None
        reader.TransferRoots()
        shape = reader.OneShape()
        return None if shape.IsNull() else Shape.cast(shape)
    except Exception:  # noqa: BLE001 - whatever the kernel raises, the file cannot be read
        return None


def _compare(shape, back) -> tuple[str | None, str | None]:
    """(why the file must not be handed over, what to warn of) for `shape` and what was read back of it."""
    if back is None:
        return "it cannot be read back", None
    solids, faces = shape.solids(), len(shape.faces())
    lost = faces - len(back.faces())
    if len(back.solids()) < len(solids):
        return f"it reads back without its solid ({lost} of {faces} faces are lost)", None
    if lost > 0:
        return f"{lost} of its {faces} faces are lost when it is read back", None
    # (without the signs: a solid can be inside out in the model, and the reader turns it)
    want, got = sum(abs(s.volume) for s in solids), sum(abs(s.volume) for s in back.solids())
    if abs(got - want) > VOLUME_TOLERANCE * want:
        return None, (f"its volume reads back as {got:.6g} mm3 where the model has {want:.6g} mm3: check it in the "
                      "program that will use it before you send it")
    return None, None


def _written(given, shape, new: Path) -> tuple[str | None, str | None]:
    """Write `shape`, which stands for `given` (the same faces in the same order), to `new` and read it back: see
    `_compare`."""
    from build123d import Compound, export_step
    export_step(shape, str(new))
    if new.stat().st_size <= READ_BACK_LIMIT:
        return _compare(given, _read(new))
    faces = [s for g, s in zip(given.faces(), shape.faces()) if _offset(g)]
    if not faces:
        return None, None
    alone = new.with_name("check.step")
    export_step(Compound(faces), str(alone))
    return _compare(Compound(faces), _read(alone))


def write_stl(shape, path) -> None:
    """Write the mesh of `shape` to the binary STL file `path`. Not OpenCASCADE's writer: on Windows it cannot open
    a path with characters outside the ANSI code page, which a part's or a folder's name may well have."""
    import numpy as np
    from nanocct.BRep import BRep_Tool
    from nanocct.BRepMesh import BRepMesh_IncrementalMesh
    from nanocct.TopAbs import TopAbs_REVERSED
    from nanocct.TopLoc import TopLoc_Location
    from openswx.system import safefile
    BRepMesh_IncrementalMesh(shape.wrapped, 0.01, True, 0.1, True)
    triangles = []
    for face in shape.faces():
        loc = TopLoc_Location()
        mesh = BRep_Tool.Triangulation_s(face.wrapped, loc)
        if mesh is None:
            continue
        trsf = loc.Transformation()
        nodes = [mesh.Node(i).Transformed(trsf) for i in range(1, mesh.NbNodes() + 1)]
        nodes = np.array([(p.X(), p.Y(), p.Z()) for p in nodes])
        corners = np.array([(t.Value(1), t.Value(2), t.Value(3)) for t in mesh.Triangles()], int).reshape(-1, 3) - 1
        if face.wrapped.Orientation() == TopAbs_REVERSED:
            corners = corners[:, [0, 2, 1]]
        triangles.append(nodes[corners])
    v = np.concatenate(triangles) if triangles else np.zeros((0, 3, 3))
    if not len(v):
        raise DocumentError(f"the STL mesh file could not be written: the model gave no triangles ('{Path(path)}')")
    records = np.zeros(len(v), dtype=[("normal", "<f4", 3), ("corners", "<f4", (3, 3)), ("attribute", "<u2")])
    normal = np.cross(v[:, 1] - v[:, 0], v[:, 2] - v[:, 0])
    records["normal"] = normal / np.maximum(np.linalg.norm(normal, axis=1), 1e-300)[:, None]
    records["corners"] = v
    safefile.write_bytes(path, b"STL exported by openswx".ljust(80, b" ") + len(v).to_bytes(4, "little")
                         + records.tobytes())


def remove_left_overs(folder) -> None:
    """Remove the side folders (see _beside) a killed program left in `folder` more than a day ago. Only a folder
    with our exact name holding nothing but files of the kinds written through one; links are not followed, and only
    those files and the then empty folder are removed."""
    def plain(st) -> bool:  # (not a link, nor a junction or other Windows reparse point)
        return not (stat.S_ISLNK(st.st_mode) or getattr(st, "st_file_attributes", 0) & 0x400)

    with contextlib.suppress(OSError):
        for side in Path(folder).iterdir():
            if not re.fullmatch(r"\.openswx-[0-9a-f]{12}", side.name):
                continue
            with contextlib.suppress(OSError):
                st = os.lstat(side)
                if not (stat.S_ISDIR(st.st_mode) and plain(st)) or time.time() - st.st_mtime < 86400:
                    continue
                files = list(side.iterdir())
                if all(f.suffix.lower() in (".step", ".stp", ".3mf") and stat.S_ISREG((s := os.lstat(f)).st_mode)
                       and plain(s) for f in files):
                    for f in files:
                        f.unlink()
                    side.rmdir()


@contextlib.contextmanager
def _beside(path):
    """A file to write in place of `path`: it takes `path`'s place when the block ends without an error, else `path`
    stays as it was. It has the same name, in a folder of its own next to it, which is gone afterwards."""
    from openswx.system import safefile
    safefile.check_writable(path)
    target = Path(os.path.realpath(path))  # (through a link: the file it points to is written)
    remove_left_overs(target.parent)
    folder = target.parent / f".openswx-{uuid4().hex[:12]}"
    try:
        os.mkdir(folder)  # (not tempfile: on Windows it takes a refusal for a name in use, and tries for ever)
        own = True
    except PermissionError:
        if not target.exists():
            raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), str(target)) from None
        folder, own = Path(tempfile.mkdtemp(prefix="openswx-")), False  # (the file there may still be changed)
    try:
        new = folder / target.name
        yield new
        try:
            if own:
                if target.exists():
                    shutil.copymode(target, new)
                safefile._replace(new, target)  # (waits for a program that holds the file for a moment)
            else:
                shutil.copyfile(new, target)
        except PermissionError as exc:  # (said of the user's file, not of the one beside it)
            raise PermissionError(errno.EACCES, "it is read-only, or open in another program", str(target)) from exc
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def write_step(shape, path) -> str | None:
    """Write `shape` to the STEP file `path` and check it. Returns a warning, or None. DocumentError, with `path` left
    as it was, when the file would not hold the shape."""
    with _beside(path) as new:
        problem, warning = _written(shape, shape, new)
        if problem and (other := readable(shape)) is not shape:  # (the geometry is only changed for a file that needs it)
            problem, warning = _written(shape, other, new)
        if problem:
            raise DocumentError(f"the STEP file was not written: {problem}")
    return warning


def write_3mf(shape, path) -> None:
    """Write the solids of `shape` to the 3MF file `path`. DocumentError, with `path` left as it was, when the mesh of
    one of them is broken: open (a face that got no triangles), wrongly turned or empty."""
    from build123d import Mesher
    mesher = Mesher()
    solids = shape.solids()
    try:
        mesher.add_shape(solids or shape, linear_deflection=0.01, angular_deflection=0.1)  # (a mesh for each solid)
    except RuntimeError as exc:  # (lib3mf refuses the mesh)
        raise DocumentError(f"the 3MF file was not written: the mesh of this solid is not closed ({exc})") from exc
    if len(mesher.meshes) < max(1, len(solids)):
        raise DocumentError(f"the 3MF file was not written: {max(1, len(solids)) - len(mesher.meshes)} of its "
                            f"{max(1, len(solids))} solids could not be meshed")
    with _beside(path) as new:
        mesher.write(str(new))
