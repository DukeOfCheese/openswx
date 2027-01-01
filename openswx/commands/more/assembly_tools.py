"""Assembly tools: hole series, mates, alternate positions, envelopes and Pack and Go."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Literal

from openswx.core.assembly import _file_name
from openswx.core import partnames, sources
from openswx.core.document import DocumentError
from openswx.commands.assembly import UNCHANGED, changing_parts
from openswx.commands.support import _ext_params, _face
from openswx.session import APP, Vec3, agent_workspace, command
from openswx.system import safefile, shares
from openswx.commands.support import says_part_warnings


@command(category="assembly")
def hole_series(position: Vec3, direction: Vec3, diameters: list[float],
                components: list[str] | None = None) -> dict:
    """Hole Series: one hole through several components of the assembly, made as a feature in each part, for a hole
    that goes through the assembled parts in one line. position (mm) / direction in assembly coordinates; diameters
    (mm) per component in order along the direction (first = start hole, last = end hole; one value for all);
    components: those to drill (default: every component the line passes through). Each part opens in its own tab (the
    assembly stays active) and shows the hole in every component that uses it; saving the assembly saves the parts to
    their files. A part whose file is missing is drilled as a copy, see edit_in_context, and `warning` says so. If one
    part cannot be changed (a read-only file, a newer format, outside the agent workspace) or is a subassembly or
    a mirrored component, nothing is drilled and the error names it; in a cloud assembly, drill each part with
    edit_in_context. One undo in the assembly takes out all the holes. Returns {holes: [{component, part, diameter,
    feature}], parts: the documents changed, assembly, warning}. assembly_hole cuts in the assembly only."""
    import numpy as np
    from build123d import Edge as _E, Vector as _V
    from openswx.core.sketch import Sketch
    asm = APP.asm
    p0, d = np.array(position, float), np.array(direction, float)
    if not np.linalg.norm(d) > 0:
        raise DocumentError("the direction must not be zero")
    if not diameters:
        raise DocumentError("give at least one diameter")
    d = d / np.linalg.norm(d)
    for n in components or ():
        asm.component(n)  # (a name that is not there is refused)
    hits = []
    for c, shape in asm.world_shapes():
        if components and c.name not in components:
            continue
        bb = shape.bounding_box()
        far = bb.diagonal * 4 + float(np.linalg.norm(p0 - np.array(list(bb.center()))))
        line = _E.make_line(_V(*(p0 - d * far)), _V(*(p0 + d * far)))
        if shape.distance_to(line) > 1e-6:
            continue
        hits.append(((np.array(list(bb.center())) - p0) @ d, c))
    if not hits:
        raise DocumentError("the hole line passes through no component")
    hits.sort(key=lambda h: h[0])
    made = []
    with changing_parts(asm, [c for _, c in hits]) as (docs, said):
        for k, ((_, c), doc) in enumerate(zip(hits, docs)):
            dia = diameters[-1] if k == len(hits) - 1 else diameters[min(k, len(diameters) - 1)]
            R, t = c.matrix()
            lp, ld = R.T @ (p0 - t), R.T @ d  # the line in the part's own coordinates
            sk = Sketch()
            sk.add_circle([0.0, 0.0], dia / 2)
            sk.solve()
            try:
                sk_feat = doc.add_feature("sketch", {"plane": {"origin": list(map(float, lp)), "normal": list(map(float, ld))},
                                                     "sketch": sk.to_dict()})
                p = _ext_params(sk_feat["name"], 10.0, "ThroughAllBoth", False, 0.0, False, None, None, True, 0.0, None, 0.0, False)
                cut = doc.add_feature("cut_extrude", p)
            except DocumentError as exc:
                raise DocumentError(f"{c.name} could not be drilled: {exc}. {UNCHANGED}") from exc
            doc.journal = None  # (made from the assembly: a script of the part's own commands would leave it out)
            made.append({"component": c.name, "part": doc.name, "diameter": dia, "feature": cut["name"]})
    return {"holes": made, "parts": list(dict.fromkeys(h["part"] for h in made)), "assembly": asm.summary(),
            **({"warning": " ".join(said)} if said else {})}


@command(category="assembly")
def smart_mate(entity1: str, entity2: str) -> dict:
    """SmartMates: mate two component faces with the mate their shapes call for - planar + planar:
    coincident (face to face), cylinder + cylinder: concentric, planar + cylinder: tangent."""
    from openswx.commands.support import _measure_item
    from openswx.session import add_mate
    k1, k2 = _measure_item(entity1)[1].get("type"), _measure_item(entity2)[1].get("type")
    kinds = {k1, k2}
    if kinds == {"plane"}:
        t = "coincident"
    elif kinds == {"cylinder"}:
        t = "concentric"
    elif kinds == {"plane", "cylinder"}:
        t = "tangent"
    else:
        raise DocumentError(f"no SmartMate for a {k1} face and a {k2} face")
    out = add_mate(t, entity1, entity2)
    return {"mate": out["mate"], "type": t, "assembly": out["assembly"]}


@command(category="features")
def connection_point(point: Vec3, direction: str | Vec3 = "Y", name: str | None = None) -> dict:
    """Connection point for magnetic mates (Asset Publisher): a point of this part and the direction a mating
    part comes in from."""
    feat = APP.doc.add_feature("connection_point", {"point": point, "direction": direction}, name=name)
    return {"feature": feat["name"], "model": APP.doc.summary()}


@command(category="features")
def mate_reference(face: str, type: Literal["coincident", "concentric", "tangent", "parallel"] = "coincident",
                   reference: str | None = None, aligned: bool = False) -> dict:
    """Mate Reference: name a face of this part and the mate it takes; in an assembly, parts whose mate
    references have the same name are mated automatically (apply_mate_references)."""
    feat = APP.doc.add_feature("mate_reference", {"face": _face(APP.doc, face), "type": type, "reference": reference,
                                                  "aligned": aligned})
    return {"feature": feat["name"], "model": APP.doc.summary()}


def _component_infos(c, key: str) -> list[tuple[str, dict]]:
    doc = c.shown_doc(APP.documents)
    if doc is None:  # (its part cannot be read: it has none to offer, and the others still work)
        return []
    return [(n, i[key]) for n, i in doc.ctx.info.items() if isinstance(i, dict) and key in i]


@command(category="assembly")
def magnetic_mate(point1: str, point2: str) -> dict:
    """Magnetic mate between two connection points 'Component/Connection Point1': they meet, facing each other."""
    asm = APP.asm

    def ref(sel):
        cname, pname = asm.split_id(sel)
        c = asm.component(cname)
        cp = dict(_component_infos(c, "connection_point")).get(pname)
        if cp is None:
            raise DocumentError(f"{cname} has no connection point {pname!r}")
        return {"component": cname, "point": {"point": cp["point"], "normal": cp["normal"]}}
    m = asm.add_mate("connection", ref(point1), ref(point2))
    return {"mate": m["name"], "assembly": asm.summary()}


@command(category="assembly")
def magnetic_snap(component: str, tolerance: float = 25.0) -> dict:
    """After dragging a component: if one of its connection points is within `tolerance` mm of another
    component's, snap them together with a magnetic mate."""
    import numpy as np
    asm = APP.asm
    c = asm.component(component)
    mine = _component_infos(c, "connection_point")
    best = None
    for other in asm.components:
        if other.name == c.name:
            continue
        for on, ocp in _component_infos(other, "connection_point"):
            po = other.to_world(np.array(ocp["point"], float))
            for n, cp in mine:
                d = float(np.linalg.norm(c.to_world(np.array(cp["point"], float)) - po))
                if d <= tolerance and (best is None or d < best[0]):
                    best = (d, f"{c.name}/{n}", f"{other.name}/{on}")
    if best is None:
        return {"snapped": False, "assembly": asm.summary()}
    out = magnetic_mate(best[2], best[1])
    return {"snapped": True, "mate": out["mate"], "distance": best[0], "assembly": out["assembly"]}


@command(category="assembly")
def apply_mate_references(component: str | None = None) -> dict:
    """Mate components through their mate references: references of the same name in two parts give that
    mate between their faces (only for `component` when given). Pairs already mated this way are skipped."""
    asm = APP.asm
    have = {(m["a"].get("component"), m["b"].get("component"), m.get("ref")) for m in asm.mates}
    made = []
    comps = asm.components
    with asm.all_or_nothing():
        for i, a in enumerate(comps):
            for b in comps[i + 1:]:
                if component and component not in (a.name, b.name):
                    continue
                ra = {r["name"]: r for _, r in _component_infos(a, "mate_reference")}
                rb = {r["name"]: r for _, r in _component_infos(b, "mate_reference")}
                for name in sorted(ra.keys() & rb.keys()):
                    if (a.name, b.name, name) in have:
                        continue
                    m = asm.add_mate(ra[name]["type"], {"component": a.name, "face": ra[name]["face"]},
                                     {"component": b.name, "face": rb[name]["face"]}, None, ra[name].get("aligned", False))
                    m["ref"] = name
                    made.append(m["name"])
    return {"mates": made, "assembly": asm.summary()}


@command(category="assembly")
def save_alternate_position(name: str) -> dict:
    """Alternate Position: remember where every component is now under a name (for drawings' alternate
    position views and to show again later)."""
    asm = APP.asm
    asm._checkpoint()
    asm.alternate_positions = getattr(asm, "alternate_positions", {}) or {}
    asm.alternate_positions[name] = {c.name: c.x.tolist() for c in asm.components}
    asm.dirty = True
    return {"alternate_positions": list(asm.alternate_positions)}


@command(category="assembly")
def show_alternate_position(name: str | None = None) -> dict:
    """Show a saved alternate position by name. In a local assembly the components are put back where it has
    them (the mates are then re-solved). In a cloud assembly it is this user's view only: the components are
    shown where it has them and nobody's positions change. name=None stops showing one (the components are
    shown where they are). Returns the assembly."""
    import numpy as np
    asm = APP.asm
    if name is None:
        asm.active_alternate_position = None
        asm.revision += 1
        return asm.summary()
    pos = (getattr(asm, "alternate_positions", {}) or {}).get(name)
    if pos is None:
        raise DocumentError(f"no alternate position {name!r}")
    if asm.cloud:  # (a per-user key: nothing shared is written)
        asm.active_alternate_position = name
        asm.revision += 1
        return asm.summary()
    with asm.all_or_nothing():
        asm._checkpoint()
        for c in asm.components:
            if c.name in pos:
                c.x = np.array(pos[c.name], float)
                c.place()
        asm.solve()
    asm.active_alternate_position = None
    asm.revision += 1
    return asm.summary()


@command(category="assembly")
def delete_alternate_position(name: str) -> dict:
    """Delete a saved alternate position."""
    asm = APP.asm
    if name not in (getattr(asm, "alternate_positions", {}) or {}):
        raise DocumentError(f"no alternate position {name!r}")
    asm._checkpoint()
    del asm.alternate_positions[name]
    return {"alternate_positions": list(asm.alternate_positions)}


@command(category="assembly")
def set_envelope(component: str, envelope: bool = True) -> dict:
    """Envelope: a component kept for reference (shown see-through) but left out of mass properties, the
    BOM and interference detection."""
    asm = APP.asm
    c = asm.component(component)
    asm._checkpoint()
    c.envelope = envelope
    asm.revision += 1
    return asm.summary()


@command(category="assembly")
def set_speedpak(component: str, speedpak: bool = True) -> dict:
    """SpeedPak: show a component simplified (its small holes and fillets removed) to keep big assemblies fast;
    mates and mass properties still use the full part."""
    asm = APP.asm
    asm.component(component).speedpak = speedpak
    asm.revision += 1
    return asm.summary()


@command(category="assembly")
def large_assembly_mode(on: bool = True) -> dict:
    """Large Assembly Mode: a coarser display without edges, for speed (geometry is unchanged)."""
    asm = APP.asm
    asm.large_assembly_mode = on
    asm.revision += 1
    return asm.summary()


def _holds(file: Path, c) -> bool:
    """Whether `file`, which may be read, is an openswx file with what the assembly shows of the component `c`: it may have
    changed since it was read. (The parts in a subassembly's file are as that file has them.)"""
    from openswx.core.assembly import FORMAT, read_own
    held = read_own(file)
    if held is None or (held.get("format") == FORMAT) != c.is_subassembly:
        return False
    return c.is_subassembly or sources.same_part(held, c.source.part)


@command(mutates=False, category="document")
@says_part_warnings
def pack_and_go(folder: str, prefix: str = "", suffix: str = "", zip_file: str | None = None) -> dict:
    """Pack and Go: save a copy of the active document and of the parts and subassemblies it uses into a folder, as they
    are shown now (unsaved changes included), renamed with a prefix / suffix; two of one name get a number. zip_file also
    packs the folder into a .zip. Refused, with nothing written, when a file it would write is open as a document, is the
    file of a component, or is there already with other content. Returns {files, zip}."""
    import filecmp
    import os
    import shutil
    from openswx.core.assembly import component_file
    out = Path(folder)
    doc = APP.active_doc
    names = {}  # what goes in -> the name of its copy

    def packed(what, name, ext):
        if what not in names:
            free, n = f"{prefix}{name}{suffix}", 1
            while f"{_file_name(free)}{ext}".lower() in {v.lower() for v in names.values()}:  # (two parts of one name)
                n += 1
                free = f"{prefix}{name}{suffix} ({n})"
            names[what] = f"{_file_name(free)}{ext}"
            taken = sources.owner(APP.documents, out / names[what])
            if taken is not None:
                raise DocumentError(f"{names[what]} in that folder is the file of the open document {APP.name_of(taken)}: pack "
                                    f"into another folder, or give a prefix or suffix")
        return names[what]

    def text(name, data):
        return json.dumps({**data, "name": Path(name).stem}, indent=1)

    def there(p, what):  # whether that very content is in the folder already
        if isinstance(what, Path):
            return filecmp.cmp(what, p, shallow=False)
        held = what.replace("\n", os.linesep).encode("utf-8")
        return p.stat().st_size == len(held) and p.read_bytes() == held

    def ext_of(d):
        return ".oswasm" if getattr(d, "kind", "part") == "assembly" else ".oswprt"
    own, data, files = packed(id(doc), doc.name, ext_of(doc)), doc.to_dict(), []
    its_own = set()  # the files of the components: a packed copy never takes the place of one
    if getattr(doc, "kind", "part") == "assembly":
        base = Path(doc.path).parent if doc.path else Path.cwd()
        data = doc.current_dict()
        for cd, c in zip(data["components"], doc._all_components()):  # (it refers to the packed copies, not the originals)
            d, f = c.linked(APP.documents), component_file(cd, base)
            if f is not None:
                its_own |= {sources.path_key(f), sources.path_key(shares.real(f, doc))}
            if d is not None or c.source.unsaved and not c.is_subassembly:  # (what is shown, saved or not)
                what = id(d) if d is not None else id(c.source)
                new = what not in names
                cd["file"] = packed(what, d.name if d is not None else c.link or f.stem, ext_of(d))
                if new:
                    files.append((cd["file"], cd["part"]))
            elif f is not None and f.suffix.lower() in (".oswprt", ".oswasm") \
                    and (shares.may_read(f, doc.own_folder(doc.path)) or shares.share_of(f) in doc.shares_once) \
                    and shares.inside(f, agent_workspace()) and doc.may_open(c.source, f) and f.exists():  # known only by its file: copied in
                key = sources.path_key(f)
                new = key not in names
                same = new and _holds(f, c)
                cd["file"] = packed(key, f.stem, ".oswasm" if c.is_subassembly else ".oswprt")
                if new:
                    files.append((cd["file"], f if same else cd["part"]))
            else:
                cd.pop("file", None)
            if "bom_for" in cd:
                cd["bom_for"] = sources.mark_of(cd["part"], cd.get("file"))
        data["drawing"] = partnames.packed(data.get("drawing"), data["components"])
    files = [(name, what if isinstance(what, Path) else text(name, what)) for name, what in [(own, data), *files]]
    ready = {name for name, what in files if (out / name).is_file() and there(out / name, what)}
    taken = [name for name, _ in files if {sources.path_key(out / name), sources.path_key(shares.real(out / name, doc))} & its_own
             or name not in ready and os.path.lexists(out / name)]

    def refuse(taken):
        more = f" and {len(taken) - 5} more" if len(taken) > 5 else ""
        return DocumentError(f"nothing was packed: {', '.join(taken[:5])}{more} in {out} would be replaced, and may be a part's own file "
                             f"or hold something else. Choose another folder, or give a prefix or suffix")
    if taken:
        raise refuse(taken)
    out.mkdir(parents=True, exist_ok=True)
    made = []
    try:
        for name, what in files:
            if name in ready:
                continue
            try:
                new = open(out / name, "xb")
            except FileExistsError:  # (it came there since the check)
                raise refuse([name]) from None
            made.append(out / name)
            with new:
                if isinstance(what, Path):
                    with open(what, "rb") as held:
                        shutil.copyfileobj(held, new)
                else:
                    new.write(what.replace("\n", os.linesep).encode("utf-8"))
    except BaseException:
        for p in made:
            p.unlink(missing_ok=True)
        raise
    written = [str(out / name) for name, _ in files]
    if zip_file:
        base = str(safefile.with_ext(zip_file, ".zip"))[:-4]
        shutil.make_archive(base, "zip", out)
        return {"files": written, "zip": base + ".zip"}
    return {"files": written}


__all__ = ["hole_series", "smart_mate", "connection_point", "mate_reference", "magnetic_mate",
           "magnetic_snap", "apply_mate_references", "save_alternate_position",
           "show_alternate_position", "delete_alternate_position", "set_envelope", "set_speedpak",
           "large_assembly_mode", "pack_and_go"]
