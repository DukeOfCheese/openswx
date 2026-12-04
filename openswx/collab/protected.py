"""The paths of a document that each user keeps for themself: the engine never writes them, so they are
never shared. The list is the wheel's (`openswx_collab_core.PROTECTED`); these helpers apply it."""
from __future__ import annotations

import openswx_collab_core as _core  # (the wheel: a part of collaboration, not imported without it)

PATHS: tuple[tuple[str, ...], ...] = tuple(tuple(p) for p in _core.PROTECTED)


def strip(d: dict, paths: tuple[tuple[str, ...], ...] | None = None) -> dict:
    """A shallow copy of `d` without any of `paths` (default PATHS; a nested path comes out of a copy of its
    parent map)."""
    out = dict(d)
    for path in PATHS if paths is None else paths:
        _drop(out, path)
    return out


def _drop(m: dict, path: tuple[str, ...]) -> None:
    head, rest = path[0], path[1:]
    if head not in m:
        return
    if not rest:
        del m[head]
    elif isinstance(m[head], dict):
        child = dict(m[head])
        _drop(child, rest)
        m[head] = child


def same(a: dict, b: dict) -> bool:
    return strip(a) == strip(b)


# What the server keeps and sends: a client never writes these, so a fill takes them from the incoming
# document and never from the open one (they would be stale). The rest of PATHS is this user's own view.
SERVER_KEPT = frozenset({"name", "next_id", "counters", "journal"})
OWN: tuple[tuple[str, ...], ...] = tuple(p for p in PATHS if p[0] not in SERVER_KEPT)


def view(obj, paths: tuple[tuple[str, ...], ...] = OWN) -> dict:
    """The values of `paths` that an open document object holds (attributes), as a nested dict: no
    serialisation of the whole document. A path the object lacks, or holds as None, is left out."""
    out: dict = {}
    for path in paths:
        node = getattr(obj, path[0], None)
        for k in path[1:]:
            node = node.get(k) if isinstance(node, dict) else None
        if node is not None:
            _put(out, path, node)
    return out


def carry(target: dict, current: dict, paths: tuple[tuple[str, ...], ...] = PATHS) -> dict:
    """`target` with every one of `paths` that is present in `current` copied in."""
    out = dict(target)
    for path in paths:
        node = current
        for k in path:
            if not isinstance(node, dict) or k not in node:
                break
            node = node[k]
        else:
            _put(out, path, node)
    return out


def _put(m: dict, path: tuple[str, ...], value) -> None:
    for k in path[:-1]:
        child = m.get(k)
        if k in m and not isinstance(child, dict):
            return  # (a shared value of another shape: left as it is)
        child = dict(child) if isinstance(child, dict) else {}
        m[k] = child
        m = child
    m[path[-1]] = value
