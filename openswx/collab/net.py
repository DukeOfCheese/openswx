"""The network thread: one asyncio loop, in one daemon thread, holding the WebSocket of every open cloud part.

It is the `Network` of doc.py. Per document a task connects to `<server>/api/documents/<id>/ws`, sends the
client's `hello` first (made by the engine, under the client's own lock, with a token read fresh for each
connection), hands every frame that arrives to `client.on_frame` (which only queues it, or handles a soft
frame), sends what `send` is given, pings every 15 s once welcomed, and connects again when the socket drops.

What it never does: call the engine (only the client's `hello`, `on_frame`, `on_disconnected` and `on_state`),
take `APP.lock`, keep frames across a drop (`send` drops a frame while the document has no socket: after the
next welcome the engine resends every change not yet answered, so a queued copy would go twice), or log a
token or a frame.

Reconnecting: back-off from 0.5 s, doubling to 30 s, with jitter; back to the start after a connection that was
welcomed. `reconnect` (a desync) and the close codes 4403 and 4410 connect again at once (once; a second one in a
row waits). The codes it stops on are in STOP; every other close, and any network failure, reconnects.

The client's callbacks run in worker threads (`asyncio.to_thread`), one at a time per document and in order, so a
client lock held elsewhere never stalls the other documents' sockets, and a callback may call `detach` (a client
that closes because its document is gone does): `detach` only marks the document and schedules its task's end.

Blobs (Task 7b) plug in at `_outgoing` (upload the blobs a frame names that the server lacks, before it is sent)
and `_incoming` (fetch the blobs a frame refers to that are not here, before the client gets it).
"""

from __future__ import annotations

import asyncio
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

# close code -> (the state the client is told, what the user reads); the network stops on these
STOP = {
    4401: ("signed_out", "you were signed out of the collaboration server; sign in again"),
    4404: ("gone", "this cloud part was deleted, or you no longer have access to it"),
    4426: ("server_too_old", "the collaboration server is too old for this openswx"),
    4409: ("replaced", "another connection of this openswx took the part over"),
}
AT_ONCE = frozenset({4403, 4410})  # (your role changed; the document was reloaded: connect again at once)


def default_token(server: str) -> str | None:
    """The saved session token (auth.py)."""
    from openswx.collab import auth
    return auth.token()


def ws_url(server: str, doc_id: str) -> str:
    base = server.rstrip("/")
    if base.startswith("https://"):
        base = "wss://" + base[len("https://"):]
    elif base.startswith("http://"):
        base = "ws://" + base[len("http://"):]
    return f"{base}/api/documents/{urllib.parse.quote(doc_id, safe='')}/ws"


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


class Network:
    """The app's network (doc.Network): `start`, `stop`, `attach`, `detach`, `send`, `online`, `reconnect`.

    token_fn(server) -> token or None (None: signed out); read fresh on each connection, never logged.
    first_delay / max_delay / jitter() (a factor, 0.5..1 by default) set the back-off; ping_every the pings."""

    def __init__(self, token_fn: Callable[[str], str | None] | None = None, app: str = "openswx",
                 first_delay: float = FIRST_DELAY, max_delay: float = MAX_DELAY,
                 jitter: Callable[[], float] | None = None, ping_every: float = PING_EVERY,
                 open_timeout: float = OPEN_TIMEOUT):
        self.token_fn = token_fn or default_token
        self.app = app
        self.first_delay, self.max_delay = first_delay, max_delay
        self.jitter = jitter or (lambda: random.uniform(0.5, 1.0))
        self.ping_every = ping_every
        self.open_timeout = open_timeout
        self.waits: collections.deque[tuple[str, float]] = collections.deque(maxlen=200)  # (doc id, delay): diagnostics
        self._conns: dict[str, _Conn] = {}
        self._mu = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._ping: bytes | None = None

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
            tasks = [c.task for c in conns if c.task is not None and not c.task.done()]
            for t in tasks:
                t.cancel()
            if tasks:
                await asyncio.wait(tasks, timeout=timeout)
            loop.stop()

        if thread is not None and thread is threading.current_thread():
            loop.create_task(end())
            return
        asyncio.run_coroutine_threadsafe(end(), loop)
        if thread is not None:
            thread.join(timeout)
        if not loop.is_running():
            loop.close()

    # ------------------------------------------------------------------------------ what doc.DocClient calls

    def attach(self, client) -> None:
        """Start connecting `client.doc_id` at `client.server` (does not block)."""
        self.start()
        self.detach(client.doc_id)
        conn = _Conn(client)
        with self._mu:
            self._conns[conn.doc_id] = conn
            loop = self._loop
        loop.call_soon_threadsafe(self._begin, conn)

    def detach(self, doc_id: str) -> None:
        """Stop the document: close its socket and forget it. Never blocks, so it is safe from inside one of the
        client's callbacks (they run on worker threads) and from the loop's own thread."""
        with self._mu:
            conn = self._conns.pop(doc_id, None)
            loop = self._loop
        if conn is None:
            return
        conn.stopped = True
        with conn.lock:
            conn.live = False
            conn.out.clear()
        if loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(self._end, conn)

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
        loop.call_soon_threadsafe(self._ready, conn)

    def online(self, doc_id: str) -> bool:
        conn = self._conns.get(doc_id)
        return conn is not None and conn.live

    def reconnect(self, doc_id: str) -> None:
        """Close the socket and connect again at once (a desync: the next hello carries no last_seq)."""
        with self._mu:
            conn = self._conns.get(doc_id)
            loop = self._loop
        if conn is None or loop is None:
            return
        conn.at_once = True
        loop.call_soon_threadsafe(self._kick, conn)

    # ----------------------------------------------------------------------------- on the loop's thread

    def _begin(self, conn: _Conn) -> None:
        if conn.stopped:
            return
        conn.ready, conn.wake = asyncio.Event(), asyncio.Event()
        conn.task = asyncio.get_running_loop().create_task(self._run(conn), name=f"collab {conn.doc_id}")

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
            asyncio.get_running_loop().create_task(ws.close(1000, "reconnecting"))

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
            code, reason, welcomed = await self._session(conn)
            if conn.stopped:
                return
            if code in STOP:
                state, text = STOP[code]
                log.warning("collaboration on %s stopped (close %s)", conn.doc_id, code)
                conn.stopped = True
                with self._mu:
                    if self._conns.get(conn.doc_id) is conn:
                        del self._conns[conn.doc_id]
                await self._call(conn, "on_state", state, text)
                return
            if code == "signed_out":
                conn.stopped = True
                with self._mu:
                    if self._conns.get(conn.doc_id) is conn:
                        del self._conns[conn.doc_id]
                await self._call(conn, "on_state", "signed_out", "not signed in to the collaboration server")
                return
            if welcomed:
                attempt, quick = 0, True
            if conn.at_once:
                conn.at_once, delay = False, 0.0
            elif code in AT_ONCE and quick:
                delay, quick = 0.0, False
            else:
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
        """One connection, from connecting to its end: (close code or None, a reason for the user, welcomed)."""
        from websockets.asyncio.client import connect
        from websockets.exceptions import ConnectionClosed, InvalidHandshake, InvalidStatus

        client = conn.client
        token = await self._token(conn)
        if not token:
            return "signed_out", None, False
        if conn.stopped:
            return None, None, False
        await self._call(conn, "on_state", "connecting", None)
        hello_sent = False
        welcomed = False
        code: int | None = None
        reason = "could not reach the collaboration server"
        ws = None
        writer = None
        try:
            async with connect(ws_url(client.server, conn.doc_id), open_timeout=self.open_timeout,
                               close_timeout=2, max_size=MAX_FRAME, logger=WS_LOG) as ws:
                conn.at_once = False  # (a reconnect asked for from here on is for this connection)
                hello = await self._call(conn, "hello", token, self.app)
                del token
                if hello is None or conn.stopped:
                    return None, None, False
                await ws.send(hello)
                hello_sent = True
                with conn.lock:
                    conn.out.clear()
                    conn.live = not conn.stopped
                    conn.ws = ws
                if conn.at_once:  # (asked for while the hello was made: _kick found no socket to close)
                    await ws.close(1000, "reconnecting")
                writer = asyncio.get_running_loop().create_task(self._write(conn, ws))
                async for frame in ws:
                    if isinstance(frame, str):
                        continue  # (the server sends binary frames only)
                    frame = await self._incoming(conn, frame)
                    await self._call(conn, "on_frame", frame)
                    welcomed = welcomed or bool(getattr(client, "welcomed", False))
            code, reason = ws.close_code, ws.close_reason or "the connection closed"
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
            if writer is not None:
                writer.cancel()
            if hello_sent:
                welcomed = welcomed or bool(getattr(client, "welcomed", False))
                if not conn.stopped:
                    await self._call(conn, "on_disconnected")
        return code, reason, welcomed

    async def _token(self, conn: _Conn) -> str | None:
        try:
            return await asyncio.to_thread(self.token_fn, conn.client.server)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("collab: reading the token failed")
            return None

    async def _write(self, conn: _Conn, ws) -> None:
        """Send queued frames in order; a ping every `ping_every` seconds once welcomed."""
        from websockets.exceptions import ConnectionClosed
        try:
            while True:
                try:
                    await asyncio.wait_for(conn.ready.wait(), self.ping_every)
                except TimeoutError:
                    if getattr(conn.client, "welcomed", False):
                        await ws.send(self._ping_frame())
                    continue
                conn.ready.clear()
                while True:
                    with conn.lock:
                        if not conn.out:
                            break
                        frame = conn.out.popleft()
                    frame = await self._outgoing(conn, frame)
                    await ws.send(frame)
        except ConnectionClosed:
            pass  # (the reader sees the close)

    def _ping_frame(self) -> bytes:
        if self._ping is None:
            from openswx_collab_core import encode_client
            self._ping = encode_client({"t": "ping"})
        return self._ping

    # --------------------------------------------------------------------------- blobs (Task 7b) plug in here

    async def _outgoing(self, conn: _Conn, frame: bytes) -> bytes:
        """Before a frame is sent: upload the blobs it names that the server does not have yet. Not done yet
        (Task 7b): the frame goes as it is."""
        return frame

    async def _incoming(self, conn: _Conn, frame: bytes) -> bytes:
        """Before a frame reaches the client: fetch the blobs it refers to that are not here yet. Not done yet
        (Task 7b): the frame goes as it is."""
        return frame
