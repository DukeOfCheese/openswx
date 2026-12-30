"""Tests: long strings (imported bodies) as blobs (openswx/collab/blobs.py), through the document client (doc.py),
the network (net.py) and collab_enable.

The engine only ever holds references; the open part only ever holds strings; the network uploads a change's blobs
before the change and fetches a frame's blobs before the client sees it.
"""
import asyncio
import contextlib
import hashlib
import json
import threading
import time
from pathlib import Path

import pytest

pytest.importorskip("openswx_collab_core")
pytest.importorskip("websockets")
httpx = pytest.importorskip("httpx")
msgpack = pytest.importorskip("msgpack")

from test_collab_doc import FakeNet, accepted, rejected, remote, settle, welcome, wire  # noqa: E402
from test_collab_net import Server, wait_for  # noqa: E402
from test_collab_net import welcome as net_welcome  # noqa: E402

from openswx import session as S  # noqa: E402
from openswx.collab import blobs as B  # noqa: E402
from openswx.collab import doc as D  # noqa: E402
from openswx.collab import ids  # noqa: E402
from openswx.collab import net as N  # noqa: E402
from openswx.collab import protected  # noqa: E402
from openswx.collab.store import DocStore  # noqa: E402
from openswx.core.document import PartDocument  # noqa: E402

SERVER = "http://collab.test:8787"
HOST = ids.host_of(SERVER)
META = {"name": "Block", "project_id": "p1", "role": "editor"}
TOKEN = "s3cret-t0ken-value"


# ------------------------------------------------------------------------------------------------- helpers


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENSWX_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("OPENSWX_DOCUMENTS", str(tmp_path / "docs"))
    ids._forget()
    ids.set_user("u1", SERVER)
    yield
    for c in list(D.CLIENTS.values()):
        c.close()
    ids._forget()


@pytest.fixture(autouse=True)
def _by_the_user(monkeypatch):
    monkeypatch.setattr(S._TL, "origin", "ui", raising=False)  # (an agent's import into a cloud part is asked about)


def brep_file(tmp_path, n=30):
    """A BREP file of `n` boxes (30: an imported body of about 116,000 characters)."""
    from build123d import Box, Compound, Pos, export_brep
    path = tmp_path / f"boxes{n}.brep"
    if not path.exists():
        export_brep(Compound([Pos(i * 3, 0, 0) * Box(1, 2, 3) for i in range(n)]), str(path))
    return path


def small_part():
    S.new_part()
    sk = S.create_sketch("Top")["sketch"]
    S.sketch_rectangle(sk, [0, 0], [50, 30])
    S.extrude(sk, depth=10)
    return S.APP.doc


def share(net, doc, server=SERVER, doc_id="doc1", welcome_frame=None):
    """As collab_enable does: externalized content, its blobs handed over; then welcomed (fake network)."""
    sink: dict[str, bytes] = {}
    content = D.plain(B.externalize(doc.to_dict(), sink))
    D.DocClient.open(server, doc_id, META, network=net, doc=doc, content=content, seq=0, blobs=sink)
    c = D.client_for(doc)
    if welcome_frame is not None or isinstance(net, FakeNet):
        net.connect(doc_id, welcome_frame or welcome(0, changes=[]))
        settle(c)
    return c


def imported(doc):
    feats = doc["features"] if isinstance(doc, dict) else doc.features
    return next(f for f in feats if f["type"] == "import")


def long_strings(obj, at=1000):
    """Every string in `obj` at least `at` characters long."""
    out, stack = [], [obj]
    while stack:
        v = stack.pop()
        if isinstance(v, str) and len(v) >= at:
            out.append(v)
        elif isinstance(v, dict):
            stack.extend(v.values())
        elif isinstance(v, list):
            stack.extend(v)
    return out


def sha(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


# ------------------------------------------------------------------------------------------- the rules


def test_long_strings_become_references_identical_ones_share_a_blob():
    long = "é" * B.BLOB_MIN  # (len counts characters, as the 0.1.x client did: 16,384 characters, 32,768 bytes)
    short = "x" * (B.BLOB_MIN - 1)
    sink = {}
    out = B.externalize({"a": long, "b": [long, short], "c": {"d": 5}}, sink)
    ref = {"$blob": sha(long), "len": B.BLOB_MIN}
    assert out == {"a": ref, "b": [ref, short], "c": {"d": 5}}
    assert sink == {sha(long): long.encode("utf-8")}
    assert B.refs(out) == {sha(long)} and B.is_ref(ref) and not B.is_ref({"$blob": "x", "other": 1})


def test_the_cache_keeps_blobs_on_disk_resolves_them_and_hashes_a_string_once(tmp_path, monkeypatch):
    blobs = B.Blobs(tmp_path / "blobs")
    long = "y" * 50_000
    calls = []
    real = B.sha_of
    monkeypatch.setattr(B, "sha_of", lambda data: calls.append(len(data)) or real(data))
    doc = {"features": [{"id": "f1", "params": {"brep": long}}]}
    out = blobs.externalize(doc, full=True)
    assert out["features"][0]["params"]["brep"] == {"$blob": sha(long), "len": 50_000}
    assert (tmp_path / "blobs" / sha(long)).read_bytes() == long.encode()  # (on disk when externalize returns)
    blobs.externalize(doc, full=True)
    assert calls == [50_000]  # (the same string object: not hashed again)
    back = blobs.internalize(out)
    assert back == doc
    blobs.externalize(back, full=True)
    assert calls == [50_000]  # (the string internalize made is known too)
    fresh = B.Blobs(tmp_path / "blobs")  # (another run: from the file)
    assert fresh.internalize(out) == doc
    with pytest.raises(B.MissingBlob):
        B.Blobs(tmp_path / "other").internalize(out)
    assert B.Blobs(tmp_path / "other").internalize(out, strict=False) == out


def test_the_memory_cache_is_bounded_and_a_temporary_folder_goes_on_close(tmp_path):
    blobs = B.Blobs(None, limit=100_000)
    for i in range(5):
        blobs.put(sha(str(i) * 40_000), (str(i) * 40_000).encode())
    assert blobs._lru_bytes <= 100_000 and len(blobs._lru) == 2
    assert blobs.get(sha("0" * 40_000)) == b"0" * 40_000  # (the file still has it)
    folder = blobs.folder
    assert folder.exists()
    blobs.close()
    assert not folder.exists()


def test_a_frame_from_the_engine_names_its_blobs():
    from openswx_collab_core import Engine
    ref = {"$blob": "a" * 64, "len": 20000}
    eng = Engine("u1.abcdefgh", {"features": []}, 0)
    eng.hello("t", 3, "test")
    made = eng.local_change({"features": [{"id": "u1.abcdefgh.1", "type": "import", "name": "Imported1",
                                           "params": {"brep": ref}}]}, [], "c1", "import", True, 1)
    frame, record = made[-2], made[-1]
    assert B.frame_refs(record) == ["a" * 64]
    if frame is not None:
        assert B.frame_refs(frame) == ["a" * 64]
    assert B.frame_refs(msgpack.packb({"t": "change", "ops": [{"value": {"len": 3, "$blob": "b" * 64}}]})) == \
        ["b" * 64]
    assert B.frame_refs(msgpack.packb({"t": "x", "s": "no reference"})) == []


# --------------------------------------------------------------------------------------- the document client


def test_a_new_import_goes_out_as_a_reference_its_blob_on_disk_before_the_record(tmp_path, monkeypatch):
    net = FakeNet()
    doc = small_part()
    c = share(net, doc)
    order = []
    real_put, real_append = B.Blobs.put, DocStore.append
    monkeypatch.setattr(B.Blobs, "put", lambda self, s, d: order.append(("blob", s)) or real_put(self, s, d))
    monkeypatch.setattr(DocStore, "append", lambda self, r: order.append(("record", None)) or real_append(self, r))
    S.import_file(str(brep_file(tmp_path)))
    body = imported(doc)["params"]["brep"]
    assert isinstance(body, str) and len(body) > 100_000  # (the open part holds the string)
    want = {"$blob": sha(body), "len": len(body)}
    [change] = net.changes("doc1")
    assert long_strings(change) == []
    insert = next(op for op in change["ops"] if op["op"] == "insert")
    assert insert["item"]["params"]["brep"] == want
    assert order == [("blob", sha(body)), ("record", None)]
    assert (c.store.blob_folder / sha(body)).read_bytes() == body.encode()
    live = c.engine.live()
    assert long_strings(live) == [] and imported(live)["params"]["brep"] == want
    # the next command does not hash the body again, and does not touch it
    calls = []
    real = B.sha_of
    monkeypatch.setattr(B, "sha_of", lambda data: calls.append(len(data)) or real(data))
    S.edit_feature("Boss-Extrude1", {"depth": 20})
    assert calls == []
    second = net.changes("doc1")[-1]
    assert all(op.get("path", [None, None])[1] != imported(doc)["id"] for op in second["ops"])


def test_undo_and_redo_of_an_import_bring_the_whole_body_back(tmp_path):
    net = FakeNet()
    doc = small_part()
    share(net, doc)
    S.import_file(str(brep_file(tmp_path)))
    body = imported(doc)["params"]["brep"]
    S.undo()
    assert not any(f["type"] == "import" for f in doc.features)
    S.redo()
    assert imported(doc)["params"]["brep"] == body
    assert all(long_strings(m) == [] for m in net.changes("doc1"))


def test_a_remote_change_with_a_reference_reaches_the_part_as_the_string(tmp_path):
    net = FakeNet()
    doc = small_part()
    c = share(net, doc)
    body = "Q" * 100_000
    c.blobs.put(sha(body), body.encode())  # (the network fetched it before handing the frame over)
    theirs = {"id": "u2.zyxwvuts99.1", "type": "import", "name": "Imported9", "suppressed": False,
              "params": {"brep": {"$blob": sha(body), "len": len(body)}}}
    c.on_frame(remote(1, [{"op": "insert", "list": ["features"], "item": wire(theirs), "pos": "zzzz"}]))
    settle(c)
    assert imported(doc)["params"]["brep"] == body
    assert imported(c.engine.live())["params"]["brep"] == theirs["params"]["brep"]
    S.edit_feature("Boss-Extrude1", {"depth": 25})  # (the body is not sent back: it did not change)
    last = net.changes("doc1")[-1]
    assert long_strings(last) == [] and all("Imported9" not in json.dumps(op) for op in last["ops"])


def test_a_part_opened_from_a_welcome_shows_its_bodies(tmp_path):
    net = FakeNet()
    body = "W" * 40_000
    content = D.plain(PartDocument("Block").to_dict())
    content = protected.strip(content)
    content["features"] = [{"id": "u2.zyxwvuts99.1", "type": "import", "name": "Imported1", "suppressed": False,
                            "params": {"brep": {"$blob": sha(body), "len": len(body)}}}]

    def answer(client):
        client.blobs.put(sha(body), body.encode())  # (fetched by the network before the welcome is handed over)
        threading.Timer(0.05, lambda: net.connect("doc1", welcome(4, content=wire(content)))).start()

    net.on_attach = answer
    doc = D.DocClient.open(SERVER, "doc1", META, network=net, timeout=10)
    assert imported(doc)["params"]["brep"] == body
    c = D.client_for(doc)
    assert (c.store.blob_folder / sha(body)).exists()


def test_missing_blob_sends_the_change_again_without_a_rollback(tmp_path):
    net = FakeNet()
    forgot = []
    net.forget_blobs = forgot.append
    doc = small_part()
    c = share(net, doc)
    S.import_file(str(brep_file(tmp_path)))
    body = imported(doc)["params"]["brep"]
    [first] = net.changes("doc1")
    c.on_frame(rejected(first["change_id"], "missing_blob", message="a blob is missing"))
    settle(c)
    assert imported(doc)["params"]["brep"] == body  # (not undone on screen)
    assert c.notices == [] and c.conflicts == []
    assert forgot == ["doc1"]
    again = net.changes("doc1")[-1]
    assert again["change_id"] != first["change_id"]
    assert any(op["op"] == "insert" and op["item"]["params"]["brep"] == {"$blob": sha(body), "len": len(body)}
               for op in again["ops"])
    c.on_frame(accepted(again["change_id"], 1))
    settle(c)
    assert not c.engine.has_pending and imported(c.engine.confirmed())["params"]["brep"]["$blob"] == sha(body)


def test_an_offline_import_survives_a_restart_with_its_blob(tmp_path):
    net = FakeNet()
    doc = small_part()
    c = share(net, doc)
    net.drop("doc1")
    S.import_file(str(brep_file(tmp_path)))
    body = imported(doc)["params"]["brep"]
    assert net.changes("doc1") == []
    c.close()
    S.APP.documents.clear()
    net2 = FakeNet()
    again = D.DocClient.open(SERVER, "doc1", META, network=net2)  # (from the store, offline)
    S.APP.documents["Block"], S.APP.active = again, "Block"
    assert imported(again)["params"]["brep"] == body
    c2 = D.client_for(again)
    assert c2.engine.has_pending
    net2.connect("doc1", welcome(0, changes=[]))
    settle(c2)
    [resent] = net2.changes("doc1")
    assert long_strings(resent) == [] and any(op["op"] == "insert" for op in resent["ops"])


def test_kept_copies_hold_the_whole_body(tmp_path):
    from openswx.collab import copies
    net = FakeNet()
    doc = small_part()
    c = share(net, doc)
    net.drop("doc1")
    S.import_file(str(brep_file(tmp_path)))
    body = imported(doc)["params"]["brep"]
    res = c.discard_pending()
    kept = json.loads(open(res["copy"], encoding="utf-8").read())
    assert imported(kept)["params"]["brep"] == body
    assert copies.folder() in Path(res["copy"]).parents


# ------------------------------------------------------------------------------------------------- HTTP


def test_the_http_routes(tmp_path):
    seen = []
    data = b"z" * 30_000
    good = hashlib.sha256(data).hexdigest()

    def server(request):
        seen.append((request.method, request.url.path, request.headers.get("authorization")))
        if request.url.path.endswith("/blobs/missing"):
            return httpx.Response(200, json=json.loads(request.content))
        if request.method == "PUT":
            return httpx.Response(413, json={"message": "too large"}) if b"big" in request.content else \
                httpx.Response(204)
        if request.url.path.endswith(good):
            return httpx.Response(200, content=data)
        if request.url.path.endswith("b" * 64):
            return httpx.Response(200, content=b"not it")
        return httpx.Response(503, json={"message": "busy"})

    h = B.Http(transport=httpx.MockTransport(server))

    async def go():
        assert await h.missing(SERVER, "tok", "p1", [good]) == [good]
        await h.put(SERVER, "tok", "p1", good, data)
        assert await h.get(SERVER, "tok", "p1", good) == data
        with pytest.raises(B.TransferError) as e:
            await h.put(SERVER, "tok", "p1", good, b"big")
        assert e.value.final
        with pytest.raises(B.TransferError) as e:
            await h.get(SERVER, "tok", "p1", "b" * 64)
        assert "do not match" in str(e.value)
        with pytest.raises(B.TransferError) as e:
            await h.get(SERVER, "tok", "p1", "c" * 64)
        assert not e.value.final

    asyncio.run(go())
    assert seen[0] == ("POST", "/api/projects/p1/blobs/missing", "Bearer tok")
    assert seen[1] == ("PUT", f"/api/projects/p1/blobs/{good}", "Bearer tok")


def test_collab_enable_uploads_the_blobs_before_creating_the_document_with_references(tmp_path, monkeypatch):
    from openswx.collab import auth, commands_collab
    calls = []
    created = {}

    def server(request):
        path = request.url.path
        calls.append((request.method, path))
        if path == "/api/orgs":
            return httpx.Response(200, json=[{"id": "o1", "name": "Org"}])
        if path == "/api/orgs/o1/projects":
            return httpx.Response(200, json=[{"id": "p1", "name": "Rover"}])
        if path == "/api/projects/p1/blobs/missing":
            return httpx.Response(200, json=json.loads(request.content))
        if request.method == "PUT":
            created.setdefault("blobs", {})[path.rsplit("/", 1)[1]] = request.content
            return httpx.Response(204)
        if path == "/api/projects/p1/documents":
            body = json.loads(request.content)
            created["content"] = body["content"]
            return httpx.Response(201, json={"id": "doc9", "name": body["name"], "project_id": "p1", "seq": 0})
        return httpx.Response(404)

    http = httpx.Client(base_url=SERVER, transport=httpx.MockTransport(server))
    monkeypatch.setattr(auth, "server", lambda: SERVER)
    monkeypatch.setattr(auth, "token", lambda: "tok")
    monkeypatch.setattr(auth, "shared", lambda *a, **k: contextlib.nullcontext(http))
    net = FakeNet()
    D.set_network(net)
    try:
        small_part()
        S.import_file(str(brep_file(tmp_path)))
        doc = S.APP.doc
        body = imported(doc)["params"]["brep"]
        commands_collab.collab_enable("Rover")
    finally:
        D.set_network(None)
    methods = [c for c in calls if c[1].startswith("/api/projects/")]
    assert methods == [("POST", "/api/projects/p1/blobs/missing"), ("PUT", f"/api/projects/p1/blobs/{sha(body)}"),
                       ("POST", "/api/projects/p1/documents")]
    assert created["blobs"] == {sha(body): body.encode()}
    assert long_strings(created["content"]) == []
    assert imported(created["content"])["params"]["brep"] == {"$blob": sha(body), "len": len(body)}
    c = D.client_for(doc)
    assert (c.store.blob_folder / sha(body)).exists() and imported(doc)["params"]["brep"] == body


# ------------------------------------------------------------------------------------- on the real network


class FakeHttp:
    """The blob routes, recorded. `fail_put` / `fail_get`: how many calls fail first (TransferError; `final_put` /
    `final_get`: a refusal for good instead). `put_delay`: how long an upload takes."""

    def __init__(self, server=None):
        self.server = server
        self.held: dict[str, bytes] = {}
        self.calls: list[tuple] = []
        self.fail_put = self.fail_get = 0
        self.final_put = self.final_get = None
        self.put_delay = 0.0
        self.changes_at_put: list[int] = []
        self.limits: list[int] = []

    async def missing(self, server, token, project, shas):
        self.calls.append(("missing", project, token, tuple(shas)))
        return [s for s in shas if s not in self.held]

    async def put(self, server, token, project, sha, data):
        self.calls.append(("put", project, sha))
        if self.put_delay:
            await asyncio.sleep(self.put_delay)
        if self.final_put:
            raise B.TransferError(self.final_put, final=True)
        if self.fail_put:
            self.fail_put -= 1
            raise B.TransferError("the server is busy")
        if self.server is not None:
            n = len(self.server.conns) - 1
            self.changes_at_put.append(len(self.server.frames(n, "change")))
        self.held[sha] = bytes(data)

    async def get(self, server, token, project, sha, limit=None):
        self.calls.append(("get", project, sha))
        self.limits.append(limit)
        if self.final_get:
            raise B.TransferError(self.final_get, final=True)
        if self.fail_get:
            self.fail_get -= 1
            raise B.TransferError("the server is busy")
        return self.held[sha]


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
        kw.setdefault("max_delay", 0.05)
        kw.setdefault("jitter", lambda: 1.0)
        n = N.Network(**kw)
        nets.append(n)
        return n

    yield make
    for n in nets:
        n.stop()


def _welcome_for(url, seq, **extra):
    return net_welcome(seq, you={"client_id": f"u1.{ids.installation(url).client_id}", "user_id": "u1",
                                 "name": "Me", "colour": "#000000"}, **extra)


def _connected(server, n):
    wait_for(lambda: len(server.conns) > n and server.conns[n]["hello"] is not None, what=f"hello {n}")


def _online(server, net, doc, n=0):
    ids.set_user("u1", server.url)
    c = share(net, doc, server=server.url)
    _connected(server, n)
    server.send(n, _welcome_for(server.url, 0))
    wait_for(lambda: c.welcomed and c.status()["online"], what="online")
    return c


def test_the_blob_goes_up_before_the_change_that_names_it(server, make_net, tmp_path):
    http = FakeHttp(server)
    net = make_net(http=http)
    doc = small_part()
    _online(server, net, doc)
    S.import_file(str(brep_file(tmp_path)))
    body = imported(doc)["params"]["brep"]
    wait_for(lambda: len(server.frames(0, "change")) == 1, what="the change")
    assert http.calls[0] == ("missing", "p1", TOKEN, (sha(body),))
    assert http.calls[1] == ("put", "p1", sha(body)) and http.changes_at_put == [0]
    assert http.held[sha(body)] == body.encode()
    assert long_strings(server.frames(0, "change")[0]) == []
    S.edit_feature("Boss-Extrude1", {"depth": 20})
    wait_for(lambda: len(server.frames(0, "change")) == 2, what="the second change")
    assert len(http.calls) == 2  # (a change naming no new blob asks nothing)


def test_an_upload_that_fails_holds_the_change_and_tries_again(server, make_net, tmp_path):
    http = FakeHttp(server)
    http.fail_put = 2
    net = make_net(http=http, max_delay=0.3, first_delay=0.15)
    doc = small_part()
    c = _online(server, net, doc)
    S.import_file(str(brep_file(tmp_path)))
    wait_for(lambda: c.transfer is not None, what="the upload failure")
    assert c.transfer[0] == "uploading" and server.frames(0, "change") == []
    assert c.engine.has_pending and "Uploading" in c.status()["summary"]
    wait_for(lambda: len(server.frames(0, "change")) == 1, what="the change after the retries")
    assert [x[0] for x in http.calls].count("put") == 3 and http.changes_at_put == [0]
    wait_for(lambda: c.transfer is None, what="the transfer cleared")


def test_a_remote_reference_is_fetched_before_the_part_sees_it_and_a_failure_retries(server, make_net, tmp_path):
    http = FakeHttp(server)
    body = "R" * 80_000
    http.held[sha(body)] = body.encode()
    http.fail_get = 2
    net = make_net(http=http, max_delay=0.3, first_delay=0.15)
    doc = small_part()
    c = _online(server, net, doc)
    theirs = {"id": "u2.zyxwvuts99.1", "type": "import", "name": "Imported9", "suppressed": False,
              "params": {"brep": {"$blob": sha(body), "len": len(body)}}}
    server.send(0, remote(1, [{"op": "insert", "list": ["features"], "item": wire(theirs), "pos": "zzzz"}]))
    wait_for(lambda: c.transfer is not None, what="the download failure")
    assert c.transfer[0] == "downloading" and c.status()["summary"] == "Downloading imported bodies"
    assert not c.inbox and not any(f["type"] == "import" for f in doc.features)  # (nothing handed over yet)
    wait_for(lambda: any(f["type"] == "import" for f in doc.features), what="the remote import")
    assert imported(doc)["params"]["brep"] == body
    assert [x[0] for x in http.calls].count("get") == 3
    assert (c.store.blob_folder / sha(body)).read_bytes() == body.encode()
    wait_for(lambda: c.transfer is None, what="the transfer cleared")


def test_an_offline_import_uploads_its_blob_after_a_restart_before_the_change(server, make_net, tmp_path):
    http = FakeHttp(server)
    net = make_net(http=http)
    doc = small_part()
    c = _online(server, net, doc)
    gate = threading.Event()

    async def hold(n, conn):  # (no welcome: offline)
        while not gate.is_set():
            await asyncio.sleep(0.01)

    server.script = hold
    server.close(0, 1011)
    _connected(server, 1)
    wait_for(lambda: not c.welcomed, what="the drop")
    S.import_file(str(brep_file(tmp_path)))
    body = imported(doc)["params"]["brep"]
    c.close()
    gate.set()
    S.APP.documents.clear()
    server.script = None
    net2 = make_net(http=http)
    n = len(server.conns)
    again = D.DocClient.open(server.url, "doc1", META, network=net2)  # (from the store)
    S.APP.documents["Block"], S.APP.active = again, "Block"
    assert imported(again)["params"]["brep"] == body
    _connected(server, n)
    server.send(n, _welcome_for(server.url, 0))
    wait_for(lambda: len(server.frames(n, "change")) == 1, what="the resent change")
    assert ("put", "p1", sha(body)) in http.calls and http.changes_at_put == [0]
    assert long_strings(server.frames(n, "change")[0]) == []


# ------------------------------------------------------------------------------------------- fix round 1


def _remote_import(body, seq=1):
    theirs = {"id": f"u2.zyxwvuts99.{seq}", "type": "import", "name": f"Imported{seq + 8}", "suppressed": False,
              "params": {"brep": {"$blob": sha(body), "len": len(body)}}}
    return remote(seq, [{"op": "insert", "list": ["features"], "item": wire(theirs), "pos": "zzzz"}])


def test_a_download_retrying_ends_when_the_server_closes_the_socket(server, make_net):
    http = FakeHttp(server)
    body = "S" * 30_000
    http.held[sha(body)] = body.encode()
    http.fail_get = 10**6  # (never works on this connection)
    net = make_net(http=http, first_delay=0.05, max_delay=0.1)
    doc = small_part()
    c = _online(server, net, doc)
    server.send(0, _remote_import(body))
    wait_for(lambda: c.transfer is not None, what="the download failure")
    server.close(0, 4408)  # (the server gives up on a client that does not read)
    _connected(server, 1)  # (the session ended and the network connected again)
    assert not any(f["type"] == "import" for f in doc.features)
    http.fail_get = 0
    server.send(1, _welcome_for(server.url, 0))
    server.send(1, _remote_import(body))
    wait_for(lambda: any(f["type"] == "import" for f in doc.features), what="the import on the new connection")
    assert imported(doc)["params"]["brep"] == body


def test_a_download_refused_for_good_stops_the_part_with_the_reason(server, make_net):
    http = FakeHttp(server)
    http.final_get = "downloading an imported body: no such blob"
    net = make_net(http=http)
    doc = small_part()
    c = _online(server, net, doc)
    server.send(0, _remote_import("T" * 30_000))
    wait_for(lambda: c.state == "error", what="the stop")
    assert "cannot be downloaded" in c.error and "no such blob" in c.error and "open the part again" in c.error
    assert not any(f["type"] == "import" for f in doc.features)
    wait_for(lambda: server.conns[0]["closed"] is not None, what="the close")
    time.sleep(0.2)
    assert len(server.conns) == 1 and [x[0] for x in http.calls] == ["get"]


def test_a_download_is_limited_by_its_reference(tmp_path):
    assert B.download_limit(1000) == 4000 and B.download_limit(None) == B.MAX_BLOB
    assert B.download_limit(10**12) == B.MAX_BLOB
    ref = {"$blob": "a" * 64, "len": 100}
    assert B.ref_lengths({"x": [ref, {"$blob": "a" * 64, "len": 7}], "y": {"$blob": "b" * 64}}) == \
        {"a" * 64: 100, "b" * 64: None}
    big = b"x" * 5000

    def server(request):
        return httpx.Response(200, content=big)

    h = B.Http(transport=httpx.MockTransport(server))
    with pytest.raises(B.TransferError) as e:
        asyncio.run(h.get(SERVER, "tok", "p1", sha("x" * 5000), limit=4000))
    assert e.value.final and "larger than its reference" in str(e.value)
    assert asyncio.run(h.get(SERVER, "tok", "p1", sha("x" * 5000), limit=5000)) == big


def test_the_network_passes_four_bytes_a_character_as_the_limit(server, make_net):
    http = FakeHttp(server)
    body = "L" * 20_000
    http.held[sha(body)] = body.encode()
    net = make_net(http=http)
    doc = small_part()
    _online(server, net, doc)
    server.send(0, _remote_import(body))
    wait_for(lambda: any(f["type"] == "import" for f in doc.features), what="the import")
    assert http.limits == [80_000]


def test_an_upload_refused_for_good_holds_the_part_until_its_changes_are_given_up(server, make_net, tmp_path):
    from openswx.collab import commands_collab
    http = FakeHttp(server)
    http.final_put = "uploading an imported body: the body is too large"
    net = make_net(http=http)
    doc = small_part()
    c = _online(server, net, doc)
    S.import_file(str(brep_file(tmp_path)))
    body = imported(doc)["params"]["brep"]
    wait_for(lambda: c.held_reason is not None, what="the hold")
    assert "too large" in c.held_reason
    st = c.status()
    assert st["summary"].startswith("Held: 1 change not sent") and st["held"] == 1 and st["held_reason"] == c.held_reason
    assert any(n["kind"] == "held" for n in c.notices)
    S.edit_feature("Boss-Extrude1", {"depth": 20})  # (kept on disk, not sent)
    time.sleep(0.2)
    assert server.frames(0, "change") == [] and c.engine.pending_count == 2
    assert [x[0] for x in http.calls].count("put") == 1  # (not retried)
    res = commands_collab.collab_discard_held()
    assert res["discarded"] == 2 and imported(json.loads(open(res["copy"], encoding="utf-8").read()))[
        "params"]["brep"] == body
    assert c.held_reason is None and not any(f["type"] == "import" for f in doc.features)
    S.edit_feature("Boss-Extrude1", {"depth": 30})
    wait_for(lambda: len(server.frames(0, "change")) == 1, what="a change after the hold")


def test_pings_go_on_while_an_upload_takes_long(server, make_net, tmp_path):
    http = FakeHttp(server)
    http.put_delay = 0.8
    net = make_net(http=http, ping_every=0.1)
    doc = small_part()
    _online(server, net, doc)
    S.import_file(str(brep_file(tmp_path)))
    wait_for(lambda: ("put", "p1") in [x[:2] for x in http.calls], what="the upload starting")
    before = len(server.frames(0, "ping"))
    time.sleep(0.5)
    assert server.frames(0, "change") == [] and len(server.frames(0, "ping")) >= before + 2
    wait_for(lambda: len(server.frames(0, "change")) == 1, what="the change after the upload")


def test_a_second_missing_blob_for_the_remade_change_is_an_ordinary_refusal(tmp_path):
    net = FakeNet()
    doc = small_part()
    c = share(net, doc)
    S.import_file(str(brep_file(tmp_path)))
    [first] = net.changes("doc1")
    c.on_frame(rejected(first["change_id"], "missing_blob", message="a blob is missing"))
    settle(c)
    again = net.changes("doc1")[-1]
    assert again["change_id"] != first["change_id"] and c.notices == []
    snapshots = []
    real = DocStore.snapshot
    DocStore.snapshot = lambda self, st: snapshots.append(len(c.notices)) or real(self, st)
    try:
        c.on_frame(rejected(again["change_id"], "missing_blob", message="a blob is missing"))
        settle(c)
    finally:
        DocStore.snapshot = real
    assert len(net.changes("doc1")) == 2  # (not made a third time)
    assert not any(f["type"] == "import" for f in doc.features)  # (rolled back on screen)
    assert [n["kind"] for n in c.notices] == ["refused"] and "a blob is missing" in c.notices[0]["text"]
    assert snapshots and snapshots[0] == 0  # (the snapshot before the user is told)
    assert not c.engine.has_pending


# ------------------------------------------------------------------------------------------- fix round 2


def test_a_server_that_keeps_sending_wrong_bytes_is_refused_for_good_on_the_third_time():
    sends = {"wrong": 0}
    good = b"g" * 20_000

    def server(request):
        if sends["wrong"] > 0:
            sends["wrong"] -= 1
            return httpx.Response(200, content=b"not it")
        return httpx.Response(200, content=good)

    h = B.Http(transport=httpx.MockTransport(server))
    want = hashlib.sha256(good).hexdigest()

    def get():
        return asyncio.run(h.get(SERVER, "tok", "p1", want))

    sends["wrong"] = 2
    for _ in range(2):
        with pytest.raises(B.TransferError) as e:
            get()
        assert not e.value.final
    assert get() == good  # (a success starts the count again)
    sends["wrong"] = 3
    for _ in range(2):
        with pytest.raises(B.TransferError) as e:
            get()
        assert not e.value.final
    with pytest.raises(B.TransferError) as e:
        get()
    assert e.value.final and "3 times in a row" in str(e.value)


def test_wrong_bytes_three_times_stop_the_part(server, make_net):
    body = "M" * 30_000

    def server_http(request):
        return httpx.Response(200, content=b"wrong bytes")

    net = make_net(http=B.Http(transport=httpx.MockTransport(server_http)))
    doc = small_part()
    c = _online(server, net, doc)
    server.send(0, _remote_import(body))
    wait_for(lambda: c.state == "error", timeout=10, what="the stop")
    assert "do not match" in c.error and "3 times" in c.error
    assert not any(f["type"] == "import" for f in doc.features)


def test_the_held_reason_shown_is_kept_short():
    net = FakeNet()
    doc = small_part()
    c = share(net, doc)
    c.on_held("x" * 5000)
    assert len(c.held_reason) == D.HELD_REASON_MAX and c.held_reason.endswith("...")
    assert len(c.notices[-1]["text"]) < 500


def test_pings_that_fail_unexpectedly_are_logged_not_raised(caplog):
    class Ws:
        async def send(self, frame):
            raise RuntimeError("boom")

    class Client:
        welcomed = True
        doc_id = "doc1"

    net = N.Network(ping_every=0.01)
    conn = N._Conn(Client())
    with caplog.at_level("WARNING", logger="openswx.collab"):
        asyncio.run(net._pings(conn, Ws()))
    assert "pinging doc1 failed: RuntimeError" in caplog.text


def test_a_damaged_blob_file_is_treated_as_missing(tmp_path):
    long = "q" * 40_000
    out = B.Blobs(tmp_path / "blobs").externalize({"brep": long})
    f = tmp_path / "blobs" / sha(long)
    f.write_bytes(b"q" * 39_999 + b"r")  # (damaged on disk: no longer the bytes of its hash)
    fresh = B.Blobs(tmp_path / "blobs")
    with pytest.raises(B.MissingBlob):
        fresh.internalize(out)
    assert not fresh.has(sha(long)) and not f.exists()  # (moved aside: fetched or written again)
    assert (tmp_path / "blobs" / f".{sha(long)}.damaged").exists()
    fresh.externalize({"brep": long})  # (written again from the string)
    assert fresh.internalize(out) == {"brep": long}


def test_blob_bytes_that_are_not_utf8_are_treated_as_missing(tmp_path):
    data = b"\xff\xfe" * 10_000
    bad = hashlib.sha256(data).hexdigest()
    blobs = B.Blobs(tmp_path / "blobs")
    blobs.put(bad, data)  # (its hash matches: the bytes are just not text)
    ref = {"brep": {"$blob": bad, "len": 20_000}}
    with pytest.raises(B.MissingBlob):
        blobs.internalize(ref)
    assert blobs.internalize(ref, strict=False) == ref and not blobs.has(bad)


def test_a_project_id_is_quoted_in_blob_urls():
    seen = []

    def server(request):
        seen.append(request.url.raw_path)
        return httpx.Response(200, json=[])

    h = B.Http(transport=httpx.MockTransport(server))
    asyncio.run(h.missing(SERVER, "tok", "p/../x?y", ["a" * 64]))
    assert seen == [b"/api/projects/p%2F..%2Fx%3Fy/blobs/missing"]


# ------------------------------------------------------------------------------------- blob files left over


def test_an_imported_body_given_up_leaves_the_store_and_one_still_used_stays(monkeypatch, tmp_path):
    from openswx.collab import commands_collab
    net = FakeNet()
    doc = small_part()
    c = share(net, doc)
    net.drop("doc1")
    S.import_file(str(brep_file(tmp_path)))
    body = sha(imported(doc)["params"]["brep"])
    folder = c.store.blob_folder
    assert (folder / body).is_file()
    with c.mu:
        assert c._snapshot()
    assert (folder / body).is_file()  # (the change waiting refers to it)
    monkeypatch.setattr(B, "GC_GRACE", 0.0)
    res = commands_collab.collab_discard_held()  # (given up: a copy is kept, with the body in it)
    kept = imported(json.loads(open(res["copy"], encoding="utf-8").read()))["params"]["brep"]
    assert res["discarded"] == 1 and isinstance(kept, str) and sha(kept) == body  # (in the copy: never lost)
    assert not any(f["type"] == "import" for f in doc.features)
    with c.mu:
        assert c._snapshot()
    assert not (folder / body).exists()  # (nothing refers to it any more)


def test_a_refused_import_s_body_stays_for_its_sync_issue(monkeypatch, tmp_path):
    from openswx.collab import issues
    net = FakeNet()
    doc = small_part()
    c = share(net, doc)
    S.import_file(str(brep_file(tmp_path)))
    body = sha(imported(doc)["params"]["brep"])
    [ch] = net.changes("doc1")
    c.on_frame(rejected(ch["change_id"], "invalid", message="no"))
    settle(c)
    [it] = [i for i in issues.mine(HOST) if i["kind"] == "refused"]
    monkeypatch.setattr(B, "GC_GRACE", 0.0)
    with c.mu:
        assert c._snapshot()
    assert (c.store.blob_folder / body).is_file()
    _base, yours = issues.versions(HOST, it["id"])
    assert sha(imported(c.blobs.internalize(yours))["params"]["brep"]) == body  # (Apply again still has it)
