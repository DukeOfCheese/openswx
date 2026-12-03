"""A cloud assembly as a dict: filling it from the states its components are pinned to, renaming components
and mates inside our own changes, and applying the collaboration engine's operations to it.

A cloud assembly holds, for each component, a `ref` ({"document", "seq", "version"?}) instead of a part copy.
`fill` puts the pinned state in each component's `part` (the `load_dict` form), asking the caller for each
distinct state once and never for a ref `openswx.core.assembly.valid_ref` refuses.
"""

from __future__ import annotations

import copy
from collections.abc import Callable

from openswx.collab.patch import PatchError
from openswx.core.assembly import valid_ref as _valid
from openswx.core.document import PartDocument

MAX_NESTING = 16  # levels of subassemblies: a component at this level is a placeholder
MAX_STATES = 4096  # refs `refs_in` reports
PLACEHOLDER = "Not available"
WHY = {"no_access": "This part is not available to you", "not_here": "Not on this computer"}

Ref = tuple[str, int]


def valid_ref(ref) -> Ref | None:
    """(document, seq) of a ref openswx can use (the rules of `openswx.core.assembly.valid_ref`), else None."""
    return (ref["document"], ref["seq"]) if _valid(ref) else None


def refs_of(content: dict) -> list[Ref]:
    """The valid refs of the direct components of `content`, first met first, without repeats."""
    out: dict[Ref, None] = {}
    comps = content.get("components") if isinstance(content, dict) else None
    for c in comps if isinstance(comps, list) else ():
        r = valid_ref(c.get("ref")) if isinstance(c, dict) else None
        if r is not None:
            out.setdefault(r)
    return list(out)


def refs_in(obj) -> list[Ref]:
    """Every valid `ref` anywhere in `obj` (a frame), first met first, without repeats, at most MAX_STATES."""
    out: dict[Ref, None] = {}
    stack = [obj]
    while stack and len(out) < MAX_STATES:
        node = stack.pop()
        if isinstance(node, dict):
            r = valid_ref(node.get("ref")) if "ref" in node else None
            if r is None and node.get("op") == "set":  # (a whole pin set at a component's `ref`)
                path = node.get("path")
                if isinstance(path, list) and path and path[-1] == "ref":
                    r = valid_ref(node.get("value"))
            if r is not None:
                out.setdefault(r)
            stack.extend(reversed(list(node.values())))
        elif isinstance(node, list):
            stack.extend(reversed(node))
    return list(out)[:MAX_STATES]


def placeholder_part() -> dict:
    return PartDocument(PLACEHOLDER).to_dict()


def _is_assembly(state: dict) -> bool:
    return isinstance(state.get("components"), list)


def fill(content: dict, state: Callable[[str, int], dict | None], why: Callable[[str, int], str]) -> dict:
    """`content` in `load_dict` form: each component's `part` is its pinned state (a subassembly's content is
    filled the same way, at most MAX_NESTING levels deep). A ref that is invalid, a state that is None, or a
    level past the limit gives a placeholder part and `component["~placeholder"]` (the reason)."""
    asked: dict[Ref, dict | None] = {}
    filled: dict[tuple[Ref, int], dict] = {}

    def get(key: Ref) -> dict | None:
        if key not in asked:
            s = state(*key)
            asked[key] = s if isinstance(s, dict) else None
        return asked[key]

    def one(c, level: int):
        if not isinstance(c, dict):
            return c
        c = dict(c)
        key = valid_ref(c.get("ref"))
        if key is None or level >= MAX_NESTING:
            c["part"], c["~placeholder"] = placeholder_part(), "no_access"
            return c
        s = get(key)
        if s is None:
            c["part"], c["~placeholder"] = placeholder_part(), why(*key)
        elif _is_assembly(s):
            if (key, level) not in filled:
                filled[(key, level)] = level_of(s, level + 1)
            c["part"] = filled[(key, level)]
        else:
            c["part"] = s
        return c

    def level_of(cont: dict, level: int) -> dict:
        out = dict(cont)
        out["components"] = [one(c, level) for c in cont.get("components") or []]
        return out

    return level_of(content, 1)


# ---- renaming inside our own changes ----

def _item(items, item_id):
    for x in items if isinstance(items, list) else ():
        if isinstance(x, dict) and x.get("id") == item_id:
            return x
    return None


def _ours(items, live_items):
    """The items of a keyed list that our changes wrote (not in `live`, or different from its item)."""
    for x in items if isinstance(items, list) else ():
        if isinstance(x, dict) and _item(live_items, x.get("id")) != x:
            yield x


def _ours_keys(m, live_m):
    """The (key, value) pairs of a map that our changes wrote (not in `live`, or different from its value)."""
    if not isinstance(m, dict):
        return
    lm = live_m if isinstance(live_m, dict) else {}
    for k, v in m.items():
        if k not in lm or lm[k] != v:
            yield k, v


def _swap(lst, old, new):
    if isinstance(lst, list):
        lst[:] = [new if x == old else x for x in lst]


def _rekey(m, old, new):
    if isinstance(m, dict) and old in m and new not in m:
        items = [(new if k == old else k, v) for k, v in m.items()]
        m.clear()
        m.update(items)


def rename_component(d: dict, live: dict, old: str, new: str) -> None:
    """Rewrite component name `old` to `new` in `d`, in place, wherever our changes (what differs from `live`)
    wrote a reference to it."""
    for m in _ours(d.get("mates"), live.get("mates")):
        for k in ("a", "b", "a2", "b2"):
            if isinstance(m.get(k), dict) and m[k].get("component") == old:
                m[k]["component"] = new
    for f in _ours(d.get("features"), live.get("features")):
        _swap(f.get("seeds"), old, new)
        _swap(f.get("components"), old, new)
    for c in _ours(d.get("components"), live.get("components")):
        der = c.get("derived")
        if isinstance(der, dict) and der.get("seed") == old:
            der["seed"] = new
    for _, cfg in _ours_keys(d.get("configurations"), live.get("configurations")):
        if isinstance(cfg, dict):
            _swap(cfg.get("suppressed"), old, new)
    for _, ds in _ours_keys(d.get("display_states"), live.get("display_states")):
        if isinstance(ds, dict):
            _swap(ds.get("hidden"), old, new)
    for k, v in _ours_keys(d.get("explode"), live.get("explode")):
        if k == "steps" and isinstance(v, list):
            for st in v:
                if isinstance(st, dict):
                    _swap(st.get("components"), old, new)
    for _, alt in _ours_keys(d.get("alternate_positions"), live.get("alternate_positions")):
        _rekey(alt, old, new)


def rename_mate(d: dict, live: dict, old: str, new: str) -> None:
    """Rewrite mate name `old` to `new` in the `mate_values` of the configurations our changes wrote."""
    for _, cfg in _ours_keys(d.get("configurations"), live.get("configurations")):
        if isinstance(cfg, dict):
            _rekey(cfg.get("mate_values"), old, new)


# ---- the engine's operations on a dict ----

def _find(lst, item_id) -> int:
    if not isinstance(lst, list):
        raise PatchError(f"no list to find {item_id!r} in")
    for i, x in enumerate(lst):
        if isinstance(x, dict) and x.get("id") == item_id:
            return i
    raise PatchError(f"no item {item_id!r} in the list")


def _walk(node, segments):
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


def _landing(op, size) -> int:
    at = op.get("index")
    if at is None:
        return size
    if isinstance(at, bool) or not isinstance(at, int) or not 0 <= at <= size:
        raise PatchError(f"{op['op']}: index {at!r} is outside the list (0 to {size})")
    return at


def apply_ops(d: dict, ops: list[dict]) -> dict:
    """A copy of `d` with the engine's operations applied in order. Raises PatchError when one does not fit."""
    out = copy.deepcopy(d)
    try:
        for op in ops:
            _apply(out, op)
    except PatchError:
        raise
    except (KeyError, IndexError, TypeError, ValueError, AttributeError) as exc:
        raise PatchError(f"an operation does not fit the document: {exc!r}") from exc
    return out


def _apply(d: dict, op: dict) -> None:
    kind = op["op"]
    if kind not in ("set", "unset", "insert", "remove", "move"):
        raise PatchError(f"unknown operation {kind!r}")
    path = list(op["path"] if kind in ("set", "unset") else op["list"])
    if not path or not all(isinstance(s, str) for s in path):
        raise PatchError(f"{kind}: bad path {path!r}")
    if kind in ("set", "unset"):
        parent, last = _walk(d, path[:-1]), path[-1]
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
        return
    lst = _walk(d, path)
    if not isinstance(lst, list):
        raise PatchError(f"{kind}: {path!r} is not a list")
    if kind == "insert":
        item = copy.deepcopy(op["item"])
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            raise PatchError("insert: the item has no id")
        if any(isinstance(x, dict) and x.get("id") == item["id"] for x in lst):
            raise PatchError(f"insert: {item['id']!r} is already in the list")
        lst.insert(_landing(op, len(lst)), item)
    elif kind == "remove":
        del lst[_find(lst, op["id"])]
    else:
        item = lst.pop(_find(lst, op["id"]))
        lst.insert(_landing(op, len(lst)), item)
