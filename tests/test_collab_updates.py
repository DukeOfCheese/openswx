"""Tests: the update check of cloud assemblies (openswx/collab/updates.py) and the review and update commands
(collab_updates, collab_update), against the fake REST server and the fake network.

The assembly is test_collab_asm_doc's Rig (test_collab_asm_commands' `world`): Base-1 pinned to Base at seq 3,
Bracket-1 and Bracket-2 to Bracket at seq 5 (a 5 mm box). Bracket's seq 6 is a 7 mm box, named "Rev B" where a test
says so; its seq 7 is an empty part (no faces at all).
"""
import copy
import time

import pytest

pytest.importorskip("openswx_collab_core")
httpx = pytest.importorskip("httpx")
msgpack = pytest.importorskip("msgpack")

from openswx import session as S  # noqa: E402
from openswx.collab import asmdoc as A  # noqa: E402
from openswx.collab import doc as D  # noqa: E402
from openswx.collab import store  # noqa: E402
from openswx.collab import updates  # noqa: E402
from openswx.core.document import PartDocument  # noqa: E402
from collab_fakes import HOST, remote, settle, welcome  # noqa: E402
from test_collab_asm_commands import FAILS, OUTER, assembly_of, open_rig, rev_a  # noqa: E402
from test_collab_asm_commands import world  # noqa: E402, F401 (the fixture `w` uses)
from test_collab_asm_doc import ASM, BASE, BRACKET, part_states  # noqa: E402
from test_collab_doc import _home  # noqa: E402, F401

REFS = f"/api/documents/{ASM}/references"
REV_B = {"id": "v" * 32, "name": "Rev B", "seq": 6}


@pytest.fixture
def w(world):  # noqa: F811 - test_collab_asm_commands' world: the fake server and network with the Rig on them
    return world


@pytest.fixture(autouse=True)
def _settled():
    yield
    updates.CHECKER.settle()


def row(asm, name, doc, pinned, head, kind="part", latest=None, versions=(), deleted=False, title=None):
    """A `/references` row as the server sends it, for component `name` of `asm`."""
    return {"component": asm.component(name).id,
            "document": {"id": doc, "name": title or name.split("-")[0], "project_id": "p1", "kind": kind,
                         "accessible": True, "deleted": deleted},
            "pinned": {"seq": pinned, "versions": list(versions)}, "head_seq": head, "latest_version": latest,
            "update_available": bool(latest and latest["seq"] > pinned), "newer_edits": head > pinned,
            "changes_since_pinned": max(0, ((latest or {}).get("seq") or head) - pinned)}


def bracket_moved_on(w, asm, head=6, latest=None):
    """Bracket's seq 6 (a 7 mm box) and seq 7 (an empty part) on the server; both Bracket rows say it moved on."""
    w.fake.docs[BRACKET]["seq"] = head
    w.fake.states[(BRACKET, 6)] = rev_a()
    w.fake.states[(BRACKET, 7)] = D.plain(PartDocument("Bracket").to_dict())
    w.fake.references[ASM] = [row(asm, "Base-1", BASE, 3, 3),
                                  *(row(asm, n, BRACKET, 5, head, latest=latest) for n in ("Bracket-1", "Bracket-2"))]


def checked(c):
    updates.CHECKER.settle()
    updates.check(c)


def opened(w):
    out = open_rig(w)
    assert updates.CHECKER.settle()
    return out


# ------------------------------------------------------------------------------------------------- checking


def test_check_runs_on_open_after_a_welcome_and_on_reference_update(w):
    _, asm, c = opened(w)
    assert w.fake.count("GET", REFS) == 1  # (on open: after the welcome)
    w.net.drop(ASM)
    w.net.connect(ASM, welcome(4))  # (a reconnect)
    settle(c)
    assert updates.CHECKER.settle()
    assert w.fake.count("GET", REFS) == 2
    c.on_frame(msgpack.packb({"t": "reference.update", "document": BRACKET,
                              "components": [asm.component("Bracket-1").id]}))
    assert updates.CHECKER.settle()
    assert w.fake.count("GET", REFS) == 3
    assert c.references is not None and c.references["rows"] == []


def test_the_checker_checks_every_few_minutes_and_stops_at_close(w, monkeypatch):
    monkeypatch.setattr(updates, "CHECK_EVERY", 0.05)
    _, asm, c = opened(w)
    end = time.monotonic() + 10
    while w.fake.count("GET", REFS) < 3 and time.monotonic() < end:
        time.sleep(0.02)
    assert w.fake.count("GET", REFS) >= 3
    c.close()
    n = w.fake.count("GET", REFS)
    time.sleep(0.3)
    assert w.fake.count("GET", REFS) == n  # (never checked after close)
    end = time.monotonic() + 5
    while updates.CHECKER._thread is not None and time.monotonic() < end:
        time.sleep(0.02)
    assert updates.CHECKER._thread is None  # (no assembly left: the thread ended)


def test_markers_and_banner_count_documents_not_components(w):
    _, asm, c = opened(w)
    S.insert_component(document_id=BRACKET, seq=5)  # (Bracket-3: a third instance at the same pin)
    S.insert_component(document_id=BRACKET, seq=2)  # (Bracket-4: one this user cannot open, as the server says)
    hidden = {"component": asm.component("Bracket-4").id, "document": {"id": BRACKET, "accessible": False},
              "pinned": {"seq": 2}, "newer_edits": True, "update_available": True}  # (hostile flags: never counted)
    w.fake.references[ASM] = [row(asm, "Base-1", BASE, 3, 4, latest={"id": "1" * 32, "name": "Rev C", "seq": 4}),
                                  *(row(asm, n, BRACKET, 5, 8) for n in ("Bracket-1", "Bracket-2", "Bracket-3")),
                                  hidden]
    checked(c)
    summary = asm.summary()
    assert summary["cloud_updates"] == {"text": "2 parts have newer changes", "as_of": None, "review": True}
    cloud = {x["name"]: x["cloud"] for x in summary["components"]}
    assert cloud["Base-1"] == {"document": BASE, "seq": 3, "version": None, "placeholder": None, "deleted": False,
                               "update": "version", "pending_repin": False}
    assert [cloud[n]["update"] for n in ("Bracket-1", "Bracket-2", "Bracket-3", "Bracket-4")] == [
        "edits", "edits", "edits", None]
    got = {e["document"]: e for e in updates.newer(c)}
    assert set(got) == {BASE, BRACKET}
    assert got[BRACKET]["components"] == ["Bracket-1", "Bracket-2", "Bracket-3"]
    assert got[BRACKET]["update"] == "edits" and got[BRACKET]["head_seq"] == 8 and got[BRACKET]["changes"] == 3
    assert got[BASE]["update"] == "version" and got[BASE]["latest_version"]["name"] == "Rev C"

    w.fake.references[ASM] = [row(asm, "Bracket-1", BRACKET, 5, 8)]
    checked(c)
    assert asm.summary()["cloud_updates"]["text"] == "1 part has newer changes"
    w.fake.references[ASM] = []
    checked(c)
    assert asm.summary()["cloud_updates"] is None


def test_a_viewer_sees_the_banner_without_review(w):
    _, asm, c = opened(w)
    bracket_moved_on(w, asm)
    checked(c)
    c.role = "viewer"
    assert asm.summary()["cloud_updates"] == {"text": "1 part has newer changes", "as_of": None, "review": False}


def test_a_newer_part_two_levels_down_refuses_update_and_review_and_the_banner_has_no_review(w):
    """View only for any reason, not only for a viewer: here a part of a newer format inside a subassembly."""
    from openswx.exchange import migrate
    sub, leaf = "5" * 32, "6" * 32
    w.fake.doc("p1", "Sub", kind="assembly", doc_id=sub)
    w.fake.doc("p1", "Leaf", doc_id=leaf)
    newer = part_states()[(BASE, 3)]
    newer["version"] = migrate.CURRENT["openswx-part"] + 1
    w.fake.states[(leaf, 1)] = newer
    w.fake.states[(sub, 1)] = assembly_of((leaf, 1))
    rig = w.fake.states[(ASM, 4)]
    rig["components"].append({"id": "t.sub", "name": "Sub-1", "x": [0.0, 0.0, 0.0, 0.0, 50.0, 0.0], "fixed": False,
                              "ref": {"document": sub, "seq": 1}})
    _, asm, c = opened(w)
    assert c.view_only()["reason"] == "newer_parts" and c.role == "editor"
    bracket_moved_on(w, asm)
    checked(c)
    assert asm.summary()["cloud_updates"] == {"text": "1 part has newer changes", "as_of": None, "review": False}
    words = S.VIEW_ONLY_WORDS["newer_parts"]
    for call in (lambda: S.collab_update(components=["Bracket-1"]), S.collab_updates):
        with pytest.raises(FAILS, match=words):
            call()
    assert w.net.changes(ASM) == [] and asm.component("Bracket-1").ref["seq"] == 5


def test_offline_shows_the_last_check_as_of_its_time(w):
    _, asm, c = opened(w)
    bracket_moved_on(w, asm)
    checked(c)
    when = c.references["time"]
    c.close()
    S.APP.documents.clear()
    S.APP.active = None
    w.fake.down = True  # (a restart, offline)
    S.collab_open(document_id=ASM)
    asm, c = S.APP.asm, D.CLIENTS[ASM]
    assert updates.CHECKER.settle()
    assert c.references["time"] == when
    assert asm.summary()["cloud_updates"] == {"text": "1 part has newer changes", "as_of": when, "review": False}
    updates.check(c)  # (offline: the last check stays)
    assert c.references["time"] == when


def test_a_deleted_document_this_user_could_open_is_kept_and_marked(w):
    _, asm, c = opened(w)
    w.fake.references[ASM] = [row(asm, "Base-1", BASE, 3, 3, deleted=True)]
    checked(c)
    assert c.deleted == {BASE}
    settle(c)  # (shown again by the applier)
    assert asm.component("Base-1").deleted is True and asm.summary()["components"][0]["cloud"]["deleted"] is True


# --------------------------------------------------------------------------------------------------- review


def _face(asm, comp, axis, value):
    body = asm._local_body(asm.component(comp))
    i = next(i for i, f in enumerate(body.faces()) if f.geom_type.name == "PLANE"
             and abs(getattr(f.center(), axis) - value) < 1e-9 and abs(f.normal_at().Y) > 0.5)
    return f"{comp}/Face{i}"


def test_review_lists_mates_that_would_fail(w):
    _, asm, c = opened(w)
    out = S.add_mate(type="coincident", entity1=_face(asm, "Bracket-1", "Y", 5.0),
                     entity2=_face(asm, "Bracket-2", "Y", 0.0))  # (a face of each bracket)
    face_mate = out["mate"]
    assert face_mate not in asm.status["failing"]
    bracket_moved_on(w, asm, head=7, latest=REV_B)  # (seq 7 has no faces; Rev B, seq 6, is a box)
    w.fake.references[ASM][0] = row(asm, "Base-1", BASE, 3, 4)
    w.fake.states[(BASE, 4)] = part_states()[(BASE, 3)]
    w.fake.history[BRACKET] = [{"seq": 6, "author_name": "Ada", "time": 10.0},
                                   {"seq": 7, "author_name": "Sam", "time": 20.0}]
    checked(c)
    got = S.collab_updates()
    docs = {d["document"]: d for d in got["documents"]}
    assert got["as_of"] == c.references["time"]
    b = docs[BRACKET]
    assert b["targets"] == [{"seq": 7, "label": "latest", "cannot": None},
                            {"seq": 6, "label": "Rev B", "cannot": None}]
    assert face_mate in b["failing"]["7"] and b["failing"]["6"] == []
    assert b["authors"] == ["Sam", "Ada"] and b["last_time"] == 20.0
    assert b["cannot"] is None and b["nested_updates"] is None
    assert docs[BASE]["failing"] == {"4": []}  # (✓ all mates still resolve)
    assert ("history", f"after=5&before=8") in [(p.split("/")[-1], "&".join(
        x for x in q.split("&") if not x.startswith("limit"))) for m, p, q in w.fake.requests]
    assert asm.component("Bracket-1").ref == {"document": BRACKET, "seq": 5}  # (nothing changed)
    only = S.collab_updates(components=["Base-1"])
    assert [d["document"] for d in only["documents"]] == [BASE]
    with pytest.raises(FAILS, match="no component 'Nope'"):
        S.collab_updates(components=["Nope"])


def test_review_says_a_newer_subassembly_that_uses_this_one_cannot_be_used(w):
    w.fake.doc("p1", "Outer", kind="assembly", doc_id=OUTER)
    w.fake.docs[OUTER]["seq"] = 3
    w.fake.states[(OUTER, 2)] = assembly_of((BASE, 3))
    w.fake.states[(OUTER, 3)] = assembly_of((BASE, 3), (ASM, 4))  # (its latest uses the Rig)
    _, asm, c = opened(w)
    name = S.insert_component(document_id=OUTER, seq=2)["component"]
    w.fake.references[ASM] = [row(asm, name, OUTER, 2, 3, kind="assembly", title="Outer")]
    w.fake.references[OUTER] = [{"component": "u2.zyxwvuts99.1", "document": {
        "id": BASE, "name": "Base", "project_id": "p1", "kind": "part", "accessible": True, "deleted": False},
        "pinned": {"seq": 3, "versions": []}, "head_seq": 9, "latest_version": None, "update_available": False,
        "newer_edits": True, "changes_since_pinned": 6}]
    checked(c)
    [d] = S.collab_updates()["documents"]
    assert d["cannot"] == "latest uses this assembly: cannot update"
    assert d["failing"] == {} and d["nested_updates"] == 1 and d["kind"] == "assembly"
    assert w.fake.count("GET", f"/api/documents/{OUTER}/references") == 1
    with pytest.raises(FAILS, match="latest uses this assembly: cannot update"):
        S.collab_update(components=[name])
    assert asm.component(name).ref == {"document": OUTER, "seq": 2}


# --------------------------------------------------------------------------------------------------- update


def test_update_moves_every_instance_at_that_pin_in_one_change_and_undoes(w):
    _, asm, c = opened(w)
    bracket_moved_on(w, asm)
    checked(c)
    sent = len(w.net.changes(ASM))
    out = S.collab_update(components=["Bracket-1"])
    assert out["updated"] == ["Bracket-1", "Bracket-2"]
    assert asm.component("Bracket-1").ref == asm.component("Bracket-2").ref == {"document": BRACKET, "seq": 6}
    assert asm.component("Base-1").ref == {"document": BASE, "seq": 3}
    assert abs(asm.component("Bracket-2").doc().body.volume - 343) < 1e-6  # (the 7 mm box)
    [change] = w.net.changes(ASM)[sent:]  # (one change)
    assert change["command"] == "collab_update"
    assert {(op["path"][1], op["value"]) for op in change["ops"] if op["path"][2:] == ["ref", "seq"]} == {
        (asm.component("Bracket-1").id, 6), (asm.component("Bracket-2").id, 6)}
    assert out["assembly"]["cloud_updates"] is None  # (the stale rows no longer count)
    assert updates.marks(c) == {}
    S.undo()
    assert asm.component("Bracket-1").ref == asm.component("Bracket-2").ref == {"document": BRACKET, "seq": 5}
    assert abs(asm.component("Bracket-1").doc().body.volume - 125) < 1e-6  # (the 5 mm box again)
    assert asm.summary()["cloud_updates"]["text"] == "1 part has newer changes"


def test_undo_of_an_update_offline_needs_no_network(w):
    _, asm, c = opened(w)
    bracket_moved_on(w, asm)
    checked(c)
    S.collab_update()  # (every component with newer changes)
    w.fake.down = True
    w.net.drop(ASM)
    before = len(w.fake.requests)
    S.undo()
    assert asm.component("Bracket-1").ref == {"document": BRACKET, "seq": 5}
    assert abs(asm.component("Bracket-1").doc().body.volume - 125) < 1e-6  # (from the state cache)
    assert w.fake.requests[before:] == []


def test_update_offline_is_refused(w):
    _, asm, c = opened(w)
    bracket_moved_on(w, asm)
    checked(c)
    w.net.drop(ASM)
    with pytest.raises(FAILS, match="updating needs the collaboration server"):
        S.collab_update()
    assert asm.component("Bracket-1").ref == {"document": BRACKET, "seq": 5}


def test_update_to_the_latest_version_sets_its_name(w):
    _, asm, c = opened(w)
    bracket_moved_on(w, asm, head=6, latest=REV_B)  # (the latest state is Rev B)
    checked(c)
    S.collab_update(components=["Bracket-2"])
    assert asm.component("Bracket-1").ref == {"document": BRACKET, "seq": 6, "version": "Rev B"}
    S.undo()
    bracket_moved_on(w, asm, head=7, latest=REV_B)  # (edited since Rev B)
    checked(c)
    S.collab_update(target="version")
    assert asm.component("Bracket-2").ref == {"document": BRACKET, "seq": 6, "version": "Rev B"}
    S.undo()
    S.collab_update(target=7)
    assert asm.component("Bracket-2").ref == {"document": BRACKET, "seq": 7}
    for bad in (True, -1, 99, "newest"):
        with pytest.raises(FAILS):
            S.collab_update(target=bad)


def test_update_and_review_inside_a_batch_are_refused(w):
    _, asm, c = opened(w)
    bracket_moved_on(w, asm)
    checked(c)
    before = len(w.fake.requests)
    for name in ("collab_update", "collab_updates"):
        with pytest.raises(FAILS, match="cannot run inside a batch"):
            S.batch([{"name": name, "args": {}}])
    assert w.fake.requests[before:] == []


# -------------------------------------------------------------------------------------------------- hostile


def test_malformed_references_rows_are_dropped(w):
    _, asm, c = opened(w)
    good = row(asm, "Bracket-1", BRACKET, 5, 6)

    def bad(**kw):
        r = copy.deepcopy(good)
        for k, v in kw.items():
            if "." in k:
                a, b = k.split(".")
                r[a][b] = v
            else:
                r[k] = v
        return r
    w.fake.references[ASM] = [
        "row", 7, None, [good],
        bad(component="u9.nobody.1"), bad(component=None),
        bad(**{"pinned.seq": "5"}), bad(**{"pinned.seq": True}), bad(head_seq=True), bad(head_seq=-1),
        bad(head_seq=6.0), bad(**{"document.kind": "drawing"}), bad(**{"document.kind": None}),
        bad(**{"document.id": "../x"}), bad(**{"document.name": "x" * 201}), bad(**{"document.accessible": "yes"}),
        bad(newer_edits="true"), bad(latest_version={"id": "v", "name": "Rev", "seq": "6"}),
        bad(**{"pinned.versions": [1]}), bad(changes_since_pinned=None), bad(document=[]),
        {**good, "extra": "kept out"},
    ]
    checked(c)
    rows = c.references["rows"]
    assert len(rows) == 1 and "extra" not in rows[0] and rows[0]["component"] == asm.component("Bracket-1").id
    for answer in ({"rows": []}, "nope", None):
        w.fake.references[ASM] = answer
        checked(c)
        assert c.references["rows"] == []
    assert updates.newer(c) == [] and asm.summary()["cloud_updates"] is None


def test_references_never_fetched_under_the_lock(w, monkeypatch):
    _, asm, c = opened(w)
    seen = []
    real = updates.get_for

    def get_for(client):
        inner = real(client)

        def get(doc_id):
            seen.append(S.lock_held())
            return inner(doc_id)
        return get
    monkeypatch.setattr(updates, "get_for", get_for)
    before = len(w.fake.requests)
    with S.APP.lock:
        with pytest.raises(RuntimeError, match="network call under the command lock"):
            updates.check(c)
        with pytest.raises(RuntimeError, match="network call under the command lock"):
            updates.http_get(c)(ASM)
    assert w.fake.requests[before:] == []
    updates.poke(c)  # (on the checker's thread)
    assert updates.CHECKER.settle()
    assert seen == [False] and w.fake.count("GET", REFS) == 2


# ------------------------------------------------------------------------------------------ fix round 1


def _during_fetch(monkeypatch, doc, seq, action):
    """Run `action()` once, while the command lock is let go, when the state (doc, seq) is fetched."""
    real = A.fetch_for
    done = []

    def fetch_for(server, cache):
        inner = real(server, cache)

        def fetch(d, s):
            if (d, s) == (doc, seq) and not done:
                done.append(True)
                action()
            return inner(d, s)
        return fetch
    monkeypatch.setattr(A, "fetch_for", fetch_for)


def _remote_meanwhile(asm, c, seen):
    bid = asm.component("Base-1").id

    def action():
        c.on_frame(remote(5, [{"op": "set", "path": ["components", bid, "fixed"], "value": False}]))
        seen["left"] = c.pump(wait=5)  # (the command is in flight: the frame waits)
        seen["fixed"] = asm.component("Base-1").fixed
    return action


def test_a_remote_frame_during_the_review_waits_for_it(w, monkeypatch):
    _, asm, c = opened(w)
    bracket_moved_on(w, asm)
    checked(c)
    seen = {}
    _during_fetch(monkeypatch, BRACKET, 6, _remote_meanwhile(asm, c, seen))
    got = S.collab_updates()
    assert seen == {"left": True, "fixed": True}
    assert got["documents"][0]["failing"] == {"6": []} and c.busy == 0
    settle(c)
    assert asm.component("Base-1").fixed is False  # (applied after the command)


def test_a_remote_frame_during_the_update_waits_for_it(w, monkeypatch):
    _, asm, c = opened(w)
    bracket_moved_on(w, asm)
    checked(c)
    seen = {}
    _during_fetch(monkeypatch, BRACKET, 6, _remote_meanwhile(asm, c, seen))
    sent = len(w.net.changes(ASM))
    S.collab_update()
    assert seen == {"left": True, "fixed": True} and c.busy == 0
    [change] = w.net.changes(ASM)[sent:]
    assert all("fixed" not in (op.get("path") or []) for op in change["ops"])  # (the remote change is not in it)
    settle(c)
    assert asm.component("Base-1").fixed is False and asm.component("Bracket-1").ref["seq"] == 6


def test_the_busy_count_is_taken_back_when_the_command_fails(w):
    _, asm, c = opened(w)
    bracket_moved_on(w, asm)
    checked(c)
    w.fake.down = True  # (the fetch fails)
    for name in ("collab_update", "collab_updates"):
        try:
            getattr(S, name)()
        except FAILS:
            pass
        assert c.busy == 0


def _two_pins(w, asm, c):
    """Bracket at seq 5 (Bracket-1, Bracket-2) and seq 8 (Bracket-3); its head is 9 and Rev B (seq 6) its latest
    named version."""
    for s in (6, 7, 8, 9):
        w.fake.states[(BRACKET, s)] = rev_a()
    S.insert_component(document_id=BRACKET, seq=8)
    w.fake.docs[BRACKET]["seq"] = 9
    w.fake.references[ASM] = [*(row(asm, n, BRACKET, 5, 9, latest=REV_B) for n in ("Bracket-1", "Bracket-2")),
                              row(asm, "Bracket-3", BRACKET, 8, 9, latest=REV_B)]
    checked(c)
    assert updates.newer(c)[0]["components"] == ["Bracket-1", "Bracket-2", "Bracket-3"]


def _seqs(asm):
    return [asm.component(n).ref.get("seq") for n in ("Bracket-1", "Bracket-2", "Bracket-3")]


def test_an_update_never_moves_a_component_back(w):
    _, asm, c = opened(w)
    _two_pins(w, asm, c)
    out = S.collab_update(target="version")
    assert out["updated"] == ["Bracket-1", "Bracket-2"] and _seqs(asm) == [6, 6, 8]
    assert asm.component("Bracket-1").ref["version"] == "Rev B"
    S.undo()
    assert _seqs(asm) == [5, 5, 8]
    S.collab_update(target=7)
    assert _seqs(asm) == [7, 7, 8]
    S.undo()
    S.collab_update(target="latest")
    assert _seqs(asm) == [9, 9, 9]
    S.undo()
    for target, comps in ((4, None), (5, None), (8, ["Bracket-3"]), ("version", ["Bracket-3"])):
        with pytest.raises(FAILS, match="an update never moves a component back"):
            S.collab_update(components=comps, target=target)
    assert _seqs(asm) == [5, 5, 8]


def test_cannot_is_said_for_every_target(w):
    w.fake.doc("p1", "Outer", kind="assembly", doc_id=OUTER)
    w.fake.docs[OUTER]["seq"] = 4
    w.fake.states[(OUTER, 2)] = assembly_of((BASE, 3))
    w.fake.states[(OUTER, 3)] = assembly_of((BASE, 3), (ASM, 4))  # (Rev O uses the Rig)
    w.fake.states[(OUTER, 4)] = assembly_of((BASE, 3))  # (the latest does not)
    _, asm, c = opened(w)
    name = S.insert_component(document_id=OUTER, seq=2)["component"]
    w.fake.references[ASM] = [row(asm, name, OUTER, 2, 4, kind="assembly", title="Outer",
                                  latest={"id": "2" * 32, "name": "Rev O", "seq": 3})]
    checked(c)
    [d] = S.collab_updates()["documents"]
    assert d["targets"] == [{"seq": 4, "label": "latest", "cannot": None},
                            {"seq": 3, "label": "Rev O", "cannot": "latest uses this assembly: cannot update"}]
    assert d["cannot"] is None and set(d["failing"]) == {"4"}
    with pytest.raises(FAILS, match="cannot update"):
        S.collab_update(target="version")


def test_a_target_that_cannot_be_tried_says_so(w, monkeypatch):
    _, asm, c = opened(w)
    bracket_moved_on(w, asm)
    checked(c)

    def boom(*a, **k):
        raise ValueError("no solve")
    monkeypatch.setattr(updates, "_would_fail", boom)
    [d] = S.collab_updates()["documents"]
    assert d["failing"] == {} and d["targets"][0]["error"] == "could not be tried: ValueError: no solve"


HOSTILE_HISTORY = [7, "x", None, {"author_name": 5, "time": "now"}, {"author": {"name": "Bo"}, "time": float("nan")},
                   {"author_name": "x" * 500, "time": float("inf")}, {"author_name": "Ann", "time": True},
                   {"author_name": "Ann" + chr(0), "time": 3.0}, {"author_name": "Cy", "time": 2.0},
                   {"author": "u9"}]


@pytest.mark.parametrize("answer, authors, last", [
    (None, [], None), ("nope", [], None), ({"rows": []}, [], None), (HOSTILE_HISTORY, ["Bo", "Ann", "Cy"], 3.0)])  # (a bad name: its time still counts)
def test_hostile_history_answers(w, monkeypatch, answer, authors, last):
    _, asm, c = opened(w)
    bracket_moved_on(w, asm)
    checked(c)
    monkeypatch.setattr(updates, "_json", lambda client, path, params=None: answer)
    assert updates._history(c, updates.newer(c)[0]) == (authors, last)


def test_hostile_nested_answers(w, monkeypatch):
    _, asm, c = opened(w)
    bracket_moved_on(w, asm)
    checked(c)
    e = updates.newer(c)[0]
    good = {"component": "x", "document": {"id": BASE, "name": "Base", "project_id": "p1", "kind": "part",
                                            "accessible": True, "deleted": False},
            "pinned": {"seq": 1, "versions": []}, "head_seq": 2, "latest_version": None, "update_available": False,
            "newer_edits": True, "changes_since_pinned": 1}
    hidden = {"component": "y", "document": {"id": BRACKET, "accessible": False}, "pinned": {"seq": 1},
              "newer_edits": True}
    dead = {**good, "document": {**good["document"], "deleted": True}}
    quiet = {**good, "newer_edits": False, "document": {**good["document"], "id": BRACKET}}
    for answer, n in ((None, None), ("x", None), ({"a": 1}, None), ([], 0),
                      ([good, good, dead, hidden, {**good, "head_seq": "2"}, 5, None, quiet], 1)):
        monkeypatch.setattr(updates, "_json", lambda client, path, params=None, a=answer: a)
        assert updates._nested(c, e) == n


def test_reference_update_checks_are_coalesced(w):
    _, asm, c = opened(w)
    n = w.fake.count("GET", REFS)
    for _ in range(5):
        c.on_frame(msgpack.packb({"t": "reference.update", "document": BRACKET, "components": []}))
    assert updates.CHECKER.settle()
    assert w.fake.count("GET", REFS) == n + 1  # (one check, at the end of the gap)


def test_the_store_keeps_only_the_rows_that_show_something(w):
    _, asm, c = opened(w)
    w.fake.references[ASM] = [row(asm, "Base-1", BASE, 3, 3),  # (nothing new)
                              row(asm, "Bracket-1", BRACKET, 5, 6),
                              {"component": asm.component("Bracket-2").id,
                               "document": {"id": BRACKET, "accessible": False}, "pinned": {"seq": 5}}]
    checked(c)
    assert len(c.references["rows"]) == 3
    kept = store.DocStore.read_meta(c.store)["references"]
    assert [r["component"] for r in kept["rows"]] == [asm.component("Bracket-1").id]
    assert kept["time"] == c.references["time"] and HOST


def test_a_pattern_instance_shows_its_seed_pin_and_marker(w):
    _, asm, c = opened(w)
    S.component_pattern(["Bracket-1"], "linear", 2, spacing=40, direction=[0, 1, 0])
    inst = next(x for x in asm.components if x.derived)
    bracket_moved_on(w, asm)
    checked(c)
    cloud = {x["name"]: x["cloud"] for x in asm.summary()["components"]}
    assert cloud[inst.name]["document"] == BRACKET and cloud[inst.name]["seq"] == 5
    assert cloud[inst.name]["update"] == "edits"


def test_review_tries_exactly_the_pins_an_update_would_move(w, monkeypatch):
    _, asm, c = opened(w)
    _two_pins(w, asm, c)  # (pins 5 and 8; Rev B at 6, head 9)
    tried = {}
    real = updates._would_fail

    def spy(client, asm_, cont, doc_id, comps, pins, seq, known):
        tried[seq] = (set(pins), set(comps))
        return real(client, asm_, cont, doc_id, comps, pins, seq, known)
    monkeypatch.setattr(updates, "_would_fail", spy)
    [d] = S.collab_updates()["documents"]
    assert [t["seq"] for t in d["targets"]] == [9, 6]
    assert tried[6] == ({(BRACKET, 5)}, {"Bracket-1", "Bracket-2"})  # (the seq-8 group stays for Rev B)
    assert tried[9] == ({(BRACKET, 5), (BRACKET, 8)}, {"Bracket-1", "Bracket-2", "Bracket-3"})
    S.collab_update(target="version")
    assert _seqs(asm) == [6, 6, 8]  # (what the review tried)


def test_a_pin_moved_since_the_last_check_is_checked_again(w):
    """The rows of a check are for the pins of that moment: after an update the server reports the new pin with
    nothing newer, so an undo of the update (or a remote re-pin) asks again, and the banner comes back."""
    _, asm, c = opened(w)
    bracket_moved_on(w, asm)
    checked(c)
    S.collab_update(components=["Bracket-1"])
    w.fake.references[ASM] = [row(asm, "Base-1", BASE, 3, 3),  # (what the server says now: pinned at its latest)
                              *(row(asm, n, BRACKET, 6, 6) for n in ("Bracket-1", "Bracket-2"))]
    checked(c)
    assert asm.summary()["cloud_updates"] is None
    bracket_moved_on(w, asm)  # (pinned at 5 again, as the server will say after the undo)
    n = w.fake.count("GET", REFS)
    S.undo()
    assert updates.CHECKER.settle()
    assert w.fake.count("GET", REFS) == n + 1
    assert asm.summary()["cloud_updates"]["text"] == "1 part has newer changes"
    n = w.fake.count("GET", REFS)
    S.move_component("Base-1", position=[1, 0, 0])  # (no pin moved: no check)
    c.on_frame(remote(9, [{"op": "set", "path": ["components", asm.component("Bracket-2").id, "fixed"],
                           "value": True}]))
    settle(c)
    assert updates.CHECKER.settle() and w.fake.count("GET", REFS) == n


def test_marks_are_per_component_when_two_share_a_name(w):
    _, asm, c = opened(w)
    base, bracket = asm.component("Base-1"), asm.component("Bracket-1")
    kid = bracket.id
    rows = [row(asm, "Base-1", BASE, 3, 3), row(asm, "Bracket-1", BRACKET, 5, 6)]  # (only Bracket moved on)
    base.name = "Bracket-1"  # (a peer can write that: two components, one name, pinned to different documents)
    w.fake.references[ASM] = rows
    checked(c)
    assert updates.marks(c) == {kid: "edits"}
    by_doc = {x["cloud"]["document"]: x["cloud"]["update"] for x in asm.summary()["components"]
              if x["name"] == "Bracket-1"}
    assert by_doc[BASE] is None and by_doc[BRACKET] == "edits"


@pytest.mark.parametrize("ref", ["u9.nobody.1", "0" * 32, 5, None, "x" * 10_000])
def test_rows_naming_unknown_or_bad_ids_mark_nothing(w, ref):
    _, asm, c = opened(w)
    bracket_moved_on(w, asm)
    checked(c)
    assert updates.marks(c)  # (the friendly rows mark)
    c.references = {**c.references, "rows": [{**r, "component": ref} for r in c.references["rows"]]}
    assert updates.marks(c) == {}
    assert asm.summary()["components"]  # (the summary still lists)
