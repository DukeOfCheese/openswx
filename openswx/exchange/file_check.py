"""Writing STEP and 3MF files that are checked before they are handed over.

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

import os
import shutil
import tempfile
from copy import deepcopy
from pathlib import Path

from openswx.core.document import DocumentError

__all__ = ["readable", "write_step", "write_3mf"]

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
    want, got = sum(s.volume for s in solids), sum(s.volume for s in back.solids())
    if abs(got - want) > VOLUME_TOLERANCE * abs(want):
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


def write_step(shape, path) -> str | None:
    """Write `shape` to the STEP file `path` and check it. Returns a warning, or None. DocumentError, with `path` left
    as it was, when the file would not hold the shape."""
    from openswx.system import safefile
    target = Path(os.path.realpath(path))  # (through a link: the file it points to is written)
    try:
        folder = tempfile.TemporaryDirectory(prefix=".openswx-step-", dir=target.parent)
    except PermissionError:  # (a folder that takes no new files, though this one may be changed)
        if not target.exists():
            raise
        folder = tempfile.TemporaryDirectory(prefix="openswx-step-")
    with folder as scratch:
        new = Path(scratch) / target.name
        problem, warning = _written(shape, shape, new)
        if problem and (other := readable(shape)) is not shape:  # (the geometry is only changed for a file that needs it)
            problem, warning = _written(shape, other, new)
        if problem:
            raise DocumentError(f"the STEP file was not written: {problem}")
        if new.parent.parent == target.parent:
            if target.exists():
                shutil.copymode(target, new)
            safefile._replace(new, target)  # (waits for a program that holds the file for a moment)
        else:
            shutil.copyfile(new, target)
    return warning


def write_3mf(shape, path) -> None:
    """Write the solids of `shape` to the 3MF file `path`. DocumentError when the mesh of one of them is broken: open
    (a face that got no triangles) or wrongly turned."""
    from build123d import Mesher
    mesher = Mesher()
    try:
        mesher.add_shape(shape, linear_deflection=0.01, angular_deflection=0.1)
    except RuntimeError as exc:  # (lib3mf refuses the mesh)
        raise DocumentError(f"the 3MF file was not written: the mesh of this solid is not closed ({exc})") from exc
    if not mesher.meshes:
        raise DocumentError("the 3MF file was not written: there is nothing solid to mesh")
    mesher.write(str(path))
