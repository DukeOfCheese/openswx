"""Tests: the protocol 2 document client (openswx/collab/doc.py), with a fake network.

The fake network hands the client's frames to the test (decoded with msgpack) and the test hands it server
frames (made with msgpack, as the server would send them). The engine is the real one (openswx-collab-core).
Frames are applied by `pump()` (what the applier thread does), so each test decides when.
"""
import datetime
import json
import threading
import time

import pytest

pytest.importorskip("openswx_collab_core")
msgpack = pytest.importorskip("msgpack")

from openswx import session as S  # noqa: E402
from openswx.collab import copies, ids, patch  # noqa: E402
from openswx.collab import doc as D  # noqa: E402
from openswx.collab.store import DocStore  # noqa: E402
from openswx.core.document import PartDocument  # noqa: E402
from collab_fakes import (HOST, OTHER, SERVER, FakeNet, _pos, accepted, me, peer, rejected, remote,  # noqa: E402, F401
                          settle, welcome, wire)

META = {"name": "Block", "project_id": "p1", "role": "editor"}


# ----------------------------------------------------------------------------------------------- fixtures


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
def net():
    return FakeNet()


def block_part():
    """Sketch1 (a dimensioned rectangle) -> Boss-Extrude1."""
    S.new_part()
    sk = S.create_sketch("Top")["sketch"]
    rect = S.sketch_rectangle(sk, [0, 0], [50, 30])["result"]
    S.sketch_dimension(sk, "length", [rect["entities"][0]], 50)
    S.extrude(sk, depth=10)
    return S.APP.doc


def three_features():
    """Sketch1 -> Boss-Extrude1 -> Sketch2 -> Boss-Extrude2."""
    block_part()
    sk2 = S.create_sketch("Front")["sketch"]
    S.sketch_circle(sk2, [10, 5], 3)
    S.extrude(sk2, depth=5)
    return S.APP.doc


def share(net, doc, seq=0):
    """`doc` (open, active) made a cloud part as collab_enable does, then welcomed."""
    shown = D.DocClient.open(SERVER, "doc1", META, network=net, doc=doc, content=D.plain(doc.to_dict()), seq=seq)
    assert shown is doc
    c = D.client_for(doc)
    net.connect("doc1", welcome(seq, changes=[]))
    settle(c)
    assert c.status()["online"]
    return c


def feature(doc, name):
    return next(f for f in doc.features if f["name"] == name)


# --------------------------------------------------------------------------------------------------- tests


def test_a_command_returns_before_any_answer_and_its_frame_is_sent(net):
    doc = block_part()
    c = share(net, doc)
    S.edit_feature("Boss-Extrude1", {"depth": 25})  # (returns: nothing waits for the server)
    sent = net.changes("doc1")
    assert len(sent) == 1 and sent[0]["command"] == "edit_feature"
    assert {"op": "set", "path": ["features", feature(doc, "Boss-Extrude1")["id"], "params", "depth"],
            "value": 25} in sent[0]["ops"]
    st = c.status()
    assert st["pending"] == 1 and not doc.dirty
    snap, records = c.store.load()
    assert snap and len(records) == 1  # (on disk before the command returned)


def test_reads_name_what_a_written_feature_relies_on(net):
    doc = block_part()
    share(net, doc)
    S.edit_feature("Boss-Extrude1", {"depth": 12})
    sent = net.changes("doc1")[-1]
    assert ["features", feature(doc, "Sketch1")["id"]] in sent["reads"]


def test_an_accepted_answer_clears_pending(net):
    doc = block_part()
    c = share(net, doc)
    S.edit_feature("Boss-Extrude1", {"depth": 25})
    cid = net.changes("doc1")[-1]["change_id"]
    c.on_frame(accepted(cid, 1))
    settle(c)
    assert c.status()["pending"] == 0 and c.status()["seq"] == 1


def test_a_remote_change_patches_the_part_and_rebuilds_from_its_feature(net, monkeypatch):
    doc = three_features()
    c = share(net, doc)
    fid = feature(doc, "Boss-Extrude2")["id"]
    seen = []
    real = patch.apply_ops

    def spy(d, ops):
        seen.append(real(d, ops))
        return seen[-1]

    def no_load(self, d):
        raise AssertionError("a remote change must patch, not reload")

    monkeypatch.setattr(patch, "apply_ops", spy)
    monkeypatch.setattr(PartDocument, "load_dict", no_load)
    v0 = S.APP.version
    c.on_frame(remote(1, [{"op": "set", "path": ["features", fid, "params", "depth"], "value": 9}]))
    settle(c)
    assert feature(doc, "Boss-Extrude2")["params"]["depth"] == 9
    assert seen == [3]  # (the fourth feature: everything before it is reused)
    assert S.APP.version > v0 and S.APP.log[-1]["command"] == "collab_sync"
    assert c.status()["recent"][-1]["author_name"] == "Ada"


def test_a_change_that_touches_only_solver_output_still_refreshes_the_view(net):
    doc = block_part()
    c = share(net, doc)
    sid = feature(doc, "Sketch1")["id"]
    v0 = S.APP.version
    c.on_frame(remote(1, [{"op": "set", "path": ["features", sid, "params", "sketch", "~note"], "value": 1}]))
    settle(c)
    assert S.APP.version > v0


def test_a_patch_that_does_not_fit_reloads_the_engines_document(net):
    doc = block_part()
    c = share(net, doc)
    fid = feature(doc, "Boss-Extrude1")["id"]
    doc.features[-1]["params"]["depth"] = 99  # (the open part drifted from the engine: the patch still fits)
    doc.features.pop()  # (now it does not: the feature the change edits is missing)
    c.on_frame(remote(1, [{"op": "set", "path": ["features", fid, "params", "depth"], "value": 7}]))
    settle(c)
    assert feature(doc, "Boss-Extrude1")["params"]["depth"] == 7  # (the whole document again, from the engine)


def test_a_refusal_undoes_the_change_with_the_toast(net):
    doc = block_part()
    c = share(net, doc)
    fid = feature(doc, "Boss-Extrude1")["id"]
    S.edit_feature("Boss-Extrude1", {"depth": 25})
    cid = net.changes("doc1")[-1]["change_id"]
    c.on_frame(rejected(cid, "stale", [{"path": ["features", fid, "params", "depth"], "seq": 1, "by": OTHER,
                                        "kind": "written"}]))
    settle(c)
    assert feature(doc, "Boss-Extrude1")["params"]["depth"] == 10
    note = c.status()["notices"][-1]
    assert note["text"] == "Ada changed Boss-Extrude1 first; your change was undone"
    assert note["copy"] is None  # (online, and answered at once: nothing to keep)
    assert c.status()["pending"] == 0
    _snap, records = c.store.load()
    assert records == []  # (the snapshot after the rollback covers everything)


def test_an_offline_refusal_keeps_a_copy_first(net, tmp_path, monkeypatch):
    doc = block_part()
    c = share(net, doc)
    fid = feature(doc, "Boss-Extrude1")["id"]
    net.drop("doc1")
    S.edit_feature("Boss-Extrude1", {"depth": 33})
    assert net.changes("doc1") == []  # (offline: queued, nothing sent)
    order = []
    real_snapshot, real_keep = DocStore.snapshot, copies.keep
    monkeypatch.setattr(DocStore, "snapshot", lambda self, b: (order.append("snapshot"), real_snapshot(self, b)))
    monkeypatch.setattr(copies, "keep", lambda *a, **k: (order.append("copy"), real_keep(*a, **k))[1])
    net.connect("doc1", welcome(0, changes=[]))
    settle(c)
    resent = net.changes("doc1")
    assert len(resent) == 1  # (the queue goes out after the welcome)
    c.on_frame(rejected(resent[0]["change_id"], "stale", [{"path": ["features", fid], "seq": 1, "by": OTHER,
                                                            "kind": "written"}]))
    settle(c)
    assert order[:2] == ["snapshot", "copy"]  # (the rollback is on disk before anything is shown or kept)
    note = c.status()["notices"][-1]
    stamp = datetime.datetime.now().strftime("%Y-%m-%d %H-")
    path = note["copy"]
    assert path is not None
    assert path.startswith(str(tmp_path / "docs" / "Sync copies"))
    name = path.replace("\\", "/").rsplit("/", 1)[-1]
    assert name.startswith(f"{doc.name} (your edits, {stamp}") and name.endswith(").oswprt")
    assert note["text"].startswith("Ada changed Boss-Extrude1 first; your change was undone")
    kept = json.loads(open(path, encoding="utf-8").read())
    assert next(f for f in kept["features"] if f["id"] == fid)["params"]["depth"] == 33  # (your edits)
    assert feature(doc, "Boss-Extrude1")["params"]["depth"] == 10


def test_too_old_always_keeps_a_copy(net):
    doc = block_part()
    c = share(net, doc)
    S.edit_feature("Boss-Extrude1", {"depth": 14})
    cid = net.changes("doc1")[-1]["change_id"]
    c.on_frame(rejected(cid, "too_old"))
    settle(c)
    note = c.status()["notices"][-1]
    assert note["copy"] and feature(doc, "Boss-Extrude1")["params"]["depth"] == 10


def test_name_taken_renames_to_the_next_free_name_and_resends(net):
    doc = block_part()
    c = share(net, doc)
    S.create_sketch("Front")  # (Sketch2, mine)
    mine = feature(doc, "Sketch2")
    cid = net.changes("doc1")[-1]["change_id"]
    theirs = json.loads(json.dumps(mine))
    theirs["id"] = f"{OTHER}.1"
    theirs["params"]["plane"] = "Right"
    c.on_frame(remote(1, [{"op": "insert", "list": ["features"], "item": wire(theirs), "pos": "zzzz"}]))
    c.on_frame(rejected(cid, "name_taken", message="Sketch2"))
    settle(c)
    names = {f["id"]: f["name"] for f in doc.features}
    assert names[f"{OTHER}.1"] == "Sketch2" and names[mine["id"]] == "Sketch3"
    again = net.changes("doc1")[-1]
    assert again["change_id"] != cid
    assert any(op.get("op") == "insert" and op["item"]["name"] == "Sketch3" for op in again["ops"])
    assert all(n["kind"] != "refused" for n in c.status()["notices"])  # (handled without the user)
    assert c.status()["pending"] == 1


def test_undo_offline_goes_to_the_engine_and_is_queued(net):
    doc = block_part()
    c = share(net, doc)
    S.edit_feature("Boss-Extrude1", {"depth": 25})
    net.drop("doc1")
    sent = len(net.sent.get("doc1", []))
    S.undo()
    assert feature(doc, "Boss-Extrude1")["params"]["depth"] == 10
    assert len(net.sent.get("doc1", [])) == sent  # (offline: queued)
    assert c.status()["pending"] == 2
    _snap, records = c.store.load()
    assert len(records) == 2
    S.redo()
    assert feature(doc, "Boss-Extrude1")["params"]["depth"] == 25
    net.connect("doc1", welcome(0, changes=[]))
    settle(c)
    assert [m.get("undo_of") is not None for m in net.changes("doc1")[-3:]] == [False, True, True]


def test_undo_with_nothing_to_undo_says_so(net):
    block_part()
    share(net, S.APP.doc)
    with pytest.raises(S.CommandError, match="nothing"):
        S.undo()


def test_a_remote_change_waits_for_a_preview_and_lands_in_the_real_document(net, monkeypatch):
    """Review Focus 2: a frame that arrives while a preview has a clone in APP.documents."""
    doc = block_part()
    c = share(net, doc)
    D.APPLIER.start()
    fid = feature(doc, "Boss-Extrude1")["id"]
    clones = []
    real_mesh = PartDocument.mesh

    def mesh(self):
        if self is not doc:
            clones.append(self)
            c.on_frame(remote(1, [{"op": "set", "path": ["features", fid, "params", "depth"], "value": 4}]))
            time.sleep(0.4)  # (the applier wakes now and must not touch the clone, nor the real part)
            assert feature(self, "Boss-Extrude1")["params"]["depth"] == 20  # (the preview's edit, not the 4)
            assert feature(doc, "Boss-Extrude1")["params"]["depth"] == 10
        return real_mesh(self)

    monkeypatch.setattr(PartDocument, "mesh", mesh)
    out = S.preview("edit_feature", {"name": "Boss-Extrude1", "params": {"depth": 20}})
    assert out["ok"], out
    assert clones and S.APP.documents[S.APP.active] is doc
    end = time.time() + 5
    while feature(doc, "Boss-Extrude1")["params"]["depth"] != 4 and time.time() < end:
        time.sleep(0.02)
    assert feature(doc, "Boss-Extrude1")["params"]["depth"] == 4
    assert feature(clones[0], "Boss-Extrude1")["params"]["depth"] == 20  # (the clone kept the preview's edit)


def test_a_remote_change_waits_for_a_running_command(net):
    doc = block_part()
    c = share(net, doc)
    fid = feature(doc, "Boss-Extrude1")["id"]
    tok = D.HOOK.before("edit_feature", {})
    c.on_frame(remote(1, [{"op": "set", "path": ["features", fid, "params", "depth"], "value": 6}]))
    assert c.pump()  # (busy: comes back later)
    assert feature(doc, "Boss-Extrude1")["params"]["depth"] == 10
    D.HOOK.after(tok, True)
    settle(c)
    assert feature(doc, "Boss-Extrude1")["params"]["depth"] == 6


def test_read_only_holds_changes_and_they_can_be_given_up(net):
    doc = block_part()
    c = share(net, doc)
    net.drop("doc1")
    S.edit_feature("Boss-Extrude1", {"depth": 40})
    net.connect("doc1", welcome(0, changes=[], read_only=True))
    settle(c)
    st = c.status()
    assert st["read_only"] and st["held"] == 1 and st["summary"] == "Read only: 1 change held"
    assert net.changes("doc1") == []
    out = S.collab_discard_held()
    assert out["discarded"] == 1 and out["copy"]
    assert feature(doc, "Boss-Extrude1")["params"]["depth"] == 10
    assert c.status()["pending"] == 0
    _snap, records = c.store.load()
    assert records == []


def test_a_part_opens_from_the_welcome_and_then_from_its_store(net):
    content = None

    def answer(client):
        threading.Timer(0.05, lambda: net.connect(client.doc_id, welcome(7, content=content))).start()

    src = block_part()
    content = wire(D.plain(src.to_dict()))
    S.APP.documents.clear()
    net.on_attach = answer
    doc = D.DocClient.open(SERVER, "doc2", META, network=net, timeout=5)
    assert [f["name"] for f in doc.features] == ["Sketch1", "Boss-Extrude1"]
    c = D.client_for(doc)
    assert c.status()["seq"] == 7
    snap, records = c.store.load()
    assert snap and records == []  # (an initial snapshot, before any change)
    # an edit offline, then a restart: the part opens from the store with its change still pending
    S.APP.documents["Block"] = doc
    S.APP.active = "Block"
    net.drop("doc2")
    S.edit_feature("Boss-Extrude1", {"depth": 3})
    c.close()
    net.on_attach = None
    again = D.DocClient.open(SERVER, "doc2", META, network=FakeNet(), timeout=5)
    assert feature(again, "Boss-Extrude1")["params"]["depth"] == 3
    c2 = D.client_for(again)
    assert c2.status()["pending"] == 1 and c2.engine.client_id == me()


def test_opening_needs_the_server_without_a_store(net):
    with pytest.raises(S.DocumentError, match="could not open"):
        D.DocClient.open(SERVER, "doc3", META, network=net, timeout=0.3)
    assert "doc3" not in D.CLIENTS


def test_a_store_in_use_opens_online_only(net):
    doc = block_part()
    held = DocStore(HOST, "doc1")
    try:
        c = share(net, doc)
        st = c.status()
        assert st["offline_store"] is False and "another" in st["store_note"]
        S.edit_feature("Boss-Extrude1", {"depth": 22})
        assert len(net.changes("doc1")) == 1
    finally:
        held.close()


def test_a_desync_asks_the_network_to_reconnect(net):
    doc = block_part()
    c = share(net, doc)
    c.on_frame(remote(5, [{"op": "set", "path": ["units"], "value": "in"}]))  # (seq 1 to 4 never came)
    settle(c)
    assert net.reconnects == 1 and c.needs_reconnect


def test_presence_from_others_does_not_wait_for_the_command_lock(net):
    doc = block_part()
    c = share(net, doc)
    with S.APP.lock:
        done = threading.Event()

        def deliver():
            c.on_frame(msgpack.packb({"t": "presence", "client_id": OTHER, "data": {"tool": "fillet"}}))
            done.set()

        threading.Thread(target=deliver).start()
        assert done.wait(2)
        assert next(p for p in c.status()["peers"] if p["client_id"] == OTHER)["presence"] == {"tool": "fillet"}


def test_closing_the_part_stops_its_client(net):
    doc = block_part()
    c = share(net, doc)
    S.close_document()
    settle(c)
    assert c.closed and D.client_for(doc) is None and "doc1" not in net.clients


def test_two_closes_at_once_detach_once(net, monkeypatch):
    doc = block_part()
    c = share(net, doc)
    detached = []
    real = net.detach
    monkeypatch.setattr(net, "detach", lambda doc_id, client=None: (detached.append(doc_id), real(doc_id, client))[1])
    barrier, errors = threading.Barrier(2), []
    inside = threading.Barrier(2)
    real_newer = c._newer

    def newer():  # (both threads meet here: on an unguarded close both have passed the closed check)
        try:
            inside.wait(0.5)
        except threading.BrokenBarrierError:
            pass
        return real_newer()

    monkeypatch.setattr(c, "_newer", newer)

    def run():
        try:
            barrier.wait(5)
            c.close()
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=run) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert not errors and detached == ["doc1"] and c.closed


def test_locks_a_page_took_are_freed_when_it_goes(net):
    """The UI passes its page's id as owner (and the cloud document's id): when the page is closed or crashes,
    what it still holds is released, even if another document is active by then."""
    doc = block_part()
    share(net, doc)
    net.answer = lambda m: (msgpack.packb({"t": "lock.result", "request_id": m["request_id"], "granted": m["paths"],
                                           "denied": []}) if m["t"] == "lock.acquire" else None)
    sk, ex = feature(doc, "Sketch1")["id"], feature(doc, "Boss-Extrude1")["id"]
    got = S.call("collab_lock", {"features": ["Sketch1", "Boss-Extrude1"], "document": "doc1", "owner": "page-12345678"})
    assert got == {"granted": ["Sketch1", "Boss-Extrude1"], "denied": {}}
    S.call("collab_unlock", {"features": ["Sketch1"], "document": "doc1", "owner": "page-12345678"})
    assert D.OWNED == {"page-12345678": {("doc1", f"features/{ex}")}}
    S.call("new_part", {"name": "Elsewhere"})  # (another document active now)
    assert D.release_owner("page-12345678") == 1 and D.OWNED == {}
    releases = [m for m in net.sent["doc1"] if m["t"] == "lock.release"]
    assert releases[0]["paths"] == [["features", sk]] and releases[-1]["paths"] == [["features", ex]]
    with pytest.raises(S.CommandError, match="no cloud document 'nope'"):
        S.call("collab_unlock", {"features": ["Sketch1"], "document": "nope"})


def test_a_lock_someone_holds_is_denied_with_their_name(net):
    doc = block_part()
    share(net, doc)
    sk = feature(doc, "Sketch1")["id"]
    holder = {"path": ["features", sk], "client_id": OTHER, "user_id": "u2", "name": "Ada", "detached": False}
    net.answer = lambda m: (msgpack.packb({"t": "lock.result", "request_id": m["request_id"], "granted": [],
                                           "denied": [{"path": ["features", sk], "why": "held", "holder": holder}]})
                            if m["t"] == "lock.acquire" else None)
    assert S.collab_lock(["Sketch1"]) == {"granted": [], "denied": {"Sketch1": "Ada"}}


# ------------------------------------------------------------------------------- review fixes (Task 6 round 1)


def _point_labelled(doc, label):
    sk = feature(doc, "Sketch1")["params"]["sketch"]
    return [pid for pid, p in sk["points"].items() if p.get("label") == label]


def test_a_duplicate_label_is_fixed_once_by_the_client_whose_item_is_pending(net):
    doc = block_part()
    c = share(net, doc)
    sid = feature(doc, "Sketch1")["id"]
    label = S.sketch_point("Sketch1", [5, 5])["result"]["point"]  # (mine, pending)
    mine = _point_labelled(doc, label)[0]
    first = net.changes("doc1")[-1]["change_id"]
    c.on_frame(remote(1, [{"op": "set", "path": ["features", sid, "params", "sketch", "points", f"{OTHER}.9"],
                           "value": {"xy": [1.0, 1.0], "label": label}}]))
    settle(c)
    relabels = [m for m in net.changes("doc1") if m["command"] == "relabel"]
    assert len(relabels) == 1
    new = feature(doc, "Sketch1")["params"]["sketch"]["points"][mine]["label"]
    assert new != label and _point_labelled(doc, label) == [f"{OTHER}.9"]
    sent = len(net.changes("doc1"))
    c.on_frame(accepted(first, 2))
    c.on_frame(accepted(relabels[0]["change_id"], 3))
    c.on_frame(remote(4, [{"op": "set", "path": ["features", sid, "params", "sketch", "~note"], "value": 2}]))
    settle(c)
    assert len(net.changes("doc1")) == sent  # (no further traffic: converged)


def test_the_client_whose_item_was_confirmed_first_never_relabels(net):
    doc = block_part()
    c = share(net, doc)
    sid = feature(doc, "Sketch1")["id"]
    label = S.sketch_point("Sketch1", [5, 5])["result"]["point"]
    c.on_frame(accepted(net.changes("doc1")[-1]["change_id"], 1))  # (mine is in the confirmed document)
    settle(c)
    sent = len(net.changes("doc1"))
    path = ["features", sid, "params", "sketch", "points", f"{OTHER}.9"]
    c.on_frame(remote(2, [{"op": "set", "path": path, "value": {"xy": [1.0, 1.0], "label": label}}]))
    settle(c)
    assert len(net.changes("doc1")) == sent  # (the other client, still pending there, relabels its own)
    c.on_frame(remote(3, [{"op": "set", "path": path + ["label"], "value": "P99"}], command="relabel"))
    settle(c)
    assert len(net.changes("doc1")) == sent and len(_point_labelled(doc, label)) == 1


def test_a_relabelled_dimension_takes_its_expressions_with_it(net):
    doc = block_part()  # (D1 in Sketch1, confirmed)
    c = share(net, doc)
    sid = feature(doc, "Sketch1")["id"]
    ent = sorted(feature(doc, "Sketch1")["params"]["sketch"]["entities"])[1]
    S.batch([{"name": "sketch_dimension", "args": {"sketch": "Sketch1", "kind": "length", "refs": [ent],
                                                   "value": 30}},
             {"name": "set_equation", "args": {"target": "D1@Boss-Extrude1", "expression": '"D2@Sketch1"*2'}}])
    mine = next(d for d in feature(doc, "Sketch1")["params"]["sketch"]["dimensions"] if d["label"] == "D2")
    theirs = {**json.loads(json.dumps(mine)), "id": f"{OTHER}.7"}
    c.on_frame(remote(1, [{"op": "insert", "list": ["features", sid, "params", "sketch", "dimensions"],
                           "item": wire(theirs), "pos": "zzzz"}]))
    settle(c)
    labels = {d["id"]: d["label"] for d in feature(doc, "Sketch1")["params"]["sketch"]["dimensions"]}
    assert labels[f"{OTHER}.7"] == "D2" and labels[mine["id"]] == "D3"
    assert feature(doc, "Boss-Extrude1")["params"]["depth"] == '="D3@Sketch1"*2'


def test_rename_rewrites_references_and_folders():
    from openswx.core.document import feature_refs, rename_refs
    block_part()
    S.add_folder("Profiles", ["Sketch1"])
    S.rename_feature("Sketch1", "Base")
    doc = S.APP.doc
    assert feature(doc, "Boss-Extrude1")["params"]["sketch"] == "Base"
    assert doc.folders[0]["features"] == ["Base"]
    filled = {"type": "filled_surface", "params": {"boundary": "Sk", "points": []}}
    swept = {"type": "swept_surface", "params": {"profile": "Sk", "path": "P"}}
    member = {"type": "structural_member", "params": {"sketch": "P", "profile": "Sk", "profile_sketch": "Sk"}}
    rename_refs([filled, swept, member], [], "Sk", "New")
    assert filled["params"]["boundary"] == swept["params"]["profile"] == member["params"]["profile_sketch"] == "New"
    assert member["params"]["profile"] == "Sk"  # (there the profile is a kind of tube, not a sketch)
    assert set(feature_refs(swept)) == {"P", "New"} and "Sk" not in feature_refs(member)


def test_name_taken_renames_references_and_folders_and_computes_reads(net, monkeypatch):
    doc = block_part()
    c = share(net, doc)
    S.batch([{"name": "create_sketch", "args": {"plane": "Front"}},
             {"name": "sketch_circle", "args": {"sketch": "Sketch2", "center": [10, 5], "radius": 3}},
             {"name": "extrude", "args": {"sketch": "Sketch2", "depth": 5}},
             {"name": "add_folder", "args": {"name": "Mine", "features": ["Sketch2"]}}])
    mine = feature(doc, "Sketch2")["id"]
    cid = net.changes("doc1")[-1]["change_id"]
    theirs = {**json.loads(json.dumps(feature(doc, "Sketch2"))), "id": f"{OTHER}.1"}
    seen = []
    real = D.DocClient._reads
    monkeypatch.setattr(D.DocClient, "_reads", lambda self, d, w: (seen.append(set(w)), real(self, d, w))[1])
    c.on_frame(remote(1, [{"op": "insert", "list": ["features"], "item": wire(theirs), "pos": "zzzz"}]))
    c.on_frame(rejected(cid, "name_taken", message="Sketch2"))
    settle(c)
    names = {f["id"]: f["name"] for f in doc.features}
    assert names[mine] == "Sketch3" and names[f"{OTHER}.1"] == "Sketch2"
    assert feature(doc, "Boss-Extrude2")["params"]["sketch"] == "Sketch3"
    assert next(fd for fd in doc.folders if fd["name"] == "Mine")["features"] == ["Sketch3"]
    assert any(mine in w for w in seen)  # (the remade change's reads, computed as for any change)
    assert "reads" in net.changes("doc1")[-1]


def _offline_edit_then_close(net, depth=33):
    doc = block_part()
    c = share(net, doc)
    net.drop("doc1")
    S.edit_feature("Boss-Extrude1", {"depth": depth})
    c.close()
    S.APP.documents.clear()
    return c


def _reopen(net):
    doc = D.DocClient.open(SERVER, "doc1", META, network=net, timeout=1)
    S.APP.documents["Block"] = doc
    S.APP.active = "Block"
    return doc, D.client_for(doc)


def test_a_kept_client_id_mints_the_parts_new_ids_until_its_queue_is_empty(net):
    import os
    old = me()
    _offline_edit_then_close(net)
    ids._forget()  # (a restart that finds a new installation id: the old one's queue still waits)
    os.remove(ids.folder() / f"{HOST}.json")
    ids.set_user("u1", SERVER)
    assert me() != old
    net2 = FakeNet()
    doc, c = _reopen(net2)
    assert c.engine.client_id == old and c.mint is not None
    S.create_sketch("Front")
    assert feature(doc, "Sketch2")["id"].startswith(old + ".")  # (the server takes only ids of this client id)
    net2.connect("doc1", welcome(0, changes=[]))
    settle(c)
    for i, m in enumerate(net2.changes("doc1")):
        c.on_frame(accepted(m["change_id"], i + 1))
    settle(c)
    assert c.status()["pending"] == 0
    net2.drop("doc1")
    hello = net2.connect("doc1", welcome(2, changes=[]))
    assert c.engine.client_id == me() and hello["client_id"] == me().split(".", 1)[1] and c.mint is None
    settle(c)
    S.create_sketch("Top")
    assert feature(doc, "Sketch3")["id"].startswith(me() + ".")


def test_another_accounts_queue_is_held_until_given_up(net):
    _offline_edit_then_close(net)
    ids.set_user("u9", SERVER)
    net2 = FakeNet()
    doc, c = _reopen(net2)
    st = c.status()
    assert st["read_only"] and "another account" in st["store_note"] and "doc1" not in net2.clients
    with pytest.raises(S.CommandError, match="another account"):
        S.edit_feature("Boss-Extrude1", {"depth": 7})
    assert feature(doc, "Boss-Extrude1")["params"]["depth"] == 33
    out = S.collab_discard_held()
    assert out["discarded"] == 1 and out["copy"]
    assert c.engine.client_id.startswith("u9.") and "doc1" in net2.clients and not c.status()["read_only"]
    assert feature(doc, "Boss-Extrude1")["params"]["depth"] == 10


def test_a_failed_append_is_covered_by_a_snapshot_before_sending(net, monkeypatch):
    doc = block_part()
    c = share(net, doc)

    def full(record):
        raise OSError("disk full")

    monkeypatch.setattr(c.store, "append", full)
    S.edit_feature("Boss-Extrude1", {"depth": 21})
    assert len(net.changes("doc1")) == 1
    snap, records = c.store.load()
    assert records == [] and D.Engine.load(snap, []).pending_count == 1  # (on disk before it went out)


def test_a_failed_append_and_snapshot_make_the_part_online_only(net, monkeypatch):
    doc = block_part()
    c = share(net, doc)
    store = c.store

    def full(*a):
        raise OSError("disk full")

    monkeypatch.setattr(store, "append", full)
    monkeypatch.setattr(store, "snapshot", full)
    S.edit_feature("Boss-Extrude1", {"depth": 21})
    st = c.status()
    assert c.store is None and not st["offline_store"] and "online only" in st["store_note"]
    assert st["notices"][-1]["kind"] == "disk" and len(net.changes("doc1")) == 1


def test_a_damaged_store_opens_with_what_was_kept_and_says_where_the_copy_is(net):
    doc = block_part()
    c = share(net, doc)
    net.drop("doc1")
    S.edit_feature("Boss-Extrude1", {"depth": 33})
    S.edit_feature("Boss-Extrude1", {"depth": 34})
    c.store.close()  # (as if openswx died: no snapshot on the way out)
    c.store = None
    c.close()
    S.APP.documents.clear()
    q = ids.folder() / "docs" / HOST / "doc1" / "queue.bin"
    data = bytearray(q.read_bytes())
    data[10] ^= 0xFF  # (inside the first record: it fails its check, and the second follows it)
    q.write_bytes(bytes(data))
    doc, c2 = _reopen(FakeNet())
    note = c2.status()["store_note"]
    assert "damaged" in note and "queue.bin.corrupt-" in note
    assert feature(doc, "Boss-Extrude1")["params"]["depth"] == 10  # (no record before the damage)


def test_state_from_a_newer_openswx_is_kept_and_the_part_refused(net, monkeypatch):
    _offline_edit_then_close(net)
    snap = (ids.folder() / "docs" / HOST / "doc1" / "snapshot.bin").read_bytes()

    def newer(*a):
        raise D.StateVersionError("written by a newer version")

    monkeypatch.setattr(D, "Engine", type("E", (), {"load": staticmethod(newer)}))
    with pytest.raises(S.DocumentError, match="newer openswx"):
        D.DocClient.open(SERVER, "doc1", META, network=FakeNet(), timeout=1)
    assert (ids.folder() / "docs" / HOST / "doc1" / "snapshot.bin").read_bytes() == snap
    assert "doc1" not in D.CLIENTS


class _Stopping:
    def __init__(self, engine):
        self._e = engine

    def receive(self, frame):
        raise D.EngineStopped("stopped")

    def __getattr__(self, k):
        return getattr(self._e, k)


def test_a_stopped_engine_is_loaded_again_from_the_store(net):
    doc = block_part()
    c = share(net, doc)
    S.edit_feature("Boss-Extrude1", {"depth": 18})
    c.engine = _Stopping(c.engine)
    c.on_frame(remote(1, [{"op": "set", "path": ["units"], "value": "in"}]))
    settle(c)
    assert isinstance(c.engine, D.Engine) and c.engine.pending_count == 1  # (from the store, change kept)
    end = time.time() + 2
    while net.reconnects == 0 and time.time() < end:
        time.sleep(0.02)
    assert net.reconnects == 1 and feature(doc, "Boss-Extrude1")["params"]["depth"] == 18


def test_a_rebuild_that_fails_reloads_the_part_from_the_engine(net, monkeypatch):
    doc = block_part()
    c = share(net, doc)
    fid = feature(doc, "Boss-Extrude1")["id"]
    real = PartDocument.rebuild
    calls = []

    def flaky(self):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("kernel trouble")
        return real(self)

    monkeypatch.setattr(PartDocument, "rebuild", flaky)
    c.on_frame(remote(1, [{"op": "set", "path": ["features", fid, "params", "depth"], "value": 12}]))
    settle(c)
    assert len(calls) == 2  # (the failed rebuild, then the whole reload's)
    assert feature(doc, "Boss-Extrude1")["params"]["depth"] == 12


def test_gone_keeps_unsent_edits_removes_the_store_and_stops(net):
    doc = block_part()
    c = share(net, doc)
    net.drop("doc1")
    S.edit_feature("Boss-Extrude1", {"depth": 44})
    folder = ids.folder() / "docs" / HOST / "doc1"
    assert folder.exists()
    c.on_state("gone", "not_found")
    note = c.status()["notices"][-1]
    assert note["kind"] == "gone" and note["copy"] and c.closed and not folder.exists()
    kept = json.loads(open(note["copy"], encoding="utf-8").read())
    assert next(f for f in kept["features"] if f["name"] == "Boss-Extrude1")["params"]["depth"] == 44


# ------------------------------------------------------------------------------------- divergence (final review)


def test_a_patch_that_raises_something_else_reloads_the_part(net, monkeypatch):
    doc = block_part()
    c = share(net, doc)
    fid = feature(doc, "Boss-Extrude1")["id"]

    def broken(d, ops):
        raise KeyError("not a PatchError")

    monkeypatch.setattr(patch, "apply_ops", broken)
    c.on_frame(remote(1, [{"op": "set", "path": ["features", fid, "params", "depth"], "value": 7}]))
    settle(c)
    assert feature(doc, "Boss-Extrude1")["params"]["depth"] == 7 and not c.diverged


def _diverge(net, monkeypatch):
    """A remote change (units -> in) the engine took but the open part could not show (the patch and the reload
    both failed): the part is diverged."""
    doc = block_part()
    c = share(net, doc)
    real_load = PartDocument.load_dict

    def broken(d, ops):
        raise RuntimeError("patch trouble")

    def no_load(self, d):
        raise RuntimeError("reload trouble")

    monkeypatch.setattr(patch, "apply_ops", broken)
    monkeypatch.setattr(PartDocument, "load_dict", no_load)
    c.on_frame(remote(1, [{"op": "set", "path": ["units"], "value": "in"}]))
    settle(c)
    assert c.diverged and doc.units != "in"
    return doc, c, real_load


def test_a_diverged_part_is_brought_up_to_date_before_the_next_command(net, monkeypatch):
    doc, c, real_load = _diverge(net, monkeypatch)
    monkeypatch.setattr(PartDocument, "load_dict", real_load)
    S.edit_feature("Boss-Extrude1", {"depth": 25})
    sent = net.changes("doc1")[-1]
    assert all(op["path"] != ["units"] for op in sent["ops"])  # (the remote change is not reverted)
    assert {"op": "set", "path": ["features", feature(doc, "Boss-Extrude1")["id"], "params", "depth"],
            "value": 25} in sent["ops"]
    assert doc.units == "in" and not c.diverged
    assert c.engine.live()["units"] == "in"


def test_a_part_that_stays_diverged_refuses_commands_rather_than_diffing(net, monkeypatch):
    doc, c, _real = _diverge(net, monkeypatch)
    n = len(net.changes("doc1"))
    with pytest.raises(S.CommandError, match="could not be brought up to date"):
        S.edit_feature("Boss-Extrude1", {"depth": 25})
    assert len(net.changes("doc1")) == n and c.engine.live()["units"] == "in" and c.engine.pending_count == 0


def test_a_command_on_a_part_that_diverged_during_it_is_undone_not_diffed(net, monkeypatch):
    doc = block_part()
    c = share(net, doc)
    c.diverged = True  # (as if a reload failed while this command ran)
    c._catch_up = lambda: False  # (before the command: still behind)
    n = len(net.changes("doc1"))
    with pytest.raises(S.CommandError, match="out of date"):
        S.edit_feature("Boss-Extrude1", {"depth": 25})
    assert len(net.changes("doc1")) == n and not c.diverged
    assert feature(doc, "Boss-Extrude1")["params"]["depth"] == 10  # (the engine's document again)


def test_a_stopped_engine_during_undo_is_loaded_again(net):
    doc = block_part()
    c = share(net, doc)
    S.edit_feature("Boss-Extrude1", {"depth": 18})

    class Stops(_Stopping):
        def undo(self, *a):
            raise D.EngineStopped("stopped")

    c.engine = Stops(c.engine)
    with pytest.raises(S.DocumentError, match="sync engine stopped"):
        c.undo_redo("undo")
    assert isinstance(c.engine, D.Engine) and c.engine.pending_count == 1


def test_an_engine_that_cannot_be_loaded_again_stops_the_part_with_an_error(net, monkeypatch):
    doc = block_part()
    c = share(net, doc)
    S.edit_feature("Boss-Extrude1", {"depth": 18})

    def cannot(*a):
        raise D.EngineStopped("still stopped")

    c.engine = _Stopping(c.engine)
    monkeypatch.setattr(D.Engine, "load", staticmethod(cannot))
    c.on_frame(remote(1, [{"op": "set", "path": ["units"], "value": "in"}]))
    settle(c)
    assert c.state == "error"


def test_a_part_gone_with_unsent_edits_is_left_dirty(net):
    doc = block_part()
    c = share(net, doc)
    net.drop("doc1")
    S.edit_feature("Boss-Extrude1", {"depth": 44})
    c.on_state("gone", "not_found")
    assert c.closed and doc.dirty  # (a local copy now: closing it asks)


def test_a_damaged_store_is_a_notice_too(net):
    doc = block_part()
    c = share(net, doc)
    net.drop("doc1")
    S.edit_feature("Boss-Extrude1", {"depth": 33})
    S.edit_feature("Boss-Extrude1", {"depth": 34})  # (a damaged record before another: not a torn end)
    c.store.close()
    c.store = None
    c.close()
    S.APP.documents.clear()
    q = ids.folder() / "docs" / HOST / "doc1" / "queue.bin"
    data = bytearray(q.read_bytes())
    data[10] ^= 0xFF
    q.write_bytes(bytes(data))
    _doc, c2 = _reopen(FakeNet())
    note = c2.status()["notices"][-1]
    assert note["kind"] == "damaged" and "queue.bin.corrupt-" in note["text"] and note["copy"] is None


# ------------------------------------------------------------------------------------------ snapshots (final review)


def _count_snapshots(c, monkeypatch):
    snaps = []
    real = c.store.snapshot
    monkeypatch.setattr(c.store, "snapshot", lambda data: snaps.append(1) or real(data))
    return snaps


def test_an_accepted_change_does_not_rewrite_the_snapshot_a_quiet_part_does(net, monkeypatch):
    doc = block_part()
    c = share(net, doc)
    monkeypatch.setattr(D, "SNAPSHOT_IDLE", 1e6)  # (a slow machine: the applier's idle snapshot waits for the test)
    snaps = _count_snapshots(c, monkeypatch)
    S.edit_feature("Boss-Extrude1", {"depth": 25})
    c.on_frame(accepted(net.changes("doc1")[-1]["change_id"], 1))
    c.on_frame(remote(2, [{"op": "set", "path": ["units"], "value": "in"}]))
    settle(c)
    assert snaps == [] and c._unsaved_at is not None
    assert not c.idle_snapshot()  # (not quiet for long enough yet)
    monkeypatch.setattr(D, "SNAPSHOT_IDLE", 2.0)
    c._unsaved_at -= D.SNAPSHOT_IDLE + 1  # (as if two seconds went by)
    c.idle_snapshot()  # (or the applier thread did it first)
    with S.APP.lock:  # (and if the applier is doing it now, it has finished once the lock is ours)
        pass
    assert snaps == [1] and c._unsaved_at is None and c.store.load()[1] == []
    assert not c.idle_snapshot()  # (nothing new since)
    snap, _ = c.store.load()
    eng = D.Engine.load(snap, [])
    assert eng.seq == 2 and eng.pending_count == 0  # (the snapshot holds the answer and the remote change)


def test_the_snapshot_is_rewritten_every_so_many_records(net, monkeypatch):
    doc = block_part()
    c = share(net, doc)
    net.drop("doc1")
    monkeypatch.setattr(D, "SNAPSHOT_EVERY", 3)
    monkeypatch.setattr(D, "SNAPSHOT_IDLE", 1e6)  # (a slow machine: the applier's idle snapshot stays out of it)
    snaps = _count_snapshots(c, monkeypatch)
    for depth in (11, 12, 13, 14):
        S.edit_feature("Boss-Extrude1", {"depth": depth})
        settle(c)  # (a command never writes the snapshot itself: the applier does, after it; here at once)
    assert snaps == [1] and len(c.store.load()[1]) == 1


def test_a_rollback_whose_snapshot_cannot_be_written_says_so(net, monkeypatch):
    doc = block_part()
    c = share(net, doc)
    fid = feature(doc, "Boss-Extrude1")["id"]
    S.edit_feature("Boss-Extrude1", {"depth": 25})
    cid = net.changes("doc1")[-1]["change_id"]

    def full(data):
        raise OSError(28, "no space left")
    monkeypatch.setattr(c.store, "snapshot", full)
    c.on_frame(rejected(cid, "stale", [{"path": ["features", fid, "params", "depth"], "seq": 1, "by": OTHER,
                                        "kind": "written"}]))
    settle(c)
    kinds = [n["kind"] for n in c.status()["notices"]]
    assert "disk" in kinds and feature(doc, "Boss-Extrude1")["params"]["depth"] == 10


def test_a_refusal_names_someone_who_has_left_by_their_last_change(net):
    doc = block_part()
    c = share(net, doc)
    c.on_frame(remote(1, [{"op": "set", "path": ["units"], "value": "in"}]))
    settle(c)
    c.peers.clear()  # (Ada left)
    assert c._name_of(OTHER) == "Ada" and c._name_of("u9.nobodyhere") == "Someone"


def test_the_status_says_one_change_not_one_changes(net):
    doc = block_part()
    c = share(net, doc)
    net.drop("doc1")
    S.edit_feature("Boss-Extrude1", {"depth": 30})
    assert c.status()["summary"] == "Offline: 1 change waiting"
    S.edit_feature("Boss-Extrude1", {"depth": 31})
    assert c.status()["summary"] == "Offline: 2 changes waiting"


# ------------------------------------------------------------------------- sync state, keyed by document id


def _ss():
    from openswx.collab import syncstate
    return syncstate


def _failed_move(doc_id):
    """A move into the Cloud that made doc_id and then failed (the local file not yet trashed)."""
    from openswx.files import transfer
    transfer._put(SERVER, {"id": f"t-{doc_id}", "kind": "move", "source": "C:/parts/Block.oswprt", "target": "project:p1",
                           "doc_id": doc_id, "state": "created", "error": "could not trash it", "user": transfer._me(),
                           "started": time.time()})


def test_an_open_part_is_up_to_date_then_waiting_then_offline_waiting(net):
    doc = block_part()
    c = share(net, doc)
    assert c.status()["sync_state"] == "Up to date"
    S.edit_feature("Boss-Extrude1", {"depth": 25})
    assert c.status()["sync_state"] == "1 waiting"
    net.drop("doc1")
    S.edit_feature("Boss-Extrude1", {"depth": 26})
    assert c.status()["sync_state"] == "Offline, 2 waiting"
    assert _ss().file_state(SERVER, "doc1")["state"] == "Offline, 2 waiting"  # (open here: the client's own)


def test_an_open_part_the_server_lets_you_only_look_at_is_view_only(net):
    doc = block_part()
    c = share(net, doc)
    net.drop("doc1")
    net.connect("doc1", welcome(0, changes=[], read_only=True))
    settle(c)
    assert c.status()["sync_state"] == "View only" and c.status()["sync_issues"] == 0


def test_changes_held_while_read_only_are_a_sync_issue(net):
    doc = block_part()
    c = share(net, doc)
    net.drop("doc1")
    S.edit_feature("Boss-Extrude1", {"depth": 40})
    net.connect("doc1", welcome(0, changes=[], read_only=True))
    settle(c)
    st = c.status()
    assert st["sync_state"] == "Sync issue" and st["sync_issues"] == 1


def test_a_move_that_failed_after_making_the_part_is_a_sync_issue(net):
    doc = block_part()
    c = share(net, doc)
    _failed_move("doc2")  # (another part's: not this one's issue)
    assert c.status()["sync_state"] == "Up to date"
    _failed_move("doc1")
    assert c.status()["sync_state"] == "Sync issue" and c.status()["sync_issues"] == 1


def test_a_diverged_part_that_cannot_reload_is_out_of_date(net, monkeypatch):
    _doc, c, _real = _diverge(net, monkeypatch)
    assert c.status()["sync_state"] == "Out of date" and c.status()["out_of_date"] is True
    assert _ss().file_state(SERVER, "doc1")["state"] == "Out of date"


def test_a_part_never_opened_here_is_not_on_this_computer():
    assert _ss().file_state(SERVER, "doc9") == {"state": "Not on this computer", "pending": 0, "issues": 0,
                                                "here": False, "open": False}
    assert _ss().file_state(SERVER, "doc9", role="viewer")["state"] == "Not on this computer"


def test_a_closed_part_s_state_comes_from_its_store_without_opening_it(net):
    _offline_edit_then_close(net)
    ss = _ss()
    assert ss.file_state(SERVER, "doc1") == {"state": "1 waiting", "pending": 1, "issues": 0, "here": True,
                                             "open": False}
    assert ss.file_state(SERVER, "doc1", online=False)["state"] == "Offline, 1 waiting"
    assert ss.file_state(SERVER, "doc1", role="viewer")["state"] == "View only"
    assert "doc1" not in D.CLIENTS and not S.APP.documents
    DocStore(HOST, "doc1").close()  # (the store's lock is free again)


def test_a_closed_part_with_nothing_waiting_is_up_to_date():
    doc = block_part()
    c = share(FakeNet(), doc)
    c.close()
    assert _ss().file_state(SERVER, "doc1")["state"] == "Up to date"


def test_a_closed_part_open_in_another_window_is_read_without_its_lock(net):
    _offline_edit_then_close(net)
    other = DocStore(HOST, "doc1")  # (another openswx window owns it)
    try:
        assert _ss().file_state(SERVER, "doc1")["state"] == "1 waiting"
    finally:
        other.close()


def test_a_closed_part_s_issues_held_queue_failed_move_unreadable_store(net):
    _offline_edit_then_close(net)
    ss = _ss()
    ids.set_user("u9", SERVER)  # (another account's queue: held)
    assert ss.file_state(SERVER, "doc1") | {"pending": None} == {"state": "Sync issue", "pending": None,
                                                                 "issues": 1, "here": True, "open": False}
    assert ss.issue_count(SERVER, "doc1") == 1
    ids.set_user("u1", SERVER)
    assert ss.file_state(SERVER, "doc1")["state"] == "1 waiting"
    _failed_move("doc1")
    assert ss.file_state(SERVER, "doc1")["state"] == "Sync issue"


def test_a_closed_part_whose_store_cannot_be_read_is_a_sync_issue(net):
    _offline_edit_then_close(net)
    (ids.folder() / "docs" / HOST / "doc1" / "snapshot.bin").write_bytes(b"not an engine state")
    assert _ss().file_state(SERVER, "doc1")["state"] == "Sync issue"


def test_a_closed_part_s_state_follows_its_store(net):
    """Read again once the store changes (the cache never serves an old state)."""
    _offline_edit_then_close(net)
    ss = _ss()
    assert ss.file_state(SERVER, "doc1")["pending"] == 1
    doc, c = _reopen(FakeNet())
    S.edit_feature("Boss-Extrude1", {"depth": 34})
    c.close()
    assert ss.file_state(SERVER, "doc1")["pending"] == 2


def test_hostile_document_ids_give_no_state_and_never_raise():
    for bad in ("../x", "", "con", "a" * 300, None):
        assert _ss().file_state(SERVER, bad)["state"] == "Not on this computer"


def test_two_open_parts_with_the_same_name_keep_separate_status(net):
    doc1 = block_part()
    share(net, doc1)
    doc2 = block_part()
    D.DocClient.open(SERVER, "doc2", META, network=net, doc=doc2, content=D.plain(doc2.to_dict()), seq=0)
    c2 = D.client_for(doc2)
    net.connect("doc2", welcome(0, changes=[]))
    settle(c2)
    net.drop("doc2")
    S.edit_feature("Boss-Extrude1", {"depth": 25})  # (in doc2, the active one)
    by_id = {d["document_id"]: d for d in D.status()["documents"]}
    assert by_id["doc1"]["cloud_name"] == by_id["doc2"]["cloud_name"] == "Block"
    assert by_id["doc1"]["sync_state"] == "Up to date" and by_id["doc2"]["sync_state"] == "Offline, 1 waiting"
    assert S.get_model()["cloud_document_id"] == "doc2"
    S.activate_document(next(k for k, v in S.APP.documents.items() if v is doc1))
    assert S.get_model()["cloud_document_id"] == "doc1"


def test_a_local_part_has_no_cloud_document_id():
    block_part()
    assert "cloud_document_id" not in S.get_model()


def test_can_undo_follows_the_engine_when_the_inverse_no_longer_applies(net):
    doc = three_features()
    c = share(net, doc)
    fid = feature(doc, "Boss-Extrude2")["id"]
    S.edit_feature("Boss-Extrude2", {"depth": 9})
    c.on_frame(accepted(net.changes("doc1")[-1]["change_id"], 1))
    settle(c)
    assert c.status()["can_undo"]
    c.on_frame(remote(2, [{"op": "remove", "list": ["features"], "id": fid}]))  # (Ada deleted what it edited)
    settle(c)
    assert not c.status()["can_undo"] and not c.engine.can_undo
    with pytest.raises(S.CommandError, match="nothing"):
        S.undo()
    assert not c.status()["can_undo"]


# ------------------------------------------------------------------------------------------- view-only mode

VIEWER = "You can view this part. Ask a project owner for edit access."
NEWER = "Made with a newer openswx: update to edit."
HELD = "Changes held from another account: Sync issues"


def _refused(c, message):
    """Every kind of edit is refused before it runs, with `message`; nothing is sent or changed."""
    sent = len(net_changes(c))
    for name, args in [("edit_feature", {"name": "Boss-Extrude1", "params": {"depth": 9}}),
                       ("create_sketch", {"plane": "Front"}), ("undo", {}), ("redo", {}),
                       ("set_material", {"name": "Brass"})]:
        with pytest.raises(S.CommandError) as exc:
            S.call(name, args)
        assert message in str(exc.value), (name, str(exc.value))
    assert feature(c.doc, "Boss-Extrude1")["params"]["depth"] == 10
    assert len(net_changes(c)) == sent and c.status()["pending"] == 0


def net_changes(c):
    return [m for m in c.network.sent.get(c.doc_id, []) if m["t"] == "change"] if c.network is not None else []


def test_a_viewer_s_part_is_view_only_and_edits_refuse_before_they_run(net):
    doc = block_part()
    c = share(net, doc)
    assert c.status()["view_only"] is None
    net.connect("doc1", welcome(0, changes=[], read_only=True, reason="you have view access to this project"))
    settle(c)
    st = c.status()
    assert st["view_only"] == {"reason": "viewer", "message": VIEWER}
    assert S.get_model()["view_only"] == {"reason": "viewer", "message": VIEWER}
    assert st["sync_state"] == "View only"
    _refused(c, VIEWER)
    assert S.get_mass_properties()["volume"] > 0  # (looking still works)
    S.rollback(to_feature="Sketch1")  # (what you look at: never sent)
    S.rollback()
    assert net.changes("doc1") == []


def test_the_server_s_read_only_reason_is_the_view_only_message(net):
    doc = block_part()
    c = share(net, doc)
    why = "this file uses openswx file format 1 and this app uses 2; it is moved to format 2 before this app edits it"
    net.connect("doc1", welcome(0, changes=[], read_only=True, role="editor", reason=why, format_version=1))
    settle(c)
    vo = c.status()["view_only"]
    assert vo["reason"] == "read_only" and why in vo["message"]
    _refused(c, why)


def test_a_cloud_part_of_a_newer_format_is_view_only(net):
    doc = block_part()
    c = share(net, doc)
    why = "this file uses openswx file format 9 and this app uses 2; update openswx to edit it"
    net.connect("doc1", welcome(0, changes=[], read_only=True, role="editor", reason=why, format_version=9))
    settle(c)
    assert c.status()["view_only"] == {"reason": "newer_format", "message": NEWER}
    _refused(c, NEWER)


def test_a_cloud_part_whose_content_is_a_newer_format_opens_view_only(net):
    src = block_part()
    content = wire({**D.plain(src.to_dict()), "version": 9, "from_the_future": {"keep": 1}})
    S.APP.documents.clear()
    net.on_attach = lambda client: threading.Timer(0.05, lambda: net.connect(client.doc_id, welcome(
        3, content=content, read_only=True, role="editor", format_version=9,
        reason="this file uses openswx file format 9 and this app uses 2; update openswx to edit it"))).start()
    doc = D.DocClient.open(SERVER, "doc2", META, network=net, timeout=5)
    S.APP.documents["Block"] = doc
    S.APP.active = "Block"
    c = D.client_for(doc)
    assert [f["name"] for f in doc.features] == ["Sketch1", "Boss-Extrude1"]
    assert c.status()["view_only"] == {"reason": "newer_format", "message": NEWER}
    assert doc.to_dict()["version"] == 9 and doc.to_dict()["from_the_future"] == {"keep": 1}
    _refused(c, NEWER)
    copy = S.save_part(str(ids.folder() / "copy.oswprt"))  # (Save a copy still works: the server's content as it is)
    out = json.loads(open(copy["saved"], encoding="utf-8").read())
    assert out["version"] == 9 and out["from_the_future"] == {"keep": 1}


def _newer_cloud_part(net):
    """A cloud part of format 9 open here; its Boss-Extrude1 says suppressed: 0 (this version reads it as False)."""
    src = block_part()
    d = D.plain(src.to_dict())
    d["features"][1]["suppressed"] = 0
    content = wire({**d, "version": 9, "from_the_future": {"keep": 1}})
    S.APP.documents.clear()
    net.on_attach = lambda client: threading.Timer(0.05, lambda: net.connect(client.doc_id, welcome(
        3, content=content, read_only=True, role="editor", format_version=9,
        reason="this file uses openswx file format 9 and this app uses 2; update openswx to edit it"))).start()
    doc = D.DocClient.open(SERVER, "doc2", META, network=net, timeout=5)
    S.APP.documents["Block"] = doc
    S.APP.active = "Block"
    return doc, D.client_for(doc)


def _still_view_only_when_local(doc):
    assert D.client_for(doc) is None
    assert S.get_model()["view_only"] == {"reason": "newer_format", "message": NEWER}
    with pytest.raises(S.CommandError, match="update to edit"):
        S.edit_feature("Boss-Extrude1", {"depth": 9})
    copy = S.save_part(str(ids.folder() / "local-copy.oswprt"))
    out = json.loads(open(copy["saved"], encoding="utf-8").read())
    assert out["version"] == 9 and type(out["features"][1]["suppressed"]) is int and out["from_the_future"] == {"keep": 1}
    with pytest.raises(S.CommandError, match="update to edit"):
        S.save_part()


def test_a_newer_cloud_part_stays_view_only_when_it_stops_syncing(net):
    doc, _c = _newer_cloud_part(net)
    S.collab_disable()
    _still_view_only_when_local(doc)


def test_a_newer_cloud_part_stays_view_only_after_signing_out(net, monkeypatch):
    from openswx.collab import auth
    doc, _c = _newer_cloud_part(net)
    monkeypatch.setattr(auth, "forget", lambda: (None, SERVER))
    monkeypatch.setattr(auth, "logout", lambda url, tok: None)
    S.collab_sign_out()
    _still_view_only_when_local(doc)


def test_held_changes_from_another_account_make_the_part_view_only(net):
    _offline_edit_then_close(net)
    ids.set_user("u9", SERVER)
    doc, c = _reopen(FakeNet())
    assert c.status()["view_only"] == {"reason": "held", "message": HELD}
    with pytest.raises(S.CommandError) as exc:
        S.edit_feature("Boss-Extrude1", {"depth": 7})
    assert HELD in str(exc.value) and "collab_discard_held" in str(exc.value)  # (agents: what to do about it)
    assert feature(doc, "Boss-Extrude1")["params"]["depth"] == 33
    S.collab_discard_held()  # (allowed: it is how the hold ends)
    assert c.status()["view_only"] is None


def test_a_viewer_s_part_opened_offline_is_view_only_from_its_saved_role(net):
    _offline_edit_then_close(net)
    doc = D.DocClient.open(SERVER, "doc1", {**META, "role": "viewer"}, network=FakeNet(), timeout=1)
    S.APP.documents["Block"] = doc
    S.APP.active = "Block"
    c = D.client_for(doc)
    assert c.status()["view_only"] == {"reason": "viewer", "message": VIEWER}
    with pytest.raises(S.CommandError, match="Ask a project owner"):
        S.edit_feature("Boss-Extrude1", {"depth": 7})


def test_an_editor_s_part_is_not_view_only(net):
    doc = block_part()
    c = share(net, doc)
    assert c.status()["view_only"] is None and S.get_model()["view_only"] is None
    S.edit_feature("Boss-Extrude1", {"depth": 9})
    assert len(net.changes("doc1")) == 1


def test_a_fill_keeps_this_users_view_and_takes_the_servers_counters(net):
    doc = three_features()
    doc.next_id, doc.counters = 77, {"Sketch": 5}  # (what the server holds: it is in the content shared)
    doc.display_states = {"Shaded": {"hidden": []}}
    c = share(net, doc)
    doc.rollback, doc.display_state = 2, "Shaded"  # (this user's own view)
    doc.next_id, doc.counters = 1, {"Sketch": 1}  # (stale)
    c._fill(doc)
    assert (doc.rollback, doc.display_state) == (2, "Shaded")
    assert doc.next_id == 77 and doc.counters == {"Sketch": 5}
    assert doc.journal is None  # (the commands that built it are not known for a part that changed under them)


def test_answers_are_written_after_the_lock_is_let_go(net, monkeypatch):
    doc = block_part()
    c = share(net, doc)
    held, real = [], DocStore.write_meta

    def recording(self, **fields):
        held.append(S.lock_held())
        return real(self, **fields)
    monkeypatch.setattr(DocStore, "write_meta", recording)
    S.edit_feature("Boss-Extrude1", {"depth": 25})
    cid = net.changes("doc1")[-1]["change_id"]
    with S.APP.lock:  # (the applier waits: the frame is pumped by this thread, then the lock is let go)
        c.on_frame(accepted(cid, 1))
        held.clear()
    settle(c)
    c.pump()
    assert held and not any(held)
    assert DocStore.read_meta_of(HOST, "doc1")["accepted"] == {cid: 1}


def _hold_first_write(monkeypatch, log):
    """DocStore.write_meta: the first call says it is in, waits for `release`, then both it and later ones are logged
    (by the time they finish) as ("write", fields); close is logged as ("close",)."""
    entered, release, first = threading.Event(), threading.Event(), []
    real, real_close = DocStore.write_meta, DocStore.close

    def write_meta(self, **fields):
        if not first:
            first.append(1)
            entered.set()
            release.wait(10)
        out = real(self, **fields)
        log.append(("write", fields))
        return out

    def close(self):
        log.append(("close",))
        return real_close(self)
    monkeypatch.setattr(DocStore, "write_meta", write_meta)
    monkeypatch.setattr(DocStore, "close", close)
    return entered, release


def test_an_older_answer_write_never_lands_after_a_newer_one(net, monkeypatch):
    doc = block_part()
    c = share(net, doc)
    log: list = []
    entered, release = _hold_first_write(monkeypatch, log)
    S.edit_feature("Boss-Extrude1", {"depth": 25})
    cid = net.changes("doc1")[-1]["change_id"]
    c.on_frame(accepted(cid, 1))  # (the applier writes the answer: held in write_meta)
    assert entered.wait(10)
    watched = "ab" * 16
    t = threading.Thread(target=c.watch_changes, args=([watched],))  # (a command: its newer snapshot is written too)
    t.start()
    time.sleep(0.3)
    release.set()
    t.join(10)
    settle(c)
    meta = DocStore.read_meta_of(HOST, "doc1")
    assert meta["watch"] == [watched] and meta["accepted"] == {cid: 1}


def test_a_flush_never_writes_after_close(net, monkeypatch):
    doc = block_part()
    c = share(net, doc)
    log: list = []
    entered, release = _hold_first_write(monkeypatch, log)
    S.edit_feature("Boss-Extrude1", {"depth": 25})
    c.on_frame(accepted(net.changes("doc1")[-1]["change_id"], 1))
    assert entered.wait(10)
    t = threading.Thread(target=c.close)
    t.start()
    time.sleep(0.3)
    release.set()
    t.join(10)
    time.sleep(0.5)  # (the held write finishes, before or after the close)
    kinds = [e[0] for e in log]
    assert "close" in kinds and "write" in kinds
    assert "write" not in kinds[kinds.index("close"):]  # (the held write finished before the store was closed)
    n = len(log)
    c._answers_dirty = True
    c._flush_answers()  # (after close: no store, nothing written, no one else's store reached)
    assert len(log) == n


class _GateFirstFlush:
    """Wraps a client's `_wmu`: the first thread other than `closer` to take it with a snapshot not yet written (a
    flush between its snapshot and its write) says so and waits for `release` before it takes the lock."""

    def __init__(self, c, closer):
        self.c, self.inner, self.closer = c, c._wmu, closer
        self.entered, self.release, self.done = threading.Event(), threading.Event(), False

    def __enter__(self):
        if (not self.done and threading.current_thread() is not self.closer
                and self.c._wticket > self.c._wdone):
            self.done = True
            self.entered.set()
            self.release.wait(10)
        return self.inner.__enter__()

    def __exit__(self, *exc):
        return self.inner.__exit__(*exc)


def test_answers_a_flush_had_not_written_yet_are_written_by_close(net):
    doc = block_part()
    c = share(net, doc)
    gate = c._wmu = _GateFirstFlush(c, threading.current_thread())
    S.edit_feature("Boss-Extrude1", {"depth": 25})
    cid = net.changes("doc1")[-1]["change_id"]
    c.on_frame(accepted(cid, 1))  # (the applier takes the answers' snapshot, then waits before it writes it)
    assert gate.entered.wait(10)
    c.close()  # (another thread closes: the answers are no longer marked to write)
    gate.release.set()
    time.sleep(0.3)  # (the held flush goes on: the store is gone, it writes nothing)
    assert DocStore.read_meta_of(HOST, "doc1")["accepted"] == {cid: 1}


def test_opening_again_while_the_old_client_closes_waits_for_its_store(net):
    doc = block_part()
    old = share(net, doc)
    entered, release = threading.Event(), threading.Event()
    real = old._snapshot

    def slow_snapshot():
        entered.set()
        release.wait(10)
        return real()
    old._snapshot = slow_snapshot
    t = threading.Thread(target=old.close)  # (the old client closes on another thread: held while it has its store)
    t.start()
    assert entered.wait(10)
    threading.Timer(0.3, release.set).start()
    D.DocClient.open(SERVER, "doc1", META, network=net, timeout=5)  # (waits for the close in progress: its store)
    t.join(10)
    new = D.CLIENTS["doc1"]
    assert new is not old and new.store is not None and new.store_note is None


def test_a_close_on_the_closing_thread_never_waits_for_itself(net):
    doc = block_part()
    c = share(net, doc)
    real, again = c._snapshot, []

    def snapshot_then_close():
        t0 = time.monotonic()
        c.close()  # (the same thread, inside its own close: returns at once)
        again.append(time.monotonic() - t0)
        return real()
    c._snapshot = snapshot_then_close
    c.close()
    assert again and again[0] < 1 and c.store is None


def test_an_open_waits_out_a_read_of_the_closed_store(monkeypatch):
    import types
    from openswx.collab import states as ST
    doc_id = "d" * 32
    kept = DocStore(HOST, doc_id)  # (a closed part's store: a snapshot and nothing else)
    kept.snapshot(D.Engine("u1.clientid1", {"k": 1}, 4).save())
    kept.close()
    entered, release = threading.Event(), threading.Event()
    real = DocStore.load

    def slow_load(self):
        entered.set()
        release.wait(10)
        return real(self)
    monkeypatch.setattr(DocStore, "load", slow_load)
    reader = threading.Thread(target=ST.from_store, args=(HOST, doc_id))
    reader.start()
    assert entered.wait(10)
    stub = types.SimpleNamespace(host=HOST, doc_id=doc_id, NOUN="part", store=None, store_note=None)
    opener = threading.Thread(target=D.DocClient._open_store, args=(stub,))
    opener.start()
    time.sleep(0.3)
    release.set()
    reader.join(10)
    opener.join(10)
    assert stub.store is not None and stub.store_note is None  # (not online only: it got its store)
    stub.store.close()


def test_an_edit_of_a_kept_meta_waits_out_a_read_of_the_store(monkeypatch):
    from openswx.collab import states as ST
    doc_id = "d" * 32
    kept = DocStore(HOST, doc_id)
    kept.snapshot(D.Engine("u1.clientid1", {"k": 1}, 4).save())
    kept.write_meta(held_reason=None)
    kept.close()
    entered, release = threading.Event(), threading.Event()
    real = DocStore.load

    def slow_load(self):
        entered.set()
        release.wait(10)
        return real(self)
    monkeypatch.setattr(DocStore, "load", slow_load)
    reader = threading.Thread(target=ST.from_store, args=(HOST, doc_id))  # (the re-pin thread's short read)
    reader.start()
    assert entered.wait(10)
    threading.Timer(0.3, release.set).start()
    assert DocStore.edit_meta_of(HOST, doc_id, lambda meta: {"watch": ["ab" * 16]}) is True  # (waited its turn)
    reader.join(10)
    assert DocStore.read_meta_of(HOST, doc_id)["watch"] == ["ab" * 16]


@pytest.mark.parametrize("doc_id", ["../doc1", "..\\doc1", "", "a/b", None, 5])
def test_from_open_client_refuses_a_bad_id(doc_id):
    from openswx.collab import states as ST
    assert ST.from_open_client(HOST, doc_id) is None


@pytest.mark.parametrize("exc", [RuntimeError("engine"), ValueError("content"), OSError("blob")])
def test_from_open_client_survives_an_engine_that_raises(monkeypatch, exc):
    import types
    from openswx.collab import states as ST

    def confirmed():
        raise exc
    stub = types.SimpleNamespace(doc_id="d" * 32, mu=threading.RLock(),
                                 engine=types.SimpleNamespace(seq=3, confirmed=confirmed))
    monkeypatch.setattr(ST, "_open_clients", lambda host: [stub])
    assert ST.from_open_client(HOST, "d" * 32) is None
