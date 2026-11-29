"""Live collaboration end to end on protocol 2: the Rust openswx-collab server and two openswx processes (Ada
and Bob, tests/collab_peer.py) editing one cloud document. After every step both models must be the same: the
same document, volume and persistent face names, and the same as the server's copy.

A command never waits for the server: a change the server refuses is undone a moment later, with a notice and
an entry in the status's conflicts. The tests run in order and share the server and the two peers. Skipped
without the server program (tests/collab_server.py says where it is looked for).
"""

import time

import pytest

pytest.importorskip("websockets")
pytest.importorskip("openswx_collab_core")
httpx = pytest.importorskip("httpx")

from collab_server import SERVER_BIN, SKIP_REASON, Peer, Server, fingerprint  # noqa: E402

SAME = ("doc", "names", "faces", "volume", "features", "seq")
PW = "correct horse"

pytestmark = pytest.mark.skipif(SERVER_BIN is None, reason=SKIP_REASON)


@pytest.fixture(scope="module")
def world():
    server = Server()
    server.start()
    peers = []
    try:
        http = httpx.Client(base_url=server.url, timeout=30)
        ada = http.post("/api/auth/register", json={"email": "ada@example.com", "password": PW, "name": "Ada"})
        ada.raise_for_status()
        h = {"Authorization": f"Bearer {ada.json()['token']}"}
        org = http.post("/api/orgs", json={"name": "Robotics"}, headers=h).json()["id"]
        peers = [Peer("ada", "1"), Peer("bob", "4242")]  # (different hash seeds: set order must not reach geometry)
        a, b = peers
        a.call("collab_sign_in", server=server.url, email="ada@example.com", password=PW)
        project = a.call("collab_create_project", name="Rover")
        inv = http.post(f"/api/orgs/{org}/invites", headers=h, json={
            "email": "bob@example.com", "projects": [{"project_id": project["id"], "role": "editor"}]}).json()["token"]
        http.post("/api/auth/register", json={"email": "bob@example.com", "password": PW, "name": "Bob",
                                              "invite": inv}).raise_for_status()
        b.call("collab_sign_in", server=server.url, email="bob@example.com", password=PW)
        yield {"server": server, "a": a, "b": b, "http": http, "ada": h, "project": project, "state": {}}
    finally:
        for p in peers:
            p.close()
        server.remove()


def server_doc(w) -> dict:
    doc = w["state"]["doc"]
    return w["http"].get(f"/api/documents/{doc}/content", headers=w["ada"]).json()


def agree(w) -> tuple[dict, dict]:
    """Both peers up to date: nothing of theirs waiting, the same seq, the same model as each other and as the
    server."""
    sa = w["a"].ask(settle=None)["digest"]["seq"]
    sb = w["b"].ask(settle=None)["digest"]["seq"]
    seq = max(sa, sb)
    da = w["a"].ask(settle=seq)["digest"]
    db = w["b"].ask(settle=seq)["digest"]
    for k in SAME:
        assert da[k] == db[k], f"{k}: Ada {da[k]!r} / Bob {db[k]!r}" + (differ(w) if k == "doc" else "")
    assert da["doc"] == da["confirmed"] and db["doc"] == db["confirmed"], differ(w)
    on_server = server_doc(w)
    assert on_server["seq"] == da["seq"]
    assert da["doc"] == fingerprint(on_server["content"]), "the server has another document"
    return da, db


def differ(w) -> str:
    """Where the two peers' documents (shown and confirmed) differ, for a failing check."""
    def walk(x, y, path, out):
        if len(out) > 12:
            return
        if isinstance(x, dict) and isinstance(y, dict):
            for k in sorted(set(x) | set(y), key=str):
                walk(x.get(k, "<absent>"), y.get(k, "<absent>"), f"{path}/{k}", out)
        elif isinstance(x, list) and isinstance(y, list) and len(x) == len(y):
            for i, (u, v) in enumerate(zip(x, y)):
                walk(u, v, f"{path}[{i}]", out)
        elif x != y:
            out.append(f"{path}: {str(x)[:120]} != {str(y)[:120]}")
    da, db = w["a"].ask(dump=True), w["b"].ask(dump=True)
    out: list[str] = []
    for name, x, y in (("Ada live/Bob live", da["live"], db["live"]), ("Ada live/confirmed", da["live"], da["confirmed"]),
                       ("Bob live/confirmed", db["live"], db["confirmed"])):
        part: list[str] = []
        walk(x, y, "", part)
        out += [f"{name} {line}" for line in part]
    return "\n" + "\n".join(out)


def status(peer) -> dict:
    return peer.call("collab_status")["documents"][0]


def wait_for(fn, timeout=15.0, what="the condition"):
    end = time.time() + timeout
    while time.time() < end:
        got = fn()
        if got:
            return got
        time.sleep(0.1)
    raise AssertionError(f"{what} did not happen in {timeout} s")


def settled_conflict(peer, before: int) -> dict | None:
    cs = status(peer)["conflicts"]
    return cs[-1] if len(cs) > before else None


# ---------------------------------------------------------------------- the steps, in order
def test_server_info_before_signing_in(world):
    info = world["a"].call("collab_server_info", server=world["server"].url + "/")
    assert info["name"] == "openswx-collab" and info["server"] == world["server"].url
    assert info["protocol"] == 2 and "too_old" not in info
    assert info["oauth"] == []  # (no Google / GitHub set up on this server: email and password only)
    assert "cannot reach" in world["a"].fails("collab_server_info", server="http://127.0.0.1:9")


def test_enable_and_open(world):
    a, b = world["a"], world["b"]
    projects = a.call("collab_projects")["orgs"][0]["projects"]
    assert [p["name"] for p in projects] == ["Rover"]
    a.call("new_part", name="Bracket")
    sk = a.call("create_sketch", plane="Top")["sketch"]
    a.call("sketch_rectangle", sketch=sk, corner1=[-50, -30], corner2=[50, 30])
    ext = a.call("extrude", sketch=sk, depth=20)["feature"]
    on = a.call("collab_enable", project="Rover")
    assert on["role"] == "owner" and not on["read_only"]
    world["state"].update(doc=on["document_id"], ext=ext, sketch=sk)
    wait_for(lambda: status(a)["state"] == "online", what="Ada online")
    docs = b.call("collab_documents", project="Rover")["documents"]
    assert [d["name"] for d in docs] == ["Bracket"] and docs[0]["kept"] is False
    opened = b.call("collab_open", document_id=docs[0]["id"])
    assert opened["role"] == "editor" and opened["peers"] == ["Ada"]
    da, _ = agree(world)
    assert da["seq"] == 0 and da["volume"] == pytest.approx(100 * 60 * 20, rel=1e-6)
    assert b.call("collab_documents", project="Rover")["documents"][0]["kept"] is True  # (opens offline from now on)


def test_edits_in_turn(world):
    a, b, st = world["a"], world["b"], world["state"]
    edges = b.call("get_topology")["edges"]
    e = max(edges, key=lambda x: x.get("length", 0))
    st["fillet"] = b.call("fillet", radius=3, edges=[e.get("name") or e["id"]])["feature"]
    agree(world)
    a.call("edit_feature", name=st["ext"], params={"depth": 32})
    agree(world)
    faces = b.call("get_topology")["faces"]
    top = max((f for f in faces if f["normal"][1] > 0.99), key=lambda f: f["point"][1])
    sk2 = b.call("create_sketch", plane=top.get("name") or top["id"])["sketch"]
    b.call("sketch_circle", sketch=sk2, center=[10, 5], radius=8)
    cut = b.call("cut_extrude", sketch=sk2, depth=10)["feature"]
    da, _ = agree(world)
    assert [n for _, n in da["features"]] == [st["sketch"], st["ext"], st["fillet"], sk2, cut]
    assert st["fillet"].startswith("Fillet") and cut.startswith("Cut-Extrude")


def test_simultaneous_edits_of_different_features_both_go_in(world):
    a, b, st = world["a"], world["b"], world["state"]
    before = status(a)["seq"]
    a.send(call="edit_feature", args={"name": st["ext"], "params": {"depth": 40}})
    b.send(call="edit_feature", args={"name": st["fillet"], "params": {"radius": 2}})
    ra, rb = a.read(), b.read()
    assert "error" not in ra and "error" not in rb, (ra.get("error"), rb.get("error"))
    da, _ = agree(world)
    assert da["seq"] == before + 2 and not status(a)["conflicts"] and not status(b)["conflicts"]


def test_simultaneous_edits_of_one_feature_one_is_refused_and_rolled_back(world):
    a, b, st = world["a"], world["b"], world["state"]
    na, nb = len(status(a)["conflicts"]), len(status(b)["conflicts"])
    a.send(call="edit_feature", args={"name": st["fillet"], "params": {"radius": 4}})
    b.send(call="edit_feature", args={"name": st["fillet"], "params": {"radius": 1}})
    ra, rb = a.read(), b.read()
    assert "error" not in ra and "error" not in rb  # (neither command waits for the server)
    agree(world)
    refused = [(who, c) for who, c in (("Ada", settled_conflict(a, na)), ("Bob", settled_conflict(b, nb))) if c]
    if not refused:
        pytest.skip("the two edits did not overlap on the server this time (one saw the other first)")
    assert len(refused) == 1, refused
    loser, c = refused[0]
    winner = "Bob" if loser == "Ada" else "Ada"
    assert c["code"] == "stale" and f"{winner} changed {st['fillet']} first; your change was undone" in c["text"]
    assert c["commands"] == ["edit_feature"]


def test_a_lock_keeps_the_other_out(world):
    a, b, st = world["a"], world["b"], world["state"]
    assert a.call("collab_lock", features=[st["fillet"]]) == {"granted": [st["fillet"]], "denied": {}}
    assert b.call("collab_lock", features=[st["fillet"]])["denied"] == {st["fillet"]: "Ada"}
    locks = wait_for(lambda: status(b)["locks"], what="Bob sees Ada's lock")
    assert [(lk["target"], lk["name"], lk["mine"]) for lk in locks.values()] == [(st["fillet"], "Ada", False)]
    before = agree(world)[1]
    n = len(status(b)["conflicts"])
    b.call("edit_feature", name=st["fillet"], params={"radius": 2.5})  # (applied here at once, refused after)
    db = b.ask(settle=None)["digest"]
    assert db["doc"] == before["doc"]  # (Bob's model is the server's again)
    c = settled_conflict(b, n)
    assert c["code"] == "locked" and f"Ada is editing {st['fillet']}" in c["text"]
    a.call("collab_unlock", features=[st["fillet"]])
    wait_for(lambda: not status(b)["locks"], what="the lock freed")
    b.call("edit_feature", name=st["fillet"], params={"radius": 2.5})
    agree(world)


def test_features_created_at_once_get_distinct_ids_and_names(world):
    a, b = world["a"], world["b"]
    a.send(call="create_sketch", args={"plane": "Front"})
    b.send(call="create_sketch", args={"plane": "Right"})
    ra, rb = a.read(), b.read()
    assert "error" not in ra and "error" not in rb, (ra.get("error"), rb.get("error"))
    da, _ = agree(world)
    ids = [i for i, _ in da["features"]]
    names = [n for _, n in da["features"]]
    assert len(ids) == len(set(ids)) and len(names) == len(set(names))  # (a name taken twice: one renamed)


def test_reconnect_after_a_server_restart_resends_pending_changes(world):
    a, b, st, server = world["a"], world["b"], world["state"], world["server"]
    server.stop()
    assert a.ask(offline=15)["state"] != "online"
    a.call("edit_feature", name=st["ext"], params={"depth": 36})  # (no server: it waits on disk)
    s = status(a)
    assert s["pending"] == 1 and s["summary"] == "Offline: 1 changes waiting"
    server.start()
    da, _ = agree(world)
    assert da["volume"] < 100 * 60 * 36 and status(a)["pending"] == 0
    wait_for(lambda: status(b)["state"] == "online", what="Bob back online")


def test_undo_takes_back_your_own_change_unless_someone_changed_it_since(world):
    a, b, st = world["a"], world["b"], world["state"]
    v0 = agree(world)[0]["volume"]
    a.call("edit_feature", name=st["ext"], params={"depth": 25})
    v1 = agree(world)[0]["volume"]
    assert status(a)["can_undo"]
    assert a.call("undo")["undone"] is True
    da, _ = agree(world)
    assert da["volume"] == pytest.approx(v0, rel=1e-6) and v1 != v0
    assert status(a)["can_redo"]
    assert a.call("redo")["redone"] is True  # (redo: the undo of her undo)
    da, _ = agree(world)
    assert da["volume"] == pytest.approx(v1, rel=1e-6)
    b.call("edit_feature", name=st["fillet"], params={"radius": 2})  # Bob's
    agree(world)
    a.call("edit_feature", name=st["fillet"], params={"radius": 1.5})  # Ada changes the same fillet after him
    agree(world)
    n = len(status(b)["conflicts"])
    b.call("undo")  # (taken back here at once; the server refuses it: Ada changed it since)
    agree(world)
    c = settled_conflict(b, n)
    assert c["code"] == "stale" and f"Ada changed {st['fillet']} first" in c["text"]
    assert "nothing to redo" in a.fails("redo")  # (a new change ends what redo can bring back)


def test_a_rebuild_failure_is_reported_and_blamed(world):
    a, b, st = world["a"], world["b"], world["state"]
    a.call("edit_feature", name=st["fillet"], params={"radius": 3})
    agree(world)
    a.call("edit_feature", name=st["ext"], params={"depth": 1.5})  # (a 3 mm fillet no longer fits)
    da, db = agree(world)
    assert st["fillet"] in da["errors"] and st["fillet"] in db["errors"]
    fid = next(i for i, n in da["features"] if n == st["fillet"])
    broken = wait_for(lambda: status(b)["broken"].get(fid), what="the break reported")
    assert broken["by_name"] == "Ada" and broken["by_seq"] == da["seq"]
    a.call("undo")
    agree(world)
    wait_for(lambda: not status(b)["broken"], what="the break cleared")


def test_history_versions_restore_revert_presence(world):
    a, b, st = world["a"], world["b"], world["state"]
    seq0 = agree(world)[0]["seq"]
    rev = b.call("collab_name_version", name="Rev A")
    assert rev["seq"] == seq0
    v_rev = agree(world)[0]["volume"]
    a.call("edit_feature", name=st["ext"], params={"depth": 50})
    assert agree(world)[0]["volume"] != v_rev
    assert a.call("collab_lock", features=[st["ext"]])["granted"] == [st["ext"]]
    out = a.call("collab_restore", version="Rev A")  # (her own lock does not stand in the way)
    assert out["seq"] == seq0 + 2
    a.call("collab_unlock", features=[st["ext"]])
    da, _ = agree(world)
    assert da["volume"] == pytest.approx(v_rev, rel=1e-6)
    hist = b.call("collab_history", limit=100)
    assert [h["seq"] for h in hist["history"]] == list(range(da["seq"], 0, -1))
    assert {h["author"]["name"] for h in hist["history"]} == {"Ada", "Bob"}
    assert hist["history"][0]["by_server"] and hist["history"][0]["command"] == "restore to Rev A", hist["history"][0]
    assert "ops" not in hist["history"][0]
    assert [v["name"] for v in hist["versions"]] == ["Rev A"]
    # Bob takes back Ada's depth-50 edit... which the restore already undid: refused, with the reason
    assert "cannot revert" in b.fails("collab_revert", seq=seq0 + 1)
    a.call("edit_feature", name=st["fillet"], params={"radius": 0.5})
    da, _ = agree(world)
    assert b.call("collab_revert", seq=da["seq"])["reverted"] == da["seq"]  # (anyone's change, from history)
    db = agree(world)[1]
    assert db["seq"] == da["seq"] + 1
    assert a.call("collab_presence", tool="fillet", selection=["Boss-Extrude1:cap+"])["sent"]
    ada = wait_for(lambda: (lambda p: p if (p.get("presence") or {}).get("tool") else None)(
        next(p for p in status(b)["peers"] if p["name"] == "Ada")), what="Ada's presence")
    assert ada["presence"] == {"selection": ["Boss-Extrude1:cap+"], "tool": "fillet"}


def test_features_created_after_the_restart_still_get_ids_nobody_else_holds(world):
    a, b = world["a"], world["b"]
    a.send(call="create_sketch", args={"plane": "Front"})
    b.send(call="create_sketch", args={"plane": "Front"})
    ra, rb = a.read(), b.read()
    assert "error" not in ra and "error" not in rb, (ra.get("error"), rb.get("error"))
    da, _ = agree(world)
    ids = [i for i, _ in da["features"]]
    names = [n for _, n in da["features"]]
    assert len(ids) == len(set(ids)) and len(names) == len(set(names))


def test_disable_and_sign_out(world):
    a, b = world["a"], world["b"]
    seq = agree(world)[0]["seq"]
    out = b.call("collab_disable")
    assert out["pending_kept"] == 0 and b.call("collab_status")["documents"] == []
    b.call("edit_feature", name=world["state"]["ext"], params={"depth": 7})  # (a local copy now: nothing is sent)
    time.sleep(0.5)
    assert a.ask(settle=None)["digest"]["seq"] == seq
    assert a.call("collab_sign_out")["signed_out"] is True
    st = a.call("collab_status")
    assert st["documents"] == [] and st["signed_in"] is False
    assert "collab_sign_in" in a.ask(call="collab_projects")["error"]
