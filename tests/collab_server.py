"""The collaboration server for the live tests (test_collab_live.py, test_collab_cloud_home.py, test_collab_e2e.py,
test_collab_assembly_live.py, test_collab_speed.py, tests/ui/test_ui_collab.py), the openswx processes that use it
(Peer), a relay a test can cut to take a peer offline (Proxy), and the checks they share (agree: both peers equal each
other and the server).

The server is the Rust openswx-collab server (protocol 2), as a built program: OPENSWX_COLLAB_SERVER_BIN, else
../openswx-collab/target/{release,debug}/openswx-collab-server(.exe) beside this repository (build it there with
`cargo build -p oswx-serverd`). Without it the tests that need it are skipped, saying so (SKIP_REASON).
"""

from __future__ import annotations

import hashlib
import json
import os
import queue
import re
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


def fingerprint(d: dict) -> str:
    """A document as the server keeps it, hashed: per-user keys left out, keys in order."""
    from openswx.collab import protected
    shared = protected.strip(d)
    return hashlib.sha256(json.dumps(shared, sort_keys=True, default=str).encode()).hexdigest()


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

    def __init__(self, label: str, seed: str, home: Path | None = None, env: dict | None = None):
        """`home`: an openswx folder to start in again (a restart: its sign-in and kept parts), else a new one.
        `env`: more environment for the process (OPENSWX_TEST_PART_FORMAT=3: an openswx of part format 3, see
        collab_peer.py)."""
        self.home = home or Path(tempfile.mkdtemp(prefix=f"openswx-{label}-"))
        self.documents = self.home / "Documents"  # (kept copies go to <documents>/Sync copies, never the user's)
        env = dict(os.environ, PYTHONHASHSEED=seed, OPENSWX_HOME=str(self.home), OPENSWX_DOCUMENTS=str(self.documents),
                   OPENSWX_TEST_TRASH=str(self.home / "trash"),  # (never the machine's recycle bin)
                   PYTHONPATH=os.pathsep.join([str(ROOT), os.environ.get("PYTHONPATH", "")]), **(env or {}))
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

    def mcp(self, tool: str, /, **args):
        """Run a tool through the MCP server (what an agent calls); its JSON result (a tool error fails the test)."""
        out = self.ask(mcp=tool, args=args)
        assert "error" not in out, f"{self.label} {tool}: {out['error']}"
        return out["result"]

    def mcp_fails(self, tool: str, /, **args) -> str:
        out = self.ask(mcp=tool, args=args)
        assert "error" in out, f"{self.label} {tool} should have been refused: {out}"
        return out["error"]

    def fails(self, command: str, /, **args) -> str:
        out = self.ask(call=command, args=args)
        assert "error" in out, f"{self.label} {command} should have been refused: {out}"
        return out["error"]

    def kill(self) -> None:
        """End the process at once, as a crash or a power cut would; its openswx folder stays (Peer(home=...))."""
        self.p.kill()
        self.p.wait(timeout=20)
        self.err.close()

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


REQUEST = re.compile(rb"(?:GET|PUT|POST|DELETE|PATCH) /api/[!-~]* HTTP/1\.1")


class Proxy:
    """A TCP relay between openswx processes and the server that a test can cut: down() drops every connection
    through it (WebSocket and HTTP alike) and refuses new ones until up(). Each peer signs in through its own, so
    one can be offline while the other is not."""

    def __init__(self, target_port: int):
        self.target = target_port
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(64)
        self.port = self.sock.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self.is_up = True
        self.cuts = 0  # (connections dropped by down())
        self.mu = threading.Lock()
        self.pairs: set[tuple[socket.socket, socket.socket]] = set()
        self.requests: list[str] = []  # (request lines: "PUT /api/projects/.../blobs/... HTTP/1.1")
        self.closed = False
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while not self.closed:
            try:
                c, _ = self.sock.accept()
            except OSError:
                return
            try:
                s = socket.create_connection(("127.0.0.1", self.target), timeout=5) if self.is_up else None
                if s is not None:
                    s.settimeout(None)
            except OSError:
                s = None
            pair = (c, s)
            with self.mu:  # (with down(): a connection is either dropped by it or refused after it, never kept)
                keep = s is not None and self.is_up
                if keep:
                    self.pairs.add(pair)
            if not keep:
                for x in pair:
                    if x is not None:
                        x.close()
                continue
            for a, b, out in ((c, s, True), (s, c, False)):
                threading.Thread(target=self._pump, args=(a, b, pair, out), daemon=True).start()

    def _pump(self, a: socket.socket, b: socket.socket, pair, outgoing: bool) -> None:
        try:
            while True:
                data = a.recv(65536)
                if not data:
                    break
                if outgoing:  # (openswx to the server: note the HTTP requests it makes)
                    for m in REQUEST.finditer(data):
                        with self.mu:
                            self.requests.append(m.group(0).decode())
                b.sendall(data)
        except OSError:
            pass
        finally:
            self._drop(pair)

    def count(self, method: str, path_re: str) -> int:
        """How many HTTP requests went through with that method and a path matching `path_re` (fullmatch)."""
        with self.mu:
            reqs = list(self.requests)
        return sum(1 for r in reqs if r.split()[0] == method and re.fullmatch(path_re, r.split()[1]))

    def _drop(self, pair) -> bool:
        with self.mu:
            if pair not in self.pairs:
                return False
            self.pairs.discard(pair)
        for x in pair:
            try:
                x.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            x.close()
        return True

    def down(self) -> int:
        """Drop every connection and refuse new ones; how many were dropped."""
        with self.mu:
            self.is_up = False
            pairs = list(self.pairs)
        n = sum(self._drop(p) for p in pairs)
        self.cuts += n
        return n

    def up(self) -> None:
        self.is_up = True

    def close(self) -> None:
        self.closed = True
        self.down()
        try:  # (on Linux, close alone leaves the socket listening while _accept waits in accept(); this stops it)
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:  # (Windows refuses shutdown on a listening socket; close is enough there)
            pass
        self.sock.close()


# ---------------------------------------------------------------------- checks shared by the live tests
SAME = ("doc", "names", "faces", "volume", "features", "seq")


def server_doc(w) -> dict:
    doc = w["state"]["doc"]
    return w["http"].get(f"/api/documents/{doc}/content", headers=w["ada"]).json()


def agree(w) -> tuple[dict, dict]:
    """Both peers up to date: nothing of theirs waiting, the same seq, the same model as each other and as the
    server."""
    sa = w["a"].ask(settle=None)["digest"]["seq"]
    sb = w["b"].ask(settle=None)["digest"]["seq"]
    seq = max(sa, sb)
    da = w["a"].ask(settle=seq)["digest"]
    db = w["b"].ask(settle=seq)["digest"]
    for k in SAME:
        assert da[k] == db[k], f"{k}: Ada {da[k]!r} / Bob {db[k]!r}" + (differ(w) if k == "doc" else "")
    assert da["doc"] == da["confirmed"] and db["doc"] == db["confirmed"], differ(w)
    on_server = server_doc(w)
    assert on_server["seq"] == da["seq"]
    assert da["doc"] == fingerprint(on_server["content"]), "the server has another document"
    return da, db


def differ(w) -> str:
    """Where the two peers' documents (shown and confirmed) differ, for a failing check."""
    def walk(x, y, path, out):
        if len(out) > 12:
            return
        if isinstance(x, dict) and isinstance(y, dict):
            for k in sorted(set(x) | set(y), key=str):
                walk(x.get(k, "<absent>"), y.get(k, "<absent>"), f"{path}/{k}", out)
        elif isinstance(x, list) and isinstance(y, list) and len(x) == len(y):
            for i, (u, v) in enumerate(zip(x, y)):
                walk(u, v, f"{path}[{i}]", out)
        elif x != y:
            out.append(f"{path}: {str(x)[:120]} != {str(y)[:120]}")
    da, db = w["a"].ask(dump=True), w["b"].ask(dump=True)
    out: list[str] = []
    for name, x, y in (("Ada live/Bob live", da["live"], db["live"]), ("Ada live/confirmed", da["live"], da["confirmed"]),
                       ("Bob live/confirmed", db["live"], db["confirmed"])):
        part: list[str] = []
        walk(x, y, "", part)
        out += [f"{name} {line}" for line in part]
    return "\n" + "\n".join(out)


def status(peer) -> dict:
    return peer.call("collab_status")["documents"][0]


def wait_for(fn, timeout=15.0, what="the condition"):
    end = time.time() + timeout
    while time.time() < end:
        got = fn()
        if got:
            return got
        time.sleep(0.1)
    raise AssertionError(f"{what} did not happen in {timeout} s")


def settled_conflict(peer, before: int) -> dict | None:
    cs = status(peer)["conflicts"]
    return cs[-1] if len(cs) > before else None
