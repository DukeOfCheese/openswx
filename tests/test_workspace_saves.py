"""An agent with a workspace (OPENSWX_WORKSPACE) writes and deletes only in it, also where the command names no file: a
document has a file of its own, an assembly saves its parts, some commands have a folder of openswx as their default."""

# ruff: noqa: F811 (fixtures are imported, then asked for by name)

from __future__ import annotations

import json
import os
import threading

import pytest

from openswx import session as S
from openswx.system import autosave, recovery, settings
from test_workspace import _as, _block, places  # noqa: F401

OUTSIDE = "outside the agent workspace"
WHO = ["agent", "agent job"]


def ui(name, /, **args):
    return S.call(name, args, "ui")


def agent(name, /, **args):
    return S.call(name, args, "agent")


def depth(path, n: int = 0) -> float:
    """The depth of the block in the part file `path`, or in the copy that the assembly file `path` has of its component `n`."""
    d = json.loads(path.read_text(encoding="utf-8"))
    d = d["components"][n]["part"] if "components" in d else d
    return next(f["params"]["depth"] for f in d["features"] if f["type"] == "extrude")


def edit(depth, who=agent):
    who("edit_feature", name="Boss-Extrude1", params={"depth": depth})


def everything(*folders) -> dict:
    """Every file there (without what openswx notes about the documents of this session: it has a file open for that)."""
    return {str(p): p.read_bytes() for f in folders for p in f.rglob("*") if p.is_file() and p.parent.name != "collab"}


def link(at, to):
    try:
        at.symlink_to(to)
    except OSError:
        pytest.skip("this user cannot make links")


@pytest.fixture
def mine(places):
    """(the workspace, a part of the user's outside it, that is open)."""
    ws, out = places
    _block(out / "Mine.oswprt", 20)
    ui("open_part", path=str(out / "Mine.oswprt"))
    return ws, out / "Mine.oswprt"


# ------------------------------------------------------------------------------------------------------------- parts


@pytest.mark.parametrize("who", WHO)
def test_saving_without_a_path_writes_no_file_outside(mine, who):
    ws, file = mine
    edit(21)
    was = everything(ws.parent)
    with pytest.raises(S.CommandError, match="nothing was written.*give a path"):
        _as(who, "save_part", {})
    with pytest.raises(S.CommandError, match="nothing was written"):
        agent("batch", commands=[{"name": "save_part"}])
    assert everything(ws.parent) == was
    assert S.APP.doc.dirty and S.APP.doc.path == str(file)
    ui("save_part")  # (the user's own Save)
    assert depth(file) == 21 and not S.APP.doc.dirty


def test_saving_with_a_path_makes_a_copy(mine):
    ws, file = mine
    doc = S.APP.doc
    edit(21)
    was = file.read_bytes()
    got = agent("save_part", path="Copy.oswprt")
    assert got == {"saved": str(ws / "Copy.oswprt"), "copy": True}
    assert depth(ws / "Copy.oswprt") == 21 and file.read_bytes() == was
    assert (doc.path, doc.name, doc.dirty) == (str(file), "Mine", True) and list(S.APP.documents) == ["Mine"]
    edit(22)
    agent("save_part", path="Copy.oswprt")  # (again: it is nobody's open document)
    assert depth(ws / "Copy.oswprt") == 22
    ui("save_part")
    assert depth(file) == 22 and depth(ws / "Copy.oswprt") == 22


def test_a_clean_document_stays_clean(mine):
    ws, file = mine
    agent("save_part", path="Copy.oswprt")
    assert S.APP.doc.path == str(file) and not S.APP.doc.dirty


def test_documents_of_the_workspace_and_new_ones_are_saved_as_ever(places):
    ws, out = places
    _block(ws / "In.oswprt", 3)
    agent("open_part", path="In.oswprt")
    edit(4)
    agent("save_part")
    assert depth(ws / "In.oswprt") == 4
    assert agent("save_part", path="Two.oswprt") == {"saved": str(ws / "Two.oswprt")}
    assert S.APP.doc.path == str(ws / "Two.oswprt") and S.APP.doc.name == "Two"
    agent("new_part", name="New")
    agent("save_part", path="New.oswprt")
    assert S.APP.doc.path == str(ws / "New.oswprt")


def test_without_a_workspace_and_for_the_user_nothing_changes(mine, monkeypatch):
    ws, file = mine
    edit(21, ui)
    assert ui("save_part", path=str(ws / "Theirs.oswprt")) == {"saved": str(ws / "Theirs.oswprt")}
    assert S.APP.doc.path == str(ws / "Theirs.oswprt")
    monkeypatch.delenv("OPENSWX_WORKSPACE")
    ui("open_part", path=str(file))
    edit(23)
    agent("save_part")
    assert depth(file) == 23


def test_the_real_place_of_a_file_counts(places):
    ws, out = places
    _block(out / "Real.oswprt", 20)
    link(ws / "Link.oswprt", out / "Real.oswprt")
    ui("open_part", path=str(ws / "Link.oswprt"))
    edit(21)
    with pytest.raises(S.CommandError, match="nothing was written"):
        agent("save_part")
    for path in ("Link", "Link.oswprt"):  # (the ending is added after the name was looked at)
        with pytest.raises(S.CommandError, match=OUTSIDE):
            agent("save_part", path=path)
    assert depth(out / "Real.oswprt") == 20


def test_a_plugins_command_that_saves(mine, monkeypatch):
    ws, file = mine
    edit(21)

    def save_it() -> dict:
        """A command of a plugin."""
        return {"saved": S.APP.doc.save()}
    monkeypatch.setattr(S, "COMMANDS", dict(S.COMMANDS))
    S.command(category="gears")(save_it)
    with pytest.raises(S.CommandError, match=OUTSIDE):
        agent("save_it")
    assert depth(file) == 20
    ui("save_it")
    assert depth(file) == 21


# -------------------------------------------------------------------------------------------------------- assemblies


@pytest.fixture
def kit(places):
    """An assembly in the workspace of a part there and one outside, all three open; the active document is the assembly."""
    ws, out = places
    _block(ws / "In.oswprt", 3)
    _block(out / "Mine.oswprt", 20)
    for f in (ws / "In.oswprt", out / "Mine.oswprt"):
        ui("open_part", path=str(f))
    ui("new_assembly", name="Kit")
    for n in ("In", "Mine"):
        ui("insert_component", source=n)
    ui("save_part", path=str(ws / "Kit.oswasm"))
    for n, d in (("In", 4), ("Mine", 21)):
        agent("activate_document", name=n)
        edit(d)
    agent("activate_document", name="Kit")
    return ws, out


def test_an_assembly_leaves_the_parts_outside_as_they_are(kit):
    ws, out = kit
    was = (out / "Mine.oswprt").read_bytes()
    got = agent("save_part")
    assert got["parts"] == [str(ws / "In.oswprt")] and depth(ws / "In.oswprt") == 4
    assert (out / "Mine.oswprt").read_bytes() == was and [p.name for p in out.iterdir()] == ["Mine.oswprt"]
    assert "Mine" in got["warning"] and "unsaved" in got["warning"] and "In " not in got["warning"] and str(out) not in got["warning"]
    assert S.APP.documents["Mine"].dirty and not S.APP.documents["In"].dirty
    assert S.APP.asm.components[1].doc(S.APP.documents).body.volume == pytest.approx(20 * 20 * 21)
    assert depth(ws / "Kit.oswasm", 1) == 21  # (what the assembly shows is in its own file)
    assert ui("save_part")["parts"] == [str(out / "Mine.oswprt")]
    assert depth(out / "Mine.oswprt") == 21 and not S.APP.documents["Mine"].dirty


def test_a_subassembly_outside_is_left_alone_too(places):
    ws, out = places
    _block(out / "Mine.oswprt", 20)
    ui("open_part", path=str(out / "Mine.oswprt"))
    ui("new_assembly", name="Sub")
    ui("insert_component", source="Mine")
    ui("save_part", path=str(out / "Sub.oswasm"))
    ui("new_assembly", name="Top")
    ui("insert_component", source="Sub")
    ui("save_part", path=str(ws / "Top.oswasm"))
    agent("activate_document", name="Sub")
    agent("move_component", name="Mine-1", position=[1, 2, 3])
    agent("activate_document", name="Top")
    was = everything(out)
    got = agent("save_part")
    assert everything(out) == was and "Sub" in got["warning"] and "parts" not in got
    assert S.APP.documents["Sub"].dirty


def test_a_copy_of_an_assembly_outside_has_what_it_shows(places):
    ws, out = places
    _block(out / "Mine.oswprt", 20)
    _block(out / "Other.oswprt", 7)
    ui("open_part", path=str(out / "Mine.oswprt"))
    ui("new_assembly", name="Kit")
    for source in ("Mine", str(out / "Other.oswprt")):
        ui("insert_component", source=source)
    ui("save_part", path=str(out / "Kit.oswasm"))
    agent("activate_document", name="Mine")
    edit(21)
    agent("activate_document", name="Kit")
    asm, was = S.APP.asm, everything(out)
    with pytest.raises(S.CommandError, match="nothing was written"):
        agent("save_part")
    got = agent("save_part", path="Copy.oswasm")
    assert got["copy"] is True and "Mine" in got["warning"]
    assert everything(out) == was and asm.path == str(out / "Kit.oswasm") and asm.name == "Kit"
    assert [p.name for p in ws.iterdir()] == ["Copy.oswasm"] and depth(ws / "Copy.oswasm") == 21
    for who in (agent, ui):
        S.APP.documents.clear()
        who("open_part", path=str(ws / "Copy.oswasm"))
        edited, other = S.APP.asm.components
        assert edited.doc({}).body.volume == pytest.approx(20 * 20 * 21) and edited.file is None  # (what the copy was made of)
        assert other.doc({}).body.volume == pytest.approx(7 ** 3) and not other.missing
        assert (ws / other.file).resolve() == (out / "Other.oswprt").resolve()  # (found from the copy's own place)


def test_a_part_without_a_file_goes_beside_the_assembly_but_through_no_link(places):
    ws, out = places
    ui("new_part", name="Fresh")
    sk = S.create_sketch("Top")["sketch"]
    S.sketch_rectangle(sk, [0, 0], [5, 5])
    S.extrude(sk, 5)
    ui("new_assembly", name="Kit")
    ui("insert_component", source="Fresh")
    link(ws / "Fresh.oswprt", out / "Fresh.oswprt")  # (nothing is there yet)
    with pytest.raises(S.CommandError, match=OUTSIDE):
        agent("save_part", path="Kit.oswasm")
    assert list(out.iterdir()) == [] and not (ws / "Kit.oswasm").exists()
    (ws / "Fresh.oswprt").unlink()
    agent("save_part", path="Kit.oswasm")
    assert (ws / "Fresh.oswprt").is_file()


# --------------------------------------------------------------------------------------------------- the other routes


def test_the_drawing_of_a_document_outside(mine):
    ws, file = mine
    agent("drawing_new")
    with pytest.raises(S.CommandError, match="nothing was written.*give a path"):
        agent("save_drawing_document")  # (beside the model)
    ui("save_drawing_document")
    own = file.with_suffix(".oswdrw")
    was = own.read_bytes()
    agent("drawing_title_block", title="Changed")
    with pytest.raises(S.CommandError, match="nothing was written"):
        agent("save_drawing_document")
    got = agent("save_drawing_document", path="Copy.oswdrw")
    assert got["copy"] is True and "Changed" in (ws / "Copy.oswdrw").read_text(encoding="utf-8")
    assert own.read_bytes() == was and S.APP.doc.drawing_path == str(own)


@pytest.fixture
def _autosave(monkeypatch, tmp_path):
    monkeypatch.setenv("OPENSWX_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(autosave, "DEBOUNCE", 0.05)
    ui("set_settings", values={"autosave_local": True})
    yield
    autosave.cancel_all()
    settings.reset()


def test_what_an_agent_changed_outside_waits_for_the_users_save(mine, _autosave):
    ws, file = mine
    was = file.read_bytes()
    edit(21)
    agent("set_material", name="Brass")
    assert autosave.wait_idle(5) and file.read_bytes() == was
    edit(22, ui)  # (the user goes on in it)
    assert autosave.wait_idle(5) and file.read_bytes() == was
    assert S.APP.doc.dirty and ui("list_documents")["documents"][0]["not_autosaved"] is True
    ui("save_part")
    assert depth(file) == 22 and "not_autosaved" not in ui("list_documents")["documents"][0]
    edit(23, ui)
    assert autosave.wait_idle(5) and depth(file) == 23  # (and from then on as before)
    edit(24)
    autosave.flush_all(S.APP)
    ui("close_document")
    assert depth(file) == 23


def test_an_agent_does_not_close_what_waits_for_the_users_save(places, _autosave):
    ws, out = places
    file = out / "Mine.oswprt"
    _block(ws / "In.oswprt", 3)
    _block(file, 20)
    ui("open_part", path=str(file))
    doc = S.APP.doc
    edit(21)
    edit(22, ui)
    for go in (lambda: agent("close_document", name="Mine"), lambda: _as("agent job", "close_document", {"name": "Mine"}),
               lambda: agent("batch", commands=[{"name": "close_document", "args": {"name": "Mine"}}])):
        with pytest.raises(S.CommandError, match="the user has to save or close it"):
            go()
    agent("open_part", path="In.oswprt")
    agent("close_document")
    with pytest.raises(S.CommandError):  # (it is not in the workspace)
        agent("open_part", path=str(file))
    assert S.APP.documents["Mine"] is doc and doc.dirty and doc.features[-1]["params"]["depth"] == 22
    ui("save_part")
    assert depth(file) == 22 and "Mine" not in agent("close_document", name="Mine")["documents"]


def test_what_the_user_changes_while_an_agents_command_runs_is_theirs(mine, _autosave):
    """A long command lets others work meanwhile."""
    ws, file = mine

    def during(change_first):
        @S.command(category="edit")
        def long_one() -> dict:
            """A command that lets go of the lock."""
            if change_first:
                S.APP.documents["Mine"].material = {"name": "Agent's"}
                S.APP.documents["Mine"].dirty = True
            with S.unlocked():
                t = threading.Thread(target=lambda: ui("edit_feature", name="Boss-Extrude1", params={"depth": 30 + change_first}))
                t.start()
                t.join(20)
            return {}
        try:
            agent("long_one")
        finally:
            del S.COMMANDS["long_one"]
    during(False)
    assert not autosave.waits_for_save(S.APP.doc) and not getattr(S.APP.doc, "changed_by_agent", False) and autosave.wait_idle(5) and depth(file) == 30
    during(True)
    assert S.APP.doc.changed_by_agent and autosave.wait_idle(5) and depth(file) == 30


def test_a_recovered_part_still_waits_for_the_users_save(mine, _autosave):
    ws, file = mine
    edit(21)
    assert recovery.save_now(S.APP) == ["Mine"]
    d = recovery.session_dir()
    d.rename(d.with_name("999999999-1"))
    S.APP.documents.clear()
    recovery.clean_exit()
    [e] = ui("list_recovered")["recovered"]
    ui("recover_document", id=e["id"])
    assert autosave.waits_for_save(S.APP.doc) and S.APP.doc.path == str(file)
    edit(22, ui)
    assert autosave.wait_idle(5) and depth(file) == 20


@pytest.fixture
def _ended():
    yield
    recovery.clean_exit(asked=True)
    recovery._state["asked"] = False


@pytest.mark.parametrize("asks", [True, False])
@pytest.mark.parametrize("answer", [True, False])
def test_closing_the_window_asks_about_a_part_that_waits(mine, _autosave, monkeypatch, asks, answer):
    from openswx.shell import desktop
    ws, file = mine
    ui("set_settings", values={"confirm_close": asks})
    asked = []

    class Window:
        def create_confirmation_dialog(self, title, message):
            asked.append(message)
            return answer
    monkeypatch.setattr(desktop.sys, "platform", "win32")
    edit(21, ui)
    assert desktop.may_close(Window()) is (answer if asks else True) and len(asked) == asks
    asked.clear()
    edit(22)
    assert desktop.may_close(Window()) is answer and len(asked) == 1 and "Mine" in asked[0]


def test_a_question_that_cannot_be_shown_is_no_answer(mine, _autosave, monkeypatch):
    from openswx.shell import desktop

    class Window:
        def create_confirmation_dialog(self, title, message):
            return True
    edit(21)
    monkeypatch.setattr(desktop.sys, "platform", "win32")
    assert desktop.may_close(Window()) and desktop._closing["asked"]
    monkeypatch.setattr(desktop.sys, "platform", "darwin")
    monkeypatch.setitem(desktop.sys.modules, "webview.platforms.cocoa", None)  # (its import fails)
    assert desktop.may_close(Window()) and not desktop._closing["asked"]


def test_an_end_that_cannot_ask_keeps_the_copy(mine, _autosave, _ended):
    ws, file = mine
    edit(21)
    recovery.clean_exit()  # (as at the end of the process)
    [copy] = recovery.root().glob("*/Mine.oswprt")
    assert depth(copy) == 21 and depth(file) == 20


def test_an_end_after_the_user_was_asked_keeps_none(mine, _autosave, _ended):
    ws, file = mine
    edit(21)
    recovery.save_now(S.APP)
    recovery.clean_exit(asked=True)
    recovery.clean_exit()  # (atexit)
    assert list(recovery.root().glob("*/Mine.oswprt")) == []


def test_quitting_from_the_tray_keeps_the_copy(mine, _autosave, _ended):
    from openswx.shell import tray
    edit(21)
    tray.shutdown(exit=lambda code: None)
    [copy] = recovery.root().glob("*/Mine.oswprt")
    assert depth(copy) == 21


def test_autosave_goes_on_for_what_the_agent_did_not_change(mine, _autosave):
    ws, file = mine
    _block(ws / "In.oswprt", 3)
    ui("open_part", path=str(file))
    edit(21, ui)
    agent("open_part", path="In.oswprt")
    edit(4)
    assert autosave.wait_idle(5)
    assert depth(file) == 21 and depth(ws / "In.oswprt") == 4


def test_recovery_copies_of_documents_outside_are_the_users(places, tmp_path, monkeypatch):
    ws, out = places
    monkeypatch.setenv("OPENSWX_HOME", str(tmp_path / "home"))
    d = recovery.root() / "1-1"
    d.mkdir(parents=True)
    _block(ws / "In.oswprt", 3)
    for name, path in (("In", ws / "In.oswprt"), ("Mine", out / "Mine.oswprt"), ("Never", None)):
        (d / f"{name}.oswprt").write_bytes((ws / "In.oswprt").read_bytes())
        (d / f"{name}.json").write_text(json.dumps({"name": name, "kind": "part", "path": path and str(path)}), encoding="utf-8")
    was = everything(d)
    for name in ("Mine", "Never"):
        for command in ("discard_recovered", "recover_document"):
            with pytest.raises(S.CommandError, match="ask the user"):
                agent(command, id=f"1-1/{name}")
    with pytest.raises(S.CommandError, match="ask the user"):
        agent("discard_recovered")
    assert everything(d) == was and "Mine" not in S.APP.documents
    assert agent("discard_recovered", id="1-1/In") == {"discarded": 1}
    assert ui("discard_recovered") == {"discarded": 2}


def test_folders_of_openswx_that_are_a_default(places, tmp_path, monkeypatch):
    ws, out = places
    monkeypatch.setenv("OPENSWX_HOME", str(tmp_path / "home"))
    ui("pdm_set_vault", path=str(tmp_path / "vault"))
    _block(out / "Mine.oswprt", 20)
    ui("pdm_check_in", path=str(out / "Mine.oswprt"))
    copy = tmp_path / "home" / "workspace" / "Mine.oswprt"
    ui("pdm_check_out", name="Mine.oswprt", open=False)
    copy.write_bytes(b"the user's work")
    ui("open_part", path=str(out / "Mine.oswprt"))
    was = everything(tmp_path)
    for name, args in (("pdm_check_out", {"name": "Mine.oswprt"}), ("pdm_get_version", {"name": "Mine.oswprt"}), ("pdm_check_in", {})):
        with pytest.raises(S.CommandError, match=OUTSIDE):
            agent(name, **args)
    agent("macro_start")
    with pytest.raises(S.CommandError, match=OUTSIDE):
        agent("macro_stop")
    assert everything(tmp_path) == was
    assert agent("macro_stop", path="m.py")["path"] == str(ws / "m.py")  # (it was still recording)
    agent("pdm_get_version", name="Mine.oswprt", dest_dir="got")
    assert (ws / "got" / "Mine.oswprt").is_file()


def test_items_of_the_design_library_are_not_replaced_or_deleted(places, tmp_path, monkeypatch):
    ws, out = places
    monkeypatch.setenv("OPENSWX_HOME", str(tmp_path / "home"))
    _block(ws / "In.oswprt", 3)
    ui("open_part", path=str(ws / "In.oswprt"))
    ui("add_part_to_design_library")
    lib = ui("save_library_feature", name="Boss", features=["Boss-Extrude1"])["saved"]
    was = everything(tmp_path / "home")
    for name, args in (("add_part_to_design_library", {}), ("add_part_to_design_library", {"path": "In.oswprt"}),
                       ("save_library_feature", {"name": "Boss", "features": ["Boss-Extrude1"]}), ("delete_library_item", {"path": lib})):
        with pytest.raises(S.CommandError, match="ask the user"):
            agent(name, **args)
    assert everything(tmp_path / "home") == was
    assert os.path.exists(agent("save_library_feature", name="Another", features=["Boss-Extrude1"])["saved"])


def test_custom_materials_are_not_replaced_or_deleted(places, tmp_path, monkeypatch):
    monkeypatch.setenv("OPENSWX_HOME", str(tmp_path / "home"))
    ui("save_custom_material", name="Mine", properties={"density": 1000})
    was = everything(tmp_path / "home")
    for name, args in (("save_custom_material", {"name": "Mine", "properties": {"density": 1}}),
                       ("save_custom_material", {"name": " mine ", "properties": {"density": 1}}), ("delete_custom_material", {"name": "Mine"})):
        with pytest.raises(S.CommandError, match="ask the user"):
            agent(name, **args)
    assert everything(tmp_path / "home") == was
    agent("save_custom_material", name="Another", properties={"density": 2})
    monkeypatch.delenv("OPENSWX_WORKSPACE")
    agent("delete_custom_material", name="Mine")


@pytest.mark.parametrize("name", ["export_handoff_pack", "build_files", "pack_and_go", "pdm_get_version", "pdm_check_out"])
def test_a_link_that_is_not_written_is_no_matter(places, tmp_path, monkeypatch, name):
    ws, out = places
    monkeypatch.setenv("OPENSWX_HOME", str(tmp_path / "home"))
    _block(ws / "P.oswprt", 5)
    ui("open_part", path=str(ws / "P.oswprt"))
    ui("pdm_check_in", path=str(ws / "P.oswprt"))
    (ws / "to").mkdir()
    link(ws / "to" / "unrelated.txt", out / "theirs")
    arg = {"dest_dir": "to", "name": "P.oswprt"} if name.startswith("pdm") else {"folder": "to"}
    agent(name, **arg)
    assert len(list((ws / "to").iterdir())) > 1 and not (out / "theirs").exists()


@pytest.mark.parametrize("name, at", [("pdm_get_version", "P.oswprt"), ("pdm_check_out", "P.oswprt"), ("export_handoff_pack", "P.png"),
                                      ("export_handoff_pack", "P-properties.json"), ("export_handoff_pack", "P.pdf"), ("export_handoff_pack", "P.step"),
                                      ("export_handoff_pack", "P-requirements.json"), ("build_files", "P.step"), ("build_files", "BUILD.md"), ("pack_and_go", "P.oswprt")])
def test_a_link_in_the_folder_that_would_be_written(places, tmp_path, monkeypatch, name, at):
    ws, out = places
    monkeypatch.setenv("OPENSWX_HOME", str(tmp_path / "home"))
    _block(ws / "P.oswprt", 5)
    ui("open_part", path=str(ws / "P.oswprt"))
    ui("pdm_check_in", path=str(ws / "P.oswprt"))
    ui("drawing_new")
    ui("add_requirement", name="Light", quantity="mass", op="<", value=1000) if at == "P-requirements.json" else None
    (ws / "to").mkdir()
    (out / "theirs").write_text("theirs", encoding="utf-8")
    link(ws / "to" / at, out / "theirs")
    arg = {"dest_dir": "to", "name": "P.oswprt"} if name.startswith("pdm") else {"folder": "to"}
    try:
        got = agent(name, **arg)
    except S.CommandError as exc:
        assert OUTSIDE in str(exc) or name == "pack_and_go"
    else:
        assert OUTSIDE in json.dumps(got) and at not in [f["file"] if isinstance(f, dict) else f for f in got["files"]]
    assert (out / "theirs").read_text(encoding="utf-8") == "theirs"


def test_a_pack_of_the_workspace_itself_puts_no_zip_beside_it(places):
    ws, out = places
    _block(ws / "In.oswprt", 3)
    agent("open_part", path="In.oswprt")
    was = sorted(ws.parent.iterdir())
    with pytest.raises(S.CommandError, match=OUTSIDE):
        agent("export_handoff_pack", folder=".")
    assert sorted(ws.parent.iterdir()) == was
    assert "zip" not in agent("export_handoff_pack", folder=".", zip_file=False)
    agent("export_handoff_pack", folder="pack")
    assert (ws / "pack.zip").is_file()


@pytest.mark.parametrize("name, args, at", [
    ("export_sketch_dxf", {"sketch": "Sketch1", "path": "s"}, "s.dxf"),
    ("create_drawing", {"path": "d"}, "d.svg"),
    ("export_script", {"path": "steps"}, "steps.py"),
    ("export_file", {"path": "m.gltf"}, "m.bin"),
    ("export_drawing", {"path": "sheets.svg"}, "sheets-Sheet2.svg"),
    ("export_handoff_pack", {"folder": "."}, "manifest.json"),
    ("build_files", {"folder": "."}, "parts.csv"),
])
def test_a_link_where_a_command_writes_beside_the_name_it_was_given(places, name, args, at):
    ws, out = places
    agent("new_part", name="P")
    sk = S.create_sketch("Top")["sketch"]
    S.sketch_rectangle(sk, [0, 0], [5, 5])
    S.extrude(sk, 5)
    if name == "export_drawing":
        agent("drawing_new")
        agent("drawing_add_sheet")
        assert S.APP.doc.drawing["sheets"][1]["name"] == "Sheet2"
    (out / "theirs").write_text("theirs", encoding="utf-8")
    link(ws / at, out / "theirs")
    with pytest.raises(S.CommandError, match=OUTSIDE):
        agent(name, **args)
    assert (out / "theirs").read_text(encoding="utf-8") == "theirs"
