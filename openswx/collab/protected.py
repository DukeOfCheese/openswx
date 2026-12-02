"""The paths of a document that each user keeps for themself: the engine never writes them, so they are
never shared. The list is the wheel's (`openswx_collab_core.PROTECTED`); these helpers apply it."""
from __future__ import annotations

import openswx_collab_core as _core

PATHS: tuple[tuple[str, ...], ...] = tuple(tuple(p) for p in _core.PROTECTED)


def strip(d: dict) -> dict:
    """A shallow copy of `d` without any of PATHS (a nested path comes out of a copy of its parent map)."""
    out = dict(d)
    for path in PATHS:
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


def carry(target: dict, current: dict) -> dict:
    """`target` with every PATHS value present in `current` copied in."""
    out = dict(target)
    for path in PATHS:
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
        child = dict(child) if isinstance(child, dict) else {}
        m[k] = child
        m = child
    m[path[-1]] = value
