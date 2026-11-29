"""Patching an open part in place with the collaboration engine's operations (openswx-collab-core).

The engine hands the app plain operations that turn what the open document showed into its new `live()`:
`set` / `unset` (a path), `insert` / `remove` / `move` (an item of a keyed list, by id). Paths are the
document as it travels (`PartDocument.to_dict()`): the first segment is a top-level key, held by the document
as an attribute of that name (keys this version does not know: in `_extra`); then map keys, or item ids within
keyed lists (lists of maps with distinct string ids, such as `features`). Plain lists are never entered: an
operation replaces them whole. Inserted and moved items land at the operation's `index`, which the engine
computes for the list as it is once the operation is applied (operations apply in order).

`apply_ops` returns the index of the first feature the operations touched, or None when they touched nothing
a rebuild reads. The caller then calls `doc.rebuild()`: its hash chain (`_rb_cache`) reuses the state after
every feature before the first one that changed, so the tree is rebuilt from that index on.
"""

from __future__ import annotations

import copy

from openswx.core.document import _KNOWN_KEYS, _PART_TYPES, PartDocument

# top-level keys no feature depends on: a change to them rebuilds nothing (and so do keys this version does
# not know, and anything under a "~" key, such as a sketch's last answer "~solved")
NO_REBUILD = frozenset({"properties", "appearance", "named_views", "render", "pmi"})
_CONSTANT = frozenset({"format", "version"})  # (to_dict writes this version's own; never attributes)
_NULLABLE = frozenset({"rollback", "design_table", "active_config", "display_state", "journal"})


class PatchError(ValueError):
    """The operations do not fit the open document (a path or id it does not have): load the engine's
    `live()` whole instead. The document may be partly patched by then."""


def apply_ops(doc: PartDocument, ops: list[dict]) -> int | None:
    """Apply `ops` (in order) to `doc`'s attributes and return the index of the first feature touched, or None
    when only keys no feature depends on changed. Raises PatchError when an operation does not fit."""
    first: int | None = None
    for op in ops:
        try:
            at = _apply(doc, op)
        except PatchError:
            raise
        except (KeyError, IndexError, TypeError, ValueError, AttributeError) as exc:
            raise PatchError(f"operation {op.get('op')!r} does not fit the document: {exc!r}") from exc
        if at is not None and (first is None or at < first):
            first = at
    return first


def _apply(doc: PartDocument, op: dict) -> int | None:
    """Apply one operation; the index of the feature it touched (positions below it are unchanged), if any."""
    kind = op["op"]
    path = list(op["path"] if kind in ("set", "unset") else op["list"])
    if not path or not all(isinstance(s, str) for s in path):
        raise PatchError(f"{kind}: bad path {path!r}")
    key = path[0]
    if key in _CONSTANT:
        return None
    if kind in ("set", "unset") and len(path) == 1:
        _set_top(doc, key, copy.deepcopy(op["value"]) if kind == "set" else None, kind == "unset")
        return 0 if _rebuilds(path) else None

    # what a rebuild must start from: the feature the operation is under, where it is before the operation
    # (for an operation on the feature list itself: where the change starts in the list); another key a
    # rebuild reads (variables, configurations, ...): the start
    in_features = key == "features" and _rebuilds(path)
    feature_at = None
    if in_features and len(path) > 1:
        feature_at = _find(doc.features, path[1])
    elif not in_features and _rebuilds(path):
        feature_at = 0

    if kind in ("set", "unset"):
        parent = _walk(_top(doc, key), path[1:-1])
        last = path[-1]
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
            raise PatchError(f"{kind}: {path[:-1]!r} holds no map or keyed list")
        return feature_at

    lst = _walk(_top(doc, key), path[1:])
    if not isinstance(lst, list):
        raise PatchError(f"{kind}: {path!r} is not a list")
    if kind == "insert":
        item = copy.deepcopy(op["item"])
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            raise PatchError("insert: the item has no id")
        if any(isinstance(x, dict) and x.get("id") == item["id"] for x in lst):
            raise PatchError(f"insert: {item['id']!r} is already in the list")
        at = _landing(op, len(lst))
        lst.insert(at, item)
        return at if in_features and len(path) == 1 else feature_at
    if kind == "remove":
        at = _find(lst, op["id"])
        del lst[at]
        return at if in_features and len(path) == 1 else feature_at
    if kind == "move":
        was = _find(lst, op["id"])
        item = lst.pop(was)
        at = _landing(op, len(lst))
        lst.insert(at, item)
        return min(was, at) if in_features and len(path) == 1 else feature_at
    raise PatchError(f"unknown operation {kind!r}")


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
        if not hasattr(doc, key) and key in _PART_TYPES:  # (to_dict writes a default for it: that one)
            setattr(doc, key, _PART_TYPES[key]())
        return getattr(doc, key)
    extra = doc.__dict__.setdefault("_extra", {})
    if key not in extra:
        raise PatchError(f"the document has no {key!r}")
    return extra[key]


def _set_top(doc: PartDocument, key: str, value, unset: bool) -> None:
    if key in _KNOWN_KEYS:
        if unset:  # (the value load_dict gives a file without the key)
            value = None if key in _NULLABLE or key not in _PART_TYPES else _PART_TYPES[key]()
        setattr(doc, key, value)
        return
    extra = doc.__dict__.setdefault("_extra", {})
    if unset:
        extra.pop(key, None)
    else:
        extra[key] = value
