"""The local store of one cloud part: what a restart needs to go on with the changes not yet answered.

Kept in `<home>/collab/docs/<server host>/<document id>/` (home: OPENSWX_HOME, else ~/.openswx):

    snapshot.bin   the engine's `save()` state; replaced whole (temporary file, fsync, rename)
    queue.bin      the records of local changes made since the snapshot, each `>II` length, CRC32, bytes
    meta.json      name, project id, project name, role, client id, format version
    blobs/<sha>    the bytes of each large string (blobs.py) the part's records, snapshot and document refer
                   to; each written and fsynced before the record that refers to it is appended

and, per server, `<host>/listings.json`: the last organisations, projects, folders and documents the Cloud tab
and the file browser saw (`{kind: {key: {"user", "time", "data"}}}`; the browser adds "folders", keyed by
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
import threading
import time
import uuid
import zlib
from pathlib import Path
from typing import NamedTuple

from openswx.collab import ids

log = logging.getLogger(__name__)

FORMAT = 1
_HEAD = struct.Struct(">II")  # (length, crc32 of the payload)
MAX_RECORD = 64 * 1024 * 1024  # (a length above this is garbage, not a record)
_DOC_ID = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}")
_RESERVED = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}
_META_KEYS = ("name", "project_id", "project_name", "role", "client_id")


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
            records: list[bytes] = []
            at = 0
            damaged = False  # (an invalid record with more after it)
            while at < len(data):
                if at + _HEAD.size > len(data):
                    break  # a torn header
                n, crc = _HEAD.unpack_from(data, at)
                end = at + _HEAD.size + n
                if n == 0 or n > MAX_RECORD:
                    damaged = len(data) - at > _HEAD.size
                    break
                if end > len(data):
                    break  # a torn payload
                payload = data[at + _HEAD.size: end]
                if zlib.crc32(payload) != crc:
                    damaged = end < len(data)
                    break
                records.append(payload)
                at = end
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

    def write_meta(self, **fields) -> dict:
        """Merge `fields` (name, project_id, project_name, role, client_id) into meta.json; returns it."""
        bad = set(fields) - set(_META_KEYS)
        if bad:
            raise ValueError(f"unknown meta fields: {sorted(bad)}")
        with self._mu:
            self.dir.mkdir(parents=True, exist_ok=True)
            meta = self.read_meta() or {}
            meta.update(fields)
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


def _without(data, doc_id: str):
    """A saved listing's data without the document doc_id (a list of documents, or contents with them)."""
    if isinstance(data, list):
        return [x for x in data if not (isinstance(x, dict) and x.get("id") == doc_id)]
    if isinstance(data, dict) and isinstance(data.get("documents"), list):
        return {**data, "documents": _without(data["documents"], doc_id)}
    return data


class Forgotten(NamedTuple):
    """What `forget_document` did. outcome: REMOVED (store and saved rows gone; `copy` is the kept copy of the
    changes never sent, if there were any), OPEN (the part is open here: its store stays with it, and so do its
    rows) or UNKEPT (its changes never sent could not be read or copied: the store and its rows stay)."""

    outcome: str
    copy: Path | None = None


REMOVED, OPEN, UNKEPT = "removed", "open", "unkept"


def forget_document(host: str, doc_id: str) -> Forgotten:
    """The server says the document is gone (deleted, or no longer this account's to see): remove its store and
    take it out of every saved listing. Changes in the store never sent are kept first as a copy in Sync copies
    (copies.keep_unsent). When the part is open here, or what waits in its store cannot be read or kept, nothing
    is removed (unsent work is never deleted without a copy, and the part stays listed so it can be opened)."""
    try:
        st = DocStore(host, doc_id)
    except StoreInUse:
        return Forgotten(OPEN)
    try:
        from openswx.collab import copies
        try:
            copy = copies.keep_unsent(st)
        except Exception:  # noqa: BLE001 - unreadable, newer, damaged, or the copy not written: keep the store
            log.warning("the store of %s holds work that could not be kept as a copy: left as it is", doc_id,
                        exc_info=True)
            return Forgotten(UNKEPT)
        st.remove()
    finally:
        st.close()
    with _LISTING_MU:
        d = cached_listing(host)
        changed = False
        for kind in ("documents", "contents"):
            for key, kept in (d.get(kind) or {}).items():
                if isinstance(kept, dict) and "data" in kept:
                    new = _without(kept["data"], doc_id)
                    if new != kept["data"]:
                        kept["data"], changed = new, True
        if changed:
            _write_listings(host, d)
    return Forgotten(REMOVED, copy)
