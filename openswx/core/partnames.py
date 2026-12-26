"""Which components of an assembly are of the same part, and the name of each part in the bill of materials, the balloons, the
build guide and the build files.

What a component is of decides, never a name: its file, the open document it follows, its cloud document, or, for a part
that only the assembly has, what that part holds. Two parts of one name in different folders are two rows, `plate` and
`plate (2)`, numbered as tabs are. A name once given stays with its part (`Source.called`, saved with the assembly), so the
part number and description a drawing gives a row stay with the part they were made for. Only a new name of the part
itself (its first save, a rename of its file) changes it, and the drawing's rows follow. A row says which part it is of
(`for`: the part's `Source.tag`), so it is found under a name the part had, and never given to another part of that name. A
row without that (openswx 0.8.0 and older) goes by its name.
"""

from __future__ import annotations

import re

from openswx.core import sources
from openswx.core.document import DocumentError

_ENDINGS = re.compile(r"\.(oswprt|oswasm|sldprt|sldasm|step|stp|x_t|x_b|iges|igs|brep)$", re.IGNORECASE)


def plain(name: str) -> str:
    """The name for a list of what may be a path (an old assembly's link, or a component in a flattened subassembly)."""
    return _ENDINGS.sub("", name.replace("\\", "/").rsplit("/", 1)[-1]) or name


class Group:
    """The components of one part. `name`: see above; `was`: the names its rows in a drawing can still have."""

    def __init__(self, first):
        self.components, self.name, self.was, self.tag = [first], "", set(), ""


def _as_loaded(c, docs) -> str | None:
    """`sources.print_of` of the part as this version reads it: a stored copy can be of an older one, or not have been
    opened yet."""
    s = c.source
    if s.printed is None or s.printed[0] is not s.part or c.linked(docs) is not None:
        try:
            got = sources.print_of(c.doc(docs).to_dict())
        except (DocumentError, ValueError, KeyError, TypeError):
            got = None  # (it cannot be shown: compared as it is stored)
        s.printed = (s.part, got)
    return s.printed[1]


def _same_held(a, b, docs) -> bool:
    """Whether two components whose parts only the assembly has, of one name, hold the same part."""
    if a.source.origin and b.source.origin:  # (one file, or the file that is there now in place of the one read before)
        return a.source.origin == b.source.origin or a.source.at is not None and a.source.at == b.source.at
    if a.source.print_now(docs) == b.source.print_now(docs):
        return True
    one = _as_loaded(a, docs)
    return one is not None and one == _as_loaded(b, docs)


def _grouped(asm) -> list[Group]:
    docs, out = asm.live_docs, []
    known: dict[tuple, Group] = {}
    held: dict[str, list[tuple]] = {}  # name -> [(a component, its group)], one for each different key
    of: dict[int, tuple] = {}  # (asked once for each source: a copy being edited is compared whole)
    for c in asm._all_components():  # (suppressed ones and envelopes too: no configuration changes a name)
        if c.ref is not None:
            key = ("cloud", c.ref["document"])
        elif not c.part:
            key = ("nothing", c.source_name)
        else:
            key = of.get(id(c.source)) or of.setdefault(id(c.source), c.source.identity(docs))
        group = known.get(key)
        if group is None and key[0] == "held":
            group = next((g for x, g in held.get(key[1], ()) if _same_held(x, c, docs)), None)
            if group is not None:
                known[key] = group
                held[key[1]].append((c, group))
        if group is not None:
            group.components.append(c)
            continue
        known[key] = group = Group(c)
        out.append(group)
        if key[0] == "held":
            held.setdefault(key[1], []).append((c, group))
    return out


def groups(asm) -> list[Group]:
    """The parts of the assembly, in the order they were first put in it, each with a name no other one has. Changes
    nothing (`settle` does)."""
    out, taken, left = _grouped(asm), set(), []
    for g in out:
        own = [c.source for c in g.components if c.ref is None]
        called = [s.called for s in own if s.called]
        renamed = next((n for s in own if (n := s.renamed(asm.live_docs))), None)
        g.was.update(called)
        if called and renamed is None and called[0] not in taken:
            g.name = called[0]
            taken.add(g.name)
        else:
            left.append((g, renamed))
    for g, renamed in left:
        wanted = renamed or plain(g.components[0].source_name)
        g.name, n = wanted, 1
        while g.name in taken:
            n += 1
            g.name = f"{wanted} ({n})"
        taken.add(g.name)
    for g in out:
        spelled = {c.source_name for c in g.components}
        if g.name in {plain(s) for s in spelled}:  # (not of a part with a number: that name was another one's)
            g.was |= spelled
        g.was -= taken
    tags = set()
    for g in sorted(out, key=lambda g: not any(c.source.tag for c in g.components if c.ref is None)):  # (those that have one first)
        c = g.components[0]
        had = next((x.source.tag for x in g.components if x.ref is None and x.source.tag), None)
        g.tag = wanted = had or (sources.first_id(c.part) if c.ref is None else "")  # (rows go by name in a cloud assembly)
        n = 1
        while g.tag and g.tag in tags:  # (a copy of a part has the same ids)
            n += 1
            g.tag = f"{wanted} ({n})"
        tags.add(g.tag)
    return out


def names(asm) -> dict:
    """{component: the name of its part}."""
    return {c: g.name for g in groups(asm) for c in g.components}


def settle(asm) -> None:
    """Give each part of a local assembly its name to keep. Call it after a change of what the components are of."""
    if asm.cloud:
        return  # (its components are written by several people: the names are worked out from their order)
    new = {}
    for g in groups(asm):
        for s in {id(c.source): c.source for c in g.components if c.ref is None}.values():
            if s.holder is not None and s.holder() is not asm:
                continue  # (a preview's copy of the assembly)
            if s.called and s.called != g.name and s.renamed(asm.live_docs):
                new[s.called] = g.name
            s.tag, s.called, s.called_for = g.tag or None, g.name, s.own_name(asm.live_docs) or s.called_for
    rename_rows(asm.drawing, new)


def restored(asm, had: list) -> None:
    """The assembly, its drawing too, is as it was when its parts were called `had` ([(source, name)]): the rows of a part
    that got another name since are under that one."""
    same = {was for s, was in had if s.called == was}
    rename_rows(asm.drawing, {was: s.called for s, was in had if s.called and was not in same})


def _tables(drawing) -> list[dict]:
    def maps(v):
        return [x for x in v if isinstance(x, dict)] if isinstance(v, list) else []
    sheets = maps(drawing.get("sheets")) if isinstance(drawing, dict) else []
    return [t for sh in sheets for t in maps(sh.get("tables")) if t.get("type") == "bom" and isinstance(t.get("rows") or {}, dict)]


def by_name(drawing) -> None:
    """Make the rows of a local assembly's drawing go by name, as a cloud assembly's do."""
    for tb in _tables(drawing):
        for row in (tb.get("rows") or {}).values():
            if isinstance(row, dict):
                row.pop("for", None)


def rename_rows(drawing, new: dict[str, str]) -> None:
    """What the drawing's bills of materials say about the part `old` is about `new[old]` from now on."""
    if not new:
        return
    for tb in _tables(drawing):
        rows, order = tb.get("rows") or {}, tb.get("order") or []
        if rows:
            tb["rows"] = {**{k: v for k, v in rows.items() if k not in new}, **{new[k]: v for k, v in rows.items() if k in new}}
        if order:
            tb["order"] = [new.get(k, k) for k in order]


def _key_in(rows: dict, g: Group) -> str | None:
    """The key in a table's `rows` of what it says about the part `g`."""
    def tag(k):
        return rows[k].get("for") if isinstance(rows[k], dict) else None
    return next((k for k in rows if g.tag and tag(k) == g.tag), None) \
        or next((k for k in (g.name, *sorted(g.was)) if k in rows and not tag(k)), None)


def table_of(asm, tb: dict) -> tuple[list[Group], dict[str, dict]]:
    """(the parts to list in the BOM `tb`, in its order, {name: what the user changed in its row})."""
    shown = {c for c in asm.components if c.in_bom}
    listed = [g for g in groups(asm) if not shown.isdisjoint(g.components)]
    order, rows = tb.get("order") or [], tb.get("rows") or {}
    place = {name: i for i, name in reversed(list(enumerate(order)))}
    keys = {g.name: _key_in(rows, g) for g in listed}

    def at(g):
        return min((place[n] for n in (keys[g.name], g.name, *g.was) if n in place), default=len(order))
    return sorted(listed, key=at), {name: rows[k] if k is not None else {} for name, k in keys.items()}


def row_to_edit(asm, tb: dict, part: str) -> dict:
    """What the BOM `tb` says about the part, to be changed: under the name it has now, and said to be of it."""
    g = next(g for g in table_of(asm, tb)[0] if g.name == part)
    rows = tb.setdefault("rows", {})
    key = _key_in(rows, g)
    row = {**(rows.pop(key) if key is not None else {}), **({"for": g.tag} if g.tag else {})}
    rows[part] = row
    return row
