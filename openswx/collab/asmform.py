"""A cloud assembly as a dict: filling it from the states its components are pinned to, renaming components
and mates inside our own changes, and applying the collaboration engine's operations to it.

A cloud assembly holds, for each component, a `ref` ({"document", "seq", "version"?}) instead of a part copy.
`fill` puts the pinned state in each component's `part` (the `load_dict` form), asking the caller for each
distinct state once and never for a ref `openswx.core.assembly.valid_ref` refuses.

`cloud_form` goes the other way for a local assembly file: its cloud form, made from the dict alone.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Callable

from openswx.collab import ids
from openswx.collab.patch import PatchError, _walk, edit_list, edit_node
from openswx.core import inserted, partnames, sources
from openswx.core.assembly import FORMAT, _pose_of, _usable_config, usable_mate
from openswx.core.assembly import valid_ref as _valid
from openswx.core.document import PartDocument
from openswx.exchange import migrate

MAX_NESTING = 16  # assembly levels (the top one is level 1); a subassembly past it is a placeholder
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


def _ref_field(op) -> tuple[str, int, object] | None:
    """(component id, 0 for "document" or 1 for "seq", the value) of an op setting one field of a top-level
    component's `ref`, else None."""
    if not isinstance(op, dict) or op.get("op") != "set":
        return None
    path = op.get("path")
    if not (isinstance(path, list) and len(path) == 4 and path[0] == "components" and isinstance(path[1], str)
            and path[2] == "ref" and path[3] in ("document", "seq")):
        return None
    return path[1], 0 if path[3] == "document" else 1, op.get("value")


def field_pins(obj, current: Callable[[str], Ref | None], after: dict | None = None) -> list[Ref]:
    """The pins a frame sets field by field (an update or a replace sets `ref/seq`, and `ref/document` when the
    document changes): for each list of `ops` in `obj`, in order, every component whose `ref` fields it sets, with the
    fields it does not set taken from earlier ops or from `current(component id)` (the pin as it is). Valid refs only,
    first met first, without repeats, at most MAX_STATES. `after` (when given) gets, for each component whose `ref`
    the frame sets (whole or by field), its pin once the frame is applied: (document, seq), either possibly invalid."""
    pins: dict[str, list] = {}
    out: dict[Ref, None] = {}
    stack = [obj]
    while stack and len(out) < MAX_STATES:
        node = stack.pop()
        if isinstance(node, dict):
            ops = node.get("ops")
            if isinstance(ops, list):
                touched: dict[str, None] = {}
                for op in ops:
                    made = _inserted_ref(op)
                    if made is not None and (made[0] in pins or len(pins) < MAX_STATES):
                        pins[made[0]] = list(made[1])  # (a new component's pin: its fields for the ops after it)
                        continue
                    whole = _whole_ref(op)
                    if whole is not None and (whole[0] in pins or len(pins) < MAX_STATES):
                        pins[whole[0]] = list(whole[1])  # (a whole pin: its fields for the ops after it)
                        continue
                    hit = _ref_field(op)
                    if hit is None or (hit[0] not in pins and len(pins) >= MAX_STATES):
                        continue
                    cid, field, value = hit
                    if cid not in pins:
                        pins[cid] = list(current(cid) or (None, None))
                    pins[cid][field] = value
                    touched.setdefault(cid)
                for cid in touched:
                    r = valid_ref({"document": pins[cid][0], "seq": pins[cid][1]})
                    if r is not None:
                        out.setdefault(r)
            stack.extend(reversed(list(node.values())))
        elif isinstance(node, list):
            stack.extend(reversed(node))
    if after is not None:
        after.update({cid: (p[0], p[1]) for cid, p in pins.items()})
    return list(out)[:MAX_STATES]


def _inserted_ref(op) -> tuple[str, tuple] | None:
    """(component id, (document, seq)) of an op inserting a top-level component with a `ref`, else None."""
    if not isinstance(op, dict) or op.get("op") != "insert" or op.get("list") != ["components"]:
        return None
    item = op.get("item")
    if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not isinstance(item.get("ref"), dict):
        return None
    return item["id"], (item["ref"].get("document"), item["ref"].get("seq"))


def _whole_ref(op) -> tuple[str, tuple] | None:
    """(component id, (document, seq)) of an op setting a top-level component's whole `ref`, else None."""
    if not isinstance(op, dict) or op.get("op") != "set":
        return None
    path = op.get("path")
    if not (isinstance(path, list) and len(path) == 3 and path[0] == "components" and isinstance(path[1], str)
            and path[2] == "ref"):
        return None
    v = op.get("value")
    return path[1], (v.get("document"), v.get("seq")) if isinstance(v, dict) else (None, None)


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
        """A component of the assembly at `level` (the top one is 1)."""
        if not isinstance(c, dict):
            return c
        c = dict(c)
        if "part" in c:  # (a peer's `part`: never shown, written back as it came)
            c["~part"] = c["part"]
        key = valid_ref(c.get("ref"))
        if key is None or (key not in asked and len(asked) >= MAX_STATES):
            c["part"], c["~placeholder"] = placeholder_part(), "no_access"
            return c
        s = get(key)
        if s is None:
            c["part"], c["~placeholder"] = placeholder_part(), why(*key)
        elif _is_assembly(s):
            if level >= MAX_NESTING:  # (it would be assembly level 17)
                c["part"], c["~placeholder"] = placeholder_part(), "no_access"
            else:
                if (key, level) not in filled:
                    filled[(key, level)] = level_of(s, level + 1)
                c["part"] = filled[(key, level)]
        else:
            c["part"] = inserted.detached(s)  # (the files its inserted parts name are not followed)
        return c

    def level_of(cont: dict, level: int) -> dict:
        out = dict(cont)
        out["components"] = [one(c, level) for c in cont.get("components") or []]
        return out

    return level_of(content, 1)


# ---- renaming inside our own changes ----

def ours(items, live_items):
    """The items of a keyed list that our changes wrote (not in `live`, or different from its item)."""
    by_id = {}
    for x in live_items if isinstance(live_items, list) else ():
        if isinstance(x, dict) and isinstance(x.get("id"), str):
            by_id[x["id"]] = x
    for x in items if isinstance(items, list) else ():
        if isinstance(x, dict) and by_id.get(x.get("id")) != x:
            yield x


def _ours_keys(m, live_m):
    """The (key, value) pairs of a map that our changes wrote (not in `live`, or different from its value)."""
    if not isinstance(m, dict):
        return
    lm = live_m if isinstance(live_m, dict) else {}
    for k, v in m.items():
        if k not in lm or lm[k] != v:
            yield k, v


# `_swap` and `_rekey` work on one value of a configuration, display state, explode step list or alternate
# position that our changes wrote. The engine sets these as a whole value, so a value that differs from
# `live` is wholly ours: it is rewritten all through, never value by value against `live`.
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
    for m in ours(d.get("mates"), live.get("mates")):
        for k in ("a", "b", "a2", "b2"):
            if isinstance(m.get(k), dict) and m[k].get("component") == old:
                m[k]["component"] = new
    for f in ours(d.get("features"), live.get("features")):
        _swap(f.get("seeds"), old, new)
        _swap(f.get("components"), old, new)
    for c in ours(d.get("components"), live.get("components")):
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
        edit_node(_walk(d, path[:-1]), path[-1], op)
        return
    lst = _walk(d, path)
    if not isinstance(lst, list):
        raise PatchError(f"{kind}: {path!r} is not a list")
    edit_list(lst, op)


# ---- a local assembly's cloud form ----

# the keys `AssemblyDocument.to_dict` writes itself: the other keys of a file stay as they came
_KNOWN = {"format", "version", "name", "mate_counter", "components", "mates", "features", "explode", "drawing",
          "study", "named_views", "alternate_positions", "large_assembly_mode", "render", "electrical", "composer",
          "journal", "requirements", "configurations", "active_config", "display_states", "display_state",
          "active_alternate_position"}
# the keys of a component that `to_dict` writes itself, or that only a local assembly has; the others are written back as they
# came
_COMPONENT_KEYS = {"id", "name", "part", "link", "x", "fixed", "derived", "envelope", "file", "speedpak", "ref",
                   *sources.SAVED_KEYS}


def _json(v) -> str:
    return json.dumps(v, sort_keys=True, default=str)


def _configurations(cfgs, active, names: set) -> tuple[object, str]:
    """(the configurations as the cloud form writes them, the active one's name). It gives what loading the file
    and saving it again gives: a configuration that cannot be used stays as it came, and the active one forgets
    suppressed components that are not there."""
    default = {"Default": {"suppressed": [], "mate_values": {}}}
    if cfgs is not None and not isinstance(cfgs, dict):
        return cfgs, "Default"  # (a value that is not a map: kept as it came)
    good = {k: v for k, v in (cfgs or {}).items() if _usable_config(v)}
    bad = {k: v for k, v in (cfgs or {}).items() if not _usable_config(v)}
    made: dict[str, str] = {}
    if "Default" not in good and "Default" in bad:
        good["Default"] = default["Default"]
        made["Default"] = _json(default["Default"])
    out = good or default
    name = active if isinstance(active, str) and active in out else "Default"
    cfg = out.setdefault(name, {"suppressed": [], "mate_values": {}})
    cfg["suppressed"] = [n for n in cfg.get("suppressed", []) if n in names]
    if not bad:
        return out, name
    out = dict(out)
    for k, v in bad.items():
        if k not in out or (k in made and _json(out[k]) == made[k]):
            out[k] = v
    return out, name


def cloud_form(data: dict, ref_of: Callable[[int, dict], dict], new_id: Callable[[], str] | None = None) -> dict:
    """A local assembly (file form) as `AssemblyDocument.to_dict(cloud=True)` gives it, made from the dict alone:
    no part is built and no mate is solved.

    `data` is migrated first (`ValueError` for another format, a newer version or a version with no way to read
    it). Component `i` gets `ref = ref_of(i, component)`, where `component` is its migrated file-form dict (its
    `part`, `link` and `file` still there; do not change it), and loses `part`, `link` and `file`. A pattern or
    mirror instance whose seed is a component of its own gets the seed's `ref`, as in `to_dict`, and `ref_of` is
    not asked for it. Ids come from `new_id` (default `openswx.collab.ids.new_id`) where a component, mate or
    feature has none. A component with no name, a `derived` that is not a map, or a name that another component
    has raises `ValueError`. `data` is not changed.
    """
    make = new_id or ids.new_id
    memo: dict = {}
    comps_in = data.get("components") if isinstance(data, dict) else None
    for c in comps_in if isinstance(comps_in, list) else ():  # (a part copy can be large: not copied)
        if isinstance(c, dict) and isinstance(c.get("part"), dict):
            memo[id(c["part"])] = c["part"]
    try:
        d = migrate.migrate(copy.deepcopy(data, memo), FORMAT)
    except migrate.FormatError as exc:
        raise ValueError(str(exc)) from exc
    comps = d.get("components", [])
    if not isinstance(comps, list):
        raise ValueError("the components of this assembly are not a list")
    names: set[str] = set()
    for c in comps:
        if not isinstance(c, dict):
            raise ValueError("a component of this assembly is not a map")
        name = c.get("name")
        if not isinstance(name, str) or not name:
            raise ValueError("a component of this assembly has no name")
        if c.get("derived") is not None and not isinstance(c["derived"], dict):
            raise ValueError(f"component {name!r}: `derived` is not a map")
        if name in names:
            raise ValueError(f"two components are named {name}")
        names.add(name)

    ids_of = [c["id"] if isinstance(c.get("id"), str) and c["id"] else make() for c in comps]
    seeds = {c["name"]: i for i, c in enumerate(comps) if not c.get("derived")}  # (what an instance can follow)
    refs: dict[int, dict] = {}
    for i, c in enumerate(comps):
        seed = c["derived"].get("seed") if c.get("derived") else None
        if not (isinstance(seed, str) and seed in seeds):
            refs[i] = ref_of(i, c)
    pieces = []
    for i, c in enumerate(comps):
        seed = c["derived"].get("seed") if c.get("derived") else None
        ref = refs[i] if i in refs else refs[seeds[seed]]
        pose = _pose_of(c.get("x"))
        extra = {**({"derived": c["derived"]} if c.get("derived") else {}),
                 **({"envelope": True} if c.get("envelope") else {})}
        raw = {k: v for k, v in c.items() if k not in _COMPONENT_KEYS and not str(k).startswith("~")}
        if pose is None and "x" in c:  # (placed at the origin; the value is written back as it came)
            raw["x"] = c["x"]
        pieces.append({"id": ids_of[i], "name": c["name"], "ref": ref, "x": pose or [0.0] * 6,
                       "fixed": bool(c.get("fixed", False)), **extra,
                       **({"speedpak": True} if c.get("speedpak") else {}), **raw})

    partnames.by_name(d.get("drawing"))
    mates = d.get("mates", [])
    mates = mates if isinstance(mates, list) else []
    features = d.get("features", [])
    out_mates = []
    for m in mates:
        if usable_mate(m):
            if "_base" in m:  # (saved with a configuration's value in force: back to its own)
                m = {**{k: v for k, v in m.items() if k != "_base"}, "value": m["_base"]}
            if not isinstance(m.get("id"), str) or not m["id"]:
                m = {**m, "id": make()}
        out_mates.append(m)
    if isinstance(features, list):
        for i, f in enumerate(features):
            if isinstance(f, dict) and (not isinstance(f.get("id"), str) or not f["id"]):
                features[i] = {**f, "id": make()}

    configurations, active = _configurations(d.get("configurations"), d.get("active_config"), names)
    states = d.get("display_states", {})
    shown = d.get("display_state")
    try:
        shown = shown if shown in states else None
    except TypeError:
        shown = None
    alt = d.get("active_alternate_position")
    extras = {k: v for k, v in d.items() if k not in _KNOWN}
    return {"format": FORMAT, "version": 1, "name": d.get("name", "Assem1"),
            "mate_counter": d["mate_counter"] if "mate_counter" in d else len(mates),
            "components": pieces, "mates": out_mates, "features": features, "configurations": configurations,
            "active_config": active, "display_states": states, "display_state": shown,
            "explode": d.get("explode", {"steps": [], "active": False}), "drawing": d.get("drawing", {}),
            "study": d.get("study", {"fixtures": [], "loads": [], "element_size": None}),
            "named_views": d.get("named_views", {}), "alternate_positions": d.get("alternate_positions", {}),
            "large_assembly_mode": bool(d.get("large_assembly_mode", False)), "render": d.get("render", {}),
            "electrical": d.get("electrical", {}), "composer": d.get("composer", {}),
            "requirements": d.get("requirements", []),
            **({"journal": d["journal"]} if d.get("journal") is not None else {}),
            **({"active_alternate_position": alt} if isinstance(alt, str) else {}), **extras}
