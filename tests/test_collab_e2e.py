"""Collaboration end to end through connections that fail: the Rust openswx-collab server and two openswx
processes (Ada and Bob, tests/collab_peer.py), each reaching the server through its own TCP relay
(collab_server.Proxy) that the test cuts to take that peer offline.

The scenarios: an offline edit sent on reconnect; openswx killed while offline, started again, the part opened
from what is kept on this computer and synced; an offline change the server refuses, which leaves a copy named
"<part> (your edits, <YYYY-MM-DD HH-MM>).oswprt" in "Sync copies"; an offline feature whose name someone took
meanwhile, renamed without a word; undo and redo across a reconnect; an imported body over 16 KB (a blob,
uploaded once and fetched once, and not again when the same body is imported a second time); and
connections dropped and restored 20 times while both edit. After each, both peers equal the server's document,
with nothing pending.

Then the synced drive, in a world of its own: Ada moves a local folder into the Cloud (files_move; its parts go
to the trash once the server has them); Bob sees it in the file browser, opens a part, and later opens it again
offline and edits it; Ada deletes a sibling folder with the part in it and changes the feature Bob changed; Bob's
edit, refused when he is back, is a Sync issue that Apply again puts in; and Ada, updated to a newer part format,
upgrades the part while Bob (the old format) is offline with an edit waiting, which he keeps as an old-format copy.

Then nested assemblies, in a third world: a subassembly updated in its own document (Bob takes one of its parts'
newer changes and names a version) shows as an update in the assembly above it that Ada has open, and its Review
says how many of the subassembly's own parts still have newer changes.

The tests of each world run in order and share its server, relays and peers. Skipped without the server program
(tests/collab_server.py says where it is looked for).
"""

import contextlib
import datetime
import json
import random
import re
import time
from pathlib import Path

import pytest

pytest.importorskip("websockets")
pytest.importorskip("openswx_collab_core")
httpx = pytest.importorskip("httpx")

from collab_server import (SERVER_BIN, SKIP_REASON, Peer, Proxy, Server, agree, server_doc,  # noqa: E402
                           settled_conflict, status, wait_for)

PW = "correct horse"
BLOB_ROUTE = r"/api/projects/[^/]+/blobs/[0-9a-f]{64}"
COPY_NAME = re.compile(r"Bracket \(your edits, (\d{4}-\d{2}-\d{2} \d{2}-\d{2})\)( \d+)?\.oswprt")

pytestmark = pytest.mark.skipif(SERVER_BIN is None, reason=SKIP_REASON)


@contextlib.contextmanager
def _two_peers():
    """A fresh server, two relays and two openswx processes: Ada (who owns the organisation and the project
    Rover) and Bob (an editor in it), each signed in through their own relay."""
    server = Server()
    server.start()
    proxies = [Proxy(server.port), Proxy(server.port)]
    w = {"server": server, "pa": proxies[0], "pb": proxies[1], "state": {}}
    try:
        http = httpx.Client(base_url=server.url, timeout=30)
        ada = http.post("/api/auth/register", json={"email": "ada@example.com", "password": PW, "name": "Ada"})
        ada.raise_for_status()
        h = {"Authorization": f"Bearer {ada.json()['token']}"}
        org = http.post("/api/orgs", json={"name": "Robotics"}, headers=h).json()["id"]
        w.update(http=http, ada=h, a=Peer("ada", "1"))
        w["b"] = Peer("bob", "4242")
        a, b = w["a"], w["b"]
        a.call("collab_sign_in", server=w["pa"].url, email="ada@example.com", password=PW)
        project = a.call("collab_create_project", name="Rover")
        w["project"] = project["id"]
        inv = http.post(f"/api/orgs/{org}/invites", headers=h, json={
            "email": "bob@example.com", "projects": [{"project_id": project["id"], "role": "editor"}]}).json()["token"]
        http.post("/api/auth/register", json={"email": "bob@example.com", "password": PW, "name": "Bob",
                                              "invite": inv}).raise_for_status()
        b.call("collab_sign_in", server=w["pb"].url, email="bob@example.com", password=PW)
        yield w
    finally:
        for k in ("a", "b"):
            if k in w:
                w[k].close()
        for p in proxies:
            p.close()
        server.remove()


@pytest.fixture(scope="module")
def world():
    with _two_peers() as w:
        yield w


def offline(w, who: str) -> None:
    """Cut that peer's relay and wait until its openswx sees the connection gone."""
    assert w["p" + who].down() >= 1  # (its WebSocket at least)
    w[who].ask(offline=20)
    wait_for(lambda: not status(w[who])["online"], timeout=20, what=f"{who} offline")


def back(w, who: str) -> None:
    w["p" + who].up()


def features(peer) -> list[dict]:
    return peer.call("get_model")["features"]


def param(peer, name: str, key: str):
    return peer.call("get_feature", name=name)["params"][key]


# ---------------------------------------------------------------------- the steps, in order
def test_share_a_part(world):
    a, b, st = world["a"], world["b"], world["state"]
    a.call("new_part", name="Bracket")
    sk = a.call("create_sketch", plane="Top")["sketch"]
    a.call("sketch_rectangle", sketch=sk, corner1=[-50, -30], corner2=[50, 30])
    ext = a.call("extrude", sketch=sk, depth=20)["feature"]
    edges = a.call("get_topology")["edges"]
    e = max(edges, key=lambda x: x.get("length", 0))
    fillet = a.call("fillet", radius=3, edges=[e.get("name") or e["id"]])["feature"]
    on = a.call("collab_enable", project="Rover")
    st.update(doc=on["document_id"], ext=ext, fillet=fillet)
    wait_for(lambda: status(a)["state"] == "online", what="Ada online")
    b.call("collab_open", document_id=on["document_id"])
    agree(world)


def test_an_offline_edit_goes_in_on_reconnect(world):
    a, b, st = world["a"], world["b"], world["state"]
    n = len(status(a)["conflicts"])
    offline(world, "a")
    a.call("edit_feature", name=st["ext"], params={"depth": 30})
    a.call("set_global_variable", name="width", expression=5)
    s = status(a)
    assert s["pending"] == 2 and re.fullmatch(r"Offline: 2 changes? waiting", s["summary"])
    b.call("edit_feature", name=st["fillet"], params={"radius": 2})  # (Bob, online meanwhile)
    back(world, "a")
    agree(world)
    assert status(a)["pending"] == 0 and len(status(a)["conflicts"]) == n
    assert param(b, st["ext"], "depth") == 30 and param(a, st["fillet"], "radius") == 2
    assert server_doc(world)["content"]["variables"] == {"width": "5"}


def test_killed_while_offline_it_opens_from_this_computer_and_syncs(world):
    a, st = world["a"], world["state"]
    # (the snapshot is rewritten once a part has been quiet for 2 s, not after every answer: a crash sooner brings
    # the changes answered since back as pending, resent and answered accepted again - safe, but counted here)
    wait_for(lambda: a.ask(kept=True)["kept"], timeout=60, what="Ada's part kept on this computer")
    offline(world, "a")
    a.call("edit_feature", name=st["ext"], params={"depth": 26})
    before = a.ask(digest=True)["digest"]
    assert before["pending"] == 1
    a.kill()  # (no goodbye: the change is on disk or nowhere)
    world["a"] = a = Peer("ada", "1", home=a.home)
    opened = a.call("collab_open", document_id=st["doc"])  # (the server is out of reach: from the store)
    assert opened["name"] == "Bracket"
    s = status(a)
    assert s["pending"] == 1 and re.fullmatch(r"Offline: 1 changes? waiting", s["summary"])
    now = a.ask(digest=True)["digest"]
    assert now["doc"] == before["doc"] and now["volume"] == pytest.approx(before["volume"], rel=1e-9)
    back(world, "a")
    da, db = agree(world)
    assert da["pending"] == 0 and param(world["b"], st["ext"], "depth") == 26


def test_a_refused_offline_change_leaves_a_copy(world):
    a, b, st = world["a"], world["b"], world["state"]
    n = len(status(a)["conflicts"])
    offline(world, "a")
    a.call("edit_feature", name=st["fillet"], params={"radius": 1.25})
    b.call("edit_feature", name=st["fillet"], params={"radius": 2.75})  # (Bob changes it first, on the server)
    b.ask(settle=None)
    back(world, "a")
    agree(world)
    c = settled_conflict(a, n)
    assert c is not None and c["code"] == "stale" and c["commands"] == ["edit_feature"]
    assert f"Bob changed {st['fillet']} first; your change was undone" in c["text"]
    copy = Path(c["copy"])
    assert copy.parent == a.documents / "Sync copies" and copy.is_file()
    m = COPY_NAME.fullmatch(copy.name)
    assert m, copy.name
    stamp = datetime.datetime.strptime(m.group(1), "%Y-%m-%d %H-%M")
    assert abs((datetime.datetime.now() - stamp).total_seconds()) < 180
    kept = json.loads(copy.read_text(encoding="utf-8"))
    assert kept["name"] == copy.stem  # (opens beside the cloud part, never in its place)
    assert next(f for f in kept["features"] if f["name"] == st["fillet"])["params"]["radius"] == 1.25
    assert param(a, st["fillet"], "radius") == 2.75  # (Ada's part is the server's again)
    assert any(x["copy"] == str(copy) for x in status(a)["notices"])
    opened = a.call("open_part", path=str(copy))  # (the copy opens as an ordinary part)
    assert opened["name"] == copy.stem
    a.call("activate_document", name="Bracket")


def test_an_offline_feature_whose_name_was_taken_is_renamed_silently(world):
    a, b = world["a"], world["b"]
    sa_before = status(a)
    n0 = len(features(a))
    offline(world, "a")
    sa = a.call("create_sketch", plane="Front")["sketch"]
    sb = b.call("create_sketch", plane="Right")["sketch"]
    assert sa == sb  # (both took the next free name)
    b.ask(settle=None)
    back(world, "a")
    da, _ = agree(world)
    names = [n for _, n in da["features"]]
    assert len(names) == n0 + 2 and len(set(names)) == len(names) and sb in names
    renamed = [n for n in names[n0:] if n != sb]
    assert len(renamed) == 1 and renamed[0].startswith("Sketch")
    s = status(a)
    assert len(s["conflicts"]) == len(sa_before["conflicts"])  # (no conflict, no toast)
    assert [x for x in s["notices"] if x["id"] not in {y["id"] for y in sa_before["notices"]}] == []
    assert s["pending"] == 0


def test_undo_and_redo_across_a_reconnect(world):
    a, st = world["a"], world["state"]
    v0 = agree(world)[0]["volume"]
    a.call("edit_feature", name=st["ext"], params={"depth": 33})
    v1 = agree(world)[0]["volume"]
    assert v1 != v0
    offline(world, "a")
    assert a.call("undo")["undone"] is True
    assert status(a)["pending"] == 1
    back(world, "a")
    da, db = agree(world)
    assert da["volume"] == pytest.approx(v0, rel=1e-6) and db["volume"] == pytest.approx(v0, rel=1e-6)
    offline(world, "a")
    assert a.call("redo")["redone"] is True
    back(world, "a")
    da, _ = agree(world)
    assert da["volume"] == pytest.approx(v1, rel=1e-6) and status(a)["pending"] == 0


def test_an_imported_body_over_16_kb_travels_as_a_blob(world, tmp_path):
    from build123d import Box, Compound, Pos, export_brep
    a = world["a"]
    path = tmp_path / "boxes.brep"
    export_brep(Compound([Pos(200 + i * 3, 0, 0) * Box(1, 2, 3) for i in range(30)]), str(path))
    assert path.stat().st_size > 16384
    v0 = agree(world)[0]["volume"]
    imp = a.call("import_file", path=str(path))
    da, db = agree(world)
    assert db["volume"] == pytest.approx(v0 + 30 * 6, rel=1e-6)
    name = imp.get("feature") or next(n for _, n in da["features"] if n.startswith("Import"))
    on_server = next(f for f in server_doc(world)["content"]["features"] if f["name"] == name)
    refs = [v for v in on_server["params"].values() if isinstance(v, dict) and "$blob" in v]
    assert refs and refs[0]["len"] > 16384  # (the server holds a reference; the bytes are a blob)
    assert db["faces"] == da["faces"] and db["volume"] == pytest.approx(da["volume"], rel=1e-9)  # (Bob built it)
    put = world["pa"].count("PUT", BLOB_ROUTE)
    got = world["pb"].count("GET", BLOB_ROUTE)
    assert put == 1 and got == 1  # (Ada uploaded it once, Bob fetched it once)

    # the same body imported again is the same blob: the server has it, so it is not uploaded again, nor fetched
    second = a.call("import_file", path=str(path))
    da, db = agree(world)
    name2 = second.get("feature") or [n for _, n in da["features"] if n.startswith("Import")][-1]
    on_server = {f["name"]: f for f in server_doc(world)["content"]["features"]}
    refs2 = [v for v in on_server[name2]["params"].values() if isinstance(v, dict) and "$blob" in v]
    assert name2 != name and refs2 == refs
    assert world["pa"].count("PUT", BLOB_ROUTE) == put and world["pb"].count("GET", BLOB_ROUTE) == got


def test_connections_dropped_20_times_while_both_edit(world):
    a, b, pa, pb = world["a"], world["b"], world["pa"], world["pb"]
    da0, _ = agree(world)
    n0 = len(da0["features"])
    na, nb = len(status(a)["conflicts"]), len(status(b)["conflicts"])
    variables = dict(server_doc(world)["content"]["variables"])
    sketches = 0
    rng = random.Random(20)
    dropped = 0
    for i in range(20):
        for who, peer in (("a", a), ("b", b)):  # (in flight as the connections drop)
            peer.send(call="set_global_variable", args={"name": f"{who}{i}", "expression": i})
            variables[f"{who}{i}"] = str(i)
        time.sleep(rng.uniform(0, 0.08))
        dropped += pa.down() + pb.down()
        for peer in (a, b):
            out = peer.read()
            assert "error" not in out, out["error"]
        if i % 4 == 0:  # (offline: a feature each, which may clash by name)
            a.call("create_sketch", plane="Front")
            b.call("create_sketch", plane="Right")
            sketches += 2
        else:
            a.call("set_global_variable", name=f"a{i}x", expression=i + 0.5)
            b.call("set_global_variable", name=f"b{i}x", expression=i + 0.5)
            variables[f"a{i}x"] = variables[f"b{i}x"] = str(i + 0.5)
        time.sleep(rng.uniform(0.1, 0.5))
        pa.up()
        pb.up()
        if i % 5 != 4:  # (mostly the next drop cuts live connections; now and then one still reconnecting)
            wait_for(lambda: status(a)["state"] == "online" and status(b)["state"] == "online", timeout=60,
                     what=f"both online again after drop {i + 1}")
    assert dropped >= 20
    da, db = agree(world)
    assert da["pending"] == 0 and db["pending"] == 0
    content = server_doc(world)["content"]
    assert content["variables"] == variables  # (every edit in, once)
    names = [n for _, n in da["features"]]
    ids = [i for i, _ in da["features"]]
    assert len(names) == n0 + sketches and len(set(names)) == len(names) and len(set(ids)) == len(ids)
    assert len(status(a)["conflicts"]) == na and len(status(b)["conflicts"]) == nb
    print(f"\nflapping: 20 cuts dropped {dropped} connections; {len(variables)} variables and {sketches} sketches "
          f"made, seq {da['seq']}")


# ---------------------------------------------------------------------- the synced drive, in order (its own world)
FMT3 = {"OPENSWX_TEST_PART_FORMAT": "3"}  # (an openswx of part format 3: collab_peer.py)


@pytest.fixture(scope="module")
def drive():
    with _two_peers() as w:
        yield w


def doc_status(peer, doc_id: str) -> dict | None:
    """That cloud part's status in collab_status, or None when it is not open there."""
    return next((d for d in peer.call("collab_status")["documents"] if d["document_id"] == doc_id), None)


def listed(peer, key: str) -> dict[str, dict]:
    """A Cloud folder's entries by name (files_list, as the file browser lists it)."""
    return {e["name"]: e for e in peer.call("files_list", root="cloud", key=key)["entries"]}


def make_part(peer, name: str, path: Path, depth: float) -> None:
    peer.call("new_part", name=name)
    sk = peer.call("create_sketch", plane="Top")["sketch"]
    peer.call("sketch_rectangle", sketch=sk, corner1=[-20, -10], corner2=[20, 10])
    peer.call("extrude", sketch=sk, depth=depth)
    path.parent.mkdir(parents=True, exist_ok=True)
    peer.call("save_part", path=str(path))
    peer.call("close_document", name=name)


def depth_of(peer) -> float:
    return param(peer, "Boss-Extrude1", "depth")


def test_drive_a_local_folder_moved_into_the_cloud(drive):
    a, st = drive["a"], drive["state"]
    local = a.documents / "Drive"
    make_part(a, "Hinge", local / "Chassis" / "Hinge.oswprt", 20)
    make_part(a, "Spacer", local / "Spares" / "Spacer.oswprt", 5)
    out = a.call("files_move", root="local", key="Drive", to_root="cloud", to_key=f"project:{drive['project']}")
    assert out["failed"] == 0, out
    assert sorted(i["name"] for i in out["items"] if i.get("doc_id")) == ["Hinge.oswprt", "Spacer.oswprt"]
    # (the local files went to the trash once the server had them: the test trash, never this computer's)
    assert not (local / "Chassis" / "Hinge.oswprt").exists() and not (local / "Spares" / "Spacer.oswprt").exists()
    trashed = {p.name for p in (a.home / "trash").rglob("*.oswprt")}
    assert {"Hinge.oswprt", "Spacer.oswprt"} <= trashed
    top = listed(a, f"project:{drive['project']}")
    assert top["Drive"]["kind"] == "folder"
    inside = listed(a, top["Drive"]["key"])
    assert sorted(inside) == ["Chassis", "Spares"]
    [hinge] = listed(a, inside["Chassis"]["key"]).values()
    assert hinge["name"] == "Hinge" and hinge["kind"] == "part" and hinge["doc_id"]
    assert [e["name"] for e in listed(a, inside["Spares"]["key"]).values()] == ["Spacer"]
    st.update(doc=hinge["doc_id"], hinge=hinge["key"], drive=top["Drive"]["key"], spares=inside["Spares"]["key"],
              chassis=inside["Chassis"]["key"])


def test_drive_bob_sees_it_and_later_opens_a_part_offline(drive):
    b, st = drive["b"], drive["state"]
    top = listed(b, f"project:{drive['project']}")
    assert sorted(listed(b, top["Drive"]["key"])) == ["Chassis", "Spares"]
    hinge = listed(b, st["chassis"])["Hinge"]
    assert hinge["doc_id"] == st["doc"] and hinge["sync"]["state"] == "Not on this computer"
    b.call("files_open", root="cloud", key=st["hinge"])  # (online: from now on kept on this computer)
    wait_for(lambda: (doc_status(b, st["doc"]) or {}).get("state") == "online", what="Bob online")
    assert depth_of(b) == 20
    b.ask(settle=None)
    wait_for(lambda: b.ask(kept=True)["kept"], timeout=60, what="Bob's part kept on this computer")  # (its
    # snapshot is written once the part has been quiet for 2 s)
    b.call("close_document", name="Hinge")
    assert listed(b, st["chassis"])["Hinge"]["sync"]["state"] == "Up to date"

    # later, offline: the part opens from this computer, and an edit waits for the server
    drive["pb"].down()
    b.call("files_open", root="cloud", key=st["hinge"])
    wait_for(lambda: not doc_status(b, st["doc"])["online"], timeout=20, what="Bob offline")
    b.call("edit_feature", name="Boss-Extrude1", params={"depth": 31})
    s = doc_status(b, st["doc"])
    assert s["pending"] == 1 and s["sync_state"] == "Offline, 1 waiting"


def test_drive_ada_deletes_a_sibling_folder_with_its_part_and_edits_the_same_feature(drive):
    a, st = drive["a"], drive["state"]
    spacer = listed(a, st["spares"])["Spacer"]["doc_id"]
    assert a.call("files_delete", root="cloud", key=st["spares"]) == {"deleted": st["spares"]}
    assert sorted(listed(a, st["drive"])) == ["Chassis"]
    gone = drive["http"].get(f"/api/documents/{spacer}/content", headers=drive["ada"])
    assert gone.status_code == 404  # (the folder went with the part in it)
    a.call("files_open", root="cloud", key=st["hinge"])
    wait_for(lambda: (doc_status(a, st["doc"]) or {}).get("state") == "online", what="Ada online")
    a.call("edit_feature", name="Boss-Extrude1", params={"depth": 27})  # (before Bob's, on the server)
    wait_for(lambda: doc_status(a, st["doc"])["pending"] == 0, what="Ada's edit accepted")


def test_drive_bob_back_his_clashing_edit_is_a_sync_issue_and_apply_again_goes_in(drive):
    a, b, st = drive["a"], drive["b"], drive["state"]
    drive["pb"].up()
    agree(drive)
    assert depth_of(b) == 27  # (refused and undone: Ada changed it first)
    s = doc_status(b, st["doc"])
    assert s["sync_state"] == "Sync issue" and s["pending"] == 0
    [it] = [i for i in b.call("collab_issues")["issues"] if i["doc_id"] == st["doc"]]
    assert it["kind"] == "refused" and it["who"] == ["Ada"] and "apply" in it["actions"]
    assert listed(b, st["chassis"])["Hinge"]["sync"]["state"] == "Sync issue"
    assert sorted(listed(b, st["drive"])) == ["Chassis"]  # (Bob's browser no longer shows the deleted folder)
    assert a.call("collab_issues")["issues"] == []  # (Sync issues are each account's own)
    out = b.call("collab_issue_apply", id=it["id"])
    assert out["applied"] and out["changed"] and out["document_id"] == st["doc"]
    agree(drive)
    assert depth_of(a) == 31 and depth_of(b) == 31
    assert all(i["id"] != it["id"] for i in b.call("collab_issues")["issues"])
    assert doc_status(b, st["doc"])["sync_state"] == "Up to date"


def test_drive_a_format_upgrade_keeps_bob_s_old_format_work_as_a_copy(drive):
    a, b, st = drive["a"], drive["b"], drive["state"]
    drive["pb"].down()
    wait_for(lambda: not doc_status(b, st["doc"])["online"], timeout=20, what="Bob offline")
    b.call("edit_feature", name="Boss-Extrude1", params={"depth": 35})
    assert doc_status(b, st["doc"])["pending"] == 1
    # Ada updates openswx: the same openswx folder, a newer part format
    a.ask(settle=None)
    wait_for(lambda: a.ask(kept=True)["kept"], timeout=60, what="Ada's part kept on this computer")
    a.kill()
    drive["a"] = a = Peer("ada", "1", home=a.home, env=FMT3)
    a.call("files_open", root="cloud", key=st["hinge"])

    def upgraded():
        s = doc_status(a, st["doc"])
        return s is not None and s["online"] and s["view_only"] is None and s["pending"] == 0 \
            and s["read_only_reason"] is None
    wait_for(upgraded, timeout=30, what="Ada's upgrade")
    on = drive["http"].get(f"/api/documents/{st['doc']}/content", headers=drive["ada"]).json()["content"]
    assert on["version"] == 3 and on["test_migrated"] == "2 -> 3"
    assert any(n["kind"] == "upgraded" for n in doc_status(a, st["doc"])["notices"])
    # Bob comes back on the old openswx: he can only view it now, and his waiting edit is kept as his copy
    drive["pb"].up()
    wait_for(lambda: doc_status(b, st["doc"])["online"] and doc_status(b, st["doc"])["pending"] == 0, timeout=30,
             what="Bob back")
    assert doc_status(b, st["doc"])["view_only"]["reason"] == "newer_format"
    assert "update to edit" in b.fails("edit_feature", name="Boss-Extrude1", params={"depth": 5})
    [kept] = [i for i in b.call("collab_issues")["issues"] if i["kind"] == "kept_copy"]
    assert kept["doc_id"] == st["doc"] and kept["copy_exists"]
    copy = Path(kept["copy"])
    assert copy.parent == b.documents / "Sync copies"
    data = json.loads(copy.read_text(encoding="utf-8"))
    assert data["version"] == 2 and "test_migrated" not in data  # (his work in the format he made it in)
    assert next(f for f in data["features"] if f["name"] == "Boss-Extrude1")["params"]["depth"] == 35
    assert depth_of(a) == 31  # (Ada's part: the server's, without Bob's edit)


# ---------------------------------------------------------------------- nested assemblies (a world of its own)
@pytest.fixture(scope="module")
def nested():
    with _two_peers() as w:
        yield w


def agree_asm(w, doc_id: str, name: str) -> tuple[dict, dict]:
    """Ada and Bob up to date on the cloud assembly `name`: nothing waiting, the same seq, document and pins as
    each other and as the server."""
    from collab_server import fingerprint
    for p in (w["a"], w["b"]):
        p.call("activate_document", name=name)
    seq = max(p.ask(settle=None)["digest"]["seq"] for p in (w["a"], w["b"]))
    da, db = (p.ask(settle=seq)["digest"] for p in (w["a"], w["b"]))
    for k in ("doc", "components", "failing", "volume", "seq", "placeholders"):
        assert da[k] == db[k], f"{k}: Ada {da[k]!r} / Bob {db[k]!r}"
    assert da["doc"] == da["confirmed"] and db["doc"] == db["confirmed"]
    on_server = w["http"].get(f"/api/documents/{doc_id}/content", headers=w["ada"]).json()
    assert on_server["seq"] == da["seq"] and da["doc"] == fingerprint(on_server["content"])
    return da, db


def cloud_box(peer, name: str, x: float) -> str:
    doc = peer.call("collab_new_part", project="Rover", name=name)["document_id"]
    sk = peer.call("create_sketch", plane="Top")["sketch"]
    peer.call("sketch_rectangle", sketch=sk, corner1=[-x / 2, -10], corner2=[x / 2, 10])
    peer.call("extrude", sketch=sk, depth=10)
    return doc


def test_nested_a_subassembly_updated_in_its_own_document_is_an_update_above_with_the_hint(nested):
    """Wheel and Axle in the subassembly Bogie, Bogie in Chassis. Ada changes both parts; Bob, in Bogie, takes only
    the Wheel's change and names a version; Ada's open Chassis shows Bogie with a newer version, and its Review says
    one of Bogie's own parts still has newer changes. Ada updates: Chassis now uses the Bogie Bob made."""
    a, b, st = nested["a"], nested["b"], nested["state"]
    wheel, axle = cloud_box(a, "Wheel", 40), cloud_box(a, "Axle", 20)
    bogie = a.call("collab_new_assembly", project="Rover", name="Bogie")["document_id"]
    a.call("insert_component", document_id=wheel)
    a.call("insert_component", document_id=axle, position=[60, 0, 0])
    chassis = a.call("collab_new_assembly", project="Rover", name="Chassis")["document_id"]
    assert a.call("insert_component", document_id=bogie)["component"] == "Bogie-1"
    for d in (wheel, axle, bogie, chassis):
        wait_for(lambda d=d: doc_status(a, d)["pending"] == 0 and doc_status(a, d)["online"], timeout=30,
                 what="Ada's documents sent")
    st.update(chassis=chassis)
    b.call("collab_open", document_id=chassis)
    da, _ = agree_asm(nested, chassis, "Chassis")
    v0 = da["volume"]
    assert a.call("activate_document", name="Chassis")["cloud_updates"] is None

    for name in ("Wheel", "Axle"):  # (both parts made 5 mm deeper)
        a.call("activate_document", name=name)
        a.call("edit_feature", name="Boss-Extrude1", params={"depth": 15})
    for d in (wheel, axle):
        wait_for(lambda d=d: doc_status(a, d)["pending"] == 0, timeout=30, what="Ada's part edits accepted")

    b.call("collab_open", document_id=bogie)
    banner = wait_for(lambda: b.call("activate_document", name="Bogie").get("cloud_updates"), timeout=30,
                      what="Bob's banner in Bogie")
    assert banner["text"] == "2 parts have newer changes"
    assert b.call("collab_update", components=["Wheel-1"])["updated"] == ["Wheel-1"]
    wait_for(lambda: doc_status(b, bogie)["pending"] == 0, timeout=30, what="Bob's update accepted")
    b.call("collab_name_version", name="Rev B")

    # Ada's Chassis, open all along: the server's reference.update brings the banner at once
    banner = wait_for(lambda: a.call("activate_document", name="Chassis").get("cloud_updates"), timeout=30,
                      what="Ada's banner in Chassis")
    assert banner == {"text": "1 part has newer changes", "as_of": None, "review": True}
    marks = {c["name"]: c["cloud"]["update"] for c in a.call("activate_document", name="Chassis")["components"]}
    assert marks == {"Bogie-1": "version"}
    [e] = a.call("collab_updates")["documents"]
    assert e["document"] == bogie and e["kind"] == "assembly" and e["latest_version"]["name"] == "Rev B"
    assert e["authors"] == ["Bob"] and e["nested_updates"] == 1  # (the Axle's change: Bob did not take it)
    out = a.call("collab_update")
    assert out["updated"] == ["Bogie-1"] and out["failing_mates"] == []
    da, db = agree_asm(nested, chassis, "Chassis")
    [(_, ref, _)] = da["components"]
    assert ref["document"] == bogie and ref["version"] == "Rev B"
    assert db["volume"] == pytest.approx(v0 + 40 * 20 * 5, rel=1e-6)  # (the Wheel's change only)
    assert a.call("activate_document", name="Chassis")["cloud_updates"] is None or wait_for(
        lambda: a.call("activate_document", name="Chassis")["cloud_updates"] is None, what="the banner gone")
