"""The Local provider: a folder on this computer, shown as one root of the file tree.

Keys are paths below the root with "/" separators ("" or None is the root). A key that leaves the root (`..`,
an absolute path, a symlink pointing out) is refused with ValueError. Deleting never removes a file outright:
it goes to the recycle bin / trash (send2trash), through `trash()`, the one way openswx trashes a file.

A link inside the root that points out of it is not listed, and nothing can be read or listed through it (stat
and list refuse it); the link itself can still be renamed, moved or deleted, as a link, never followed, so it
can be tidied away. A link whose target is gone is not listed either; an answer about one (after a rename, say)
calls it a file that cannot be opened.

New names must work on every system, since folders are shared between people: the characters Windows refuses,
its reserved names (CON, NUL, COM1...), a name ending in "." and a name starting with "." (which the browser
hides) are refused everywhere.
"""

from __future__ import annotations

import errno
import os
import re
import shutil
import sys
from pathlib import Path

import send2trash

from openswx.files import Entry, Listing
from openswx.system import shares

_ASSEMBLY = {".oswasm", ".sldasm"}
_FILE = {".oswdrw", ".slddrw"}  # drawings open, but are neither parts nor assemblies
_BAD_NAME = '/\\\0:*?"<>|' + "".join(map(chr, range(1, 32)))
_RESERVED = re.compile(r"(con|prn|aux|nul|com[0-9¹²³]|lpt[0-9¹²³])", re.IGNORECASE)


def importable() -> set[str]:
    """Every extension open_part accepts (the formats registry is the one list, plugins' formats included)."""
    from openswx.exchange import formats

    return {e.lower() for e in formats.extensions(open=True)}


def _kind(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in _ASSEMBLY:
        return "assembly"
    return "file" if ext in _FILE else "part"


def _unique(parent: Path, name: str) -> Path:
    """parent/name, or parent/"name (2).ext", "name (3).ext"... when that is taken."""
    if not os.path.lexists(parent / name):
        return parent / name
    stem, ext = os.path.splitext(name)
    n = 2
    while os.path.lexists(parent / f"{stem} ({n}){ext}"):
        n += 1
    return parent / f"{stem} ({n}){ext}"


def _rename_new(src: Path, target: Path) -> None:
    """Rename src to target, never over an item already there (FileExistsError then). Windows' rename never
    replaces. On POSIX, where rename does, a file is hard-linked to its new name (which fails when the name is
    taken) and then unlinked from the old one; a folder or a link (or a file on a disk without hard links) is
    renamed after one more look, so an item made at target between that look and the rename can still be
    replaced (rename replaces a file there, or an empty folder for a folder)."""
    if sys.platform != "win32" and not src.is_symlink() and src.is_file():
        try:
            os.link(src, target)
        except FileExistsError:
            raise
        except OSError:
            pass  # (no hard links on this disk: FAT, some network shares)
        else:
            try:
                os.unlink(src)
            except OSError:
                os.unlink(target)
                raise
            return
    if sys.platform != "win32" and os.path.lexists(target):
        raise FileExistsError(errno.EEXIST, "already exists", str(target))
    os.rename(src, target)


def _place(src: Path, parent: Path, name: str) -> Path:
    """Move src to parent/name, or to "name (2).ext"... when that is taken (also when it is taken meanwhile)."""
    for _ in range(100):
        target = _unique(parent, name)
        try:
            _rename_new(src, target)
            return target
        except FileExistsError:
            continue
    raise FileExistsError(errno.EEXIST, "no free name", str(parent / name))


# TESTS ONLY: a folder that trash() moves items into instead of the system trash. A test that runs openswx as a
# separate process (the UI tests) cannot replace send2trash there; with this set, nothing reaches the test
# machine's real recycle bin. Not a user setting, and not documented for users.
TEST_TRASH_ENV = "OPENSWX_TEST_TRASH"


def trash(path) -> None:
    """Send a file or folder to the system's recycle bin / Trash (never deleted outright). Tests only: with
    OPENSWX_TEST_TRASH set to a folder, it is moved into that folder instead (a name taken there gets " (2)"). What the user
    gave for the parts in it (shares.note_inserted), and that they put them into an assembly (note_component), is forgotten."""
    gone = shares.parts_at(path)
    _to_trash(path)
    shares.forget_deleted(gone)


def _to_trash(path) -> None:
    folder = os.environ.get(TEST_TRASH_ENV, "").strip()
    if folder:
        if not os.path.lexists(path):
            raise FileNotFoundError(str(path))
        dest = Path(folder)
        dest.mkdir(parents=True, exist_ok=True)
        shutil.move(str(path), str(_unique(dest, Path(path).name)))
        return
    send2trash.send2trash(str(path))


def _is_same(wanted: Path, src: Path) -> bool:
    """Whether `wanted` is `src` itself spelt in another case (a rename that only changes the case of a name, on
    a case-insensitive disk). Not when the folder holds an entry of that exact name: on a case-sensitive disk
    "foo" beside "Foo" is another entry, even when it is a hard link to the same file."""
    try:
        return (wanted.parent == src.parent and wanted.name.lower() == src.name.lower()
                and os.path.samefile(wanted, src) and wanted.name not in os.listdir(src.parent))
    except OSError:
        return False


def _check_name(name: str) -> str:
    """A new name, without the spaces around it; ValueError when it would not work on every system or would be
    hidden (see the module's docstring)."""
    name = (name or "").strip()
    if not name or any(c in name for c in _BAD_NAME):
        raise ValueError(f"not a usable name: {name!r} (none of / \\ : * ? \" < > | or control characters)")
    if name.startswith("."):
        raise ValueError(f"not a usable name: {name!r} (a name starting with \".\" is hidden)")
    if name.endswith("."):
        raise ValueError(f"not a usable name: {name!r} (a name ending in \".\" does not work on Windows)")
    if _RESERVED.fullmatch(name.split(".")[0].rstrip(" ")):
        raise ValueError(f"not a usable name: {name!r} (Windows keeps that name for a device)")
    return name


class Local:
    def __init__(self, root_path: Path, root_id: str):
        self.root = Path(root_path)
        self.id = root_id
        self.root.mkdir(parents=True, exist_ok=True)
        self._real = self.root.resolve()

    # --- keys ---
    def _parts(self, key: str | None) -> list[str]:
        """The names of a key, or ValueError when it cannot stay inside the root."""
        k = (key or "").replace("\\", "/")
        if k.startswith("/") or "\0" in k or (sys.platform == "win32" and ":" in k):  # (Windows: a drive or a stream)
            raise ValueError(f"key outside the root: {key!r}")
        parts = [p for p in k.split("/") if p not in ("", ".")]
        if ".." in parts:
            raise ValueError(f"key outside the root: {key!r}")
        return parts

    def _inside(self, p: Path, key) -> None:
        if p != self._real and not p.is_relative_to(self._real):
            raise ValueError(f"key outside the root: {key!r}")

    def _resolve(self, key: str | None) -> Path:
        """The real path of a key (links followed), or ValueError when it is not inside the root."""
        p = self._real.joinpath(*self._parts(key)).resolve()
        self._inside(p, key)
        return p

    def _locate(self, key: str | None) -> Path:
        """The path of a key with its last name NOT followed (a link stays a link): only the folder holding it
        is resolved, and that must be inside the root."""
        parts = self._parts(key)
        if not parts:
            return self._real
        parent = self._real.joinpath(*parts[:-1]).resolve()
        self._inside(parent, key)
        return parent / parts[-1]

    @staticmethod
    def _join(name: str, parts: list[str]) -> str:
        return "/".join([*parts, name])

    def _entry(self, real: Path, key: str) -> Entry:
        """The entry of an existing path, keyed by the (unresolved) key the caller used."""
        path = tuple(key.split("/")) if key else ()
        try:
            st = real.stat()
            astray = real.is_symlink() and not real.resolve().is_relative_to(self._real)
        except OSError:
            astray = True
        if astray:  # a link whose target is gone, or out of the root: the link itself, which does not open
            st = real.lstat()
            return Entry(self.id, key, path[-1], "file", path, None, st.st_mtime,
                         can=frozenset({"rename", "move", "delete"}))
        if real.is_dir():
            can = {"open", "mkdir", "create"} | ({"rename", "move", "delete"} if key else set())
            return Entry(self.id, key, path[-1] if path else self.root.name, "folder", path, None, st.st_mtime,
                         can=frozenset(can))
        return Entry(self.id, key, path[-1], _kind(real), path, st.st_size, st.st_mtime,
                     can=frozenset({"open", "rename", "move", "delete"}))

    # --- the provider ---
    def list(self, key: str | None) -> list[Entry]:
        folder = self._resolve(key)
        out = Listing()
        try:
            children = list(os.scandir(folder))
        except OSError:
            out.unreadable = True
            return out
        prefix = "/".join(q for q in (key or "").replace(chr(92), "/").split("/") if q not in ("", "."))
        ok = importable()
        folders: list[Entry] = []
        files: list[Entry] = []
        for c in children:
            if c.name.startswith("."):
                continue
            try:
                real = Path(c.path).resolve()
                if not real.is_relative_to(self._real):  # a link pointing out of the root is not shown
                    continue
                child_key = f"{prefix}/{c.name}" if prefix else c.name
                if c.is_dir():
                    folders.append(self._entry(real, child_key))
                elif c.is_file() and Path(c.name).suffix.lower() in ok:
                    files.append(self._entry(real, child_key))
            except OSError:
                continue
        folders.sort(key=lambda e: e.name.lower())
        files.sort(key=lambda e: e.name.lower())
        out.extend(folders + files)
        return out

    def stat(self, key: str | None) -> Entry:
        real = self._resolve(key)
        if not real.exists():
            raise FileNotFoundError(key)
        return self._entry(real, "/".join(self._parts(key)))

    def mkdir(self, parent_key: str | None, name: str) -> Entry:
        parts = self._parts(parent_key)
        parent = self._resolve(parent_key)
        if not parent.is_dir():
            raise NotADirectoryError(parent_key)
        name = _check_name(name)
        for _ in range(100):
            target = _unique(parent, name)
            try:
                target.mkdir()
                break
            except FileExistsError:  # (made meanwhile: the next free name)
                continue
        else:
            raise FileExistsError(errno.EEXIST, "no free name", str(parent / name))
        return self._entry(target, self._join(target.name, parts))

    def rename(self, key: str, name: str) -> Entry:
        src = self._item(key)
        parts = self._parts(key)[:-1]
        if name == src.name:  # (nothing changes: never refused, even for a name the rules would not give now)
            return self._entry(src, self._join(src.name, parts))
        name = _check_name(name)
        wanted = src.parent / name
        if name != src.name:
            if _is_same(wanted, src):
                src.rename(wanted)  # (only the case changes: the same file)
            else:
                wanted = _place(src, src.parent, name)
        return self._entry(wanted, self._join(wanted.name, parts))

    def move(self, key: str, new_parent_key: str | None) -> Entry:
        src = self._item(key)
        dest = self._resolve(new_parent_key)
        if not dest.is_dir():
            raise NotADirectoryError(new_parent_key)
        if not src.is_symlink() and (dest == src or dest.is_relative_to(src)):
            raise ValueError("a folder cannot be moved into itself")
        dparts = self._parts(new_parent_key)
        if dest == src.parent:
            return self._entry(src, self._join(src.name, dparts))
        target = _place(src, dest, src.name)
        return self._entry(target, self._join(target.name, dparts))

    def delete(self, key: str) -> None:
        trash(self._item(key))

    def _item(self, key: str | None) -> Path:
        """An existing item that can be changed: its path with the last name unresolved."""
        p = self._locate(key)
        if p == self._real:
            raise ValueError("the root itself cannot be changed")
        if not os.path.lexists(p):
            raise FileNotFoundError(key)
        return p


def local_roots() -> list[Local]:
    """The documents folder (created when missing), then the folders of the `local_roots` setting that exist."""
    from openswx.collab.copies import documents_folder
    from openswx.system import settings

    out = [Local(documents_folder(), "local")]
    seen = {out[0].root.resolve()}
    for i, raw in enumerate(settings.get("local_roots")):
        p = Path(raw).expanduser()
        if not p.is_dir() or p.resolve() in seen:
            continue
        seen.add(p.resolve())
        out.append(Local(p, f"local:{i + 1}"))
    return out
