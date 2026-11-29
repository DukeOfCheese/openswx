"""New ids for everything openswx creates in a part: `<user id>.<client id>.<counter>` (protocol 2).

The client id is the installation id: one random id per installation and server, the protocol's `client_id`.
Kept in `<home>/collab/` (home: OPENSWX_HOME, else ~/.openswx), beside the sign-in:

    <host>.json                  {"client_id": "..."}: this installation's id for the server
    <host>.lock                  held (an OS file lock) by the process that uses that id
    <host>.<client id>.counter   the counter's high-water mark: no id at or above it has been handed out
    <host>.<client id>.json      a fresh id (below) that is kept, because changes made with it wait to be sent

The counter never goes backwards: a block of 1,000 is reserved by writing its end to the counter file before
any id of the block is used, so a crash skips ids but never repeats one.

Two openswx processes on one machine (the desktop app and an MCP process, say): the first holds the lock and
the installation id; the second makes a fresh id of its own for that run (two clients with one id would
replace each other on the server). It keeps it (`keep()`) only if it queues changes under it.

With no one signed in, ids are `local.<id>.<n>`, from the installation of the host `local`.

stdlib only: core (PartDocument, Sketch) calls `source()` for every new id, without the collab extra.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import string
import threading
import urllib.parse
from collections.abc import Callable
from pathlib import Path

BLOCK = 1000
LOCAL = "local"
_ALPHABET = string.ascii_letters + string.digits
_USER = re.compile(r"[A-Za-z0-9_-]{1,64}")
_CLIENT = re.compile(r"[A-Za-z0-9_-]{8,64}")


def folder() -> Path:
    return Path(os.environ.get("OPENSWX_HOME") or Path.home() / ".openswx") / "collab"


def host_of(server: str) -> str:
    """The file-name form of a server: `collab.example.com` (with `_8443` for a port) from an address."""
    s = (server or "").strip()
    if "://" in s:
        p = urllib.parse.urlsplit(s)
        s = (p.hostname or "") + (f":{p.port}" if p.port else "")
    s = re.sub(r"[^A-Za-z0-9.-]", "_", s.lower()).strip(".")
    if not s:
        raise ValueError(f"{server!r} is not a server address")
    return s


def _new_client_id() -> str:
    return "".join(secrets.choice(_ALPHABET) for _ in range(16))


def _write(p: Path, text: str) -> None:
    """Write durably: to a temporary file, flushed to disk, then renamed over `p`."""
    tmp = p.with_name(p.name + ".tmp")
    with open(tmp, "w", encoding="ascii") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, p)


def _lock(p: Path):
    """An open file holding an exclusive OS lock on `p`, or None when another process holds it."""
    fh = open(p, "a+b")
    try:
        if os.name == "nt":
            import msvcrt
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return None
    return fh


class Installation:
    """One client id for one server, and its counter."""

    def __init__(self, host: str, client_id: str, lock=None):
        self.host, self.client_id = host, client_id
        self._lock = lock  # (kept open: the OS lets the lock go when this process ends)
        self._mu = threading.Lock()
        self._counter = folder() / f"{host}.{client_id}.counter"
        self._next = self._limit = self._read_counter()

    def _read_counter(self) -> int:
        try:
            n = int(self._counter.read_text(encoding="ascii").strip())
            return n if n >= 1 else 1
        except (OSError, ValueError):
            return 1

    def next(self, user_id: str) -> str:
        """A new id, `<user id>.<client id>.<n>`; n is never handed out twice, across runs and crashes."""
        if not isinstance(user_id, str) or not _USER.fullmatch(user_id):
            raise ValueError(f"not a user id: {user_id!r}")
        with self._mu:
            if self._next >= self._limit:
                limit = max(self._next, self._read_counter()) + BLOCK
                self._counter.parent.mkdir(parents=True, exist_ok=True)
                _write(self._counter, str(limit))  # (before any id of the block is used)
                self._next, self._limit = max(self._next, limit - BLOCK), limit
            n = self._next
            self._next += 1
        return f"{user_id}.{self.client_id}.{n}"

    @property
    def fresh(self) -> bool:
        """A fresh id for this run (another process holds the installation id)."""
        return self._lock is None

    def keep(self) -> None:
        """Keep a fresh id (changes made with it are queued): written to `<host>.<client id>.json`."""
        if self.fresh:
            p = folder() / f"{self.host}.{self.client_id}.json"
            p.parent.mkdir(parents=True, exist_ok=True)
            _write(p, json.dumps({"client_id": self.client_id}))

    def __repr__(self) -> str:
        return f"Installation({self.host!r}, {self.client_id!r}{', fresh' if self.fresh else ''})"


_MU = threading.Lock()
_INSTALLATIONS: dict[tuple[str, str], Installation] = {}  # (folder, host) -> this process's installation


def installation(server_host: str) -> Installation:
    """This process's installation for a server (an address or a host name): the installation id while this
    process holds its lock, else a fresh id for this run."""
    host = host_of(server_host) if server_host != LOCAL else LOCAL
    base = folder()
    with _MU:
        got = _INSTALLATIONS.get((str(base), host))
        if got is not None:
            return got
        base.mkdir(parents=True, exist_ok=True)
        lock = _lock(base / f"{host}.lock")
        if lock is None:
            got = Installation(host, _new_client_id())
        else:
            got = Installation(host, _installation_id(base / f"{host}.json"), lock)
        _INSTALLATIONS[(str(base), host)] = got
        return got


def _installation_id(p: Path) -> str:
    """The id kept in `p`, made and kept there if there is none (called holding the lock)."""
    try:
        cid = json.loads(p.read_text(encoding="utf-8")).get("client_id")
        if isinstance(cid, str) and _CLIENT.fullmatch(cid):
            return cid
    except (OSError, ValueError, AttributeError):
        pass
    cid = _new_client_id()
    _write(p, json.dumps({"client_id": cid}))
    return cid


_SIGNED_IN: list = []  # [(user id, server)] once known; [None] when no one is signed in


def set_user(user_id: str | None, host: str | None) -> None:
    """Who new ids belong to (called on sign-in and sign-out): a user on a server, or no one (`local`)."""
    if user_id is not None and (not isinstance(user_id, str) or not _USER.fullmatch(user_id) or not host):
        raise ValueError(f"not a user id and server: {user_id!r}, {host!r}")
    _SIGNED_IN[:] = [(user_id, host) if user_id is not None else None]


def _signed_in() -> tuple[str, str] | None:
    if not _SIGNED_IN:  # (not told yet: whoever is signed in, as saved)
        from openswx.collab import auth
        u, s = auth.user() or {}, auth.server()
        uid = u.get("id") if isinstance(u, dict) else None
        _SIGNED_IN[:] = [(uid, s) if isinstance(uid, str) and _USER.fullmatch(uid) and s and auth.token() else None]
    return _SIGNED_IN[0]


def new_id() -> str:
    who = _signed_in()
    if who is None:
        return installation(LOCAL).next(LOCAL)
    return installation(who[1]).next(who[0])


def source() -> Callable[[], str]:
    """What PartDocument and Sketch call for a new id: the signed-in user's installation for their server, or
    `local.<installation id>.<n>` when no one is signed in."""
    return new_id


def _forget() -> None:
    """(Tests: as if this process had ended: lets go of every lock and forgets who is signed in.)"""
    with _MU:
        for inst in _INSTALLATIONS.values():
            if inst._lock is not None:
                inst._lock.close()
        _INSTALLATIONS.clear()
    _SIGNED_IN.clear()
