"""New ids for everything openswx creates in a part: `<user id>.<client id>.<counter>` (protocol 2).

The client id is the installation id: one random id per installation and server, the protocol's `client_id`.
Kept in `<home>/collab/` (home: OPENSWX_HOME, else ~/.openswx), beside the sign-in:

    <host>.json                  {"client_id": "..."}: this installation's id for the server
    <host>.lock                  held (an OS file lock) by the process that uses that id
    <host>.<client id>.counter   the counter's high-water mark: no id at or above it has been handed out
    <host>.<client id>.json      a fresh id (below) that is kept, because changes made with it wait to be sent

The counter never goes backwards: a block of 1,000 is reserved by writing its end to the counter file before
any id of the block is used, so a crash skips ids but never repeats one. A kept id whose counter file is
missing or corrupt is given up for a new id rather than counted again from 1.

Two openswx processes on one machine (the desktop app and an MCP process, say): the first holds the lock and
the installation id; the second makes a fresh id of its own for that run (two clients with one id would
replace each other on the server). It keeps it (`keep()`) only if it queues changes under it: until then its
counter lives in memory only, so a run that keeps nothing leaves no file behind.

A home that cannot be written (no folder, no lock file): the `local` installation (ids made with no one signed
in) falls back to a random id held in memory for the run, with a warning. A server's installation still raises:
ids queued for a server must never repeat.

With no one signed in, ids are `local.<id>.<n>`, from the installation of the host `local`.

stdlib only: core (PartDocument, Sketch) calls `source()` for every new id, without the collab extra.
"""

from __future__ import annotations

import json
import logging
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
log = logging.getLogger("openswx.collab")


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
    """Write durably: to a temporary file, flushed to disk, renamed over `p`, and (POSIX) the folder flushed so
    the rename itself survives a power cut. (Windows cannot open a folder to flush it: a `.tmp` left behind
    by a rename that did not happen is read too, see counter_value.)"""
    tmp = p.with_name(p.name + ".tmp")
    with open(tmp, "w", encoding="ascii") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, p)
    if os.name != "nt":
        fd = os.open(p.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


class CounterLost(ValueError):
    """A counter file that cannot be trusted (corrupt content)."""


def counter_value(p: Path) -> int | None:
    """The high-water mark kept in counter file `p`: the larger of `p` and a `p.tmp` left by an interrupted
    write. None when neither exists. CounterLost when `p` holds something else than a positive number; any
    other error reading it (a sharing violation, no permission) is raised as it is."""
    def read(q: Path) -> str | None:
        try:
            return q.read_text(encoding="ascii")
        except FileNotFoundError:
            return None
    main = read(p)
    if main is not None:
        try:
            n = int(main.strip())
        except ValueError:
            n = 0
        if n < 1:
            raise CounterLost(f"{p.name} is not a counter")
    else:
        n = None
    tmp = read(p.with_name(p.name + ".tmp"))
    try:
        t = int(tmp.strip()) if tmp is not None else None
    except ValueError:  # (a write cut short: what it was writing never reached `p`)
        t = None
    vals = [v for v in (n, t) if v is not None and v >= 1]
    return max(vals) if vals else None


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

    def __init__(self, host: str, client_id: str, lock=None, start: int = 1, durable: bool | None = None,
                 ephemeral: bool = False):
        self.host, self.client_id = host, client_id
        self._lock = lock  # (kept open: the OS lets the lock go when this process ends)
        self._mu = threading.Lock()
        self._counter = counter_path(host, client_id)
        self._next = self._limit = start
        # the counter file is written (a block reserved before it is used) only for an id that outlives the run:
        # the installation id, a kept one. A fresh id counts in memory until keep().
        self._durable = (lock is not None) if durable is None else durable
        self.ephemeral = ephemeral  # (a home that cannot be written: never kept)

    def next(self, user_id: str) -> str:
        """A new id, `<user id>.<client id>.<n>`; n is never handed out twice, across runs and crashes."""
        if not isinstance(user_id, str) or not _USER.fullmatch(user_id):
            raise ValueError(f"not a user id: {user_id!r}")
        with self._mu:
            if self._next >= self._limit:
                limit = self._next + BLOCK
                if self._durable:
                    self._counter.parent.mkdir(parents=True, exist_ok=True)
                    _write(self._counter, str(limit))  # (before any id of the block is used)
                self._limit = limit
            n = self._next
            self._next += 1
        return f"{user_id}.{self.client_id}.{n}"

    @property
    def fresh(self) -> bool:
        """A fresh id for this run (another process holds the installation id)."""
        return self._lock is None

    def keep(self) -> None:
        """Keep a fresh id (changes made with it are queued): its counter written (the high-water mark of what
        this run reserved), then `<host>.<client id>.json`."""
        if not self.fresh or self.ephemeral:
            return
        with self._mu:
            if not self._durable:
                self._counter.parent.mkdir(parents=True, exist_ok=True)
                _write(self._counter, str(max(self._limit, self._next)))  # (first: a kept id always has a counter)
                self._durable = True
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
        try:
            base.mkdir(parents=True, exist_ok=True)
            lock = _lock(base / f"{host}.lock")
            if lock is None:
                got = Installation(host, _new_client_id())
            else:
                try:
                    cid, start = _installation_id(host, base / f"{host}.json")
                except BaseException:
                    lock.close()  # (let go: the next try must not find its own lock taken)
                    raise
                got = Installation(host, cid, lock, start)
        except OSError as exc:
            if host != LOCAL:
                raise
            log.warning("cannot write %s (%s): ids made without signing in use a random id for this run", base, exc)
            got = Installation(host, _new_client_id(), ephemeral=True)
        _INSTALLATIONS[(str(base), host)] = got
        return got


def counter_path(host: str, client_id: str) -> Path:
    return folder() / f"{host}.{client_id}.counter"


def _installation_id(host: str, p: Path) -> tuple[str, int]:
    """The id kept in `p` and where its counter stands (called holding the lock). Only a missing file means
    there is none yet: then one is made and kept. An id whose counter is missing or corrupt cannot go on
    (it might repeat an id), so it is replaced by a new one. Content that is not an id is replaced too (a new
    id cannot repeat anything); any other error reading either file is raised, never taken for "new"."""
    try:
        raw = p.read_text(encoding="utf-8")
    except FileNotFoundError:
        raw = None
    if raw is not None:
        try:
            cid = json.loads(raw).get("client_id")
        except (ValueError, AttributeError):
            cid = None
        if isinstance(cid, str) and _CLIENT.fullmatch(cid):
            try:
                n = counter_value(counter_path(host, cid))
            except CounterLost:
                n = None
            if n is not None:
                return cid, n
    cid = _new_client_id()
    _write(counter_path(host, cid), "1")  # (first: a kept id always has a counter, so a missing one is lost)
    _write(p, json.dumps({"client_id": cid}))
    return cid, 1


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


_KEPT: dict[tuple[str, str, str], Installation] = {}  # (folder, host, client id) -> a kept id in use here
_TL = threading.local()  # .mint = (user id, Installation) while ids for one cloud part come from a kept id


def kept(server_host: str, client_id: str) -> Installation:
    """The installation of a client id kept from an earlier run (changes made with it still wait to be sent), to
    go on minting ids from it. CounterLost when its counter is missing or damaged (it could repeat an id)."""
    host = host_of(server_host) if server_host != LOCAL else LOCAL
    if not _CLIENT.fullmatch(client_id or ""):
        raise ValueError(f"not a client id: {client_id!r}")
    with _MU:
        mine = _INSTALLATIONS.get((str(folder()), host))
        if mine is not None and mine.client_id == client_id:
            return mine
        key = (str(folder()), host, client_id)
        got = _KEPT.get(key)
        if got is None:
            n = counter_value(counter_path(host, client_id))
            if n is None:
                raise CounterLost(f"the counter of {client_id} is missing")
            got = _KEPT[key] = Installation(host, client_id, start=n, durable=True)
        return got


class minting:
    """`with ids.minting(user_id, installation):` new ids on this thread come from that installation (a cloud
    part whose queued changes carry a kept client id: its new items must carry that id too)."""

    def __init__(self, user_id: str, inst: Installation):
        self.user_id, self.inst = user_id, inst

    def __enter__(self):
        self._prev = getattr(_TL, "mint", None)
        _TL.mint = (self.user_id, self.inst)
        return self

    def __exit__(self, *exc):
        _TL.mint = self._prev


def new_id() -> str:
    mint = getattr(_TL, "mint", None)
    if mint is not None:
        return mint[1].next(mint[0])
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
        _KEPT.clear()
    _SIGNED_IN.clear()
