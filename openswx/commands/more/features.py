"""Part shape edits: flex, deform, freeform, fillets, inserted parts, cosmetic threads, defeature."""
from __future__ import annotations

from typing import Literal

from openswx.core.document import DocumentError
from openswx.core.features import FeatureError
from openswx.core.geom import defeature_shape
from openswx import session as _S
from openswx.commands.support import (_edge, _face, _feat, _given_file, _note_inserted, _surfaces_left_out,
                                      _warned)
from openswx.core import inserted
from openswx.system import shares, slowdrives
from openswx.session import APP, Vec3, command


@command(category="features")
def flex(type: Literal["bend", "twist", "taper", "stretch"], axis: str | Vec3 = "X", angle: float = 90.0,
         factor: float = 0.5, distance: float = 10.0, start: float | None = None, end: float | None = None,
         bend_direction: str | Vec3 | None = None) -> dict:
    """Flex the body along an axis ('X'/'Y'/'Z' or a vector) between trim positions start/end measured along
    it (default the whole body): bend by angle (deg, toward bend_direction), twist by angle (deg), taper to
    factor at the far end, or stretch by distance (mm)."""
    return _feat("flex", {"type": type, "axis": axis, "angle": angle, "factor": factor, "distance": distance,
                          "start": start, "end": end, "bend_direction": bend_direction})


@command(category="features")
def deform(points: list[Vec3], moves: list[Vec3], radius: float = 20.0) -> dict:
    """Deform (point): push the body at each point by its move [dx, dy, dz], falling off smoothly to nothing
    at `radius` mm from the point."""
    if len(points) != len(moves):
        raise DocumentError("give one move per point")
    return _feat("deform", {"points": [{"point": p, "move": m} for p, m in zip(points, moves)], "radius": radius})


@command(category="features")
def freeform(face: str, distance: float, radius: float | None = None) -> dict:
    """Freeform: pull a face ('FaceN') out along its normal by `distance` (negative pushes in), smoothly."""
    return _feat("freeform", {"face": _face(APP.doc, face), "distance": distance, "radius": radius})


@command(category="features")
def fillet_profile(edges: list[str], radius: float, profile: Literal["conic", "curvature_continuous"] = "conic",
                   rho: float = 0.5) -> dict:
    """Fillet with a conic (rho: 0.5 parabola, lower flatter, higher sharper) or curvature-continuous (G2)
    profile, on straight edges between planar faces; `radius` is the distance from the edge along each face."""
    doc = APP.doc
    return _feat("profile_fillet", {"edges": [_edge(doc, e) for e in edges], "radius": radius, "profile": profile,
                                    "rho": rho})


@command(category="features")
def fillet_xpert(edges: list[str], radius: float) -> dict:
    """FilletXpert: fillet edges that will not fillet all at once, by finding an order that works: all
    together first, then one at a time (longest first); edges that cannot take the radius are reported."""
    from openswx.core.geom import resolve_edge
    from openswx.session import fillet as _fillet
    doc = APP.doc
    refs = [_edge(doc, e) for e in edges]
    try:
        r = _fillet(radius, edges=edges)
        return {"features": [r["feature"]], "failed": [], "model": doc.summary()}
    except Exception:
        pass
    made, failed = [], []
    for ref in sorted(refs, key=lambda x: -x.get("length", 0.0)):  # ids change as features are added: re-resolve
        try:
            e = resolve_edge(doc.body, ref)
            idx = next(i for i, x in enumerate(doc.body.edges()) if x.is_same(e))
            made.append(_fillet(radius, edges=[f"Edge{idx}"])["feature"])
        except Exception:
            failed.append(ref["point"])
    if not made:
        raise DocumentError("none of the edges takes that radius")
    return {"features": made, "failed": failed, "model": doc.summary()}


@command(category="features")
def insert_part(path: str, position: Vec3 | None = None, rotation_deg: Vec3 | None = None,
                op: Literal["add", "cut"] = "add", merge: bool = True) -> dict:
    """Insert Part: bring another part file's body (.oswprt, STEP, Parasolid, .sldprt) into this part, linked
    to the file, placed by position and rotation (deg about X, Y, Z). In a cloud part the shape itself is stored, so
    everyone has it without the file; update_inserted_part reads the file again. There an agent's file is asked about first,
    and so is a file that uses others which the user has not chosen on this computer: {needs: "inserted_files", files,
    message} means that nothing was done and the user is asked in the openswx window; call this again once they have
    answered. Returns {feature, info, model}, and a
    "warning" when files that a STEP file uses are not there."""
    with _given_file(path) as file:
        out = _feat("insert_part", {"path": file, "position": position, "rotation": rotation_deg, "op": op, "merge": merge})
    _note_inserted(APP.doc.find(out["feature"]))
    return out


@command(category="features")
def mirror_part(path: str, plane: str = "Right", position: Vec3 | None = None,
                rotation_deg: Vec3 | None = None) -> dict:
    """Mirror Part: a mirrored (opposite-hand) copy of another part file's body, about plane (Front / Top /
    Right or a plane name), linked to the file, placed by position (mm) and rotation (deg about X, Y, Z). In a
    cloud part the shape itself is stored, as insert_part does (and asks: {needs: "inserted_files"})."""
    with _given_file(path) as file:
        out = _feat("insert_part", {"path": file, "mirror": plane, "position": position, "merge": False,
                                    **({"rotation": rotation_deg} if rotation_deg else {})})
    _note_inserted(APP.doc.find(out["feature"]))
    return out


@command(category="features")
def update_inserted_part(name: str, path: str | None = None) -> dict:
    """Update from File: read the file of an Insert Part or Mirror Part feature again, and keep its position, rotation,
    mirror and options. In a cloud part this stores the new shape for everyone; a cloud part made with an older openswx,
    where the shape is missing, is put right this way by whoever has the file. path: the file to read (default: the one
    the feature names, which is only used when the user gave it on this computer; otherwise nothing is done and the
    answer is {needs: "part_file", file: its name, message}: call again with path; {needs: "inserted_files"} is as for insert_part). Returns {feature, changed (False: the
    shape was the same, and nothing was changed), model}, and a "warning" when files that a STEP file uses are not there."""
    doc = APP.doc
    feat = doc.find(name)
    if feat["type"] != "insert_part":
        raise DocumentError(f"{name} is not an inserted part: Update from File is for Insert Part and Mirror Part")
    if getattr(_S._TL, "preview", False):
        raise DocumentError("a preview never reads files: it cannot update an inserted part")
    stored = feat["params"].get("path")
    follows = doc.follows_files and inserted.KEY not in feat  # (a local part, which reads its file itself)
    if path is None and not follows:
        if not (shares.gave_inserted(shares.whose(doc), feat["id"], stored) and shares.may_read(stored)):
            message = (f"Choose the file of {name} ({inserted.file_name(stored)}): it was not given on this computer for this "
                       f"part, so openswx does not open it by itself.")
            if getattr(_S._TL, "in_batch", False) or getattr(_S._TL, "macro_depth", None) is not None:
                raise DocumentError(f"{message} Give it as path")
            return {"needs": "part_file", "feature": name, "file": inserted.file_name(stored), "message": message}
        path = stored
        if _S.by_agent():
            _S._check_workspace("insert_part", {"path": path})  # (as if named by the agent)
    if follows and path in (None, stored):
        with slowdrives.every_file():
            changed = doc.read_inserted_again(name)
    elif follows:
        with _given_file(path) as file:
            doc.edit_feature(name, {"path": file})
        changed = True
    else:
        with _given_file(path) as file:
            try:
                shape = inserted.store(file, name, doc)
            except FeatureError as exc:
                raise DocumentError(str(exc)) from exc
            changed = not (inserted.same(shape, feat.get(inserted.KEY)) and inserted.fits(feat))
            if changed:
                doc.edit_feature(name, {"path": file}, shape=shape)
    feat = doc.find(name)
    if path is not None and changed:
        _note_inserted(feat)
    return {"feature": name, "changed": changed, "model": doc.summary(), **_warned(feat)}


@command(category="features")
def cosmetic_thread(face: str, label: str | None = None, length: float | None = None) -> dict:
    """Cosmetic Thread on a cylindrical face ('FaceN', a hole or a shaft): label like 'M8x1.25' (default from
    the diameter), length (default the face's length). Shown on the model and in drawings; no geometry."""
    return _feat("cosmetic_thread", {"face": _face(APP.doc, face), "label": label, "length": length})


@command(category="features")
def defeature(max_hole_diameter: float | None = None, max_fillet_radius: float | None = None) -> dict:
    """Defeature: a simplified copy of the active part (or of the whole assembly) as a new part document:
    holes up to max_hole_diameter and fillets up to max_fillet_radius removed (defaults scale with the size),
    for sharing a model without its details. Returns {document: its name, faces_before, faces_after, model, warning (names an
    assembly's components made of surfaces only, which are left out)}."""
    from openswx.core.document import PartDocument
    from openswx.core.features import encode_shape
    src = APP.active_doc
    body = src.body
    if body is None:
        raise DocumentError("nothing to defeature")
    simple = defeature_shape(body, max_hole_diameter, max_fillet_radius)
    name = APP.free_name(f"{src.name}-Defeature")
    doc = PartDocument(name)
    doc.add_feature("import", {"brep": encode_shape(simple)})
    APP.documents[name] = doc
    APP.active = name
    return {"document": name, "faces_before": len(body.faces()), "faces_after": len(simple.faces()),
            "model": doc.summary(), **_surfaces_left_out(src)}


__all__ = ["flex", "deform", "freeform", "fillet_profile", "fillet_xpert", "insert_part",
           "mirror_part", "update_inserted_part", "cosmetic_thread", "defeature"]
