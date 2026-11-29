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

The tests run in order and share the server, the relays and the peers. Skipped without the server program
(tests/collab_server.py says where it is looked for).
"""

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


@pytest.fixture(scope="module")
def world():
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
    time.sleep(3)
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
