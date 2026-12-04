"""Tests: Edit Part (in context) on a cloud component (edit_in_context, return_to_assembly, collab_apply_repins), with
the fake REST server and the fake network for the part and the assembly.

The assembly is test_collab_asm_doc's Rig (test_collab_asm_commands' `world`): Base-1 pinned to Base at seq 3,
Bracket-1 and Bracket-2 to Bracket at seq 5. Editing Bracket-1 in context opens the Bracket cloud part (live, its
latest state: seq 5); both brackets follow it. Returning re-pins them to the seq the server gave this user's last part
change made in context, as one assembly change, or, while those changes wait for their answer, leaves a pending re-pin
(kept in the assembly's store meta) that is made once they are accepted.
"""
import pytest

pytest.importorskip("openswx_collab_core")
pytest.importorskip("httpx")
msgpack = pytest.importorskip("msgpack")

from openswx import session as S  # noqa: E402
from openswx.collab import doc as D  # noqa: E402
from openswx.collab import ids, store  # noqa: E402
from collab_fakes import HOST, SERVER, accepted, rejected, remote, settle, welcome, wire  # noqa: E402
from test_collab_asm_commands import FAILS, fetched, open_rig, ref_of, rev_a  # noqa: E402
from test_collab_asm_commands import world  # noqa: E402, F401 (the fixture `w` uses)
from test_collab_asm_doc import ASM, BASE, BRACKET  # noqa: E402
from test_collab_doc import _home  # noqa: E402, F401

PIN5 = {"document": BRACKET, "seq": 5}


@pytest.fixture
def w(world):  # noqa: F811
    return world


def edit_bracket(w, name="Bracket-1"):
    """The Rig open, then `name` edited in context: (assembly, its client, the part's client, edit_in_context's answer)."""
    _, asm, ac = open_rig(w)
    out = S.edit_in_context(component=name)
    return asm, ac, D.CLIENTS[BRACKET], out


def edit_part(pc):
    """One change to the open part (a new sketch): its change id."""
    S.create_sketch("Top")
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
    assert S.APP.context["cloud"] == {"document": BRACKET, "components": ids_, "from_seq": 5, "since": 0}
    assert S.APP.context["part"] == out["editing"] and S.APP.context["assembly"] == asm.name
    assert {c.name: c.link for c in asm.components} == {"Base-1": None, "Bracket-1": out["editing"],
                                                         "Bracket-2": out["editing"]}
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
