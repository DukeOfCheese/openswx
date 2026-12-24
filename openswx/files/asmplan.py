"""What moving local assemblies into the Cloud will make, read from the disk: the plan of an assembly move.

`gather` reads each assembly asked for and everything it uses, recursively: each component's file (a path relative to
the folder of the assembly that holds it, as `openswx.core.assembly.referenced_files` reads it) when that file can be
used, else the copy the assembly keeps of it. Each distinct file or copy is one `Source`, one document in the Cloud,
however many components use it and however they name it (a relative or absolute path, a folder link, another case on
Windows). `lay_out` says which cloud folder each one goes into, and under what name.

A component's file is not used, and its copy is, when the file is gone, is outside the agent workspace (never opened
then), is not an openswx file, or cannot be read; a component with no file (an imported part) is its copy. A
subassembly made from its copy takes its own components' files from the folder its file was in (or, with no file,
from the folder of the assembly holding it).

Reading the disk takes no lock, sends nothing and writes nothing. `find_reuse` (and so `plan_for`) asks the server what
earlier moves and copies already put in the Cloud, and must never run with the command lock held.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
from pathlib import Path

from openswx.collab import asmform
from openswx.core.assembly import FORMAT as ASSEMBLY_FORMAT
from openswx.core.assembly import component_file
from openswx.core.document import FORMAT as PART_FORMAT
from openswx.core.document import DocumentError, PartDocument, path_keys, tab_name
from openswx.exchange import migrate
from openswx.files import transfer

MAX_SOURCES = asmform.MAX_STATES  # distinct files and copies in one move, at most

# why a component is made from the copy its assembly keeps, and not from its file
WHY_GONE = "its file is gone"
WHY_IMPORTED = "it was imported, so it lives only in the assembly"
WHY_UNREADABLE = "its file cannot be read"
WHY_WORKSPACE = "its file is outside the agent workspace"
WHY_NOT_OPENSWX = "its file is not an openswx file"
WHY_UNSAVED = "it was never saved to a file"

_SUFFIX = {".oswprt": "part", ".oswasm": "assembly"}
MAX_NAME = 200  # characters of a copy's own name used as its document's name; a longer one is not used


@dataclasses.dataclass
class Top:
    """An assembly to move: its file (`path`, and `link`, the path as the person named it), or what is on screen
    (`data`, `live`: an open assembly, sent as it is shown; `live` is what `shown` read of the open documents its
    components follow). `name`: the cloud document's name, when not the file's. `doc`: the open document `data` was
    read from, when it is to become the cloud assembly (collab_enable: `asmmove.finish` replaces only that tab, and
    only while it still holds `data`)."""

    path: Path | None
    link: Path | None
    data: dict | None = None
    live: dict | None = None
    name: str | None = None
    doc: object | None = dataclasses.field(default=None, repr=False, compare=False)


@dataclasses.dataclass
class Reuse:
    """A document an earlier move or copy put in the Cloud that a source becomes, pinned at its latest state."""

    doc_id: str
    seq: int
    via: str
    changed: bool = False
    answer: str | None = None


@dataclasses.dataclass
class Source:
    """One document of the move: a file, or a copy an assembly keeps.

    `key`: "file:" + the resolved path (normcase) whenever a component names a file, whether or not it is used;
    else "copy:" + the SHA-256 of the copy. `origin`: "file" (read from a file in a Local root: the file leaves on a
    move), "outside" (read from a file outside the Local roots: it is uploaded and stays) or "copy" (made from the
    copy, `why` says why). `path` / `link`: the file named (resolved / as named), None for a copy with no file.
    `data`: the content, migrated and checked. `sha`: the SHA-256 of the file read (None for a copy). `holder`: the
    key of the assembly it was first found in (None for a top). `depth`: 0 for a part, else 1 + the deepest
    subassembly it uses. `uses`: an assembly's source key per component, in component order (an instance takes its
    seed's). `folder`, `doc_name`: where it goes and its name there (`lay_out`). `reuse`: what it becomes instead of
    a new document."""

    key: str
    kind: str
    name: str
    origin: str
    path: Path | None
    link: Path | None
    why: str | None
    data: dict
    sha: str | None
    holder: str | None
    depth: int
    uses: list[str]
    folder: tuple[str, ...] = ()
    doc_name: str = ""
    reuse: Reuse | None = None


@dataclasses.dataclass
class Plan:
    """The move: the keys of the assemblies asked for (`tops`), every source by key (in the order they were
    gathered), and the cloud folders to make (each path below the target -> the local folder it stands for, None
    for a folder named after a Local root)."""

    tops: list[str]
    sources: dict[str, Source]
    folders: dict[tuple[str, ...], Path | None]

    def order(self) -> list[Source]:
        """The order documents are made in: parts as gathered, then assemblies by depth (the deepest last), the tops
        last among those of one depth; each one after everything it uses (an assembly is deeper than all it uses,
        even a top that another top's subassembly uses)."""
        tops = set(self.tops)
        parts = [s for s in self.sources.values() if s.kind != "assembly"]
        asms = [s for s in self.sources.values() if s.kind == "assembly"]
        return parts + sorted(asms, key=lambda s: (s.depth, s.key in tops))

    def leaving(self) -> list[Source]:
        """The sources whose local file leaves on a move (read from a file in a Local root), except a reused one
        whose file changed since (its changes are not in the Cloud)."""
        return [s for s in self.order() if s.origin == "file" and not (s.reuse is not None and s.reuse.changed)]

    def assembly_paths(self) -> list[Path]:
        """The assembly files the move reads."""
        return [s.path for s in self.order() if s.kind == "assembly" and s.origin in ("file", "outside")]


def followed(asm):
    """The open documents the components of the open local assembly `asm` follow, as `Component.doc` follows them
    (a document of the component's kind with a body, not a cloud component): (the name it is open under, document)
    pairs, each once. Command lock held."""
    live = getattr(asm, "live_docs", None) or {}
    met: set[str] = set()
    for c in asm._all_components():
        d = c.linked(live)
        if d is None or d is asm or tab_name(d) in met or not c._shows(d):
            continue
        met.add(tab_name(d))
        yield tab_name(d), d


def shown(doc) -> dict[str, dict]:
    """What the open local assembly `doc` shows of each open document a component follows (by the name it is open
    under, as `Component.doc` follows it), read with the command lock held so it can be used without:
    {"kind", "path"} for a document saved and unchanged (its file is what is shown), else {"kind", "data": its
    content as on screen, "folder": its file's folder, or None, "file": its file, or None}. Open subassemblies it follows are looked into
    too. For `Top.live`."""
    out: dict[str, dict] = {}
    todo, seen = [doc], {id(doc)}
    while todo:
        a = todo.pop()
        for link, d in followed(a):
            if link in out or d is doc:
                continue
            kind, path = getattr(d, "kind", "part"), getattr(d, "path", None)
            if path and not getattr(d, "dirty", False):
                out[link] = {"kind": kind, "path": str(path)}
            else:
                out[link] = {"kind": kind, "data": d.to_dict(), "folder": str(Path(path).parent) if path else None,
                             "file": str(path) if path else None, "mark": d.mark}
            if kind == "assembly" and id(d) not in seen:
                seen.add(id(d))
                todo.append(d)
    return out


class _Unreadable(Exception):
    """A file or copy that cannot be read as what it should be (the reason)."""


def _copy_key(data, folder: Path | None = None) -> str:
    """"copy:" + the SHA-256 of a copy's canonical JSON; with `folder` (an assembly copy whose components name files
    relative to it), that folder too: the same copy held in two folders uses each folder's files, so it is two."""
    text = json.dumps(data, sort_keys=True, separators=(",", ":"), default=str)
    if folder is not None:
        text += "\0" + os.path.normcase(str(folder))
    return "copy:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def _names_relative_files(data) -> bool:
    """Whether an assembly copy has a component whose file is relative (taken from the folder it is held in)."""
    comps = data.get("components") if isinstance(data, dict) else None
    for c in comps if isinstance(comps, list) else ():
        f = component_file(c, Path())
        if f is not None and not f.is_absolute():
            return True
    return False


def _under(p: Path, folder: Path) -> bool:
    return p == folder or p.is_relative_to(folder)


def _resolved(paths) -> list[Path]:
    out: list[Path] = []
    for p in paths:
        try:
            r = Path(p).resolve()
        except (OSError, RuntimeError, ValueError):
            continue
        if r not in out:
            out.append(r)
    return out


def _root_of(p: Path, roots: list[Path]) -> Path | None:
    """The Local root `p` is in (the deepest, when roots nest), or None."""
    inside = [r for r in roots if _under(p, r)]
    return max(inside, key=lambda r: len(r.parts)) if inside else None


def _newer(name: str) -> DocumentError:
    return DocumentError(f"{name} was made with a newer openswx: update to put it in the Cloud (this version would "
                         f"change it on the way)")


def _read(path: Path) -> tuple[str, object]:
    """(the SHA-256 of the file, its JSON), read once. _Unreadable for a file larger than MAX_ASSEMBLY_BYTES, one that
    cannot be read, or one that is not JSON."""
    limit = transfer.MAX_ASSEMBLY_BYTES
    try:
        if path.stat().st_size > limit:
            raise _Unreadable(f"it is larger than {limit} bytes")
        with open(path, "rb") as fh:
            raw = fh.read(limit + 1)
    except OSError as exc:
        raise _Unreadable(str(exc)) from exc
    if len(raw) > limit:
        raise _Unreadable(f"it is larger than {limit} bytes")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError) as exc:
        raise _Unreadable(f"it is not an openswx file: {exc}") from exc
    return hashlib.sha256(raw).hexdigest(), data


def _part(data, name: str) -> dict:
    """`data` checked as a part (as a part file is before it goes into the Cloud) and migrated."""
    if isinstance(data, dict) and migrate.newer(data, PART_FORMAT):
        raise _newer(name)
    try:
        return transfer._checked_part(data, name)
    except DocumentError as exc:
        raise _Unreadable(str(exc)) from exc


def _assembly(data, name: str, label: str) -> dict:
    """`data` checked as an assembly and migrated: its components a list of maps, each named once, each `derived`
    a map (what `asmform.cloud_form` needs)."""
    if not isinstance(data, dict):
        raise _Unreadable("not an openswx assembly")
    if migrate.newer(data, ASSEMBLY_FORMAT):
        raise _newer(name)
    try:
        data = migrate.migrate(data, ASSEMBLY_FORMAT)
    except migrate.FormatError as exc:
        raise _Unreadable(str(exc)) from exc
    comps = data.get("components", [])
    if not isinstance(comps, list):
        raise _Unreadable("its components are not a list")
    names: set[str] = set()
    for c in comps:
        if not isinstance(c, dict):
            raise _Unreadable("a component of this assembly is not a map")
        n = c.get("name")
        if not isinstance(n, str) or not n:
            raise _Unreadable("a component of this assembly has no name")
        if c.get("derived") is not None and not isinstance(c["derived"], dict):
            raise _Unreadable(f"component {n!r}: `derived` is not a map")
        if n in names:
            raise DocumentError(f"{label}: two components are named {n!r}; openswx cannot put it in the Cloud")
        names.add(n)
    return data


class _Gather:
    def __init__(self, roots: list[Path], within: Path | None):
        self.roots = _resolved(roots)
        ws = _resolved([within]) if within is not None else []
        if within is not None and not ws:
            raise DocumentError(f"the agent workspace {str(within)!r} cannot be found")
        self.within = ws[0] if ws else None
        # (the workspace as resolved and as named: a path inside either, as written, may be resolved)
        self.within_named = [self.within] + ([Path(os.path.abspath(within))] if within is not None else [])
        self.sources: dict[str, Source] = {}
        self.busy: list[Source] = []  # the assemblies being read, from the top down
        self.label = ""  # the top being read, for refusals
        self.live: dict[str, dict] = {}  # what is on screen of the open documents components follow (`shown`)
        self.screen = False  # (the assembly being read is one `shown` looked at: `live` applies to its components)

    def inside(self, p: Path) -> bool:
        return self.within is None or _under(p, self.within)

    def inside_as_named(self, p: Path) -> bool:
        """Whether `p` (absolute, not resolved) is in the workspace as written (`..` taken out), so it may be
        resolved: a path outside it is never touched."""
        if self.within is None:
            return True
        q = Path(os.path.abspath(p))
        return any(_under(q, w) for w in self.within_named)

    def refuse_cycle(self, key: str) -> None:
        keys = [s.key for s in self.busy]
        chain = self.busy[keys.index(key):]
        names = " → ".join([s.name for s in chain] + [chain[0].name])
        raise DocumentError(f"{self.label}: {chain[0].name} uses itself through {names}; openswx cannot put it in "
                            f"the Cloud")

    def fits(self, depth: int, level: int) -> None:
        if level - 1 + depth > asmform.MAX_NESTING:
            self.refuse_nesting()

    def refuse_nesting(self) -> None:
        raise DocumentError(f"{self.label}: subassemblies are nested more than {asmform.MAX_NESTING} deep; openswx "
                            f"cannot put it in the Cloud")

    def known(self, key: str, level: int) -> bool:
        """Whether `key` was met already (checking a cycle and the nesting it adds at `level`)."""
        if any(s.key == key for s in self.busy):
            self.refuse_cycle(key)
        s = self.sources.get(key)
        if s is None:
            return False
        if s.kind == "assembly":
            self.fits(s.depth, level)
        return True

    def top(self, t: Top) -> str:
        path = link = None
        if t.path is not None:
            link = Path(t.link if t.link is not None else t.path)
            try:
                path = Path(t.path).resolve()
            except (OSError, RuntimeError, ValueError) as exc:
                raise DocumentError(f"{Path(t.path).name} cannot be read as an openswx assembly: {exc}") from exc
        given = t.data
        own = given.get("name") if isinstance(given, dict) else None
        name = t.name or (link.stem if link is not None else own if isinstance(own, str) and own else "Assembly")
        self.label = label = path.name if path is not None else name
        if given is None and path is None:
            raise DocumentError("an assembly to move has neither a file nor what it holds")
        if path is not None and not self.inside(path):
            raise DocumentError(f"{label} cannot be read as an openswx assembly: {WHY_WORKSPACE}")
        sha = None
        if path is not None:
            try:
                sha, read = _read(path)
            except _Unreadable as exc:
                if given is None:
                    raise DocumentError(f"{label} cannot be read as an openswx assembly: {exc}") from exc
            else:
                if given is None:
                    given = read
                elif given != read:
                    sha = None  # (what goes is what is on screen, not the file: never taken for the file later)
        key = "file:" + os.path.normcase(str(path)) if path is not None else _copy_key(given)
        if self.known(key, 1):
            return key
        try:
            data = _assembly(given, name, label)
        except _Unreadable as exc:
            raise DocumentError(f"{label} cannot be read as an openswx assembly: {exc}") from exc
        if path is None:
            origin, why = "copy", WHY_UNSAVED
        else:
            origin, why = ("file" if _root_of(path, self.roots) else "outside"), None
        s = Source(key, "assembly", name, origin, path, link, why, data, sha, None, 0, [])
        return self.add(s, path.parent if path is not None else None, 1)

    def add(self, s: Source, folder: Path | None, level: int) -> str:
        """Add a new source found at `level` (an assembly: with everything it uses, its components' files taken from
        `folder`)."""
        if len(self.sources) + len(self.busy) + 1 > MAX_SOURCES:
            raise DocumentError(f"{self.label}: it uses more than {MAX_SOURCES} parts and subassemblies; move it in "
                                f"smaller pieces")
        if s.kind == "assembly":
            if level > asmform.MAX_NESTING:
                self.refuse_nesting()
            self.busy.append(s)
            try:
                s.uses = self.components(s, folder, level)
            finally:
                self.busy.pop()
            s.depth = 1 + max((self.sources[k].depth for k in s.uses), default=0)
            self.fits(s.depth, level)
        self.sources[s.key] = s
        return s.key

    def components(self, s: Source, folder: Path | None, level: int) -> list[str]:
        comps = s.data.get("components", [])
        label = s.path.name if s.path is not None else s.name
        seeds = {c["name"]: i for i, c in enumerate(comps) if not c.get("derived")}  # (what an instance follows)
        uses: list[str | None] = [None] * len(comps)
        follows: dict[int, int] = {}
        for i, c in enumerate(comps):
            seed = c["derived"].get("seed") if c.get("derived") else None
            if isinstance(seed, str) and seed in seeds:
                follows[i] = seeds[seed]
            else:
                uses[i] = self.component(c, folder, s.key, level + 1, label)
        for i, j in follows.items():
            uses[i] = uses[j]
        return [u for u in uses if u is not None]

    def shown_of(self, c: dict, folder: Path | None) -> dict | None:
        """The entry of `self.live` component `c` follows, found as `assembly._resolve` does: by its own file; by
        its link when it has no file, or its file is gone and the document of that name has another."""
        link = c.get("link")
        if not isinstance(link, str):
            return None
        q, closed = component_file(c, folder if folder is not None else Path()), c.get("closed")
        if q is None and isinstance(closed, str) and closed:  # (see Component.closed)
            if closed.startswith("#"):
                seen = self.live.get(link)
                return seen if seen is not None and seen.get("mark") == closed else None
            q = Path(closed)
        named = self.live.get(link)
        if q is None or not q.is_absolute() or (named is not None and not {"path", "file"} & named.keys()):
            return named  # (no file to tell it by)
        key = os.path.abspath(q).lower()
        for e in self.live.values():
            f = e.get("path") or e.get("file")
            if f and key in path_keys(f):
                return e
        has_file = named is not None and (named.get("path") or named.get("file"))
        return named if has_file and self.inside_as_named(q) and not q.exists() else None

    def component(self, c: dict, folder: Path | None, holder: str, level: int, label: str) -> str:
        """The source of component `c` of the assembly `holder` (named `label`), found at `level`. A component that
        follows an open document (`self.live`) is that document as it is shown: its file when saved and unchanged,
        else its content on screen (a copy, WHY_UNSAVED)."""
        seen = self.shown_of(c, folder) if self.screen else None
        if seen is not None and "path" in seen:
            c = {**c, "file": seen["path"]}
        elif seen is not None:
            where = Path(seen["folder"]) if seen.get("folder") else folder
            return self.copy(None, {**c, "part": seen["data"]}, None, None, WHY_UNSAVED, holder, where, level, label)
        link = component_file(c, folder if folder is not None else Path())
        path = None
        if link is not None and link.is_absolute():  # (an assembly never saved: only an absolute file can be used)
            if not self.inside_as_named(link):  # (outside the workspace as written: never resolved, never opened)
                path = Path(os.path.abspath(link))
                key = "file:" + os.path.normcase(str(path))
                if self.known(key, level):
                    return key
                return self.copy(key, c, path, link, WHY_WORKSPACE, holder, path.parent, level, label,
                                 link.stem or "Part")
            try:
                path = link.resolve()  # (inside as written: a link may still lead out, checked below)
            except (OSError, RuntimeError, ValueError):
                path = None
        if path is None:
            return self.copy(None, c, None, None, WHY_IMPORTED, holder, folder, level, label)
        key = "file:" + os.path.normcase(str(path))
        if self.known(key, level):
            return key
        name = link.stem or path.stem
        kind = _SUFFIX.get(path.suffix.lower())
        if not self.inside(path):  # (never opened)
            why = WHY_WORKSPACE
        elif not path.is_file():
            why = WHY_GONE
        elif kind is None:
            why = WHY_NOT_OPENSWX
        else:
            try:
                sha, raw = _read(path)
                data = _assembly(raw, name, path.name) if kind == "assembly" else _part(raw, name)
            except _Unreadable:
                why = WHY_UNREADABLE
            else:
                origin = "file" if _root_of(path, self.roots) else "outside"
                screen, self.screen = self.screen, seen is not None  # (a closed file: not what `shown` read)
                try:
                    return self.add(Source(key, kind, name, origin, path, link, None, data, sha, holder, 0, []),
                                    path.parent, level)
                finally:
                    self.screen = screen
        return self.copy(key, c, path, link, why, holder, path.parent, level, label, name)

    def copy(self, key: str | None, c: dict, path: Path | None, link: Path | None, why: str, holder: str,
             folder: Path | None, level: int, label: str, name: str | None = None) -> str:
        """The source made from the copy component `c` holds; `key` is its file's (None: it names no file, so the
        copy's own). Its components' files are taken from `folder`."""
        raw = c.get("part")
        if not isinstance(raw, dict) or not raw:  # (no copy: an empty part, as openswx shows it)
            raw = PartDocument(name or c["name"]).to_dict()
        if key is None:
            relative = folder is not None and raw.get("format") == ASSEMBLY_FORMAT and _names_relative_files(raw)
            key = _copy_key(raw, folder if relative else None)
            if self.known(key, level):
                return key
            own = raw.get("name")
            name = own if isinstance(own, str) and own.strip() and len(own) <= MAX_NAME else c["name"]
        name = name or c["name"]
        kind = "assembly" if raw.get("format") == ASSEMBLY_FORMAT else "part"
        try:
            data = _assembly(raw, name, path.name if path is not None else name) if kind == "assembly" \
                else _part(raw, name)
        except _Unreadable as exc:
            raise DocumentError(f"{label} cannot be read as an openswx assembly: component {c['name']!r}: "
                                f"{exc}") from exc
        return self.add(Source(key, kind, name, "copy", path, link, why, data, None, holder, 0, []), folder, level)


def gather(tops: list[Top], *, roots: list[Path], within: Path | None) -> Plan:
    """The plan of moving `tops` into the Cloud, read from the disk: every distinct file and copy they use, once
    (see the module's description). `roots`: the Local root folders (a file in one leaves on a move; a file outside
    them is uploaded and stays). `within`: an agent's move, confined to that folder: a file outside it is never
    opened (its component is made from its copy, WHY_WORKSPACE). Folders and names are set by `lay_out`.

    Refused (DocumentError, nothing is sent): an assembly that uses itself, subassemblies nested more than
    MAX_NESTING deep, more than MAX_SOURCES sources, two components of one assembly with one name, a part or
    subassembly made with a newer openswx, and a top that cannot be read as an assembly. A subassembly file that
    cannot be read is made from its copy (WHY_UNREADABLE) and its file stays."""
    g = _Gather(roots, within)
    got: dict[int, str] = {}
    # (what is on screen first: a top given with its data is that data, even when another top uses its file)
    for i in sorted(range(len(tops)), key=lambda i: tops[i].data is None):
        g.live = tops[i].live or {}
        g.screen = tops[i].data is not None or bool(g.live)
        got[i] = g.top(tops[i])
    keys: list[str] = []
    for i in range(len(tops)):
        if got[i] not in keys:
            keys.append(got[i])
    return Plan(keys, g.sources, {})


def _common(folders: list[Path]) -> Path:
    try:
        return Path(os.path.commonpath([str(f) for f in folders]))
    except ValueError:  # (other drives)
        return folders[0]


def anchor_of(plan: Plan, roots: list[Path]) -> Path | None:
    """The local folder the target cloud folder stands for: the deepest folder shared by the first top's own folder
    and the sources read from files in its Local root. None when the first top has no file."""
    top = plan.sources[plan.tops[0]] if plan.tops else None
    if top is None or top.path is None:
        return None
    rs = _resolved(roots)
    root = _root_of(top.path, rs)
    folders = [top.path.parent]
    if root is not None:
        folders += [s.path.parent for s in plan.sources.values()
                    if s.origin == "file" and s.path is not None and _root_of(s.path, rs) == root]
    return _common(folders)


def lay_out(plan: Plan, *, anchor: Path | None, roots: list[Path]) -> None:
    """Set each source's `folder` (the cloud folder it goes into, as names below the target) and `doc_name`, and
    `plan.folders`:

    - a file in a Local root under `anchor`: its folder relative to `anchor`;
    - a file in a Local root not under it: (that root's folder name, then its folder relative to the deepest folder
      shared by such files of that root);
    - a copy, or a file outside the Local roots: beside the assembly holding it (where that one goes).

    Within one folder, a name met again (in `order()`) gets " (2)", " (3)"..."""
    rs = _resolved(roots)
    anchor = next(iter(_resolved([anchor])), None) if anchor is not None else None
    placed: dict[str, tuple[Path, tuple[str, ...]] | None] = {}  # key -> (local base, prefix) of a file in a root
    by_root: dict[Path, list[Path]] = {}
    for s in plan.sources.values():
        if s.origin != "file" or s.path is None:
            continue
        if anchor is not None and _under(s.path.parent, anchor):
            placed[s.key] = (anchor, ())
            continue
        root = _root_of(s.path, rs)
        if root is not None:
            by_root.setdefault(root, []).append(s.path.parent)
    bases = {root: _common(parents) for root, parents in by_root.items()}
    for s in plan.sources.values():
        if s.key in placed or s.origin != "file" or s.path is None:
            continue
        root = _root_of(s.path, rs)
        if root is not None:
            placed[s.key] = (bases[root], (root.name or "Local",))
    folders: dict[tuple[str, ...], Path | None] = {}

    def folder_of(s: Source, seen: set) -> tuple[str, ...]:
        where = placed.get(s.key)
        if where is not None:
            base, prefix = where
            rel = s.path.parent.relative_to(base).parts
            for n in range(1, len(prefix) + len(rel) + 1):
                path = (*prefix, *rel)[:n]
                if path not in folders:
                    folders[path] = None if n <= len(prefix) else base.joinpath(*path[len(prefix):])
            return (*prefix, *rel)
        holder = plan.sources.get(s.holder) if s.holder is not None else None
        if holder is None or holder.key in seen:
            return ()
        return folder_of(holder, seen | {s.key})

    for s in plan.sources.values():
        s.folder = folder_of(s, set())
    plan.folders = dict(sorted(folders.items(), key=lambda kv: len(kv[0])))
    taken: dict[tuple[str, ...], set[str]] = {}
    for s in plan.order():
        names = taken.setdefault(s.folder, set())
        name, n = s.name, 1
        while name.casefold() in names:
            n += 1
            name = f"{s.name} ({n})"
        names.add(name.casefold())
        s.doc_name = name


# ------------------------------------------------------------------------------------------- what is in the Cloud
#
# `find_reuse` talks to the server, so it must run with the command lock let go (the requests do that themselves,
# `cloud._request`). Everything else here only works on the plan.


def _int_seq(v) -> int | None:
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else None


def _file_state(s: Source) -> tuple[str, str | None]:
    """What the file of a source is now: ("gone", None), ("read", its SHA-256) or ("unreadable", None). A file
    outside the agent workspace is never looked at: ("unseen", None)."""
    if s.why == WHY_WORKSPACE:
        return "unseen", None
    if s.path is None:
        return "gone", None
    try:
        if not s.path.is_file():
            return "gone", None
        return "read", transfer._sha_file(s.path)
    except OSError:
        return "unreadable", None


def _reuse_of(s: Source, row: dict, doc: dict) -> Reuse | None:
    """What source `s` becomes given the earlier record `row` and the document it points at (already checked), or
    None when it is made again (always for a top sent as it is on screen, not as its file is: `sha` None)."""
    seq = _int_seq(doc.get("seq"))
    if seq is None:
        return None
    via = row["via"]
    if s.key.startswith("copy:"):
        return Reuse(row["doc_id"], seq, via)  # (the same bytes, by how the key is made)
    if s.origin in ("file", "outside") and s.sha is None:
        return None  # (what goes is what is on screen, not its file: the record of the file says nothing about it)
    state, sha = _file_state(s)
    same = state == "read" and row["sha"] is not None and sha == row["sha"]
    if via == "move":
        # the file went to the trash: it is gone, or it is a new file at the same path, which is new
        return Reuse(row["doc_id"], seq, "move") if state in ("gone", "unseen") or same else None
    if state == "unseen":
        return None  # (a copy record is only trusted by comparing the file, which is not opened)
    if state == "gone" or same:
        return Reuse(row["doc_id"], seq, "copy")
    return Reuse(row["doc_id"], seq, "copy", changed=True)  # (it may have changed since: asked)


def find_reuse(plan: Plan, cloud, org_id: str) -> None:
    """Set `reuse` on each source an earlier move or copy already put in the Cloud (see `_reuse_of` for when), when
    that document still answers, is of the source's kind and is in organisation `org_id`. A document that is gone,
    of another kind or in another organisation is made again. Network trouble raises DocumentError (nothing
    starts). Never run with the command lock held."""
    orgs: dict[str, str | None] = {}

    def org_of(pid) -> str | None:
        if not isinstance(pid, str):
            return None
        if pid not in orgs:
            try:
                orgs[pid] = cloud._project(pid)[0].get("id")
            except FileNotFoundError:
                orgs[pid] = None
        return orgs[pid]

    for s in plan.sources.values():
        s.reuse = None
        if s.origin in ("file", "outside") and s.sha is None:
            continue  # (sent as it is on screen, not as its file: never reused, `_reuse_of`)
        row = transfer.earlier(cloud.host, s.key)
        if row is None or row["kind"] != s.kind:
            continue
        what = "looking for what an earlier move put in the Cloud"
        r = cloud._request("GET", f"/api/documents/{row['doc_id']}", what)  # (offline or signed out: raises)
        if r.status_code in (400, 403, 404, 422):
            continue  # (gone, refused, or not ours to see: made again)
        try:
            doc = cloud._answer(r, what, row["doc_id"])  # (any other server trouble raises: nothing starts)
        except (FileNotFoundError, ValueError) as exc:
            if isinstance(exc, DocumentError):
                raise
            continue
        if not isinstance(doc, dict) or doc.get("id") != row["doc_id"]:
            continue  # (a malformed answer)
        if doc.get("kind") != s.kind or org_of(doc.get("project_id")) != org_id:
            continue
        s.reuse = _reuse_of(s, row, doc)


def prune(plan: Plan) -> None:
    """Drop the sources only a reused assembly uses: it is not made again, so what it holds is not gathered (a
    reused assembly that is still being asked about is not counted as reused)."""
    keep: set[str] = set()
    todo = list(plan.tops)
    while todo:
        k = todo.pop()
        if k in keep or k not in plan.sources:
            continue
        keep.add(k)
        s = plan.sources[k]
        if s.reuse is None or (s.reuse.changed and s.reuse.answer is None):
            todo.extend(s.uses)
    plan.sources = {k: s for k, s in plan.sources.items() if k in keep}


def _unanswered(plan: Plan) -> list[Source]:
    return [s for s in plan.order() if s.reuse is not None and s.reuse.changed and s.reuse.answer is None
            and s.path is not None]


def answer(plan: Plan, answers: dict[str, str]) -> list[dict]:
    """Apply the person's answers, `{"<path>": "cloud" | "upload"}`, to the files that changed since they were
    copied to the Cloud: "cloud" keeps the Cloud's document (the local file stays), "upload" makes a new document
    from the file. A path that is not one of those files is ignored. Returns the ones still unanswered, as
    [{path, name, kind, doc_id}]."""
    if not isinstance(answers, dict) or any(
            not isinstance(k, str) or v not in ("cloud", "upload") for k, v in answers.items()):
        raise DocumentError("changed_files: each value is 'cloud' or 'upload'")
    wanted = {os.path.normcase(k): v for k, v in answers.items()}
    for s in _unanswered(plan):
        value = wanted.get(os.path.normcase(str(s.path)))
        if value == "cloud":
            s.reuse.answer = "cloud"
        elif value == "upload":
            s.reuse = None
    prune(plan)  # (a subassembly taken from the Cloud no longer needs what it holds)
    return _changed(plan)


def _changed(plan: Plan) -> list[dict]:
    return [{"path": str(s.path), "name": s.name, "kind": s.kind, "doc_id": s.reuse.doc_id}
            for s in _unanswered(plan)]


class _AtFirstTop:
    def __repr__(self) -> str:
        return "AT_FIRST_TOP"


AT_FIRST_TOP = _AtFirstTop()  # plan_for's anchor: `anchor_of` the plan (a single assembly moved on its own)


def plan_for(tops: list[Top], cloud, org_id: str, *, roots, within, anchor, answers) -> Plan:
    """The whole plan: gather the disk, find what is in the Cloud already, drop what that makes needless, apply
    the answers about changed files (dropping what an answer makes needless), and lay out the folders below
    `anchor` (AT_FIRST_TOP: `anchor_of` the plan). Never run with the command lock held."""
    plan = gather(tops, roots=roots, within=within)
    find_reuse(plan, cloud, org_id)
    prune(plan)
    answer(plan, answers)
    lay_out(plan, anchor=anchor_of(plan, roots) if anchor is AT_FIRST_TOP else anchor, roots=roots)
    return plan


MAX_ANSWERS = MAX_SOURCES  # files answered in one changed_files, at most
MAX_ANSWER_PATH = 4096  # characters of a path in changed_files, at most


def checked_answers(value) -> dict[str, str]:
    """`changed_files` as an agent or the page gave it, checked: None is no answers; else a map of at most
    MAX_ANSWERS entries, each a file's path (text of at most MAX_ANSWER_PATH characters, without the zero
    character) to "cloud" or "upload". DocumentError otherwise."""
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise DocumentError("changed_files: a map of each changed file's path to 'cloud' or 'upload'")
    if len(value) > MAX_ANSWERS:
        raise DocumentError(f"changed_files: at most {MAX_ANSWERS} files")
    for k, v in value.items():
        if not isinstance(k, str) or not k or len(k) > MAX_ANSWER_PATH or "\0" in k:
            raise DocumentError(f"changed_files: each key is a file's path, of at most {MAX_ANSWER_PATH} characters, "
                                f"without the zero character")
        if v not in ("cloud", "upload"):
            raise DocumentError("changed_files: each value is 'cloud' or 'upload'")
    return dict(value)


def _holder_name(plan: Plan, s: Source) -> str:
    h = plan.sources.get(s.holder) if s.holder is not None else None
    if h is None:
        return s.name
    return h.path.name if h.path is not None else h.name


def listing(plan: Plan) -> dict:
    """What a move will do, to show before it starts: `moving` (each document: name, kind, source (its file's
    path, or ""), how ("new", "reused", "from_copy" or "from_outside"), detail, folder (below the target, joined by
    "/"), leaves (its file goes to the trash)), `changed` (the files still to be asked about) and `leaving` (the
    paths of the files that go to the trash)."""
    leaving = {s.key for s in plan.leaving()}
    moving = []
    for s in plan.order():
        if s.reuse is not None:
            how = "reused"
            detail = (f"comes in at its latest cloud state (seq {s.reuse.seq}), which may differ from this "
                      f"assembly's copy")
        elif s.origin == "copy":
            how = "from_copy"
            detail = f"made from the copy in {_holder_name(plan, s)}: {s.why}"
        elif s.origin == "outside":
            how, detail = "from_outside", f"uploaded from {s.path}; that file stays"
        else:
            how, detail = "new", ""
        moving.append({"name": s.name, "kind": s.kind, "source": str(s.path) if s.path is not None else "",
                       "how": how, "detail": detail, "folder": "/".join(s.folder), "leaves": s.key in leaving})
    return {"moving": moving, "changed": _changed(plan), "leaving": [str(s.path) for s in plan.leaving()]}
