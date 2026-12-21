"""Libraries (projects of kind "library": an organisation's shared parts) in the client: the commands
(collab_create_project(library=), collab_libraries, collab_set_library, collab_used_in, collab_insertable) and the
Cloud file tree (the "Libraries" place of an organisation, `libs:<org id>`).

Two parts. The tests that run everywhere use the fake REST server (tests/collab_fakes.py): the tree with and
without libraries, `libs:` keys online and offline, an older server that says no `kind`, the 409 that offers a
copy, `collab_used_in` flattening, and hostile answers. The `live_` tests run against a real openswx-collab
server program (tests/collab_server.py) and are skipped without one; they share one server and run in order.
"""

from __future__ import annotations

import contextlib

import pytest

pytest.importorskip("openswx_collab_core")
httpx = pytest.importorskip("httpx")
pytest.importorskip("msgpack")

from openswx import session as S  # noqa: E402
from openswx.collab import auth  # noqa: E402
from openswx.files.cloud import Cloud, OfflineError  # noqa: E402
from collab_fakes import SERVER, FakeServer  # noqa: E402
from test_collab_asm_commands import BASE, BRACKET, FAILS, _more_documents, keep_store, open_rig, part_states, world  # noqa: E402, F401
from test_collab_doc import _home  # noqa: E402, F401 (a fresh home and sign-in for every test here too)

# --------------------------------------------------------------------------------------------- the fake


@pytest.fixture
def server(monkeypatch):
    fake = FakeServer()
    mock = httpx.MockTransport(fake.handler)
    monkeypatch.setattr(auth, "server", lambda: SERVER)
    monkeypatch.setattr(auth, "token", lambda: "tok")
    monkeypatch.setattr(auth, "user", lambda: {"id": "u1", "name": "Ada"})
    monkeypatch.setattr(auth, "shared", lambda u=None, tok=None: contextlib.nullcontext(
        httpx.Client(base_url=u or SERVER, transport=mock)))
    return fake


@pytest.fixture
def cloud(server):
    return Cloud(SERVER, {"id": "u1", "name": "Ada"})


def names(entries):
    return [e.name for e in entries]


def with_library(server, kind="library", pid="p2"):
    """Make Arm (p2, of Robotics) a library, for a server that knows kinds."""
    server.knows_kinds = True
    for p in server.projects.values():
        p["kind"] = "project"
    server.projects[pid]["kind"] = kind


# ------------------------------------------------------------------------------------------ the Cloud tree


def test_an_org_with_a_library_lists_libraries_and_leaves_the_library_out_of_its_projects(server, cloud):
    with_library(server)
    got = cloud.list("org:o1")
    assert names(got) == ["Libraries", "Rover"]  # (Arm is a library)
    libs = got[0]
    assert libs.key == "libs:o1" and libs.kind == "folder" and libs.library is True
    assert libs.can == frozenset({"open"}) and libs.path == ("Robotics", "Libraries")
    assert got[1].library is False and got[1].key == "project:p1"
    # an organisation with none has no such entry
    assert names(cloud.list("org:o2")) == ["Notes"]


def test_listing_libs_gives_the_library_projects_as_ordinary_project_entries(server, cloud):
    with_library(server)
    server.projects["p3x"] = {"id": "p3x", "name": "Bearings", "org_id": "o1", "role": "viewer", "kind": "library"}
    server.projects["p3"] = {"id": "p3", "name": "Notes", "org_id": "o2", "role": "viewer", "kind": "project"}
    got = cloud.list("libs:o1")
    assert names(got) == ["Arm", "Bearings"] and [e.key for e in got] == ["project:p2", "project:p3x"]
    assert all(e.library and e.kind == "folder" for e in got)
    assert got[0].role == "editor" and got[0].can == frozenset({"open", "mkdir", "create"})  # (as any project)
    assert got[1].can == frozenset({"open"})  # (a viewer)
    assert got[0].path == ("Robotics", "Libraries", "Arm")
    assert got.parent.key == "libs:o1" and got.parent.name == "Libraries" and got.parent.library is True
    # a library opens like a project
    server.folder("p2", "Mounts")
    server.doc("p2", "Bracket")
    inside = cloud.list("project:p2")
    assert names(inside) == ["Mounts", "Bracket"] and inside.parent.library is True


def test_stat_of_libs(server, cloud):
    with_library(server)
    e = cloud.stat("libs:o1")
    assert (e.name, e.path, e.can, e.library, e.key) == ("Libraries", ("Robotics", "Libraries"), frozenset({"open"}),
                                                         True, "libs:o1")
    assert cloud.stat("project:p2").library is True and cloud.stat("project:p1").library is False
    with pytest.raises(FileNotFoundError):
        cloud.stat("libs:nowhere")
    with pytest.raises(FileNotFoundError):
        cloud.list("libs:nowhere")


def test_libs_of_an_organisation_without_libraries_lists_nothing(server, cloud):
    """The last library became a project while the user looked at the Libraries place: an empty listing, not an error page."""
    with_library(server)
    assert names(cloud.list("libs:o1")) == ["Arm"]
    S.collab_set_library(project="Arm", library=False)
    got = cloud.list("libs:o1")
    assert list(got) == [] and got.parent.key == "libs:o1"
    assert cloud.stat("libs:o1").key == "libs:o1"
    assert "Libraries" not in names(cloud.list("org:o1"))  # (the org no longer shows the place)


def test_libs_is_read_only_like_an_org(server, cloud):
    with_library(server)
    for call in (lambda: cloud.mkdir("libs:o1", "X"), lambda: cloud.rename("libs:o1", "X"),
                 lambda: cloud.move("libs:o1", None), lambda: cloud.delete("libs:o1"),
                 lambda: cloud.move("folder:f", "libs:o1")):
        with pytest.raises(ValueError):
            call()
    with pytest.raises(ValueError):
        cloud.list("libs:../x")  # (a key that is not a Cloud key)
    assert not any(m != "GET" for m, _, _ in server.requests)


def test_libs_online_and_offline(server, cloud):
    with_library(server)
    assert names(cloud.list("libs:o1")) == ["Arm"]
    server.down = True
    again = Cloud(SERVER, {"id": "u1", "name": "Ada"})  # (a new provider: nothing in memory, only what was saved)
    org = again.list("org:o1")
    assert names(org) == ["Libraries", "Rover"] and org[0].sync["offline"] is True and org[0].can == frozenset({"open"})
    libs = again.list("libs:o1")
    assert names(libs) == ["Arm"] and libs[0].library is True and libs[0].can == frozenset({"open"})
    assert libs.parent.sync["offline"] is True and libs.parent.sync["saved_at"]
    assert again.stat("libs:o1").sync["offline"] is True
    with pytest.raises(OfflineError):
        again.mkdir("project:p1", "X")


def test_a_server_without_kinds_shows_no_libraries(server, cloud):
    assert "kind" not in server.projects["p1"]  # (the fake is an older server by default)
    assert names(cloud.list("org:o1")) == ["Arm", "Rover"]
    assert all(not e.library for e in cloud.list("org:o1"))
    assert list(cloud.list("libs:o1")) == []
    assert S.collab_libraries(org="Robotics")["libraries"] == []  # (empty, not an error)
    assert {p["kind"] for o in S.collab_projects()["orgs"] for p in o["projects"]} == {"project"}


def test_a_kind_that_is_not_a_kind_is_a_project(server, cloud):
    server.knows_kinds = True
    server.projects["p2"]["kind"] = ["library"]
    server.projects["p1"]["kind"] = "Library"
    assert names(cloud.list("org:o1")) == ["Arm", "Rover"]
    assert {p["kind"] for o in S.collab_projects()["orgs"] for p in o["projects"] if o["id"] == "o1"} == {"project"}


def test_the_files_commands_carry_the_library_flag(server):
    with_library(server)
    got = S.files_list(root="cloud", key="org:o1")["entries"]
    assert [(e["name"], e["library"]) for e in got] == [("Libraries", True), ("Rover", False)]


# ------------------------------------------------------------------------------------------------ commands


def test_collab_projects_and_libraries_list_kinds(server):
    with_library(server)
    org = next(o for o in S.collab_projects()["orgs"] if o["id"] == "o1")
    assert {p["name"]: p["kind"] for p in org["projects"]} == {"Rover": "project", "Arm": "library"}


def test_libraries_need_the_organisation_when_there_are_several(server):
    with_library(server)
    with pytest.raises(FAILS, match="name the organisation"):
        S.collab_libraries()
    got = S.collab_libraries(org="Robotics")
    assert got == {"libraries": [{"id": "p2", "name": "Arm", "org_id": "o1", "role": "editor"}]}
    assert S.collab_libraries(org="o2")["libraries"] == []
    with pytest.raises(FAILS, match="no organisation"):
        S.collab_libraries(org="Elsewhere")
    del server.orgs["o2"]
    assert S.collab_libraries()["libraries"][0]["id"] == "p2"  # (the only organisation)
    assert not [p for m, p, _ in server.requests if p.endswith("/libraries")]  # (answered from the orgs listing)


def test_libraries_listing_served_offline(server):
    with_library(server)
    assert S.collab_libraries(org="Robotics")["libraries"]
    server.down = True
    got = S.collab_libraries(org="Robotics")
    assert got["offline"] is True and got["saved_at"] and [x["name"] for x in got["libraries"]] == ["Arm"]


def test_create_a_library(server):
    server.knows_kinds = True
    made = S.collab_create_project(name="Fasteners", org="Robotics", library=True)
    assert made["kind"] == "library" and made["role"] == "owner"
    plain = S.collab_create_project(name="Plain", org="o1")
    assert plain["kind"] == "project"
    assert [x["name"] for x in S.collab_libraries(org="Robotics")["libraries"]] == ["Fasteners"]


def test_creating_a_library_on_an_older_server_says_so_and_the_project_stays(server):
    got = S.collab_create_project(name="Fasteners", org="Robotics", library=True)  # (a result, not an error)
    made = next(p for p in server.projects.values() if p["name"] == "Fasteners")
    assert got["library_refused"] is True and got["kind"] == "project" and got["id"] == made["id"] and got["name"] == "Fasteners"
    assert "this server does not know libraries; update openswx-collab" in got["message"] and made["id"] in got["message"]
    assert "kind" not in made  # (the project stays made, plain)
    plain = S.collab_create_project(name="Plain", org="Robotics")
    assert plain["name"] == "Plain" and "library_refused" not in plain  # (no library asked: nothing refused)
    server.knows_kinds = True
    ok = S.collab_create_project(name="Real", org="Robotics", library=True)
    assert ok["kind"] == "library" and "library_refused" not in ok


def test_set_library_and_back(server):
    server.knows_kinds = True
    got = S.collab_set_library(project="Arm", library=True)
    assert got["converted"] is True and got["kind"] == "library" and got["id"] == "p2"
    assert [x["name"] for x in S.collab_libraries(org="Robotics")["libraries"]] == ["Arm"]
    back = S.collab_set_library(project="Arm", library=False)
    assert back["converted"] is True and back["kind"] == "project"
    assert S.collab_libraries(org="Robotics")["libraries"] == []


def test_set_library_to_what_it_already_is_changes_nothing(server):
    server.knows_kinds = True
    for p in server.projects.values():
        p["kind"] = "project"
    again = S.collab_set_library(project="Arm", library=False)  # (a project made a project)
    assert again["converted"] is False and again["kind"] == "project"
    S.collab_set_library(project="Arm", library=True)
    twice = S.collab_set_library(project="Arm", library=True)  # (a library made a library)
    assert twice["converted"] is False and twice["kind"] == "library"


def test_set_library_on_an_older_server_says_so(server):
    with pytest.raises(FAILS, match="this server does not know libraries"):
        S.collab_set_library(project="Arm", library=True)  # (422 "name is required": not the kind message)
    server.knows_kinds = True
    server.project_patch = (200, {"id": "p2", "name": "Arm", "org_id": "o1", "role": "owner"})  # (accepted, no kind)
    with pytest.raises(FAILS, match="this server does not know libraries"):
        S.collab_set_library(project="Arm", library=True)


def test_set_library_with_the_servers_own_422_says_the_servers_words(server):
    server.knows_kinds = True
    server.project_patch = (422, {"detail": 'kind must be "project" or "library"'})
    with pytest.raises(FAILS, match="kind must be"):
        S.collab_set_library(project="Arm", library=True)


USED = {"message": "assemblies in other projects use parts or subassemblies of this library",
        "assemblies": [{"id": "a1", "name": "Rig"}, {"id": "a2", "name": "Arm assy"}],
        "in_projects_you_cannot_open": True, "copy_instead": True}


@pytest.mark.parametrize("wrap", [False, True])
def test_set_library_on_a_used_library_offers_a_copy(server, wrap):
    with_library(server)
    server.project_patch = (409, {"detail": USED} if wrap else USED)
    got = S.collab_set_library(project="Arm", library=False)
    assert got["converted"] is False and got["copy_instead"] is True and set(got) == {"converted", "copy_instead", "message"}
    assert "Used in: Rig, Arm assy and others in projects you cannot open" in got["message"]
    assert server.projects["p2"]["kind"] == "library"  # (nothing changed)


def test_any_other_409_raises(server):
    with_library(server)
    plain = {k: v for k, v in USED.items() if k != "copy_instead"}
    server.project_patch = (409, plain)  # (the 409 of a deletion's shape, no copy hint)
    with pytest.raises(FAILS, match="Used in: Rig"):
        S.collab_set_library(project="Arm", library=False)
    server.project_patch = (409, {"detail": "busy"})
    with pytest.raises(FAILS, match="busy"):
        S.collab_set_library(project="Arm", library=False)
    server.project_patch = (409, {**USED, "copy_instead": "yes"})  # (hostile: not the boolean true)
    with pytest.raises(FAILS):
        S.collab_set_library(project="Arm", library=False)
    server.project_patch = (409, USED)  # (the hint on a conversion to a library: not an offer)
    with pytest.raises(FAILS):
        S.collab_set_library(project="Rover", library=True)


def test_used_in_flattens_the_servers_rows(server):
    server.doc("p2", "Bracket", doc_id=BRACKET)
    server.used_in[BRACKET] = [
        {"document": {"id": "a1", "name": "Rig", "project_id": "p1"},
         "components": [{"component": "u1.x.1", "seq": 5}, {"component": "u1.x.2", "seq": 3}]},
        {"document": {"id": "a2", "name": "Spare", "project_id": "p2"}, "components": []},
    ]
    got = S.collab_used_in(document_id=BRACKET)
    assert got == {"assemblies": [
        {"id": "a1", "name": "Rig", "project_id": "p1",
         "components": [{"component": "u1.x.1", "seq": 5}, {"component": "u1.x.2", "seq": 3}]},
        {"id": "a2", "name": "Spare", "project_id": "p2", "components": []}], "hidden": False, "truncated": False}


def test_used_in_drops_rows_that_are_not_that_shape(server):
    server.doc("p2", "Bracket", doc_id=BRACKET)
    server.used_in[BRACKET] = [
        7, None, "x", [], {}, {"document": "a1"}, {"document": {"id": "a1", "name": "Rig"}},
        {"document": {"id": 3, "name": "Rig", "project_id": "p1"}},
        {"document": {"id": "a2", "name": "", "project_id": "p1"}},
        {"document": {"id": "a3", "name": "N" * 1000, "project_id": "p1"},
         "components": [{"component": "c", "seq": True}, {"component": 3, "seq": 1}, "z", {"component": "d", "seq": 2}]},
        {"document": {"id": "a4", "name": "NoComponents", "project_id": "p1"}, "components": "many"},
    ]
    got = S.collab_used_in(document_id=BRACKET)["assemblies"]
    assert [a["id"] for a in got] == ["a3", "a4"]
    assert len(got[0]["name"]) == 200 and got[0]["components"] == [{"component": "d", "seq": 2}]
    assert got[1]["components"] == []
    server.used_in[BRACKET] = {"not": "a list"}
    with pytest.raises(FAILS, match="not a list"):
        S.collab_used_in(document_id=BRACKET)
    with pytest.raises(FAILS, match="not a valid document id"):
        S.collab_used_in(document_id="../x")
    server.fail["/api/documents/" + BRACKET + "/used-in"] = 404
    with pytest.raises(FAILS, match="listing where it is used"):
        S.collab_used_in(document_id=BRACKET)


def test_used_in_caps_components_and_strings(server):
    server.doc("p2", "Bracket", doc_id=BRACKET)
    many = [{"component": f"c{n}", "seq": 1} for n in range(5000)]
    server.used_in[BRACKET] = [
        {"document": {"id": "a1", "name": "Rig", "project_id": "p1"}, "components": many + [{"component": "z" * 1000, "seq": 1}]},
        {"document": {"id": "a2" * 100, "name": "LongId", "project_id": "p1"}, "components": []},
        {"document": {"id": "a3", "name": "LongProject", "project_id": "p" * 101}, "components": []},
        {"document": {"id": "a4", "name": "Few", "project_id": "p1"}, "components": [{"component": "k" * 1000, "seq": 2}]},
    ]
    answer = S.collab_used_in(document_id=BRACKET)
    got = answer["assemblies"]
    assert answer["truncated"] is True and answer["hidden"] is False
    assert [a["id"] for a in got] == ["a1", "a4"]
    assert len(got[0]["components"]) == 500
    assert len(got[1]["components"][0]["component"]) == 200


def test_used_in_says_when_nothing_was_cut(server):
    server.doc("p2", "Bracket", doc_id=BRACKET)
    server.used_in[BRACKET] = [{"document": {"id": "a1", "name": "Rig", "project_id": "p1"},
                                "components": [{"component": "c", "seq": 1}]}, 7]  # (a bad row is dropped, not a cut)
    assert S.collab_used_in(document_id=BRACKET)["truncated"] is False
    server.used_in[BRACKET] = [{"document": {"id": f"a{n}", "name": "Rig", "project_id": "p1"}} for n in range(501)]
    got = S.collab_used_in(document_id=BRACKET)
    assert got["truncated"] is True and len(got["assemblies"]) == 500


def test_a_library_documents_recent_place_keeps_libraries_across_a_listing(server, cloud):
    from openswx.system import recent
    with_library(server)
    server.doc("p2", "Bracket", doc_id=BRACKET)
    recent.add(doc_id=BRACKET, kind="part", name="Bracket", server=SERVER, folder="Robotics › Libraries › Arm")
    cloud.list("project:p2")  # (follows the documents in Recent)
    got = [e for e in recent.entries() if e.get("doc_id") == BRACKET]
    assert got and got[0]["folder"] == "Robotics › Libraries › Arm"


def test_stat_of_libs_without_libraries_asks_the_server_once(server, cloud):
    asked = []
    real = cloud._orgs
    cloud._orgs = lambda fresh: (asked.append(fresh), real(fresh))[1]
    assert cloud.stat("libs:o1").key == "libs:o1"  # (no library: the tree is read again, once)
    assert cloud.stat("libs:o1").key == "libs:o1"
    assert asked.count(True) == 1


def test_the_library_place_is_in_the_paths(server, cloud):
    with_library(server)
    assert cloud.stat("project:p2").path == ("Robotics", "Libraries", "Arm")
    assert cloud.stat("project:p1").path == ("Robotics", "Rover")
    assert [e.path for e in cloud.list("libs:o1")] == [("Robotics", "Libraries", "Arm")]
    inside = cloud.list("project:p2")
    assert all(e.path[:3] == ("Robotics", "Libraries", "Arm") for e in inside)
    assert cloud.list("org:o1").parent.path == ("Robotics",)


def test_recent_places_name_the_libraries(server, cloud):
    from openswx.files import cloud as cloud_mod
    with_library(server)
    cloud.list(None)
    cloud.list("org:o1")  # (the organisations are saved here now)
    assert cloud_mod.cached_place(SERVER, "p2") == "Robotics › Libraries › Arm"
    assert cloud_mod.cached_place(SERVER, "p1") == "Robotics › Rover"


def test_a_stale_tree_without_the_library_place_is_looked_up_again(server, cloud):
    """stat("libs:") on a tree held in this process from before the first library was made."""
    assert "Libraries" not in names(cloud.list("org:o1"))  # (the tree is read once: no library yet)
    with_library(server)
    assert cloud.stat("libs:o1").key == "libs:o1" and cloud.stat("libs:o1").library is True
    assert any(p.get("kind") == "library" for o in cloud._tree for p in o["projects"])  # (the tree was read again)


def test_insertable_lists_library_documents_first(world):  # noqa: F811
    _more_documents(world)
    world.fake.knows_kinds = True
    for p in world.fake.projects.values():
        p["kind"] = "project"
    world.fake.projects["p2"]["kind"] = "library"  # (Arm: Bracket is in a library)
    open_rig(world)
    got = S.collab_insertable()["documents"]
    assert got[0]["id"] == BRACKET and got[0]["library"] is True
    assert [d["library"] for d in got] == [True] + [False] * (len(got) - 1)
    assert {d["id"] for d in got} >= {BASE, BRACKET}
    # offline: from what is kept here, library flag from the saved organisations
    keep_store(BRACKET, part_states()[(BASE, 3)], 3, name="Bracket", project_id="p2")
    keep_store(BASE, part_states()[(BASE, 3)], 3, name="Base", project_id="p1")
    world.fake.down = True
    got = S.collab_insertable()
    assert got["offline"] is True
    assert [(d["id"], d["library"]) for d in got["documents"]] == [(BRACKET, True), (BASE, False)]


def test_insertable_on_an_older_server_has_no_library_documents(world):  # noqa: F811
    _more_documents(world)
    open_rig(world)
    got = S.collab_insertable()["documents"]
    assert got and not any(d["library"] for d in got)


# ---------------------------------------------------------------------------------------------- live
# Against the real server program. Skipped without it (OPENSWX_COLLAB_SERVER_BIN), as tests/collab_server.py says.

from collab_server import SERVER_BIN, SKIP_REASON, Peer, Server  # noqa: E402

live = pytest.mark.skipif(SERVER_BIN is None, reason=SKIP_REASON)
PW = "correct horse"


@pytest.fixture(scope="module")
def live_world():
    if SERVER_BIN is None:
        pytest.skip(SKIP_REASON)
    pytest.importorskip("websockets")
    srv = Server()
    srv.start()
    peers = []
    try:
        http = httpx.Client(base_url=srv.url, timeout=30)
        http.post("/api/auth/register", json={"email": "ada@example.com", "password": PW, "name": "Ada"}).raise_for_status()
        peers = [Peer("ada", "1"), Peer("bob", "4242")]
        peers[0].call("collab_sign_in", server=srv.url, email="ada@example.com", password=PW)
        org = peers[0].call("collab_create_org", name="Robotics")
        inv = peers[0].call("collab_invite", org=org["id"], email="bob@example.com")  # (a member, no project role)
        http.post("/api/auth/register", json={"email": "bob@example.com", "password": PW, "name": "Bob",
                                              "invite": inv["code"]}).raise_for_status()
        peers[1].call("collab_sign_in", server=srv.url, email="bob@example.com", password=PW)
        yield {"server": srv, "a": peers[0], "b": peers[1], "http": http, "org": org["id"], "state": {}}
    finally:
        for p in peers:
            p.close()
        srv.remove()


def _make_part(a, name):
    a.call("new_part", name=name)
    sk = a.call("create_sketch", plane="Front")["sketch"]
    a.call("sketch_circle", sketch=sk, center=[0, 0], radius=5)
    a.call("extrude", sketch=sk, depth=3)


@live
def test_live_create_and_list_a_library(live_world):
    a, s, org = live_world["a"], live_world["state"], live_world["org"]
    lib = a.call("collab_create_project", name="Fasteners", org=org, library=True)
    assert lib["kind"] == "library" and lib["role"] == "owner"
    s["lib"] = lib["id"]
    s["proj"] = a.call("collab_create_project", name="Rover", org=org)["id"]
    got = a.call("collab_libraries", org=org)["libraries"]
    assert got == [{"id": lib["id"], "name": "Fasteners", "org_id": org, "role": "owner"}]
    kinds = {p["name"]: p["kind"] for o in a.call("collab_projects")["orgs"] for p in o["projects"]}
    assert kinds == {"Fasteners": "library", "Rover": "project"}


@live
def test_live_cloud_tree_shows_libraries_under_their_org(live_world):
    a, s, org = live_world["a"], live_world["state"], live_world["org"]
    top = a.call("files_list", root="cloud", key=f"org:{org}")["entries"]
    assert [e["name"] for e in top] == ["Libraries", "Rover"] and top[0]["key"] == f"libs:{org}"
    libs = a.call("files_list", root="cloud", key=f"libs:{org}")["entries"]
    assert [(e["name"], e["key"], e["library"]) for e in libs] == [("Fasteners", f"project:{s['lib']}", True)]


@live
def test_live_move_a_part_into_a_library(live_world):
    a, s = live_world["a"], live_world["state"]
    _make_part(a, "Bolt")
    a.call("collab_enable", project="Fasteners")
    docs = a.call("collab_documents", project="Fasteners")["documents"]
    assert [d["name"] for d in docs] == ["Bolt"]
    s["bolt"] = docs[0]["id"]


@live
def test_live_member_opens_a_library_part_view_only(live_world):
    b, s = live_world["b"], live_world["state"]
    assert [x["name"] for x in b.call("collab_libraries")["libraries"]] == ["Fasteners"]  # (a member, no project role)
    b.call("collab_open", document_id=s["bolt"])
    st = b.call("collab_status")["documents"][0]
    assert st["sync_state"] == "View only"
    b.call("close_document")


@live
def test_live_insert_a_library_part_into_an_assembly_and_see_used_in(live_world):
    a, s = live_world["a"], live_world["state"]
    asm = a.call("collab_new_assembly", project="Rover", name="Rig")
    got = a.call("collab_insertable")["documents"]
    assert got[0]["id"] == s["bolt"] and got[0]["library"] is True
    a.call("insert_component", document_id=s["bolt"])
    a.ask(settle=None, timeout=60)
    used = a.call("collab_used_in", document_id=s["bolt"])
    assert [x["name"] for x in used["assemblies"]] == ["Rig"] and used["hidden"] is False
    assert used["assemblies"][0]["project_id"] == s["proj"] and used["assemblies"][0]["components"]
    s["asm"] = asm


@live
def test_live_set_library_and_back(live_world):
    a, org = live_world["a"], live_world["org"]
    made = a.call("collab_create_project", name="Scratch", org=org)
    up = a.call("collab_set_library", project=made["id"], library=True)
    assert up["converted"] is True and up["kind"] == "library"
    down = a.call("collab_set_library", project=made["id"], library=False)
    assert down["converted"] is True and down["kind"] == "project"


@live
def test_live_set_library_on_a_used_library_offers_a_copy(live_world):
    a = live_world["a"]
    got = a.call("collab_set_library", project="Fasteners", library=False)
    assert got["converted"] is False and got["copy_instead"] is True and "Used in: Rig" in got["message"]


@live
def test_live_libraries_of_another_org_is_an_error(live_world):
    a, b = live_world["a"], live_world["b"]
    assert "no organisation" in a.fails("collab_libraries", org="0123456789abcdef0123456789abcdef")
    other = a.call("collab_create_org", name="Elsewhere")  # (only the server's admin, Ada, makes organisations; Bob is not in it)
    assert "no organisation" in b.fails("collab_libraries", org=other["id"])


@live
def test_live_libraries_listing_served_offline(live_world):
    b, org = live_world["b"], live_world["org"]
    b.call("collab_libraries", org=org)  # (saved as it loads)
    live_world["server"].stop()
    try:
        got = b.call("collab_libraries", org=org)
        assert got["offline"] is True and got["saved_at"] and [x["name"] for x in got["libraries"]] == ["Fasteners"]
        tree = b.call("files_list", root="cloud", key=f"org:{org}")
        assert tree["entries"][0]["name"] == "Libraries"
    finally:
        live_world["server"].start()
