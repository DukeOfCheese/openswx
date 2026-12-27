"""The return of a generated bracket and a hole located from its outgoing tangent."""
import math

import pytest
from build123d import GeomType

from core_helpers import S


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
    S.call("rename_feature", {"name": args["reference"], "new_name": name})
    sketch = S.call("create_sketch", {"plane": name})["sketch"]
    plane = S.APP.doc.ctx.sketches[sketch][1]
    assert tuple(plane.z_dir) == pytest.approx(normal) and tuple(plane.origin) == pytest.approx((0, 0, 0))
