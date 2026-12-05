"""Sending an assembly move to the Cloud (openswx/files/asmmove.py `send`): documents made bottom-up, each pinned
to what it uses; a record written before every send and after every answer; a move that stops (refused, offline,
cancelled, the answer lost, openswx stopping) listed as a failed move, and a retry that adopts what was made and
never makes a document twice. Nothing goes to the trash here. Against the fake server of test_files_transfer.py."""

# ruff: noqa: F811 (fixtures are imported, then asked for by name)

from __future__ import annotations

import contextlib
import json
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
from test_collab_doc import SERVER  # noqa: E402
from test_collab_doc import _home  # noqa: E402, F401 (a fresh home and documents folder for every test)
from test_files_asm_plan import ORG, _id, asm_dict, cloud_doc, comp, key, load, part_dict, part_file, put_part  # noqa: E402
from test_files_transfer import Killed, saved_part  # noqa: E402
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
    return top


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
                     "sha": transfer._sha_file(docs / "Base.oswprt"), "kept": False, "via": "new"}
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
