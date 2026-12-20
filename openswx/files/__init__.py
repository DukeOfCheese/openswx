"""The file tree: one browser over several roots (Local folders, then the Cloud).

A provider lists and changes one root. Everything is addressed by a key: a string the provider understands
(for Local, the path below the root with "/" separators; for Cloud, `org:<id>`, `project:<id>`, `folder:<id>`
or `doc:<id>`; None or "" is the root itself). `Entry` is one row of the browser, the same shape whatever the
provider.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable

KINDS = ("folder", "part", "assembly", "file")
CAN = frozenset({"open", "rename", "move", "delete", "mkdir", "create"})


@dataclass(frozen=True)
class Entry:
    """One row: a folder or a file in a root. `can` says which of CAN the provider allows on it."""

    root: str  # the provider's id
    key: str  # the provider's address of it
    name: str
    kind: str  # "folder", "part", "assembly" or "file"
    path: tuple[str, ...]  # the names from the root down to this entry (its own name last)
    size: int | None
    modified: float | None  # seconds since the epoch
    doc_id: str | None = None  # Cloud: the document's id
    role: str | None = None  # Cloud: the user's role on it
    online: tuple = ()  # Cloud: who has it open
    sync: dict | None = None  # Cloud: sync state
    can: frozenset[str] = field(default_factory=frozenset)
    library: bool = False  # Cloud: a library project, or the "Libraries" place of an organisation


class Listing(list):
    """What `Provider.list` returns: the entries, `unreadable` when the folder could not be read, and (Cloud) the
    `parent` entry listed, whose `sync` says when the listing is the one saved for offline
    ({"offline": True, "saved_at": time}) or that the root needs a sign-in ({"signed_in": False})."""

    unreadable: bool = False
    parent: Entry | None = None


@runtime_checkable
class Provider(Protocol):
    id: str

    def list(self, key: str | None) -> list[Entry]: ...

    def stat(self, key: str | None) -> Entry: ...

    def mkdir(self, parent_key: str | None, name: str) -> Entry: ...

    def rename(self, key: str, name: str) -> Entry: ...

    def move(self, key: str, new_parent_key: str | None) -> Entry: ...

    def delete(self, key: str) -> None: ...


def roots() -> list[Provider]:
    """The roots, in the order the browser shows them: the Local ones (the documents folder, then the
    folders of the `local_roots` setting), then the Cloud root when the collab extra is installed (signed out,
    it is a sign-in prompt: see files/cloud.py)."""
    from openswx.files import local

    out: list[Provider] = list(local.local_roots())
    from openswx.collab import available

    if available():
        from openswx.files import cloud

        out.append(cloud.root())
    return out
