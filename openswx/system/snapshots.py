"""Document snapshots for undo / redo that do not copy what did not change.

A snapshot is the document's dictionary as JSON, with every long string (the B-rep of an imported body, an
embedded part of an assembly's component) replaced by a reference to one shared, content-addressed blob.
A hundred undo steps of a part with a 20 MB imported body then hold that body once, not a hundred times. Each
snapshot holds its blobs itself, and the store only knows the ones someone holds: a blob goes with the last
snapshot naming it, and never while another is being made (a closed document's snapshots can go at any moment,
on any thread).
"""

from __future__ import annotations

import hashlib
import json
import weakref

BLOB_MIN = 2048  # strings at least this long are stored once and referenced
_KEY = "\u0000blob"


class _Blob:
    __slots__ = ("text", "__weakref__")

    def __init__(self, text: str):
        self.text = text


_store: "weakref.WeakValueDictionary[str, _Blob]" = weakref.WeakValueDictionary()  # sha -> its blob


class Snapshot:
    """An opaque undo entry: `snapshots.unpack(s)` gives the dictionary back. `drawing_path` is only there when the
    state has the drawing of another .oswdrw file than the document has now: that file, or None (never saved).
    `parts` is only there when the step also changed the open documents of an assembly's parts: see
    commands/assembly.py: changing_parts. `sources`: of an assembly,
    what each component is of (core/sources.py); `names`: [(source, what the bill of materials called it)]."""
    __slots__ = ("text", "refs", "drawing_path", "parts", "sources", "names")

    def __init__(self, text: str, refs: dict[str, _Blob]):
        self.text, self.refs, self.sources, self.names = text, refs, None, ()

    def __len__(self) -> int:
        return len(self.text)


def _intern(v, refs: dict):
    if isinstance(v, str):
        if len(v) < BLOB_MIN:
            return v
        sha = hashlib.sha256(v.encode("utf-8", "surrogatepass")).hexdigest()
        blob = refs.get(sha) or _store.get(sha)
        if blob is None:
            blob = _store[sha] = _Blob(v)
        refs[sha] = blob
        return {_KEY: sha}
    if isinstance(v, dict):
        return {k: _intern(x, refs) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_intern(x, refs) for x in v]
    return v


def pack(d: dict) -> Snapshot:
    refs: dict[str, _Blob] = {}
    body = _intern(d, refs)
    return Snapshot(json.dumps(body), refs)


def _resolve(v, refs: dict):
    if isinstance(v, dict):
        if len(v) == 1 and _KEY in v:
            return refs[v[_KEY]].text
        return {k: _resolve(x, refs) for k, x in v.items()}
    if isinstance(v, list):
        return [_resolve(x, refs) for x in v]
    return v


def unpack(s: Snapshot) -> dict:
    return _resolve(json.loads(s.text), s.refs)


def stored_bytes() -> int:
    """Characters held in the shared store (for tests and diagnostics)."""
    return sum(len(b.text) for b in list(_store.values()))
