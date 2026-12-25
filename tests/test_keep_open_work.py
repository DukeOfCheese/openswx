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
