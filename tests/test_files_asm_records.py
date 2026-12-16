"""The transfer records an assembly move needs (openswx/files/transfer.py): `asm-move` and `asm-doc` records, the
one-rewrite `_put_many`, `content_sha`, adopting a made assembly by its content, `failed`/`drop` for a whole
move, `open_move`, `move_docs` and `earlier`. Against the fake server of test_files_transfer.py."""

# ruff: noqa: F811 (the `server` fixture is imported, then asked for by name)

from __future__ import annotations

import contextlib
import copy
import json
import os
import time

import httpx
import pytest

pytest.importorskip("openswx_collab_core")
pytest.importorskip("httpx")
pytest.importorskip("msgpack")

from openswx.collab import auth, store  # noqa: E402
from openswx.core.document import DocumentError  # noqa: E402
from openswx.files import transfer  # noqa: E402
from test_collab_doc import SERVER  # noqa: E402
from test_collab_doc import _home  # noqa: E402, F401 (a fresh home for every test)
from test_files_transfer import events, server  # noqa: E402, F401 (the fake collaboration server)
from test_files_transfer import docs, net  # noqa: E402, F401
from test_files_asm_move import _nothing_is_trashed, hook, made, plan, posted, robot, send, stopped  # noqa: E402, F401

SHA = "ab" * 32


def _id(n):
    return f"{n:032x}"


def move_rec(n, **kw):
    return {"id": _id(n), "kind": "asm-move", "tops": [f"/x/{n}.oswasm"], "source": f"/x/{n}.oswasm",
            "name": f"A{n}", "target": "project:p1", "project_id": "p1", "user": "u1", "state": "started",
            "keep_local": False, "started": 1.0, "plan": [], "map": {}, **kw}


def doc_rec(n, move, **kw):
    return {"id": _id(n), "kind": "asm-doc", "move": move, "source": f"/x/{n}.oswprt", "doc_kind": "part",
            "name": f"P{n}", "target": "project:p1", "project_id": "p1", "folder_id": None, "user": "u1",
            "state": "started", "sha": SHA, "started": 1.0, **kw}


def old_rec(n, kind="move", **kw):
    return {"id": _id(n), "kind": kind, "source": f"/x/{n}.oswprt", "user": "u1", "state": "done", **kw}


def ids():
    return [r["id"] for r in transfer.records(SERVER)]


# ------------------------------------------------------------------------------------------- writing


def test_put_many_writes_and_removes_in_one_go(server, monkeypatch):
    transfer._put(SERVER, old_rec(1))
    writes = []
    real = store._write_atomic
    monkeypatch.setattr(store, "_write_atomic", lambda p, data: (writes.append(p), real(p, data))[1])
    transfer._put_many(SERVER, [old_rec(2), old_rec(3), old_rec(4)], frozenset({_id(1)}))
    assert len(writes) == 1
    assert ids() == [_id(2), _id(3), _id(4)]


def test_put_many_replaces_a_record_by_its_id(server):
    transfer._put_many(SERVER, [old_rec(1, state="started"), old_rec(2)])
    transfer._put_many(SERVER, [old_rec(1, state="done")])
    assert ids() == [_id(2), _id(1)]
    assert transfer.records(SERVER)[1]["state"] == "done"


def test_assembly_records_do_not_push_out_part_records(server, monkeypatch):
    monkeypatch.setattr(transfer, "KEEP_ASSEMBLY_MOVES", 200)
    monkeypatch.setattr(transfer, "KEEP_DONE", 200)
    transfer._put_many(SERVER, [move_rec(i, state="done") for i in range(1000, 1250)])
    transfer._put_many(SERVER, [old_rec(i) for i in range(200, 400)])
    transfer._put_many(SERVER, [old_rec(i) for i in range(400, 450)])
    got = transfer.records(SERVER)
    asm = [r["id"] for r in got if r["kind"] == "asm-move"]
    moves = [r["id"] for r in got if r["kind"] == "move"]
    assert asm == [_id(i) for i in range(1050, 1250)]  # (the newest 200)
    assert moves == [_id(i) for i in range(250, 450)]  # (the newest 200)
    transfer._put_many(SERVER, [doc_rec(5000 + i, _id(1)) for i in range(300)])
    got = transfer.records(SERVER)
    assert sum(1 for r in got if r["kind"] == "asm-doc") == 300  # (none dropped)
    assert len([r for r in got if r["kind"] == "asm-move"]) == 200
    assert len([r for r in got if r["kind"] == "move"]) == 200


def test_a_running_assembly_move_is_never_dropped_for_the_limit(server, monkeypatch):
    monkeypatch.setattr(transfer, "KEEP_ASSEMBLY_MOVES", 2)
    transfer._put(SERVER, move_rec(1))  # (still started)
    for i in range(2, 6):
        transfer._put(SERVER, move_rec(i, state="done"))
    assert ids() == [_id(1), _id(4), _id(5)]


# ------------------------------------------------------------------------------------------- content_sha


def asm_content(**kw):
    c = {"components": [{"id": "c1", "name": "Gear", "ref": {"doc": _id(7), "seq": 3}, "x": [0, 0, 0, 0, 0, 0]},
                        {"id": "c2", "name": "Axle", "ref": {"doc": _id(8), "seq": 1}, "x": [1, 0, 0, 0, 0, 0]}],
         "mates": [{"id": "m1", "type": "fixed", "a": "c1", "b": "c2"}], "features": [{"id": "f1", "type": "cut"}]}
    c.update(kw)
    return c


def test_content_sha_ignores_item_ids_but_not_refs():
    base = asm_content()
    other = copy.deepcopy(base)
    for k in ("components", "mates", "features"):
        for i, item in enumerate(other[k]):
            item["id"] = f"new-{k}-{i}"
    assert transfer.content_sha(base, "assembly") == transfer.content_sha(other, "assembly")
    moved = copy.deepcopy(base)
    moved["components"][0]["ref"]["seq"] = 4
    assert transfer.content_sha(base, "assembly") != transfer.content_sha(moved, "assembly")
    part = {"features": [{"id": "a", "type": "extrude"}]}
    assert transfer.content_sha(part, "part") == transfer._features_sha(part)


def test_content_sha_survives_damaged_content():
    ok = transfer.content_sha({"components": "x", "mates": [1, None], "features": {"a": 1}}, "assembly")
    assert len(ok) == 64
    assert len(transfer.content_sha({}, "assembly")) == 64
    assert transfer.content_sha(None, "assembly") == transfer.content_sha({}, "assembly")  # type: ignore[arg-type]


# ------------------------------------------------------------------------------------------- finding


def test_find_made_adopts_an_assembly_by_its_content_hash(server):
    sent = asm_content()
    rec = {"id": _id(1), "kind": "asm-doc", "move": _id(2), "doc_kind": "assembly", "name": "Rover",
           "project_id": "p1", "folder_id": None, "user": "u1", "state": "started", "started": time.time(),
           "content_sha": transfer.content_sha(sent, "assembly")}
    other = copy.deepcopy(sent)
    for k in ("components", "mates", "features"):
        for i, item in enumerate(other[k]):
            item["id"] = f"fresh-{i}"
    did = server.doc("p1", "Rover", kind="assembly")
    server.docs[did].update(seq=0, created_at=time.time() + 1)
    server.contents[did] = other
    assert transfer._find_made(SERVER, rec) == did
    changed = copy.deepcopy(other)
    changed["components"][1]["ref"]["seq"] = 9
    server.contents[did] = changed
    assert transfer._find_made(SERVER, rec) is None


def test_find_made_without_a_content_hash_still_compares_features(server):
    feats = {"features": [{"id": "e", "type": "extrude"}]}
    rec = {"id": _id(1), "kind": "move", "name": "Gear", "project_id": "p1", "folder_id": None,
           "started": time.time(), "features_sha": transfer._features_sha(feats)}
    did = server.doc("p1", "Gear")
    server.docs[did].update(seq=0, created_at=time.time() + 1)
    server.contents[did] = feats
    assert transfer._find_made(SERVER, rec) == did


def _lose_the_top(server, monkeypatch, events):
    def lose(request):
        body = posted(request)
        if body is not None and body["name"] == "Robot" and "Robot" not in made(events):
            server.lose_answer = True
    hook(server, monkeypatch, lose)


@pytest.mark.parametrize("field", ["content_sha", "data_sha"])
@pytest.mark.parametrize("bad", [5, [], {"a": 1}, "x" * 10**6, "A" * 64, None, "cd" * 32],
                         ids=["int", "list", "dict", "huge", "upper", "none", "other-hex"])
def test_hostile_hashes_in_a_record_never_adopt(server, docs, events, monkeypatch, field, bad):
    """Hostile: transfers.json. A hash that is not 64 lowercase hex counts for none: the top is made again."""
    top = robot(docs)
    _lose_the_top(server, monkeypatch, events)
    stopped(plan(top, docs))
    assert made(events).count("Robot") == 1
    [rec] = [r for r in transfer.records(SERVER) if r["kind"] == "asm-doc" and r["name"] == "Robot"]
    transfer._put(SERVER, {**rec, field: bad})
    server.lose_answer = False
    try:
        send(plan(top, docs))
    except DocumentError:
        pass
    # (a well-formed `data_sha` only matters for a top sent as it is on screen; this one is a saved file's)
    assert made(events).count("Robot") == (1 if (field, bad) == ("data_sha", "cd" * 32) else 2)


def test_two_lost_answers_adopt_the_later_top(server):
    feats = {"features": [{"id": "e", "type": "extrude"}]}
    sha = transfer.content_sha(feats, "part")
    rec = {"id": _id(1), "kind": "asm-doc", "move": _id(2), "doc_kind": "part", "name": "Gear",
           "project_id": "p1", "folder_id": None, "user": "u1", "state": "started", "started": 150.0,
           "content_sha": sha}
    ids_ = {}
    for at in (100, 200):  # (the earlier one listed first)
        did = server.doc("p1", "Gear")
        server.docs[did].update(seq=0, created_at=at)
        server.contents[did] = feats
        ids_[at] = did
    assert transfer.FIND_SLACK >= 100
    assert transfer._find_made(SERVER, rec) == ids_[200]


def test_find_made_hostile_listing(server, monkeypatch):
    feats = {"features": [{"id": "e", "type": "extrude"}]}
    rec = {"id": _id(1), "kind": "asm-doc", "move": _id(2), "doc_kind": "part", "name": "Gear",
           "project_id": "p1", "folder_id": None, "user": "u1", "state": "started", "started": 100.0,
           "content_sha": transfer.content_sha(feats, "part")}
    for at in (True, "200", "NAN", "INF", None):
        did = server.doc("p1", "Gear")
        server.docs[did].update(seq=0, created_at=at)
        server.contents[did] = feats
    good = server.doc("p1", "Gear")
    server.docs[good].update(seq=0, created_at=120)
    server.contents[good] = feats
    missing = server.doc("p1", "Gear")
    server.docs[missing].update(seq=0)
    server.docs[missing].pop("created_at", None)
    server.contents[missing] = feats
    real = server.handler

    def listing(request):
        resp = real(request)
        if request.method == "GET" and request.url.path.endswith("/documents") and resp.status_code == 200:
            rows = json.loads(resp.content)
            for row in rows:  # (the fake's JSON cannot carry NaN or infinity; the real server's could be anything)
                if row.get("created_at") == "NAN":
                    row["created_at"] = float("nan")
                elif row.get("created_at") == "INF":
                    row["created_at"] = float("inf")
            body = json.dumps([*rows, rows[-1], 5, "x", None, [1]])  # (a duplicate; non-dicts)
            return httpx.Response(200, content=body, headers={"content-type": "application/json"})
        return resp
    mock = httpx.MockTransport(listing)
    monkeypatch.setattr(auth, "shared", lambda u=None, tok=None: contextlib.nullcontext(
        httpx.Client(base_url=u or SERVER, transport=mock)))
    assert transfer._find_made(SERVER, rec) == good


@pytest.mark.parametrize("damage", [{"started": "soon"}, {"started": [1]}, {"started": {"a": 1}},
                                    {"started": float("nan")}, {"started": 10**400}, {"project_id": None},
                                    {"project_id": 5}, {"project_id": ""}, {"project_id": "../p9"}])
def test_find_made_skips_a_damaged_record(server, damage):
    """Hostile: transfers.json. A garbage `started` or a missing project id finds nothing and raises nothing."""
    feats = {"features": [{"id": "e", "type": "extrude"}]}
    rec = {"id": _id(1), "kind": "asm-doc", "move": _id(2), "doc_kind": "part", "name": "Gear",
           "project_id": "p1", "folder_id": None, "user": "u1", "state": "started", "started": 100.0,
           "content_sha": transfer.content_sha(feats, "part")}
    did = server.doc("p1", "Gear")
    server.docs[did].update(seq=0, created_at=time.time() + 1)
    server.contents[did] = feats
    assert transfer._find_made(SERVER, rec) == did  # (the same record, undamaged, finds it)
    before = len(server.requests)
    assert transfer._find_made(SERVER, {**rec, **damage}) is None
    assert not any(".." in path for _, path, _ in server.requests[before:])
    no_project = {k: v for k, v in rec.items() if k != "project_id"}
    assert transfer._find_made(SERVER, no_project) is None


def test_a_well_formed_data_sha_of_other_content_remakes_an_on_screen_top():
    """`data_sha` only matters for a top sent as it is on screen (no saved sha): there another top's hash is not
    "sent as now", so the document is made again. (A saved file's top is judged by its file's hash, so the same
    record adopts: see the `other-hex-data_sha` case above.)"""
    from types import SimpleNamespace

    from openswx.files import asmmove
    s = SimpleNamespace(kind="assembly", origin="file", sha=None, data={"name": "Robot"}, key="k")
    rec = {"content_sha": SHA, "data_sha": "cd" * 32}
    assert asmmove._on_screen(s) and not asmmove._sent_as_now(s, rec, {})
    assert asmmove._sent_as_now(SimpleNamespace(kind="assembly", origin="file", sha=SHA, data={}, key="k"), rec, {})


# ------------------------------------------------------------------------------------------- failed, drop


def test_a_failed_assembly_move_is_one_failed_move(server):
    transfer._put_many(SERVER, [move_rec(1), doc_rec(2, _id(1)), doc_rec(3, _id(1)), doc_rec(4, _id(1))])
    [one] = transfer.failed(SERVER)
    assert one["id"] == _id(1) and one["kind"] == "asm-move" and one["error"] == transfer.INTERRUPTED


def test_a_move_running_here_is_not_failed(server, monkeypatch):
    transfer._put(SERVER, move_rec(1))
    monkeypatch.setattr(transfer, "_ACTIVE", {_id(1)})
    assert transfer.failed(SERVER) == []


def test_dropping_it_drops_its_document_records(server):
    transfer._put_many(SERVER, [move_rec(1), doc_rec(2, _id(1)), doc_rec(3, _id(1)), doc_rec(4, _id(9))])
    assert transfer.drop(SERVER, _id(1)) is True
    states = {r["id"]: r["state"] for r in transfer.records(SERVER)}
    assert states == {_id(1): "dropped", _id(2): "dropped", _id(3): "dropped", _id(4): "started"}
    assert transfer.failed(SERVER) == []
    assert transfer.drop(SERVER, _id(1)) is False
    assert transfer.drop(SERVER, _id(2)) is False  # (a document record is not a move to dismiss)


def test_other_accounts_moves_are_not_listed_or_dropped(server):
    transfer._put(SERVER, move_rec(1, user="u2"))
    assert transfer.failed(SERVER) == [] and transfer.drop(SERVER, _id(1)) is False
    assert transfer.open_move(SERVER, ["/x/1.oswasm"]) is None


# ------------------------------------------------------------------------------------------- open_move, move_docs


def test_open_move_finds_the_newest_unfinished_move_for_the_same_tops(server):
    transfer._put_many(SERVER, [
        move_rec(1, tops=["/a", "/b"]), move_rec(2, tops=["/b", "/a"], state="created"),
        move_rec(3, tops=["/a", "/b"], state="done"), move_rec(4, tops=["/a"]),
        move_rec(5, tops=["/a", "/b"], state="dropped")])
    assert transfer.open_move(SERVER, ["/a", "/b"])["id"] == _id(2)
    assert transfer.open_move(SERVER, ["/a"])["id"] == _id(4)
    assert transfer.open_move(SERVER, ["/c"]) is None


def test_move_docs_are_that_moves_records_by_source(server):
    transfer._put_many(SERVER, [move_rec(1), doc_rec(2, _id(1)), doc_rec(3, _id(1), source="/x/other.oswprt"),
                                doc_rec(4, _id(9))])
    got = transfer.move_docs(SERVER, _id(1))
    assert set(got) == {"/x/2.oswprt", "/x/other.oswprt"} and got["/x/2.oswprt"]["id"] == _id(2)
    assert transfer.move_docs(SERVER, _id(77)) == {}


# ------------------------------------------------------------------------------------------- earlier


def entry(n, **kw):
    return {"doc_id": _id(n), "kind": "part", "seq": 3, "origin": "file", "sha": SHA, "kept": False,
            "via": "new", **kw}


def test_earlier_finds_moves_copies_and_assembly_moves(server):
    transfer._put(SERVER, old_rec(1, "move", doc_id=_id(11), sha=SHA))
    assert transfer.earlier(SERVER, "/x/1.oswprt") == {"doc_id": _id(11), "kind": "part", "via": "move", "sha": SHA}
    transfer._put(SERVER, old_rec(2, "copy", doc_id=_id(12), sha="cd" * 32))
    assert transfer.earlier(SERVER, "/x/2.oswprt") == {"doc_id": _id(12), "kind": "part", "via": "copy",
                                                       "sha": "cd" * 32}
    transfer._put(SERVER, move_rec(3, state="done", map={
        "/s/a": entry(21, origin="copy"), "/s/b": entry(22, origin="file", kept=False),
        "/s/c": entry(23, origin="file", kept=True), "/s/d": entry(24, kind="assembly", sha=None)}))
    assert transfer.earlier(SERVER, "/s/a")["via"] == "copy"
    assert transfer.earlier(SERVER, "/s/b") == {"doc_id": _id(22), "kind": "part", "via": "move", "sha": SHA}
    assert transfer.earlier(SERVER, "/s/c")["via"] == "copy"
    assert transfer.earlier(SERVER, "/s/d") == {"doc_id": _id(24), "kind": "assembly", "via": "move", "sha": None}
    assert transfer.earlier(SERVER, "/s/none") is None
    # the newest wins, whichever kind of record it is
    transfer._put(SERVER, old_rec(4, "copy", source="/s/b", doc_id=_id(31), sha=SHA))
    assert transfer.earlier(SERVER, "/s/b")["doc_id"] == _id(31)
    transfer._put(SERVER, move_rec(5, state="done", map={"/s/b": entry(32, origin="copy")}))
    assert transfer.earlier(SERVER, "/s/b") == {"doc_id": _id(32), "kind": "part", "via": "copy", "sha": SHA}


def test_earlier_finds_a_part_move_by_the_key_an_assembly_move_gives_its_file(server, tmp_path):
    """A part move or copy records its file's resolved path; an assembly move asks by "file:" + normcase(path)."""
    real = (tmp_path / "Parts" / "Bolt.oswprt").resolve()
    transfer._put(SERVER, old_rec(1, "move", source=str(real), doc_id=_id(11), sha=SHA))
    want = {"doc_id": _id(11), "kind": "part", "via": "move", "sha": SHA}
    assert transfer.earlier(SERVER, "file:" + os.path.normcase(str(real))) == want
    assert transfer.earlier(SERVER, str(real)) == want
    assert transfer.earlier(SERVER, "file:" + os.path.normcase(str(real.parent / "Nut.oswprt"))) is None


@pytest.mark.parametrize("source", [5, None, ["/s/x"], {"a": 1}, True])
def test_a_part_record_whose_source_is_not_text_is_passed_over(server, tmp_path, source):
    """A damaged `source` read from transfers.json never matches, by either form of the key, and never raises."""
    real = (tmp_path / "Bolt.oswprt").resolve()
    for n, kind in ((1, "move"), (2, "copy")):
        transfer._put(SERVER, old_rec(n, kind, source=source, doc_id=_id(10 + n), sha=SHA))
    for asked in (str(real), "file:" + os.path.normcase(str(real)), "/s/x", "file:/s/x", "5", "None"):
        assert transfer.earlier(SERVER, asked) is None, asked


def test_earlier_ignores_unfinished_and_other_accounts_records(server):
    transfer._put(SERVER, old_rec(1, doc_id=_id(11), sha=SHA, state="created"))
    transfer._put(SERVER, old_rec(2, source="/x/1.oswprt", doc_id=_id(12), sha=SHA, user="u2"))
    transfer._put(SERVER, move_rec(3, state="started", map={"/x/1.oswprt": entry(13)}))
    assert transfer.earlier(SERVER, "/x/1.oswprt") is None


# ------------------------------------------------------------------------------------------- hostile


def test_damaged_assembly_records_are_passed_over(server):
    damaged = [
        move_rec(1, map=[1, 2]), move_rec(2, tops="/a"), move_rec(3, tops=[1, 2]), move_rec(4, plan="x"),
        move_rec(5, tops=None), move_rec(6, map="x"),
    ]
    for r in damaged:
        for state in ("started", "done"):
            transfer._put(SERVER, {**r, "state": state, "map": r["map"]})
            assert transfer.failed(SERVER) == []
            assert transfer.open_move(SERVER, ["/x/1.oswasm"]) is None
            assert transfer.open_move(SERVER, ["/a"]) is None
            assert transfer.earlier(SERVER, "/x/1.oswasm") is None
            assert transfer.earlier(SERVER, "/a") is None
    # an entry with a damaged document id, hash or shape
    bad_entries = [entry(1, doc_id="../x"), entry(2, doc_id=_id(2) + "0"), entry(3, sha=5),
                   entry(4, sha="zz" * 32), entry(5, doc_id=7), entry(6, kind=None), "text", None, [1]]
    for n, e in enumerate(bad_entries):
        transfer._put(SERVER, move_rec(100 + n, state="done", map={"/s/x": e}))
    assert transfer.earlier(SERVER, "/s/x") is None
    # damaged 2b records too
    transfer._put(SERVER, old_rec(50, "move", source="/s/x", doc_id="../y", sha=SHA))
    transfer._put(SERVER, old_rec(51, "copy", source="/s/x", doc_id=_id(51), sha=["x"]))
    assert transfer.earlier(SERVER, "/s/x") is None


def test_a_damaged_asm_doc_record_does_not_break_move_docs(server):
    transfer._put_many(SERVER, [doc_rec(1, _id(9), source=5), doc_rec(2, _id(9), source=None), doc_rec(3, _id(9))])
    assert list(transfer.move_docs(SERVER, _id(9))) == ["/x/3.oswprt"]
