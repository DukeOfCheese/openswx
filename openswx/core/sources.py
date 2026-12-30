"""Where a component's part comes from: the one place that says which open document or file a component follows.

Each component of an assembly has a `Source`, shared by the components of the same part. A part with a file is known by
that file: the component shows the document that is open from it, else what the file held when it was last read. A part
without one (never saved, or a copy edited in the place of a file that could not be used) is known by the document
itself. A name never decides: `link` is only the tab its document was last open in, and `called` what the bill of materials
calls the part (core/partnames.py).

The assembly's undo steps hold the same `Source` objects (`Snapshot.sources`), so what saving, renaming, moving or
closing a document changes here holds for every state Undo can bring back.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import sys
import threading
import weakref
from pathlib import Path

from openswx.system import shares, snapshots

_MU = threading.Lock()
_ALL: "weakref.WeakSet[Source]" = weakref.WeakSet()


def path_key(p) -> str:
    """A path as text to compare: nothing is looked up, so it can be one on a share that may not be looked at. (Letter
    case counts on Linux only, where Block and block are two files.)"""
    key = os.path.normpath(shares.ordinary(p)).replace("\\", "/")
    return key if sys.platform.startswith("linux") else key.lower()


class HasPath:
    """A document with a file: `path`. Counts every change of one, for `_index`."""
    paths_changed = 0

    @property
    def path(self) -> str | None:
        return self.__dict__.get("_path")

    @path.setter
    def path(self, value: str | None) -> None:
        self.__dict__["_path"] = value
        HasPath.paths_changed += 1


class OpenDocs(dict):
    """The open documents by tab name, counting its changes."""
    changes = 0

    def _counted(name):  # noqa: N805
        plain = getattr(dict, name)

        def method(self, *args, **kwargs):
            self.changes += 1
            return plain(self, *args, **kwargs)
        return method

    __setitem__, __delitem__, clear = _counted("__setitem__"), _counted("__delitem__"), _counted("clear")
    pop, popitem, update, setdefault = _counted("pop"), _counted("popitem"), _counted("update"), _counted("setdefault")
    del _counted


def file_keys(doc) -> set[str]:
    """The file an open document has, as `path_key` writes it: as it was given, and with links followed (asked once), on a
    share only when that may be looked at."""
    path = str(doc.path)
    got = doc.__dict__.get("_file_keys")
    if got is None or got[0] != path:
        got = doc._file_keys = (path, {path_key(path), path_key(shares.real(path, doc))})
    return got[1]


def _real_of(path, keys: set[str]) -> str:
    """Of the `file_keys` of a document whose file was `path`: the one with links followed, as they were at that time."""
    return next(iter(keys - {path_key(path)}), path_key(path))


def _index(docs) -> tuple[dict, dict]:
    """({id of an open document: its tab name}, {file key: the document open from it})."""
    stamp = (docs.changes, HasPath.paths_changed) if isinstance(docs, OpenDocs) else None
    got = getattr(docs, "_index", None) if stamp is not None else None
    if got is not None and got[0] == stamp:
        return got[1]
    names, files = {}, {}
    for n, d in list(docs.items()):
        names[id(d)] = n
        if getattr(d, "path", None):
            for k in file_keys(d):
                files.setdefault(k, d)
    if stamp is not None:
        docs._index = (stamp, (names, files))
    return names, files


def same_place(a, b, *docs) -> bool:
    """Whether two paths are one file, however they are written (case, slashes, short names, links); also when no file
    is there. One on a share that may not be looked at (see shares.may_look, also for `docs`) is only compared as text."""
    if a is None or b is None:
        return False
    if path_key(a) == path_key(b):
        return True
    if not (shares.may_look(a, *docs) and shares.may_look(b, *docs)):
        return False
    try:
        return os.path.samefile(a, b)
    except OSError:
        return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))


def name_of_file(path, stored: str) -> str:
    """The name of a document opened from the file `path`, which holds the name `stored`: the file's. In the copy the browser
    sent of a file, "_" stands for a character that is not kept in its name, so the stored name is taken where they agree."""
    from openswx.system import recent
    stem = Path(path).stem
    alike = isinstance(stored, str) and len(stored) == len(stem) and all(b in (a, "_") for a, b in zip(stored, stem))
    return stored if alike and recent._uploaded(Path(path)) else stem


def owner(docs, file, but=None):
    """The open document other than `but` whose file is `file`, or None: two documents never have the same file."""
    return next((d for d in docs.values() if d is not but and getattr(d, "path", None) and same_place(file, d.path, d, but)), None)


def open_from(docs, file, base) -> object | None:
    """The document of `docs` that is open from `file` (a relative one is taken from the folder `base`), or None."""
    p = whole(file, base)
    files = _index(docs)[1] if p is not None and docs else {}
    if not files:
        return None
    return files.get(path_key(p)) or next((files[k] for k in _keys(file, base) if k in files), None)


def whole(file, base) -> Path | None:
    """The path `file` names, as written (a relative one is taken from the folder `base`); None when it names none."""
    if not isinstance(file, str) or not file or "\0" in file:
        return None
    p = Path(shares.ordinary(file))
    if p.is_absolute() or str(p).startswith(("\\\\", "//")):
        return p
    return None if base is None else Path(os.path.abspath(base)) / p  # (None: relative to a folder not known here)


_real: tuple[int, dict] = (0, {})  # (HasPath.paths_changed when it was begun, {path: its key with links followed})


def _keys(file, base) -> tuple:
    p = whole(file, base)
    if p is None:
        return ()
    key = path_key(p)
    return (key,) if shares.share_of(p) is not None else tuple(dict.fromkeys((key, _real_key(p))))  # (a share is not looked at only to compare)


def _real_key(p: Path) -> str:
    """The key of an ordinary path with links followed. Asked again only once a document got another file: this runs whenever an
    assembly is shown, and a drive that is not connected takes seconds to answer."""
    global _real
    if _real[0] != HasPath.paths_changed:
        _real = (HasPath.paths_changed, {})
    known = _real[1]
    if str(p) not in known:
        try:
            known[str(p)] = path_key(p.resolve())
        except (OSError, RuntimeError, ValueError):
            known[str(p)] = path_key(p)
    return known[str(p)]


def content_of(doc) -> str:
    """What a document holds, to tell whether it was changed: without its name, and how it was made."""
    return json.dumps({k: v for k, v in doc.to_dict().items() if k not in ("name", "journal")}, sort_keys=True, default=str)


_ID = re.compile(r"[\w-]{1,64}\.[\w-]{8,64}\.\d+")  # (collab/ids.py: `<user id>.<client id>.<n>`)
_NOT_THE_PART = {"name", "journal", "active_config", "drawing", "study", "named_views", "display_state"}


def print_of(part: dict) -> str:
    """A digest of what makes a stored part the part it is, to find copies of one part: made or read twice, it gets other ids,
    and a name, a view or the configuration shown do not make another part."""
    def bare(d):
        out = {k: v for k, v in d.items() if k not in _NOT_THE_PART}
        if isinstance(d.get("features"), list):
            out["features"] = [body_apart(f) for f in d["features"]]
        if isinstance(d.get("components"), list):
            out["components"] = [{**{k: v for k, v in c.items() if k not in ("link", "file", "bom_name", "bom_id", "bom_for", "origin_at")},
                                  "part": bare(c["part"]) if isinstance(c.get("part"), dict) else None}
                                 for c in d["components"] if isinstance(c, dict)]
        return out

    def body_apart(f):  # (a SOLIDWORKS part has a body for each configuration, which the assembly may use several of)
        params = f.get("params") if isinstance(f, dict) else None
        if not isinstance(params, dict) or f.get("type") != "import" or not str(params.get("source", "")).lower().endswith(".sldprt"):
            return f
        return {**f, "params": {k: v for k, v in params.items() if k not in ("brep", "notes")}}
    met: dict[str, str] = {}
    text = json.dumps(snapshots._intern(bare(part), {}), sort_keys=True, default=str)
    return hashlib.sha256(_ID.sub(lambda m: met.setdefault(m[0], f"#{len(met)}"), text).encode("utf-8", "surrogatepass")).hexdigest()


def origin_of(path, virtual: tuple[str, ...] = ()) -> tuple[str, str]:
    """(`Source.origin`, `Source.at`) of a part read from the file `path`. virtual: the names that lead to a part stored
    inside that file."""
    with open(path, "rb") as f:
        held = hashlib.file_digest(f, "sha256")
    inside = "".join(f"|{v.lower()}" for v in virtual)
    held.update(inside.encode("utf-8", "surrogatepass"))
    return held.hexdigest()[:32], path_key(os.path.abspath(path)) + inside


def first_id(part: dict) -> str:
    """The id of the first feature of a stored part (of the first component of an assembly), which it keeps when it is edited,
    saved or moved; "" when it has none."""
    items = part.get("features") or part.get("components")
    got = items[0].get("id") if isinstance(items, list) and items and isinstance(items[0], dict) else None
    return got if isinstance(got, str) else ""


def same_part_place(a: str, b: str) -> bool:
    """Whether two `Source.place` are of one part: the id and the file both say so."""
    (who, _, one), (other, _, two) = a.partition(" "), b.partition(" ")
    if not who or who != other or not one or not two:
        return False
    return one == two if "|" in (one[0], two[0]) else not set(_keys(one, None)).isdisjoint(_keys(two, None))


def place_from(place: str, folder, back: bool = False) -> str:
    """A `Source.place` with its file relative to `folder`, to save it (back: read again); "" when it cannot be."""
    who, _, where = place.partition(" ")
    if where.startswith("|"):
        return place
    if back:
        p = whole(where, folder)
        return f"{who} {path_key(p)}" if p is not None else ""
    try:
        return f"{who} {os.path.relpath(where, path_key(folder))}".replace("\\", "/")
    except ValueError:  # (another drive)
        return ""


def mark_of(part: dict, file: str | None) -> str:
    """What the keys an assembly saves about a part are about (`Source.saved`): its first id, and its file as the assembly
    writes it, or its name when it has none."""
    return f"{first_id(part)} {file or part.get('name', '')}"


SAVED_KEYS = ("bom_name", "bom_id", "bom_for", "bom_size", "origin", "origin_at")  # of a component, in a local assembly's file


class Source:
    """What one or more components of an assembly are of."""

    def __init__(self, part: dict, link: str | None = None, file: str | None = None, base=None):
        self.part = part  # the copy the assembly keeps, as last read or saved
        self.link = link  # the name of its document's tab, when it was open
        self.called: str | None = None  # the part's name for the bill of materials, once it has one (core/partnames.py)
        self.tag: str | None = None  # tells it from the assembly's other parts, whatever its name: a drawing's rows have it
        self.called_for: str | None = None  # what the part itself was named then (`own_name`)
        self.origin: str | None = None  # the SOLIDWORKS part it was read from, whichever size: a digest of the file,
        self.at: str | None = None  # and where that was, to know it when it was changed since (only saved relative)
        self.size: str | None = None  # the name of the configuration it shows of that part, when the part has several
        self.printed: tuple | None = None  # (core/partnames.py: a stored part, and its print as this version reads it)
        self._print: tuple = (None, "")
        self.file = file  # its own file (.oswprt / .oswasm), when it has one
        self.base = base  # the folder a relative `file` is taken from
        self.doc = None  # the open document it follows while that has no file: a new part, or a copy (`stands_for`)
        self.loaded = None  # the document made from `part`, to show it while none is open
        self.missing = False  # its file was not found when the assembly was opened (the copy is used)
        self.unsaved = False  # `part` has changes that `file` does not have (a recovered assembly)
        self.granted: tuple | None = None  # the one file that may be read again for it (see `grant`); None: no file may
        self.holder = None  # (a weak reference to the assembly: it never follows itself)
        self._found: tuple = (None, None, ())
        with _MU:
            _ALL.add(self)

    def grant(self, real: str | None = None) -> None:
        """Its file, as it is now, may be read again later: only for who may read it as the assembly is opened or the part is put
        in it (AssemblyDocument._permit), or once that very file has been open in a tab. With another `file` or `base` the
        grant is gone, and a source has none to begin with, wherever it comes from. `real`: the key of that file with the
        links followed that were there at the time (None: its path has none); a re-read that ends elsewhere is not made."""
        p = whole(self.file, self.base)
        self.granted = (path_key(p), real or path_key(p)) if p is not None else None

    def may_be_read(self) -> bool:
        p = whole(self.file, self.base) if self.granted is not None else None
        return p is not None and self.granted[0] == path_key(p)

    def keys(self) -> tuple:
        if self._found[:2] != (self.file, self.base):
            self._found = (self.file, self.base, _keys(self.file, self.base))
        return self._found[2]

    def open_in(self, docs):
        """The document of `docs` it follows, or None."""
        if not docs:
            return None
        names, files = _index(docs)
        if self.doc is not None and id(self.doc) in names:
            return self.doc
        if not self.file or self.unsaved:
            return None
        d = next((files[k] for k in self.keys() if k in files), None)
        return None if d is None or self.holder is not None and d is self.holder() else d

    def own_name(self, docs) -> str | None:
        """What the part itself is named: after its file, else as its document; None for one only the assembly has."""
        if isinstance(self.file, str) and self.file:
            return Path(shares.ordinary(self.file)).stem
        d = self.open_in(docs)
        return tab_of(docs, d) if d is not None and getattr(d, "stands_for", None) is None else None

    def renamed(self, docs) -> str | None:
        """The part's own name, when that is another one than it was when the bill of materials named it."""
        now = self.own_name(docs) if self.called and self.called_for else None
        return now if now != self.called_for else None

    def changed_copy(self, docs) -> bool:
        """Whether it shows a copy of its part that is not the part any more."""
        d = self.open_in(docs)
        return d is not None and getattr(d, "stands_for", None) is not None and not self.copy_in_place(d)

    def identity(self, docs) -> tuple:
        """What it is of, the same for each source of the same part; a part without a file is ("held", name, size, print): two
        sizes of a SOLIDWORKS part are two parts."""
        if isinstance(self.file, str) and self.file:
            key = (self.keys() or (path_key(self.file),))[-1]
            return ("file", key, id(self)) if self.unsaved or self.changed_copy(docs) else ("file", key)
        d = self.open_in(docs)
        if d is not None and getattr(d, "stands_for", None) is None:
            return "open", id(d)
        name = self.part.get("name")
        if self.origin and not self.changed_copy(docs):
            return "held", name if isinstance(name, str) else "", self.size, "", self.origin, self.at
        return "held", name if isinstance(name, str) else "", self.size, self.print_now(docs)

    def place(self, docs) -> str:
        """What tells that a part put in later is this one: "<id> <file's key>", or "<id> |<name>" without a file (what it holds
        is the id then), with "|<size>" after it for one that has a size. "" when nothing does: a copy that was changed, or a part without ids. Never saved as it is (the path
        is a whole one: see partnames.keep_places)."""
        if self.unsaved or self.changed_copy(docs):
            return ""
        name = f"|{self.part.get('name', '')}"
        if isinstance(self.file, str) and self.file:
            who, where = first_id(self.part), (self.keys() or ("",))[-1]
        elif self.open_in(docs) is not None:
            who, where = first_id(self.part), name
        else:
            who, where = self.origin or self.print_now(docs), name + (f"|{self.size}" if self.size else "")
        return f"{who} {where}" if who and where else ""

    def saved(self) -> dict:
        """What an assembly's file says of it besides the part and its file. Another version keeps these keys when it gives the
        component another part, so `bom_for` says what they are about."""
        out = {k: v for k, v in (("bom_name", self.called), ("bom_id", self.tag), ("bom_size", self.size), ("origin", self.origin)) if v}
        return {**out, "bom_for": mark_of(self.part, self.file)} if out else {}

    def read_saved(self, given: dict) -> None:
        """Take what `saved` wrote, once `file` and `base` are known, if it is about this part."""
        given = {k: v for k in SAVED_KEYS if isinstance(v := given.get(k), str) and 0 < len(v) <= 8192}
        (was_id, _, was), (now_id, _, now) = (m.partition(" ") for m in (given.get("bom_for", ""), mark_of(self.part, self.file)))
        if self.file:  # (the assembly can have been saved in another folder: the end of the path is the same)
            end = "/" + path_key(was).lstrip("./") if was else "/"
            fits = was == now or bool(now_id) and was_id == now_id and end != "/" and f"/{(self.keys() or ('',))[0]}".endswith(end)
        else:
            fits = (was_id, was) == (now_id, now)
        if not fits:
            return
        self.called, self.tag, self.size, self.origin = (given.get(k) for k in ("bom_name", "bom_id", "bom_size", "origin"))
        if self.origin and self.base is not None and "origin_at" in given:
            self.at = f"{path_key(os.path.abspath(self.base))}/{given['origin_at']}"

    def at_from(self, *folders) -> str | None:
        """`at` relative to the first of the folders it is in; None when it is elsewhere, which is not for others to read."""
        tops = [path_key(os.path.abspath(f)) + "/" for f in folders]
        return next((self.at[len(t):] for t in tops if self.at.startswith(t)), None) if self.origin and self.at else None

    def print_now(self, docs) -> str:
        if self.changed_copy(docs):
            return print_of(self.open_in(docs).to_dict())
        if self._print[0] is not self.part:
            self._print = (self.part, print_of(self.part))
        return self._print[1]

    def copy_in_place(self, doc) -> bool:
        """Whether `doc` is a copy edited in place of its part and nobody changed it: then the part is as it was."""
        stands = getattr(doc, "stands_for", None)
        return stands is not None and not getattr(doc, "path", None) and content_of(doc) == stands["content"]

    def current(self, docs) -> dict:
        """What the assembly stores as its copy of the part now."""
        d = self.open_in(docs) or self.loaded
        return self.part if d is None or self.copy_in_place(d) else d.to_dict()

    def take(self, docs) -> None:
        """Make that its copy. (Of an open document really a copy: what `to_dict` returns shares its features, which go on
        changing. Nobody changes one that is only shown: see commands/assembly.py, _copy_tab.)"""
        now = self.current(docs)
        if now is not self.part and now != self.part:  # (else what was worked out of the copy still holds)
            self.part = copy.deepcopy(now) if self.open_in(docs) is not None else now

    def not_in_file(self, docs) -> bool:
        """Whether what it shows is not in its file (or, for a part without one, in none)."""
        d = self.open_in(docs)
        if d is None or self.unsaved:
            return self.unsaved
        return not self.copy_in_place(d) if getattr(d, "stands_for", None) else bool(getattr(d, "dirty", False))

    def _changed(self) -> None:
        """Its file is another one now: the assembly that has it is not saved like that."""
        asm = self.holder() if self.holder is not None else None
        if asm is not None and not asm.cloud and getattr(asm, "view_only", None) is None \
                and any(c.source is self for c in asm._all_components()):
            asm.dirty = True


def tab_of(docs, doc) -> str | None:
    """The tab name of the open document `doc`, or None."""
    return _index(docs)[0].get(id(doc))


def every() -> list[Source]:
    with _MU:
        return list(_ALL)


def _reread(s: Source) -> None:
    """The part as it is in its file, when that was granted and its assembly may read it now; else the copy stays."""
    asm = s.holder() if s.holder is not None else None
    s.loaded = None
    if asm is not None and s.may_be_read():
        asm.read_again(s)


def check_reach(path) -> None:
    """Every save of a document comes by here: an agent with a workspace writes no file outside it (DocumentError)."""
    from openswx.core.document import DocumentError
    from openswx.session import in_reach
    if not in_reach(path):
        raise DocumentError(f"{Path(path).name} is outside the agent workspace, so it was not written")


def saved(doc, was: str | None) -> None:
    """`doc` was written to its `path`; `was`: the file it had before. What followed it while it had no file has that
    file now. A copy edited in place of a part, or a part saved under another name, goes its own way: what it was of
    keeps its own file and shows that."""
    before = doc.__dict__.get("_file_keys")  # (of the file it had, unless it was asked for since)
    real = _real_of(was, before[1]) if was and before is not None and before[0] == str(was) else None
    keys = file_keys(doc)
    for s in every():
        if s.doc is doc:
            s.doc = None
            if s.file is None:
                s.file, s.base, s.loaded, s.missing = str(Path(doc.path).resolve()), None, None, False
                s.grant()
                s._changed()
                asm = s.holder() if s.holder is not None else None
                if asm is not None and not asm.cloud:  # (made here, and put in the assembly before it had a file)
                    shares.note_component(shares.whose(asm), s.file)
    doc.__dict__.pop("stands_for", None)
    if was:
        old = set(_keys(str(was), None)) - keys
        for s in every() if old else ():
            if not s.unsaved and old & set(s.keys()):
                if real is not None:  # (it was open here)
                    s.grant(real)
                _reread(s)


def closed(doc) -> None:
    """The tab of `doc` was closed: what followed it shows its file, or the copy the assembly has. A part that has no
    file yet stays as it was."""
    keys = file_keys(doc) if getattr(doc, "path", None) else set()
    for s in every():
        if s.doc is doc:
            s.doc = None
            if s.loaded is doc:  # (a part only the assembly has: edited there, so its changes stay)
                part = copy.deepcopy(doc.to_dict())
                if not s.copy_in_place(doc):
                    s.origin = s.at = s.size = None  # (another part than the file's from now on)
                    s._changed()
                s.part = {**part, "name": doc.stands_for["name"]}
                doc.name = doc.stands_for["name"]
            elif not s.file:
                s.link = None
                if getattr(doc, "body", None) is not None:  # (else the assembly showed its copy)
                    s.part, s.loaded = copy.deepcopy(doc.to_dict()), None
                    s._changed()
            elif not s.unsaved:  # (the file can be there again)
                _reread(s)
        elif keys and not s.unsaved and keys & set(s.keys()):
            s.grant(_real_of(doc.path, keys))
            _reread(s)


def keep_it(docs, doc) -> list[str]:
    """The tab names of the open assemblies that show `doc`, which has no file, and keep it as it is when it is closed."""
    if getattr(doc, "path", None) or getattr(doc, "body", None) is None:
        return []
    mine = [s for s in every() if s.doc is doc and not s.file]
    return [n for n, a in docs.items() if mine and getattr(a, "kind", "part") == "assembly" and not a.cloud
            and any(c.source is s for c in a._all_components() for s in mine)]


def recovered(doc) -> None:
    """The part `doc` was recovered: an assembly recovered before it that holds the same changes follows it."""
    keys = file_keys(doc) if getattr(doc, "path", None) else set()
    for s in every() if keys else ():
        if s.unsaved and keys & set(s.keys()) and same_part(s.part, doc.to_dict()):
            s.unsaved = False


def edited(doc) -> bool:
    """Whether the open document `doc` has changes that its file does not have, other than the copies of parts that a save
    left as they were for a move that goes on (AssemblyDocument.is_short)."""
    return bool(getattr(doc, "dirty", False)) and not (hasattr(doc, "is_short") and doc.is_short())


def same_part(a: dict, b: dict) -> bool:
    """Whether two stored parts hold the same, by whichever version of the program they were written."""
    def bare(d):
        return {k: v for k, v in d.items() if k not in ("name", "journal")}
    if bare(a) == bare(b):
        return True
    from openswx.core.document import DocumentError, PartDocument
    docs = PartDocument(), PartDocument()
    try:
        for doc, d in zip(docs, (a, b)):
            doc.load_dict(d)
    except (DocumentError, ValueError, KeyError, TypeError):
        return False
    return content_of(docs[0]) == content_of(docs[1])


def moved(old: Path, new: Path) -> None:
    """The file or folder `old` was renamed or moved to `new`: the parts in it keep their files. A part whose own file
    was missing at `new` has one again, and shows it."""
    global _real
    was, now, _real = path_key(old), path_key(new), (0, {})
    for s in every():
        if s.may_be_read() and not s.unsaved and (s.doc is None or s.copy_in_place(s.doc)) and any(k == now or k.startswith(now + "/") for k in s.keys()):
            s.doc = None  # (a tab with an unchanged copy stands for nothing now; a changed one is saved to a new file)
            _reread(s)
            s.missing = False
    links = [path_key(p.parent.resolve() / p.name) for p in (old, new)]
    for s in every():
        k = next((k for k in s.keys() if k == was or k.startswith(was.rstrip("/") + "/")), None)
        if k is not None:
            rest = k[len(was):].strip("/")
            real = s.granted[1] if s.may_be_read() else None
            s.file, s.base = str(new / _cased(s, rest)) if rest else str(new), None
            if real is not None:  # (it is the same file, in its new place)
                s.grant(links[1] + real[len(links[0]):] if (real + "/").startswith(links[0] + "/") else real)
            s._changed()


def _cased(s: Source, rest: str) -> str:
    """The end `rest` of the source's path (from a key, in lower case) as the path itself writes it."""
    n = len(rest.split("/"))
    whole = Path(shares.ordinary(s.file)).parts[-n:]
    return "/".join(whole) if "/".join(whole).lower() == rest else rest


def relink(docs) -> None:
    """Note the tab of the document each part follows (a copy in its place has a tab name of its own), and let the bills of
    materials call a part that has a new name by that."""
    from openswx.core import partnames
    names, asms = _index(docs)[0], {}
    for s in every():
        if s.holder is not None and s.renamed(docs) and (asm := s.holder()) is not None:
            asms[id(asm)] = asm
        d = s.open_in(docs)
        if d is not None and getattr(d, "stands_for", None) is None:
            s.link = names[id(d)]
    for asm in asms.values():
        partnames.settle(asm)


def keep():
    """Every source as it is now; calling what this returns puts them back."""
    was = [(s, dict(s.__dict__)) for s in every()]

    def back() -> None:
        opened = {id(s.doc) for s in every() if s.doc is not None} - {id(fields["doc"]) for _, fields in was}
        for s, fields in was:
            s.__dict__.clear()
            s.__dict__.update(fields)
            if id(s.loaded) in opened:  # (edited since in a tab that is gone: made again from `part`)
                s.loaded = None
    return back


def copied(s: Source) -> Source:
    """A source of its own like `s`."""
    out = copy.copy(s)
    with _MU:
        _ALL.add(out)
    return out
