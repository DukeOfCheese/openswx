"""An agent session on cloud assemblies, through the MCP server (tools of the core, collab and assembly toolsets), against the
Rust openswx-collab server: Ada (owner) makes a cloud assembly, inserts a cloud part by id pinned to a given `seq`,
lists what moved on (`collab_updates`), takes it for all components (`collab_update`), edits a part in context and
returns (`collab_apply_repins`); Cyd, a viewer, gets the view-only words. Skipped without the server program."""

import pytest

pytest.importorskip("websockets")
pytest.importorskip("openswx_collab_core")
httpx = pytest.importorskip("httpx")

from collab_server import SERVER_BIN, SKIP_REASON, Peer, Server, wait_for  # noqa: E402

PW = "correct horse"
WORDS = "You can view this assembly. Ask a project owner for edit access."

pytestmark = pytest.mark.skipif(SERVER_BIN is None, reason=SKIP_REASON)


@pytest.fixture(scope="module")
def world():
    server = Server()
    server.start()
    w = {}
    try:
        http = httpx.Client(base_url=server.url, timeout=30)
        r = http.post("/api/auth/register", json={"email": "ada@example.com", "password": PW, "name": "Ada"})
        r.raise_for_status()
        h = {"Authorization": f"Bearer {r.json()['token']}"}
        org = http.post("/api/orgs", json={"name": "Robotics"}, headers=h).json()["id"]
        w["ada"] = Peer("ada", "1")
        w["cyd"] = Peer("cyd", "77")
        w["ada"].call("collab_sign_in", server=server.url, email="ada@example.com", password=PW)
        project = w["ada"].call("collab_create_project", name="Rover")["id"]
        inv = http.post(f"/api/orgs/{org}/invites", headers=h, json={
            "email": "cyd@example.com", "projects": [{"project_id": project, "role": "viewer"}]}).json()["token"]
        http.post("/api/auth/register", json={"email": "cyd@example.com", "password": PW, "name": "Cyd",
                                              "invite": inv}).raise_for_status()
        w["cyd"].call("collab_sign_in", server=server.url, email="cyd@example.com", password=PW)
        yield w
    finally:
        for k in ("ada", "cyd"):
            if k in w:
                w[k].close()
        server.remove()


def sent(peer, doc):
    wait_for(lambda: next(d for d in peer.call("collab_status")["documents"] if d["document_id"] == doc)["pending"] == 0,
             what="the edits sent")


def pinned(peer, name):
    return next(c for c in peer.mcp("get_model")["components"] if c["name"] == name)


def test_an_agent_builds_updates_and_edits_in_context(world):
    a, cyd = world["ada"], world["cyd"]
    part = a.call("collab_new_part", project="Rover", name="Plate")["document_id"]
    sk = a.call("create_sketch", plane="Top")["sketch"]
    a.call("sketch_rectangle", sketch=sk, corner1=[-20, -10], corner2=[20, 10])
    a.call("extrude", sketch=sk, depth=5)
    sent(a, part)
    rig = a.mcp("collab_new_assembly", project="Rover", name="Rig")
    rig_id = rig["document_id"]
    listed = a.mcp("collab_insertable")["documents"]
    plate = next(d for d in listed if d["id"] == part)
    assert plate["kind"] == "part" and isinstance(plate["seq"], int)
    assert a.mcp("insert_component", document_id=part, seq=plate["seq"])["component"] == "Plate-1"
    comp = pinned(a, "Plate-1")
    assert comp["cloud"]["document"] == part and comp["cloud"]["seq"] == plate["seq"]
    assert a.mcp("collab_updates")["documents"] == []

    # the part moves on: the assembly lists it, and updating all (no components) takes it
    a.call("activate_document", name="Plate")
    sk2 = a.call("create_sketch", plane="Top")["sketch"]
    a.call("sketch_circle", sketch=sk2, center=[0, 0], radius=3)
    a.call("extrude", sketch=sk2, depth=4)
    sent(a, part)
    a.call("activate_document", name="Rig")
    ups = wait_for(lambda: a.mcp("collab_updates")["documents"] or None, what="the part's newer changes")
    assert [d["document"] for d in ups] == [part] and ups[0]["components"] == ["Plate-1"]
    done = a.mcp("collab_update")  # (components omitted: every component with newer changes)
    assert done["updated"] == ["Plate-1"]
    assert pinned(a, "Plate-1")["cloud"]["seq"] == ups[0]["head_seq"]
    assert a.mcp("collab_updates")["documents"] == []

    # edit in context on a cloud part: a real edit, then back; the component is re-pinned to the edit's state
    before = pinned(a, "Plate-1")["cloud"]["seq"]
    a.mcp("edit_in_context", component="Plate-1")
    sk3 = a.call("create_sketch", plane="Top")["sketch"]
    a.call("sketch_circle", sketch=sk3, center=[10, 0], radius=2)
    a.call("extrude", sketch=sk3, depth=3)
    sent(a, part)
    accepted = next(d for d in a.call("collab_status")["documents"] if d["document_id"] == part)["seq"]
    assert accepted > before
    back = a.mcp("return_to_assembly")
    wait_for(lambda: next((d["pending"] == 0 and d["seq"] >= accepted for d in a.call("collab_status")["documents"]
                           if d["document_id"] == part), False), timeout=30, what="the part's edits accepted")
    out = a.mcp("collab_apply_repins")  # (unconditionally: whichever path made the pin, it is asserted either way)
    made = (back["repin"]["made"], out["made"])
    assert "Plate-1" in made[0] + made[1]
    assert not (made[0] and made[1])  # (made once, not twice)
    assert out["dropped"] == [] and out["waiting"] == []
    assert pinned(a, "Plate-1")["cloud"]["seq"] == accepted
    assert a.mcp("collab_apply_repins") == {"made": [], "dropped": [], "waiting": []}

    # a viewer gets the words, not a silent failure
    cyd.call("collab_open", document_id=rig_id)
    assert WORDS in cyd.mcp_fails("collab_update")
    assert WORDS in cyd.mcp_fails("insert_component", document_id=part)
