"""The state cache: documents of other cloud parts (and assemblies) at the exact states a cloud assembly pins.

A state of a document never changes, so it is kept as it came: `<home>/collab/docs/<host>/states/<doc>/<seq>.json`
(the content, with blob references), `blobs/<sha>` (shared by every state that refers to them) and `index.json`
(`{"<doc>/<seq>": {"bytes", "used", "blobs"}}`: what trimming needs). Nothing here trusts a name the server sent: a
document id is 32 lowercase hex digits and a seq a non-negative integer (`asmform.valid_ref`), a blob hash 64 hex digits.
A file that cannot be read is removed and the state is fetched again. Safe to use from any thread.
"""

from __future__ import annotations

import copy
import json
import logging
import re
import shutil
import sys
import threading
import time
from pathlib import Path

from openswx.collab import asmform, ids
from openswx.collab import blobs as B
from openswx.collab.store import StoreCorrupt, StoreInUse, _safe_host, _write_atomic

log = logging.getLogger("openswx.collab")

MB = 2**20
MEMORY_BLOBS = 64 * MB  # blob bytes kept in memory by a cache (the files hold the rest)


class Gone(Exception):
    """The server says the document is not there for us (404): deleted, or no access."""


class Offline(Exception):
    """No answer from the server (network failure, 5xx, or an answer that makes no sense)."""


class Unusable(Offline):
    """An answer that can never be used as it is (not a document, nested too deeply, refused by the cache, not the
    state asked for): asking again on this connection would get the same, so it is not retried until the next one."""


_LOCKS: dict[str, threading.RLock] = {}  # (cache folder -> the lock every StateCache of it shares)
_LOCKS_MU = threading.Lock()
_FILE = re.compile(r"(0|[1-9][0-9]*)\.json", re.ASCII)
_DIGITS = re.compile(r"[0-9]+", re.ASCII)


def _lock_for(root: Path) -> threading.RLock:
    with _LOCKS_MU:
        return _LOCKS.setdefault(str(root), threading.RLock())


_CACHES: dict[str, "StateCache"] = {}  # (cache folder -> the one StateCache of it in this process: `cache_for`)


def cache_for(host: str) -> "StateCache":
    """The state cache of `host`: one instance (one index in memory) per cache folder in this process, so that one
    user's save never drops what another wrote, nor the times states were last used."""
    root = str(ids.folder() / "docs" / _safe_host(host) / "states")
    with _LOCKS_MU:
        got = _CACHES.get(root)
    if got is None:
        made = StateCache(host)
        with _LOCKS_MU:
            got = _CACHES.setdefault(root, made)
    return got


def _valid(doc, seq) -> bool:
    return asmform.valid_ref({"document": doc, "seq": seq}) is not None


class StateCache:
    """The states of one server kept on this computer (the app uses one per server: `cache_for`)."""

    def __init__(self, host: str):
        self.host = _safe_host(host)
        self.root = ids.folder() / "docs" / self.host / "states"
        self.blobs = B.Blobs(self.root / "blobs", limit=MEMORY_BLOBS)
        self._mu = _lock_for(self.root)
        self._dirty = False  # (`used` changed by reads: written with the next index save)
        self._index: dict[str, dict] | None = None
        self._clock = 0.0
        self.bytes_added = 0  # what `put` wrote since this object was made

    # ------------------------------------------------------------------------------------------ the index

    def _tick(self) -> float:
        self._clock = max(time.time(), self._clock + 1e-6)
        return self._clock

    def _load(self) -> dict[str, dict]:
        if self._index is None:
            idx: dict[str, dict] = {}
            try:
                raw = json.loads((self.root / "index.json").read_text(encoding="utf-8"))
            except (OSError, ValueError, RecursionError):
                raw = {}
            for k, v in (raw.items() if isinstance(raw, dict) else ()):
                try:
                    doc, _, seq = k.partition("/")
                    if (_DIGITS.fullmatch(seq) and _valid(doc, int(seq)) and isinstance(v, dict)
                            and isinstance(v.get("bytes"), int) and isinstance(v.get("used"), (int, float))
                            and isinstance(v.get("blobs"), list)
                            and all(isinstance(x, str) and B._SHA.fullmatch(x) for x in v["blobs"])):
                        idx[k] = {"bytes": v["bytes"], "used": float(v["used"]), "blobs": list(v["blobs"])}
                except (TypeError, ValueError, AttributeError):
                    continue  # (a damaged entry: found again by the scan below)
            self._index = idx
            self._scan()
        return self._index

    def _scan(self) -> None:
        """Make the index agree with the files: a state file it does not know is added (its bytes, blobs and time read
        from the file; an unreadable one is removed), an entry whose file is gone is forgotten. So every state on disk
        is counted and trimmable, whatever damaged the index or whichever StateCache instance wrote the file."""
        idx = self._index
        on_disk: set[str] = set()
        try:
            docs = [q for q in self.root.iterdir() if q.is_dir() and q.name != "blobs"]
        except OSError:
            docs = []
        for d in docs:
            if not asmform.valid_ref({"document": d.name, "seq": 0}):
                continue
            try:
                files = list(d.iterdir())
            except OSError:
                continue
            for f in files:
                m = _FILE.fullmatch(f.name)
                if m is None or not _valid(d.name, int(m.group(1))):
                    continue
                key = f"{d.name}/{int(m.group(1))}"
                on_disk.add(key)
                if key in idx:
                    continue
                try:
                    data = f.read_bytes()
                    content = json.loads(data)
                    if not isinstance(content, dict):
                        raise ValueError("not an object")
                    idx[key] = {"bytes": len(data), "used": f.stat().st_mtime, "blobs": sorted(B.refs(content))}
                except (OSError, ValueError, RecursionError):
                    on_disk.discard(key)
                    try:
                        f.unlink()
                    except OSError:
                        pass
        for k in [k for k in idx if k not in on_disk]:
            del idx[k]

    def _save_index(self) -> None:
        self._dirty = False
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            _write_atomic(self.root / "index.json", json.dumps(self._load()).encode("utf-8"))
        except OSError:
            log.warning("could not write the state cache's index in %s", self.root)

    def _path(self, doc: str, seq: int) -> Path:
        if not _valid(doc, seq):
            raise ValueError("not a document state")
        return self.root / doc / f"{seq}.json"

    # ------------------------------------------------------------------------------------------- reading

    def has(self, doc: str, seq: int) -> bool:
        if not _valid(doc, seq):
            return False
        with self._mu:
            return self._path(doc, seq).is_file()

    def known(self, doc: str, seq: int) -> bool:
        """Whether the index lists the state: no file system call once the index is loaded (a listing's label may be
        stale until the next open, which resolves the tree for real with `has`)."""
        if not _valid(doc, seq):
            return False
        with self._mu:
            return f"{doc}/{seq}" in self._load()

    def get(self, doc: str, seq: int) -> dict | None:
        """The state's content with its blobs back in, or None (not kept; a file that cannot be read is removed)."""
        if not _valid(doc, seq):
            return None
        with self._mu:
            p = self._path(doc, seq)
            try:
                raw = p.read_bytes()
            except FileNotFoundError:
                if self._load().pop(f"{doc}/{seq}", None) is not None:
                    self._save_index()
                return None
            except OSError:
                return None
            try:
                content = json.loads(raw)
                if not isinstance(content, dict):
                    raise ValueError("not an object")
                content = self.blobs.internalize(content)
            except (ValueError, B.MissingBlob, RecursionError):
                log.warning("a kept state of %s is unreadable: removed", doc)
                self._remove(doc, seq)
                self._save_index()
                return None
            entry = self._load().get(f"{doc}/{seq}")
            if entry is not None:
                entry["used"] = self._tick()
                self._dirty = True
            return content

    def internalize(self, content: dict) -> dict:
        """`content` (with references) with its blobs back in (`B.MissingBlob` when one is not here)."""
        return self.blobs.internalize(content)

    # ------------------------------------------------------------------------------------------ writing

    def put(self, doc: str, seq: int, content: dict, blobs: dict[str, bytes]) -> None:
        """Keep a state: its blobs first (fsynced), then its content, atomically. ValueError for an id that is not a
        document id, a bad seq, a bad blob hash or bytes that do not match their hash."""
        p = self._path(doc, seq)  # (ValueError)
        if not isinstance(content, dict):
            raise ValueError("a state is an object")
        for sha, data in blobs.items():
            if not isinstance(sha, str) or not B._SHA.fullmatch(sha):
                raise ValueError("not a blob hash")
            if B.sha_of(bytes(data)) != sha:
                raise ValueError("a blob's bytes do not match its hash")
        data = json.dumps(content, separators=(",", ":")).encode("utf-8")
        with self._mu:
            for sha, b in blobs.items():
                self.blobs.put(sha, b)
            p.parent.mkdir(parents=True, exist_ok=True)
            _write_atomic(p, data)
            self._load()[f"{doc}/{seq}"] = {"bytes": len(data), "used": self._tick(), "blobs": sorted(B.refs(content))}
            self._save_index()
            self.bytes_added += len(data) + sum(len(b) for b in blobs.values())

    def _remove(self, doc: str, seq: int) -> None:
        try:
            self._path(doc, seq).unlink(missing_ok=True)
        except OSError:
            pass
        self._load().pop(f"{doc}/{seq}", None)

    def _collect_blobs(self) -> None:
        """Remove the blob files no kept state refers to."""
        used = {s for e in self._load().values() for s in e["blobs"]}
        try:
            names = [q for q in self.blobs.folder.iterdir()]
        except OSError:
            return
        for q in names:
            if B._SHA.fullmatch(q.name) and q.name not in used:
                try:
                    q.unlink()
                except OSError:
                    pass

    def drop(self, doc: str) -> int:
        """Forget every state of a document; how many there were."""
        if not (isinstance(doc, str) and asmform.valid_ref({"document": doc, "seq": 0})):
            return 0
        with self._mu:
            self._load()
            self._scan()
            n = sum(1 for k in list(self._load()) if k.startswith(doc + "/"))
            for k in [k for k in self._load() if k.startswith(doc + "/")]:
                del self._load()[k]
            shutil.rmtree(self.root / doc, ignore_errors=True)
            self._collect_blobs()
            self._save_index()
            return n

    # ------------------------------------------------------------------------------------------ the size

    def size(self) -> int:
        """Bytes in use: the kept states and their blob files."""
        with self._mu:
            self._load()
            self._scan()
            total = sum(e["bytes"] for e in self._load().values())
            try:
                for q in self.blobs.folder.iterdir():
                    if B._SHA.fullmatch(q.name):
                        total += q.stat().st_size
            except OSError:
                pass
            return total

    def trim(self, cap_bytes: int, keep: set[tuple[str, int]]) -> int:
        """Remove the least recently used states (never one in `keep`) until the cache fits `cap_bytes`, or only
        `keep` is left, and the blobs nothing refers to any more. How many states went."""
        with self._mu:
            self._load()
            self._scan()
            idx = self._load()
            order = []
            for key, entry in sorted(idx.items(), key=lambda kv: kv[1]["used"]):
                doc, _, seq = key.partition("/")
                if (doc, int(seq)) not in keep:
                    order.append((doc, int(seq), entry["bytes"]))
            gone, at, total = 0, 0, self.size()
            while total > cap_bytes and at < len(order):
                freed, excess = 0, total - cap_bytes
                while at < len(order) and freed < excess:  # (a batch that covers the excess by the states' own bytes)
                    doc, seq, n = order[at]
                    self._remove(doc, seq)
                    freed += n
                    gone += 1
                    at += 1
                self._collect_blobs()  # (what only they used; the blobs may have outweighed them)
                total = self.size()
            if gone or self._dirty:
                self._save_index()
            if gone:
                try:
                    for d in [q for q in self.root.iterdir() if q.is_dir() and q.name != "blobs"]:
                        try:
                            d.rmdir()  # (only when empty)
                        except OSError:
                            pass
                except OSError:
                    pass
            return gone


def cap_bytes() -> int:
    from openswx.system import settings
    return int(settings.get("state_cache_mb")) * MB


def trim_to_setting(cache: StateCache, extra: set[tuple[str, int]] = frozenset()) -> int:
    """Trim to the `state_cache_mb` setting, keeping what assemblies on this computer use (and `extra`)."""
    return cache.trim(cap_bytes(), kept_states(cache.host) | set(extra))


# -------------------------------------------------------------------------------------------- what is kept


def _tree(value) -> set[tuple[str, int]]:
    """The valid [doc, seq] pairs of a `tree` meta value."""
    out: set[tuple[str, int]] = set()
    for pair in value if isinstance(value, list) else ():
        if isinstance(pair, (list, tuple)) and len(pair) == 2:
            r = asmform.valid_ref({"document": pair[0], "seq": pair[1]})
            if r is not None:
                out.add(r)
    return out


def _open_clients(host: str) -> list:
    """The open cloud clients of `host` (none, and nothing imported, while no collab command ran)."""
    doc = sys.modules.get("openswx.collab.doc")
    if doc is None:
        return []
    return [c for c in list(doc.CLIENTS.values()) if getattr(c, "host", None) == _safe_host(host)
            and not getattr(c, "closed", False)]


def kept_states(host: str) -> set[tuple[str, int]]:
    """Every state the assemblies on this computer are pinned to: the `tree` of each assembly store of the server,
    and the tree of each open assembly."""
    out: set[tuple[str, int]] = set()
    try:
        folder = ids.folder() / "docs" / _safe_host(host)
        stores = [q for q in folder.iterdir() if q.is_dir() and q.name != "states"] if folder.is_dir() else []
    except (OSError, ValueError):
        stores = []
    for q in stores:
        try:
            meta = json.loads((q / "meta.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(meta, dict):
            out |= _tree(meta.get("tree"))
    for c in _open_clients(host):
        meta = getattr(c, "meta", None) or {}
        out |= _tree(getattr(c, "tree", None) if getattr(c, "tree", None) is not None else meta.get("tree"))
    return out


def _plain(doc) -> dict:
    return json.loads(json.dumps(doc, default=dict))


_GATES: dict[tuple[str, str], threading.Lock] = {}
_GATES_MU = threading.Lock()


def store_gate(host: str, doc_id: str) -> threading.Lock:
    """One in-process mutex per (host, document) for taking its store: an open (`DocClient._open_store`) and whatever
    else takes a store for a moment (a read of it, an edit of its meta, its removal), which holds the gate until it has
    let the store go. So an open never meets another's store lock and goes online only. Nothing under it takes the
    command lock, waits for the server or takes a gate again."""
    with _GATES_MU:
        return _GATES.setdefault((host, doc_id), threading.Lock())


def from_open_client(host: str, doc_id: str) -> tuple[int, dict] | None:
    """A kept document's confirmed seq and content (blobs back in) from its open client's engine; None when it is not
    open here, or still waits for the server's answer. Memory only: it never touches the disk, so the command lock may
    be held."""
    if not (isinstance(doc_id, str) and asmform.valid_ref({"document": doc_id, "seq": 0})):
        return None
    try:
        for c in _open_clients(host):
            if c.doc_id == doc_id and getattr(c, "engine", None) is not None and getattr(c, "loaded", True):
                with c.mu:
                    seq, content = c.engine.seq, _plain(c.engine.confirmed())
                return seq, _internalized(content, getattr(c, "blobs", None))
    except (OSError, ValueError, RuntimeError, B.MissingBlob):
        return None
    return None


def from_store(host: str, doc_id: str) -> tuple[int, dict] | None:
    """A kept document's confirmed seq and content (blobs back in), for inserting it offline: the open client's engine
    when it is open, else the engine its store loads. None when it is not kept here or cannot be read."""
    if not (isinstance(doc_id, str) and asmform.valid_ref({"document": doc_id, "seq": 0})):
        return None
    try:
        opened = from_open_client(host, doc_id)
        if opened is not None:
            return opened
        from openswx_collab_core import Engine
        from openswx.collab.store import DocStore
        with store_gate(host, doc_id):  # (an open of it meanwhile waits for this short read)
            try:
                store = DocStore(host, doc_id)
            except StoreInUse:
                return None
            try:
                try:
                    loaded = store.load()
                except StoreCorrupt as exc:
                    loaded = (exc.snapshot, exc.records)
                if loaded is None:
                    return None
                eng = Engine.load(*loaded)
                seq, content = eng.seq, _plain(eng.confirmed())
                return seq, _internalized(content, B.Blobs(store.blob_folder, limit=MEMORY_BLOBS))
            finally:
                store.close()
    except (OSError, ValueError, RuntimeError, B.MissingBlob):
        return None


def _internalized(content: dict, blobs) -> dict:
    return blobs.internalize(content) if blobs is not None else copy.deepcopy(content)
