"""Sending an assembly move's plan to the Cloud: every document it needs, made bottom-up, each written down first.

`send` makes the plan's cloud folders (parents first), then each source in `Plan.order()`: the parts, then the
subassemblies (the deepest first), then the assemblies asked for. An assembly is sent with each component pinned to
the document its source became (`asmform.cloud_form`), so a document is only ever made after everything it uses.

Every step is written down in `transfers.json` (transfer.py): the move's `asm-move` record before anything is sent,
each document's `asm-doc` record before its document is sent (with a hash of the content), and the document's id as
soon as the server answers. A move that stops (the server refused, the connection dropped, the job was cancelled,
openswx stopped) can be sent again: a retry finds the same `asm-move` record (`transfer.open_move`), adopts each
document an earlier attempt made (by the id written down, else by looking for it with the content hash,
`transfer._find_made`), and makes only the rest. No document is made twice.

Nothing goes to the trash here: the end of a move (re-checking and trashing the files that leave) comes after.

The command lock is taken only to read an open part (or switch it over to the cloud part); every request to the
server is made with it let go.
"""

from __future__ import annotations

import time
import uuid
from pathlib import Path

from openswx.core.document import DocumentError
from openswx.files import transfer
from openswx.files.asmplan import Plan, Source
from openswx.files.transfer import Progress, TransferResult

IN_THE_CLOUD = "in the Cloud; the move stopped before the end, so its local file stays: move it again to finish"


class Stopped(DocumentError):
    """The move stopped before every document was acknowledged by the server (its record says why)."""


def _label(s: Source) -> str:
    """How a source is named in messages: its file's name, else its own name."""
    return s.path.name if s.path is not None else s.name


def _folder_of(name: str) -> Path:
    """The Local root a cloud folder named after a root stands for (found by its name), else just the name."""
    for r in transfer._local_roots().values():
        try:
            real = Path(r.root).resolve()
        except OSError:
            continue
        if (real.name or "Local") == name:
            return real
    return Path(name)


def _fid(where: str) -> str | None:
    return None if where.startswith("project:") else where.split(":", 1)[1]


def _usable(rec, s: Source, pid: str) -> bool:
    """Whether an `asm-doc` record read back from disk can be trusted for source `s` (anything else is taken for no
    record): its document id (when there) a server id, its kind the source's, in this project, its folder id (when
    there) a server id, its start a number."""
    ident = transfer._cc()._ID
    if not isinstance(rec, dict) or not isinstance(rec.get("id"), str):
        return False
    doc_id, fid, started = rec.get("doc_id"), rec.get("folder_id"), rec.get("started")
    return ((doc_id is None or (isinstance(doc_id, str) and ident.fullmatch(doc_id) is not None))
            and rec.get("doc_kind") == s.kind and rec.get("project_id") == pid
            and (fid is None or (isinstance(fid, str) and ident.fullmatch(fid) is not None))
            and isinstance(started, (int, float)) and not isinstance(started, bool))


def send(plan: Plan, target_key: str, *, keep_local: bool, result: TransferResult,
         on_progress: Progress | None = None) -> dict:
    """Send `plan` into the Cloud project or folder `target_key`, bottom-up (see the module's description). Returns
    the move's `asm-move` record, state "created": every document is in the Cloud, and nothing is trashed yet.

    A target that cannot be used (offline, a viewer's project, not a folder, a folder deleted since) raises before
    anything is written. Once the move has started, anything that stops it raises `Stopped` after writing the
    reason in the move's record (`error`, `failed_at`: a failed move, retried by sending the same tops again) and
    adding an item per document to `result`: each document already in the Cloud, the one that failed, and the rest
    not sent. keep_local: a copy (an open part stays the local one)."""
    from openswx.files import cloud as cloud_mod
    cloud = cloud_mod.root()
    kind, ident = cloud_mod._parse(target_key)
    if kind not in ("project", "folder"):
        raise ValueError("assemblies move into a Cloud project or folder")
    target = cloud.stat(target_key)
    if "create" not in target.can:
        raise DocumentError(f"your role in {target.name} does not allow adding documents to it")
    pid = ident if kind == "project" else cloud._project_of_folder(ident)
    _, project = cloud._project(pid)
    server = cloud.host
    # (asked of the server, not the saved listing: offline, nothing starts; a folder deleted since is refused)
    folders = cloud._answer(cloud._request("GET", f"/api/projects/{pid}/folders", "moving into the Cloud"),
                            "moving into the Cloud")
    if kind == "folder" and ident not in {f.get("id") for f in folders or [] if isinstance(f, dict)}:
        raise FileNotFoundError(f"no folder {ident} that you can see")

    order = plan.order()
    paths = [str(s.path) for s in order if s.origin in ("file", "outside") and s.path is not None]
    move = transfer.open_move(server, plan.tops)
    first = plan.sources[plan.tops[0]] if plan.tops else None
    with transfer._MU:
        busy = next((s for s in order if s.origin in ("file", "outside") and str(s.path) in transfer._BUSY), None)
        if busy is None and move is not None and move["id"] in transfer._ACTIVE:  # (the same move, running now)
            busy = first
        if busy is None:
            transfer._BUSY.update(paths)
            if move is not None:
                transfer._ACTIVE.add(move["id"])
    if busy is not None:  # (nothing is written: the record, if any, is the running move's)
        why = f"{_label(busy)} is being moved already"
        _stopped_items(result, order, {}, busy, why)
        raise Stopped(why)
    if move is None:
        move = {"id": uuid.uuid4().hex, "kind": "asm-move", "tops": list(plan.tops), "map": {}, "user": transfer._me()}
        with transfer._MU:
            transfer._ACTIVE.add(move["id"])
    move = {k: v for k, v in move.items() if k not in ("error", "failed_at")}
    move.update(source=str(first.path) if first is not None and first.path is not None else "",
                name=(first.doc_name or first.name) if first is not None else "",
                target=target_key, project_id=pid, state="started", keep_local=keep_local, started=time.time(),
                plan=[{"key": s.key, "name": s.doc_name or s.name, "kind": s.kind} for s in order])
    sound_id = transfer._cc()._ID  # (what an earlier attempt wrote down is read back from disk: trusted only when sound)
    amap: dict[str, dict] = {k: e for k, e in move["map"].items() if isinstance(e, dict)
                             and isinstance(e.get("doc_id"), str) and sound_id.fullmatch(e["doc_id"])}
    move["map"] = amap
    current: Source | None = None
    try:
        transfer._put(server, move)  # (written down before anything is sent)
        made_folders = _make_folders(plan, cloud, server, target_key, pid, result, on_progress, len(order))
        docs = transfer.move_docs(server, move["id"])
        total = len(plan.folders) + len(order)
        for i, s in enumerate(order):
            current = s
            if not transfer._report(result, on_progress, (len(plan.folders) + i) / total if total else 1.0,
                                    f"Sending {s.doc_name or s.name}"):
                raise Stopped(transfer.CANCELLED)
            where = made_folders.get(s.folder, target_key) if s.folder else target_key
            if s.reuse is not None:
                amap[s.key] = _entry(s, s.reuse.doc_id, s.reuse.seq, "reused", keep_local)
                transfer._put(server, move)
                continue
            _send_one(s, docs.get(s.key), move, amap, server, project, pid, where, keep_local)
        current = None
        move.update(state="created")
        transfer._put(server, move)
        return move
    except (DocumentError, OSError, ValueError) as exc:
        why = str(exc)
        move.update(error=why, failed_at=time.time())
        try:
            transfer._put(server, move)
        except (OSError, DocumentError):
            transfer.log.exception("could not write down the failed move of %s", move.get("name"))
        _stopped_items(result, order, amap, current, why)
        if isinstance(exc, Stopped):
            raise
        raise Stopped(why) from exc
    finally:
        with transfer._MU:
            transfer._BUSY.difference_update(paths)
            transfer._ACTIVE.discard(move["id"])


def _stopped_items(result: TransferResult, order: list[Source], amap: dict, failed: Source | None,
                   why: str) -> None:
    """The items of a move that stopped: what is in the Cloud, the one that failed, the rest not sent."""
    stop = (failed.doc_name or failed.name) if failed is not None else None
    for s in order:
        source = s.path if s.path is not None else s.key
        if s is failed:
            result.add(s.name, source, "failed", why)
        elif s.key in amap:
            result.add(s.name, source, "failed", IN_THE_CLOUD, doc_id=amap[s.key].get("doc_id"))
        else:
            result.add(s.name, source, "failed", f"not sent: the move stopped at {stop}" if stop else
                       f"not sent: {why}")


def _make_folders(plan: Plan, cloud, server: str, target_key: str, pid: str, result: TransferResult,
                  on_progress: Progress | None, documents: int) -> dict[tuple[str, ...], str]:
    """The plan's cloud folders, each after its parent (the one an earlier move of it made, else a new one): their
    keys by path."""
    made: dict[tuple[str, ...], str] = {}
    total = len(plan.folders) + documents
    for i, (path, local) in enumerate(plan.folders.items()):
        if not transfer._report(result, on_progress, i / total if total else 1.0, f"Making the folder {path[-1]}"):
            raise Stopped(transfer.CANCELLED)
        parent = made[path[:-1]] if len(path) > 1 else target_key
        folder = local if local is not None else _folder_of(path[-1])
        made[path] = transfer._cloud_folder(cloud, server, folder, parent, pid)
    return made


def _entry(s: Source, doc_id: str, seq: int, via: str, keep_local: bool) -> dict:
    """The move's `map` entry for a source: the document it became, and whether its local file stays."""
    kept = keep_local or s.origin != "file" or (s.reuse is not None and s.reuse.changed)
    return {"doc_id": doc_id, "kind": s.kind, "seq": seq, "origin": s.origin, "sha": s.sha, "kept": kept, "via": via}


def _send_one(s: Source, rec: dict | None, move: dict, amap: dict, server: str, project: dict, pid: str, where: str,
              keep_local: bool) -> None:
    """One source made a cloud document (or adopted from an earlier attempt); its record and the move's `map`
    written as it goes. DocumentError when it cannot be."""
    from openswx.session import APP
    cc = transfer._cc()
    remove: frozenset[str] = frozenset()
    if rec is not None and not _usable(rec, s, pid):
        remove, rec = frozenset({rec["id"]}) if isinstance(rec, dict) and isinstance(rec.get("id"), str) \
            else frozenset(), None
    if rec is not None:
        found = rec.get("content_sha") is not None and isinstance(rec.get("name"), str)
        doc_id = rec.get("doc_id") or (transfer._find_made(server, rec) if found else None)
        if doc_id and transfer._exists(doc_id):
            if rec.get("sha") != s.sha:
                raise DocumentError(
                    f"{_label(s)} changed after it was put in the Cloud as {rec.get('name')!r}, so the move stopped "
                    f"and nothing went to the trash: delete that cloud {s.kind} to move this file again, or open "
                    f"both to compare")
            rec = {**rec, "doc_id": doc_id, "state": "created"}
            amap[s.key] = _entry(s, doc_id, 0, "new", keep_local)
            transfer._put_many(server, [rec, move])
            return
        # (nothing of it in the Cloud: it is made again, its record started afresh)
        rec = {k: v for k, v in rec.items() if k not in ("content_sha", "doc_id")}
    if rec is None:
        rec = {"id": uuid.uuid4().hex, "kind": "asm-doc", "move": move["id"], "source": s.key, "user": transfer._me()}
    rec.update(doc_kind=s.kind, name=s.doc_name or s.name, target=where, project_id=pid, folder_id=_fid(where),
               state="started", sha=s.sha, started=time.time())
    fid = rec["folder_id"]

    def before(content: dict) -> None:
        rec["content_sha"] = transfer.content_sha(content, s.kind)
        transfer._put_many(server, [rec], remove)  # (written down before it is sent)

    def created(info: dict) -> None:
        seq = info.get("seq")
        rec.update(doc_id=info["id"], state="created")
        amap[s.key] = _entry(s, info["id"], seq if isinstance(seq, int) and not isinstance(seq, bool) else 0, "new",
                             keep_local)
        transfer._put_many(server, [rec, move])

    if s.kind == "assembly":
        content, sink = _assembly_content(s, amap)
        before(content)
        created(cc.create_document(project["id"], rec["name"], content, sink, fid, server, kind="assembly"))
        return
    doc = None
    if s.origin in ("file", "outside") and s.path is not None:
        with APP.lock:
            doc = transfer._open_part(s.path)
    if doc is not None and s.origin == "file" and not keep_local:  # (the open part becomes the cloud part)
        _, c = cc.share_part(doc, project, name=rec["name"], folder_id=fid, before_create=before, on_created=created)
        with APP.lock:
            if c is not None and any(d is doc for d in APP.documents.values()):
                doc.path = None  # (its file leaves at the end of the move: it is saved by the server now)
                doc.dirty = False
                APP.version += 1
        return
    with APP.lock:  # (an open part is read between commands; no request is made while it is held)
        if doc is not None:
            content, sink = cc.part_content(doc)
        elif s.origin in ("file", "outside") and s.path is not None:
            content, sink = transfer._file_content(s.path)
        else:
            content, sink = _copy_content(s)
    before(content)
    created(cc.create_document(project["id"], rec["name"], content, sink, fid, server))


def _copy_content(s: Source) -> tuple[dict, dict[str, bytes]]:
    """A part made from the copy an assembly keeps, as a cloud document's first state (checked, migrated)."""
    from openswx.collab import blobs, doc as client
    sink: dict[str, bytes] = {}
    data = transfer._checked_part(s.data, s.name)
    return client.plain(blobs.externalize(data, sink)), sink


def _assembly_content(s: Source, amap: dict) -> tuple[dict, dict[str, bytes]]:
    """An assembly's cloud form, each component pinned to what its source became (an instance follows its seed, as
    `uses` says), as a cloud document's first state."""
    from openswx.collab import asmform, blobs, doc as client

    def ref_of(i: int, component: dict) -> dict:
        e = amap[s.uses[i]]
        return {"document": e["doc_id"], "seq": e["seq"]}

    try:
        form = asmform.cloud_form(s.data, ref_of)
    except (KeyError, IndexError) as exc:  # (a component whose source was not made: never sent half-pinned)
        raise DocumentError(f"{_label(s)}: a component's document was not made, so it was not sent") from exc
    sink: dict[str, bytes] = {}
    return client.plain(blobs.externalize(form, sink)), sink
