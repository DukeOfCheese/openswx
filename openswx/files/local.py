"""The Local provider: a folder on this computer, shown as one root of the file tree.

Keys are paths below the root with "/" separators ("" or None is the root). A key that leaves the root (`..`,
an absolute path, a symlink pointing out) is refused with ValueError. Deleting never removes a file outright:
it goes to the recycle bin / trash (send2trash).
"""

from __future__ import annotations

import os
from pathlib import Path

import send2trash

from openswx.files import Entry, Listing

_ASSEMBLY = {".oswasm", ".sldasm"}
_FILE = {".oswdrw", ".slddrw"}  # drawings open, but are neither parts nor assemblies
_BAD_NAME = '/\\\0:*?"<>|'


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


def _check_name(name: str) -> str:
    name = (name or "").strip()
    if not name or name in (".", "..") or any(c in name for c in _BAD_NAME):
        raise ValueError(f"not a usable name: {name!r}")
    return name


class Local:
    def __init__(self, root_path: Path, root_id: str):
        self.root = Path(root_path)
        self.id = root_id
        self.root.mkdir(parents=True, exist_ok=True)
        self._real = self.root.resolve()

    # --- keys ---
    def _resolve(self, key: str | None) -> Path:
        """The real path of a key, or ValueError when it is not inside the root."""
        k = (key or "").replace("\\", "/")
        if k.startswith("/") or (len(k) > 1 and k[1] == ":") or "\0" in k:
            raise ValueError(f"key outside the root: {key!r}")
        parts = [p for p in k.split("/") if p not in ("", ".")]
        if ".." in parts:
            raise ValueError(f"key outside the root: {key!r}")
        p = self._real.joinpath(*parts).resolve()
        if p != self._real and not p.is_relative_to(self._real):
            raise ValueError(f"key outside the root: {key!r}")
        return p

    def _key(self, real: Path) -> str:
        rel = real.relative_to(self._real).as_posix()
        return "" if rel == "." else rel

    def _entry(self, real: Path, key: str | None = None) -> Entry:
        """The entry of an existing path; `key` when it is reached through a link inside the root."""
        st = real.stat()
        key = self._key(real) if key is None else key
        path = tuple(key.split("/")) if key else ()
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
        return self._entry(real)

    def mkdir(self, parent_key: str | None, name: str) -> Entry:
        parent = self._resolve(parent_key)
        if not parent.is_dir():
            raise NotADirectoryError(parent_key)
        target = _unique(parent, _check_name(name))
        target.mkdir()
        return self._entry(target.resolve())

    def rename(self, key: str, name: str) -> Entry:
        src = self._item(key)
        if name == src.name:
            return self._entry(src)
        target = _unique(src.parent, _check_name(name))
        src.rename(target)
        return self._entry(target.resolve())

    def move(self, key: str, new_parent_key: str | None) -> Entry:
        src = self._item(key)
        dest = self._resolve(new_parent_key)
        if not dest.is_dir():
            raise NotADirectoryError(new_parent_key)
        if dest == src or dest.is_relative_to(src):
            raise ValueError("a folder cannot be moved into itself")
        if dest == src.parent:
            return self._entry(src)
        target = _unique(dest, src.name)
        src.rename(target)
        return self._entry(target.resolve())

    def delete(self, key: str) -> None:
        send2trash.send2trash(str(self._item(key)))

    def _item(self, key: str | None) -> Path:
        real = self._resolve(key)
        if real == self._real:
            raise ValueError("the root itself cannot be changed")
        if not real.exists():
            raise FileNotFoundError(key)
        return real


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
