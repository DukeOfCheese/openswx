"""The local store of one cloud part: what a restart needs to go on with the changes not yet answered.

Kept in `<home>/collab/docs/<server host>/<document id>/` (home: OPENSWX_HOME, else ~/.openswx):

    snapshot.bin   the engine's `save()` state; replaced whole (temporary file, fsync, rename)
    queue.bin      the records of local changes made since the snapshot, each `>I` length + bytes
    meta.json      name, project id, project name, role, client id, format version

and, per server, `<host>/listings.json`: the last organisations, projects and documents the Cloud tab saw.

Order that makes a crash at any point safe (the engine README's "Contract for the app"):
  * `append` writes a record and fsyncs before the command returns to the user;
  * `snapshot` makes the new snapshot durable BEFORE it truncates the queue. A crash between the two leaves
    records the snapshot already covers; `Engine.load` skips them.
A crash in the middle of an append leaves a torn last record: `load` drops it (and cuts it off the file).

Durability per OS: file contents are fsynced everywhere; on POSIX the folder is fsynced too, after a rename
or when a file is created, so the name itself survives a power cut. Windows cannot open a folder to flush
it; there `os.replace` is the best available, and a leftover `.tmp` is never read (the old file is whole).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import struct
import threading
from pathlib import Path

from openswx.collab import ids

FORMAT = 1
_LEN = struct.Struct(">I")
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


def _write_atomic(p: Path, data: bytes) -> None:
    tmp = p.with_name(p.name + ".tmp")
    with open(tmp, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, p)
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


class DocStore:
    def __init__(self, host: str, doc_id: str):
        self.host, self.doc_id = _safe_host(host), _safe_doc_id(doc_id)
        self.dir = ids.folder() / "docs" / self.host / self.doc_id
        self._mu = threading.Lock()

    @property
    def _snapshot(self) -> Path:
        return self.dir / "snapshot.bin"

    @property
    def _queue(self) -> Path:
        return self.dir / "queue.bin"

    def _make_dir(self) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)

    def append(self, record: bytes) -> None:
        """Add one record to the queue and flush it to disk before returning."""
        if not isinstance(record, (bytes, bytearray)) or not record or len(record) > MAX_RECORD:
            raise ValueError("not a record")
        with self._mu:
            self._make_dir()
            new = not self._queue.exists()
            with open(self._queue, "ab") as fh:
                fh.write(_LEN.pack(len(record)) + bytes(record))  # (one write: a tear leaves a short tail)
                fh.flush()
                os.fsync(fh.fileno())
            if new:
                _fsync_dir(self.dir)

    def snapshot(self, engine_state: bytes) -> None:
        """Make `engine_state` the snapshot (durably), and only then empty the queue it covers."""
        with self._mu:
            self._make_dir()
            _write_atomic(self._snapshot, bytes(engine_state))
            if self._queue.exists():
                with open(self._queue, "r+b") as fh:
                    fh.truncate(0)
                    fh.flush()
                    os.fsync(fh.fileno())

    def load(self) -> tuple[bytes, list[bytes]] | None:
        """`(snapshot, records)` for `Engine.load`, or None when nothing was saved. A torn last record is
        dropped (and cut from the file, so what is appended next does not follow garbage)."""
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
            while at + _LEN.size <= len(data):
                (n,) = _LEN.unpack_from(data, at)
                if n == 0 or n > MAX_RECORD or at + _LEN.size + n > len(data):
                    break
                records.append(data[at + _LEN.size: at + _LEN.size + n])
                at += _LEN.size + n
            if at < len(data):
                with open(self._queue, "r+b") as fh:
                    fh.truncate(at)
                    fh.flush()
                    os.fsync(fh.fileno())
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
            self._make_dir()
            meta = self.read_meta() or {}
            meta.update(fields)
            meta["format"] = FORMAT
            _write_atomic(self.dir / "meta.json", json.dumps(meta).encode("utf-8"))
            return meta

    def remove(self) -> None:
        with self._mu:
            shutil.rmtree(self.dir, ignore_errors=True)


def cached_listing(host: str) -> dict:
    """The last listings saved for a server: `{kind: {key: data}}` (empty when none or unreadable)."""
    try:
        d = json.loads((_server_folder(host) / "listings.json").read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


_LISTING_MU = threading.Lock()


def save_listing(host: str, kind: str, key: str, data) -> None:
    """Remember `data` as the `kind` listing (organisations, projects, documents) under `key` (an
    organisation or project id, or "" for the top)."""
    if not isinstance(kind, str) or not isinstance(key, str):
        raise ValueError("kind and key are text")
    with _LISTING_MU:
        d = cached_listing(host)
        if not isinstance(d.get(kind), dict):
            d[kind] = {}
        d[kind][key] = data
        folder = _server_folder(host)
        folder.mkdir(parents=True, exist_ok=True)
        _write_atomic(folder / "listings.json", json.dumps(d).encode("utf-8"))
