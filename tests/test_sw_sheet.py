"""Sheet history from two independently constructed states, without native files in the repository."""
import math
import struct

from build123d import Plane, Solid
import pytest

from openswx import session as S
from openswx.core.document import PartDocument
from openswx.exchange import sldprt, sw_tree
from openswx.exchange.sw_rebuild.sheet import flat_pattern, rebuild_sheet


def _bracket():
    # A 100 x 50 base, 2 thick. Quarter annulus of radii 3 and 5 about Y, 30 high return.
    def box(x, y, z, w, d, h):
        return Solid.make_box(w, d, h, Plane((x, y, z)))

    axis = Plane((100, 0, 5), z_dir=(0, 1, 0))
    ring = Solid.make_cylinder(5, 50, axis).cut(Solid.make_cylinder(3, 50, axis))
    bend, = ring.intersect(box(100, 0, 0, 5, 50, 5))
    folded = box(0, 0, 0, 100, 50, 2).fuse(bend, box(103, 0, 5, 2, 50, 30))
    folded = folded.cut(Solid.make_cylinder(2, 10, Plane((100, 25, 15), z_dir=(1, 0, 0))))
    # The blank uses K = .25. The hole is 10 past the outgoing tangent.
    allowance = math.pi / 2 * 3.5
    blank = box(0, 0, 0, 130 + allowance, 50, 2)
    blank = blank.cut(Solid.make_cylinder(2, 2, Plane((110 + allowance, 25, 0))))
    return folded, blank


def _source(monkeypatch, blank):
    configs = [{"name": "A<1>", "id": 4, "active": True},
               {"name": "A<1>SM-FLAT-PATTERN", "id": 7, "active": False}]
    monkeypatch.setattr(sldprt, "configurations", lambda path: configs)

    def read(path, config):
        assert config == 7
        return blank, []

    monkeypatch.setattr(sldprt, "read_sldprt", read)


def test_resolved_sheet_parameters(monkeypatch):
    def record(name, cls=None, value=0):
        tag = b"\xff\xff\x01\x00" + struct.pack("<H", len(cls)) + cls.encode() if cls else b"\x15\x80"
        return (tag + b"\x04\x80\xff\xfe\xff" + bytes([len(name)]) + name.encode("utf-16-le")
                + bytes(22) + struct.pack("<d", value))

    buf = (record("Sheet", "moTemplateSheetMetal_c") + record("D1", value=.003)
           + record("D2", "moScalerParameter_c", .25) + record("D3")
           + bytes(947 - 30) + struct.pack("<I8xd", 2, .002) + record("D6")
           + record("Return", "moEdgeFlange_c") + record("Sketch1", "moProfileFeature_c")
           + record("EdgeBend1", "moOneBend_c") + record("D1") + record("D4") + record("D5")
           + b"\x18\x80" + record("Lip")[2:] + b"\x19\x80" + record("Sketch2")[2:]
           + b"\x20\x80" + record("EdgeBend2")[2:] + record("D1", value=.003)
           + record("D4", value=math.pi / 2) + record("D5")[:-8] + struct.pack("<II", 3, 0x41A00000))
    monkeypatch.setattr(sw_tree, "_stream", lambda path, config: buf)
    tree = sw_tree.read_tree("sample")
    assert tree[0]["thickness"] == .002
    assert tree[0]["params"][1] == {"name": "D2", "value": .25, "kind": "scalar"}
    assert [f["cls"] for f in tree[-3:]] == ["moEdgeFlange_c", "moProfileFeature_c", "moOneBend_c"]
    assert tree[-1]["params"][1:] == [{"name": "D4", "value": math.pi / 2, "kind": "angle"},
                                     {"name": "D5", "value": 3, "kind": "integer"}]


def test_source_bend_match_and_fallback(monkeypatch):
    from openswx.exchange.sw_rebuild import sheet_history

    folded, blank = _bracket()
    _source(monkeypatch, blank)
    tree = [
        {"name": "Sheet", "cls": "moTemplateSheetMetal_c", "thickness": .002,
         "params": [{"name": "D1", "value": .004}, {"name": "D2", "value": .4}]},
        {"name": "Sketch2", "cls": "moProfileFeature_c"},
        {"name": "Plate", "cls": "moSMBaseFlange_c"},
        {"name": "Lip", "id": 5, "cls": "moEdgeFlange_c"},
        {"name": "Sketch1", "cls": "moProfileFeature_c"},
        {"name": "EdgeBend1", "id": 6, "cls": "moOneBend_c",
         "params": [{"name": "D1", "value": .003}, {"name": "D4", "value": math.pi / 2},
                    {"name": "D2", "value": .25}]},
    ]
    sketches = {name: {"points": {}, "lines": [], "arcs": []} for name in ("Sketch1", "Sketch2")}
    monkeypatch.setattr(sheet_history, "part_face_ids", lambda path, config, body: {})
    monkeypatch.setattr(sheet_history, "_tagged_faces", lambda path, config, fid, oracle, cache:
                        folded.faces() if fid == 6 else [])
    doc = PartDocument()
    report = rebuild_sheet("sample", None, folded, doc, tree=tree, sketches=sketches)
    assert report["sheet_parameters"] == "resolved features"
    assert doc.find("Plate")["params"]["bend_radius"] == 4
    lip = doc.find("Lip")["params"]
    assert lip["reference"] == "Plate" and lip["sketch"] == "Sketch1"
    assert lip["solidworks"]["bend_id"] == 6 and lip["k_factor"] == .25
    tree[-1]["params"][1]["value"] = math.pi / 3
    doc = PartDocument()
    report = rebuild_sheet("sample", None, folded, doc, tree=tree, sketches=sketches)
    assert report["sheet_parameters"] == "geometry"
    assert all(f["name"] != "Lip" for f in doc.features)


def test_recover_flange_cut_and_allowance(monkeypatch, tmp_path):
    folded, blank = _bracket()
    _source(monkeypatch, blank)
    S.call("new_part", {"name": "Return"})
    doc = S.APP.doc
    report = rebuild_sheet("sample", None, folded, doc)
    assert report["imported"] == []
    assert report["volume"] == pytest.approx(13000 + 200 * math.pi - 8 * math.pi)
    assert report["flat_pattern"]["volume"] == pytest.approx(13000 + 175 * math.pi - 8 * math.pi)
    assert [f["type"] for f in doc.features if f["type"] != "sketch"] == ["base_flange", "edge_flange", "cut_extrude"]
    path = S.call("save_part", {"path": str(tmp_path / "Bracket.oswprt")})["saved"]
    S.call("close_document")
    S.call("open_part", {"path": path})
    bend, = S.call("sheet_metal_info")["bends"]
    assert bend["k_factor"] == pytest.approx(0.25)
    S.call("edit_feature", {"name": bend["feature"], "params": {"angle": 60, "bend_radius": 4, "k_factor": 0.5}})
    S.call("edit_feature", {"name": "Base-Flange1", "params": {"thickness": 3}})
    info = S.call("flatten", {"flat": True})
    length = 130 + math.pi / 3 * 5.5
    assert info["bounding_box"]["max"][0] == pytest.approx(length)
    assert info["model"]["volume_mm3"] == pytest.approx((length * 50 - 4 * math.pi) * 3)
    assert not S.call("flatten", {"flat": False})["model"]["errors"]


@pytest.mark.parametrize("apart", [0.01, 1.0])
def test_sheet_check_requires_reliable_volume(monkeypatch, apart):
    from openswx.core import integrals
    from openswx.exchange.sw_rebuild.sheet import check_body

    body = Solid.make_box(10, 10, 1)
    reference = Solid.make_box(10, 10, 1)
    measure = integrals.of

    def uncertain(shape, *args, **kwargs):
        result = measure(shape, *args, **kwargs)
        if shape is reference:
            result.apart = apart * result.volume
        return result

    monkeypatch.setattr(integrals, "of", uncertain)
    with pytest.raises(ValueError, match="volume"):
        check_body(body, reference)


def test_reject_wrong_flat_pattern(monkeypatch):
    folded, blank = _bracket()
    # Same area and volume, different hole position relative to the fixed panel.
    _source(monkeypatch, blank.mirror(Plane.YZ.offset(65 + math.pi * 3.5 / 4)))
    doc = PartDocument()
    assert rebuild_sheet("sample", None, folded, doc) is None
    assert not doc.features


def test_match_the_requested_size_to_its_own_saved_blank():
    configs = [{"id": 1, "name": "A", "active": True}, {"id": 2, "name": "B", "active": False},
               {"id": 3, "name": "bSM-FLAT-PATTERN", "active": False}]
    assert flat_pattern(configs, None) is None
    assert flat_pattern(configs, 2) == 3
    assert flat_pattern(configs, 3) is None
    assert flat_pattern(configs, 4) is None
    assert flat_pattern(configs + [dict(configs[-1], id=4)], 2) is None


def test_open_sheet_part_reports_both_checks(tmp_path, monkeypatch):
    from core_helpers import _sw_package
    from openswx.exchange import sw_rebuild
    from test_saved_assembly import _features

    path = tmp_path / "Return.SLDPRT"
    path.write_bytes(_sw_package({"Contents/Config-4-Partition": bytes(20), "Contents/Config-7-Partition": bytes(20),
                                  "swXmlContents/Features": _features((4, "A", "YES"), (7, "ASM-FLAT-PATTERN", "NO"))}))
    folded, blank = _bracket()
    monkeypatch.setattr(sldprt, "read_sldprt", lambda path, config: (blank if config == 7 else folded, []))
    monkeypatch.setattr(sw_tree, "_stream", lambda path, config: b"")
    monkeypatch.setattr(sw_tree, "read_tree", lambda path, config: [{"cls": "moSMBaseFlange_c"}, {"cls": "moEdgeFlange_c"}])

    def in_process(path, config=None, progress=None):
        doc = PartDocument()
        report = sw_rebuild.rebuild_part(path, doc, config)
        return doc.to_dict(), report

    monkeypatch.setattr(sw_rebuild, "rebuild_isolated", in_process)
    result = S.call("open_part", {"path": str(path)})
    history = result["feature_history"]
    assert history["sheet_parameters"] == "geometry"
    assert history["flat_pattern"]["volume"] == pytest.approx(blank.volume)
    assert history["volume_mm3"] == pytest.approx(folded.volume)
    assert S.APP.doc.history_report["sheet_parameters"] == "geometry"
    assert not history["imported_geometry"] and result["model"]["sheet_metal"]


def test_editing_a_bend_keeps_its_end_reliefs(monkeypatch, tmp_path):
    folded, blank = _bracket()
    _source(monkeypatch, blank)
    S.call("new_part", {"name": "Return"})
    doc = S.APP.doc
    rebuild_sheet("sample", None, folded, doc)
    # Both ends taper in by 1 mm halfway through the bend, keeping the tangent widths.
    inset = [4 * u * (1 - u) for u in (i / 8 for i in range(9))]
    rails = [[-25 + d, 25 - d] for d in inset]
    relief = {"folded": rails, "flat": rails}
    bend = next(f for f in doc.features if f["type"] == "edge_flange")
    name = bend["name"]
    S.call("edit_feature", {"name": name, "params": {"relief": relief}})
    assert doc.body.is_valid and doc.body.volume < folded.volume
    path = S.call("save_part", {"path": str(tmp_path / "Relief.oswprt")})["saved"]
    S.call("close_document")
    S.call("open_part", {"path": path})
    args = {key: bend["params"][key] for key in ("sketch", "reference", "bend_line")}
    S.call("redefine_feature", {"name": name, "command_name": "edge_flange", "args": dict(args, angle=60)})
    assert S.APP.doc.find(name)["params"]["relief"] == relief
    result = S.call("flatten", {"flat": True})
    assert not result["model"]["errors"]
    # Integral of 4u(1-u) over the strip is 2/3 for each end.
    expected = (130 * 50 + (50 - 4 / 3) * math.pi / 3 * 3.5 - math.pi * 4) * 2
    assert result["model"]["volume_mm3"] == pytest.approx(expected)
