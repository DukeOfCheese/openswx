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

`finish` is the end of a move, once the server has acknowledged every document: the open assemblies whose files
leave reopen as the cloud assemblies, then, with the command lock held once for them all, each file that leaves is
looked at again and goes to the system trash only when it still has the bytes the move read, no open document has it
as its file, and no assembly the person was not shown started using it. A file that fails a check is kept (the rest
still go) and the move stays a failed move naming it; moving the same assemblies again finishes it from the record
(`move`), checking again what is still there. `move` is the whole move: plan, send, finish.

From before the first document is sent until the trash step is done, the move claims its files and its id
(`transfer._BUSY`, `transfer._ACTIVE`), so no other move takes them meanwhile.

The command lock is taken only to read an open part (or switch it over to the cloud part), to switch tabs, and for
the trash step; every request to the server is made with it let go.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import time
import uuid
from pathlib import Path

from openswx.core import inserted, integrals
from openswx.core.document import DocumentError, PartDocument
from openswx.core.sources import edited, whole
from openswx.files import asmplan, transfer
from openswx.files.asmplan import Left, Outside, Plan, Source, Top
from openswx.files.transfer import Progress, TransferResult
from openswx.system import insertask, shares
from openswx.system.shareask import shown

IN_THE_CLOUD = "in the Cloud; the move stopped before the end, so its local file stays: move it again to finish"


class Stopped(DocumentError):
    """The move stopped before every document was acknowledged by the server (its record says why)."""


class Unanswered(DocumentError):
    """Files changed since they were copied to the Cloud, and nobody said yet whether to use the cloud document or
    upload the file: `changed` lists them ([{path, name, kind, doc_id}], as `asmplan.listing` does)."""

    def __init__(self, changed: list[dict]):
        super().__init__("say for each changed file whether to use the cloud part or upload it (changed_files): "
                         + ", ".join(c["path"] for c in changed))
        self.changed = changed


def _whose(s: Source) -> tuple[str, ...]:
    """Which part `s` is, for what the user gave for it (shares.whose): the open part or the file it was read from; a copy
    that an assembly keeps is that assembly's, also when it names a file."""
    if s.whose:
        return s.whose
    if s.origin in ("file", "outside") and s.path is not None:
        return (shares.of_file(s.path),)
    return (f"copy:{s.holder}:{s.path or s.name}",)


def _sent(plan: Plan) -> dict:
    """What an earlier attempt that stopped put in the Cloud (its record's `map`)."""
    from openswx.files import cloud as cloud_mod
    rec = transfer.open_move(cloud_mod.root().host, plan.tops)
    return {"map": rec["map"] if rec is not None else {}}


def not_chosen(plan: Plan) -> list[Outside]:
    """The files to ask about (`Plan.outside`) that `plan` takes along and that the user did not choose on this computer for the
    assembly that has them. One that is in the Cloud already, by `reuse` or by an earlier attempt, is none."""
    if not plan.outside:
        return []
    sent, gave, new = _sent(plan), shares.remembered(), []
    for u in plan.outside:
        s = plan.sources[u.source]
        if s.reuse is None and _doc_id(sent, s) is None and gave.isdisjoint(u.keys):
            new.append(u)
    return new


def leave_out(plan: Plan, left: Left) -> bool:
    """Once the user has answered (insertask.check went on): what they still did not choose is what to go without, added to
    `left`. Whether there is any, so that the plan is to be made again."""
    new = [u for u in not_chosen(plan) if u.key not in left]
    for u in new:
        left.setdefault(u.key, {})[u.component] = u
    return bool(new)


def not_in_files(plan: Plan, doc) -> list[str]:
    """What to say when files were left out (`Plan.without`) and the open assembly `doc`, which went into the Cloud, showed a
    shape of theirs that the file of the assembly on this computer does not have (command lock held)."""
    out: dict[str, set[str]] = {}
    for key, name in plan.without:
        s = plan.sources.get(key)
        if s is not None and s.path is not None:
            out.setdefault(os.path.normcase(str(s.path)), set()).add(name)
    said, todo, seen = [], [(doc, getattr(doc, "path", None))] if out else [], set()
    met: dict = {}
    while todo:
        asm, file = todo.pop(0)
        path = shares.real(file, asm) if file else None
        if path is None or os.path.normcase(str(path)) in seen:
            continue
        seen.add(os.path.normcase(str(path)))
        comps, live = [c for c in asm._all_components() if c.ref is None], getattr(asm, "live_docs", None)
        if wanted := out.get(os.path.normcase(str(path))):
            try:
                kept = _copies(asmplan._read(path)[1])
            except asmplan._Unreadable:
                kept = {}
            lacks = [shown(c.name) for c in comps if c.name in wanted and _lacks(c, live, kept.get(c.name), met)]
            if lacks:
                names = lacks if len(lacks) <= 5 else [*lacks[:5], f"{len(lacks) - 5} more"]
                names = " and ".join(filter(None, [", ".join(names[:-1]), names[-1]]))
                said.append(f"The assembly file on this computer, {shown(path.name)}, does not have the "
                            f"shape{'s' if len(lacks) > 1 else ''} that {names} showed either.")
        todo += [(d, whole(c.source.file, c.source.base)) for c in comps if getattr(d := c.shown_doc(live), "kind", "part") == "assembly"]
    return said


def _copies(data) -> dict[str, dict]:
    """The copies that the stored assembly `data` has, by the component's name."""
    comps = data.get("components") if isinstance(data, dict) else None
    return {c["name"]: c.get("part") for c in (comps if isinstance(comps, list) else ()) if isinstance(c, dict) and isinstance(c.get("name"), str)}


def _lacks(c, live, stored, met: dict) -> bool:
    """Whether component `c` of an open assembly shows a shape that its `stored` copy does not have. met: what this said of
    each part and copy, for one call of `not_in_files` (each copy is built once, however many components have it)."""
    d, kept = c.shown_doc(live), _copies(stored)
    if d is None:
        return False  # (its part cannot be read: it shows no shape. The plan of the move has said so)
    if getattr(d, "kind", "part") == "assembly":
        return any(_lacks(x, getattr(d, "live_docs", None), kept.get(x.name), met) for x in d._all_components() if x.ref is None)
    if d.body is None or not integrals.area(d.body):
        return False  # (it shows none)
    key = id(d), asmplan._copy_key(stored)
    if key not in met:
        met[key] = d, _copy_lacks(d, c.source.current(live), stored)  # (`d` is kept, so that its id stays its own)
    return met[key][1]


def _copy_lacks(d, now: dict, stored) -> bool:
    """Whether the open part `d` (`now`: as stored) shows a shape that the copy `stored` does not have. False when that is not
    known: a file that the copy needs cannot be read for this request."""
    if not asmplan._can_be_used(stored):
        return True
    if all(now.get(k) == stored.get(k) for k in {*now, *stored} - {"name", "journal"}):
        return False
    other = PartDocument()
    try:
        other.load_dict(stored)
    except (DocumentError, ValueError, KeyError, TypeError):
        return True
    states = [other.state.get(f["name"], {}) for f in other.features if inserted.inserted(f)]
    if any(st.get("error") or st.get("warning") for st in states):  # (a warning: a file that is used by that file)
        return False
    return other.body is None or not _same_shape(d.body, other.body)


def _same_shape(a, b) -> bool:
    """Whether two bodies have the same extent, area, volume, centre and moments, to 1e-6 of their size."""
    def extent(s) -> list[float]:
        box = s.bounding_box()
        return [*box.min, *box.max]
    size, one, two = max(map(abs, extent(a))), integrals.of(a), integrals.of(b)
    return (all(abs(x - y) <= 1e-6 * size for x, y in zip(extent(a), extent(b)))
            and abs(one.area - two.area) <= 1e-6 * size ** 2 and abs(one.volume - two.volume) <= 1e-6 * size ** 3
            and abs(one.first - two.first).max() <= 1e-6 * size ** 4 and abs(one.second - two.second).max() <= 1e-6 * size ** 5)


def _component_uses(plan: Plan, leaving) -> list[dict]:
    sent = _sent(plan)
    out = []
    for u in not_chosen(plan):
        if u.stored is not None and _doc_of(sent, asmplan.left_key(u)) is not None:
            continue  # (an earlier attempt went without it, and put the copy in the Cloud)
        copy = "none" if u.stored is None else "same" if asmplan.alike(plan.sources[u.source].data, u.stored) else "other"
        out.append({"path": str(u.path), "name": u.name, "key": u.key, "kind": "component", "copy": copy,
                    "leaves": u.source in leaving and asmplan.leaves_as(u.path, plan.sources[u.source].link) == u.path,  # (not when only a link goes)
                    "used": f"{shown(u.component)} in {shown(plan.sources[u.holder].name)}"})
    return out


def files_to_ask(plan: Plan, leaving=()) -> list[dict]:
    """The files that `plan` would take into the Cloud and the user did not give on this computer: component files
    (`not_chosen`), and files of inserted parts (inserted.not_given). leaving: the keys of the sources whose file goes to the
    recycle bin. A part that is there already, by
    `reuse` or by an earlier attempt, is not looked at."""
    from openswx.session import APP
    sent = _sent(plan)
    out = _component_uses(plan, leaving)
    for s in plan.sources.values():
        if s.kind == "assembly" or s.reuse is not None or _doc_id(sent, s) is not None:
            continue
        doc = None
        if s.origin in ("file", "outside") and s.path is not None:
            with APP.lock:
                doc = transfer._open_part(s.path)
                if doc is not None:
                    out += transfer._cc().files_to_ask(doc)
        if doc is None:
            asks = inserted.not_given(s.data, s.name, _whose(s))
            if asks and s.instead is not None:  # (what the file itself would take along was asked about with it)
                gone = {u["path"] for u in inserted.not_given(s.data, s.name, (shares.of_file(s.instead),)) if u["key"] in insertask.out()}
                asks = [u for u in asks if u["path"] not in gone]
            out += asks
    return out


def goes(plan: Plan, kind: str, target: str, *, name: str | None = None, folder: bool = False, loose=(), leaving=()) -> dict | None:
    """What `plan` takes into the Cloud, for the question about an agent's request (insertask.going): the assemblies asked for first.
    Not what is there already, nor the copies used for files that the user left out. loose: the other parts of a folder that go."""
    from openswx.session import by_agent
    new = [s for s in reversed(plan.order()) if s.reuse is None and s.why != asmplan.WHY_LEFT_OUT]
    at = {s.key: s.path if s.origin in ("file", "outside") else s.screen for s in new}
    rows = [(at[s.key], _label(s), *(() if at[s.key] else ((_data_sha(s), None),))) for s in new] + [(p, p.name) for p in loose]
    first = plan.sources.get(plan.tops[0]) if plan.tops else None
    return insertask.going(kind, name or (_label(first) if first is not None else ""), rows, target=target, folder=folder, leaving=leaving,
                           **(transfer.place(target) if by_agent() else {}))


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
    claim = _Claim()
    try:
        return _send(plan, target_key, keep_local=keep_local, result=result, on_progress=on_progress, claim=claim)
    finally:
        claim.release()


class _Claim:
    """What a running move claims (`transfer._BUSY`: its files; `transfer._ACTIVE`: its record's id), so no other move
    takes them meanwhile. `release` lets go of exactly what it took, never another move's claim."""

    def __init__(self):
        self.paths: set[str] = set()
        self.ids: set[str] = set()

    def take(self, order: list[Source], move: dict | None, first: Source | None, result: TransferResult) -> None:
        """Claim the files of `order` and the id of `move` (when there is a record), all or nothing. When another
        move holds one of them, Stopped is raised after adding an item per document, and nothing is claimed or
        written (the record, if any, is the running move's)."""
        paths = {str(s.path) for s in order if s.origin in ("file", "outside") and s.path is not None}
        with transfer._MU:
            busy = next((s for s in order if s.origin in ("file", "outside") and s.path is not None
                         and str(s.path) in transfer._BUSY and str(s.path) not in self.paths), None)
            if busy is None and move is not None and move["id"] in transfer._ACTIVE and move["id"] not in self.ids:
                busy = first or (order[0] if order else None)  # (the same move, running now)
            if busy is None:
                new = paths - transfer._BUSY
                transfer._BUSY.update(new)
                self.paths |= new
                if move is not None:
                    self.take_id(move["id"])
        if busy is not None:
            why = f"{_label(busy)} is being moved already"
            _stopped_items(result, order, {}, busy, why)
            raise Stopped(why)

    def take_id(self, move_id: str) -> None:
        with transfer._MU:
            if move_id not in transfer._ACTIVE:
                transfer._ACTIVE.add(move_id)
                self.ids.add(move_id)

    def release(self) -> None:
        with transfer._MU:
            transfer._BUSY.difference_update(self.paths)
            transfer._ACTIVE.difference_update(self.ids)
        self.paths, self.ids = set(), set()


def _send(plan: Plan, target_key: str, *, keep_local: bool, result: TransferResult, on_progress: Progress | None,
          claim: _Claim) -> dict:
    """What `send` does, with the files and the move's id claimed in `claim` (let go of by the caller)."""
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
    move = transfer.open_move(server, plan.tops)
    first = plan.sources[plan.tops[0]] if plan.tops else None
    claim.take(order, move, first, result)
    if move is None:
        move = {"id": uuid.uuid4().hex, "kind": "asm-move", "tops": list(plan.tops), "map": {}, "user": transfer._me()}
        claim.take_id(move["id"])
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
            said: list[str] = []
            _send_one(s, docs.get(s.key), move, amap, server, project, pid, where, keep_local, said)
            result.said += [f"{s.doc_name or s.name}: {t}" for t in said]
        current = None
        result.said += [text for _, text in plan.said]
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
    """The move's `map` entry for a source: the document it became, and whether its local file stays; for a file
    that leaves, its path (resolved) and the path as named, so a retry can finish the move from the record."""
    kept = keep_local or s.origin != "file" or (s.reuse is not None and s.reuse.changed)
    e = {"doc_id": doc_id, "kind": s.kind, "seq": seq, "origin": s.origin, "sha": s.sha, "kept": kept, "via": via}
    if not kept and s.path is not None:
        e.update(path=str(s.path), link=str(s.link if s.link is not None else s.path))
    return e


def _send_one(s: Source, rec: dict | None, move: dict, amap: dict, server: str, project: dict, pid: str, where: str,
              keep_local: bool, said: list[str]) -> None:
    """One source made a cloud document (or adopted from an earlier attempt); its record and the move's `map`
    written as it goes. DocumentError when it cannot be."""
    from openswx.session import APP
    cc = transfer._cc()
    remove: frozenset[str] = frozenset()
    if rec is not None and not _usable(rec, s, pid):
        remove, rec = frozenset({rec["id"]}) if isinstance(rec, dict) and isinstance(rec.get("id"), str) \
            else frozenset(), None
    if rec is not None:
        # (a hash that is not 64 lowercase hex is a damaged record's: it counts for none, and nothing is adopted)
        sound = all(k not in rec or transfer.is_hash(rec[k]) for k in ("content_sha", "data_sha"))
        found = sound and rec.get("content_sha") is not None and isinstance(rec.get("name"), str)
        doc_id = (rec.get("doc_id") or (transfer._find_made(server, rec) if found else None)) if sound else None
        if doc_id and transfer._exists(doc_id) and _sent_as_now(s, rec, amap):
            if rec.get("sha") != s.sha:
                raise DocumentError(
                    f"{_label(s)} changed after it was put in the Cloud as {rec.get('name')!r}, so the move stopped "
                    f"and nothing went to the trash: delete that cloud {s.kind} to move this file again, or open "
                    f"both to compare")
            rec = {**rec, "doc_id": doc_id, "state": "created"}
            amap[s.key] = _entry(s, doc_id, 0, "new", keep_local)
            transfer._put_many(server, [rec, move])
            return
        # (nothing of it in the Cloud, or not as it is now: it is made again, its record started afresh)
        rec = {k: v for k, v in rec.items() if k not in ("content_sha", "data_sha", "doc_id")}
        amap.pop(s.key, None)
    if rec is None:
        rec = {"id": uuid.uuid4().hex, "kind": "asm-doc", "move": move["id"], "source": s.key, "user": transfer._me()}
    rec.update(doc_kind=s.kind, name=s.doc_name or s.name, target=where, project_id=pid, folder_id=_fid(where),
               state="started", sha=s.sha, started=time.time())
    fid = rec["folder_id"]

    def before(content: dict) -> None:
        rec["content_sha"] = transfer.content_sha(content, s.kind)
        if _on_screen(s):
            rec["data_sha"] = _data_sha(s)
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
            insertask.still(s.path, doc)
    if doc is not None and s.origin == "file" and not keep_local:  # (the open part becomes the cloud part)
        _, c = cc.share_part(doc, project, name=rec["name"], folder_id=fid, before_create=before, on_created=created,
                             said=said)
        with APP.lock:
            if c is not None and any(d is doc for d in APP.documents.values()):
                doc.path = None  # (its file leaves at the end of the move: it is saved by the server now)
                doc.dirty = False
                APP.version += 1
        return
    with APP.lock:  # (an open part is read between commands; no request is made while it is held)
        if s.origin in ("file", "outside") and s.path is not None:
            insertask.still(s.path, doc)
        if doc is not None:
            content, sink = cc.part_content(doc, said)
            whose = shares.whose(doc)
        elif s.origin in ("file", "outside") and s.path is not None:
            content, sink = transfer._file_content(s.path, said)
            whose = _whose(s)
        else:
            content, sink = _copy_content(s, said)
            whose = _whose(s)
    before(content)
    created(cc.create_document(project["id"], rec["name"], content, sink, fid, server, whose=whose))


def _on_screen(s: Source) -> bool:
    """Whether `s` is sent as it is on screen, not as its file is (a top with unsaved changes): its file's hash then
    says nothing about it."""
    return s.origin in ("file", "outside") and s.sha is None


def _data_sha(s: Source) -> str:
    """A hash of everything source `s` holds (`content_sha` leaves out what a document's sameness does not need)."""
    return hashlib.sha256(json.dumps(s.data, sort_keys=True, separators=(",", ":"),
                                     default=str).encode("utf-8")).hexdigest()


def _sent_as_now(s: Source, rec: dict, amap: dict) -> bool:
    """Whether what an earlier attempt sent for `s` is what `s` holds now. Only a source sent as it is on screen is
    compared, by its record's `data_sha` and `content_sha` (its components' documents); any other is judged by its
    file's hash."""
    if not _on_screen(s):
        return True
    if s.kind != "assembly" or not transfer.is_hash(rec.get("data_sha")) or rec["data_sha"] != _data_sha(s) \
            or not transfer.is_hash(rec.get("content_sha")):
        return False
    try:
        content, _ = _assembly_content(s, amap)
    except DocumentError:
        return False
    return transfer.content_sha(content, s.kind) == rec["content_sha"]


def _copy_content(s: Source, said: list[str]) -> tuple[dict, dict[str, bytes]]:
    """A part made from the copy an assembly keeps, as a cloud document's first state (checked, migrated)."""
    from openswx.collab import blobs, doc as client
    sink: dict[str, bytes] = {}
    data = inserted.with_shapes(transfer._checked_part(s.data, s.name), said, _whose(s))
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


# ------------------------------------------------------------------------------------------------- the end

CHANGED = ("it changed while it was being moved (opened or saved meanwhile), so the local file was kept; the cloud "
           "{kind} {name!r} holds it as it was when the move began")
USED = ("the assembly {user} started using it while it was being moved, so the local file was kept; the cloud {kind} "
        "{name!r} holds it as well")
NOT_TRASHED = "it is in the Cloud, but the local file could not be put in the trash: {exc}"
UNREAD = "it is in the Cloud, but the local file could not be read to check it, so it was kept: {exc}"
NOT_MADE = "it is not known to be in the Cloud, so the local file was kept"
CLOUD_CHOSEN = ("it changed since it was copied to the Cloud, and you chose the cloud part, so the local file was "
                "kept")
EDITED = ("it was changed while it was being moved, so it stays open here and its file was kept; the cloud assembly "
          "{name!r} holds it as it was when the move began")
NOT_OPENED = ("it is in the Cloud, but it could not be opened from there ({why}), so it stays open here and its file "
              "was kept")
RELINKED = "it is in the Cloud, but {link} no longer leads to this file, so the local file was kept"
REOPEN = ("moved", "top", "none")


def _doc_id(rec: dict, s: Source) -> str | None:
    """The document a source became, from the move's `map` (a server id, else None)."""
    return _doc_of(rec, s.key)


def _doc_of(rec: dict, key: str) -> str | None:
    amap = rec.get("map")
    e = amap.get(key) if isinstance(amap, dict) else None
    doc_id = e.get("doc_id") if isinstance(e, dict) else None
    return doc_id if isinstance(doc_id, str) and transfer._cc()._ID.fullmatch(doc_id) else None


def _local_tab(s: Source):
    """The open local assembly whose file is the file of source `s` (command lock held), or None (always for an
    assembly with no file: that one is found only by its document, `_top_tab`)."""
    from openswx.collab import doc as client
    if s.path is None:
        return None
    d = transfer._open_doc(s.path, kind="assembly")
    return d if d is not None and client.client_for(d) is None else None


def _tab_name(doc) -> str | None:
    from openswx.session import APP
    return next((n for n, d in APP.documents.items() if d is doc), None)


def _put_in_place(local_name: str, cloud_name: str, make_active: bool, before: str | None) -> None:
    """The local tab `local_name` closed and the cloud tab `cloud_name` put where it was (command lock held), with
    the local tab's name when it only took a " (2)" because the local tab had it; active when the local tab was. The
    documents' dict stays the same object (an open assembly shows its parts from it)."""
    from openswx.session import APP, takes_place
    docs = APP.documents
    cloud = docs[cloud_name]
    takes_place(cloud, docs[local_name])
    name = local_name if cloud_name.startswith(local_name + " (") else cloud_name
    items = [((name, cloud) if n == local_name else (n, d)) for n, d in docs.items() if n != cloud_name]
    docs.clear()
    docs.update(items)
    cloud.name = name
    if make_active:
        APP.active = name
    elif before in docs:
        APP.active = before
    elif APP.active not in docs:
        APP.active = name
    APP.version += 1


def _reopen(plan: Plan, rec: dict, which: str, keep_local: bool, top: Top | None = None) -> dict[str, str]:
    """Step 1 of `finish`: the open local assemblies reopened as their cloud assemblies. The reasons a file is kept,
    by source key. With "top" and `top.doc`, only that very document is replaced, and only while it still holds
    `top.data` (what was sent); without `top.doc`, only an open assembly whose file is the top's, unchanged."""
    from openswx.collab import doc as client
    from openswx.session import APP
    kept: dict[str, str] = {}
    if which == "top":
        first = plan.sources.get(plan.tops[0]) if plan.tops else None
        wanted = [first] if first is not None else []
    elif which == "moved" and not keep_local:
        wanted = [s for s in plan.leaving() if s.kind == "assembly"]
    else:
        wanted = []
    for s in wanted:
        doc_id = _doc_id(rec, s)
        if doc_id is None:
            continue
        with APP.lock:
            local = _top_tab(top) if which == "top" and top is not None and top.doc is not None else _local_tab(s)
            before = APP.active
        if local is None:
            continue
        try:
            transfer._cc().open_cloud_document(doc_id)  # (waits for the server with the command lock let go)
        except (DocumentError, OSError, ValueError) as exc:
            kept[s.key] = NOT_OPENED.format(why=exc)
            continue
        with APP.lock:
            c = client.CLIENTS.get(doc_id)
            cloud_name = _tab_name(c.doc) if c is not None else None
            local_name = _tab_name(local)
            if cloud_name is None or local_name is None:
                continue  # (closed meanwhile: whichever is still open stays; the file is looked at in step 2)
            changed = (not _holds(local, top.data) if which == "top" and top is not None and top.doc is not None
                      else edited(local))  # ("top": unsaved edits went, as on screen; later ones did not)
            if changed:
                kept[s.key] = EDITED.format(name=s.doc_name or s.name)
                if APP.active == cloud_name and before in APP.documents:
                    APP.active = before
                continue
            _put_in_place(local_name, cloud_name, before == local_name, before)
    return kept


def _top_tab(top: Top):
    """The open local assembly `top` was read from, while it is still open and still local (command lock held)."""
    from openswx.collab import doc as client
    from openswx.session import APP
    d = top.doc
    if any(x is d for x in APP.documents.values()) and client.client_for(d) is None:
        return d
    return None


def _holds(doc, data) -> bool:
    """Whether the open assembly `doc` still holds `data` (what was sent from it), command lock held."""
    try:
        return doc.to_dict() == data
    except Exception:  # noqa: BLE001 (a document that cannot be read now: not known to hold it)
        return False


def _check_and_trash(plan: Plan, rec: dict, accepted: list[Path], since: float | None,
                     kept: dict[str, str], accepted_cut=frozenset()) -> list[Path]:
    """Step 2 of `finish`, with the command lock held once for every file: each file that leaves is looked at again
    and goes to the trash only if it may (see `finish`); the reason each other one is kept is added to `kept`.
    Returns the files trashed."""
    from openswx.session import APP, unlocked
    users = [*accepted, *plan.assembly_paths()]
    when = math.inf if since is None else since  # (no check before the move: only the open assemblies count)
    scan = transfer.Scan([], True)
    if since is not None:
        with unlocked():  # (the disk is read with the command lock let go, just before it is taken)
            scan = transfer.written_since(since)
    written = scan[0]
    trashed: list[Path] = []
    seen: set = set()
    with APP.lock:  # (between commands: nothing opens or saves a file while it is checked and trashed)
        for s in plan.leaving():
            if s.key in kept or s.path is None:
                continue
            name = s.doc_name or s.name
            if _doc_id(rec, s) is None:
                kept[s.key] = NOT_MADE
                continue
            same = {os.path.normcase(str(s.path)), transfer._file_key(s.path)} - {None}
            if same & seen:
                continue  # (one file named two ways: trashed once)
            seen |= same
            try:
                now = transfer._sha_file(s.path)
            except FileNotFoundError:
                continue  # (gone already: nothing to keep)
            except OSError as exc:
                kept[s.key] = UNREAD.format(exc=exc)
                continue
            if now != s.sha or transfer._open_doc(s.path) is not None:
                kept[s.key] = CHANGED.format(kind=s.kind, name=name)
                continue
            unknown: list[Path] = []
            user = transfer.used_since(s.path, when, users, written, unknown)
            if user is not None:
                kept[s.key] = USED.format(user=user.name, kind=s.kind, name=name)
                continue
            why = transfer.kept_reason(scan, unknown, accepted_cut) if since is not None else None
            if why is not None:
                kept[s.key] = why
                continue
            link = s.link if s.link is not None else s.path
            if not _same_path(_resolved(link), s.path):  # (a folder link retargeted meanwhile: another file there)
                kept[s.key] = RELINKED.format(link=link)
                continue
            try:
                transfer.trash(link)
            except FileNotFoundError:
                continue  # (gone already: what the move wanted)
            except OSError as exc:
                kept[s.key] = NOT_TRASHED.format(exc=exc)
                continue
            trashed.append(s.path)
    return trashed


def finish(plan: Plan, rec: dict, *, keep_local: bool, reopen: str, accepted: list[Path], since: float | None,
           result: TransferResult, top: Top | None = None, accepted_cut=frozenset()) -> None:
    """The end of a move whose every document the server has acknowledged (`rec`: its `asm-move` record, state
    "created"):

    1. reopen ("moved": every open assembly of the plan whose file leaves; "top": the first assembly asked for, as
       collab_enable does; "none"): each opens as its cloud assembly, with the command lock let go, and its local
       tab closes, the cloud tab taking its place (active when it was). A local tab with unsaved changes stays
       open, and so does one whose cloud assembly could not be opened; their files are kept. With "top" and
       `top.doc` (collab_enable), that document's tab is replaced even with unsaved changes (they were sent, as on
       screen), but only while it still holds `top.data`: one changed while the move ran keeps its tab (as above);
       its file is untouched.
    2. unless keep_local, with the command lock held once for them all: each file that leaves goes to the system
       trash only when it still has the SHA-256 the move read, no open document has it as its file, and no
       assembly the person was not shown (not in `accepted`, not one of the move's own) started using it since
       `since`, and every assembly saved since could be looked at (transfer.kept_reason: what cut the check before
       the move short, `accepted_cut`, chosen anyway, no longer keeps a file); otherwise it is kept. Trashed files
       leave Recent.
    3. nothing kept: the move is done, its document records folded into its `map`. Something kept: the move stays
       a failed move (state "created", `error` naming the first file kept and why); moving the same assemblies
       again finishes it.

    An item per document is added to `result`: "ok" with its document's id (its file went, or it had none to go,
    or it stays on a copy), "failed" with the reason its file was kept."""
    from openswx.files import cloud as cloud_mod
    from openswx.system import recent
    if reopen not in REOPEN:
        raise ValueError(f"reopen is one of {', '.join(REOPEN)}")
    kept = _reopen(plan, rec, reopen, keep_local, top)
    trashed = [] if keep_local else _check_and_trash(plan, rec, accepted, since, kept, accepted_cut)
    for p in trashed:
        recent.remove(path=str(p))
    for s in plan.order():
        source = s.path if s.path is not None else s.key
        doc_id = _doc_id(rec, s)
        if s.key in kept:
            result.add(s.name, source, "failed", kept[s.key], doc_id=doc_id)
        elif s.reuse is not None and s.reuse.changed and s.reuse.answer == "cloud" and not keep_local:
            result.add(s.name, source, "ok", CLOUD_CHOSEN, doc_id=doc_id)
        else:
            result.add(s.name, source, "ok", doc_id=doc_id)
    server = cloud_mod.root().host
    rec = {k: v for k, v in rec.items() if k not in ("error", "failed_at")}
    first = next((s for s in plan.order() if s.key in kept), None)
    if first is not None:
        rec.update(state="created", error=f"{_label(first)}: {kept[first.key]}", failed_at=time.time())
        transfer._put(server, rec)
        return
    docs = frozenset(r["id"] for r in transfer.records(server)
                     if r.get("kind") == "asm-doc" and r.get("move") == rec["id"] and isinstance(r.get("id"), str))
    rec.update(state="done")
    transfer._put_many(server, [rec], docs)


# ------------------------------------------------------------------------------------------------- the whole move


def _top_keys(tops: list[Top]) -> list[str] | None:
    """The plan keys of the assemblies asked for, found without opening them (None when one has no file)."""
    keys = []
    for t in tops:
        if t.path is None:
            return None
        try:
            keys.append("file:" + os.path.normcase(str(Path(t.path).resolve())))
        except (OSError, RuntimeError, ValueError):
            return None
    return keys


def _left_to_finish(server: str, tops: list[Top]) -> dict | None:
    """This account's move of the same assemblies whose every document is in the Cloud but that did not finish (a
    file was kept, or openswx stopped before the trash), else None."""
    keys = _top_keys(tops)
    rec = transfer.open_move(server, keys) if keys else None
    return rec if rec is not None and rec.get("state") == "created" else None


def _inside(p: Path, folders: list[Path]) -> bool:
    return any(p == f or p.is_relative_to(f) for f in folders)


def _resolved(p) -> Path | None:
    try:
        return Path(p).resolve()
    except (OSError, RuntimeError, ValueError):
        return None


def _same_path(a: Path | None, b: Path | None) -> bool:
    return a is not None and b is not None and os.path.normcase(str(a)) == os.path.normcase(str(b))


RECORD_INCOMPLETE = ("the record of this move is incomplete ({what}), so no local file went to the trash: dismiss "
                     "this failed move in Sync issues, then move the files again")
RECORD_WORKSPACE = ("{name} is outside the agent workspace, so no local file went to the trash: the person can move "
                    "the same assemblies again to finish it")
RECORD_GONE = ("the cloud {kind} {name!r} is no longer in the Cloud, so no local file went to the trash: dismiss this "
               "failed move in Sync issues, then move the files again")
RECORD_UNASKED = ("the server could not be asked whether this move's documents are still in the Cloud ({exc}), so no "
                  "local file went to the trash: move the same assemblies again once connected")


def _plan_of(rec: dict, within: Path | None) -> tuple[Plan, str | None]:
    """The plan of a move left to finish, from its record, and what makes it unusable (None when nothing does). The
    record is read from disk, so it is trusted only when whole and sound: every top and every document of its
    `plan` has a `map` entry with a server document id and a kind; and an entry whose file leaves has a
    well-formed SHA-256, an absolute path that is the file's own key, of an openswx file of the entry's kind, in a
    Local root, and a path as named (what is trashed) that leads to that same file; for an agent, both are in its
    workspace. Anything less: the record is not used, and nothing goes to the trash."""
    plan_rows, tops, amap = rec.get("plan"), rec.get("tops"), rec.get("map")
    empty = Plan([], {}, {})
    if not isinstance(plan_rows, list) or not plan_rows or not isinstance(tops, list) or not tops \
            or not isinstance(amap, dict):
        return empty, RECORD_INCOMPLETE.format(what="it lists no documents")
    names: dict[str, str] = {}
    for row in plan_rows:
        if not isinstance(row, dict) or not isinstance(row.get("key"), str) or not isinstance(row.get("name"), str):
            return empty, RECORD_INCOMPLETE.format(what="a document of it is not written down soundly")
        names[row["key"]] = row["name"]
    roots = [r for r in (_resolved(x.root) for x in transfer._local_roots().values()) if r is not None]
    ws = _resolved(within) if within is not None else None
    ident = transfer._cc()._ID
    sources: dict[str, Source] = {}
    for k in [*names, *(t for t in tops if t not in names)]:
        name = names.get(k) or (k.rsplit("\\", 1)[-1].rsplit("/", 1)[-1] if isinstance(k, str) else "?")
        e = amap.get(k) if isinstance(k, str) else None
        doc_id = e.get("doc_id") if isinstance(e, dict) else None
        if not isinstance(doc_id, str) or not ident.fullmatch(doc_id) or e.get("kind") not in ("part", "assembly"):
            return empty, RECORD_INCOMPLETE.format(what=f"no cloud document is written down for {name}")
        kind = e["kind"]
        path = link = None
        if e.get("origin") == "file" and e.get("kept") is not True:
            sha, path_text, link_text = e.get("sha"), e.get("path"), e.get("link")
            sound = (e.get("kept") is False and isinstance(sha, str) and transfer._SHA.fullmatch(sha) is not None
                     and isinstance(path_text, str) and isinstance(link_text, str)
                     and "\0" not in path_text + link_text)
            p = Path(path_text) if sound else None
            q = Path(link_text) if sound else None
            sound = sound and (p.is_absolute() and q.is_absolute() and k == "file:" + os.path.normcase(str(p))
                               and _same_path(_resolved(q), _resolved(p))
                               and asmplan._SUFFIX.get(p.suffix.lower()) == kind and _inside(p, roots))
            if not sound:
                return empty, RECORD_INCOMPLETE.format(what=f"the file of {name} is not written down soundly")
            if within is not None and not (ws is not None and _inside(p, [ws]) and _inside(q, [ws])):
                return empty, RECORD_WORKSPACE.format(name=p.name)
            path, link = p, q
        sources[k] = Source(k, kind, name, "file" if path is not None else "copy", path, link, None, {},
                            e.get("sha") if path is not None else None, None, 0, [], doc_name=name)
    return Plan(list(tops), sources, {}), None


def _still_there(plan: Plan, rec: dict) -> str | None:
    """Asks the server (each request lets go of the command lock) whether every document whose file would leave,
    and every top, is still in the Cloud: why the record may not be used, or None."""
    wanted = [*plan.leaving(), *(plan.sources[t] for t in plan.tops)]
    asked: set[str] = set()
    for s in wanted:
        doc_id = _doc_id(rec, s)
        if doc_id is None or doc_id in asked:
            continue
        asked.add(doc_id)
        try:
            there = transfer._exists(doc_id)
        except (DocumentError, OSError) as exc:
            return RECORD_UNASKED.format(exc=exc)
        if not there:
            return RECORD_GONE.format(kind=s.kind, name=s.doc_name or s.name)
    return None


def _not_used(plan: Plan, rec: dict, why: str, result: TransferResult) -> None:
    """A record that may not be used to finish its move: nothing is trashed, every document is listed as failed
    with `why`, and the move stays a failed move saying it."""
    from openswx.files import cloud as cloud_mod
    sources = list(plan.order()) or [Source(rec.get("source") or rec["id"], "assembly", rec.get("name") or "?",
                                            "copy", None, None, None, {}, None, None, 0, [])]
    for s in sources:
        result.add(s.name, s.path if s.path is not None else s.key, "failed", why, doc_id=_doc_id(rec, s))
    transfer._put(cloud_mod.root().host, {**rec, "state": "created", "error": why, "failed_at": time.time()})


def plan_move(tops: list[Top], target_key: str, *, within: Path | None, anchor, answers: dict[str, str],
              left: Left | None = None, chosen=()) -> Plan:
    """The plan of moving `tops` into the Cloud project or folder `target_key` (`asmplan.plan_for`, in that
    project's organisation, the Local roots as roots), made with the command lock let go: what the move will make,
    to show first. Changed files not answered stay in it (`asmplan.listing` lists them). left: the files to go without,
    chosen: the folders that the user moves as a whole (asmplan.gather). Offline, or a target that is not a project or folder: raises."""
    from openswx.files import cloud as cloud_mod
    from openswx.session import unlocked
    cloud = cloud_mod.root()
    with unlocked():
        kind, ident = cloud_mod._parse(target_key)
        if kind not in ("project", "folder"):
            raise ValueError("assemblies move into a Cloud project or folder")
        pid = ident if kind == "project" else cloud._project_of_folder(ident)
        org, _ = cloud._project(pid)
        roots = [Path(r.root) for r in transfer._local_roots().values()]
        return asmplan.plan_for(tops, cloud, org.get("id"), roots=roots, within=within, anchor=anchor,
                                answers=answers, left=left, chosen=chosen)


def move(tops: list[Top], target_key: str, *, keep_local: bool, answers: dict[str, str], within: Path | None,
         anchor: Path | None, accepted: list[Path], since: float | None, reopen: str, on_progress: Progress | None,
         result: TransferResult, accepted_cut=frozenset(), left: Left | None = None, expected: set[str] | None = None,
         chosen=()) -> Plan | None:
    """Move (keep_local: copy) local assemblies, with everything they use, into the Cloud project or folder
    `target_key`: the plan (`asmplan.plan_for`, with the command lock let go), then `send`, then `finish` (reopen,
    the checked trash, the record). Returns the plan, or None when the move stopped before every document was in
    the Cloud (`Stopped`: the items say what was made; nothing is trashed).

    A move (not a copy) of the same assemblies into the same target whose documents are all in the Cloud already (a
    file was kept, or openswx stopped before the end) is finished from its record: nothing is read or sent again,
    the server is asked that every document whose file would leave (and every top) is still there, and what may
    still go goes. Such a copy is planned and sent again instead, each document of it still as it is now adopted
    (what is on screen may have changed since). A record that is incomplete, unsound, outside an agent's workspace,
    or whose documents are gone or cannot be asked about, is not used: nothing is trashed and the move stays failed, saying
    why. Such a move into another target, or of the other kind, is dismissed and a new move starts.

    Files that changed since they were copied to the Cloud must each be answered in `answers` ({path: "cloud" or
    "upload"}); otherwise `Unanswered` (a DocumentError), before anything is sent. anchor: as for
    `asmplan.plan_for` (AT_FIRST_TOP: below the first top's folder). left: the files that it was already decided to go
    without (`leave_out`); any other file that the user did not choose is asked about here. chosen: as for `plan_move`. expected: the files that the
    caller's plan reads (Plan.files): with another one, which came up since, nothing is sent (DocumentError). accepted, since, reopen, accepted_cut: as for
    `finish`."""
    from openswx.files import cloud as cloud_mod
    from openswx.session import unlocked
    if reopen not in REOPEN:
        raise ValueError(f"reopen is one of {', '.join(REOPEN)}")
    cloud = cloud_mod.root()
    problem = None
    with unlocked():  # (the disk is read, and the server asked, with the command lock let go)
        rec = _left_to_finish(cloud.host, tops)
        if rec is not None and (rec.get("target") != target_key or rec.get("keep_local") is not keep_local):
            transfer.drop(cloud.host, rec["id"])  # (asked for something else now: a new move, its own documents)
            rec = None
        if rec is not None and keep_local:
            # a copy is never finished from its record: what is on screen may have changed since (the reason its tab
            # was kept), so it is planned and sent again; `send` adopts each document of it still as it is now
            rec = None
        if rec is None:
            left = dict(left or {})
            while True:
                plan = plan_move(tops, target_key, within=within, anchor=anchor, answers=answers, left=left, chosen=chosen)
                changed = asmplan._changed(plan)
                if changed:
                    raise Unanswered(changed)
                if expected is not None and (more := plan.files() - expected):
                    name = next(s.path.name for s in plan.sources.values() if s.path is not None and os.path.normcase(str(s.path)) in more)
                    raise DocumentError(f"{shown(name)} came up while the move began, so nothing was sent: do it again")
                asks = files_to_ask(plan, () if keep_local else {s.key for s in plan.leaving()})
                share = goes(plan, "share", target_key) if reopen == "top" else None  # (else files_move and files_copy asked)
                if asks or share:
                    insertask.check(asks, without=True, project=transfer.project_name(target_key), goes=share)
                if not leave_out(plan, left):
                    break
            for s in plan.order():  # (what was read of them is in the plan; the parts are looked at as they are sent)
                if s.kind == "assembly" and s.path is not None and s.reuse is None:
                    insertask.still(s.path)
        else:
            plan, problem = _plan_of(rec, within)
            problem = problem or _still_there(plan, rec)
    if rec is not None and problem is not None:
        _not_used(plan, rec, problem, result)
        return None
    claim = _Claim()
    try:  # (the files and the move are claimed from before the first send until the trash step is done)
        if rec is None:
            rec = _send(plan, target_key, keep_local=keep_local, result=result, on_progress=on_progress,
                        claim=claim)
        else:
            first = plan.sources.get(plan.tops[0]) if plan.tops else None
            claim.take(plan.order(), rec, first, result)
        finish(plan, rec, keep_local=keep_local, reopen=reopen, accepted=accepted, since=since, result=result,
               top=tops[0] if tops else None, accepted_cut=accepted_cut)
        return plan
    except Stopped:
        return None
    finally:
        claim.release()
