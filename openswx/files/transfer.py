"""Moving parts from Local into the Cloud, and copying cloud parts out to Local.

Local -> Cloud is a move. For each part: its content is uploaded (with its imported bodies, as collab_enable
does), the document is created in the target folder, and only once the server has answered with the document
does the local file go to the system trash (never deleted outright). A part open in openswx stays open and
becomes the cloud part; it goes as it is on screen, edits not saved to its file included, and closing it with
"Don't save" while it is being sent does not take those edits back out of the cloud part. A folder goes in with
its structure (its folders made first, then its assemblies, then its parts, one by one); what is not an openswx
part or assembly (SOLIDWORKS assemblies, other files) is skipped, listed, and left where it is, and so is the
folder that still holds it. The openswx assemblies (.oswasm) among what is moved go together, with every part
and subassembly they use, as one assembly move (asmmove.py), each part once. `keep_local` (Copy to Cloud
instead) uploads the same way and keeps the local file, and an open part stays the local one.

Cloud -> Local is a copy: the part's current content (the open part when it is open here, else the server's, else,
offline, what its store on this computer holds) is written as an .oswprt with its imported bodies put back. A cloud
assembly is copied by asmcopy.py: a folder of its own with one file per document state. A cloud folder copies with
its structure. A name already taken gets " (2)", " (3)"...

Every move is written down before anything is sent (`transfers.json`, beside the signed-in server's stores:
transfer id, source file, target folder, the document's id once the server gave it, state, failure and when). The
protocol has no idempotency key for creating a document, so a retry finds what an earlier attempt made from that
record: with the document's id (the server answered), it checks the document still exists (GET) and goes on from
there (the trash); without one (the answer was lost, or openswx stopped while waiting), it looks in the target
folder for a document of the same name made by this account since the transfer began whose first state (content at
seq 0) has the same features as the content sent (a hash of them is in the record), and adopts it; only when there
is none is the part created again. A local file changed since its content reached the Cloud is never trashed. A
record that did not finish (failed, or cut short by openswx stopping) is a failed move (`failed()`), an entry
of the Sync issues list (collab/issues.py reads them from here); a retry that succeeds clears it, and so does
dismissing it there (`drop`).

Network calls go through commands_collab._server, which lets go of the command lock; the command lock is taken
only to read an open part or switch it over.

transfers.json is read and written back under a lock file beside it (`_file_lock`), so two openswx processes
sharing a home do not lose each other's records. A damaged transfers.json is set aside (`.corrupt-<time>`) before
fresh records are written. A cancelled job (files_move, files_copy with start_job) stops between files and
finishes with what it did, the rest listed as skipped.

An assembly move (plan C) moves local assemblies into the Cloud together with the parts they use. It has two more
kinds of record. An `asm-move` is the whole move: the assemblies asked for (`tops`), what will be made (`plan`),
and, as each document is made, what became of each source file (`map`). An `asm-doc` is one document of it, written
down before that document is sent, so a retry can find it again. They are kept apart from the part records:
finished `asm-move` records are limited by KEEP_ASSEMBLY_MOVES, and neither kind counts toward KEEP_DONE.
`failed()` lists an `asm-move` as one failed move. `earlier()` says where a source file was last sent.
"""

from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import json
import logging
import math
import os
import re
import stat
import threading
import time
import uuid
from pathlib import Path
from typing import Callable

from openswx.core import inserted
from openswx.core.sources import edited
from openswx.core.document import DocumentError
from openswx.files import Entry
from openswx.files.local import trash
from openswx.system import insertask, shares

log = logging.getLogger(__name__)

PART = ".oswprt"
ASSEMBLY = ".oswasm"
SLDASM_SKIPPED = ("SOLIDWORKS assemblies go into the Cloud once imported: open it, save it as an openswx assembly, "
                  "then move that")
MAX_ASSEMBLIES = 5000  # .oswasm files read by one assembly check, at most
MAX_ASSEMBLY_BYTES = 256 * 2**20  # an .oswasm larger than this is not read by the check
MAX_SCAN = 200_000  # folder entries looked at by one assembly check, at most
KEEP_DONE = 200  # finished part moves and copies remembered (the newest)
KEEP_FOLDERS = 2000  # folder records remembered (the newest)
KEEP_ASSEMBLY_MOVES = 200  # finished assembly moves remembered (the newest)
_ASM = ("asm-move", "asm-doc")  # record kinds of an assembly move
_SHA = re.compile(r"[0-9a-f]{64}")
LOCK_STALE = 10.0  # seconds: a records lock file older than this was left by a process that died
LOCK_WAIT = 15.0  # seconds a write waits for another process's records lock
# what making the lock file raises while another process holds it (elsewhere than on Windows, PermissionError is a
# folder that cannot be written, not a busy lock)
_LOCK_BUSY = (FileExistsError, PermissionError) if os.name == "nt" else (FileExistsError,)
FIND_SLACK = 600.0  # seconds: a document made up to this long before the transfer's start (clocks differ) may be it
CANCELLED = "the job was cancelled before it got to this one"
CAME_LATE = "it came into the folder as the move began, so it stays here: move it again to take it along"
NOT_WITH_ITS_ASSEMBLY = "the assembly that uses it did not go"
LEFT_OUT = "it was left out, so it stays here"
INTERRUPTED = "interrupted: openswx stopped before the move finished; move it again to finish it"

Progress = Callable[[float, str], None]


@dataclasses.dataclass
class Item:
    """One file or folder of a transfer: `state` is "ok", "skipped" or "failed" (with `reason`)."""

    name: str
    source: str  # Local: the file's path; Cloud: its key
    state: str
    reason: str | None = None
    doc_id: str | None = None  # the cloud document (moved in, or copied out)
    path: str | None = None  # the file written (copied out)


@dataclasses.dataclass
class TransferResult:
    items: list[Item] = dataclasses.field(default_factory=list)
    cancelled: bool = False  # (the job was cancelled: the files not reached are skipped)
    said: list[str] = dataclasses.field(default_factory=list)  # (inserted parts that went without their shape)

    @property
    def warning(self) -> str:
        return " ".join(self.said)

    def add(self, name: str, source, state: str, reason: str | None = None, **kw) -> Item:
        it = Item(name, str(source), state, reason, **kw)
        self.items.append(it)
        return it

    def count(self, state: str) -> int:
        return sum(1 for i in self.items if i.state == state)

    def to_dict(self) -> dict:
        out = {"items": [dataclasses.asdict(i) for i in self.items], "ok": self.count("ok"),
               "skipped": self.count("skipped"), "failed": self.count("failed")}
        return {**out, **({"cancelled": True} if self.cancelled else {}), **({"warning": self.warning} if self.said else {})}


def _report(result: TransferResult, on_progress: Progress | None, fraction: float, message: str) -> bool:
    """on_progress(fraction, message); False once the job was cancelled (jobs.progress raises then), so the caller
    stops between files and still returns what it did."""
    if on_progress is None or result.cancelled:
        return not result.cancelled
    from openswx.system.jobs import Cancelled
    try:
        on_progress(fraction, message)
    except Cancelled:
        result.cancelled = True
        return False
    return True


def _done(result: TransferResult, on_progress: Progress | None) -> None:
    """The last progress report. Inside a job, a cancel is answered by this result (jobs.handled_cancel), whenever
    it came: files already moved or copied are never hidden behind a cancelled job."""
    from openswx.system import jobs
    _report(result, on_progress, 1.0, "Done")
    jobs.handled_cancel()


# ------------------------------------------------------------------------------------------- the records

_MU = threading.RLock()
_ACTIVE: set[str] = set()  # transfer ids running in this process
_BUSY: set[str] = set()  # source files being moved in this process


def _reset() -> None:
    """Forget what this process is doing (tests: openswx starting again)."""
    with _MU:
        _ACTIVE.clear()
        _BUSY.clear()


def _cc():
    from openswx.collab import commands_collab
    return commands_collab


def _server_url(server: str | None) -> str | None:
    if server:
        return server
    from openswx.collab import auth
    return auth.server()


def _records_file(server: str | None) -> Path | None:
    from openswx.collab import ids, store
    url = _server_url(server)
    if not url:
        return None
    try:
        return ids.folder() / "docs" / store._safe_host(url) / "transfers.json"
    except ValueError:
        return None


def _rows(d) -> list[dict] | None:
    got = d.get("transfers") if isinstance(d, dict) else None
    return [r for r in got if isinstance(r, dict) and isinstance(r.get("id"), str)] if isinstance(got, list) else None


def _load(server: str | None) -> list[dict]:
    p = _records_file(server)
    if p is None:
        return []
    try:
        return _rows(json.loads(p.read_text(encoding="utf-8"))) or []
    except (OSError, ValueError):
        return []


def _load_to_write(p: Path) -> list[dict]:
    """The records as _put starts from them (its lock held). A file that cannot be read is not taken for an empty
    one: it raises, so nothing is written over records that may be there. A damaged file (not JSON, or not a list
    of records) is set aside as transfers.json.corrupt-<time> first, with a warning, and the records start afresh."""
    try:
        raw = p.read_bytes()
    except FileNotFoundError:
        return []
    try:
        rows = _rows(json.loads(raw.decode("utf-8")))
    except ValueError:
        rows = None
    if rows is not None:
        return rows
    aside = p.with_name(f"{p.name}.corrupt-{int(time.time())}")
    os.replace(p, aside)
    log.warning("the transfer records %s could not be read; kept as %s and started afresh", p, aside.name)
    return []


@contextlib.contextmanager
def _file_lock(p: Path):
    """The records file locked against other openswx processes (one per user is usual; two windows of different
    installs can still share a home): a lock file made with O_EXCL beside it, holding this holder's own token, held
    only while the records are read and written back. On Windows making it can also fail with PermissionError (a
    lock file just removed is still being deleted, or an antivirus has it open): that too means busy. One older
    than LOCK_STALE seconds is left from a process that died and is taken over (`_take_stale`). OSError when
    another process holds it for longer than LOCK_WAIT. Letting go removes the lock file only while it still holds
    this token, and a lock file that cannot be removed is logged, never raised: the records were written."""
    lock = p.with_name(p.name + ".lock")
    token = f"{os.getpid()} {uuid.uuid4().hex}".encode("ascii")
    deadline = time.monotonic() + LOCK_WAIT
    while True:
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            break
        except _LOCK_BUSY as exc:
            # (at once again only after a lock file was there and has gone: a PermissionError with no lock file is
            # a folder that does not let the file be made, and must end at the deadline like any wait)
            if _take_stale(lock) and isinstance(exc, FileExistsError):
                continue
            if time.monotonic() > deadline:
                if isinstance(exc, PermissionError) and not lock.exists():
                    raise OSError(f"the transfer records lock {lock.name} could not be made: {exc}") from exc
                raise OSError(f"the transfer records are in use by another openswx ({lock.name})") from None
            time.sleep(0.02)
    try:
        try:
            os.write(fd, token)
        finally:
            os.close(fd)
        yield
    finally:
        try:
            if lock.read_bytes() == token:  # (never another holder's lock: ours was taken over as stale)
                lock.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            log.warning("the transfer records lock %s could not be removed: %s", lock, exc)


def _take_stale(lock: Path) -> bool:
    """Take over a lock file older than LOCK_STALE (its holder died); True when the caller may try to make its own
    now. Two processes may see the same stale lock: each first renames it to a name of its own, and only the one
    whose rename succeeds goes on. The renamed file is looked at again, as the lock may have been replaced by a
    live holder's between the look and the rename: a fresh one is put back."""
    try:
        if time.time() - lock.stat().st_mtime <= LOCK_STALE:
            return False
    except FileNotFoundError:
        return True  # (gone meanwhile: try again at once)
    except OSError:
        return False  # (being deleted, or held open: busy)
    aside = lock.with_name(f"{lock.name}.stale-{uuid.uuid4().hex}")
    try:
        os.rename(lock, aside)
    except OSError:
        return False  # (another process took it first, or it is held open: busy)
    try:
        if time.time() - aside.stat().st_mtime <= LOCK_STALE:  # (a live holder's: not ours to take)
            try:
                if os.name == "nt":
                    os.rename(aside, lock)  # (never over a lock made meanwhile)
                else:
                    os.link(aside, lock)
            except OSError:
                log.warning("the transfer records lock %s was taken over while in use", lock)
            aside.unlink(missing_ok=True)
            return False
        aside.unlink()
    except OSError:
        pass
    return True


def _put(server: str | None, rec: dict) -> None:
    """Write one record (replacing the one with its id), atomically, with the records file locked (_file_lock).
    Finished moves beyond KEEP_DONE are dropped, the oldest first, and so are folder records beyond KEEP_FOLDERS
    (a folder record lets a retry put parts into the Cloud folder an earlier move made; one dropped makes a retry
    of that folder's move make a new Cloud folder), and finished assembly moves beyond KEEP_ASSEMBLY_MOVES."""
    _put_many(server, [rec])


def _put_many(server: str | None, recs: list[dict], remove: frozenset[str] = frozenset()) -> None:
    """Write several records in one locked, atomic rewrite: each replaces the one with its id, and the records
    whose ids are in `remove` are taken out. The limits of `_put` apply."""
    from openswx.collab import store
    p = _records_file(server)
    if p is None:
        raise DocumentError("not signed in to a collaboration server")
    gone = {r["id"] for r in recs} | set(remove)
    with _MU:
        p.parent.mkdir(parents=True, exist_ok=True)
        with _file_lock(p):
            rows = [r for r in _load_to_write(p) if r.get("id") not in gone]
            now = time.time()
            rows.extend({**r, "time": now} for r in recs)
            done = [r for r in rows if r.get("state") == "done" and r.get("kind") != "folder"
                    and r.get("kind") not in _ASM]
            folders = [r for r in rows if r.get("kind") == "folder"]
            asm = [r for r in rows if r.get("kind") == "asm-move" and r.get("state") == "done"]
            drop = ({id(r) for r in done[:-KEEP_DONE]} | {id(r) for r in folders[:-KEEP_FOLDERS]}
                    | {id(r) for r in asm[:-KEEP_ASSEMBLY_MOVES]})
            rows = [r for r in rows if id(r) not in drop]
            store._write_atomic(p, json.dumps({"transfers": rows}, indent=1).encode("utf-8"))
    from openswx.collab import issues
    issues._bump()  # (a move failed, finished or was dropped: the Sync issues, and the states, follow)


def _me() -> str:
    return _cc()._me()


def records(server: str | None = None) -> list[dict]:
    """Every transfer written down for a server (default: the signed-in one), oldest first."""
    return _load(server)


def _strs(v) -> bool:
    return isinstance(v, list) and all(isinstance(x, str) for x in v)


def _asm_ok(r: dict) -> bool:
    """Whether an `asm-move` record read from disk has the shape the code relies on (anything else is passed
    over, never trusted): `tops` a list of text, `map` a dict and `plan` a list when they are there."""
    return _strs(r.get("tops")) and isinstance(r.get("map", {}), dict) and isinstance(r.get("plan", []), list)


def failed(server: str | None = None) -> list[dict]:
    """The moves of the signed-in account that did not finish and are not running now: failed (`error` says why)
    or cut short by openswx stopping (`error` says so). Each: {id, kind ("move", "copy" or "asm-move"), source (the
    local file), target (the Cloud folder's key), project_id, folder_id, name, doc_id (once the server made it),
    state ("started": not known to be in the Cloud; "created": in the Cloud, the local file not yet trashed),
    error, started, time}. An assembly move is one entry, however many documents it has (its `asm-doc` records are
    not listed). For the Sync issues list (a "move that failed")."""
    me = _me()
    with _MU:
        active = set(_ACTIVE)
    out = []
    for r in _load(server):
        if r.get("kind") not in ("move", "copy", "asm-move") or r.get("state") in ("done", "dropped") \
                or r["id"] in active:
            continue
        if r.get("user") != me or (r["kind"] == "asm-move" and not _asm_ok(r)):
            continue
        out.append({**r, "error": r.get("error") or INTERRUPTED})
    return out


def drop(server: str | None, transfer_id: str) -> bool:
    """Dismiss a failed move (the Sync issues list): its record is marked dropped, so it is no longer a failed
    move and a later move of the file starts afresh. For an assembly move, its document records are marked
    dropped too. The local file and anything made in the Cloud stay as they are. False when no failed move of the
    signed-in account has this id."""
    rec = next((r for r in failed(server) if r["id"] == transfer_id), None)
    if rec is None:
        return False
    rows = _load(server)
    mine = [r for r in rows if r.get("id") == transfer_id]
    if not mine:
        return False
    out = [{**mine[0], "state": "dropped"}]
    if mine[0].get("kind") == "asm-move":
        out += [{**r, "state": "dropped"} for r in rows if r.get("kind") == "asm-doc" and r.get("move") == transfer_id]
    _put_many(server, out)
    return True


def open_move(server: str | None, tops: list[str]) -> dict | None:
    """This account's newest assembly move for the same set of `tops` that has not finished (started or created),
    or None."""
    me = _me()
    want = set(tops)
    for r in reversed(_load(server)):
        if (r.get("kind") == "asm-move" and r.get("user") == me and r.get("state") in ("started", "created")
                and _asm_ok(r) and set(r["tops"]) == want):
            return r
    return None


def move_docs(server: str | None, move_id: str) -> dict[str, dict]:
    """The `asm-doc` records of one assembly move, by source key (the newest of a source wins)."""
    out = {}
    for r in _load(server):
        if r.get("kind") == "asm-doc" and r.get("move") == move_id and isinstance(r.get("source"), str):
            out[r["source"]] = r
    return out


def _earlier_entry(doc_id, kind, via, sha) -> dict | None:
    if not isinstance(doc_id, str) or not _cc()._ID.fullmatch(doc_id):
        return None
    if sha is not None and not (isinstance(sha, str) and _SHA.fullmatch(sha)):
        return None
    return {"doc_id": doc_id, "kind": kind, "via": via, "sha": sha}


def earlier(server: str | None, source: str) -> dict | None:
    """Where this account last sent `source` (a local file's key): the newest finished record for it, a part move
    or copy (state done) or an assembly move's `map` entry. {doc_id, kind ("part" or "assembly"), via ("move": the
    local file went to the trash; "copy": it was kept), sha}. A part move or copy names its file by its resolved path,
    not by its key, so it is found by either: `source`, or "file:" + that path as `os.path.normcase` gives it (how an
    assembly move keys a file). Records whose document id or hash is damaged are passed over."""
    me = _me()
    for r in reversed(_load(server)):
        if r.get("user") != me or r.get("state") != "done":
            continue
        got = None
        named = r.get("source")
        if r.get("kind") in ("move", "copy") and isinstance(named, str) and (
                named == source or "file:" + os.path.normcase(named) == source):
            got = _earlier_entry(r.get("doc_id"), "part", "move" if r["kind"] == "move" else "copy", r.get("sha"))
        elif r.get("kind") == "asm-move" and isinstance(r.get("map"), dict):
            e = r["map"].get(source)
            if isinstance(e, dict) and isinstance(e.get("kind"), str):
                via = "move" if e.get("origin") == "file" and not e.get("kept") else "copy"
                got = _earlier_entry(e.get("doc_id"), e["kind"], via, e.get("sha"))
        if got is not None:
            return got
    return None


def _open_record(server: str | None, source: str) -> dict | None:
    me = _me()
    for r in reversed(_load(server)):
        if (r.get("kind") in ("move", "copy") and r.get("source") == source and r.get("user") == me
                and r.get("state") in ("started", "created")):
            return r
    return None


def _folder_record(server: str | None, source: str, target: str) -> dict | None:
    me = _me()
    for r in reversed(_load(server)):
        if r.get("kind") == "folder" and r.get("source") == source and r.get("target") == target \
                and r.get("user") == me and isinstance(r.get("folder_id"), str):
            return r
    return None


# ------------------------------------------------------------------------------------------- helpers


def _local_roots() -> dict:
    from openswx.files import local
    return {r.id: r for r in local.local_roots()}


def _local(root_id: str):
    roots = _local_roots()
    if root_id not in roots:
        raise DocumentError(f"no Local root {root_id!r}: " + ", ".join(roots))
    return roots[root_id]


def local_entry(root_id: str, key: str) -> Entry:
    """The entry of a Local file or folder (root id, key), as files_list gives it."""
    return _local(root_id).stat(key)


def _sha_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _features_sha(content: dict) -> str:
    feats = content.get("features") if isinstance(content, dict) else None
    return hashlib.sha256(json.dumps(feats or [], sort_keys=True, separators=(",", ":"),
                                     default=str).encode("utf-8")).hexdigest()


def content_sha(content: dict, kind: str) -> str:
    """A hash of what a document holds. A part: its features (`_features_sha`). An assembly: its components, mates
    and features, each item without its own top-level "id" (every gather makes the ids afresh; the refs inside
    stay, so a changed ref is a changed assembly)."""
    if kind != "assembly":
        return _features_sha(content)
    c = content if isinstance(content, dict) else {}
    body = {}
    for k in ("components", "mates", "features"):
        items = c.get(k)
        body[k] = [{a: b for a, b in i.items() if a != "id"} if isinstance(i, dict) else i
                   for i in items] if isinstance(items, list) else []
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":"),
                                     default=str).encode("utf-8")).hexdigest()


def _same(a: Path, b: Path) -> bool:
    """Whether two paths are one file: the same file on disk (whatever the case of the names, on a disk that ignores
    it), else equal names (normcase: Windows ignores case)."""
    try:
        return os.path.samefile(a, b)
    except OSError:
        return os.path.normcase(str(a)) == os.path.normcase(str(b))


def _file_key(p: Path) -> tuple | None:
    try:
        st = os.stat(p)
    except OSError:
        return None
    return (st.st_dev, st.st_ino) if st.st_ino else None


def _open_part(path: Path):
    """The open part whose file is `path` (command lock held), or None."""
    return _open_doc(path, kind="part")


def _open_doc(path: Path, *, kind: str | None = None):
    """The open document of any kind (a part or an assembly; with `kind`, only of that kind) whose file is `path`
    (command lock held), or None."""
    from openswx.session import APP
    for d in list(APP.documents.values()):
        p = getattr(d, "path", None)
        if p and (kind is None or getattr(d, "kind", "part") == kind):
            try:
                if _same(Path(p).resolve(), path):
                    return d
            except OSError:
                continue
    return None


def _file_content(path: Path, said: list[str]) -> tuple[dict, dict[str, bytes]]:
    """A closed .oswprt as a cloud document's first state (read and checked, not rebuilt; its inserted parts are read, see
    commands_collab.part_content)."""
    from openswx.collab import blobs, doc as client
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise DocumentError(f"{path.name} cannot be read as an openswx part: {exc}") from exc
    data = inserted.with_shapes(_checked_part(data, path.name), said, [shares.of_file(path)])
    sink: dict[str, bytes] = {}
    return client.plain(blobs.externalize(data, sink)), sink


def _checked_part(data, name: str) -> dict:
    """`data`, as read from the part file `name`, migrated and checked (not rebuilt). DocumentError when it is not an
    openswx part openswx can read (another format, a newer version, a damaged feature tree)."""
    from openswx.core.document import FORMAT, PartDocument
    from openswx.exchange import migrate
    try:
        if not isinstance(data, dict):
            raise ValueError("not an openswx part")
        data = migrate.migrate(data, FORMAT)
    except (ValueError, migrate.FormatError) as exc:
        raise DocumentError(f"{name} cannot be read as an openswx part: {exc}") from exc
    PartDocument._validate(data)
    return data


def _walk(top: Path) -> tuple[list[Path], list[Path]]:
    """The folders below top (parents before their children) and every file in top's tree, without following
    links to folders and leaving hidden names out."""
    folders, files = [], []
    for dirpath, dirnames, filenames in os.walk(top, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
        here = Path(dirpath)
        folders += [here / d for d in dirnames]
        files += [here / f for f in sorted(filenames) if not f.startswith(".")]
    return folders, files


# ---------------------------------------------------------------------------------------- the assembly check


def assemblies_using(paths: list[Path]) -> list[Path]:
    """The .oswasm files in the Local roots that refer to any of `paths`, as far as the bounded check got (see
    assembly_check, which also says whether it looked at everything)."""
    return assembly_check(paths)[0]


def assembly_check(paths: list[Path]) -> tuple[list[Path], bool]:
    """The .oswasm files in the Local roots that refer to any of `paths` (the same file: by resolved path, or the
    same file on disk): the assemblies that would show those parts as missing if they left; and whether the check
    looked at every assembly. Bounded: Local roots only (links to folders not followed, hidden folders skipped),
    at most MAX_ASSEMBLIES files and MAX_SCAN folder entries, none larger than MAX_ASSEMBLY_BYTES; hitting a bound
    makes the check incomplete (an assembly not looked at may use a part). A file that cannot be read as an
    assembly is skipped (it is not one openswx can open either). A Scan: its `cut` and `unsure` say why it is
    incomplete (incomplete_message)."""
    from openswx.core.assembly import referenced_files
    wanted, keys = set(), set()
    for p in paths:
        shares.remember(p)  # (the user's own file: assemblies that refer to its share are looked at)
        try:
            wanted.add(os.path.normcase(str(Path(p).resolve())))
        except OSError:
            continue
        k = _file_key(Path(p))
        if k is not None:
            keys.add(k)
    if not wanted:
        return Scan([], True)
    out: list[Path] = []
    state = {"complete": True}
    for p in _assembly_files(state):
        try:
            refs = referenced_files(p)
        except (OSError, ValueError, UnicodeDecodeError, RecursionError):
            continue
        if any(os.path.normcase(str(r)) in wanted or (keys and _file_key(r) in keys) for r in refs):
            try:
                out.append(p.resolve())
            except OSError:
                continue
    return Scan(sorted(set(out)), state["complete"], state["cut"], [(p, TOO_BIG) for p in state["oversize"]])


_NAME_SURROGATE = 0x20000000  # (a reparse tag's bit for "this names another file or folder": links, mount points)


def _is_link(path: str) -> bool:
    """Whether `path` is a link to a folder: a symbolic link, or on Windows a junction (a mount point) or another
    reparse point whose tag names another place. Other reparse points are folders like any other: OneDrive's Files
    On-Demand folders are reparse points (a cloud tag) and are walked."""
    if os.path.islink(path):
        return True
    isjunction = getattr(os.path, "isjunction", None)  # (Python 3.12 and later)
    if isjunction is not None and isjunction(path):
        return True
    try:
        tag = getattr(os.lstat(path), "st_reparse_tag", 0)  # (0 off Windows, and for a folder that is no reparse point)
    except OSError:
        return False
    return tag == getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003) or bool(tag & _NAME_SURROGATE)


def _assembly_files(state: dict):
    """The .oswasm files of the Local roots, with the bounds of the assembly check (see assembly_check): links to
    folders (symbolic links and Windows junctions) not followed, hidden folders and files skipped, regular files
    only, at most MAX_SCAN folder entries and MAX_ASSEMBLIES files, none larger than MAX_ASSEMBLY_BYTES (those are
    listed in state["oversize"]). state["complete"] becomes False when a bound or an unreadable folder left a file
    unlooked at; state["cut"] says which (cut_words)."""
    state.setdefault("oversize", [])
    state["whole"] = True  # (False once a bound or an unreadable folder cut the walk short)
    state["cut"] = set()  # (why: cut_words)

    def failed(exc: OSError) -> None:
        state["complete"] = state["whole"] = False  # (a folder that could not be listed: it may hold an assembly)
        state["cut"].add(("folder", str(exc.filename or "")))
    seen_files = scanned = 0
    seen_roots: set[str] = set()
    for root in _local_roots().values():
        top = root.root.resolve()
        if str(top) in seen_roots:
            continue
        seen_roots.add(str(top))
        for dirpath, dirnames, filenames in os.walk(top, followlinks=False, onerror=failed):
            dirnames[:] = [d for d in dirnames if not d.startswith(".") and not _is_link(os.path.join(dirpath, d))]
            scanned += len(dirnames) + len(filenames)
            if scanned > MAX_SCAN:
                log.warning("assembly check stopped after %d entries", MAX_SCAN)
                state["complete"] = state["whole"] = False
                state["cut"].add(("scan", ""))
                return
            for f in filenames:
                if not f.lower().endswith(".oswasm") or f.startswith("."):
                    continue
                seen_files += 1
                if seen_files > MAX_ASSEMBLIES:
                    log.warning("assembly check stopped after %d assemblies", MAX_ASSEMBLIES)
                    state["complete"] = state["whole"] = False
                    state["cut"].add(("assemblies", ""))
                    return
                p = Path(dirpath) / f
                try:
                    st = p.stat()
                    if not stat.S_ISREG(st.st_mode):  # (a pipe or a device named like an assembly: never read)
                        continue
                    if st.st_size > MAX_ASSEMBLY_BYTES:
                        state["complete"] = False  # (not read: it may use a part)
                        state["oversize"].append(p)
                        continue
                except OSError:
                    continue
                yield p


WRITTEN_SLACK = 2.0  # seconds: a file system's clock is coarser than ours (a file saved at `since` may read earlier)
RETRY_AFTER = 0.2  # seconds: a new assembly that cannot be read yet may be half written (a save is not atomic)

NOT_READ, TOO_BIG = "could not be read", "is too big to check"
UNSURE = ("the assembly {name}, saved while it was being moved, {why}, so the local file was kept: it is in the Cloud "
          "as well")
CUT_SHORT = ("the check for assemblies saved while it was being moved was cut short ({what}), so the local file was "
             "kept: it is in the Cloud as well")
NAMED = 3  # (folders or assemblies named in a message; the others counted)


class Scan(tuple):
    """What a walk of the Local roots for assemblies found: the pair (paths, complete), with why it is not complete:
    `cut`, a set of (kind, detail) for what cut the walk short ("folder", its path: it could not be listed;
    "scan": past MAX_SCAN entries; "assemblies": past MAX_ASSEMBLIES files), and `unsure`, (path, NOT_READ or
    TOO_BIG) for each assembly that counted but could not be looked at."""

    cut: frozenset
    unsure: tuple

    def __new__(cls, paths: list[Path], complete: bool, cut=(), unsure=()):
        self = super().__new__(cls, (paths, complete))
        self.cut, self.unsure = frozenset(cut), tuple(unsure)
        return self


def _some(names: list[str]) -> str:
    shown = ", ".join(names[:NAMED])
    return shown if len(names) <= NAMED else f"{shown} and {len(names) - NAMED} more"


def cut_words(cut) -> str:
    """What cut a walk short (Scan.cut), in words."""
    out = []
    folders = sorted(d for k, d in cut if k == "folder")
    if folders:
        out.append(f"the folder{'s' if len(folders) > 1 else ''} {_some(folders)} could not be read")
    if any(k == "assemblies" for k, _ in cut):
        out.append(f"the Local folders hold too many assemblies to check them all, more than {MAX_ASSEMBLIES}")
    if any(k == "scan" for k, _ in cut):
        out.append(f"the Local folders hold too many files and folders to check them all, more than {MAX_SCAN}")
    return "; ".join(out)


def incomplete_message(check: Scan) -> str:
    """Why the assembly check before a move (assembly_check) did not look at every assembly, for the person asked
    to confirm the move."""
    words = [cut_words(check.cut)] if check.cut else []
    big = [Path(p).name for p, _ in check.unsure]
    if big:
        words.append(f"{'the assemblies' if len(big) > 1 else 'the assembly'} {_some(big)} "
                     f"{'are' if len(big) > 1 else 'is'} too big to check")
    why = "; ".join(words) or "the check was cut short"
    return f"not every assembly in the Local folders could be checked ({why}): one not looked at may use these parts"


def kept_reason(scan, unknown=(), accepted_cut=frozenset()) -> str | None:
    """Why a part's local file is kept although no assembly is known to use it, or None: an assembly saved while it
    was being moved could not be looked at (`scan`, written_since: unsure; or `unknown`, from used_since), or the
    check was cut short by something the person was not shown when they chose to move anyway (`accepted_cut`: the
    Scan.cut of the check before the move, which no longer stops the trash)."""
    unsure = [*getattr(scan, "unsure", ()), *((p, NOT_READ) for p in unknown)]
    if unsure:
        p, why = unsure[0]
        return UNSURE.format(name=Path(p).name, why=why)
    new = getattr(scan, "cut", frozenset()) - frozenset(accepted_cut)
    if new:
        return CUT_SHORT.format(what=cut_words(new))
    if not scan[1] and not getattr(scan, "cut", None):  # (incomplete for no reason it gave: kept, when in doubt)
        return CUT_SHORT.format(what="for a reason not known")
    return None


def _recent(p: Path, since: float) -> bool:
    """Whether the file at p was written (or copied or synced in: its change time counts too) at `since` or a
    little before."""
    st = p.stat()
    return max(st.st_mtime, st.st_ctime) >= since - WRITTEN_SLACK


def written_since(since: float) -> tuple[list[Path], bool]:
    """(the .oswasm files in the Local roots written at `since` or a little before that this process did not save
    since then (an entry of assembly.SAVED saved at `since` or later is read by used_since on its own), resolved
    and sorted; whether nothing new could have been missed). Not complete: a new assembly that is too big, one
    that cannot be parsed (after one retry: it may be half written), a folder that could not be listed, or the
    scan's bounds (see _assembly_files). Call it with the command lock free. A Scan: its `cut` and `unsure` say why
    it is not complete (kept_reason)."""
    from openswx.core import assembly as asm
    mine = {os.path.normcase(str(p)) for t, p in list(asm.SAVED) if t >= since}
    state: dict = {}
    out: set[Path] = set()
    unsure: list[tuple[Path, str]] = []
    unreadable: list[Path] = []
    for p in _assembly_files(state):
        try:
            if not _recent(p, since):
                continue
            q = p.resolve()
        except OSError:
            continue
        if os.path.normcase(str(q)) in mine:
            continue
        out.add(q)
        try:
            asm.referenced_files(q)
        except (OSError, ValueError, UnicodeDecodeError, RecursionError):
            unreadable.append(q)
    if unreadable:
        time.sleep(RETRY_AFTER)
        for q in unreadable:
            try:
                asm.referenced_files(q)
            except (OSError, ValueError, UnicodeDecodeError, RecursionError):
                unsure.append((q, NOT_READ))
    for p in state["oversize"]:
        try:
            if _recent(p, since):
                unsure.append((p, TOO_BIG))
        except OSError:
            unsure.append((p, NOT_READ))
    return Scan(sorted(out), not unsure and state["whole"], state["cut"], unsure)


def _same_file(a: Path, b: Path) -> bool:
    if os.path.normcase(str(a)) == os.path.normcase(str(b)):
        return True
    ka = _file_key(a)
    return ka is not None and ka == _file_key(b)


def used_since(part: Path, since: float, accepted=(), written=(), unknown: list | None = None) -> Path | None:
    """An assembly that uses `part` and that the assembly check before the move could not have counted (command
    lock held): one open in this session that refers to the part's file, or one this process saved at `since` or
    later, or one of `written` (see written_since, read with the lock free just before) that refers to the part.
    Assemblies in `accepted` (the ones the person was shown and chose to move anyway) do not count. Its path, or
    None. A file of `written` that cannot be read now (changed since it was scanned, not a regular file, too big)
    is added to `unknown`, when that list is given."""
    from openswx.core import assembly as asm
    from openswx.session import APP
    skip = {os.path.normcase(str(Path(a))) for a in accepted}

    def counted(p) -> bool:
        try:
            return os.path.normcase(str(Path(p).resolve())) in skip
        except OSError:
            return False

    for doc in list(APP.documents.values()):
        if getattr(doc, "kind", "part") != "assembly":
            continue
        base = Path(doc.path).parent if getattr(doc, "path", None) else None
        for c in doc._all_components():
            f = getattr(c, "file", None)
            if not isinstance(f, str) or not f:
                continue
            q = Path(shares.ordinary(f))
            if not q.is_absolute():
                if base is None:
                    continue
                q = base / q
            if not shares.may_read(q, base):
                continue
            try:
                q = q.resolve()
            except OSError:
                continue
            if _same_file(q, part):
                where = Path(doc.path) if getattr(doc, "path", None) else Path(doc.name)
                if not (getattr(doc, "path", None) and counted(doc.path)):
                    return where
    for t, saved in list(asm.SAVED):
        if t < since or counted(saved):
            continue
        try:
            refs = asm.referenced_files(saved)
        except (OSError, ValueError, UnicodeDecodeError, RecursionError):
            continue
        if any(_same_file(r, part) for r in refs):
            return saved
    for w in written:
        if counted(w):
            continue
        try:
            if not Path(w).is_file() or Path(w).stat().st_size > MAX_ASSEMBLY_BYTES:
                raise OSError("not a regular file or too big")  # (never read a FIFO or an oversize file)
            refs = asm.referenced_files(w)
        except (OSError, ValueError, UnicodeDecodeError, RecursionError):
            if unknown is not None:
                unknown.append(Path(w))
            continue
        if any(_same_file(r, part) for r in refs):
            return Path(w)
    return None


def assemblies_in(entries: list[Entry], within: Path | None = None) -> list[Path]:
    """The openswx assemblies (.oswasm) the Local entries are or hold (resolved), as move_in finds them: in a
    folder, not a link to a file outside the Local root, or (`within`, an agent's move) outside that folder."""
    out = []
    for e in entries:
        root = _local(e.root)
        p = root._resolve(e.key)
        if p.is_dir():
            for f in _walk(p)[1]:
                if f.suffix.lower() != ASSEMBLY:
                    continue
                fr = f.resolve()
                if (fr == root._real or fr.is_relative_to(root._real)) and (within is None or fr.is_relative_to(within)):
                    out.append(fr)
        elif p.suffix.lower() == ASSEMBLY:
            out.append(p)
    return out


def _norm(p) -> str:
    return os.path.normcase(str(p))


def _refs(asm: Path, within: Path | None) -> list[Path]:
    """The files the assembly `asm` names (each component's `file`), read without loading it; one outside `within`
    (an agent's move) is taken as written and never resolved, and one on a network share openswx may not look at
    (`shares.may_read`) is left out. None read from a file that cannot be read as an assembly, or larger than
    MAX_ASSEMBLY_BYTES."""
    from openswx.core.assembly import component_file
    try:
        if asm.stat().st_size > MAX_ASSEMBLY_BYTES:
            return []
        data = json.loads(asm.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError, RecursionError):
        return []
    comps = data.get("components") if isinstance(data, dict) else None
    out = []
    for c in comps if isinstance(comps, list) else ():
        q = component_file(c, asm.parent)
        if q is None or not shares.may_read(q, asm.parent):
            continue
        q = Path(os.path.abspath(q))
        if within is None or q.is_relative_to(within):
            try:
                q = q.resolve()
            except (OSError, RuntimeError, ValueError):
                continue
        out.append(q)
    return out


def assembly_tops(paths: list[Path], within: Path | None = None) -> list[Path]:
    """Of the assemblies `paths` (resolved), the ones no other of them uses (as a component's file): the
    assemblies an assembly move asks for, the others going as their subassemblies. Assemblies in a loop that none
    of the tops reaches are tops too (the move then refuses the loop). Reads each assembly's components, without
    the command lock held."""
    keys = [_norm(p) for p in paths]
    known = set(keys)
    uses = {k: {_norm(r) for r in _refs(p, within)} & known - {k} for k, p in zip(keys, paths)}
    used = set().union(*uses.values()) if uses else set()
    tops = [k for k in keys if k not in used]

    def reached(starts: list[str]) -> set[str]:
        seen, todo = set(), list(starts)
        while todo:
            k = todo.pop()
            if k not in seen:
                seen.add(k)
                todo.extend(uses[k])
        return seen

    got = reached(tops)
    for k in keys:
        if k not in got:
            tops.append(k)
            got |= reached([k])
    by_key = dict(zip(keys, paths))
    return [by_key[k] for k in keys if k in set(tops)]


def named_in(entries: list[Entry], within: Path | None = None, ending: str = PART) -> dict[Path, Path]:
    """The files with this ending that the Local entries are or hold and that a move takes (`move_in`): each resolved, with
    the path it has there. One that is there itself and by a link counts as itself."""
    out: dict[Path, Path] = {}
    for e in entries:
        root = _local(e.root)
        p = root._resolve(e.key)
        if not p.is_dir():
            if p.suffix.lower() == ending:
                out[p] = root._item(e.key)
            continue
        for f in _walk(p)[1]:
            real = f.resolve()
            if real.suffix.lower() != ending or not real.is_relative_to(root._real) or (within is not None and not real.is_relative_to(within)):
                continue
            if real not in out or (out[real].is_symlink() and not f.is_symlink()):
                out[real] = f
    return out


def place(target_key: str) -> dict:
    """What the question about an agent's request says of the project that `target_key` is in (insertask.place_in), as the server has it now."""
    from openswx.files import cloud as cloud_mod
    cloud = cloud_mod.root()
    pid = _project_id(cloud, target_key)
    if pid is None:
        return {}
    orgs, fresh = cloud.orgs_around(pid)
    if not (got := insertask.place_in(orgs, pid, fresh)):
        cloud._project(pid)  # (says that it is not there)
    return got


def project_name(target_key: str) -> str | None:
    """The name of the project that `target_key` (a project or folder of the Cloud) is in, for a question."""
    from openswx.files import cloud as cloud_mod
    cloud = cloud_mod.root()
    pid = _project_id(cloud, target_key)
    return cloud._project(pid)[1].get("name") if pid is not None else None


def _project_id(cloud, target_key: str) -> str | None:
    kind, _, ident = str(target_key).partition(":")
    if kind not in ("project", "folder"):
        return None  # (the move says what is wrong)
    return ident if kind == "project" else cloud._project_of_folder(ident)


def files_to_ask(parts: list[Path], within: Path | None = None) -> list[dict]:
    """The files of inserted parts that the part files `parts` would take into the Cloud and the user did not give on this
    computer (inserted.not_given), with an open part as it is on screen. A part that an earlier attempt put there is not
    looked at, nor one outside `within`."""
    from openswx.files import cloud as cloud_mod
    from openswx.session import APP
    server = cloud_mod.root().host
    out = []
    for p in parts:
        rec = _open_record(server, str(p))
        if (rec is not None and rec.get("doc_id")) or (within is not None and not p.is_relative_to(within)):
            continue
        with APP.lock:
            doc = _open_part(p)
            if doc is not None:
                out += _cc().files_to_ask(doc)
        if doc is None:
            try:
                out += inserted.not_given(json.loads(p.read_text(encoding="utf-8")), p.stem, [shares.of_file(p)])
            except (OSError, ValueError):  # (the move says what is wrong with it)
                continue
    return out


# ------------------------------------------------------------------------------------------- moving in


class _Guard:
    """What move_in asks before a part's file goes to the trash: `scan()` reads the disk for assemblies another
    process wrote (command lock not held), then `guard(part, written)` names an assembly that uses the part."""

    def __init__(self, since: float, accepted, accepted_cut=frozenset()) -> None:
        self.since, self.accepted, self.accepted_cut = since, accepted, frozenset(accepted_cut)

    def scan(self) -> Scan:
        return written_since(self.since)

    def __call__(self, part: Path, written=(), unknown: list | None = None) -> Path | None:
        return used_since(part, self.since, self.accepted, written, unknown)


def move_in(entries: list[Entry], cloud_folder_key: str, *, on_progress: Progress | None = None,
            keep_local: bool = False, within: Path | None = None, accepted=(),
            since: float | None = None, changed_files: dict[str, str] | None = None,
            accepted_cut=frozenset(), left=None, expected=None, loose=None) -> TransferResult:
    """Move Local parts, assemblies and folders (entries of a Local root) into a Cloud project or folder (its key):
    each part becomes a cloud document there and its local file goes to the trash once the server has it
    (keep_local: the file stays, and an open part stays the local one). Folders go with their structure, made
    first. The openswx assemblies (.oswasm) of the entries and folders go next, as one assembly move
    (asmmove.move): the ones no other of them uses are the assemblies asked for, the rest their subassemblies;
    every part and subassembly they use goes with them, each once, laid out below the moved folder's parent (a
    single assembly: below its own folder, see asmplan.anchor_of); open assemblies whose files leave reopen as the
    cloud assemblies (not on keep_local). Then the parts no assembly of the move uses, one by one. A SOLIDWORKS
    assembly or any other file is skipped. Emptied folders go to the trash last. on_progress(fraction, message)
    is called between files. Returns the result per file and folder; a target that cannot be used (offline, a
    viewer's project, not a folder) raises. within: an agent's move, confined to that folder: a file in a moved
    folder that leads outside it (a link) is skipped, and a component file outside it is never read (made from
    the copy its assembly keeps). since / accepted: when the assembly check began and the assemblies it found
    that the person chose to move anyway; a part that an assembly not counted then uses (see used_since) keeps
    its local file. accepted_cut: what cut that check short (Scan.cut) when the person chose to move anyway: it
    no longer keeps a file (kept_reason). changed_files: for each file changed since it was copied to the Cloud,
    "cloud" or "upload"
    (asmplan.answer); one not answered fails the assembly move, before anything of it is sent. left, expected: the
    component files to go without, and those that the assemblies may take (asmmove.move). loose: the parts of a folder (normcase)
    that go without an assembly, as they were looked at before: another one that is there now stays, and its item says so."""
    from openswx.files import cloud as cloud_mod
    from openswx.session import by_agent
    guard = None if since is None else _Guard(since, accepted, accepted_cut)
    cloud = cloud_mod.root()
    kind, ident = cloud_mod._parse(cloud_folder_key)
    if kind not in ("project", "folder"):
        raise ValueError("parts move into a Cloud project or folder")
    target = cloud.stat(cloud_folder_key)
    if "create" not in target.can:
        raise DocumentError(f"your role in {target.name} does not allow adding parts to it")
    pid = ident if kind == "project" else cloud._project_of_folder(ident)
    _, project = cloud._project(pid)
    server = cloud.host
    # (asked of the server, not the saved listing: offline, nothing starts; a folder deleted since is refused)
    folders = cloud._answer(cloud._request("GET", f"/api/projects/{pid}/folders", "moving into the Cloud"),
                            "moving into the Cloud")
    if kind == "folder" and ident not in {f.get("id") for f in folders or [] if isinstance(f, dict)}:
        raise FileNotFoundError(f"no folder {ident} that you can see")
    result = TransferResult()
    without = {_norm(u.path) for uses in (left or {}).values() for u in uses.values()} - set(expected or ())
    chosen = [] if by_agent() else [p for e in entries if (p := _local(e.root)._resolve(e.key)).is_dir()]
    # the plan: (path, link path, cloud parent key or None while its folder is not made yet, local folder parent)
    files: list[tuple[Path, Path, str]] = []  # (resolved file, the path to trash, the local folder it is in)
    made: dict[str, str | None] = {}  # local folder (resolved, as text) -> its cloud key (None: could not make it)
    emptied: list[Path] = []
    empty_before: set[str] = set()  # local folders (resolved, as text) that held nothing when the move began
    folder_jobs: list[tuple[Path, str]] = []  # (local folder, its local parent folder or "" for the target)
    first_folder: Path | None = None  # (an assembly move lays out below the first moved folder's parent)
    for e in entries:
        root = _local(e.root)
        real = root._resolve(e.key)
        link = root._item(e.key)
        if real.is_dir():
            first_folder = first_folder or real
            subs, inside = _walk(real)
            folder_jobs.append((real, ""))
            folder_jobs += [(s, str(s.parent)) for s in subs]
            for f in inside:
                fr = f.resolve()
                if fr != root._real and not fr.is_relative_to(root._real):
                    result.add(f.name, f, "skipped", "a link to a file outside the Local root")
                    continue
                if within is not None and not fr.is_relative_to(within):
                    result.add(f.name, f, "skipped", "a link to a file outside the agent workspace")
                    continue
                files.append((fr, f, str(f.parent)))
            emptied += [real, *subs]
            empty_before |= {str(d) for d in (real, *subs) if _empty(d)}
        else:
            files.append((real, link, ""))
    total = len(folder_jobs) + len(files)
    step = 0

    def progress(message: str) -> bool:
        nonlocal step
        go = _report(result, on_progress, min(step / total, 1.0) if total else 1.0, message)
        step += 1
        return go

    for folder, parent in folder_jobs:  # (folders first, each after its parent)
        if not progress(f"Making the folder {folder.name}"):
            break
        parent_key = cloud_folder_key if parent == "" else made.get(parent)
        if parent_key is None:
            made[str(folder)] = None
            result.add(folder.name, folder, "failed", "its folder could not be made in the Cloud")
            continue
        try:
            made[str(folder)] = _cloud_folder(cloud, server, folder, parent_key, pid)
        except (DocumentError, OSError, ValueError) as exc:
            made[str(folder)] = None
            result.add(folder.name, folder, "failed", f"the folder could not be made in the Cloud: {exc}")
    asms = [(real, link) for real, link, _ in files if real.suffix.lower() == ASSEMBLY]
    taken: set[str] = set()  # (the files the assembly move dealt with: not moved again one by one)
    if asms and result.cancelled:
        for real, _ in asms:
            result.add(real.name, real, "skipped", CANCELLED)
    elif asms:
        from openswx.files import asmplan
        anchor = first_folder.parent if first_folder is not None else asmplan.AT_FIRST_TOP
        taken = _move_assemblies(result, asms, cloud_folder_key, anchor=anchor, keep_local=keep_local, within=within,
                                 accepted=accepted, since=since, answers=changed_files or {},
                                 on_progress=on_progress, accepted_cut=accepted_cut, left=left, expected=expected, chosen=chosen)
    for real, link, parent in files:
        if _norm(real) in without:
            result.add(real.name, real, "skipped", LEFT_OUT)
            continue
        if real.suffix.lower() == ASSEMBLY or _norm(real) in taken:
            continue  # (the assembly move listed it)
        if result.cancelled or not progress(f"Moving {real.name}"):
            result.add(real.name, real, "skipped", CANCELLED)
            continue
        if real.suffix.lower() != PART:
            why = (SLDASM_SKIPPED if real.suffix.lower() == ".sldasm"
                   else "only openswx parts (.oswprt) go into the Cloud: open it and share it to put it there")
            result.add(real.name, real, "skipped", why)
            continue
        if loose is not None and _norm(real) not in loose:
            result.add(real.name, real, "skipped", NOT_WITH_ITS_ASSEMBLY if _norm(real) in (expected or ()) else CAME_LATE)
            continue
        where = cloud_folder_key if parent == "" else made.get(parent)
        if where is None:
            result.add(real.name, real, "failed", "its folder could not be made in the Cloud")
            continue
        fid = None if where.startswith("project:") else where.split(":", 1)[1]
        _move_part(result, server, real, link, project, fid, where, keep_local, guard)
    if not keep_local:  # (folders left empty go to the trash too, the deepest first)
        for folder in sorted(emptied, key=lambda p: len(p.parts), reverse=True):
            # (only one made in the Cloud; after a cancel, not one that was empty to begin with: what the move did
            # not get to stays where it is)
            if not made.get(str(folder)) or (result.cancelled and str(folder) in empty_before):
                continue
            try:
                if folder.is_dir() and not any(folder.iterdir()):
                    trash(folder)
            except OSError as exc:
                log.info("could not trash the emptied folder %s: %s", folder, exc)
    _done(result, on_progress)
    return result


def tops_as_shown(paths: list[Path], links: list[Path]) -> list:
    """The assemblies asked for (their files, and the paths as named), each as an `asmplan.Top` that goes as it is
    on screen when it is open here (command lock held): an open local assembly with unsaved changes gives its
    content, and every open one what `asmplan.shown` reads of the documents its components follow."""
    from openswx.collab import doc as client
    from openswx.files.asmplan import Top, shown
    out = []
    for path, link in zip(paths, links):
        d = _open_doc(path, kind="assembly")
        if d is None or client.client_for(d) is not None:
            out.append(Top(path, link))
        else:
            out.append(Top(path, link, data=d.to_dict() if edited(d) else None, live=shown(d)))
    return out


def _move_assemblies(result: TransferResult, asms: list[tuple[Path, Path]], target: str, *, anchor, keep_local: bool,
                     within: Path | None, accepted, since: float | None, answers: dict[str, str],
                     on_progress: Progress | None, accepted_cut=frozenset(), left=None, expected=None, chosen=()) -> set[str]:
    """move_in's assembly move: the assemblies `asms` ((resolved file, the path to trash)) and all they use, as one
    asmmove.move into `target`; its items are added to `result` (a move that cannot start: one failed item per
    assembly, with the reason). Returns the files it dealt with (normcase), which are not moved again one by
    one: the assemblies, the files they name, and the files of the plan."""
    from openswx.files import asmmove
    from openswx.session import unlocked
    links = {_norm(real): link for real, link in asms}
    paths = [real for real, _ in asms]
    taken = set(links)
    with unlocked():  # (the assemblies are read with the command lock let go)
        for p in paths:
            taken |= {_norm(r) for r in _refs(p, within)}
        tops = assembly_tops(paths, within)
    try:
        plan = asmmove.move(tops_as_shown(tops, [links[_norm(t)] for t in tops]), target, keep_local=keep_local, answers=answers,
                            within=within, anchor=anchor, accepted=list(accepted), since=since,
                            reopen="none" if keep_local else "moved", on_progress=on_progress, result=result,
                            accepted_cut=accepted_cut, left=left, expected=expected, chosen=chosen)
    except (DocumentError, OSError, ValueError) as exc:
        for real, _ in asms:
            result.add(real.name, real, "failed", str(exc))
        return taken
    if plan is not None:
        taken |= {_norm(s.path) for s in plan.sources.values() if s.path is not None}
    return taken


def _empty(folder: Path) -> bool:
    """Whether a folder holds nothing; one that cannot be read counts as not empty (it is kept, as the walk that
    found it skipped what is in it)."""
    try:
        return not any(folder.iterdir())
    except OSError:
        return False


def _cloud_folder(cloud, server: str, folder: Path, parent_key: str, pid: str) -> str:
    """The Cloud folder a Local folder goes into: the one an earlier move of it made (still there), else a new one."""
    rec = _folder_record(server, str(folder), parent_key)
    if rec is not None and rec["folder_id"] in cloud._folders(pid)[0]:
        return f"folder:{rec['folder_id']}"
    e = cloud.mkdir(parent_key, folder.name)
    _put(server, {"id": uuid.uuid4().hex, "kind": "folder", "source": str(folder), "target": parent_key,
                  "folder_id": e.key.split(":", 1)[1], "project_id": pid, "user": _me(), "state": "done",
                  "started": time.time()})
    return e.key


def _move_part(result: TransferResult, server: str, real: Path, link: Path, project: dict, fid: str | None,
               target: str, keep_local: bool, guard=None) -> None:
    """One part into the Cloud (see the module's description); its outcome is added to `result`."""
    from openswx.session import APP
    src = str(real)
    with _MU:
        if src in _BUSY:
            result.add(real.name, real, "failed", "it is being moved already")
            return
        _BUSY.add(src)
    rec: dict | None = None
    try:
        sha = _sha_file(real)
        rec = _open_record(server, src)
        if rec is not None:
            with _MU:
                _ACTIVE.add(rec["id"])
            doc_id = rec.get("doc_id") or _find_made(server, rec)
            if doc_id and _exists(doc_id):
                if rec.get("sha") != sha:
                    raise DocumentError(f"it changed after it was put in the Cloud as {rec.get('name')!r}, so the "
                                        f"local file was kept: delete that cloud part to move this file again, or "
                                        f"open both to compare")
                rec.update(doc_id=doc_id, state="created", error=None)
                _put(server, rec)
                if rec.get("target") != target:  # (in the Cloud already, elsewhere: it goes where asked now)
                    _relocate(rec, project, fid, target)
                    _put(server, rec)
                with APP.lock:
                    if not keep_local and _open_part(real) is not None:
                        raise DocumentError("it is in the Cloud already, and still open here as a local file: "
                                            "close it and move it again to finish")
                _finish(result, server, rec, real, link, keep_local, sha=sha, guard=guard)
                return
            if doc_id:  # (gone from the server since: the move starts again)
                rec.update(state="dropped", error=None)
                _put(server, rec)
                with _MU:
                    _ACTIVE.discard(rec["id"])
            rec = None if doc_id else rec
        if rec is not None:  # (an earlier attempt that made nothing to be found: what it noted goes before it starts
            for k in ("features_sha", "failed_at", "doc_id"):  # again, so no hash or time of it outlives it)
                rec.pop(k, None)
        else:
            rec = {"id": uuid.uuid4().hex, "kind": "copy" if keep_local else "move", "source": src,
                   "target": target, "project_id": project["id"], "folder_id": fid, "name": real.stem,
                   "user": _me(), "state": "started", "started": time.time()}
            with _MU:
                _ACTIVE.add(rec["id"])
        rec.update(target=target, project_id=project["id"], folder_id=fid, sha=sha, error=None,
                   kind="copy" if keep_local else "move", started=time.time())
        _put(server, rec)  # (written down before anything is sent)

        def before(content: dict) -> None:
            rec["features_sha"] = _features_sha(content)
            _put(server, rec)

        def created(info: dict) -> None:
            rec.update(doc_id=info["id"], state="created")
            _put(server, rec)

        said: list[str] = []
        with APP.lock:
            doc = _open_part(real)
            insertask.still(real, doc)
        switched = None
        if doc is not None and not keep_local:  # (the open part becomes the cloud part)
            _, c = _cc().share_part(doc, project, name=real.stem, folder_id=fid, before_create=before,
                                    on_created=created, said=said)
            with APP.lock:
                if c is not None and any(d is doc for d in APP.documents.values()):
                    doc.path = None  # (its file goes to the trash: it is saved by the server now)
                    doc.dirty = False
                    APP.version += 1
                    switched = doc
        else:
            with APP.lock:
                insertask.still(real, doc)
                content, sink = _cc().part_content(doc, said) if doc is not None else _file_content(real, said)
                whose = shares.whose(doc) if doc is not None else [shares.of_file(real)]
            before(content)
            created(_cc().create_document(project["id"], real.stem, content, sink, fid, server, whose=whose))
        result.said += [f"{real.stem}: {s}" for s in said]
        _finish(result, server, rec, real, link, keep_local, sha=sha, switched=switched, guard=guard)
    except (DocumentError, OSError, ValueError) as exc:
        reason = str(exc)
        if rec is not None:
            rec.update(error=reason, failed_at=time.time())
            try:
                _put(server, rec)
            except (OSError, DocumentError):
                log.exception("could not write down the failed move of %s", src)
        result.add(real.name, real, "failed", reason, doc_id=(rec or {}).get("doc_id"))
    finally:
        with _MU:
            _BUSY.discard(src)
            if rec is not None:
                _ACTIVE.discard(rec["id"])


def _finish(result: TransferResult, server: str, rec: dict, real: Path, link: Path, keep_local: bool, *,
            sha: str, switched=None, guard=None) -> None:
    """The server has the document: the local file goes to the trash (a move), Recent forgets it, and the record
    is done. The command lock was let go while the part was sent, so the file is looked at again first, with the
    lock held: it goes to the trash only when it still has the bytes it had when the move began and no open
    document has it as its file (the open part that became the cloud part, `switched`, no longer does). Otherwise
    it stays, and the move fails. guard(real), when given, names an assembly that started using the part since the
    move was checked: the file stays then too (the assembly would show it missing)."""
    from openswx.session import APP
    from openswx.session import unlocked
    from openswx.system import recent
    if not keep_local:
        scan = Scan([], True)
        if guard is not None:
            with unlocked():  # (the disk is read with the command lock let go, just before it is taken)
                scan = guard.scan()
        written = scan[0]
        with APP.lock:  # (between commands: nothing opens or saves the file while it is checked and trashed)
            try:
                now = _sha_file(real)
            except FileNotFoundError:
                now = sha  # (gone already: nothing to keep)
            if switched is not None and (now != sha or _open_part(real) is not None):
                raise DocumentError(f"the local file changed while the part was being moved (saved or opened "
                                    f"again meanwhile), so it was kept; the open part is the cloud part "
                                    f"{rec.get('name')!r} now")
            if now != sha or _open_part(real) is not None:
                raise DocumentError(f"it changed while it was being moved (opened or saved meanwhile), so the "
                                    f"local file was kept; the cloud part {rec.get('name')!r} holds it as it "
                                    f"was when the move began")
            unknown: list[Path] = []
            user = guard(real, written, unknown) if guard is not None else None
            if user is not None:
                raise DocumentError(f"the assembly {user.name} started using it while it was being moved, so the "
                                    f"local file was kept; the cloud part {rec.get('name')!r} holds it as well")
            why = kept_reason(scan, unknown, guard.accepted_cut) if guard is not None else None
            if why is not None:
                raise DocumentError(why)
            try:
                trash(link)
            except FileNotFoundError:
                pass  # (already gone: what the move wanted)
            except OSError as exc:
                raise DocumentError(f"it is in the Cloud, but the local file could not be put in the trash: {exc}") \
                    from exc
        recent.remove(path=str(real))
    rec.update(state="done", error=None)
    _put(server, rec)
    result.add(real.name, real, "ok", doc_id=rec["doc_id"])


def _relocate(rec: dict, project: dict, fid: str | None, target: str) -> None:
    """A part an earlier move put in another Cloud folder: moved to the one asked for now (same project), or, in
    another project, a DocumentError saying where it is (documents move only inside their project)."""
    if rec.get("project_id") != project["id"]:
        raise DocumentError(f"it is in the Cloud already, as {rec.get('name')!r} in another project (from an earlier "
                            f"move that did not finish): move it there to finish, or delete that cloud part first")
    cc = _cc()
    with cc._server() as s:
        cc._ok(s.patch(f"/api/documents/{rec['doc_id']}", json={"folder_id": fid}), "moving the cloud part")
    rec.update(target=target, folder_id=fid)


def _exists(doc_id: str) -> bool:
    """Whether the server still has a document (False for a 404; network trouble raises)."""
    cc = _cc()
    with cc._server() as s:
        r = s.get(f"/api/documents/{doc_id}")
    if r.status_code == 404:
        return False
    cc._ok(r, "looking up the document")
    return True


def is_hash(v: object) -> bool:
    """Whether `v` is a SHA-256 as this module writes one: 64 lowercase hex characters (a record read back from disk
    is hostile input)."""
    return isinstance(v, str) and len(v) == 64 and re.fullmatch(r"[0-9a-f]{64}", v) is not None


def _find_made(server: str, rec: dict) -> str | None:
    """A document an earlier attempt made whose answer never came: in the record's folder, the record's name,
    made by this account since the transfer began, not claimed by another record, and with the features of the
    content sent (its first state). When several match (two lost answers), the newest by `created_at`, then id:
    the later attempt's. None when there is none, or the content sent is not known. A record with a `content_sha`
    (an assembly move's document) compares that, by the record's `doc_kind`; any other compares the features."""
    sha = rec.get("content_sha")
    if sha is not None and not is_hash(sha):
        return None  # (a damaged record's word is not taken)
    want = sha or rec.get("features_sha")
    if not want:
        return None
    cc = _cc()
    me = _me()
    claimed = {r.get("doc_id") for r in _load(server) if r.get("id") != rec.get("id")}
    try:
        started = float(rec.get("started") or 0) - FIND_SLACK
    except (TypeError, ValueError, OverflowError):
        return None
    pid = rec.get("project_id")
    if not isinstance(pid, str) or re.fullmatch(r"[A-Za-z0-9_-]{1,64}", pid) is None or math.isnan(started):
        return None
    best: tuple[float, str] | None = None
    seen: set[str] = set()
    with cc._server() as s:
        rows = cc._ok(s.get(f"/api/projects/{pid}/documents",
                            params={"folder": rec.get("folder_id") or "root"}), "looking for the part in the Cloud")
        for d in rows if isinstance(rows, list) else []:
            if not isinstance(d, dict) or not isinstance(d.get("id"), str) or d["id"] in claimed \
                    or d["id"] in seen:
                continue
            made_at = d.get("created_at")
            if d.get("name") != rec.get("name") or str(d.get("created_by")) != me:
                continue
            if isinstance(made_at, bool) or not isinstance(made_at, (int, float)) or not math.isfinite(made_at) \
                    or made_at < started:
                continue
            seen.add(d["id"])
            if best is not None and (made_at, d["id"]) <= best:
                continue  # (an older match cannot win: not fetched)
            got = s.get(f"/api/documents/{d['id']}/content", params={"seq": 0})
            if got.status_code >= 300:
                continue
            body = got.json()
            if not isinstance(body, dict):
                continue
            got_sha = (content_sha(body.get("content") or {}, rec.get("doc_kind", "part")) if sha
                       else _features_sha(body.get("content") or {}))
            if got_sha == want:
                best = (made_at, d["id"])
    return best[1] if best else None


# ------------------------------------------------------------------------------------------- copying out


def copy_out(entries: list[Entry], local_folder_key: str | None, *, on_progress: Progress | None = None,
             to_root: str = "local") -> TransferResult:
    """Copy Cloud parts and folders (entries of the Cloud root) into a Local folder (its key in to_root): each part
    is written as an .oswprt with its imported bodies, from the open part when it is open here, else from the
    server, else (offline) from what is kept on this computer. An assembly goes to asmcopy.copy_assembly: a folder of
    its own with one file per document state. Folders copy with their structure. Name clashes get " (2)".
    on_progress(fraction, message) is called between files."""
    from openswx.files import cloud as cloud_mod
    local = _local(to_root)
    dest = local._resolve(local_folder_key)
    if not dest.is_dir():
        raise NotADirectoryError(local_folder_key or local.root.name)
    cloud = cloud_mod.root()
    cloud._need()
    result = TransferResult()
    jobs: list[tuple[Entry, Path]] = []

    def plan(e: Entry, into: Path) -> None:
        if e.kind == "folder":
            kind, _ = cloud_mod._parse(e.key)
            if kind not in ("project", "folder"):
                result.add(e.name, e.key, "skipped", "organisations are not copied: copy a project or a folder")
                return
            try:
                children = cloud.list(e.key)
                here = _new_folder(into, e.name)
            except (DocumentError, OSError, ValueError) as exc:
                result.add(e.name, e.key, "failed", str(exc))
                return
            for c in children:
                plan(c, here)
        else:
            jobs.append((e, into))

    for e in entries:
        plan(e, dest)
    for i, (e, into) in enumerate(jobs):
        if result.cancelled or not _report(result, on_progress, i / len(jobs), f"Copying {e.name}"):
            result.add(e.name, e.key, "skipped", CANCELLED)
            continue
        if e.kind not in ("part", "assembly") or not e.doc_id:
            result.add(e.name, e.key, "skipped", "only parts and assemblies are copied out")
            continue
        if e.kind == "assembly":
            from openswx.files.asmcopy import copy_assembly
            try:
                copy_assembly(cloud, e, into, result)
            except (DocumentError, OSError, ValueError, LookupError) as exc:
                result.add(e.name, e.key, "failed", str(exc), doc_id=e.doc_id)
            continue
        try:
            data = _cloud_content(cloud, e.doc_id)
            path = _write_part(into, e.name, data)
        except (DocumentError, OSError, ValueError, LookupError) as exc:
            result.add(e.name, e.key, "failed", str(exc), doc_id=e.doc_id)
            continue
        result.add(e.name, e.key, "ok", doc_id=e.doc_id, path=str(path))
    _done(result, on_progress)
    return result


def _new_folder(parent: Path, name: str) -> Path:
    from openswx.collab.copies import _safe
    from openswx.files.local import _unique
    p = _unique(parent, _safe(name))
    p.mkdir()
    return p


def _write_part(folder: Path, name: str, data: dict, suffix: str = PART) -> Path:
    """The part (or, with suffix ASSEMBLY, the assembly) written whole into a hidden temporary file of its own, then
    put in place under its name or the next free one, never over a file that took the name meanwhile
    (local._place). The temporary file never outlives this call, and none left by another one is touched."""
    from openswx.collab.copies import _safe
    from openswx.files.local import _place, _unique
    path = _unique(folder, _safe(name) + suffix)
    body = {k: v for k, v in inserted.detached(data).items() if not (isinstance(k, str) and k.startswith("~"))}
    if "format" not in body:  # (a content without its header: as this openswx writes it)
        if suffix == ASSEMBLY:
            from openswx.core.assembly import FORMAT as ASSEMBLY_FORMAT
            body["format"], body["version"] = ASSEMBLY_FORMAT, 1
        else:
            from openswx.core.document import FORMAT, part_version
            body["format"], body["version"] = FORMAT, part_version()
    body["name"] = path.stem
    tmp = folder / f".{uuid.uuid4().hex}{suffix}.tmp"
    made = False
    try:
        with open(tmp, "x", encoding="utf-8") as fh:
            made = True
            json.dump(body, fh, indent=1)
            fh.flush()
            os.fsync(fh.fileno())
        return _place(tmp, folder, path.name)
    finally:
        if made and os.path.lexists(tmp):
            tmp.unlink()


def _cloud_content(cloud, doc_id: str) -> dict:
    """A cloud part's current content with its imported bodies in place: the open part's (open here), else the
    server's, else (the server cannot be reached) the store's on this computer."""
    from openswx.files.cloud import OfflineError, _clients
    from openswx.session import APP, newer_format
    c = _clients().get(doc_id)
    if c is not None and not c.closed and c.doc is not None:
        with APP.lock:
            if c._shown_here():  # (a newer format: the server's content as it is, never this version's reading)
                return c.original_content() if newer_format(c.doc) else c.doc.to_dict()
    try:
        info = cloud._doc(doc_id, "copying the part")
        r = cloud._request("GET", f"/api/documents/{doc_id}/content", "copying the part")
        got = cloud._answer(r, "copying the part", doc_id)
    except OfflineError:
        return _stored_content(cloud, doc_id)
    content = got.get("content") if isinstance(got, dict) else None
    if not isinstance(content, dict):
        raise DocumentError("copying the part: the server's answer is not a part")
    return _with_blobs(cloud, doc_id, str(info.get("project_id") or ""), content)


def _store_blobs(cloud, doc_id: str):
    from openswx.collab import blobs as B, ids, store
    try:
        folder = ids.folder() / "docs" / store._safe_host(cloud.host or "") / store._safe_doc_id(doc_id) / "blobs"
    except ValueError:
        return None
    return B.Blobs(folder) if folder.is_dir() else None


def _with_blobs(cloud, doc_id: str, project_id: str, content: dict) -> dict:
    """content with every blob reference replaced by its string: from the part's store here, else downloaded."""
    from openswx.collab import blobs as B
    shas = B.refs(content)
    if not shas:
        return content
    kept = _store_blobs(cloud, doc_id)
    held = B.Blobs(None)
    try:
        for sha in sorted(shas):
            data = kept.get(sha) if kept is not None else None
            if data is None:
                data = _download(cloud, project_id, sha)
            held.put(sha, data)
        return held.internalize(content)
    finally:
        held.close()
        if kept is not None:
            kept.close()


def _download(cloud, project_id: str, sha: str) -> bytes:
    from openswx.collab import blobs as B
    r = cloud._request("GET", f"/api/projects/{project_id}/blobs/{sha}", "downloading an imported body")
    if r.status_code >= 300:
        cloud._answer(r, "downloading an imported body")
    data = r.content
    if len(data) > B.MAX_BLOB or B.sha_of(data) != sha:
        raise DocumentError("downloading an imported body: the server sent bytes that do not match it")
    return data


def _stored_content(cloud, doc_id: str, noun: str = "part") -> dict:
    """Offline: the part (or the `noun`) as its store on this computer has it (with changes not yet sent)."""
    from openswx_collab_core import Engine

    from openswx.collab import blobs as B, store
    from openswx.collab.states import store_gate
    host = cloud._host_dir()
    if doc_id not in store.kept_documents(host):
        raise DocumentError(f"the collaboration server cannot be reached, and this {noun} is not on this computer "
                            "(it was never opened here): it can be copied once the server is back")
    with store_gate(host, doc_id):  # (an open of it meanwhile waits for this short read)
        try:
            st = store.DocStore(host, doc_id)
        except store.StoreInUse as exc:
            raise DocumentError(f"this {noun} is open in another openswx window: copy it from there") from exc
        try:
            loaded = st.load()
            if loaded is None:
                raise DocumentError(f"this {noun} is not on this computer yet; it can be copied once the server is back")
            live = Engine.load(*loaded).live()
            b = B.Blobs(st.blob_folder)
            try:
                return b.internalize(live)
            except B.MissingBlob as exc:
                raise DocumentError(f"an imported body of this {noun} is not on this computer; it can be copied once "
                                    "the server is back") from exc
            finally:
                b.close()
        except store.StoreCorrupt as exc:
            raise DocumentError(f"what is kept of this {noun} on this computer is damaged ({exc})") from exc
        finally:
            st.close()
