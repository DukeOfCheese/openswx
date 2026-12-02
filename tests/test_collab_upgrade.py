"""Tests: moving a cloud part to a newer part format (doc.py; protocol 2 "Upgrading a document's format"), the
upload hold kept across restarts, and blob files no longer referenced removed from a part's store.

Part format 3 does not exist yet: the tests use migrate.py's test-only format (a 2 -> 3 step that only adds
`test_migrated`), set by monkeypatching in this process and by OPENSWX_TEST_PART_FORMAT=3 for a separate openswx
(tests/collab_peer.py). The first part runs with a fake network; the last part ("live") against the Rust server
with an openswx of each format side by side.
"""
import json
import threading
import time
from pathlib import Path

import pytest

pytest.importorskip("openswx_collab_core")
msgpack = pytest.importorskip("msgpack")

from test_collab_doc import (FakeNet, accepted, block_part, feature, me, peer, rejected, remote,  # noqa: E402
                             settle, share, wire)

from openswx import session as S  # noqa: E402
from openswx.collab import blobs as B  # noqa: E402
from openswx.collab import doc as D  # noqa: E402
from openswx.collab import ids, issues, store  # noqa: E402
from openswx.collab.store import DocStore  # noqa: E402
from openswx.exchange import migrate  # noqa: E402

SERVER = "http://collab.test:8787"
HOST = ids.host_of(SERVER)
META = {"name": "Block", "project_id": "p1", "role": "editor"}
NEWER = "Made with a newer openswx: update to edit."
VIEWER = "You can view this part. Ask a project owner for edit access."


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


@pytest.fixture
def fmt3(monkeypatch):
    """This openswx reads and writes part format 3 (the test-only 2 -> 3 step)."""
    monkeypatch.setitem(migrate.CURRENT, "openswx-part", 3)
    monkeypatch.setitem(migrate.STEPS, ("openswx-part", 2), migrate.TEST_STEP)


def welcome(seq, content=None, changes=None, read_only=False, role="editor", format_version=None,
            upgradable=False, reason=None):
    m = {"t": "welcome", "seq": seq, "project_id": "p1", "role": role, "read_only": read_only,
         "you": peer(me(), "Me"), "peers": [], "locks": [], "broken": {}}
    if format_version is not None:
        m["format_version"] = format_version
    if upgradable:
        m["upgradable"] = True
    if reason is not None:
        m["read_only_reason"] = reason
    if content is not None:
        m["content"] = content
    if changes is not None:
        m["changes"] = changes
    return msgpack.packb(m)


def v2_content():
    """A block part as an openswx of format 2 put it on the server."""
    src = block_part()
    d = D.plain(src.to_dict())
    d["version"] = 2
    d.pop("test_migrated", None)
    S.APP.documents.clear()
    return d


def open_with(net, frame, doc_id="doc2", meta=META):
    net.on_attach = lambda client: threading.Timer(0.05, lambda: net.connect(client.doc_id, frame)).start()
    doc = D.DocClient.open(SERVER, doc_id, meta, network=net, timeout=5)
    S.APP.documents["Block"] = doc
    S.APP.active = "Block"
    c = D.client_for(doc)
    settle(c)
    return doc, c


def upgrades(net, doc_id="doc2"):
    return [m for m in net.changes(doc_id) if "format_version" in m]


def old_part_for_an_editor(net):
    return open_with(net, welcome(3, content=wire(v2_content()), read_only=True, format_version=2, upgradable=True,
                                  reason="this file uses openswx file format 2 and this app uses 3"))


# ------------------------------------------------------------------------------------------ the upgrade


def test_an_editor_opening_a_part_of_the_older_format_upgrades_it_once_and_edits(fmt3):
    net = FakeNet()
    doc, c = old_part_for_an_editor(net)
    [up] = upgrades(net)
    assert up["format_version"] == 3 and up["base_seq"] == 3
    ops = {tuple(op.get("path") or ()): op for op in up["ops"]}
    assert ops[("version",)]["value"] == 3 and ops[("test_migrated",)]["value"] == "2 -> 3"
    assert c.status()["view_only"]["reason"] == "read_only"  # (until the server takes it)
    c.on_frame(accepted(up["change_id"], 4))
    settle(c)
    st = c.status()
    assert st["view_only"] is None and not st["read_only"] and c.format_version == 3
    [n] = [n for n in st["notices"] if n["kind"] == "upgraded"]
    assert "updated" in n["text"] and "older openswx" in n["text"]
    assert doc.to_dict()["version"] == 3 and doc.to_dict()["test_migrated"] == "2 -> 3"
    S.edit_feature("Boss-Extrude1", {"depth": 12})
    edits = [m for m in net.changes("doc2") if "format_version" not in m]
    assert len(edits) == 1 and all(op.get("path", [""])[0] != "version" for op in edits[0]["ops"])
    c.on_frame(accepted(edits[0]["change_id"], 5))
    settle(c)
    net.drop("doc2")  # (a reconnect: the document is at this format now, nothing to upgrade)
    net.connect("doc2", welcome(5, changes=[], format_version=3))
    settle(c)
    assert len(upgrades(net)) == 1 and c.status()["view_only"] is None


def test_a_viewer_does_not_upgrade(fmt3):
    net = FakeNet()
    doc, c = open_with(net, welcome(3, content=wire(v2_content()), read_only=True, role="viewer", format_version=2),
                       meta={**META, "role": "viewer"})
    assert upgrades(net) == [] and c.status()["view_only"] == {"reason": "viewer", "message": VIEWER}
    assert doc.to_dict()["version"] == 3  # (shown as this version reads it; never sent)
    with pytest.raises(S.CommandError, match="Ask a project owner"):
        S.edit_feature("Boss-Extrude1", {"depth": 12})
    assert net.changes("doc2") == []


def test_an_editor_with_changes_waiting_does_not_upgrade(fmt3):
    net = FakeNet()
    doc = block_part()
    c = share(net, doc)
    net.drop("doc1")
    S.edit_feature("Boss-Extrude1", {"depth": 12})
    net.connect("doc1", welcome(1, changes=[], read_only=True, format_version=2, upgradable=True))
    settle(c)
    assert upgrades(net, "doc1") == [] and c.engine.pending_count == 1


def test_a_part_newer_than_this_openswx_is_view_only(fmt3):
    net = FakeNet()
    d = {**v2_content(), "version": 9}
    doc, c = open_with(net, welcome(3, content=wire(d), read_only=True, format_version=9))
    assert upgrades(net) == [] and c.status()["view_only"] == {"reason": "newer_format", "message": NEWER}


def test_a_refused_upgrade_is_made_again_after_the_next_welcome(fmt3):
    net = FakeNet()
    doc, c = old_part_for_an_editor(net)
    [first] = upgrades(net)
    c.on_frame(remote(4, [{"op": "set", "path": ["properties"], "value": {"by": "Ada"}}]))  # (made first)
    c.on_frame(rejected(first["change_id"], "stale", message="someone changed the part first"))
    settle(c)
    st = c.status()
    assert st["view_only"]["reason"] == "read_only" and st["notices"] == [] and st["conflicts"] == []
    assert issues.mine(HOST) == []  # (not the user's change: nothing to apply again)
    assert net.reconnects == 1  # (the next welcome is asked for at once)
    assert doc.to_dict()["version"] == 3  # (shown as this version reads it)
    net.drop("doc2")
    net.connect("doc2", welcome(4, changes=[], read_only=True, format_version=2, upgradable=True))
    settle(c)
    [_, again] = upgrades(net)
    assert again["change_id"] != first["change_id"] and again["base_seq"] == 4
    c.on_frame(accepted(again["change_id"], 5))
    settle(c)
    assert c.status()["view_only"] is None


def test_a_stale_upgrade_reconnects_five_times_then_stays_view_only_until_reopened(fmt3):
    net = FakeNet()
    doc, c = old_part_for_an_editor(net)
    seq = 3
    for n in range(D.UPGRADE_TRIES + 1):
        up = upgrades(net)[-1]
        seq += 1
        c.on_frame(remote(seq, [{"op": "set", "path": ["properties"], "value": {"n": n}}]))
        c.on_frame(rejected(up["change_id"], "stale", message="someone changed the part first"))
        settle(c)
        if n < D.UPGRADE_TRIES:
            assert net.reconnects == n + 1 and c.status()["notices"] == []
            net.drop("doc2")
            net.connect("doc2", welcome(seq, changes=[], read_only=True, format_version=2, upgradable=True))
            settle(c)
    assert net.reconnects == D.UPGRADE_TRIES and len(upgrades(net)) == D.UPGRADE_TRIES + 1
    [n] = c.status()["notices"]
    assert n["kind"] == "upgrade_failed" and "until you open it again" in n["text"]
    for _ in range(2):  # (later welcomes, a reconnect after a network blip say: no upgrade, no new notice)
        net.drop("doc2")
        net.connect("doc2", welcome(seq, changes=[], read_only=True, format_version=2, upgradable=True))
        settle(c)
    assert len(upgrades(net)) == D.UPGRADE_TRIES + 1 and len(c.status()["notices"]) == 1
    assert c.status()["view_only"]["reason"] == "read_only"


def test_an_upgrade_refused_for_another_reason_says_so_and_is_not_made_again(fmt3):
    net = FakeNet()
    doc, c = old_part_for_an_editor(net)
    [first] = upgrades(net)
    c.on_frame(rejected(first["change_id"], "invalid", message="no"))
    settle(c)
    st = c.status()
    [n] = st["notices"]
    assert n["kind"] == "upgrade_failed" and "server refused to update this part" in n["text"] and "(no)" in n["text"]
    assert "until you open it again" not in n["text"]
    assert net.reconnects == 0 and st["view_only"]["reason"] == "read_only" and issues.mine(HOST) == []
    net.drop("doc2")  # (a later welcome: not sent again, nothing said again)
    net.connect("doc2", welcome(3, changes=[], read_only=True, format_version=2, upgradable=True))
    settle(c)
    assert upgrades(net) == [first] and len(c.status()["notices"]) == 1


# ----------------------------------------------------------------------------- an old openswx meanwhile


def migrated_params(params):
    """What a real 2 -> 3 migration might do to an extrusion: `depth` renamed `distance` (so an old client's edit of
    `depth`, rebased by path onto the migrated part, would land on a key format 3 no longer has)."""
    out = {k: v for k, v in params.items() if k != "depth"}
    out["distance"] = params["depth"]
    return out


def v3_of(doc):
    d = {**D.plain(doc.to_dict()), "version": 3, "test_migrated": "2 -> 3"}
    for f in d["features"]:
        if f["name"] == "Boss-Extrude1":
            f["params"] = migrated_params(f["params"])
    return d


def assert_old_work_kept(it, depth=33):
    """The issue's copy is the part as the user had it before the upgrade: format 2, `depth` edited, nothing of
    format 3 in it."""
    assert it["kind"] == "kept_copy" and it["doc_id"] == "doc1" and "newer openswx" in it["why"]
    kept = json.loads(Path(it["copy"]).read_text(encoding="utf-8"))
    assert kept["version"] == 2 and "test_migrated" not in kept
    params = next(f for f in kept["features"] if f["name"] == "Boss-Extrude1")["params"]
    assert params["depth"] == depth and "distance" not in params
    return kept


def test_an_old_client_hearing_the_upgrade_becomes_view_only_at_once():
    net = FakeNet()
    doc = block_part()
    c = share(net, doc)
    c.on_frame(remote(1, [{"op": "set", "path": ["version"], "value": 3},
                          {"op": "set", "path": ["test_migrated"], "value": "2 -> 3"}], command="upgrade"))
    settle(c)
    assert c.status()["view_only"] == {"reason": "newer_format", "message": NEWER}
    with pytest.raises(S.CommandError, match="update to edit"):
        S.edit_feature("Boss-Extrude1", {"depth": 12})
    assert net.changes("doc1") == []


def test_an_old_client_s_waiting_changes_become_issues_with_copies_after_the_upgrade():
    net = FakeNet()
    doc = block_part()
    c = share(net, doc)
    v3 = v3_of(doc)
    net.drop("doc1")  # (closed 4403 by the upgrade, or offline meanwhile)
    S.edit_feature("Boss-Extrude1", {"depth": 33})
    assert c.engine.pending_count == 1
    net.connect("doc1", welcome(1, content=wire(v3), read_only=True, format_version=3,
                                reason="this file uses openswx file format 3 and this app uses 2"))
    settle(c)
    st = c.status()
    assert st["pending"] == 0 and st["view_only"] == {"reason": "newer_format", "message": NEWER}
    assert net.changes("doc1") == []  # (never sent: made on the old format)
    [it] = issues.mine(HOST)
    assert_old_work_kept(it)
    assert any(n["kind"] == "discarded" and n["issue"] == it["id"] for n in st["notices"])
    assert feature(doc, "Boss-Extrude1")["params"]["distance"] == 10  # (the server's part, shown view only)
    c.close()  # (stays view only as a local copy, as any newer part)
    assert S.get_model()["view_only"]["reason"] == "newer_format"


def test_an_old_client_connected_during_the_upgrade_keeps_its_old_format_work_when_refused():
    net = FakeNet()
    doc = block_part()
    c = share(net, doc)
    fid = feature(doc, "Boss-Extrude1")["id"]
    params = migrated_params(D.plain(feature(doc, "Boss-Extrude1")["params"]))
    S.edit_feature("Boss-Extrude1", {"depth": 33})  # (sent; the server decides it after the upgrade)
    [mine] = net.changes("doc1")
    c.on_frame(remote(1, [{"op": "set", "path": ["version"], "value": 3},
                          {"op": "set", "path": ["test_migrated"], "value": "2 -> 3"},
                          {"op": "set", "path": ["features", fid, "params"], "value": params}], command="upgrade"))
    c.on_frame(rejected(mine["change_id"], "read_only", message="the part was upgraded"))
    settle(c)
    st = c.status()
    assert st["pending"] == 0 and st["view_only"] == {"reason": "newer_format", "message": NEWER}
    [it] = issues.mine(HOST)  # (one kept copy of the old-format work; no refused issue to apply again)
    assert_old_work_kept(it)
    assert [n["kind"] for n in st["notices"]] == ["discarded"]
    net.drop("doc1")  # (then closed 4403; the welcome finds nothing more to give up)
    net.connect("doc1", welcome(1, changes=[], read_only=True, format_version=3))
    settle(c)
    assert len(issues.mine(HOST)) == 1


def test_several_changes_in_flight_refused_after_the_upgrade_make_one_kept_copy_and_no_refused_issue():
    net = FakeNet()
    doc = block_part()
    c = share(net, doc)
    fid = feature(doc, "Boss-Extrude1")["id"]
    params = migrated_params(D.plain(feature(doc, "Boss-Extrude1")["params"]))
    S.edit_feature("Boss-Extrude1", {"depth": 33})
    S.edit_feature("Boss-Extrude1", {"depth": 34})
    S.call("set_material", {"name": "Brass"})
    sent = net.changes("doc1")
    assert len(sent) == 3
    c.on_frame(remote(1, [{"op": "set", "path": ["version"], "value": 3},
                          {"op": "set", "path": ["test_migrated"], "value": "2 -> 3"},
                          {"op": "set", "path": ["features", fid, "params"], "value": params}], command="upgrade"))
    c.on_frame(rejected(sent[0]["change_id"], "read_only", message="the part was upgraded"))
    settle(c)
    for m in sent[1:]:  # (the others' refusals come later, one frame each, after the work was given up)
        c.on_frame(rejected(m["change_id"], "read_only", message="the part was upgraded"))
        settle(c)
    st = c.status()
    assert st["pending"] == 0 and st["view_only"]["reason"] == "newer_format"
    assert [i["kind"] for i in issues.mine(HOST)] == [issues.KEPT_COPY]
    assert [n["kind"] for n in st["notices"]] == ["discarded"]


# --------------------------------------------------------------------------------------- the upload hold


def test_the_upload_hold_is_still_there_after_a_restart():
    net = FakeNet()
    doc = block_part()
    c = share(net, doc)
    c.on_held("uploading an imported body: the body is too large")
    S.edit_feature("Boss-Extrude1", {"depth": 21})
    assert net.changes("doc1") == []
    c.close()
    S.APP.documents.clear()
    net2 = FakeNet()
    doc2 = D.DocClient.open(SERVER, "doc1", META, network=net2, timeout=1)
    S.APP.documents["Block"] = doc2
    S.APP.active = "Block"
    c2 = D.client_for(doc2)
    assert c2.held_reason == "uploading an imported body: the body is too large"
    net2.connect("doc1", welcome(0, changes=[]))
    settle(c2)
    st = c2.status()
    assert st["summary"].startswith("Held: 1 change not sent") and net2.changes("doc1") == []
    assert any(i["kind"] == "held" for i in issues.listing(SERVER))
    c2.close()
    S.APP.documents.clear()
    assert store.peek(HOST, "doc1").held == "uploading an imported body: the body is too large"
    assert any(i["kind"] == "held" for i in issues.listing(SERVER))  # (a closed part's hold is listed too)
    doc3 = D.DocClient.open(SERVER, "doc1", META, network=FakeNet(), timeout=1)
    S.APP.documents["Block"] = doc3
    S.APP.active = "Block"
    c3 = D.client_for(doc3)
    assert c3.discard_pending()["discarded"] == 1 and c3.held_reason is None
    c3.close()
    S.APP.documents.clear()
    doc4 = D.DocClient.open(SERVER, "doc1", META, network=FakeNet(), timeout=1)
    assert D.client_for(doc4).held_reason is None and store.peek(HOST, "doc1").held is None


# --------------------------------------------------------------------------------------------- blob files


def _sha(s: str) -> str:
    return B.sha_of(s.encode("utf-8"))


def _blob_file(folder: Path, s: str) -> str:
    folder.mkdir(parents=True, exist_ok=True)
    sha = _sha(s)
    (folder / sha).write_bytes(s.encode("utf-8"))
    return sha


def test_a_hold_left_with_nothing_waiting_is_not_restored():
    net = FakeNet()
    doc = block_part()
    c = share(net, doc)
    c.store.write_meta(held_reason="too large")  # (a crash between giving the changes up and clearing the hold)
    c.close()
    S.APP.documents.clear()
    doc2 = D.DocClient.open(SERVER, "doc1", META, network=FakeNet(), timeout=1)
    assert D.client_for(doc2).held_reason is None and store.peek(HOST, "doc1").held is None


def test_a_frame_s_blobs_already_here_are_not_collected_before_the_client_has_it(tmp_path, monkeypatch):
    import asyncio
    from openswx.collab import net as N
    blobs = B.Blobs(tmp_path / "blobs")
    sha = _blob_file(tmp_path / "blobs", "R" * 20_000)  # (on disk from long ago; nothing refers to it yet)
    frame = msgpack.packb({"t": "change", "seq": 1, "ops": [{"op": "set", "path": ["x"],
                                                            "value": {"$blob": sha, "len": 20_000}}]})

    class Conn:
        client = type("Client", (), {"blobs": blobs})()

    assert asyncio.run(N.Network._incoming(N.Network(), Conn(), frame)) == frame
    assert blobs.collect(set()) == 0 and (tmp_path / "blobs" / sha).is_file()
    monkeypatch.setattr(B, "GC_GRACE", 0.0)
    assert blobs.collect(set()) == 1


def test_blob_files_nothing_refers_to_are_removed_when_the_snapshot_is_written(monkeypatch):
    net = FakeNet()
    doc = block_part()
    c = share(net, doc)
    folder = c.store.blob_folder
    body = "P" * 20_000
    doc.properties["note"] = body  # (as a command leaves it: the hook sends the part with its long string)
    S.call("set_material", {"name": "Brass"})
    in_doc = _sha(body)
    assert (folder / in_doc).is_file()
    stray = _blob_file(folder, "S" * 20_000)  # (a body nothing refers to any more)
    for_issue = _blob_file(folder, "I" * 20_000)
    issue = issues.add(HOST, issues.REFUSED, "doc1", "Block", "refused", base={"x": 1},
                       yours={"x": {"$blob": for_issue, "len": 20_000}})
    fresh = _sha("F" * 20_000)
    c.blobs.put(fresh, ("F" * 20_000).encode())  # (just written: a change about to refer to it)
    with c.mu:
        assert c._snapshot()
    left = {p.name for p in folder.iterdir()}
    assert stray not in left and {in_doc, for_issue, fresh} <= left
    assert c.blobs.get(stray) is None  # (not kept in memory either)
    issues.remove(HOST, issue["id"])
    monkeypatch.setattr(B, "GC_GRACE", 0.0)
    del doc.properties["note"]
    S.call("set_material", {"name": "6061 Alloy"})
    with c.mu:
        assert c._snapshot()
    left = {p.name for p in folder.iterdir()}
    assert for_issue not in left and fresh not in left
    assert in_doc in left  # (undo can bring the note back: the engine's history still refers to it)


def test_collecting_many_files_forgets_only_their_strings_and_keeps_one_put_again(tmp_path, monkeypatch):
    blobs = B.Blobs(tmp_path / "blobs")
    texts = [c * 20_000 for c in "ABCDEF"]
    blobs.externalize({"t": texts}, full=True)  # (each long string put and known by id)
    shas = [_sha(t) for t in texts]
    monkeypatch.setattr(B, "GC_GRACE", 0.0)
    real = Path.unlink
    first, put_again = sorted(shas[:5])[:2]  # (the files go in hash order)

    def unlink(self, *a, **k):  # (a put of one of them while the others go)
        if self.name == first:
            blobs.put(put_again, texts[shas.index(put_again)].encode())
        return real(self, *a, **k)

    monkeypatch.setattr(Path, "unlink", unlink)
    assert blobs.collect({shas[5]}) == 4
    left = {p.name for p in (tmp_path / "blobs").iterdir()}
    assert left == {shas[5], put_again}
    assert {sha for _, sha in blobs._ids.values()} == {shas[5]}


def test_blob_files_go_with_a_removed_store():
    net = FakeNet()
    doc = block_part()
    c = share(net, doc)
    folder = c.store.blob_folder
    _blob_file(folder, "S" * 20_000)
    c.close()
    st = DocStore(HOST, "doc1")
    st.remove()
    st.close()
    assert not folder.exists() and not folder.parent.exists()


def test_peek_never_reads_blob_files():
    net = FakeNet()
    doc = block_part()
    c = share(net, doc)
    _blob_file(c.store.blob_folder, "S" * 20_000)
    net.drop("doc1")
    S.edit_feature("Boss-Extrude1", {"depth": 33})
    c.close()
    import shutil
    shutil.rmtree(ids.folder() / "docs" / HOST / "doc1" / "blobs")
    assert store.peek(HOST, "doc1").pending == 1


# ------------------------------------------------------------------------------------------------- live


from collab_server import SERVER_BIN, SKIP_REASON, Peer, Proxy, Server, status, wait_for  # noqa: E402

httpx = pytest.importorskip("httpx")
PW = "correct horse"
live = pytest.mark.skipif(SERVER_BIN is None, reason=SKIP_REASON)
FMT3 = {"OPENSWX_TEST_PART_FORMAT": "3"}


@pytest.fixture(scope="module")
def world():
    if SERVER_BIN is None:
        pytest.skip(SKIP_REASON)
    server = Server()
    server.start()
    peers, proxy = [], None
    try:
        http = httpx.Client(base_url=server.url, timeout=30)
        reg = http.post("/api/auth/register", json={"email": "ada@example.com", "password": PW, "name": "Ada"})
        reg.raise_for_status()
        h = {"Authorization": f"Bearer {reg.json()['token']}"}
        org = http.post("/api/orgs", json={"name": "Robotics"}, headers=h).json()["id"]
        proxy = Proxy(server.port)
        ada = Peer("ada3", "1", env=FMT3)  # (format 3: upgrades what it opens)
        peers.append(ada)
        ada.call("collab_sign_in", server=server.url, email="ada@example.com", password=PW)
        project = ada.call("collab_create_project", name="Rover")
        out = {"server": server, "http": http, "ada_h": h, "project": project, "proxy": proxy, "a": ada}
        for key, label, env, role, url in (("b", "bob2", None, "editor", proxy.url), ("c", "cal2", None, "editor",
                                                                                     server.url),
                                           ("v", "vic3", FMT3, "viewer", server.url)):
            email = f"{label}@example.com"
            inv = http.post(f"/api/orgs/{org}/invites", headers=h, json={
                "email": email, "projects": [{"project_id": project["id"], "role": role}]}).json()["token"]
            http.post("/api/auth/register", json={"email": email, "password": PW, "name": label.title(),
                                                  "invite": inv}).raise_for_status()
            p = Peer(label, "77", env=env)
            peers.append(p)
            p.call("collab_sign_in", server=url, email=email, password=PW)
            out[key] = p
        yield out
    finally:
        for p in peers:
            p.close()
        if proxy is not None:
            proxy.close()
        server.remove()


def _on_server(w) -> dict:
    return w["http"].get(f"/api/documents/{w['doc']}/content", headers=w["ada_h"]).json()["content"]


@live
def test_live_an_old_part_stays_old_for_a_viewer_and_old_clients(world):
    b, c, v, proxy = world["b"], world["c"], world["v"], world["proxy"]
    b.call("new_part", name="Bracket")
    sk = b.call("create_sketch", plane="Top")["sketch"]
    b.call("sketch_rectangle", sketch=sk, corner1=[-50, -30], corner2=[50, 30])
    world["ext"] = b.call("extrude", sketch=sk, depth=20)["feature"]
    on = b.call("collab_enable", project="Rover")
    world["doc"] = on["document_id"]
    assert _on_server(world)["version"] == 2
    c.call("collab_open", document_id=world["doc"])
    assert status(c)["view_only"] is None  # (the same format: an ordinary editor)
    proxy.down()  # (Bob offline: his next edit waits on his computer)
    assert b.ask(offline=15)["state"] != "online"
    b.call("edit_feature", name=world["ext"], params={"depth": 44})
    assert status(b)["pending"] == 1
    v.call("collab_open", document_id=world["doc"])
    wait_for(lambda: status(v)["state"] == "online", what="Vic online")
    assert status(v)["view_only"]["reason"] == "viewer"
    time.sleep(0.5)
    assert _on_server(world)["version"] == 2  # (a viewer never upgrades)


@live
def test_live_an_editor_upgrades_it_and_the_old_client_connected_becomes_view_only(world):
    a, c, v = world["a"], world["c"], world["v"]
    seq = status(c)["seq"]
    a.call("collab_open", document_id=world["doc"])
    wait_for(lambda: status(a)["view_only"] is None and status(a)["pending"] == 0, timeout=30, what="Ada's upgrade")
    on = _on_server(world)
    assert on["version"] == 3 and on["test_migrated"] == "2 -> 3"
    assert any(n["kind"] == "upgraded" for n in status(a)["notices"])
    wait_for(lambda: (status(c)["view_only"] or {}).get("reason") == "newer_format", timeout=30,
             what="Cal view only")
    assert status(c)["view_only"]["message"] == NEWER and status(c)["seq"] > seq
    assert "update to edit" in c.fails("edit_feature", name=world["ext"], params={"depth": 5})
    wait_for(lambda: status(v)["state"] == "online", timeout=30, what="Vic back online")
    assert status(v)["view_only"]["reason"] == "viewer"
    a.call("edit_feature", name=world["ext"], params={"depth": 25})
    wait_for(lambda: status(a)["pending"] == 0, what="Ada's edit accepted")
    assert _on_server(world)["version"] == 3


@live
def test_live_the_old_client_s_waiting_change_becomes_an_issue_with_a_copy(world):
    b, proxy = world["b"], world["proxy"]
    proxy.up()
    wait_for(lambda: status(b)["state"] == "online" and status(b)["pending"] == 0, timeout=30, what="Bob back")
    assert status(b)["view_only"]["reason"] == "newer_format"
    kept = [i for i in b.call("collab_issues")["issues"] if i["kind"] == "kept_copy"]
    assert len(kept) == 1 and kept[0]["copy_exists"]
    copy = json.loads(Path(kept[0]["copy"]).read_text(encoding="utf-8"))
    assert next(f for f in copy["features"] if f["name"] == world["ext"])["params"]["depth"] == 44
    assert copy["version"] == 2 and "test_migrated" not in copy  # (his work as he made it, before the upgrade)
    assert _on_server(world)["version"] == 3
