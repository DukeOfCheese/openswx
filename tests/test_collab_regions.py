"""Tests: each organisation's requests go to its region (openswx/collab/regions.py).

Two sorts of fake server. `World` stands in for the network under httpx (every request of every HTTP client is
seen, whatever its host, so "the token went nowhere else" can be asserted). `Live` is a real loopback server
(HTTP and WebSocket on one port) for the WebSocket, the blob client and redirects.
"""
import asyncio
import json
import socket
import threading

import pytest

httpx = pytest.importorskip("httpx")
pytest.importorskip("websockets")

from openswx import session as S  # noqa: E402
from openswx.collab import auth, blobs, ids, net, regions  # noqa: E402
from openswx.core.document import PartDocument  # noqa: E402

A = "https://collab.example.com"
B = "https://us-1.example.com"
C = "https://eu-1.example.com"
TOKEN = "s3cret-t0ken-value"
USER = {"id": "u1", "name": "Ada"}


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENSWX_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("OPENSWX_DOCUMENTS", str(tmp_path / "docs"))
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    ids._forget()
    auth._POOL.clear()
    regions._ALL.clear()
    yield
    auth._POOL.clear()
    regions._ALL.clear()
    ids._forget()


def sign_in(server=A, token=TOKEN):
    auth._remember(server, {"token": token, "user": USER})


def restart():
    """What a new run of openswx has: the files, nothing in memory."""
    auth._POOL.clear()
    regions._ALL.clear()


# --------------------------------------------------------------------------------------------- the fake network


class World:
    """Fake servers behind httpx. `directory` answers /api/server, /api/orgs and /api/me; `orgs` says which host
    holds which organisation. Every request is kept in `seen` as (method, origin, path, authorization, body)."""

    def __init__(self, listed=(("home", A), ("us", B)), orgs=(("oa", A), ("ob", B)), directory=A):
        self.directory = directory
        self.listed = [{"id": i, "name": i.upper(), "api_base": u} for i, u in listed]
        self.orgs = dict(orgs)  # org id -> the base it lives at
        self.said = {}  # org id -> what /api/orgs says its api_base is (default: where it lives)
        self.seen = []
        self.down = set()  # (hosts that cannot be reached)
        self.wrong = {}  # path -> the api_base a 421 gives, whatever host asks
        self.invite_at = B

    def __call__(self, request):
        host = f"{request.url.scheme}://{request.url.netloc.decode()}"
        body = request.read()
        path = request.url.path
        self.seen.append((request.method, host, path, request.headers.get("authorization"), body))
        if request.url.host in self.down:
            raise httpx.ConnectError("down", request=request)
        return self.answer(request.method, host, path, body)

    def answer(self, method, host, path, body):
        def wrong(base):
            return httpx.Response(421, json={"detail": {"code": "wrong_region", "message": "another region",
                                                        "api_base": base}})
        gone = httpx.Response(404, json={"detail": "not found"})
        if path in self.wrong:
            return wrong(self.wrong[path])
        seg = path.split("/")[1:]
        if host == self.directory:
            if path == "/api/server":
                return httpx.Response(200, json={"protocol": 2, "regions": self.listed})
            rows = [{"id": o, "name": o, "role": "owner", "region": "r", "api_base": self.said.get(o, base)}
                    for o, base in self.orgs.items()]
            if path == "/api/orgs" and method == "GET":
                return httpx.Response(200, json=rows)
            if path == "/api/me":
                return httpx.Response(200, json={"id": "u1", "orgs": rows})
        if path == "/api/invites/accept":
            return httpx.Response(200, json={"org": "ob", "role": "member"}) if host == self.invite_at else gone
        if seg[:2] == ["api", "orgs"] and len(seg) > 2:
            org = seg[2]
            if org not in self.orgs:
                return gone
            if self.orgs[org] != host:
                return wrong(self.orgs[org])
            if method == "POST":
                return httpx.Response(200, json={"id": "p-new", "org_id": org})
            return httpx.Response(200, json=[{"id": "p" + org[1:], "name": "P", "org_id": org, "role": "owner"}])
        if len(seg) > 2 and seg[1] in ("projects", "documents", "folders"):
            letter = seg[2][1:2]  # (ids name their organisation: "pb", "db", "fb")
            if self.orgs.get("o" + letter) != host:
                return gone
            if seg[1] == "projects" and seg[-1] == "documents":
                return httpx.Response(200, json=[{"id": "d" + letter, "project_id": seg[2], "name": "Block"}])
            if seg[1] == "projects" and seg[-1] == "folders":
                return httpx.Response(200, json=[{"id": "f" + letter, "name": "F"}])
            if seg[1] == "documents" and len(seg) == 3:
                return httpx.Response(200, json={"id": seg[2], "project_id": "p" + letter, "name": "Block"})
            return httpx.Response(200, json={})
        return gone

    def tokens_at(self):
        """The hosts that got the token."""
        return {host for _m, host, _p, got, _b in self.seen if got}

    def at(self, host):
        return [(m, p) for m, h, p, _a, _b in self.seen if h == host]


@pytest.fixture
def world(monkeypatch):
    w = World()
    monkeypatch.setattr(regions, "_direct", lambda: httpx.MockTransport(w))
    return w


def get(path, server=A, **kw):
    with auth.shared(server) as c:
        return c.get(path, **kw)


def list_everything():
    """What the Cloud root does: the organisations, their projects, their documents."""
    for org in get("/api/orgs").json():
        for p in get(f"/api/orgs/{org['id']}/projects").json():
            get(f"/api/projects/{p['id']}/documents")


# ------------------------------------------------------------------------------------------------------ routing


def test_each_organisations_requests_go_to_its_region(world):
    sign_in()
    list_everything()
    with auth.shared(A) as c:
        assert c.get("/api/projects/pb/folders").status_code == 200
        assert c.patch("/api/folders/fb", json={"name": "G"}).status_code == 200
        assert c.get("/api/documents/db/history", params={"after": 1}).status_code == 200
        assert c.put("/api/projects/pb/blobs/" + "0" * 64, content=b"x").status_code == 200
        c.get("/api/me")
        c.get("/api/me/providers")
    at_b = {p for _m, p in world.at(B)}
    assert {"/api/orgs/ob/projects", "/api/projects/pb/documents", "/api/projects/pb/folders", "/api/folders/fb",
            "/api/documents/db/history", "/api/projects/pb/blobs/" + "0" * 64} <= at_b
    assert all(p not in ("/api/orgs", "/api/server") and not p.startswith(("/api/me", "/api/auth")) for p in at_b)
    at_a = {p for _m, p in world.at(A)}
    assert {"/api/me", "/api/me/providers", "/api/orgs", "/api/orgs/oa/projects", "/api/projects/pa/documents"} <= at_a
    assert not any("pb" in p or "/ob" in p or "db" in p for p in at_a)
    assert all(a == f"Bearer {TOKEN}" for _m, _h, p, a, _b in world.seen if p != "/api/server" or a)


def test_the_new_address_has_its_own_host_header_and_query(world, monkeypatch):
    seen = []
    w = World()

    def spy(request):
        seen.append((request.headers["host"], str(request.url)))
        return w(request)
    monkeypatch.setattr(regions, "_direct", lambda: httpx.MockTransport(spy))
    sign_in()
    get("/api/orgs")
    get("/api/documents/db")
    seen.clear()
    get("/api/documents/db/history", params={"after": 3})
    assert seen == [("us-1.example.com", B + "/api/documents/db/history?after=3")]


def test_a_server_under_a_path_keeps_region_paths_right(world):
    world.directory = A
    r = regions.of(A + "/collab")
    r.allow([{"id": "us", "api_base": B + "/eu/"}])
    r.learn_orgs([{"id": "ob", "api_base": B + "/eu"}])
    t = regions.RegionTransport(A + "/collab")
    with httpx.Client(base_url=A + "/collab", transport=t) as c:
        c.get("/api/orgs/ob/projects")
    assert world.seen[-1][1:3] == (B, "/eu/api/orgs/ob/projects")


# ----------------------------------------------------------------------------------------- where the token goes


@pytest.mark.parametrize("bad", ["https://evil.example", "http://us-1.example.com",
                                 "https://us-1.example.com.evil.example", "https://us-1.example.com@evil.example",
                                 "https://evil.example@us-1.example.com", "https://us-1.example.com:8443",
                                 "https://us-1.example.com/other", "https://us-1.example.co", "ftp://us-1.example.com",
                                 "//us-1.example.com", "https://us-1.example.com?x=1", "", "https://[", 7, None])
def test_a_token_is_never_sent_to_an_address_the_server_did_not_list(world, bad):
    sign_in()
    world.orgs["ob"] = A  # (whatever /api/orgs says, ob is really here)
    world.said["ob"] = bad
    get("/api/orgs")
    assert get("/api/orgs/ob/projects").status_code == 200
    assert world.seen[-1][1] == A
    assert world.tokens_at() <= {A, B}
    assert not any(h != A for _m, h, p, _a, _b in world.seen if p.startswith("/api/orgs/ob"))


@pytest.mark.parametrize("bad", ["https://evil.example", "http://us-1.example.com",
                                 "https://us-1.example.com.evil.example", "https://us-1.example.com@evil.example"])
def test_a_421_to_an_unlisted_address_is_reported_not_followed(world, bad):
    sign_in()
    world.wrong["/api/orgs/oa/projects"] = bad
    r = get("/api/orgs/oa/projects")
    assert r.status_code == 421 and r.json()["detail"]["code"] == "wrong_region"
    assert [h for _m, h, p, _a, _b in world.seen if p == "/api/orgs/oa/projects"] == [A]
    assert world.tokens_at() == {A}


@pytest.mark.parametrize("listed", ["http://us-1.example.com", "https://u:p@us-1.example.com", "ws://127.0.0.1:1",
                                    "https://us-1.example.com#f", "us-1.example.com"])
def test_an_unsafe_address_is_not_allowed_even_when_listed(listed):
    r = regions.of(A)
    r.allow([{"id": "us", "api_base": listed}])
    assert not r.moved("/api/orgs/ob", listed)
    r.learn_orgs([{"id": "ob", "api_base": listed}])
    assert r.base_for("/api/orgs/ob") == A


@pytest.mark.parametrize("listed", ["http://127.0.0.1:8001", "http://localhost:8001", "http://[::1]:8001", B])
def test_https_and_loopback_addresses_are_allowed(listed):
    r = regions.of(A)
    r.allow([{"id": "us", "api_base": listed}])
    r.learn_orgs([{"id": "ob", "api_base": listed.upper().replace("HTTP", "http") + "/"}])
    assert r.base_for("/api/orgs/ob") == listed


def test_the_default_port_is_the_same_address():
    r = regions.of(A)
    r.allow([{"id": "us", "api_base": B}])
    r.learn_orgs([{"id": "ob", "api_base": "HTTPS://US-1.Example.com:443/"}])
    assert r.base_for("/api/orgs/ob") == B


def test_a_request_to_another_host_loses_the_token(world):
    sign_in()
    get("/api/orgs")
    for url in ("https://evil.example/api/orgs", "http://us-1.example.com/api/orgs/ob",
                "https://us-1.example.com.evil.example/api/x", "https://us-1.example.com:8443/api/x"):
        get(url)
        assert world.seen[-1][3] is None, url
    get(B + "/api/orgs/ob/projects")
    assert world.seen[-1][3] == f"Bearer {TOKEN}"


def test_a_redirect_is_not_followed(world, monkeypatch):
    seen = []

    def moved(request):
        seen.append(request.url.host)
        return httpx.Response(307, headers={"Location": "https://evil.example/api/orgs"})
    monkeypatch.setattr(regions, "_direct", lambda: httpx.MockTransport(moved))
    sign_in()
    assert get("/api/orgs").status_code == 307
    with auth.http(A) as c:
        assert c.get("/api/orgs").status_code == 307
    assert set(seen) == {"collab.example.com"}


def test_the_network_token_is_for_the_server_and_its_regions_only(world):
    sign_in()
    get("/api/orgs")
    assert net.default_token(A) == TOKEN and net.default_token(B) == TOKEN
    for other in ("https://evil.example", "http://us-1.example.com", "https://us-1.example.com.evil.example",
                  "https://us-1.example.com@evil.example", "https://us-1.example.com/x", None, ""):
        assert net.default_token(other) is None, other


# -------------------------------------------------------------------------------------------------------- 421


def test_a_421_corrects_the_address_and_repeats_once(world):
    sign_in()
    get("/api/orgs")
    world.orgs["oa"] = B  # (the organisation's address changed since it was listed)
    with auth.shared(A) as c:
        r = c.post("/api/orgs/oa/projects", json={"name": "New"})
    assert r.status_code == 200
    posts = [(h, b) for m, h, p, _a, b in world.seen if m == "POST"]
    assert [h for h, _b in posts] == [A, B]
    assert json.loads(posts[1][1]) == {"name": "New"} and posts[0][1] == posts[1][1]
    assert regions.of(A).base_for("/api/orgs/oa/projects") == B
    get("/api/orgs/oa/projects")
    assert world.seen[-1][1] == B


def test_a_second_421_is_reported_not_followed(world):
    sign_in()
    get("/api/orgs")
    world.wrong["/api/orgs/oa/projects"] = B
    r = get("/api/orgs/oa/projects")
    assert r.status_code == 421
    assert [h for _m, h, p, _a, _b in world.seen if p == "/api/orgs/oa/projects"] == [A, B]


def test_a_421_naming_the_same_address_is_not_repeated(world):
    sign_in()
    world.wrong["/api/orgs/oa/projects"] = A
    assert get("/api/orgs/oa/projects").status_code == 421
    assert len([1 for _m, _h, p, _a, _b in world.seen if p == "/api/orgs/oa/projects"]) == 1


def test_a_421_before_anything_was_listed_asks_the_server_for_its_regions(world):
    sign_in()
    assert get("/api/orgs/ob/projects").status_code == 200
    assert [(h, p) for _m, h, p, _a, _b in world.seen] == [
        (A, "/api/orgs/ob/projects"), (A, "/api/server"), (B, "/api/orgs/ob/projects")]
    assert world.seen[1][3] is None


@pytest.mark.parametrize("path", ["/api/auth/login", "/api/me", "/api/server"])
def test_a_421_never_sends_account_requests_elsewhere(world, path):
    sign_in()
    get("/api/orgs")
    world.wrong[path] = B
    with auth.shared(A) as c:
        assert c.post(path, json={"password": "pw"}).status_code == 421
    assert not any(p == path for _m, p in world.at(B))


def test_creating_an_organisation_follows_the_421_to_its_region(world, monkeypatch):
    w = World()

    def server(request):
        if request.method == "POST" and request.url.path == "/api/orgs":
            body = request.read()
            w.seen.append(("POST", str(request.url.host), "/api/orgs", None, body))
            if request.url.host == "collab.example.com":
                return httpx.Response(421, json={"detail": {"code": "wrong_region", "api_base": B}})
            return httpx.Response(200, json={"id": "onew", "name": "N", "api_base": B})
        return w(request)
    monkeypatch.setattr(regions, "_direct", lambda: httpx.MockTransport(server))
    sign_in()
    with auth.shared(A) as c:
        assert c.post("/api/orgs", json={"name": "N", "region": "us"}).status_code == 200
    posts = [(h, b) for m, h, p, _a, b in w.seen if m == "POST"]
    assert [h for h, _b in posts] == ["collab.example.com", "us-1.example.com"] and posts[0][1] == posts[1][1]
    assert regions.of(A).base_for("/api/orgs") == A  # (the list stays with the signed-in server)
    assert regions.of(A).base_for("/api/orgs/onew/projects") == B


def test_a_streamed_upload_after_a_421_is_sent_whole(world):
    sign_in()
    get("/api/orgs")
    world.orgs["oa"] = B

    def chunks():
        yield b"one,"
        yield b"two,"
        yield b"three"
    with auth.shared(A) as c:
        assert c.post("/api/orgs/oa/projects", content=chunks()).status_code == 200
    assert [(h, b) for m, h, _p, _a, b in world.seen if m == "POST"] == [(A, b"one,two,three"), (B, b"one,two,three")]


# ------------------------------------------------------------------------------------------------- what is kept


def test_what_was_learned_survives_a_restart(world):
    sign_in()
    list_everything()
    with auth.shared(A) as c:
        c.get("/api/projects/pb/folders")
    restart()
    world.seen.clear()
    get("/api/documents/db")
    get("/api/projects/pb/documents")
    with auth.shared(A) as c:
        c.patch("/api/folders/fb", json={"name": "G"})
    assert [h for _m, h, _p, _a, _b in world.seen] == [B, B, B]
    saved = (auth.folder() / "regions.json").read_text(encoding="utf-8")
    assert TOKEN not in saved


def test_the_learning_calls_of_the_interface(tmp_path):
    r = regions.of(A)
    assert regions.of(A + "/") is r
    r.allow([{"id": "us", "api_base": B}])
    r.learn_orgs([{"id": "ob", "api_base": B}])
    r.learn_project("p9", "ob")
    r.learn_document("d9", "p9")
    for path in ("/api/orgs/ob", "/api/projects/p9/blobs", "/api/documents/d9/ws"):
        assert r.base_for(path) == B
    assert r.base_for("/api/documents/unknown") == A
    assert r.base_for("/api/server") == A


def test_a_part_kept_from_before_is_found_before_anything_was_listed(world):
    """A new sign-in, nothing listed: the WebSocket of a kept part must not go to the wrong address (which would
    close it as gone)."""
    sign_in()
    assert regions.of(A).locate("db", TOKEN)
    assert regions.of(A).base_for("/api/documents/db/ws") == B


def test_signing_out_forgets_the_regions(world):
    sign_in()
    list_everything()
    auth.forget()
    assert regions.of(A).base_for("/api/documents/db") == A
    assert net.default_token(B) is None
    restart()
    assert regions.of(A).base_for("/api/documents/db") == A
    assert B not in (auth.folder() / "regions.json").read_text(encoding="utf-8")


def test_a_document_not_learned_is_looked_for_in_the_other_regions(world):
    sign_in()
    r = get("/api/documents/db")  # (a new sign-in: nothing listed yet)
    assert r.status_code == 200
    assert regions.of(A).base_for("/api/documents/db") == B
    assert regions.of(A).base_for("/api/projects/pb/blobs") == B


def test_a_missing_document_stays_missing(world):
    sign_in()
    assert get("/api/documents/dz").status_code == 404
    assert world.tokens_at() == {A, B}


def test_a_document_that_may_be_in_an_unreachable_region_is_not_called_gone(world):
    sign_in()
    world.down.add("us-1.example.com")
    with pytest.raises(httpx.ConnectError):
        get("/api/documents/db")


def test_a_server_without_regions_is_as_before(world, monkeypatch):
    w = World(listed=(), orgs=(("oa", A), ("ob", A)))
    w.said = {"oa": None, "ob": None}
    monkeypatch.setattr(regions, "_direct", lambda: httpx.MockTransport(w))
    sign_in()
    list_everything()
    get("/api/documents/da")
    assert {h for _m, h, _p, _a, _b in w.seen} == {A}
    assert not any(p == "/api/server" for _m, p in w.at(A))
    assert not (auth.folder() / "regions.json").exists()
    assert get("/api/documents/dz").status_code == 404


def test_a_region_the_server_stops_listing_gets_nothing_more(world):
    sign_in()
    list_everything()
    restart()
    world.listed = []
    world.orgs["ob"] = A
    world.said["ob"] = None
    get("/api/orgs")
    world.seen.clear()
    get("/api/documents/db")
    assert world.tokens_at() == {A}


# ------------------------------------------------------------------------------------------------ the commands


def command(cmd, **args):
    pytest.importorskip("openswx_collab_core")
    return S.call(cmd, args)


@pytest.mark.parametrize("code", ["tok123", A + "/invite/tok123", B + "/invite/tok123"])
def test_an_invite_for_another_region_is_accepted_after_sign_in(world, code):
    sign_in()
    assert command("collab_accept_invite", code=code) == {"org": "ob", "role": "member"}
    accepted = [(h, b) for _m, h, p, _a, b in world.seen if p == "/api/invites/accept"]
    assert accepted[-1][0] == B and json.loads(accepted[-1][1]) == {"token": "tok123"}


def test_an_invite_link_to_an_unlisted_host_goes_to_the_server_only(world):
    sign_in()
    world.invite_at = A
    command("collab_accept_invite", code="https://evil.example/invite/tok123")
    assert world.tokens_at() == {A}


def test_an_unknown_invite_is_still_refused(world):
    sign_in()
    world.invite_at = None
    with pytest.raises(S.CommandError, match="accepting the invitation"):
        command("collab_accept_invite", code="nope")


def test_creating_an_organisation_asks_which_region_when_there_are_several(world):
    sign_in()
    with pytest.raises(S.CommandError, match="region=.*home.*us"):
        command("collab_create_org", name="N")
    assert not any(m == "POST" for m, *_ in world.seen)
    with pytest.raises(S.CommandError):  # (the fake has no such route: what matters is what was sent)
        command("collab_create_org", name="N", region="US")
    assert json.loads([b for m, _h, _p, _a, b in world.seen if m == "POST"][-1]) == {"name": "N", "region": "us"}


@pytest.mark.parametrize("listed, sent", [((("us", B),), {"name": "N", "region": "us"}), ((), {"name": "N"})])
def test_creating_an_organisation_does_not_ask_with_one_region_or_none(world, listed, sent):
    world.listed = [{"id": i, "name": i, "api_base": u} for i, u in listed]
    sign_in()
    with pytest.raises(S.CommandError):
        command("collab_create_org", name="N")
    assert json.loads([b for m, _h, _p, _a, b in world.seen if m == "POST"][0]) == sent


def test_members_name_the_region_only_when_there_are_several(world, monkeypatch):
    w = World()

    def server(request):
        if request.url.path.endswith(("/members", "/invites")):
            return httpx.Response(200, json=[])
        return w(request)
    monkeypatch.setattr(regions, "_direct", lambda: httpx.MockTransport(server))
    original = w.answer

    def answer(method, host, path, body):
        r = original(method, host, path, body)
        if path == "/api/orgs":
            rows = [{**o, "region": "us"} for o in r.json()]
            return httpx.Response(200, json=rows)
        return r
    w.answer = answer
    sign_in()
    assert command("collab_members", org="ob")["org"]["region_name"] == "US"
    w.listed = w.listed[1:]
    restart()
    assert "region_name" not in command("collab_members", org="ob")["org"]


# ------------------------------------------------------------------------------------------------ real servers


class Live:
    """A loopback server, HTTP and WebSocket on one port."""

    def __init__(self):
        import uvicorn
        self.seen: list = []  # (method or "WS", path, authorization, body or first frame)
        self.answer = lambda method, path, body: (200, {})
        self.redirect = None
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        self.port = s.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self.server = uvicorn.Server(uvicorn.Config(self.app, log_level="error", lifespan="off", ws="websockets-sansio", interface="asgi3"))
        self.thread = threading.Thread(target=lambda: asyncio.run(self.server.serve([s])), daemon=True)
        self.thread.start()
        while not self.server.started:
            threading.Event().wait(0.01)

    async def app(self, scope, receive, send):
        path = scope["path"]
        headers = dict(scope["headers"])
        given = headers.get(b"authorization", b"").decode() or None
        if scope["type"] == "websocket":
            await receive()
            if self.redirect:
                await send({"type": "websocket.http.response.start", "status": 302,
                            "headers": [(b"location", self.redirect.encode())]})
                await send({"type": "websocket.http.response.body", "body": b""})
                return
            await send({"type": "websocket.accept"})
            got = await receive()
            self.seen.append(("WS", path, given, got.get("bytes")))
            while (await receive())["type"] != "websocket.disconnect":
                pass
            return
        body = b""
        while True:
            m = await receive()
            body += m.get("body", b"")
            if not m.get("more_body"):
                break
        self.seen.append((scope["method"], path, given, body))
        status, answer = self.answer(scope["method"], path, body)
        data = answer if isinstance(answer, bytes) else json.dumps(answer).encode()
        await send({"type": "http.response.start", "status": status, "headers": [(b"content-length", str(len(data)).encode())]})
        await send({"type": "http.response.body", "body": data})

    def close(self):
        self.server.should_exit = True
        self.thread.join(10)


@pytest.fixture
def two():
    a, b = Live(), Live()
    listed = [{"id": "home", "name": "Home", "api_base": a.url}, {"id": "us", "name": "US", "api_base": b.url}]

    def directory(method, path, body):
        if path == "/api/server":
            return 200, {"regions": listed}
        if path == "/api/orgs":
            return 200, [{"id": "ob", "name": "B", "api_base": b.url}]
        return 404, {}

    def region(method, path, body):
        if path == "/api/orgs/ob/projects":
            return 200, [{"id": "pb", "name": "P", "org_id": "ob"}]
        if path == "/api/projects/pb/documents":
            return 200, [{"id": "db", "name": "Block"}]
        if path == "/api/documents/db":
            return 200, {"id": "db", "project_id": "pb"}
        if path.endswith("/blobs/missing"):
            return 200, json.loads(body)
        if "/blobs/" in path:
            return 200, b"the bytes"
        return 404, {}
    a.answer, b.answer = directory, region
    yield a, b
    a.close()
    b.close()


class Part:
    def __init__(self, server, doc_id="db"):
        self.server, self.doc_id = server, doc_id
        self.states = []
        self.blobs = None

    def hello(self, token, app):
        return b"hello " + token.encode()

    def on_frame(self, frame):
        pass

    def on_disconnected(self):
        pass

    def on_state(self, state, message=None):
        self.states.append((state, message))


def wait_for(cond, timeout=10.0):
    for _ in range(int(timeout / 0.02)):
        if cond():
            return
        threading.Event().wait(0.02)
    raise AssertionError("timed out")


def connect(part):
    n = net.Network(first_delay=0.05, max_delay=0.05)
    n.attach(part)
    return n


def test_the_websocket_and_blobs_of_an_organisation_reach_its_region(two):
    a, b = two
    sign_in(a.url)
    with auth.shared(a.url) as c:
        for path in ("/api/orgs", "/api/orgs/ob/projects", "/api/projects/pb/documents"):
            assert c.get(path).status_code == 200
    n = connect(Part(a.url))
    try:
        wait_for(lambda: any(s[0] == "WS" for s in b.seen))
    finally:
        n.stop()
    assert ("WS", "/api/documents/db/ws", None, b"hello " + TOKEN.encode()) in b.seen
    data = b"the bytes"

    async def transfer():
        http = blobs.Http()
        sha = blobs.sha_of(data)
        assert await http.missing(a.url, TOKEN, "pb", [sha]) == [sha]
        await http.put(a.url, TOKEN, "pb", sha, data)
        assert await http.get(a.url, TOKEN, "pb", sha) == data
    asyncio.run(transfer())
    assert [m for m, p, _a, _b in b.seen if "/blobs/" in p] == ["POST", "PUT", "GET"]
    assert not any("/blobs/" in p or s == "WS" or "documents/db" in p for s, p, _a, _b in a.seen)


def test_a_websocket_of_a_document_not_learned_finds_its_region_first(two):
    a, b = two
    sign_in(a.url)
    with auth.shared(a.url) as c:
        c.get("/api/orgs")
    n = connect(Part(a.url))
    try:
        wait_for(lambda: any(s[0] == "WS" for s in b.seen))
    finally:
        n.stop()
    assert not any(s[0] == "WS" for s in a.seen)


@pytest.mark.parametrize("where", ["elsewhere", "listed"])
def test_a_websocket_redirect_is_followed_to_a_listed_address_only(two, where):
    a, b = two
    evil = Live()
    try:
        sign_in(a.url)
        with auth.shared(a.url) as c:
            for path in ("/api/orgs", "/api/orgs/ob/projects", "/api/projects/pb/documents"):
                c.get(path)
        target = evil if where == "elsewhere" else a
        b.redirect = f"ws://127.0.0.1:{target.port}/api/documents/db/ws"
        part = Part(a.url)
        n = connect(part)
        try:
            if where == "listed":
                wait_for(lambda: any(s[0] == "WS" for s in a.seen))
            else:
                wait_for(lambda: sum(1 for s, _m in part.states if s == "offline") >= 2)
        finally:
            n.stop()
        assert not evil.seen
    finally:
        evil.close()


def test_a_blob_client_follows_no_redirect(two):
    a, b = two
    sign_in(a.url)
    regions.of(a.url).allow([{"id": "us", "api_base": b.url}])
    regions.of(a.url).learn_orgs([{"id": "ob", "api_base": b.url}])
    regions.of(a.url).learn_project("pb", "ob")
    b.answer = lambda method, path, body: (307, {})
    with pytest.raises(blobs.TransferError):
        asyncio.run(blobs.Http().put(a.url, TOKEN, "pb", "0" * 64, b"x"))
    assert not a.seen


def test_offline_open_does_not_need_the_regions(world):
    """A cloud part of another region, opened here before and then with no connection at all (a new run): it opens
    from this computer."""
    pytest.importorskip("openswx_collab_core")
    pytest.importorskip("msgpack")
    from collab_fakes import FakeNet, welcome, wire

    from openswx.collab import doc as D
    part = PartDocument()
    content = wire(D.plain(part.to_dict()))
    fake = FakeNet()
    fake.on_attach = lambda c: None if world.down else fake.connect(c.doc_id, welcome(0, content=content))
    D.set_network(fake)
    try:
        sign_in()
        list_everything()
        S.collab_open(document_id="db")
        assert world.seen[-1][1] == B
        D.CLIENTS["db"].close()
        S.APP.documents.clear()
        S.APP.active = None
        restart()
        world.down |= {"collab.example.com", "us-1.example.com"}
        assert S.collab_open(document_id="db")["document_id"] == "db"
    finally:
        for c in list(D.CLIENTS.values()):
            c.close()
        D.set_network(None)


@pytest.mark.parametrize("doc", ["db", "dz"])
def test_with_no_connection_nothing_is_called_not_found(world, doc):
    sign_in()
    list_everything()
    restart()
    world.down |= {"collab.example.com", "us-1.example.com"}
    with pytest.raises(httpx.ConnectError):
        get(f"/api/documents/{doc}")
