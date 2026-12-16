"""Tests: the network thread (openswx/collab/net.py) against a local WebSocket server.

The server runs in its own thread and loop and speaks frames as the collaboration server does (MessagePack maps;
the client's frames decoded with msgpack, its own built with msgpack). Most tests drive the network with a small
fake client (the doc.DocClient callbacks: hello, on_frame, on_disconnected, on_state); the last ones open a real
cloud part (doc.DocClient with the real engine) on the real network.
"""
import asyncio
import logging
import threading
import time

import pytest

pytest.importorskip("openswx_collab_core")
pytest.importorskip("websockets")
msgpack = pytest.importorskip("msgpack")

from http import HTTPStatus  # noqa: E402

from websockets.asyncio.server import serve  # noqa: E402

from openswx import session as S  # noqa: E402
from openswx.collab import doc as D  # noqa: E402
from openswx.collab import ids  # noqa: E402
from openswx.collab import net as N  # noqa: E402

TOKEN = "s3cret-t0ken-value"


def wait_for(cond, timeout=5.0, what="the condition"):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return
        time.sleep(0.01)
    raise AssertionError(f"timed out waiting for {what}")


# ------------------------------------------------------------------------------------------ the test server


class Server:
    """A WebSocket server on 127.0.0.1. Each connection is recorded (`conns`: its path, hello and frames); what it
    does after the hello is `script(n, conn)` (an async function of the connection's index; by default it keeps
    the socket open). The test acts on connection n with `send(n, frame)` and `close(n, code)`."""

    def __init__(self):
        self.conns: list[dict] = []
        self.script = None
        self.refuse = 0  # (upgrades still to answer 503)
        self.refused = 0
        self.loop = asyncio.new_event_loop()
        self._ready = threading.Event()
        self._stop = None
        self.thread = threading.Thread(target=self._main, daemon=True)
        self.thread.start()
        assert self._ready.wait(5)

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}"

    def _main(self):
        asyncio.set_event_loop(self.loop)
        self.loop.run_until_complete(self._serve())

    async def _serve(self):
        self._stop = asyncio.Event()
        async with serve(self._handler, "127.0.0.1", 0, process_request=self._request) as srv:
            self.port = srv.sockets[0].getsockname()[1]
            self._ready.set()
            await self._stop.wait()

    def _request(self, connection, request):
        if self.refuse > 0:
            self.refuse -= 1
            self.refused += 1
            return connection.respond(HTTPStatus.SERVICE_UNAVAILABLE, "full")
        return None

    async def _handler(self, ws):
        conn = {"path": ws.request.path, "ws": ws, "hello": None, "frames": [], "closed": None}
        n = len(self.conns)
        self.conns.append(conn)
        try:
            conn["hello"] = msgpack.unpackb(await ws.recv())
            if self.script is not None:
                await self.script(n, conn)
            async for frame in ws:
                conn["frames"].append(msgpack.unpackb(frame))
        except Exception:  # noqa: BLE001 - the client went
            pass
        finally:
            conn["closed"] = ws.close_code if ws.close_code is not None else True

    def send(self, n, frame):
        asyncio.run_coroutine_threadsafe(self.conns[n]["ws"].send(frame), self.loop).result(5)

    def close(self, n, code, reason=""):
        asyncio.run_coroutine_threadsafe(self.conns[n]["ws"].close(code, reason), self.loop).result(5)

    def frames(self, n, t=None):
        return [f for f in self.conns[n]["frames"] if t is None or f["t"] == t]

    def shutdown(self):
        self.loop.call_soon_threadsafe(self._stop.set)
        self.thread.join(5)


def welcome(seq=0, **extra):
    m = {"t": "welcome", "seq": seq, "project_id": "p1", "role": "editor", "read_only": False,
         "you": {"client_id": "u1.abcdefgh", "user_id": "u1", "name": "Me", "colour": "#000000"},
         "peers": [], "locks": [], "broken": {}, "changes": []}
    m.update(extra)
    return msgpack.packb(m)


class FakeClient:
    """The doc.DocClient callbacks the network uses, recorded."""

    def __init__(self, server, doc_id="doc1", net=None):
        self.server, self.doc_id, self.net = server, doc_id, net
        self.welcomed = False
        self.hellos = 0
        self.frames: list[dict] = []
        self.disconnects = 0
        self.states: list[tuple[str, str | None]] = []
        self.threads: set[str] = set()
        self.track = True  # (welcomed follows the welcome frame)

    def hello(self, token, app):
        self.threads.add(threading.current_thread().name)
        self.hellos += 1
        return msgpack.packb({"t": "hello", "protocol": 2, "token": token, "client_id": "abcdefgh",
                              "format_version": 1, "app": app, "n": self.hellos})

    def on_frame(self, frame):
        m = msgpack.unpackb(frame)
        self.frames.append(m)
        if m["t"] == "welcome" and self.track:
            self.welcomed = True

    def on_disconnected(self):
        self.disconnects += 1
        self.welcomed = False

    def on_state(self, state, message=None):
        self.states.append((state, message))
        if state == "gone" and self.net is not None:
            self.net.detach(self.doc_id)  # (as DocClient._gone -> close does, from inside the callback)


@pytest.fixture
def server():
    s = Server()
    yield s
    s.shutdown()


@pytest.fixture
def make_net():
    nets = []

    def make(**kw):
        kw.setdefault("token_fn", lambda server: TOKEN)
        kw.setdefault("app", "openswx-test")
        kw.setdefault("first_delay", 0.01)
        kw.setdefault("max_delay", 0.08)
        kw.setdefault("jitter", lambda: 1.0)
        n = N.Network(**kw)
        nets.append(n)
        return n

    yield make
    for n in nets:
        n.stop()


def connected(server, n, client=None):
    wait_for(lambda: len(server.conns) > n and server.conns[n]["hello"] is not None, what=f"hello {n}")
    if client is not None:
        wait_for(lambda: client.hellos > n, what="the client's hello")
    return server.conns[n]


# ------------------------------------------------------------------------------------------------- tests


def test_connects_sends_the_clients_hello_first_and_hands_frames_over(server, make_net):
    net = make_net()
    c = FakeClient(server.url)
    net.attach(c)
    conn = connected(server, 0, c)
    assert conn["path"] == "/api/documents/doc1/ws"
    assert conn["hello"]["t"] == "hello" and conn["hello"]["token"] == TOKEN and conn["hello"]["app"] == "openswx-test"
    assert ("connecting", None) in c.states
    wait_for(lambda: net.online("doc1"), what="online")
    server.send(0, welcome(3))
    wait_for(lambda: c.welcomed, what="the welcome")
    assert c.frames[0]["seq"] == 3
    assert "openswx-collab-net" not in c.threads  # (callbacks run off the loop's thread)
    for i in range(5):  # (what the engine hands over after the welcome: its resends, then new changes)
        net.send("doc1", msgpack.packb({"t": "change", "change_id": f"c{i}"}))
    wait_for(lambda: len(server.frames(0, "change")) == 5, what="five changes")
    assert [f["change_id"] for f in server.frames(0, "change")] == [f"c{i}" for i in range(5)]


def test_frames_sent_without_a_socket_are_dropped_the_engine_resends_them(server, make_net):
    net = make_net(first_delay=30.0, max_delay=30.0)  # (the reconnect waits until the test asks for it)
    c = FakeClient(server.url)
    net.send("doc1", b"\x81\xa1t\xa4ping")  # (not attached: nothing happens)
    net.attach(c)
    connected(server, 0, c)
    server.send(0, welcome(0))
    wait_for(lambda: c.welcomed)
    server.close(0, 1011)
    wait_for(lambda: c.disconnects == 1 and len(net.waits) == 1, what="the drop")
    assert not net.online("doc1")
    net.send("doc1", msgpack.packb({"t": "change", "change_id": "while-offline"}))  # (no socket: dropped)
    net.reconnect("doc1")
    connected(server, 1, c)
    server.send(1, welcome(0))
    wait_for(lambda: c.welcomed)
    for cid in ("a", "b", "c"):  # (the welcome's resends, as the doc client sends them)
        net.send("doc1", msgpack.packb({"t": "change", "change_id": cid}))
    wait_for(lambda: len(server.frames(1, "change")) >= 3)
    ids_ = [f["change_id"] for f in server.frames(1, "change")]
    assert ids_ == ["a", "b", "c"]  # (nothing queued from before the welcome: no change goes twice)


def test_reconnects_after_the_server_drops_the_socket(server, make_net):
    net = make_net()
    c = FakeClient(server.url)
    net.attach(c)
    connected(server, 0, c)
    server.send(0, welcome(0))
    wait_for(lambda: c.welcomed)
    server.close(0, 1011, "boom")
    conn = connected(server, 1, c)
    assert c.disconnects == 1 and conn["hello"]["n"] == 2
    assert any(s == "offline" for s, _ in c.states)
    wait_for(lambda: net.online("doc1"))


def test_back_off_doubles_to_the_cap_and_starts_again_after_a_welcome(server, make_net):
    net = make_net()

    async def refuse(n, conn):
        if n < 6:
            await conn["ws"].close(1011)

    server.script = refuse
    c = FakeClient(server.url)
    c.track = False  # (the client never says it was welcomed: the network sees the welcome frame itself)
    net.attach(c)
    connected(server, 6, c)
    delays = [d for _, d in net.waits]
    assert delays[:6] == [0.01, 0.02, 0.04, 0.08, 0.08, 0.08]
    server.send(6, welcome(0))
    wait_for(lambda: c.frames, what="the welcome")
    assert not c.welcomed
    server.close(6, 1011)
    connected(server, 7, c)
    assert [d for _, d in net.waits][6] == 0.01  # (a welcomed connection starts the back-off again)


def test_default_back_off_is_half_a_second_doubling_to_thirty_with_jitter():
    net = N.Network(jitter=lambda: 1.0)
    assert [net.backoff(i) for i in range(8)] == [0.5, 1, 2, 4, 8, 16, 30, 30]
    jittered = N.Network()
    assert all(0.25 <= jittered.backoff(0) <= 0.5 for _ in range(50))
    assert all(15 <= jittered.backoff(20) <= 30 for _ in range(50))


@pytest.mark.parametrize("code,state", [(4426, "server_too_old"), (4401, "signed_out"), (4409, "replaced"),
                                        (4404, "gone"), (4400, "error"), (1002, "error"), (1008, "error"),
                                        (1009, "error")])
def test_stop_codes_stop_and_tell_the_client(server, make_net, code, state):
    net = make_net()
    c = FakeClient(server.url, net=net)

    async def stop(n, conn):
        await conn["ws"].send(msgpack.packb({"t": "error", "code": "x", "message": "x"}))
        await conn["ws"].close(code)

    server.script = stop
    net.attach(c)
    wait_for(lambda: c.states and c.states[-1][0] == state, what=state)
    time.sleep(0.2)
    assert len(server.conns) == 1  # (no reconnect)
    assert not net.online("doc1")
    assert c.frames[0]["t"] == "error"  # (the error frame still reached the client)
    if code == 4426:
        assert "too old" in c.states[-1][1]


@pytest.mark.parametrize("code", [4429, 4408, 1001, 1011, 1000])
def test_other_codes_reconnect_with_back_off(server, make_net, code):
    net = make_net()

    async def once(n, conn):
        if n == 0:
            await conn["ws"].close(code)

    server.script = once
    c = FakeClient(server.url)
    net.attach(c)
    connected(server, 1, c)
    assert [d for _, d in net.waits] == [0.01]


@pytest.mark.parametrize("code", [4410, 4403])
def test_moved_and_role_changed_reconnect_at_once(server, make_net, code):
    net = make_net()

    async def twice(n, conn):
        if n < 2:
            await conn["ws"].close(code)

    server.script = twice
    c = FakeClient(server.url)
    net.attach(c)
    connected(server, 2, c)
    assert [d for _, d in net.waits] == [0.0, 0.01]  # (at once, but not twice in a row)


def test_reconnect_closes_and_connects_at_once(server, make_net):
    net = make_net(first_delay=5.0, max_delay=5.0)
    c = FakeClient(server.url)
    net.attach(c)
    connected(server, 0, c)
    server.send(0, welcome(0))
    wait_for(lambda: c.welcomed)
    t0 = time.monotonic()
    net.reconnect("doc1")
    connected(server, 1, c)
    assert time.monotonic() - t0 < 2.0
    assert c.disconnects == 1 and [d for _, d in net.waits] == [0.0]
    wait_for(lambda: server.conns[0]["closed"] is not None)


def test_a_second_reconnect_before_a_welcome_waits_its_turn(server, make_net):
    """A desync asks for a reconnect at once; another before the next welcome (the server's whole document did
    not fit either) goes with back-off: never a tight loop of whole welcomes."""
    net = make_net()
    c = FakeClient(server.url)
    net.attach(c)
    connected(server, 0, c)
    server.send(0, welcome(0))
    wait_for(lambda: c.welcomed)
    net.reconnect("doc1")
    connected(server, 1, c)  # (no welcome on this one)
    net.reconnect("doc1")
    connected(server, 2, c)
    assert [d for _, d in net.waits] == [0.0, 0.01]
    server.send(2, welcome(0))
    wait_for(lambda: c.welcomed)
    net.reconnect("doc1")  # (welcomed again: the next one goes at once)
    connected(server, 3, c)
    assert [d for _, d in net.waits] == [0.0, 0.01, 0.0]


def test_detach_closes_the_socket_and_stops(server, make_net):
    net = make_net()
    c = FakeClient(server.url)
    net.attach(c)
    connected(server, 0, c)
    net.detach("doc1")
    wait_for(lambda: server.conns[0]["closed"] is not None, what="the close")
    time.sleep(0.2)
    assert len(server.conns) == 1 and not net.online("doc1")
    net.send("doc1", b"x")  # (nothing to send it on: dropped)


def test_a_late_detach_of_a_replaced_client_keeps_the_new_connection(server, make_net):
    net = make_net()
    old, new = FakeClient(server.url), FakeClient(server.url)
    net.attach(old)
    connected(server, 0, old)
    net.attach(new)  # (the same document id: the old connection is replaced)
    connected(server, 1)
    net.detach("doc1", old)  # (the old client's close, late)
    time.sleep(0.1)
    assert server.conns[1]["closed"] is None
    server.send(1, welcome(0))
    wait_for(lambda: new.welcomed, what="the new client's welcome")
    net.send("doc1", msgpack.packb({"t": "ping"}))
    wait_for(lambda: server.frames(1, "ping"), what="the new socket's frame")
    net.detach("doc1", new)
    wait_for(lambda: server.conns[1]["closed"] is not None, what="the close")
    assert not net.online("doc1")


def test_detach_from_inside_a_callback_does_not_deadlock(server, make_net):
    net = make_net()

    class Closing(FakeClient):
        def on_frame(self, frame):
            super().on_frame(frame)
            net.detach(self.doc_id)  # (a client closing while handling a frame)

    c = Closing(server.url)
    net.attach(c)
    connected(server, 0, c)
    server.send(0, welcome(0))
    wait_for(lambda: server.conns[0]["closed"] is not None, what="the close")
    other = FakeClient(server.url, doc_id="doc2")
    net.attach(other)  # (the loop still serves the other documents)
    connected(server, 1)
    wait_for(lambda: other.hellos == 1)


def test_the_token_is_read_for_each_connection_and_never_logged(server, make_net, caplog):
    caplog.set_level(logging.DEBUG)
    tokens = iter(["tok-one-secret", "tok-two-secret"])
    net = make_net(token_fn=lambda srv: next(tokens))
    c = FakeClient(server.url)
    net.attach(c)
    assert connected(server, 0, c)["hello"]["token"] == "tok-one-secret"
    server.close(0, 1011)
    assert connected(server, 1, c)["hello"]["token"] == "tok-two-secret"
    assert "secret" not in caplog.text


def test_no_token_means_signed_out(server, make_net):
    net = make_net(token_fn=lambda srv: None)
    c = FakeClient(server.url)
    net.attach(c)
    wait_for(lambda: c.states and c.states[-1][0] == "signed_out")
    assert server.conns == []


def test_pings_once_welcomed(server, make_net):
    net = make_net(ping_every=0.05)
    c = FakeClient(server.url)
    net.attach(c)
    connected(server, 0, c)
    time.sleep(0.2)
    assert server.frames(0, "ping") == []  # (not before the welcome)
    server.send(0, welcome(0))
    wait_for(lambda: len(server.frames(0, "ping")) >= 2, what="pings")


def test_a_server_that_refuses_the_upgrade_is_tried_again_with_back_off(server, make_net):
    server.refuse = 3
    net = make_net()
    c = FakeClient(server.url)
    net.attach(c)
    connected(server, 0, c)
    assert server.refused == 3
    assert [d for _, d in net.waits] == [0.01, 0.02, 0.04]
    assert c.hellos == 1 and c.disconnects == 0


# ------------------------------------------------------------------------- a real cloud part on the network


@pytest.fixture
def signed_in(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENSWX_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("OPENSWX_DOCUMENTS", str(tmp_path / "docs"))
    ids._forget()
    yield
    for c in list(D.CLIENTS.values()):
        c.close()
    ids._forget()


def _me(url):
    return f"u1.{ids.installation(url).client_id}"


def _welcome_for(url, seq):
    return welcome(seq, you={"client_id": _me(url), "user_id": "u1", "name": "Me", "colour": "#000000"})


def test_a_cloud_part_resends_its_unanswered_changes_after_the_welcome_in_order(server, make_net, signed_in):
    ids.set_user("u1", server.url)
    net = make_net()
    S.new_part()
    sk = S.create_sketch("Top")["sketch"]
    S.sketch_rectangle(sk, [0, 0], [50, 30])
    S.extrude(sk, depth=10)
    doc = S.APP.doc
    D.DocClient.open(server.url, "doc1", {"name": "Block", "project_id": "p1", "role": "editor"}, network=net,
                     doc=doc, content=D.plain(doc.to_dict()), seq=0)
    c = D.client_for(doc)
    first = connected(server, 0)
    assert first["hello"]["token"] == TOKEN
    server.send(0, _welcome_for(server.url, 0))
    wait_for(lambda: c.welcomed and c.status()["online"], what="online")
    S.edit_feature("Boss-Extrude1", {"depth": 20})
    wait_for(lambda: len(server.frames(0, "change")) == 1, what="the first change")
    sent = server.frames(0, "change")[0]["change_id"]

    gate = threading.Event()

    async def hold(n, conn):
        while not gate.is_set():  # (the welcome waits until the test has made its offline edits)
            await asyncio.sleep(0.01)
        await conn["ws"].send(_welcome_for(server.url, 0))

    server.script = hold
    server.close(0, 1011)
    connected(server, 1)
    wait_for(lambda: not c.welcomed and c.gen >= 1, what="the drop")
    S.edit_feature("Boss-Extrude1", {"depth": 30})
    S.edit_feature("Boss-Extrude1", {"depth": 40})
    assert server.frames(1, "change") == []
    gate.set()
    wait_for(lambda: len(server.frames(1, "change")) >= 3, what="three resends")
    changes = server.frames(1, "change")
    assert len(changes) == 3 and changes[0]["change_id"] == sent  # (the unanswered one, with its id)
    assert len({m["change_id"] for m in changes}) == 3
    depths = [next(op["value"] for op in m["ops"] if op["path"][-1] == "depth") for m in changes]
    assert depths == [20, 30, 40]
    assert server.frames(0, "change")[0]["change_id"] == sent and len(server.frames(0, "change")) == 1


def test_what_each_close_means():
    for code in (4400, 1002, 1008):
        assert N.decide(code) == ("stop", "error", f"protocol error (close {code}); update openswx")
    assert N.decide(1009)[:2] == ("stop", "error") and "too large" in N.decide(1009)[2]
    for refused in range(N.TOO_MANY_RETRIES):  # (the account's cap: a few retries with back-off, then stop)
        assert N.decide(4429, "too_many_connections", refused) == ("wait", None, None)
    stop = N.decide(4429, "too_many_connections", N.TOO_MANY_RETRIES)
    assert stop[:2] == ("stop", "error") and "reconnecting will not help" in stop[2]
    assert N.decide(4429, "server_full") == ("wait", None, None)
    assert N.decide(4429) == ("wait", None, None)
    for code in (4408, 1001, 1011, 1000, 4999, None):
        assert N.decide(code) == ("wait", None, None)
    assert N.decide(4410) == N.decide(4403) == ("now", None, None)
    assert N.decide(4426) == ("stop", *N.STOP[4426])


@pytest.mark.parametrize("error,stops", [("too_many_connections", True), ("server_full", False)])
def test_4429_stops_only_for_the_accounts_own_cap_after_three_retries(server, make_net, error, stops):
    net = make_net()

    async def full(n, conn):
        if n <= N.TOO_MANY_RETRIES:
            await conn["ws"].send(msgpack.packb({"t": "error", "code": error, "message": "full"}))
            await conn["ws"].close(4429)

    server.script = full
    c = FakeClient(server.url)
    net.attach(c)
    if stops:
        wait_for(lambda: c.states and c.states[-1][0] == "error", what="the stop")
        assert "reconnecting will not help" in c.states[-1][1]
        time.sleep(0.2)
        assert len(server.conns) == 1 + N.TOO_MANY_RETRIES  # (the first attempt and three retries)
        assert [d for _, d in net.waits] == [0.01, 0.02, 0.04]  # (with back-off)
    else:
        connected(server, N.TOO_MANY_RETRIES + 1, c)
        time.sleep(0.1)
        assert not any(s == "error" for s, _ in c.states)


def test_too_many_connections_counts_only_refusals_in_a_row(server, make_net):
    net = make_net()

    async def script(n, conn):
        if n in (0, 1, 3, 4, 5):  # (a welcome at 2 starts the count again)
            await conn["ws"].send(msgpack.packb({"t": "error", "code": "too_many_connections", "message": "full"}))
            await conn["ws"].close(4429)
        elif n == 2:
            await conn["ws"].send(welcome())
            await conn["ws"].close(1011)

    server.script = script
    c = FakeClient(server.url)
    net.attach(c)
    connected(server, 6, c)
    assert not any(s == "error" for s, _ in c.states)


def test_an_unexpected_error_reconnects_with_back_off(server, make_net):
    class Failing(N.Network):
        fails = 2

        async def _incoming(self, conn, frame):
            if Failing.fails:
                Failing.fails -= 1
                raise RuntimeError("blob fetch failed")
            return frame

    net = Failing(token_fn=lambda srv: TOKEN, first_delay=0.01, max_delay=0.08, jitter=lambda: 1.0)
    try:
        c = FakeClient(server.url)
        net.attach(c)
        for n in range(3):
            connected(server, n, c)
            server.send(n, welcome(0))
        wait_for(lambda: c.welcomed, what="the third welcome")
        assert [d for _, d in net.waits] == [0.01, 0.02]
        assert net.online("doc1")
    finally:
        net.stop()


def test_a_bad_address_keeps_trying_instead_of_ending(make_net):
    net = make_net()
    c = FakeClient("not a server address")
    net.attach(c)
    wait_for(lambda: len(net.waits) >= 3, what="three attempts")
    assert [d for _, d in list(net.waits)[:3]] == [0.01, 0.02, 0.04]


def test_a_writer_that_fails_closes_the_socket_and_reconnects(server, make_net):
    class Failing(N.Network):
        fails = 1

        async def _outgoing(self, conn, frame):
            if Failing.fails:
                Failing.fails -= 1
                raise RuntimeError("blob upload failed")
            return frame

    net = Failing(token_fn=lambda srv: TOKEN, first_delay=0.01, max_delay=0.08, jitter=lambda: 1.0)
    try:
        c = FakeClient(server.url)
        net.attach(c)
        connected(server, 0, c)
        server.send(0, welcome(0))
        wait_for(lambda: c.welcomed)
        net.send("doc1", msgpack.packb({"t": "change", "change_id": "x"}))
        wait_for(lambda: server.conns[0]["closed"] is not None, what="the close")
        assert server.conns[0]["closed"] == 1011
        connected(server, 1, c)
        server.send(1, welcome(0))
        wait_for(lambda: c.welcomed)
        net.send("doc1", msgpack.packb({"t": "change", "change_id": "y"}))
        wait_for(lambda: server.frames(1, "change"))
        assert server.frames(1, "change")[0]["change_id"] == "y"
    finally:
        net.stop()


def test_the_default_token_goes_only_to_the_server_that_gave_it(monkeypatch):
    from openswx.collab import auth
    monkeypatch.setattr(auth, "server", lambda: "https://collab.example.com")
    monkeypatch.setattr(auth, "token", lambda: "tok")
    assert N.default_token("https://collab.example.com") == "tok"
    assert N.default_token("https://Collab.Example.com/") == "tok"
    assert N.default_token("https://other.example.com") is None
    assert N.default_token("http://collab.example.com") is None
    assert N.default_token("") is None
    monkeypatch.setattr(auth, "server", lambda: None)
    assert N.default_token("https://collab.example.com") is None


def test_attach_racing_a_stop_does_nothing(server, make_net, monkeypatch):
    net = make_net()
    net.start()
    net.stop()
    monkeypatch.setattr(net, "start", lambda: None)  # (stop ran between attach's start and its use of the loop)
    net.attach(FakeClient(server.url))
    assert not net.online("doc1") and net._conns == {}


def test_stop_closes_every_socket_and_ends_the_thread(server, make_net):
    net = make_net()
    a, b = FakeClient(server.url, "doc1"), FakeClient(server.url, "doc2")
    net.attach(a)
    net.attach(b)
    connected(server, 1)
    wait_for(lambda: net.online("doc1") and net.online("doc2"))
    thread = net._thread
    net.stop()
    wait_for(lambda: all(c["closed"] is not None for c in server.conns), what="both closes")
    assert not thread.is_alive()


def test_stop_right_after_a_detach_still_closes_its_socket(server, make_net):
    # (as at app exit: every part is detached, then the network stops; the detached socket's closing handshake
    # must finish before the loop ends, or the socket is left open and the server keeps the connection)
    net = make_net()
    c = FakeClient(server.url)
    net.attach(c)
    connected(server, 0, c)
    wait_for(lambda: net.online("doc1"))
    thread = net._thread
    net.detach("doc1")
    net.stop()
    assert not thread.is_alive()
    wait_for(lambda: server.conns[0]["closed"] is not None, what="the close")


def _open_part(server, net):
    S.new_part()
    sk = S.create_sketch("Top")["sketch"]
    S.sketch_rectangle(sk, [0, 0], [50, 30])
    S.extrude(sk, depth=10)
    doc = S.APP.doc
    D.DocClient.open(server.url, "doc1", {"name": "Block", "project_id": "p1", "role": "editor"}, network=net,
                     doc=doc, content=D.plain(doc.to_dict()), seq=0)
    c = D.client_for(doc)
    connected(server, 0)
    server.send(0, _welcome_for(server.url, 0))
    wait_for(lambda: c.welcomed and c.status()["online"], what="online")
    return c


def test_signing_out_closes_every_cloud_parts_socket(server, make_net, signed_in):
    from openswx.collab import commands_collab
    ids.set_user("u1", server.url)
    net = make_net()
    c = _open_part(server, net)
    commands_collab.collab_sign_out()
    wait_for(lambda: server.conns[0]["closed"] is not None, what="the close")
    time.sleep(0.2)
    assert len(server.conns) == 1 and c.closed and not net.online("doc1")


def test_app_exit_closes_the_parts_and_stops_the_network(server, make_net, signed_in, monkeypatch):
    from openswx import collab
    ids.set_user("u1", server.url)
    net = make_net()
    monkeypatch.setattr(D, "NETWORK", [net])
    c = _open_part(server, net)
    thread = net._thread
    collab.shutdown()
    assert c.closed and not thread.is_alive()
    wait_for(lambda: server.conns[0]["closed"] is not None, what="the close")


def test_a_connection_report_never_replaces_a_stop_state(server, make_net, signed_in):
    ids.set_user("u1", server.url)
    net = make_net()
    c = _open_part(server, net)
    c.on_state("server_too_old", "too old")
    c.on_state("offline", "dropped")
    c.on_state("connecting")
    assert (c.state, c.error) == ("server_too_old", "too old")


# ------------------------------------------------------------------------------ states pinned by a frame (cloud assemblies)

PINNED = "d" * 32


def repin(seq, doc=PINNED):
    return msgpack.packb({"t": "change", "seq": seq, "client_id": "u2.zyxwvuts99", "author": "u2",
                          "author_name": "Ada", "change_id": f"o{seq}", "command": "Edit",
                          "ops": [{"op": "set", "path": ["components", "c1", "ref"],
                                   "value": {"document": doc, "seq": 2}}]})


class AsmFake(FakeClient):
    """A client with `prefetch_states` (as AsmClient has): what it did, in order, and the failures to give first."""

    def __init__(self, server, **kw):
        super().__init__(server, **kw)
        self.log: list = []
        self.fail: list = []  # (exceptions raised by the next calls)
        self.transfers: list = []
        self.threads_of_prefetch: set = set()

    def prefetch_states(self, msg):
        self.threads_of_prefetch.add(threading.current_thread().name)
        self.log.append(("fetch", msg["seq"]))
        if self.fail:
            raise self.fail.pop(0)

    def on_frame(self, frame):
        super().on_frame(frame)
        self.log.append(("frame", msgpack.unpackb(frame).get("seq")))

    def on_transfer(self, kind, message=None):
        self.transfers.append((kind, message))


def test_a_repin_is_fetched_before_the_frame_is_handed_over(server, make_net):
    net = make_net()
    c = AsmFake(server.url)
    net.attach(c)
    connected(server, 0, c)
    server.send(0, welcome(0))
    wait_for(lambda: c.welcomed, what="the welcome")
    server.send(0, repin(1))
    server.send(0, msgpack.packb({"t": "change", "seq": 2, "client_id": "u2.zyxwvuts99", "author": "u2",
                                  "author_name": "Ada", "change_id": "o2", "command": "Edit", "ops": []}))
    wait_for(lambda: ("frame", 2) in c.log, what="the frame after it")
    assert c.log.index(("fetch", 1)) < c.log.index(("frame", 1)) < c.log.index(("frame", 2))
    assert ("fetch", 2) not in c.log  # (no ref in it: not decoded for this)
    assert not (c.threads_of_prefetch & {threading.main_thread().name})


def test_a_failed_fetch_is_retried_and_shown_as_downloading(server, make_net):
    from openswx.collab.blobs import TransferError
    net = make_net()
    c = AsmFake(server.url)
    c.fail = [TransferError("no network"), TransferError("no network")]
    net.attach(c)
    connected(server, 0, c)
    server.send(0, welcome(0))
    wait_for(lambda: c.welcomed, what="the welcome")
    server.send(0, repin(1))
    wait_for(lambda: ("frame", 1) in c.log, what="the frame")
    assert c.log.count(("fetch", 1)) == 3 and c.log.index(("frame", 1)) == len(c.log) - 1
    assert ("downloading", "no network") in c.transfers and c.transfers[-1] == (None, None)


def test_a_404_lets_the_frame_through(server, make_net):
    from openswx.collab.blobs import TransferError
    net = make_net()
    c = AsmFake(server.url)
    net.attach(c)
    connected(server, 0, c)
    server.send(0, welcome(0))
    wait_for(lambda: c.welcomed, what="the welcome")
    server.send(0, repin(1))  # (prefetch_states answers a 404 by recording it: no error)
    wait_for(lambda: ("frame", 1) in c.log, what="the frame")
    c.fail = [TransferError("refused", final=True)]  # (and a refusal for good lets it through too)
    server.send(0, repin(2))
    wait_for(lambda: ("frame", 2) in c.log, what="the frame refused for good")
    assert ("downloading", "refused") not in c.transfers and c.log.count(("fetch", 2)) == 1  # (not tried again)


def test_part_frames_are_not_decoded_for_refs(server, make_net, monkeypatch):
    import openswx_collab_core as core
    real, calls = core.decode_server, []
    net = make_net()
    c = FakeClient(server.url)  # (no prefetch_states: a part)
    net.attach(c)
    connected(server, 0, c)
    server.send(0, welcome(0))
    wait_for(lambda: c.welcomed, what="the welcome")
    monkeypatch.setattr(core, "decode_server", lambda frame: calls.append(1) or real(frame))  # (after the first frame)
    server.send(0, repin(1))
    wait_for(lambda: len(c.frames) == 2, what="the frame")
    assert calls == []


def test_a_later_frame_never_overtakes_a_frame_held_for_a_retried_fetch(server, make_net):
    from openswx.collab.blobs import TransferError
    net = make_net()
    c = AsmFake(server.url)
    c.fail = [TransferError("no network")] * 3
    net.attach(c)
    connected(server, 0, c)
    server.send(0, welcome(0))
    wait_for(lambda: c.welcomed, what="the welcome")
    later = msgpack.packb({"t": "change", "seq": 2, "client_id": "u2.zyxwvuts99", "author": "u2",
                           "author_name": "Ada", "change_id": "o2", "command": "Edit", "ops": []})
    server.send(0, repin(1))
    server.send(0, later)  # (already queued while frame 1 waits for its fetch)
    wait_for(lambda: ("frame", 2) in c.log, what="the later frame")
    assert c.log.count(("fetch", 1)) == 4
    assert c.log.index(("frame", 1)) < c.log.index(("frame", 2))
    assert c.log.index(("frame", 1)) > max(i for i, e in enumerate(c.log) if e == ("fetch", 1))
