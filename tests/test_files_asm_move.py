"""Sending an assembly move to the Cloud (openswx/files/asmmove.py `send`): documents made bottom-up, each pinned
to what it uses; a record written before every send and after every answer; a move that stops (refused, offline,
cancelled, the answer lost, openswx stopping) listed as a failed move, and a retry that adopts what was made and
never makes a document twice; then the end of a move (`finish`, `move`): the open assemblies reopened as the cloud
ones, and every file that leaves checked again and trashed under one hold of the command lock, or kept when it
changed, was opened or started being used meanwhile. Against the fake server of test_files_transfer.py."""

# ruff: noqa: F811 (fixtures are imported, then asked for by name)

from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import shutil
import time
from pathlib import Path

import pytest

pytest.importorskip("openswx_collab_core")
httpx = pytest.importorskip("httpx")
pytest.importorskip("msgpack")

from openswx import session as S  # noqa: E402
from openswx.collab import auth, issues  # noqa: E402
from openswx.collab import doc as D  # noqa: E402
from openswx.core.document import DocumentError  # noqa: E402
from openswx.files import asmmove as M  # noqa: E402
from openswx.files import asmplan as P  # noqa: E402
from openswx.files import transfer  # noqa: E402
from openswx.files.asmplan import Top  # noqa: E402
from openswx.files.transfer import TransferResult  # noqa: E402
from openswx.system import shares  # noqa: E402
from collab_fakes import welcome, wire  # noqa: E402
from test_collab_doc import SERVER  # noqa: E402
from test_collab_doc import _home  # noqa: E402, F401 (a fresh home and documents folder for every test)
from test_files_asm_plan import ORG, _id, asm_dict, cloud_doc, comp, key, load, part_dict, part_file, put_in, put_part  # noqa: E402
from test_files_transfer import Killed, assembly_using, saved_part  # noqa: E402
from test_files_transfer import docs, events, net, server  # noqa: E402, F401 (the fake collaboration server)

MATES = [{"id": "m1", "name": "Coincident1", "type": "coincident", "a": {"component": "wrist", "entity": "Face1"},
          "b": {"component": "base", "entity": "Face2"}, "flip": False},
         {"id": "m2", "name": "Distance1", "type": "distance", "a": {"component": "bolt", "entity": "Face3"},
          "b": {"component": "base", "entity": "Face9"}, "value": 4.5}]
CHANGED = ("Base.oswprt changed after it was put in the Cloud as 'Base', so the move stopped and nothing went to the "
           "trash: delete that cloud part to move this file again, or open both to compare")


@pytest.fixture(autouse=True)
def _nothing_is_trashed(monkeypatch):
    monkeypatch.setattr(transfer, "trash", lambda p: pytest.fail(f"{p} was trashed while sending"))
    yield
    transfer._reset()


# ------------------------------------------------------------------------------------------------- helpers


def robot(folder: Path, *, real_base: bool = False, instance: bool = False) -> Path:
    """Robot.oswasm in `folder`: the subassembly Wrist (Wrist/Wrist.oswasm, one part Wrist/Arm.oswprt), the part
    Base.oswprt and an imported part Bolt (no file); with `instance`, a pattern instance of Base too."""
    if real_base:
        base = saved_part(folder / "Base.oswprt")
    else:
        base = part_file(folder / "Base.oswprt")
    arm = part_file(folder / "Wrist" / "Arm.oswprt", 2.0)
    wrist = folder / "Wrist" / "Wrist.oswasm"
    wrist.write_text(json.dumps(asm_dict("Wrist", [comp("arm", "Arm.oswprt", load(arm))])), encoding="utf-8")
    comps = [comp("wrist", "Wrist/Wrist.oswasm", load(wrist)), comp("base", "Base.oswprt", load(base)),
             comp("bolt", copy=part_dict("Bolt", 3.0))]
    if instance:
        comps.append(comp("base-2", copy=part_dict("whatever"), derived={"seed": "base", "pattern": "p1"}))
    data = asm_dict("Robot", comps)
    data["mates"] = MATES
    top = folder / "Robot.oswasm"
    top.write_text(json.dumps(data), encoding="utf-8")
    return put_in(top)


def plan(top: Path, folder: Path) -> P.Plan:
    from openswx.files import cloud
    return P.plan_for([Top(top, top)], cloud.root(), ORG, roots=[folder], within=None, anchor=folder, answers={})


def send(p: P.Plan, result: TransferResult | None = None, **kw) -> dict:
    return M.send(p, "project:p1", keep_local=kw.pop("keep_local", False), result=result or TransferResult(), **kw)


def stopped(p: P.Plan, **kw) -> tuple[M.Stopped, TransferResult]:
    result = TransferResult()
    with pytest.raises(M.Stopped) as got:
        send(p, result, **kw)
    return got.value, result


def made(events) -> list[str]:
    return [n for e, n in events if e == "create"]


def by_name(server) -> dict[str, dict]:
    return {d["name"]: d for d in server.created()}


def refs(server, name: str) -> list[dict]:
    return [c["ref"] for c in server.contents[by_name(server)[name]["id"]]["components"]]


def items(result: TransferResult) -> dict[str, tuple[str, str | None, str | None]]:
    return {i.name: (i.state, i.reason, i.doc_id) for i in result.items}


def the_issue() -> dict:
    [it] = [i for i in issues.listing(SERVER) if i["kind"] == "move_failed"]
    return it


def hook(server, monkeypatch, before):
    """Every request goes through before(request) first, then to the fake server."""
    def handler(request):
        before(request)
        return server.handler(request)
    mock = httpx.MockTransport(handler)
    monkeypatch.setattr(auth, "shared", lambda u=None, tok=None: contextlib.nullcontext(
        httpx.Client(base_url=u or SERVER, transport=mock)))


def posted(request) -> dict | None:
    """The body of a document creation, else None."""
    if request.method == "POST" and request.url.path.endswith("/documents"):
        return json.loads(request.content)
    return None


@contextlib.contextmanager
def a_command():
    """As inside a command: the command lock held at depth 1 (session.unlocked lets it go)."""
    with S.APP.lock:
        S._TL.depth = 1
        try:
            yield
        finally:
            S._TL.depth = 0


def finished(rec: dict) -> None:
    """The move's end marks it done (as the end of a move does once the files are dealt with)."""
    transfer._put(SERVER, {**rec, "state": "done"})


# ------------------------------------------------------------------------------------------------- sending


def test_documents_are_made_bottom_up_with_refs_to_what_was_made(server, docs, events):
    top = robot(docs)
    p = plan(top, docs)
    rec = send(p)
    assert made(events) == ["Arm", "Base", "Bolt", "Wrist", "Robot"]
    d = by_name(server)
    assert {n: server.kinds[x["id"]] for n, x in d.items()} == {
        "Arm": "part", "Base": "part", "Bolt": "part", "Wrist": "assembly", "Robot": "assembly"}
    assert refs(server, "Wrist") == [{"document": d["Arm"]["id"], "seq": 0}]
    assert refs(server, "Robot") == [{"document": d[n]["id"], "seq": 0} for n in ("Wrist", "Base", "Bolt")]
    posts = [path for m, path, _ in server.requests if m == "POST"]
    assert posts[0].endswith("/folders") and all(x.endswith("/documents") for x in posts[1:])  # (folders first)
    [wrist] = server.folders.values()
    assert wrist["name"] == "Wrist" and wrist["parent_id"] is None
    assert d["Arm"]["folder_id"] == d["Wrist"]["folder_id"] == wrist["id"]
    assert d["Base"]["folder_id"] is d["Robot"]["folder_id"] is None
    assert rec["state"] == "created" and rec["kind"] == "asm-move" and "error" not in rec
    assert rec["source"] == str(top.resolve()) and rec["name"] == "Robot"
    assert [x["name"] for x in rec["plan"]] == ["Arm", "Base", "Bolt", "Wrist", "Robot"]
    base = p.sources[key(docs / "Base.oswprt")]
    entry = rec["map"][base.key]
    assert entry == {"doc_id": d["Base"]["id"], "kind": "part", "seq": 0, "origin": "file",
                     "sha": transfer._sha_file(docs / "Base.oswprt"), "kept": False, "via": "new",
                     "path": str(base.path), "link": str(base.link)}  # (a retry finishes from the record)
    bolt = next(s for s in p.sources.values() if s.name == "Bolt")
    assert rec["map"][bolt.key]["sha"] is None and rec["map"][bolt.key]["origin"] == "copy"
    docs_recs = transfer.move_docs(SERVER, rec["id"])
    assert docs_recs[base.key]["sha"] == entry["sha"] and docs_recs[base.key]["doc_id"] == d["Base"]["id"]
    assert all(r["state"] == "created" for r in docs_recs.values()) and len(docs_recs) == 5
    assert all(f.exists() for f in (top, docs / "Base.oswprt", docs / "Wrist" / "Arm.oswprt"))


def test_a_pattern_instance_takes_its_seeds_ref(server, docs, events, monkeypatch):
    from openswx.collab import asmform
    top = robot(docs, instance=True)
    p = plan(top, docs)
    asked = []
    real = asmform.cloud_form

    def spy(data, ref_of, new_id=None):
        return real(data, lambda i, c: (asked.append((data.get("name"), i, c["name"])), ref_of(i, c))[1], new_id)
    monkeypatch.setattr(asmform, "cloud_form", spy)
    send(p)
    assert "whatever" not in made(events)  # (an instance's own copy is not a document)
    base = by_name(server)["Base"]["id"]
    robot_refs = refs(server, "Robot")
    assert robot_refs[3] == robot_refs[1] == {"document": base, "seq": 0}
    assert ("Robot", 3, "base-2") not in asked  # (the instance follows its seed, as the plan's `uses` says)
    assert p.sources[key(top)].uses[3] == p.sources[key(top)].uses[1]


def test_a_reused_part_is_pinned_at_its_latest_state_and_the_mates_are_kept(server, docs, events):
    top = robot(docs)
    base = docs / "Base.oswprt"
    put_part(1, key(base), "move", transfer._sha_file(base))
    base.unlink()  # (moved in by an earlier move)
    cloud_doc(server, 1, "Base", seq=7)
    p = plan(top, docs)
    rec = send(p)
    assert "Base" not in made(events)
    assert refs(server, "Robot")[1] == {"document": _id(101), "seq": 7}
    sent = server.contents[by_name(server)["Robot"]["id"]]["mates"]
    assert {m["name"]: m for m in sent} == {m["name"]: m for m in MATES}  # (field for field, none dropped)
    assert rec["map"][key(base)] == {"doc_id": _id(101), "kind": "part", "seq": 7, "origin": "copy", "sha": None,
                                     "kept": True, "via": "reused"}


def test_a_target_that_cannot_be_used_starts_nothing(server, docs, events):
    top = robot(docs)
    p = plan(top, docs)
    with pytest.raises(DocumentError):
        M.send(p, "project:p3", keep_local=False, result=TransferResult())  # (a viewer's project)
    with pytest.raises(FileNotFoundError):
        M.send(p, "folder:" + "f" * 32, keep_local=False, result=TransferResult())
    server.down = True
    with pytest.raises(DocumentError):
        send(p)
    assert made(events) == [] and transfer.records(SERVER) == []


# ------------------------------------------------------------------------------------------------- stopping


def test_the_server_refusing_midway_stops_the_move(server, docs, events):
    top = robot(docs)
    server.refuse["Wrist"] = (422, "component c1: that assembly uses this one")
    exc, result = stopped(plan(top, docs))
    assert "component c1: that assembly uses this one" in str(exc)
    assert made(events) == ["Arm", "Base", "Bolt"]
    d = by_name(server)
    got = items(result)
    assert got["Arm"] == ("failed", M.IN_THE_CLOUD, d["Arm"]["id"])
    assert got["Bolt"] == ("failed", M.IN_THE_CLOUD, d["Bolt"]["id"])
    assert got["Wrist"][0] == "failed" and "that assembly uses this one" in got["Wrist"][1]
    assert got["Robot"] == ("failed", "not sent: the move stopped at Wrist", None)
    it = the_issue()
    assert it["part"] == "Robot" and "that assembly uses this one" in it["why"]
    assert it["created"] == ["Arm", "Base", "Bolt"] and it["not_created"] == ["Wrist", "Robot"]
    assert it["source"] == str(top.resolve())
    [rec] = [r for r in transfer.records(SERVER) if r["kind"] == "asm-move"]
    assert rec["state"] == "started" and rec["error"] == str(exc) and rec["failed_at"]


def test_offline_midway_stops_the_move(server, docs, events):
    top = robot(docs)
    server.down_after = 2
    exc, result = stopped(plan(top, docs))
    assert "cannot reach" in str(exc)
    assert made(events) == ["Arm", "Base"]
    assert items(result)["Bolt"][0] == "failed" and items(result)["Wrist"][1] == "not sent: the move stopped at Bolt"
    assert the_issue()["not_created"] == ["Bolt", "Wrist", "Robot"]


@pytest.mark.parametrize("cause", ["refused", "offline"])
def test_a_retry_adopts_what_was_made_and_makes_nothing_twice(server, docs, events, cause):
    top = robot(docs)
    if cause == "refused":
        server.refuse["Wrist"] = (422, "component c1: that assembly uses this one")
    else:
        server.down_after = 2
    stopped(plan(top, docs))
    server.refuse.clear()
    server.down_after = None
    rec = send(plan(top, docs))
    assert sorted(made(events)) == ["Arm", "Base", "Bolt", "Robot", "Wrist"]  # (each once, in all)
    d = by_name(server)
    assert refs(server, "Robot") == [{"document": d[n]["id"], "seq": 0} for n in ("Wrist", "Base", "Bolt")]
    assert rec["state"] == "created" and "error" not in rec and "failed_at" not in rec
    assert len([r for r in transfer.records(SERVER) if r["kind"] == "asm-move"]) == 1  # (the same move, retried)
    assert the_issue()["not_created"] == []
    finished(rec)
    assert [i for i in issues.listing(SERVER) if i["kind"] == "move_failed"] == []  # (gone once done)


def test_an_answer_lost_for_the_top_is_adopted_on_retry(server, docs, events, monkeypatch):
    top = robot(docs)

    def lose(request):
        body = posted(request)
        if body is not None and body["name"] == "Robot" and "Robot" not in made(events):
            server.lose_answer = True
    hook(server, monkeypatch, lose)
    stopped(plan(top, docs))
    assert made(events) == ["Arm", "Base", "Bolt", "Wrist", "Robot"]  # (made; the answer never came)
    [robot_rec] = [r for r in transfer.records(SERVER) if r["kind"] == "asm-doc" and r["name"] == "Robot"]
    assert "doc_id" not in robot_rec and robot_rec["content_sha"]
    rec = send(plan(top, docs))  # (gathered afresh: new component ids, the same content)
    assert made(events).count("Robot") == 1
    assert rec["map"][key(top)]["doc_id"] == by_name(server)["Robot"]["id"]


def test_a_crash_after_a_creation_is_adopted_on_retry(server, docs, events, monkeypatch):
    top = robot(docs)
    real = transfer._put_many

    def put_many(server_url, recs, remove=frozenset()):
        real(server_url, recs, remove)
        if any(r.get("kind") == "asm-doc" and r.get("name") == "Wrist" and r.get("state") == "created" for r in recs):
            raise Killed()  # (openswx stopping dead just after the answer was written down)
    monkeypatch.setattr(transfer, "_put_many", put_many)
    with pytest.raises(Killed):
        send(plan(top, docs))
    monkeypatch.setattr(transfer, "_put_many", real)
    transfer._reset()  # (openswx starts again: only what is on disk is known)
    it = the_issue()
    assert "interrupted" in it["why"] and it["created"] == ["Arm", "Base", "Bolt", "Wrist"]
    send(plan(top, docs))
    assert sorted(made(events)) == ["Arm", "Base", "Bolt", "Robot", "Wrist"]


def test_a_file_changed_after_its_document_was_made_stops_the_retry(server, docs, events):
    top = robot(docs)
    server.refuse["Wrist"] = (422, "no")
    stopped(plan(top, docs))
    server.refuse.clear()
    part_file(docs / "Base.oswprt", 20.0)  # (edited and saved again before the retry)
    exc, result = stopped(plan(top, docs))
    assert str(exc) == CHANGED
    assert items(result)["Base"] == ("failed", CHANGED, None)
    assert items(result)["Arm"][1] == M.IN_THE_CLOUD
    assert made(events) == ["Arm", "Base", "Bolt"]  # (nothing made again)
    assert (docs / "Base.oswprt").exists()


def test_a_cancel_between_documents_stops_and_a_retry_finishes(server, docs, events):
    from openswx.system.jobs import Cancelled
    top = robot(docs)
    calls = []

    def progress(f, m):
        calls.append(m)
        if m == "Sending Base":
            raise Cancelled("cancelled")
    exc, result = stopped(plan(top, docs), on_progress=progress)
    assert str(exc) == transfer.CANCELLED and result.cancelled
    assert calls == ["Making the folder Wrist", "Sending Arm", "Sending Base"]
    assert made(events) == ["Arm"]
    got = items(result)
    assert got["Arm"][1] == M.IN_THE_CLOUD and got["Base"] == ("failed", transfer.CANCELLED, None)
    assert got["Robot"] == ("failed", "not sent: the move stopped at Base", None)
    it = the_issue()
    assert it["created"] == ["Arm"] and it["not_created"] == ["Base", "Bolt", "Wrist", "Robot"]
    seen = []
    rec = send(plan(top, docs), on_progress=lambda f, m: seen.append(f))
    assert sorted(made(events)) == ["Arm", "Base", "Bolt", "Robot", "Wrist"]
    assert rec["state"] == "created" and all(0 <= f <= 1 for f in seen) and len(seen) == 6


# ------------------------------------------------------------------------------------------------- open parts


def test_an_open_part_becomes_the_cloud_part_on_a_move_and_stays_local_on_a_copy(server, docs, events, net):
    for folder, keep in ((docs / "copy", True), (docs / "move", False)):
        top = robot(folder, real_base=True)
        S.open_part(str(folder / "Base.oswprt"))
        doc = S.APP.active_doc
        S.edit_feature("Boss-Extrude1", {"depth": 33})  # (not saved: what is on screen goes)
        before = set(server.contents)
        send(plan(top, folder), keep_local=keep)
        [base] = [d for d in server.created() if d["name"] == "Base" and d["id"] not in before]
        ext = next(x for x in server.contents[base["id"]]["features"] if x["type"] == "extrude")
        assert ext["params"]["depth"] == 33
        c = D.client_for(doc)
        if keep:
            assert c is None and doc.dirty and Path(doc.path).resolve() == (folder / "Base.oswprt").resolve()
        else:
            assert c is not None and c.document_id == base["id"] and not doc.path and not doc.dirty
        assert (folder / "Base.oswprt").exists()


def test_a_file_being_moved_elsewhere_is_refused(server, docs, events):
    top = robot(docs)
    p = plan(top, docs)
    transfer._BUSY.add(str((docs / "Wrist" / "Arm.oswprt").resolve()))
    exc, result = stopped(p)
    assert str(exc) == "Arm.oswprt is being moved already"
    assert made(events) == [] and transfer.records(SERVER) == []  # (nothing written, nothing sent)
    assert items(result)["Arm"] == ("failed", "Arm.oswprt is being moved already", None)
    assert transfer._BUSY == {str((docs / "Wrist" / "Arm.oswprt").resolve())}  # (the other move's claim stays)


def test_nothing_is_sent_under_the_command_lock(server, docs, events, monkeypatch, net):
    top = robot(docs, real_base=True)
    S.open_part(str(docs / "Base.oswprt"))  # (read under the lock, sent without it)
    held = []
    hook(server, monkeypatch, lambda request: held.append(S.lock_held()))
    p = plan(top, docs)
    with a_command():
        send(p, keep_local=True)
    assert held and not any(held)
    assert sorted(made(events)) == ["Arm", "Base", "Bolt", "Robot", "Wrist"]


def test_records_are_written_before_each_send(server, docs, events, monkeypatch):
    top = robot(docs)
    checked = []

    def check(request):
        body = posted(request)
        if body is None:
            return
        kind = body.get("kind", "part")
        [rec] = [r for r in transfer.records(SERVER) if r["kind"] == "asm-doc" and r["name"] == body["name"]]
        assert rec["state"] == "started" and rec["content_sha"] == transfer.content_sha(body["content"], kind)
        assert rec["doc_kind"] == kind
        checked.append(body["name"])
    hook(server, monkeypatch, check)
    send(plan(top, docs))
    assert checked == ["Arm", "Base", "Bolt", "Wrist", "Robot"]


# ------------------------------------------------------------------------------------------------- hostile


@pytest.mark.parametrize("damage", [{"doc_id": "../x"}, {"doc_id": "a" * 33}, {"doc_id": 5},
                                    {"doc_kind": "assembly"}, {"project_id": "../p9"}, {"folder_id": "x/../y"},
                                    {"started": "soon"}, {"started": True}])
def test_a_damaged_document_record_is_taken_for_no_record(server, docs, events, damage):
    top = robot(docs)
    server.refuse["Wrist"] = (422, "no")
    stopped(plan(top, docs))
    server.refuse.clear()
    rows = transfer.records(SERVER)
    arm = next(r for r in rows if r["kind"] == "asm-doc" and r["name"] == "Arm")
    transfer._put(SERVER, {**arm, **damage})
    before = len(server.requests)
    send(plan(top, docs))
    assert not any(".." in path for _, path, _ in server.requests[before:])  # (never put into a URL)
    assert made(events).count("Arm") == 2  # (no record to trust: made again)
    assert [made(events).count(n) for n in ("Base", "Bolt", "Wrist", "Robot")] == [1, 1, 1, 1]
    arms = [r for r in transfer.records(SERVER) if r["kind"] == "asm-doc" and r["source"] == arm["source"]]
    assert len(arms) == 1 and arms[0]["id"] != arm["id"]  # (the damaged record is gone)


def test_a_damaged_assembly_move_record_gives_a_plain_issue(server):
    transfer._put(SERVER, {"id": _id(1), "kind": "asm-move", "tops": ["/x/A.oswasm"], "source": "/x/A.oswasm",
                           "name": "A", "target": "project:p1", "project_id": "p1", "user": "u1",
                           "state": "started", "keep_local": False, "started": 1.0, "error": "stopped",
                           "plan": [5, {"key": 3, "name": "x"}, {"key": "k1", "name": ["y"]}, {"key": "k2", "name": "P"},
                                    {"key": "k3", "name": "Q"}],
                           "map": {"k2": {"doc_id": _id(2)}}})
    it = the_issue()
    assert it["created"] == ["P"] and it["not_created"] == ["Q"] and it["part"] == "A"


def test_a_running_move_claims_its_files_until_it_stops(server, docs, events, monkeypatch):
    top = robot(docs)
    claimed = []
    hook(server, monkeypatch, lambda request: claimed.append(set(transfer._BUSY)) if posted(request) else None)
    send(plan(top, docs))
    files = {str(p.resolve()) for p in (top, docs / "Base.oswprt", docs / "Wrist" / "Arm.oswprt",
                                        docs / "Wrist" / "Wrist.oswasm")}
    assert claimed and all(c == files for c in claimed)  # (the copy Bolt has no file to claim)
    assert transfer._BUSY == set() and transfer._ACTIVE == set()


def test_damaged_map_entries_of_a_retried_move_are_passed_over(server, docs, events):
    top = robot(docs)
    server.refuse["Wrist"] = (422, "no")
    stopped(plan(top, docs))
    [rec] = [r for r in transfer.records(SERVER) if r["kind"] == "asm-move"]
    rec["map"][key(top)] = 5  # (not reached again before the move stops: read back as it is)
    rec["map"]["copy:" + "0" * 64] = {"doc_id": "../x"}
    transfer._put(SERVER, rec)
    exc, result = stopped(plan(top, docs))  # (still refused)
    assert "no" in str(exc)
    assert items(result)["Robot"] == ("failed", "not sent: the move stopped at Wrist", None)
    assert made(events) == ["Arm", "Base", "Bolt"]  # (the records of the documents adopt them)


def test_a_folder_named_after_another_root_stands_for_that_root(server, docs, events, tmp_path, monkeypatch):
    from openswx.files.local import Local
    shop = tmp_path / "Shop"
    p = part_file(shop / "std" / "Bolt.oswprt")
    q = part_file(shop / "Nut.oswprt")
    top = docs / "Robot.oswasm"
    top.write_text(json.dumps(asm_dict("Robot", [comp("p", str(p), load(p)), comp("q", str(q), load(q))])),
                   encoding="utf-8")
    monkeypatch.setattr(transfer, "_local_roots", lambda: {"local": Local(docs, "local"),
                                                           "local:1": Local(shop, "local:1")})
    from openswx.files import cloud
    pl = P.plan_for([Top(top, top)], cloud.root(), ORG, roots=[docs, shop], within=None, anchor=docs, answers={})
    assert pl.folders == {("Shop",): None, ("Shop", "std"): (shop / "std").resolve()}
    send(pl)
    names = {f["id"]: f for f in server.folders.values()}
    shop_f = next(f for f in names.values() if f["name"] == "Shop")
    std_f = next(f for f in names.values() if f["name"] == "std")
    assert std_f["parent_id"] == shop_f["id"]
    sources = {r["source"] for r in transfer.records(SERVER) if r["kind"] == "folder"}
    assert sources == {str(shop.resolve()), str((shop / "std").resolve())}  # (a retry finds them again)
    d = by_name(server)
    assert d["Nut"]["folder_id"] == shop_f["id"] and d["Bolt"]["folder_id"] == std_f["id"]


# ------------------------------------------------------------------------------------------------- the end of a move

CHANGED_PART = ("it changed while it was being moved (opened or saved meanwhile), so the local file was kept; the "
                "cloud part 'Base' holds it as it was when the move began")
EDITED = ("it was changed while it was being moved, so it stays open here and its file was kept; the cloud assembly "
          "'Robot' holds it as it was when the move began")


@dataclasses.dataclass
class Bin:
    path: Path
    claims: list  # ((files claimed, moves claimed) at each trash)


@pytest.fixture
def bin_(monkeypatch, tmp_path, events):
    """The system trash, recorded: each item is moved into tmp/trash (nothing is lost), always with the command lock
    held, and what was claimed then is noted."""
    folder = tmp_path / "trash"
    folder.mkdir()
    b = Bin(folder, [])

    def to_trash(p):
        assert S.lock_held(), "trashed without the command lock"
        p = Path(p)
        events.append(("trash", p.name))
        b.claims.append((set(transfer._BUSY), set(transfer._ACTIVE)))
        shutil.move(str(p), str(folder / p.name))
    monkeypatch.setattr(transfer, "trash", to_trash)
    return b


def go(top: Path, **kw) -> tuple[P.Plan | None, TransferResult]:
    """asmmove.move of one assembly into project p1 (a move that reopens what it moved, unless told otherwise)."""
    result = TransferResult()
    p = M.move([Top(top, top)], kw.pop("target", "project:p1"), keep_local=kw.pop("keep_local", False),
               answers=kw.pop("answers", {}), within=kw.pop("within", None), anchor=kw.pop("anchor", top.parent),
               accepted=kw.pop("accepted", []), since=kw.pop("since", None), reopen=kw.pop("reopen", "moved"),
               on_progress=None, result=result)
    assert not kw
    return p, result


def trashed(events) -> list[str]:
    return [n for e, n in events if e == "trash"]


def the_move() -> dict:
    [rec] = [r for r in transfer.records(SERVER) if r["kind"] == "asm-move"]
    return rec


def at_robot(server, monkeypatch, action):
    """action() runs while the server makes the top assembly Robot (every other document is made by then)."""
    def before(request):
        body = posted(request)
        if body is not None and body["name"] == "Robot":
            action()
    hook(server, monkeypatch, before)


def serve(server, net):
    """The fake network answers a cloud document opened here with the server's content (its welcome)."""
    def on_attach(client):
        seq = server.docs[client.doc_id]["seq"]
        net.connect(client.doc_id, welcome(seq, content=wire(server.contents[client.doc_id])))
    net.on_attach = on_attach


def open_local(path: Path):
    S.open_part(str(path))
    doc = S.APP.active_doc
    assert getattr(doc, "kind", "part") == "assembly" and not doc.dirty
    return doc


def local_tabs(name: str) -> list:
    return [d for d in S.APP.documents.values() if getattr(d, "path", None) and Path(d.path).name == name]


def test_files_go_to_the_trash_only_after_the_top_is_acknowledged(server, docs, events, bin_, tmp_path, monkeypatch):
    top = robot(docs)
    nut = part_file(tmp_path / "elsewhere" / "Nut.oswprt")  # (outside the Local roots: uploaded, and it stays)
    data = load(top)
    data["components"].append(comp("nut", str(nut), load(nut)))
    top.write_text(json.dumps(data), encoding="utf-8")
    monkeypatch.setattr(shares, "_inserted", {shares.component_key(shares.of_file(top), (), nut.resolve())})  # (chosen by the user)
    arm = docs / "Wrist" / "Arm.oswprt"
    at_robot(server, monkeypatch, arm.unlink)  # (gone meanwhile: nothing to keep, not an error)
    p, result = go(top)
    assert p is not None
    assert [e for e, _ in events] == ["create"] * 6 + ["trash"] * 3  # (every document first, then the trash)
    assert sorted(trashed(events)) == ["Base.oswprt", "Robot.oswasm", "Wrist.oswasm"]
    assert nut.exists() and not top.exists() and (bin_.path / "Robot.oswasm").exists()
    assert len(result.items) == 6 and all(i.state == "ok" and i.doc_id for i in result.items)
    assert {i.name: i.doc_id for i in result.items} == {n: d["id"] for n, d in by_name(server).items()}
    assert the_move()["state"] == "done"
    assert [i for i in issues.listing(SERVER) if i["kind"] == "move_failed"] == []


def test_a_part_changed_during_the_move_is_kept_and_the_rest_go(server, docs, events, bin_, monkeypatch):
    top = robot(docs)
    base = docs / "Base.oswprt"
    original = base.read_bytes()
    at_robot(server, monkeypatch, lambda: part_file(base, 20.0))  # (saved again while the move runs)
    p, result = go(top)
    assert p is not None
    assert items(result)["Base"] == ("failed", CHANGED_PART, by_name(server)["Base"]["id"])
    assert sorted(trashed(events)) == ["Arm.oswprt", "Robot.oswasm", "Wrist.oswasm"] and base.exists()
    rec = the_move()
    assert rec["state"] == "created" and rec["error"] == f"Base.oswprt: {CHANGED_PART}" and rec["failed_at"]
    assert CHANGED_PART in the_issue()["why"]
    base.write_bytes(original)  # (put back as it was: the retry may trash it now)
    hook(server, monkeypatch, lambda request: None)
    p, again = go(top)  # (the assembly is in the trash: the move is finished from its record)
    assert p is not None and not base.exists() and trashed(events).count("Base.oswprt") == 1
    assert sorted(made(events)) == ["Arm", "Base", "Bolt", "Robot", "Wrist"]  # (each once, in all)
    assert items(again)["Base"] == ("ok", None, by_name(server)["Base"]["id"])
    assert the_move()["state"] == "done" and "error" not in the_move()
    assert [i for i in issues.listing(SERVER) if i["kind"] == "move_failed"] == []


def test_a_file_opened_during_the_move_is_kept(server, docs, events, bin_, monkeypatch):
    top = robot(docs, real_base=True)
    base = docs / "Base.oswprt"
    at_robot(server, monkeypatch, lambda: S.open_part(str(base)))
    _, result = go(top)
    assert items(result)["Base"][:2] == ("failed", CHANGED_PART)
    assert base.exists() and "Base.oswprt" not in trashed(events) and local_tabs("Base.oswprt")
    assert sorted(trashed(events)) == ["Arm.oswprt", "Robot.oswasm", "Wrist.oswasm"]


def test_an_assembly_that_started_using_a_part_keeps_it(server, docs, events, bin_, monkeypatch):
    from openswx.core import assembly as asm
    for folder, accept in ((docs / "kept", False), (docs / "accepted", True)):
        top = robot(folder)
        base = folder / "Base.oswprt"
        other = folder / "Other.oswasm"
        since = time.time()
        at_robot(server, monkeypatch, lambda: asm._note_saved(assembly_using(other, base)))  # noqa: B023
        _, result = go(top, since=since, accepted=[other.resolve()] if accept else [])
        if accept:  # (shown to the person, who chose to move anyway)
            assert items(result)["Base"][0] == "ok" and not base.exists()
        else:
            assert items(result)["Base"][:2] == ("failed", "the assembly Other.oswasm started using it while it was "
                                                 "being moved, so the local file was kept; the cloud part 'Base' "
                                                 "holds it as well")
            assert base.exists() and not top.exists()


def test_an_assembly_written_by_another_process_keeps_its_parts(server, docs, events, bin_, monkeypatch):
    from test_files_transfer import assembly_using
    top = robot(docs)
    base = docs / "Base.oswprt"
    since = time.time()
    at_robot(server, monkeypatch, lambda: assembly_using(docs / "Other.oswasm", base))  # (straight to the disk)
    _, result = go(top, since=since)
    assert items(result)["Base"][:2] == ("failed", "the assembly Other.oswasm started using it while it was "
                                         "being moved, so the local file was kept; the cloud part 'Base' "
                                         "holds it as well")
    assert base.exists() and not top.exists()


def test_an_assembly_that_cannot_be_looked_at_keeps_the_parts_of_a_move(server, docs, events, bin_, monkeypatch):
    top = robot(docs)
    since = time.time()
    monkeypatch.setattr(transfer, "RETRY_AFTER", 0.0)
    at_robot(server, monkeypatch, lambda: (docs / "Half.oswasm").write_text('{"compon', encoding="utf-8"))
    _, result = go(top, since=since)
    assert items(result)["Base"][:2] == ("failed", transfer.UNSURE.format(name="Half.oswasm", why=transfer.NOT_READ))
    assert (docs / "Base.oswprt").exists()


def test_the_moving_assemblies_saved_first_do_not_keep_their_parts(server, docs, events, bin_):
    from openswx.core import assembly as asm
    top = robot(docs)
    since = time.time()
    asm._note_saved(top)  # (their unsaved changes saved when the move was confirmed)
    asm._note_saved(docs / "Wrist" / "Wrist.oswasm")
    _, result = go(top, since=since)
    assert sorted(trashed(events)) == ["Arm.oswprt", "Base.oswprt", "Robot.oswasm", "Wrist.oswasm"]
    assert all(i.state == "ok" for i in result.items)


def test_an_open_moved_assembly_reopens_as_the_cloud_assembly(server, docs, events, bin_, net):
    from openswx.collab import asmdoc as A
    serve(server, net)
    top = robot(docs)
    S.new_part(name="First")
    local = open_local(top)
    order = list(S.APP.documents)
    _, result = go(top)
    robot_id = by_name(server)["Robot"]["id"]
    doc = S.APP.active_doc
    c = D.client_for(doc)
    assert isinstance(c, A.AsmClient) and c.document_id == robot_id
    assert S.APP.active == "Robot" and list(S.APP.documents) == order  # (in the local tab's place, by its name)
    assert not any(d is local for d in S.APP.documents.values()) and not local_tabs("Robot.oswasm")
    assert (bin_.path / "Robot.oswasm").exists() and items(result)["Robot"] == ("ok", None, robot_id)
    assert the_move()["state"] == "done"


def test_nothing_is_sent_under_the_command_lock_at_the_end(server, docs, events, bin_, net, monkeypatch):
    serve(server, net)
    top = robot(docs)
    open_local(top)
    held = []
    hook(server, monkeypatch, lambda request: held.append((request.url.path, S.lock_held())))
    with a_command():  # (as files_move runs it: the plan, the sends and the reopen let go of the lock)
        p, _ = go(top)
    robot_id = by_name(server)["Robot"]["id"]
    assert p is not None and any(path.endswith(f"/documents/{robot_id}") for path, _ in held)  # (the reopen)
    assert held and not any(h for _, h in held)
    assert the_move()["state"] == "done" and len(trashed(events)) == 4


def test_an_open_assembly_edited_during_the_move_stays_and_keeps_its_file(server, docs, events, bin_, net,
                                                                          monkeypatch):
    serve(server, net)
    top = robot(docs)
    local = open_local(top)

    def edit():
        local.dirty = True  # (changed and not saved while the move runs)
    at_robot(server, monkeypatch, edit)
    _, result = go(top)
    robot_id = by_name(server)["Robot"]["id"]
    assert items(result)["Robot"] == ("failed", EDITED, robot_id)
    assert top.exists() and "Robot.oswasm" not in trashed(events)
    assert S.APP.active_doc is local and local_tabs("Robot.oswasm") == [local]
    assert any(D.client_for(d) is not None and D.client_for(d).document_id == robot_id
               for d in S.APP.documents.values())  # (the cloud assembly is open beside it)
    assert sorted(trashed(events)) == ["Arm.oswprt", "Base.oswprt", "Wrist.oswasm"]
    assert the_move()["state"] == "created" and the_move()["error"] == f"Robot.oswasm: {EDITED}"


def test_collab_enable_s_reopen_replaces_a_tab_with_unsaved_changes(server, docs, events, net, monkeypatch):
    monkeypatch.setattr(S._TL, "origin", "ui", raising=False)  # (an agent's is asked about)
    from openswx.collab import asmdoc as A
    serve(server, net)
    top = robot(docs)
    local = open_local(top)
    local.dirty = True  # (changed and not saved: collab_enable sends it as it is on screen)
    before = top.read_bytes()
    result = TransferResult()
    M.move([Top(top, top, data=local.to_dict(), doc=local)], "project:p1", keep_local=True, answers={}, within=None,
           anchor=top.parent, accepted=[], since=None, reopen="top", on_progress=None, result=result)
    robot_id = by_name(server)["Robot"]["id"]
    assert items(result)["Robot"] == ("ok", None, robot_id) and all(i.state == "ok" for i in result.items)
    c = D.client_for(S.APP.active_doc)
    assert isinstance(c, A.AsmClient) and c.document_id == robot_id and S.APP.active == "Robot"
    assert not any(d is local for d in S.APP.documents.values()) and top.read_bytes() == before
    assert the_move()["state"] == "done"
    S.new_assembly("Never saved")  # (an assembly with no file, changed)
    pathless = S.APP.active_doc
    pathless.dirty = True
    result = TransferResult()
    p = M.move([Top(None, None, data=pathless.to_dict(), doc=pathless)], "project:p1", keep_local=True, answers={}, within=None,
               anchor=None, accepted=[], since=None, reopen="top", on_progress=None, result=result)
    made_id = by_name(server)["Never saved"]["id"]
    assert p is not None and [(i.state, i.reason) for i in result.items] == [("ok", None)]
    assert D.client_for(S.APP.active_doc).document_id == made_id
    assert not any(d is pathless for d in S.APP.documents.values())


def test_a_top_reopened_without_its_document_keeps_a_changed_tab(server, docs, events, net, monkeypatch):
    monkeypatch.setattr(S._TL, "origin", "ui", raising=False)  # (an agent's is asked about)
    serve(server, net)
    top = robot(docs)
    local = open_local(top)
    local.dirty = True
    _, result = go(top, keep_local=True, reopen="top")  # (not told which document was sent: the dirty check holds)
    assert items(result)["Robot"][:2] == ("failed", EDITED) and S.APP.active_doc is local


def test_a_reopen_that_fails_keeps_the_tab_and_the_file(server, docs, events, bin_, monkeypatch):
    from openswx.collab import commands_collab as cc
    top = robot(docs)
    local = open_local(top)

    def offline(document_id):
        raise DocumentError("cannot reach collab.test")
    monkeypatch.setattr(cc, "open_cloud_document", offline)
    _, result = go(top)
    why = ("it is in the Cloud, but it could not be opened from there (cannot reach collab.test), so it stays open "
           "here and its file was kept")
    assert items(result)["Robot"][:2] == ("failed", why)
    assert top.exists() and S.APP.active_doc is local
    assert sorted(trashed(events)) == ["Arm.oswprt", "Base.oswprt", "Wrist.oswasm"]
    assert the_move()["state"] == "created"


@pytest.mark.parametrize("how", ["case", "link", "absolute"])
def test_one_file_named_two_ways_is_trashed_once(server, docs, events, bin_, how):
    from test_files_asm_plan import folder_link
    base = part_file(docs / "real" / "Base.oswprt")
    if how == "link":
        folder_link(docs / "lnk", docs / "real")
        other = str(docs / "lnk" / "Base.oswprt")
    elif how == "case":
        if os.name != "nt":
            pytest.skip("names differ by case only on a disk that ignores case")
        other = "..\\real\\BASE.OSWPRT"
    else:
        other = str(base)
    wrist = docs / "Wrist" / "Wrist.oswasm"
    wrist.parent.mkdir()
    wrist.write_text(json.dumps(asm_dict("Wrist", [comp("b", other, load(base))])), encoding="utf-8")
    top = docs / "Robot.oswasm"
    top.write_text(json.dumps(asm_dict("Robot", [comp("wrist", "Wrist/Wrist.oswasm", load(wrist)),
                                                 comp("base", "real/Base.oswprt", load(base))])), encoding="utf-8")
    put_in(top)
    _, result = go(top)
    assert [n.lower() for n in made(events)].count("base") == 1  # (named as the first one met)
    assert [n.lower() for n in trashed(events)].count("base.oswprt") == 1 and not base.exists()
    assert all(i.state == "ok" for i in result.items) and the_move()["state"] == "done"


def test_a_copy_trashes_nothing_and_reopens_nothing(server, docs, events):
    top = robot(docs)
    local = open_local(top)
    _, result = go(top, keep_local=True)  # (the fixture fails the test if anything goes to the trash)
    assert S.APP.active_doc is local and local.path and top.exists()
    assert all(i.state == "ok" for i in result.items) and the_move()["state"] == "done"
    assert all(f.exists() for f in (docs / "Base.oswprt", docs / "Wrist" / "Arm.oswprt", docs / "Wrist" / "Wrist.oswasm"))


class Counting:
    """The command lock, counting how often it is taken."""

    def __init__(self, real):
        self.real, self.taken = real, 0

    def acquire(self, *a, **k):
        self.taken += 1
        return self.real.acquire(*a, **k)

    def release(self):
        self.real.release()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *exc):
        self.real.release()

    def _is_owned(self):
        return self.real._is_owned()

    def _release_save(self):
        return self.real._release_save()

    def _acquire_restore(self, state):
        self.real._acquire_restore(state)


def test_the_trash_check_runs_under_one_lock_hold(server, docs, events, bin_, monkeypatch):
    top = robot(docs)
    p = plan(top, docs)
    rec = send(p)
    lock = Counting(S.APP.lock)
    monkeypatch.setattr(S.APP, "lock", lock)
    M.finish(p, rec, keep_local=False, reopen="none", accepted=[], since=None, result=TransferResult())
    assert lock.taken == 1 and len(trashed(events)) == 4  # (each trash asserts the lock was held)


def test_records_are_folded_when_done(server, docs, events, bin_):
    top = robot(docs)
    p, _ = go(top)
    rows = transfer.records(SERVER)
    assert [r for r in rows if r["kind"] == "asm-doc"] == [] and the_move()["state"] == "done"
    d = by_name(server)
    for s in p.order():
        got = transfer.earlier(SERVER, s.key)
        assert got is not None and got["doc_id"] == d[s.name]["id"] and got["kind"] == s.kind
    assert transfer.earlier(SERVER, key(docs / "Base.oswprt"))["via"] == "move"


def test_a_move_holds_its_claim_until_the_trash_step_is_done(server, docs, events, bin_):
    top = robot(docs)
    go(top)
    files = {str(p.resolve()) for p in (top, docs / "Base.oswprt", docs / "Wrist" / "Arm.oswprt",
                                        docs / "Wrist" / "Wrist.oswasm")}
    move_id = the_move()["id"]
    assert len(bin_.claims) == 4 and all(f == files and a == {move_id} for f, a in bin_.claims)
    assert transfer._BUSY == set() and transfer._ACTIVE == set()


def test_an_unexpected_error_lets_go_of_the_claim(server, docs, events, bin_, monkeypatch):
    top = robot(docs)
    p = plan(top, docs)

    def boom(*a, **k):
        raise RuntimeError("unexpected")
    with monkeypatch.context() as m:
        m.setattr(M.uuid, "uuid4", boom)  # (right after the files are claimed: the move's new record)
        with pytest.raises(RuntimeError):
            send(p)
    assert transfer._BUSY == set() and transfer._ACTIVE == set()
    monkeypatch.setattr(transfer, "used_since", boom)  # (in the trash step)
    with pytest.raises(RuntimeError):
        go(top, since=time.time())
    assert transfer._BUSY == set() and transfer._ACTIVE == set()
    assert trashed(events) == [] and the_move()["state"] == "created"


def test_a_move_that_stops_returns_none_and_trashes_nothing(server, docs, events, bin_):
    top = robot(docs)
    server.refuse["Wrist"] = (422, "no")
    p, result = go(top)
    assert p is None and trashed(events) == [] and items(result)["Robot"][0] == "failed"
    assert transfer._BUSY == set() and transfer._ACTIVE == set()


def test_changed_files_must_be_answered_first(server, docs, events, bin_):
    top = robot(docs)
    base = docs / "Base.oswprt"
    put_part(1, key(base), "copy", "0" * 64)  # (copied to the Cloud once; it differs now)
    cloud_doc(server, 1, "Base", seq=7)
    with pytest.raises(DocumentError) as got:
        go(top)
    assert str(got.value) == ("say for each changed file whether to use the cloud part or upload it "
                              f"(changed_files): {base.resolve()}")
    assert made(events) == []
    _, result = go(top, answers={str(base.resolve()): "cloud"})
    assert items(result)["Base"] == ("ok", "it changed since it was copied to the Cloud, and you chose the cloud part, "
                                     "so the local file was kept", _id(101))
    assert base.exists() and "Base" not in made(events) and the_move()["state"] == "done"


@pytest.mark.parametrize("damage", ["path", "link", "relative", "sha", "kept", "key", "outside", "kind"])
def test_a_damaged_record_never_trashes_another_file(server, docs, events, bin_, monkeypatch, tmp_path, damage):
    top = robot(docs)
    base = docs / "Base.oswprt"
    original = base.read_bytes()
    at_robot(server, monkeypatch, lambda: part_file(base, 20.0))
    go(top)
    base.write_bytes(original)
    hook(server, monkeypatch, lambda request: None)
    victim = docs / "Victim.oswprt"
    victim.write_bytes(original)  # (the same bytes: only the record says which file goes)
    outside = tmp_path / "elsewhere" / "Base.oswprt"
    outside.parent.mkdir()
    outside.write_bytes(original)
    rec = the_move()
    e = rec["map"].pop(key(base))
    k = key(base)
    if damage == "path":
        e["path"] = str(victim)
    elif damage == "link":
        e["link"] = str(victim)
    elif damage == "relative":
        e["path"] = e["link"] = "Base.oswprt"
    elif damage == "sha":
        e["sha"] = "x" * 64
    elif damage == "kept":
        e["kept"] = 0
    elif damage == "key":
        k = key(victim)
    elif damage == "outside":  # (a file outside the Local roots, its own key and all)
        e["path"] = e["link"] = str(outside)
        k = key(outside)
    else:
        e["kind"] = "assembly"
    rec["map"][k] = e
    transfer._put(SERVER, rec)
    go(top)
    assert victim.exists() and outside.exists() and base.exists()
    assert trashed(events).count("Base.oswprt") == 0 and "Victim.oswprt" not in trashed(events)


# ------------------------------------------------------------------------------------------------- a move finished
# from its record (fix round 1)


def every_file(docs: Path) -> list[Path]:
    return [docs / "Robot.oswasm", docs / "Base.oswprt", docs / "Wrist" / "Arm.oswprt", docs / "Wrist" / "Wrist.oswasm"]


def interrupted(top: Path, docs: Path, **kw) -> dict:
    """A move whose documents are all in the Cloud, cut short before its end (openswx stopped before the trash)."""
    return send(plan(top, docs), **kw)


@pytest.mark.parametrize("gone", ["document", "top", "project", "offline"])
def test_a_retry_from_the_record_asks_the_server_first(server, docs, events, bin_, gone):
    top = robot(docs)
    rec = interrupted(top, docs)
    d = by_name(server)
    if gone == "document":
        del server.docs[d["Base"]["id"]]  # (deleted from the Cloud since)
    elif gone == "top":
        del server.docs[d["Robot"]["id"]]
    elif gone == "project":
        for did in [x for x, doc in server.docs.items() if doc["project_id"] == "p1"]:
            del server.docs[did]
        del server.projects["p1"]
    else:
        server.down = True
    p, result = go(top)
    assert trashed(events) == [] and all(f.exists() for f in every_file(docs))
    assert p is None and result.items and all(i.state == "failed" for i in result.items)
    after = the_move()
    assert after["id"] == rec["id"] and after["state"] == "created" and after["error"]
    assert "no local file went to the trash" in after["error"]
    if gone == "offline":
        assert "could not be asked" in after["error"]
    else:
        assert "no longer in the Cloud" in after["error"]


def test_an_incomplete_record_trashes_nothing(server, docs, events, bin_):
    top = robot(docs)
    rec = interrupted(top, docs)
    del rec["map"][key(top)]  # (the top's document not written down: not known to be in the Cloud)
    transfer._put(SERVER, rec)
    p, result = go(top)
    assert p is None and trashed(events) == [] and all(f.exists() for f in every_file(docs))
    assert "no local file went to the trash" in the_move()["error"] and the_move()["state"] == "created"


def test_a_retry_by_an_agent_stays_in_its_workspace(server, docs, events, bin_):
    top = robot(docs)
    interrupted(top, docs)
    p, _ = go(top, within=(docs / "Wrist").resolve())  # (Robot and Base are outside it)
    assert p is None and trashed(events) == [] and all(f.exists() for f in every_file(docs))
    assert "agent workspace" in the_move()["error"]


def test_a_retry_into_another_target_starts_a_new_move(server, docs, events, bin_):
    top = robot(docs)
    old = interrupted(top, docs)
    p, result = go(top, target="project:p2")
    assert p is not None and made(events).count("Robot") == 2  # (made again where asked, not finished in p1)
    new = [d for d in server.created() if d["name"] == "Robot" and d["project_id"] == "p2"]
    assert len(new) == 1 and items(result)["Robot"] == ("ok", None, new[0]["id"])
    moves = {r["id"]: r for r in transfer.records(SERVER) if r["kind"] == "asm-move"}
    assert moves[old["id"]]["state"] == "dropped" and len(moves) == 2
    assert [r["state"] for i, r in moves.items() if i != old["id"]] == ["done"]
    assert sorted(trashed(events)) == ["Arm.oswprt", "Base.oswprt", "Robot.oswasm", "Wrist.oswasm"]


def test_a_leftover_copy_record_does_not_finish_a_real_move(server, docs, events, bin_):
    top = robot(docs)
    interrupted(top, docs, keep_local=True)  # (a copy whose end never ran)
    p, result = go(top)
    assert p is not None and made(events).count("Robot") == 2  # (the move sends its own documents)
    assert sorted(trashed(events)) == ["Arm.oswprt", "Base.oswprt", "Robot.oswasm", "Wrist.oswasm"]
    assert all(i.state == "ok" for i in result.items)


def test_the_plan_is_made_with_the_command_lock_let_go(server, docs, events, bin_, monkeypatch):
    top = robot(docs)
    base = docs / "Base.oswprt"
    put_part(1, key(base), "copy", transfer._sha_file(base))  # (copied before, unchanged: reused, and it goes)
    cloud_doc(server, 1, "Base", seq=7)
    held = []

    def spy(fn):
        def wrapped(*a, **k):
            held.append((fn.__name__, S.lock_held()))
            return fn(*a, **k)
        return wrapped
    for name in ("find_reuse", "gather", "_read", "_file_state", "lay_out", "answer"):
        monkeypatch.setattr(P, name, spy(getattr(P, name)))
    with a_command():
        p, _ = go(top)
    assert p is not None and {n for n, _ in held} == {"find_reuse", "gather", "_read", "_file_state", "lay_out",
                                                      "answer"}
    assert not any(h for _, h in held), held
    assert "Base" not in made(events) and "Base.oswprt" in trashed(events)  # (an unchanged reused file goes)


def test_a_link_retargeted_during_the_move_keeps_the_file(server, docs, events, bin_, monkeypatch):
    from test_files_asm_plan import folder_link
    base = part_file(docs / "real" / "Base.oswprt")
    other = docs / "other" / "Base.oswprt"
    other.parent.mkdir()
    other.write_bytes(base.read_bytes())  # (the same bytes: only where the link leads differs)
    folder_link(docs / "lnk", docs / "real")
    top = docs / "Robot.oswasm"
    top.write_text(json.dumps(asm_dict("Robot", [comp("base", "lnk/Base.oswprt", load(base))])), encoding="utf-8")
    put_in(top)

    def retarget():
        lnk = docs / "lnk"
        try:
            os.rmdir(lnk)
        except OSError:
            os.unlink(lnk)
        folder_link(lnk, docs / "other")
    at_robot(server, monkeypatch, retarget)
    _, result = go(top)
    assert base.exists() and other.exists() and trashed(events) == ["Robot.oswasm"]
    state, why, _ = items(result)["Base"]
    assert state == "failed" and "no longer leads to this file" in why


def test_letting_go_of_the_lock_twice_is_letting_go_once():
    with a_command():
        with S.unlocked():
            with S.unlocked():  # (a request to the server inside a long read of the disk)
                assert not S.lock_held()
            assert not S.lock_held()
        assert S.lock_held()
