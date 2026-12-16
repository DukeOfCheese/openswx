"""Tests: Edit Part (in context) on a cloud component (edit_in_context, return_to_assembly, collab_apply_repins), with
the fake REST server and the fake network for the part and the assembly.

The assembly is test_collab_asm_doc's Rig (test_collab_asm_commands' `world`): Base-1 pinned to Base at seq 3,
Bracket-1 and Bracket-2 to Bracket at seq 5. Editing Bracket-1 in context opens the Bracket cloud part (live, its
latest state: seq 5); both brackets follow it. Returning re-pins them to the seq the server gave this user's last part
change made in context, as one assembly change, or, while those changes wait for their answer, leaves a pending re-pin
(kept in the assembly's store meta) that is made once they are accepted.
"""
import contextlib
import threading

import pytest

pytest.importorskip("openswx_collab_core")
httpx = pytest.importorskip("httpx")
msgpack = pytest.importorskip("msgpack")

from openswx import session as S  # noqa: E402
from openswx.collab import doc as D  # noqa: E402
from openswx.collab import asmdoc as A  # noqa: E402
from openswx.collab import auth, ids, store  # noqa: E402
from collab_fakes import HOST, SERVER, accepted, rejected, remote, settle, welcome, wire  # noqa: E402
from test_collab_asm_commands import FAILS, fetched, open_rig, ref_of, rev_a  # noqa: E402
from test_collab_asm_commands import world  # noqa: E402, F401 (the fixture `w` uses)
from test_collab_asm_doc import ASM, BASE, BRACKET  # noqa: E402
from test_collab_doc import _home  # noqa: E402, F401

PIN5 = {"document": BRACKET, "seq": 5}


@pytest.fixture
def w(world):  # noqa: F811
    D.OWN.clear()  # (this user's changes are counted per document in this process: none yet)
    yield world
    D.OWN.clear()


def repin_now(ac) -> dict:
    """Make the assembly's pending re-pins now, whatever the applier did meanwhile: wait for the thread that fetches
    their states (at most 10 s; the test fails if it is still running), settle the client, then call
    collab_apply_repins unconditionally. Returns its answer; nothing is left pending after it."""
    t = ac._repin_thread
    if t is not None:
        t.join(10)
        assert not t.is_alive(), "the re-pin's state was not fetched in 10 s"
    settle(ac)
    got = S.collab_apply_repins()
    assert ac.repins == []
    return got


def edit_bracket(w, name="Bracket-1"):
    """The Rig open, then `name` edited in context: (assembly, its client, the part's client, edit_in_context's answer)."""
    _, asm, ac = open_rig(w)
    out = S.edit_in_context(component=name)
    return asm, ac, D.CLIENTS[BRACKET], out


def edit_part(pc):
    """One change to the open part (a new sketch): its change id."""
    S.create_sketch("Top")
    return pc.own_changes[-1]


def edit_property(pc, i):
    """One cheap change to the open part (a custom property: no rebuild): its change id."""
    S.set_custom_property("Rev", str(i))
    return pc.own_changes[-1]


def accept(pc, change_id, seq):
    pc.on_frame(accepted(change_id, seq))
    settle(pc)


def asm_changes(w, since=0):
    return w.net.changes(ASM)[since:]


def ref_ops(frame):
    return {(op["path"][1], op["value"]) for op in frame["ops"] if op.get("path", [])[2:] == ["ref", "seq"]}


def pending(asm):
    return {c["name"] for c in asm.summary()["components"] if c["cloud"]["pending_repin"]}


# ----------------------------------------------------------------------------------------------- editing


def test_editing_in_context_opens_the_cloud_part_and_instances_follow_it(w):
    asm, ac, pc, out = edit_bracket(w)
    part = S.APP.documents[out["editing"]]
    assert S.APP.active == out["editing"] and D.client_for(part) is pc and out["component"] == "Bracket-1"
    assert out["view_only"] is None
    ids_ = [asm.component("Bracket-1").id, asm.component("Bracket-2").id]
    assert S.APP.context["cloud"] == {"host": HOST, "assembly": ASM, "component": ids_[0], "document": BRACKET,
                                      "components": ids_, "from_seq": 5, "since": 0}
    assert S.get_model()["in_context"] == {"assembly": asm.name, "component": "Bracket-1"}
    assert {c.name: c.link for c in asm.components} == {"Base-1": None, "Bracket-1": out["editing"],
                                                         "Bracket-2": out["editing"]}
    assert {c.name: c.follows for c in asm.components} == {"Base-1": None, "Bracket-1": part, "Bracket-2": part}
    assert all(c.doc(asm.live_docs) is part for c in asm.components if c.name != "Base-1")
    assert all("link" not in cd for cd in asm.to_dict(cloud=True)["components"])  # (never written)
    assert asm_changes(w) == []
    ac._reload()  # (a remote change shows the assembly again: the instances still follow the open part)
    assert asm.component("Bracket-2").link == out["editing"]
    edit_part(pc)
    assert asm_changes(w) == [] and len(w.net.changes(BRACKET)) == 1


def test_a_subassembly_component_is_refused_as_before(w):
    _, asm, _ = open_rig(w)
    asm.component("Bracket-1").part = {**asm.component("Bracket-1").part, "format": asm.to_dict()["format"]}
    with pytest.raises(FAILS, match="edit a subassembly's parts from the subassembly itself"):
        S.edit_in_context(component="Bracket-1")


# ----------------------------------------------------------------------------------------------- returning


def test_returning_after_accepted_edits_repins_in_one_undoable_change(w):
    asm, ac, pc, _ = edit_bracket(w)
    a, b = edit_part(pc), edit_part(pc)
    accept(pc, a, 6)
    accept(pc, b, 7)
    sent = len(asm_changes(w))
    out = S.return_to_assembly()
    [change] = asm_changes(w, sent)  # (one assembly change)
    assert ref_ops(change) == {(asm.component("Bracket-1").id, 7), (asm.component("Bracket-2").id, 7)}
    assert ref_of(asm, "Bracket-1") == ref_of(asm, "Bracket-2") == {"document": BRACKET, "seq": 7}
    assert ref_of(asm, "Base-1") == {"document": BASE, "seq": 3}
    assert out["repin"] == {"made": ["Bracket-1", "Bracket-2"], "pending": False}
    assert S.APP.context is None and S.APP.active == asm.name
    assert all(c.link is None for c in asm.components) and pending(asm) == set()
    assert ac.cache.has(BRACKET, 7) and not [q for _, q in fetched(w, BRACKET) if "seq=7" in q]  # (the engine's)
    S.undo()
    assert ref_of(asm, "Bracket-1") == ref_of(asm, "Bracket-2") == PIN5


def test_returning_with_no_edits_changes_nothing(w):
    asm, ac, pc, _ = edit_bracket(w)
    out = S.return_to_assembly()
    assert asm_changes(w) == [] and ac.repins == []
    assert out["repin"] is None and S.APP.context is None
    assert ref_of(asm, "Bracket-1") == PIN5 and all(c.link is None for c in asm.components)


def test_a_repin_whose_state_moved_on_fetches_it_without_the_lock(w, monkeypatch):
    asm, ac, pc, _ = edit_bracket(w)
    a = edit_part(pc)
    accept(pc, a, 6)
    pc.on_frame(remote(7, [], command="Nothing"))  # (someone else's change: the engine is past seq 6 now)
    settle(pc)
    w.fake.states[(BRACKET, 6)] = rev_a()
    from openswx.collab import resolve as R
    seen = []
    real = R.resolve

    def watched(*a, **k):
        seen.append(S.lock_held())
        return real(*a, **k)
    monkeypatch.setattr(R, "resolve", watched)
    S.return_to_assembly()
    assert seen and not any(seen)
    assert ref_of(asm, "Bracket-1") == {"document": BRACKET, "seq": 6} and ac.busy == 0
    assert [q for _, q in fetched(w, BRACKET) if "seq=6" in q]
    assert abs(asm.component("Bracket-1").doc().body.volume - 343) < 1e-6  # (the state fetched: a 7 mm box)


# ----------------------------------------------------------------------------------------- pending re-pins


def test_edits_not_yet_accepted_leave_a_pending_repin_made_on_acceptance(w):
    asm, ac, pc, out = edit_bracket(w)
    a = edit_part(pc)
    sent = len(asm_changes(w))
    got = S.return_to_assembly()
    assert got["repin"] == {"made": [], "pending": True}
    assert asm_changes(w, sent) == []
    assert ac.repins == [{"components": [asm.component("Bracket-1").id, asm.component("Bracket-2").id],
                          "document": BRACKET, "from_seq": 5, "waits": [a]}]
    assert store.DocStore.read_meta_of(HOST, ASM)["repins"] == ac.repins  # (kept for a restart)
    assert pending(asm) == {"Bracket-1", "Bracket-2"}
    assert asm.component("Bracket-1").link == out["editing"]  # (still showing the live part)
    waiting = S.collab_apply_repins()
    assert waiting["made"] == [] and waiting["dropped"] == []
    assert waiting["waiting"] == [{"document": BRACKET, "components": ["Bracket-1", "Bracket-2"], "waits": 1}]

    accept(pc, a, 6)
    assert store.DocStore.read_meta_of(HOST, BRACKET)["accepted"] == {a: 6}
    settle(ac)
    [change] = asm_changes(w, sent)
    assert ref_ops(change) == {(asm.component("Bracket-1").id, 6), (asm.component("Bracket-2").id, 6)}
    assert ac.repins == [] and pending(asm) == set() and asm.component("Bracket-1").link is None
    assert store.DocStore.read_meta_of(HOST, ASM).get("repins") in (None, [])
    assert S.collab_apply_repins(document=BRACKET) == {"made": [], "dropped": [], "waiting": []}


def test_a_pending_repin_survives_a_restart(w):
    asm, ac, pc, _ = edit_bracket(w)
    a = edit_part(pc)
    S.return_to_assembly()
    ac.close()  # (the assembly first: the acceptance comes while it is closed)
    S.APP.documents.pop(asm.name)
    accept(pc, a, 6)
    pc.close()
    S.APP.documents.clear()
    S.APP.active = None
    ids._forget()  # (as if openswx had ended)
    ids.set_user("u1", SERVER)
    sent = len(asm_changes(w))
    _, asm, ac = open_rig(w)
    settle(ac)
    [change] = asm_changes(w, sent)  # (made at open, from the part's store meta)
    assert ref_ops(change) == {(asm.component("Bracket-1").id, 6), (asm.component("Bracket-2").id, 6)}
    assert ref_of(asm, "Bracket-2") == {"document": BRACKET, "seq": 6} and ac.repins == []


def test_a_refused_part_edit_drops_the_repin(w):
    asm, ac, pc, _ = edit_bracket(w)
    a = edit_part(pc)
    S.return_to_assembly()
    pc.on_frame(rejected(a, "invalid"))
    settle(pc)
    assert store.DocStore.read_meta_of(HOST, BRACKET)["refused"] == [a]
    settle(ac)
    assert asm_changes(w) == [] and ac.repins == [] and pending(asm) == set()
    assert ref_of(asm, "Bracket-1") == PIN5 and asm.component("Bracket-1").link is None


def test_components_removed_meanwhile_are_dropped(w):
    asm, ac, pc, _ = edit_bracket(w)
    a = edit_part(pc)
    S.return_to_assembly()
    S.delete_component(name="Bracket-2")
    sent = len(asm_changes(w))
    accept(pc, a, 6)
    settle(ac)
    [change] = asm_changes(w, sent)
    assert ref_ops(change) == {(asm.component("Bracket-1").id, 6)}  # (only the one still there)

    # someone re-pins a component away from the pin it was edited at: it is left where they put it
    w.fake.states[(BRACKET, 9)] = rev_a()
    S.edit_in_context(component="Bracket-1")
    b = edit_part(pc)
    S.return_to_assembly()
    peer = remote(5, [{"op": "set", "path": ["components", asm.component("Bracket-1").id, "ref"],
                       "value": {"document": BRACKET, "seq": 9}}], command="collab_update")
    ac.on_frame(peer)
    settle(ac)
    assert ref_of(asm, "Bracket-1") == {"document": BRACKET, "seq": 9}
    sent = len(asm_changes(w))
    accept(pc, b, 7)
    got = S.collab_apply_repins()
    settle(ac)
    assert asm_changes(w, sent) == [] and ac.repins == []
    assert ref_of(asm, "Bracket-1") == {"document": BRACKET, "seq": 9}  # (never moved back)
    assert got["made"] == [] and pending(asm) == set()


def test_edit_in_context_offline_then_return(w):
    asm, ac, pc, _ = edit_bracket(w)
    w.net.drop(BRACKET)
    a = edit_part(pc)
    assert w.net.changes(BRACKET) == []  # (queued)
    S.return_to_assembly()
    assert ac.repins and pending(asm) == {"Bracket-1", "Bracket-2"}
    w.net.connect(BRACKET, welcome(5))  # (back: the engine sends the change again)
    settle(pc)
    assert [m["change_id"] for m in w.net.changes(BRACKET)] == [a]
    sent = len(asm_changes(w))
    accept(pc, a, 6)
    settle(ac)
    [change] = asm_changes(w, sent)
    assert ref_ops(change) == {(asm.component("Bracket-1").id, 6), (asm.component("Bracket-2").id, 6)}


def test_a_viewer_edits_in_context_view_only(w):
    real = w.net.on_attach

    def on_attach(client):
        if client.doc_id == BRACKET:
            w.net.connect(BRACKET, welcome(5, content=wire(w.fake.states[(BRACKET, 5)]), read_only=True))
        else:
            real(client)
    w.net.on_attach = on_attach
    asm, ac, pc, out = edit_bracket(w)
    assert out["view_only"] is not None and out["view_only"]["reason"] == "viewer"
    with pytest.raises(FAILS, match="view only"):
        S.create_sketch("Top")
    assert pc.own_changes == []
    out = S.return_to_assembly()
    assert out["repin"] is None and asm_changes(w) == [] and ac.repins == []


# ------------------------------------------------------------------------------------------------ hostile


@pytest.mark.parametrize("damaged", [
    "nope",
    {"components": ["x"]},
    [1, None, "x", {"components": "x"}, {"components": [1, 2], "document": BRACKET, "from_seq": 5, "waits": ["a"]},
     {"components": ["x"], "document": "../evil", "from_seq": 5, "waits": ["a"]},
     {"components": ["x"], "document": BRACKET, "from_seq": True, "waits": ["a"]},
     {"components": ["x"], "document": BRACKET, "from_seq": -1, "waits": ["a"]},
     {"components": ["x"], "document": BRACKET, "from_seq": 5, "waits": []},
     {"components": ["x"], "document": BRACKET, "from_seq": 5, "waits": [7]},
     {"components": ["x" * 10_000], "document": BRACKET, "from_seq": 5, "waits": ["a"]}],
    [{"components": ["x"], "document": BRACKET, "from_seq": 5, "waits": [f"w{i}"]} for i in range(10_000)],
])
def test_damaged_repins_meta_is_ignored(w, damaged):
    _, asm, ac = open_rig(w)
    ac.close()
    S.APP.documents.clear()
    st = store.DocStore(HOST, ASM)
    st.write_meta(repins=damaged)
    st.close()
    st = store.DocStore(HOST, BRACKET)  # (the part's answers damaged too)
    st.write_meta(accepted={"w1": "six", "w2": True, "w3": -1, 4: 5} if isinstance(damaged, list) else "x",
                  refused={"w5": 1} if isinstance(damaged, list) else [1, None])
    st.close()
    _, asm, ac = open_rig(w)
    settle(ac)
    assert len(ac.repins) <= 100
    if isinstance(damaged, list) and len(damaged) == 10_000:
        assert len(ac.repins) == 100
    else:
        assert ac.repins == []
    assert S.collab_apply_repins()["made"] == []
    assert asm_changes(w) == [] and ref_of(asm, "Bracket-1") == PIN5


# ------------------------------------------------------------------------------------------- fix round 1


def test_six_hundred_edits_are_re_pinned_and_survive_a_restart(w, monkeypatch):
    asm, ac, pc, _ = edit_bracket(w)
    w.net.drop(BRACKET)  # (offline: all 600 wait for the server)
    made = [edit_property(pc, i) for i in range(600)]
    S.return_to_assembly()
    [rp] = ac.repins
    assert rp["waits"] == made[-A.WAITS_KEPT:]  # (the newest: answers come in order)
    assert store.DocStore.read_meta_of(HOST, ASM)["repins"] == ac.repins
    ac.close()
    S.APP.documents.pop(asm.name)
    w.net.connect(BRACKET, welcome(5))  # (back: the engine sends all 600 again)
    settle(pc)
    writes = []
    real = store.DocStore.write_meta

    def counted(self, **fields):
        if self.doc_id == BRACKET and "accepted" in fields:
            writes.append(len(fields["accepted"]))
        return real(self, **fields)
    monkeypatch.setattr(store.DocStore, "write_meta", counted)
    with S.APP.lock:  # (a burst of 600 answers, handled in one pump: the applier thread waits meanwhile)
        for i, cid_ in enumerate(made):
            pc.on_frame(accepted(cid_, 6 + i))
    settle(pc)
    # (one meta write for the batch: the last 500, and the 100 the re-pin waits for, which are older)
    assert len(writes) == 1 and writes[0] == D.ANSWERS_KEPT + A.WAITS_KEPT
    pc.close()
    S.APP.documents.clear()
    S.APP.active = None
    ids._forget()
    ids.set_user("u1", SERVER)
    sent = len(asm_changes(w))
    _, asm, ac = open_rig(w)
    settle(ac)
    [change] = asm_changes(w, sent)
    assert ref_ops(change) == {(asm.component("Bracket-1").id, 605), (asm.component("Bracket-2").id, 605)}
    assert ac.repins == []


def test_a_burst_of_answers_writes_the_meta_once_per_pump(w, monkeypatch):
    asm, ac, pc, _ = edit_bracket(w)
    w.net.drop(BRACKET)
    made = [edit_part(pc) for _ in range(5)]
    w.net.connect(BRACKET, welcome(5))
    settle(pc)
    writes = []
    real = store.DocStore.write_meta

    def counted(self, **fields):
        if self.doc_id == BRACKET and "accepted" in fields:
            writes.append(dict(fields["accepted"]))
        return real(self, **fields)
    monkeypatch.setattr(store.DocStore, "write_meta", counted)
    with S.APP.lock:  # (all five arrive before a pump: the applier thread waits meanwhile)
        for i, cid_ in enumerate(made):
            pc.on_frame(accepted(cid_, 6 + i))
    settle(pc)
    assert writes == [{c: 6 + i for i, c in enumerate(made)}]
    settle(pc)
    assert len(writes) == 1  # (nothing new: nothing written)


def test_the_part_closed_and_opened_again_while_in_context_still_counts(w):
    w.fake.states.update({(BRACKET, 6): rev_a(), (BRACKET, 7): rev_a()})
    asm, ac, pc, out = edit_bracket(w)
    a = edit_part(pc)
    with S.APP.lock:  # (closed here, not by the applier: a late close would take the socket of the part opened again)
        S.close_document(name=out["editing"])  # (an implicit return: a re-pin waits for a)
        pc.close()
    S.activate_document(name=asm.name)
    S.edit_in_context(component="Bracket-1")  # (opened again: a new client, the same pin)
    pc2 = D.CLIENTS[BRACKET]
    assert pc2 is not pc and pc2.own_changes[-1] == a
    sent_again(w, pc2, a)
    b = edit_part(pc2)
    with S.APP.lock:  # (the applier would make the first re-pin (seq 6) before this return otherwise)
        accept(pc2, a, 6)
        accept(pc2, b, 7)
        out = S.return_to_assembly()  # (merged into the pending one: one re-pin, to the last edit's seq)
    assert out["repin"] == {"made": ["Bracket-1", "Bracket-2"], "pending": False}
    assert ref_of(asm, "Bracket-1") == {"document": BRACKET, "seq": 7} and ac.repins == []


def test_a_too_old_answer_drops_the_repin(w):
    asm, ac, pc, _ = edit_bracket(w)
    a = edit_part(pc)
    S.return_to_assembly()
    pc.on_frame(rejected(a, "too_old"))
    settle(pc)
    assert a in store.DocStore.read_meta_of(HOST, BRACKET)["refused"]  # (_refused handles too_old)
    settle(ac)
    assert ac.repins == [] and asm_changes(w) == [] and ref_of(asm, "Bracket-1") == PIN5


def test_opening_the_part_lets_go_of_the_command_lock(w, monkeypatch):
    seen = []
    real = w.fake.handler

    def handler(request):
        if request.url.path == f"/api/documents/{BRACKET}":
            seen.append(S.lock_held())
        return real(request)
    mock = httpx.MockTransport(handler)
    monkeypatch.setattr(auth, "shared", lambda u=None, tok=None: contextlib.nullcontext(
        httpx.Client(base_url=u or SERVER, transport=mock)))
    edit_bracket(w)
    assert seen == [False]


def test_the_pump_waits_for_the_assembly_to_be_shown(w):
    asm, ac, pc, _ = edit_bracket(w)
    a = edit_part(pc)
    S.return_to_assembly()
    ac.close()
    S.APP.documents.pop(asm.name)
    accept(pc, a, 6)
    sent = len(asm_changes(w))
    doc = D.DocClient.open(SERVER, ASM, {"name": "Rig", "kind": "assembly", "project_id": "p1", "role": "editor"},
                           network=w.net, timeout=5)
    c = D.client_for(doc)
    assert c.repins and c._repins_due
    c.pump()  # (not in APP.documents yet: nothing is made, and the re-pin stays due)
    assert c._repins_due and c.repins and asm_changes(w, sent) == []
    S.APP.documents["Rig"] = doc
    settle(c)
    assert c.repins == [] and len(asm_changes(w, sent)) == 1


@pytest.mark.parametrize("answers, waits, verdict", [
    (({"y": 7}, [], {"x": "y"}), ["x"], ("accepted", 7, 0)),  # (made again as y, y accepted)
    (({}, [], {"x": "y"}), ["x"], ("waiting", None, 1)),  # (made again as y, y not answered: still one)
    (({}, [], {"x": ""}), ["x"], ("accepted", None, 0)),  # (rolled back, nothing left to make again: no state)
    (({"x": 5}, ["y"], {}), ["x", "y"], ("refused", None, 0)),
    (({}, [], {"x": "y", "y": "x"}), ["x"], ("waiting", None, 1)),  # (a loop in hostile meta: bounded)
])
def test_judge_follows_changes_made_again(answers, waits, verdict):
    rp = {"components": ["c"], "document": BRACKET, "from_seq": 5, "waits": waits}
    assert A.judge(rp, answers) == verdict
    assert rp["waits"] == waits  # (judge leaves it as it is)


# ------------------------------------------------------------------------------------------- fix round 2


def test_six_hundred_edits_accepted_as_they_are_made_are_re_pinned(w):
    asm, ac, pc, _ = edit_bracket(w)
    for i in range(600):  # (online: each answered at once; the part keeps the last 500 answers)
        accept(pc, edit_property(pc, i), 6 + i)
    sent = len(asm_changes(w))
    out = S.return_to_assembly()
    assert out["repin"] == {"made": ["Bracket-1", "Bracket-2"], "pending": False}
    [change] = asm_changes(w, sent)
    assert ref_ops(change) == {(asm.component("Bracket-1").id, 605), (asm.component("Bracket-2").id, 605)}
    assert ac.repins == []


def test_six_hundred_edits_accepted_as_they_are_made_survive_a_restart(w):
    asm, ac, pc, _ = edit_bracket(w)
    made = []
    for i in range(599):
        made.append(edit_property(pc, i))
        accept(pc, made[-1], 6 + i)
    w.net.drop(BRACKET)
    last = edit_property(pc, 599)  # (the last one waits for the server)
    S.return_to_assembly()
    assert ac.repins == [{"components": [asm.component("Bracket-1").id, asm.component("Bracket-2").id],
                          "document": BRACKET, "from_seq": 5, "waits": [last], "seq": 604}]
    ac.close()
    S.APP.documents.pop(asm.name)
    w.net.connect(BRACKET, welcome(604))
    settle(pc)
    accept(pc, last, 605)
    pc.close()
    S.APP.documents.clear()
    S.APP.active = None
    ids._forget()
    ids.set_user("u1", SERVER)
    sent = len(asm_changes(w))
    _, asm, ac = open_rig(w)
    settle(ac)
    [change] = asm_changes(w, sent)
    assert ref_ops(change) == {(asm.component("Bracket-1").id, 605), (asm.component("Bracket-2").id, 605)}


def test_answers_older_than_the_part_keeps_count_as_answered():
    rp = {"components": ["c"], "document": BRACKET, "from_seq": 5, "waits": ["old1", "old2", "x", "y"]}
    assert A.fold(rp, ({"x": 8}, [], {})) and rp == {**rp, "waits": ["y"], "seq": 8}  # (old1, old2 answered before x)
    again = {"components": ["c"], "document": BRACKET, "from_seq": 5, "waits": ["a", "b"]}
    A.fold(again, ({"b": 9}, [], {"a": "a2"}))  # (a made again as a2: after b, so still waited for)
    assert again["waits"] == ["a2"] and again["seq"] == 9


def test_closing_the_part_tells_the_open_assembly(w):
    asm, ac, pc, _ = edit_bracket(w)
    a = edit_part(pc)
    S.return_to_assembly()
    ac.cache.put(BRACKET, 6, w.fake.states[(BRACKET, 5)], {})  # (the state is here: nothing to fetch)
    with pc.mu:
        pc._answered(accepted={a: 6})  # (an answer recorded after the last pump)
    sent = len(asm_changes(w))
    pc.close()
    assert store.DocStore.read_meta_of(HOST, BRACKET)["accepted"] == {a: 6}
    settle(ac)
    [change] = asm_changes(w, sent)
    assert ref_ops(change) == {(asm.component("Bracket-1").id, 6), (asm.component("Bracket-2").id, 6)}
    assert ac.repins == []


# ------------------------------------------------------------------------------------------- fix round 3


@pytest.mark.parametrize("a2_answer, verdict", [("accepted", ("accepted", 9, 0)), ("refused", ("refused", None, 0))])
def test_a_change_made_again_is_waited_for_across_folds(a2_answer, verdict):
    rp = {"components": ["c"], "document": BRACKET, "from_seq": 5, "waits": ["A", "B", "C"]}
    A.fold(rp, ({"B": 6}, [], {"A": "A2"}))  # (A taken by name_taken, sent again as A2; B accepted)
    assert rp["waits"] == ["C", "A2"]  # (A2 was sent after C)
    stored = A.read_repins([rp])  # (kept in the store's meta between the folds)
    assert stored == [rp]
    rp = stored[0]
    A.fold(rp, ({"C": 7}, [], {}))  # (C accepted: A2 is still waited for, never taken as answered)
    assert rp["waits"] == ["A2"] and A.judge(rp, ({}, [], {})) == ("waiting", None, 1)
    last = ({"A2": 9}, [], {}) if a2_answer == "accepted" else ({}, ["A2"], {})
    assert A.judge(rp, last) == verdict
    A.fold(rp, last)
    assert rp["waits"] == [] and A.judge(rp, ({}, [], {})) == verdict


def test_answers_queued_for_an_assembly_that_does_not_pump_are_only_those_waited_for(w):
    _, ac, pc, _ = edit_bracket(w)
    w.net.drop(BRACKET)
    a, b = edit_part(pc), edit_part(pc)
    S.return_to_assembly()
    with S.APP.lock:  # (as many batches, while the assembly is not pumped: the applier thread waits)
        ac.part_answered(BRACKET, ({a: 6}, [], {b: "b2"}))  # (b made again as b2)
        for i in range(3 * D.ANSWERS_KEPT):
            ac.part_answered(BRACKET, ({f"x{i}": 10 + i}, [f"r{i}"], {f"o{i}": f"n{i}"}))
        ac.part_answered(BRACKET, ({"b2": 9}, [], {}))
        [(doc_id, (acc, ref, rep))] = ac._answers_in.items()
    assert doc_id == BRACKET and acc == {a: 6, "b2": 9} and ref == [] and rep == {b: "b2"}  # (bounded by the waits)


# ------------------------------------------------------------------------------------------- fix round 4


def burst_after_return(w, close_assembly):
    """50 edits made in context offline, return (a re-pin waiting on all 50), then 600 more edits of the part, still
    offline; on reconnect one batch answers all 650 in send order (the waits first). (assembly, its client, the part's
    client, how many assembly changes were sent before the answers came: the applier thread may make the re-pin
    before the caller looks.)"""
    asm, ac, pc, _ = edit_bracket(w)
    w.net.drop(BRACKET)
    waits = [edit_property(pc, i) for i in range(50)]
    S.return_to_assembly()
    [rp] = ac.repins
    assert rp["waits"] == waits
    S.activate_document(name=pc.doc.name)  # (the part again, outside any context)
    later = [edit_property(pc, 50 + i) for i in range(600)]
    w.fake.states[(BRACKET, 55)] = w.fake.states[(BRACKET, 5)]  # (the state the last wait made)
    if close_assembly:
        ac.close()
        S.APP.documents.pop(asm.name)
    else:
        ac.cache.put(BRACKET, 55, w.fake.states[(BRACKET, 5)], {})  # (here already: nothing to fetch)
    w.net.connect(BRACKET, welcome(5))  # (back: the engine sends all 650 again)
    settle(pc)
    sent = len(asm_changes(w))
    with S.APP.lock:  # (one batch: the applier thread waits meanwhile)
        for i, cid_ in enumerate(waits + later):
            pc.on_frame(accepted(cid_, 6 + i))
    settle(pc)
    return asm, ac, pc, sent


def test_a_burst_that_starts_with_the_waits_re_pins_the_open_assembly(w):
    asm, ac, pc, sent = burst_after_return(w, close_assembly=False)
    settle(ac)
    [change] = asm_changes(w, sent)
    assert ref_ops(change) == {(asm.component("Bracket-1").id, 55), (asm.component("Bracket-2").id, 55)}
    assert ac.repins == [] and pending(asm) == set()
    assert pc.watch == {} and len(pc.answers[0]) == D.ANSWERS_KEPT  # (no longer waited for: back to the window)
    pc.close()
    meta = store.DocStore.read_meta_of(HOST, BRACKET)
    assert "watch" not in meta and len(meta["accepted"]) == D.ANSWERS_KEPT


def test_a_burst_that_starts_with_the_waits_re_pins_after_a_restart(w):
    _, _, pc, _ = burst_after_return(w, close_assembly=True)  # (the assembly closed while the answers come)
    pc.close()
    S.APP.documents.clear()
    S.APP.active = None
    ids._forget()
    ids.set_user("u1", SERVER)
    sent = len(asm_changes(w))
    _, asm, ac = open_rig(w)
    settle(ac)
    repin_now(ac)  # (the state is fetched off the lock first: the applier makes it once it is here)
    [change] = asm_changes(w, sent)
    assert ref_ops(change) == {(asm.component("Bracket-1").id, 55), (asm.component("Bracket-2").id, 55)}
    assert ac.repins == []


def test_a_burst_with_the_assembly_closed_re_pins_when_it_opens_again(w):
    _, _, pc, _ = burst_after_return(w, close_assembly=True)  # (the part stays open: its answers, not its meta)
    sent = len(asm_changes(w))
    _, asm, ac = open_rig(w)
    settle(ac)
    # (the applier made the pin on its own: nothing was left for the command)
    assert repin_now(ac) == {"made": [], "dropped": [], "waiting": []}
    [change] = asm_changes(w, sent)
    assert ref_ops(change) == {(asm.component("Bracket-1").id, 55), (asm.component("Bracket-2").id, 55)}


def test_answers_a_re_pin_waits_for_are_kept_past_the_window():
    meta = {"watch": ["w1", "w2"], "accepted": {"w1": 6, **{f"x{i}": 7 + i for i in range(800)}},
            "refused": ["w2", *(f"r{i}" for i in range(800))], "replaced": {f"o{i}": f"n{i}" for i in range(800)}}
    acc, ref, rep = D.read_answers(meta)
    assert acc["w1"] == 6 and len(acc) == D.ANSWERS_KEPT + 1 and "x799" in acc and "x0" not in acc
    assert "w2" in ref and len(ref) == D.ANSWERS_KEPT + 1
    assert len(rep) == D.ANSWERS_KEPT


@pytest.mark.parametrize("watch", [
    "w1", {"w1": 1}, [1, None, "", "x" * 500, ["w1"]], [f"w{i}" for i in range(3 * D.WATCH_KEPT)],
])
def test_damaged_watch_meta_is_ignored(watch):
    got = D.read_watch({"watch": watch})
    assert isinstance(got, list) and len(got) <= D.WATCH_KEPT and all(D._change_id(x) for x in got)
    D.read_answers({"watch": watch, "accepted": {"w1": 6}})  # (no exception)


# ------------------------------------------------------------------------- final review: the session by document


def sent_again(w, pc, change_id):
    """Wait until the part opened again has sent its queued change `change_id` again (after its welcome)."""
    import time
    deadline = time.monotonic() + 5
    while [m["change_id"] for m in w.net.changes(BRACKET)].count(change_id) < 2:
        assert time.monotonic() < deadline, "the queued change was not sent again"
        settle(pc)
        time.sleep(0.01)


def rename_tab(old, new):
    """A document's tab renamed in place, as a rename in the drive does (files/cloud.py)."""
    doc = S.APP.documents[old]
    items = [(new if k == old else k, v) for k, v in S.APP.documents.items()]
    S.APP.documents.clear()
    S.APP.documents.update(items)
    doc.name = new
    if S.APP.active == old:
        S.APP.active = new


def local_part(name):
    """A local part with a body under the tab name `name`."""
    from openswx.core.document import PartDocument
    d = PartDocument(name)
    d.load_dict(rev_a())
    S.APP.documents[name] = d
    return d


def test_closing_the_part_tab_returns_to_the_assembly(w):
    w.fake.states[(BRACKET, 6)] = rev_a()  # (the state the edit made, on the server: fetched if not read here)
    asm, ac, pc, out = edit_bracket(w)
    a = edit_part(pc)
    accept(pc, a, 6)
    sent = len(asm_changes(w))
    S.close_document(name=out["editing"])
    assert S.APP.context is None  # (an implicit return)
    assert all(c.link is None and c.follows is None for c in asm.components)
    settle(pc)
    settle(ac)
    repin_now(ac)  # (the state is fetched off the lock first: the applier makes it once it is here)
    [change] = asm_changes(w, sent)
    assert ref_ops(change) == {(asm.component("Bracket-1").id, 6), (asm.component("Bracket-2").id, 6)}
    assert ac.repins == []


def test_closing_the_part_tab_with_edits_unanswered_leaves_a_pending_re_pin(w):
    w.fake.states[(BRACKET, 6)] = rev_a()
    asm, ac, pc, out = edit_bracket(w)
    a = edit_part(pc)
    with S.APP.lock:  # (closed here, not by the applier: a late close would take the socket of the part opened again)
        S.close_document(name=out["editing"])
        assert S.APP.context is None
        assert ac.repins == [{"components": [asm.component("Bracket-1").id, asm.component("Bracket-2").id],
                              "document": BRACKET, "from_seq": 5, "waits": [a]}]
        pc.close()
    assert store.DocStore.read_meta_of(HOST, ASM)["repins"] == ac.repins
    # a local document under the part's old tab name: the cloud components never follow it, even with a stale link
    local = local_part(out["editing"])
    S.activate_document(name=asm.name)
    ac.follow()
    asm.component("Bracket-1").link = out["editing"]
    assert all(c.doc(asm.live_docs) is not local for c in asm.components)
    asm.component("Bracket-1").link = None
    S.close_document(name=out["editing"])
    S.collab_open(document_id=BRACKET)  # (opened again: its queued edit goes, and is accepted)
    pc2 = D.CLIENTS[BRACKET]
    sent_again(w, pc2, a)
    sent = len(asm_changes(w))
    accept(pc2, a, 6)
    settle(ac)
    repin_now(ac)
    [change] = asm_changes(w, sent)
    assert ref_ops(change) == {(asm.component("Bracket-1").id, 6), (asm.component("Bracket-2").id, 6)}


def test_return_reads_the_part_s_edits_when_its_client_is_gone(w):
    asm, ac, pc, out = edit_bracket(w)
    a = edit_part(pc)
    accept(pc, a, 6)
    sent = len(asm_changes(w))
    with S.APP.lock:  # (the applier would end the session on its own meanwhile: the same re-pin, later)
        pc.close()  # (stopped syncing without its tab closing: collab_disable, a sign-out)
        S.APP.active = asm.name
        got = S.return_to_assembly()
    assert got["repin"] == {"made": ["Bracket-1", "Bracket-2"], "pending": False}
    assert S.APP.context is None and ac.repins == []
    [change] = asm_changes(w, sent)
    assert ref_ops(change) == {(asm.component("Bracket-1").id, 6), (asm.component("Bracket-2").id, 6)}


def test_renaming_the_assembly_and_the_part_keeps_the_session(w):
    asm, ac, pc, out = edit_bracket(w)
    a = edit_part(pc)
    accept(pc, a, 6)
    rename_tab(asm.name, "Rig (renamed)")
    rename_tab(out["editing"], "Bracket (renamed)")
    assert S.get_model()["in_context"] == {"assembly": "Rig (renamed)", "component": "Bracket-1"}
    assert asm.component("Bracket-2").doc(asm.live_docs) is pc.doc  # (still following the part itself)
    sent = len(asm_changes(w))
    got = S.return_to_assembly()
    assert got["repin"] == {"made": ["Bracket-1", "Bracket-2"], "pending": False}
    assert S.APP.active == "Rig (renamed)" and S.APP.context is None
    [change] = asm_changes(w, sent)
    assert ref_ops(change) == {(asm.component("Bracket-1").id, 6), (asm.component("Bracket-2").id, 6)}


def test_starting_another_edit_in_context_returns_from_the_first(w):
    w.fake.states[(BRACKET, 6)] = rev_a()
    asm, ac, pc, out = edit_bracket(w)
    a = edit_part(pc)
    accept(pc, a, 6)
    S.activate_document(name=asm.name)
    sent = len(asm_changes(w))
    S.edit_in_context(component="Base-1")  # (another part: the first session ends as a return)
    assert S.APP.context["cloud"]["document"] == BASE
    settle(ac)
    repin_now(ac)
    [change] = asm_changes(w, sent)
    assert ref_ops(change) == {(asm.component("Bracket-1").id, 6), (asm.component("Bracket-2").id, 6)}


def test_a_re_pin_whose_state_is_gone_is_dropped_and_said(w):
    asm, ac, pc, _ = edit_bracket(w)
    a = edit_part(pc)
    accept(pc, a, 6)
    pc.on_frame(remote(7, [], command="Nothing"))  # (the engine is past seq 6: the state must be fetched)
    settle(pc)
    assert (BRACKET, 6) not in w.fake.states  # (the server answers 404 for it: deleted, or access lost)
    got = S.return_to_assembly()
    assert got["repin"] == {"made": [], "pending": False}
    assert ac.repins == [] and pending(asm) == set()
    assert any(n["kind"] == "repin" and "Bracket-1" in n["text"] for n in ac.notices)
    assert S.collab_apply_repins() == {"made": [], "dropped": [], "waiting": []}
    assert ref_of(asm, "Bracket-1") == PIN5


def test_a_pending_re_pin_whose_state_is_gone_is_dropped_by_collab_apply_repins(w):
    asm, ac, pc, _ = edit_bracket(w)
    a = edit_part(pc)
    accept(pc, a, 6)
    pc.on_frame(remote(7, [], command="Nothing"))
    settle(pc)
    with S.APP.lock:  # (kept pending as if the state could not be had yet: the applier must not take it first)
        ac.repins = [{"components": [asm.component("Bracket-1").id, asm.component("Bracket-2").id],
                      "document": BRACKET, "from_seq": 5, "waits": [], "seq": 6}]
        S.APP.context = None
        S.APP.active = asm.name
        got = S.collab_apply_repins()
    assert got["dropped"] == [{"document": BRACKET, "components": ["Bracket-1", "Bracket-2"], "why": "no_access"}]
    assert ac.repins == [] and ref_of(asm, "Bracket-1") == PIN5


def test_two_re_pins_whose_states_are_gone_each_name_their_components(w):
    asm, ac, pc, _ = edit_bracket(w)
    a = edit_part(pc)
    accept(pc, a, 6)
    pc.on_frame(remote(7, [], command="Nothing"))
    settle(pc)
    with S.APP.lock:  # (two entries dropped in one call: the second must still be named)
        ac.repins = [{"components": [asm.component("Bracket-1").id], "document": BRACKET, "from_seq": 5,
                      "waits": [], "seq": 6},
                     {"components": [asm.component("Bracket-2").id], "document": BRACKET, "from_seq": 5,
                      "waits": [], "seq": 6}]
        S.APP.context = None
        S.APP.active = asm.name
        got = S.collab_apply_repins()
    assert got["dropped"] == [{"document": BRACKET, "components": ["Bracket-1"], "why": "no_access"},
                              {"document": BRACKET, "components": ["Bracket-2"], "why": "no_access"}]


def test_a_missing_blob_re_send_with_nothing_left_is_not_a_refusal():
    rp = {"components": ["c"], "document": BRACKET, "from_seq": 5, "waits": ["x", "y"]}
    assert A.judge(rp, ({"y": 7}, [], {"x": ""})) == ("accepted", 7, 0)
    assert A.fold(rp, ({"y": 7}, [], {"x": ""})) and not rp.get("refused") and rp["seq"] == 7


# ------------------------------------------------------------------------------- re-pins of closed things


def repin_notices(pc):
    return [n["text"] for n in pc.notices if n["kind"] == "repin"]


def test_collab_disable_of_a_part_with_a_pending_re_pin_stops_its_components_following(w):
    asm, ac, pc, out = edit_bracket(w)
    edit_part(pc)
    S.return_to_assembly()  # (edits unanswered: a pending re-pin, the components still show the open part)
    S.activate_document(name=pc.doc.name)
    ids_ = [asm.component("Bracket-1").id, asm.component("Bracket-2").id]
    assert ac.repins[0]["components"] == ids_
    assert all(asm.component(n).link == out["editing"] for n in ("Bracket-1", "Bracket-2"))
    before = asm.summary()["volume_mm3"]
    S.collab_disable()
    assert all(c.link is None and c.follows is None for c in asm.components)  # (at once, not on the next pump)
    S.create_sketch("Top")  # (a local edit of the part now)
    assert asm.summary()["volume_mm3"] == before


def test_a_part_tab_closed_stops_its_components_following_after_one_pump(w):
    asm, ac, pc, out = edit_bracket(w)
    edit_part(pc)
    S.return_to_assembly()
    assert asm.component("Bracket-1").link == out["editing"]
    t = threading.Thread(target=pc.close)  # (another thread, which holds no lock of the assembly's)
    t.start()
    t.join()
    settle(ac)
    assert all(c.link is None and c.follows is None for c in asm.components)


def close_the_assembly_then_the_part(w):
    """Edit in context, close the assembly's tab and client, then the part's tab (which ends the session)."""
    asm, ac, pc, out = edit_bracket(w)
    a = edit_part(pc)
    ac.close()
    S.APP.documents.pop(asm.name)
    S.close_document(name=out["editing"])
    assert S.APP.context is None
    return asm, pc, a


def test_edit_in_context_ended_with_the_assembly_closed_re_pins_when_it_opens_again(w):
    w.fake.states[(BRACKET, 6)] = rev_a()
    asm, pc, a = close_the_assembly_then_the_part(w)
    ids_ = [asm.component("Bracket-1").id, asm.component("Bracket-2").id]
    [rp] = store.DocStore.read_meta_of(HOST, ASM)["repins"]
    assert rp == {"components": ids_, "document": BRACKET, "from_seq": 5, "waits": [a]}
    assert repin_notices(pc) == [f"Your edits of {pc.cloud_name} made in the context of {asm.name} will be re-pinned "
                                 f"there when {asm.name} opens again."]
    pc.close()  # (the part's tab is gone: the edit is still queued in its store, and watched for)
    assert a in store.DocStore.read_meta_of(HOST, BRACKET)["watch"]
    S.APP.documents.clear()
    S.APP.active = None
    _, asm, ac = open_rig(w)
    settle(ac)
    assert [rp["waits"] for rp in ac.repins] == [[a]]  # (the assembly opened again: it waits for the answer)
    S.collab_open(document_id=BRACKET)  # (its queued edit goes, and is accepted)
    pc2 = D.CLIENTS[BRACKET]
    sent_again(w, pc2, a)
    sent = len(asm_changes(w))
    accept(pc2, a, 6)
    settle(ac)
    [change] = asm_changes(w, sent)  # (one change, made by the applier: the state was fetched or is here)
    assert ref_ops(change) == {(asm.component("Bracket-1").id, 6), (asm.component("Bracket-2").id, 6)}
    assert ac.repins == []


def test_the_re_pin_cannot_be_written_while_the_assembly_store_is_in_use(w):
    asm, ac, pc, out = edit_bracket(w)
    edit_part(pc)
    ac.close()
    S.APP.documents.pop(asm.name)
    with store.DocStore(HOST, ASM):  # (the assembly open in another window)
        S.close_document(name=out["editing"])
        assert S.APP.context is None
    assert any("were not re-pinned" in t for t in repin_notices(pc))
    assert not any("will be re-pinned" in t for t in repin_notices(pc))
    assert not (store.DocStore.read_meta_of(HOST, ASM) or {}).get("repins")


def test_a_closed_part_s_watched_ids_go_when_no_re_pin_waits(w):
    asm, ac, pc, _ = edit_bracket(w)
    a = edit_part(pc)
    S.return_to_assembly()
    assert a in pc.watch
    ac.cache.put(BRACKET, 6, w.fake.states[(BRACKET, 5)], {})  # (the state is here: nothing to fetch)
    with S.APP.lock:  # (the applier waits: the part is gone when the re-pin is made)
        with pc.mu:
            pc._answered(accepted={a: 6})
        pc.close()
    assert a in store.DocStore.read_meta_of(HOST, BRACKET)["watch"]
    settle(ac)
    assert ac.repins == []
    assert a not in (store.DocStore.read_meta_of(HOST, BRACKET).get("watch") or [])


@pytest.mark.parametrize("damaged", ["x", [1, None], [{"junk": i} for i in range(200)], {"repins": 1}])
def test_add_repin_to_store_survives_damaged_meta(w, damaged):
    _, asm, ac = open_rig(w)
    ac.close()
    S.APP.documents.clear()
    with store.DocStore(HOST, ASM) as st:
        st.write_meta(repins=damaged)
    rp = {"components": ["c1"], "document": BRACKET, "from_seq": 5, "waits": ["a" * 32]}
    assert A.add_repin_to_store(HOST, ASM, rp) is True
    assert store.DocStore.read_meta_of(HOST, ASM)["repins"] == [rp]


def test_add_repin_to_store_merges_with_a_kept_re_pin(w):
    _, asm, ac = open_rig(w)
    ac.close()
    S.APP.documents.clear()
    r1 = {"components": ["c1"], "document": BRACKET, "from_seq": 5, "waits": ["a" * 32]}
    r2 = {"components": ["c2"], "document": BRACKET, "from_seq": 5, "waits": ["b" * 32]}
    with store.DocStore(HOST, ASM) as st:
        st.write_meta(repins=[r1])
    assert A.add_repin_to_store(HOST, ASM, r2) is True
    assert store.DocStore.read_meta_of(HOST, ASM)["repins"] == [
        {"components": ["c1", "c2"], "document": BRACKET, "from_seq": 5, "waits": ["a" * 32, "b" * 32]}]


def test_add_repin_to_store_gives_up_without_a_usable_store(w):
    rp = {"components": ["c1"], "document": BRACKET, "from_seq": 5, "waits": ["a" * 32]}
    assert A.add_repin_to_store(HOST, "never-kept", rp) is False  # (no store folder)
    _, asm, ac = open_rig(w)
    ac.close()
    S.APP.documents.clear()
    (ids.folder() / "docs" / store._safe_host(HOST) / ASM / "meta.json").write_text("[]", encoding="utf-8")
    assert A.add_repin_to_store(HOST, ASM, rp) is False  # (meta not an object)
    assert A.add_repin_to_store(HOST, "../evil", rp) is False
    assert A.add_repin_to_store(HOST, ASM, {"components": "x", "document": BRACKET, "from_seq": 5,
                                            "waits": ["a" * 32]}) is False  # (not a re-pin)
    assert A.add_repin_to_store(HOST, ASM, {"document": BRACKET}) is False


def test_a_closed_part_is_never_loaded_under_the_lock(w, monkeypatch):
    from openswx.collab import states as ST
    asm, ac, pc, out = edit_bracket(w)
    a = edit_part(pc)
    with S.APP.lock:  # (the applier must not make the re-pin first)
        S.return_to_assembly()  # (a pending re-pin: a is not answered)
    assert len(ac.repins) == 1
    held, real, release = [], ST.from_store, threading.Event()

    def recording(host, doc_id):
        held.append(S.lock_held())
        release.wait(10)  # (the store read takes a while: make_repins returns before it ends)
        return real(host, doc_id)
    monkeypatch.setattr(ST, "from_store", recording)
    try:
        with S.APP.lock:
            accept(pc, a, 6)  # (answered in the part's store; its state at seq 6 is nowhere else)
            pc.close()  # (closed: only its store has the state)
            ac.make_repins(fetch=False)  # (the cache lacks it: a thread gets it from the store)
            assert not any(held)
            assert ref_of(asm, "Bracket-1") == PIN5  # (not made without its state)
    finally:
        release.set()
    t = ac._repin_thread
    assert t is not None
    t.join(10)
    assert held and not any(held)  # (loaded, off the lock)
    settle(ac)  # (the applier makes it, under the lock)
    assert ref_of(asm, "Bracket-1") == {"document": BRACKET, "seq": 6} and ac.repins == []


def test_a_closed_parts_state_loaded_at_once_is_made_by_the_caller(w, monkeypatch):
    """The thread may load the state before make_repins looks at the cache again (as on a slow runner): the caller
    makes the re-pin then, under the lock it holds; the store is still read off the lock."""
    from openswx.collab import states as ST
    asm, ac, pc, out = edit_bracket(w)
    a = edit_part(pc)
    with S.APP.lock:
        S.return_to_assembly()
    held, real, later = [], ST.from_store, ac._fetch_later

    def recording(host, doc_id):
        held.append(S.lock_held())
        return real(host, doc_id)

    def at_once(keys):
        later(keys)
        if ac._repin_thread is not None:
            ac._repin_thread.join(10)  # (done before the caller goes on)
    monkeypatch.setattr(ST, "from_store", recording)
    monkeypatch.setattr(ac, "_fetch_later", at_once)
    with S.APP.lock:
        accept(pc, a, 6)
        pc.close()
        got = ac.make_repins(fetch=False)
        assert held == [False]  # (loaded by the thread, off the lock)
        assert [m["seq"] for m in got["made"]] == [6]
        assert ref_of(asm, "Bracket-1") == {"document": BRACKET, "seq": 6} and ac.repins == []
    settle(ac)
    assert ref_of(asm, "Bracket-1") == {"document": BRACKET, "seq": 6} and ac.repins == []


def test_add_repin_to_store_waits_for_the_assembly_closing_on_another_thread(w):
    _, asm, ac = open_rig(w)
    entered, release = threading.Event(), threading.Event()
    real = ac._snapshot

    def slow_snapshot():
        entered.set()
        release.wait(10)
        return real()
    ac._snapshot = slow_snapshot
    t = threading.Thread(target=ac.close)  # (closing: its store not let go yet)
    t.start()
    assert entered.wait(10)
    threading.Timer(0.3, release.set).start()
    rp = {"components": ["c1"], "document": BRACKET, "from_seq": 5, "waits": ["a" * 32]}
    assert A.add_repin_to_store(HOST, ASM, rp) is True  # (waited for the close, then took the store)
    t.join(10)
    assert store.DocStore.read_meta_of(HOST, ASM)["repins"] == [rp]
