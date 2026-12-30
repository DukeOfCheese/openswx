"""Autosave of local parts (Preferences: "Save local parts automatically", off by default).

When on, a local part that has a file is written to it about `DEBOUNCE` seconds after the last command that changed
it, and when it is closed or openswx exits. It is a second route to the same file Save writes, never a new one:

- The write runs in a thread of its own, after the command returned (never inside a command, never on its path).
- It takes the command lock only to check the document and serialise it (so it never sees a preview's throw-away
  clone, which lives in APP.documents only while a preview holds the lock, nor a command in flight: a part is
  written only while no command is running, and a due write waits for the next quiet moment); the file is written
  after the lock is released.
- The file is written to a temp file and replaced (with 2a's Windows retry): a failure leaves the old file whole.
  The replace happens under the lock after checking the part is still open at that path and the file still exists:
  autosave never creates a file (one the user trashed or moved stays gone). Another program that deletes the file
  in the instant between that check and the replace gets it back: no portable replace can refuse a missing target.
  A temp file left behind by a process that was killed mid-write is removed by the next write of that file, once
  it is an hour old.
- `dirty` is cleared only when the part is still exactly what was written: an edit the file does not hold keeps
  the part unsaved (and has scheduled a write of its own).
- A write that fails is logged and leaves the part marked unsaved (its tab shows it, and closing it asks), so the
  user still sees that the file does not have the changes.
- Every part a command left with unsaved changes is scheduled, not only the active one (a command may change one
  part and end with another active).
- A part outside the agent workspace that an agent changed is not written until the user saves it (`hold_changed`).
- A view-only part (a newer format, a read-only file), a cloud part (its server keeps it), an assembly (saving one
  writes its component files too: Save, as before) and a part with no file yet are never written.
Crash recovery (recovery.py) is unchanged and keeps running either way.
"""

from __future__ import annotations

import atexit
import glob
import json
import logging
import os
import re
import threading
import time
from pathlib import Path

DEBOUNCE = 2.0  # seconds of quiet after the last command before the file is written (tests shorten it)
STALE_TEMP = 3600.0  # seconds after which a temp file of ours beside a part is an orphan (its writer was killed)
TRIES = 3  # times a part is staged when its file keeps changing meanwhile; the last time it is written regardless
EXIT_WAIT = 5.0  # seconds flush_all waits for the command lock in all, however many parts there are

_LOG = logging.getLogger("openswx")
_cv = threading.Condition()
_pending: dict[int, list] = {}  # id(doc) -> [doc, due time, times its file was found changed]
_state = {"thread": None, "busy": 0, "exit": False, "stop": False, "cancelling": 0}


def enabled() -> bool:
    from openswx.system import settings
    return bool(settings.get("autosave_local"))


def eligible(doc) -> bool:
    """Whether `doc` is a local part this module may write (the switch is not looked at here)."""
    from openswx import session
    if doc is None or getattr(doc, "kind", "part") != "part" or not getattr(doc, "path", None):
        return False
    if not getattr(doc, "dirty", False) or waits_for_save(doc):
        return False
    c = getattr(doc, "_collab", None)
    if c is not None and getattr(c, "closed", True) is False:
        return False  # (a cloud part: every change already goes to the server)
    return session.view_only(doc) is None


def waits_for_save(doc) -> bool:
    """Whether the unsaved changes of `doc` are only written when the user saves it (see `hold_changed`)."""
    return bool(getattr(doc, "dirty", False) and getattr(doc, "changed_by_agent", False))


def held(doc) -> bool:
    """Whether autosave would write `doc`, but for that."""
    return waits_for_save(doc) and enabled()


def _look(doc, whole: bool) -> tuple:
    """What tells whether a command changed `doc`. whole: by its content too (not every change of a property has another sign)."""
    from openswx import session
    return (doc.dirty, doc.revision, len(doc._undo), id(doc._undo[-1]) if doc._undo else None,
            session._fingerprint(doc) if whole and doc.dirty else None)


_running: list[list[list]] = []  # what `out_of_reach` gave, for the commands of agents that run now (command lock)


def out_of_reach(app, active) -> list[list]:
    """The open parts whose file the agent with a workspace that acts now may not write, each as it is (command lock held), until
    `hold_changed`. active: the document its command is for."""
    from openswx import session
    far = [[d, _look(d, d is active), d is active] for d in app.documents.values()
           if getattr(d, "kind", "part") == "part" and d.path and not session.in_reach(d.path)]
    if far:
        _running.append(far)
    return far


def hold_changed(before: list[list]) -> None:
    """The agent's command is over: those of the parts `before` (`out_of_reach`) that it changed wait for the user's own Save
    (PartDocument.save)."""
    _running[:] = [far for far in _running if far is not before]
    _hold(before)


def _hold(far) -> None:
    from openswx.system import recovery
    for doc, was, whole in far:
        if doc.dirty and not waits_for_save(doc) and _look(doc, whole) != was:
            doc.changed_by_agent = True
            recovery.at_exit()


def user_begins() -> None:
    """A command of the user begins while commands of agents that let go of the lock may be running: what is changed by now is theirs."""
    for far in _running:
        _hold(far)


def user_done() -> None:
    """That command is over, and nothing else ran meanwhile: what it changed is the user's."""
    for far in _running:
        for entry in far:
            entry[1] = _look(entry[0], entry[2])


def schedule(app, doc) -> None:
    """A command changed `doc`: write it after DEBOUNCE seconds of quiet (when the switch is on and it qualifies).
    Called after the command released the lock; never raises."""
    try:
        if not eligible(doc) or not enabled():
            return
        with _cv:
            if _state["cancelling"]:  # (cancel_all is dropping every write: this one too)
                return
            _pending[id(doc)] = [doc, time.monotonic() + DEBOUNCE, 0]
            _start(app)
            _cv.notify_all()
    except Exception:  # noqa: BLE001 - autosave must never fail a command
        _LOG.exception("autosave: could not schedule")


def schedule_changed(app) -> None:
    """After a command: schedule every open part with unsaved changes (the command may have changed a part other
    than the one now active). Called after the command released the lock; never raises. The setting is read only
    when a part qualifies: this runs after every command, on whatever thread ran it, and most commands leave no
    local part with a file unsaved."""
    try:
        docs = [d for d in list(app.documents.values()) if eligible(d)]
        if not docs or not enabled():
            return
        with _cv:
            if _state["cancelling"]:  # (cancel_all is dropping every write: these too)
                return
            due = time.monotonic() + DEBOUNCE
            for doc in docs:
                _pending[id(doc)] = [doc, due, 0]
            _start(app)
            _cv.notify_all()
    except Exception:  # noqa: BLE001 - autosave must never fail a command
        _LOG.exception("autosave: could not schedule")


def _start(app) -> None:
    """Start the thread if none runs (called with _cv held); a thread told to stop that has not yet stopped is
    kept instead (it sees the new pending write)."""
    _state["stop"] = False
    if _state["thread"] is None or not _state["thread"].is_alive():
        t = threading.Thread(target=_loop, args=(app,), name="openswx-autosave-local", daemon=True)
        _state["thread"] = t
        t.start()
    if not _state["exit"]:
        _state["exit"] = True
        atexit.register(flush_all)


def _loop(app) -> None:
    while True:
        with _cv:
            while True:
                if _state["stop"]:  # (cancel_all: the thread ends; the next schedule starts another)
                    _state["thread"] = None
                    return
                now = time.monotonic()
                due = [k for k, (_, t, _n) in _pending.items() if t <= now]
                if due:
                    break
                _cv.wait(min(t for _, t, _n in _pending.values()) - now if _pending else None)
            doc, _, moved = _pending.pop(due[0])
            _state["busy"] += 1
        try:
            did = _save(app, doc) if moved < TRIES - 1 else _save_regardless(app, doc)
            if did in ("later", "changed"):  # (a command is running, or the file was written: the next quiet moment)
                with _cv:
                    if not _state["stop"]:  # (stopping: cancel_all dropped it)
                        _pending.setdefault(id(doc), [doc, time.monotonic() + DEBOUNCE, moved + (did == "changed")])
        except Exception:  # noqa: BLE001 - a failed write leaves the file whole and the part unsaved
            _LOG.warning("autosave: %s not written", getattr(doc, "path", "?"), exc_info=True)
        finally:
            with _cv:
                _state["busy"] -= 1
                _cv.notify_all()


def _write(path: str, data: bytes) -> Path:
    """Stage the new content: a temp file beside the file (a name of its own per write), flushed to disk. It becomes
    the file only in `_commit`, under the lock."""
    p = Path(path)
    _sweep(p)
    tmp = p.with_name(f"{p.name}.{os.getpid()}.{threading.get_ident()}.{time.monotonic_ns()}.tmp")
    try:
        with open(tmp, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return tmp


def _sweep(p: Path) -> None:
    """Remove temp files of ours beside `p` (the `_write` name pattern) older than STALE_TEMP: a process killed
    between staging and replacing leaves one, and nothing else would ever remove it. Never raises."""
    pattern = re.compile(re.escape(p.name) + r"\.\d+\.\d+\.\d+\.tmp")
    try:
        old = time.time() - STALE_TEMP
        for f in p.parent.glob(glob.escape(p.name) + ".*.tmp"):
            try:
                if pattern.fullmatch(f.name) and f.stat().st_mtime < old:
                    f.unlink(missing_ok=True)
            except OSError:
                pass
    except OSError:
        pass


def _commit(tmp: Path, path: str) -> None:
    """Replace the file with the staged copy (the retry over a sharing violation is the store's)."""
    from openswx.collab import store
    p = Path(path)
    try:
        store._replace(tmp, p)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    store._fsync_dir(p.parent)


def _lock(app, deadline):
    if deadline is None:
        return app.lock.acquire()
    return app.lock.acquire(timeout=max(0.0, deadline - time.monotonic()))


def _stamp(path: str):
    """What the file at `path` is now, to tell whether it was written since (None: there is none)."""
    try:
        st = os.stat(path)
        return st.st_mtime_ns, st.st_size  # (not st_ino: some network and virtual drives give another each time)
    except OSError:
        return None


def _dump(doc) -> bytes:
    return json.dumps(doc.to_dict(), indent=1).encode("utf-8")


def _save(app, doc, force: bool = False, deadline: float | None = None, regardless: bool = False) -> str:
    """Write `doc` if it still qualifies. Returns "saved", "skipped", "later" (a command is running; force:
    do not mind it, the caller holds the lock and is that command, or the program is ending) or "changed" (the file
    was written meanwhile; regardless: do not mind that, see `_save_regardless`). The temp file is written outside the
    lock; under it the part is checked again (still open, still at that path) and the file must still exist: autosave
    only replaces a file, it never makes one (a file the user trashed or moved away stays gone). `deadline` (a
    time.monotonic() value) bounds the waits for the lock: past it, the part is skipped."""
    if not _lock(app, deadline):
        return "skipped"
    try:
        if not any(d is doc for d in app.documents.values()):  # (closed since, or only a preview's clone)
            return "skipped"
        if app.running and not force:
            return "later"
        if not eligible(doc) or not enabled():
            return "skipped"
        path, version = doc.path, app.version
        data, was = _dump(doc), _stamp(path)  # (the real document, whole: nothing is running)
    finally:
        app.lock.release()
    tmp = _write(path, data)
    staged = True  # (the temp file is ours to remove until _commit takes it over)
    try:
        if not _lock(app, deadline):
            return "skipped"
        try:
            if (not any(d is doc for d in app.documents.values()) or doc.path != path or not Path(path).is_file()
                    or not eligible(doc)):
                return "skipped"  # (closed, renamed, moved or deleted meanwhile: nothing is written)
            if not regardless and _stamp(path) != was:
                return "changed"  # (saved meanwhile, and edited again: what is staged is older than the file)
            staged = False  # (_commit removes the temp file itself if the replace fails)
            _commit(tmp, path)
            # (the file has it all only if the part is still what was written: a change that did not run as a
            # command, so did not move app.version, is caught by comparing the content)
            if app.version == version and _dump(doc) == data:
                doc.dirty, doc._clean = False, None
        finally:
            app.lock.release()
    finally:
        if staged:
            tmp.unlink(missing_ok=True)
    return "saved"


def _save_regardless(app, doc, force: bool = False, deadline: float | None = None) -> str:
    """The last try for a file found changed each time (another program keeps writing it, or its drive gives another
    time at every look): written all the same, for edits must not be lost over it. The command lock is held from
    serialising to replacing, so no Save or autosave of this process comes between: what is written is the newest.
    (The lock is re-entrant, `_save` takes it again.) Commands wait for this one write."""
    if not _lock(app, deadline):
        return "skipped"
    try:
        did = _save(app, doc, force=force, deadline=deadline, regardless=True)
    finally:
        app.lock.release()
    if did == "saved":
        _LOG.warning("autosave: %s written without checking whether its file changed meanwhile", Path(doc.path).name)
    return did


def _save_last(app, doc, deadline: float | None = None) -> None:
    """`_save` with no later pass to rely on (the part closes, openswx ends): when the file was written in between
    (the autosave thread's older state), serialise and write again. Past the deadline only the last try is left."""
    did = "changed"
    for _ in range(TRIES - 1):
        if deadline is not None and time.monotonic() >= deadline:
            break
        did = _save(app, doc, force=True, deadline=deadline)
        if did != "changed":
            break
    if did == "changed":
        did = _save_regardless(app, doc, force=True, deadline=deadline)
    if did == "skipped" and getattr(doc, "dirty", False):
        _LOG.warning("autosave: %s not written (busy, or its file is gone)", getattr(doc, "path", "?"))


def flush(app, doc) -> None:
    """Write `doc` now if it has unsaved changes (it is being closed). Never raises."""
    with _cv:
        _pending.pop(id(doc), None)
    try:
        if enabled() and eligible(doc):
            _save_last(app, doc)
    except Exception:  # noqa: BLE001 - closing goes on; the part keeps its recovery copy
        _LOG.warning("autosave: %s not written on close", getattr(doc, "path", "?"), exc_info=True)


def flush_all(app=None) -> None:
    """openswx is ending: write every part that has unsaved changes. The lock is waited for EXIT_WAIT seconds in all
    (a command that never ends cannot hold the exit up once per part); a part not written by then keeps its
    recovery copy."""
    try:
        if app is None:
            from openswx.session import APP as app
        with _cv:
            _pending.clear()
        deadline = time.monotonic() + EXIT_WAIT
        if not enabled() or not _lock(app, deadline):
            return
        try:
            docs = list(app.documents.values())
        finally:
            app.lock.release()
        for doc in docs:
            if eligible(doc):
                try:
                    _save_last(app, doc, deadline)
                except Exception:  # noqa: BLE001
                    _LOG.warning("autosave: %s not written on exit", getattr(doc, "path", "?"), exc_info=True)
    except Exception:  # noqa: BLE001
        pass


def pending() -> int:
    with _cv:
        return len(_pending)


def cancel_all(timeout: float = 5.0) -> bool:
    """Drop every pending write and stop the autosave thread: a write under way is finished, then the thread ends
    and is joined (the next schedule starts a new one). Between tests nothing of autosave is left running, so no
    write and no read of the settings happens behind the next test. False if that took longer than `timeout`."""
    end = time.monotonic() + timeout
    with _cv:
        _state["cancelling"] += 1  # (a schedule meanwhile is dropped, and cannot undo the stop)
        _pending.clear()
        _state["stop"] = True
        _cv.notify_all()
        t = _state["thread"]
    try:
        if t is not None and t is not threading.current_thread():
            t.join(max(0.0, end - time.monotonic()))
            if t.is_alive():
                return False
        with _cv:
            _pending.clear()
        return wait_idle(max(0.0, end - time.monotonic()))
    finally:
        with _cv:
            _state["cancelling"] -= 1


def wait_idle(timeout: float = 5.0) -> bool:
    """Until nothing is pending or being written (for tests and exit); False if that took longer than `timeout`."""
    end = time.monotonic() + timeout
    with _cv:
        while _pending or _state["busy"]:
            left = end - time.monotonic()
            if left <= 0:
                return False
            _cv.wait(min(left, 0.05))
    return True
