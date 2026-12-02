"""Cloud-first parts and the team, end to end against a real openswx-collab server (the commands behind Home's
Cloud tab): Ada makes an organisation, a project and invitations, Bob joins; a part made straight in the cloud
opens for Bob after Ada's openswx has quit; saving a cloud part writes a local copy; and with the server gone the
lists last seen are shown, a part kept on this computer opens (its changes wait), while a new cloud part is not
made and one never opened here does not open, leaving nothing behind.

Same requirements as test_collab_live.py (the Rust openswx-collab server program; tests/collab_server.py). The
tests run in order and share the server and the two peers.
"""

import re

import pytest

pytest.importorskip("websockets")
pytest.importorskip("openswx_collab_core")
httpx = pytest.importorskip("httpx")

from collab_server import SERVER_BIN, SKIP_REASON, Peer, Server  # noqa: E402

pytestmark = pytest.mark.skipif(SERVER_BIN is None, reason=SKIP_REASON)
PW = "correct horse"


@pytest.fixture(scope="module")
def world():
    server = Server()
    server.start()
    peers = []
    try:
        http = httpx.Client(base_url=server.url, timeout=30)
        http.post("/api/auth/register", json={"email": "ada@example.com", "password": PW, "name": "Ada"}).raise_for_status()
        peers = [Peer("ada", "1"), Peer("bob", "4242")]
        peers[0].call("collab_sign_in", server=server.url, email="ada@example.com", password=PW)
        yield {"server": server, "a": peers[0], "b": peers[1], "http": http, "state": {}}
    finally:
        for p in peers:
            p.close()
        server.remove()


def test_ada_makes_an_organisation_and_a_project(world):
    a, s = world["a"], world["state"]
    org = a.call("collab_create_org", name="Robotics")
    assert org["role"] == "owner"
    s["org"] = org["id"]
    s["project"] = a.call("collab_create_project", name="Rover", org=org["id"])["id"]
    assert "give the organisation a name" in a.fails("collab_create_org", name="  ")


def test_an_invitation_brings_bob_in_with_a_project_role(world):
    a, b, s, http = world["a"], world["b"], world["state"], world["http"]
    inv = a.call("collab_invite", org="Robotics", email="bob@example.com", project="Rover", project_role="editor")
    assert inv["url"].endswith("/" + inv["code"]) and inv["role"] == "member"
    http.post("/api/auth/register", json={"email": "bob@example.com", "password": PW, "name": "Bob",
                                          "invite": inv["code"]}).raise_for_status()
    b.call("collab_sign_in", server=world["server"].url, email="bob@example.com", password=PW)
    m = a.call("collab_members", org=s["org"])
    assert {x["name"]: x["role"] for x in m["members"]} == {"Ada": "owner", "Bob": "member"}
    s["bob"] = next(x["id"] for x in m["members"] if x["name"] == "Bob")
    assert m["invites"] == []  # (accepted)
    pm = a.call("collab_project_members", project="Rover")["members"]
    assert {x["name"]: x["role"] for x in pm} == {"Ada": "owner", "Bob": "editor"}
    # a member sees the team but not the invitations
    assert b.call("collab_members")["invites"] == []


def test_roles_change_and_invitations_can_be_withdrawn(world):
    a, b, s = world["a"], world["b"], world["state"]
    assert a.call("collab_set_role", org="Robotics", user=s["bob"], role="admin")["role"] == "admin"
    assert "only an owner" in b.fails("collab_set_role", org="Robotics", user=s["bob"], role="owner")
    open_inv = a.call("collab_invite", org="Robotics")  # (no address: anyone with the link)
    assert open_inv["email"] is None and open_inv["code"]
    listed = b.call("collab_members", org="Robotics")["invites"]  # (Bob is an admin now: he sees them)
    assert [i["id"] for i in listed] == [open_inv["id"]] and "token" not in listed[0] and "code" not in listed[0]
    b.call("collab_cancel_invite", org="Robotics", invite=open_inv["id"])
    assert a.call("collab_members")["invites"] == []
    assert "not a valid invitation id" in a.fails("collab_cancel_invite", invite="../../orgs")
    a.call("collab_set_project_role", project="Rover", user=s["bob"], role="viewer")
    assert {x["name"]: x["role"] for x in a.call("collab_project_members", project="Rover")["members"]}["Bob"] == "viewer"
    a.call("collab_remove_project_member", project="Rover", user=s["bob"])
    assert [x["name"] for x in a.call("collab_project_members", project="Rover")["members"]] == ["Ada"]
    a.call("collab_set_project_role", project="Rover", user=s["bob"], role="editor")


def test_bob_joins_a_second_organisation_with_the_link(world):
    a, b = world["a"], world["b"]
    lab = a.call("collab_create_org", name="Lab")
    link = a.call("collab_invite", org=lab["id"])["url"]
    joined = b.call("collab_accept_invite", code=link + "/")
    assert joined["org"]["name"] == "Lab" and joined["role"] == "member"
    assert "not valid" in b.fails("collab_accept_invite", code=link)  # (used)
    assert sorted(o["name"] for o in b.call("collab_projects")["orgs"]) == ["Lab", "Robotics"]
    b.call("collab_remove_member", org="Lab", user=b.call("collab_status")["user"]["id"])  # (leaves it)
    assert [o["name"] for o in b.call("collab_projects")["orgs"]] == ["Robotics"]


def test_a_part_made_in_the_cloud_opens_for_bob_after_ada_has_gone(world):
    a, b, s = world["a"], world["b"], world["state"]
    made = a.call("collab_new_part", project="Rover", name="Wheel")
    assert made["name"] == "Wheel" and made["project"] == "Rover" and made["role"] == "owner"
    assert a.call("list_documents")["active"] == "Wheel"
    sk = a.call("create_sketch", plane="Front")["sketch"]
    a.call("sketch_circle", sketch=sk, center=[0, 0], radius=30)
    a.call("extrude", sketch=sk, depth=12)
    docs = a.call("list_documents")["documents"]
    assert [d["dirty"] for d in docs if d["name"] == "Wheel"] == [False]  # (kept by the server: nothing to save)
    assert a.ask(settle=None)["digest"]["pending"] == 0
    a.close()  # (Ada's openswx quits)
    listed = b.call("collab_documents", project="Rover")["documents"]
    wheel = next(d for d in listed if d["name"] == "Wheel")
    assert wheel["online"] == [] and wheel["online_count"] == 0
    b.call("collab_open", document_id=wheel["id"])
    s["wheel"] = wheel["id"]
    assert [f["name"] for f in b.call("get_model")["features"]] == ["Sketch1", "Boss-Extrude1"]


def test_saving_a_cloud_part_writes_a_local_copy(world, tmp_path):
    b = world["b"]
    assert "save automatically" in b.fails("save_part")
    out = b.call("save_part", path=str(tmp_path / "wheel-copy"))
    assert out["copy"] is True and out["saved"].endswith("wheel-copy.oswprt") and (tmp_path / "wheel-copy.oswprt").exists()
    docs = b.call("list_documents")
    assert docs["active"] == "Wheel" and [d["path"] for d in docs["documents"] if d["name"] == "Wheel"] == [None]
    assert b.call("collab_status")["documents"][0]["document"] == "Wheel"  # (still the cloud part)


def test_with_the_server_gone_kept_parts_open_and_nothing_new_is_made(world):
    b, s = world["b"], world["state"]
    b.call("collab_disable")
    b.call("close_document")
    online_docs = b.call("collab_documents", project="Rover")["documents"]
    assert [d["kept"] for d in online_docs if d["name"] == "Wheel"] == [True]
    before = b.call("list_documents")["documents"]
    world["server"].stop()
    try:
        # the Cloud tab's lists: the ones last seen on this computer, said to be so
        orgs = b.call("collab_projects")
        assert orgs["offline"] is True and orgs["saved_at"] and [o["name"] for o in orgs["orgs"]] == ["Robotics"]
        docs = b.call("collab_documents", project="Rover")
        assert docs["offline"] is True and {d["name"] for d in docs["documents"]} == {d["name"] for d in online_docs}
        assert docs["project"]["id"] == s["project"]
        # nothing new is made, and a part never opened here does not open
        err = b.fails("collab_new_part", project="Rover", name="Hub")
        assert "made only while connected" in err
        assert "opens offline only once it has been opened on this computer" in b.fails(
            "collab_open", document_id="0123456789abcdef0123456789abcdef")
        assert b.call("list_documents")["documents"] == before  # (nothing left behind)
        assert "not a valid document id" in b.fails("collab_open", document_id="../x")
        # the kept part opens offline, and an edit waits for the server
        opened = b.call("collab_open", document_id=s["wheel"])
        assert opened["name"] == "Wheel"
        assert [f["name"] for f in b.call("get_model")["features"]] == ["Sketch1", "Boss-Extrude1"]
        b.call("edit_feature", name="Boss-Extrude1", params={"depth": 20})
        st = b.call("collab_status")["documents"][0]
        assert st["pending"] == 1 and re.fullmatch(r"Offline: 1 changes? waiting", st["summary"])
    finally:
        world["server"].start()  # (even after a failure here: the later tests share this server)
    # the server is back: the change goes in
    d = b.ask(settle=None, timeout=90)["digest"]
    assert d["pending"] == 0 and d["seq"] == st["seq"] + 1


def _files(peer, op, *args):
    """The file browser's operations, as the files_* commands the page and agents call (Cloud root)."""
    if op == "list":
        return peer.call("files_list", root="cloud", key=args[0])["entries"]
    if op == "mkdir":
        return peer.call("files_mkdir", root="cloud", parent=args[0], name=args[1])
    if op == "rename":
        return peer.call("files_rename", root="cloud", key=args[0], name=args[1])
    assert op == "move"
    return peer.call("files_move", root="cloud", key=args[0], to_root="cloud", to_key=args[1])


def test_a_part_renamed_and_moved_while_open_stays_open_and_follows(world):
    """Review Focus 2: renamed and moved from the file browser here, then renamed by someone else, the open cloud
    part stays open and in sync; its tab, its status and its Recent entry follow it."""
    b, s, http = world["b"], world["state"], world["http"]
    wheel = s["wheel"]
    assert [r["name"] for r in b.call("recent_files")["recent"] if r.get("doc_id") == wheel] == ["Wheel"]
    b.call("collab_open", document_id=wheel)
    renamed = _files(b, "rename", f"doc:{wheel}", "Front wheel")
    assert renamed["name"] == "Front wheel" and renamed["doc_id"] == wheel
    assert b.call("list_documents")["active"] == "Front wheel"
    st = b.call("collab_status")["documents"][0]
    assert st["document"] == "Front wheel" and st["cloud_name"] == "Front wheel" and st["state"] != "closed"
    chassis = _files(b, "mkdir", f"project:{s['project']}", "Chassis")
    moved = _files(b, "move", f"doc:{wheel}", chassis["key"])
    assert moved["path"] == ["Robotics", "Rover", "Chassis", "Front wheel"]
    assert [e["doc_id"] for e in _files(b, "list", chassis["key"])] == [wheel]
    assert b.call("list_documents")["active"] == "Front wheel"
    mine = [r for r in b.call("recent_files")["recent"] if r.get("doc_id") == wheel]
    assert len(mine) == 1 and mine[0]["name"] == "Front wheel" and mine[0]["folder"].endswith("Chassis")
    # someone else renames it: the next listing here brings the new name to the open part
    tok = http.post("/api/auth/login", json={"email": "ada@example.com", "password": PW}).json()["token"]
    http.patch(f"/api/documents/{wheel}", json={"name": "Rear wheel"},
               headers={"Authorization": f"Bearer {tok}"}).raise_for_status()
    assert [e["name"] for e in _files(b, "list", chassis["key"])] == ["Rear wheel"]
    assert b.call("list_documents")["active"] == "Rear wheel"
    assert b.call("collab_status")["documents"][0]["cloud_name"] == "Rear wheel"
    assert [r["name"] for r in b.call("recent_files")["recent"] if r.get("doc_id") == wheel] == ["Rear wheel"]
    # still the live cloud part: an edit goes to the server
    before = b.ask(settle=None, timeout=60)["digest"]["seq"]
    b.call("edit_feature", name="Boss-Extrude1", params={"depth": 25})
    d = b.ask(settle=before + 1, timeout=60)["digest"]
    assert d["pending"] == 0 and d["seq"] == before + 1


def test_a_part_put_in_the_cloud_with_its_answer_lost_is_not_made_twice_and_copies_out(world):
    """Review Focus 1 against the real server: a part copied into the Cloud whose record says the server's answer
    never came (state "started", no document id) is found there on the retry, by its first state's features (the
    content at seq 0), and not made a second time. Then it copies out again as an .oswprt. (Copies, not moves:
    a move would send the test's file to this computer's real recycle bin.)"""
    import json

    from openswx.collab import ids
    b, s = world["b"], world["state"]
    b.call("new_part", name="Bracket")
    sk = b.call("create_sketch", plane="Top")["sketch"]
    b.call("sketch_rectangle", sketch=sk, corner1=[0, 0], corner2=[30, 12.5])
    b.call("extrude", sketch=sk, depth=4.25)
    b.call("save_part", path=str(b.documents / "Bracket.oswprt"))
    b.call("close_document", name="Bracket")
    to = f"project:{s['project']}"
    first = b.call("files_copy", root="local", key="Bracket.oswprt", to_root="cloud", to_key=to)
    assert first["ok"] == 1 and (b.documents / "Bracket.oswprt").exists()
    made = first["items"][0]["doc_id"]
    records = b.home / "collab" / "docs" / ids.host_of(world["server"].url) / "transfers.json"
    data = json.loads(records.read_text(encoding="utf-8"))
    rec = next(r for r in data["transfers"] if str(r.get("source", "")).endswith("Bracket.oswprt"))
    assert rec["doc_id"] == made and rec["state"] == "done"
    rec.update(state="started", doc_id=None)  # (as if the answer to the create had never come)
    records.write_text(json.dumps(data), encoding="utf-8")
    again = b.call("files_copy", root="local", key="Bracket.oswprt", to_root="cloud", to_key=to)
    assert again["ok"] == 1 and again["items"][0]["doc_id"] == made
    listed = b.call("files_list", root="cloud", key=to)["entries"]
    assert [e["doc_id"] for e in listed if e["name"] == "Bracket"] == [made]
    out = b.call("files_copy", root="cloud", key=f"doc:{made}", to_root="local")
    assert out["ok"] == 1 and out["items"][0]["path"].endswith("Bracket (2).oswprt")
    b.call("open_part", path=out["items"][0]["path"])
    assert [f["name"] for f in b.call("get_model")["features"]] == ["Sketch1", "Boss-Extrude1"]
