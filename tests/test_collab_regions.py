"""Tests: each organisation's requests go to its region (openswx/collab/regions.py).

Two sorts of fake server. `World` stands in for the network under httpx (every request of every HTTP client is
seen, whatever its host, so "the token went nowhere else" can be asserted). `Live` is a real loopback server
(HTTP and WebSocket on one port) for the WebSocket, the blob client and redirects.
"""
import asyncio
import json
import re
import socket
import threading
import time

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
IDS = {A: "home", B: "us", C: "eu"}  # (the region at each address)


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
        self.split = bool(self.listed)  # (False: one database, where `region` and `api_base` are both null)
        self.orgs = dict(orgs)  # org id -> the base it lives at
        self.said = {}  # org id -> what /api/orgs says its api_base is (default: where it lives)
        self.seen = []
        self.down = set()  # (hosts that cannot be reached)
        self.wrong = {}  # path -> the api_base a 421 gives, whatever host asks
        self.invite_at = B
        self.status = {}  # (host -> the status it answers everything with)
        self.server_status = None  # (what GET /api/server answers instead)
        self.server_body = None  # (the JSON GET /api/server answers instead)
        self.plain = set()  # (hosts whose proxy answers a plain-text 404 about projects, documents and so on)

    def __call__(self, request):
        host = f"{request.url.scheme}://{request.url.netloc.decode()}"
        body = request.read()
        path = request.url.path
        self.seen.append((request.method, host, path, request.headers.get("authorization"), body))
        if request.url.host in self.down:
            raise httpx.ConnectError("down", request=request)
        if path == "/api/server" and self.server_status:
            return httpx.Response(self.server_status, json={"detail": "busy"})
        if path == "/api/server" and self.server_body is not None:
            return httpx.Response(200, json=self.server_body)
        if request.url.host in self.plain and len(path.split("/")) > 3:
            return httpx.Response(404, text="404 page not found")
        if host in self.status and path != "/api/server":
            return httpx.Response(self.status[host], json={"detail": "x"})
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
            rows = [{"id": o, "name": o, "role": "owner", "region": IDS.get(base, "r") if self.split else None,
                     "api_base": self.said[o] if o in self.said else self.api_base(base)}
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

    def api_base(self, base):
        """As the server says an organisation's address: from the same table as /api/server, so None for a region
        that is not in it."""
        listed = self.listed
        if isinstance(self.server_body, dict):
            listed = self.server_body.get("regions")
        listed = listed if isinstance(listed, list) else []
        return next((r.get("api_base") for r in listed if isinstance(r, dict) and r.get("id") == IDS.get(base)), None)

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
    world.answer = lambda method, host, path, body: httpx.Response(200, json=[])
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


def test_a_redirect_is_not_followed():
    a, evil = Live(), Live()
    try:
        a.answer = lambda method, path, body: (307, {}, {"location": evil.url + "/api/orgs"})
        sign_in(a.url)
        assert get("/api/orgs", a.url).status_code == 307
        with auth.http(a.url) as c:
            assert c.get("/api/orgs").status_code == 307
        assert len(a.seen) == 2 and not evil.seen
    finally:
        a.close()
        evil.close()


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
        self.closes: list = []  # (the close code of each next WebSocket, after its first frame)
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
            if self.closes:
                await send({"type": "websocket.close", "code": self.closes.pop(0)})
                return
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
        status, answer, *more = self.answer(scope["method"], path, body)
        data = answer if isinstance(answer, bytes) else json.dumps(answer).encode()
        extra = [(k.encode(), v.encode()) for k, v in (more[0] if more else {}).items()]
        await send({"type": "http.response.start", "status": status,
                    "headers": [(b"content-length", str(len(data)).encode()), *extra]})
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
        return 404, {"detail": "no such thing"}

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
        return 404, {"detail": "no such thing"}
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


# ------------------------------------------------------------------------------------- "gone" is not guessed


def keep_in_recent(monkeypatch):
    """Cloud._gone, watched."""
    from openswx.collab import store
    forgotten = []
    monkeypatch.setattr(store, "forget_document",
                        lambda host, doc: forgotten.append(doc) or store.Forgotten(store.REMOVED))
    return forgotten


def stat(doc):
    from openswx.files import cloud
    return cloud.root().stat(f"doc:{doc}")


@pytest.mark.parametrize("status", [503, 404, 500])
def test_nothing_is_gone_while_the_region_list_cannot_be_read(world, monkeypatch, status):
    """A new sign-in, or the first run after upgrading (no regions.json), and GET /api/server fails."""
    from openswx.files import cloud
    forgotten = keep_in_recent(monkeypatch)
    sign_in()
    world.server_status = status
    with pytest.raises(cloud.OfflineError):
        stat("db")
    assert not forgotten
    with pytest.raises(httpx.ConnectError):
        get("/api/documents/db")


def test_a_saved_list_is_not_enough_in_a_new_run(world, monkeypatch):
    forgotten = keep_in_recent(monkeypatch)
    sign_in()
    list_everything()
    restart()
    world.server_status = 503
    with pytest.raises(httpx.ConnectError):
        get("/api/documents/dz")
    assert not forgotten


@pytest.mark.parametrize("status", [401, 408, 425, 429, 302, 307, 500, 502, 503])
def test_a_region_that_could_not_be_asked_is_not_a_not_found(world, monkeypatch, status):
    forgotten = keep_in_recent(monkeypatch)
    sign_in()
    world.status[B] = status
    with pytest.raises(httpx.ConnectError):
        get("/api/documents/db")
    assert not forgotten


@pytest.mark.parametrize("status", [400, 403, 409, 413, 422])
def test_a_regions_own_answer_is_given_not_the_first_404(world, status):
    sign_in()
    world.status[B] = status
    assert get("/api/documents/db").status_code == status


@pytest.mark.parametrize("status, expected", [(200, True), (403, True), (404, True), (500, False), (429, False),
                                              (400, False), (409, False)])
def test_before_a_websocket_the_status_counts(world, status, expected):
    sign_in()
    get("/api/orgs")
    if status != 200:
        world.status[B] = status
    assert regions.of(A).locate("db", TOKEN) is expected


def test_before_a_websocket_an_ended_session_is_left_to_the_sign_in(world):
    sign_in()
    get("/api/orgs")
    world.status[A] = 401
    assert regions.of(A).locate("db", TOKEN) is True


def moved_to_eu(world):
    """ob was learned in B, and now lives in C."""
    world.listed = [{"id": i, "name": i.upper(), "api_base": u} for i, u in (("home", A), ("us", B), ("eu", C))]
    sign_in()
    list_everything()
    with auth.shared(A) as c:
        c.get("/api/projects/pb/folders")
    world.orgs["ob"] = C
    world.seen.clear()


@pytest.mark.parametrize("path", ["/api/documents/db", "/api/projects/pb/documents"])
def test_an_organisation_that_moved_is_found_through_what_it_holds(world, path):
    moved_to_eu(world)
    assert get(path).status_code == 200
    assert regions.of(A).base_for(path) == C
    for other in ("/api/documents/db/ws", "/api/projects/pb/blobs", "/api/orgs/ob/projects"):
        assert regions.of(A).base_for(other) == C
    world.seen.clear()
    get(path)
    assert [h for _m, h, *_ in world.seen] == [C]


def test_a_learned_document_that_is_deleted_is_asked_everywhere_and_then_believed(world):
    moved_to_eu(world)
    world.orgs["ob"] = "nowhere"
    assert get("/api/documents/db").status_code == 404
    assert {h for _m, h, *_ in world.seen} == {A, B, C}
    world.down.add("eu-1.example.com")
    with pytest.raises(httpx.ConnectError):
        get("/api/documents/db")


def test_an_unlearned_write_is_found_with_a_get_first(world):
    world.listed = [{"id": i, "name": i, "api_base": u} for i, u in (("home", A), ("us", B), ("eu", C))]
    sign_in()
    world.orgs["ob"] = C
    with auth.shared(A) as c:
        assert c.patch("/api/documents/db", json={"name": "N"}).status_code == 200
    assert [(m, h) for m, h, p, *_ in world.seen if p == "/api/documents/db"] == [
        ("PATCH", A), ("GET", B), ("GET", C), ("PATCH", C)]


# --------------------------------------------------------------------------------------------- the file


def writes(monkeypatch):
    count = []
    real = regions.os.replace
    monkeypatch.setattr(regions.os, "replace", lambda a, b: count.append(str(b)) or real(a, b))
    return count


@pytest.mark.parametrize("what", ["documents", "folders"])
def test_one_answer_writes_the_file_once(world, monkeypatch, what):
    w = World()

    def server(request):
        if request.url.path == f"/api/projects/pb/{what}" and request.url.host == "us-1.example.com":
            return httpx.Response(200, json=[{"id": f"x{n}", "project_id": "pb"} for n in range(2000)])
        return w(request)
    monkeypatch.setattr(regions, "_direct", lambda: httpx.MockTransport(server))
    sign_in()
    get("/api/orgs")
    get("/api/orgs/ob/projects")
    count = writes(monkeypatch)
    assert len(get(f"/api/projects/pb/{what}").json()) == 2000
    assert len([p for p in count if p.endswith("regions.json")]) == 1
    assert regions.of(A).base_for("/api/documents/x1999" if what == "documents" else "/api/folders/x1999") == B


def test_an_organisation_no_longer_listed_loses_its_entries(world):
    sign_in()
    list_everything()
    del world.orgs["ob"]
    get("/api/orgs")
    saved = (auth.folder() / "regions.json").read_text(encoding="utf-8")
    assert not any(f'"{x}"' in saved for x in ("ob", "pb", "db"))


def test_another_account_starts_with_no_routes(world):
    sign_in()
    list_everything()
    auth._remember(A, {"token": "other", "user": {"id": "u2"}})
    assert regions.of(A).base_for("/api/documents/db") == A
    restart()
    assert regions.of(A).base_for("/api/documents/db") == A


def test_the_same_account_keeps_its_routes(world):
    sign_in()
    list_everything()
    sign_in(token="again")
    assert regions.of(A).base_for("/api/documents/db") == B


def test_a_torn_file_is_ignored_and_written_over(world):
    sign_in()
    (auth.folder() / "regions.json").write_text('{"https|collab', encoding="utf-8")
    list_everything()
    restart()
    assert regions.of(A).base_for("/api/documents/db") == B


def test_many_threads_at_once(world):
    sign_in()
    r = regions.of(A)
    r.allow(world.listed)
    r.learn_orgs([{"id": "ob", "api_base": B}])
    failed = []

    def work(n):
        try:
            for i in range(25):
                r.learn_project(f"p{n}-{i}", "ob")
                r.learn_document(f"d{n}-{i}", f"p{n}-{i}")
                assert r.base_for(f"/api/documents/d{n}-{i}") == B
        except Exception as exc:  # noqa: BLE001
            failed.append(exc)
    threads = [threading.Thread(target=work, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert not failed
    restart()
    assert all(regions.of(A).base_for(f"/api/documents/d{n}-24") == B for n in range(8))


def test_another_process_does_not_write_routes_back_after_signing_out(world):
    sign_in()
    list_everything()
    other = regions.Regions(A)  # (what another run of openswx holds: loaded from the same file)
    assert other.base_for("/api/documents/db") == B
    auth.forget()
    other.learn_project("p-new", "ob")
    saved = (auth.folder() / "regions.json").read_text(encoding="utf-8")
    assert B not in saved and '"ob"' not in saved
    assert other.base_for("/api/documents/db") == A


def test_two_processes_share_the_file(world):
    sign_in()
    list_everything()
    one, two_ = regions.Regions(A), regions.Regions(A)
    one.learn_project("p1", "ob")
    two_.learn_project("p2", "ob")
    assert regions.Regions(A).base_for("/api/projects/p2") == B


# --------------------------------------------------------------------------------------------- freshness


def listings_of_server(world):
    return [p for _m, _h, p, *_ in world.seen].count("/api/server")


def test_the_list_is_read_again_after_a_while(world, monkeypatch):
    sign_in()
    get("/api/orgs")
    get("/api/orgs")
    assert listings_of_server(world) == 1
    now = regions.time.monotonic()
    monkeypatch.setattr(regions.time, "monotonic", lambda: now + 3600)
    get("/api/orgs")
    assert listings_of_server(world) == 2


def test_the_list_is_read_again_when_a_region_cannot_be_reached(world):
    sign_in()
    list_everything()
    world.down.add("us-1.example.com")
    world.listed = [{"id": "us", "name": "US", "api_base": C}, {"id": "home", "name": "H", "api_base": A}]
    world.orgs["ob"] = C
    world.seen.clear()
    with pytest.raises(httpx.ConnectError):
        get("/api/documents/db")
    assert listings_of_server(world) == 0
    assert get("/api/documents/db").status_code == 200
    assert listings_of_server(world) == 1
    assert regions.of(A).base_for("/api/documents/db") == C


def test_a_proxy_from_the_environment_is_used(monkeypatch):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    seen = []

    class Proxy(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            seen.append((self.path, self.headers.get("authorization")))
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"[]")

        def log_message(self, *a):
            pass
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Proxy)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        for name in ("http_proxy", "HTTP_PROXY"):
            monkeypatch.setenv(name, f"http://127.0.0.1:{srv.server_address[1]}")
        sign_in("http://collab.test")
        assert get("/api/orgs", "http://collab.test").json() == []
        assert seen == [("http://collab.test/api/orgs", f"Bearer {TOKEN}")]
    finally:
        srv.shutdown()
        srv.server_close()


# -------------------------------------------------------------------------------------------- old servers


def old_server(a):
    """A server of 0.3.0: no `regions`, and organisations without an api_base key."""
    def answer(method, path, body):
        if path == "/api/server":
            return 200, {"protocol": 2}
        if path == "/api/orgs":
            return 200, [{"id": "ob", "name": "B", "role": "owner"}]
        return 404, {}
    a.answer = answer


def log(a):
    return [(m, p) for m, p, _a, _b in a.seen]


@pytest.mark.parametrize("listed_first", [True, False])
def test_reconnecting_to_an_old_server_asks_nothing_more(listed_first):
    a = Live()
    try:
        old_server(a)
        sign_in(a.url)
        if listed_first:
            get("/api/orgs", a.url)
        a.closes = [1012, 1012, 1012]
        n = connect(Part(a.url))
        try:
            wait_for(lambda: log(a).count(("WS", "/api/documents/db/ws")) == 4)
        finally:
            n.stop()
        first = ("GET", "/api/orgs") if listed_first else ("GET", "/api/server")
        assert log(a) == [first] + [("WS", "/api/documents/db/ws")] * 4
    finally:
        a.close()


# ------------------------------------------------------------------------------------- 4404 on a WebSocket


def learned(a):
    with auth.shared(a.url) as c:
        for path in ("/api/orgs", "/api/orgs/ob/projects", "/api/projects/pb/documents"):
            assert c.get(path).status_code == 200


def test_a_websocket_closed_as_gone_is_confirmed_over_http_first(two):
    """The organisation moved: the region it was learned in closes the socket with 4404."""
    a, b = two
    c = Live()
    try:
        sign_in(a.url)
        learned(a)
        c.answer = b.answer
        listed = [{"id": "home", "name": "H", "api_base": a.url}, {"id": "eu", "name": "EU", "api_base": c.url},
                  {"id": "us", "name": "US", "api_base": b.url}]
        regions.of(a.url).allow(listed)
        b.answer = lambda method, path, body: (404, {"detail": "gone"})
        b.closes = [4404]
        part = Part(a.url)
        n = connect(part)
        try:
            wait_for(lambda: any(s[0] == "WS" for s in c.seen))
        finally:
            n.stop()
        assert not any(s == "gone" for s, _m in part.states)
    finally:
        c.close()


def test_a_websocket_closed_as_gone_stops_when_every_region_agrees(two):
    a, b = two
    sign_in(a.url)
    learned(a)
    b.answer = lambda method, path, body: (404, {"detail": "gone"})
    b.closes = [4404]
    part = Part(a.url)
    n = connect(part)
    try:
        wait_for(lambda: any(s == "gone" for s, _m in part.states))
    finally:
        n.stop()
    assert ("GET", "/api/documents/db") in log(a) and ("GET", "/api/documents/db") in log(b)


def test_a_websocket_closed_as_gone_waits_while_a_region_cannot_be_asked(two):
    a, b = two
    sign_in(a.url)
    learned(a)
    b.answer = lambda method, path, body: (503, {})
    b.closes = [4404, 4404]
    part = Part(a.url)
    n = connect(part)
    try:
        wait_for(lambda: log(b).count(("WS", "/api/documents/db/ws")) >= 3)
    finally:
        n.stop()
    assert not any(s == "gone" for s, _m in part.states)


def test_a_websocket_waits_while_nothing_can_be_asked(world):
    """Offline, before anything was listed in this run: no connection is tried, and only /api/server is asked."""
    sign_in()
    world.down |= {"collab.example.com"}
    assert regions.of(A).locate("db", TOKEN) is False
    assert [(h, p) for _m, h, p, *_ in world.seen] == [(A, "/api/server")]
    n = net.Network(first_delay=0.01, max_delay=0.01)
    part = Part(A)
    n.attach(part)
    try:
        wait_for(lambda: sum(1 for s, _m in part.states if s == "offline") >= 3)
    finally:
        n.stop()
    assert not any(s == "connecting" for s, _m in part.states)
    assert {p for _m, _h, p, *_ in world.seen} == {"/api/server"}


# ---------------------------------------------------------------------------------- one region down


@pytest.mark.parametrize("failure", ["down", 502, 503])
def test_one_failing_region_does_not_take_the_other_organisations_down(world, failure):
    sign_in()
    command("collab_projects")

    def fail():
        if failure == "down":
            world.down.add("us-1.example.com")
        else:
            world.status[B] = failure
    fail()
    got = command("collab_projects")
    assert "offline" not in got
    orgs = {o["id"]: o for o in got["orgs"]}
    assert [p["id"] for p in orgs["oa"]["projects"]] == ["pa"] and "unavailable" not in orgs["oa"]
    assert orgs["ob"]["unavailable"] is True and [p["id"] for p in orgs["ob"]["projects"]] == ["pb"]

    from openswx.files import cloud
    root = cloud.root()
    listing = {e.key: e for e in root.list(None)}
    assert listing["org:ob"].sync["offline"] is True and not listing["org:oa"].sync
    assert [e.key for e in root.list("org:ob")] == ["project:pb"]
    with pytest.raises(cloud.OfflineError):
        root.stat("project:not-there")


def test_a_project_is_found_past_a_failing_region_and_never_called_missing(world):
    sign_in()
    world.down.add("us-1.example.com")
    with auth.shared(A) as c:
        from openswx.collab import commands_collab as CC
        assert CC._project(c, "pa")["id"] == "pa"
        with pytest.raises(S.DocumentError, match="cannot"):
            CC._project(c, "pzz")


def test_with_one_region_a_failure_is_the_listings(world):
    world.listed = [{"id": "home", "name": "H", "api_base": A}]
    world.orgs = {"oa": A, "ob": A}
    sign_in()
    command("collab_projects")
    w = world.answer

    def answer(method, host, path, body):
        return httpx.Response(502, json={}) if path == "/api/orgs/ob/projects" else w(method, host, path, body)
    world.answer = answer
    got = command("collab_projects")  # (the whole saved listing, as for a server that does not answer)
    assert got["offline"] is True and "listing projects" in got["error"]


def test_an_invite_asks_the_signed_in_server_once(world):
    sign_in()
    command("collab_accept_invite", code="tok123")
    assert [h for _m, h, p, *_ in world.seen if p == "/api/invites/accept"] == [A, B]
    assert listings_of_server(world) == 1


# ------------------------------------------------------------------------------- what proves that something is gone

HOME = {"id": "home", "name": "H", "api_base": A}
US = {"id": "us", "name": "US", "api_base": B}
EU = {"id": "eu", "name": "EU", "api_base": C}
PLAIN_HTTP = {"id": "us", "name": "US", "api_base": "http://us-1.example.com"}

# (the list before, the list now, the organisations' addresses as learned, is a 404 for db proof, and for dz
# (never learned))
PROOF = {
    "all listed": ([HOME, US], [HOME, US], {"ob": B}, True, True),
    "grew": ([HOME, US], [HOME, US, EU], {"ob": B}, True, True),
    "emptied": ([HOME, US], [], {"ob": B}, False, False),
    "emptied, nothing routed": ([HOME, US], [], {}, False, False),
    "null": ([HOME, US], None, {"ob": B}, False, False),
    "a string": ([HOME, US], "us", {"ob": B}, False, False),
    "an object": ([HOME, US], {"us": B}, {}, False, False),
    "shrank": ([HOME, US], [HOME], {"ob": B}, False, False),
    "shrank, routed to what stays": ([HOME, US], [HOME], {"ob": A}, True, False),
    "a refused address": ([HOME, US], [HOME, PLAIN_HTTP], {"ob": B}, False, False),
    "a refused entry, never learned": ([], [HOME, PLAIN_HTTP], {}, False, False),
    "an entry that is not an object": ([], [HOME, "us"], {}, False, False),
    "a route to an address never listed": ([HOME], [HOME], {"ob": B}, False, False),
    "never any regions": ([], [], {}, True, True),
}


@pytest.mark.parametrize("name", PROOF)
def test_what_proves_that_something_is_gone(name):
    before, now, orgs, db, dz = PROOF[name]
    sign_in()
    r = regions.of(A)
    r.allow(before)
    r.learn_orgs([{"id": o, "api_base": u} for o, u in orgs.items()])
    if orgs:
        r.learn_project("pb", "ob")
        r.learn_document("db", "pb")
    r.allow(now)
    assert r.proves_gone("/api/documents/db") is db
    assert r.proves_gone("/api/documents/dz") is dz
    restart()
    again = regions.of(A)
    again.allow(now)
    assert again.proves_gone("/api/documents/db") is db
    assert again.proves_gone("/api/documents/dz") is dz


WRONG = {"empty": {"regions": []}, "no key": {"protocol": 2}, "null": {"regions": None},
         "not a list": {"regions": "us"}, "without the holder": {"regions": [HOME]},
         "a refused address": {"regions": [HOME, PLAIN_HTTP]}}


def later(monkeypatch):
    now = regions.time.monotonic()
    monkeypatch.setattr(regions.time, "monotonic", lambda: now + 3600)


@pytest.mark.parametrize("when", ["after a restart", "on a reread"])
@pytest.mark.parametrize("wrong", WRONG)
def test_a_wrong_region_list_deletes_nothing(world, monkeypatch, wrong, when):
    from openswx.files import cloud
    forgotten = keep_in_recent(monkeypatch)
    sign_in()
    list_everything()
    world.server_body = WRONG[wrong]
    if when == "after a restart":
        restart()
    else:
        later(monkeypatch)
    for _ in range(2):
        for doc in ("db", "db2"):  # (learned, and never learned: both in B)
            with pytest.raises((cloud.OfflineError, FileNotFoundError)) as e:
                stat(doc)
            assert e.type is cloud.OfflineError
        assert regions.of(A).confirm_gone("db", TOKEN) is False
        restart()
    assert not forgotten


def test_a_proxys_not_found_deletes_nothing(world, monkeypatch):
    from openswx.files import cloud
    forgotten = keep_in_recent(monkeypatch)
    sign_in()
    list_everything()
    world.plain.add("us-1.example.com")
    with pytest.raises(cloud.OfflineError):
        stat("db")
    assert regions.of(A).confirm_gone("db", TOKEN) is False
    with auth.shared(A) as c, pytest.raises(httpx.ConnectError):
        c.delete("/api/documents/db")
    assert not forgotten
    world.plain = {"collab.example.com"}  # (the first one asked, and the document is elsewhere)
    assert get("/api/documents/db").status_code == 200


def test_a_removed_region_ends_once_no_organisation_names_it(world, monkeypatch):
    sign_in()
    list_everything()
    world.listed = [HOME]
    world.orgs = {"oa": A, "ob": A}
    restart()
    assert get("/api/documents/dz").status_code == 404  # (the organisations are read first, and none is in US)
    assert [p for _m, _h, p, *_ in world.seen if p == "/api/orgs"][-1:] == ["/api/orgs"]
    restart()
    assert get("/api/documents/dz").status_code == 404


def test_a_server_that_never_listed_regions_keeps_its_plain_404(world):
    world.server_body, world.split = {"protocol": 2}, False
    world.plain.add("collab.example.com")
    sign_in()
    assert get("/api/documents/dz").status_code == 404
    assert regions.of(A).confirm_gone("dz", TOKEN) is True


# ------------------------------------------------------------------------------------------- 421 in the search


def healthy(monkeypatch, named):
    """oa lives at A, which has no member u9; B says 421 for what A holds."""
    w = World()

    def server(request):
        path = request.url.path
        if request.url.host == "us-1.example.com" and "/pa" in path:
            w.seen.append((request.method, B, path, None, b""))
            return httpx.Response(421, json={"detail": {"code": "wrong_region", "message": "x", "api_base": named}})
        if path == "/api/projects/pa/members/u9":
            w.seen.append((request.method, A, path, None, b""))
            return httpx.Response(404, json={"detail": "no such member"})
        return w(request)
    monkeypatch.setattr(regions, "_direct", lambda: httpx.MockTransport(server))
    sign_in()
    get("/api/orgs")
    w.seen.clear()
    return w


@pytest.mark.parametrize("method", ["GET", "DELETE"])
def test_an_ordinary_404_stays_one_when_another_region_says_421(monkeypatch, method):
    w = healthy(monkeypatch, A)
    with auth.shared(A) as c:
        r = c.request(method, "/api/projects/pa/members/u9")
    assert (r.status_code, r.json()) == (404, {"detail": "no such member"})
    assert [m for m, h, p, *_ in w.seen if h == B and "members/u9" in p] == ([] if method == "DELETE" else ["GET"])


def test_a_421_naming_a_region_not_listed_leaves_it_unknown(monkeypatch):
    healthy(monkeypatch, C)
    with auth.shared(A) as c, pytest.raises(httpx.ConnectError):
        c.get("/api/projects/pa/members/u9")


# ------------------------------------------------------------------------------------ an organisation's own 404


def org_404(world, plain):
    w = world.answer

    def answer(method, host, path, body):
        if path == "/api/orgs/ob/projects":
            return httpx.Response(404, text="404 page not found") if plain \
                else httpx.Response(404, json={"detail": "no such organisation"})
        return w(method, host, path, body)
    world.answer = answer


@pytest.mark.parametrize("plain", [False, True])
def test_one_organisations_404_does_not_fail_the_listing(world, plain):
    sign_in()
    command("collab_projects")
    org_404(world, plain)
    orgs = {o["id"]: o for o in command("collab_projects")["orgs"]}
    assert [p["id"] for p in orgs["oa"]["projects"]] == ["pa"]
    if plain:
        assert orgs["ob"]["unavailable"] is True and orgs["ob"]["projects"]
    else:
        assert "ob" not in orgs


# ------------------------------------------------------------------------------ unavailable is not "there is none"


@pytest.mark.parametrize("saved", [False, True])
def test_an_unreachable_organisation_is_said_to_be_so(world, saved):
    from openswx.files import cloud
    sign_in()
    get("/api/orgs")
    if saved:
        command("collab_projects")
    world.down.add("us-1.example.com")
    assert command("collab_libraries", org="ob")["unavailable"] is True
    assert "unavailable" not in command("collab_libraries", org="oa")
    root = cloud.root()
    root.list(None)
    assert root.list("org:ob").parent.sync["unavailable"] is True
    assert root.projects_of_org("pb")[1]["offline"] is True
    assert not root.projects_of_org("pa")[1].get("offline")

    class Assembly:
        server = root.host
    from openswx.collab import commands_collab as CC
    assert CC._insertable_online(Assembly(), "pb", []) is None


# --------------------------------------------------------------------------------------- creating, and rereading


@pytest.mark.parametrize("status", [503, 404])
def test_no_organisation_is_created_while_the_regions_cannot_be_read(world, status):
    sign_in()
    world.server_status = status
    with pytest.raises(S.CommandError, match="region"):
        command("collab_create_org", name="New")
    assert not [1 for m, _h, p, *_ in world.seen if (m, p) == ("POST", "/api/orgs")]


def test_a_failing_region_brings_one_reread_a_minute_with_a_short_timeout(monkeypatch):
    w, waits = World(), []

    def server(request):
        if request.url.path == "/api/server":
            waits.append(request.extensions["timeout"]["connect"])
        return w(request)
    monkeypatch.setattr(regions, "_direct", lambda: httpx.MockTransport(server))
    sign_in()
    list_everything()
    w.down.add("us-1.example.com")
    waits.clear()
    clock = [regions.time.monotonic()]
    monkeypatch.setattr(regions.time, "monotonic", lambda: clock[0])
    for _ in range(5):
        with pytest.raises(httpx.ConnectError):
            get("/api/documents/db")
    assert len(waits) == 1 and waits[0] <= 5
    clock[0] += 61
    for _ in range(3):
        with pytest.raises(httpx.ConnectError):
            get("/api/documents/db")
    assert len(waits) == 2


# ----------------------------------------------------------------------------------- after a region is back


@pytest.mark.parametrize("key", ["project:pb", "folder:fb"])
def test_a_region_that_is_back_is_not_still_shown_as_unreachable(world, key):
    from openswx.files import cloud
    sign_in()
    root = cloud.root()
    root.list(None)
    root.list("project:pb")
    world.down.add("us-1.example.com")
    root.list(None)  # (the organisations listing, saved with ob marked)
    still = root.list("project:pb").parent
    assert still.sync["unavailable"] is True and still.can == {"open"}
    world.down.clear()
    parent = root.list(key).parent
    assert not (parent.sync or {}).get("unavailable")
    for entry in (root.list("project:pb").parent, root.stat("project:pb")):
        assert not entry.sync and entry.can != {"open"}
    restart()
    again = cloud.root().stat("project:pb")  # (from the saved organisations listing, in a new run)
    assert not again.sync and again.can != {"open"}


@pytest.mark.parametrize("listed", [[HOME], [HOME, PLAIN_HTTP]], ids=["unlisted", "refused"])
def test_a_421_stays_its_organisations_with_one_region_accepted(world, listed):
    world.listed = listed
    sign_in()
    orgs = {o["id"]: o for o in command("collab_projects")["orgs"]}
    assert [p["id"] for p in orgs["oa"]["projects"]] == ["pa"]
    assert orgs["ob"]["unavailable"] is True


# ------------------------------------------------------------- an organisation in a region that left the list


@pytest.mark.parametrize("new_run", [False, True], ids=["same run", "after a restart"])
def test_a_region_that_left_the_list_deletes_nothing(world, monkeypatch, new_run):
    """The server then gives its organisations `region` with `api_base` null."""
    from openswx.files import cloud
    forgotten = keep_in_recent(monkeypatch)
    sign_in()
    command("collab_projects")
    list_everything()
    world.listed = [HOME]
    if new_run:
        restart()
    else:
        later(monkeypatch)
    for _ in range(2):  # (the listing that used to forget the address, and after it)
        orgs = {o["id"]: o for o in command("collab_projects")["orgs"]}
        assert orgs["ob"]["unavailable"] is True and [p["id"] for p in orgs["ob"]["projects"]] == ["pb"]
        assert "unavailable" not in orgs["oa"]
        for doc in ("db", "db2"):
            with pytest.raises(cloud.OfflineError):
                stat(doc)
        assert regions.of(A).confirm_gone("db", TOKEN) is False
        assert cloud.root().list(None) and {e.key: e for e in cloud.root().list(None)}["org:ob"].sync["unavailable"]
        restart()
    assert not forgotten
    world.listed = [HOME, US]  # (back)
    assert "unavailable" not in {o["id"]: o for o in command("collab_projects")["orgs"]}["ob"]
    assert get("/api/documents/db").status_code == 200


def test_an_organisation_in_a_region_never_listed_is_unavailable_and_not_asked(world, monkeypatch):
    from openswx.files import cloud
    forgotten = keep_in_recent(monkeypatch)
    world.listed = [HOME]
    sign_in()
    orgs = {o["id"]: o for o in command("collab_projects")["orgs"]}
    assert orgs["ob"]["unavailable"] is True
    assert "/api/orgs/ob/projects" not in [p for _m, _h, p, *_ in world.seen]
    with pytest.raises(cloud.OfflineError):
        stat("db")
    assert not forgotten


# ------------------------------------------------------------------------------------------- a dead region


def three_in_b(world):
    world.orgs = {"oa": A, "ob": B, "oc": B, "od": B}


def test_a_dead_region_is_tried_once_in_a_pass_with_a_short_connect_timeout(monkeypatch):
    w, waits = World(), []

    def server(request):
        if request.url.path.endswith("/projects"):
            waits.append(request.extensions["timeout"]["connect"])
        return w(request)
    monkeypatch.setattr(regions, "_direct", lambda: httpx.MockTransport(server))
    three_in_b(w)
    sign_in()
    command("collab_projects")
    w.down.add("us-1.example.com")
    w.seen.clear()
    waits.clear()
    orgs = {o["id"]: o for o in command("collab_projects")["orgs"]}
    assert [orgs[o].get("unavailable") for o in ("ob", "oc", "od")] == [True, True, True]
    assert len([p for _m, h, p, *_ in w.seen if h == B]) == 1
    assert waits and max(waits) <= 5


def test_a_project_id_stops_at_its_match(world):
    from openswx.collab import commands_collab as CC
    sign_in()
    with auth.shared(A) as c:
        assert CC._project(c, "pa")["id"] == "pa"
    assert "/api/orgs/ob/projects" not in [p for _m, _h, p, *_ in world.seen]


# ------------------------------------------------------------------------------------- the lock and the network


class Stalled(httpx.SyncByteStream):
    def __init__(self):
        self.reading, self.go = threading.Event(), threading.Event()

    def __iter__(self):
        self.reading.set()
        self.go.wait(20)
        yield b"[]"


def test_a_stalled_answer_from_one_region_holds_nobody_else_up(monkeypatch):
    w, body = World(), Stalled()

    def server(request):
        if request.url.path == "/api/projects/pb/documents":
            return httpx.Response(200, stream=body, headers={"content-type": "application/json"})
        return w(request)
    monkeypatch.setattr(regions, "_direct", lambda: httpx.MockTransport(server))
    sign_in()
    get("/api/orgs")
    get("/api/orgs/ob/projects")
    reader = threading.Thread(target=get, args=("/api/projects/pb/documents",), daemon=True)
    reader.start()
    try:
        assert body.reading.wait(10)

        def others():
            regions.of(A).base_for("/api/documents/da")
            auth.forget()
        other = threading.Thread(target=others, daemon=True)
        other.start()
        other.join(5)
        assert not other.is_alive()
    finally:
        body.go.set()
        reader.join(20)


def held(lock):
    """A thread takes `lock` and keeps it until the event returned is set."""
    taken, release = threading.Event(), threading.Event()

    def hold():
        with lock:
            taken.set()
            release.wait(10)
    threading.Thread(target=hold, daemon=True).start()
    assert taken.wait(5)
    return release


def test_a_blob_request_does_not_wait_for_the_lock_on_the_event_loop():
    sign_in()

    async def answer(request):
        return httpx.Response(200, json=[])
    http = blobs.Http(httpx.MockTransport(answer))
    release = held(regions.of(A)._mu)

    async def run():
        task = asyncio.create_task(http.missing(A, TOKEN, "pa", ["x"]))
        ticks, start = 0, time.monotonic()
        while time.monotonic() - start < 0.5:
            await asyncio.sleep(0.02)
            ticks += 1
        release.set()
        return ticks, await asyncio.wait_for(task, 10)
    ticks, got = asyncio.run(run())
    assert ticks >= 5 and got == []


def test_connecting_a_part_does_not_wait_for_the_lock_on_the_event_loop(two, monkeypatch):
    a, b = two
    sign_in(a.url)
    with auth.shared(a.url) as c:
        for path in ("/api/orgs", "/api/orgs/ob/projects", "/api/projects/pb/documents"):
            assert c.get(path).status_code == 200
    locate, holding = regions.Regions.locate, []

    def located(self, document, token):
        got = locate(self, document, token)
        if not holding:
            holding.append(held(self._mu))  # (taken before the address is asked for)
        return got
    monkeypatch.setattr(regions.Regions, "locate", located)
    n = connect(Part(a.url))
    try:
        wait_for(lambda: holding)
        ticks = []

        async def tick():
            while len(ticks) < 1000:
                await asyncio.sleep(0.02)
                ticks.append(1)
        ticking = asyncio.run_coroutine_threadsafe(tick(), n._loop)
        threading.Event().wait(0.5)
        ran = len(ticks)
        holding[0].set()
        wait_for(lambda: any(s[0] == "WS" for s in b.seen))
        ticking.cancel()
    finally:
        for release in holding:
            release.set()
        n.stop()
    assert ran >= 5


# ---------------------------------------------------------------------------------- 502, 503, 504 on listings


@pytest.mark.parametrize("status", [502, 503, 504])
def test_a_busy_server_gives_the_saved_listings(world, status):
    from openswx.files import cloud
    sign_in()
    root = cloud.root()
    root.list(None)
    root.list("project:pa")
    command("collab_documents", project="pa")
    root.project_folders("pa")
    root.project_documents("pa")
    world.status = {A: status, B: status}
    assert command("collab_projects")["offline"] is True
    assert command("collab_documents", project="pa")["offline"] is True
    for key in (None, "org:oa", "project:pa"):
        got = cloud.root().list(key)
        assert got.parent.sync["offline"] is True, key
    assert cloud.root().project_folders("pa")[1]["offline"] is True
    assert cloud.root().project_documents("pa")[1]["offline"] is True
    assert cloud.root().stat("doc:da").sync["offline"] is True


def test_an_ordinary_servers_listings_keep_their_timeout(monkeypatch):
    w, waits = World(listed=(), orgs=(("oa", A),)), []

    def server(request):
        if request.url.path.startswith("/api/orgs"):
            waits.append(request.extensions["timeout"]["connect"])
        return w(request)
    monkeypatch.setattr(regions, "_direct", lambda: httpx.MockTransport(server))
    sign_in()
    command("collab_projects")
    assert waits == [30.0, 30.0]


def test_a_kept_part_opens_while_the_server_is_busy(world, monkeypatch):
    from openswx.collab import commands_collab as CC, doc as client
    sign_in()
    get("/api/orgs")
    world.status = {A: 503, B: 503}

    class Opened(Exception):
        pass

    def opened(*a, **k):
        raise Opened
    monkeypatch.setattr(CC, "_stored_meta", lambda url, doc: {"id": doc, "kind": "part"})
    monkeypatch.setattr(client.DocClient, "open", opened)
    with pytest.raises(Opened):
        CC._open("db")


def test_an_ordinary_servers_503_is_as_before(world):
    world.server_body, world.split = {"protocol": 2}, False
    world.orgs = {"oa": A}
    sign_in()
    command("collab_projects")
    world.status = {A: 503}
    with pytest.raises(S.CommandError, match="503|x"):
        command("collab_projects")


# --------------------------------------------------------------------------------------------- small points


def test_the_signed_in_server_is_compared_as_an_address(world):
    sign_in("https://COLLAB.example.com")
    regions.of(A)  # (first asked for in lower case)
    assert regions.of("https://COLLAB.example.com").confirm_gone("db", TOKEN) is False
    assert world.seen


def test_a_proxys_403_is_not_the_regions_answer(world, monkeypatch):
    w = world.answer

    def answer(method, host, path, body):
        if host == B and path == "/api/documents/db":
            return httpx.Response(403, text="<html>Forbidden</html>")
        return w(method, host, path, body)
    world.answer = answer
    sign_in()
    with pytest.raises(httpx.ConnectError):
        get("/api/documents/db")


def test_only_a_404_confirms_that_a_document_is_gone(world):
    sign_in()
    get("/api/orgs")
    world.status[B] = 403
    assert regions.of(A).confirm_gone("db", TOKEN) is False


@pytest.mark.parametrize("failure", ["down", 503])
def test_an_invitation_is_tried_past_a_region_that_is_down(world, failure):
    world.listed = [HOME, US, EU]
    world.invite_at = C
    sign_in()
    if failure == "down":
        world.down.add("us-1.example.com")
    else:
        world.status[B] = failure
    assert command("collab_accept_invite", code="tok123")["org"] == "ob"
    world.invite_at = "nowhere"
    with pytest.raises(S.CommandError, match="US|us-1|503|x"):
        command("collab_accept_invite", code="tok123")


def test_the_message_names_the_region_that_cannot_be_reached(world):
    from openswx.files import cloud
    sign_in()
    get("/api/orgs")
    get("/api/orgs/ob/projects")
    world.down.add("us-1.example.com")
    for run in (lambda: command("collab_members", org="ob"), lambda: cloud.root().project_documents("pb"),
                lambda: cloud.root().mkdir("project:pb", "F")):
        with pytest.raises(Exception) as e:
            run()
        assert "US" in str(e.value), str(e.value)
        assert set(re.findall(r"[\w.-]+\.example\.com", str(e.value))) == {"us-1.example.com"}, str(e.value)


def test_the_websocket_library_follows_redirects_with_the_hook():
    import tomllib
    from pathlib import Path
    deps = tomllib.loads((Path(__file__).parent.parent / "pyproject.toml").read_text(encoding="utf-8"))
    assert "websockets>=13.1" in deps["project"]["optional-dependencies"]["collab"]


def test_the_sign_in_help_says_where_a_new_user_signs_in():
    from openswx.collab import commands_collab as CC
    assert "address in the invite link" in " ".join(CC.collab_sign_in.__doc__.split())


def test_a_busy_region_is_named_too(world):
    from openswx.files import cloud
    sign_in()
    get("/api/orgs")
    get("/api/orgs/ob/projects")
    world.status[B] = 503
    with pytest.raises(cloud.OfflineError, match="us-1.example.com"):
        cloud.root().project_documents("pb")


# ---------------------------------------------------------------- a new sign-in, a region left off the list


def test_a_404_before_the_organisations_were_read_is_checked_against_them(world, monkeypatch):
    from openswx.files import cloud
    forgotten = keep_in_recent(monkeypatch)
    world.listed = [HOME]
    sign_in()
    with pytest.raises(cloud.OfflineError):
        stat("db")  # (a kept part opened first)
    assert regions.of(A).confirm_gone("db", TOKEN) is False
    assert not forgotten
    asked = [a for _m, h, p, a, _b in world.seen if h == A and p == "/api/orgs"]
    assert asked and set(asked) == {f"Bearer {TOKEN}"}


def test_a_404_is_believed_once_the_organisations_were_read(world):
    sign_in()
    for _ in range(2):
        assert get("/api/documents/dz").status_code == 404
    assert [p for _m, _h, p, *_ in world.seen].count("/api/orgs") == 1


@pytest.mark.parametrize("failure", [500, "down"])
def test_a_404_is_not_believed_when_the_organisations_cannot_be_read(world, failure):
    w = world.answer

    def answer(method, host, path, body):
        if path == "/api/orgs":
            if failure == "down":
                raise httpx.ConnectError("down")
            return httpx.Response(failure, json={"detail": "x"})
        return w(method, host, path, body)
    world.answer = answer
    sign_in()
    with pytest.raises(httpx.ConnectError):
        get("/api/documents/dz")


def test_an_ordinary_servers_404_asks_nothing_more(world):
    world.server_body, world.split, world.listed = {"protocol": 2}, False, []
    world.orgs = {"oa": A}
    sign_in()
    assert get("/api/documents/dz").status_code == 404
    assert [p for _m, _h, p, *_ in world.seen if p.startswith("/api/orgs")] == []


# -------------------------------------------------------------- an answer that arrives after another signs in


def bob_takes_over_during(world, path, then):
    """While Ada's request for `path` is in flight, she signs out, Bob signs in and `then` runs."""
    w, done = world.answer, []

    def answer(method, host, got, body):
        out = w(method, host, got, body)
        if got == path and not done:
            done.append(1)
            auth.forget()
            auth._remember(A, {"token": "bob", "user": {"id": "u2", "name": "Bob"}})
            then()
        return out
    world.answer = answer


def saved():
    return next(iter(json.loads((auth.folder() / "regions.json").read_text(encoding="utf-8")).values()))


def test_a_late_answer_is_not_learned_for_the_next_account(world):
    sign_in()
    get("/api/orgs")
    bob_takes_over_during(world, "/api/orgs/ob/projects", lambda: get("/api/orgs"))
    get("/api/orgs/ob/projects")
    assert saved()["user"] == "u2" and saved()["projects"] == {}
    assert regions.of(A)._maps["projects"] == {}


def test_a_late_listing_does_not_drop_what_the_next_account_has(world):
    sign_in()
    get("/api/orgs")

    def bob():
        world.orgs, world.listed = {"oc": B}, [HOME]
        restart()  # (Bob's run reads the list as it now is)
        get("/api/orgs")
    bob_takes_over_during(world, "/api/orgs", bob)
    get("/api/orgs")
    assert saved()["user"] == "u2" and saved()["unlisted"] == ["oc"]
    assert "ob" not in saved()["orgs"]
