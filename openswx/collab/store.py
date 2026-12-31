"""The local store of one cloud part: what a restart needs to go on with the changes not yet answered.

Kept in `<home>/collab/docs/<server host>/<document id>/` (home: OPENSWX_HOME, else ~/.openswx):

    snapshot.bin   the engine's `save()` state; replaced whole (temporary file, fsync, rename)
    queue.bin      the records of local changes made since the snapshot, each `>II` length, CRC32, bytes
    meta.json      name, project id, project name, role, client id, format version, and `held_reason` while
                   the server's refusal of an imported body holds the part's changes (doc.py on_held; it lasts
                   until they are given up, across restarts)
    blobs/<sha>    the bytes of each large string (blobs.py) the part's records, snapshot and document refer
                   to; each written and fsynced before the record that refers to it is appended. Files nothing
                   refers to any more (the snapshot, the queue or a Sync issue's saved versions) are removed when
                   the snapshot is written (doc.py `_collect_blobs`), and with the rest when the store is removed

and, per server, `<host>/listings.json`: the last organisations, projects, folders and documents the Cloud
listings and the file browser saw (`{kind: {key: {"user", "time", "data"}}}`; the browser adds "folders", keyed by
project id, and "contents", keyed `project:<id>` / `folder:<id>`, its data `{"project_id", "folders": every
folder of the project, "documents": those directly inside}`). A document the server says is gone leaves every listing and its store
(`forget_document`).

Order that makes a crash at any point safe (the engine README's "Contract for the app"):
  * `append` writes a record and fsyncs before the command returns to the user;
  * `snapshot` makes the new snapshot durable BEFORE it truncates the queue. A crash between the two leaves
    records the snapshot already covers; `Engine.load` skips them.
A crash in the middle of an append leaves a torn last record: `load` drops it (and cuts it off the file). A
failed append (disk full, I/O error) cuts its own partial record off before raising, so later appends never
follow garbage. An invalid record with more bytes after it is not a tear but damage: the queue is copied to
`queue.bin.corrupt-<time>`, cut at the damage, and `load` raises StoreCorrupt carrying what was kept.

`peek` reads a closed part's store for its sync state (how many changes wait, under which client id) without
the lock and without changing a file.

One process at a time: a part's store holds an OS lock (`<host>/.<doc id>.lock`, released by the OS when the
process dies); a second DocStore for it raises StoreInUse.

Durability per OS: file contents are fsynced everywhere; on POSIX the folder is fsynced too, after a rename
or when a file is created, so the name itself survives a power cut. Windows cannot open a folder to flush
it; there `os.replace` is the best available, and a leftover `.tmp` is never read (the old file is whole).
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import struct
import sys
import threading
import time
import uuid
import zlib
from pathlib import Path
from typing import Callable, NamedTuple

from openswx.collab import ids

log = logging.getLogger(__name__)

FORMAT = 1
_HEAD = struct.Struct(">II")  # (length, crc32 of the payload)
MAX_RECORD = 64 * 1024 * 1024  # (a length above this is garbage, not a record)
_DOC_ID = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}")
_RESERVED = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}
# (accepted, refused, replaced: a part's answers to this user's changes, the last 500 of each and those of the changes
# in watch, which pending re-pins wait for (doc.py); repins: an assembly's pending re-pins after Edit Part in context
# (asmdoc.py). Read back after a restart: hostile input.)
_META_KEYS = ("name", "project_id", "project_name", "role", "client_id", "held_reason", "kind", "tree",
              "references", "accepted", "refused", "replaced", "watch", "repins")


def _fsync_dir(p: Path) -> None:
    if os.name != "nt":
        fd = os.open(p, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


REPLACE_TRIES = 5  # (os.replace over a file an antivirus or indexer has open fails for a moment on Windows)
REPLACE_WAIT = 0.05  # seconds before the first retry; doubled each time


def _replace(tmp: Path, p: Path) -> None:
    """os.replace, tried again a few times after a PermissionError (a sharing violation that passes)."""
    wait = REPLACE_WAIT
    for i in range(REPLACE_TRIES):
        try:
            os.replace(tmp, p)
            return
        except PermissionError:
            if i == REPLACE_TRIES - 1:
                raise
            time.sleep(wait)
            wait *= 2


def _write_atomic(p: Path, data: bytes) -> None:
    tmp = p.with_name(p.name + ".tmp")
    with open(tmp, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    _replace(tmp, p)
    _fsync_dir(p.parent)


def _safe_host(host: str) -> str:
    h = ids.host_of(host)  # (letters, digits, `.`, `-`, `_` only; ValueError when nothing is left)
    if h.split(".")[0] in _RESERVED or ".." in h:
        raise ValueError(f"not a usable server name: {host!r}")
    return h


def _safe_doc_id(doc_id: str) -> str:
    if (not isinstance(doc_id, str) or not _DOC_ID.fullmatch(doc_id) or doc_id.endswith(".")
            or doc_id.lower().endswith(".json") or doc_id.split(".")[0].lower() in _RESERVED):
        raise ValueError(f"not a usable document id: {doc_id!r}")
    return doc_id


def _server_folder(host: str) -> Path:
    return ids.folder() / "docs" / _safe_host(host)


class StoreInUse(RuntimeError):
    """Another process (or another DocStore here) holds this part's store: open the part online-only."""


class NoSnapshot(RuntimeError):
    """`append` before the first `snapshot`: the store cannot be loaded without one."""


class StoreCorrupt(RuntimeError):
    """The queue was damaged in the middle. `snapshot` and `records` (those before the damage) are what was
    kept; `copy` is the whole queue as it was; `dropped` is how many bytes were cut."""

    def __init__(self, snapshot: bytes, records: list[bytes], copy: Path, dropped: int):
        super().__init__(f"the change queue was damaged; the file was kept as {copy.name}")
        self.snapshot, self.records, self.copy, self.dropped = snapshot, records, copy, dropped


def _write(fh, data: bytes) -> None:
    fh.write(data)


def _parse(data: bytes) -> tuple[list[bytes], int, bool]:
    """The whole records at the start of a queue file: (records, where they end, damaged: an invalid record with
    more bytes after it, as opposed to a torn last one)."""
    records: list[bytes] = []
    at = 0
    while at < len(data):
        if at + _HEAD.size > len(data):
            break  # a torn header
        n, crc = _HEAD.unpack_from(data, at)
        end = at + _HEAD.size + n
        if n == 0 or n > MAX_RECORD:
            return records, at, len(data) - at > _HEAD.size
        if end > len(data):
            break  # a torn payload
        payload = data[at + _HEAD.size: end]
        if zlib.crc32(payload) != crc:
            return records, at, end < len(data)
        records.append(payload)
        at = end
    return records, at, False


class DocStore:
    def __init__(self, host: str, doc_id: str):
        self.host, self.doc_id = _safe_host(host), _safe_doc_id(doc_id)
        parent = ids.folder() / "docs" / self.host
        self.dir = parent / self.doc_id
        self._mu = threading.Lock()
        self._lock = None
        parent.mkdir(parents=True, exist_ok=True)
        self._lock = ids._lock(parent / f".{self.doc_id}.lock")
        if self._lock is None:
            raise StoreInUse(f"the part {doc_id} is open in another window or process")
        for t in parent.glob(".*.removing-*"):  # (a removal that was cut short)
            shutil.rmtree(t, ignore_errors=True)

    def close(self) -> None:
        """Let go of the part's lock."""
        lock, self._lock = self._lock, None
        if lock is not None:
            lock.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass

    @property
    def blob_folder(self) -> Path:
        """Where the part's blobs are kept (blobs.Blobs writes them; `remove` deletes them with the rest)."""
        return self.dir / "blobs"

    @property
    def _snapshot(self) -> Path:
        return self.dir / "snapshot.bin"

    @property
    def _queue(self) -> Path:
        return self.dir / "queue.bin"

    def _cut(self, size: int) -> None:
        with open(self._queue, "r+b") as fh:
            fh.truncate(size)
            fh.flush()
            os.fsync(fh.fileno())

    def append(self, record: bytes) -> None:
        """Add one record to the queue and flush it to disk before returning. On any failure the partial
        record is cut off again and the error raised."""
        if not isinstance(record, (bytes, bytearray)) or not record or len(record) > MAX_RECORD:
            raise ValueError("not a record")
        record = bytes(record)
        with self._mu:
            if not self._snapshot.exists():
                raise NoSnapshot("write the snapshot before the first record")
            new = not self._queue.exists()
            with open(self._queue, "ab") as fh:
                before = fh.seek(0, os.SEEK_END)
                try:
                    _write(fh, _HEAD.pack(len(record), zlib.crc32(record)) + record)
                    fh.flush()
                    os.fsync(fh.fileno())
                except BaseException:
                    try:
                        fh.close()
                    except OSError:
                        pass  # (what is left is cut below)
                    try:
                        self._cut(before)
                    except OSError:
                        pass
                    raise
            if new:
                _fsync_dir(self.dir)

    def snapshot(self, engine_state: bytes) -> None:
        """Make `engine_state` the snapshot (durably), and only then empty the queue it covers."""
        with self._mu:
            self.dir.mkdir(parents=True, exist_ok=True)
            _write_atomic(self._snapshot, bytes(engine_state))
            if self._queue.exists():
                self._cut(0)

    def load(self) -> tuple[bytes, list[bytes]] | None:
        """`(snapshot, records)` for `Engine.load`, or None when nothing was saved. A torn or invalid LAST
        record is dropped (and cut from the file, so what is appended next does not follow garbage).
        Damage with more bytes after it raises StoreCorrupt (after setting a copy aside and cutting)."""
        with self._mu:
            try:
                snap = self._snapshot.read_bytes()
            except FileNotFoundError:
                return None
            try:
                data = self._queue.read_bytes()
            except FileNotFoundError:
                data = b""
            records, at, damaged = _parse(data)
            if at < len(data):
                copy = None
                if damaged:
                    stamp = time.strftime("%Y%m%d-%H%M%S")
                    copy = self._queue.with_name(f"queue.bin.corrupt-{stamp}-{uuid.uuid4().hex[:6]}")
                    shutil.copyfile(self._queue, copy)
                self._cut(at)
                if copy is not None:
                    raise StoreCorrupt(snap, records, copy, len(data) - at)
            return snap, records

    def read_meta(self) -> dict | None:
        try:
            m = json.loads((self.dir / "meta.json").read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            return None
        return m if isinstance(m, dict) else None

    @staticmethod
    def read_meta_of(host: str, doc_id: str) -> dict | None:
        """A kept document's meta.json without taking its store (it may be open in this or another window): None when
        there is none, it cannot be read, or the host or id is not usable. Whatever it holds is hostile input."""
        try:
            d = ids.folder() / "docs" / _safe_host(host) / _safe_doc_id(doc_id)
            m = json.loads((d / "meta.json").read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError):
            return None
        return m if isinstance(m, dict) else None

    @staticmethod
    def edit_meta_of(host: str, doc_id: str, edit: Callable[[dict], dict]) -> bool:
        """Change a kept document's meta without it being open here: takes its store (its lock), reads its meta,
        writes the fields `edit(meta)` returns (only `_META_KEYS`; None takes one out; an unknown one raises
        ValueError, as write_meta does) and lets the store go. False, and `edit` not called, when the store is in
        use (open here or in another window), unusable, has no meta, or its meta is not an object; False when the
        write fails. It takes the store at its turn after a short read of it (`states.store_gate`, as an open does),
        so the re-pin thread reading it never makes the edit fail."""
        from openswx.collab.states import store_gate  # (states imports this module)
        try:
            if not (ids.folder() / "docs" / _safe_host(host) / _safe_doc_id(doc_id) / "meta.json").exists():
                return False  # (never kept: no store is taken, so none is created)
        except (OSError, ValueError):
            return False
        with store_gate(host, doc_id):  # (nothing is waited for under it: the read and an open take it briefly)
            try:
                st = DocStore(host, doc_id)
            except (StoreInUse, OSError, ValueError):
                return False
            try:
                try:
                    meta = st.read_meta()
                except (OSError, RecursionError):  # (unreadable, a folder, nested without end)
                    return False
                if not isinstance(meta, dict):
                    return False
                try:
                    st.write_meta(**edit(meta))
                except OSError:
                    return False
                return True
            finally:
                st.close()

    def write_meta(self, **fields) -> dict:
        """Merge `fields` (name, project_id, project_name, role, client_id, held_reason, kind, tree, references,
        accepted, refused, replaced, watch, repins) into meta.json; returns it. A field given as None is taken out."""
        bad = set(fields) - set(_META_KEYS)
        if bad:
            raise ValueError(f"unknown meta fields: {sorted(bad)}")
        with self._mu:
            self.dir.mkdir(parents=True, exist_ok=True)
            meta = self.read_meta() or {}
            meta.update(fields)
            for k in [k for k, v in meta.items() if v is None]:
                del meta[k]
            meta["format"] = FORMAT
            _write_atomic(self.dir / "meta.json", json.dumps(meta).encode("utf-8"))
            return meta

    def remove(self) -> None:
        """Delete the part's files: the folder is renamed to a tombstone first (atomic: the part is gone at
        once), then deleted. A failure to delete is raised; the leftover is cleaned up the next time a store
        of this server is opened."""
        with self._mu:
            if self.dir.exists():
                tomb = self.dir.with_name(f".{self.doc_id}.removing-{uuid.uuid4().hex[:8]}")
                os.replace(self.dir, tomb)
                shutil.rmtree(tomb)


def cached_listing(host: str) -> dict:
    """The last listings saved for a server: `{kind: {key: data}}` (empty when none or unreadable)."""
    try:
        d = json.loads((_server_folder(host) / "listings.json").read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


def kept_documents(host: str) -> set[str]:
    """The ids of a server's cloud parts kept on this computer (a store with a snapshot: they open offline)."""
    try:
        folder = _server_folder(host)
        if not folder.is_dir():
            return set()
        return {q.name for q in folder.iterdir() if q.is_dir() and (q / "snapshot.bin").exists()}
    except (OSError, ValueError):
        return set()


class Peek(NamedTuple):
    """What a closed part's store holds (`peek`): how many changes wait for the server, the client id they were
    made under, `error` when the store cannot be read as it is (damaged, unreadable, or saved by a newer
    openswx): opening the part says more; `held`, the reason when the server's refusal of an imported body
    holds its changes (meta.json's held_reason); and `role`, the user's role on the part when it was last open
    here (meta.json's role: a viewer's waiting changes are held, as the open part's are)."""

    pending: int
    client_id: str | None
    error: str | None = None
    held: str | None = None
    role: str | None = None


# (a store's folder -> (its files' size and time, what they held)), the most recently used last; at most PEEKS_MAX,
# and a store's entry goes with the store (forget_document)
_PEEKS: dict[str, tuple[tuple, Peek, float | None]] = {}  # (the third: when a remembered unreadable store is read again)
PEEKS_MAX = 2000
UNREADABLE_AGAIN = 60.0  # seconds a store that could not be read is taken as still so (its files' times may not change)
_PEEK_MU = threading.Lock()


def _peek_forget(key: str) -> None:
    with _PEEK_MU:
        _PEEKS.pop(key, None)


def _sig(p: Path) -> tuple | None:
    try:
        st = p.stat()
    except FileNotFoundError:
        return None
    return st.st_mtime_ns, st.st_size


def peek(host: str, doc_id: str) -> Peek | None:
    """What the store of a part that is not open holds, without opening the part; None when nothing was saved
    for it here (never opened on this computer). ValueError for an id or server that cannot be a store's.

    It never takes the store's lock and never changes its files (a torn last record is left for the next open
    to cut), so it neither waits for nor gets in the way of a window that has the part open, here or in another
    openswx: the format is safe to read at any moment (the snapshot is replaced whole; the queue only grows, or
    is emptied once a newer snapshot is on disk), so at worst this reads a moment late. The engine state is
    loaded (not the part: nothing is rebuilt) only when the files changed since the last peek. On Windows a file
    being replaced at that moment cannot be read (a sharing violation): it is read again a few times, as
    `_replace` does, before the store is called unreadable; elsewhere a file that cannot be read stays so, and
    is not read again. An unreadable store is remembered as a readable one is, so it costs nothing more until
    its files change or UNREADABLE_AGAIN seconds pass (a permission put right changes no file's time); this runs
    once per row of a listing, with the command lock held."""
    tries = REPLACE_TRIES if sys.platform == "win32" else 1
    wait = REPLACE_WAIT
    for i in range(tries):
        try:
            return _peek(host, doc_id, last=i == tries - 1)
        except PermissionError:
            time.sleep(wait)
            wait *= 2
    raise AssertionError("unreachable")


_UNREADABLE = "the saved state of this part could not be read"


def _peek(host: str, doc_id: str, last: bool = True) -> Peek | None:
    """peek, once; PermissionError when a file cannot be read this moment and this is not the `last` try (on
    the last, the store is called unreadable, and that is remembered under its files' signature)."""
    d = _server_folder(host) / _safe_doc_id(doc_id)
    snap_p, queue_p, meta_p = d / "snapshot.bin", d / "queue.bin", d / "meta.json"
    try:
        sig = (_sig(snap_p), _sig(queue_p), _sig(meta_p))
    except PermissionError:
        if not last:
            raise
        return Peek(0, None, _UNREADABLE)
    except OSError:
        return Peek(0, None, _UNREADABLE)
    if sig[0] is None:
        return None
    key = str(d)
    with _PEEK_MU:
        hit = _PEEKS.pop(key, None)
        if hit is not None:
            _PEEKS[key] = hit  # (used now: the last to go)
    if hit is not None and hit[0] == sig and (hit[2] is None or time.monotonic() < hit[2]):
        return hit[1]
    again = None
    try:
        got = _peek_read(snap_p, queue_p, meta_p)
    except PermissionError:
        if not last:
            raise
        got, again = Peek(0, None, _UNREADABLE), time.monotonic() + UNREADABLE_AGAIN
    if got is None:  # (removed meanwhile)
        return None
    with _PEEK_MU:
        _PEEKS[key] = (sig, got, again)
        while len(_PEEKS) > PEEKS_MAX:
            del _PEEKS[next(iter(_PEEKS))]
    return got


def _peek_read(snap_p: Path, queue_p: Path, meta_p: Path) -> Peek | None:
    """What a store's files hold (peek); None when the snapshot was removed meanwhile; PermissionError when a
    file cannot be read."""
    try:
        snap = snap_p.read_bytes()
        try:
            data = queue_p.read_bytes()
        except FileNotFoundError:
            data = b""
    except FileNotFoundError:  # (removed meanwhile)
        return None
    except PermissionError:
        raise
    except OSError:
        return Peek(0, None, _UNREADABLE)
    records, _at, damaged = _parse(data)
    held = role = None
    try:
        meta = json.loads(meta_p.read_text(encoding="utf-8"))
        if isinstance(meta, dict) and isinstance(meta.get("held_reason"), str):
            held = meta["held_reason"]
        if isinstance(meta, dict) and isinstance(meta.get("role"), str):
            role = meta["role"]
    except PermissionError:
        raise
    except (OSError, ValueError):
        pass
    from openswx_collab_core import Engine, StateVersionError
    try:
        eng = Engine.load(snap, records)
        return Peek(eng.pending_count, eng.client_id,
                    "the saved changes of this part were damaged" if damaged else None, held, role)
    except StateVersionError:
        return Peek(0, None, "this part was saved on this computer by a newer openswx")
    except (RuntimeError, ValueError, RecursionError):
        return Peek(0, None, _UNREADABLE)


_LISTING_MU = threading.Lock()


def _write_listings(host: str, d: dict) -> None:
    folder = _server_folder(host)
    folder.mkdir(parents=True, exist_ok=True)
    _write_atomic(folder / "listings.json", json.dumps(d).encode("utf-8"))


def save_listing(host: str, kind: str, key: str, data) -> None:
    """Remember `data` as the `kind` listing (organisations, projects, documents, a folder's contents) under
    `key` (an organisation or project id, a browser key, or "" for the top)."""
    if not isinstance(kind, str) or not isinstance(key, str):
        raise ValueError("kind and key are text")
    with _LISTING_MU:
        d = cached_listing(host)
        if not isinstance(d.get(kind), dict):
            d[kind] = {}
        d[kind][key] = data
        _write_listings(host, d)


def drop_listing(host: str, kind: str, key: str) -> None:
    """Forget one saved listing (a folder that was deleted)."""
    with _LISTING_MU:
        d = cached_listing(host)
        if isinstance(d.get(kind), dict) and key in d[kind]:
            del d[kind][key]
            _write_listings(host, d)


def _without(data, doc_ids):
    """A saved listing's data without the documents doc_ids (a list of documents, or contents with them)."""
    if isinstance(data, list):
        return [x for x in data if not (isinstance(x, dict) and x.get("id") in doc_ids)]
    if isinstance(data, dict) and isinstance(data.get("documents"), list):
        return {**data, "documents": _without(data["documents"], doc_ids)}
    return data


def forget_rows(host: str, doc_ids, folders=()) -> None:
    """Take the documents doc_ids out of every saved listing, and forget the listings of the folders with these keys: written once."""
    with _LISTING_MU:
        d = cached_listing(host)
        changed = False
        for kind in ("documents", "contents"):
            for key, kept in list((d.get(kind) or {}).items()):
                if kind == "contents" and key in folders:
                    del d[kind][key]
                    changed = True
                elif isinstance(kept, dict) and "data" in kept:
                    new = _without(kept["data"], doc_ids)
                    if new != kept["data"]:
                        kept["data"], changed = new, True
        if changed:
            _write_listings(host, d)


class Forgotten(NamedTuple):
    """What `forget_document` did. outcome: REMOVED (store and saved rows gone; `copy` is the kept copy of the
    changes never sent, if there were any), OPEN (the part is open here: its store stays with it, and so do its
    rows) or UNKEPT (its changes never sent could not be read or copied, or the store could not be removed: the
    store and its rows stay; `copy` is set when the copy was made and only the removal failed). `again`: the copy
    is the one an earlier try made of this store as it still is (its removal failed then too): no new copy was
    made, and nothing new is to be reported."""

    outcome: str
    copy: Path | None = None
    again: bool = False


# (a store's folder -> (its snapshot's and queue's size and time, the copy kept of it)) for stores whose removal
# failed after their unsent changes were copied: the next try, until the store changes, keeps no second copy
_KEPT: dict[str, tuple[tuple, Path | None]] = {}


REMOVED, OPEN, UNKEPT = "removed", "open", "unkept"


def forget_document(host: str, doc_id: str, rows: bool = True) -> Forgotten:
    """The server says the document is gone (deleted, or no longer this account's to see): remove its store and
    take it out of every saved listing. Changes in the store never sent are kept first as a copy in Sync copies
    (copies.keep_unsent), and its Sync issues go (issues.forget; copy files stay). When the part is open here, or what waits in its store cannot be read or kept, nothing
    is removed (unsent work is never deleted without a copy, and the part stays listed so it can be opened).
    rows: False leaves the saved listings to the caller (`forget_rows`, for many documents at once)."""
    from openswx.collab.states import store_gate  # (states imports this module)
    with store_gate(host, doc_id):  # (an open of it meanwhile waits until the store is gone, or left as it is)
        got = _remove_store(host, doc_id)
    if got.outcome != REMOVED:
        return got
    from openswx.collab import issues
    try:
        issues.forget(host, doc_id)  # (its Sync issues go with it; copy files stay)
    except OSError:
        log.warning("could not remove the Sync issues of %s", doc_id, exc_info=True)
    if rows:
        try:
            forget_rows(host, {doc_id})
        except OSError:  # (the store is gone already: a stale row only asks the server again, and 404s)
            log.warning("could not take %s out of the saved listings", doc_id, exc_info=True)
    return got


def _remove_store(host: str, doc_id: str) -> Forgotten:
    """The store's part of `forget_document`, called with its gate held."""
    try:
        st = DocStore(host, doc_id)
    except StoreInUse:
        return Forgotten(OPEN)
    key = str(st.dir)
    try:
        sig = (_sig(st.dir / "snapshot.bin"), _sig(st.dir / "queue.bin"))
    except OSError:
        sig = None
    try:
        from openswx.collab import copies
        with _PEEK_MU:
            before = _KEPT.get(key)
        again = sig is not None and before is not None and before[0] == sig and (before[1] is None
                                                                                  or before[1].exists())
        try:
            copy = before[1] if again else copies.keep_unsent(st)
        except Exception:  # noqa: BLE001 - unreadable, newer, damaged, or the copy not written: keep the store
            log.warning("the store of %s holds work that could not be kept as a copy: left as it is", doc_id,
                        exc_info=True)
            return Forgotten(UNKEPT)
        try:
            st.remove()
        except OSError:
            if st.dir.exists():  # (not even renamed away: the store stays, its unsent work already copied)
                log.warning("the store of %s could not be removed: left as it is", doc_id, exc_info=True)
                if sig is not None:
                    with _PEEK_MU:
                        _KEPT[key] = (sig, copy)
                return Forgotten(UNKEPT, copy, again)
            log.warning("the removed store of %s left files behind (cleaned up later)", doc_id, exc_info=True)
    finally:
        st.close()
    with _PEEK_MU:
        _KEPT.pop(key, None)
    _peek_forget(str(st.dir))
    return Forgotten(REMOVED, copy)
