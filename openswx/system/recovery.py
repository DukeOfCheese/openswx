"""Autosave and document recovery.

While openswx runs, every document with unsaved changes is written to the recovery folder
(`<home>/recovery/<session>/`) at most `interval` seconds after it changed. A session that ends normally
removes its folder; one that crashed or was killed leaves it, and the next start offers those documents back
(commands list_recovered / recover_document / discard_recovered; the UI asks on start).

`OPENSWX_AUTOSAVE`: seconds between checks (default 60), `off` / `0` to disable.
"""

from __future__ import annotations

import atexit
import hashlib
import json
import os
import re
import shutil
import sys
import threading
import time
from pathlib import Path

HEARTBEAT = "alive"
STALE = 180.0  # a session whose heartbeat is older than this is over, whatever its process id says now

_state = {"dir": None, "thread": None, "written": {}, "version": -1, "stop": threading.Event(), "taken": 0, "kept": 0,
          "asked": False, "atexit": False}
# The recovery folder and the state above change under this lock: a normal exit waits for a copy being written and
# then removes it, and none is written after. The command lock is never taken while it is held (a caller may hold
# the command lock already, as the tray's Quit does), so the two cannot deadlock.
_MU = threading.RLock()


def home() -> Path:
    return Path(os.environ.get("OPENSWX_HOME") or Path.home() / ".openswx")


def root() -> Path:
    return home() / "recovery"


def interval() -> float:
    v = os.environ.get("OPENSWX_AUTOSAVE")
    if v is None:  # (the environment wins; else Tools > Options)
        from openswx.system import settings
        return float(settings.get("autosave_seconds"))
    v = v.strip().lower()
    if v in ("off", "no", "false", ""):
        return 0.0
    try:
        return max(0.0, float(v))
    except ValueError:
        return 60.0


def _pid_alive(pid: int) -> bool:
    if pid == os.getpid():
        return True
    if sys.platform == "win32":
        import ctypes
        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(0x00100000, False, int(pid))  # SYNCHRONIZE
        if not h:
            return False
        try:
            return k32.WaitForSingleObject(h, 0) == 0x102  # WAIT_TIMEOUT: still running
        finally:
            k32.CloseHandle(h)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def _slug(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", name)[:80] or "document"


def _stem(name: str, taken) -> str:
    """The file name (without extension) for the recovery copy of a document called `name`: one that none of `taken`
    is, whatever the file system makes of case. Different names can come out alike ("A B" and "A_B")."""
    slug, used, n = _slug(name), {t.lower() for t in taken}, 1
    stem = slug
    while stem.lower() in used:
        n += 1
        stem = f"{slug}-{n}"
    return stem


def session_dir() -> Path:
    with _MU:
        if _state["dir"] is None:
            d = root() / f"{os.getpid()}-{int(time.time())}"
            d.mkdir(parents=True, exist_ok=True)
            (d / HEARTBEAT).write_text(str(os.getpid()), encoding="ascii")
            _state["dir"] = d
            at_exit()
        return _state["dir"]


def at_exit() -> None:
    """Have `clean_exit` run when the process ends."""
    if not _state["atexit"]:
        _state["atexit"] = True
        atexit.register(clean_exit)


def _write(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def save_now(app, stop: threading.Event | None = None, which=None) -> list[str]:
    """Write every document with unsaved changes that differs from its last recovery copy; drop the copies of
    documents that were saved or closed since. Returns the names written. stop: the recovery thread's own signal;
    once it is set nothing is written any more (the session has ended). which: only the documents it is true for."""
    from openswx.session import open_id
    with app.lock:
        taken = _state["taken"] = _state["taken"] + 1
        docs = [(n, doc) for n, doc in app.documents.items() if getattr(doc, "dirty", False) and (which is None or which(doc))]
        snaps = []
        for name, doc in docs:
            kind = getattr(doc, "kind", "part")
            data, unsaved = doc.to_dict(), []
            if kind == "assembly":  # with what the open parts hold now, changing nothing in the assembly itself
                doc.live_docs = app.documents
                data = doc.current_dict()
                unsaved = [c.name for c in doc.components if c.ref is None and c.file and c.source.not_in_file(app.documents)]
            snaps.append((open_id(doc), name, kind, getattr(doc, "path", None), json.dumps(data), unsaved,
                          bool(getattr(doc, "changed_by_agent", False))))
    written, live = [], {s[0] for s in snaps}
    with _MU:
        if (stop is not None and stop.is_set()) or taken < _state["kept"]:
            return []  # (the session ended, or a later state than this one is written already)
        _state["kept"] = taken
        d = session_dir()
        (d / HEARTBEAT).write_text(str(os.getpid()), encoding="ascii")
        copies = _state["written"]  # {open_id: (file name without extension, digest)}: a copy of its own per document
        for i in [i for i in copies if i not in live]:  # saved or closed: nothing to recover
            try:
                for ext in (".json", ".oswprt", ".oswasm"):
                    (d / (copies[i][0] + ext)).unlink(missing_ok=True)
            except OSError:  # (held open by another program, on Windows: tried again with the next copies)
                continue
            del copies[i]
        for i, name, kind, path, text, unsaved, waits in snaps:
            digest = hashlib.sha256(json.dumps([name, path, text, unsaved, waits]).encode("utf-8")).hexdigest()
            stem, was = copies.get(i) or (_stem(name, [s for s, _ in copies.values()]), None)
            if was == digest:
                continue
            copies[i] = (stem, was)  # (its files are its own from now on, also when writing them fails half way)
            _write(d / f"{stem}.{'oswasm' if kind == 'assembly' else 'oswprt'}", text)
            _write(d / f"{stem}.json", json.dumps({"name": name, "kind": kind, "path": path, "saved": time.time(),
                                                        **({"unsaved": unsaved} if unsaved else {}), **({"changed_by_agent": True} if waits else {})}))
            copies[i] = (stem, digest)
            written.append(name)
    return written


def _loop(app, stop: threading.Event) -> None:
    while not stop.wait(max(1.0, min(interval(), 15.0))):
        try:
            due = time.time() - _state.get("last", 0.0) >= interval()
            version = app.version
            if version != _state["version"] and due:
                _state["last"] = time.time()
                save_now(app, stop)
                _state["version"] = version  # (only now: a copy that could not be written is tried again)
            elif _state["dir"] is not None:
                os.utime(_state["dir"] / HEARTBEAT)
        except Exception:  # noqa: BLE001 - autosave must never take the application down
            pass


def start(app) -> None:
    """Start the autosave thread (once; no-op when autosave is off)."""
    if _state["thread"] is not None or interval() <= 0:
        return
    with _MU:
        if _state["thread"] is None:  # (two first changes at once: one thread)
            _state["stop"] = threading.Event()  # (its own: a thread told to stop stays stopped)
            t = threading.Thread(target=_loop, args=(app, _state["stop"]), name="openswx-autosave", daemon=True)
            _state["thread"] = t
            t.start()


def clean_exit(asked: bool = False) -> None:
    """The session ended normally: nothing of it needs recovering. Only a part that autosave leaves to the user's own Save keeps its
    copy, unless the user was asked about it as the window closed (asked; that holds for the end of the process, too)."""
    _state["stop"].set()
    _state["asked"] = _state["asked"] or asked
    if not _state["asked"] and _keep_waiting():
        return
    with _MU:
        d, _state["dir"] = _state["dir"], None
        _state["written"].clear()
        _state["thread"] = None
        if d is not None:
            shutil.rmtree(d, ignore_errors=True)


def _keep_waiting() -> bool:
    """Write the copies of the parts that wait for the user's Save, and no others: whether there are any."""
    session = sys.modules.get("openswx.session")
    app = getattr(session, "APP", None)
    if app is None:
        return False
    from openswx.system import autosave
    if not any(autosave.held(d) for d in list(app.documents.values())):
        return False
    if app.lock.acquire(timeout=autosave.EXIT_WAIT):  # (else a command never ends: the copies written before stay)
        try:
            save_now(app, which=autosave.held)
        except OSError as exc:  # (the end goes on; the copies written before stay)
            print(f"openswx: recovery copies not written ({exc})", file=sys.stderr)
        finally:
            app.lock.release()
    _state["thread"] = None
    return True


def recovered() -> list[dict]:
    """Documents left behind by sessions that did not end normally, newest first."""
    out = []
    r = root()
    if not r.is_dir():
        return out
    for d in r.iterdir():
        if not d.is_dir() or d == _state["dir"]:
            continue
        try:
            pid = int(d.name.split("-")[0])
            beat = (d / HEARTBEAT).stat().st_mtime
        except (ValueError, OSError):
            pid, beat = -1, 0.0
        if _pid_alive(pid) and time.time() - beat < STALE:
            continue  # another openswx that is still running
        metas = list(d.glob("*.json"))
        if not metas:
            shutil.rmtree(d, ignore_errors=True)
            continue
        for m in metas:
            try:
                meta = json.loads(m.read_text(encoding="utf-8"))
                f = m.with_suffix(".oswasm" if meta.get("kind") == "assembly" else ".oswprt")
                if f.is_file():
                    out.append({"id": f"{d.name}/{m.stem}", "name": meta["name"], "kind": meta.get("kind", "part"),
                                "path": meta.get("path"), "saved": meta.get("saved", 0.0), "file": str(f),
                                "changed_by_agent": meta.get("changed_by_agent") is True,
                                "unsaved": [n for n in un if isinstance(n, str)] if isinstance(un := meta.get("unsaved"), list) else []})
            except (OSError, ValueError, KeyError):
                continue
    return sorted(out, key=lambda e: -e["saved"])


def discard(rid: str | None = None) -> int:
    """Delete one recovered document (by id), or all of them."""
    n = 0
    for e in recovered():
        if rid is None or e["id"] == rid:
            f = Path(e["file"])
            f.unlink(missing_ok=True)
            f.with_suffix(".json").unlink(missing_ok=True)
            n += 1
            if not list(f.parent.glob("*.json")):
                shutil.rmtree(f.parent, ignore_errors=True)
    return n
