"""Which network folders a path stored inside a document may lead to.

On Windows, only looking at a path such as `//server/share/part.sldprt` makes the computer connect to that server and
sign in. A path the user typed or picked may do that. A path that merely stands in a file may not, unless the file is
on the same share or (openswx documents) the user has opened, inserted or saved a file on that share here before.
Those shares are kept in `<home>/shares.json`; the files in Recent count too. Mapped drive letters are ordinary paths.
The user can also allow a share when asked (`shareask`): always (`<home>/shares_allowed.json`), or for one document.
"""

from __future__ import annotations

import functools
import hashlib
import json
import os
import re
import threading
from contextlib import contextmanager
from pathlib import Path

LIMIT = 200  # shares remembered
DEVICE = "a device path"  # what share_of says of a network-style path that names no plain host and share
_MU = threading.RLock()
_seen: set[str] = set()  # (also when the list cannot be written)
_now = threading.local()  # .shares: those of the files the command running on this thread was given (see `given`)
# .once: those the user allowed for the document this thread works on (see `allowing`)
_dropped: set[str] = set()  # shares the user took back in this session: no document has them "once" any more


def path() -> Path:
    return Path(os.environ.get("OPENSWX_HOME") or Path.home() / ".openswx") / "shares.json"


def ordinary(stored) -> str:
    r"""A stored path as the ordinary path it is when it is the long form of one on a drive: `\\?\C:\x` is `C:\x`. Any
    other is returned as it came."""
    s = str(stored)
    return s[4:] if re.match(r"\\\\\?\\[A-Za-z]:\\", s) else s


def share_of(p) -> str | None:
    r"""The share a path is on, as `\\host\share` in lower case; DEVICE for `\\?\`, `\\.\`, `\??\` and anything else
    that starts with two slashes; None for an ordinary path (see `ordinary`). Either slash counts, and nothing is
    looked up."""
    s = ordinary(p).replace("/", "\\")
    if s.startswith("\\??\\"):
        return DEVICE
    if not s.startswith("\\\\"):
        return None
    host, _, rest = s[2:].partition("\\")
    host, share = host.rstrip(". "), rest.partition("\\")[0].rstrip(". ")  # (Windows leaves these out: one name)
    if host in ("", "?", "??") or not share:
        return DEVICE
    return f"\\\\{host}\\{share}".lower()


def _plain(p) -> str:
    r"""A path the user gave without the long-path prefix: `\\?\C:\x` is `C:\x`, `\\?\UNC\host\share` is `\\host\share`."""
    s = str(p)
    if s.startswith("\\\\?\\UNC\\"):
        return "\\\\" + s[8:]
    return s[4:] if s.startswith("\\\\?\\") and s[5:6] == ":" else s


_HOST = re.compile(r"[a-z0-9_]([a-z0-9._-]{0,251}[a-z0-9_])?(@ssl)?(@[0-9]{1,5})?")  # (@ssl, @port: a web folder)
_BAD_IN_SHARE = frozenset('<>:"|?*')


def can_ask(share) -> bool:
    """Whether the user can be asked about `share` (as `share_of` gives it): its name says plainly which server it is.
    Any other name (a device path, letters that look like others, signs a server's name does not have) stays refused."""
    if not isinstance(share, str) or not share.startswith("\\\\"):
        return False
    host, _, name = share[2:].partition("\\")
    return bool(_HOST.fullmatch(host)) and 0 < len(name) <= 80 and name.isprintable() and not _BAD_IN_SHARE & set(name)


def shares_of(p) -> set[str]:
    """The share the user's own path `p` is on: as written, and behind a mapped drive letter or a link."""
    s = _plain(p)
    found = {share_of(s)}
    try:
        found.add(share_of(Path(s).resolve()))
    except (OSError, RuntimeError, ValueError):
        pass
    return {x for x in found if x is not None and x != DEVICE}


def _read() -> list[str]:
    try:
        d = json.loads(path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [x for x in d if isinstance(x, str)][-LIMIT:] if isinstance(d, list) else []


def _write(f: Path, value) -> None:
    try:
        f.parent.mkdir(parents=True, exist_ok=True)
        tmp = f.with_name(f.name + ".tmp")
        tmp.write_text(json.dumps(value, indent=1), encoding="utf-8")
        os.replace(tmp, f)
    except OSError:  # (known until openswx closes)
        pass


def remember(p) -> str:
    """The user opened, inserted or saved the file `p`: documents may load parts from its share from now on.
    Returns the path without a long-path prefix, for a document to store. A share that was allowed for one document
    only is not remembered, and nothing an agent does is: the document it works on may use the share, no other."""
    from openswx import session as S
    if S.by_agent():
        doc = S.APP.documents.get(S.APP.active)
        if shares_of(p) and hasattr(doc, "shares_once"):
            doc.shares_once |= shares_of(p)
        return _plain(p)
    new = shares_of(p) - allowed_now()
    if new:
        with _MU:
            _seen.update(new)
            old = _read()
            if not new <= set(old):
                _write(path(), [*old, *sorted(new - set(old))][-LIMIT:])
            _forgotten.difference_update(new)
            lists = _lists()
            if new & set(lists["forgotten"]):
                _write(allowed_path(), {**lists, "forgotten": [x for x in lists["forgotten"] if x not in new]})
    return _plain(p)


# ------------------------------------------------------------------------- what the user allowed when asked

_always: set[str] = set()  # (also when the list cannot be written)
_forgotten: set[str] = set()


def allowed_path() -> Path:
    return path().with_name("shares_allowed.json")


def _lists() -> dict:
    """{"always": the shares every document may use, "forgotten": those that files in Recent do not make known}."""
    try:
        d = json.loads(allowed_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        d = {}
    d = d if isinstance(d, dict) else {}
    return {k: [x for x in d.get(k) or () if isinstance(x, str)][-LIMIT:] if isinstance(d.get(k), list) else []
            for k in ("always", "forgotten")}


def always(share: str) -> bool:
    """Whether every document may use `share` for good, as the user said here or in another openswx."""
    return share in _always or share in _lists()["always"]


def allow_always(share: str) -> None:
    with _MU:
        _always.add(share)
        _dropped.discard(share)
        lists = _lists()
        if share not in lists["always"]:
            _write(allowed_path(), {**lists, "always": [*lists["always"], share][-LIMIT:]})


def answered(share: str) -> None:
    """The user allowed `share` again after taking it back."""
    with _MU:
        _dropped.discard(share)


def allow_now(*names: str) -> None:
    """For the work going on inside `allowing`, and the documents made there."""
    _now.once = allowed_now() | set(names)


def allowed_now() -> frozenset:
    return frozenset(getattr(_now, "once", ()))


@contextmanager
def allowing(names):
    """The shares `names` may be used by this thread meanwhile, besides those that may already."""
    before = allowed_now()
    _now.once = before | (set(names) - _dropped)
    try:
        yield
    finally:
        _now.once = before


def of_document(method):
    """A method of a document (or a component) during which it may use the shares the user allowed for it."""
    @functools.wraps(method)
    def with_its_shares(self, *args, **kwargs):
        with allowing(self.shares_once):
            return method(self, *args, **kwargs)
    return with_its_shares


def listed() -> list[dict]:
    """The shares documents may use without asking: [{"share", "always": allowed for good, "used": the user has opened
    or saved files there}]."""
    from openswx.system import recent
    lists = _lists()
    always = set(lists["always"]) | _always
    used = _seen | set(_read()) | ({share_of(p) for p in recent.paths()} - {None, DEVICE} - set(lists["forgotten"]) - _forgotten)
    return [{"share": x, "always": x in always, "used": x in used} for x in sorted(always | used)]


def forget(names) -> None:
    """The user takes `names` back: documents ask about them again. Files in Recent stay there."""
    names = set(names)
    with _MU:
        _always.difference_update(names)
        _seen.difference_update(names)
        _forgotten.update(names)
        _dropped.update(names)
        old, lists = _read(), _lists()
        _write(path(), [x for x in old if x not in names])
        _write(allowed_path(), {"always": [x for x in lists["always"] if x not in names],
                                "forgotten": [*[x for x in lists["forgotten"] if x not in names], *sorted(names)][-LIMIT:]})


@contextmanager
def given(p):
    """The user names the file `p` in a command: `with given(p) as stored:` around the work. Meanwhile this thread may
    look at its share; once the work went through, the share is remembered. `stored`: the path for a document to keep."""
    before = getattr(_now, "shares", frozenset())
    _now.shares = before | shares_of(p)
    try:
        yield _plain(p)
    finally:
        _now.shares = before
    remember(p)
    note_file(_plain(p))


def _known(share: str) -> bool:
    from openswx.system import recent
    if share in getattr(_now, "shares", ()) or share in _seen or share in _read():
        return True
    return share not in _forgotten and any(share_of(p) == share for p in recent.paths()) and share not in _lists()["forgotten"]


def _own(owner) -> set[str]:
    """The share the document (or folder) `owner` is on. One that is written as on a share is not looked up."""
    own = share_of(_plain(owner))
    return shares_of(owner) if own is None else {own}


def may_look(p, *docs) -> bool:
    """Whether the disk may be asked about `p`, the file of a document or of a part, only to compare it: not when it is on
    a share that neither the user has used nor any of the documents `docs` was allowed."""
    if share_of(p) is None:
        return True
    with allowing({x for d in docs for x in getattr(d, "shares_once", ())}):
        return may_read(p)


def real(p, *docs) -> Path:
    """The path `p` with links followed when it may be looked at (`may_look`), else as it is written."""
    return Path(p).resolve() if may_look(p, *docs) else Path(os.path.abspath(ordinary(p)))


def may_read(stored, owner=None, known: bool = True) -> bool:
    """Whether the path `stored` in a document may be looked at. `owner`: the document (or its folder), whose own share
    is allowed, as is one the user allowed when asked. known=False: only those, not the shares the user has used before."""
    share = share_of(stored)
    if share is None:
        return True
    if share == DEVICE:
        return False
    return (owner is not None and share in _own(owner)) or share in allowed_now() or share in _always \
        or share in _lists()["always"] or (known and _known(share))


def inside(p, folder: Path | None) -> bool:
    """Whether `p` is in `folder` (an agent's workspace, resolved) once links are followed; None: no limit."""
    if folder is None:
        return True
    try:
        return Path(p).resolve().is_relative_to(folder)
    except (OSError, RuntimeError, ValueError):
        return False


def readable(p) -> bool:
    """Whether `p`, which may be looked at, is a file that can be read whole: no device, pipe or folder, and not huge."""
    from openswx.files import transfer
    try:
        return Path(p).is_file() and Path(p).stat().st_size <= transfer.MAX_ASSEMBLY_BYTES
    except (OSError, ValueError):
        return False


OUTSIDE = "it is outside the agent workspace"

_parts: set[str] = set()  # the files that the documents the user opened or put together are made of, links followed


def _file_key(stored) -> str | None:
    """The file a path is, links followed; None for a path that may not be looked at (`may_read`) or is none."""
    if not isinstance(stored, str) or not may_read(stored):
        return None
    try:
        return os.path.normcase(Path(ordinary(stored)).resolve())
    except (OSError, RuntimeError, ValueError):
        return None


def note_file(p) -> None:
    """The user opens the file `p`, puts it in a document or has it read for one: it may be read for that document from
    now on, also when an agent edits it, and so may the files its Insert Part features name. Only for what the user asks
    for by name (opening, recovering, inserting, replacing, refreshing from files), never for a rebuild, an undo or a
    preview, which can be of a document an agent opened. Nothing is noted for an agent kept in a workspace."""
    note_parts(None, p)


def note_parts(content, *files) -> None:
    """`note_file` for the files that Insert Part features name in `content`, the dictionary of a part or an assembly."""
    from openswx.session import agent_workspace, workspace
    if workspace() is None or agent_workspace() is not None:  # (no workspace: nothing is kept from an agent)
        return
    todo, seen = [content], set()

    def note(stored) -> None:
        key = _file_key(stored)
        if key is None or key in seen:
            return
        seen.add(key)
        _parts.add(key)
        if key.lower().endswith((".oswprt", ".oswasm")) and readable(key):
            try:
                todo.append(json.loads(Path(key).read_text(encoding="utf-8")))
            except (OSError, ValueError, RecursionError):  # (missing or damaged: said when it is built)
                pass
    for p in files:
        note(str(p))
    while todo:
        d = todo.pop()
        if not isinstance(d, dict):
            continue
        for f in d.get("features") if isinstance(d.get("features"), list) else ():
            if isinstance(f, dict) and f.get("type") == "insert_part" and isinstance(f.get("params"), dict) \
                    and "stored_shape" not in f:  # (core/inserted.py: its file is not read)
                note(f["params"].get("path"))
        todo += [c.get("part") for c in (d.get("components") if isinstance(d.get("components"), list) else ()) if isinstance(c, dict)]


_INSERTED = 2000  # files of inserted parts remembered
_inserted: set[str] = set()  # (also when the list cannot be written)


def of_file(path) -> str:
    """The part (or library feature) in the file `path`, for `inserted_key`."""
    return f"file:{_file_key(str(path)) or os.path.normcase(os.path.abspath(ordinary(str(path))))}"


def of_cloud(document_id: str) -> str:
    """The cloud part `document_id`, for `inserted_key`."""
    return f"cloud:{document_id}"


def whose(doc) -> tuple[str, ...]:
    """What the open part `doc` is, for `inserted_key`: the cloud part, the file it is saved in, and this open document
    itself (which is not kept on disk). For a copy that `_stands_in` for another document, that one."""
    from openswx.session import open_id
    doc = doc.__dict__.get("_stands_in", doc)
    c, file = getattr(doc, "_collab", None), getattr(doc, "path", None)
    return (*([of_cloud(c.doc_id)] if c is not None and not getattr(c, "closed", True) else []),
            *([of_file(file)] if file else []), f"open:{open_id(doc)}")


def _part_mark(part: str) -> str:
    return ("~" if part.startswith("open:") else "") + hashlib.sha256(part.encode("utf-8", "surrogatepass")).hexdigest()[:32]


def inserted_key(part: str, feature, stored) -> str:
    """The file `stored` in the inserted part with the id `feature` of `part` (one of `whose`), as it is remembered."""
    return f"{_part_mark(part)}:{hashlib.sha256(json.dumps([feature, stored]).encode('utf-8', 'surrogatepass')).hexdigest()}"


_inserted_read: tuple[tuple | None, list[str]] = (None, [])  # (which version of the file, what it holds)


def _inserted_list() -> list[str]:
    """What the file holds, read again when it is another one (openswx replaces it whole). Not to be changed."""
    global _inserted_read
    file = path().with_name("inserted_files.json")
    try:
        st = file.stat()
        now = (str(file), st.st_ino, st.st_mtime_ns, st.st_size)
        if _inserted_read[0] != now:
            d = json.loads(file.read_text(encoding="utf-8"))
            _inserted_read = (now, [x for x in d if isinstance(x, str)][-_INSERTED:] if isinstance(d, list) else [])
    except (OSError, ValueError):
        return []
    return _inserted_read[1]


def remembered() -> frozenset[str]:
    """All the keys (`inserted_key`, `component_key`) that are remembered, to look for many of them."""
    with _MU:
        return frozenset((*_inserted, *_inserted_list()))


def keep_inserted(keys) -> None:
    """Remember that the user gave these files, for the inserted parts in their keys (`inserted_key`)."""
    with _MU:
        new = [k for k in dict.fromkeys(keys) if k not in _inserted]
        _inserted.update(new)
        new = [k for k in new if not k.startswith("~")]
        if new:
            old = [k for k in _inserted_list() if k not in new]
            _write(path().with_name("inserted_files.json"), [*old, *new][-_INSERTED:])


def note_inserted(parts, feature: str, stored: str) -> None:
    """The user gave the file `stored` for the inserted part `feature` (its id) of the part that `parts` (`whose`) says:
    it may be read for that one, and its shape stored, without asking, as long as the path stays the same. Kept as
    hashes. Nothing is noted for an agent."""
    from openswx.session import by_agent
    if not by_agent():
        keep_inserted([inserted_key(p, feature, stored) for p in parts])


def gave_inserted(parts, feature, stored) -> bool:
    """Whether the user gave the file `stored` for that inserted part on this computer (`note_inserted`)."""
    return gave({inserted_key(p, feature, stored) for p in parts})


def gave(keys) -> bool:
    """Whether one of `keys` (`inserted_key`, `component_key`) is remembered."""
    keys = set(keys)
    return not _inserted.isdisjoint(keys) or not keys.isdisjoint(_inserted_list())


def component_key(assembly: str, inside: tuple[str, ...], file) -> str:
    """The component file `file` (links followed, where that is allowed) of `assembly` (one of `whose`), as it is remembered.
    inside: the subassemblies that lead to it, where the assembly keeps them as copies."""
    return inserted_key(assembly, ["component", *inside], os.path.normcase(os.path.abspath(ordinary(str(file)))))


def note_component(assembly, file) -> None:
    """The user put the part or subassembly in `file` into the assembly that `assembly` (`whose`) says: like `note_inserted`."""
    from openswx.session import by_agent
    if not by_agent():
        keep_inserted([component_key(a, (), file) for a in assembly])


def same_inserted(was, *now: str) -> None:
    """The part that `was` (`whose`) says is also `now`, after it was saved, renamed or put in the Cloud: the files the
    user gave for it stay the user's."""
    marks = {_part_mark(p) for p in was}
    with _MU:
        gave = [k.split(":", 1)[1] for k in dict.fromkeys([*_inserted_list(), *sorted(_inserted)]) if k.split(":", 1)[0] in marks]
        keep_inserted([f"{_part_mark(p)}:{k}" for p in now for k in gave])


def forget_inserted(parts) -> None:
    """`parts` (`of_file`) are gone from where they were: what the user gave for them does not count for what comes there."""
    marks = {_part_mark(p) for p in parts}
    _forget(lambda key: key.split(":", 1)[0] in marks)


def _forget(of_them) -> None:
    with _MU:
        _inserted.difference_update([k for k in _inserted if of_them(k)])
        kept = _inserted_list()
        if any(map(of_them, kept)):
            _write(path().with_name("inserted_files.json"), [k for k in kept if not of_them(k)])


def saved_inserted(was, file) -> None:
    """The part that `was` (`whose`) says was written to `file`: `same_inserted`, and no longer the part that was there."""
    now = of_file(file)
    with _MU:
        if now not in was:
            forget_inserted([now])
        same_inserted(was, now)


def _files_in(item) -> list[Path]:
    """The parts, assemblies and library features in the file or folder `item`. What a link leads to (a junction of Windows is
    one, too) is not in it: the file is where it was."""
    item = Path(item)
    if not _inserted and not _inserted_list():
        return []
    if item.is_symlink() or item.is_junction():
        return []
    if not item.is_dir():
        return [item]
    found = []
    for at, folders, names in os.walk(item):
        folders[:] = [n for n in folders if not os.path.isjunction(os.path.join(at, n))]  # (os.walk goes into those)
        found += [Path(at, n) for n in names if n.lower().endswith((".oswprt", ".oswasm", ".oswlib"))]
    return [f for f in found if not f.is_symlink()]


def _end(file: Path) -> str:
    """The end of the keys (`component_key`) of all the assemblies that the user put `file` into."""
    return component_key("", (), file).split(":", 1)[1]


def parts_at(item) -> list[tuple[str, str]]:
    """The parts and assemblies in the file or folder `item`, for `forget_deleted`: each as `of_file` and by `_end`."""
    item = Path(item)
    at = item.parent.resolve() / item.name
    return [(of_file(f), _end(at / f.relative_to(item))) for f in _files_in(item)]


def forget_deleted(gone) -> None:
    """The files `gone` (`parts_at`) were deleted: neither what the user gave for them, nor that they put them into an
    assembly, counts for what comes there."""
    marks, ends = {_part_mark(p) for p, _ in gone}, {e for _, e in gone}
    if gone:
        _forget(lambda key: key.partition(":")[0] in marks or key.partition(":")[2] in ends)


def moved_inserted(old, new) -> None:
    """The file or folder `old` is now at `new` (openswx moved it): what the user gave goes with the parts and assemblies in it."""
    moved = [(of_file(Path(old, f.relative_to(new))), f) for f in _files_in(new)]
    for was, f in moved:
        saved_inserted([was], f)
    forget_inserted({was for was, _ in moved} - {of_file(f) for _, f in moved})
    _moved_components(Path(old), Path(new), [f for _, f in moved])


def _moved_components(old: Path, new: Path, files: list[Path]) -> None:
    """`files` were in or at `old` and are now in or at `new`: an assembly that the user put one of them into has it still, and
    not the file that was there before. (Those in the stored copy of a subassembly are asked about again.)"""
    was, now = old.parent.resolve() / old.name, new.parent.resolve() / new.name
    ends = {_end(was / f.relative_to(new)): _end(now / f.relative_to(new)) for f in files}
    ends = {a: b for a, b in ends.items() if a != b}
    with _MU:
        had = [k for k in dict.fromkeys([*_inserted_list(), *sorted(_inserted)]) if k.partition(":")[2] in ends]
        if ends:
            there = {*ends, *ends.values()}
            _forget(lambda key: key.partition(":")[2] in there)
        if had:
            keep_inserted([f"{mark}:{ends[e]}" for mark, e in (k.split(":", 1) for k in had)])


def may_insert(stored) -> bool:
    """Whether a document may read the part file `stored`: always for the user; for an agent with a workspace a file in
    it, or one of the user's (`note_file`)."""
    from openswx.session import agent_workspace
    if not isinstance(stored, str) or not may_read(stored):
        return False
    folder = agent_workspace()
    return folder is None or inside(ordinary(stored), folder) or _file_key(stored) in _parts


def why_not(stored, known: bool = True) -> str:
    """Why `may_read` refused `stored`, for the message: to the user about what they did and can do, to an agent about
    the user."""
    from openswx.session import agent_workspace, by_agent
    from openswx.system import shareask
    share = share_of(stored)
    if share == DEVICE:
        return "it is stored as a device path, which openswx does not follow"
    if agent_workspace() is not None:
        return (f"it is on the network share {share}, outside the agent workspace: allowing the share would not let an "
                f"agent read it")
    if not can_ask(share):
        return f"it is on a network share whose name openswx does not trust ({share!r}): open the file from there yourself"
    if not by_agent():
        did = "you left out" if shareask.left_out(share) else "you have not allowed for this document"
        return (f"it is on the network share {share}, which {did}. To load it, close this document, open it again and "
                f"choose Load once or Always allow")
    return (f"it is on the network share {share}, which has not been allowed for it: the user can allow it when they open "
            f"the file in openswx")
