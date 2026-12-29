"""Kept copies: a cloud part as it was before the server undid some of your changes, saved as a local file.

When changes are rolled back (refused, too old, or given up while read-only) and any of them was made offline
or a while ago, the part as it was before the rollback (the engine's `before`) is written to

    <documents>/Sync copies/<part name> (your edits, <YYYY-MM-DD HH-MM>).oswprt

<documents> is openswx's documents folder: OPENSWX_DOCUMENTS, else `Documents/openswx` in the user's home.
The file is the part as it travels (`PartDocument.to_dict()`), which open_part reads as any .oswprt; it is
written directly, without building the part, so keeping a copy of a large part costs no rebuild.
"""

from __future__ import annotations

import datetime
import json
import os
import re
from pathlib import Path

FOLDER = "Sync copies"
COPY_AFTER_MS = 30_000  # a rolled-back change older than this (or made offline) is worth a copy


def documents_folder() -> Path:
    env = os.environ.get("OPENSWX_DOCUMENTS", "").strip()
    return Path(env) if env else Path.home() / "Documents" / "openswx"


def folder() -> Path:
    return documents_folder() / FOLDER


def worth_keeping(rolled_back: list[dict], now_ms: int) -> bool:
    """Any rolled-back change made offline, or older than COPY_AFTER_MS."""
    return any(r.get("offline") or now_ms - int(r.get("at_ms") or 0) > COPY_AFTER_MS for r in rolled_back)


_DEVICE = re.compile(r"(con|prn|aux|nul|com[0-9¹²³]|lpt[0-9¹²³])", re.IGNORECASE)


def _safe(name: str) -> str:
    """A part name as a file name on every OS (no separators, reserved characters, trailing dots or spaces, and
    never a Windows device name before the first dot)."""
    s = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(name or "Part")).strip().rstrip(".")
    if _DEVICE.fullmatch(s.split(".")[0].rstrip(" ")):  # (Windows keeps these for devices, whatever the extension)
        s = "_" + s
    return s[:120].rstrip(" .") or "Part"


def name_for(part_name: str, when: datetime.datetime) -> str:
    return f"{_safe(part_name)} (your edits, {when:%Y-%m-%d %H-%M}).oswprt"


def keep(before: dict, part_name: str, when: datetime.datetime | None = None) -> Path:
    """Write `before` (a part as it travels) as a kept copy and return its path. Two copies in one minute get
    " 2", " 3"... before the extension."""
    when = when or datetime.datetime.now()
    d = folder()
    d.mkdir(parents=True, exist_ok=True)
    base = name_for(part_name, when)
    path = d / base
    n = 2
    while path.exists():
        path = d / f"{base[:-len('.oswprt')]} {n}.oswprt"
        n += 1
    from openswx.core import inserted
    data = {**inserted.detached(before), "name": path.stem}  # (its own name: opened beside the cloud part, never in its place)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=1)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
    return path


def keep_unsent(st, part_name: str | None = None) -> Path | None:
    """Before a closed cloud part's store (store.DocStore) is removed: if it holds changes never sent, the part
    as the user last had it (the snapshot with the queued changes on top, the engine's `live()`, imported bodies
    put back from the store's blobs) is kept as a copy, as an open part's `_gone` does. Returns the copy, or None
    when nothing waits. Raises when the store cannot be read (StoreCorrupt, an unreadable or newer state) or the
    copy cannot be written: the store must then be left as it is."""
    from openswx_collab_core import Engine

    from openswx.collab import blobs as B
    loaded = st.load()  # (StoreCorrupt raised: the caller keeps the store)
    if loaded is None:
        return None
    eng = Engine.load(*loaded)
    if not eng.has_pending:
        return None
    b = B.Blobs(st.blob_folder)
    try:
        live = b.internalize(eng.live(), strict=False)
    finally:
        b.close()
    meta = st.read_meta() or {}
    return keep(live, part_name or meta.get("name") or "Part")
