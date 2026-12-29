"""Patching an open part in place with the collaboration engine's operations (openswx-collab-core).

The engine hands the app plain operations that turn what the open document showed into its new `live()`:
`set` / `unset` (a path), `insert` / `remove` / `move` (an item of a keyed list, by id). Paths are the
document as it travels (`PartDocument.to_dict()`): the first segment is a top-level key, held by the document
as an attribute of that name (keys this version does not know: in `_extra`); then map keys, or item ids within
keyed lists (lists of maps with distinct string ids, such as `features`). Plain lists are never entered: an
operation replaces them whole. Inserted and moved items land at the operation's `index`, which the engine
computes for the list as it is once the operation is applied (operations apply in order).

A batch is all or nothing: when an operation does not fit, or the result is not a part load_dict would accept,
the document is put back as it was and PatchError is raised. The result is stored in load_dict's forms
(suppressed as true or false). This user's rollback bar (never shared) stays on the same feature when features
are inserted, removed or moved before it.

`apply_ops` returns the index of the first feature the operations touched, or None when they touched nothing
a rebuild reads. The caller then calls `doc.rebuild()`: its hash chain (`_rb_cache`) reuses the state after
every feature before the first one that changed, so the tree is rebuilt from that index on.
"""

from __future__ import annotations

import copy

from openswx.core import inserted
from openswx.core.document import _KNOWN_KEYS, DocumentError, PartDocument, _coerce, default_value

# top-level keys no feature depends on: a change to them rebuilds nothing (and so do keys this version does
# not know, and anything under a "~" key, such as a sketch's last answer "~solved")
NO_REBUILD = frozenset({"properties", "appearance", "named_views", "render", "pmi", "history_report", "photos"})
_CONSTANT = frozenset({"format", "version"})  # (to_dict writes this version's own; never attributes)
_KEEP_ON_UNSET = frozenset({"name", "next_id"})  # (no default of their own: they stay as they are)
_ABSENT = object()


class PatchError(ValueError):
    """The operations do not fit the open document (a path or id it does not have, or a part load_dict would
    refuse); the document is as it was before the call. Load the engine's `live()` whole instead."""


class _Batch:
    """What a batch changed, to put back if it fails: each touched top-level value as it was (features: the
    list as it was, and a deep copy of each feature changed in place)."""

    def __init__(self, doc: PartDocument):
        self.doc = doc
        self.saved: dict[str, object] = {}
        self.features: tuple[list, list] | None = None
        self.feature_copies: dict[int, dict] = {}
        self.rollback = doc.rollback

    def touch(self, key: str) -> None:
        if key in self.saved or (key == "features" and self.features is not None):
            return
        if key == "features":
            self.features = (self.doc.features, list(self.doc.features))
        elif key in _KNOWN_KEYS:
            self.saved[key] = copy.deepcopy(getattr(self.doc, key, _ABSENT))
        else:
            extra = self.doc.__dict__.get("_extra", {})
            self.saved[key] = copy.deepcopy(extra.get(key, _ABSENT))

    def touch_feature(self, f: dict) -> None:
        """Before a feature that was there when the batch began is changed in place."""
        if id(f) not in self.feature_copies and self.features is not None and any(f is x for x in self.features[1]):
            self.feature_copies[id(f)] = copy.deepcopy(f)

    def restore(self) -> None:
        doc = self.doc
        if self.features is not None:
            lst, items = self.features
            lst[:] = [self.feature_copies.get(id(f), f) for f in items]
            doc.features = lst
        for key, value in self.saved.items():
            if key in _KNOWN_KEYS:
                if value is _ABSENT:
                    doc.__dict__.pop(key, None)
                else:
                    setattr(doc, key, value)
            else:
                extra = doc.__dict__.setdefault("_extra", {})
                if value is _ABSENT:
                    extra.pop(key, None)
                else:
                    extra[key] = value
        doc.rollback = self.rollback


def apply_ops(doc: PartDocument, ops: list[dict]) -> int | None:
    """Apply `ops` (in order) to `doc`'s attributes and return the index of the first feature touched, or None
    when only keys no feature depends on changed. Raises PatchError, leaving `doc` as it was, when an operation
    does not fit or the result is not a valid part."""
    batch = _Batch(doc)
    inserted.note_paths(doc)
    first: int | None = None
    try:
        for op in ops:
            at = _apply(doc, op, batch)
            if at is not None and (first is None or at < first):
                first = at
        if doc.rollback is not None:  # (a whole feature list set: the bar stays inside it)
            doc.rollback = min(doc.rollback, len(doc.features))
        try:
            PartDocument._validate(doc.to_dict())
        except DocumentError as exc:
            raise PatchError(f"the patched part is not valid: {exc}") from exc
        _coerce(doc.features, doc.configurations)
    except PatchError:
        batch.restore()
        raise
    except (KeyError, IndexError, TypeError, ValueError, AttributeError) as exc:
        batch.restore()
        raise PatchError(f"an operation does not fit the document: {exc!r}") from exc
    inserted.note_paths(doc)
    return first


def _apply(doc: PartDocument, op: dict, batch: _Batch) -> int | None:
    """Apply one operation; the index of the feature it touched (positions below it are unchanged), if any."""
    kind = op["op"]
    if kind not in ("set", "unset", "insert", "remove", "move"):
        raise PatchError(f"unknown operation {kind!r}")
    path = list(op["path"] if kind in ("set", "unset") else op["list"])
    if not path or not all(isinstance(s, str) for s in path):
        raise PatchError(f"{kind}: bad path {path!r}")
    key = path[0]
    if key in _CONSTANT:
        return None
    batch.touch(key)
    if kind in ("set", "unset") and len(path) == 1:
        _set_top(doc, key, copy.deepcopy(op["value"]) if kind == "set" else None, kind == "unset")
        return 0 if _rebuilds(path) else None

    # what a rebuild must start from: the feature the operation is under, where it is before the operation
    # (for an operation on the feature list itself: where the change starts in the list); another key a
    # rebuild reads (variables, configurations, ...): the start
    in_features = key == "features" and _rebuilds(path)
    on_feature_list = key == "features" and len(path) == 1
    feature_at = None
    if key == "features" and len(path) > 1:
        i = _find(doc.features, path[1])
        batch.touch_feature(doc.features[i])
        if in_features:
            feature_at = i
    elif not in_features and _rebuilds(path):
        feature_at = 0

    if kind in ("set", "unset"):
        edit_node(_walk(_top(doc, key), path[1:-1]), path[-1], op)
        return feature_at

    lst = _walk(_top(doc, key), path[1:])
    if not isinstance(lst, list):
        raise PatchError(f"{kind}: {path!r} is not a list")
    was, at = edit_list(lst, op)
    if on_feature_list:
        if kind == "insert":
            _bar(doc, inserted=at)
            return at
        if kind == "remove":
            _bar(doc, removed=was)
            return was
        _bar(doc, removed=was, inserted=at)
        return min(was, at)
    return feature_at


def edit_node(parent, last: str, op: dict) -> None:
    """`set` / `unset` of `last` in `parent` (a map, or a keyed list by item id); shared with collab.asmform."""
    kind = op["op"]
    if isinstance(parent, dict):
        if kind == "set":
            parent[last] = copy.deepcopy(op["value"])
        elif last in parent:
            del parent[last]
        else:
            raise PatchError(f"unset: no {last!r} to remove")
    elif isinstance(parent, list):
        i = _find(parent, last)
        if kind == "set":
            parent[i] = copy.deepcopy(op["value"])
        else:
            del parent[i]
    else:
        raise PatchError(f"{kind}: no map or keyed list holds {last!r}")


def edit_list(lst: list, op: dict) -> tuple[int | None, int | None]:
    """`insert` / `remove` / `move` on a keyed list; returns (where the item was, where it is now), None where
    it was not or is not there. Shared with collab.asmform."""
    kind = op["op"]
    if kind == "insert":
        item = copy.deepcopy(op["item"])
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            raise PatchError("insert: the item has no id")
        if any(isinstance(x, dict) and x.get("id") == item["id"] for x in lst):
            raise PatchError(f"insert: {item['id']!r} is already in the list")
        at = _landing(op, len(lst))
        lst.insert(at, item)
        return None, at
    if kind == "remove":
        was = _find(lst, op["id"])
        del lst[was]
        return was, None
    was = _find(lst, op["id"])  # (move)
    item = lst.pop(was)
    at = _landing(op, len(lst))
    lst.insert(at, item)
    return was, at


def _bar(doc: PartDocument, removed: int | None = None, inserted: int | None = None) -> None:
    """Keep this user's rollback bar after the same feature: it moves with features removed or inserted before
    it (one inserted right at the bar lands after it, rolled back)."""
    if doc.rollback is None:
        return
    if removed is not None and removed < doc.rollback:
        doc.rollback -= 1
    if inserted is not None and inserted < doc.rollback:
        doc.rollback += 1


def _rebuilds(path: list[str]) -> bool:
    """Whether a change at `path` can change what a rebuild reads."""
    key = path[0]
    if key in NO_REBUILD or key in _CONSTANT or key not in _KNOWN_KEYS:
        return False
    return not any(s.startswith("~") for s in path)


def _landing(op: dict, size: int) -> int:
    """Where an inserted or moved item goes: the engine's index (None: at the end)."""
    at = op.get("index")
    if at is None:
        return size
    if isinstance(at, bool) or not isinstance(at, int) or not 0 <= at <= size:
        raise PatchError(f"{op['op']}: index {at!r} is outside the list (0 to {size})")
    return at


def _find(lst: list, item_id: str) -> int:
    if not isinstance(lst, list):
        raise PatchError(f"no list to find {item_id!r} in")
    for i, x in enumerate(lst):
        if isinstance(x, dict) and x.get("id") == item_id:
            return i
    raise PatchError(f"no item {item_id!r} in the list")


def _walk(node, segments: list[str]):
    for seg in segments:
        if isinstance(node, dict):
            if seg not in node:
                raise PatchError(f"no {seg!r} here")
            node = node[seg]
        elif isinstance(node, list):
            node = node[_find(node, seg)]
        else:
            raise PatchError(f"cannot go into a {type(node).__name__} at {seg!r}")
    return node


def _top(doc: PartDocument, key: str):
    """The value of top-level `key` (an attribute; unknown keys: `_extra`), to change in place."""
    if key in _KNOWN_KEYS:
        if not hasattr(doc, key):  # (to_dict writes a default for it: that one)
            setattr(doc, key, default_value(key))
        return getattr(doc, key)
    extra = doc.__dict__.setdefault("_extra", {})
    if key not in extra:
        raise PatchError(f"the document has no {key!r}")
    return extra[key]


def _set_top(doc: PartDocument, key: str, value, unset: bool) -> None:
    if key in _KNOWN_KEYS:
        if unset:
            if key in _KEEP_ON_UNSET:
                return
            value = default_value(key)  # (what load_dict gives a file without the key)
        setattr(doc, key, value)
        return
    extra = doc.__dict__.setdefault("_extra", {})
    if unset:
        extra.pop(key, None)
    else:
        extra[key] = value
