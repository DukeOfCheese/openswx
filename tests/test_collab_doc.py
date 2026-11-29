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

SERVER = "http://collab.test:8787"
HOST = ids.host_of(SERVER)
OTHER = "u2.zyxwvuts99"
META = {"name": "Block", "project_id": "p1", "role": "editor"}


# ----------------------------------------------------------------------------------------- the fake network


class FakeNet:
    def __init__(self):
        self.clients: dict[str, D.DocClient] = {}
        self.sent: dict[str, list[dict]] = {}
        self.up: set[str] = set()
        self.reconnects = 0
        self.on_attach = None  # (a function of the client: a server answering at once)
        self.answer = None  # (a function of a sent message: the server's reply frame, or None)

    def attach(self, client):
        self.clients[client.doc_id] = client
        if self.on_attach is not None:
            self.on_attach(client)

    def detach(self, doc_id):
        self.clients.pop(doc_id, None)
        self.up.discard(doc_id)

    def send(self, doc_id, frame):
        if doc_id in self.up:  # (a closed socket sends nothing: the engine resends after the welcome)
            m = msgpack.unpackb(frame)
            self.sent.setdefault(doc_id, []).append(m)
            reply = self.answer(m) if self.answer else None
            if reply is not None:
                self.clients[doc_id].on_frame(reply)

    def online(self, doc_id):
        return doc_id in self.up

    def reconnect(self, doc_id):
        self.reconnects += 1

    # what the test does as the server
    def connect(self, doc_id, frame):
        c = self.clients[doc_id]
        hello = msgpack.unpackb(c.hello("tok3n", "openswx-test"))
        assert hello["t"] == "hello"
        self.up.add(doc_id)
        c.on_frame(frame)
        return hello

    def drop(self, doc_id):
        self.up.discard(doc_id)
        self.clients[doc_id].on_disconnected()

    def changes(self, doc_id):
        return [m for m in self.sent.get(doc_id, []) if m["t"] == "change"]


def me() -> str:
    return f"u1.{ids.installation(SERVER).client_id}"


def peer(client_id, name):
    return {"client_id": client_id, "user_id": client_id.split(".")[0], "name": name, "colour": "#3366ff"}


def welcome(seq, content=None, changes=None, read_only=False):
    m = {"t": "welcome", "seq": seq, "project_id": "p1", "role": "viewer" if read_only else "editor",
         "read_only": read_only, "you": peer(me(), "Me"), "peers": [peer(OTHER, "Ada")], "locks": [],
         "broken": {}}
    if content is not None:
        m["content"] = content
    if changes is not None:
        m["changes"] = changes
    return msgpack.packb(m)


def accepted(change_id, seq):
    return msgpack.packb({"t": "change.accepted", "change_id": change_id, "seq": seq})


def rejected(change_id, code, conflicts=(), message="no"):
    return msgpack.packb({"t": "change.rejected", "change_id": change_id, "code": code, "message": message,
                          "conflicts": list(conflicts)})


def remote(seq, ops, command="Edit", change_id=None):
    return msgpack.packb({"t": "change", "seq": seq, "client_id": OTHER, "author": "u2", "author_name": "Ada",
                          "change_id": change_id or f"other-{seq}", "ops": ops, "command": command})


def _pos(i: int) -> str:
    digits = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
    n, out = i + 1, ""
    while n:
        n, r = divmod(n, 62)
        out = digits[r] + out
    return out.rjust(3, "0") + "V"


def wire(v):
    """A value in its wire form: keyed lists (maps with distinct string ids) as {"$list": [[pos, item]]}."""
    if isinstance(v, dict):
        return {k: wire(x) for k, x in v.items()}
    if isinstance(v, list):
        if v and all(isinstance(x, dict) and isinstance(x.get("id"), str) for x in v) and \
                len({x["id"] for x in v}) == len(v):
            return {"$list": [[_pos(i), wire(x)] for i, x in enumerate(v)]}
        return [wire(x) for x in v]
    return v


def settle(c):
    for _ in range(200):
        if not c.pump():
            return
    raise AssertionError("the client kept finding work")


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
    assert st["read_only"] and st["held"] == 1 and st["summary"] == "Read only: 1 changes held"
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
