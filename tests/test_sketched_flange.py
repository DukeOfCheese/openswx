"""The return of a generated bracket and a hole located from its outgoing tangent."""
import math
from types import SimpleNamespace

import pytest
from build123d import GeomType

from core_helpers import S
from openswx.collab.doc import DocClient
from openswx.core.document import CONSUMES_SKETCH, consumed_sketches
from openswx.core.geom import STD_PLANES


def _bracket(reverse=False, gap=0):
    S.call("new_part", {"name": "Bracket"})
    base = S.call("create_sketch")["sketch"]
    S.call("sketch_rectangle", {"sketch": base, "corner1": [0, 0], "corner2": [100, 50]})
    flange = S.call("base_flange", {"sketch": base, "thickness": 2, "bend_radius": 3,
                                    "reverse": reverse, "k_factor": 0.25})["feature"]
    outline = S.call("create_sketch")["sketch"]
    S.call("sketch_rectangle", {"sketch": outline, "corner1": [-25, gap], "corner2": [25, 30]})
    return {"reference": flange, "bend_line": [[100, 50], [100, 0]], "sketch": outline}


def _check_bracket(t, angle, radius, allowance, trimmed=0):
    flat = S.call("flatten", {"flat": True})
    assert not flat["model"]["errors"]
    assert flat["bends"][0]["allowance"] == pytest.approx(allowance)
    length = 130 + allowance
    assert flat["bounding_box"]["max"] == pytest.approx([length, 50, t])
    body = S.APP.doc.body
    assert body.is_valid and body.volume == pytest.approx((length * 50 - trimmed - math.pi * 4) * t)
    hole, = [f for f in body.faces() if f.geom_type == GeomType.CYLINDER]
    assert tuple(hole.bounding_box().center()) == pytest.approx([110 + allowance, 25, t / 2])

    assert not S.call("flatten", {"flat": False})["model"]["errors"]
    body = S.APP.doc.body
    sector = angle / 2 * ((radius + t) ** 2 - radius ** 2)
    assert body.is_valid and body.volume == pytest.approx((130 * 50 - trimmed - math.pi * 4) * t + sector * 50)
    hole, = [f for f in body.faces() if f.geom_type == GeomType.CYLINDER and math.isclose(f.radius, 2)]
    # Rotate the hole centre about the bend axis, at mid-thickness and 10 past the tangent.
    x = 100 + (radius + t / 2) * math.sin(angle) + 10 * math.cos(angle)
    z = t + radius - (radius + t / 2) * math.cos(angle) + 10 * math.sin(angle)
    assert tuple(hole.bounding_box().center()) == pytest.approx([x, 25, z])


def test_edit_sketched_flange_with_a_cut_after_reopen(tmp_path):
    args = _bracket()
    bend = S.call("edge_flange", args)["feature"]
    hole = S.call("create_sketch", {"plane": bend})["sketch"]
    S.call("sketch_circle", {"sketch": hole, "center": [0, 10], "radius": 2})
    cut = S.call("cut_extrude", {"sketch": hole, "depth": 5})["feature"]
    path = S.call("save_part", {"path": str(tmp_path / "bracket.oswprt")})["saved"]
    S.call("close_document")
    S.call("open_part", {"path": path})
    S.call("edit_feature", {"name": cut, "params": {"depth": 6}})
    _check_bracket(2, math.pi / 2, 3, 3.5 * math.pi / 2)
    S.call("redefine_feature", {"name": bend, "command_name": "edge_flange",
                                "args": dict(args, angle=60, bend_radius=4, k_factor=0.5)})
    S.call("edit_feature", {"name": args["reference"], "params": {"thickness": 3}})
    _check_bracket(3, math.pi / 3, 4, 5.5 * math.pi / 3)
    points = S.APP.doc.ctx.sketches[args["sketch"]][0].points
    corner = next(k for k, v in points.items() if tuple(v) == (25, 30))
    S.call("sketch_chamfer", {"sketch": args["sketch"], "point": corner, "distance": 10})
    _check_bracket(3, math.pi / 3, 4, 5.5 * math.pi / 3, trimmed=50)


def test_sketched_flange_reverse_and_flip():
    args = _bracket(reverse=True)
    S.call("edge_flange", dict(args, flip=True))
    assert S.APP.doc.body.bounding_box().min.Z == pytest.approx(-35)
    assert S.call("flatten", {"flat": True})["bounding_box"]["max"][0] == pytest.approx(130 + 3.5 * math.pi / 2)


def test_sketched_flange_requires_an_attached_outline():
    args = _bracket(gap=1)
    for change, reason in [({"length": 40}, "either"), ({"bend_line": [[0, 0]]}, "two endpoints"),
                           ({"bend_line": [[0, 0], [0, 0]]}, "distinct"), ({"k_factor": 2}, "K-factor"),
                           ({"bend_line": [[95, 50], [95, 0]]}, "boundary"),
                           ({"bend_line": [[100, 0], [100, 50]]}, "boundary"), ({}, "tangent")]:
        with pytest.raises(S.CommandError, match=reason):
            S.call("edge_flange", {**args, **change})
    assert not S.call("sheet_metal_info")["bends"]


def test_fold_reuses_the_sketch_bend_allowance_and_plane():
    args = _bracket()
    bend = S.call("edge_flange", dict(args, k_factor=0.5))["feature"]
    S.call("unfold", {"bends": [bend]})
    assert S.APP.doc.body.bounding_box().max.X == pytest.approx(130 + 2 * math.pi)
    S.call("fold", {"bends": [bend]})
    hole = S.call("create_sketch", {"plane": bend})["sketch"]
    S.call("sketch_circle", {"sketch": hole, "center": [0, 10], "radius": 2})
    S.call("cut_extrude", {"sketch": hole, "depth": 5})
    _check_bracket(2, math.pi / 2, 3, 2 * math.pi)


def test_second_return_tracks_its_parent_panel():
    bend = S.call("edge_flange", _bracket())["feature"]
    sketch = S.call("create_sketch")["sketch"]
    S.call("sketch_rectangle", {"sketch": sketch, "corner1": [-25, 0], "corner2": [25, 10]})
    second = S.call("edge_flange", {"sketch": sketch, "reference": bend, "flip": True,
                                    "bend_line": [[-25, 30], [25, 30]]})["feature"]
    S.call("unfold", {"bends": [bend, second]})
    S.call("fold", {"bends": [bend, second]})
    # The two tangent offsets are 3 and 5. The 30 mm leg separates the bends.
    assert tuple(S.APP.doc.ctx.panels[second].origin) == pytest.approx([108, 25, 40])
    for flat in (True, False):
        result = S.call("flatten", {"flat": flat})
        assert not result["model"]["errors"] and S.APP.doc.body.is_valid
        # In the formed part the two quarter-annuli have mean radius 4, in the blank K gives 3.5.
        length = 140 + math.pi * (3.5 if flat else 4)
        assert S.APP.doc.body.volume == pytest.approx(length * 50 * 2)


@pytest.mark.parametrize("name, normal", [("Top", (0, 1, 0)), ("Front", (0, 0, 1)), ("Front Plane", (0, 0, 1))])
def test_a_renamed_base_flange_does_not_take_over_a_standard_plane(name, normal):
    args = _bracket()
    S.APP.doc.find(args["reference"])["name"] = name  # (a part saved before rename_feature refused these names)
    S.APP.doc.rebuild()
    sketch = S.call("create_sketch", {"plane": name})["sketch"]
    plane = S.APP.doc.ctx.sketches[sketch][1]
    assert tuple(plane.z_dir) == pytest.approx(normal) and tuple(plane.origin) == pytest.approx((0, 0, 0))


# The allowance of a 90 degree bend with r = 3, K = 0.25 and t = 2.
BA = math.pi / 2 * 3.5


def _hole(plane, center):
    sketch = S.call("create_sketch", {"plane": plane})["sketch"]
    S.call("sketch_circle", {"sketch": sketch, "center": center, "radius": 2})
    S.call("cut_extrude", {"sketch": sketch, "depth": 5})


def _bend_at_50(base, kind, move_origin):
    """A bend line at x = 50 on the base's face. The line's direction picks the side that moves."""
    sketch = S.call("create_sketch", {"plane": base})["sketch"]
    ends = [[50, 60], [50, -10]] if move_origin else [[50, -10], [50, 60]]
    S.call("sketch_line", {"sketch": sketch, "start": ends[0], "end": ends[1]})
    command = "jog" if "jog" in kind else "sketched_bend"
    args = {"sketch": sketch, **({"distance": 20} if command == "jog" else {})}
    bend = S.call(command, args)["feature"]
    if kind.startswith("fold"):
        S.call("unfold", {"bends": [bend]})
        S.call("fold", {"bends": [bend]})


def _holes():
    return [tuple(f.bounding_box().center()) for f in S.APP.doc.body.faces()
            if f.geom_type == GeomType.CYLINDER and math.isclose(f.radius, 2)]


def _check_hole(centre, volume):
    body = S.APP.doc.body
    assert body.is_valid and body.volume == pytest.approx(volume, rel=1e-6)
    hole, = _holes()
    assert hole == pytest.approx(centre, abs=1e-6)


KINDS = ["sketched_bend", "jog", "fold", "fold_jog"]


@pytest.mark.parametrize("kind", KINDS)
def test_a_later_bend_carries_the_return_and_its_sketches(kind):
    args = _bracket()
    bend = S.call("edge_flange", args)["feature"]
    _bend_at_50(args["reference"], kind, move_origin=False)
    _hole(bend, [0, 10])
    # Base 100 x 50 x 2, a 50 x 30 x 2 leg and a hole. Each formed quarter bend is pi / 4 * (25 - 9) * 50.
    bends = 2 if "jog" in kind else 1
    # The hole starts at (104, 25, 15). A bend turns the far side up about the axis at (50 - BA / 2, z = 5);
    # a jog turns it level again, 8 across and 8 + 20 - BA up from where the zone of 20 + BA began.
    centre = (92 - BA, 25, 43 - BA) if "jog" in kind else (40 - BA / 2, 25, 59 - BA / 2)
    _check_hole(centre, 13000 - 100 * BA * bends + 200 * math.pi * (bends + 1) - 8 * math.pi)
    S.call("flatten", {"flat": True})
    _check_hole((110 + BA, 25, 1), 13000 + 100 * BA - 8 * math.pi)


@pytest.mark.parametrize("kind", KINDS)
def test_a_later_bend_carries_the_base_panel_on_its_moving_side(kind):
    base = _bracket()["reference"]
    _bend_at_50(base, kind, move_origin=True)
    _hole(base, [10, 25])
    bends = 2 if "jog" in kind else 1
    centre = (22 + BA, 25, 29 - BA) if "jog" in kind else (46 + BA / 2, 25, 45 - BA / 2)
    _check_hole(centre, 10000 - 100 * BA * bends + 200 * math.pi * bends - 8 * math.pi)
    S.call("flatten", {"flat": True})
    _check_hole((10, 25, 1), 10000 - 8 * math.pi)


def test_a_second_return_on_a_moved_flange():
    args = _bracket()
    bend = S.call("edge_flange", args)["feature"]
    _bend_at_50(args["reference"], "sketched_bend", move_origin=False)
    sketch = S.call("create_sketch")["sketch"]
    S.call("sketch_rectangle", {"sketch": sketch, "corner1": [-25, 0], "corner2": [25, 10]})
    second = S.call("edge_flange", {"sketch": sketch, "reference": bend, "flip": True,
                                    "bend_line": [[-25, 30], [25, 30]]})["feature"]
    _hole(second, [0, 5])
    # Before the base bend the hole is at (113, 25, 39); the bend takes (x, z) to (55 - BA/2 - z, x - 45 - BA/2).
    _check_hole((16 - BA / 2, 25, 68 - BA / 2), 14000 - 100 * BA + 600 * math.pi - 8 * math.pi)
    S.call("flatten", {"flat": True})
    _check_hole((135 + 2 * BA, 25, 1), 14000 + 200 * BA - 8 * math.pi)


def test_an_angle_given_as_text_still_exports_its_note(tmp_path):
    bend = S.call("edge_flange", _bracket())["feature"]
    S.call("edit_feature", {"name": bend, "params": {"angle": "90"}})
    assert S.call("sheet_metal_info")["bends"][0]["angle"] == pytest.approx(90)
    notes = S.call("export_flat_pattern_dxf", {"path": str(tmp_path / "flat.dxf")})["notes"]
    assert notes[0]["text"] == "UP 90° R3"


@pytest.mark.parametrize("key, value", [("sketch", 5), ("sketch", ["a"]), ("sketch", {"a": 1}), ("path", [1]),
                                        ("profile", [1]), ("boundary", {"a": 1}), ("profiles", None),
                                        ("profiles", 3), ("profiles", [["a"]]), ("absorbs", 5),
                                        ("absorbs", [{"a": 1}])])
def test_a_damaged_file_shows_the_feature_instead_of_failing(key, value):
    S.call("edge_flange", _bracket())
    feat = S.APP.doc.features[-1]
    feat["params"][key] = value
    S.APP.doc.rebuild()
    row = next(f for f in S.APP.doc.summary()["features"] if f["name"] == feat["name"])
    assert row["status"] == ("error" if key == "sketch" else "ok")


@pytest.mark.parametrize("ftype", sorted(CONSUMES_SKETCH) + ["fillet"])
def test_consumed_sketches_takes_only_names_from_any_feature(ftype):
    params = {"sketch": 5, "path": ["a"], "profile": {"a": 1}, "profile_sketch": [2], "boundary": True,
              "profiles": None, "absorbs": 7}
    assert consumed_sketches({"type": ftype, "params": params}) == []
    assert consumed_sketches({"type": ftype, "params": {"absorbs": ["Sketch1", None, ["x"]]}}) == ["Sketch1"]


def test_messages_for_the_two_forms():
    args = _bracket()
    S.call("edge_flange", args)
    edge = next(e["id"] for e in S.call("get_topology")["edges"] if e["type"].lower() == "line")
    with pytest.raises(S.CommandError, match="k_factor is only for a sketched flange"):
        S.call("edge_flange", {"edge": edge, "length": 10, "k_factor": 0.4})
    feat = S.APP.doc.features[-1]
    for line, reason in [([[100, 50]], "two endpoints"), ([1, 2], "two endpoints"),
                         ([["a", 0], [0, 1]], "two endpoints"), ([[100, 50, 0], [100, 0, 0]], "two endpoints")]:
        with pytest.raises(S.CommandError, match=reason):
            S.call("edit_feature", {"name": feat["name"], "params": {"bend_line": line}})


def test_adding_a_bend_line_to_an_edge_flange_says_what_is_missing():
    _bracket()
    for edge in S.call("get_topology")["edges"]:
        try:
            name = S.call("edge_flange", {"edge": edge["id"], "length": 10})["feature"]
            break
        except S.CommandError:
            continue
    with pytest.raises(S.CommandError, match="a sketch, a reference flange and a bend_line"):
        S.call("edit_feature", {"name": name, "params": {"bend_line": [[100, 50], [100, 0]]}})


def _off_origin(x0):
    """The bracket's 100 x 50 x 2 base drawn from x = x0, so the sketch origin is not on the sheet."""
    S.call("new_part", {"name": "Offset"})
    base = S.call("create_sketch")["sketch"]
    S.call("sketch_rectangle", {"sketch": base, "corner1": [x0, 0], "corner2": [x0 + 100, 50]})
    return S.call("base_flange", {"sketch": base, "thickness": 2, "bend_radius": 3, "k_factor": 0.25})["feature"]


def _flange(base, form, x, outwards):
    """A 30 mm return, 90 degrees up, on the base's end at x. `outwards` is +1 on the far end, -1 on the near one."""
    if form == "edge":
        edge = next(e["id"] for e in S.call("get_topology")["edges"]
                    if e["type"].lower() == "line" and e["point"] == pytest.approx([x, 25, 2], abs=1e-6))
        return S.call("edge_flange", {"edge": edge, "length": 30})["feature"]
    sketch = S.call("create_sketch")["sketch"]
    S.call("sketch_rectangle", {"sketch": sketch, "corner1": [-25, 0], "corner2": [25, 30]})
    line = [[x, 50], [x, 0]] if outwards > 0 else [[x, 0], [x, 50]]
    return S.call("edge_flange", {"sketch": sketch, "reference": base, "bend_line": line})["feature"]


def _refold(bend):
    S.call("unfold", {"bends": [bend]})
    S.call("fold", {"bends": [bend]})


@pytest.mark.parametrize("form", ["sketched", "edge"])
@pytest.mark.parametrize("x, outwards", [(200, 1), (100, -1)])
def test_folding_a_return_leaves_an_off_origin_base_panel_in_place(form, x, outwards):
    base = _off_origin(100)
    _refold(_flange(base, form, x, outwards))
    assert tuple(S.APP.doc.ctx.panels[base].origin) == pytest.approx((0, 0, 2))
    _hole(base, [150, 25])
    # Base 100 x 50 x 2, a 30 x 50 x 2 leg, one formed quarter bend (200 pi) and the hole.
    _check_hole((150, 25, 1), 13000 + 200 * math.pi - 8 * math.pi)
    S.call("flatten", {"flat": True})
    _check_hole((150, 25, 1), 13000 + 100 * BA - 8 * math.pi)


@pytest.mark.parametrize("form", ["sketched", "edge"])
def test_a_second_return_on_the_far_end_of_an_off_origin_base(form):
    base = _off_origin(10)
    _refold(_flange(base, form, 10, -1))
    _flange(base, form, 110, 1)
    assert S.APP.doc.body.is_valid
    assert S.APP.doc.body.volume == pytest.approx(16000 + 400 * math.pi, rel=1e-6)


@pytest.mark.parametrize("form", ["sketched", "edge"])
@pytest.mark.parametrize("move_near_side", [True, False])
def test_a_later_bend_on_an_off_origin_base(form, move_near_side):
    base = _off_origin(100)
    _refold(_flange(base, form, 200, 1))
    sketch = S.call("create_sketch", {"plane": base})["sketch"]
    ends = [[150, 60], [150, -10]] if move_near_side else [[150, -10], [150, 60]]
    S.call("sketch_line", {"sketch": sketch, "start": ends[0], "end": ends[1]})
    S.call("sketched_bend", {"sketch": sketch})
    _hole(base, [120, 25])
    # Moving the near side mirrors the bend at x = 50 above, 100 further on; else the hole's side stays put.
    centre = (146 + BA / 2, 25, 35 - BA / 2) if move_near_side else (120, 25, 1)
    _check_hole(centre, 13000 - 100 * BA + 400 * math.pi - 8 * math.pi)
    S.call("flatten", {"flat": True})
    _check_hole((120, 25, 1), 13000 + 100 * BA - 8 * math.pi)


def test_the_summary_gives_a_moved_sketch_its_new_plane():
    args = _bracket()
    bend = S.call("edge_flange", args)["feature"]
    sketch = S.call("create_sketch", {"plane": bend})["sketch"]
    _bend_at_50(args["reference"], "sketched_bend", move_origin=False)
    # The panel's origin (103, 25, 5) after the bend about (50 - BA / 2, z = 5): (50 - BA / 2, 25, 58 - BA / 2).
    # The panel faced -X before the bend, which turns -X to -Z.
    state = S.call("get_feature", {"name": sketch})["state"]
    assert state["plane_origin"] == pytest.approx([50 - BA / 2, 25, 58 - BA / 2])
    assert state["plane_z"] == pytest.approx([0, 0, -1], abs=1e-9)


STANDARD_NAMES = ["Front", "Top", "Right", "Top Plane"]


@pytest.mark.parametrize("name", STANDARD_NAMES)
@pytest.mark.parametrize("which", ["base", "flange"])
def test_a_flange_cannot_take_a_standard_plane_name(name, which):
    args = _bracket()
    bend = S.call("edge_flange", args)["feature"]
    old = args["reference"] if which == "base" else bend
    _hole(old, [50, 25] if which == "base" else [0, 10])
    before = _holes()
    with pytest.raises(S.CommandError, match="standard plane"):
        S.call("rename_feature", {"name": old, "new_name": name})
    assert S.APP.doc.find(old)["name"] == old and _holes() == before


@pytest.mark.parametrize("name", STANDARD_NAMES)
def test_renaming_an_old_flange_away_from_a_standard_name_keeps_the_plane_references(name):
    """A part saved before the names were refused: its base flange carries a standard plane's name."""
    args = _bracket()
    bend = S.call("edge_flange", args)["feature"]
    S.APP.doc.find(args["reference"])["name"] = name
    S.APP.doc.find(bend)["params"]["reference"] = name
    S.APP.doc.rebuild()
    S.call("add_folder", {"name": "Sheet metal", "features": [name, bend]})
    plane = name.removesuffix(" Plane")
    sketch = S.call("create_sketch", {"plane": name})["sketch"]
    offset = S.call("reference_plane", {"reference": name, "offset": 5})["feature"]
    normal = tuple(S.APP.doc.ctx.sketches[sketch][1].z_dir)

    S.call("rename_feature", {"name": name, "new_name": "Sheet"})

    doc = S.APP.doc
    assert not doc.summary()["errors"]
    assert doc.find(sketch)["params"]["plane"] == name and doc.find(offset)["params"]["reference"] == name
    assert tuple(doc.ctx.sketches[sketch][1].z_dir) == pytest.approx(normal)
    assert tuple(doc.ctx.planes[offset].origin) == pytest.approx(tuple(5 * v for v in STD_PLANES[plane].z_dir))
    assert doc.find(bend)["params"]["reference"] == "Sheet" and doc.folders[0]["features"] == ["Sheet", bend]


def test_renaming_a_reference_plane_named_top_still_takes_its_sketches_along():
    S.call("new_part", {"name": "Planes"})
    plane = S.call("reference_plane", {"reference": "Front", "offset": 7})["feature"]
    S.call("rename_feature", {"name": plane, "new_name": "Top"})
    sketch = S.call("create_sketch", {"plane": "Top"})["sketch"]
    S.call("rename_feature", {"name": "Top", "new_name": "Raised"})
    assert S.APP.doc.find(sketch)["params"]["plane"] == "Raised"
    assert S.APP.doc.ctx.sketches[sketch][1].origin.Z == pytest.approx(7)


def test_a_clash_renamed_in_a_shared_document_keeps_the_plane_references():
    features = [{"id": "c.1", "name": "Top", "type": "base_flange", "params": {"sketch": "Sketch1"}},
                {"id": "c.2", "name": "Sketch2", "type": "sketch", "params": {"plane": "Top"}},
                {"id": "c.3", "name": "Draft1", "type": "draft", "params": {"neutral": "Top"}},
                {"id": "c.4", "name": "Edge-Flange1", "type": "edge_flange", "params": {"reference": "Top"}}]
    live = {"features": [{"id": "other.1", "name": "Top", "type": "extrude", "params": {}}]}
    mine = SimpleNamespace(engine=SimpleNamespace(client_id="c"))
    renamed = DocClient._renamed(mine, {"features": features}, "features", "Top", live)["features"]
    assert renamed[0]["name"] == "Top2"
    assert [f["params"] for f in renamed[1:]] == [{"plane": "Top"}, {"neutral": "Top"}, {"reference": "Top2"}]
