"""Recent files (the Home page's list), kept in `<home>/recent.json`.

Newest first, at most `LIMIT` entries. A local file is {path, kind, opened_at}, keyed by its path. A cloud part
is {doc_id, server, name, folder, kind, opened_at}, keyed by its document id: renamed or moved (here or by
someone else) it is the same entry, and `follow` brings its name and folder up to date. Written after a document
is opened or saved; a file that cannot be read or written never stops the open or save that wanted to record it.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import threading
import time
from pathlib import Path

LIMIT = 15
_KINDS = {".oswasm": "assembly", ".sldasm": "assembly", ".oswdrw": "drawing", ".slddrw": "drawing"}
_DOC_ID = re.compile(r"[A-Za-z0-9_-]{1,100}")
_MU = threading.Lock()  # (read, change, write: one at a time)


def path() -> Path:
    return Path(os.environ.get("OPENSWX_HOME") or Path.home() / ".openswx") / "recent.json"


def paths() -> list[str]:
    """The paths of the local files in the list (nothing is looked up on disk)."""
    return [e["path"] for e in _read() if "path" in e]


def _ok(e) -> bool:
    if not isinstance(e, dict) or not isinstance(e.get("opened_at", 0), (int, float)):
        return False
    if "doc_id" in e:
        return isinstance(e["doc_id"], str) and bool(_DOC_ID.fullmatch(e["doc_id"]))
    return isinstance(e.get("path"), str) and bool(e["path"])


def _read() -> list[dict]:
    try:
        d = json.loads(path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(d, list):
        return []
    return [e for e in d if _ok(e)][:LIMIT]


def _write(entries: list[dict]) -> None:
    p = path()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + ".tmp")
        tmp.write_text(json.dumps(entries[:LIMIT], indent=1), encoding="utf-8")
        os.replace(tmp, p)
    except OSError:
        pass


def _key(p: str) -> str:
    return os.path.normcase(os.path.abspath(p))


def _same(e: dict, file_key: str | None, doc_id: str | None) -> bool:
    if doc_id is not None:
        return e.get("doc_id") == doc_id
    return "doc_id" not in e and _key(e["path"]) == file_key


def _on(e: dict, server: str | None) -> bool:
    """Is the cloud entry e on `server` (None: any; an entry that names no server is taken to be on every one)?"""
    if server is None or not isinstance(e.get("server"), str):
        return True
    return e["server"].rstrip("/") == server.rstrip("/")


def _uploaded(p: Path) -> bool:
    """A copy the web UI's upload wrote to a temporary folder: not a file the user can open again."""
    try:
        return p.parent.name.startswith("openswx_") and p.parent.parent.resolve() == Path(tempfile.gettempdir()).resolve()
    except OSError:
        return False


def _text(v, limit: int = 400) -> str | None:
    return v[:limit] if isinstance(v, str) and v else None


def add(path: str | os.PathLike | None = None, doc_id: str | None = None, kind: str | None = None, *,
        name: str | None = None, server: str | None = None, folder: str | None = None) -> None:
    """Put a document at the top of the list (once: an earlier entry for it is removed): a local file by its
    `path`, or a cloud part by its `doc_id` (with its `name`, `server` and `folder`, the place it is shown in).
    kind: "part", "assembly" or "drawing" (a file's comes from its extension when not given)."""
    if (path is None) == (doc_id is None):
        raise ValueError("give a path or a document id")
    if doc_id is not None:
        if not isinstance(doc_id, str) or not _DOC_ID.fullmatch(doc_id):
            raise ValueError(f"not a document id: {doc_id!r}")
        with _MU:
            entries = _read()
            old = next((e for e in entries if e.get("doc_id") == doc_id), {})
            entries = [e for e in entries if not _same(e, None, doc_id)]
            entries.insert(0, {"doc_id": doc_id, "server": _text(server) or old.get("server"),
                               "name": _text(name) or old.get("name") or "Part",
                               "folder": _text(folder) or old.get("folder") or "", "kind": kind or "part",
                               "opened_at": time.time()})
            _write(entries)
        return
    p = Path(path).resolve()
    if _uploaded(p):
        return
    k = _key(str(p))
    with _MU:
        entries = [e for e in _read() if not _same(e, k, None)]
        entries.insert(0, {"path": str(p), "kind": kind or _KINDS.get(p.suffix.lower(), "part"),
                           "opened_at": time.time()})
        _write(entries)


def follow(doc_id: str, *, name: str | None = None, folder: str | None = None, server: str | None = None) -> None:
    """A cloud part was renamed or moved: its entry (if any) shows the new name and folder, where it was.
    server: only the entry of the part on that server (ids are each server's own)."""
    with _MU:
        entries = _read()
        hit = False
        for e in entries:
            if e.get("doc_id") == doc_id and _on(e, server):
                if _text(name) and e.get("name") != _text(name):
                    e["name"], hit = _text(name), True
                if folder is not None and e.get("folder") != (_text(folder) or ""):
                    e["folder"], hit = _text(folder) or "", True
        if hit:
            _write(entries)


def relocate(old: str | os.PathLike, new: str | os.PathLike) -> None:
    """A local file or folder was renamed or moved from `old` to `new`: the entries of the files at or below `old`
    point where they are now, keeping their place in the list (a path then listed twice keeps its newer entry)."""
    old, new = Path(old).resolve(), Path(new).resolve()
    with _MU:
        entries = _read()
        hit = False
        for e in entries:
            if "doc_id" in e:
                continue
            try:
                p = Path(e["path"]).resolve()
            except OSError:
                continue
            if p == old or old in p.parents:
                e["path"], hit = str(new / p.relative_to(old)) if p != old else str(new), True
        if not hit:
            return
        seen, kept = set(), []
        for e in entries:
            k = ("doc", e["doc_id"]) if "doc_id" in e else ("path", _key(e["path"]))
            if k not in seen:
                seen.add(k)
                kept.append(e)
        _write(kept)


def remove(path: str | None = None, doc_id: str | None = None, server: str | None = None) -> list[dict]:
    """Forget a local file (path) or a cloud part (doc_id; with `server`, only the part on that server); returns
    the list left (as `entries` gives it)."""
    with _MU:
        k = _key(path) if path is not None else None
        kept = [e for e in _read() if not ((doc_id is not None and _same(e, None, doc_id) and _on(e, server))
                                           or (k is not None and _same(e, k, None)))]
        _write(kept)
    return entries()


def clear() -> None:
    with _MU:  # (not between another change's read and its write: that would bring the list back)
        try:
            path().unlink(missing_ok=True)
        except OSError:
            pass


def entries() -> list[dict]:
    """The list, newest first. A local file has `path`, `name`, `folder` and whether it still `exists`; a cloud
    part has `doc_id`, `name`, `folder` (where it is in the Cloud root), `server`, `cloud: True`, `path: None`
    and `exists: True` (whether it opens is for the server, or the part kept on this computer, to say)."""
    out = []
    for e in _read():
        if "doc_id" in e:
            out.append({"doc_id": e["doc_id"], "path": None, "name": e.get("name") or "Part",
                        "folder": e.get("folder") or "", "server": e.get("server"), "kind": e.get("kind") or "part",
                        "opened_at": e.get("opened_at", 0), "exists": True, "cloud": True})
            continue
        p = Path(e["path"])
        out.append({"path": e["path"], "name": p.name, "folder": str(p.parent), "kind": e.get("kind") or "part",
                    "opened_at": e.get("opened_at", 0), "exists": p.is_file()})
    return out
