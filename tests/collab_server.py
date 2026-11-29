"""The collaboration server for the live tests (test_collab_live.py, test_collab_cloud_home.py, tests/ui/test_ui_collab.py)
and the openswx processes that use it.

The server is the Rust openswx-collab server (protocol 2), as a built program: OPENSWX_COLLAB_SERVER_BIN, else
../openswx-collab/target/{release,debug}/openswx-collab-server(.exe) beside this repository (build it there with
`cargo build -p oswx-serverd`). Without it the tests that need it are skipped, saying so (SKIP_REASON).
"""

from __future__ import annotations

import hashlib
import json
import os
import queue
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EXE = "openswx-collab-server" + (".exe" if os.name == "nt" else "")


def server_bin() -> Path | None:
    """The server program, or None when it is not there."""
    given = os.environ.get("OPENSWX_COLLAB_SERVER_BIN")
    if given:
        return Path(given) if Path(given).is_file() else None
    for kind in ("release", "debug"):
        p = ROOT.parent / "openswx-collab" / "target" / kind / EXE
        if p.is_file():
            return p
    return None


SERVER_BIN = server_bin()
SKIP_REASON = (f"no openswx-collab server program: set OPENSWX_COLLAB_SERVER_BIN, or build it in "
               f"{ROOT.parent / 'openswx-collab'} (cargo build -p oswx-serverd)")


# top-level keys each user keeps for themself, never on the server (openswx.collab.doc.PROTECTED)
PROTECTED = ("rollback", "active_config", "display_state", "journal", "name", "next_id", "counters")


def fingerprint(d: dict) -> str:
    """A document as the server keeps it, hashed: per-user keys left out, keys in order."""
    shared = {k: v for k, v in d.items() if k not in PROTECTED}
    return hashlib.sha1(json.dumps(shared, sort_keys=True, default=str).encode()).hexdigest()


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_http(url: str, proc: subprocess.Popen, what: str, log: Path | None = None, tries: int = 600) -> None:
    for _ in range(tries):
        if proc.poll() is not None:
            raise RuntimeError(f"{what} stopped" + (f":\n{log.read_text(errors='replace')[-3000:]}" if log else ""))
        try:
            urllib.request.urlopen(url, timeout=1).read()
            return
        except OSError:
            time.sleep(0.1)
    raise RuntimeError(f"{what} did not start" + (f":\n{log.read_text(errors='replace')[-3000:]}" if log else ""))


class Server:
    """One server on a free port with a SQLite database and a storage folder in a temporary folder. stop() and
    start() again keep its data (a restart)."""

    def __init__(self):
        if SERVER_BIN is None:
            raise RuntimeError(SKIP_REASON)
        self.work = Path(tempfile.mkdtemp(prefix="openswx-collab-server-"))
        self.port = free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.p: subprocess.Popen | None = None

    def start(self) -> None:
        env = dict(os.environ, OSWX_COLLAB_DATABASE_URL="sqlite://collab.db", OSWX_COLLAB_STORAGE_URL="storage",
                   OSWX_COLLAB_PUBLIC_URL=self.url, OSWX_COLLAB_LOG_LEVEL="warn")
        for k in [k for k in env if k.startswith("OSWX_COLLAB_") and k not in (
                "OSWX_COLLAB_DATABASE_URL", "OSWX_COLLAB_STORAGE_URL", "OSWX_COLLAB_PUBLIC_URL", "OSWX_COLLAB_LOG_LEVEL")]:
            env.pop(k)  # (nothing of this machine's own server settings)
        self.log_path = self.work / "server.log"
        self.log = open(self.log_path, "a")
        self.p = subprocess.Popen([str(SERVER_BIN), "serve", "--port", str(self.port)], env=env, cwd=str(self.work),
                                  stdout=self.log, stderr=self.log)
        try:
            wait_http(self.url + "/api/health", self.p, "the collaboration server", self.log_path)
        except BaseException:
            self.stop()
            raise

    def stop(self) -> None:
        if self.p is not None:
            self.p.kill()
            self.p.wait(timeout=20)
            self.p = None
            self.log.close()

    def remove(self) -> None:
        """Stop it and remove its folder (database, storage, log)."""
        self.stop()
        remove_tree(self.work)


def remove_tree(path: Path) -> None:
    """Remove a temporary folder; a file still held (Windows) is left, the rest goes."""
    shutil.rmtree(path, ignore_errors=True)


class Peer:
    """One openswx in its own process (tests/collab_peer.py), driven over stdin / stdout."""

    def __init__(self, label: str, seed: str):
        self.home = Path(tempfile.mkdtemp(prefix=f"openswx-{label}-"))
        env = dict(os.environ, PYTHONHASHSEED=seed, OPENSWX_HOME=str(self.home),
                   PYTHONPATH=os.pathsep.join([str(ROOT), os.environ.get("PYTHONPATH", "")]))
        self.label = label
        self.err = tempfile.TemporaryFile("w+")
        self.p = subprocess.Popen([sys.executable, str(ROOT / "tests" / "collab_peer.py")], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=self.err, text=True, env=env)
        self.lines: queue.Queue = queue.Queue()
        threading.Thread(target=self._pump, daemon=True).start()
        if not self._line(120):
            raise RuntimeError(f"peer {label} did not start:\n{self.stderr()}")

    def _pump(self) -> None:
        for line in self.p.stdout:
            self.lines.put(line)
        self.lines.put("")

    def _line(self, timeout: float) -> str:
        try:
            return self.lines.get(timeout=timeout)
        except queue.Empty:  # (never hang the test run: say where the peer is stuck instead)
            raise RuntimeError(f"peer {self.label} gave no answer in {timeout} s:\n{self.stderr()}") from None

    def stderr(self) -> str:
        self.err.seek(0)
        return self.err.read()[-4000:]

    def send(self, **req) -> None:
        self.p.stdin.write(json.dumps(req) + "\n")
        self.p.stdin.flush()

    def read(self) -> dict:
        line = self._line(180)
        out = json.loads(line) if line else {"crash": "the peer process died"}
        if "crash" in out:
            raise RuntimeError(f"{self.label}: {out['crash']}\n{self.stderr()}")
        return out

    def ask(self, **req) -> dict:
        self.send(**req)
        return self.read()

    def call(self, command: str, /, **args):
        """Run a command; its result (a refused command fails the test)."""
        out = self.ask(call=command, args=args)
        assert "error" not in out, f"{self.label} {command}: {out['error']}"
        return out["result"]

    def fails(self, command: str, /, **args) -> str:
        out = self.ask(call=command, args=args)
        assert "error" in out, f"{self.label} {command} should have been refused: {out}"
        return out["error"]

    def close(self) -> None:
        """End the process and remove its openswx folder."""
        try:
            self.p.stdin.close()
            self.p.wait(timeout=20)
        except Exception:  # noqa: BLE001
            self.p.kill()
            self.p.wait(timeout=20)
        self.err.close()
        remove_tree(self.home)
