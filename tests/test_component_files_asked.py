"""The question about the component files of an assembly on its way into the Cloud (openswx/system/insertask.py): which files it
lists, and what an assembly is made of after each answer.

`rig` writes an assembly whose component names a file and keeps a copy of another size. Every part is a cube, so the depth
of its extrusion says which one went up."""

# ruff: noqa: F811 (fixtures are imported, then asked for by name)

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

pytest.importorskip("openswx_collab_core")
pytest.importorskip("httpx")
pytest.importorskip("msgpack")

from openswx import session as S  # noqa: E402
from openswx.core import sources  # noqa: E402
from openswx.files import asmplan as P  # noqa: E402
from openswx.files import transfer  # noqa: E402
from openswx.system import insertask, shares  # noqa: E402
from test_collab_doc import _home  # noqa: E402, F401
from test_files_asm_move import serve  # noqa: E402
from test_files_asm_plan import put_in  # noqa: E402
from test_files_transfer import docs, events, net, server, trash  # noqa: E402, F401
from test_inserted_files_asked import _nothing_asked_before, agent, received, shapes, ui  # noqa: E402, F401
from test_inserted_shapes import asked, cube_file, host, insert, let  # noqa: E402, F401

SECRET, COPY = 33.125, 7.0  # mm: the sides of the file here and of the copy in the assembly


def rig(path: Path, *files, copy: float | None = COPY, names=("Bolt-1", "Nut-1", "Pin-1")) -> Path:
    """An assembly whose components name `files`; the copies it keeps are cubes of `copy` mm (None: it keeps none)."""
    comps = []
    for name, f in zip(names, files):
        kept = json.loads(cube_file(path.parent.parent / "kept" / f"{f.stem}.oswprt", copy).read_text(encoding="utf-8")) if copy else {}
        comps.append({"name": name, "id": f"u.cccccccc.{len(comps) + 1}", "part": kept, "link": None, "x": [0.0] * 6,
                      "fixed": True, "file": str(f)})
    return written(path, comps)


def written(path: Path, comps: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"format": "openswx-assembly", "version": 1, "name": path.stem, "mate_counter": 0,
                                "mates": [], "components": comps}), encoding="utf-8")
    return path


def depths(server) -> dict[str, float | None]:
    """{cloud part: the side of the cube that it is, None for one without a shape}."""
    return {server.docs[i]["name"]: next((f["params"]["depth"] for f in c["features"] if f["type"] == "extrude"), None)
            for i, c in server.contents.items() if server.kinds[i] == "part"}


def names(q) -> list[str]:
    return [f["name"] for f in q["files"]]


def close_all():
    S.APP.documents.clear()


def copy_of(key="Rig.oswasm", who=ui, **kw):
    return who("files_copy", root="local", key=key, to_root="cloud", to_key="project:p1", **kw)


def answered(go, answer="upload"):
    """`go()` with its questions answered; what it returned in the end, and how many there were."""
    for n in range(10):
        out = go()
        if out.get("needs") != "inserted_files":
            return out, n
        ui("answer_inserted_files", id=out["id"], answer=answer)
    raise AssertionError("it goes on asking")


@pytest.fixture
def secret(tmp_path):
    return cube_file(tmp_path / "mine" / "Secret.oswprt", SECRET)


@pytest.fixture(autouse=True)
def _answers(server, net):
    serve(server, net)


ROUTES = ["copy", "copy open", "copy folder", "share", "share changed"]


def route(how: str, docs: Path, *files, **kw):
    folder = docs / "Box" if how == "copy folder" else docs
    asm = rig(folder / "Rig.oswasm", *files, **kw)
    if how in ("copy open", "share", "share changed"):
        ui("open_part", path=str(asm))
    if how == "share changed":
        ui("move_component", name="Bolt-1", position=[1, 2, 3])
        assert S.APP.active_doc.dirty
    if "share" in how:
        return lambda who=ui, **kw: who("collab_enable", project="p1", **kw)
    return lambda who=ui, **kw: copy_of("Box" if how == "copy folder" else "Rig.oswasm", who, **kw)


# ------------------------------------------------------------------------------------------------ routes and answers


@pytest.mark.parametrize("answer", ["upload", "without", "refuse"])
@pytest.mark.parametrize("how", ROUTES)
def test_every_route_asks_before_anything_is_done(server, trash, docs, events, secret, how, answer):
    go = route(how, docs, secret)
    q = go()
    assert q["needs"] == "inserted_files" and q["without"] is True
    [f] = q["files"]
    assert (f["path"], f["name"], f["used"], f["kind"], f["copy"]) == (
        str(secret), "Secret.oswprt", ["Bolt-1 in Rig"], "component", "other")
    assert events == [] and server.contents == {} and server.blobs == {} and server.folders == {}
    ui("answer_inserted_files", id=q["id"], answer=answer)
    out = go()
    if answer == "refuse":
        assert out["needs"] == "inserted_files" and server.contents == {}
        return
    assert "needs" not in out and list(depths(server).values()) == [SECRET if answer == "upload" else COPY]
    assert str(secret) not in out.get("warning", "")


@pytest.mark.parametrize("how", ROUTES)
def test_without_a_copy_the_component_has_no_shape_and_the_message_says_so(server, trash, docs, tmp_path, secret, how):
    nut = cube_file(docs / "Nut.oswprt", 3)
    go = route(how, docs, secret, nut, copy=None)
    put_in(docs / ("Box/Rig.oswasm" if how == "copy folder" else "Rig.oswasm"), nut)
    q = go()
    assert [f["copy"] for f in q["files"]] == ["none"]
    ui("answer_inserted_files", id=q["id"], answer="without")
    out = go()
    assert sorted(depths(server).values(), key=str) == [3.0, None] and "needs" not in out
    assert "Bolt-1 in Rig has no shape in the Cloud: Secret.oswprt was left out" in out["warning"]
    assert str(secret) not in out["warning"] and "Nut" not in out["warning"]
    [top] = [c for i, c in server.contents.items() if server.kinds[i] == "assembly"]
    assert len(top["components"]) == 2


def test_a_copy_that_is_the_same_as_the_file_is_said(server, trash, docs, secret):
    """Saving the assembly here has renewed the copy in it from the file."""
    go = route("copy open", docs, secret)
    assert [f["copy"] for f in go()["files"]] == ["other"]
    ui("save_part")
    assert [f["copy"] for f in go()["files"]] == ["same"]


@pytest.mark.parametrize("how", ["copy", "share"])
def test_yes_is_remembered_and_without_is_not(server, trash, docs, secret, how):
    asm = rig(docs / "Rig.oswasm", secret)

    def again():
        """The same assembly, with a change: as it was, it is in the Cloud already."""
        d = json.loads(asm.read_text(encoding="utf-8"))
        d["components"][0]["x"][3] += 1.0
        asm.write_text(json.dumps(d), encoding="utf-8")
        close_all()
        if how == "share":
            ui("open_part", path=str(asm))
        server.docs.clear()
        server.contents.clear()

    def go():
        return copy_of() if how == "copy" else ui("collab_enable", project="p1")
    again()
    assert answered(go, "without")[1] == 1
    again()
    assert answered(go)[1] == 1
    again()
    insertask.reset()
    shares._inserted.clear()  # (as after a restart)
    assert "needs" not in go() and list(depths(server).values()) == [SECRET]


@pytest.mark.parametrize("confirm", ["move", "copy"])
def test_what_files_move_shows_is_not_asked_again(server, trash, docs, secret, confirm):
    rig(docs / "Rig.oswasm", secret)

    def go(**kw):
        return ui("files_move", root="local", key="Rig.oswasm", to_root="cloud", to_key="project:p1", **kw)
    shown = go()
    [row] = [m for m in shown["moving"] if m["how"] == "from_outside"]
    assert row["source"] == str(secret) and row["leaves"] is False
    out = go(confirm_assemblies=confirm)
    assert "needs" not in out and list(depths(server).values()) == [SECRET] and secret.exists()


def test_files_move_asks_about_what_it_did_not_show(server, trash, docs, tmp_path, secret):
    def go(**kw):
        return ui("files_move", root="local", key="Rig.oswasm", to_root="cloud", to_key="project:p1", **kw)
    rig(docs / "Rig.oswasm", secret)
    assert go(confirm_assemblies="move")["needs"] == "inserted_files"  # (confirmed without being shown)
    go()
    other = cube_file(tmp_path / "mine" / "Other.oswprt", 21)
    rig(docs / "Rig.oswasm", secret, other)
    out = go(confirm_assemblies="move")  # (the list has grown: it is shown again)
    assert out["needs"] == "confirm_assemblies" and server.contents == {}
    assert "Other" in [m["name"] for m in out["moving"] if m["how"] == "from_outside"]


def test_an_open_part_with_unsaved_changes_is_asked_about_too(server, trash, docs, secret):
    asm = rig(docs / "Rig.oswasm", secret)
    ui("open_part", path=str(secret))
    ui("edit_feature", name="Boss-Extrude1", params={"depth": 34.5})
    ui("open_part", path=str(asm))
    q = ui("collab_enable", project="p1")
    assert names(q) == ["Secret.oswprt"] and server.contents == {}
    ui("answer_inserted_files", id=q["id"], answer="without")
    ui("collab_enable", project="p1")
    assert list(depths(server).values()) == [COPY]


def test_going_without_when_the_move_saves_the_assembly_first(server, trash, docs, secret):
    """Saving an assembly renews the copies in it: what goes up is the copy there was when the question was asked."""
    asm = rig(docs / "Rig.oswasm", secret)
    ui("open_part", path=str(asm))
    ui("move_component", name="Bolt-1", position=[1, 2, 3])

    def go(who=ui):
        return who("files_move", root="local", key="Rig.oswasm", to_root="cloud", to_key="project:p1", confirm_assemblies="copy")
    q = go()
    assert names(q) == ["Secret.oswprt"] and S.APP.active_doc.dirty
    ui("answer_inserted_files", id=q["id"], answer="without")
    assert not go()["failed"]
    assert list(depths(server).values()) == [COPY]


# ------------------------------------------------------------------------------------------------- what the user chose


@pytest.mark.parametrize("how", ["insert", "insert open", "replace", "made here"])
@pytest.mark.parametrize("then", ["", "save", "save as", "rename", "move folder"])
def test_files_the_user_chose_are_not_asked_about(server, trash, docs, tmp_path, secret, how, then):
    close_all()
    if how == "made here":
        S.new_part("Made")
        S.sketch_rectangle(S.create_sketch("Front")["sketch"], [0, 0], [5, 5])
        S.extrude("Sketch1", 5)
        source = "Made"
    elif how == "insert open":
        ui("open_part", path=str(secret))
        source = "Secret"
    else:
        source = str(secret)
    ui("new_assembly", name="Rig")
    if how == "replace":
        ui("insert_component", source=str(cube_file(docs / "Nut.oswprt", 3)))
        ui("replace_component", name="Nut-1", source=source)
    else:
        ui("insert_component", source=source)
    if how == "made here":
        S.APP.active = "Made"
        ui("save_part", path=str(tmp_path / "mine" / "Made.oswprt"))
        S.APP.active = "Rig"
    if then:
        ui("save_part", path=str(docs / "Box" / "Rig.oswasm"))
    key = "Box/Rig.oswasm"
    if then == "save as":
        ui("save_part", path=str(docs / "Second.oswasm"))
        key = "Second.oswasm"
    elif then == "rename":
        ui("files_rename", root="local", key="Box/Rig.oswasm", name="Third.oswasm")
        key = "Box/Third.oswasm"
    elif then == "move folder":
        ui("files_mkdir", root="local", name="Deep")
        ui("files_move", root="local", key="Box", to_root="local", to_key="Deep")
        key = "Deep/Box/Rig.oswasm"
    if then:
        close_all()
        insertask.reset()
        shares._inserted.clear()  # (as after a restart)
        out = copy_of(key)
    else:
        out = ui("collab_enable", project="p1")
    assert "needs" not in out and list(depths(server).values()) == [5.0 if how == "made here" else SECRET]


def test_the_same_file_in_another_assembly_is_asked_about(server, trash, docs, tmp_path, secret):
    ui("new_assembly", name="Mine")
    ui("insert_component", source=str(secret))
    ui("save_part", path=str(docs / "Mine.oswasm"))
    close_all()
    rig(docs / "Rig.oswasm", secret)
    assert names(copy_of()) == ["Secret.oswprt"]
    ui("open_part", path=str(secret))  # (opening it does not choose it for that assembly)
    close_all()
    assert names(copy_of()) == ["Secret.oswprt"] and server.contents == {}


def test_two_assemblies_that_name_one_file_each_have_their_own_answer(server, trash, docs, tmp_path, secret):
    """In one folder: the user's own takes the file, the other one the copy it keeps."""
    ui("new_assembly", name="Mine")
    ui("insert_component", source=str(secret))
    ui("save_part", path=str(docs / "Box" / "Mine.oswasm"))
    close_all()
    rig(docs / "Box" / "Rig.oswasm", secret)
    q = copy_of("Box")
    assert q["files"][0]["used"] == ["Bolt-1 in Rig"]
    ui("answer_inserted_files", id=q["id"], answer="without")
    assert "needs" not in copy_of("Box")
    pins = {server.docs[i]["name"]: [x["ref"]["document"] for x in c["components"]] for i, c in server.contents.items()
            if server.kinds[i] == "assembly"}
    side = {i: next(f["params"]["depth"] for f in c["features"] if f["type"] == "extrude")
            for i, c in server.contents.items() if server.kinds[i] == "part"}
    assert {n: [side[i] for i in ids] for n, ids in pins.items()} == {"Mine": [SECRET], "Rig": [COPY]}


def test_another_assembly_saved_in_its_place_is_asked_about(server, trash, docs, secret):
    ui("new_assembly", name="Mine")
    ui("insert_component", source=str(secret))
    ui("save_part", path=str(docs / "Mine.oswasm"))
    close_all()
    ui("open_part", path=str(rig(docs / "Rig.oswasm", secret)))
    ui("save_part", path=str(docs / "Mine.oswasm"))
    close_all()
    assert names(copy_of("Mine.oswasm")) == ["Secret.oswprt"]


def test_what_an_agent_put_in_is_asked_about(server, trash, docs, secret):
    ui("new_assembly", name="Rig")
    agent("insert_component", source=str(secret))
    q = ui("collab_enable", project="p1")
    assert [(f["name"], f["copy"]) for f in q["files"]] == [("Secret.oswprt", "none")]
    ui("save_part", path=str(docs / "Rig.oswasm"))
    assert names(ui("collab_enable", project="p1")) == ["Secret.oswprt"] and server.contents == {}


# ------------------------------------------------------------------------------------------------------- subassemblies


@pytest.mark.parametrize("opened_", [False, True])
@pytest.mark.parametrize("where", ["in the folder", "outside"])
@pytest.mark.parametrize("answer", ["upload", "without"])
def test_a_subassembly(server, trash, docs, tmp_path, secret, where, answer, opened_):
    folder = docs if where == "in the folder" else tmp_path / "mine"
    sub = rig(folder / "Sub.oswasm", secret)
    top = written(docs / "Top.oswasm", [{"name": "Sub-1", "part": json.loads(sub.read_text(encoding="utf-8")), "link": None,
                                         "x": [0.0] * 6, "fixed": True, "file": str(sub)}])
    if where == "in the folder":
        put_in(top, sub)
    if opened_:
        ui("open_part", path=str(top))

    def go():
        return ui("collab_enable", project="p1") if opened_ else copy_of("Top.oswasm")
    q = go()
    assert sorted(names(q)) == (["Secret.oswprt"] if where == "in the folder" else ["Secret.oswprt", "Sub.oswasm"])
    assert {u for f in q["files"] for u in f["used"]} == {"Bolt-1 in Sub"} | (set() if where == "in the folder" else {"Sub-1 in Top"})
    out, _ = answered(go, answer)
    assert "needs" not in out and list(depths(server).values()) == [SECRET if answer == "upload" else COPY]
    assert sum(k == "assembly" for k in server.kinds.values()) == 2


def test_a_subassembly_taken_from_the_copy_does_not_count_as_the_users_own(server, trash, docs, tmp_path, secret):
    """The copy of Sub in Top names a file that the user chose for their own Sub."""
    ui("new_assembly", name="Sub")
    ui("insert_component", source=str(cube_file(docs / "Nut.oswprt", 3)))
    ui("insert_component", source=str(secret))
    ui("save_part", path=str(tmp_path / "mine" / "Sub.oswasm"))
    close_all()
    theirs = json.loads(rig(tmp_path / "theirs" / "Sub.oswasm", secret).read_text(encoding="utf-8"))
    written(docs / "Top.oswasm", [{"name": "Sub-1", "part": theirs, "link": None, "x": [0.0] * 6, "fixed": True,
                                   "file": str(tmp_path / "mine" / "Sub.oswasm")}])
    q = copy_of("Top.oswasm")
    assert names(q) == ["Sub.oswasm"]
    ui("answer_inserted_files", id=q["id"], answer="without")
    assert "Secret.oswprt" in copy_of("Top.oswasm")["warning"]  # (as not used: the copy brings its own parts)
    assert list(depths(server).values()) == [COPY]


# ------------------------------------------------------------------------------------- both kinds, and what is there already


@pytest.mark.parametrize("answer", ["upload", "without"])
def test_component_files_and_inserted_files_are_one_question(server, trash, docs, tmp_path, secret, answer):
    other = cube_file(tmp_path / "mine" / "Other.oswprt")
    plate = received(docs / "Plate.oswprt", other)
    put_in(rig(docs / "Rig.oswasm", secret, plate), plate)
    q = copy_of()
    assert {f["name"]: f["kind"] for f in q["files"]} == {"Secret.oswprt": "component", "Other.oswprt": "inserted"}
    assert q["parts"] == ["Insert Part1 in Plate"]
    out, n = answered(copy_of, answer)
    assert n == 1 and shapes(server)["Plate"] == [answer == "upload"]
    assert SECRET in depths(server).values() if answer == "upload" else COPY in depths(server).values()


@pytest.mark.parametrize("answer", ["upload", "without"])
def test_an_interrupted_copy_asks_only_about_what_is_not_there(server, trash, docs, tmp_path, secret, answer):
    other = cube_file(tmp_path / "mine" / "Other.oswprt", 21)
    rig(docs / "Rig.oswasm", secret, other)
    q = copy_of()
    ui("answer_inserted_files", id=q["id"], answer="without")
    server.refuse["Other"] = (500, "try later")
    assert copy_of()["failed"] and list(depths(server).values()) == [COPY]
    server.refuse.clear()
    q = copy_of()
    assert names(q) == ["Other.oswprt"]
    ui("answer_inserted_files", id=q["id"], answer=answer)
    assert not copy_of()["failed"]
    assert sorted(depths(server).values()) == [COPY, 21.0 if answer == "upload" else COPY]


def test_a_file_that_is_in_the_cloud_already_is_not_asked_about(server, trash, docs, secret):
    rig(docs / "Rig.oswasm", secret)
    answered(copy_of)
    rig(docs / "Second.oswasm", secret)
    assert "needs" not in copy_of("Second.oswasm") and list(depths(server).values()) == [SECRET]


# --------------------------------------------------------------------------------------------------- agents and scripts


@pytest.mark.parametrize("answer", ["upload", "without", "refuse"])
@pytest.mark.parametrize("workspace", [False, True])
@pytest.mark.parametrize("how", ["copy", "share"])
def test_an_agent_waits_for_the_user(server, trash, docs, events, monkeypatch, secret, how, workspace, answer):
    go = route(how, docs, secret)
    if workspace:
        monkeypatch.setattr(shares, "_parts", set())
        monkeypatch.setenv("OPENSWX_WORKSPACE", str(docs))
    if workspace and how == "copy":  # (the file is not read for it: the copy goes, as before)
        assert "needs" not in let(lambda: go(agent)) and list(depths(server).values()) == [COPY]
        return
    q = go(agent)
    assert q["needs"] == "inserted_files" and q["waiting_for"] == "user" and names(q) == ["Secret.oswprt"]
    assert str(secret) not in json.dumps(q) and str(secret.parent) not in json.dumps(q) and "id" not in q
    assert go(agent)["needs"] == "inserted_files" and events == [] and server.contents == {}
    [r] = ui("inserted_file_requests")["requests"]
    assert r["files"][0]["path"] == str(secret)
    ui("answer_inserted_files", id=r["id"], answer=answer)
    if answer == "refuse":
        with pytest.raises(S.CommandError, match="the user refused"):
            go(agent)
        assert server.contents == {}
        return
    assert "needs" not in go(agent) and list(depths(server).values()) == [SECRET if answer == "upload" else COPY]


def test_an_agent_cannot_confirm_for_the_user(server, trash, docs, secret):
    rig(docs / "Rig.oswasm", secret)
    args = {"root": "local", "key": "Rig.oswasm", "to_root": "cloud", "to_key": "project:p1"}
    assert agent("files_move", **args)["needs"] == "confirm_assemblies"
    assert agent("files_move", **args, confirm_assemblies="copy")["needs"] == "inserted_files" and server.contents == {}


def test_a_batch_a_macro_and_a_script_say_so(server, trash, docs, tmp_path, secret):
    args = {"root": "local", "key": "Rig.oswasm", "to_root": "cloud", "to_key": "project:p1"}
    rig(docs / "Rig.oswasm", secret)
    with pytest.raises(S.CommandError, match="not in a batch or a macro"):
        ui("batch", commands=[{"name": "files_copy", "args": args}])
    macro = tmp_path / "m.py"
    macro.write_text(f"S.files_copy(**{args!r})", encoding="utf-8")
    with pytest.raises(S.CommandError, match="not in a batch or a macro"):
        ui("run_macro", path=str(macro))
    with pytest.raises(S.CommandError, match="run_as_user"):
        S.files_copy(**args)
    assert server.contents == {} and insertask._open == {}


# ------------------------------------------------------------------------------------------------------ what is not read


def test_a_file_on_a_share_that_is_not_allowed_is_not_looked_at(server, trash, docs, asked):
    share = "//srv-unknown/parts/Far.oswprt"
    kept = json.loads(cube_file(docs.parent / "kept" / "Far.oswprt", COPY).read_text(encoding="utf-8"))
    written(docs / "Rig.oswasm", [{"name": "Far-1", "part": kept, "link": None, "x": [0.0] * 6, "fixed": True, "file": share}])
    asked.clear()
    assert "needs" not in copy_of() and list(depths(server).values()) == [COPY]
    assert not [p for p in asked if "srv-unknown" in os.fspath(p)]


@pytest.mark.parametrize("answer", ["upload", "without"])
def test_an_open_assembly_shows_a_file_from_a_share_that_may_not_be_read_any_more(server, trash, docs, monkeypatch, asked, secret, answer):
    """What it read when that was allowed is asked about; the share itself is not looked at."""
    real, share = shares.share_of, "//srv/parts"
    monkeypatch.setattr(shares, "share_of", lambda p: share if "mine" in str(p).replace("\\", "/").split("/") else real(p))
    monkeypatch.setattr(shares, "_always", {share})
    go = route("share", docs, secret)
    assert S.APP.active_doc.components[0].part["features"][-1]["params"]["depth"] == SECRET
    monkeypatch.setattr(shares, "_always", set())
    S.APP.active_doc.shares_once = frozenset()
    monkeypatch.setattr(shares, "_known", lambda s: False)
    asked.clear()
    q = go()
    assert names(q) == ["Secret.oswprt"]
    ui("answer_inserted_files", id=q["id"], answer=answer)
    go()
    assert list(depths(server).values()) == [SECRET if answer == "upload" else COPY]
    assert not [p for p in asked if "Secret.oswprt" in str(p)]


@pytest.mark.parametrize("damaged", [{"format": "something else"}, {"format": "openswx-part", "version": 1, "features": 5}, "text"])
def test_a_copy_that_cannot_be_used_counts_as_none(server, trash, docs, secret, damaged):
    asm = rig(docs / "Rig.oswasm", secret)
    d = json.loads(asm.read_text(encoding="utf-8"))
    d["components"][0]["part"] = damaged
    asm.write_text(json.dumps(d), encoding="utf-8")
    q = copy_of()
    assert [f["copy"] for f in q["files"]] == ["none"]
    ui("answer_inserted_files", id=q["id"], answer="without")
    out = copy_of()
    assert not out["failed"] and list(depths(server).values()) == [None] and "Bolt-1 in Rig has no shape" in out["warning"]


def test_files_in_the_folder_of_the_assembly_are_not_asked_about(server, trash, docs):
    rig(docs / "Box" / "Rig.oswasm", cube_file(docs / "Box" / "Nut.oswprt", 3))
    assert "needs" not in copy_of("Box/Rig.oswasm") and list(depths(server).values()) == [3.0]


def test_the_plan_says_which_files_it_takes_from_outside(docs, secret):
    asm = rig(docs / "Rig.oswasm", secret)
    plan = P.gather([P.Top(asm, asm)], roots=[docs], within=None)
    [u] = plan.outside
    assert (u.path, u.name, u.component, u.source) == (secret.resolve(), "Secret.oswprt", "Bolt-1", f"file:{os.path.normcase(secret.resolve())}")
    left = P.gather([P.Top(asm, asm)], roots=[docs], within=None, left={u.key: {u.component: u}})
    [part] = [s for s in left.sources.values() if s.kind == "part"]
    assert (part.origin, part.why, part.path, left.outside) == ("copy", P.WHY_LEFT_OUT, None, [])


# ----------------------------------------------------------------------- nothing goes that was neither shown nor chosen


def mv(who=ui, confirm="move", key="Rig.oswasm"):
    return who("files_move", root="local", key=key, to_root="cloud", to_key="project:p1",
               **({"confirm_assemblies": confirm} if confirm else {}))


def answer_it(q, answer="without") -> None:
    assert q["needs"] == "inserted_files", q
    ui("answer_inserted_files", id=q.get("id") or ui("inserted_file_requests")["requests"][0]["id"], answer=answer)


def loaded(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def part_of(name: str, file, part: dict, n: int = 1) -> dict:
    return {"name": name, "id": f"u.dddddddd.{n}", "part": part, "link": None, "x": [0.0] * 6, "fixed": True, "file": str(file)}


def pinned(server, assembly: str) -> dict[str, float | str | None]:
    """{component of the cloud assembly: the side of its cube, None without a shape}."""
    side = {i: next((f["params"]["depth"] for f in c["features"] if f["type"] == "extrude"), None)
            for i, c in server.contents.items() if server.kinds[i] == "part"}
    [top] = [c for i, c in server.contents.items() if server.docs[i]["name"] == assembly]
    return {x["name"]: side.get(x["ref"]["document"], "assembly") for x in top["components"]}


@pytest.mark.parametrize("who", [ui, agent])
@pytest.mark.parametrize("how", ["move", "copy", "share"])
def test_the_copy_of_a_subassembly_brings_no_other_files(server, trash, docs, events, tmp_path, secret, how, who):
    """Left out: Sub. The copy of it in the assembly names a file that no list or question showed."""
    mine = cube_file(docs / "Private" / "Mine.oswprt", 4)
    sub = rig(tmp_path / "mine" / "Sub.oswasm", secret)
    copy = loaded(rig(tmp_path / "theirs" / "Sub.oswasm", mine))
    top = written(docs / "Rig.oswasm", [part_of("Sub-1", sub, copy)])
    rig(docs / "Other.oswasm", mine)
    if how == "share":
        ui("open_part", path=str(top))

    def go():
        return who("collab_enable", project="p1") if how == "share" else mv(who) if how == "move" else copy_of(who=who)
    if how == "move" and who is agent:  # (the user's own list is an answer for what it shows)
        assert "Mine" not in [m["name"] for m in mv(who, None)["moving"]]
    answer_it(go())
    out = go()
    assert "needs" not in out and mine.exists() and sub.exists() and secret.exists()
    assert list(depths(server).values()) == [COPY] and all(i["state"] == "ok" for i in out["items"])
    assert "Mine.oswprt" in out["warning"] and str(mine.parent) not in out["warning"]
    assert sorted(n for e, n in events if e == "trash") == (["Rig.oswasm"] if how == "move" else [])


def test_a_file_that_was_added_after_the_list_is_shown_first(server, trash, docs, secret):
    nut, pin = cube_file(docs / "Nut.oswprt", 3), cube_file(docs / "Private" / "Pin.oswprt", 4)
    rig(docs / "Rig.oswasm", nut)
    mv(confirm=None)
    rig(docs / "Rig.oswasm", nut, pin)
    out = mv()
    assert out["needs"] == "confirm_assemblies" and "Pin" in [m["name"] for m in out["moving"]]
    assert server.contents == {} and pin.exists()
    assert not mv()["failed"] and not pin.exists()


def test_an_assembly_that_stays_and_uses_what_leaves_is_shown(server, trash, docs, tmp_path):
    """Without Sub, Inner stays here and uses Nut, which leaves: the list says so before anything goes."""
    nut = cube_file(docs / "Nut.oswprt", 3)
    inner = rig(docs / "Inner.oswasm", nut)
    sub = written(tmp_path / "mine" / "Sub.oswasm", [part_of("Inner-1", inner, loaded(inner))])
    S.APP.documents.clear()
    written(docs / "Rig.oswasm", [part_of("Sub-1", sub, loaded(rig(tmp_path / "x" / "Sub.oswasm", nut))),
                                  part_of("Nut-1", nut, loaded(nut), 2)])
    ui("open_part", path=str(docs / "Rig.oswasm"))
    ui("open_part", path=str(sub))
    ui("move_component", name="Inner-1", position=[1, 2, 3])  # (so that the list does not show it as uploaded from its file)
    assert mv(confirm=None)["assemblies"] == []
    answer_it(mv())
    out = mv()
    assert out["needs"] == "confirm_assemblies" and [Path(p).name for p in out["assemblies"]] == ["Inner.oswasm"]
    assert "Inner" not in [m["name"] for m in out["moving"]] and server.contents == {}
    out = mv()  # (the answer still counts)
    assert "needs" not in out and all(i["state"] == "ok" for i in out["items"]), out
    assert inner.exists() and not nut.exists()


@pytest.mark.parametrize("copies,said", [("same other", "other"), ("none same", "some"), ("some same", "some"), ("none none", "none"),
                                         ("same same", "same"), ("other none other", "some")])
def test_what_a_question_says_of_a_file_with_more_uses(copies, said):
    [f] = insertask._listed([{"path": "/x/B", "name": "B", "kind": "component", "used": f"B-{i}", "copy": c}
                             for i, c in enumerate(copies.split())])
    assert f["copy"] == said and len(f["used"]) == len(copies.split())


@pytest.mark.parametrize("how", ["batch", "macro"])
def test_a_list_in_a_batch_or_a_macro_was_not_seen(server, trash, docs, tmp_path, secret, how):
    rig(docs / "Rig.oswasm", secret)
    args = {"root": "local", "key": "Rig.oswasm", "to_root": "cloud", "to_key": "project:p1"}
    both = [args, {**args, "confirm_assemblies": "move"}]
    macro = tmp_path / "m.py"
    macro.write_text("\n".join(f"S.files_move(**{a!r})" for a in both), encoding="utf-8")
    with pytest.raises(S.CommandError, match="not in a batch or a macro"):
        if how == "batch":
            ui("batch", commands=[{"name": "files_move", "args": a} for a in both])
        else:
            ui("run_macro", path=str(macro))
    assert server.contents == {} and insertask._told == {}
    assert mv()["needs"] == "inserted_files"
    mv(confirm=None)  # (seen in the window: a batch does not make use of it)
    with pytest.raises(S.CommandError, match="not in a batch or a macro"):
        ui("batch", commands=[{"name": "files_move", "args": both[1]}])
    assert server.contents == {}


# ----------------------------------------------------------------------------------- what stands for a file, and its edits


@pytest.mark.parametrize("sides", [(7.0, 9.0), (9.0, 7.0), (7.0, None), (None, 7.0)])
@pytest.mark.parametrize("how", ["copy", "share", "move"])
def test_components_of_one_file_keep_their_own_copies(server, trash, docs, tmp_path, secret, sides, how):
    asm = rig(docs / "Rig.oswasm", secret, secret)
    d = loaded(asm)
    for c, s in zip(d["components"], sides):
        c["part"] = loaded(cube_file(tmp_path / "kept" / f"S{s}.oswprt", s)) if s else {}
    asm.write_text(json.dumps(d), encoding="utf-8")
    if how != "copy":
        ui("open_part", path=str(asm))
        ui("move_component", name="Bolt-1", position=[1, 2, 3])

    def go():
        return copy_of() if how == "copy" else mv() if how == "move" else ui("collab_enable", project="p1")
    q = go()
    assert [f["copy"] for f in q["files"]] == ["other" if all(sides) else "some"]
    answer_it(q)
    out = go()
    assert pinned(server, "Rig") == dict(zip(["Bolt-1", "Nut-1"], sides))
    assert ("Nut-1 in Rig has no shape" in out.get("warning", "")) == (sides[1] is None)


def test_after_a_move_that_failed_the_copies_are_still_there(server, trash, docs, secret):
    nut = cube_file(docs / "Nut.oswprt", 3)
    asm = put_in(rig(docs / "Rig.oswasm", secret, nut), nut)
    ui("open_part", path=str(asm))
    ui("move_component", name="Bolt-1", position=[1, 2, 3])
    answer_it(mv())
    server.refuse["Secret"] = (500, "try later")
    assert mv()["failed"] and "Secret" not in depths(server)
    kept = loaded(asm)["components"][0]
    assert kept["x"][3:] == [1, 2, 3] and [f["params"]["depth"] for f in kept["part"]["features"] if f["type"] == "extrude"] == [COPY]
    server.refuse.clear()
    q = mv()
    assert [f["copy"] for f in q["files"]] == ["other"]
    answer_it(q)
    assert not mv()["failed"] and pinned(server, "Rig") == {"Bolt-1": COPY, "Nut-1": 3.0}


@pytest.mark.parametrize("shown_", [False, True])
@pytest.mark.parametrize("answer", ["without", "upload"])
def test_edits_of_a_file_that_is_left_out_stay_unsaved(server, trash, docs, secret, answer, shown_):
    asm = rig(docs / "Rig.oswasm", secret)
    if shown_:
        ui("open_part", path=str(asm))
        ui("move_component", name="Bolt-1", position=[1, 2, 3])
    ui("open_part", path=str(secret))
    ui("edit_feature", name="Boss-Extrude1", params={"depth": 40})
    part, was = S.APP.active_doc, secret.read_bytes()
    answer_it(mv(confirm="copy"), answer)
    assert not mv(confirm="copy")["failed"]
    assert (secret.read_bytes() == was) == part.dirty == (answer == "without")
    assert list(depths(server).values()) == [COPY if answer == "without" else 40]


def test_edits_stay_unsaved_when_a_subassembly_is_saved_on_the_way(server, trash, docs, secret):
    sub = rig(docs / "Sub.oswasm", secret)
    top = put_in(written(docs / "Top.oswasm", [part_of("Sub-1", sub, loaded(sub))]), sub)
    for f in (top, sub, secret):
        ui("open_part", path=str(f))
    ui("edit_feature", name="Boss-Extrude1", params={"depth": 40})
    part, was = S.APP.active_doc, secret.read_bytes()
    ui("activate_document", name="Sub")
    ui("move_component", name="Bolt-1", position=[1, 2, 3])
    q = mv(confirm="copy", key="Top.oswasm")
    assert names(q) == ["Secret.oswprt"]
    answer_it(q)
    assert not mv(confirm="copy", key="Top.oswasm")["failed"]
    assert secret.read_bytes() == was and part.dirty and list(depths(server).values()) == [COPY]
    [kept] = loaded(sub)["components"]
    assert kept["x"][3:] == [1, 2, 3] and [f["params"]["depth"] for f in kept["part"]["features"] if f["type"] == "extrude"] == [COPY]


def test_a_file_that_comes_up_as_the_move_begins_stops_it(server, trash, docs, monkeypatch):
    nut, pin = cube_file(docs / "Nut.oswprt", 3), cube_file(docs / "Private" / "Pin.oswprt", 4)
    rig(docs / "Rig.oswasm", nut)
    mv(confirm=None)
    real = transfer.move_in
    monkeypatch.setattr(transfer, "move_in", lambda *a, **kw: rig(docs / "Rig.oswasm", nut, pin) and real(*a, **kw))
    out = mv()
    assert out["failed"] and server.contents == {} and nut.exists() and pin.exists()
    assert "Pin.oswprt came up while the move began" in str(out["items"])


def test_many_files_are_one_question_and_the_list_is_read_seldom(server, trash, docs, tmp_path, monkeypatch):
    base, comps = loaded(cube_file(tmp_path / "mine" / "P.oswprt", 5)), []
    for i in range(230):
        f = tmp_path / "mine" / f"P{i}.oswprt"
        f.write_text(json.dumps({**base, "name": f"P{i}"}), encoding="utf-8")
        comps.append(part_of(f"P{i}-1", f, base, i))
    written(docs / "Rig.oswasm", comps)
    reads, real = [], shares._inserted_list
    monkeypatch.setattr(shares, "_inserted_list", lambda: reads.append(1) or real())
    q = copy_of()
    assert len(q["files"]) == 230 and len(reads) <= 10
    answer_it(q)
    assert "needs" not in copy_of()


def test_a_stored_shape_says_what_it_was_read_without(server, trash, docs, tmp_path, monkeypatch):
    """Insert Part with a STEP file that names another one, which is not there when openswx starts the next time."""
    from openswx.core import advanced
    from test_step_files import _set
    main, inner, _ = _set(tmp_path / "set", "Set", [10, 20], monkeypatch)
    host()
    insert(str(main), merge=False)
    ui("save_part", path=str(docs / "Plate.oswprt"))
    close_all()
    inner.unlink()
    monkeypatch.setattr(advanced, "_LAST", {})
    monkeypatch.setattr(advanced, "_PART_CACHE", {})
    out, _ = answered(lambda: copy_of("Plate.oswprt"))
    assert shapes(server) == {"Plate": [True]}, out["warning"]
    assert inner.name in out["warning"] and str(inner.parent) not in out["warning"]


# ---------------------------------------------------------------------- an assembly that stays keeps what it shows


def side_kept(asm: Path, n: int = 0) -> float | None:
    """The side of the cube that component `n` has as its copy in the file `asm`."""
    return next((f["params"]["depth"] for f in loaded(asm)["components"][n]["part"].get("features", []) if f["type"] == "extrude"), None)


def changed_rig(docs, secret, kept: str) -> Path:
    """An open assembly with unsaved changes that shows Secret; its file has an older copy of it ("older"), or none ("none")."""
    nut = cube_file(docs / "Nut.oswprt", 3)
    asm = rig(docs / "Rig.oswasm", *([secret, nut] if kept == "older" else [nut]))
    ui("open_part", path=str(asm))
    if kept == "older":
        ui("move_component", name="Bolt-1", position=[1, 2, 3])
    else:
        agent("insert_component", source=str(secret))
    return asm


@pytest.mark.parametrize("kept", ["older", "none"])
@pytest.mark.parametrize("ends", ["copy", "failed"])
def test_an_assembly_that_stays_is_still_changed(server, trash, docs, secret, kept, ends):
    asm = changed_rig(docs, secret, kept)
    doc, n = S.APP.active_doc, 0 if kept == "older" else 1
    confirm = "copy" if ends == "copy" else "move"
    answer_it(mv(confirm=confirm))
    if ends == "failed":
        server.refuse["Nut"] = (500, "try later")
    out = mv(confirm=confirm)
    assert bool(out["failed"]) == (ends == "failed") and asm.exists()
    assert doc.dirty and side_kept(asm, n) == (COPY if kept == "older" else None)
    assert "Rig.oswasm still has unsaved changes" in out["warning"]
    assert str(SECRET) not in json.dumps(server.contents)
    ui("save_part")
    assert side_kept(asm, n) == SECRET and not doc.dirty
    S.APP.documents.clear()
    secret.unlink()
    ui("open_part", path=str(asm))
    assert ui("get_mass_properties")["volume"] == pytest.approx(27 + SECRET ** 3, rel=1e-6)


@pytest.mark.parametrize("kept", ["older", "none"])
def test_an_assembly_that_leaves_becomes_the_cloud_one(server, trash, docs, secret, kept):
    asm = changed_rig(docs, secret, kept)
    answer_it(mv())
    out = mv()
    assert not out["failed"] and not asm.exists() and secret.exists() and "unsaved changes" not in out["warning"]
    assert S.APP.active_doc.name == "Rig" and S.APP.active_doc.cloud
    assert str(SECRET) not in json.dumps(server.contents)


def test_an_assembly_whose_file_has_all_it_shows_is_saved(server, trash, docs, secret):
    rig(docs / "Rig.oswasm", secret, copy=SECRET)
    ui("open_part", path=str(docs / "Rig.oswasm"))
    ui("save_part")
    ui("move_component", name="Bolt-1", position=[1, 2, 3])
    answer_it(mv(confirm="copy"))
    out = mv(confirm="copy")
    assert not S.APP.active_doc.dirty and "unsaved changes" not in out["warning"]


@pytest.mark.parametrize("confirm", ["copy", "move"])
def test_a_subassembly_that_is_saved_on_the_way_keeps_what_it_shows(server, trash, docs, secret, confirm):
    sub = rig(docs / "Lib" / "Sub.oswasm", secret)
    top = put_in(written(docs / "Top.oswasm", [part_of("Sub-1", sub, loaded(sub))]), sub)
    for f in (top, sub):
        ui("open_part", path=str(f))
    ui("move_component", name="Bolt-1", position=[1, 2, 3])
    doc = S.APP.active_doc
    answer_it(mv(confirm=confirm, key="Top.oswasm"))
    out = mv(confirm=confirm, key="Top.oswasm")
    assert not out["failed"] and list(depths(server).values()) == [COPY] and sub.exists() == (confirm == "copy")
    if confirm == "copy":
        assert doc.dirty and side_kept(sub) == COPY and loaded(sub)["components"][0]["x"][3:] == [1, 2, 3]


def test_an_assembly_that_is_being_moved_still_counts_as_changed(server, trash, docs, secret, monkeypatch):
    """While the documents are sent the file is short of what is shown: closing openswx then asks, and a recovery copy is kept."""
    changed_rig(docs, secret, "none")
    doc, seen = S.APP.active_doc, []
    answer_it(mv(confirm="copy"))
    real = transfer.move_in
    monkeypatch.setattr(transfer, "move_in", lambda *a, **kw: seen.append((doc.dirty, sources.edited(doc))) or real(*a, **kw))
    mv(confirm="copy")
    assert seen == [(True, False)] and sources.edited(doc)


def test_an_assembly_that_is_edited_while_it_moves_keeps_its_tab(server, trash, docs, secret, monkeypatch):
    asm = changed_rig(docs, secret, "older")
    doc = S.APP.active_doc
    answer_it(mv())
    real = transfer.move_in

    def edited_meanwhile(*a, **kw):
        out = real.__globals__["_report"]
        monkeypatch.setattr(transfer, "_report", lambda *b: doc.components[1].__setattr__("fixed", False) or out(*b))
        return real(*a, **kw)
    monkeypatch.setattr(transfer, "move_in", edited_meanwhile)
    out = mv()
    assert out["failed"] and asm.exists() and doc.dirty and any(d is doc for d in S.APP.documents.values())


# ------------------------------------------------------------------------------------ copies used for files elsewhere


@pytest.mark.parametrize("how", ["move", "keep", "copy", "share"])
@pytest.mark.parametrize("changed", ["part", "assembly", "both", "none"])
@pytest.mark.parametrize("link", [None, "Secret"])
def test_a_file_outside_the_workspace_is_the_copy_in_the_file(server, trash, docs, secret, monkeypatch, how, changed, link):
    """Secret.oswprt is open, and outside: its component is the copy that the assembly's file has, and it stays as it is."""
    asm = rig(docs / "Rig.oswasm", secret)
    d = loaded(asm)
    d["components"][0]["link"] = link
    asm.write_text(json.dumps(d), encoding="utf-8")
    ui("open_part", path=str(secret))
    part = S.APP.active_doc
    if changed in ("part", "both"):
        ui("edit_feature", name="Boss-Extrude1", params={"depth": 40})
    ui("open_part", path=str(asm))
    if changed in ("assembly", "both"):
        ui("move_component", name="Bolt-1", position=[1, 2, 3])
    was, dirty = secret.read_bytes(), part.dirty
    monkeypatch.setenv("OPENSWX_WORKSPACE", str(docs))
    if how == "share" and changed in ("part", "both"):  # (as it is shown, once the user says so)
        q = agent("collab_enable", project="p1")
        assert names(q) == ["Secret.oswprt"] and server.contents == {}
        answer_it(q)
        out = agent("collab_enable", project="p1")
    else:
        out = let(lambda: agent("collab_enable", project="p1") if how == "share" else copy_of(who=agent) if how == "copy" else
                  mv(agent, "copy" if how == "keep" else "move"))
    assert "needs" not in out and list(depths(server).values()) == [COPY]
    assert secret.read_bytes() == was and part.dirty == dirty
    assert "Bolt-1 in Rig" in out["warning"]
    if how == "move":
        assert not asm.exists()
    else:
        assert side_kept(asm) == COPY


@pytest.mark.parametrize("confirm", ["copy", "move"])
def test_a_subassembly_outside_the_workspace_is_the_copy_in_the_file(server, trash, docs, secret, monkeypatch, tmp_path, confirm):
    sub = rig(tmp_path / "mine" / "Sub.oswasm", secret)
    asm = written(docs / "Rig.oswasm", [part_of("Sub-1", sub, loaded(sub))])
    ui("open_part", path=str(asm))
    ui("move_component", name="Sub-1", position=[4, 5, 6])
    for f in (sub, secret):
        ui("open_part", path=str(f))
    ui("edit_feature", name="Boss-Extrude1", params={"depth": 40})
    ui("activate_document", name="Sub")
    ui("move_component", name="Bolt-1", position=[1, 2, 3])
    was = sub.read_bytes(), secret.read_bytes()
    monkeypatch.setenv("OPENSWX_WORKSPACE", str(docs))
    out = let(lambda: mv(agent, confirm))
    assert "needs" not in out and not out["failed"] and list(depths(server).values()) == [COPY]
    assert (sub.read_bytes(), secret.read_bytes()) == was
    assert all(S.APP.documents[n].dirty for n in ("Sub", "Secret"))
    assert "Sub-1 in Rig was made" in out["warning"] and "Bolt-1 in Sub was made" in out["warning"]


def test_a_file_outside_the_workspace_that_has_no_copy(server, trash, docs, secret, monkeypatch, tmp_path):
    """The user put it in, and the assembly was not saved since."""
    ws = docs / "Work"
    other = cube_file(docs / "Else" / "Other.oswprt", 12)
    asm = rig(ws / "Rig.oswasm", cube_file(ws / "Nut.oswprt", 3))
    ui("open_part", path=str(asm))
    ui("insert_component", source=str(other))
    monkeypatch.setenv("OPENSWX_WORKSPACE", str(ws))
    out = let(lambda: agent("collab_enable", project="p1"))
    assert sorted(depths(server).values(), key=str) == [3.0, None] and "Other-1 in Rig has no shape" in out["warning"]


# ------------------------------------------------------------------------------- the list says what a save makes leave


@pytest.mark.parametrize("what", ["sub", "part"])
def test_an_open_file_with_changes_is_listed_as_leaving(server, trash, docs, events, what):
    nut = cube_file(docs / "Nut.oswprt", 3)
    sub = rig(docs / "Lib" / "Sub.oswasm", nut, copy=3)
    used = sub if what == "sub" else nut
    if what == "part":
        sub.unlink()
    asm = written(docs / "Rig.oswasm", [part_of("B-1", used, loaded(used))])
    other = written(docs / "Else" / "Other.oswasm", [part_of("B-1", used, loaded(used))])
    ui("open_part", path=str(asm))
    ui("open_part", path=str(used))
    if what == "sub":
        ui("move_component", name="Bolt-1", position=[1, 2, 3])
    else:
        ui("edit_feature", name="Boss-Extrude1", params={"depth": 4})
    ui("activate_document", name="Rig")
    q = mv(confirm=None)
    [row] = [m for m in q["moving"] if m["name"] == used.stem]
    assert row["leaves"] and Path(row["source"]) == used and str(used) in q["parts"] and str(used) in q["leaving"]
    assert q["assemblies"] == [str(other)] and q["unsaved"] == [used.stem, "Rig"]
    ui("activate_document", name=used.stem)
    out = mv()
    assert "needs" not in out and not out["failed"], out
    assert not used.exists() and other.exists()
    assert sorted(n for e, n in events if e == "trash") == sorted({"Nut.oswprt", used.name, "Rig.oswasm"})


def test_a_file_that_comes_up_while_saving_is_shown_first(server, trash, docs, events, monkeypatch):
    from openswx.core.assembly import AssemblyDocument
    nut, late = cube_file(docs / "Box" / "Nut.oswprt", 3), cube_file(docs / "Private" / "Late.oswprt", 44)
    sub = rig(docs / "Box" / "Sub.oswasm", nut)
    asm = written(docs / "Box" / "Rig.oswasm", [part_of("Sub-1", sub, loaded(sub))])
    ui("open_part", path=str(asm))
    ui("move_component", name="Sub-1", position=[1, 2, 3])
    mv(confirm=None, key="Box")
    real = AssemblyDocument.save
    monkeypatch.setattr(AssemblyDocument, "save", lambda self, *a, **k: (real(self, *a, **k), rig(sub, nut, late))[0])
    out = mv(key="Box")
    assert out["needs"] == "confirm_assemblies" and "Late" in [m["name"] for m in out["moving"]]
    assert server.contents == {} and late.exists() and [e for e in events if e[0] == "trash"] == []
    monkeypatch.setattr(AssemblyDocument, "save", real)
    assert "needs" not in mv(key="Box") and not late.exists()


@pytest.mark.parametrize("listed", [True, False])
def test_a_part_that_no_file_had_is_saved_on_the_way_without_a_second_list(server, trash, docs, listed):
    asm = put_in(rig(docs / "Rig.oswasm", cube_file(docs / "Nut.oswprt", 3)))
    S.new_part("Fresh")
    S.sketch_rectangle(S.create_sketch("Front")["sketch"], [0, 0], [5, 5])
    S.extrude("Sketch1", 5)
    ui("open_part", path=str(asm))
    ui("insert_component", source="Fresh")
    if listed:
        assert mv(confirm=None)["needs"] == "confirm_assemblies"
    out = mv()
    assert "needs" not in out and not out["failed"] and sorted(depths(server).values()) == [3.0, 5.0]


@pytest.mark.parametrize("late", ["Late.oswprt", "New.oswasm"])
@pytest.mark.parametrize("assembly", [True, False])
def test_what_comes_into_the_folder_as_the_move_begins_stays(server, trash, docs, monkeypatch, late, assembly):
    nut, pin = cube_file(docs / "Box" / "Nut.oswprt", 3), cube_file(docs / "Private" / "Pin.oswprt", 4)
    if assembly:
        rig(docs / "Box" / "Rig.oswasm", nut)
        mv(confirm=None, key="Box")
    real, new = transfer.move_in, docs / "Box" / late

    def begins(*a, **kw):
        cube_file(new, 45) if new.suffix == ".oswprt" else rig(new, pin)
        return real(*a, **kw)
    monkeypatch.setattr(transfer, "move_in", begins)
    out = mv(key="Box")
    assert new.exists() and pin.exists() and not {45.0, 4.0} & set(depths(server).values())
    assert [i["state"] for i in out["items"] if i["name"] == late][:1] in (["skipped"], ["failed"])


# ----------------------------------------------------------------------------------- the result names what was a copy


@pytest.mark.parametrize("how", ["copy", "share", "move"])
def test_the_result_names_the_components_that_are_copies(server, trash, docs, secret, how):
    asm = put_in(rig(docs / "Rig.oswasm", secret, secret, cube_file(docs / "Pin.oswprt", 4)), docs / "Pin.oswprt")
    if how == "share":
        ui("open_part", path=str(asm))

    def go():
        return copy_of() if how == "copy" else mv(confirm="copy") if how == "move" else ui("collab_enable", project="p1")
    answer_it(go())
    lacks = " The assembly file on this computer, Rig.oswasm, does not have the shapes that Bolt-1 and Nut-1 showed either."
    assert go()["warning"] == ("Bolt-1 and Nut-1 in Rig were made from the copies in the assembly, not from their files."
                               + (lacks if how == "share" else ""))


def test_the_result_of_a_retry_names_them_too(server, trash, docs, secret):
    put_in(rig(docs / "Rig.oswasm", secret, cube_file(docs / "Nut.oswprt", 3)), docs / "Nut.oswprt")
    answer_it(mv())
    server.refuse["Nut"] = (500, "try later")
    assert mv()["failed"]
    server.refuse.clear()
    out = mv()
    assert not out["failed"] and "Bolt-1 in Rig was made from the copy in the assembly, not from its file." in out["warning"]
