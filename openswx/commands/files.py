"""The file tree as commands, for the page and for MCP agents: roots, listing, new folders, rename, move,
delete and open, over the providers of openswx/files (Local folders, and the Cloud).

Entries come back as plain dicts (`can` a sorted list, `path` a list). A provider may talk to the collaboration
server; the command lock is let go while it does, so another command is never held up by a slow
server (the Cloud provider does it around each request). Opening one runs with the lock.
"""
from __future__ import annotations

import dataclasses
from pathlib import Path

from openswx.core.document import DocumentError
from openswx.session import APP, command

__all__ = ["files_roots", "files_list", "files_mkdir", "files_rename", "files_move", "files_delete", "files_open"]


def _plain(e) -> dict:
    return {k: sorted(v) if isinstance(v, frozenset) else list(v) if isinstance(v, tuple) else v
            for k, v in dataclasses.asdict(e).items()}


def _root(root_id: str):
    from openswx import files
    roots = files.roots()
    for r in roots:
        if r.id == root_id:
            return r
    raise DocumentError(f"no file root {root_id!r}; files_roots lists them: " + ", ".join(r.id for r in roots))


def _target(prov, key) -> Path | None:
    """The file or folder a Local key names, resolved; None for a provider that is not on this disk."""
    from openswx.files.local import Local
    if not isinstance(prov, Local):
        return None
    return prov.root.joinpath(*prov._parts(key)).resolve()


def _open_under(target: Path | None) -> list[tuple]:
    """The open documents whose file (or drawing file) is `target` or inside it: (document, attribute, path)."""
    if target is None:
        return []
    found = []
    for doc in APP.documents.values():
        for attr in ("path", "drawing_path"):
            v = getattr(doc, attr, None)
            if not v:
                continue
            try:
                p = Path(v).resolve()
            except OSError:
                continue
            if p == target or target in p.parents:
                found.append((doc, attr, p))
    return found


def _follow_local(found: list[tuple], old: Path, new: Path) -> None:
    """A file or folder with open documents in it was renamed or moved (command lock held): they keep pointing at
    their file, so the next save writes where the file is now; Recent follows; a tab that carries the file's name
    takes the new one."""
    from openswx.system import recent
    for doc, attr, p in found:
        setattr(doc, attr, str(new / p.relative_to(old)) if p != old else str(new))
        if attr == "path" and p == old and doc.name == old.stem and new.stem != old.stem:
            key = next((k for k, v in APP.documents.items() if v is doc), None)
            name, n = new.stem, 2
            while name in APP.documents and name != key:
                name, n = f"{new.stem} ({n})", n + 1
            if key is not None and name != key:
                items = [(name if k == key else k, v) for k, v in APP.documents.items()]
                APP.documents.clear()
                APP.documents.update(items)  # (in place, in the same order: others hold this dict)
                doc.name = name
                if APP.active == key:
                    APP.active = name
                if isinstance(APP.context, dict) and APP.context.get("part") == key:
                    APP.context["part"] = name
    for e in recent.entries():
        if e.get("path"):
            try:
                p = Path(e["path"]).resolve()
            except OSError:
                continue
            if p == old or old in p.parents:
                recent.remove(path=e["path"])
                recent.add(new / p.relative_to(old) if p != old else new)
    APP.version += 1


def _run(fn, *args):
    """A provider call (the Cloud lets go of the command lock itself while it waits for the server, and takes it
    only to rename an open part); a disk error becomes a readable one."""
    try:
        return fn(*args)
    except PermissionError as exc:
        raise DocumentError(f"not allowed: {exc.filename or exc}") from exc
    except OSError as exc:
        if isinstance(exc, FileNotFoundError):
            raise
        raise DocumentError(f"the file system refused: {exc}") from exc


@command(mutates=False, category="document")
def files_roots() -> dict:
    """The roots of the file tree, in the order the browser shows them: the Local ones (the documents folder,
    then the folders of the local_roots setting), then the Cloud when the collaboration extra is installed. Each
    is an entry {root, key, name, kind, path, can, sync, ...}; its `root` is the id the other files_* commands
    take. Signed out, the Cloud entry has sync.signed_in false (collab_sign_in)."""
    from openswx import files
    return {"roots": [_plain(_run(r.stat, None)) for r in files.roots()]}


@command(mutates=False, category="document")
def files_list(root: str, key: str | None = None) -> dict:
    """List a folder of a root (key: its address, from an entry's `key`; none lists the root itself; the Cloud
    goes organisation, project, folder). Returns {parent, entries, unreadable}: each entry has root, key, name,
    kind (folder, part, assembly, file), path, size, modified, doc_id and role and online and sync (Cloud) and
    `can`, which of open, rename, move, delete, mkdir, create apply to it. Folders come first. The Cloud shows
    the listing saved on this computer when the server cannot be reached (parent.sync.offline)."""
    got = _run(_root(root).list, key)
    return {"parent": _plain(got.parent) if getattr(got, "parent", None) is not None else None,
            "entries": [_plain(e) for e in got], "unreadable": bool(getattr(got, "unreadable", False))}


@command(category="document")
def files_mkdir(root: str, name: str, parent: str | None = None) -> dict:
    """Make a folder called name in a folder of a root (parent: its key; none is the root itself; in the Cloud
    it is a project or a folder). Returns the new entry."""
    return _plain(_run(_root(root).mkdir, parent, name))


@command(category="document")
def files_rename(root: str, key: str, name: str) -> dict:
    """Rename a folder or file. A Cloud part keeps its open tab and Recent entry; a Local file that is open in
    openswx stays open and is saved to its new name. Returns the entry."""
    prov = _root(root)
    old = _target(prov, key)
    found = _open_under(old)
    e = _run(prov.rename, key, name)
    if found:
        _follow_local(found, old, prov.root.joinpath(*e.path).resolve())
    return _plain(e)


@command(category="document")
def files_move(root: str, key: str, to_root: str, to_key: str | None = None) -> dict:
    """Move a folder or file into the folder to_key (none is the root itself) of to_root. Moving between roots
    (Local to Cloud and back) is not available yet; within a root, a Cloud part moves only inside its project.
    A Local file that is open in openswx stays open and is saved to its new place. Returns the entry in its new
    place."""
    if to_root != root:
        raise DocumentError("moving between roots (for example Local to Cloud) is not available yet; "
                            "files_move works inside one root")
    prov = _root(root)
    old = _target(prov, key)
    found = _open_under(old)
    e = _run(prov.move, key, to_key)
    if found:
        _follow_local(found, old, prov.root.joinpath(*e.path).resolve())
    return _plain(e)


@command(category="document")
def files_delete(root: str, key: str) -> dict:
    """Delete a folder or file. Local ones go to the recycle bin (refused while the file, or a file in the folder,
    is open in openswx: close it first); a Cloud one is deleted on the server (a folder with everything in it) and
    cannot be got back from here. Returns {deleted: key}."""
    prov = _root(root)
    found = _open_under(_target(prov, key))
    if found:
        names = sorted({Path(p).name for _, _, p in found})
        raise DocumentError(f"{names[0]} is open in openswx; close it first" if len(names) == 1 else
                            f"{', '.join(names)} are open in openswx; close them first")
    _run(prov.delete, key)
    return {"deleted": key}


@command(category="document")
def files_open(root: str, key: str) -> dict:
    """Open a document of the file tree: a Local file as open_part does, a Cloud part as collab_open does (live
    collaboration). Returns {opened: path or document id, ...} with what that command returns."""
    prov = _root(root)
    e = _run(prov.stat, key)
    if e.kind == "folder":
        raise DocumentError(f"{e.name} is a folder, not a document: files_list shows what is in it")
    if "open" not in e.can:
        raise DocumentError(f"{e.name} cannot be opened")
    if e.doc_id:  # (not collab_open itself: a command inside a command keeps the lock while it waits for the server)
        from openswx.collab.commands_collab import open_cloud_document
        return {"opened": e.doc_id, **open_cloud_document(e.doc_id)}
    from openswx.commands.document import _open
    from openswx.system import recent
    path = prov.root.joinpath(*e.path)
    if not path.exists():
        raise FileNotFoundError(str(path))
    APP.drop_throwaway()
    got = _open(path, True)
    recent.add(path)
    return {"opened": e.key, "path": str(path), **got}
