"""The network thread: one asyncio loop, in one daemon thread, holding the WebSocket of every open cloud part.

It is the `Network` of doc.py. Per document a task connects to `<server>/api/documents/<id>/ws` (at the address of
the document's region, regions.py), sends the client's `hello` first (made by the engine, under the client's own
lock, with a token read fresh for each connection), hands every frame that arrives to `client.on_frame` (which only
queues it, or handles a soft frame), sends what `send` is given, pings every 15 s once welcomed, and connects again
when the socket drops.

What it never does: call the engine (only the client's `hello`, `on_frame`, `on_disconnected` and `on_state`),
take `APP.lock`, keep frames across a drop (`send` drops a frame while the document has no socket: after the
next welcome the engine resends every change not yet answered, so a queued copy would go twice), or log a
token or a frame.

Reconnecting: back-off from 0.5 s, doubling to 30 s, with jitter; back to the start once a connection's welcome
arrives (the network looks at the first frame of each connection: the welcome, or an `error` before a close).
`reconnect` (a desync) and the close codes 4403 and 4410 connect again at once (once; a second one in a row
waits). `decide` says which closes stop the document (signed out, gone, server too old, replaced, a protocol
error, a change too large, and too many connections for the account once TOO_MANY_RETRIES retries in a row were
refused for it); every other close, any network failure and any unexpected error reconnect with back-off.

The client's callbacks run in worker threads (`asyncio.to_thread`), one at a time per document and in order, so a
client lock held elsewhere never stalls the other documents' sockets, and a callback may call `detach` (a client
that closes because its document is gone does): `detach` only marks the document and schedules its task's end.

Blobs (blobs.py; the client's `blobs`): `_outgoing` uploads the blobs a frame names that the server lacks before
the frame is sent (`blobs/missing`, then a `PUT` each), and `_incoming` fetches the blobs a frame from the server
refers to that are not here before the client gets the frame (`GET`), so the applier never waits on HTTP and
never sees a reference it cannot resolve. Both run in the document's ordered path (the writer, the reader), so
frame order holds. A failure is retried with back-off for as long as the socket is open, the frame held (the
client is told through `on_transfer`: "uploading" or "downloading", then None); when the socket closes, the held
frame goes with it and the session ends as any other (an outgoing change is resent by the engine after the next
welcome, an incoming one comes again in the catch-up). A refusal that sending again will not cure (`final`) is not
retried: a refused upload holds the part (`client.on_held(reason)`: nothing more is sent for it until the changes
are given up), a refused download (absent, forbidden, larger than its reference says) stops the part's connection
with state "error". A download is cut off past 4 bytes per character of its reference, and never above MAX_BLOB.
The routes use the welcome's `project_id` and the token of the matching server only. Pings go from their own task,
so an upload that takes long never stops them.
"""

from __future__ import annotations

import asyncio
import atexit
import collections
import logging
import random
import threading
import urllib.parse
from typing import Callable

log = logging.getLogger("openswx.collab")
# The WebSocket library logs every frame at DEBUG, the hello (with its token) included: its logger is kept at INFO
# whatever the root level is.
WS_LOG = logging.getLogger("openswx.collab.ws")
WS_LOG.setLevel(logging.INFO)

FIRST_DELAY = 0.5
MAX_DELAY = 30.0
PING_EVERY = 15.0  # (protocol: a client silent for 45 s loses its locks)
OPEN_TIMEOUT = 15.0
MAX_FRAME = 64 * 2**20  # (a welcome carries the whole document)
PEEK_MAX = 64 * 1024  # (a first frame longer than this is a welcome: an error is short)

# close code -> (the state the client is told, what the user reads); the network stops on these
STOP = {
    4401: ("signed_out", "you were signed out of the collaboration server; sign in again"),
    4404: ("gone", "this cloud part was deleted, or you no longer have access to it"),
    4426: ("server_too_old", "the collaboration server is too old for this openswx"),
    4409: ("replaced", "another connection of this openswx took the part over"),
}
TOO_MANY_RETRIES = 3  # (4429 too_many_connections: retries with back-off before the document stops)
PROTOCOL_ERROR = (4400, 1002, 1008)  # (bad hello; a frame far too large or not WebSocket; change ids reused)
AT_ONCE = frozenset({4403, 4410})  # (your role changed; the document was reloaded: connect again at once)


def decide(code, error: str | None = None, refused: int = 0) -> tuple[str, str | None, str | None]:
    """What a close means: ("stop", state, message), ("now", None, None) or ("wait", None, None).
    `error` is the code of an `error` frame that came first on that connection, if one did; `refused` how many
    connections before this one were closed in a row for too many connections."""
    if code in STOP:
        return ("stop", *STOP[code])
    if code in PROTOCOL_ERROR:
        return "stop", "error", f"protocol error (close {code}); update openswx"
    if code == 1009:
        return "stop", "error", "a change to this part is too large for the collaboration server (close 1009)"
    if code == 4429 and error == "too_many_connections" and refused >= TOO_MANY_RETRIES:
        return ("stop", "error", "your account has too many cloud parts open at once; close one and open this "
                                 "part again (reconnecting will not help)")
    if code in AT_ONCE:
        return "now", None, None
    return "wait", None, None


def default_token(server: str) -> str | None:
    """The saved session token (auth.py), only for the server that gave it and the regions it lists (None for any
    other address, which counts as signed out: a token is never sent to another host)."""
    from openswx.collab import auth
    saved = auth.server()
    if not saved or not server:
        return None
    try:
        if auth.normalise(server).lower() != auth.normalise(saved).lower():
            from openswx.collab import regions
            if regions.of(auth.normalise(saved)).listed_address(server) is None:
                return None
    except ValueError:
        return None
    return auth.token()


def _peek(frame: bytes) -> tuple[str | None, str | None]:
    """The kind of a connection's first frame ("welcome", "error" or None) and an error's code. A long one is a
    welcome (errors are short): it is not decoded twice."""
    if len(frame) > PEEK_MAX:
        return "welcome", None
    try:
        from openswx_collab_core import decode_server
        m = decode_server(frame)
    except (ValueError, ImportError):
        return None, None
    t = m.get("t")
    if t == "error":
        c = m.get("code")
        return "error", c if isinstance(c, str) else None
    return ("welcome" if t == "welcome" else None), None


def ws_url(server: str, doc_id: str) -> str:
    base = server.rstrip("/")
    if base.startswith("https://"):
        base = "wss://" + base[len("https://"):]
    elif base.startswith("http://"):
        base = "ws://" + base[len("http://"):]
    return f"{base}/api/documents/{urllib.parse.quote(doc_id, safe='')}/ws"


class _StopPart(Exception):
    """A blob this part needs cannot be downloaded (a final refusal): its connection stops with this message."""


class _Conn:
    """One document's connection (its task and socket)."""

    def __init__(self, client):
        self.client = client
        self.doc_id = client.doc_id
        self.lock = threading.Lock()  # (live and out: send is called from any thread)
        self.live = False  # the socket is open and the hello went out: frames may be sent
        self.out: collections.deque[bytes] = collections.deque()
        self.ws = None
        self.task: asyncio.Task | None = None
        self.ready: asyncio.Event | None = None  # (frames waiting in out)
        self.wake: asyncio.Event | None = None  # (stop waiting before the next attempt)
        self.stopped = False  # detached: no more callbacks, no reconnect
        self.at_once = False  # the next attempt goes without waiting (reconnect)
        self.refused = 0  # connections closed in a row for too many connections (4429 too_many_connections)
        self.known: set[str] = set()  # blobs the server is known to have (this document's project)
        self.project_id: str | None = None  # (from a welcome the network decoded; else the client's)
        self.transfer: str | None = None  # what the client was last told through on_transfer


class Network:
    """The app's network (doc.Network): `start`, `stop`, `attach`, `detach`, `send`, `online`, `reconnect`.

    token_fn(server) -> token or None (None: signed out); read fresh on each connection, never logged.
    first_delay / max_delay / jitter() (a factor, 0.5..1 by default) set the back-off; ping_every the pings."""

    def __init__(self, token_fn: Callable[[str], str | None] | None = None, app: str = "openswx",
                 first_delay: float = FIRST_DELAY, max_delay: float = MAX_DELAY,
                 jitter: Callable[[], float] | None = None, ping_every: float = PING_EVERY,
                 open_timeout: float = OPEN_TIMEOUT, http=None):
        self.token_fn = token_fn or default_token
        self.app = app
        self.first_delay, self.max_delay = first_delay, max_delay
        self.jitter = jitter or (lambda: random.uniform(0.5, 1.0))
        self.ping_every = ping_every
        self.open_timeout = open_timeout
        self._http = http  # (blobs.Http, made when first needed; tests pass their own)
        self.waits: collections.deque[tuple[str, float]] = collections.deque(maxlen=200)  # (doc id, delay): diagnostics
        self._conns: dict[str, _Conn] = {}
        self._mu = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._ping: bytes | None = None
        self._tasks: set[asyncio.Task] = set()  # (tasks made on the loop, kept until done)
        self._atexit = False

    # ------------------------------------------------------------------------------------------ the thread

    def start(self) -> None:
        with self._mu:
            if self._thread is not None and self._thread.is_alive():
                return
            loop = asyncio.new_event_loop()
            started = threading.Event()

            def run():
                asyncio.set_event_loop(loop)
                loop.call_soon(started.set)
                loop.run_forever()

            self._loop = loop
            self._thread = threading.Thread(target=run, name="openswx-collab-net", daemon=True)
            self._thread.start()
            if not self._atexit:
                atexit.register(self.stop, 2.0)
                self._atexit = True
        started.wait(5)

    def stop(self, timeout: float = 5.0) -> None:
        """Close every socket and end the thread (documents stay attached to nothing: attach again after start)."""
        with self._mu:
            loop, thread = self._loop, self._thread
            conns = list(self._conns.values())
            self._conns.clear()
            self._loop = self._thread = None
        if loop is None:
            return
        for c in conns:
            c.stopped = True

        async def end():
            for c in conns:
                if c.task is not None and not c.task.done():
                    c.task.cancel()
            # Wait for every task, not only the attached documents': a document detached just before (each part is
            # closed, then the network stopped, at app exit) is still closing its socket, and a loop stopped
            # mid-handshake leaves that socket open, with the server keeping the connection.
            me = asyncio.current_task()
            tasks = [t for t in self._tasks if t is not me and not t.done()]
            if tasks:
                await asyncio.wait(tasks, timeout=timeout)
            loop.stop()

        if thread is not None and thread is threading.current_thread():
            self._keep(loop.create_task(end()))
            return
        asyncio.run_coroutine_threadsafe(end(), loop)
        if thread is not None:
            thread.join(timeout + 1.0)  # (end() gives up waiting after `timeout`)
        if not loop.is_running():
            loop.close()

    # ------------------------------------------------------------------------------ what doc.DocClient calls

    def attach(self, client) -> None:
        """Start connecting `client.doc_id` at `client.server` (does not block)."""
        self.start()
        self.detach(client.doc_id)
        conn = _Conn(client)
        with self._mu:
            loop = self._loop
            if loop is None or loop.is_closed():  # (stop() ran meanwhile)
                log.warning("collab: %s not connected: the network was stopped", conn.doc_id)
                return
            self._conns[conn.doc_id] = conn
        try:
            loop.call_soon_threadsafe(self._begin, conn)
        except RuntimeError:  # (the loop closed just now)
            with self._mu:
                if self._conns.get(conn.doc_id) is conn:
                    del self._conns[conn.doc_id]

    def detach(self, doc_id: str, client=None) -> None:
        """Stop the document: close its socket and forget it. Never blocks, so it is safe from inside one of the
        client's callbacks (they run on worker threads) and from the loop's own thread. With `client`, only when
        the connection is that client's (a late close of a replaced client leaves the new connection alone)."""
        with self._mu:
            conn = self._conns.get(doc_id)
            if conn is None or (client is not None and conn.client is not client):
                return
            del self._conns[doc_id]
            loop = self._loop
        conn.stopped = True
        with conn.lock:
            conn.live = False
            conn.out.clear()
        if loop is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(self._end, conn)
            except RuntimeError:  # (the loop closed just now: its tasks went with it)
                pass

    def send(self, doc_id: str, frame: bytes) -> None:
        """Queue a frame on the document's socket, in order; dropped when there is no socket (never blocks)."""
        with self._mu:
            conn = self._conns.get(doc_id)
            loop = self._loop
        if conn is None or loop is None:
            return
        with conn.lock:
            if not conn.live:
                return
            conn.out.append(frame)
        try:
            loop.call_soon_threadsafe(self._ready, conn)
        except RuntimeError:  # (stopped)
            pass

    def online(self, doc_id: str) -> bool:
        conn = self._conns.get(doc_id)
        return conn is not None and conn.live

    def forget_blobs(self, doc_id: str) -> None:
        """The server answered `missing_blob`: ask it again which blobs it lacks before the next frame goes."""
        conn = self._conns.get(doc_id)
        if conn is not None:
            conn.known = set()

    def reconnect(self, doc_id: str) -> None:
        """Close the socket and connect again at once (a desync: the next hello carries no last_seq)."""
        with self._mu:
            conn = self._conns.get(doc_id)
            loop = self._loop
        if conn is None or loop is None:
            return
        conn.at_once = True
        try:
            loop.call_soon_threadsafe(self._kick, conn)
        except RuntimeError:  # (stopped)
            pass

    # ----------------------------------------------------------------------------- on the loop's thread

    def _begin(self, conn: _Conn) -> None:
        if conn.stopped:
            return
        conn.ready, conn.wake = asyncio.Event(), asyncio.Event()
        conn.task = self._keep(asyncio.get_running_loop().create_task(self._run(conn), name=f"collab {conn.doc_id}"))

    def _keep(self, task: asyncio.Task) -> asyncio.Task:
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def _end(self, conn: _Conn) -> None:
        if conn.task is not None and not conn.task.done():
            conn.task.cancel()

    def _ready(self, conn: _Conn) -> None:
        if conn.ready is not None:
            conn.ready.set()

    def _kick(self, conn: _Conn) -> None:
        if conn.wake is not None:
            conn.wake.set()
        ws = conn.ws
        if ws is not None:
            self._keep(asyncio.get_running_loop().create_task(ws.close(1000, "reconnecting")))

    def backoff(self, attempt: int) -> float:
        """The wait before attempt `attempt` + 1 after failures (0.5 s doubling to 30 s, times the jitter)."""
        return min(self.max_delay, self.first_delay * (2 ** min(attempt, 30))) * self.jitter()

    async def _call(self, conn: _Conn, name: str, *args):
        """A client callback, in a worker thread (exceptions are logged, not raised)."""
        try:
            return await asyncio.to_thread(getattr(conn.client, name), *args)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - a failing callback must not stop the connection
            log.exception("collab: %s of %s failed", name, conn.doc_id)
            return None

    async def _run(self, conn: _Conn) -> None:
        attempt = 0
        quick = True  # (one reconnect at once is allowed until the next welcome)
        while not conn.stopped:
            try:
                code, reason, welcomed, error = await self._session(conn)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - anything unexpected: try again later, never give up silently
                log.warning("collab: the connection of %s failed: %s", conn.doc_id, type(exc).__name__)
                code, reason, welcomed, error = None, "the connection failed", False, None
            if conn.stopped:
                return
            if code == "signed_out":
                what = ("stop", "signed_out", "not signed in to the collaboration server")
            elif code == "fatal":
                what = ("stop", "error", reason)
            else:
                what = decide(code, error, conn.refused)
                conn.refused = conn.refused + 1 if code == 4429 and error == "too_many_connections" else 0
            if what[1] == "gone" and not await self._confirm_gone(conn):
                what = ("wait", None, None)  # (it may have moved to another region)
            if what[0] == "stop":
                log.warning("collaboration on %s stopped (%s)", conn.doc_id, code)
                conn.stopped = True
                with self._mu:
                    if self._conns.get(conn.doc_id) is conn:
                        del self._conns[conn.doc_id]
                await self._call(conn, "on_state", what[1], what[2])
                return
            if welcomed:
                attempt, quick = 0, True
            if (conn.at_once or what[0] == "now") and quick:
                conn.at_once, delay, quick = False, 0.0, False
            else:  # (a second "at once" before a welcome waits its turn: never a tight loop of whole welcomes)
                conn.at_once = False
                delay = self.backoff(attempt)
                attempt += 1
            await self._call(conn, "on_state", "offline", reason)
            if conn.stopped:
                return
            self.waits.append((conn.doc_id, delay))
            if delay > 0 and not conn.at_once:
                conn.wake.clear()
                try:
                    await asyncio.wait_for(conn.wake.wait(), delay)
                except TimeoutError:
                    pass
            if conn.at_once:
                conn.at_once = False

    async def _session(self, conn: _Conn):
        """One connection, from connecting to its end: (close code or None, a reason for the user, welcomed, the
        code of an `error` frame that came first)."""
        from websockets.asyncio.client import connect
        from websockets.exceptions import ConnectionClosed, InvalidHandshake, InvalidStatus

        client = conn.client
        token = await self._token(conn)
        if not token:
            return "signed_out", None, False, None
        if conn.stopped:
            return None, None, False, None
        from openswx.collab import regions
        home = await asyncio.to_thread(regions.of, client.server)
        if not await asyncio.to_thread(home.locate, conn.doc_id, token):
            return None, "could not reach the collaboration server", False, None
        address = await asyncio.to_thread(home.base_for,
                                          f"/api/documents/{urllib.parse.quote(conn.doc_id, safe='')}/ws")

        class Connect(connect):
            def process_redirect(self, exc):  # (the hello carries the token: only to an allowed address)
                to = super().process_redirect(exc)
                if isinstance(to, str) and not home.trusted("http" + to.removeprefix("ws")):
                    return exc
                return to

        await self._call(conn, "on_state", "connecting", None)
        hello_sent = False
        welcomed = False
        first = True
        error: str | None = None
        code: int | None = None
        reason = "could not reach the collaboration server"
        ws = None
        writer = pinger = None
        try:
            async with Connect(ws_url(address, conn.doc_id), open_timeout=self.open_timeout,
                               close_timeout=2, max_size=MAX_FRAME, logger=WS_LOG) as ws:
                conn.at_once = False  # (a reconnect asked for from here on is for this connection)
                hello = await self._call(conn, "hello", token, self.app)
                del token
                if hello is None or conn.stopped:
                    return None, None, False, None
                await ws.send(hello)
                hello_sent = True
                with conn.lock:
                    conn.out.clear()
                    conn.live = not conn.stopped
                    conn.ws = ws
                if conn.at_once:  # (asked for while the hello was made: _kick found no socket to close)
                    await ws.close(1000, "reconnecting")
                writer = self._keep(asyncio.get_running_loop().create_task(self._write(conn, ws)))
                pinger = self._keep(asyncio.get_running_loop().create_task(self._pings(conn, ws)))
                async for frame in ws:
                    if isinstance(frame, str):
                        continue  # (the server sends binary frames only)
                    if first:
                        first = False
                        kind, error = _peek(frame)
                        welcomed = kind == "welcome"
                    frame = await self._incoming(conn, frame)
                    if frame is None:
                        continue  # (the socket closed while its blobs were being fetched)
                    await self._call(conn, "on_frame", frame)
            code, reason = ws.close_code, ws.close_reason or "the connection closed"
        except _StopPart as exc:  # (leaving the block closed the socket)
            code, reason = "fatal", str(exc)
        except ConnectionClosed as exc:
            rcvd = exc.rcvd
            code = rcvd.code if rcvd is not None else None
            reason = (rcvd.reason if rcvd is not None else "") or "the connection was lost"
        except InvalidStatus as exc:
            reason = f"the collaboration server answered HTTP {exc.response.status_code}"
            log.info("collab: connecting %s: HTTP %s", conn.doc_id, exc.response.status_code)
        except (OSError, InvalidHandshake, TimeoutError) as exc:
            log.info("collab: connecting %s failed: %s", conn.doc_id, type(exc).__name__)
        finally:
            with conn.lock:
                conn.live = False
                conn.ws = None
                conn.out.clear()
            for task in (writer, pinger):
                if task is not None and not task.done():
                    task.cancel()
            if hello_sent and not conn.stopped:
                await self._call(conn, "on_disconnected")
        return code, reason, welcomed, error

    async def _confirm_gone(self, conn: _Conn) -> bool:
        """Before a part is given up as gone (its local copy then goes too): asked once over HTTP."""
        token = await self._token(conn)
        if not token:
            return False
        from openswx.collab import regions
        home = await asyncio.to_thread(regions.of, conn.client.server)
        return await asyncio.to_thread(home.confirm_gone, conn.doc_id, token)

    async def _token(self, conn: _Conn) -> str | None:
        try:
            return await asyncio.to_thread(self.token_fn, conn.client.server)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("collab: reading the token failed")
            return None

    async def _pings(self, conn: _Conn, ws) -> None:
        """A ping every `ping_every` seconds once welcomed (its own task: a long upload never holds it back)."""
        from websockets.exceptions import ConnectionClosed
        try:
            while True:
                await asyncio.sleep(self.ping_every)
                if getattr(conn.client, "welcomed", False):
                    await ws.send(self._ping_frame())
        except ConnectionClosed:
            pass  # (the reader sees the close)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - pings stop; the server drops a silent client and we reconnect
            log.warning("collab: pinging %s failed: %s", conn.doc_id, type(exc).__name__)

    async def _write(self, conn: _Conn, ws) -> None:
        """Send queued frames in order."""
        from websockets.exceptions import ConnectionClosed
        try:
            while True:
                await conn.ready.wait()
                conn.ready.clear()
                while True:
                    with conn.lock:
                        if not conn.out:
                            break
                        frame = conn.out.popleft()
                    frame = await self._outgoing(conn, frame)
                    if frame is None:
                        if self._dead(conn):
                            return  # (the socket closed while the frame's blobs were being uploaded)
                        continue  # (its blob was refused: the part is held, the frame dropped)
                    await ws.send(frame)
        except ConnectionClosed:
            pass  # (the reader sees the close)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - a writer that cannot go on: close, so the reader reconnects
            log.warning("collab: sending on %s failed: %s", conn.doc_id, type(exc).__name__)
            with conn.lock:
                conn.live = False
                conn.out.clear()
            await ws.close(1011, "the client could not send")

    def _ping_frame(self) -> bytes:
        if self._ping is None:
            from openswx_collab_core import encode_client
            self._ping = encode_client({"t": "ping"})
        return self._ping

    # ------------------------------------------------------------------------------------------------ blobs

    def http(self):
        if self._http is None:
            from openswx.collab.blobs import Http
            self._http = Http()
        return self._http

    @staticmethod
    def _dead(conn: _Conn) -> bool:
        """The document stopped, or its socket is no longer open (closed by either side, or closing)."""
        if conn.stopped or not conn.live:
            return True
        ws = conn.ws
        state = getattr(ws, "state", None)
        return ws is None or (state is not None and getattr(state, "name", "OPEN") != "OPEN")

    async def _transfer(self, conn: _Conn, kind: str | None, message: str | None = None) -> None:
        if kind is None and conn.transfer is None:
            return
        conn.transfer = kind
        if hasattr(conn.client, "on_transfer"):
            await self._call(conn, "on_transfer", kind, message)

    async def _route(self, conn: _Conn) -> tuple[str, str]:
        """(token, project id) for a blob route; TransferError while either is missing."""
        from openswx.collab.blobs import TransferError
        token = await self._token(conn)
        if not token:
            raise TransferError("not signed in to the collaboration server")
        project = conn.project_id or getattr(conn.client, "project_id", None)
        if not isinstance(project, str) or not project:
            raise TransferError("the project of this part is not known yet")
        return token, project

    async def _retrying(self, conn: _Conn, kind: str, work):
        """Run `work()` until it succeeds (True), the socket is gone (False) or the server refuses for good (the
        TransferError), waiting the back-off between tries and telling the client what holds the frame."""
        from openswx.collab.blobs import TransferError
        attempt = 0
        while not self._dead(conn):
            try:
                await work()
            except TransferError as exc:
                if exc.final:
                    log.warning("collab: %s for %s refused: %s", kind, conn.doc_id, exc)
                    await self._transfer(conn, None)
                    return exc
                log.info("collab: %s for %s failed (%s); trying again", kind, conn.doc_id, exc)
                await self._transfer(conn, kind, str(exc))
                await self._nap(conn, self.backoff(attempt))
                attempt += 1
                continue
            await self._transfer(conn, None)
            return True
        return False

    async def _nap(self, conn: _Conn, delay: float) -> None:
        """Wait `delay` seconds, or less once the socket is no longer open."""
        end = asyncio.get_running_loop().time() + delay
        while not self._dead(conn):
            left = end - asyncio.get_running_loop().time()
            if left <= 0:
                return
            await asyncio.sleep(min(left, 0.05))

    async def _outgoing(self, conn: _Conn, frame: bytes) -> bytes | None:
        """Before a frame is sent: upload the blobs it names that the server does not have yet (only blobs held here:
        bytes that only look like a reference name nothing here). None: the socket went meanwhile."""
        from openswx.collab.blobs import frame_refs
        blobs = getattr(conn.client, "blobs", None)
        if blobs is None:
            return frame
        shas = [s for s in frame_refs(frame) if s not in conn.known]
        if not shas:
            return frame
        absent = set(await asyncio.to_thread(blobs.missing, shas))
        here = [s for s in shas if s not in absent]
        if not here:
            return frame
        client = conn.client

        async def upload():
            token, project = await self._route(conn)
            lacking = set(await self.http().missing(client.server, token, project, here))
            for sha in here:
                if sha not in lacking:
                    continue
                data = await asyncio.to_thread(blobs.get, sha)
                if data is None:  # (gone since: the server will answer missing_blob)
                    log.warning("collab: a blob of %s is no longer on this computer", conn.doc_id)
                    continue
                await self.http().put(client.server, token, project, sha, data)
            conn.known.update(here)

        got = await self._retrying(conn, "uploading", upload)
        if got is True:
            return frame
        if got is False:
            return None
        # refused for good (too large, no access): the part is held; this frame and those queued behind it go
        with conn.lock:
            conn.out.clear()
        if hasattr(client, "on_held"):
            await self._call(conn, "on_held", str(got))
        with conn.lock:  # (queued while the client was being told)
            conn.out.clear()
        return None

    async def _incoming(self, conn: _Conn, frame: bytes) -> bytes | None:
        """Before a frame reaches the client: fetch the blobs it refers to that are not here, and (a cloud assembly)
        the states its changes pin that are not here (never for a welcome's whole content: that goes to the client at
        once, which resolves its tree itself, with progress). None: the socket went meanwhile."""
        frame = await self._incoming_blobs(conn, frame)
        prefetch = getattr(conn.client, "prefetch_states", None)
        if frame is None or prefetch is None or b"ref" not in frame:
            return frame  # (a part's frames are not decoded for this)
        from openswx_collab_core import decode_server
        try:
            m = await asyncio.to_thread(decode_server, frame)
        except ValueError:
            return frame  # (the client logs a frame that is not a server message)
        if m.get("t") == "welcome" and not m.get("changes"):
            return frame  # (its content: the client resolves the tree off the lock, with progress)

        async def fetch():
            await asyncio.to_thread(prefetch, m)

        got = await self._retrying(conn, "downloading", fetch)
        if got is False:
            return None
        return frame  # (fetched, or refused for good: the applier shows a placeholder for what is missing)

    async def _incoming_blobs(self, conn: _Conn, frame: bytes) -> bytes | None:
        """The blobs of a frame (see `_incoming`; the frame is decoded first, so only real references are fetched)."""
        from openswx.collab.blobs import download_limit, frame_refs, ref_lengths
        blobs = getattr(conn.client, "blobs", None)
        if blobs is None:
            return frame
        seen = frame_refs(frame)
        if seen and hasattr(blobs, "touch"):  # (here already: not collected before the client has the frame)
            blobs.touch(seen)
        if not seen or not await asyncio.to_thread(blobs.missing, seen):
            return frame
        from openswx_collab_core import decode_server
        try:
            m = await asyncio.to_thread(decode_server, frame)
        except ValueError:
            return frame  # (the client logs a frame that is not a server message)
        if m.get("t") == "welcome" and isinstance(m.get("project_id"), str) and m["project_id"]:
            conn.project_id = m["project_id"]
        lengths = ref_lengths(m)
        need = sorted(await asyncio.to_thread(blobs.missing, lengths))
        if not need:
            return frame
        client = conn.client

        async def fetch():
            token, project = await self._route(conn)
            for sha in list(need):
                data = await self.http().get(client.server, token, project, sha, download_limit(lengths[sha]))
                await asyncio.to_thread(blobs.put, sha, data)
                conn.known.add(sha)
                need.remove(sha)

        got = await self._retrying(conn, "downloading", fetch)
        if got is True:
            return frame
        if got is False:
            return None
        raise _StopPart(f"an imported body of this part cannot be downloaded ({got}); open the part again to try "
                        f"again")
