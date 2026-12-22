"""Marks for the agent: a spot the user circled on the model, with what to do there. Each keeps the faces and
edges inside the loop by persistent name, so it still points at them after the model changes, and a picture of the
view with the loop drawn on it. They belong to the open document for this session and are not saved in its file."""

from __future__ import annotations

import base64
import binascii
import time

from openswx.core.document import DocumentError
from openswx.session import APP, Vec3, command

__all__ = ["add_mark", "list_marks", "resolve_mark", "delete_mark", "show_marks"]

MAX_MARKS = 50
MAX_PICTURE = 4_000_000  # bytes of PNG
MAX_ITEMS = 200  # (faces, and edges, kept of one loop)
PNG = b"\x89PNG\r\n\x1a\n"


def _marks(doc) -> list[dict]:
    return doc.__dict__.setdefault("marks", [])


def _find(doc, id: str) -> dict:
    for m in _marks(doc):
        if m["id"] == id:
            return m
    raise DocumentError(f"no mark {id!r}; list_marks shows the marks there are")


def _changed(name: str, args: dict) -> None:
    """Marks are not part of the model, so these commands are not edits of it: only the open windows hear."""
    from openswx import session as S
    APP.bump(name, args, True, origin=getattr(S._TL, "origin", "agent"))


def _picture(data: str | None) -> bytes | None:
    if not data:
        return None
    if len(data) > MAX_PICTURE * 4 // 3 + 100:
        raise DocumentError("the mark's picture is too large")
    try:
        png = base64.b64decode(data.removeprefix("data:image/png;base64,"), validate=True)
    except (binascii.Error, ValueError):
        png = b""
    if not png.startswith(PNG):
        raise DocumentError("the mark's picture must be a PNG (base64)")
    return png


def _keep(doc, ids: list[str], infos: list[dict], what: str) -> list[dict]:
    by_id = {i["id"]: i for i in infos}
    out = []
    for id in list(dict.fromkeys(ids))[:MAX_ITEMS]:
        info = by_id.get(id)
        if info is None:
            raise DocumentError(f"unknown {what} {id!r}")
        out.append({"id": id, "revision": doc.revision, **{k: info[k] for k in ("name", "type", "point") if k in info}})
    return out


def _now(doc, item: dict, infos: list[dict]) -> dict:
    """A marked face or edge as the model is now: its current id, or found=False when it can no longer be told."""
    out = {k: item[k] for k in ("name", "type") if k in item}
    if item["revision"] == doc.revision:
        return {"id": item["id"], **out, "found": True}
    hits = [i for i in infos if i.get("name") == item["name"]] if "name" in item else []
    if not hits:
        return {**out, "found": False}
    p = item.get("point")
    if len(hits) > 1 and p:  # (a name two edges share: the one nearest to where it was)
        hits.sort(key=lambda i: sum((a - b) ** 2 for a, b in zip(i.get("point") or p, p)))
    return {"id": hits[0]["id"], **out, "found": True}


def _describe(doc, m: dict, topo: dict) -> dict:
    return {"id": m["id"], "note": m["note"], "done": m["done"], **({"reply": m["reply"]} if m["reply"] else {}),
            "faces": [_now(doc, f, topo["faces"]) for f in m["faces"]],
            "edges": [_now(doc, e, topo["edges"]) for e in m["edges"]],
            "point": m["point"], "loop": m["loop"], "model_changed_since": m["revision"] != doc.revision,
            "has_picture": m["png"] is not None, "created": m["created"]}


@command(mutates=False, category="marks", mcp=False)
def add_mark(note: str, faces: list[str] | None = None, edges: list[str] | None = None, point: Vec3 | None = None,
             loop: list[Vec3] | None = None, picture: str | None = None) -> dict:
    """Mark for Agent (the window's own command): keep a spot the user circled, with a note saying what to change
    there. faces / edges: ids inside the loop; point: its middle on the model (mm); loop: the drawn outline as 3D
    points; picture: the view with the loop drawn on it, a base64 PNG. Agents read marks with list_marks."""
    doc = APP.active_doc
    note = note.strip()
    if not note:
        raise DocumentError("say what to change at the mark")
    marks = _marks(doc)
    if len(marks) >= MAX_MARKS:
        raise DocumentError(f"there are already {MAX_MARKS} marks; delete some first")
    topo = doc.topology()
    doc._mark_count = getattr(doc, "_mark_count", 0) + 1
    m = {"id": f"M{doc._mark_count}", "note": note[:2000], "faces": _keep(doc, faces or [], topo["faces"], "face"),
         "edges": _keep(doc, edges or [], topo["edges"], "edge"), "point": point, "loop": (loop or [])[:400],
         "png": _picture(picture), "done": False, "reply": "", "revision": doc.revision, "created": time.time()}
    marks.append(m)
    _changed("add_mark", {"id": m["id"], "note": m["note"]})
    return {"mark": _describe(doc, m, topo)}


@command(mutates=False, category="marks")
def list_marks(id: str | None = None, include_done: bool = False) -> dict:
    """The spots the user circled on the model in the openswx window, each with a note saying what to change there.
    Call it when the user says "here", "this", "the bit I circled" or "my mark". Each mark has its note, the faces
    and edges inside the loop (the most enclosed first; current ids and persistent names, ready to pass to fillet,
    hole, create_sketch and so on; found=false: an edit has removed it), and `point`, the middle of the spot on the
    model (mm). id (e.g. 'M1'): only that mark, with the picture: the view as the user saw it, their loop in orange.
    The picture is from then; model_changed_since says whether the model was edited after. When you have made the
    change, call resolve_mark. include_done: also the marks already dealt with."""
    doc = APP.active_doc
    marks = [_find(doc, id)] if id else [m for m in _marks(doc) if include_done or not m["done"]]
    topo = doc.topology() if marks else {}
    out = {"document": doc.name, "marks": [_describe(doc, m, topo) for m in marks]}
    if id:
        out["png_base64"] = base64.b64encode(marks[0]["png"]).decode() if marks[0]["png"] else None
    return out


@command(mutates=False, category="marks")
def resolve_mark(id: str, reply: str = "", done: bool = True) -> dict:
    """Tell the user a mark is dealt with: it is ticked off in the window, with `reply` (one or two sentences on what
    you changed, or why you did not) under their note. done=False opens it again, or leaves it open with a question
    in `reply`. Changes nothing in the model."""
    doc = APP.active_doc
    m = _find(doc, id)
    m["done"], m["reply"] = bool(done), reply.strip()[:2000]
    _changed("resolve_mark", {"id": id, "reply": m["reply"], "done": m["done"]})
    return {"id": id, "done": m["done"], "reply": m["reply"]}


@command(mutates=False, category="marks", mcp=False)
def delete_mark(id: str | None = None) -> dict:
    """Remove a mark (the window's own command), or with no id every mark that is done."""
    doc = APP.active_doc
    marks = _marks(doc)
    gone = [_find(doc, id)] if id else [m for m in marks if m["done"]]
    doc.marks = [m for m in marks if m not in gone]
    _changed("delete_mark", {"id": id})
    return {"deleted": [m["id"] for m in gone]}


@command(mutates=False, category="query", mcp=False)
def show_marks() -> dict:
    """The marks as the window draws them: note, state, reply, spot and outline, without looking up the faces and
    edges again (list_marks does that for agents)."""
    return {"marks": [{k: m[k] for k in ("id", "note", "done", "reply", "point", "loop")} for m in _marks(APP.active_doc)]}
