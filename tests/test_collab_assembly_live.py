"""Cloud assemblies end to end on protocol 2: the Rust openswx-collab server and openswx processes (tests/collab_peer.py)
editing one cloud assembly. Ada owns the project Rover, Bob edits in it and Cyd only views it; each reaches the server
through their own relay (collab_server.Proxy), which a test cuts to take them offline.

Ada makes two cloud parts (Base, with a pin on top, and Bracket, with a hole) and a subassembly Sub (one Bracket),
then the assembly Rig, puts Base, a Bracket and Sub in it and mates the bracket onto the base and over the pin. In
order, sharing the server and the peers: Bob opens Rig and both see the same pins, positions and volume; Bob moves a
component and Ada shows it as given (nothing sent back); Ada deletes the pin and names a version, so Bob gets
`reference.update` and the update banner, Review lists the mate that would fail (the concentric one), Update makes it
fail and undo takes it back; a cycle (Rig put into
Sub) gets past the client inside a batch, and the server refuses it: rolled back, with a Sync issue; Ada and Bob both
insert a bracket offline, both name it Bracket-2, and Bob's comes in as Bracket-3 with his mate rewritten; Cyd opens
Rig view only, with the banner and no Review; Bob, started again offline, opens Rig from this computer, edits, and the
change goes when he is back.

Then edit in context and the drive: Ada edits Bracket in the context of Rig and returns, which re-pins all three
brackets in one change, and Bob, opening Sub (which uses the bracket at its old state), gets the update banner; Ada
edits in context offline, quits, starts again and goes online: the part's edit goes, and the re-pin is made as Rig
opens; Bob makes a new assembly in a cloud folder through the drive (files_mkdir, then New Assembly there) and Ada
finds it with files_list and opens it with files_open; and deleting a part that assemblies use is refused with
`... Used in: <their names>`.

Then moving in and copying out: Ada moves Bolt.oswprt into the Cloud on its own, then a local Robot.oswasm that uses
Bolt (by then only its copy and the record of that move), Arm.oswprt in parts/, a STEP-imported part and a
subassembly Wrist.oswasm that uses Arm too, with Robot open. files_move lists what will go first (Bolt reused at its
latest state, the import made from its copy); confirmed, four documents are made, Bolt is pinned at its head, the
files go to the (test) trash, parts/ becomes a cloud folder and Ada's open Robot is the cloud one. Bob opens it: the
volume the local Robot had. Arm.oswprt, back from the trash, copied to the Cloud and changed, stops a move of an
assembly that uses it with `changed_files`. Bob copies Robot out online, and again with his server's address naming
a closed port (from what is kept on his computer): both open whole, with the same volume.

After each step the peers agree with each other and with the server's copy (`agree`: the same document, pins, poses,
failing mates and volume). Skipped without the server program (tests/collab_server.py says where it is looked for).
"""

import math
import os
import shutil
import socket
import time
from pathlib import Path

import pytest

pytest.importorskip("websockets")
pytest.importorskip("openswx_collab_core")
httpx = pytest.importorskip("httpx")

from collab_server import SERVER_BIN, SKIP_REASON, Peer, Proxy, Server, wait_for  # noqa: E402

PW = "correct horse"
CYCLE = "that assembly uses this one"
PIN = math.pi * 5 ** 2 * 10  # the pin on the base; each bracket has a hole as large
VOLUME = 100 * 60 * 20 + PIN + 2 * (40 * 20 * 10 - PIN)  # Base, Bracket-1 and Sub's bracket
SAME = ("doc", "components", "failing", "volume", "seq", "placeholders")

pytestmark = pytest.mark.skipif(SERVER_BIN is None, reason=SKIP_REASON)


def _join(http, org, h, project, email, name, role):
    inv = http.post(f"/api/orgs/{org}/invites", headers=h, json={
        "email": email, "projects": [{"project_id": project, "role": role}]}).json()["token"]
    http.post("/api/auth/register", json={"email": email, "password": PW, "name": name,
                                          "invite": inv}).raise_for_status()


@pytest.fixture(scope="module")
def world():
    server = Server()
    server.start()
    proxies = {k: Proxy(server.port) for k in "abc"}
    w = {"server": server, "state": {}, **{"p" + k: p for k, p in proxies.items()}}
    try:
        http = httpx.Client(base_url=server.url, timeout=30)
        ada = http.post("/api/auth/register", json={"email": "ada@example.com", "password": PW, "name": "Ada"})
        ada.raise_for_status()
        h = {"Authorization": f"Bearer {ada.json()['token']}"}
        org = http.post("/api/orgs", json={"name": "Robotics"}, headers=h).json()["id"]
        w.update(http=http, ada=h, a=Peer("ada", "1"))
        w["b"] = Peer("bob", "4242")  # (different hash seeds: set order must not reach geometry)
        w["c"] = Peer("cyd", "77")
        w["a"].call("collab_sign_in", server=w["pa"].url, email="ada@example.com", password=PW)
        project = w["a"].call("collab_create_project", name="Rover")
        w["project"] = project["id"]
        _join(http, org, h, project["id"], "bob@example.com", "Bob", "editor")
        _join(http, org, h, project["id"], "cyd@example.com", "Cyd", "viewer")
        w["b"].call("collab_sign_in", server=w["pb"].url, email="bob@example.com", password=PW)
        w["c"].call("collab_sign_in", server=w["pc"].url, email="cyd@example.com", password=PW)
        yield w
    finally:
        for k in "abc":
            if k in w:
                w[k].close()
        for p in proxies.values():
            p.close()
        server.remove()


# ---------------------------------------------------------------------- helpers
def status(peer, doc: str) -> dict:
    """The collab_status entry of one cloud document."""
    return next(d for d in peer.call("collab_status")["documents"] if d["document_id"] == doc)


def show(peer, name: str) -> dict:
    """Make the open document `name` the active one; its summary."""
    return peer.call("activate_document", name=name)


def server_doc(w, doc: str) -> dict:
    return w["http"].get(f"/api/documents/{doc}/content", headers=w["ada"]).json()


def agree(w, *who: str, name: str = "Rig") -> tuple[dict, ...]:
    """The peers (default Ada and Bob) up to date on the assembly `name`: nothing of theirs waiting, the same seq,
    document, pins, poses, failing mates and volume as each other, and the server's document."""
    from collab_server import fingerprint
    peers = [w[k] for k in (who or ("a", "b"))]
    for p in peers:
        show(p, name)
    seq = max(p.ask(settle=None)["digest"]["seq"] for p in peers)
    ds = [p.ask(settle=seq)["digest"] for p in peers]
    for d in ds[1:]:
        for k in SAME:
            assert d[k] == ds[0][k], f"{k}: {ds[0][k]!r} / {d[k]!r}"
    for d in ds:
        assert d["doc"] == d["confirmed"]
    on_server = server_doc(w, w["state"]["docs"][name])
    assert on_server["seq"] == ds[0]["seq"]
    assert ds[0]["doc"] == fingerprint(on_server["content"]), "the server has another document"
    return tuple(ds)


def offline(w, who: str) -> None:
    """Cut that peer's relay and wait until its open cloud documents see the connection gone."""
    w["p" + who].down()
    w[who].ask(offline=20)
    wait_for(lambda: not any(d["online"] for d in w[who].call("collab_status")["documents"]), timeout=20,
             what=f"{who} offline")


def back(w, who: str) -> None:
    w["p" + who].up()


def box(peer, name: str, project: str, x: float, z: float, depth: float) -> tuple[str, str]:
    """A new cloud part: a box x by z on Top, `depth` high. (document id, extrude name)."""
    doc = peer.call("collab_new_part", project=project, name=name)["document_id"]
    sk = peer.call("create_sketch", plane="Top")["sketch"]
    peer.call("sketch_rectangle", sketch=sk, corner1=[-x / 2, -z / 2], corner2=[x / 2, z / 2])
    ext = peer.call("extrude", sketch=sk, depth=depth)["feature"]
    return doc, ext


def top_face(peer) -> str:
    """The part's highest face looking up (to sketch on)."""
    f = max((f for f in peer.call("get_topology")["faces"] if f["normal"][1] > 0.99), key=lambda f: f["point"][1])
    return f.get("name") or f["id"]


def hole(peer, radius: float, depth: float, cut: bool) -> str:
    """A cylinder of `radius` at the middle of the part's top face: a boss on it, or a hole cut into it."""
    sk = peer.call("create_sketch", plane=top_face(peer))["sketch"]
    peer.call("sketch_circle", sketch=sk, center=[0, 0], radius=radius)
    return peer.call("cut_extrude" if cut else "extrude", sketch=sk, depth=depth)["feature"]


def face(peer, component: str, kind: str, normal_y: float = 0.0) -> str:
    """The assembly face id of `component`: its cylinder, or its lowest plane whose normal is +-Y."""
    faces = [f for f in peer.call("get_topology")["faces"] if f["id"].startswith(component + "/")
             and f["type"] == kind and (kind == "cylinder" or abs(f["normal"][1] - normal_y) < 1e-6)]
    return min(faces, key=lambda f: f["point"][1])["id"]


def comps(d: dict) -> dict:
    """Component name -> (pin, pose) from a digest."""
    return {n: (ref, pose) for n, ref, pose in d["components"]}


def mates(peer) -> list[dict]:
    return peer.call("get_model")["mates"]


# ---------------------------------------------------------------------- the steps, in order
def test_ada_makes_an_assembly_of_cloud_parts_and_a_subassembly(world):
    a, st = world["a"], world["state"]
    base, _ = box(a, "Base", "Rover", 100, 60, 20)
    boss = hole(a, 5, 10, cut=False)  # (a pin on top)
    bracket, _ = box(a, "Bracket", "Rover", 40, 20, 10)
    hole(a, 5, 10, cut=True)  # (the bracket goes over the pin)
    sub = a.call("collab_new_assembly", project="Rover", name="Sub")["document_id"]
    assert a.call("insert_component", document_id=bracket)["component"] == "Bracket-1"
    rig = a.call("collab_new_assembly", project="Rover", name="Rig")["document_id"]
    st.update(base=base, bracket=bracket, boss=boss, docs={"Rig": rig, "Sub": sub})
    a.call("insert_component", document_id=base)
    a.call("insert_component", document_id=bracket, position=[0, 80, 0])
    out = a.call("insert_component", document_id=sub, position=[150, 0, 0])
    assert out["component"] == "Sub-1"
    a.call("add_mate", type="coincident", entity1=face(a, "Base-1", "plane", 1), entity2=face(a, "Bracket-1", "plane", -1))
    m = a.call("add_mate", type="concentric", entity1=face(a, "Base-1", "cylinder"), entity2=face(a, "Bracket-1", "cylinder"))
    st["mate"] = m["mate"]  # (fails once the pin is gone)
    s = a.call("get_model")
    assert [c["name"] for c in s["components"]] == ["Base-1", "Bracket-1", "Sub-1"]
    assert {c["name"]: c["cloud"]["document"] for c in s["components"]} == {"Base-1": base, "Bracket-1": bracket,
                                                                         "Sub-1": sub}
    bracket1 = next(c for c in s["components"] if c["name"] == "Bracket-1")
    assert bracket1["position"] == pytest.approx([0, 20, 0], abs=1e-6)  # (on the base, over the pin)
    assert not s["errors"] and s["volume_mm3"] == pytest.approx(VOLUME, rel=1e-6)
    wait_for(lambda: status(a, rig)["pending"] == 0 and status(a, rig)["online"], what="Rig sent")


def test_bob_opens_it_and_both_agree(world):
    b, st = world["b"], world["state"]
    opened = b.call("collab_open", document_id=st["docs"]["Rig"])
    assert opened["role"] == "editor"
    da, db = agree(world)
    assert [n for n, _, _ in db["components"]] == ["Base-1", "Bracket-1", "Sub-1"]
    assert comps(db)["Base-1"][0]["document"] == st["base"] and not db["placeholders"] and not db["failing"]
    assert db["volume"] == pytest.approx(VOLUME, rel=1e-6)


def test_bob_moves_a_component_and_ada_shows_it_as_given(world):
    a, b, st = world["a"], world["b"], world["state"]
    before = agree(world)[0]
    show(b, "Rig")
    b.call("move_component", name="Sub-1", position=[150, 0, 40])
    da, db = agree(world)
    assert da["seq"] == before["seq"] + 1
    assert comps(da)["Sub-1"][1][3:] == pytest.approx([150, 0, 40], abs=1e-6)
    assert comps(da)["Bracket-1"] == comps(before)["Bracket-1"] and comps(da)["Base-1"] == comps(before)["Base-1"]
    # (Ada shows Bob's change as it came: nothing solved, so nothing of hers goes back. A change of Bob's after it is
    # the marker: once both have it, the server holds exactly his two changes, and Ada has nothing waiting to go.)
    b.call("save_display_state", name="Marker", hidden=[])
    da2, _ = agree(world)
    assert da2["seq"] == da["seq"] + 1 == server_doc(world, st["docs"]["Rig"])["seq"]
    assert status(a, st["docs"]["Rig"])["pending"] == 0


def test_a_named_version_brings_the_banner_review_update_and_undo(world):
    a, b, st = world["a"], world["b"], world["state"]
    rig = st["docs"]["Rig"]
    before = agree(world)[1]
    assert "cloud_updates" in show(b, "Rig") and show(b, "Rig")["cloud_updates"] is None
    show(a, "Base")
    a.call("delete_feature", name=st["boss"])  # (the pin goes, and with it the face Concentric1 needs)
    t0 = time.time()
    a.call("collab_name_version", name="Rev B")
    # (Bob's assembly checks every 5 minutes; the server's reference.update makes it check at once)
    banner = wait_for(lambda: show(b, "Rig").get("cloud_updates"), timeout=30, what="Bob's update banner")
    assert time.time() - t0 < 60
    assert banner["text"] == "1 part has newer changes" and banner["review"] is True and banner["as_of"] is None
    marks = {c["name"]: c["cloud"]["update"] for c in show(b, "Rig")["components"]}
    assert marks == {"Base-1": "version", "Bracket-1": None, "Sub-1": None}

    review = b.call("collab_updates")
    [e] = review["documents"]
    assert e["document"] == st["base"] and e["components"] == ["Base-1"] and e["update"] == "version"
    assert e["latest_version"]["name"] == "Rev B" and e["authors"] == ["Ada"]
    latest = next(t for t in e["targets"] if t["label"] == "latest")
    assert latest["cannot"] is None and e["failing"][str(latest["seq"])] == [st["mate"]]

    out = b.call("collab_update")
    assert out["updated"] == ["Base-1"] and out["failing_mates"] == [st["mate"]]
    da, db = agree(world)
    assert comps(db)["Base-1"][0] == {"document": st["base"], "seq": latest["seq"], "version": "Rev B"}
    assert db["failing"] == [st["mate"]]
    assert db["volume"] == pytest.approx(before["volume"] - PIN, rel=1e-6)
    assert show(b, "Rig")["cloud_updates"] is None or wait_for(lambda: show(b, "Rig")["cloud_updates"] is None,
                                                               what="the banner gone")
    assert b.call("undo")["undone"] is True  # (offline too: the update is an ordinary change)
    da, db = agree(world)
    assert comps(db)["Base-1"][0] == comps(before)["Base-1"][0] and not db["failing"]
    assert db["volume"] == pytest.approx(before["volume"], rel=1e-6)
    wait_for(lambda: show(b, "Rig").get("cloud_updates"), what="the banner back")
    assert status(b, rig)["pending"] == 0


def test_a_cycle_the_client_cannot_see_inside_a_batch_is_refused_and_rolled_back(world):
    """Rig uses Sub, so Rig cannot go into Sub. A batch cannot wait for the server, so the client does not walk Rig's
    tree there (the server has the last word): the insert is shown, sent, refused, taken back, with a Sync issue."""
    a, st = world["a"], world["state"]
    sub = st["docs"]["Sub"]
    show(a, "Sub")
    assert a.call("collab_fetch_state", document_id=st["docs"]["Rig"])["kind"] == "assembly"
    assert "uses this assembly" in a.fails("insert_component", document_id=st["docs"]["Rig"])  # (outside a batch)
    n = len(status(a, sub)["conflicts"])
    issues = {i["id"] for i in a.call("collab_issues")["issues"]}
    got = a.call("batch", commands=[{"name": "insert_component", "args": {"document_id": st["docs"]["Rig"]}}])
    assert got["results"][0]["component"] == "Rig-1"  # (shown at once: the server answers after)
    c = wait_for(lambda: (lambda cs: cs[-1] if len(cs) > n else None)(status(a, sub)["conflicts"]),
                 what="the insert refused")
    assert c["code"] == "invalid" and CYCLE in c["text"], c
    new = [i for i in a.call("collab_issues")["issues"] if i["id"] not in issues]
    assert [(i["kind"], i["doc_id"]) for i in new] == [("refused", sub)] and CYCLE in new[0]["why"], new
    agree(world, "a", name="Sub")  # (Ada's Sub is the server's again)
    assert [x["name"] for x in show(a, "Sub")["components"]] == ["Bracket-1"]
    assert [x["name"] for x in server_doc(world, sub)["content"]["components"]] == ["Bracket-1"]


def test_two_offline_inserts_of_one_name_and_one_is_renamed_with_its_mate(world):
    a, b, st = world["a"], world["b"], world["state"]
    rig = st["docs"]["Rig"]
    agree(world)
    assert b.call("collab_fetch_state", document_id=st["bracket"])["seq"] >= 1  # (so it can go in offline)
    offline(world, "a")
    offline(world, "b")
    for p, z in ((a, -30), (b, 30)):
        show(p, "Rig")
        assert p.call("insert_component", document_id=st["bracket"], position=[20, 100, z])["component"] == "Bracket-2"
        p.call("add_mate", type="coincident", entity1="Base-1/Right Plane", entity2="Bracket-2/Right Plane")
    assert status(a, rig)["pending"] == 2 and status(b, rig)["pending"] == 2
    back(world, "a")
    wait_for(lambda: status(a, rig)["online"] and status(a, rig)["pending"] == 0, timeout=30, what="Ada's sent")
    back(world, "b")
    da, db = agree(world)
    names = [n for n, _, _ in db["components"]]  # (the two inserts in an order both agree on, whichever it is)
    assert names[:3] == ["Base-1", "Bracket-1", "Sub-1"] and sorted(names[3:]) == ["Bracket-2", "Bracket-3"]
    assert comps(db)["Bracket-2"][1][3:] == pytest.approx([0, 100, -30], abs=1e-6)  # (Ada's, in first)
    assert comps(db)["Bracket-3"][1][3:] == pytest.approx([0, 100, 30], abs=1e-6)  # (Bob's, renamed)
    by_comp = {}
    for m in mates(b):
        on = {m["a"]["component"], m["b"]["component"]} - {"Base-1"}
        if len(on) == 1:
            by_comp.setdefault(on.pop(), []).append(m["name"])
    assert len(by_comp.get("Bracket-2", [])) == 1 and len(by_comp.get("Bracket-3", [])) == 1  # (Bob's mate rewritten)
    assert len({m["name"] for m in mates(b)}) == len(mates(b))  # (mate names stay distinct too)
    assert not db["failing"] and status(b, rig)["pending"] == 0
    assert not [c for c in status(b, rig)["conflicts"] if c.get("code") != "name_taken"]


def test_a_viewer_opens_it_view_only_with_the_banner_and_no_review(world):
    c, st = world["c"], world["state"]
    rig = st["docs"]["Rig"]
    opened = c.call("collab_open", document_id=rig)
    assert opened["role"] == "viewer"
    agree(world, "a", "c")
    s = status(c, rig)
    assert s["view_only"]["reason"] == "viewer" and "assembly" in s["view_only"]["message"]
    banner = wait_for(lambda: show(c, "Rig").get("cloud_updates"), what="Cyd's banner")
    assert banner == {"text": "1 part has newer changes", "as_of": None, "review": False}
    words = "You can view this assembly. Ask a project owner for edit access."
    assert words in c.fails("collab_update")
    assert words in c.fails("move_component", name="Sub-1", position=[0, 0, 0])


def test_bob_started_again_offline_opens_it_from_this_computer_and_edits(world):
    b, st = world["b"], world["state"]
    rig = st["docs"]["Rig"]
    before = agree(world)[1]
    wait_for(lambda: b.ask(kept=True)["kept"], timeout=60, what="Bob's assembly kept on this computer")
    b.kill()
    world["pb"].down()
    world["b"] = b = Peer("bob", "4242", home=b.home)
    opened = b.call("collab_open", document_id=rig)  # (no server: from the store, parts from the state cache)
    assert opened["name"] == "Rig"
    s = status(b, rig)
    assert not s["online"] and s["sync_state"] != "Partly on this computer"
    now = b.ask(digest=True)["digest"]
    assert now["components"] == before["components"] and not now["placeholders"]
    assert now["volume"] == pytest.approx(before["volume"], rel=1e-9)
    b.call("move_component", name="Sub-1", position=[150, 0, -40])
    assert status(b, rig)["pending"] == 1
    back(world, "b")
    da, db = agree(world)
    assert comps(da)["Sub-1"][1][3:] == pytest.approx([150, 0, -40], abs=1e-6)
    assert db["pending"] == 0 and da["seq"] == before["seq"] + 1


# ---------------------------------------------------------------------- B2: edit in context and the drive, in order
USED = "assemblies use this part or subassembly; remove it from them first. Used in: "
BOSS = 3 * 6 * 2  # (the boss an edit in context puts on the bracket)


def kept(peer, name: str) -> None:
    """Wait until the open cloud document `name` is on disk whole (its snapshot holds every change)."""
    show(peer, name)
    wait_for(lambda: peer.ask(kept=True)["kept"], timeout=60, what=f"{name} kept on this computer")


def boss(peer) -> None:
    """A small boss on the active part's top face, clear of its hole: a real edit, every mate's faces kept."""
    sk = peer.call("create_sketch", plane=top_face(peer))["sketch"]
    peer.call("sketch_rectangle", sketch=sk, corner1=[6, -3], corner2=[9, 3])
    peer.call("extrude", sketch=sk, depth=2)


def brackets(d: dict, bracket: str) -> dict:
    """The components of a digest pinned to the bracket: name -> pinned seq."""
    return {n: ref["seq"] for n, (ref, _) in comps(d).items() if ref["document"] == bracket}


def test_an_edit_in_context_is_one_re_pin_and_another_assembly_using_the_part_offers_it(world):
    a, b, st = world["a"], world["b"], world["state"]
    bracket, sub = st["bracket"], st["docs"]["Sub"]
    before = agree(world)[0]
    pins = brackets(before, bracket)
    assert sorted(pins) == ["Bracket-1", "Bracket-2", "Bracket-3"] and len(set(pins.values())) == 1
    show(a, "Rig")
    out = a.call("edit_in_context", component="Bracket-1")
    assert out["document_id"] == bracket and out["view_only"] is None
    boss(a)
    wait_for(lambda: status(a, bracket)["pending"] == 0, timeout=30, what="the edit accepted")
    accepted = status(a, bracket)["seq"]
    assert accepted > next(iter(pins.values()))
    ret = a.call("return_to_assembly")
    assert sorted(ret["repin"]["made"]) == sorted(pins) and not ret["repin"]["pending"]
    da, db = agree(world)
    assert da["seq"] == before["seq"] + 1  # (one change re-pins every component at that state)
    assert brackets(db, bracket) == dict.fromkeys(pins, accepted)
    assert db["failing"] == before["failing"] and not db["placeholders"]
    assert db["volume"] == pytest.approx(before["volume"] + 3 * BOSS, rel=1e-6)  # (Sub's bracket keeps its pin)

    # Bob, in Sub (another assembly using the part, at its old state): the update banner, and Review lists it
    b.call("collab_open", document_id=sub)
    banner = wait_for(lambda: show(b, "Sub").get("cloud_updates"), timeout=30, what="Bob's banner in Sub")
    assert banner == {"text": "1 part has newer changes", "as_of": None, "review": True}
    assert {c["name"]: c["cloud"]["update"] for c in show(b, "Sub")["components"]} == {"Bracket-1": "edits"}
    [e] = b.call("collab_updates")["documents"]
    assert e["document"] == bracket and e["components"] == ["Bracket-1"] and e["update"] == "edits"
    assert e["head_seq"] == accepted and e["authors"] == ["Ada"]


def test_an_offline_edit_in_context_is_re_pinned_when_the_assembly_opens_after_a_restart(world):
    a, st = world["a"], world["state"]
    rig, bracket = st["docs"]["Rig"], st["bracket"]
    before = agree(world)[0]
    pins = brackets(before, bracket)
    kept(a, "Bracket")
    kept(a, "Rig")
    offline(world, "a")
    show(a, "Rig")
    a.call("edit_in_context", component="Bracket-1")
    sk = a.call("create_sketch", plane=top_face(a))["sketch"]  # (a second boss, on the other side)
    a.call("sketch_rectangle", sketch=sk, corner1=[-9, -3], corner2=[-6, 3])
    a.call("extrude", sketch=sk, depth=2)
    assert status(a, bracket)["pending"] >= 1
    ret = a.call("return_to_assembly")
    assert ret["repin"]["made"] == [] and ret["repin"]["pending"] is True
    assert status(a, rig)["pending"] == 0  # (nothing for the assembly yet: the re-pin waits for the part)
    kept(a, "Bracket")  # (the edit waiting, on disk)
    a.kill()
    world["a"] = a = Peer("ada", "1", home=a.home)
    back(world, "a")
    # (the part first, so its edit goes and is answered; then it is closed and the assembly opens without it)
    a.call("collab_open", document_id=bracket)
    wait_for(lambda: status(a, bracket)["online"] and status(a, bracket)["pending"] == 0, timeout=30,
             what="the offline edit accepted")
    accepted = status(a, bracket)["seq"]
    a.call("close_document", name="Bracket")
    a.call("collab_open", document_id=rig)
    wait_for(lambda: {c["name"]: c["cloud"]["seq"] for c in show(a, "Rig")["components"]
                      if c["cloud"]["document"] == bracket} == dict.fromkeys(pins, accepted),
             timeout=30, what="the re-pin made as the assembly opened")
    da, db = agree(world)
    assert da["seq"] == before["seq"] + 1 and brackets(db, bracket) == dict.fromkeys(pins, accepted)
    assert db["volume"] == pytest.approx(before["volume"] + 3 * BOSS, rel=1e-6)
    assert status(a, rig)["pending"] == 0


def test_a_new_assembly_in_a_cloud_folder_made_and_opened_through_the_drive(world):
    a, b, st = world["a"], world["b"], world["state"]
    folder = b.call("files_mkdir", root="cloud", name="Frames", parent=f"project:{world['project']}")
    assert folder["kind"] == "folder" and folder["key"].startswith("folder:")
    made = b.call("collab_new_assembly", project="Rover", name="Frame", folder=folder["key"][len("folder:"):])
    assert b.call("insert_component", document_id=st["bracket"])["component"] == "Bracket-1"
    wait_for(lambda: status(b, made["document_id"])["pending"] == 0, timeout=30, what="Frame sent")
    st["docs"]["Frame"] = made["document_id"]
    listed = a.call("files_list", root="cloud", key=folder["key"])["entries"]
    assert [(e["name"], e["kind"], e["doc_id"]) for e in listed] == [("Frame", "assembly", made["document_id"])]
    assert a.call("files_open", root="cloud", key=listed[0]["key"])["opened"] == made["document_id"]
    da, db = agree(world, name="Frame")
    assert [n for n, _, _ in da["components"]] == ["Bracket-1"] and not da["placeholders"]


def test_deleting_a_part_assemblies_use_says_which(world):
    a, st = world["a"], world["state"]
    project = f"project:{world['project']}"
    assert any(e.get("doc_id") == st["base"] for e in a.call("files_list", root="cloud", key=project)["entries"])
    assert USED + "Rig" in a.fails("files_delete", root="cloud", key=f"doc:{st['base']}")
    words = a.fails("files_delete", root="cloud", key=f"doc:{st['bracket']}")
    assert USED in words
    assert sorted(words.split(USED, 1)[1].split(", ")) == ["Frame", "Rig", "Sub"]
    for doc in (st["base"], st["bracket"]):  # (both still there)
        assert world["http"].get(f"/api/documents/{doc}/content", headers=world["ada"]).status_code == 200


# ---------------------------------------------------------------------- C: move in, copy out, in order
def local_box(peer, name: str, x: float, z: float, depth: float, path: Path) -> None:
    """A new local part: a box x by z on Top, `depth` high, saved to `path` and closed."""
    peer.call("new_part", name=name)
    sk = peer.call("create_sketch", plane="Top")["sketch"]
    peer.call("sketch_rectangle", sketch=sk, corner1=[-x / 2, -z / 2], corner2=[x / 2, z / 2])
    peer.call("extrude", sketch=sk, depth=depth)
    peer.call("save_part", path=str(path))
    peer.call("close_document", name=name)


def cloud_ids(peer, key: str) -> dict:
    """The documents of a cloud project or folder as files_list shows them: id -> name."""
    return {e["doc_id"]: e["name"] for e in peer.call("files_list", root="cloud", key=key)["entries"] if e["doc_id"]}


def whole(peer, path: str, volume: float) -> None:
    """Open the local assembly at `path`: every component there, none a placeholder, and the volume `volume`."""
    opened = peer.call("open_part", path=path)
    assert "warning" not in opened, opened
    m = peer.call("get_model")
    assert m["components"] and not [c["name"] for c in m["components"] if c.get("placeholder")]
    assert m["volume_mm3"] == pytest.approx(volume, rel=1e-6)
    peer.call("close_document")


def test_a_local_assembly_moves_into_the_cloud_with_each_part_once(world):
    """Ada moves Bolt in on its own (2b), then a local Robot that uses Bolt (only its copy and the record of that
    move are left), Arm in parts/, a STEP-imported Clamp and a subassembly Wrist that uses Arm too."""
    a, st = world["a"], world["state"]
    docs, trash, to = a.documents, a.home / "trash", f"project:{world['project']}"
    (docs / "parts").mkdir(parents=True, exist_ok=True)
    local_box(a, "Bolt", 8, 8, 30, docs / "Bolt.oswprt")
    out = a.call("files_move", root="local", key="Bolt.oswprt", to_root="cloud", to_key=to)
    assert out["ok"] == 1 and out["failed"] == 0 and (trash / "Bolt.oswprt").exists()
    bolt = out["items"][0]["doc_id"]
    shutil.copyfile(trash / "Bolt.oswprt", docs / "Bolt.oswprt")  # (back for a moment, to insert it)
    local_box(a, "Arm", 60, 10, 10, docs / "parts" / "Arm.oswprt")
    a.call("new_part", name="Clamp")
    sk = a.call("create_sketch", plane="Top")["sketch"]
    a.call("sketch_circle", sketch=sk, center=[0, 0], radius=6)
    a.call("extrude", sketch=sk, depth=12)
    step = a.home / "Clamp.step"  # (outside the Local folders; imported, so it lives only in the assembly)
    a.call("export_file", path=str(step), format="step")
    a.call("close_document", name="Clamp")
    a.call("new_assembly", name="Wrist")
    a.call("insert_component", source=str(docs / "parts" / "Arm.oswprt"))
    a.call("save_part", path=str(docs / "Wrist.oswasm"))
    a.call("close_document", name="Wrist")
    a.call("new_assembly", name="Robot")
    a.call("insert_component", source=str(docs / "Bolt.oswprt"))
    a.call("insert_component", source=str(docs / "parts" / "Arm.oswprt"), position=[0, 0, 50])
    a.call("insert_component", source=str(docs / "Wrist.oswasm"), position=[100, 0, 0])
    a.call("insert_component", source=str(step), position=[0, 0, -50])
    a.call("save_part", path=str(docs / "Robot.oswasm"))
    (docs / "Bolt.oswprt").unlink()  # (Bolt is now only Robot's copy and the record of its move)
    before = a.call("get_model")  # (Robot stays open)
    assert len(before["components"]) == 4 and not before["errors"]
    root_before = cloud_ids(a, to)

    asked = a.call("files_move", root="local", key="Robot.oswasm", to_root="cloud", to_key=to)
    assert asked["needs"] == "confirm_assemblies" and asked["moved"] is False
    assert asked["unsaved"] == [] and asked["changed"] == [] and asked["assemblies"] == []
    how = {m["name"]: m["how"] for m in asked["moving"]}
    [clamp] = [n for n, h in how.items() if h == "from_copy"]
    assert how == {"Bolt": "reused", "Arm": "new", clamp: "from_copy", "Wrist": "new", "Robot": "new"}
    head = world["http"].get(f"/api/documents/{bolt}", headers=world["ada"]).json()["seq"]
    rows = {m["name"]: m for m in asked["moving"]}
    assert f"(seq {head})" in rows["Bolt"]["detail"] and rows["Arm"]["folder"] == "parts"
    assert sorted(os.path.basename(p) for p in asked["leaving"]) == ["Arm.oswprt", "Robot.oswasm", "Wrist.oswasm"]
    assert (docs / "Robot.oswasm").exists()  # (asking moves nothing)

    out = a.call("files_move", root="local", key="Robot.oswasm", to_root="cloud", to_key=to,
                 confirm_assemblies="move")
    assert out["failed"] == 0, out
    made = {i: n for i, n in cloud_ids(a, to).items() if i not in root_before}
    [parts] = [e for e in a.call("files_list", root="cloud", key=to)["entries"] if e["name"] == "parts"]
    assert parts["kind"] == "folder"
    in_parts = cloud_ids(a, parts["key"])
    assert sorted(made.values()) == sorted(["Robot", "Wrist", clamp]) and list(in_parts.values()) == ["Arm"]
    robot = next(i for i, n in made.items() if n == "Robot")
    refs = {c["name"]: c["ref"] for c in server_doc(world, robot)["content"]["components"]}
    assert refs["Bolt-1"] == {"document": bolt, "seq": head}  # (pinned at its head)
    assert refs["Arm-1"]["document"] == next(iter(in_parts))
    for f in ("Robot.oswasm", "Wrist.oswasm", "parts/Arm.oswprt"):
        assert not (docs / f).exists() and (trash / os.path.basename(f)).exists(), f
    assert step.exists()  # (the STEP file was never part of the move)
    open_now = a.call("list_documents")
    assert open_now["active"] == "Robot"
    assert [d["path"] for d in open_now["documents"] if d["name"] == "Robot"] == [None]  # (the cloud Robot)
    assert status(a, robot)["online"]
    st["docs"]["Robot"] = robot
    st["robot_volume"] = before["volume_mm3"]


def test_bob_opens_the_moved_assembly_with_the_volume_it_had(world):
    b, st = world["b"], world["state"]
    assert b.call("collab_open", document_id=st["docs"]["Robot"])["role"] == "editor"
    m = b.call("get_model")
    assert not [c["name"] for c in m["components"] if c.get("placeholder")]
    assert m["volume_mm3"] == pytest.approx(st["robot_volume"], rel=1e-6)
    agree(world, name="Robot")


def test_a_restored_arm_changed_since_its_copy_is_asked_about_before_a_move(world):
    """Arm.oswprt back from the trash and copied to the Cloud (a part copy, 2b), then changed: an assembly that
    uses it cannot move until Ada says which Arm it takes (changed_files), and nothing is made or trashed."""
    a = world["a"]
    docs, trash, to = a.documents, a.home / "trash", f"project:{world['project']}"
    arm = docs / "parts" / "Arm.oswprt"
    shutil.copyfile(trash / "Arm.oswprt", arm)
    # (a part copy, so the newest record of Arm.oswprt is a copy: only a copied file that changed is asked about. It
    # leaves a second cloud document named Arm at the project root, beside parts/Arm; no later step looks at it.)
    copied = a.call("files_copy", root="local", key="parts/Arm.oswprt", to_root="cloud", to_key=to)
    assert copied["ok"] == 1 and arm.exists()
    copy_id = copied["items"][0]["doc_id"]
    a.call("open_part", path=str(arm))
    ext = next(f["name"] for f in a.call("get_model")["features"] if f["name"].startswith("Boss-Extrude"))
    a.call("edit_feature", name=ext, params={"depth": 15})
    a.call("save_part")
    a.call("close_document", name="Arm")
    a.call("new_assembly", name="Hand")
    a.call("insert_component", source=str(arm))
    a.call("save_part", path=str(docs / "Hand.oswasm"))
    a.call("close_document", name="Hand")
    root_before = cloud_ids(a, to)

    changed = [{"path": str(arm.resolve()), "name": "Arm", "kind": "part", "doc_id": copy_id}]
    asked = a.call("files_move", root="local", key="Hand.oswasm", to_root="cloud", to_key=to)
    assert asked["needs"] == "confirm_assemblies" and asked["changed"] == changed
    out = a.call("files_move", root="local", key="Hand.oswasm", to_root="cloud", to_key=to,
                 confirm_assemblies="move")
    assert out == {"needs": "changed_files", "moved": False, "changed": changed}
    assert cloud_ids(a, to) == root_before and arm.exists() and (docs / "Hand.oswasm").exists()
    assert not (trash / "Hand.oswasm").exists()


def test_bob_copies_it_out_online_and_offline_from_this_computer(world):
    """Bob copies Robot out with the server there, then with his server's address naming a closed port (from what
    is kept on this computer): both copies open whole, with the volume the local Robot had.

    Keep this test last: it closes Bob's relay for good, so Bob stays offline for any test after it."""
    b, st = world["b"], world["state"]
    robot, to = st["docs"]["Robot"], f"project:{world['project']}"
    kept(b, "Robot")
    b.call("close_document", name="Robot")
    b.call("files_list", root="cloud", key=to)  # (as the drive shows it: the listing is kept on this computer)
    for where in ("online", "offline"):
        if where == "offline":
            world["pb"].close()  # (Bob's server address now names a port nothing listens on)
            with pytest.raises(OSError):
                socket.create_connection(("127.0.0.1", world["pb"].port), timeout=2).close()
            # (Bob's openswx knows it: his open cloud documents are offline, and the Cloud lists what was saved here)
            wait_for(lambda: not any(d["online"] for d in b.call("collab_status")["documents"]), timeout=30,
                     what="Bob offline")
            assert b.call("files_list", root="cloud", key=to)["parent"]["sync"]["offline"] is True
        out = b.call("files_copy", root="cloud", key=f"doc:{robot}", to_root="local")
        assert out["failed"] == 0 and out["skipped"] == 0 and out["ok"] == 5, (where, out)
        top = next(i["path"] for i in out["items"] if i.get("doc_id") == robot)
        assert top.endswith(os.path.join("Robot" if where == "online" else "Robot (2)", "Robot.oswasm")), top
        whole(b, top, st["robot_volume"])
