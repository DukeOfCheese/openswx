"""Copying a cloud assembly out to Local: one file per document state, so the copy opens as a working local assembly.

Into the chosen folder, a new folder named after the assembly, holding the assembly as an `.oswasm`, each
subassembly state as an `.oswasm` and each part state as an `.oswprt`. Instances of one state share its file; a
second state of one document, or another document of the same name, gets " (2)", " (3)"... Every component, those
inside the embedded subassembly copies too, gets `file` (the file of its state, in the same folder) and its embedded
`part` copy, as a saved local assembly has, and no `ref`. Imported bodies are put back from blobs.

Where it comes from:
1. The assembly itself: the open assembly as it is on screen (open here), else the server's content, else (offline)
   what its store on this computer holds.
2. Its pinned tree: resolved with the command lock let go (`resolve`: the state cache first, then the server); when
   the server cannot be reached, what the cache holds; inside another command (a batch), where the lock cannot be let
   go, the cache alone and nothing is asked of the server.
3. Each document's name: the server's, else the saved listing's, else its first component's name without "-<n>".

A state that cannot be had (not on this computer, not available to you, or not a part or assembly openswx reads) is
listed as skipped, and each component pinned to it gets a placeholder part and no `file`. Nothing in the Cloud is
changed. Everything read from the server or the cache is untrusted: names go through `copies._safe` (and Windows'
reserved device names are avoided), so no file is written outside the new folder.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path

from openswx import session as S
from openswx.collab import asmform
from openswx.collab import resolve as R
from openswx.collab import states as ST
from openswx.core.assembly import FORMAT as ASSEMBLY_FORMAT
from openswx.core.document import FORMAT as PART_FORMAT
from openswx.core.document import DocumentError
from openswx.files import Entry
from openswx.files import transfer as T

log = logging.getLogger(__name__)

WHAT = "copying the assembly"
# names Windows keeps for devices, whatever the extension: such a file name gets "_" in front
_RESERVED = frozenset({"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(10)), *(f"LPT{i}" for i in range(10))})
_INSTANCE = re.compile(r"-\d+$")
MAX_STEM = 110  # characters of a name before " (2)" and the extension (copies._safe keeps 120)

Ref = tuple[str, int]


def fetch_for(server: str, cache: ST.StateCache):
    """How a state the cache lacks is fetched (tests put a fake here)."""
    return R.http_fetch(server, cache)


def _stem(name) -> str:
    """A name as a file name on every OS: `copies._safe`, and never a name Windows keeps for a device."""
    from openswx.collab.copies import _safe
    s = _safe(name if isinstance(name, str) else "")[:MAX_STEM].rstrip(" .") or "Part"
    return "_" + s if s.split(".")[0].strip().upper() in _RESERVED else s


def _kind(state) -> str | None:
    """The kind of file a state is written as ("part" or "assembly"), or None for one openswx cannot use."""
    if not isinstance(state, dict):
        return None
    fmt, comps = state.get("format"), state.get("components")
    if fmt == ASSEMBLY_FORMAT or (fmt is None and isinstance(comps, list)):
        return "assembly" if isinstance(comps, list) else None
    if fmt in (PART_FORMAT, None):
        return "part" if comps is None else None
    return None


# ------------------------------------------------------------------------------------------------- the top


def _top_content(cloud, entry: Entry, free: bool) -> tuple[dict, bool]:
    """(the assembly's cloud-form content, whether the server answered): the open assembly's, else the server's (only
    with the lock let go), else its store's here."""
    from openswx.collab import doc as D
    from openswx.files.cloud import OfflineError, _clients
    doc_id = entry.doc_id
    c = _clients().get(doc_id)
    if c is not None and not c.closed and c.doc is not None and getattr(c, "KIND", None) == "assembly":
        with S.APP.lock:
            if c._shown_here():  # (a newer format: the server's content as it is, never this version's reading)
                return (c.original_content() if S.newer_format(c.doc) else D.plain(c.doc.to_dict(cloud=True))), free
    if free:
        try:
            info = cloud._doc(doc_id, WHAT)
            r = cloud._request("GET", f"/api/documents/{doc_id}/content", WHAT)
            got = cloud._answer(r, WHAT, doc_id)
        except OfflineError:
            return T._stored_content(cloud, doc_id, noun="assembly"), False
        content = got.get("content") if isinstance(got, dict) else None
        if not isinstance(content, dict):
            raise DocumentError(f"{WHAT}: the server's answer is not an assembly")
        return T._with_blobs(cloud, doc_id, str(info.get("project_id") or ""), content), True
    return T._stored_content(cloud, doc_id, noun="assembly"), False


# ------------------------------------------------------------------------------------------------- the tree


def _offline(doc: str, seq: int):
    raise ST.Offline("the collaboration server cannot be reached")


def _from_cache(roots: list[Ref], cache: ST.StateCache) -> R.Resolved:
    """What `resolve` gives with no server, without its lock check: the cache alone, within the same limits."""
    out = R.Resolved()
    frontier, level = list(roots), 1
    while frontier:
        nxt: list[Ref] = []
        for key in dict.fromkeys(frontier):
            if key in out.states or key in out.missing:
                continue
            if len(out.states) + len(out.missing) >= asmform.MAX_STATES:
                out.missing[key] = "no_access"
                continue
            state = cache.get(*key)
            if state is None:
                out.missing[key] = "not_here"
                continue
            is_asm = isinstance(state.get("components"), list)
            if is_asm and level >= asmform.MAX_NESTING:
                out.missing[key] = "no_access"
                continue
            out.states[key] = state
            if is_asm:
                nxt.extend(asmform.refs_of(state))
        frontier, level = nxt, level + 1
    return out


def _kept_deleted() -> frozenset:
    """Documents an open assembly shows from the cache although they were deleted: their states are not dropped."""
    from openswx.files.cloud import _clients
    out: set = set()
    for c in list(_clients().values()):
        try:
            out |= {d for d in (getattr(c, "deleted", None) or ()) if isinstance(d, str)}
        except (TypeError, RuntimeError):
            continue
    return frozenset(out)


def _walk(top: dict, usable: dict[Ref, dict], kinds: dict[Ref, str]) -> tuple[dict[Ref, int], dict[str, str]]:
    """(every (document, seq) of the tree with the deepest assembly level it is met at, first met first; each
    document's first component name without its "-<n>")."""
    depth: dict[Ref, int] = {}
    named: dict[str, str] = {}

    def look(content) -> list[Ref]:
        comps = content.get("components") if isinstance(content, dict) else None
        for c in comps if isinstance(comps, list) else ():
            key = asmform.valid_ref(c.get("ref")) if isinstance(c, dict) else None
            if key is not None and isinstance(c.get("name"), str) and c["name"].strip():
                named.setdefault(key[0], _INSTANCE.sub("", c["name"]))
        return asmform.refs_of(content)

    frontier, level = look(top), 1
    while frontier and level <= asmform.MAX_NESTING:
        nxt: list[Ref] = []
        for key in dict.fromkeys(frontier):
            depth[key] = level
            if kinds.get(key) == "assembly":
                nxt.extend(look(usable[key]))
        frontier, level = nxt, level + 1
    return depth, named


# ------------------------------------------------------------------------------------------------- names


def _listed_names(cloud) -> dict[str, str]:
    """Document id -> name, from the listings this account saved here."""
    from openswx.collab import store
    from openswx.files.cloud import _cc
    out: dict[str, str] = {}
    try:
        kept, me = store.cached_listing(cloud._host_dir()), _cc()._me()
    except (OSError, ValueError):
        return out
    rows: list = []
    for kind in ("contents", "documents"):
        group = kept.get(kind) if isinstance(kept, dict) else None
        for v in group.values() if isinstance(group, dict) else ():
            data = v.get("data") if isinstance(v, dict) and v.get("user") == me else None
            if isinstance(data, dict):
                data = data.get("documents")
            if isinstance(data, list):
                rows += data
    for d in rows:
        if isinstance(d, dict) and isinstance(d.get("id"), str) and isinstance(d.get("name"), str) and d["name"].strip():
            out.setdefault(d["id"], d["name"])
    return out


class _Names:
    """Each document's name: the server's (asked once, only while it answers), else the saved listing's, else its
    first component's name without "-<n>"."""

    def __init__(self, cloud, online: bool, named: dict[str, str]):
        self.cloud, self.online, self.named = cloud, online, named
        self.listed: dict[str, str] | None = None
        self.known: dict[str, str] = {}

    def _asked(self, doc: str) -> str | None:
        from openswx.files.cloud import OfflineError
        try:  # (not cloud._doc: a 404 here must not make this computer forget the document)
            r = self.cloud._request("GET", f"/api/documents/{doc}", WHAT)
        except OfflineError:
            self.online = False
            return None
        except (DocumentError, ValueError):
            return None
        if r.status_code != 200:
            return None
        try:
            d = r.json()
        except (ValueError, RecursionError):
            return None
        ok = isinstance(d, dict) and d.get("id") == doc and isinstance(d.get("name"), str) and d["name"].strip()
        return d["name"] if ok else None

    def __call__(self, doc: str, kind: str) -> str:
        if doc not in self.known:
            got = self._asked(doc) if self.online else None
            if got is None:
                if self.listed is None:
                    self.listed = _listed_names(self.cloud)
                got = self.listed.get(doc) or self.named.get(doc) or ("Assembly" if kind == "assembly" else "Part")
            self.known[doc] = got
        return self.known[doc]


# ------------------------------------------------------------------------------------------------- writing


def _localized(filled: dict, files: dict[Ref, str]) -> dict:
    """A filled assembly (`asmform.fill`) in file form: each component, nested ones included, with `file` = its state's
    file and no `ref` or "~" key; one that is a placeholder (or whose state has no file) gets a placeholder part and
    no `file`. Shared subassembly copies stay shared."""
    memo: dict[int, dict] = {}

    def asm(d: dict) -> dict:
        if id(d) not in memo:
            out = {k: v for k, v in d.items() if not str(k).startswith("~")}
            memo[id(d)] = out
            if isinstance(d.get("components"), list):
                out["components"] = [comp(c) for c in d["components"]]
        return memo[id(d)]

    def comp(c):
        if not isinstance(c, dict):
            return c
        out = {k: v for k, v in c.items() if not str(k).startswith("~") and k not in ("ref", "file", "link")}
        key = asmform.valid_ref(c.get("ref"))
        name = files.get(key) if key is not None and "~placeholder" not in c else None
        part = c.get("part")
        if name is None or not isinstance(part, dict):
            out["part"] = asmform.placeholder_part()
            return out
        out["file"] = name
        out["part"] = asm(part) if isinstance(part.get("components"), list) else part
        return out

    return asm(filled)


def _file_form(content: dict, usable: dict[Ref, dict], why: dict[Ref, str], files: dict[Ref, str]) -> dict:
    from openswx.collab.asmdoc import bound_expansion
    comps = content.get("components")
    content = {**content, "components": comps if isinstance(comps, list) else []}
    filled = asmform.fill(content, lambda d, s: usable.get((d, s)), lambda d, s: why.get((d, s), "not_here"))
    return _localized(bound_expansion(filled), files)


def copy_assembly(cloud, entry: Entry, into: Path, result: T.TransferResult) -> None:
    """Copy the cloud assembly `entry` into a new folder in `into` named after it: one file per document state,
    parts first, then the assemblies deepest first, the assembly itself last. Each file written is an "ok" item
    (`path`, `doc_id`); each state that cannot be had is "skipped" (`not available: ...`). Raises DocumentError (or
    OSError, ValueError, LookupError) when the assembly itself cannot be had; then nothing is written."""
    with S.unlocked():
        free = not S.lock_held()  # (inside a batch the lock cannot be let go: nothing is asked of the server)
        top, online = _top_content(cloud, entry, free)
        if not isinstance(top, dict):
            raise DocumentError(f"{WHAT}: what is kept of it is not an assembly")
        cache = ST.cache_for(cloud._host_dir())
        roots = asmform.refs_of(top)
        if free:
            fetch = fetch_for(cloud.host, cache) if online else _offline
            resolved = R.resolve(roots, cache, fetch, keep_deleted=_kept_deleted())
        else:
            resolved = _from_cache(roots, cache)
        why: dict[Ref, str] = dict(resolved.missing)
        usable: dict[Ref, dict] = {}
        kinds: dict[Ref, str] = {}
        for key in resolved.states:
            state = cache.get(*key)  # (with its blobs back in)
            kind = _kind(state)
            if kind is None:
                why[key] = "no_access" if state is not None else why.get(key, "not_here")
                continue
            usable[key], kinds[key] = state, kind
        depth, named = _walk(top, usable, kinds)
        names = _Names(cloud, online and free, named)
        _write(entry, into, result, top, usable, kinds, why, depth, names)


def _write(entry: Entry, into: Path, result: T.TransferResult, top: dict, usable: dict[Ref, dict],
           kinds: dict[Ref, str], why: dict[Ref, str], depth: dict[Ref, int], names: _Names) -> None:
    top_stem = _stem(entry.name)
    taken = {(top_stem + T.ASSEMBLY).casefold()}
    files: dict[Ref, str] = {}
    by_doc: dict[str, list[Ref]] = {}  # (documents first met first; a document's states by seq)
    for k in depth:
        by_doc.setdefault(k[0], []).append(k)
    order = [k for keys in by_doc.values() for k in sorted(keys, key=lambda k: k[1])]
    for key in order:
        if key not in usable:
            continue
        suffix = T.ASSEMBLY if kinds[key] == "assembly" else T.PART
        stem = _stem(names(key[0], kinds[key]))
        name, n = stem, 2
        while (name + suffix).casefold() in taken:
            name, n = f"{stem} ({n})", n + 1
        taken.add((name + suffix).casefold())
        files[key] = name + suffix
    for key in order:
        if key not in usable:
            result.add(names(key[0], "part"), f"doc:{key[0]}", "skipped",
                       f"not available: {asmform.WHY.get(why.get(key), asmform.WHY['not_here'])}", doc_id=key[0])
    here = T._new_folder(into, top_stem)
    parts = [k for k in order if kinds.get(k) == "part"]
    asms = sorted((k for k in order if kinds.get(k) == "assembly"), key=lambda k: -depth[k])
    for key in parts + asms:
        suffix = T.ASSEMBLY if kinds[key] == "assembly" else T.PART
        stem = files[key][:-len(suffix)]
        try:
            data = usable[key] if kinds[key] == "part" else _file_form(usable[key], usable, why, files)
            path = T._write_part(here, stem, data, suffix)
        except (OSError, ValueError, TypeError, KeyError, RecursionError) as exc:
            result.add(stem, f"doc:{key[0]}", "failed", f"could not write {files[key]}: {exc}"[:300], doc_id=key[0])
            continue
        files[key] = path.name  # (another name only when a file took this one meanwhile)
        result.add(path.stem, f"doc:{key[0]}", "ok", doc_id=key[0], path=str(path))
    try:
        path = T._write_part(here, top_stem, _file_form(top, usable, why, files), T.ASSEMBLY)
    except (OSError, ValueError, TypeError, KeyError, RecursionError) as exc:
        result.add(entry.name, entry.key, "failed", f"could not write {top_stem}{T.ASSEMBLY}: {exc}"[:300],
                   doc_id=entry.doc_id)
        return
    result.add(entry.name, entry.key, "ok", doc_id=entry.doc_id, path=str(path))
