"""Who may talk to the local server (the web UI's API and MCP over HTTP).

The server runs commands that write files, so a request has to prove it comes from the user's own openswx
page or from an agent the user connected:

- Host: on a loopback server the Host header must name loopback (stops DNS rebinding).
- Origin / Sec-Fetch-Site: a request a browser marks as coming from another site, or from another port of
  this machine, is refused (stops pages in the user's browser from driving openswx).
- Content type: POSTs to /api/ must be application/json, which a cross-site form cannot send. /api/upload, and no
  other route, also takes exactly application/octet-stream (the file as the body). A page of another site can send
  neither that type nor the X-Openswx-* headers that go with it unless the browser's preflight is granted first, and
  the server grants none: it sends no Access-Control-Allow-* header. A request with no content type is refused.
- Repeated headers: a request that repeats Content-Type, Host, Origin or Authorization is refused, so what is
  checked here is what the routes read.
- Token: /api/ and /mcp need the user's token - the cookie the page gets when it is opened through the link
  openswx prints (/?token=...), or an `Authorization: Bearer` header (agents).

Whose request it is: agents hold the token too, so it does not show that a request is the user's own. The link the
user's page is opened with carries a second secret, the page key (/?token=...&page=...), kept as a cookie. Only
requests with it are the user's; any other with the token is treated as an agent's (scope["openswx.user"]): it may
run what agents may run, inside the agent workspace, and cannot answer what the user is asked.

The token is per user and stays the same between runs (so an agent's MCP configuration keeps working):
`OPENSWX_TOKEN`, else the file `token` in the openswx home folder, created on first use.
"""

from __future__ import annotations

import hmac
import json
import os
import re
import secrets
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

COOKIE = "openswx_token"
VIEW_COOKIE = "openswx_view"
PAGE_COOKIE = "openswx_page"
# what a view-only link may ask for: the page, the model as shown, live updates, pictures - and queries
VIEW_GET = ("/api/state", "/api/mesh", "/api/mesh.bin", "/api/events", "/api/image", "/api/commands",
            "/api/drawing", "/api/health")
LOOPBACK = {"127.0.0.1", "localhost", "::1"}
UPLOAD_PATH, RAW_UPLOAD_TYPE = "/api/upload", "application/octet-stream"
ONCE = (b"content-type", b"host", b"origin", b"authorization")  # (headers a request may carry one of)
OPEN_PATHS = {"/api/health"}  # (liveness only: says whether a command is running)


def is_loopback(host: str) -> bool:
    return host.strip("[]").lower() in LOOPBACK


def token_path() -> Path:
    return Path(os.environ.get("OPENSWX_HOME") or Path.home() / ".openswx") / "token"


def user_token() -> str:
    """The user's token: OPENSWX_TOKEN, else the saved one (made on first use, readable by the user only)."""
    env = os.environ.get("OPENSWX_TOKEN", "").strip()
    if env:
        return env
    p = token_path()
    try:
        saved = p.read_text(encoding="ascii").strip()
        if len(saved) >= 32:
            return saved
    except (OSError, UnicodeError):
        pass
    tok = secrets.token_urlsafe(32)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="ascii") as fh:
            fh.write(tok)
    except OSError:  # (no home folder to write to: the token then lasts for this run)
        os.environ["OPENSWX_TOKEN"] = tok
    return tok


def view_token() -> str:
    """The token of view-only links (serve --share): separate from the user's own, so a link can be handed out
    and later invalidated (delete the file) without touching agents' access."""
    return _kept_secret("view_token")


_made: dict[Path, str] = {}  # (those that cannot be written last until openswx closes)


def page_key() -> str:
    """What the user's own page has and an agent's configuration does not (see above); the same between runs, so that
    a page that is open or bookmarked keeps working. OPENSWX_PAGE_KEY sets it for a server that a script starts."""
    return os.environ.get("OPENSWX_PAGE_KEY", "").strip() or _kept_secret("page_key")


def how_to_open(port: int) -> str:
    """What to say beside the address where a program other than the user reads what openswx prints."""
    return f"to open it: the openswx icon by the clock, or the link that `openswx token --page --port {port}` prints"


def _kept_secret(name: str) -> str:
    p = token_path().with_name(name)
    try:
        saved = p.read_text(encoding="ascii").strip()
        if re.fullmatch(r"[A-Za-z0-9_-]{32,}", saved):  # (what token_urlsafe makes: no other text is taken for it)
            return saved
    except (OSError, UnicodeError):
        pass
    tok = secrets.token_urlsafe(32)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="ascii") as fh:
            fh.write(tok)
    except OSError:
        return _made.setdefault(p, tok)
    return tok


def _hostname(netloc: str) -> str:
    """'127.0.0.1:8765' -> '127.0.0.1', '[::1]:8765' -> '::1'."""
    netloc = netloc.strip().lower()
    if netloc.startswith("["):
        return netloc[1:].split("]", 1)[0]
    return netloc.rsplit(":", 1)[0] if netloc.count(":") == 1 else netloc


NO_TOKEN_PAGE = """<!doctype html><meta charset="utf-8"><title>openswx</title>
<body style="font:15px system-ui;max-width:40em;margin:4em auto;line-height:1.5">
<h2>openswx</h2><p>This page needs your openswx token. Open the link that openswx printed when it started
for <code>http://%s</code> (it ends in <code>/?token=...&amp;page=...</code>). The token alone is for agents and does not
open the page.</p>"""


class Guard:
    """ASGI middleware applying the rules above. token=None: no token is asked for (the other checks stay)."""

    def __init__(self, app, token: str | None, loopback_only: bool = True, view_token: str | None = None,
                 page_key: str | None = None):
        self.app, self.token, self.loopback_only, self.view_token = app, token, loopback_only, view_token
        self.page_key = page_key  # (None: every request with the token is the user's, for tests and embedding)

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        path, method = scope.get("path", ""), scope.get("method", "GET")
        host = headers.get("host", "")

        async def refuse(status: int, message: str, html: str | None = None, extra=()):
            if scope["type"] == "websocket":
                return await send({"type": "websocket.close", "code": 1008})
            body = (html if html is not None else json.dumps({"ok": False, "error": message})).encode()
            ctype = b"text/html; charset=utf-8" if html is not None else b"application/json"
            await send({"type": "http.response.start", "status": status,
                        "headers": [(b"content-type", ctype), (b"content-length", str(len(body)).encode()),
                                    (b"cache-control", b"no-store"), *extra]})
            await send({"type": "http.response.body", "body": body})

        names = [k.lower() for k, _ in scope.get("headers", [])]
        if any(names.count(n) > 1 for n in ONCE):
            return await refuse(400, "a request header is repeated")
        if self.loopback_only and not is_loopback(_hostname(host)):
            return await refuse(403, "openswx only answers requests addressed to this computer (bad Host header)")
        origin = headers.get("origin")
        if origin is not None and urlsplit(origin).netloc.lower() != host.lower():
            return await refuse(403, "request from another origin refused")
        if headers.get("sec-fetch-site", "same-origin") not in ("same-origin", "none"):
            return await refuse(403, "request from another site refused")
        api = path.startswith("/api/")
        ctype = headers.get("content-type", "")
        raw_upload = path == UPLOAD_PATH and ctype == RAW_UPLOAD_TYPE
        if api and method == "POST" and not raw_upload and ctype.split(";")[0].strip().lower() != "application/json":
            return await refuse(415, "POST bodies must be application/json")
        if self.token is None:
            return await self.app(scope, receive, send)

        query = parse_qs(scope.get("query_string", b"").decode("latin-1"))
        if path == "/" and "view" in query and self.view_token:  # a view-only link: its own cookie
            if not hmac.compare_digest(query["view"][0].encode(), self.view_token.encode()):
                return await refuse(401, "wrong link", NO_TOKEN_PAGE % host)
            cookie = f"{VIEW_COOKIE}={self.view_token}; Path=/; HttpOnly; SameSite=Strict"
            return await refuse(303, "", "", extra=[(b"location", b"/"), (b"set-cookie", cookie.encode())])
        if path == "/" and "token" in query:  # the link openswx prints: keep the token as a cookie, drop it from the URL
            if not self._ok(query["token"][0]):
                return await refuse(401, "wrong token", NO_TOKEN_PAGE % host)
            if self.page_key and not self._is(query.get("page", [""])[0], self.page_key):
                return await refuse(401, "not the whole link", NO_TOKEN_PAGE % host)
            cookies = [f"{COOKIE}={self.token}", *([f"{PAGE_COOKIE}={self.page_key}"] if self.page_key else [])]
            return await refuse(303, "", "", extra=[(b"location", b"/"), *(
                (b"set-cookie", f"{c}; Path=/; HttpOnly; SameSite=Strict".encode()) for c in cookies)])
        if path in OPEN_PATHS or not (api or path == "/" or path == "/mcp" or path.startswith("/mcp/")):
            return await self.app(scope, receive, send)  # (static files of the UI)
        user = not self.page_key
        supplied, viewer = [headers.get("x-openswx-token", "")], [headers.get("x-openswx-view", "")]
        auth = headers.get("authorization", "")
        if auth.lower().startswith("bearer "):
            supplied.append(auth[7:].strip())
        for part in headers.get("cookie", "").split(";"):
            name, _, value = part.strip().partition("=")
            if name == COOKIE:
                supplied.append(value)
            elif name == PAGE_COOKIE and self.page_key:
                user = user or self._is(value, self.page_key)
            elif name == VIEW_COOKIE:
                viewer.append(value)
        views = bool(self.view_token) and any(self._is(v, self.view_token) for v in viewer)
        # (a browser with a view-only link and a token cookie left from before the page key: the link counts)
        if any(self._ok(s) for s in (supplied if user or not views else supplied[:1 + auth.lower().startswith("bearer ")])):
            scope["openswx.user"] = user
            if path == "/" and not user:
                return await refuse(401, "not the whole link", NO_TOKEN_PAGE % host)
            return await self.app(scope, receive, send)
        if views:  # a viewer: reads, and the commands web_server lets a viewer run
            allowed = (method == "GET" and (path == "/" or path in VIEW_GET)) or (method == "POST" and path == "/api/command")
            if not allowed:
                return await refuse(403, "this is a view-only link")
            scope["openswx.view_only"], scope["openswx.user"] = True, False  # (someone else, whom the user gave the link)
            return await self.app(scope, receive, send)
        if path == "/":
            return await refuse(401, "token needed", NO_TOKEN_PAGE % host)
        return await refuse(401, "openswx token needed: send 'Authorization: Bearer <token>' (the token: `openswx token`)",
                            extra=[(b"www-authenticate", b"Bearer")])

    def _ok(self, supplied: str) -> bool:
        return self._is(supplied, self.token)

    @staticmethod
    def _is(supplied: str, secret: str) -> bool:
        return bool(supplied) and hmac.compare_digest(supplied.encode(), secret.encode())
