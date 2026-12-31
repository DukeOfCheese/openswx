"""The openswx windows open on this computer, for `openswx mcp` to find.

The desktop window (and `openswx serve`) takes port 8765 when it is free, and another free port when it is not:
for example when an agent's `openswx mcp` started first and serves its own UI there. So each window writes a
small file, `windows/<pid>.json` in the openswx folder (`~/.openswx`, or OPENSWX_HOME), with its port while it
runs, and removes it when it closes. `openswx mcp` reads these files to find the windows, wherever their ports
are. A file whose window no longer answers (it crashed) is ignored and removed.
"""

from __future__ import annotations

import atexit
import json
import os
import time
import urllib.request
from pathlib import Path


def folder() -> Path:
    return Path(os.environ.get("OPENSWX_HOME") or Path.home() / ".openswx") / "windows"


def register(port: int, kind: str = "desktop") -> Path | None:
    """Record this process as an openswx window answering on `port` ("desktop" or "serve"). The file is removed
    when the process exits. Returns its path, or None when the folder cannot be written (a window that cannot
    be found by agents still works)."""
    p = folder() / f"{os.getpid()}.json"
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"port": port, "pid": os.getpid(), "kind": kind, "started": time.time()}),
                     encoding="utf-8")
    except OSError:
        return None
    atexit.register(unregister, p)
    return p


def unregister(p: Path | None = None) -> None:
    try:
        (p or folder() / f"{os.getpid()}.json").unlink()
    except OSError:
        pass


def address(host: str, port: int) -> str:
    """The address of openswx on `host` and `port`; an IPv6 host has brackets in it."""
    return f"http://[{host}]:{port}" if ":" in host and not host.startswith("[") else f"http://{host}:{port}"


def health(port: int, host: str = "127.0.0.1", timeout: float = 1.0) -> dict | None:
    """What an openswx answering on `port` says about itself (/api/health), or None when nothing, or something
    other than openswx, answers there."""
    try:
        with urllib.request.urlopen(f"{address(host, port)}/api/health", timeout=timeout) as r:
            info = json.loads(r.read().decode("utf-8"))
    except Exception:  # noqa: BLE001 - nothing there, or something else on the port
        return None
    return info if isinstance(info, dict) and info.get("app") == "openswx" else None


def list_windows() -> list[dict]:
    """The openswx windows open on this computer, oldest first: {url, port, pid, kind, started}. Each is checked
    to answer as the process that registered it; files of windows that are gone are removed."""
    out = []
    try:
        files = sorted(folder().glob("*.json"))
    except OSError:
        return out
    for f in files:
        try:
            w = json.loads(f.read_text(encoding="utf-8"))
            port, pid = int(w["port"]), int(w["pid"])
        except (OSError, ValueError, KeyError, TypeError):
            continue  # (being written, or not ours)
        info = health(port)
        if info is None or info.get("pid") not in (None, pid):  # (gone, or its port now belongs to another process)
            if pid != os.getpid():
                try:
                    f.unlink()
                except OSError:
                    pass
            continue
        out.append({"url": f"http://127.0.0.1:{port}", "port": port, "pid": pid, "kind": w.get("kind", "desktop"),
                    "started": w.get("started", 0)})
    return sorted(out, key=lambda w: w["started"])
