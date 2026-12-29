"""Inserted files on a drive or a network share that answers slowly.

A local part follows the files of its inserted parts, so every edit asks for the date of each (`advanced.still_holds`).
Where that takes long the page tells the user, who chooses for each drive: go on, or look at the files there only on
Rebuild (until then the version read last counts, for whichever open part that was). Before the user chooses, every file is
asked for. The choice is for as long as openswx runs, and it is about what is built already: a file that has to be read is
always asked for, and so is every file on Rebuild, on open, on Update from File, when a file is given, and on the way into
the Cloud (`every_file`).
"""

from __future__ import annotations

import re
import threading
from contextlib import contextmanager
from time import monotonic

from openswx.system import shares

LIMIT = 1.0  # seconds that the files on one drive may take together, in one edit, before the user hears about it
MAX_DRIVES = 50  # asked about while openswx runs
ANSWERS = ("always", "rebuild")

_MU = threading.RLock()
_drives: dict[str, dict] = {}  # drive -> {"drive", "seconds", "check": None until answered, else one of ANSWERS}
_now = threading.local()  # .every: this thread looks at every file
REVISION = [0]  # goes up whenever `listed` changes


def drive_of(path: str) -> str:
    """The drive or share the file `path` is on, as it is shown; elsewhere the folder a drive is mounted in, or near it.
    Only the text is looked at."""
    share = shares.share_of(path)
    if share is not None:
        return share
    text = shares.ordinary(path).replace("\\", "/")
    if re.match(r"[A-Za-z]:", text):
        return text[:2].upper()
    return "/" + "/".join(text.strip("/").split("/")[:-1][:2])


@contextmanager
def every_file():
    """Every file is looked at meanwhile, whatever the user chose for its drive."""
    before = getattr(_now, "every", False)
    _now.every = True
    try:
        yield
    finally:
        _now.every = before


def looks(path: str) -> bool:
    """Whether an edit looks at the inserted file `path` again."""
    if not _drives or getattr(_now, "every", False):
        return True
    return _drives.get(drive_of(path), {}).get("check") != "rebuild"


class Watch:
    """How long the drives take to answer in one rebuild."""

    def __init__(self):
        self.took: dict[str, float] = {}

    def ask(self, look, path: str):
        """`look(path)`, timed."""
        start = monotonic()
        try:
            return look(path)
        finally:
            drive = drive_of(path)
            self.took[drive] = self.took.get(drive, 0.0) + monotonic() - start

    def done(self) -> None:
        """The edit is over: the user hears of a drive that took long, once."""
        if getattr(_now, "every", False):
            return
        with _MU:
            for drive, took in self.took.items():
                if took > LIMIT and drive not in _drives and len(_drives) < MAX_DRIVES:
                    _drives[drive] = {"drive": drive, "seconds": round(took, 1), "check": None}
                    REVISION[0] += 1


def listed() -> list[dict]:
    """The drives that were slow: [{drive, seconds, check}]."""
    with _MU:
        return [dict(d) for d in _drives.values()]


def answer(drive: str, check: str) -> None:
    """The user's choice for a drive of `listed`, "always" or "rebuild". ValueError when it is not one."""
    with _MU:
        if check not in ANSWERS:
            raise ValueError('check is "always" or "rebuild"')
        if drive not in _drives:
            raise ValueError("openswx has not found this drive to be slow")
        _drives[drive]["check"] = check
        REVISION[0] += 1


def reset() -> None:
    """As when openswx starts."""
    with _MU:
        _drives.clear()
        REVISION[0] += 1
