"""Parts of one name: which components are of the same part, what the bill of materials calls each part, and the name a
document gets from its file."""

import csv
import json
import shutil

import pytest
from build123d import Box, export_step, import_step

from openswx import session as S
from openswx.core import sources
from openswx.core.document import PartDocument

SMALL, LARGE = 10 * 10 * 5, 20 * 10 * 5  # mm3


def part(name, width=10):
    S.new_part(name)
    sk = S.create_sketch("Top")["sketch"]
    S.sketch_rectangle(sk, [0, 0], [width, 10])
    S.extrude(sk, depth=5)


def close_all():
    for d in S.list_documents()["documents"]:
        S.close_document(d["name"])


def two_plates(folder):
    """a/plate.oswprt of SMALL and b/plate.oswprt of LARGE, both closed."""
    out = []
    for sub, width in (("a", 10), ("b", 20)):
        (folder / sub).mkdir()
        part(f"Part{sub}", width)
        out.append(S.save_part(str(folder / sub / "plate.oswprt"))["saved"])
        S.close_document("plate")
    return out


def bom():
    return [(r["part"], r["part_number"], r["qty"]) for r in S.assembly_bom()["bom"]]


def volumes(folder):
    """{part: (its quantity, the volume of the body written for it)} of the build files."""
    S.build_files(str(folder))
    with open(folder / "parts.csv", encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    return {r["Part"]: (int(r["Quantity"]), round(import_step(folder / f"{r['Part']}.step").volume, 6)) for r in rows}


TWO = [("plate", "plate", 1), ("plate (2)", "plate (2)", 1)]


@pytest.fixture
def plates(tmp_path):
    files = two_plates(tmp_path)
    S.new_assembly("Asm")
    for f in files:
        S.insert_component(f)
    return files


def test_two_parts_of_one_name_are_two_rows_everywhere(plates, tmp_path):
    assert [c.name for c in S.APP.asm.components] == ["plate-1", "plate-2"]
    assert bom() == TWO
    assert volumes(tmp_path / "build") == {"plate": (1, SMALL), "plate (2)": (1, LARGE)}
    assert [(r["part"], r["components"]) for r in S.build_guide()["parts"]] == [("plate", ["plate-1"]), ("plate (2)", ["plate-2"])]
    S.export_bom(str(tmp_path / "bom.csv"))
    assert "plate (2)" in (tmp_path / "bom.csv").read_text(encoding="utf-8")
    svg = S.create_drawing()["svg"]
    assert ">plate<" in svg and ">plate (2)<" in svg


def test_balloons_number_the_two_parts_apart(plates):
    S.move_component("plate-2", position=[60, 0, 0])
    S.drawing_new()
    view = S.drawing_info()["sheets"][0]["views"][0]["id"]
    S.drawing_auto_balloon(view)
    from openswx.drawing import drawing_sheets as DS
    items = DS.item_numbers(S.APP.asm, S.APP.asm.drawing["sheets"][0])
    assert items == {"plate-1": 1, "plate-2": 2}


@pytest.mark.parametrize("name", ["plate-1", "plate-2"])
def test_the_rows_stay_after_reopening_edit_part_and_undo(plates, tmp_path, name):
    rig = S.save_part(str(tmp_path / "rig.oswasm"))["saved"]
    close_all()
    S.open_part(rig)
    assert bom() == TWO
    S.edit_in_context(name)
    S.return_to_assembly()
    assert bom() == TWO
    S.close_document("plate")
    S.activate_document("rig")
    assert bom() == TWO
    S.move_component("plate-2", position=[50, 0, 0])
    S.undo()
    assert bom() == TWO
    S.save_part(str(tmp_path / "other.oswasm"))
    close_all()
    S.open_part(str(tmp_path / "other.oswasm"))
    assert bom() == TWO and [c.name for c in S.APP.asm.components] == ["plate-1", "plate-2"]


def test_the_rows_stay_after_pack_and_go(plates, tmp_path):
    S.save_part(str(tmp_path / "rig.oswasm"))
    S.pack_and_go(str(tmp_path / "packed"))
    close_all()
    S.open_part(str(tmp_path / "packed" / "rig.oswasm"))
    assert bom() == TWO
    assert volumes(tmp_path / "build") == {"plate": (1, SMALL), "plate (2)": (1, LARGE)}


def test_the_number_stays_with_its_part_whatever_is_open_or_deleted(plates, tmp_path):
    """The part of the first component goes: the other one keeps its name, and what the drawing says about it."""
    S.drawing_new()
    S.drawing_edit_bom("plate", part_number="P-SMALL")
    S.drawing_edit_bom("plate (2)", part_number="P-LARGE", description="The long one")
    S.save_part(str(tmp_path / "rig.oswasm"))

    def rows():
        return [(r["part"], r["part_number"]) for r in S.drawing_info()["sheets"][0]["tables"][0]["rows"]]
    both = [("plate", "P-SMALL"), ("plate (2)", "P-LARGE")]
    assert rows() == both
    S.edit_in_context("plate-2")  # (its tab is `plate`)
    S.return_to_assembly()
    assert rows() == both
    S.delete_component("plate-1")
    assert rows() == [("plate (2)", "P-LARGE")]
    S.save_part()
    close_all()
    S.open_part(str(tmp_path / "rig.oswasm"))
    assert rows() == [("plate (2)", "P-LARGE")]


def test_a_saved_assembly_from_before_keeps_its_rows(plates, tmp_path):
    """As 0.8.0 wrote it: no names of parts, a link that is the tab's, and part files that hold the name before the save."""
    S.drawing_new()
    path = tmp_path / "old.oswasm"
    S.save_part(str(path))
    data = json.loads(path.read_text(encoding="utf-8"))
    for c, name in zip(data["components"], ("Parta", "Partb")):
        del c["bom_name"]
        c["name"], c["link"], c["part"]["name"] = f"{name}-1", None, name
    table = next(t for t in data["drawing"]["sheets"][0]["tables"] if t["type"] == "bom")
    table["rows"], table["order"] = {"Partb": {"part_number": "B-7"}}, ["Partb", "Parta"]
    path.write_text(json.dumps(data), encoding="utf-8")
    close_all()
    S.open_part(str(path))
    for _ in range(2):
        rows = S.drawing_info()["sheets"][0]["tables"][0]["rows"]
        assert [(r["part"], r["part_number"], r["qty"]) for r in rows] == [("Partb", "B-7", 1), ("Parta", "Parta", 1)]
        S.edit_in_context("Partb-1")
        S.return_to_assembly()
    assert [c.name for c in S.APP.asm.components] == ["Parta-1", "Partb-1"]


def test_the_row_of_a_part_follows_its_first_save_and_undo(tmp_path):
    part("Part1")
    S.new_assembly("Asm")
    S.insert_component("Part1")
    S.drawing_new()
    S.drawing_edit_bom("Part1", part_number="P-1")
    S.move_component("Part1-1", position=[5, 0, 0])
    S.activate_document("Part1")
    S.save_part(str(tmp_path / "base.oswprt"))
    S.activate_document("Asm")

    def rows():
        return [(r["part"], r["part_number"]) for r in S.drawing_info()["sheets"][0]["tables"][0]["rows"]]
    assert rows() == [("base", "P-1")]
    S.undo()
    assert rows() == [("base", "P-1")]


def test_the_row_of_a_part_follows_a_rename_of_its_file(plates, tmp_path):
    from openswx.commands.document import _shown_again
    S.drawing_new()
    S.drawing_edit_bom("plate (2)", part_number="P-LARGE")
    old, new = tmp_path / "b" / "plate.oswprt", tmp_path / "b" / "cover.oswprt"
    old.rename(new)
    sources.moved(old, new)  # (as Home does)
    _shown_again()
    rows = S.drawing_info()["sheets"][0]["tables"][0]["rows"]
    assert [(r["part"], r["part_number"]) for r in rows] == [("plate", "plate"), ("cover", "P-LARGE")]


def test_a_drawing_with_its_own_file_finds_the_rows_of_a_renamed_part(plates, tmp_path):
    from openswx.commands.document import _shown_again
    S.save_part(str(tmp_path / "asm.oswasm"))
    S.drawing_new()
    S.drawing_edit_bom("plate (2)", part_number="P-LARGE")
    drawing = S.save_drawing_document(str(tmp_path / "asm.oswdrw"))["saved"]
    S.APP.asm.drawing, S.APP.asm.drawing_path = {}, None  # (the drawing is closed when the file is renamed)
    for name in ("cover", "lid"):
        old = next((tmp_path / "b").glob("*.oswprt"))
        old.rename(new := tmp_path / "b" / f"{name}.oswprt")
        sources.moved(old, new)
        _shown_again()
    S.save_part()
    close_all()
    S.open_part(drawing)
    rows = S.drawing_info()["sheets"][0]["tables"][0]["rows"]
    assert [(r["part"], r["part_number"]) for r in rows] == [("plate", "plate"), ("lid", "P-LARGE")]


def test_a_changed_copy_of_a_missing_part_keeps_its_row(plates, tmp_path):
    rig = S.save_part(str(tmp_path / "rig.oswasm"))["saved"]
    close_all()
    (tmp_path / "b" / "plate.oswprt").unlink()
    S.open_part(rig)
    S.edit_in_context("plate-2")
    S.edit_feature(S.APP.active_doc.features[-1]["name"], {"depth": 10})
    S.return_to_assembly()
    assert bom() == TWO
    S.save_part()  # (the changes go into a new plate.oswprt beside the assembly)
    assert bom() == TWO
    assert volumes(tmp_path / "build") == {"plate": (1, SMALL), "plate (2)": (1, 2 * LARGE)}


def test_components_of_one_part_count_together(tmp_path):
    files = two_plates(tmp_path)
    S.new_assembly("Asm")
    S.insert_component(files[0])
    S.insert_component(files[0], position=[30, 0, 0])
    S.open_part(files[0])
    S.activate_document("Asm")
    S.insert_component("plate", position=[60, 0, 0])
    S.mirror_components(["plate-1"], "Right")
    part("Loose")
    S.activate_document("Asm")
    for x in (0, 30):
        S.insert_component("Loose", position=[x, 50, 0])
    assert bom() == [("plate", "plate", 4), ("Loose", "Loose", 2)]
    S.close_document("Loose")
    S.activate_document("Asm")
    S.save_part(str(tmp_path / "rig.oswasm"))
    assert bom() == [("plate", "plate", 4), ("Loose", "Loose", 2)]


def test_parts_only_the_assembly_has_are_told_apart_by_what_they_hold(tmp_path):
    for sub, width in (("a", 10), ("b", 20)):
        (tmp_path / sub).mkdir()
        export_step(Box(width, 10, 5), str(tmp_path / sub / "rail.step"))
    S.new_assembly("Asm")
    for sub in "aab":
        S.insert_component(str(tmp_path / sub / "rail.step"))
    for _ in range(2):
        S.insert_fastener("hex_nut", "M5")
    want = [("rail", 2), ("rail (2)", 1)]
    assert [(p, q) for p, _, q in bom()][:2] == want and [q for _, _, q in bom()] == [2, 1, 2]
    path = S.save_part(str(tmp_path / "rig.oswasm"))["saved"]
    close_all()
    S.open_part(path)
    assert [(p, q) for p, _, q in bom()][:2] == want and [q for _, _, q in bom()] == [2, 1, 2]
    built = volumes_of_guide()
    assert built["rail"] == pytest.approx(SMALL) and built["rail (2)"] == pytest.approx(LARGE)


def volumes_of_guide():
    from openswx.commands.build import _parts
    return {p["part"]: p["doc"].body.volume for p in _parts(S.APP.asm)}


def test_a_copy_edited_in_the_assembly_is_another_part(tmp_path):
    S.new_assembly("Asm")
    export_step(Box(10, 10, 5), str(tmp_path / "rail.step"))
    for _ in range(3):
        S.insert_component(str(tmp_path / "rail.step"))
    S.edit_in_context("rail-3")
    S.set_custom_property("Finish", "Black")
    S.return_to_assembly()
    assert [(p, q) for p, _, q in bom()] == [("rail", 2), ("rail (2)", 1)]


def test_the_configurations_of_a_solidworks_part_count_together():
    """Its bodies differ, and the part they were read from is one."""
    def stored(width, origin):
        doc = PartDocument("Bar")
        from openswx.core.features import encode_shape
        doc.add_feature("import", {"brep": encode_shape(Box(width, 10, 5)), "source": "Bar.sldprt"})
        doc.origin = origin
        return doc
    a, b = sources.origin_of("a/Bar.sldprt"), sources.origin_of("b/Bar.sldprt")
    S.new_assembly("Asm")
    for width, origin in ((10, a), (20, a), (10, b)):
        S.APP.asm.insert(stored(width, origin), None)
    assert [(p, q) for p, _, q in bom()] == [("Bar", 2), ("Bar (2)", 1)]


def test_two_subassemblies_of_one_name_and_the_parts_in_them(tmp_path):
    files = two_plates(tmp_path)
    for sub, width in (("a", 1), ("b", 2)):
        S.new_assembly(f"Sub{sub}")
        for i, f in enumerate(files[:width]):
            S.insert_component(f, position=[0, 20 * i, 0])
        S.save_part(str(tmp_path / sub / "frame.oswasm"))
        assert bom() == TWO[:width]
        S.close_document("frame")
    S.new_assembly("Top")
    for sub in "ab":
        S.insert_component(str(tmp_path / sub / "frame.oswasm"))
    S.save_part(str(tmp_path / "top.oswasm"))
    close_all()
    S.open_part(str(tmp_path / "top.oswasm"))
    assert [(p, q) for p, _, q in bom()] == [("frame", 1), ("frame (2)", 1)]
    built = volumes_of_guide()
    assert built == {"frame": pytest.approx(SMALL), "frame (2)": pytest.approx(SMALL + LARGE)}


def test_cloud_parts_are_told_apart_by_their_document():
    part("plate")
    small = S.APP.active_doc.to_dict()
    part("Other", 20)
    large = {**S.APP.active_doc.to_dict(), "name": "plate"}
    from openswx.core.assembly import AssemblyDocument
    asm = AssemblyDocument("Cloud")
    for document, seq, held in (("a" * 32, 1, small), ("a" * 32, 2, small), ("b" * 32, 1, large)):
        asm.insert_state("plate", held, {"document": document, "seq": seq})
    from openswx.drawing.drawing_sheets import bom_rows
    assert [(r["part"], r["qty"]) for r in bom_rows(asm, {})] == [("plate", 2), ("plate (2)", 1)]
    assert all("bom_name" not in c for c in asm.to_dict(cloud=True)["components"])


def test_a_dot_in_a_name_is_part_of_it(tmp_path):
    S.new_assembly("Asm")
    for name, width in (("Bracket v1.5", 10), ("Bracket v1.6", 20)):
        part(name, width)
        S.activate_document("Asm")
        S.insert_component(name)
    assert [n for _, n, _ in bom()] == ["Bracket v1.5", "Bracket v1.6"]


def test_a_file_renamed_or_copied_outside_opens_under_its_own_name(tmp_path):
    part("Typed")
    S.save_part(str(tmp_path / "plate.oswprt"))
    S.new_assembly("Asm")
    S.insert_component("plate")
    S.save_part(str(tmp_path / "rig.oswasm"))
    close_all()
    shutil.copy(tmp_path / "plate.oswprt", tmp_path / "cover.oswprt")
    shutil.copy(tmp_path / "rig.oswasm", tmp_path / "jig.oswasm")
    assert S.open_part(str(tmp_path / "cover.oswprt"))["name"] == "cover"
    assert S.open_part(str(tmp_path / "jig.oswasm"))["name"] == "jig"
    assert [c.name for c in S.APP.asm.components] == ["plate-1"]
    S.new_assembly("New")
    assert S.insert_component(str(tmp_path / "cover.oswprt"))["component"] == "cover-1"
    assert S.insert_component(str(tmp_path / "jig.oswasm"))["component"] == "jig-1"


def test_the_copy_the_browser_sent_keeps_a_character_its_file_name_lost(tmp_path, monkeypatch):
    from openswx.system import recent
    monkeypatch.setattr(recent, "_uploaded", lambda p: True)
    assert sources.name_of_file(tmp_path / "Dad_s plate.oswprt", "Dad's plate") == "Dad's plate"
    assert sources.name_of_file(tmp_path / "cover.oswprt", "Typed") == "cover"


def test_a_saved_copy_holds_its_own_name(tmp_path):
    part("Plate")
    S.new_assembly("Rig")
    S.insert_component("Plate")
    for name, ext in (("Plate", "oswprt"), ("Rig", "oswasm")):
        doc = S.APP.documents[name]
        saved = doc.save_copy(str(tmp_path / f"copy of {name}.{ext}"))
        with open(saved, encoding="utf-8") as f:
            assert json.load(f)["name"] == f"copy of {name}"
        assert doc.name == name and doc.path is None
