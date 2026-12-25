"""Nothing the user has open or linked is lost without a word: a document never takes the place of another open one, an
assembly keeps the files its parts come from, and a failed batch leaves the undo history as it was."""
import json
from pathlib import Path

import pytest

from core_helpers import S


def ui(name, /, **args):
    return S.call(name, args, "ui")


def _cube(name: str, side: float):
    """A new part that is a cube; the document."""
    ui("new_part", name=name)
    sk = ui("create_sketch", plane="Top")["sketch"]
    ui("sketch_rectangle", sketch=sk, corner1=[0, 0], corner2=[side, side])
    ui("extrude", sketch=sk, depth=side)
    return S.APP.doc


def _file(path: Path, side: float) -> Path:
    """A cube saved to `path` and closed."""
    path.parent.mkdir(parents=True, exist_ok=True)
    _cube(path.stem, side)
    ui("save_part", path=str(path))
    ui("close_document")
    return path


def _open_docs() -> dict:
    return dict(S.APP.documents)


# --------------------------------------------------------------------- a document never replaces another open one


def test_defeature_twice_keeps_the_first_result():
    _cube("Block", 20)
    first = ui("defeature")["document"]
    kept = S.APP.documents[first]
    ui("set_custom_property", name="Note", value="mine")
    ui("activate_document", name="Block")
    second = ui("defeature")["document"]
    assert second != first and S.APP.documents[first] is kept and kept.properties["Note"] == "mine"
    assert S.APP.active == second == S.APP.active_doc.name


@pytest.mark.parametrize("make", ["new_part", "new_assembly"])
def test_a_new_document_never_takes_an_open_ones_name(make):
    block = _cube("Block", 10)
    got = ui(make, name="Block")["name"]
    assert got != "Block" and S.APP.documents["Block"] is block and S.APP.active == got


@pytest.mark.parametrize("make,kind", [("new_part", "Part"), ("new_assembly", "Assem")])
def test_an_automatic_name_goes_past_the_open_ones(make, kind):
    n = S.APP._doc_counter
    mine = [_cube(f"{kind}{n + k}", 10) for k in (1, 2, 3)]
    S.APP._doc_counter = n
    got = ui(make)["name"]
    assert got == f"{kind}{n + 4}" and all(any(d is m for d in S.APP.documents.values()) for m in mine)


@pytest.mark.parametrize("ext", ["oswprt", "oswasm"])
def test_a_file_named_like_an_open_document_opens_beside_it(tmp_path, ext):
    _file(tmp_path / "b" / "Block.oswprt", 20)
    f = tmp_path / "b" / f"Block.{ext}"
    if ext == "oswasm":
        ui("new_assembly", name="Block")
        ui("insert_component", source=str(tmp_path / "b" / "Block.oswprt"))
        ui("save_part", path=str(f))
        ui("close_document")
    block = _cube("Block", 10)
    got = ui("open_part", path=str(f))["name"]
    assert S.APP.documents["Block"] is block and block.dirty and got == S.APP.active == S.APP.active_doc.name != "Block"
    assert S.APP.active_doc.body.volume == pytest.approx(20 ** 3)
    ui("save_part")  # (each tab still saves to its own file)
    assert S.APP.documents["Block"] is block and S.APP.active_doc.path == str(f) and len(_open_docs()) == 2
    assert ui("open_part", path=str(f))["name"] == S.APP.active and len(_open_docs()) == 2


def test_an_assembly_follows_its_part_opened_beside_another_of_that_name(tmp_path):
    _file(tmp_path / "Block.oswprt", 10)
    ui("new_assembly", name="Rig")
    ui("insert_component", source=str(tmp_path / "Block.oswprt"))
    _cube("Block", 20)
    ui("open_part", path=str(tmp_path / "Block.oswprt"))
    ui("edit_feature", name="Boss-Extrude1", params={"depth": 30})
    ui("activate_document", name="Rig")
    assert S.APP.asm.body.volume == pytest.approx(10 * 10 * 30)


def test_save_as_under_the_name_of_an_open_document(tmp_path):
    block = _cube("Block", 10)
    other = _cube("Other", 20)
    ui("save_part", path=str(tmp_path / "Block.oswprt"))
    assert S.APP.documents["Block"] is block and S.APP.active_doc is other and other.path == str(tmp_path / "Block.oswprt")
    assert S.APP.documents[other.name] is other and len(_open_docs()) == 2


def test_saving_an_assembly_never_closes_a_document_named_like_a_parts_file(tmp_path):
    """A part's name can hold signs a file's name cannot: its file, and then its tab, get another name."""
    from openswx.core.assembly import _file_name
    name = "Block:1"
    other, part = _cube(_file_name(name), 10), _cube(name, 20)
    ui("new_assembly", name="Rig")
    ui("insert_component", source=name)
    ui("save_part", path=str(tmp_path / "Rig.oswasm"))
    assert S.APP.documents[_file_name(name)] is other and any(d is part for d in S.APP.documents.values())
    assert S.APP.asm.body.volume == pytest.approx(20 ** 3)


def test_a_solidworks_assembly_opened_beside_a_document_of_its_name(tmp_path):
    from test_open_feedback import _good_part
    from test_stored_paths import _tree
    _good_part(tmp_path)
    f = _tree(tmp_path, "cyl.SLDPRT")
    mine = _cube("asm", 10)
    ui("open_part", path=f)
    assert S.APP.documents["asm"] is mine and S.APP.active_doc is not mine and S.APP.active == S.APP.active_doc.name


# ------------------------------------------------------------------------------------- a part keeps its file and link


def _rig(folder: Path, *files: Path) -> Path:
    """An assembly with one component of each file, saved and closed."""
    ui("new_assembly", name="Rig")
    for i, f in enumerate(files):
        ui("insert_component", source=str(f), position=[100 * i, 0, 0])
    path = folder / "Rig.oswasm"
    ui("save_part", path=str(path))
    ui("close_document")
    return path


def _stored(path: Path) -> list[dict]:
    return json.loads(path.read_text(encoding="utf-8"))["components"]


def _files(folder: Path) -> list[str]:
    return sorted(p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file())


def _deeper(depth: float) -> None:
    ui("edit_feature", name="Boss-Extrude1", params={"depth": depth})


@pytest.fixture
def rig(tmp_path):
    """Two components of parts/Block.oswprt (a 10 mm cube) and one of parts/Peg.oswprt (5 mm)."""
    block, peg = _file(tmp_path / "parts" / "Block.oswprt", 10), _file(tmp_path / "parts" / "Peg.oswprt", 5)
    return _rig(tmp_path, block, block, peg)


def _missing(rig: Path) -> None:
    (rig.parent / "parts" / "Block.oswprt").rename(rig.parent / "gone")


@pytest.mark.parametrize("missing", [False, True])
@pytest.mark.parametrize("back", ["activate_document", "return_to_assembly"])
def test_a_part_looked_at_in_context_keeps_its_file(rig, missing, back):
    if missing:
        _missing(rig)
    ui("open_part", path=str(rig))
    before, there = _stored(rig), _files(rig.parent)
    r = ui("edit_in_context", component="Block-1")
    assert ("warning" in r) == missing and S.APP.doc.body.volume == pytest.approx(10 ** 3)
    ui(back, **({"name": "Rig"} if back == "activate_document" else {}))
    saved = ui("save_part")
    assert "warning" not in saved and "parts" not in saved
    after = _stored(rig)
    if missing:
        assert [c["link"] for c in after] == [c["link"] for c in before]
    assert [c["file"] for c in after] == [c["file"] for c in before] and _files(rig.parent) == there
    for a, b in zip(after, before):
        assert {k: (v, b["part"].get(k)) for k, v in a["part"].items() if v != b["part"].get(k)} == {}


def test_a_part_edited_in_context_is_saved_to_its_own_file(rig):
    ui("open_part", path=str(rig))
    before, there = _stored(rig), _files(rig.parent)
    ui("edit_in_context", component="Block-1")
    _deeper(30)
    ui("return_to_assembly")
    assert S.APP.asm.body.volume == pytest.approx(2 * 10 * 10 * 30 + 5 ** 3)  # (both components of the part)
    saved = ui("save_part")
    assert [Path(p).name for p in saved["parts"]] == ["Block.oswprt"] and "warning" not in saved
    assert [c["file"] for c in _stored(rig)] == [c["file"] for c in before] and _files(rig.parent) == there
    S.APP.documents.clear()
    assert ui("open_part", path=str(rig.parent / "parts" / "Block.oswprt"))["volume_mm3"] == pytest.approx(10 * 10 * 30)


@pytest.mark.parametrize("comes_back", [False, True])
def test_a_part_edited_while_its_file_is_missing_goes_into_a_new_file_and_says_so(rig, comes_back):
    _missing(rig)
    old = rig.parent / "parts" / "Block.oswprt"
    ui("open_part", path=str(rig))
    said = ui("edit_in_context", component="Block-1")["warning"]
    assert "Block.oswprt" in said and "new file" in said
    _deeper(30)
    ui("activate_document", name="Rig")
    if comes_back:
        (rig.parent / "gone").rename(old)
    saved = ui("save_part")
    assert "Block-1, Block-2" in saved["warning"] and str(rig.parent / "Block.oswprt") in saved["warning"]
    assert [c["file"] for c in _stored(rig)] == ["Block.oswprt", "Block.oswprt", "parts/Peg.oswprt"]
    assert old.exists() == comes_back
    if comes_back:
        assert json.loads(old.read_text(encoding="utf-8"))["features"][1]["params"]["depth"] == 10
    assert "warning" not in ui("save_part")  # (said once)
    S.APP.documents.clear()
    ui("open_part", path=str(rig))
    assert S.APP.asm.body.volume == pytest.approx(2 * 10 * 10 * 30 + 5 ** 3)


def test_a_new_file_takes_no_name_that_is_in_use(tmp_path):
    """Neither a file beside the assembly, nor the name of the missing file, which can come back."""
    block = _file(tmp_path / "Block.oswprt", 10)
    rig = _rig(tmp_path, block)
    block.unlink()
    (tmp_path / "Block (2).oswprt").write_text("somebody's", encoding="utf-8")
    ui("open_part", path=str(rig))
    ui("edit_in_context", component="Block-1")
    _deeper(30)
    ui("activate_document", name="Rig")
    ui("save_part")
    assert _stored(rig)[0]["file"] == "Block (3).oswprt" and not block.exists()
    assert (tmp_path / "Block (2).oswprt").read_text(encoding="utf-8") == "somebody's"


def test_changes_undone_in_the_copy_are_no_changes(rig):
    _missing(rig)
    ui("open_part", path=str(rig))
    before, there = _stored(rig), _files(rig.parent)
    ui("edit_in_context", component="Block-1")
    _deeper(30)
    ui("undo")
    ui("activate_document", name="Rig")
    assert "warning" not in ui("save_part")
    assert [c["file"] for c in _stored(rig)] == [c["file"] for c in before] and _files(rig.parent) == there


def test_a_copy_closed_without_saving_leaves_the_part_as_it_was(rig):
    _missing(rig)
    ui("open_part", path=str(rig))
    before = _stored(rig)
    tab = ui("edit_in_context", component="Block-1")["editing"]
    _deeper(30)
    ui("close_document", name=tab)
    ui("activate_document", name="Rig")
    assert S.APP.asm.body.volume == pytest.approx(2 * 10 ** 3 + 5 ** 3)
    ui("save_part")
    assert [(c["file"], c["part"]) for c in _stored(rig)] == [(c["file"], c["part"]) for c in before]


@pytest.mark.parametrize("missing", [False, True])
def test_an_undo_in_the_assembly_keeps_following_the_part(rig, missing):
    if missing:
        _missing(rig)
    ui("open_part", path=str(rig))
    ui("move_component", name="Peg-1", position=[300, 0, 0])
    ui("edit_in_context", component="Block-1")
    _deeper(30)
    ui("activate_document", name="Rig")
    ui("undo")
    assert S.APP.asm.body.volume == pytest.approx(2 * 10 * 10 * 30 + 5 ** 3)


def test_a_part_open_in_its_own_tab_is_the_one_edited(rig):
    ui("open_part", path=str(rig.parent / "parts" / "Block.oswprt"))
    _deeper(30)
    tab = S.APP.active_doc
    ui("open_part", path=str(rig))
    ui("edit_in_context", component="Block-2")
    assert S.APP.active_doc is tab and len(_open_docs()) == 2


def test_another_part_of_the_same_name_is_never_taken_for_the_components(rig, tmp_path):
    other = _file(tmp_path / "elsewhere" / "Block.oswprt", 20)
    ui("open_part", path=str(other))
    ui("open_part", path=str(rig))
    before = _stored(rig)
    assert S.APP.asm.body.volume == pytest.approx(2 * 10 ** 3 + 5 ** 3)
    ui("edit_in_context", component="Block-1")
    assert S.APP.doc.path == str(rig.parent / "parts" / "Block.oswprt") and S.APP.active != "Block"
    ui("activate_document", name="Rig")
    ui("save_part")
    assert [c["file"] for c in _stored(rig)] == [c["file"] for c in before]


def test_a_new_part_of_the_same_name_is_not_taken_for_it_either(rig):
    ui("open_part", path=str(rig))
    before = _stored(rig)
    _cube("Block", 20)
    ui("activate_document", name="Rig")
    assert S.APP.asm.body.volume == pytest.approx(2 * 10 ** 3 + 5 ** 3)
    assert "parts" not in ui("save_part") and [c["file"] for c in _stored(rig)] == [c["file"] for c in before]


def test_a_cloud_part_of_the_same_name_is_not_taken_for_it(rig):
    from types import SimpleNamespace
    ui("open_part", path=str(rig))
    before = _stored(rig)
    _cube("Block", 20)._collab = SimpleNamespace(closed=False)  # (as a part that is live in the Cloud: it has no file)
    asm = S.APP.documents["Rig"]
    asm.live_docs = S.APP.documents
    asm.save()
    assert asm.body.volume == pytest.approx(2 * 10 ** 3 + 5 ** 3)
    assert [c["file"] for c in _stored(rig)] == [c["file"] for c in before] and asm.saved_parts["files"] == []


@pytest.mark.parametrize("missing", [False, True])
def test_a_part_of_an_open_subassembly(rig, missing):
    """The subassembly is what holds the part: it is saved with the assembly, and what it wrote is said there."""
    top = rig.parent / "Top.oswasm"
    ui("new_assembly", name="Top")
    ui("insert_component", source=str(rig))
    ui("save_part", path=str(top))
    if missing:
        _missing(rig)
    ui("open_part", path=str(rig))
    ui("activate_document", name="Top")
    S.APP.asm.follow_file(rig, "Rig")
    before = _stored(rig)
    ui("activate_document", name="Rig")
    ui("edit_in_context", component="Block-1")
    ui("activate_document", name="Top")
    r = ui("save_part")
    assert "warning" not in r and [c["file"] for c in _stored(rig)] == [c["file"] for c in before]
    ui("activate_document", name="Rig")
    ui("edit_in_context", component="Block-1")
    _deeper(30)
    ui("return_to_assembly")
    ui("activate_document", name="Top")
    assert S.APP.asm.body.volume == pytest.approx(2 * 10 * 10 * 30 + 5 ** 3)
    r = ui("save_part")
    assert ("warning" in r) == missing and len(r["parts"]) == 2
    assert _stored(top)[0]["file"] == "Rig.oswasm"


def test_a_part_that_only_the_assembly_has(tmp_path):
    """One that came from another format has no file: looked at it stays so; changed it gets one, and that is said."""
    _cube("Bolt", 10)
    ui("export_file", path=str(tmp_path / "Bolt.step"))
    ui("close_document")
    rig = _rig(tmp_path, tmp_path / "Bolt.step")
    ui("open_part", path=str(rig))
    tab = ui("edit_in_context", component="Bolt-1")["editing"]
    ui("activate_document", name="Rig")
    assert "warning" not in ui("save_part") and "file" not in _stored(rig)[0] and _files(tmp_path) == ["Bolt.step", "Rig.oswasm"]
    ui("activate_document", name=tab)
    ui("set_custom_property", name="Note", value="mine")
    ui("activate_document", name="Rig")
    assert "Bolt.oswprt" in ui("save_part")["warning"] and _stored(rig)[0]["file"] == "Bolt.oswprt"


def test_save_as_of_a_part_leaves_the_assembly_with_the_file_it_has(rig):
    ui("open_part", path=str(rig))
    before = _stored(rig)
    ui("edit_in_context", component="Block-1")
    _deeper(30)
    (rig.parent / "elsewhere").mkdir()
    ui("save_part", path=str(rig.parent / "elsewhere" / "Block.oswprt"))
    ui("activate_document", name="Rig")
    assert S.APP.asm.body.volume == pytest.approx(2 * 10 ** 3 + 5 ** 3)
    ui("save_part")
    assert [c["file"] for c in _stored(rig)] == [c["file"] for c in before]


def test_the_first_save_of_a_part_keeps_the_assembly_following_it(tmp_path):
    _cube("Part-x", 10)
    ui("new_assembly", name="Rig")
    ui("insert_component", source="Part-x")
    ui("activate_document", name="Part-x")
    ui("save_part", path=str(tmp_path / "Bracket.oswprt"))
    _deeper(30)
    ui("activate_document", name="Rig")
    assert S.APP.asm.body.volume == pytest.approx(10 * 10 * 30)
    ui("save_part", path=str(tmp_path / "Rig.oswasm"))
    assert _stored(tmp_path / "Rig.oswasm")[0]["file"] == "Bracket.oswprt"


def test_a_part_file_renamed_in_files_stays_linked(rig, monkeypatch):
    monkeypatch.setenv("OPENSWX_HOME", str(rig.parent / "home"))
    monkeypatch.setenv("OPENSWX_DOCUMENTS", str(rig.parent))
    ui("files_roots")
    ui("open_part", path=str(rig))
    ui("edit_in_context", component="Block-1")
    ui("files_rename", root="local", key="parts/Block.oswprt", name="Brick.oswprt")
    ui("activate_document", name="Rig")
    ui("save_part")
    assert [c["file"] for c in _stored(rig)] == ["parts/Brick.oswprt"] * 2 + ["parts/Peg.oswprt"]


def test_recovered_changes_to_a_part_are_not_dropped_for_its_file(rig, monkeypatch):
    from openswx.system import recovery
    data = json.loads(rig.read_text(encoding="utf-8"))
    for c in data["components"][:2]:
        c["file"] = str(rig.parent / "parts" / "Block.oswprt")
        c["part"]["features"][1]["params"]["depth"] = 30.0
    copy = rig.parent / "copy.oswasm"
    copy.write_text(json.dumps(data), encoding="utf-8")
    monkeypatch.setattr(recovery, "recovered", lambda: [{"id": "x", "name": "Rig", "kind": "assembly", "path": str(rig), "file": str(copy), "saved": 0}])
    monkeypatch.setattr(recovery, "discard", lambda i: None)
    for command in ("open_component", "edit_in_context"):
        ui("recover_document", id="x")
        assert "recovered" in ui(command, component="Block-1")["warning"]
        assert S.APP.doc.body.volume == pytest.approx(10 * 10 * 30) and S.APP.doc.path is None
        S.APP.documents.clear()


def test_an_agent_in_a_workspace_edits_a_copy_of_a_part_outside_it(rig, monkeypatch, tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    data = json.loads(rig.read_text(encoding="utf-8"))
    for c in data["components"]:
        c["file"] = str(rig.parent / c["file"])
    (ws / "Rig.oswasm").write_text(json.dumps(data), encoding="utf-8")
    monkeypatch.setenv("OPENSWX_WORKSPACE", str(ws))
    ui("open_part", path=str(ws / "Rig.oswasm"))
    r = S.call("edit_in_context", {"component": "Block-1"}, "agent")
    assert "outside the agent workspace" in r["warning"] and S.APP.doc.path is None


# ------------------------------------------------------------------------------------------ the undo history


def _steps(doc) -> tuple[list, list]:
    """The undo and the redo steps themselves (held, so no other object can be taken for one of them)."""
    return list(doc._undo), list(doc._redo)


def _same(a: list, b: list) -> bool:
    return len(a) == len(b) and all(x is y for x, y in zip(a, b))


@pytest.fixture(params=["part", "assembly"])
def full(request):
    """A document with as many undo steps as it keeps; a command that changes it once more; how many it keeps."""
    doc = _cube("Block", 10)
    if request.param == "part":
        def change(i):
            return {"name": "edit_feature", "args": {"name": "Boss-Extrude1", "params": {"depth": 10 + i}}}
        limit = 100
    else:
        ui("new_assembly", name="Rig")
        ui("insert_component", source="Block")
        doc, limit = S.APP.asm, 50

        def change(i):
            return {"name": "move_component", "args": {"name": "Block-1", "position": [i, 0, 0]}}
    for i in range(1, limit + 5):
        c = change(i)
        ui(c["name"], **c["args"])
    assert len(doc._undo) == limit
    return doc, change, limit


@pytest.mark.parametrize("undone", [0, 2])
def test_a_failed_batch_leaves_the_undo_history_as_it_was(full, undone):
    doc, change, _ = full
    for _ in range(undone):
        ui("undo")
    undo, redo = _steps(doc)
    with pytest.raises(S.CommandError):
        ui("batch", commands=[change(500), change(501), change(502), {"name": "delete_feature", "args": {"name": "none"}}])
    assert _same(doc._undo, undo) and _same(doc._redo, redo) and len(redo) == undone


def test_a_batch_is_one_undo_step_when_the_history_is_full(full):
    doc, change, limit = full
    undo, _ = _steps(doc)
    ui("batch", commands=[change(500), change(501), change(502)])
    assert len(doc._undo) == limit and _same(doc._undo[:-1], undo[1:])
    ui("undo")
    if doc is S.APP.documents.get("Rig"):
        assert doc.components[0].x[3] == pytest.approx(limit + 4)
    else:
        assert doc.body.volume == pytest.approx(100 * (10 + limit + 4))
