"""Assembly commands (same registry as session.py, which re-exports them).

Moved out of session.py; helpers come from it by name, and other commands through `_S` at call time."""

from __future__ import annotations

import contextlib
import weakref
from typing import Literal

from openswx import session as _S
from openswx.commands.support import _BOLT_LENGTHS, _asm_ref, _context_now, _import_file, _warned
from openswx.session import APP, DocumentError, PartDocument, Path, Vec3, command, json  # noqa: F401
from openswx.system import safefile, shareask, shares

__all__ = ["new_assembly", "insert_component", "add_mate", "redefine_mate", "edit_mate", "delete_mate",
           "move_component", "rotate_component", "fix_component", "delete_component", "component_pattern",
           "mirror_components", "delete_assembly_feature", "explode_step", "set_exploded", "motion_study",
           "motion_export", "open_component", "edit_in_context", "return_to_assembly", "replace_component", "assembly_hole",
           "assembly_cut_extrude", "assembly_bom", "list_fasteners", "insert_fastener", "smart_fasteners",
           "check_interference"]


@command(category="assembly")
def new_assembly(name: str | None = None) -> dict:
    """Create a new assembly document (File > New > Assembly) and make it active. When a document named `name` is
    open, the assembly gets the next free AssemN instead, as new_part does with PartN: see `name` in the result."""
    from openswx.core.assembly import AssemblyDocument
    APP.drop_throwaway()
    name = APP.new_name(name, "Assem")
    asm = AssemblyDocument(name)
    APP.documents[name] = asm
    APP.active = name
    return APP.active_doc.summary()


_LOCAL_IN_CLOUD = "a local part cannot go into a cloud assembly: move it to the Cloud first"


def _cloud_pin(asm, source: str | None, document_id: str | None, seq, version) -> str | None:
    """The cloud document an insert or replace takes (None: a local source), its pin checked before anything is
    fetched; refuses a local source in a cloud assembly and a cloud document in a local one. In a cloud assembly,
    `source` may name an open cloud document of its server (then its document id is used)."""
    if document_id is None and (seq is not None or version is not None):
        raise DocumentError("seq and version go with document_id (a cloud document)")
    if document_id is not None:
        if source is not None:
            raise DocumentError("give source (a local part) or document_id (a cloud one), not both")
        from openswx.collab.commands_collab import check_pin
        check_pin(document_id, seq, version)
        if not asm.cloud:
            raise DocumentError("cloud parts go into cloud assemblies")
        return document_id
    if not asm.cloud:
        return None
    c = getattr(APP.documents.get(source), "_collab", None) if isinstance(source, str) else None
    if c is not None and not c.closed and c.server == asm._collab.server:
        return c.doc_id
    raise DocumentError(_LOCAL_IN_CLOUD)


@command(category="assembly")
def insert_component(source: str | None = None, position: Vec3 | None = None, rotation_deg: Vec3 | None = None,
                     fixed: bool | None = None, document_id: str | None = None, seq: int | None = None,
                     version: str | None = None, network_shares: dict | None = None) -> dict:
    """Insert a part into the active assembly. `source` is an open part document name (stays linked: edits
    to the part update the assembly; an open assembly goes in as a subassembly) or a file path
    (.oswprt/.oswasm, which the assembly then refers to, or .step/.x_t/.x_b/.sldprt, which it keeps a copy of).
    For a design made of several parts, make each part its own document (new_part), then insert each by name:
    saving the assembly writes each part to its own .oswprt file beside it. The first component is fixed.
    position in mm, rotation_deg as XYZ Euler angles. In a cloud assembly (collab_open, collab_new_assembly)
    components come from the Cloud instead: document_id is a cloud part or assembly of its organisation
    (collab_insertable lists them; source may name an open cloud part instead), pinned to its latest state, or to
    `seq` (a change number) or `version` (a named version's name, e.g. 'Rev A'); a local file or part is refused
    there (move it to the Cloud first), and document_id in a local assembly. Inside a batch the state must be
    on this computer already (collab_fetch_state first). A file that uses others on a network share the user has
    not allowed is not inserted: see open_part, also for network_shares. Returns the component's name (e.g. 'Plate-1', for
    add_mate) and the assembly (and, from the Cloud, document_id, seq and version)."""
    asm = APP.asm
    cloud = _cloud_pin(asm, source, document_id, seq, version)
    if cloud is not None:
        from openswx.collab.commands_collab import insert_cloud
        return insert_cloud(asm, cloud, seq, version, position, rotation_deg, fixed)
    if source is None:
        raise DocumentError("give source: an open part's name or a file")
    with shareask.opening(network_shares) as ask:
        file = read = None
        if source in APP.documents:  # an open part, or an open assembly inserted as a subassembly
            part, link = APP.documents[source], source
        else:
            p = Path(source)
            if not p.exists():
                raise FileNotFoundError(source)
            waiting = ask.about(p)
            if waiting is not None:
                return waiting
            shares.remember(p)
            if p.suffix.lower() == ".oswasm":
                from openswx.core.assembly import AssemblyDocument, read_json
                part = AssemblyDocument(p.stem)
                part.live_docs = APP.documents
                data = read_json(p.read_text(encoding="utf-8"))
                shares.note_parts(data)
                part.load_dict(data)
                part.path = str(p.resolve())
                part.refresh_from_files(_S.agent_workspace())
                link, file = None, part.path
            elif p.suffix.lower() == ".oswprt":
                shares.note_file(p.resolve())
                part = PartDocument.open(str(p))
                link, file = None, str(p.resolve())
            else:
                part = PartDocument(p.stem)
                read = _import_file(part, str(p))
                link = None
        comp = asm.insert(part, link, position or [0, 0, 0], rotation_deg or [0, 0, 0], fixed)
        comp.file = file
        asm.shares_once |= shares.allowed_now()  # (what was allowed for the file: when it is refreshed)
        return {"component": comp.name, "assembly": asm.summary(), **_warned(read)}


@command(category="assembly")
def add_mate(type: Literal["coincident", "parallel", "perpendicular", "distance", "angle", "concentric", "tangent",
                           "lock", "width", "gear", "symmetric", "slot", "limit_distance", "limit_angle", "cam", "path",
                           "rack_pinion", "screw", "hinge", "universal_joint", "linear_coupler"],
             entity1: str | dict, entity2: str | dict, value: float | None = None, aligned: bool = False,
             entity3: str | dict | None = None, entity4: str | dict | None = None, value2: float | None = None) -> dict:
    """Add a mate between component faces given as 'Component/Face#' (from get_topology), or a component's
    own reference planes as 'Component/Front Plane' (Top Plane, Right Plane).
    coincident/distance put planar faces face-to-face (aligned=True keeps normals the same way);
    concentric takes cylindrical faces; tangent = planar face + cylindrical face; distance in mm, angle in deg.
    lock: entity1/entity2 are component names (keeps their current relative position).
    width: entity1+entity3 = the two slot faces of component A, entity2+entity4 = the tab faces of component B.
    gear: entity1/entity2 = cylindrical faces of the two gears, value = ratio (teeth B / teeth A); turning A
    by θ turns B by -θ/ratio (use rotate_component to drive it).
    symmetric: entity1/entity2 = two planar (or two cylindrical) faces, entity3 = the symmetry plane face.
    slot: entity1 + entity3 = the slot's two parallel side faces, entity2 = the pin's cylindrical face.
    limit_distance / limit_angle: planar faces kept between value (min) and value2 (max).
    cam: entity1 = cam face (any shape), entity2 = roller's cylindrical face (rolls tangent on the cam).
    path: entity1 = path edge 'Comp/EdgeN', entity2 = cylindrical face whose axis point follows the path.
    rack_pinion: entity1 = the rack's linear edge 'Comp/EdgeN' (its direction of travel), entity2 = the
    pinion's cylindrical face, value = pinion pitch diameter (travel = turn x diameter / 2).
    screw: entity1/entity2 = cylindrical faces, value = pitch (mm per turn): concentric, and B advances
    along the axis as it turns relative to A.
    hinge: entity1/entity2 = cylindrical faces (concentric), entity3/entity4 = planar faces that touch.
    universal_joint: entity1/entity2 = the two shafts' cylindrical faces; B turns with A through a
    Cardan joint (tan thB cos beta = tan thA). Turn a driving component with rotate_component.
    linear_coupler: entity1/entity2 = a planar face (its normal) or linear edge of each component giving its
    direction; B travels value (ratio, default 1; negative: opposite) times A's travel."""
    asm = APP.asm
    comp = lambda sel: sel["component"] if isinstance(sel, dict) else asm.split_id(sel)[0]  # noqa: E731
    if type == "lock":
        a, b = {"component": comp(entity1)}, {"component": comp(entity2)}
        mate = asm.add_mate(type, a, b)
    else:
        def ref(sel, edge_ok):
            return asm.edge_ref_for(sel) if edge_ok and isinstance(sel, str) and "/Edge" in sel else _asm_ref(sel)
        e1 = (entity1 if isinstance(entity1, dict) else asm.edge_ref_for(entity1)) if type in ("path", "rack_pinion")             else ref(entity1, type == "linear_coupler")
        if type == "cam":
            e1 = {**e1, "as_shape": True}
        mate = asm.add_mate(type, e1, ref(entity2, type == "linear_coupler"), value, aligned,
                            _asm_ref(entity3) if entity3 else None, _asm_ref(entity4) if entity4 else None, value2)
    return {"mate": mate["name"], "assembly": asm.summary()}


@command(category="assembly")
def redefine_mate(name: str, type: str, entity1: str | dict, entity2: str | dict, value: float | None = None,
                  aligned: bool = False, entity3: str | dict | None = None, entity4: str | dict | None = None,
                  value2: float | None = None) -> dict:
    """Edit a mate in full (Edit Feature on a mate): new type, selections (as for add_mate; a mate's stored
    references are accepted as they are) and values. It keeps its name and place among the mates."""
    asm = APP.asm
    old = next((m for m in asm.mates if m["name"] == name), None)
    if old is None:
        raise DocumentError(f"no mate {name!r}")
    at, counter = asm.mates.index(old), asm.mate_counter
    with asm.all_or_nothing():
        asm._checkpoint()
        asm.mates.remove(old)
        _S.add_mate(type, entity1, entity2, value, aligned, entity3, entity4, value2)
        asm._undo.pop()  # (one undo step: the checkpoint before the old mate came out)
        new = asm.mates.pop()
        new["name"], asm.mate_counter = name, counter
        if isinstance(old.get("id"), str):  # (the same mate, edited: it keeps its id)
            new["id"] = old["id"]
        asm.mates.insert(at, new)
        asm.solve()
    return {"mate": name, "assembly": asm.summary()}


@command(category="assembly")
def edit_mate(name: str, value: float | None = None, aligned: bool | None = None) -> dict:
    """Change a mate's value (distance in mm, angle in degrees) or alignment. A value the other mates do not allow is
    kept: the mate is then listed as failing in the result, and undo restores the old one. (add_mate and redefine_mate
    refuse such a mate instead and change nothing.)"""
    APP.asm.edit_mate(name, value, aligned)
    return APP.asm.summary()


@command(category="assembly")
def delete_mate(name: str) -> dict:
    """Delete a mate by name (e.g. 'Coincident1'); the assembly is solved again without it."""
    APP.asm.delete_mate(name)
    return APP.asm.summary()


@command(category="assembly")
def move_component(name: str, position: Vec3 | None = None, rotation_deg: Vec3 | None = None) -> dict:
    """Move/rotate a component (then mates are re-solved; fully mated components snap back)."""
    APP.asm.move(name, position, rotation_deg)
    return APP.asm.summary()


@command(category="assembly")
def rotate_component(name: str, axis: Vec3, angle_deg: float) -> dict:
    """Rotate a component about a world axis direction through its own origin (Rotate Component); mates
    such as gear mates drive the connected components."""
    from scipy.spatial.transform import Rotation as _R
    asm = APP.asm
    c = asm.component(name)
    import numpy as _np
    ax = _np.array(axis, float) / _np.linalg.norm(axis)
    steps = max(1, int(_np.ceil(abs(angle_deg) / 30.0)))  # turn in small steps so driven mates follow (stay on branch)
    with asm.all_or_nothing():
        asm._checkpoint()
        c.place()  # (its own pose from now on)
        for _ in range(steps):
            c.x[:3] = (_R.from_rotvec(ax * _np.radians(angle_deg / steps)) * _R.from_rotvec(c.x[:3])).as_rotvec()
            asm.solve(hold={name: c.x[:3].copy()})  # hold the driven angle; the part may still slide (screw, rack)
    return asm.summary()


@command(category="assembly")
def fix_component(name: str, fixed: bool = True) -> dict:
    """Fix or float a component."""
    APP.asm.set_fixed(name, fixed)
    return APP.asm.summary()


@command(category="assembly")
def delete_component(name: str) -> dict:
    """Remove a component and its mates."""
    APP.asm.delete_component(name)
    return APP.asm.summary()


@command(category="assembly")
def component_pattern(components: list[str], kind: Literal["linear", "circular"], count: int, spacing: float = 20.0,
                      direction: Vec3 | None = None, axis_origin: Vec3 | None = None, axis: Vec3 | None = None,
                      angle: float = 360.0) -> dict:
    """Component pattern: linear (`count` instances `spacing` mm along `direction`) or circular (`count` about
    the axis through `axis_origin` along `axis`, over `angle` deg). Instances follow the seed's mates."""
    asm = APP.asm
    f = asm.add_component_pattern(kind, components, count, spacing, direction or [1, 0, 0], axis_origin or [0, 0, 0],
                                  axis or [0, 0, 1], angle)
    return {"feature": f["name"], "assembly": asm.summary()}


@command(category="assembly")
def mirror_components(components: list[str], plane: Literal["Front", "Top", "Right"] | None = None,
                      plane_origin: Vec3 | None = None, plane_normal: Vec3 | None = None) -> dict:
    """Mirror Components: opposite-hand copies reflected through 'Front' (XY), 'Top' (XZ), 'Right' (YZ) or a
    plane given by origin + normal. The copies follow the seeds."""
    normal = {"Front": [0, 0, 1], "Top": [0, 1, 0], "Right": [1, 0, 0]}.get(plane or "", plane_normal)
    if normal is None:
        raise DocumentError("give a standard plane or plane_normal")
    asm = APP.asm
    f = asm.mirror_component(components, plane_origin or [0, 0, 0], normal)
    return {"feature": f["name"], "assembly": asm.summary()}


@command(category="assembly")
def delete_assembly_feature(name: str) -> dict:
    """Delete a component pattern / mirror feature and its instances."""
    APP.asm.delete_feature(name)
    return APP.asm.summary()


@command(category="assembly")
def explode_step(components: list[str], direction: Vec3, distance: float) -> dict:
    """Exploded View: add a step moving `components` `distance` mm along `direction` (display only; mates
    keep the assembled positions). The view is switched to exploded."""
    step = APP.asm.add_explode_step(components, direction, distance)
    return {"step": step, "assembly": APP.asm.summary()}


@command(category="assembly")
def set_exploded(exploded: bool, clear: bool = False) -> dict:
    """Explode / collapse the assembly view; clear=True deletes all explode steps."""
    if clear:  # (deleting the steps is an edit; exploding or collapsing changes only what this user sees)
        vo = _S.view_only(APP.asm)
        if vo is not None:
            raise DocumentError(f"{APP.asm.name} is view only: {vo['message']}")
    APP.asm.set_exploded(exploded, clear)
    return APP.asm.summary()


@command(mutates=False, category="assembly")
def motion_study(mate: str, start: float, end: float, frames: int = 24) -> dict:
    """Basic motion: drive a distance/angle mate from `start` to `end` like a motor and return every
    component's pose per frame ([rotvec rad, translation mm]); the assembly is left unchanged."""
    return {"mate": mate, "frames": APP.asm.motion(mate, start, end, frames)}


@command(mutates=False, category="assembly")
def motion_export(mate: str, start: float, end: float, path: str, frames: int = 36,
                  view: Literal["isometric", "front", "top", "right", "trimetric"] = "isometric",
                  width: int = 640, height: int = 480, fps: int = 12) -> dict:
    """Motion study > Save as animation: drive a distance/angle mate from start to end and write the frames
    as a video (.avi, MJPEG) or an animated .gif (fixed camera). The assembly is unchanged."""
    import io
    import numpy as np
    from PIL import Image
    from openswx.analysis.render import render_png
    asm = APP.asm
    fr = asm.motion(mate, start, end, frames)
    saved = [c.x.copy() for c in asm.components]
    pts = []
    try:
        for f in fr:  # camera framing: union of every frame's geometry
            for c in asm.components:
                c.x = np.array(f["poses"][c.name])
            for face in asm.mesh()["faces"]:
                pts.append(np.array(face["v"], float).reshape(-1, 3))
        fit = np.vstack(pts)
        lo, hi = fit.min(axis=0), fit.max(axis=0)
        box = np.array([[x, y, z] for x in (lo[0], hi[0]) for y in (lo[1], hi[1]) for z in (lo[2], hi[2])])
        images = []
        for f in fr:
            for c in asm.components:
                c.x = np.array(f["poses"][c.name])
            png = render_png(asm, view=view, width=width, height=height, fit_points=box)
            images.append(Image.open(io.BytesIO(png)).convert("RGB"))
    finally:
        for c, x in zip(asm.components, saved):
            c.x = x
    out = Path(path)
    if out.suffix.lower() == ".avi":
        from openswx.analysis.render import write_mjpeg_avi
        jpegs = []
        for im in images:
            buf = io.BytesIO()
            im.save(buf, "JPEG", quality=90)
            jpegs.append(buf.getvalue())
        write_mjpeg_avi(str(out), jpegs, images[0].width, images[0].height, max(int(fps), 1))
    else:
        out = safefile.with_ext(out, ".gif")
        pal = [im.convert("P", palette=Image.ADAPTIVE) for im in images]
        pal[0].save(out, save_all=True, append_images=pal[1:], duration=int(1000 / max(fps, 1)), loop=0)
    return {"path": str(out.resolve()), "frames": len(images), "bytes": out.stat().st_size}


@command(category="assembly")
def open_component(component: str, include_volume: bool = True, network_shares: dict | None = None) -> dict:
    """Open Part in its own tab from a local assembly, in the part's own coordinates. Give the full component
    name from get_model, including any subassembly path. A linked part that is open becomes the active document.
    A part with its own .oswprt file opens from that file, and the assembly follows it: edits show there. A part
    stored only in the assembly opens as an independent copy, named "<part> (copy)", whose edits do not change
    the assembly (use edit_in_context for that); so does one whose file is missing, with a "warning". Opening the
    same component again returns to its tab. Returns the active part's summary. Set include_volume to false
    to omit an uncached volume_mm3 for display. A part file on a network share the user has not allowed, or one that
    uses such files, is not opened: see open_part, also for network_shares."""
    with shareask.opening(network_shares) as ask, shares.allowing(APP.asm.shares_once):
        return _open_component(component, include_volume, ask)


def _open_component(component: str, include_volume: bool, ask) -> dict:
    import weakref
    from openswx.core.assembly import component_file
    asm = APP.asm
    c = asm.component(component)
    if asm.cloud or c.ref is not None:
        raise DocumentError("use collab_open with the component's document id")
    if c.is_subassembly or c.placeholder or not c.part or (c.derived and c.derived.get("mirror")):
        raise DocumentError("select a part component")
    source = c.doc(asm.live_docs)
    if APP.documents.get(c.link) is source:
        result = source.summary(include_volume=include_volume)
        APP.active = c.link
        return result
    folder = Path(asm.path).parent if asm.path else Path.cwd()
    file = component_file({"file": c.file}, folder)
    if file is not None and asm.path:  # (the assembly names it: the question is about the assembly)
        waiting = ask.about(asm.path, look=lambda scan: scan.met(file, folder) and scan.file(file))
        if waiting is not None:
            return waiting
        asm.shares_once |= shares.allowed_now()
    may = file is None or shares.may_read(file, folder)
    there = file is not None and may and file.is_file()
    if there and not _recovered_changes(asm, c, file):
        return _open_component_file(asm, file.resolve(), include_volume)
    missing = {"warning": f"{file.name} was not opened: {RECOVERED}. This is a copy of the part as recovered with the "
                          f"assembly"} if there else {} if file is None else {"warning": f"{file.name} was not found{'' if may else f' ({shares.why_not(file)})'}: "
                                                  f"this is a copy of the part as stored in the assembly"}
    if source.body is None:
        raise DocumentError("the component has no stored body")
    for name, doc in APP.documents.items():
        origin = getattr(doc, "_component_source", None)
        if origin and origin() is source:
            result = doc.summary(include_volume=include_volume)
            APP.active = name
            return {**result, **missing}
    # Edits in this tab must not mutate the component's cached document or
    # silently create an external link when the assembly is next saved.
    doc = PartDocument()
    doc.newer_format = getattr(source, "newer_format", None)
    if doc.newer_format:
        doc.newer_source = c.part
    # load_dict copies the editable inputs and validates the cached geometry on rebuild.
    doc._rb_cache = source._rb_cache.copy()
    doc.load_dict(source.to_dict())
    doc._component_source = weakref.ref(source)
    base = f"{source.name} (copy)"
    name = base
    suffix = 1
    # A tab matching a closed link would silently make that occurrence follow the copy.
    links = {item.link for assembly in APP.documents.values() if getattr(assembly, "kind", None) == "assembly"
             for item in assembly._all_components()}
    while name in APP.documents or name in links:
        suffix += 1
        name = f"{base} {suffix}"
    doc.name = name
    doc.dirty = False
    result = doc.summary(include_volume=include_volume)
    APP.documents[name] = doc
    APP.active = name
    return {**result, **missing}


def _open_component_file(asm, file: Path, include_volume: bool) -> dict:
    """Open Part on a component with its own file: its tab when that file is open, else the file opened as
    open_part does. The components of `asm` that refer to the file follow it from then on."""
    from openswx.commands.document import _same_file
    name = next((n for n, d in APP.documents.items() if getattr(d, "kind", "part") == "part"
                 and getattr(d, "path", None) and _same_file(file, d.path)), None)
    if name is None:
        _S.confine("open_component", file)  # (no argument names it: the assembly does)
        if file.stem in APP.documents:  # (tabs are named after their files: it would take the other one's place)
            raise DocumentError(f"another document named {file.stem!r} is open: close it, or save it under another "
                                f"name, to open {file}")
        _S.open_part(str(file), include_volume=include_volume)
        name = APP.active
    asm.follow_file(file, name)
    APP.active = name
    return APP.documents[name].summary(include_volume=include_volume)


@command(category="assembly")
def edit_in_context(component: str) -> dict:
    """Edit Part in the context of the assembly: make the component's part the active document, with the
    other components shown around it (ghosted, in the part's coordinates). Changes update the assembly.
    return_to_assembly goes back. A part with its own .oswprt file opens from that file: saving the part, or the
    assembly, writes your changes there. When that file is missing or was not loaded, a copy of the part as stored in the
    assembly is edited, and `warning` says so: left unchanged, the component keeps its file; changed, saving the assembly
    puts it in a new file beside the assembly that the component uses from then on, and never writes over the old
    one. In a cloud assembly the component's part opens as its cloud document (live, at
    its latest state; view only when you may only view it), and every component pinned to the same state shows
    the open part while you edit it; nothing is written to the assembly until return_to_assembly re-pins them.
    Returns {editing: the part's document name, component, model, warning (see above), view_only (cloud: why it is
    view only, or None), document_id (cloud)}."""
    asm = APP.asm
    c = asm.component(component)
    if c.is_subassembly:
        raise DocumentError("edit a subassembly's parts from the subassembly itself")
    if isinstance(APP.context, dict) and isinstance(APP.context.get("cloud"), dict):
        from openswx.collab.commands_collab import end_cloud_context  # (another starts: the first ends as a return)
        end_cloud_context(APP.context, "another edit in context")
    if asm.cloud:
        from openswx.collab.commands_collab import edit_cloud_in_context
        return edit_cloud_in_context(asm, c)
    here = APP.active
    name = _part_tab(asm, c)
    part = APP.documents[name]
    if not asm.dirty:
        asm._clean = None  # (what its components are linked to is no change to save)
    APP.context = {"assembly": here, "component": component, "part": name,
                   "local": {"assembly": asm, "part": part, "component": c.id}}
    APP.active = name
    why = None if part.path else (getattr(part, "stands_for", None) or {}).get("why")
    return {"editing": name, "component": component, "model": APP.active_doc.summary(), **({"warning": why} if why else {})}


def _part_tab(asm, c) -> str:
    """The tab in which the part of component `c` of a local assembly is edited, opened when it is not open: the part's
    own file, else a copy of the part as the assembly has it."""
    name = APP.name_of(c.linked(APP.documents) or c.doc(APP.documents))
    if name is not None:
        c.link = name
        return name
    file, why = _own_file(asm, c)
    if file is not None:
        try:
            with shares.allowing(asm.shares_once):
                name = _file_tab(asm, file)
        except (DocumentError, OSError, ValueError) as exc:
            why = f"it could not be read: {exc}"
        else:
            c.link = name
            return name
    return _copy_tab(asm, c, why)


def _own_file(asm, c) -> tuple[Path | None, str | None]:
    """(the file of the component's part, None) when it is there and may be read for this request, else (None, why)."""
    from openswx.core.assembly import component_file
    folder = Path(asm.path).parent if asm.path else Path.cwd()
    file = component_file({"file": c.file}, folder)
    if file is None:
        return None, None
    with shares.allowing(asm.shares_once):
        if not shares.may_read(file, folder):
            return None, shares.why_not(file)
        if not shares.inside(file, _S.agent_workspace()):
            return None, shares.OUTSIDE
        if not file.is_file():
            return None, "it was not found"
        if _recovered_changes(asm, c, file):
            return None, RECOVERED
        return file.resolve(), None


RECOVERED = "the recovered assembly has changes to the part that the file does not have"


def _recovered_changes(asm, c, file: Path) -> bool:
    """Whether component `c` of a recovered assembly shows a part that its file does not hold."""
    from openswx.core.assembly import content_of
    if not getattr(asm, "recovered", False):
        return False
    try:
        return content_of(PartDocument.open(str(file), newer_ok=True)) != content_of(c.doc(APP.documents))
    except (DocumentError, OSError, ValueError):
        return False  # (said when it is opened)


def _file_tab(asm, file: Path) -> str:
    """The tab of the part file `file`, opened when it is not open. The components of `asm` that refer to it follow it."""
    from openswx.commands.document import _open, _open_from
    open_doc = _open_from(file)
    if open_doc is None:
        _open(file, True, include_volume=False)
        open_doc = APP.active_doc
    name = APP.name_of(open_doc)
    asm.follow_file(file, name)
    return name


def _copy_tab(asm, c, why: str | None) -> str:
    """A tab with the part as the assembly has it, which the components of that part follow. `why`: why the part's own
    file is not used, when it has one."""
    from openswx.core.assembly import content_of
    source = c.doc(APP.documents)
    same = [o for o in asm._all_components() if o.ref is None and o.file == c.file and (o.part is c.part or (c.file and o.part == c.part))]
    doc = source  # (a part that only the assembly has: closing the tab leaves the changes in the assembly)
    if c.file:
        doc = PartDocument()
        doc.newer_format = getattr(source, "newer_format", None)
        if doc.newer_format:
            doc.newer_source = c.part
        doc._rb_cache = source._rb_cache.copy()
        doc.load_dict(source.to_dict())
        doc.dirty = False
    was = doc.name
    links = {o.link for a in APP.documents.values() if getattr(a, "kind", "part") == "assembly" for o in a._all_components()
             if not any(o is x for x in (c, *same))}
    doc.name = APP.free_name(doc.name, taken=links)
    who = c.name if len(same) < 2 else "the components of this part"
    doc.stands_for = {"file": c.file, "name": was, "part": c.part, "content": content_of(doc),
                      "links": {o.id: o.link for o in (c, *same)},
                      "why": f"{Path(shares.ordinary(c.file)).name} was not opened: {why}. This is the copy of the part stored in "
                             f"the assembly. If you change it, saving the assembly makes a new file for it beside the "
                             f"assembly, and {who} will use that one." if c.file else None}
    APP.documents[doc.name] = doc
    for o in (c, *same):
        o.link = doc.name
        if not c.file:
            o._doc = doc
    return doc.name


@contextlib.contextmanager
def changing_parts(asm, components: list):
    """For a command of a local assembly that changes the parts of `components`: gives (the document of each one's
    part, in order, and warnings), each part open in its own tab as for Edit Part, while the assembly stays the active document.
    Refused, naming the part, when one of them cannot be changed. All or nothing: when the block raises, every document
    is as it was. Afterwards the change is one Undo step in each part, and one in the assembly that takes back all of
    them (step_parts)."""
    from openswx.commands.document import _local_view_only
    if asm.cloud:
        raise DocumentError("the parts of a cloud assembly are not changed from it: change each one with edit_in_context")
    for c in components:
        if c.derived and c.derived.get("mirror"):
            raise DocumentError(f"{c.name} is a mirror image of {c.derived.get('seed')}: change that one's part, and "
                                f"leave {c.name} out. {UNCHANGED}")
        if c.is_subassembly:
            raise DocumentError(f"{c.name} is a subassembly: open it and change its parts there. {UNCHANGED}")
    here, tabs = APP.active, dict(APP.documents)
    kept = [(d, d.name, d.__dict__.get("stands_for"), list(d._undo), list(d._redo), d.dirty)
            for d in {id(d): d for d in (*tabs.values(), *(c._doc for c in components)) if d is not None}.values() if d is not asm]
    try:
        with asm.all_or_nothing():
            docs, said, steps = [], [], {}
            for c in components:
                file, why = _own_file(asm, c) if c.linked(APP.documents) is None else (None, None)
                if why == shares.OUTSIDE:
                    raise DocumentError(f"{c.name} cannot be changed: its file {why.removeprefix('it ')}. {UNCHANGED}")
                doc = APP.documents[_part_tab(asm, c)]
                docs.append(doc)
                if getattr(getattr(doc, "_collab", None), "closed", True) is False:  # (its changes go through its own tab)
                    raise DocumentError(f"{c.name} shows the cloud part {doc.name}: change it in its own tab. {UNCHANGED}")
                path = Path(doc.path) if doc.path else None
                vo = _S.view_only(doc) or (_local_view_only(path, doc) if path is not None and path.is_file() else None)
                if vo is not None:
                    raise DocumentError(f"{c.name} cannot be changed, its part {doc.name} is view only: {vo['message']} {UNCHANGED}")
                why = None if doc.path else (getattr(doc, "stands_for", None) or {}).get("why")
                if why and why not in said:
                    said.append(why)
                steps.setdefault(id(doc), (doc, list(doc._undo)))
            APP.active = here
            asm._checkpoint()
            yield docs, said
            changed = []
            for doc, before in steps.values():
                known = {id(s) for s in before}
                first = next((s for s in doc._undo if id(s) not in known), None)
                if first is not None:
                    doc._undo[:] = [*before, first][-len(doc._undo):]
                    doc.dirty = True
                    changed.append((weakref.ref(doc), doc.name, first))
            asm._undo[-1].parts = changed
            asm._parts_changed([])
            asm.dirty = True
    except BaseException:
        from openswx.system import snapshots
        for d, name, stands, undo, redo, dirty in kept:
            known = {id(s) for s in undo}
            first = next((s for s in d._undo if id(s) not in known), None)
            if first is not None:
                d.load_dict(snapshots.unpack(first))
            d.name, d._undo[:], d._redo[:], d.dirty = name, undo, redo, dirty
            if stands is None:
                d.__dict__.pop("stands_for", None)
            else:
                d.stands_for = stands
        APP.documents.clear()
        APP.documents.update(tabs)
        APP.active = here
        for k in ("_ent_cache", "_cut_cache"):
            asm.__dict__.pop(k, None)
        raise


UNCHANGED = "Nothing was changed"


def step_parts(step, which: str) -> tuple[list, str | None]:
    """Before undoing or redoing `step` of an assembly: takes the same step in the parts it changed. Returns (what to
    note as `parts` on the step that takes it back, a warning or None). When one of the parts was changed or closed
    since, none is touched, so they never differ, and the warning says so."""
    from openswx.commands.document import _step
    parts = [(ref(), name, s) for ref, name, s in getattr(step, "parts", ())]
    stack = f"_{which}"
    moved = [name for d, name, s in parts if d is None or APP.name_of(d) is None or not getattr(d, stack) or getattr(d, stack)[-1] is not s]
    if moved:
        every = ", ".join(name for _, name, _ in parts)
        return [], (f"This {which} did not change the parts {every}, for these were changed or closed since: "
                    f"{', '.join(moved)}. Use Undo or Redo in each part's own tab.")
    done = []
    try:
        for d, name, _ in parts:
            _step(d, which)
            done.append((weakref.ref(d), name, (d._redo if which == "undo" else d._undo)[-1]))
    except BaseException:
        for ref, _, _ in done:
            _step(ref(), "redo" if which == "undo" else "undo")
        raise
    return done, None


def one_step(d, first, dropped: list, firsts: dict) -> None:
    """A batch became the one Undo step `first` of assembly `d`, in place of `dropped`: it takes back what they did to
    the parts. `firsts`: {id of a document open before the batch: the one step it got}."""
    parts = {}
    for ref, name, s in (p for x in dropped for p in getattr(x, "parts", ())):
        doc = ref()
        if doc is None or id(doc) in parts:
            continue
        s = firsts.get(id(doc), s)
        at = next((i for i, x in enumerate(doc._undo) if x is s), None)
        if at is not None:
            del doc._undo[at + 1:]
        parts[id(doc)] = (ref, name, s)
    if parts:
        first.parts = list(parts.values())


def follow_again(asm) -> None:
    """After an undo or redo in `asm`: its components follow the open parts they followed before it, for what a part's tab
    holds is not undone. A state from before the part was opened has another link, or none."""
    copies = [d for d in APP.documents.values() if getattr(d, "stands_for", None)]
    files = {n: d for n, d in APP.documents.items() if getattr(d, "path", None) and d is not asm}
    changed = False
    for c in asm._all_components():
        if c.ref is not None or c.linked(APP.documents) is not None:
            continue
        name = None
        if c.file:
            was, name = c.link, None
            for n in files:
                c.link = n
                if c.linked(APP.documents) is not None:
                    name = n
                    break
            c.link = was
        for d in copies if name is None else ():
            s = d.stands_for
            if c.id in s["links"] and c.file == s["file"] and (c.file or c.part == s["part"]):
                name = APP.name_of(d)
                c.file = d.path or c.file
        if name is not None:
            c.link, changed = name, True
    if changed:
        asm._parts_changed([])


@command(category="assembly")
def return_to_assembly() -> dict:
    """Leave Edit Part (in context) and go back to the assembly, rebuilt with the part's changes. In a cloud
    assembly the components edited in context are re-pinned, as one change (undo takes it back), to the state the
    server gave your last edit of the part made in context; edits still waiting for the server (offline) leave a
    pending re-pin, made once they are accepted (also after a restart) and dropped when one is refused, while those
    components keep showing the live part. No edits: nothing changes. Closing the cloud part's tab, or starting
    another edit_in_context, returns the same way (the re-pin is made by itself once it can be). Returns the
    assembly's summary with repin (cloud: {made: re-pinned component names, pending: waiting for the server}, or
    None when nothing was edited)."""
    ctx = APP.context
    if isinstance(ctx, dict) and isinstance(ctx.get("cloud"), dict):  # (held by the documents' ids, not tab names)
        from openswx.collab.commands_collab import return_cloud
        return return_cloud(ctx)
    ctx = _context_now()  # (held by the documents, not their tab names)
    if ctx is None:
        APP.context = None
        raise DocumentError("not editing a part in an assembly's context")
    APP.context = None
    APP.active = ctx["assembly"]
    asm = APP.asm
    asm.revision += 1
    asm.solve()
    return asm.summary()


@command(category="assembly")
def replace_component(name: str, source: str | None = None, all_instances: bool = False,
                      document_id: str | None = None, seq: int | None = None, version: str | None = None,
                      network_shares: dict | None = None) -> dict:
    """Replace Components: swap a component's part for another (the name of an open part or assembly, or a part's
    file), in the same place; all_instances replaces every instance of that part. Mates whose faces the new part no
    longer has show as failing. In a cloud assembly the new part comes from the Cloud: document_id (a part or
    assembly of its organisation; collab_insertable), at its latest state, `seq` or `version` (a named version's
    name), and all_instances takes every component pinned to the same state; a local file is refused there,
    and document_id in a local assembly. A file that uses others on a network share the user has not allowed is not
    taken: see open_part, also for network_shares. Returns {replaced: names, failing_mates, assembly}."""
    asm = APP.asm
    cloud = _cloud_pin(asm, source, document_id, seq, version)
    if cloud is not None:
        from openswx.collab.commands_collab import replace_cloud
        return replace_cloud(asm, name, cloud, seq, version, all_instances)
    if source is None:
        raise DocumentError("give source: an open part's name or a file")
    with shareask.opening(network_shares) as ask:
        read = None
        if source in APP.documents:
            part, link = APP.documents[source], source
        else:
            p = Path(source)
            if p.suffix.lower() in (".oswasm", ".sldasm"):
                raise DocumentError(f"{p.name} is an assembly, and only a part's file can replace a component: open the "
                                    f"assembly first and give its name as the source")
            if p.suffix.lower() in (".oswdrw", ".slddrw"):
                raise DocumentError(f"{p.name} is a drawing: give a part to replace the component with")
            if not p.exists():
                raise FileNotFoundError(source)
            waiting = ask.about(p)
            if waiting is not None:
                return waiting
            shares.remember(p)
            if p.suffix.lower() == ".oswprt":
                shares.note_file(p.resolve())
            part, link = (PartDocument.open(str(p)) if p.suffix.lower() == ".oswprt" else None), None
            if part is None:
                part = PartDocument(p.stem)
                read = _import_file(part, str(p))
        done = asm.replace_component(name, part, link, all_instances)
        asm.shares_once |= shares.allowed_now()
        return {"replaced": done, "failing_mates": asm.status.get("failing", []), "assembly": asm.summary(), **_warned(read)}


@command(category="assembly")
def assembly_hole(position: Vec3, direction: Vec3, diameter: float, depth: float | None = None,
                  components: list[str] | None = None) -> dict:
    """Assembly Hole (Hole Series): drill a hole through the assembled components from `position` along
    `direction` (mm, world), to `depth` or through everything; components limits which ones it cuts. The
    cut belongs to the assembly - the part files are unchanged."""
    feat = APP.asm.add_cut("hole", components, position=list(position), direction=list(direction),
                           diameter=diameter, depth=depth)
    return {"feature": feat["name"], "assembly": APP.asm.summary()}


@command(category="assembly")
def assembly_cut_extrude(profile: list[Vec3], depth: float | None = None, reverse: bool = False,
                         components: list[str] | None = None) -> dict:
    """Assembly Extruded Cut: cut the closed planar polygon `profile` (world points, mm) along its normal
    (reverse: the other way) to `depth` or through all, in the assembly only (parts unchanged)."""
    feat = APP.asm.add_cut("extrude", components, profile=[list(q) for q in profile], depth=depth, reverse=reverse)
    return {"feature": feat["name"], "assembly": APP.asm.summary()}


@command(mutates=False, category="assembly")
def assembly_bom() -> dict:
    """Bill of materials of the active assembly: item, part number, description (the part's Description
    property) and quantity, parts grouped by source."""
    from openswx.drawing.drawing_sheets import bom_rows
    asm = APP.asm
    rows = bom_rows(asm, {})
    for r in rows:
        if not r["description"]:
            comp = next(c for c in asm.components if c.source_name == r["part"])
            props = {k.lower(): v for k, v in getattr(comp.doc(asm.live_docs), "properties", {}).items()}
            r["description"] = props.get("description", "")
    return {"bom": rows}


@command(mutates=False, category="assembly")
def list_fasteners() -> dict:
    """Hardware library (Toolbox): fastener types, standards and sizes."""
    from openswx.core.hardware import catalog
    return catalog()


@command(category="assembly")
def insert_fastener(kind: str, size: str, length: float | None = None, position: Vec3 | None = None,
                    rotation_deg: Vec3 | None = None) -> dict:
    """Insert a standard fastener into the active assembly (Toolbox; list_fasteners for kinds and sizes).
    ISO: hex_bolt (4017), socket_cap_screw (4762), button_head_screw (7380), countersunk_screw (10642),
    set_screw (4026), hex_nut (4032), thin_nut (4035), washer (7089), lock_washer (DIN 127), dowel_pin (8734,
    size = diameter); lengths in mm. ANSI inch: ansi_hex_bolt, ansi_socket_cap_screw, ansi_hex_nut,
    ansi_washer (sizes like '1/4-20', '#10-24'); lengths in inches. Screws point down -Z from the head
    underside at the origin; mate it concentric + coincident to place it."""
    from openswx.core.hardware import make_fastener
    part = make_fastener(kind, size, length)
    comp = APP.asm.insert(part, None, position or [0, 0, 0], rotation_deg or [0, 0, 0], None)
    return {"component": comp.name, "assembly": APP.asm.summary()}


@command(category="assembly")
def smart_fasteners(component: str, kind: Literal["hex_bolt", "socket_cap_screw"] = "hex_bolt",
                    from_top: bool = True) -> dict:
    """Smart Fasteners: find the cylindrical holes of `component`, pick the ISO size whose clearance diameter
    matches each hole, pick a standard length (hole depth + one diameter), insert the screws and mate them
    concentric to the hole with the head seated on the entry face (top-most end unless from_top=False)."""
    import numpy as np
    from scipy.spatial.transform import Rotation
    from openswx.core.features import ISO_HOLES
    from openswx.core.geom import face_normal, face_ref
    from openswx.core.hardware import HEX_BOLT, make_fastener
    asm = APP.asm
    comp = asm.component(component)
    body = asm._local_body(comp)
    placed = []
    with asm.all_or_nothing():
        for face in body.faces():
            if face.geom_type.name.lower() != "cylinder":
                continue
            circles = [e for e in face.edges() if e.geom_type.name.lower() == "circle"]
            if len(circles) < 2:
                continue
            c = face.center()
            axis_pt = circles[0].arc_center
            radial = (c - axis_pt) - circles[0].normal() * (c - axis_pt).dot(circles[0].normal())
            if radial.length < 1e-9 or face_normal(face, c).dot(radial.normalized()) > 0:
                continue  # outward-facing cylinder: a boss, not a hole
            dia = 2 * circles[0].radius
            size = min((s for s in ISO_HOLES if s in HEX_BOLT), key=lambda s: abs(ISO_HOLES[s][0] - dia))
            if abs(ISO_HOLES[size][0] - dia) > 0.25 * dia:
                continue  # not a clearance hole for any ISO size
            ends = sorted(circles[:2], key=lambda e: comp.to_world([e.arc_center.X, e.arc_center.Y, e.arc_center.Z])[1],
                          reverse=from_top)
            entry, exit_ = ends[0].arc_center, ends[1].arc_center
            depth = (entry - exit_).length
            nominal = float(size[1:])
            length = next((L for L in _BOLT_LENGTHS if L >= depth + nominal), _BOLT_LENGTHS[-1])
            out_dir = (entry - exit_).normalized()  # pointing out of the hole at the entry side
            seat = next((f for f in body.faces() if f.geom_type.name.lower() == "plane"
                         and any(e.is_same(ends[0]) for e in f.edges())), None)
            if seat is None:
                continue
            P = comp.to_world([entry.X, entry.Y, entry.Z])
            n_w = comp.dir_to_world([out_dir.X, out_dir.Y, out_dir.Z])
            rot, _ = Rotation.align_vectors([n_w], [[0, 0, 1]])
            part = make_fastener(kind, size, length)
            bolt = asm.insert(part, None, list(P), list(rot.as_euler("xyz", degrees=True)), False)
            bbody = asm._local_body(bolt)
            shank = max((f for f in bbody.faces() if f.geom_type.name.lower() == "cylinder"
                         and abs(next(e for e in f.edges() if e.geom_type.name.lower() == "circle").radius - nominal / 2) < 1e-6),
                        key=lambda f: f.area)
            under = next(f for f in bbody.faces() if f.geom_type.name.lower() == "plane" and abs(f.center().Z) < 1e-6
                         and f.normal_at().Z < -0.99)
            asm.add_mate("concentric", {"component": component, "face": face_ref(face)}, {"component": bolt.name, "face": face_ref(shank)})
            asm.add_mate("coincident", {"component": component, "face": face_ref(seat)}, {"component": bolt.name, "face": face_ref(under)})
            placed.append({"component": bolt.name, "size": size, "length": length, "hole_diameter": round(dia, 4),
                           "position": [round(float(v), 6) for v in np.asarray(bolt.x[3:])]})
    if not placed:
        raise DocumentError(f"no clearance holes found in {component}")
    return {"fasteners": placed, "assembly": asm.summary()}


@command(mutates=False, category="assembly")
def check_interference() -> dict:
    """Interference Detection: volumes (mm3) where components overlap. Envelopes are left out, and an exploded
    view is ignored: the components are checked where they are assembled."""
    from openswx.core.geom import near_pairs
    shapes = APP.asm.assembled_shapes()
    hits = []
    for i, j in near_pairs([s for _, s in shapes]):  # (a boolean for every pair took minutes in a large assembly)
        common = shapes[i][1].intersect(shapes[j][1])
        items = common if isinstance(common, (list, tuple)) else [common]
        v = sum(s.volume for it in items if it is not None for s in it.solids())
        if v > 1e-6:
            hits.append({"a": shapes[i][0].name, "b": shapes[j][0].name, "volume": v})
    return {"interferences": hits}
