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

A component's file that is not in the folder of the assembly asked for, or below it, is an `Outside` (`_Gather.asked_about`), and
so is every one outside the Local folders:
whether it may go along is asked first, unless the user chose it for that assembly on this computer (asmmove.files_to_ask). One that is left out (`gather`: `left`) is made from the copy in the
assembly's own file, which is not always what an open assembly holds: that has read the file. The copy of a subassembly then
brings the copies of its own parts, and no file is read for them: so nothing goes that was not in the plan before.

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
from openswx.core.document import DocumentError, PartDocument
from openswx.core.sources import edited, print_of, whole
from openswx.exchange import migrate
from openswx.files import transfer
from openswx.system import shares
from openswx.system.shareask import shown as as_text

MAX_SOURCES = asmform.MAX_STATES  # distinct files and copies in one move, at most

# why a component is made from the copy its assembly keeps, and not from its file
WHY_GONE = "its file is gone"
WHY_IMPORTED = "it was imported, so it lives only in the assembly"
WHY_UNREADABLE = "its file cannot be read"
WHY_WORKSPACE = "its file is outside the agent workspace"
WHY_NETWORK = "its file is on a network share no file was opened from here"
WHY_NOT_OPENSWX = "its file is not an openswx file"
WHY_UNSAVED = "it was never saved to a file"
WHY_LEFT_OUT = "its file was left out"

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
    a new document. `whose`: which open part a copy is of (shares.whose); for an assembly, which one its components' files
    were chosen for, with `inside`, the subassemblies that lead to it when it is a copy in that one. `stored`: an
    assembly as its file (or the file of the one that keeps the copy) has it, None when no file does. `instead`: the file
    that a copy stands for because it was left out. `screen`: the file of an open document that goes as it is on screen."""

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
    whose: tuple[str, ...] = ()
    inside: tuple[str, ...] = ()
    stored: object = dataclasses.field(default=None, repr=False)
    instead: Path | None = None
    screen: Path | None = None


@dataclasses.dataclass
class Outside:
    """A file to ask about (`_Gather.asked_about`) whose content a component takes along, read by the plan or shown by the open
    assembly: `path`, and `name` as text to show. `component`: that one's name; `holder`: the key of its assembly;
    `source`: the key of what is made of the file. `keys`: how it is remembered that the user chose it for this assembly
    (shares.component_key), `key` the lasting one. `stored`: the copy in the assembly's file, None when it has none."""

    path: Path
    name: str
    component: str
    holder: str
    keys: tuple[str, ...]
    stored: dict | None = dataclasses.field(repr=False)
    source: str = ""

    @property
    def key(self) -> str:
        return self.keys[0]


@dataclasses.dataclass
class Plan:
    """The move: the keys of the assemblies asked for (`tops`), every source by key (in the order they were
    gathered), and the cloud folders to make (each path below the target -> the local folder it stands for, None
    for a folder named after a Local root). `outside`: the component files to ask about. `said`: (the key of an
    assembly, what to say) about components without a shape, and those made from a copy. `alone`: the copies in the
    assemblies' files that stand for files outside an agent's workspace, for AssemblyDocument.save (`leave`). `without`: (the key of
    an assembly, a component of it whose file is left out). `roots`: the Local folders."""

    tops: list[str]
    sources: dict[str, Source]
    folders: dict[tuple[str, ...], Path | None]
    outside: list[Outside] = dataclasses.field(default_factory=list)
    said: list[tuple[str, str]] = dataclasses.field(default_factory=list)
    alone: dict[str, dict[str, dict | None]] = dataclasses.field(default_factory=dict)
    without: list[tuple[str, str]] = dataclasses.field(default_factory=list)
    roots: list[Path] = dataclasses.field(default_factory=list)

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

    def files(self) -> set[str]:
        """The files (normcase) that the move reads: what it can upload, and what can leave."""
        return {os.path.normcase(str(s.path)) for s in self.sources.values() if s.path is not None and s.origin in ("file", "outside")}

    def leaving_once_saved(self, saved: set[str]) -> list[Source]:
        """The sources that are on screen only until their file is written, one of `saved` (normcase): it leaves then, too."""
        return [s for s in self.order() if s.screen is not None and os.path.normcase(str(s.screen)) in saved
                and _root_of(s.screen, self.roots) is not None]

    def assembly_paths(self) -> list[Path]:
        """The assembly files the move reads."""
        return [s.path for s in self.order() if s.kind == "assembly" and s.origin in ("file", "outside")]


def followed(asm):
    """The open documents the components of the open local assembly `asm` follow, as `Component.doc` follows them
    (see core/sources.py; a document of the component's kind with a body, not a cloud component): ((the component's link
    name, its file), document) pairs, each once. Command lock held."""
    live = getattr(asm, "live_docs", None) or {}
    met: set[tuple] = set()
    for c in asm._all_components():
        link = (c.link, c.file)
        if link in met or c.ref is not None or c.follows is not None:
            continue
        d = c.linked(live)
        if d is None or d is asm or not c._shows(d):
            continue
        met.add(link)
        yield link, d


def shown(doc) -> dict[tuple, dict]:
    """What the open local assembly `doc` shows of each open document a component follows (by the component's link name
    and file), read with the command lock held so it can be used without:
    {"kind", "path"} for a document saved and unchanged (its file is what is shown), else {"kind", "data": its
    content as on screen, "folder": its file's folder, or None, "file": its file, or None, "whose": shares.whose}. Open subassemblies it follows are looked into
    too. A part with changes from a recovery that its file does not have is given like an open changed one. For `Top.live`."""
    out: dict[tuple, dict] = {}
    todo, seen = [doc], {id(doc)}
    while todo:
        a = todo.pop()
        for c in a._all_components():
            if c.source.unsaved and c.ref is None:
                out.setdefault((c.link, c.file), {"kind": "part", "data": c.source.current(None), "folder": None,
                                                  "file": whole(c.source.file, c.source.base)})
        for link, d in followed(a):
            if link in out or d is doc:
                continue
            kind, path = getattr(d, "kind", "part"), getattr(d, "path", None)
            if path and not edited(d):
                out[link] = {"kind": kind, "path": str(path)}
            else:
                out[link] = {"kind": kind, "data": d.to_dict(), "folder": str(Path(path).parent) if path else None,
                             "file": shares.real(path, d) if path else None, "whose": shares.whose(d)}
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


def alike(a, b) -> bool:
    """Whether two stored parts or assemblies are the same one, whatever its name."""
    return a == b or isinstance(a, dict) and isinstance(b, dict) and print_of(a) == print_of(b)


Left = dict[str, dict[str, Outside]]  # the files to go without: by `Outside.key`, and by the component's name


def _alone_key(raw: dict) -> str:
    """The key of a copy that stands for a file that is left out. An assembly is another one than with its parts' files."""
    return _copy_key({"alone": raw} if raw.get("format") == ASSEMBLY_FORMAT else raw)


def _left_out(u: Outside) -> dict:
    """What a component is made from when the file `u` is left out: the copy, or an empty part."""
    return u.stored or PartDocument(u.path.stem or "Part").to_dict()


def left_key(u: Outside) -> str:
    """The key of the source that stands for the file `u` when that is left out."""
    return _alone_key(_left_out(u))


def _can_be_used(part) -> bool:
    """Whether the copy `part` of a component can be shown: a part or an assembly that is not damaged nor of a newer openswx."""
    if not isinstance(part, dict) or not part:
        return False
    try:
        _assembly(part, "", "") if part.get("format") == ASSEMBLY_FORMAT else _part(part, "")
    except (_Unreadable, DocumentError, TypeError, ValueError, KeyError, AttributeError):
        return False
    return True


class _Gather:
    def __init__(self, roots: list[Path], within: Path | None, left: Left | None = None, chosen=()):
        self.chosen = _resolved(chosen)
        self.own: Path | None = None  # the folder of the top being read, when it counts as its own (`own_folder`)
        self.left = left or {}
        self.outside: list[Outside] = []
        self.said: list[tuple[str, str]] = []
        self.gone_without: list[tuple[str, str]] = []  # `Plan.without`
        self.unread: dict[str, list[str]] = {}  # key of an assembly that stands for a file left out -> files not used for it
        self.copied: dict[str, list[str]] = {}  # key of an assembly -> its components that are copies in place of their files
        self.elsewhere: dict[str, dict[str, dict | None]] = {}  # `Plan.alone`
        self.far: dict[str, dict] = {}  # key of a file outside the workspace -> the copy that is used for it
        self.kept_by: dict[int, dict] = {}  # id of what an assembly's file holds -> its components by id and by name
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
        self.live: dict[tuple, dict] = {}  # what is on screen of the open documents components follow (`shown`)
        self.whole = False  # (the top is an open assembly that is shared as it is shown: `Top.doc`)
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
        given, self.whole = t.data, t.doc is not None
        self.own = self.own_folder(path)
        own = given.get("name") if isinstance(given, dict) else None
        name = t.name or (link.stem if link is not None else own if isinstance(own, str) and own else "Assembly")
        self.label = label = path.name if path is not None else name
        if given is None and path is None:
            raise DocumentError("an assembly to move has neither a file nor what it holds")
        if path is not None and not self.inside(path):
            raise DocumentError(f"{label} cannot be read as an openswx assembly: {WHY_WORKSPACE}")
        sha = stored = None
        if path is not None:
            try:
                sha, read = _read(path)
            except _Unreadable as exc:
                if given is None:
                    raise DocumentError(f"{label} cannot be read as an openswx assembly: {exc}") from exc
            else:
                stored = read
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
        whose = shares.whose(t.doc) if t.doc is not None else (shares.of_file(path) if path is not None else key,)
        s = Source(key, "assembly", name, origin, path, link, why, data, sha, None, 0, [], whose=whose,
                   stored=data if stored is given else stored)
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

    def component(self, c: dict, folder: Path | None, holder: str, level: int, label: str) -> str:
        """The source of component `c` of the assembly `holder` (named `label`), found at `level`. A component that
        follows an open document (`self.live`) is that document as it is shown: its file when saved and unchanged,
        else its content on screen (a copy, WHY_UNSAVED). A file that is left out is replaced by the copy in the assembly's file."""
        if self.busy[-1].why == WHY_LEFT_OUT:
            return self.alone(c, holder, level, label)
        named = c.get("link"), c.get("file")
        seen = self.live.get(named) if self.screen and all(x is None or isinstance(x, str) for x in named) else None
        if seen is not None and "path" in seen:
            c = {**c, "file": seen["path"]}
        if (far := self.out_of_workspace(c, seen, folder)) is not None:
            if self.whole and _root_of(far, self.roots) is None and (own := self.from_outside(c, far, folder)) is not None:
                if own.key in self.left:
                    return self.without(c, own, holder, level, label)
                here = {**c, "part": seen["data"]} if seen is not None and "data" in seen else c
                if self.on_screen(own, here) is not None:  # (not what the assembly's file has: the user is asked)
                    return self.took(own, self.copy(None, here, None, None, WHY_WORKSPACE, holder, far.parent, level, label,
                                                    stored=own.stored, at=far))
            return self.its_copy(c, far, folder, holder, level, label)
        if seen is not None and "path" not in seen:
            where = Path(seen["folder"]) if seen.get("folder") else folder
            own = self.from_outside(c, seen.get("file"), folder)
            if own is not None and own.key in self.left:
                return self.without(c, own, holder, level, label)
            return self.took(own, self.copy(None, {**c, "part": seen["data"]}, None, None, WHY_UNSAVED, holder, where, level,
                                            label, whose=seen.get("whose", ()), stored=self.in_file(seen), screen=seen.get("file")))
        link = component_file(c, folder if folder is not None else Path())
        path = None
        if link is not None and link.is_absolute():  # (an assembly never saved: only an absolute file can be used)
            if not shares.may_read(link, folder):  # (never looked at either)
                far = Path(os.path.abspath(link))
                own = self.from_outside(c, far, folder)
                if own is not None and own.key in self.left:
                    return self.without(c, own, holder, level, label)
                return self.took(self.on_screen(own, c),
                                 self.copy(None, c, None, None, WHY_NETWORK, holder, folder, level, label,
                                           stored=self.kept(c, far, folder), at=far))
            try:
                path = link.resolve()
            except (OSError, RuntimeError, ValueError):
                path = None
        if path is None:
            return self.copy(None, c, None, None, WHY_IMPORTED, holder, folder, level, label, stored=self.kept(c, None, folder))
        own = self.from_outside(c, path, folder)
        if own is not None and own.key in self.left:
            return self.without(c, own, holder, level, label)
        key = "file:" + os.path.normcase(str(path))
        if self.known(key, level):
            if self.sources[key].origin != "copy":
                return self.took(own, key)
            self.not_from(c, path, self.sources[key].why, holder)
            return self.took(self.on_screen(own, c), key)
        name = link.stem or path.stem
        kind = _SUFFIX.get(path.suffix.lower())
        if not path.is_file():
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
                    return self.took(own, self.add(
                        Source(key, kind, name, origin, path, link, None, data, sha, holder, 0, [],
                               **({"whose": (shares.of_file(path),), "stored": data} if kind == "assembly" else {})),
                        path.parent, level))
                finally:
                    self.screen = screen
        self.not_from(c, path, why, holder)
        return self.took(self.on_screen(own, c), self.copy(key, c, path, link, why, holder, path.parent, level, label, name,
                                                           stored=self.kept(c, path, folder), at=path))

    def out_of_workspace(self, c: dict, seen: dict | None, folder: Path | None) -> Path | None:
        """The file of component `c` (`seen`: as `shown` gives it) when that is outside the agent's workspace, as named or
        where a link leads. One that is outside as named is never looked at."""
        if self.within is None:
            return None
        named = (seen.get("file") or seen.get("path")) if seen is not None else None
        link = Path(named) if named is not None else component_file(c, folder if folder is not None else Path())
        if link is None or not link.is_absolute():
            return None
        if not self.inside_as_named(link):
            return Path(os.path.abspath(link))
        if not shares.may_read(link, folder):
            return None
        try:
            real = link.resolve()
        except (OSError, RuntimeError, ValueError):
            return None
        return None if self.inside(real) else real

    def its_copy(self, c: dict, path: Path, folder: Path | None, holder: str, level: int, label: str) -> str:
        """The source of component `c`, whose file `path` is outside the workspace: the copy that the assembly's file has, also
        when the assembly or the part is open."""
        s = self.busy[-1]
        raw = self.kept(c, path, folder) or self.kept(c, None, folder)
        names = {path, *([link] if (link := component_file(c, folder if folder is not None else Path())) is not None else [])}
        for k in {shares.component_key(w, s.inside, f) for w in s.whose for f in names}:
            self.elsewhere.setdefault(k, {})[c["name"]] = raw
        if raw is None:
            self.no_shape(c, holder, f"the file of the assembly has no copy of {as_text(path.name)}")
        else:
            self.copied.setdefault(holder, []).append(as_text(c["name"]))
        raw = raw or PartDocument(path.stem or "Part").to_dict()
        key = "file:" + os.path.normcase(str(path))
        if self.known(key, level):
            if self.far.get(key) == raw:
                return key
            key = None  # (another copy of the same file)
        else:
            self.far[key] = raw
        return self.copy(key, {**c, "part": raw}, path, path, WHY_WORKSPACE, holder, path.parent, level, label, path.stem or "Part",
                         stored=raw, at=path)

    def from_outside(self, c: dict, path: Path | None, folder: Path | None) -> Outside | None:
        """The file `path` of component `c` of the assembly being read, whose folder is `folder`, when it is one to ask about.
        (The path is only compared.)"""
        if path is None or not self.asked_about(path):
            return None
        s = self.busy[-1]
        return Outside(path, as_text(path.name), c["name"], s.key,
                       tuple(shares.component_key(w, s.inside, path) for w in s.whose), self.kept(c, path, folder))

    def own_folder(self, path: Path | None) -> Path | None:
        """The folder of the assembly `path` when that is its own: not one of the Local folders, nor a folder that has one in it."""
        return None if path is None or any(_under(r, path.parent) for r in self.roots) else path.parent

    def asked_about(self, path: Path) -> bool:
        """The one place that says which component files the user is asked about: those outside the Local folders, and those
        that are neither in the own folder of the assembly asked for (also for the files of its subassemblies, wherever these
        are) nor in a folder that the user moves or copies as a whole. `path`: links followed, where that is allowed."""
        if _root_of(path, self.roots) is None:
            return True
        return not any(_under(path, f) for f in (self.own, *self.chosen) if f is not None)

    def on_screen(self, own: Outside | None, c: dict) -> Outside | None:
        """`own` for a component made from the copy it holds: that is of the file only when it is not the stored one."""
        part = c.get("part")
        return None if own is None or not isinstance(part, dict) or not part or alike(part, own.stored) else own

    def took(self, own: Outside | None, key: str) -> str:
        """`key`, the source that holds the content of the file `own`."""
        if own is not None:
            own.source = key
            self.outside.append(own)
        return key

    def kept(self, c: dict, path: Path | None, folder: Path | None) -> dict | None:
        """The copy of component `c`, which names the file `path` (None: no file), as the file of the assembly being read has it;
        None when it has none that can be used."""
        s = self.busy[-1]
        if s.stored is s.data:
            found = c
        else:
            comps = s.stored.get("components") if isinstance(s.stored, dict) else None
            by = self.kept_by.get(id(s.stored))
            if by is None:
                by = self.kept_by[id(s.stored)] = {}
                for x in comps if isinstance(comps, list) else ():
                    for k in ("id", "name") if isinstance(x, dict) else ():
                        if isinstance(x.get(k), str):
                            by.setdefault((k, x[k]), x)
            found = next((x for k in ("id", "name") if isinstance(c.get(k), str) and (x := by.get((k, c[k]))) is not None
                          and self.names(x, path, folder)), None)
        part = found.get("part") if found is not None else None
        return part if _can_be_used(part) else None

    def names(self, c: dict, path: Path | None, folder: Path | None) -> bool:
        """Whether component `c` of an assembly in `folder` names the file `path` (None: no file)."""
        link = component_file(c, folder if folder is not None else Path())
        if link is None or path is None:
            return link is None and path is None
        if os.path.normcase(os.path.abspath(link)) == os.path.normcase(str(path)):
            return True
        if not self.inside_as_named(link) or not shares.may_read(link, folder):
            return False
        try:
            return os.path.normcase(str(link.resolve())) == os.path.normcase(str(path))
        except (OSError, RuntimeError, ValueError):
            return False

    def in_file(self, seen: dict):
        """What the file of an open assembly that is shown (`seen`: see `shown`) holds, or None."""
        path = seen.get("file")
        if path is None or seen["kind"] != "assembly" or not self.inside(path) or not shares.may_read(path):
            return None
        try:
            return _read(path)[1]
        except _Unreadable:
            return None

    def without(self, c: dict, own: Outside, holder: str, level: int, label: str) -> str:
        """The source of component `c` without its file `own`: the copy there was when that was decided."""
        own = self.left[own.key].get(c["name"], own)
        raw = _left_out(own)
        self.gone_without.append((holder, c["name"]))
        if own.stored is None:
            self.no_shape(c, holder, f"{own.name} was left out, and the assembly has no copy of it")
        else:
            self.copied.setdefault(holder, []).append(as_text(c["name"]))
        return self.copy(None, {**c, "part": raw}, None, None, WHY_LEFT_OUT, holder, None, level, label, stored=raw, at=own.path,
                         instead=own.path)

    def not_from(self, c: dict, path: Path, why: str | None, holder: str) -> None:
        """Component `c` is made from the copy it holds, as its file `path` is gone or cannot be read (`why`): what to say."""
        if why not in (WHY_GONE, WHY_UNREADABLE):
            return
        if _can_be_used(c.get("part")):
            self.copied.setdefault(holder, []).append(as_text(c["name"]))
        else:
            self.no_shape(c, holder, f"{as_text(path.name)} {'is gone' if why == WHY_GONE else 'cannot be read'}, and the assembly has no copy of it")

    def no_shape(self, c: dict, holder: str, why: str) -> None:
        self.said.append((holder, f"{as_text(c['name'])} in {as_text(self.busy[-1].name)} has no shape in the Cloud: {why}."))

    def alone(self, c: dict, holder: str, level: int, label: str) -> str:
        """The source of component `c` of a copy that stands for a file left out: the copy in that one, whatever file it names."""
        file, raw = component_file(c, Path()), c.get("part")
        if file is not None:
            self.unread.setdefault(holder, []).append(as_text(file.name))
        if not _can_be_used(raw):
            self.no_shape(c, holder, "the assembly has no copy of it")
            raw = PartDocument(c["name"]).to_dict()
        return self.copy(None, {**c, "part": raw}, None, None, WHY_LEFT_OUT, holder, None, level, label, stored=raw)

    def all_said(self) -> list[tuple[str, str]]:
        for key, names in self.copied.items():
            asm, n = as_text(self.sources[key].name), len(names)
            shown = names if n <= 5 else [*names[:5], f"{n - 5} more"]
            self.said.append((key, f"{names[0]} in {asm} was made from the copy in the assembly, not from its file." if n == 1 else
                              f"{', '.join(shown[:-1])} and {shown[-1]} in {asm} were made from the copies in the assembly, not from their files."))
        for key, files in self.unread.items():
            files = list(dict.fromkeys(files))
            more = f" and {len(files) - 5} more" if len(files) > 5 else ""
            self.said.append((key, f"{as_text(self.sources[key].name)} has the copies of its own parts. These files were not used for it: "
                                   f"{', '.join(files[:5])}{more}."))
        return self.said

    def copy(self, key: str | None, c: dict, path: Path | None, link: Path | None, why: str, holder: str,
             folder: Path | None, level: int, label: str, name: str | None = None, whose: tuple[str, ...] = (),
             stored=None, at: Path | None = None, instead: Path | None = None, screen: Path | None = None) -> str:
        """The source made from the copy component `c` holds; `key` is its file's (None: it names no file, so the
        copy's own). Its components' files are taken from `folder`. stored: the copy as the assembly's file has it. at: the
        file it names, also where that is not used. screen: see Source."""
        raw = c.get("part")
        if not isinstance(raw, dict) or not raw:  # (no copy: an empty part, as openswx shows it)
            raw = PartDocument(name or c["name"]).to_dict()
        if key is None:
            relative = folder is not None and raw.get("format") == ASSEMBLY_FORMAT and _names_relative_files(raw)
            key = _alone_key(raw) if why == WHY_LEFT_OUT else _copy_key(raw, folder if relative else None)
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
        inside: tuple[str, ...] = ()
        if kind == "assembly" and not whose:  # (in the assembly that keeps it, not the one its file is)
            own = c.get("id") if isinstance(c.get("id"), str) else c["name"]
            whose = self.busy[-1].whose
            inside = (*self.busy[-1].inside, os.path.normcase(str(at)) if at is not None else own)
        return self.add(Source(key, kind, name, "copy", path, link, why, data, None, holder, 0, [], whose=whose, inside=inside,
                               stored=data if stored is raw else stored, instead=instead,
                               screen=Path(screen) if screen is not None else None), folder, level)


def gather(tops: list[Top], *, roots: list[Path], within: Path | None, left: Left | None = None, chosen=()) -> Plan:
    """The plan of moving `tops` into the Cloud, read from the disk: every distinct file and copy they use, once
    (see the module's description). `roots`: the Local root folders (a file in one leaves on a move; a file outside
    them is uploaded and stays). `within`: an agent's move, confined to that folder: a file outside it is never
    opened (its component is made from its copy, WHY_WORKSPACE). `left`: the component files to go
    without (WHY_LEFT_OUT). `chosen`: the folders that the user moves or copies as a whole. Folders and names are set by `lay_out`.

    Refused (DocumentError, nothing is sent): an assembly that uses itself, subassemblies nested more than
    MAX_NESTING deep, more than MAX_SOURCES sources, two components of one assembly with one name, a part or
    subassembly made with a newer openswx, and a top that cannot be read as an assembly. A subassembly file that
    cannot be read is made from its copy (WHY_UNREADABLE) and its file stays."""
    g = _Gather(roots, within, left, chosen)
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
    return Plan(keys, g.sources, {}, g.outside, g.all_said(), g.elsewhere, g.gone_without, g.roots)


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
    plan.outside = [u for u in plan.outside if u.holder in keep and u.source in keep]
    plan.said = [x for x in plan.said if x[0] in keep]
    plan.without = [x for x in plan.without if x[0] in keep]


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


def leaves_as(file: Path, named: Path | None) -> Path:
    """What goes to the recycle bin when `file` leaves that the move found at `named`: a link itself, and not the file it
    leads to; else the file, also when a folder on the way to it is a link."""
    try:
        if named is not None and named.is_symlink() and os.path.normcase(named.resolve()) == os.path.normcase(file):
            return Path(os.path.abspath(named))
    except (OSError, RuntimeError):  # (it cannot be looked at now: the move looks again)
        pass
    return file


def leaving_row(file: Path, named: Path | None, detail: str = "") -> dict:
    """What a row of the list (`listing`) says of a file that leaves: `source`, `detail`, and `link`, the file that stays when
    only a link to it goes."""
    gone = leaves_as(file, named)
    if gone == file:
        return {"source": str(file), "detail": detail}
    return {"source": str(gone), "detail": "; ".join(filter(None, [detail, f"a link to {file}; that file stays"])), "link": str(file)}


def _changed(plan: Plan) -> list[dict]:
    return [{"path": str(s.path), "name": s.name, "kind": s.kind, "doc_id": s.reuse.doc_id}
            for s in _unanswered(plan)]


class _AtFirstTop:
    def __repr__(self) -> str:
        return "AT_FIRST_TOP"


AT_FIRST_TOP = _AtFirstTop()  # plan_for's anchor: `anchor_of` the plan (a single assembly moved on its own)


def plan_for(tops: list[Top], cloud, org_id: str, *, roots, within, anchor, answers, left=None, chosen=()) -> Plan:
    """The whole plan: gather the disk, find what is in the Cloud already, drop what that makes needless, apply
    the answers about changed files (dropping what an answer makes needless), and lay out the folders below
    `anchor` (AT_FIRST_TOP: `anchor_of` the plan). left, chosen: as for `gather`. Never run with the command lock held."""
    plan = gather(tops, roots=roots, within=within, left=left, chosen=chosen)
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


def listing(plan: Plan, saved: set[str] = frozenset()) -> dict:
    """What a move will do, to show before it starts: `moving` (each document: name, kind, source (its file's
    path, or ""), how ("new", "reused", "from_copy" or "from_outside"), detail, folder (below the target, joined by
    "/"), leaves (its file goes to the trash); for a link, `source` is the link, which goes, and link the file it leads
    to, which stays), `changed` (the files still to be asked about) and `leaving` (the
    paths of the files that go to the trash). saved: the files (normcase) of open documents that are saved first."""
    late = {s.key: s.screen for s in plan.leaving_once_saved(saved)}
    leaving = {s.key for s in plan.leaving()} | set(late)
    moving = []
    for s in plan.order():
        if s.reuse is not None:
            how = "reused"
            detail = (f"comes in at its latest cloud state (seq {s.reuse.seq}), which may differ from this "
                      f"assembly's copy")
        elif s.key in late:
            how, detail = "new", "saved first"
        elif s.origin == "copy":
            how = "from_copy"
            detail = f"made from the copy in {_holder_name(plan, s)}: {s.why}"
        elif s.origin == "outside":
            how, detail = "from_outside", f"uploaded from {s.path}; that file stays"
        else:
            how, detail = "new", ""
        row = {"name": s.name, "kind": s.kind, "source": str(late.get(s.key) or s.path or ""),
               "how": how, "detail": detail, "folder": "/".join(s.folder), "leaves": s.key in leaving}
        if s.key in leaving:
            row |= leaving_row(late.get(s.key) or s.path, s.link, detail)
        moving.append(row)
    return {"moving": moving, "changed": _changed(plan), "leaving": [row["source"] for row in moving if row["leaves"]]}
