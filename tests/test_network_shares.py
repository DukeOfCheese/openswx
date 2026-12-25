"""The user is asked before a file that names others on a network share has them read; an agent's request waits for the
user's answer. No test reaches a network: the `share` fixture stands in for two shares."""

import json
import os
import time
from pathlib import Path

import pytest

pytest.importorskip("httpx", reason="needs httpx")
from fastapi.testclient import TestClient  # noqa: E402

from core_helpers import *  # noqa: E402,F401,F403
from core_helpers import S  # noqa: E402
from test_open_feedback import _good_part  # noqa: E402
from test_stored_paths import (HOST, OTHER, _component_volume, _oswasm, _saved_block, _tree, new_session,  # noqa: E402
                               share)  # noqa: E402,F401

from openswx.system import shareask, shares  # noqa: E402

PARTS, LIB = r"\\nowhere.invalid\parts", r"\\other.invalid\lib"


def ui(name, /, **args):
    return S.call(name, args, "ui")


def agent(name, /, **args):
    return S.call(name, args, "agent")


@pytest.fixture
def kit(tmp_path, share):  # noqa: F811
    """An assembly on this computer whose part (10 mm cube in its copy) is a 20 mm cube on a share."""
    part = _saved_block(tmp_path / "Block.oswprt", 10)
    _saved_block(share.folder / "Block.oswprt", 20)
    share.touched.clear()
    return _oswasm(tmp_path, HOST + "/Block.oswprt", part)


def _native_part(folder: Path, name: str, inserted: str) -> Path:
    """A part file with an Insert Part feature that names the file `inserted`."""
    near = folder / "near.oswprt"
    _saved_block(near, 3)
    S.new_part(name)
    ui("insert_part", path=str(near))
    d = json.loads(json.dumps(S.APP.doc.to_dict()))
    S.close_document(S.APP.active)
    for f in d["features"]:
        if f["type"] == "insert_part":
            f["params"]["path"] = inserted
    out = folder / f"{name}.oswprt"
    out.write_text(json.dumps(d), encoding="utf-8")
    return out


# ------------------------------------------------------------------------------------------------- the user


def test_the_user_is_asked_and_nothing_is_touched(kit, share):  # noqa: F811
    r = ui("open_part", path=kit)
    assert r == {"needs": "network_shares", "path": kit,
                 "shares": [{"share": PARTS, "files": 1, "examples": ["Block.oswprt"]}]}
    assert share.touched == [] and "kit" not in S.APP.documents


@pytest.mark.parametrize("answer,side", [("once", 20), ("always", 20), ("skip", 10)])
def test_each_answer(kit, share, monkeypatch, answer, side):  # noqa: F811
    r = ui("open_part", path=kit, network_shares={PARTS: answer})
    assert "needs" not in r and _component_volume() == pytest.approx(side ** 3)
    assert ("network share" in r.get("warning", "")) == (answer == "skip") and bool(share.touched) == (answer != "skip")
    new_session(monkeypatch)
    again = ui("open_part", path=kit)
    assert ("needs" in again) == (answer != "always")


def test_once_holds_for_undo_and_refresh_of_that_document_only(kit, tmp_path, share):  # noqa: F811
    ui("open_part", path=kit, network_shares={PARTS: "once"})
    ui("move_component", name="Block-1", position=[5, 0, 0])
    ui("undo")
    assert _component_volume() == pytest.approx(20 ** 3)
    _saved_block(share.folder / "Block.oswprt", 30)
    S.APP.active = "kit"
    S.APP.asm.refresh_from_files()
    assert _component_volume() == pytest.approx(30 ** 3)
    other = tmp_path / "copy.oswasm"
    other.write_bytes(Path(kit).read_bytes())
    assert ui("open_part", path=str(other))["needs"] == "network_shares"
    assert not shares.path().exists() and not shares.allowed_path().exists()


def test_once_holds_for_the_rebuild_of_a_part(tmp_path, share):  # noqa: F811
    _saved_block(share.folder / "Block.oswprt", 20)
    f = _native_part(tmp_path, "Mine", HOST + "/Block.oswprt")
    share.touched.clear()
    assert ui("open_part", path=str(f))["shares"][0]["share"] == PARTS and share.touched == []
    ui("open_part", path=str(f), network_shares={PARTS: "once"})
    assert S.APP.doc.body.volume == pytest.approx(20 ** 3)
    ui("edit_feature", name="Insert Part1", params={"position": [1, 0, 0]})
    ui("undo")
    S.APP.doc.rebuild()
    assert S.APP.doc.body.volume == pytest.approx(20 ** 3)


def test_two_shares_with_different_answers(tmp_path, share):  # noqa: F811
    part = _saved_block(tmp_path / "Block.oswprt", 10)
    _saved_block(share.folder / "Block.oswprt", 20)
    _saved_block(share.other / "Block.oswprt", 30)
    f = tmp_path / "two.oswasm"
    f.write_text(json.dumps({"format": "openswx-assembly", "version": 1, "name": "two", "mates": [], "components": [
        {"name": f"Block-{i}", "part": part, "x": [0.0] * 6, "fixed": True, "file": file}
        for i, file in enumerate((HOST + "/Block.oswprt", OTHER + "/Block.oswprt"), 1)]}), encoding="utf-8")
    share.touched.clear()
    assert {s["share"] for s in ui("open_part", path=str(f))["shares"]} == {PARTS, LIB}
    left = ui("open_part", path=str(f), network_shares={PARTS: "skip"})
    assert [s["share"] for s in left["shares"]] == [LIB] and share.touched == []  # (one that is missing: asked again)
    ui("open_part", path=str(f), network_shares={PARTS: "skip", LIB: "once"})
    assert [round(c.doc(S.APP.documents).body.volume) for c in S.APP.asm.components] == [10 ** 3, 30 ** 3]
    assert not any(t.lower().startswith(HOST) for t in share.touched)


def test_a_share_named_by_a_file_on_an_allowed_one_is_asked_about_next(tmp_path, share):  # noqa: F811
    _saved_block(share.other / "Block.oswprt", 30)
    inner = _native_part(share.folder, "Inner", OTHER + "/Block.oswprt")
    kit = _oswasm(tmp_path, HOST + "/Inner.oswprt", json.loads(inner.read_text(encoding="utf-8")) | {"features": []})
    share.touched.clear()
    first = ui("open_part", path=kit)
    assert [s["share"] for s in first["shares"]] == [PARTS] and share.touched == []
    second = ui("open_part", path=kit, network_shares={PARTS: "once"})
    assert [s["share"] for s in second["shares"]] == [LIB]
    assert "kit" not in S.APP.documents and not any("other.invalid" in t for t in share.touched)
    ui("open_part", path=kit, network_shares={PARTS: "once", LIB: "once"})
    assert _component_volume() == pytest.approx(30 ** 3)


def test_a_solidworks_file_needs_an_allowed_share_not_only_a_used_one(tmp_path, share, monkeypatch):  # noqa: F811
    _good_part(share.folder)
    monkeypatch.setattr(S._TL, "origin", "ui", raising=False)
    shares.remember(HOST + "/any.sldprt")
    (tmp_path / "local").mkdir()  # (a part of that name below the assembly's folder would do, without asking)
    path = _tree(tmp_path / "local", HOST + "/cyl.SLDPRT")
    share.touched.clear()
    r = ui("open_part", path=path)
    assert r.get("shares") == [{"share": PARTS, "files": 1, "examples": ["cyl.SLDPRT"]}], r
    assert share.touched == []
    r = ui("open_part", path=path, network_shares={PARTS: "always"})
    assert [c["name"] for c in r["model"]["components"]] == ["cyl-1"]
    new_session(monkeypatch)
    assert "needs" not in ui("open_part", path=path)


def test_every_way_the_user_opens_a_file(kit, tmp_path, share, monkeypatch):  # noqa: F811
    drawing = tmp_path / "d.oswdrw"
    drawing.write_text(json.dumps({"format": "openswx-drawing", "version": 1, "model": HOST + "/Block.oswprt",
                                   "drawing": {}}), encoding="utf-8")
    assert ui("open_part", path=str(drawing))["needs"] == "network_shares"
    job = ui("start_job", name="open_part", args={"path": kit})["id"]
    for _ in range(200):
        st = ui("job_status", id=job)
        if st["state"] != "running":
            break
        time.sleep(0.05)
    assert st["result"]["needs"] == "network_shares"
    S.new_assembly("Mine")
    assert ui("insert_component", source=kit)["needs"] == "network_shares" and S.APP.asm.components == []
    assert share.touched == []
    ui("insert_component", source=kit, network_shares={PARTS: "once"})
    assert share.touched and len(S.APP.asm.components) == 1


def _recovered(monkeypatch, file, kind: str) -> list:
    """`file` is what list_recovered finds, under the id "x1". Returns the ids whose copy is removed."""
    from openswx.system import recovery
    entry = {"id": "x1", "name": Path(file).stem, "kind": kind, "path": None, "file": str(file), "saved": 1}
    gone = []
    monkeypatch.setattr(recovery, "recovered", lambda: [entry])
    monkeypatch.setattr(recovery, "discard", gone.append)
    return gone


def test_a_recovered_assembly_keeps_the_parts_it_was_autosaved_with(kit, share, monkeypatch):  # noqa: F811
    """They can hold changes that were never saved to the parts' files, and the autosaved copy is removed: the files
    are not read in their place, so there is nothing to ask. Opening the assembly's own file still asks."""
    gone = _recovered(monkeypatch, kit, "assembly")
    r = ui("recover_document", id="x1", network_shares={PARTS: "once"})  # (an answer changes nothing)
    assert "needs" not in r and gone == ["x1"] and share.touched == []
    assert _component_volume() == pytest.approx(10 ** 3)
    assert "Block-1" in r["warning"] and "autosaved" in r["warning"]
    assert ui("open_part", path=kit)["needs"] == "network_shares"


def test_a_recovered_part_asks_for_the_files_it_has_no_copy_of(tmp_path, share, monkeypatch):  # noqa: F811
    _saved_block(share.folder / "Block.oswprt", 20)
    host = _native_part(tmp_path, "host", HOST + "/Block.oswprt")
    share.touched.clear()
    gone = _recovered(monkeypatch, host, "part")
    r = ui("recover_document", id="x1")
    assert r["needs"] == "network_shares" and r["shares"][0]["share"] == PARTS
    assert share.touched == [] and gone == [] and "host" not in S.APP.documents
    r = ui("recover_document", id="x1", network_shares={PARTS: "once"})
    assert "needs" not in r and "warning" not in r and gone == ["x1"] and share.touched
    assert S.APP.active_doc.body.volume == pytest.approx(20 ** 3)


def test_a_recovered_assembly_asks_for_what_its_parts_insert(tmp_path, share, monkeypatch):  # noqa: F811
    _saved_block(share.folder / "Block.oswprt", 20)
    host = _native_part(tmp_path, "host", HOST + "/Block.oswprt")
    f = _oswasm(tmp_path, OTHER + "/host.oswprt", json.loads(host.read_text(encoding="utf-8")))
    share.touched.clear()
    _recovered(monkeypatch, f, "assembly")
    r = ui("recover_document", id="x1")
    assert [s["share"] for s in r["shares"]] == [PARTS] and share.touched == []  # (not the component's own file)
    ui("recover_document", id="x1", network_shares={PARTS: "once"})
    assert _component_volume() == pytest.approx(20 ** 3)


@pytest.mark.parametrize("who", [ui, agent])
@pytest.mark.parametrize("name", ["kit.oswasm", "kit.SLDASM", "kit.oswdrw", "kit.slddrw"])
def test_a_file_that_cannot_replace_a_part_is_refused_without_a_question(kit, tmp_path, share, who, name):  # noqa: F811
    ui("new_assembly", name="Mine")
    c = ui("insert_component", source=str(tmp_path / "Block.oswprt"))["component"]
    if name != "kit.oswasm":
        (tmp_path / name).write_text(Path(kit).read_text(encoding="utf-8"), encoding="utf-8")
    share.touched.clear()
    with pytest.raises(S.CommandError, match="is an assembly" if "asm" in name.lower() else "is a drawing"):
        who("replace_component", name=c, source=str(tmp_path / name))
    assert share.touched == [] and _asked() == [] and _component_volume() == pytest.approx(10 ** 3)


def test_an_open_assembly_replaces_a_component(kit, tmp_path, share):  # noqa: F811
    """What the refusal of an assembly's file says to do."""
    ui("open_part", path=kit, network_shares={PARTS: "skip"})
    ui("new_assembly", name="Mine")
    c = ui("insert_component", source=str(tmp_path / "Block.oswprt"))["component"]
    assert ui("replace_component", name=c, source="kit")["replaced"] == [c]
    assert S.APP.asm.components[0].is_subassembly and _component_volume() == pytest.approx(10 ** 3)


ON_WINDOWS = pytest.mark.skipif(os.name != "nt", reason="only Windows has paths on a share: elsewhere \\host\\x is a file's name")


@pytest.mark.parametrize("stored,share_name", [
    pytest.param(r"\\Nowhere.INVALID/Parts\Block.oswprt", PARTS, marks=ON_WINDOWS),
    pytest.param(r"\\nowhere.invalid.\parts. \Block.oswprt", PARTS, marks=ON_WINDOWS),
    pytest.param(r"\\nowhere.invalid@SSL\parts\Block.oswprt", r"\\nowhere.invalid@ssl\parts", marks=ON_WINDOWS),
    (r"\\?\UNC\nowhere.invalid\parts\Block.oswprt", None), (r"\\.\UNC\nowhere.invalid\parts\Block.oswprt", None),
    ("\\\\files\u202elocal\\parts\\Block.oswprt", None), ("\\\\n\u043ewhere.invalid\\parts\\Block.oswprt", None),
    ("\\\\good.example \\\\x\\parts\\Block.oswprt", None), ("\\\\a@b\\parts\\Block.oswprt", None)])
def test_the_question_names_the_real_server(tmp_path, share, stored, share_name):  # noqa: F811
    part = _saved_block(tmp_path / "Block.oswprt", 10)
    share.touched.clear()
    r = ui("open_part", path=_oswasm(tmp_path, stored, part))
    assert [s["share"] for s in r.get("shares", [])] == ([share_name] if share_name else [])
    assert share.touched == [] and (share_name or r["missing_files"] == ["Block-1"])


def test_a_question_is_limited(tmp_path, share):  # noqa: F811
    names = [f"//host{i}.invalid/s/{'long' * 60}\n{i}.oswprt" for i in range(25)] + [f"//host0.invalid/s/{i}.oswprt" for i in range(6)]
    f = tmp_path / "many.oswasm"
    f.write_text(json.dumps({"format": "openswx-assembly", "version": 1, "name": "many", "mates": [], "components": [
        {"name": f"C-{i}", "part": {}, "x": [0.0] * 6, "file": n} for i, n in enumerate(names)]}), encoding="utf-8")
    got = ui("open_part", path=str(f))["shares"]
    assert len(got) == 20 and got[0]["files"] == 7 and len(got[0]["examples"]) == 3
    assert all(len(e) <= 80 and e.isprintable() for s in got for e in s["examples"])
    assert share.touched == []


@pytest.mark.parametrize("answers", [{PARTS: "yes"}, {r"C:\x": "once"}, {r"\\?\UNC\a\b": "always"}])
def test_an_answer_that_makes_no_sense_is_refused(kit, share, answers):  # noqa: F811
    with pytest.raises(S.CommandError):
        ui("open_part", path=kit, network_shares=answers)
    assert share.touched == [] and not shares.allowed_path().exists()


def test_the_user_takes_a_share_back(kit, share, monkeypatch):  # noqa: F811
    ui("open_part", path=kit, network_shares={PARTS: "always"})
    assert ui("allowed_network_shares")["shares"] == [{"share": PARTS, "always": True, "used": False}]
    assert ui("allowed_network_shares", forget=[PARTS])["shares"] == []
    new_session(monkeypatch)
    assert ui("open_part", path=kit)["needs"] == "network_shares"
    (shares.path().parent / "recent.json").write_text(json.dumps([{"path": HOST + "/a.oswprt", "opened_at": 1}]))
    assert "needs" in ui("open_part", path=kit)  # (a file in Recent does not bring a forgotten share back)


def test_every_share_in_the_list_can_be_taken_back(share, monkeypatch):  # noqa: F811
    """Also one the user is never asked about, and what an earlier version or a hand wrote in shares.json."""
    kept = ["\\\\m\u00fcller\\x", "\\\\Server\\Parts", "\\\\server.\\parts", "//server/lib", "\\\\a b\\c", "\\\\?\\UNC\\s\\p", "text", ""]
    recent = "\\\\b\u00fcro\\y"
    shares.path().parent.mkdir(parents=True, exist_ok=True)
    shares.path().write_text(json.dumps(kept), encoding="utf-8")
    (shares.path().parent / "recent.json").write_text(json.dumps([{"path": recent + "\\a.oswprt", "opened_at": 1}]), encoding="utf-8")
    shown = [s["share"] for s in ui("allowed_network_shares")["shares"]]
    assert {kept[0], kept[1], recent} <= set(shown)
    for i, x in enumerate(shown):
        assert [s["share"] for s in ui("allowed_network_shares", forget=[x])["shares"]] == shown[i + 1:]
    new_session(monkeypatch)
    assert ui("allowed_network_shares")["shares"] == []
    assert not shares.may_read(kept[0] + "\\a.oswprt") and not shares.may_read(recent + "\\a.oswprt")
    with pytest.raises(S.CommandError, match="as they are listed"):
        ui("allowed_network_shares", forget=["C:\\x"])


def test_the_answer_is_not_recorded(kit):
    S.APP.log.clear()
    ui("open_part", path=kit)
    assert not [e for e in S.APP.log if e.get("command") == "open_part"]
    ui("open_part", path=kit, network_shares={PARTS: "once"})
    assert "network_shares" not in json.dumps(S.APP.asm.journal)


# ----------------------------------------------------------------------------------------------- an agent


def _asked() -> list[dict]:
    return ui("network_share_requests")["requests"]


def test_an_agents_open_waits_for_the_user(kit, share):  # noqa: F811
    r = agent("open_part", path=kit)
    assert (r["needs"], r["waiting_for"]) == ("network_shares", "user") and r["shares"][0]["share"] == PARTS
    assert "do not work around" in r["message"] and "This openswx has no window open" in r["message"]
    [q] = _asked()
    assert (q["asked_by"], q["file"], q["path"], q["shares"]) == ("agent", "kit.oswasm", kit, r["shares"])
    assert agent("open_part", path=kit)["waiting_for"] == "user" and [x["id"] for x in _asked()] == [q["id"]]
    assert share.touched == [] and "kit" not in S.APP.documents
    shareask.window(1)
    try:
        assert "has been asked in the openswx window" in agent("open_part", path=kit)["message"]
    finally:
        shareask.window(-1)


@pytest.mark.parametrize("answer,side", [("once", 20), ("always", 20), ("skip", 10)])
def test_the_agent_goes_on_with_the_users_answer(kit, share, answer, side):  # noqa: F811
    agent("open_part", path=kit)
    assert ui("answer_network_share_request", id=_asked()[0]["id"], network_shares={PARTS: answer}) == {"requests": []}
    r = agent("open_part", path=kit)
    assert "needs" not in r and _component_volume() == pytest.approx(side ** 3)
    assert ("network share" in r.get("warning", "")) == (answer == "skip")
    assert shares.allowed_path().exists() == (answer == "always") and not shares.path().exists()


def test_a_refusal_is_final_for_that_file(kit, share):  # noqa: F811
    agent("open_part", path=kit)
    ui("answer_network_share_request", id=_asked()[0]["id"], refuse=True)
    for _ in range(2):
        with pytest.raises(S.CommandError, match="the user refused"):
            agent("open_part", path=kit)
    assert _asked() == [] and share.touched == []


def test_an_answer_does_not_carry_over(kit, tmp_path, share):  # noqa: F811
    agent("open_part", path=kit)
    ui("answer_network_share_request", id=_asked()[0]["id"], network_shares={PARTS: "once"})
    other = tmp_path / "other.oswasm"
    other.write_bytes(Path(kit).read_bytes())
    assert agent("open_part", path=str(other))["waiting_for"] == "user"  # another file
    d = json.loads(Path(kit).read_text(encoding="utf-8"))
    Path(kit).write_text(json.dumps({**d, "note": 1}), encoding="utf-8")
    assert agent("open_part", path=kit)["waiting_for"] == "user"  # the file has changed
    d["components"][0]["file"] = OTHER + "/Block.oswprt"
    Path(kit).write_text(json.dumps(d), encoding="utf-8")
    old = {q["path"]: q["id"] for q in _asked()}[kit]
    assert agent("open_part", path=kit)["shares"][0]["share"] == LIB  # another share, in place of the older request
    assert len(_asked()) == 2 and share.touched == []
    with pytest.raises(S.CommandError, match="not open any more"):
        ui("answer_network_share_request", id=old, network_shares={PARTS: "once"})


def test_the_requests_are_limited_and_go_when_the_user_opens_the_file(kit, tmp_path, share):  # noqa: F811
    for i in range(5):
        f = tmp_path / f"k{i}.oswasm"
        f.write_bytes(Path(kit).read_bytes())
        agent("open_part", path=str(f))
    with pytest.raises(S.CommandError, match="already has 5 questions"):
        agent("open_part", path=kit)
    ui("open_part", path=str(tmp_path / "k0.oswasm"), network_shares={PARTS: "skip"})
    assert len(_asked()) == 4 and agent("open_part", path=kit)["waiting_for"] == "user"
    assert share.touched == []


def test_only_the_user_answers(kit, tmp_path, share):  # noqa: F811
    agent("open_part", path=kit)
    rid = _asked()[0]["id"]
    answer = {"id": rid, "network_shares": {PARTS: "always"}}
    allowed = {"path": kit, "network_shares": {PARTS: "once"}}
    for name, args in (("answer_network_share_request", answer), ("network_share_requests", {}),
                       ("allowed_network_shares", {"forget": [PARTS]}), ("open_part", allowed)):
        for route, a in ((name, args), ("batch", {"commands": [{"name": name, "args": args}]}),
                         ("start_job", {"name": name, "args": args}),
                         ("batch", {"commands": [{"name": "start_job", "args": {"name": name, "args": args}}]})):
            with pytest.raises(S.CommandError):
                agent(route, **a)
    macro = tmp_path / "m.py"  # (one an agent wrote, run by the user)
    macro.write_text(f"S.call('answer_network_share_request', {answer!r}, 'ui')\n", encoding="utf-8")
    with pytest.raises(S.CommandError, match="for the user"):
        ui("run_macro", path=str(macro))
    assert len(_asked()) == 1 and share.touched == [] and not shares.allowed_path().exists()


def test_an_agents_batch_and_job_ask_as_well(kit, share):  # noqa: F811
    with pytest.raises(S.CommandError, match="Only the user can answer"):
        agent("batch", commands=[{"name": "open_part", "args": {"path": kit}}])
    assert len(_asked()) == 1 and share.touched == [] and "kit" not in S.APP.documents


def test_what_an_agent_names_itself_is_not_remembered(kit, tmp_path, share):  # noqa: F811
    """Only the user makes a share a known one."""
    S.new_part("Mine")
    assert agent("insert_part", path=HOST + "/Block.oswprt")["waiting_for"] == "user" and share.touched == []
    ui("answer_network_share_request", id=_asked()[0]["id"], network_shares={PARTS: "once"})
    agent("insert_part", path=HOST + "/Block.oswprt")
    assert S.APP.doc.body.volume == pytest.approx(20 ** 3)
    S.new_assembly("A")
    agent("insert_component", source=HOST + "/Block.oswprt")
    agent("save_part", path=str(tmp_path / "A.oswasm"))
    assert not shares.path().exists() and not shares._seen
    assert agent("open_part", path=kit)["waiting_for"] == "user"


# ------------------------------------------------------------------------------- a path that an agent names itself

AT = HOST + "/new.oswprt"
NAMED = [("open_part", {"path": AT}, "read"), ("insert_part", {"path": AT}, "read"), ("import_file", {"path": HOST + "/a.step"}, "read"),
         ("insert_component", {"source": AT}, "read"), ("add_decal", {"image": HOST + "/a.png", "face": "Face1"}, "read"),
         ("insert_library_feature", {"name": HOST + "/a.oswlib"}, "read"), ("compare_documents", {"a": AT, "b": "Mine"}, "read"),
         ("import_dxf", {"path": HOST + "/a.dxf"}, "read"), ("pdm_check_in", {"path": AT}, "read"),
         ("edit_feature", {"name": "Sketch1", "params": {"path": AT}}, "read"),
         ("export_file", {"path": HOST + "/a.step"}, "write"), ("save_part", {"path": AT}, "write"),
         ("export_bom", {"path": HOST + "/a.csv"}, "write"), ("build_files", {"folder": HOST + "/out"}, "write"),
         ("export_script", {"path": HOST + "/plate.py"}, "write"), ("pdm_set_vault", {"path": HOST + "/vault"}, "read and write"),
         ("pdm_get_version", {"name": "a.oswprt", "dest_dir": HOST + "/out"}, "write")]


@pytest.fixture
def contacts(share, monkeypatch):  # noqa: F811
    """Every path on a share that is given to the system, in any call that opens, lists, makes or follows one."""
    import os
    import sys
    seen, on = [], [True]

    def hook(event, args):
        if on[0] and event.startswith(("open", "os.", "shutil.", "glob.")):
            seen.extend(str(a) for a in args if isinstance(a, (str, os.PathLike)) and shares.share_of(a) is not None)
    sys.addaudithook(hook)
    for name in ("realpath", "islink", "isfile", "isdir"):
        real = getattr(os.path, name)
        monkeypatch.setattr(os.path, name, lambda p, *a, real=real, **kw: (hook("os.path", (p,)), real(p, *a, **kw))[1])
    yield lambda: seen + share.touched
    on[0] = False


@pytest.mark.parametrize("name,args,access", NAMED, ids=[n for n, _, _ in NAMED])
@pytest.mark.parametrize("how", ["alone", "batch", "job", "job of a batch"])
def test_the_user_is_asked_about_a_path_an_agent_names(share, contacts, name, args, access, how):  # noqa: F811
    S.new_part("Mine")
    one = {"name": name, "args": args}
    both = {"commands": [{"name": "new_part", "args": {"name": "Other"}}, one]}
    call = {"alone": (name, args), "batch": ("batch", both), "job": ("start_job", one),
            "job of a batch": ("start_job", {"name": "batch", "args": both})}[how]
    r = S.call(call[0], call[1], "agent")
    assert (r["needs"], r["waiting_for"]) == ("network_shares", "user") and "job" not in r and "id" not in r
    assert f"it would {access} " in r["message"] and "do not work around" in r["message"]
    [q] = _asked()
    path = next(v for v in (*args.values(), *(args.get("params") or {}).values()) if isinstance(v, str) and v.startswith("//"))
    assert q["asked_by"] == "agent" and q["paths"] == [{"access": access, "path": path}] and q["shares"][0]["share"] == PARTS
    assert contacts() == [] and "Other" not in S.APP.documents
    S.call(call[0], call[1], "agent")
    assert len(_asked()) == 1
    ui("answer_network_share_request", id=q["id"], refuse=True)
    with pytest.raises(S.CommandError, match="the user refused"):
        S.call(call[0], call[1], "agent")
    assert contacts() == [] and _asked() == []


def test_every_command_of_an_agent_asks_about_a_path_in_any_argument(share, contacts):  # noqa: F811
    """Whatever the command and the argument: only words to read, listed in WORDS, are left out."""
    import inspect
    S.new_part("Mine")
    n = 0
    for name, meta in list(S.COMMANDS.items()):
        if not meta["mcp"] or name in ("batch", "start_job"):
            continue
        for arg in inspect.signature(meta["fn"]).parameters:
            if arg in shareask.WORDS or arg == "network_shares":
                continue
            args = {arg: HOST + "/a.oswprt"}
            with S.serving():
                r = shareask.about_paths(name, args)
            assert r and r["waiting_for"] == "user", (name, arg)
            shareask._open.clear()
            n += 1
    assert n > 500 and contacts() == []


def test_the_answer_is_for_that_path_and_that_use(share, tmp_path):  # noqa: F811
    _saved_block(share.folder / "Block.oswprt", 20)
    _saved_block(share.folder / "Other.oswprt", 30)
    agent("open_part", path=HOST + "/Block.oswprt")
    ui("answer_network_share_request", id=_asked()[0]["id"], network_shares={PARTS: "once"})
    assert "needs" not in agent("open_part", path=r"\\NOWHERE.invalid\parts\Block.oswprt")
    assert S.APP.doc.body.volume == pytest.approx(20 ** 3)
    assert agent("save_part")["waiting_for"] == "user" and _asked()[0]["paths"][0]["access"] == "write"  # (it was asked to read)
    assert agent("open_part", path=HOST + "/Other.oswprt")["waiting_for"] == "user" and len(_asked()) == 2
    ui("allowed_network_shares", forget=[PARTS])
    S.APP.documents.clear()
    assert agent("open_part", path=HOST + "/Block.oswprt")["waiting_for"] == "user"


def test_saving_an_assembly_asks_for_the_parts_it_writes_too(share, tmp_path):  # noqa: F811
    _saved_block(share.folder / "Block.oswprt", 20)
    agent("open_part", path=HOST + "/Block.oswprt")
    ui("answer_network_share_request", id=_asked()[0]["id"], network_shares={PARTS: "once"})  # (to read it)
    agent("open_part", path=HOST + "/Block.oswprt")
    S.APP.doc.view_only = None  # (the stand-in for a share cannot say that the file may be written)
    agent("set_custom_property", name="Note", value="1")
    agent("new_assembly", name="A")
    agent("insert_component", source="Block")
    before = (share.folder / "Block.oswprt").read_bytes()
    assert agent("save_part", path=str(tmp_path / "A.oswasm"))["waiting_for"] == "user"
    assert _asked()[0]["paths"][0]["access"] == "write" and not (tmp_path / "A.oswasm").exists()
    assert (share.folder / "Block.oswprt").read_bytes() == before


def test_over_mcp_and_in_a_job_the_agent_goes_on_after_the_answer(share):  # noqa: F811
    import asyncio

    from openswx.server.mcp_server import build_mcp
    from openswx.system import jobs
    _saved_block(share.folder / "Block.oswprt", 20)
    mcp, path = build_mcp(), HOST + "/Block.oswprt"

    def tool(name, args):
        return str(asyncio.run(mcp.call_tool(name, args)))
    assert "Only the user can answer" in tool("open_part", {"path": path}) and share.touched == []
    ui("answer_network_share_request", id=_asked()[0]["id"], network_shares={PARTS: "once"})
    job = agent("start_job", name="open_part", args={"path": path})
    until = time.monotonic() + 30
    while jobs.get(job["id"])["state"] == "running" and time.monotonic() < until:
        time.sleep(0.02)
    assert jobs.get(job["id"])["state"] == "done" and "Block" in S.APP.documents
    S.APP.documents.clear()
    assert "waiting_for" not in tool("open_part", {"path": path}) and "Block" in S.APP.documents


def test_always_and_a_share_the_user_works_on_are_not_asked_about(share, monkeypatch):  # noqa: F811
    _saved_block(share.folder / "Block.oswprt", 20)
    agent("open_part", path=HOST + "/Block.oswprt")
    ui("answer_network_share_request", id=_asked()[0]["id"], network_shares={PARTS: "always"})
    new_session(monkeypatch)
    assert "needs" not in agent("open_part", path=HOST + "/Block.oswprt") and _asked() == []
    ui("allowed_network_shares", forget=[PARTS])
    S.APP.documents.clear()
    ui("open_part", path=HOST + "/Block.oswprt")
    S.APP.documents.clear()
    assert "needs" not in agent("open_part", path=HOST + "/Block.oswprt")


def _user_works_on(share, name="Mine.oswprt"):  # noqa: F811
    """The user opens a file of their own on the share, which makes the share a known one."""
    _saved_block(share.folder / name, 5)
    ui("open_part", path=f"{HOST}/{name}")
    assert shares.may_read(HOST + "/x")


def _refuse():
    ui("answer_network_share_request", id=_asked()[-1]["id"], refuse=True)


@pytest.mark.parametrize("first", ["the refusal", "the use"])
@pytest.mark.parametrize("name,args", [("open_part", {}), ("save_part", {}), ("export_bom", {})])
def test_a_refused_path_stays_refused_when_the_share_is_used(share, name, args, first):  # noqa: F811
    _saved_block(share.folder / "Other.oswprt", 20)
    S.new_assembly("A") if name == "export_bom" else S.new_part("P")
    args = {"path": HOST + ("/Other.csv" if name == "export_bom" else "/Other.oswprt")}
    assert agent(name, **args)["waiting_for"] == "user"
    for step in ([_refuse, lambda: _user_works_on(share)][:: 1 if first == "the refusal" else -1]):
        step()
    for a in (args, {"path": args["path"].replace("/O", "/./O") + ("/." if name == "open_part" else "")}):
        with pytest.raises(S.CommandError, match="the user refused"):
            agent(name, **a)
        with pytest.raises(S.CommandError, match="the user refused"):
            agent("batch", commands=[{"name": name, "args": a}])
    ui("allowed_network_shares", forget=[PARTS])
    with pytest.raises(S.CommandError, match="the user refused"):
        agent(name, **args)
    agent("open_part", path=HOST + "/Third.oswprt")
    ui("answer_network_share_request", id=_asked()[0]["id"], network_shares={PARTS: "always"})  # (after the refusal)
    assert shareask.about_paths(name, args) is None


def test_a_refusal_ends_with_a_later_answer_for_the_same_path(share):  # noqa: F811
    _saved_block(share.folder / "Block.oswprt", 20)
    one = {"name": "open_part", "args": {"path": HOST + "/Block.oswprt"}}
    agent("batch", commands=[one, {"name": "import_file", "args": {"path": HOST + "/b.step"}}])
    agent("open_part", **one["args"])
    both, single = _asked()
    ui("answer_network_share_request", id=single["id"], refuse=True)
    with pytest.raises(S.CommandError, match="the user refused"):
        agent("open_part", **one["args"])
    ui("answer_network_share_request", id=both["id"], network_shares={PARTS: "once"})
    assert "needs" not in agent("open_part", **one["args"])


def test_a_refusal_to_read_is_none_to_write_but_covers_both(share):  # noqa: F811
    S.new_part("P")
    agent("open_part", path=HOST + "/v")
    _refuse()
    assert agent("save_part", path=HOST + "/v.oswprt")["waiting_for"] == "user"
    with pytest.raises(S.CommandError, match="the user refused"):
        agent("pdm_set_vault", path=HOST + "/v")


@pytest.mark.parametrize("text", ["x.step/.", "./x.step", "a/../x.step", "x.step.", "X.STEP ", "x.step::$DATA", "/x.step", ".\\x.step\\"])
def test_another_spelling_of_a_refused_path_is_the_same(share, text):  # noqa: F811
    agent("import_file", path=HOST + "/x.step")
    _refuse()
    with pytest.raises(S.CommandError, match="the user refused"):
        agent("import_file", path=HOST + "/" + text)
    assert _asked() == []


@pytest.mark.parametrize("first", ["the refusal", "the use"])
def test_a_refused_file_stays_refused_when_the_share_is_used(kit, tmp_path, share, first):  # noqa: F811
    agent("open_part", path=kit)
    for step in ([_refuse, lambda: _user_works_on(share)][:: 1 if first == "the refusal" else -1]):
        step()
    share.touched.clear()
    S.APP.documents.clear()
    (tmp_path / "outer").mkdir()
    outer = _oswasm(tmp_path / "outer", kit, json.loads(Path(kit).read_text(encoding="utf-8")))
    S.new_assembly("A")
    for name, args in (("open_part", {"path": kit}), ("insert_component", {"source": kit}), ("open_part", {"path": outer}),
                       ("batch", {"commands": [{"name": "open_part", "args": {"path": kit}}]})):
        with pytest.raises(S.CommandError, match="the user refused"):
            S.call(name, args, "agent")
    assert not [t for t in share.touched if t.endswith("Block.oswprt")]
    shares.allow_always(PARTS)  # (in another openswx, say)
    assert "needs" not in agent("open_part", path=kit) and _component_volume() == pytest.approx(20 ** 3)


def test_a_refused_part_is_not_inserted_either(tmp_path, share):  # noqa: F811
    _saved_block(share.folder / "Block.oswprt", 20)
    f = _native_part(tmp_path, "Mine", HOST + "/Block.oswprt")
    agent("open_part", path=str(f))
    _refuse()
    _user_works_on(share)
    S.new_part("Host")
    for name, args in (("insert_part", {"path": str(f)}), ("compare_documents", {"a": "Host", "b": str(f)})):
        with pytest.raises(S.CommandError, match="the user refused"):
            agent(name, **args)


def test_a_file_that_names_a_refused_path_is_not_opened(kit, share):  # noqa: F811
    agent("open_part", path=HOST + "/Block.oswprt")
    _refuse()
    _user_works_on(share)
    with pytest.raises(S.CommandError, match="the user refused"):
        agent("open_part", path=kit)


@pytest.mark.parametrize("first", ["the answer", "the use"])
def test_without_them_is_not_turned_into_with_them(kit, share, first):  # noqa: F811
    agent("open_part", path=kit)
    skip = {"id": _asked()[0]["id"], "network_shares": {PARTS: "skip"}}
    if first == "the answer":
        ui("answer_network_share_request", **skip)
        _user_works_on(share)
        S.APP.documents.clear()
        assert agent("open_part", path=kit)["waiting_for"] == "user" and "kit" not in S.APP.documents
    else:
        _user_works_on(share)
        with pytest.raises(S.CommandError, match="in use"):
            ui("answer_network_share_request", **skip)
    ui("answer_network_share_request", id=_asked()[0]["id"], network_shares={PARTS: "once"})
    assert "needs" not in agent("open_part", path=kit)


def test_many_paths_are_asked_about_a_few_at_a_time(share):  # noqa: F811
    cmds = [{"name": "import_file", "args": {"path": f"{HOST}/{i}.step"}} for i in range(13)]
    for left in (10, 3):
        agent("batch", commands=cmds)
        [q] = _asked()
        assert len(q["paths"]) == left
        ui("answer_network_share_request", id=q["id"], network_shares={PARTS: "once"})


@pytest.mark.parametrize("path", ["//?/UNC/nowhere.invalid/parts/a.step", "//./pipe/x", "//h\u00f6st/s/a.step", HOST + "/" + "a" * 1001])
def test_a_path_nobody_can_be_asked_about_is_refused(share, contacts, path):  # noqa: F811
    with pytest.raises(S.CommandError, match="not a path openswx follows|not a usable"):
        agent("import_file", path=path)
    assert _asked() == [] and contacts() == []


def test_the_users_own_paths_are_not_asked_about(share):  # noqa: F811
    _saved_block(share.folder / "Block.oswprt", 20)
    assert "needs" not in ui("open_part", path=HOST + "/Block.oswprt")


def test_a_stored_vault_on_a_share_is_asked_about_after_a_restart(share, contacts, monkeypatch, tmp_path):  # noqa: F811
    from openswx.commands.more.common import openswx_home
    openswx_home().mkdir(parents=True, exist_ok=True)
    (openswx_home() / "pdm.json").write_text(json.dumps({"vault": PARTS + "\\vault"}), encoding="utf-8")
    for name, args in (("pdm_list", {}), ("pdm_check_out", {"name": "a.oswprt"}), ("pdm_history", {"name": "a.oswprt"}),
                       ("batch", {"commands": [{"name": "pdm_search", "args": {"text": "a"}}]}), ("start_job", {"name": "pdm_list"})):
        assert agent(name, **args)["waiting_for"] == "user", name
        [q] = _asked()
        assert q["paths"] == [{"access": "read and write", "path": PARTS + "\\vault"}]
        shareask._open.clear()
    assert contacts() == []
    agent("pdm_list")
    ui("answer_network_share_request", id=_asked()[0]["id"], network_shares={PARTS: "once"})
    assert shareask.about_paths("pdm_list", {}) is None
    (openswx_home() / "pdm.json").write_text(json.dumps({"vault": str(tmp_path / "vault")}), encoding="utf-8")
    assert agent("pdm_list")["files"] == []


def test_words_are_no_paths(share):  # noqa: F811
    S.new_part("Mine")
    agent("set_custom_property", name="Note", value="//server/share is where it is")
    assert _asked() == []


# ------------------------------------------------------------------------------------- a Python script of the user's


@pytest.fixture
def script(monkeypatch):
    """This thread runs a script: it calls the commands itself, and nobody else gets the results."""
    monkeypatch.delattr(S._TL, "origin", raising=False)
    monkeypatch.setattr(S._TL, "served", False, raising=False)
    monkeypatch.setattr(S._TL, "answers", {}, raising=False)


@pytest.fixture
def mine(tmp_path, share):  # noqa: F811
    _saved_block(share.folder / "Block.oswprt", 20)
    f = _native_part(tmp_path, "Mine", HOST + "/Block.oswprt")
    share.touched.clear()
    return f


@pytest.mark.parametrize("declared", [False, True])
def test_a_script_hears_that_nothing_was_opened_and_the_file_stays(mine, share, script, declared):  # noqa: F811
    if declared:
        S.run_as_user()
    before = mine.read_bytes()
    with pytest.raises(S.CommandError, match="was not opened.*run_as_user"):
        S.open_part(str(mine))
    with pytest.raises(S.CommandError, match="was not opened"):
        S.call("open_part", {"path": str(mine)})
    with pytest.raises(S.CommandError, match="no document is open"):
        S.save_part(str(mine))
    assert mine.read_bytes() == before and share.touched == [] and shareask.requests() == []


@pytest.mark.parametrize("answer,volume", [("once", 8000), ("always", 8000), ("skip", None)])
def test_a_script_answers_at_its_start(mine, share, script, answer, volume):  # noqa: F811
    S.run_as_user(network_shares={PARTS: answer})
    S.open_part(str(mine))
    assert S.APP.doc.name == "Mine" and bool(share.touched) == (answer != "skip")
    if volume:
        assert S.APP.doc.body.volume == pytest.approx(volume)
    S.save_part(str(mine))
    assert HOST in mine.read_text(encoding="utf-8")
    assert shares.allowed_path().exists() == (answer == "always")


@pytest.mark.parametrize("answer", [None, "once"])
def test_a_job_of_a_script_has_its_answers(mine, share, script, answer):  # noqa: F811
    from openswx.system import jobs
    S.run_as_user(network_shares={PARTS: answer} if answer else None)
    job = S.start_job("open_part", {"path": str(mine)})
    until = time.monotonic() + 30
    while jobs.get(job["id"])["state"] == "running" and time.monotonic() < until:
        time.sleep(0.02)
    end = jobs.public(jobs.get(job["id"]))
    if answer:
        assert end["state"] == "done" and S.APP.doc.body.volume == pytest.approx(8000)
    else:
        assert end["state"] == "error" and "was not opened" in end["error"] and share.touched == []


def test_the_hint_for_scripts_is_given_once(mine, share, script, tmp_path):  # noqa: F811
    for call in (lambda: S.open_part(HOST + "/Block.oswprt"), lambda: S.open_part(str(mine)),
                 lambda: S.batch([{"name": "open_part", "args": {"path": HOST + "/Block.oswprt"}}]),
                 lambda: S.batch([{"name": "open_part", "args": {"path": str(mine)}}])):
        with pytest.raises(S.CommandError) as e:
            call()
        assert str(e.value).count("run_as_user") == 1


def test_a_script_that_says_so_writes_any_ending_and_path(script, tmp_path, share):  # noqa: F811
    S.new_part("Mine")
    with pytest.raises(S.CommandError, match="run_as_user"):
        S.export_script(str(tmp_path / "plate.txt.bat"))
    with pytest.raises(S.CommandError, match="run_as_user"):
        S.open_part(HOST + "/Block.oswprt")
    S.run_as_user()
    _saved_block(share.folder / "Block.oswprt", 20)
    S.open_part(HOST + "/Block.oswprt")
    S.build_files(str(tmp_path / "out"))
    assert (tmp_path / "out").is_dir()


def test_nothing_sent_to_openswx_can_say_it_is_the_user(mine, share):  # noqa: F811
    """run_as_user is no command, a script that openswx writes holds commands only, and a request that runs may not call it."""
    from openswx.server.mcp_server import build_mcp
    assert "run_as_user" not in S.COMMANDS and "run_as_user" not in str(build_mcp()._tool_manager.list_tools())
    for route, args in (("run_as_user", {}), ("batch", {"commands": [{"name": "run_as_user", "args": {}}]}),
                        ("start_job", {"name": "run_as_user", "args": {}})):
        with pytest.raises(S.CommandError):
            agent(route, **args)
    before = getattr(S._TL, "origin", None)
    S._TL.origin = "agent"
    try:
        with S.serving(), pytest.raises(S.CommandError, match="start yourself"):
            S.run_as_user()
        assert S.by_agent()
    finally:
        S._TL.origin = before
    agent("new_part", name='x"); S.run_as_user(); ("')
    agent("create_sketch", plane="Top")
    import ast
    code = agent("export_script")["script"]
    assert not [n for n in ast.walk(ast.parse(code)) if isinstance(n, ast.Attribute) and n.attr == "run_as_user"]


def test_the_part_made_on_demand_replaces_no_file(tmp_path):
    f = tmp_path / "a.oswprt"
    _saved_block(f, 3)
    before = f.read_bytes()
    S.APP.documents.clear()
    S.APP.active = None
    for who in (ui, agent):
        with pytest.raises(S.CommandError, match="no document is open"):
            who("save_part", path=str(f.with_suffix("")))
    assert f.read_bytes() == before
    ui("save_part", path=str(tmp_path / "new.oswprt"))
    ui("new_part", name="Empty")
    ui("save_part", path=str(f))
    assert json.loads(f.read_text(encoding="utf-8"))["features"] == []


def test_a_workspace_comes_first(kit, tmp_path, share, monkeypatch):  # noqa: F811
    monkeypatch.setenv("OPENSWX_WORKSPACE", str(tmp_path / "ws"))
    (tmp_path / "ws").mkdir()
    with pytest.raises(S.CommandError, match="outside the agent workspace"):
        agent("open_part", path=kit)
    inside = tmp_path / "ws" / "kit.oswasm"
    inside.write_bytes(Path(kit).read_bytes())
    r = agent("open_part", path=str(inside))
    assert "allowing the share would not let an agent read it" in r["warning"] and _component_volume() == pytest.approx(10 ** 3)
    assert _asked() == [] and share.touched == []


# ------------------------------------------------------------------------------------------------ the web API


def test_a_token_alone_is_not_the_user(kit, share):  # noqa: F811
    from openswx.server import security
    from openswx.server.web_server import create_app
    token, key = "t" * 40, "k" * 40
    app = create_app(mount_mcp=False, token=token, page_key=key)
    with TestClient(app, base_url="http://127.0.0.1:8765", follow_redirects=False) as c:
        def post(name, args, **headers):
            return c.post("/api/command", json={"name": name, "args": args}, headers=headers)
        bearer = {"Authorization": f"Bearer {token}"}
        forged = {"Cookie": f"{security.COOKIE}={token}"}
        for who in (bearer, forged, {"X-OpenSWX-Token": token}):
            assert post("open_part", {"path": kit}, **who).json()["result"]["waiting_for"] == "user"
            for name, args in (("network_share_requests", {}), ("run_macro", {"path": "x.py"}),
                               ("open_part", {"path": kit, "network_shares": {PARTS: "always"}}),
                               ("batch", {"commands": [{"name": "set_settings", "args": {}}]})):
                assert post(name, args, **who).status_code in (400, 403)
            assert c.get("/", headers=who).status_code == 401
        assert c.get(f"/?token={token}").status_code == 401  # (the token does not make a page the user's)
        assert c.get(f"/?token={token}&page={key}").status_code == 303
        assert c.get("/").status_code == 200  # (with the cookies of the whole link)
        [q] = post("network_share_requests", {}).json()["result"]["requests"]
        r = post("answer_network_share_request", {"id": q["id"], "network_shares": {PARTS: "once"}})
        assert r.json() == {"ok": True, "result": {"requests": []}, "version": S.APP.version}
    assert share.touched == []


def test_the_page_key_is_kept_and_is_not_the_token(tmp_path, monkeypatch):
    from openswx.server import security
    monkeypatch.setenv("OPENSWX_HOME", str(tmp_path))
    monkeypatch.delenv("OPENSWX_PAGE_KEY", raising=False)
    key = security.page_key()
    assert len(key) >= 32 and security.page_key() == key and key not in (security.user_token(), security.view_token())
    (tmp_path / "page_key").write_text("ITEM NO.,PART,DESCRIPTION,QTY\n1,Block,,1\n", encoding="ascii")
    made = security.page_key()
    assert "," not in made and len(made) >= 32 and made != key


def test_the_page_hears_of_requests(kit, monkeypatch):
    """The event stream carries them to the user's page, and not to a request that only has the token."""
    import asyncio
    from types import SimpleNamespace

    from openswx.server.web_server import create_app
    app = create_app(mount_mcp=False, token=None)
    events = next(r.endpoint for r in app.routes if getattr(r, "path", None) == "/api/events")

    async def first(user: bool) -> dict:
        async def gone():
            return False
        resp = await events(SimpleNamespace(scope={"openswx.user": user}, is_disconnected=gone), page="page-0001")
        text = await anext(resp.body_iterator)
        await resp.body_iterator.aclose()
        return json.loads(text.removeprefix("data: "))
    monkeypatch.setattr(shareask, "REVISION", [0])  # (as when there never was one)
    assert asyncio.run(first(True))["network_requests"] == []
    agent("open_part", path=kit)
    assert [q["file"] for q in asyncio.run(first(True))["network_requests"]] == ["kit.oswasm"]
    assert "network_requests" not in asyncio.run(first(False))


# ------------------------------------------------------------------------------------ without a window, at start


def test_the_command_line_opens_without_them_and_says_so(kit, share, capsys):  # noqa: F811
    from types import SimpleNamespace

    from openswx.shell import cli
    assert cli.run(SimpleNamespace(cmd="massprops", file=kit)) == 0
    out = capsys.readouterr()
    assert PARTS in out.err and "left out" in out.err and share.touched == []


def test_the_file_openswx_starts_with(kit, share):  # noqa: F811
    """There is no page yet: the question waits among the requests, and the page opens the file with the answer."""
    shareask.at_start(kit, ui("open_part", path=kit))
    [q] = _asked()
    assert (q["asked_by"], q["path"], q["shares"][0]["share"]) == ("user", kit, PARTS)
    with pytest.raises(S.CommandError, match="open the file with the answer"):
        ui("answer_network_share_request", id=q["id"], network_shares={PARTS: "once"})
    ui("open_part", path=q["path"], network_shares={PARTS: "skip"})
    assert _asked() == [] and share.touched == []


def test_a_script_says_what_to_do_with_each_share(kit, tmp_path, share):  # noqa: F811
    from openswx import api
    _saved_block(share.folder / "Block.oswprt", 20)
    f = str(_native_part(tmp_path, "Mine", HOST + "/Block.oswprt"))
    share.touched.clear()
    with pytest.raises(api.Error, match="network_shares"):
        api.Part.open(f)
    assert share.touched == []
    assert api.Part.open(f, network_shares={PARTS: "once"}).name == "Mine"


def test_the_file_tree_and_check_out_ask_too(kit, tmp_path, share, monkeypatch):  # noqa: F811
    from openswx.commands import files
    from openswx.commands.more import pdm
    from openswx.files.local import Local
    monkeypatch.setattr(pdm, "_pdm", lambda work: {"name": "kit.oswasm", "path": kit, "version": 1})
    r = ui("pdm_check_out", name="kit.oswasm")
    assert (r["needs"], r["path"], r["version"]) == ("network_shares", kit, 1)
    assert "open_part" in agent("pdm_check_out", name="kit.oswasm")["message"]
    monkeypatch.setattr(files, "_root", lambda root: Local(tmp_path, "local"))
    r = ui("files_open", root="local", key="kit.oswasm")
    assert r["needs"] == "network_shares" and share.touched == [] and "kit" not in S.APP.documents
    r = ui("files_open", root="local", key="kit.oswasm", network_shares={PARTS: "once"})
    assert r["opened"] == "kit.oswasm" and _component_volume() == pytest.approx(20 ** 3)


# ------------------------------------------------------------------------------- the link to a part that was left out


def is_the_part_on_the_share(assembly, file: str) -> bool:
    """Whether `file`, as the assembly file `assembly` stores it, is HOST/Block.oswprt. Only Windows has paths on a share:
    elsewhere that is the ordinary path /nowhere.invalid/parts/Block.oswprt, which an assembly stores relative to its folder."""
    if os.name == "nt":
        return Path(file) == Path(HOST + "/Block.oswprt")
    whole = os.path.normpath(os.path.join(os.path.realpath(Path(assembly).parent), file))
    return "/" + whole.lstrip("/") == "/" + HOST.strip("/") + "/Block.oswprt"


@pytest.mark.parametrize("answer,side,edit", [("once", 20, False), ("skip", 10, False), ("skip", 10, True)])
def test_a_part_on_a_share_keeps_its_link(kit, tmp_path, share, answer, side, edit):  # noqa: F811
    """Edit Part and Save: an unchanged part stays the one on the share; one that was left out and is changed goes into a
    new file, which is said, and the share is not looked at for it."""
    ui("open_part", path=kit, network_shares={PARTS: answer})
    share.touched.clear()
    r = ui("edit_in_context", component="Block-1")
    assert S.APP.doc.body.volume == pytest.approx(side ** 3) and ("warning" in r) == (answer == "skip")
    if edit:
        ui("edit_feature", name="Boss-Extrude1", params={"depth": 7})
    ui("activate_document", name="kit")
    saved = ui("save_part")
    file = json.loads(Path(kit).read_text(encoding="utf-8"))["components"][0]["file"]
    if edit:
        assert "Block-1" in saved["warning"] and Path(tmp_path / file).is_file() and "Block (2)" in file
    else:
        assert is_the_part_on_the_share(kit, file) and "warning" not in saved
        assert sorted(p.name for p in tmp_path.glob("Block*")) == ["Block.oswprt"]
    assert bool(share.touched) == (answer == "once")


# ------------------------------------------------------------------------------------------- what the user is told


def test_what_was_left_out_is_said_to_the_one_who_did_it(kit, tmp_path, share):  # noqa: F811
    said = ui("open_part", path=kit, network_shares={PARTS: "skip"})["warning"]
    assert "Block-1" in said and f"{PARTS}, which you left out" in said and "open it again and choose Load once" in said
    assert "the user" not in said and "not found" not in said
    ui("close_document")  # (what it says to do does load them)
    ui("open_part", path=kit, network_shares={PARTS: "once"})
    assert _component_volume() == pytest.approx(20 ** 3)


def test_a_missing_file_is_still_said_to_be_missing(kit, tmp_path, share):  # noqa: F811
    data = json.loads(Path(kit).read_text(encoding="utf-8"))
    data["components"] += [{**data["components"][0], "name": "Peg-1", "file": "Peg.oswprt"}]
    Path(kit).write_text(json.dumps(data), encoding="utf-8")
    r = ui("open_part", path=kit, network_shares={PARTS: "skip"})
    assert "part file of Peg-1 was not found" in r["warning"] and "part file of Block-1 was not loaded" in r["warning"]
    assert sorted(r["missing_files"]) == ["Block-1", "Peg-1"]


def test_an_agent_is_told_about_the_user(kit, share):  # noqa: F811
    agent("open_part", path=kit)
    ui("answer_network_share_request", id=_asked()[0]["id"], network_shares={PARTS: "skip"})
    said = agent("open_part", path=kit)["warning"]
    assert "the user can allow it" in said and "you" not in said.split()


@pytest.mark.parametrize("command", ["open_part", "recover_document"])
def test_a_part_opened_without_its_inserted_file_says_so(tmp_path, share, monkeypatch, command):  # noqa: F811
    _saved_block(share.folder / "Block.oswprt", 20)
    host = _native_part(tmp_path, "host", HOST + "/Block.oswprt")
    _recovered(monkeypatch, host, "part")
    r = ui(command, **({"path": str(host)} if command == "open_part" else {"id": "x1"}), network_shares={PARTS: "skip"})
    feature = next(f for f in S.APP.doc.tree() if f["type"] == "insert_part")
    for said in (r["warning"], feature["error"]):
        assert "Block.oswprt" in said and "which you left out" in said and "the user" not in said
    assert feature["name"] in r["warning"]


def test_a_recovered_assembly_says_to_close_it_first(kit, share, monkeypatch):  # noqa: F811
    from openswx.system import recovery
    _recovered(monkeypatch, kit, "assembly")
    recovery.recovered()[0]["path"] = kit
    said = ui("recover_document", id="x1")["warning"]
    assert said.index("close this assembly first") < said.index("open its own file") and said.endswith(kit)
