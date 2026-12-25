"""The unit of a number typed on a drawing: a GD&T frame's tolerance, a weld's size. 1 in = 25.4 mm exactly."""
import math
import re

import pytest

from openswx import session as S

call = S.call


def plate(units="mm"):
    call("new_part", {"name": "Plate"})
    call("create_sketch", {"plane": "Front"})
    call("sketch_rectangle", {"sketch": "Sketch1", "corner1": [0, 0], "corner2": [60, 40]})
    call("extrude", {"sketch": "Sketch1", "depth": 5})
    call("set_units", {"units": units})
    call("drawing_new", {})


def add(tolerance, **kw):
    return call("drawing_add_gdt", {"characteristic": "flatness", "tolerance": tolerance, "x": 200, "y": 40, **kw})["gdt"]


def shown(gid):
    """The frame's tolerance cell as the sheet prints it."""
    svg = call("create_drawing", {})["svg"].replace("\n", "")
    return re.findall(rf'<rect data-ann="{gid}"[^>]*/><text[^>]*>([^<]*)<', svg)[1]


def inspected(gid):
    return next(c for c in call("inspection_characteristics", {})["characteristics"] if c["source"] == gid)


def frames():
    return S.APP.active_doc.drawing["sheets"][0]["gdt"]


def old_frame(tolerance):
    """A frame as versions up to 0.7.3 saved it."""
    g = add(tolerance)
    del frames()[-1]["unit"]
    return g["id"]


def test_a_tolerance_in_an_inch_drawing_is_in_inches():
    """0.005 in = 0.127 mm: the inspection report, which is in mm, passed parts up to 0.005 mm only."""
    plate("in")
    g = add(0.005)
    assert g["unit"] == "in" and shown(g["id"]) == "0.005"
    c = inspected(g["id"])
    assert c["upper"] == pytest.approx(0.127, abs=1e-12) and c["max"] == pytest.approx(0.127, abs=1e-12)
    assert c["requirement"] == "Flatness 0.127"
    for measured, result in ((0.126, "pass"), (0.128, "fail")):
        r = call("inspection_set", {"characteristic": g["id"], "measured": [measured]})
        assert r["characteristic"]["result"] == result


def test_a_tolerance_in_a_mm_drawing_is_in_mm():
    plate("mm")
    g = add(0.05)
    assert g["unit"] == "mm" and shown(g["id"]) == "0.05"
    assert inspected(g["id"])["upper"] == 0.05 and inspected(g["id"])["requirement"] == "Flatness 0.05"


def test_the_unit_can_be_named():
    plate("mm")
    g = add(0.005, unit="in", diameter=True)
    assert g["unit"] == "in" and shown(g["id"]) == "⌀0.127" and inspected(g["id"])["upper"] == pytest.approx(0.127)


def test_switching_the_drawings_unit_converts_and_switching_back_gives_what_was_typed():
    plate("in")
    gid = add(0.005)["id"]
    for units, text in (("mm", "0.127"), ("cm", "0.0127"), ("in", "0.005"), ("mm", "0.127")):
        call("set_units", {"units": units})
        assert shown(gid) == text and inspected(gid)["upper"] == pytest.approx(0.127, abs=1e-12)
    assert frames()[0]["tolerance"] == 0.005


@pytest.mark.parametrize("before, units, tolerance, width", [("mm", "in", "0.05", "2.362"), ("in", "mm", "1.27", "60")])
def test_an_export_is_in_the_documents_own_unit(before, units, tolerance, width, tmp_path):
    """A sheet exported before it was shown took the unit of the drawing shown last: 0.05 in was printed as 1.27, and a
    60 mm wide plate in an inch document as 60. 60 / 25.4 = 2.362 and 0.05 x 25.4 = 1.27."""
    plate(units)
    gid = add(0.05, unit="in")["id"]
    sheet = S.APP.active_doc.drawing["sheets"][0]
    sheet["dims"] = [{"id": "Dim1", "view": sheet["views"][0]["id"], "kind": "horizontal", "a": [0, 0], "b": [60, 0], "offset": 10}]
    ours = S.APP.active_doc.name
    call("new_part", {"name": "Other"})  # a drawing in another unit is shown in between
    call("create_sketch", {"plane": "Front"})
    call("sketch_rectangle", {"sketch": "Sketch1", "corner1": [0, 0], "corner2": [10, 10]})
    call("extrude", {"sketch": "Sketch1", "depth": 5})
    call("set_units", {"units": before})
    call("create_drawing", {})
    call("activate_document", {"name": ours})
    out = call("export_drawing", {"path": str(tmp_path / "plate.svg")})["path"]
    with open(out, encoding="utf-8") as f:
        svg = f.read().replace("\n", "")
    assert re.findall(rf'<rect data-ann="{gid}"[^>]*/><text[^>]*>([^<]*)<', svg)[1] == tolerance
    assert f">{width}<" in svg


@pytest.mark.parametrize("unit", ["inch", "", "IN", "thou"])
def test_an_unknown_unit_is_refused_before_it_is_stored(unit):
    """It was stored, and every drawing of the document failed from then on."""
    plate("in")
    g = add(0.005)
    for name, args in (("drawing_add_gdt", {"characteristic": "flatness", "tolerance": 0.005, "x": 200, "y": 60}),
                       ("drawing_edit_annotation", {"id": g["id"]}),
                       ("drawing_add_weld_symbol", {"x": 150, "y": 60, "leader": [140, 80], "size": 0.25})):
        with pytest.raises(Exception, match="unknown unit .*mm, cm, m, in or ft"):
            call(name, {**args, "unit": unit})
    assert frames() == [g] and not S.APP.active_doc.drawing["sheets"][0].get("welds")
    assert shown(g["id"]) == "0.005"


def test_a_document_that_already_holds_an_unknown_unit_still_works(tmp_path):
    """Its drawing could not be made at all. The number is shown as it is, as for a frame that stored no unit."""
    plate("in")
    gid = add(0.005)["id"]
    call("drawing_add_weld_symbol", {"x": 150, "y": 60, "leader": [140, 80], "size": 0.25})
    sheet = S.APP.active_doc.drawing["sheets"][0]
    sheet["gdt"][0]["unit"] = sheet["welds"][0]["unit"] = "inch"
    path = str(tmp_path / "plate.oswprt")
    call("save_part", {"path": path})
    call("close_document", {"name": S.APP.active_doc.name})
    call("open_part", {"path": path})
    assert frames()[0]["unit"] == "inch"
    assert shown(gid) == "0.005" and ">0.25<" in call("create_drawing", {})["svg"]
    call("export_drawing", {"path": str(tmp_path / "plate.pdf")})
    c = inspected(gid)
    assert c["upper"] == 0.005 and c["requirement"] == "Flatness 0.005 (no stored unit: read as mm)"
    a = call("drawing_edit_annotation", {"id": gid, "tolerance": 0.002})["annotation"]
    assert (a["tolerance"], a["unit"]) == (0.002, "in")


@pytest.mark.parametrize("tolerance", [-0.1, float("nan"), float("inf"), None])
def test_a_tolerance_that_is_no_size_is_refused(tolerance):
    plate("mm")
    g = add(0.1)
    with pytest.raises(Exception, match="tolerance"):
        add(tolerance)
    if tolerance is not None:  # (None: the tolerance is left as it is)
        with pytest.raises(Exception, match="tolerance"):
            call("drawing_edit_annotation", {"id": g["id"], "tolerance": tolerance})
    assert frames() == [g]
    assert add(0, modifier="MMC")["tolerance"] == 0  # (zero at MMC is a real callout)


@pytest.mark.parametrize("value, unit, to, text", [
    (0.005, "in", "mm", "0.127"), (0.0005, "in", "mm", "0.0127"), (0.0001, "in", "mm", "0.00254"),
    (0.0625, "in", "mm", "1.5875"), (0.12345, "in", "mm", "3.13563"), (1, "in", "mm", "25.4"),
    (0.127, "mm", "in", "0.005"), (0.1, "mm", "in", "0.003937"), (0.02, "mm", "in", "0.0007874"),
    (25.401, "mm", "in", "1.00004"), (0.1, "mm", "m", "0.0001"), (0.5, "in", "ft", "0.04167"),
    (100, "mm", "mm", "100"), (0.0004, "in", "in", "0.0004"), (0.1, None, "in", "0.1")])
def test_conversions_keep_the_precision(value, unit, to, text):
    """0.1 / 25.4 = 0.00393700..., 0.02 / 25.4 = 0.000787401..., 25.401 / 25.4 = 1.0000393..., 0.5 / 12 = 0.041666..."""
    from openswx.drawing.drawing import unit_text
    assert unit_text(value, unit, to) == text


@pytest.mark.parametrize("units", ["mm", "in"])
def test_a_frame_without_a_unit_prints_as_before_and_the_inspection_says_so(units, tmp_path):
    plate(units)
    gid = old_frame(0.05)
    assert shown(gid) == "0.05"
    c = inspected(gid)
    assert c["upper"] == 0.05 and c["requirement"] == "Flatness 0.05 (no stored unit: read as mm)"
    for fmt in ("html", "csv"):
        p = call("inspection_report", {"path": str(tmp_path / f"r.{fmt}"), "format": fmt})["path"]
        with open(p, encoding="utf-8") as f:
            assert "no stored unit: read as mm" in f.read()
    call("drawing_edit_annotation", {"id": gid, "x": 210})  # moving it says nothing about its number
    assert "unit" not in frames()[0]


def test_editing_a_frame_stores_a_unit():
    plate("in")
    gid = old_frame(0.05)
    a = call("drawing_edit_annotation", {"id": gid, "tolerance": 0.002})["annotation"]
    assert (a["tolerance"], a["unit"]) == (0.002, "in")
    assert inspected(gid)["upper"] == pytest.approx(0.0508, abs=1e-12)  # 0.002 x 25.4
    a = call("drawing_edit_annotation", {"id": gid, "unit": "mm"})["annotation"]  # what the number is in, not a conversion
    assert (a["tolerance"], a["unit"]) == (0.002, "mm") and shown(gid) == "0.00007874"  # 0.002 / 25.4
    a = call("drawing_edit_annotation", {"id": gid, "tolerance": 0.1})["annotation"]
    assert (a["tolerance"], a["unit"]) == (0.1, "mm")  # its own unit, not the drawing's
    note = call("drawing_add_note", {"text": "Deburr", "x": 20, "y": 20})["note"]["id"]
    with pytest.raises(Exception, match="not a GD&T frame"):
        call("drawing_edit_annotation", {"id": note, "tolerance": 0.1})


def test_the_unit_survives_undo_saving_copying_and_the_cloud(tmp_path):
    from openswx.collab import patch
    from openswx.core.document import PartDocument

    def read(data):
        doc = PartDocument("Copy")
        doc.load_dict(data)
        return doc
    plate("in")
    before = S.APP.active_doc.to_dict()
    gid = add(0.005)["id"]
    after = S.APP.active_doc.to_dict()
    call("undo", {})
    assert not frames()
    call("redo", {})
    assert frames()[0]["unit"] == "in" and shown(gid) == "0.005"

    path = str(tmp_path / "plate.oswprt")
    call("save_part", {"path": path})
    call("close_document", {"name": S.APP.active_doc.name})
    call("open_part", {"path": path})
    assert frames()[0]["unit"] == "in" and inspected(gid)["upper"] == pytest.approx(0.127, abs=1e-12)

    other = read(before)  # another editor's copy of a cloud part gets the change
    patch.apply_ops(other, [{"op": "set", "path": ["drawing"], "value": after["drawing"]}])
    assert other.drawing["sheets"][0]["gdt"][0]["unit"] == "in"
    copy = read(other.to_dict())
    assert copy.drawing["sheets"][0]["gdt"] == after["drawing"]["sheets"][0]["gdt"]


def test_frames_of_a_solidworks_drawing_keep_their_number_without_a_guessed_unit(tmp_path, monkeypatch):
    """What unit a .slddrw is in is not read: the frame shows the number printed there, with no unit stored."""
    import struct

    from openswx.exchange import sw_drawing
    plate("in")
    call("save_part", {"path": str(tmp_path / "plate.oswprt")})

    def u(s):
        return b"\x00\x07" + s.encode("utf-16-le") + b"\x00\x00\x03"

    def at(x, y):
        return b"\x00" * 24 + struct.pack("<3d", x / 1000, y / 1000, -0.0)
    definition = (u("Sheet1") + u("Drawing View1") + u("C:/x/plate.SLDPRT") + u("*Front") + at(120.0, 40.0)
                  + u("DetailItem40") + u("<IGTOL-FLAT>") + u("0.005") + u("<Gtol>") + at(120.0, 40.0) + at(300.0, 210.0) + b"\x00" * 24)
    monkeypatch.setattr(sw_drawing, "read_streams", lambda p: {"Contents/Definition": definition,
                                                                "SheetPreviews/SheetNames": b"\x01\x00" + u("Sheet1")})
    monkeypatch.setattr(sw_drawing, "find_model", lambda p, models, within=None: tmp_path / "plate.oswprt")
    (tmp_path / "plate.slddrw").write_bytes(b"")
    call("open_part", {"path": str(tmp_path / "plate.slddrw")})
    (g,) = frames()
    assert g["tolerance"] == 0.005 and "unit" not in g and shown(g["id"]) == "0.005"


def test_a_weld_size_given_as_a_number_has_a_unit_and_text_does_not():
    plate("in")

    def weld(**kw):
        return call("drawing_add_weld_symbol", {"x": 150, "y": 60, "leader": [140, 80], **kw})["weld"]
    w = weld(size=0.25, length=2)
    assert w["unit"] == "in"
    assert "unit" not in weld(size="1/4", length="2-6")
    svg = call("create_drawing", {})["svg"]
    assert ">0.25<" in svg and ">2<" in svg and ">1/4<" in svg and ">2-6<" in svg
    call("set_units", {"units": "mm"})
    svg = call("create_drawing", {})["svg"]
    assert ">6.35<" in svg and ">50.8<" in svg and ">1/4<" in svg and ">2-6<" in svg
    assert math.isclose(6.35, 0.25 * 25.4)
