"""Resolving the tree of a cloud assembly: every (document, seq) it pins, level by level, from the state cache first.

Runs off the command lock (it waits for the network): `resolve` refuses to run while this thread holds `APP.lock`.
The limits are the server's and `asmform.fill`'s: the top assembly is level 1 and 16 assembly levels are allowed (a
subassembly that would be level 17 is not used: "no_access"), and at most 4,096 states in all (the rest "no_access").
"""

from __future__ import annotations

import asyncio
import logging
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Callable
from urllib.parse import quote

from openswx import session as S
from openswx.collab import asmform
from openswx.collab import blobs as B
from openswx.collab.states import MB, Gone, Offline, StateCache, cap_bytes, kept_states

log = logging.getLogger("openswx.collab")

TRIM_AFTER = 64 * MB  # a resolve that added more than this trims the cache

Ref = tuple[str, int]
Fetch = Callable[[str, int], tuple[dict, dict[str, bytes]]]


@dataclass
class Resolved:
    states: dict[Ref, dict] = field(default_factory=dict)
    missing: dict[Ref, str] = field(default_factory=dict)  # "no_access" or "not_here"
    kinds: dict[str, str] = field(default_factory=dict)  # document id -> "assembly" or "part"
    contains: set[str] = field(default_factory=set)  # every document id met in the tree


_ONCE: dict[tuple[str, str, int], Future] = {}  # (host, doc, seq) being fetched now: asked of the server once
_ONCE_MU = threading.Lock()


def _once(host: str, key: Ref, work: Callable[[], dict]) -> dict:
    """`work()` for `key`, once at a time per process: a second caller waits for the first one's answer. (A finished
    one is forgotten: the cache holds the state, and a failure is tried again next time.)"""
    k = (host, *key)
    with _ONCE_MU:
        fut = _ONCE.get(k)
        mine = fut is None
        if mine:
            fut = _ONCE[k] = Future()
    if mine:
        try:
            fut.set_result(work())
        except BaseException as exc:  # noqa: BLE001 - handed to every waiter
            fut.set_exception(exc)
        finally:
            with _ONCE_MU:
                _ONCE.pop(k, None)
    return fut.result()


def resolve(roots: list[Ref], cache: StateCache, fetch: Fetch, *, keep_deleted: frozenset[str] = frozenset(),
            workers: int = 8, on_progress: Callable[[int, int], None] | None = None) -> Resolved:
    """The states of `roots` (the refs of the top assembly's components) and of everything below them."""
    if S.lock_held():
        raise RuntimeError("resolving a tree waits for the network: it must not run under the command lock")
    out = Resolved()
    started = cache.bytes_added
    level = 1  # the assembly level whose components the frontier is
    frontier: list[Ref] = list(dict.fromkeys(r for r in roots if asmform.valid_ref({"document": r[0], "seq": r[1]})))
    for doc, _ in frontier:
        out.contains.add(doc)

    def load(key: Ref) -> tuple[dict | None, str | None]:
        doc, seq = key
        got = cache.get(doc, seq)
        if got is not None:
            return got, None

        def work() -> dict:
            content, blobs = fetch(doc, seq)
            if not isinstance(content, dict):
                raise Offline("the server's answer is not a document")
            try:
                cache.put(doc, seq, content, blobs)
                return cache.internalize(content)
            except (OSError, ValueError, B.MissingBlob) as exc:
                raise Offline(f"could not keep the state: {type(exc).__name__}") from exc

        try:
            return _once(cache.host, key, work), None
        except Gone:
            if doc not in keep_deleted:
                cache.drop(doc)
            return None, "no_access"
        except Offline:
            return None, "not_here"

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        while frontier:
            batch: list[Ref] = []
            for key in frontier:
                if key in out.states or key in out.missing or key in batch:
                    continue
                if len(out.states) + len(out.missing) + len(batch) >= asmform.MAX_STATES:
                    out.missing[key] = "no_access"
                    continue
                batch.append(key)
            results = list(pool.map(load, batch))
            nxt: list[Ref] = []
            for key, (state, why) in zip(batch, results):
                if state is None:
                    out.missing[key] = why or "not_here"
                    continue
                is_asm = isinstance(state.get("components"), list)
                out.kinds[key[0]] = "assembly" if is_asm else "part"
                if is_asm and level >= asmform.MAX_NESTING:  # (it would be assembly level 17)
                    out.missing[key] = "no_access"
                    continue
                out.states[key] = state
                if is_asm:
                    for ref in asmform.refs_of(state):
                        out.contains.add(ref[0])
                        nxt.append(ref)
            if on_progress is not None:
                on_progress(len(out.states) + len(out.missing), len(out.states) + len(out.missing) + len(nxt))
            frontier, level = nxt, level + 1
    if cache.bytes_added - started > TRIM_AFTER:
        try:
            cache.trim(cap_bytes(), kept_states(cache.host) | set(out.states))
        except OSError:
            log.warning("could not trim the state cache")
    return out


# ------------------------------------------------------------------------------------------------ HTTP

_PROJECTS: dict[tuple[str, str], str] = {}  # (server, document) -> its project, for the blob routes
_PROJECTS_MU = threading.Lock()


def _project(c, server: str, doc: str, from_answer) -> str:
    with _PROJECTS_MU:
        got = _PROJECTS.get((server, doc))
    if got is not None:
        return got
    p = from_answer if isinstance(from_answer, str) else None
    if p is None:
        r = _get(c, f"/api/documents/{doc}")
        try:
            p = r.json().get("project_id")
        except (ValueError, AttributeError):
            p = None
        if not isinstance(p, str) or not p:
            raise Offline("the server did not say which project the document is in")
    with _PROJECTS_MU:
        _PROJECTS[(server, doc)] = p
    return p


def _get(c, url: str, **kw):
    import httpx
    try:
        r = c.get(url, **kw)
    except httpx.HTTPError as exc:
        raise Offline(f"cannot reach the collaboration server: {type(exc).__name__}") from exc
    if r.status_code == 404:
        raise Gone(url)
    if r.status_code >= 300:  # (5xx, a busy server, an expired session, a refusal that is not "not here")
        raise Offline(f"HTTP {r.status_code}")
    return r


def http_fetch(server: str, cache: StateCache | None = None) -> Fetch:
    """A `fetch` for `resolve`: `GET /api/documents/{id}/content?seq=`, and the blobs the cache lacks (all of them
    without `cache`) through the document's project."""
    from openswx.collab import auth
    http = B.Http()

    def fetch(doc: str, seq: int) -> tuple[dict, dict[str, bytes]]:
        if asmform.valid_ref({"document": doc, "seq": seq}) is None:
            raise Gone(doc)
        with auth.shared(server) as c:
            r = _get(c, f"/api/documents/{quote(doc, safe='')}/content", params={"seq": seq})
            try:
                answer = r.json()
            except ValueError as exc:
                raise Offline("the server's answer is not JSON") from exc
            content = answer.get("content") if isinstance(answer, dict) else None
            if not isinstance(content, dict) or answer.get("seq") != seq:
                raise Offline("the server's answer is not the state asked for")
            lengths = B.ref_lengths(content)
            lacking = [s for s in lengths if cache is None or not cache.blobs.has(s)]
            blobs: dict[str, bytes] = {}
            if lacking:
                info = answer.get("document")
                project = _project(c, server, doc, info.get("project_id") if isinstance(info, dict) else None)
                token = auth.token() or ""
                for sha in lacking:
                    try:
                        blobs[sha] = asyncio.run(http.get(server, token, project, sha, B.download_limit(lengths[sha])))
                    except B.TransferError as exc:
                        raise Offline(str(exc)) from exc
            return content, blobs

    return fetch
