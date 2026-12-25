"""Paths and document edits shared by the commands in this package."""
from __future__ import annotations

import os
from pathlib import Path

from openswx.core.document import DocumentError


def openswx_home() -> Path:
    return Path(os.environ.get("OPENSWX_HOME") or Path.home() / ".openswx")


def plain_name(name: str) -> str:
    """`name`, for a file saved under it in a folder of openswx: not a path (DocumentError)."""
    if not name or name in (".", "..") or any(c in name for c in '/\\:'):
        raise DocumentError(f"{name!r} is not a usable name: give one without a folder")
    return name


def _doc_edit(doc, fn):
    doc._checkpoint()
    out = fn(doc)
    doc.revision += 1
    doc.dirty = True
    return out
