"""`openswx mcp`: MCP over stdio, relayed to the openswx window the user has open, or to this process's own server.

Chat apps such as Claude Desktop start MCP servers as local programs over stdio; they cannot always reach
an HTTP address, and Claude on the web cannot reach this computer's at all. `openswx mcp` relays each JSON-RPC
message from stdin to an openswx's http://127.0.0.1:<port>/mcp, with the user's token, and writes the replies
(plain JSON or a server-sent event stream) back to stdout.

Where it relays to:
- one openswx window open (the desktop app, or `openswx serve`; found through `server.windows`): that window.
  The agent works in it, and its documents appear there as tabs, live.
- no window, or several: a server in this process (headless), started on --port when it is free. The agent is
  then told, on its first tool result, to ask the user whether to work in a window, or which one. It does not
  guess.
- a window opens later: the next tool result says so, and the agent asks the user whether to move there.

The bridge adds one tool of its own, `connect_window`, which moves the agent to a window (or back to working
without one) without restarting: the client's `initialize` is replayed to the new server and the client is told
the tool list changed. When the window the agent works in closes, the agent is told to ask the user too.
"""

from __future__ import annotations

import json
import socket
import sys
import threading
import time

from openswx.server import windows

NOTE = "[openswx] "
NO_WINDOW = ("openswx is running without a window: what you build is not shown in the openswx app. Before you go on, "
             "ask the user once whether they want to work in the openswx window (they open openswx, then you call "
             "connect_window) or carry on without one. Do not guess.")
WINDOW_GONE = ("the openswx window you were working in{where} has closed or is not answering. Ask the user whether to "
               "reopen openswx (then call connect_window) or carry on without a window (connect_window with target "
               "'headless'). Do not guess.")

CONNECT_TOOL = {
    "name": "connect_window",
    "description": (
        "Choose where your openswx tools act. target 'window' (default) moves you into the openswx window open on this "
        "computer: your documents appear there as tabs and the user watches the work live. Give `port` when several "
        "windows are open (the error lists them; ask the user which). target 'headless' works without a window. "
        "Documents open where you are now do not move with you: the call refuses while any has unsaved changes, unless "
        "leave_unsaved is true (only after the user agreed). After the move the tool list is the new place's: toolsets "
        "you enabled must be enabled again. Returns where you are now working."),
    "inputSchema": {"type": "object", "properties": {
        "target": {"type": "string", "enum": ["window", "headless"], "default": "window",
                   "description": "'window': an open openswx window; 'headless': this process, with no window"},
        "port": {"type": "integer", "description": "the window's port, when several windows are open"},
        "leave_unsaved": {"type": "boolean", "default": False,
                          "description": "move even though open documents have unsaved changes (they stay behind)"}}},
    "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
}


def find_running(port: int = 8765, host: str = "127.0.0.1") -> str | None:
    """The base URL of an openswx answering on this computer at `port`, or None."""
    return windows.address(host, port) if windows.health(port, host) else None


def _describe(ws: list[dict]) -> str:
    return "; ".join(f"port {w['port']} ({w['kind']})" for w in ws)


def _sse_messages(lines):
    """JSON-RPC messages from a server-sent event stream (data: lines; an empty line ends an event)."""
    data: list[str] = []
    for line in lines:
        if line.startswith("data:"):
            data.append(line[5:].lstrip())
        elif line == "" and data:
            yield json.loads("\n".join(data))
            data = []
    if data:
        yield json.loads("\n".join(data))


class Bridge:
    """Relays stdio to one openswx MCP endpoint at a time. `kind` is "window" (an open window, described by
    `window`) or "headless" (this process's server). `local` gives the /mcp URL of this process's server, started
    on first use; without it the bridge cannot work headless."""

    SCAN_EVERY = 3.0  # seconds between looks for newly opened windows

    def __init__(self, url: str, token: str, out=None, kind: str = "window", window: dict | None = None,
                 local=None, notes: list[str] | None = None, seen: set | None = None):
        import httpx
        self.url = url.rstrip("/") + "/"
        self.token = token
        self.headers = self._fresh_headers()
        self.client = httpx.Client(timeout=httpx.Timeout(10.0, read=None))  # (a long solve may take minutes)
        self.out = out or sys.stdout
        self.lock = threading.Lock()  # (stdout)
        self.state = threading.Lock()  # (target, notes)
        self.kind, self.window, self.local = kind, window, local
        self.notes = list(notes or [])
        self.seen = set(seen or ())  # pids of the windows the agent has been told about
        self.scanned = time.monotonic()
        self.init_msg: dict | None = None
        self.initialized_msg: dict | None = None

    def _fresh_headers(self) -> dict:
        return {"Authorization": f"Bearer {self.token}", "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream"}

    def write(self, msg: dict) -> None:
        with self.lock:
            self.out.write(json.dumps(msg, separators=(",", ":")) + "\n")
            self.out.flush()

    def _post(self, url: str, headers: dict, msg: dict) -> list[dict]:
        """POST one message; the replies. Updates `headers` with the session id and protocol version."""
        with self.client.stream("POST", url, headers=headers, content=json.dumps(msg)) as r:
            sid = r.headers.get("mcp-session-id")
            if sid:
                headers["Mcp-Session-Id"] = sid
            if r.status_code == 202:
                return []
            if r.status_code >= 400:
                r.read()
                raise RuntimeError(f"openswx answered HTTP {r.status_code}: {r.text[:200]}")
            if "text/event-stream" in r.headers.get("content-type", ""):
                out = list(_sse_messages(r.iter_lines()))
            else:
                r.read()
                m = json.loads(r.content) if r.content.strip() else []
                out = m if isinstance(m, list) else [m]
        for m in out:
            version = (m.get("result") or {}).get("protocolVersion") if isinstance(m, dict) else None
            if version:  # later requests name the protocol version agreed at initialisation
                headers["MCP-Protocol-Version"] = version
        return out

    def send(self, msg: dict) -> None:
        """Relay one message; write whatever comes back. Errors are answered as JSON-RPC errors."""
        method = msg.get("method") if isinstance(msg, dict) else None
        if method == "tools/call" and (msg.get("params") or {}).get("name") == "connect_window":
            self.write(self._connect(msg))
            return
        if method == "initialize":
            self.init_msg = msg
        elif method == "notifications/initialized":
            self.initialized_msg = msg
        elif method == "tools/call":
            self._scan()
        with self.state:
            url, headers, kind, window = self.url, self.headers, self.kind, self.window
        try:
            for m in self._post(url, headers, msg):
                self._decorate(method, m)
                self.write(m)
        except Exception as exc:  # noqa: BLE001 - the client must get an answer, not a hang
            if "id" in msg and method:
                import httpx
                text = f"openswx relay: {exc}"
                if kind == "window" and isinstance(exc, httpx.TransportError):
                    text = "openswx relay: " + WINDOW_GONE.format(where=f" (port {window['port']})" if window else "")
                self.write({"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32603, "message": text}})

    def _decorate(self, method: str | None, m: dict) -> None:
        """Add the bridge's part to a reply: connect_window in the tool list, and pending notes for the agent on
        the initialize instructions and on the next tool result."""
        res = m.get("result") if isinstance(m, dict) else None
        if not isinstance(res, dict):
            return
        if method == "initialize":
            with self.state:
                notes = list(self.notes)
            res["instructions"] = "\n\n".join(filter(None, [res.get("instructions"), CONNECT_HINT, *notes]))
        elif method == "tools/list" and not res.get("nextCursor"):
            tools = res.setdefault("tools", [])
            if not any(t.get("name") == "connect_window" for t in tools):
                tools.append(CONNECT_TOOL)
        elif method == "tools/call":
            with self.state:
                notes, self.notes = self.notes, []
            if notes:
                res.setdefault("content", []).extend({"type": "text", "text": NOTE + n} for n in notes)

    def _scan(self) -> None:
        """Working headless: note windows opened since the agent was last told, for its next tool result."""
        if self.kind != "headless" or time.monotonic() - self.scanned < self.SCAN_EVERY:
            return
        self.scanned = time.monotonic()
        ws = windows.list_windows()
        new = [w for w in ws if w["pid"] not in self.seen]
        if not new:
            return
        with self.state:
            self.seen.update(w["pid"] for w in ws)
            self.notes.append(
                f"an openswx window has opened on this computer ({_describe(ws)}). Ask the user whether to move your work "
                "into it (connect_window" + (", with the port they choose" if len(ws) > 1 else "") + "). Documents open "
                "here, without a window, do not move with you: save them first, or ask the user.")

    def _unsaved(self) -> list[str]:
        """Documents with unsaved changes in this process (what working headless leaves behind on a move)."""
        if self.kind != "headless":
            return []
        from openswx import session as S
        return [n for n, d in S.APP.documents.items() if getattr(d, "dirty", False)]

    def _connect(self, msg: dict) -> dict:
        args = (msg.get("params") or {}).get("arguments") or {}

        def reply(text: str, error: bool = False) -> dict:
            return {"jsonrpc": "2.0", "id": msg.get("id"),
                    "result": {"content": [{"type": "text", "text": text}], "isError": error}}

        target, port = args.get("target") or "window", args.get("port")
        if target == "headless":
            if self.kind == "headless":
                return reply("Already working without a window.")
            if self.local is None:
                return reply("This openswx cannot work without a window here.", True)
            self._switch(self.local(), "headless", None)
            return reply("Now working without a window: the user does not see these documents in the openswx app. "
                         "Toolsets you enabled must be enabled again.")
        if target != "window":
            return reply("target is 'window' or 'headless'.", True)
        ws = windows.list_windows()
        if port is not None:
            ws = [w for w in ws if w["port"] == int(port)]
            if not ws:
                return reply(f"No openswx window is open on port {port}. Open windows: "
                             f"{_describe(windows.list_windows()) or 'none'}.", True)
        if not ws:
            return reply("No openswx window is open on this computer. Ask the user to open openswx, then call "
                         "connect_window again.", True)
        if len(ws) > 1:
            return reply(f"Several openswx windows are open: {_describe(ws)}. Ask the user which one to work in, then "
                         "call connect_window with its port.", True)
        w = ws[0]
        if self.kind == "window" and self.window and self.window.get("pid") == w["pid"]:
            return reply(f"Already working in the openswx window on port {w['port']}.")
        unsaved = self._unsaved()
        if unsaved and not args.get("leave_unsaved"):
            return reply(f"These documents have unsaved changes and would stay behind, not shown in the window: "
                         f"{', '.join(unsaved)}. Save them (save_part), or ask the user whether they can be left, then "
                         "call connect_window with leave_unsaved true.", True)
        try:
            self._switch(w["url"] + "/mcp", "window", w)
        except Exception as exc:  # noqa: BLE001
            return reply(f"Could not connect to the openswx window on port {w['port']}: {exc}", True)
        with self.state:
            self.seen.add(w["pid"])
        return reply(f"Now working in the openswx window on port {w['port']}: your documents appear there as tabs. "
                     "Documents opened before the move are not there. Toolsets you enabled must be enabled again.")

    def _switch(self, url: str, kind: str, window: dict | None) -> None:
        """Move the relay to another server: replay the client's initialize there, then tell the client its tool
        list changed (the new server's toolsets start afresh)."""
        url = url.rstrip("/") + "/"
        headers = self._fresh_headers()
        if self.init_msg is not None:
            self._post(url, headers, self.init_msg)
            if self.initialized_msg is not None:
                self._post(url, headers, self.initialized_msg)
        with self.state:
            old_url, old_headers = self.url, self.headers
            self.url, self.headers, self.kind, self.window = url, headers, kind, window
            self.scanned = time.monotonic()
        if "Mcp-Session-Id" in old_headers:
            try:
                self.client.delete(old_url, headers=old_headers, timeout=2.0)
            except Exception:  # noqa: BLE001 - a closed window cannot end its session
                pass
        self.write({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"})

    def close(self) -> None:
        if "Mcp-Session-Id" in self.headers:
            try:
                self.client.delete(self.url, headers=self.headers)
            except Exception:  # noqa: BLE001
                pass
        self.client.close()

    def run(self, inp=None) -> None:
        """Relay until stdin closes. initialize is relayed first, on its own (it opens the session); after
        that each message goes in its own thread, so a long tool call does not hold up pings or cancels."""
        inp = inp or sys.stdin
        threads = []
        for line in inp:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if isinstance(msg, dict) and (msg.get("method") == "initialize" or "Mcp-Session-Id" not in self.headers):
                self.send(msg)
                continue
            t = threading.Thread(target=self.send, args=(msg,), daemon=True)
            t.start()
            threads.append(t)
        for t in threads:
            t.join(timeout=5)
        self.close()


CONNECT_HINT = ("connect_window chooses where these tools act: the openswx window the user has open (documents appear "
                "there as tabs) or no window. If it is unclear which the user wants, ask them.")


class LocalServer:
    """This process's own openswx server (web UI + MCP at /mcp), started on first use: what the bridge relays to
    when the agent works without a window. It takes `port` when free, else any free port."""

    def __init__(self, host: str, port: int, token: str, quiet: bool = False):
        self.host, self.port, self.token, self.quiet = host, port, token, quiet
        self.base: str | None = None
        self.lock = threading.Lock()

    def _free(self) -> int:
        for p in (self.port, 0):
            with socket.socket() as s:
                try:
                    s.bind((self.host, p))
                    return s.getsockname()[1]
                except OSError:
                    continue
        raise RuntimeError("no free local port")

    def __call__(self) -> str:
        with self.lock:
            if self.base is None:
                import uvicorn

                from openswx.server import security
                from openswx.server.web_server import create_app
                p = self._free()
                key = security.page_key()
                server = uvicorn.Server(uvicorn.Config(create_app(True, token=self.token, host=self.host, page_key=key),
                                                       host=self.host, port=p, log_level="error"))
                threading.Thread(target=server.run, name="openswx-local", daemon=True).start()
                for _ in range(600):
                    if server.started:
                        break
                    time.sleep(0.05)
                else:
                    raise RuntimeError("openswx's own server did not start")
                self.base = windows.address(self.host, p)
                if not self.quiet:
                    print(f"openswx: live UI at {self.base}/  ({security.how_to_open(p)})", file=sys.stderr)
            return self.base + "/mcp"


def main(host: str = "127.0.0.1", port: int = 8765, quiet: bool = False) -> None:
    """`openswx mcp`: relay to the one open window, else work headless and have the agent ask the user."""
    from openswx.server import security
    from openswx.shell import tray  # (MCP clients start this in the background: the tray icon shows it and quits it)
    token = security.user_token()
    ws = windows.list_windows()
    if not ws and (base := find_running(port)):  # (an older openswx that does not register its window)
        ws = [{"url": base, "port": port, "pid": None, "kind": "openswx", "started": 0}]
    local = LocalServer(host, port, token, quiet)
    if len(ws) == 1:
        w = ws[0]
        print(f"openswx: relaying MCP to the openswx window at {w['url']}", file=sys.stderr)
        tray.start("openswx MCP server (relaying to the open window)")
        bridge = Bridge(w["url"] + "/mcp", token, kind="window", window=w, local=local, seen={w["pid"]})
    else:
        notes = [NO_WINDOW] if not ws else [
            f"several openswx windows are open ({_describe(ws)}). Ask the user which one to work in, then call "
            "connect_window with its port. Until then you are working without a window, which the user does not see."]
        url = local()
        tray.start("openswx MCP server running", url=None if quiet else f"{local.base}/?token={token}&page={security.page_key()}")
        bridge = Bridge(url, token, kind="headless", local=local, notes=notes, seen={w["pid"] for w in ws})
    bridge.run()


def run(url: str, token: str) -> None:
    Bridge(url, token).run()
