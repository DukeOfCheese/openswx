"""Sheet metal read off two solids that are built here from boxes and quarter rings, never by openswx's own flanges."""
import math
import struct

import numpy as np
import pytest
from build123d import Edge, Face, GeomType, Plane, Solid, Wire
from test_sw_sheet import _bracket, _source

from core_helpers import S, _sw_part
from openswx.core.document import PartDocument
from openswx.exchange import sw_tree
from openswx.exchange.sw_rebuild import sheet, sheet_history
from openswx.exchange.sw_rebuild.sheet import rebuild_sheet

T, R, K, WIDTH = 2, 3, 0.25, 50
BEND = math.pi / 2 * (R + K * T)  # what a quarter bend takes of the blank
RING = math.pi / 4 * ((R + T) ** 2 - R ** 2)  # the area of its section


def _box(x, z, w, h):
    return Solid.make_box(w, WIDTH, h, Plane((x, 0, z)))


def _ring(x, z, corner):
    """A quarter ring about the line (x, z) along Y, in the quarter whose lower corner is `corner`."""
    axis = Plane((x, 0, z), z_dir=(0, 1, 0))
    ring = Solid.make_cylinder(R + T, WIDTH, axis).cut(Solid.make_cylinder(R, WIDTH, axis))
    part, = ring.intersect(_box(*corner, R + T, R + T))
    return part


def _tray():
    """A 100 mm plate, z 0 to 2. Right: 30 up with a hole of 4 mm, 10 above the bend, then 10 outwards. Left: 20 down.
    Returns (folded, blank)."""
    folded = _box(0, 0, 100, T).fuse(
        _ring(100, 5, (100, 0)), _box(103, 5, T, 30),  # up
        _ring(108, 35, (103, 35)), _box(108, 38, 10, T),  # and out
        _ring(0, -3, (-5, -3)), _box(-5, -23, T, 20))  # down
    folded = folded.cut(Solid.make_cylinder(2, 5, Plane((101, 25, 15), z_dir=(1, 0, 0))))
    blank = _box(-20 - BEND, 0, 160 + 3 * BEND, T)
    return folded, blank.cut(Solid.make_cylinder(2, T, Plane((110 + BEND, 25, 0))))


FOLDED = (160 * T + 3 * RING) * WIDTH - 8 * math.pi


def _imported(monkeypatch, folded, blank, **source):
    _source(monkeypatch, blank)
    S.call("new_part", {"name": "Tray"})
    report = rebuild_sheet("sample", None, folded, S.APP.doc, **source)
    assert report is not None
    return S.APP.doc, report


def test_bends_up_down_and_one_on_another(monkeypatch):
    doc, report = _imported(monkeypatch, *_tray())
    flanges = [f["params"] for f in doc.features if f["type"] == "edge_flange"]
    assert sorted(f["flip"] for f in flanges) == [False, True, True]
    assert {f["reference"] for f in flanges} == {"Base-Flange1", next(
        f["name"] for f in doc.features if f["type"] == "edge_flange" and not f["params"]["flip"])}
    assert all(f["k_factor"] == pytest.approx(K) and f["bend_radius"] == pytest.approx(R) for f in flanges)
    assert report["volume"] == pytest.approx(FOLDED)
    assert report["flat_pattern"]["volume"] == pytest.approx((160 + 3 * BEND) * T * WIDTH - 8 * math.pi)


def test_undo_unfold_and_fold_on_an_imported_tree(monkeypatch):
    doc, _ = _imported(monkeypatch, *_tray())
    bends = [f["name"] for f in doc.features if f["type"] == "edge_flange"]
    S.call("edit_feature", {"name": bends[0], "params": {"angle": 45}})
    assert doc.body.volume == pytest.approx(FOLDED - RING / 2 * WIDTH)
    S.call("undo")
    assert S.APP.doc.body.volume == pytest.approx(FOLDED)
    S.call("unfold", {"bends": bends})
    box = S.APP.doc.body.bounding_box()
    assert (box.min.X, box.max.X, box.max.Z) == pytest.approx((-20 - BEND, 140 + 2 * BEND, T))
    S.call("fold", {"bends": bends})
    box = S.APP.doc.body.bounding_box()
    assert (box.min.X, box.max.X, box.min.Z, box.max.Z) == pytest.approx((-5, 118, -23, 40))
    S.call("undo")
    S.call("undo")
    assert not [f for f in S.APP.doc.features if f["type"] in ("fold", "unfold")]
    assert S.APP.doc.body.volume == pytest.approx(FOLDED)


def _param(name, value):
    return {"name": name, "value": value}


def test_one_flange_on_several_edges_and_what_has_no_counterpart(monkeypatch):
    """Up and down at both ends of a plate, made by one flange of the file, then a cut. The names come from the file."""
    folded = _box(0, 0, 100, T).fuse(_ring(100, 5, (100, 0)), _box(103, 5, T, 30), _ring(0, -3, (-5, -3)), _box(-5, -23, T, 20))
    bend = [_param("D1", .003), _param("D4", math.pi / 2)]
    tree = [
        {"name": "Sheet", "cls": "moTemplateSheetMetal_c", "thickness": .002, "params": [_param("D1", .003), _param("D2", K)]},
        {"name": "Outline", "cls": "moProfileFeature_c"},
        {"name": "Plate", "cls": "moSMBaseFlange_c"},
        {"name": "Lips", "id": 5, "cls": "moEdgeFlange_c"},
        {"name": "Up", "cls": "moProfileFeature_c"}, {"name": "Down", "cls": "moProfileFeature_c"},
        {"name": "EdgeBend1", "id": 6, "cls": "moOneBend_c", "params": bend},
        {"name": "EdgeBend2", "id": 7, "cls": "moOneBend_c", "params": bend},
        {"name": "Sketch4", "cls": "moProfileFeature_c"}, {"name": "Notch", "cls": "moICE_c"},
        {"name": "Break Corner", "cls": "moFillet_c"}, {"name": "Flat-Pattern", "cls": "moTemplateFlatPattern_c"}]
    right = {6: True, 7: False}
    monkeypatch.setattr(sheet_history, "part_face_ids", lambda path, config, body: {})
    monkeypatch.setattr(sheet_history, "_tagged_faces", lambda path, config, fid, oracle, cache: [
        f for f in folded.faces() if f.geom_type == GeomType.CYLINDER and (f.center().X > 50) == right[fid]])
    sketches = {n: {"points": {}, "lines": [], "arcs": []} for n in ("Outline", "Up", "Down")}
    doc, report = _imported(monkeypatch, folded, _box(-20 - BEND, 0, 150 + 2 * BEND, T), tree=tree, sketches=sketches)
    assert report["sheet_parameters"] == "resolved features"
    assert [f["name"] for f in doc.features] == ["Outline", "Plate", "Up", "Lips (EdgeBend1)", "Down", "Lips (EdgeBend2)"]
    assert [doc.find(f"Lips (EdgeBend{i})")["params"]["flip"] for i in (1, 2)] == [False, True]
    assert report["skipped"] == ["Sketch4", "Notch", "Break Corner"]
    assert set(report["notes"]) == {"Notch", "Break Corner"}


def test_a_name_of_the_file_that_the_rebuilt_tree_uses_too(monkeypatch):
    """The hole is a Cut-Extrude1 of the rebuilt tree. The file has another feature of that name, drawn on a sketch whose
    name is taken as well, and one with a name of its own."""
    folded, blank = _bracket()
    tree = [{"name": "Sketch1", "cls": "moProfileFeature_c"}, {"name": "Base-Flange1", "cls": "moSMBaseFlange_c"},
            {"name": "Edge-Flange1", "cls": "moEdgeFlange_c"}, {"name": "Sketch2", "cls": "moProfileFeature_c"},
            {"name": "Cut-Extrude1", "cls": "moICE_c"}, {"name": "Notch", "cls": "moICE_c"}]
    doc, report = _imported(monkeypatch, folded, blank, tree=tree, sketches={})
    assert {"Sketch2", "Cut-Extrude1"} <= {f["name"] for f in doc.features} and report["features"] == [f["name"] for f in doc.features]
    assert report["skipped"] == ["Sketch2 (in the SOLIDWORKS file)", "Cut-Extrude1 (in the SOLIDWORKS file)", "Notch"]
    assert set(report["notes"]) == {"Cut-Extrude1 (in the SOLIDWORKS file)", "Notch"}
    assert all("SOLIDWORKS file" in text for text in report["notes"].values())


@pytest.mark.parametrize("fails", ["raises", "feature error"])
def test_a_failure_at_the_very_end_leaves_the_document_empty(monkeypatch, fails):
    folded, blank = _bracket()
    _source(monkeypatch, blank)
    doc = PartDocument("Mine")
    real = doc.rebuild

    def rebuild(*args, **kwargs):
        out = real(*args, **kwargs)
        if doc.features and fails == "raises":
            raise RuntimeError("kernel")
        if doc.features:
            doc.state[doc.features[-1]["name"]] = {"status": "error"}
        return out
    monkeypatch.setattr(doc, "rebuild", rebuild)
    with pytest.raises((RuntimeError, ValueError)):
        rebuild_sheet("sample", None, folded, doc)
    assert doc.name == "Mine" and not doc.features and doc.body is None
    assert doc.add_feature("sketch", {"plane": "Top", "sketch": {}}, rebuild=False)["name"] == "Sketch1"


def test_sketch_constraints_that_survive_the_setback(tmp_path):
    """A 60 x 40 sketch as SOLIDWORKS stored it, taken for a flange drawn to the sharp corner. The panel starts 3 mm
    higher, at the tangent, and here at another place too: only its far edge is still the sketch's."""
    from openswx.core.sketch import Sketch
    from openswx.exchange.sw_sketch import read_sketches
    profile = read_sketches(_sw_part(tmp_path, "dim_rect"))["Sketch1"]
    corners = {"P1": [30, 0], "P2": [-30, 0], "P3": [-30, 17], "P4": [30, 17]}
    target = {"points": corners, "relations": [], "dimensions": [], "entities": {
        f"Line{i}": {"type": "line", "p1": f"P{i}", "p2": f"P{i % 4 + 1}", "construction": False} for i in range(1, 5)}}
    sheet_history._transfer_sketch(profile, target, 3)
    assert [(r["type"], r["refs"]) for r in target["relations"]] == [("horizontal", ["Line3"])]
    dim, = target["dimensions"]
    assert set(dim["refs"]) == {"P3", "P4"} and Sketch(target).measure(dim) == pytest.approx(60)


def test_read_the_curve_of_a_relief():
    """One end of the bend cut along an inclined plane, y = (x - 100) / 2. On the inside, 3 from the axis, that is
    1.5 sin(angle) from the end; the blank here has the same curve over its straight strip."""
    folded, _ = _bracket()
    away = Solid.extrude(Face(Wire.make_polygon([(100, 0, -1), (110, 0, -1), (110, 5, -1)])), (0, 0, 9))
    arc, = [f for f in folded.cut(away).faces() if f.geom_type == GeomType.CYLINDER and math.isclose(f.radius, R)]
    hinge = Plane((100, 25, T), x_dir=(0, -1, 0), z_dir=(0, 0, 1))
    curve = [(100 + s * BEND, 1.5 * math.sin(s * math.pi / 2), T) for s in np.linspace(0, 1, 41)]
    corners = [curve[-1], (100 + BEND, 50, T), (100, 50, T), (0, 50, T), (0, 0, T), curve[0]]
    blank = Face(Wire([Edge.make_spline(curve), *(Edge.make_line(a, b) for a, b in zip(corners, corners[1:]))]))
    relief = sheet._relief(arc, hinge, 1, R, math.pi / 2, blank, hinge, BEND)
    expected = [[-25, 25 - 1.5 * math.sin(s * math.pi / 2)] for s in np.linspace(0, 1, 65)]
    assert np.array(relief["folded"]) == pytest.approx(np.array(expected), abs=1e-6)
    assert np.array(relief["flat"]) == pytest.approx(np.array(expected), abs=1e-5)


def _relieved(monkeypatch):
    _source(monkeypatch, _bracket()[1])
    S.call("new_part", {"name": "Return"})
    rebuild_sheet("sample", None, _bracket()[0], S.APP.doc)
    rows = [[-25 + d, 25 - d] for d in (4 * u * (1 - u) for u in (i / 8 for i in range(9)))]
    return next(f["name"] for f in S.APP.doc.features if f["type"] == "edge_flange"), rows


@pytest.mark.parametrize("relief, says", [
    ({"folded": "rows"}, "'flat'"), ({"flat": "rows"}, "'folded'"), ([], "'folded'"),
    ({"folded": [[-25, 25]], "flat": "rows"}, "2 to 65"),
    ({"folded": [[-25, 25], [-25, math.nan]], "flat": "rows"}, "two numbers"),
    ({"folded": [[-25, 25], [-25, math.inf]], "flat": "rows"}, "two numbers"),
    ({"folded": [[-25, 25], [25, -25]], "flat": "rows"}, "smaller one first"),
    ({"folded": [[-25, 25], [-25, "25"]], "flat": "rows"}, "two numbers"),
    ({"folded": [[-25, 25], [-25]], "flat": "rows"}, "two numbers"),
    ({"folded": "rows", "flat": [[-20, 20], [-20, 20]]}, "40 mm wide, not 50 mm"),
])
def test_a_relief_that_cannot_be_used_says_why(monkeypatch, relief, says):
    name, rows = _relieved(monkeypatch)
    before = S.APP.doc.body.volume
    if isinstance(relief, dict):
        relief = {k: rows if v == "rows" else v for k, v in relief.items()}
    with pytest.raises(S.CommandError, match=says):
        S.call("edit_feature", {"name": name, "params": {"relief": relief}})
    assert S.APP.doc.body.volume == pytest.approx(before)


def test_a_new_bend_width_does_not_keep_the_old_reliefs(monkeypatch):
    name, rows = _relieved(monkeypatch)
    S.call("edit_feature", {"name": name, "params": {"relief": {"folded": rows, "flat": rows}}})
    line = S.APP.doc.find(name)["params"]["bend_line"]
    (x0, y0), (x1, y1) = line
    shorter = [[x0 + (x1 - x0) * 0.1, y0 + (y1 - y0) * 0.1], [x0 + (x1 - x0) * 0.9, y0 + (y1 - y0) * 0.9]]
    with pytest.raises(S.CommandError, match="50 mm wide, not 40 mm"):
        S.call("edit_feature", {"name": name, "params": {"bend_line": shorter}})
    assert S.APP.doc.find(name)["params"]["bend_line"] == line
    # Without the reliefs the ends are straight: the ring over 40 mm. The panel keeps its own sketch.
    S.call("edit_feature", {"name": name, "params": {"bend_line": shorter, "relief": None}})
    assert S.APP.doc.body.volume == pytest.approx(13000 - 8 * math.pi + 40 * RING)


@pytest.mark.parametrize("distance", [959, 962, 964, 1200])
def test_the_thickness_is_found_wherever_its_record_is(distance):
    record = bytes(40) + b"\xff" + bytes(distance - 53) + struct.pack("<I8xd", 2, .0015) + bytes(60)
    assert sw_tree._template_thickness(b"head" + record, 4, 4 + len(record)) == .0015
    twice = record + struct.pack("<I8xd", 2, .003)
    assert sw_tree._template_thickness(twice, 0, len(twice)) is None  # two candidates: neither can be trusted
    assert sw_tree._template_thickness(record, 0, distance + 4) is None  # it ends inside the number


def test_measures_tell_a_moved_hole():
    """Volume, area and extents are the same. The centre of mass is not: 8 pi mm3 went 0.5 mm along."""
    folded, _ = _bracket()
    plate = [Solid.make_box(100, 50, 2).cut(Solid.make_cylinder(2, 2, Plane((x, 25, 0)))) for x in (40, 40.5)]
    sheet.check_measures(folded, _bracket()[0])
    with pytest.raises(ValueError, match="centre of mass"):
        sheet.check_measures(*plate)
    with pytest.raises(ValueError, match="centre of mass"):
        sheet.check_body(*plate)


@pytest.mark.parametrize("key", ["center_of_mass", "bounding_box"])
def test_a_measure_that_is_no_number_is_refused(monkeypatch, key):
    real = sheet.known_mass_properties
    body, stored = _bracket()[0], _bracket()[0]
    bad = {"center_of_mass": [math.nan] * 3, "bounding_box": {**real(stored)["bounding_box"], "min": [math.nan] * 3}}
    monkeypatch.setattr(sheet, "known_mass_properties", lambda s: {**real(s), key: bad[key]} if s is body else real(s))
    with pytest.raises(ValueError, match="centre of mass" if key == "center_of_mass" else "extents"):
        sheet.check_measures(body, stored)


@pytest.mark.parametrize("at", [0, 5, -1])
def test_a_distance_that_is_no_number_is_refused(monkeypatch, at):
    """Anywhere among the points, in either direction."""
    body, stored = Solid.make_box(1, 1, 1), Solid.make_box(1, 1, 1)
    oracle, seen = sheet._Oracle(stored), []
    from build123d import Compound
    real = Compound.distance_to

    def distance(self, other):
        seen.append(real(self, other))
        return math.nan if len(seen) - 1 == (at if at >= 0 else 95) else seen[-1]  # (12 edges x 4 points, both ways)
    monkeypatch.setattr(Compound, "distance_to", distance)
    assert not oracle.deviation(body) <= 1 and len(seen) == 96


def test_too_many_landmarks_are_given_up(monkeypatch):
    """400 x 400 pairs on one line across the bend, all with a different distance."""
    from build123d import Vector
    monkeypatch.setattr(sheet, "_landmarks", lambda panel: [Vector(0, -i * 1e-3, 0) for i in range(400)])
    points = [Vector(0, 5 + i * 1e-6, 0) for i in range(400)]
    with pytest.raises(ValueError, match="too many landmarks"):
        sheet._allowance(None, Plane.XY, Plane.XY, points, R, math.pi / 2, T)
