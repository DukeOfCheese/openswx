"""Which file or open document a component follows (openswx/core/sources.py): its own file or the very document it came
from, never one that only has the same name; and nothing but a step of the assembly itself changes that."""
import json
import os
import shutil
from pathlib import Path

import pytest

from core_helpers import S
from openswx.core import sources
from openswx.system import recovery
from test_hole_series import BLOCK, PEG, _drill
from test_network_shares import PARTS, kit  # noqa: F401
from test_stored_paths import HOST, share  # noqa: F401
from test_keep_open_work import _cube, _deeper, _file, _files, _missing, _rig, _stored, rig, ui  # noqa: F401

PLAIN = 2 * 10 ** 3 + 5 ** 3  # (the rig: two 10 mm cubes and a 5 mm one)
DEEP = 2 * 10 * 10 * 30 + 5 ** 3  # (the cubes 30 mm deep)


def _total() -> float:
    return sum(_volumes().values())


def _volumes() -> dict:
    asm = next(d for d in S.APP.documents.values() if getattr(d, "kind", "part") == "assembly")
    return {c.name: c.doc(S.APP.documents).body.volume for c in asm.components}


def _depth(path: Path) -> float:
    return json.loads(path.read_text(encoding="utf-8"))["features"][1]["params"]["depth"]


def _reopened(path: Path) -> float:
    S.APP.documents.clear()
    ui("open_part", path=str(path))
    return _total()


def _copy(rig: Path, depth: float | None = 30) -> None:  # noqa: F811
    """The rig open with Block's file missing, and the assembly's copy of it in a tab."""
    _missing(rig)
    ui("open_part", path=str(rig))
    ui("edit_in_context", component="Block-1")
    if depth:
        _deeper(depth)


# --------------------------------------------------------------------------- two open documents never have one file


@pytest.mark.parametrize("origin", ["ui", "agent"])
@pytest.mark.parametrize("dirty", [False, True])
def test_save_as_onto_the_file_of_another_open_part_is_refused(rig, origin, dirty):  # noqa: F811
    block = rig.parent / "parts" / "Block.oswprt"
    ui("open_part", path=str(rig))
    ui("open_part", path=str(block))
    if dirty:
        _deeper(30)
    other, held = _cube("Other", 7), block.read_bytes()
    with pytest.raises(S.CommandError, match=r"Block\.oswprt is open as Block.*close that document first, or save under another name"):
        S.call("save_part", {"path": str(block)}, origin)
    assert block.read_bytes() == held and other.path is None and other.name == "Other" and other.dirty
    ui("close_document", name="Block")
    ui("save_part", path=str(block))
    assert _depth(block) == 7


def _spellings(path: Path) -> list[str]:
    out = [str(path.parent / "x" / ".." / path.name), str(path.with_suffix(""))]
    (path.parent / "x").mkdir()
    link = path.parent.parent / "link"
    try:
        link.symlink_to(path.parent, target_is_directory=True)
        out.append(str(link / path.name))
    except OSError:  # (Windows allows it only with a setting)
        pass
    if os.path.exists(str(path).swapcase()):  # (a disk that ignores the case of letters)
        out.append(str(path).swapcase()[:-7] + ".oswprt")
    return out


def test_however_the_path_is_written(rig):  # noqa: F811
    block = rig.parent / "parts" / "Block.oswprt"
    ui("open_part", path=str(block))
    _cube("Other", 7)
    held = block.read_bytes()
    for path in _spellings(block):
        with pytest.raises(S.CommandError, match="is open as Block"):
            ui("save_part", path=path)
    assert block.read_bytes() == held


def test_an_assembly_is_not_saved_over_an_open_one(rig):  # noqa: F811
    ui("open_part", path=str(rig))
    ui("new_assembly", name="Second")
    held = rig.read_bytes()
    with pytest.raises(S.CommandError, match="Rig.oswasm is open as Rig"):
        ui("save_part", path=str(rig))
    assert rig.read_bytes() == held


def test_nothing_is_moved_to_the_place_of_an_open_part_whose_file_is_gone(rig, monkeypatch):  # noqa: F811
    monkeypatch.setenv("OPENSWX_HOME", str(rig.parent / "home"))
    monkeypatch.setenv("OPENSWX_DOCUMENTS", str(rig.parent))
    ui("files_roots")
    parts = rig.parent / "parts"
    ui("open_part", path=str(parts / "Block.oswprt"))
    ui("open_part", path=str(parts / "Peg.oswprt"))
    (parts / "Block.oswprt").unlink()
    with pytest.raises(S.CommandError, match="open document Block"):
        ui("files_rename", root="local", key="parts/Peg.oswprt", name="Block.oswprt")
    assert (parts / "Peg.oswprt").is_file() and not (parts / "Block.oswprt").exists()


def test_a_recovered_part_whose_file_is_open_gets_no_file(rig, monkeypatch):  # noqa: F811
    block = rig.parent / "parts" / "Block.oswprt"
    copy = Path(shutil.copy(block, rig.parent / "copy.oswprt"))
    ui("open_part", path=str(block))
    _recoverable(monkeypatch, {"name": "Block", "kind": "part", "path": str(block), "file": str(copy)})
    got = ui("recover_document", id="0")
    assert got["path"] is None and "is open as Block" in got["warning"] and S.APP.doc.path is None and len(S.APP.documents) == 2


# ---------------------------------------------------------------------------------------- the autosave only looks


def test_the_autosave_changes_nothing_in_the_assembly(rig, monkeypatch):  # noqa: F811
    monkeypatch.setenv("OPENSWX_HOME", str(rig.parent / "home"))
    recovery.clean_exit()
    recovery._state["stop"].clear()
    _missing(rig)
    ui("open_part", path=str(rig))
    _step()
    ui("edit_in_context", component="Block-1")
    _deeper(30)
    recovery.save_now(S.APP)
    saved = next(recovery.session_dir().glob("*.oswasm"))
    assert _depth_in(saved) == 30  # (the recovery copy has the edit)
    ui("undo")
    ui("activate_document", name="Rig")
    assert _total() == pytest.approx(PLAIN)
    assert "warning" not in ui("save_part")
    assert _depth_in(rig) == 10 and _stored(rig)[0]["file"] == "parts/Block.oswprt"
    recovery.clean_exit()


def _depth_in(asm: Path) -> float:
    return _stored(asm)[0]["part"]["features"][1]["params"]["depth"]


# ------------------------------------------------------------------------------------------------- Pack and Go


def test_pack_and_go_takes_the_part_that_is_shown(rig, tmp_path):  # noqa: F811
    """Not an open part that only has the name of one; an open one with what is not saved yet."""
    ui("open_part", path=str(rig))
    _cube("Block", 40)
    ui("open_part", path=str(rig.parent / "parts" / "Peg.oswprt"))
    _deeper(9)
    ui("activate_document", name="Rig")
    ui("pack_and_go", folder=str(tmp_path / "out"))
    assert _depth(tmp_path / "out" / "Block.oswprt") == 10 and _depth(tmp_path / "out" / "Peg.oswprt") == 9
    assert _reopened(tmp_path / "out" / "Rig.oswasm") == pytest.approx(2 * 10 ** 3 + 5 * 5 * 9)


def test_two_parts_of_one_name_are_both_packed(tmp_path):
    a, b = _file(tmp_path / "a" / "Block.oswprt", 10), _file(tmp_path / "b" / "Block.oswprt", 20)
    ui("open_part", path=str(_rig(tmp_path, a, b)))
    ui("open_part", path=str(b))
    ui("activate_document", name="Rig")
    ui("pack_and_go", folder=str(tmp_path / "out"))
    assert _files(tmp_path / "out") == ["Block (2).oswprt", "Block.oswprt", "Rig.oswasm"]
    assert _reopened(tmp_path / "out" / "Rig.oswasm") == pytest.approx(10 ** 3 + 20 ** 3)


def test_pack_and_go_leaves_the_file_of_an_open_part_alone(rig):  # noqa: F811
    ui("open_part", path=str(rig))
    ui("open_part", path=str(rig.parent / "parts" / "Block.oswprt"))
    ui("activate_document", name="Rig")
    with pytest.raises(S.CommandError, match="is the file of the open document Block"):
        ui("pack_and_go", folder=str(rig.parent / "parts"))
    assert _files(rig.parent / "parts") == ["Block.oswprt", "Peg.oswprt"]


# --------------------------------------------------------- Undo in the assembly takes back the assembly's own steps


def _both_ways(total: float, file: str, path: Path | None = None) -> None:
    """Undo and redo in the rig change neither what is shown nor the file of Block, and the assembly saves it like that."""
    for which in ("undo", "redo"):
        ui("activate_document", name="Rig")
        ui(which)
        assert _total() == pytest.approx(total)
        assert {Path(c.file).name for c in S.APP.asm.components[:2]} == {Path(file).name}
    ui("save_part", **({"path": str(path)} if path else {}))
    path = Path(S.APP.asm.path)
    assert [c["file"] for c in _stored(path)[:2]] == [file] * 2
    assert _reopened(path) == pytest.approx(total)


def _step() -> None:
    ui("activate_document", name="Rig")
    ui("move_component", name="Peg-1", position=[300, 0, 0])


@pytest.mark.parametrize("opened", [False, True])
def test_undo_after_a_rename_in_files(rig, monkeypatch, opened):  # noqa: F811
    monkeypatch.setenv("OPENSWX_HOME", str(rig.parent / "home"))
    monkeypatch.setenv("OPENSWX_DOCUMENTS", str(rig.parent))
    ui("files_roots")
    ui("open_part", path=str(rig))
    _step()
    if opened:
        ui("edit_in_context", component="Block-1")
        _deeper(30)
    ui("files_rename", root="local", key="parts/Block.oswprt", name="Brick.oswprt")
    _both_ways(DEEP if opened else PLAIN, "parts/Brick.oswprt")


@pytest.mark.parametrize("tab", [False, True])
def test_a_file_moved_to_where_a_part_was_missing_is_that_part_again(rig, monkeypatch, tab):  # noqa: F811
    monkeypatch.setenv("OPENSWX_HOME", str(rig.parent / "home"))
    monkeypatch.setenv("OPENSWX_DOCUMENTS", str(rig.parent))
    ui("files_roots")
    _file(rig.parent / "else" / "Block.oswprt", 20)
    _missing(rig)
    ui("open_part", path=str(rig))
    if tab:  # (also with the unchanged copy in a tab)
        ui("edit_in_context", component="Block-1")
    ui("files_move", root="local", key="else/Block.oswprt", to_root="local", to_key="parts")
    assert _total() == pytest.approx(2 * 20 ** 3 + 5 ** 3) == pytest.approx(_reopened(rig))


def test_undo_after_a_copy_was_saved_to_a_new_file_and_closed(rig):  # noqa: F811
    _copy(rig, None)
    _step()
    ui("activate_document", name=next(n for n, d in S.APP.documents.items() if getattr(d, "kind", "part") == "part"))
    _deeper(30)
    ui("activate_document", name="Rig")
    assert "Block-1, Block-2 use that file from now on" in ui("save_part")["warning"]
    ui("close_document", name="Block")
    _both_ways(DEEP, "Block.oswprt")


def test_save_as_of_a_copy_leaves_the_assembly_with_its_part_and_says_so(rig):  # noqa: F811
    _copy(rig, None)
    _step()
    ui("activate_document", name=next(n for n, d in S.APP.documents.items() if getattr(d, "kind", "part") == "part"))
    _deeper(30)
    said = ui("save_part", path=str(rig.parent / "New.oswprt"))["warning"]
    assert "New.oswprt is a part of its own now" in said and "Rig still uses Block.oswprt" in said and "Replace Components" in said
    assert _depth(rig.parent / "New.oswprt") == 30
    _both_ways(PLAIN, "parts/Block.oswprt")


def test_undo_after_the_first_save_of_a_part(tmp_path):
    _cube("Block", 10)
    ui("new_assembly", name="Rig")
    ui("insert_component", source="Block")
    ui("insert_component", source="Block", position=[50, 0, 0])
    ui("insert_component", source=str(_file(tmp_path / "Peg.oswprt", 5)), position=[100, 0, 0])
    _step()
    ui("activate_document", name="Block")
    ui("save_part", path=str(tmp_path / "Block.oswprt"))
    _deeper(30)
    ui("save_part")
    ui("close_document")
    _both_ways(DEEP, "Block.oswprt", tmp_path / "Rig.oswasm")


# ------------------------------------------------------------------------------- a Hole Series: all parts or none


def test_undo_of_a_series_through_a_closed_part_only_the_assembly_has(rig):  # noqa: F811
    data = json.loads(rig.read_text(encoding="utf-8"))
    for c in data["components"][:2]:
        c.update(link=None, file=None)
    rig.write_text(json.dumps(data), encoding="utf-8")
    ui("open_part", path=str(rig))
    _drill(components=["Block-1", "Peg-1"], diameters=[2, 1])
    ui("close_document", name=next(n for n, d in S.APP.documents.items() if n.startswith("Block")))
    ui("activate_document", name="Rig")
    before = _volumes()
    assert before["Block-1"] == pytest.approx(BLOCK) and before["Peg-1"] == pytest.approx(PEG)
    said = ui("undo")["warning"]
    assert _volumes() == pytest.approx(before) and "all of them or none" in said and "Block" in said and "Peg" in said


def test_undo_does_not_reach_into_a_part_that_has_left_the_assembly(rig):  # noqa: F811
    ui("open_part", path=str(rig))
    _drill()
    ui("activate_document", name="Peg")
    ui("save_part", path=str(rig.parent / "Pin.oswprt"))
    pin = S.APP.doc
    ui("activate_document", name="Rig")
    before = _volumes()
    assert before["Peg-1"] == pytest.approx(5 ** 3)  # (its own file never had the hole)
    said = ui("undo")["warning"]
    assert "Peg" in said and _volumes() == pytest.approx(before) and pin.body.volume == pytest.approx(PEG)


# ----------------------------------------------------------------------------------------------- after a recovery


def _recoverable(monkeypatch, *entries) -> None:
    monkeypatch.setattr(recovery, "recovered", lambda: [{"id": str(i), "saved": 0, "unsaved": [], **e} for i, e in enumerate(entries)])
    monkeypatch.setattr(recovery, "discard", lambda i=None: None)


def _recovered_rig(rig, monkeypatch, depth) -> None:  # noqa: F811
    data = json.loads(rig.read_text(encoding="utf-8"))
    for c in data["components"]:
        c["file"] = str(rig.parent / c["file"])
    for c in data["components"][:2]:
        c["part"]["features"][1]["params"]["depth"] = depth
    copy = rig.parent / "copy.osw"
    copy.write_text(json.dumps(data), encoding="utf-8")
    _recoverable(monkeypatch, {"name": "Rig", "kind": "assembly", "path": str(rig), "file": str(copy)})
    ui("recover_document", id="0")


@pytest.mark.parametrize("look", [False, True])
@pytest.mark.parametrize("file_open", [False, True])
def test_a_recovered_part_is_kept_in_a_new_file(rig, monkeypatch, look, file_open):  # noqa: F811
    block = rig.parent / "parts" / "Block.oswprt"
    if file_open:
        ui("open_part", path=str(block))
    held = block.read_bytes()
    _recovered_rig(rig, monkeypatch, 30.0)
    assert _total() == pytest.approx(DEEP)
    if look:
        ui("edit_in_context", component="Block-1")
        ui("activate_document", name="Rig")
    saved = ui("save_part")
    new = rig.parent / "Block.oswprt"
    assert str(new) in saved["warning"] and "Block-1, Block-2 use that file" in saved["warning"] and str(new) in saved["parts"]
    assert _depth(new) == 30 and block.read_bytes() == held
    assert "warning" not in ui("save_part")
    assert _reopened(rig) == pytest.approx(DEEP)


def test_a_recovered_part_goes_into_the_cloud_as_it_is_shown(rig, monkeypatch):  # noqa: F811
    from openswx.files.asmplan import shown
    _recovered_rig(rig, monkeypatch, 30.0)
    live = shown(S.APP.asm)
    assert [d["data"]["features"][1]["params"]["depth"] for d in live.values()] == [30.0]


def test_a_recovered_part_like_its_file_makes_no_new_one(rig, monkeypatch):  # noqa: F811
    there = _files(rig.parent)
    _recovered_rig(rig, monkeypatch, 10)
    assert "warning" not in ui("save_part") and _files(rig.parent) == sorted([*there, "copy.osw"])
    assert _stored(rig)[0]["file"] == "parts/Block.oswprt"


# ----------------------------------------------------------------------------------- what saving says and leaves


def test_a_save_that_failed_and_went_through_later_names_the_new_file(rig, monkeypatch):  # noqa: F811
    from openswx.system import safefile
    _copy(rig)
    ui("activate_document", name="Rig")
    real = safefile.write_text

    def fails(path, *a, **k):
        if Path(path).suffix == ".oswasm":
            raise OSError("the disk is full")
        return real(path, *a, **k)
    with monkeypatch.context() as m:
        m.setattr(safefile, "write_text", fails)
        with pytest.raises(S.CommandError):
            ui("save_part")
    new = rig.parent / "Block.oswprt"
    saved = ui("save_part")
    assert new.is_file() and str(new) in saved["warning"] and str(new) in saved["parts"]


def test_an_assembly_is_not_unsaved_after_a_save_into_a_new_file(rig):  # noqa: F811
    _copy(rig)
    ui("activate_document", name="Rig")
    ui("save_part")
    assert not S.APP.asm.dirty and not ui("get_model")["dirty"]


# ------------------------------------------------------------------------------------- a stranger of the same name


def test_a_new_part_with_the_name_of_an_unsaved_one_is_not_taken_for_it(tmp_path):
    _cube("Part1", 10)
    ui("new_assembly", name="Rig")
    ui("insert_component", source="Part1")
    ui("close_document", name="Part1")
    ui("save_part", path=str(tmp_path / "Rig.oswasm"))
    assert _reopened(tmp_path / "Rig.oswasm") == pytest.approx(10 ** 3)
    _cube("Part1", 20)
    ui("activate_document", name="Rig")
    assert _total() == pytest.approx(10 ** 3)
    ui("save_part")
    assert _reopened(tmp_path / "Rig.oswasm") == pytest.approx(10 ** 3)


def test_a_failed_batch_leaves_a_part_only_the_assembly_has_as_it_was(tmp_path):
    """Also after an earlier edit of it in a tab that was closed."""
    _cube("Part1", 10)
    ui("new_assembly", name="Rig")
    ui("insert_component", source="Part1")
    ui("close_document", name="Part1")
    ui("edit_in_context", component="Part1-1")
    _deeper(30)
    ui("close_document", name=S.APP.active)
    ui("activate_document", name="Rig")
    assert _total() == pytest.approx(10 * 10 * 30)
    with pytest.raises(S.CommandError):
        ui("batch", commands=[{"name": "edit_in_context", "args": {"component": "Part1-1"}},
                              {"name": "edit_feature", "args": {"name": "Boss-Extrude1", "params": {"depth": 77}}},
                              {"name": "delete_feature", "args": {"name": "nothing"}}])
    assert _total() == pytest.approx(10 * 10 * 30) and list(S.APP.documents) == ["Rig"]


# -------------------------------------------------------------------------------- closing a tab, and what is left out


def _leave_out(kit) -> None:  # noqa: F811
    ui("open_part", path=kit, network_shares={PARTS: "skip"})


@pytest.mark.parametrize("depth", [None, 7])
@pytest.mark.parametrize("then", ["close", "save", "close_and_save"])
def test_a_part_left_out_stays_left_out(kit, share, depth, then):  # noqa: F811
    _leave_out(kit)
    share.touched.clear()
    ui("edit_in_context", component="Block-1")
    if depth:
        _deeper(depth)
    if then != "save":
        ui("close_document")
    ui("activate_document", name="kit")
    assert _total() == pytest.approx(10 * 10 * (depth or 10) if then == "save" else 10 ** 3)
    if then != "close":
        ui("save_part")
    assert not share.touched


@pytest.mark.parametrize("kind", ["assembly", "part"])
@pytest.mark.parametrize("other", [False, True])
def test_recovering_a_document_does_not_look_for_its_file_on_a_share(kit, share, tmp_path, monkeypatch, kind, other):  # noqa: F811
    block = tmp_path / "Block.oswprt"
    copy = Path(shutil.copy(kit if kind == "assembly" else block, tmp_path / "copy"))
    if other:
        ui("open_part", path=str(block))
    share.touched.clear()
    _recoverable(monkeypatch, {"name": "N", "kind": kind, "path": f"{HOST}/N.osw{'asm' if kind == 'assembly' else 'prt'}", "file": str(copy)})
    ui("recover_document", id="0")
    if kind == "assembly":
        ui("edit_in_context", component="Block-1")
        ui("close_document")
        ui("pack_and_go", folder=str(tmp_path / "out"))
    ui("open_part", path=str(block))
    assert not share.touched


@pytest.mark.parametrize("content", [None, {"note": "x"}, {"format": "openswx-part", "features": 3}])
def test_an_agent_closing_a_copy_leaves_the_part_as_it_was(tmp_path, monkeypatch, content):
    ws, far = tmp_path / "ws", tmp_path / "far" / "Far.oswprt"
    block = _file(ws / "Block.oswprt", 10)
    path = _rig(ws, block)
    _file(far, 20)
    if content:
        far.write_text(json.dumps(content), encoding="utf-8")
    data = json.loads(path.read_text(encoding="utf-8"))
    data["components"][0]["file"] = str(far)
    path.write_text(json.dumps(data), encoding="utf-8")
    S.APP.documents.clear()
    monkeypatch.setenv("OPENSWX_WORKSPACE", str(ws))
    for name, args in (("open_part", {"path": str(path)}), ("edit_in_context", {"component": "Block-1"}), ("close_document", {}),
                       ("activate_document", {"name": "Rig"}), ("save_part", {"path": str(ws / "Out.oswasm")})):
        S.call(name, args, "agent")
    assert _total() == pytest.approx(10 ** 3) and _depth_in(ws / "Out.oswasm") == 10


@pytest.mark.parametrize("held", ["[1]", "{", '{"note": "x"}', '{"format": "openswx-part", "version": 1, "features": 3}'])
@pytest.mark.parametrize("when", ["closing", "opening"])
def test_a_damaged_file_does_not_replace_the_copy(rig, held, when):  # noqa: F811
    block = rig.parent / "parts" / "Block.oswprt"
    if when == "closing":
        ui("open_part", path=str(rig))
        ui("open_part", path=str(block))
    block.write_text(held, encoding="utf-8")
    if when == "closing":
        ui("close_document", name="Block")
        ui("activate_document", name="Rig")
    else:
        assert "damaged" in ui("open_part", path=str(rig))["warning"]
    assert _total() == pytest.approx(PLAIN)
    ui("save_part")
    assert _depth_in(rig) == 10


def test_a_part_without_a_file_stays_as_it_was_when_its_tab_is_closed(tmp_path):
    _cube("P", 10)
    ui("new_assembly", name="Rig")
    ui("insert_component", source="P")
    ui("insert_component", source="P", position=[50, 0, 0])
    ui("activate_document", name="P")
    _deeper(30)
    docs = {d["name"]: d for d in ui("list_documents")["documents"]}
    assert docs["P"]["kept_by"] == ["Rig"] and "kept_by" not in docs["Rig"]
    ui("close_document", name="P")
    assert _total() == pytest.approx(2 * 10 * 10 * 30)
    ui("undo")
    assert _total() == pytest.approx(10 * 10 * 30)
    ui("redo")
    ui("save_part", path=str(tmp_path / "Rig.oswasm"))
    assert _reopened(tmp_path / "Rig.oswasm") == pytest.approx(2 * 10 * 10 * 30)


def test_only_a_part_that_an_assembly_keeps_is_said_to_be_kept(rig):  # noqa: F811
    _cube("Alone", 3)
    _copy(rig)
    assert not [d for d in ui("list_documents")["documents"] if "kept_by" in d]


def test_a_save_that_fails_halfway_names_the_parts_it_wrote(rig, monkeypatch):  # noqa: F811
    from openswx.system import safefile
    ui("open_part", path=str(rig))
    ui("edit_in_context", component="Block-1")
    _deeper(30)
    ui("activate_document", name="Rig")
    real = safefile.write_text

    def fails(path, *a, **k):
        if Path(path).suffix == ".oswasm":
            raise PermissionError(13, "in use", str(path))
        return real(path, *a, **k)
    monkeypatch.setattr(safefile, "write_text", fails)
    with pytest.raises(S.CommandError, match=r"Rig\.oswasm.*The assembly was not saved, but these part files were: .*Block\.oswprt"):
        ui("save_part")
    assert _depth(rig.parent / "parts" / "Block.oswprt") == 30


def test_a_path_is_compared_without_looking_at_a_share():
    assert sources.path_key("//nowhere.invalid/parts/x/../Block.oswprt") == sources.path_key("//nowhere.invalid/parts/./Block.oswprt")
