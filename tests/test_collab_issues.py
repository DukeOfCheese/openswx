"""Tests: the Sync issues list (openswx/collab/issues.py and the collab_issue* commands), with the fake network of
test_collab_doc.py and the real engine.

Every rollback of a refused change is an issue (a kept copy file only under 2a's rule); a held queue, a kept
copy and a failed move are issues too. Apply again makes the refused edit again on the part as it is now, as one
change the engine judges and undo takes back in one step; when what it edited is gone, nothing is applied and
the issue stays.
"""
import json
import time

import pytest

pytest.importorskip("openswx_collab_core")
pytest.importorskip("msgpack")

from openswx import session as S  # noqa: E402
from openswx.collab import auth, copies, ids, issues, store  # noqa: E402
from openswx.collab import doc as D  # noqa: E402
from openswx.collab.store import DocStore  # noqa: E402
from test_collab_doc import (HOST, META, OTHER, SERVER, FakeNet, _offline_edit_then_close, accepted,  # noqa: E402
                             block_part, feature, rejected, remote, settle, share, three_features, welcome)
from test_collab_doc import _home  # noqa: E402, F401 (a fresh home for every test here too)


@pytest.fixture
def net():
    return FakeNet()


@pytest.fixture(autouse=True)
def _signed_in(request):
    request.getfixturevalue("_home")
    auth._save_token("tok")
    auth._save_config({"server": SERVER, "user": {"id": "u1", "name": "Me"}})
    yield


def sync_copies():
    d = copies.folder()
    return sorted(d.glob("*.oswprt")) if d.exists() else []


def listed(kind=None):
    got = S.collab_issues()["issues"]
    return [i for i in got if kind is None or i["kind"] == kind]


def conflict(fid, *rest):
    return [{"path": ["features", fid, *rest], "seq": 1, "by": OTHER, "kind": "written"}]


def refuse_depth(net, c, doc, depth=25, theirs=12):
    """Ada set Boss-Extrude1's depth to `theirs` first; ours (`depth`) is refused and undone."""
    fid = feature(doc, "Boss-Extrude1")["id"]
    S.edit_feature("Boss-Extrude1", {"depth": depth})
    cid = net.changes("doc1")[-1]["change_id"]
    c.on_frame(remote(1, [{"op": "set", "path": ["features", fid, "params", "depth"], "value": theirs}]))
    c.on_frame(rejected(cid, "stale", conflict(fid, "params", "depth")))
    settle(c)
    return fid


# ------------------------------------------------------------------------------------------- refusals


def test_an_online_refusal_is_an_issue_without_a_copy_file(net):
    doc = block_part()
    c = share(net, doc)
    rev = D.REVISION[0]
    refuse_depth(net, c, doc)
    assert feature(doc, "Boss-Extrude1")["params"]["depth"] == 12
    [it] = listed()
    assert it["kind"] == "refused" and it["doc_id"] == "doc1" and it["part"] == doc.name
    assert it["why"] == "Ada changed Boss-Extrude1 first; your change was undone" and it["who"] == ["Ada"]
    assert it["copy"] is None and sync_copies() == []  # (online and answered at once: no file in Sync copies)
    assert it["actions"] == ["open", "apply", "dismiss"] and abs(it["when"] - time.time()) < 60
    st = c.status()
    assert st["conflicts"][-1]["issue"] == it["id"] and st["notices"][-1]["issue"] == it["id"]  # (the toast's link)
    assert st["sync_state"] == "Sync issue" and st["sync_issues"] == 1 and D.REVISION[0] > rev


def test_an_offline_refusal_is_an_issue_with_its_kept_copy(net):
    doc = block_part()
    c = share(net, doc)
    fid = feature(doc, "Boss-Extrude1")["id"]
    net.drop("doc1")
    S.edit_feature("Boss-Extrude1", {"depth": 33})
    net.connect("doc1", welcome(0, changes=[]))
    settle(c)
    c.on_frame(rejected(net.changes("doc1")[-1]["change_id"], "stale", conflict(fid)))
    settle(c)
    [it] = listed()
    [path] = sync_copies()
    assert it["kind"] == "refused" and it["copy"] == str(path) and it["copy_exists"]
    assert it["copy"] == c.status()["notices"][-1]["copy"]


def test_a_refusal_older_than_30_seconds_keeps_a_copy_too(net, monkeypatch):
    doc = block_part()
    c = share(net, doc)
    fid = feature(doc, "Boss-Extrude1")["id"]
    S.edit_feature("Boss-Extrude1", {"depth": 27})
    later = D._now_ms() + copies.COPY_AFTER_MS + 1000
    monkeypatch.setattr(D, "_now_ms", lambda: later)
    c.on_frame(rejected(net.changes("doc1")[-1]["change_id"], "stale", conflict(fid)))
    settle(c)
    assert listed()[0]["copy"] and len(sync_copies()) == 1


def test_the_issue_keeps_the_base_and_your_version(net):
    doc = block_part()
    c = share(net, doc)
    refuse_depth(net, c, doc)
    [it] = listed()
    base, yours = issues.versions(HOST, it["id"])
    assert base == c.engine.live()  # (the engine's document right after the refusal)
    depth = lambda d: next(f for f in d["features"] if f["name"] == "Boss-Extrude1")["params"]["depth"]  # noqa: E731
    assert (depth(base), depth(yours)) == (12, 25)


# ------------------------------------------------------------------------------------------ Apply again


def test_apply_again_makes_the_edit_again_on_the_newer_part_as_one_undoable_change(net):
    doc = block_part()
    c = share(net, doc)
    fid = refuse_depth(net, c, doc)
    sid = feature(doc, "Sketch1")["id"]
    c.on_frame(remote(2, [{"op": "set", "path": ["features", sid, "params", "note"], "value": "Ada's"}]))
    settle(c)  # (a newer change of Ada's, elsewhere)
    [it] = listed()
    sent = len(net.changes("doc1"))
    out = S.collab_issue_apply(id=it["id"])
    assert out["applied"] and out["changed"] and out["document_id"] == "doc1" and out["pending"] == 1
    assert feature(doc, "Boss-Extrude1")["params"]["depth"] == 25 and feature(doc, "Sketch1")["params"]["note"] == "Ada's"
    [change] = net.changes("doc1")[sent:]  # (one change, through the engine, judged by the server as any other)
    assert change["ops"] == [{"op": "set", "path": ["features", fid, "params", "depth"], "value": 25}]
    assert listed() == [] and c.status()["sync_state"] == "1 waiting"
    S.undo()  # (one step takes it back)
    assert feature(doc, "Boss-Extrude1")["params"]["depth"] == 12
    assert feature(doc, "Sketch1")["params"]["note"] == "Ada's"


def test_apply_again_refused_again_is_a_new_issue(net):
    doc = block_part()
    c = share(net, doc)
    fid = refuse_depth(net, c, doc)
    S.collab_issue_apply(id=listed()[0]["id"])
    c.on_frame(rejected(net.changes("doc1")[-1]["change_id"], "locked",
                        [{"path": ["features", fid], "seq": 2, "by": OTHER, "kind": "locked"}]))
    settle(c)
    [it] = listed()
    assert it["why"] == "Ada is editing Boss-Extrude1; your change was undone"
    assert feature(doc, "Boss-Extrude1")["params"]["depth"] == 12


def test_apply_again_accepted_leaves_the_part_up_to_date(net):
    doc = block_part()
    c = share(net, doc)
    refuse_depth(net, c, doc)
    S.collab_issue_apply(id=listed()[0]["id"])
    c.on_frame(accepted(net.changes("doc1")[-1]["change_id"], 2))
    settle(c)
    assert c.status()["sync_state"] == "Up to date" and c.status()["pending"] == 0


def test_apply_again_after_what_it_edited_was_deleted_applies_nothing_and_keeps_the_issue(net):
    """Review Focus 3: it says so, applies nothing, and the issue stays with Open available."""
    doc = three_features()
    c = share(net, doc)
    fid = feature(doc, "Boss-Extrude2")["id"]
    S.edit_feature("Boss-Extrude2", {"depth": 9})
    cid = net.changes("doc1")[-1]["change_id"]
    c.on_frame(rejected(cid, "stale", conflict(fid)))
    c.on_frame(remote(1, [{"op": "remove", "list": ["features"], "id": fid}]))  # (Ada deleted it)
    settle(c)
    names = [f["name"] for f in doc.features]
    [it] = listed()
    sent = len(net.changes("doc1"))
    with pytest.raises(S.CommandError, match="cannot be applied again: what it changed is no longer in"):
        S.collab_issue_apply(id=it["id"])
    assert [f["name"] for f in doc.features] == names and net.changes("doc1")[sent:] == []
    assert c.status()["pending"] == 0
    [still] = listed()
    assert still["id"] == it["id"] and "open" in still["actions"]
    out = S.collab_issue_open(id=it["id"])  # (no copy was kept: one is made now, from your version)
    [path] = sync_copies()
    assert out["opened"] == str(path) and listed()[0]["copy"] == str(path)
    kept = json.loads(path.read_text(encoding="utf-8"))
    assert next(f for f in kept["features"] if f["id"] == fid)["params"]["depth"] == 9
    assert S.APP.doc is not doc  # (the copy is open beside the cloud part)


def test_apply_again_on_a_view_only_part_is_refused(net):
    doc = block_part()
    c = share(net, doc)
    refuse_depth(net, c, doc)
    net.drop("doc1")
    net.connect("doc1", welcome(1, changes=[], read_only=True))
    settle(c)
    with pytest.raises(S.CommandError, match="view only"):
        S.collab_issue_apply(id=listed("refused")[0]["id"])
    assert feature(doc, "Boss-Extrude1")["params"]["depth"] == 12


def test_only_a_refused_change_can_be_applied_again(net):
    _failed_move("doc1")
    with pytest.raises(S.CommandError, match="only a refused change"):
        S.collab_issue_apply(id=listed()[0]["id"])


def test_a_refused_assembly_change_is_a_sync_issue_and_applies_again(net, monkeypatch):
    from test_collab_asm_doc import ASM, A, Fetch, R, open_asm, part_states, refuse_move
    R._ONCE.clear()
    A._TRIMMED.clear()
    f = Fetch(part_states())
    monkeypatch.setattr(A, "fetch_for", lambda server, cache: f)
    doc, c = open_asm(net)
    b1 = refuse_move(net, c, doc)
    assert doc.component("Bracket-1").x[4] == pytest.approx(5)  # (Ada's)
    [it] = listed()
    assert it["kind"] == "refused" and it["doc_id"] == ASM and it["part"] == doc.name
    assert it["why"] == "Ada changed Bracket-1 first; your change was undone" and it["actions"] == ["open", "apply",
                                                                                                    "dismiss"]
    assert c.status()["sync_state"] == "Sync issue"
    sent = len(net.changes(ASM))
    out = S.collab_issue_apply(id=it["id"])
    assert out["applied"] and out["changed"] and out["pending"] == 1
    assert doc.component("Bracket-1").x[4] == pytest.approx(10)
    [change] = net.changes(ASM)[sent:]
    assert change["command"] == "apply again"
    assert [op["path"] for op in change["ops"] if op.get("path")][:1] == [["components", b1, "x"]]
    assert listed() == [] and c.status()["sync_state"] == "1 waiting"


def test_a_refused_undo_that_restores_someone_elses_feature_is_a_sync_issue(net):
    """The Known case in a part: we delete Bob's Boss-Extrude2 and undo that; Ada has since made a Boss-Extrude2, so
    the undo is refused name_taken. It is not made again as a plain change (Bob's id is not ours to create): it
    stays rolled back and a Sync issue names the feature."""
    doc = three_features()
    feature(doc, "Boss-Extrude2")["id"] = bob = "u3.bob1234567.9"
    c = share(net, doc)
    seqs = iter(range(1, 100))
    net.answer = lambda m: accepted(m["change_id"], next(seqs)) if m["t"] == "change" else None
    S.delete_feature("Boss-Extrude2", delete_absorbed_sketch=False)
    settle(c)
    net.answer = None
    S.undo()
    assert feature(doc, "Boss-Extrude2")["id"] == bob
    undo = net.changes("doc1")[-1]
    sent = len(net.changes("doc1"))
    theirs = json.loads(json.dumps(feature(doc, "Boss-Extrude1")))
    theirs.update(id=f"{OTHER}.7", name="Boss-Extrude2")
    from collab_fakes import wire
    c.on_frame(remote(c.seq + 1, [{"op": "insert", "list": ["features"], "item": wire(theirs), "pos": "zzzz"}]))
    c.on_frame(rejected(undo["change_id"], "name_taken", message="the name Boss-Extrude2 is taken"))
    settle(c)
    assert net.changes("doc1")[sent:] == [] and c.status()["pending"] == 0
    assert [f["id"] for f in doc.features if f["name"] == "Boss-Extrude2"] == [f"{OTHER}.7"]
    assert bob not in [f["id"] for f in doc.features]
    [it] = listed()
    assert it["kind"] == "refused" and it["why"] == (
        "Your undo could not be applied because the name Boss-Extrude2 is now taken by another feature; it would "
        "have brought back the feature Boss-Extrude2, so nothing was brought back")
    assert it["actions"] == ["open", "apply", "dismiss"][::2]  # (open and dismiss: no Apply again)
    with pytest.raises(S.CommandError, match="this change cannot be applied again: Your undo could not be applied"):
        S.collab_issue_apply(id=it["id"])
    assert net.changes("doc1")[sent:] == []
    out = S.collab_issue_open(id=it["id"])  # (your version, as for any refused change)
    assert out["opened"] and listed()[0]["copy"] == out["opened"]


# ------------------------------------------------------------------------------------- held, kept, moves


def test_a_held_queue_is_an_issue_and_dismissing_it_gives_the_changes_up(net):
    doc = block_part()
    c = share(net, doc)
    net.drop("doc1")
    S.edit_feature("Boss-Extrude1", {"depth": 40})
    net.connect("doc1", welcome(0, changes=[], read_only=True))
    settle(c)
    [it] = listed()
    assert it["kind"] == "held" and it["id"] == "held-doc1" and "1 change not sent" in it["why"]
    assert it["actions"] == ["open", "dismiss"]
    out = S.collab_issue_dismiss(id="held-doc1")  # (collab_discard_held)
    assert out["discarded"] == 1 and not out["copy_deleted"]
    assert c.status()["pending"] == 0 and feature(doc, "Boss-Extrude1")["params"]["depth"] == 10
    [kept] = listed()  # (the copy it kept is in the list now)
    assert kept["kind"] == "kept_copy" and kept["copy"] == str(sync_copies()[0])
    S.collab_issue_dismiss(id=kept["id"])
    assert listed() == [] and len(sync_copies()) == 1  # (the file stays)
    assert c.status()["sync_state"] == "View only"


def test_a_closed_part_s_held_queue_is_listed_from_its_store(net):
    _offline_edit_then_close(net)
    assert listed() == []
    auth._save_config({"server": SERVER, "user": {"id": "u9", "name": "Someone else"}})
    ids.set_user("u9", SERVER)
    [it] = listed()
    assert it["kind"] == "held" and it["doc_id"] == "doc1" and it["part"] == "Block"
    assert "another account" in it["why"]


def test_dismiss_with_delete_copy_puts_the_copy_in_the_trash(net, monkeypatch):
    import send2trash
    trashed = []
    monkeypatch.setattr(send2trash, "send2trash", lambda p: (trashed.append(p), __import__("os").remove(p)))
    doc = block_part()
    c = share(net, doc)
    net.drop("doc1")
    S.edit_feature("Boss-Extrude1", {"depth": 40})
    net.connect("doc1", welcome(0, changes=[], read_only=True))
    settle(c)
    out = S.collab_issue_dismiss(id="held-doc1", delete_copy=True)
    assert out["copy_deleted"] and len(trashed) == 1 and sync_copies() == [] and listed() == []


def test_dismiss_never_deletes_a_file_outside_sync_copies(net, tmp_path, monkeypatch):
    import send2trash
    monkeypatch.setattr(send2trash, "send2trash", lambda p: pytest.fail(f"would trash {p}"))
    precious = tmp_path / "precious.oswprt"
    precious.write_text("{}")
    rec = issues.add(HOST, "kept_copy", "doc1", "Block", "x", copy=precious)  # (a record pointing elsewhere)
    out = S.collab_issue_dismiss(id=rec["id"], delete_copy=True)
    assert not out["copy_deleted"] and precious.exists() and listed() == []


def _failed_move(doc_id, tid="0" * 31 + "1"):
    from openswx.files import transfer
    transfer._put(SERVER, {"id": tid, "kind": "move", "source": "C:/parts/Block.oswprt", "target": "project:p1",
                           "doc_id": doc_id, "name": "Block", "state": "created", "error": "could not trash it",
                           "user": transfer._me(), "started": time.time()})
    return tid


def test_a_failed_move_is_an_issue_until_dismissed(net):
    from openswx.files import transfer
    doc = block_part()
    c = share(net, doc)
    rev = D.REVISION[0]
    tid = _failed_move("doc1")
    assert D.REVISION[0] > rev  # (the status bar follows at once)
    [it] = listed()
    assert it["kind"] == "move_failed" and it["id"] == f"move-{tid}" and it["why"] == "could not trash it"
    assert it["copied"] is False
    assert c.status()["sync_state"] == "Sync issue"
    S.collab_issue_dismiss(id=it["id"])
    assert listed() == [] and c.status()["sync_state"] == "Up to date"
    assert transfer.records(SERVER)[-1]["state"] == "dropped"


def test_dismissing_a_failed_move_waits_for_the_records_lock_without_the_command_lock(net, monkeypatch):
    """The records lock may be another openswx's for up to LOCK_WAIT seconds: other commands run meanwhile."""
    import threading
    from openswx.files import transfer
    from openswx.session import APP
    doc = block_part()
    share(net, doc)
    tid = _failed_move("doc1")
    real, free = transfer.drop, []

    def drop(server, transfer_id):
        got = []
        t = threading.Thread(target=lambda: got.append(APP.lock.acquire(timeout=1) and (APP.lock.release() or True)))
        t.start()
        t.join()
        free.append(got == [True])
        return real(server, transfer_id)
    monkeypatch.setattr(transfer, "drop", drop)
    S.collab_issue_dismiss(id=f"move-{tid}")
    assert free == [True] and listed() == []


def test_failed_moves_are_the_signed_in_account_s(net):
    doc = block_part()
    c = share(net, doc)
    _failed_move("doc1")
    assert c.status()["sync_issues"] == 1
    auth._save_config({"server": SERVER, "user": {"id": "u9", "name": "Someone else"}})
    assert c.status()["sync_issues"] == 0  # (the cache knows whose they are)


# ------------------------------------------------------------------------------------ restart, deletion


def test_issues_survive_a_restart(net):
    doc = block_part()
    c = share(net, doc)
    refuse_depth(net, c, doc)
    [it] = listed()
    c.close()
    issues._CACHE.clear()  # (a new process: nothing in memory)
    issues._GEN[0] += 1
    [again] = listed()
    assert again["id"] == it["id"] and again["why"] == it["why"]
    base, yours = issues.versions(HOST, it["id"])
    assert base and yours


def test_a_part_gone_from_the_server_takes_its_issues_but_not_the_copy_files(net):
    doc = block_part()
    c = share(net, doc)
    fid = feature(doc, "Boss-Extrude1")["id"]
    net.drop("doc1")
    S.edit_feature("Boss-Extrude1", {"depth": 33})
    net.connect("doc1", welcome(0, changes=[]))
    settle(c)
    c.on_frame(rejected(net.changes("doc1")[-1]["change_id"], "stale", conflict(fid)))
    settle(c)
    [copy] = sync_copies()
    assert len(listed()) == 1
    c.on_state("gone", "not_found")
    assert listed() == [] and copy.exists()


def test_a_closed_part_deleted_takes_its_issues_but_not_the_copy_files(net):
    doc = block_part()
    c = share(net, doc)
    refuse_depth(net, c, doc)
    S.collab_issue_open(id=listed()[0]["id"])  # (a copy file made)
    [copy] = sync_copies()
    issues.add(HOST, "kept_copy", "doc2", "Other", "x")  # (another part's: stays)
    c.close()
    assert store.forget_document(HOST, "doc1").outcome == store.REMOVED
    assert [i["doc_id"] for i in listed()] == ["doc2"] and copy.exists()


def test_a_part_gone_with_unsent_edits_is_a_kept_copy_issue(net):
    doc = block_part()
    c = share(net, doc)
    net.drop("doc1")
    S.edit_feature("Boss-Extrude1", {"depth": 44})
    c.on_state("gone", "not_found")
    [it] = listed()
    assert it["kind"] == "kept_copy" and it["copy"] == str(sync_copies()[0])
    assert it["actions"] == ["open", "dismiss"]
    out = S.collab_issue_open(id=it["id"])
    assert out["opened"] == it["copy"]


def test_a_store_that_cannot_be_removed_gets_one_copy_and_one_issue_until_it_changes(net, monkeypatch):
    """A gone part whose store cannot be removed (a handle held on one of its files) is looked at again on every
    listing: its unsent changes are copied, and reported, once, not once per listing."""
    from openswx.files import cloud as cloud_mod
    monkeypatch.setattr(store, "_KEPT", {})
    _offline_edit_then_close(net)
    real = DocStore.remove

    def held(self):
        raise PermissionError(13, "in use")
    monkeypatch.setattr(DocStore, "remove", held)
    provider = cloud_mod.root()
    first = provider._gone("doc1")
    assert first.outcome == store.UNKEPT and first.copy is not None and not first.again
    for _ in range(3):
        again = provider._gone("doc1")
        assert again.outcome == store.UNKEPT and again.copy == first.copy and again.again
    assert len(sync_copies()) == 1 and [i["kind"] for i in listed()] == ["kept_copy"]
    first.copy.unlink()  # (the copy went: the next try keeps another)
    assert not provider._gone("doc1").again and len(sync_copies()) == 1
    monkeypatch.setattr(DocStore, "remove", real)
    assert provider._gone("doc1").outcome == store.REMOVED and not store._KEPT


# --------------------------------------------------------------------------------------------- hostile


@pytest.mark.parametrize("bad", ["../x", "", "held-../x", "held-con", "move-zz", "move-" + "a" * 32,
                                 "a" * 32, "A" * 32, "x" * 5000, None, 7, ["a"]])
def test_ids_that_are_no_issue_s_are_refused_plainly(net, bad):
    for name in ("collab_issue_open", "collab_issue_apply", "collab_issue_dismiss"):
        with pytest.raises(S.CommandError, match="no Sync issue|a Sync issue's id"):
            S.call(name, {"id": bad})


def test_delete_copy_must_be_true_or_false(net):
    rec = issues.add(HOST, "kept_copy", "doc1", "Block", "x")
    with pytest.raises(S.CommandError, match="true or false"):
        S.call("collab_issue_dismiss", {"id": rec["id"], "delete_copy": "yes"})
    assert len(listed()) == 1


def test_damaged_records_are_skipped_and_versions_that_cannot_be_read_say_so(net):
    d = issues.folder(HOST)
    d.mkdir(parents=True)
    (d / ("b" * 32 + ".json")).write_text("not json")
    (d / ("c" * 32 + ".json")).write_text(json.dumps({"id": "d" * 32, "kind": "refused", "doc_id": "doc1",
                                                        "when": 1.0}))  # (named for another id)
    (d / "e.json").write_text(json.dumps({"id": "../e", "kind": "refused", "doc_id": "doc1", "when": 1.0}))
    rec = issues.add(HOST, "refused", "doc1", "Block", "x", base={"a": 1}, yours={"a": 2})
    (d / f"{rec['id']}.docs.json").write_text("{")
    assert [i["id"] for i in listed()] == [rec["id"]]
    with pytest.raises(S.CommandError, match="cannot be read"):
        S.collab_issue_apply(id=rec["id"])


def test_signed_out_there_are_no_issues():
    auth._save_config({})
    assert S.collab_issues() == {"issues": [], "count": 0}


def test_the_store_keeps_at_most_so_many_issues_and_reads_them_once_per_step(monkeypatch):
    """Past MAX_STORED the oldest go, down to PRUNE_STEP below it: the adds that follow read no record."""
    from pathlib import Path
    monkeypatch.setattr(issues, "MAX_STORED", 5)
    monkeypatch.setattr(issues, "PRUNE_STEP", 2)
    reads = []
    real = Path.read_text
    monkeypatch.setattr(Path, "read_text", lambda self, *a, **k: (reads.append(self), real(self, *a, **k))[1])
    made = [issues.add(HOST, "kept_copy", "doc1", "Block", str(i))["id"] for i in range(6)]
    assert len(reads) == 6  # (the sixth passed the cap: every record read once)
    assert [i["id"] for i in issues.stored(HOST)] == made[3:]
    reads.clear()
    made += [issues.add(HOST, "kept_copy", "doc1", "Block", str(i))["id"] for i in range(6, 8)]
    assert reads == []  # (back under the cap: nothing read)
    made.append(issues.add(HOST, "kept_copy", "doc1", "Block", "8")["id"])
    assert [i["id"] for i in issues.stored(HOST)] == made[6:]


def test_a_store_in_use_does_not_hide_its_issues(net):
    doc = block_part()
    c = share(net, doc)
    refuse_depth(net, c, doc)
    c.close()
    other = DocStore(HOST, "doc1")  # (another window has the part)
    try:
        assert len(listed()) == 1
    finally:
        other.close()


# ------------------------------------------------------------------------------------ review fix round 1


def sign_in_as(uid):
    auth._save_config({"server": SERVER, "user": {"id": uid, "name": uid}})
    ids.set_user(uid, SERVER)


def _open_from_store(net, monkeypatch):
    """collab_open of a closed part, from its store with the fake network (offline: no welcome)."""
    from openswx.collab import commands_collab as cc
    real = cc.open_cloud_document

    def opener(doc_id):
        if doc_id not in D.CLIENTS:
            doc = D.DocClient.open(SERVER, doc_id, META, network=net, timeout=0.2)
            S.APP.documents["Block"] = doc
        return real(doc_id)
    monkeypatch.setattr(cc, "open_cloud_document", opener)


def test_dismissing_a_closed_part_s_held_queue_opens_it_and_gives_the_changes_up(net, monkeypatch):
    _offline_edit_then_close(net)
    sign_in_as("u9")  # (the queue is u1's: held for u9)
    [it] = listed("held")
    _open_from_store(net, monkeypatch)
    out = S.collab_issue_dismiss(id=it["id"])
    c = D.CLIENTS["doc1"]
    assert out["discarded"] == 1 and c.status()["pending"] == 0 and len(sync_copies()) == 1
    assert [i["kind"] for i in listed()] == ["kept_copy"]


def test_dismissing_a_held_queue_that_is_no_longer_held_once_opened_gives_nothing_up(net, monkeypatch):
    _offline_edit_then_close(net)
    q = ids.folder() / "docs" / HOST / "doc1" / "queue.bin"
    q.write_bytes(q.read_bytes() + bytes(8) + b"garbage!")  # (an invalid record with more after it: damaged)
    [it] = listed("held")
    assert "damaged" in it["why"]
    _open_from_store(net, monkeypatch)
    out = S.collab_issue_dismiss(id=it["id"])  # (opened, the good records are read: nothing is held)
    c = D.CLIENTS["doc1"]
    assert out["discarded"] == 0 and "holds nothing any more" in out["message"]
    assert c.status()["pending"] == 1 and listed("held") == []
    assert not [p for p in sync_copies() if "your edits" in p.name]


def test_another_account_s_issues_are_neither_seen_nor_acted_on(net):
    doc = block_part()
    c = share(net, doc)
    refuse_depth(net, c, doc)
    [it] = listed()
    sign_in_as("u9")
    assert listed() == [] and c.status()["sync_issues"] == 0
    for name in ("collab_issue_open", "collab_issue_apply", "collab_issue_dismiss"):
        with pytest.raises(S.CommandError, match="no Sync issue"):
            S.call(name, {"id": it["id"]})
    assert issues.forget(HOST, "doc1") == 0  # (u9 losing it takes nothing of u1's)
    sign_in_as("u1")
    assert [i["id"] for i in listed()] == [it["id"]] and c.status()["sync_issues"] == 1


def test_a_record_of_no_account_is_nobody_s(net):
    d = issues.folder(HOST)
    rec = issues.add(HOST, "kept_copy", "doc1", "Block", "x")
    data = json.loads((d / f"{rec['id']}.json").read_text(encoding="utf-8"))
    del data["user"]
    (d / f"{rec['id']}.json").write_text(json.dumps(data), encoding="utf-8")
    issues._GEN[0] += 1
    assert listed() == []


def test_apply_again_makes_the_part_active_first(net):
    doc = block_part()
    c = share(net, doc)
    refuse_depth(net, c, doc)
    S.new_part()  # (another part is active now)
    assert S.APP.doc is not doc
    S.collab_issue_apply(id=listed()[0]["id"])
    assert S.APP.doc is doc and feature(doc, "Boss-Extrude1")["params"]["depth"] == 25
    S.undo()  # (on the part on screen)
    assert feature(doc, "Boss-Extrude1")["params"]["depth"] == 12


# ------------------------------------------------------------------------------------- the agent workspace


def _ws(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    monkeypatch.setenv("OPENSWX_WORKSPACE", str(ws))
    return ws


def test_an_agent_with_a_workspace_opens_no_issue_file_outside_it(net, tmp_path, monkeypatch):
    precious = tmp_path / "precious.oswprt"
    precious.write_text(json.dumps({"format": "openswx-part", "version": 2, "name": "precious", "features": []}))
    kept = issues.add(HOST, "kept_copy", "doc1", "Block", "x", copy=precious)
    from openswx.files import transfer
    tid = "0" * 31 + "2"
    transfer._put(SERVER, {"id": tid, "kind": "move", "source": str(precious), "target": "project:p1",
                           "doc_id": None, "name": "precious", "state": "started", "error": "lost",
                           "user": transfer._me(), "started": time.time()})
    _ws(tmp_path, monkeypatch)
    opened = list(S.APP.documents)
    for issue_id in (kept["id"], f"move-{tid}"):
        with pytest.raises(S.CommandError, match="outside the agent workspace"):
            S.collab_issue_open(id=issue_id)
    assert list(S.APP.documents) == opened
    out = S.call("collab_issue_open", {"id": kept["id"]}, "ui")  # (the user's own actions are not limited)
    assert out["opened"] == str(precious)


def test_an_agent_with_a_workspace_writes_no_kept_copy_outside_it(net, tmp_path, monkeypatch):
    doc = three_features()
    c = share(net, doc)
    fid = feature(doc, "Boss-Extrude2")["id"]
    S.edit_feature("Boss-Extrude2", {"depth": 9})
    c.on_frame(rejected(net.changes("doc1")[-1]["change_id"], "stale", conflict(fid)))
    settle(c)
    [it] = listed()
    _ws(tmp_path, monkeypatch)  # (Sync copies is in the documents folder, outside it)
    with pytest.raises(S.CommandError, match="outside the agent workspace"):
        S.collab_issue_open(id=it["id"])
    assert sync_copies() == [] and S.APP.doc is doc


def test_an_agent_with_a_workspace_deletes_no_copy_outside_it(net, tmp_path, monkeypatch):
    import send2trash
    monkeypatch.setattr(send2trash, "send2trash", lambda p: pytest.fail(f"would trash {p}"))
    doc = block_part()
    c = share(net, doc)
    net.drop("doc1")
    S.edit_feature("Boss-Extrude1", {"depth": 44})
    c.on_state("gone", "not_found")
    [it] = listed()
    _ws(tmp_path, monkeypatch)
    with pytest.raises(S.CommandError, match="outside the agent workspace"):
        S.collab_issue_dismiss(id=it["id"], delete_copy=True)
    assert [i["id"] for i in listed()] == [it["id"]] and len(sync_copies()) == 1


def test_an_agent_whose_workspace_holds_sync_copies_opens_them(net, tmp_path, monkeypatch):
    doc = block_part()
    c = share(net, doc)
    net.drop("doc1")
    S.edit_feature("Boss-Extrude1", {"depth": 44})
    c.on_state("gone", "not_found")
    [it] = listed()
    monkeypatch.setenv("OPENSWX_WORKSPACE", str(copies.documents_folder()))
    assert S.collab_issue_open(id=it["id"])["opened"] == it["copy"]


# ------------------------------------------------------------------------------------- deferred minors (Task 6)


def _age(d, issue_id, seconds):
    import os
    p = d / f"{issue_id}.json"
    rec = json.loads(p.read_text(encoding="utf-8"))
    rec["when"] -= seconds
    p.write_text(json.dumps(rec), encoding="utf-8")
    old = time.time() - seconds
    os.utime(p, (old, old))


def test_issues_older_than_the_age_limit_go_when_the_next_is_recorded():
    d = issues.folder(HOST)
    old = issues.add(HOST, "kept_copy", "doc1", "Block", "old")["id"]
    recent = issues.add(HOST, "kept_copy", "doc1", "Block", "recent")["id"]
    _age(d, old, issues.MAX_AGE + 60)
    _age(d, recent, issues.MAX_AGE - 3600)
    new = issues.add(HOST, "kept_copy", "doc1", "Block", "new")["id"]
    assert [i["id"] for i in issues.stored(HOST)] == [recent, new]


def test_a_record_that_cannot_be_written_leaves_no_versions_behind(monkeypatch):
    real = store._write_atomic

    def fail_record(p, data):
        if not p.name.endswith(".docs.json"):
            raise OSError("disk full")
        real(p, data)
    monkeypatch.setattr(store, "_write_atomic", fail_record)
    with pytest.raises(OSError):
        issues.add(HOST, "refused", "doc1", "Block", "x", base={"features": []}, yours={"features": []})
    assert list(issues.folder(HOST).iterdir()) == []


def test_versions_left_without_their_record_go_once_old():
    import os
    d = issues.folder(HOST)
    d.mkdir(parents=True)
    stale, fresh = d / f"{'a' * 32}.docs.json", d / f"{'b' * 32}.docs.json"
    for p in (stale, fresh):
        p.write_text("{}", encoding="utf-8")
    old = time.time() - issues.ORPHAN_AGE - 60
    os.utime(stale, (old, old))
    issues.add(HOST, "kept_copy", "doc1", "Block", "x")
    assert not stale.exists() and fresh.exists()  # (a fresh one may be a record being written)


def test_signed_out_no_issue_is_kept():
    auth._save_config({})
    ids._SIGNED_IN.clear()
    rec = issues.add(HOST, "kept_copy", "doc1", "Block", "x")
    assert rec["id"] is None and issues.stored(HOST) == []


def test_apply_again_whose_imported_body_is_gone_says_so(net, monkeypatch):
    from openswx.collab import blobs as B
    doc = block_part()
    c = share(net, doc)
    refuse_depth(net, c, doc)
    [it] = listed()

    def missing(*a, **k):
        raise B.MissingBlob("ab" * 32)
    monkeypatch.setattr(c.blobs, "internalize", missing)
    with pytest.raises(S.CommandError, match="imported body it uses is no longer on this computer") as e:
        S.collab_issue_apply(id=it["id"])
    assert "someone" not in str(e.value) and [i["id"] for i in listed()] == [it["id"]]


def test_an_issue_applied_while_its_part_was_opening_is_not_applied_twice(net, monkeypatch):
    from openswx.collab import commands_collab as cc
    doc = block_part()
    c = share(net, doc)
    refuse_depth(net, c, doc)
    [it] = listed()
    real = cc.open_cloud_document

    def opening(doc_id):  # (the lock let go while it opens: another command applied the issue meanwhile)
        issues.remove(HOST, it["id"])
        return real(doc_id)
    monkeypatch.setattr(cc, "open_cloud_document", opening)
    sent = len(net.changes("doc1"))
    with pytest.raises(S.CommandError, match="applied or dismissed meanwhile"):
        S.collab_issue_apply(id=it["id"])
    assert net.changes("doc1")[sent:] == [] and feature(doc, "Boss-Extrude1")["params"]["depth"] == 12


def test_giving_up_only_held_changes_gives_up_nothing_once_they_are_not_held(net):
    doc = block_part()
    c = share(net, doc)
    net.drop("doc1")
    S.edit_feature("Boss-Extrude1", {"depth": 40})  # (offline: waiting, not held)
    got = c.discard_pending(only_held=True)
    assert got["held"] is False and got["discarded"] == 0 and c.status()["pending"] == 1
