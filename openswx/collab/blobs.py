"""Large strings (in practice the `brep` of imported features) travel as content-addressed blobs.

Protocol 2 ("Turning collaboration on", the blob routes, `missing_blob`): every string of at least BLOB_MIN
characters anywhere in a document is replaced by a reference `{"$blob": "<sha256 of its UTF-8 bytes>", "len":
<its length in characters>}` (the 0.1.x client's shape and threshold); identical strings share one blob. The bytes
go to the project with `POST /api/projects/{id}/blobs/missing` (which of these does the server lack?) and
`PUT /api/projects/{id}/blobs/{sha}`, and come back with `GET .../blobs/{sha}`.

How the client uses them (doc.py, net.py):
  * The engine only ever sees references: the document handed to `local_change` is externalized first, so its
    `live()` and `confirmed()`, the records, the snapshot and every frame carry references, never the strings.
  * The open PartDocument only ever sees strings: operations and `live()` are internalized just before they are
    applied to it.
  * The bytes of every blob a part uses are kept in its store folder (`blobs/<sha>`), written and fsynced before
    the record that refers to them, so an offline queue survives a restart; a part without a store keeps them in
    a temporary folder for as long as it is open. A bounded in-memory LRU sits in front of the files.
  * The network uploads the blobs a change names before the change goes out, and fetches the blobs a frame
    from the server refers to before the client sees the frame (net.py `_outgoing` / `_incoming`).
"""

from __future__ import annotations

import collections
import hashlib
import logging
import os
import re
import shutil
import tempfile
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import quote
from typing import Any

log = logging.getLogger("openswx.collab")

BLOB_MIN = 16384  # strings at least this long travel as blobs (the 0.1.x client's threshold)
CACHE_BYTES = 256 * 2**20  # blob bytes kept in memory per part (the files hold the rest)
MISSING_BATCH = 2000  # hashes per `blobs/missing` call (the server's limit)
MAX_BLOB = 256 * 2**20  # a download is never read past this (the server's default max_blob_bytes)
GC_GRACE = 600.0  # seconds a blob written here is kept although nothing refers to it yet (`collect`)
MAX_MISMATCHES = 3  # downloads of one blob in a row whose bytes do not match its hash before it is refused for good
_SHA = re.compile(r"[0-9a-f]{64}")
# A reference in a MessagePack frame: the 5-character key "$blob" followed by a 64-character string (str8, str16 or
# str32 header). Bytes that only look like one (a "$blob" string followed by a hash in a list) are filtered by the
# callers: only blobs held here are uploaded, and a frame is decoded before anything it seems to name is fetched.
_FRAME_REF = re.compile(rb"\xa5\$blob(?:\xd9\x40|\xda\x00\x40|\xdb\x00\x00\x00\x40)([0-9a-f]{64})")


class MissingBlob(LookupError):
    """A reference whose bytes are not here (neither in memory nor in the part's folder)."""

    def __init__(self, sha: str):
        super().__init__(f"the blob {sha[:12]}... is not on this computer")
        self.sha = sha


class TransferError(Exception):
    """An upload or download that did not work. `final`: the server refused it (sending again as it is will not
    help); otherwise a network failure or a busy server."""

    def __init__(self, message: str, final: bool = False):
        super().__init__(message)
        self.final = final


def sha_of(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def is_ref(v: Any) -> bool:
    """`{"$blob": <text>}` or `{"$blob": <text>, "len": ...}`: the server's own test (content.rs)."""
    return isinstance(v, dict) and isinstance(v.get("$blob"), str) and set(v) <= {"$blob", "len"}


def refs(obj: Any) -> set[str]:
    """The hashes of every reference in `obj` (well-formed ones only)."""
    out: set[str] = set()
    stack = [obj]
    while stack:
        v = stack.pop()
        if isinstance(v, dict):
            if is_ref(v):
                if _SHA.fullmatch(v["$blob"]):
                    out.add(v["$blob"])
            else:
                stack.extend(v.values())
        elif isinstance(v, (list, tuple)):
            stack.extend(v)
    return out


def ref_lengths(obj: Any) -> dict[str, int | None]:
    """sha -> the largest `len` its references in `obj` give (None when none gives a usable one)."""
    out: dict[str, int | None] = {}
    stack = [obj]
    while stack:
        v = stack.pop()
        if isinstance(v, dict):
            if is_ref(v):
                sha, n = v["$blob"], v.get("len")
                if _SHA.fullmatch(sha):
                    ok = n if isinstance(n, int) and not isinstance(n, bool) and n > 0 else None
                    have = out.get(sha)
                    out[sha] = ok if have is None else max(have, ok or 0)
            else:
                stack.extend(v.values())
        elif isinstance(v, (list, tuple)):
            stack.extend(v)
    return out


def download_limit(length: int | None) -> int:
    """The most bytes a download may have: 4 per character of its reference (UTF-8), never above MAX_BLOB."""
    return MAX_BLOB if length is None else min(MAX_BLOB, 4 * length)


def frame_refs(frame: bytes) -> list[str]:
    """The hashes a MessagePack frame seems to refer to, in order, each once (cheap: no decoding)."""
    if b"$blob" not in frame:
        return []
    return list(dict.fromkeys(m.decode("ascii") for m in _FRAME_REF.findall(frame)))


def externalize(obj: Any, sink: dict[str, bytes], min_len: int = BLOB_MIN) -> Any:
    """A copy of `obj` with every long string replaced by its reference; the bytes go to `sink` (sha -> bytes)."""
    if isinstance(obj, str):
        if len(obj) >= min_len:
            data = obj.encode("utf-8")
            sha = sha_of(data)
            sink[sha] = data
            return {"$blob": sha, "len": len(obj)}
        return obj
    if isinstance(obj, dict):
        return {k: externalize(v, sink, min_len) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [externalize(v, sink, min_len) for v in obj]
    return obj


def _fsync_dir(p: Path) -> None:
    if os.name != "nt":
        fd = os.open(p, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


class Blobs:
    """The blobs of one cloud part: files in `folder` (the part's store folder's `blobs/`; a temporary folder,
    removed by `close`, when the part has no store) behind an in-memory LRU of at most `limit` bytes. Safe to
    use from any thread."""

    def __init__(self, folder: Path | None = None, limit: int = CACHE_BYTES, min_len: int = BLOB_MIN):
        self.temporary = folder is None
        self.folder = Path(tempfile.mkdtemp(prefix="openswx-blobs-")) if folder is None else Path(folder)
        self.limit, self.min_len = limit, min_len
        self._mu = threading.Lock()
        self._lru: collections.OrderedDict[str, bytes] = collections.OrderedDict()
        self._lru_bytes = 0
        self._pinned: dict[str, bytes] = {}  # (a temporary folder that could not be written: memory only)
        # id(string) -> (the string, its sha): a string seen before is not hashed again. The string itself is held,
        # so its id is not reused while the entry lives; a whole-document pass drops the strings it did not see.
        self._ids: dict[int, tuple[str, str]] = {}
        self._put_at: dict[str, float] = {}  # (sha -> monotonic time it was last put here: `collect` leaves it)

    # ------------------------------------------------------------------------------------------- the bytes

    def _path(self, sha: str) -> Path:
        if not _SHA.fullmatch(sha):
            raise ValueError("not a blob hash")
        return self.folder / sha

    def _remember(self, sha: str, data: bytes) -> None:
        if len(data) > self.limit:
            return
        with self._mu:
            if sha in self._lru:
                self._lru.move_to_end(sha)
                return
            self._lru[sha] = data
            self._lru_bytes += len(data)
            while self._lru_bytes > self.limit and len(self._lru) > 1:
                _, old = self._lru.popitem(last=False)
                self._lru_bytes -= len(old)

    def has(self, sha: str) -> bool:
        with self._mu:
            if sha in self._lru or sha in self._pinned:
                return True
        try:
            return self._path(sha).is_file()
        except ValueError:
            return False

    def missing(self, shas) -> list[str]:
        """Those of `shas` that are not here."""
        return [s for s in shas if not self.has(s)]

    def put(self, sha: str, data: bytes) -> None:
        """Keep a blob: its file written and fsynced (temporary name, then renamed) before this returns. A disk
        failure is raised, except for a part without a store, which then keeps the bytes in memory."""
        data = bytes(data)
        p = self._path(sha)
        with self._mu:
            self._put_at[sha] = time.monotonic()
        if not p.is_file():
            tmp = p.with_name(f".{sha}.{uuid.uuid4().hex[:8]}.tmp")
            try:
                self.folder.mkdir(parents=True, exist_ok=True)
                with open(tmp, "wb") as fh:
                    fh.write(data)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp, p)
                _fsync_dir(self.folder)
            except OSError:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
                if not self.temporary:
                    raise
                log.warning("could not write a blob to %s: kept in memory", self.folder)
                with self._mu:
                    self._pinned[sha] = data
        self._remember(sha, data)

    def get(self, sha: str) -> bytes | None:
        """A blob's bytes, or None when it is not here. A file whose bytes do not match its hash (damaged on disk)
        is not here: it is moved aside (`.<sha>.damaged`), so the blob is fetched or written again."""
        with self._mu:
            data = self._lru.get(sha)
            if data is not None:
                self._lru.move_to_end(sha)
                return data
            data = self._pinned.get(sha)
            if data is not None:
                return data
        try:
            data = self._path(sha).read_bytes()
        except (OSError, ValueError):
            return None
        if sha_of(data) != sha:
            log.warning("the blob file %s... does not match its hash: treated as missing", sha[:12])
            self._drop(sha)
            return None
        self._remember(sha, data)
        return data

    def _drop(self, sha: str) -> None:
        """Forget a blob whose bytes are bad (memory, and its file moved aside)."""
        with self._mu:
            old = self._lru.pop(sha, None)
            if old is not None:
                self._lru_bytes -= len(old)
            self._pinned.pop(sha, None)
        try:
            p = self._path(sha)
            os.replace(p, p.with_name(f".{sha}.damaged"))
        except (OSError, ValueError):
            pass

    def touch(self, shas) -> None:
        """`collect` leaves these for GC_GRACE seconds from now (a rolled-back change's blobs, about to go into a
        kept copy or a Sync issue's saved versions)."""
        now = time.monotonic()
        with self._mu:
            for sha in shas:
                self._put_at[sha] = now

    def collect(self, keep: set[str]) -> int:
        """Remove the blob files (and what memory holds of them) whose hash is not in `keep`, except those put here
        in the last GC_GRACE seconds: a change or a frame about to refer to them (a local change's blobs are put
        before its record is appended; a frame's are fetched before the client sees it). A temporary folder is left
        alone. How many files went."""
        if self.temporary:
            return 0
        now = time.monotonic()
        try:
            names = [q.name for q in self.folder.iterdir()]
        except (FileNotFoundError, NotADirectoryError):
            return 0
        doomed: set[str] = set()
        with self._mu:  # (what memory holds of them first, in one pass: the strings known by id are filtered once)
            for name in names:
                if not _SHA.fullmatch(name) or name in keep:
                    continue
                at = self._put_at.get(name)
                if at is not None and now - at < GC_GRACE:
                    continue
                old = self._lru.pop(name, None)
                if old is not None:
                    self._lru_bytes -= len(old)
                self._put_at.pop(name, None)
                doomed.add(name)
            if doomed:
                self._ids = {k: v for k, v in self._ids.items() if v[1] not in doomed}
        gone = 0
        for name in sorted(doomed):
            with self._mu:
                if name in self._put_at:  # (put again since it was chosen: about to be referred to)
                    continue
            try:
                (self.folder / name).unlink()
                gone += 1
            except FileNotFoundError:
                pass
            except OSError:
                log.warning("could not remove the blob file %s...", name[:12])
        return gone

    # ------------------------------------------------------------------------------------------ documents

    def externalize(self, obj: Any, full: bool = False) -> Any:
        """A copy of `obj` with every long string replaced by its reference. Each blob not yet here is kept (`put`:
        on disk) before this returns, so a record made from the result never refers to bytes that are not saved.
        A string already seen (the same object) is not hashed again. `full`: `obj` is the whole document, and
        strings it no longer holds are forgotten."""
        seen: dict[int, tuple[str, str]] | None = {} if full else None
        out = self._ext(obj, seen)
        if seen is not None:
            with self._mu:
                self._ids = seen
        return out

    def _ext(self, obj: Any, seen: dict | None) -> Any:
        if isinstance(obj, str):
            if len(obj) < self.min_len:
                return obj
            with self._mu:
                hit = self._ids.get(id(obj))
                if hit is not None and hit[0] is obj:  # (about to be referred to: `collect` leaves it)
                    self._put_at[hit[1]] = time.monotonic()
            if hit is not None and hit[0] is obj:
                sha = hit[1]
            else:
                data = obj.encode("utf-8")
                sha = sha_of(data)
                with self._mu:  # (before `has`: a file found here is not collected before the record refers to it)
                    self._put_at[sha] = time.monotonic()
                if not self.has(sha):
                    self.put(sha, data)
                with self._mu:
                    self._ids[id(obj)] = (obj, sha)
            if seen is not None:
                seen[id(obj)] = (obj, sha)
            return {"$blob": sha, "len": len(obj)}
        if isinstance(obj, dict):
            if is_ref(obj):
                return dict(obj)
            return {k: self._ext(v, seen) for k, v in obj.items()}
        if isinstance(obj, (list, tuple)):
            return [self._ext(v, seen) for v in obj]
        return obj

    def internalize(self, obj: Any, strict: bool = True) -> Any:
        """A copy of `obj` with every reference replaced by its string. A blob that is not here raises MissingBlob
        (`strict`), or leaves its reference as it is. Containers without references are returned as they are."""
        if not self._has_refs(obj):
            return obj
        return self._int(obj, strict)

    def _has_refs(self, obj: Any) -> bool:
        stack = [obj]
        while stack:
            v = stack.pop()
            if isinstance(v, dict):
                if is_ref(v):
                    return True
                stack.extend(v.values())
            elif isinstance(v, (list, tuple)):
                stack.extend(v)
        return False

    def _int(self, obj: Any, strict: bool) -> Any:
        if isinstance(obj, dict):
            if is_ref(obj):
                sha = obj["$blob"]
                data = self.get(sha) if _SHA.fullmatch(sha) else None
                if data is None:
                    if strict:
                        raise MissingBlob(sha)
                    return dict(obj)
                try:
                    s = data.decode("utf-8")
                except UnicodeDecodeError:  # (bytes that are not the string they stand for: not here)
                    self._drop(sha)
                    if strict:
                        raise MissingBlob(sha) from None
                    return dict(obj)
                with self._mu:  # (the string the part will hold: not hashed again when it is sent back)
                    self._ids[id(s)] = (s, sha)
                return s
            return {k: self._int(v, strict) for k, v in obj.items()}
        if isinstance(obj, (list, tuple)):
            return [self._int(v, strict) for v in obj]
        return obj

    def close(self) -> None:
        """A temporary folder is removed (a store's folder stays: the store owns it)."""
        with self._mu:
            self._lru.clear()
            self._lru_bytes = 0
            self._ids = {}
        if self.temporary:
            shutil.rmtree(self.folder, ignore_errors=True)


# ------------------------------------------------------------------------------------------------ HTTP


def _q(part: str) -> str:
    """One path segment, quoted (a project id is the server's, but never trusted to be URL-safe)."""
    return quote(str(part), safe="")


def _detail(r) -> str:
    try:
        d = r.json()
        if isinstance(d, dict) and d.get("message"):
            return str(d["message"])
    except ValueError:
        pass
    return f"HTTP {r.status_code}"


def _check(r, what: str) -> None:
    """A refusal (too large, no access, not a hash) is final; a server error, a busy server, an expired session
    or a stalled upload is worth trying again."""
    if r.status_code < 300:
        return
    final = r.status_code not in (400, 401, 408, 421, 425, 429) and r.status_code < 500
    raise TransferError(f"{what}: {_detail(r)}", final)


class Http:
    """The blob routes of a project, for the network thread (async, httpx). `transport`: for tests."""

    def __init__(self, transport=None, timeout: float = 120.0):
        self.transport, self.timeout = transport, timeout
        self._mismatches: dict[str, int] = {}  # sha -> downloads in a row whose bytes did not match it

    def _client(self, server: str, token: str, project: str):
        """A client at the address of the project's region (regions.py; no redirect is followed)."""
        import httpx

        from openswx.collab import regions
        kw = {"transport": self.transport} if self.transport is not None else {}
        return httpx.AsyncClient(base_url=regions.of(server).base_for(f"/api/projects/{_q(project)}/blobs"),
                                 headers={"Authorization": f"Bearer {token}"}, timeout=self.timeout, **kw)

    @staticmethod
    def _moved(server: str, project: str, r) -> None:
        """A 421 (another region): the address it names, when allowed, is where the next try goes."""
        if r.status_code != 421:
            return
        from openswx.collab import regions
        try:
            body = r.json()
            body = body.get("detail", body)
            regions.of(server).moved(f"/api/projects/{_q(project)}/blobs", body.get("api_base"))
        except (ValueError, RecursionError, AttributeError):
            pass

    async def missing(self, server: str, token: str, project: str, shas: list[str]) -> list[str]:
        import httpx
        out: list[str] = []
        try:
            async with self._client(server, token, project) as c:
                for i in range(0, len(shas), MISSING_BATCH):
                    r = await c.post(f"/api/projects/{_q(project)}/blobs/missing", json=shas[i:i + MISSING_BATCH])
                    self._moved(server, project, r)
                    _check(r, "asking which blobs the server lacks")
                    got = r.json()
                    out += [s for s in got if isinstance(s, str)] if isinstance(got, list) else []
        except httpx.HTTPError as exc:
            raise TransferError(f"cannot reach the collaboration server: {type(exc).__name__}") from exc
        return out

    async def put(self, server: str, token: str, project: str, sha: str, data: bytes) -> None:
        import httpx
        try:
            async with self._client(server, token, project) as c:
                r = await c.put(f"/api/projects/{_q(project)}/blobs/{_q(sha)}", content=data,
                                headers={"Content-Type": "application/octet-stream"})
        except httpx.HTTPError as exc:
            raise TransferError(f"cannot reach the collaboration server: {type(exc).__name__}") from exc
        self._moved(server, project, r)
        _check(r, "uploading an imported body")

    async def get(self, server: str, token: str, project: str, sha: str, limit: int = MAX_BLOB) -> bytes:
        """The blob's bytes, read as they come and cut off past `limit` (a final error: never stored)."""
        import httpx
        try:
            async with self._client(server, token, project) as c:
                async with c.stream("GET", f"/api/projects/{_q(project)}/blobs/{_q(sha)}") as r:
                    if r.status_code >= 300:
                        await r.aread()
                        self._moved(server, project, r)
                        _check(r, "downloading an imported body")
                    chunks, size = [], 0
                    async for chunk in r.aiter_bytes():
                        size += len(chunk)
                        if size > limit:
                            raise TransferError("downloading an imported body: it is larger than its reference says "
                                                f"(over {limit} bytes)", final=True)
                        chunks.append(chunk)
        except httpx.HTTPError as exc:
            raise TransferError(f"cannot reach the collaboration server: {type(exc).__name__}") from exc
        data = b"".join(chunks)
        if sha_of(data) != sha:
            n = self._mismatches[sha] = self._mismatches.get(sha, 0) + 1
            if n >= MAX_MISMATCHES:  # (a server that keeps sending the wrong bytes: trying again will not help)
                self._mismatches.pop(sha, None)
                raise TransferError(f"downloading an imported body: the server sent bytes that do not match their "
                                    f"hash {n} times in a row", final=True)
            raise TransferError("downloading an imported body: the bytes do not match their hash")
        self._mismatches.pop(sha, None)
        return data


def upload(client, project: str, sink: dict[str, bytes]) -> None:
    """Upload the blobs of `sink` that the project lacks, with a signed-in httpx.Client (collab_enable, before
    the document is created). Raises TransferError."""
    if not sink:
        return
    shas = sorted(sink)
    lacking: list[str] = []
    for i in range(0, len(shas), MISSING_BATCH):
        r = client.post(f"/api/projects/{_q(project)}/blobs/missing", json=shas[i:i + MISSING_BATCH])
        _check(r, "asking which blobs the server lacks")
        got = r.json()
        lacking += [s for s in got if isinstance(s, str) and s in sink] if isinstance(got, list) else []
    for sha in lacking:
        r = client.put(f"/api/projects/{_q(project)}/blobs/{sha}", content=sink[sha],
                       headers={"Content-Type": "application/octet-stream"})
        _check(r, "uploading an imported body")
