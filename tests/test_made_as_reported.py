"""What the shop makes from the numbers openswx gives: toolpaths, cut lists, bend lengths, fits, safety factors
and tolerances. Every expected value is worked out by hand from the geometry or the standard."""
import json
import math
import re
import shutil
import subprocess
from pathlib import Path

import numpy as np
import pytest
from build123d import Align, Box, Cylinder, Pos

from openswx import session as S
from openswx.manufacturing import cam

call = S.call
LOW = (Align.CENTER, Align.CENTER, Align.MIN)


def block(name, w, d, h):
    """A w x d x h block with one corner at the origin."""
    call("new_part", {"name": name})
    call("create_sketch", {"plane": "Front"})
    call("sketch_rectangle", {"sketch": "Sketch1", "corner1": [0, 0], "corner2": [w, d]})
    call("extrude", {"sketch": "Sketch1", "depth": h})


# --- CAM: the stock around the part is cut away

def removed(r):
    """Volume the simulated tools took out of the stock box (the raster holds the height left per cell)."""
    grid, _part, stock = r["_raster"]
    return float(-stock[np.isfinite(stock)].sum()) * grid.cell ** 2


@pytest.mark.parametrize("args", [
    {}, {"tool_diameter": 10}, {"tool_diameter": 16, "tolerance": 0.25}, {"stock_margin": 0.5, "tolerance": 0.25},
    {"stock_margin": 2.0}, {"leave": 1.0}, {"leave": 0.0}, {"setup": "-Z"}, {"setup": "+X"}, {"setup": "-X"},
    {"setup": "+Y"}, {"setup": "-Y"}])
def test_the_stock_around_a_block_is_cut_away(args, tmp_path):
    """Stock less block is what has to go: 62 x 42 x 21 - 60 x 40 x 20 = 6684 mm3 with the defaults."""
    block("Block", 60, 40, 20)
    out = call("cam_generate", args)
    r, m = S.APP.cam_result[2], args.get("stock_margin", 1.0)
    w, d, h = {"X": (20, 40, 60), "Y": (60, 20, 40), "Z": (60, 40, 20)}[args.get("setup", "+Z")[1]]
    want = (w + 2 * m) * (d + 2 * m) * (h + 1) - w * d * h
    assert removed(r) == pytest.approx(want, abs=2 * (w + d) * (h + 1) * r["cell"])  # a cell along the outline
    assert out["verification"]["material_left_mm3"] <= 2 * (w + d) * h * r["cell"]
    assert out["verification"]["gouge_mm"] == 0 and out["warnings"] == []

    # the program itself: the tool's edge stays off the block, and rapid moves across are above the stock
    call("cam_gcode", {"path": str(tmp_path / "block.nc")})
    pos, rad = {"X": 0.0, "Y": 0.0, "Z": 99.0}, r["tool_diameter"] / 2
    for line in (tmp_path / "block.nc").read_text().splitlines():
        words = dict(re.findall(r"([XYZ])(-?[\d.]+)", line)) if re.match(r"G(0|1|43) ", line) else {}
        if not words:
            continue
        new = {**pos, **{k: float(v) for k, v in words.items()}}
        if line.startswith("G0 ") and (new["X"], new["Y"]) != (pos["X"], pos["Y"]):
            assert min(pos["Z"], new["Z"]) > 0  # (z = 0 is the top of the stock)
        if line.startswith("G1 ") and new["Z"] < -1 - 1e-6:
            for t in np.linspace(0, 1, 9):
                x, y = (pos[a] + (new[a] - pos[a]) * t for a in "XY")
                gap = math.hypot(max(m - x, 0, x - m - w), max(m - y, 0, y - m - d))
                assert gap >= rad - 1e-3, line  # (the program has three decimals)
        pos = new


def test_cam_says_how_much_the_tool_cannot_reach():
    """A 6 mm tool leaves (1 - pi/4) r2 = 1.931 mm2 in each corner of a pocket, and cannot enter a 4 mm slot."""
    base = Box(60, 40, 10, align=LOW)
    r = cam.generate(base - Pos(0, 0, 4) * Box(30, 20, 6, align=LOW))
    corners = 4 * (1 - math.pi / 4) * 9 * 6
    assert len(r["warnings"]) == 1 and "does not fit" in r["warnings"][0]
    assert float(r["warnings"][0].split()[0]) == pytest.approx(corners, abs=4 * 6 * 6 * r["cell"] / 2)
    r = cam.generate(base - Pos(0, 0, 4) * Box(30, 4, 6, align=LOW))
    assert float(r["warnings"][0].split()[0]) == pytest.approx(30 * 4 * 6, rel=0.02)
    # a boss: nothing the tool cannot reach, whatever the tool
    boss = base + Pos(0, 0, 10) * Cylinder(8, 8, align=LOW)
    for d in (3, 6, 20):
        r = cam.generate(boss, tool_diameter=d, tolerance=0.2)
        want = 62 * 42 * 19 - 60 * 40 * 10 - math.pi * 64 * 8
        assert r["warnings"] == [] and removed(r) == pytest.approx(want, abs=(200 * 11 + 2 * math.pi * 8 * 8) * 0.2)


def test_cam_warns_of_overhangs_and_of_steps_on_slopes():
    base = Box(60, 40, 10, align=LOW)
    from build123d import Rot
    r = cam.generate(base - Pos(0, 0, 5) * Rot(90, 0, 0) * Cylinder(2, 60))  # a cross hole, seen from above
    assert len(r["warnings"]) == 1 and "another setup" in r["warnings"][0]
    assert float(r["warnings"][0].split()[0]) == pytest.approx(math.pi * 4 * 40, rel=0.02)

    # a 5 to 20 mm high wedge: the 3 mm levels leave steps of 1.5 mm on average, less what the bottom 0 to 1 do
    from build123d import Polyline, extrude, make_face, Location
    side = make_face(Polyline((0, 0), (60, 0), (60, 5), (0, 20), (0, 0))).moved(Location((0, 0, 0), (90, 0, 0)))
    r = cam.generate(extrude(side, amount=40, dir=(0, 1, 0)))
    # levels -3, -6 ... -15 over a surface from -1 to -16: one 2 mm step, four of 3 mm, one of 1 mm, slope 1 in 4
    steps = ((3 ** 2 - 1 ** 2) + 4 * 3 ** 2 + 1 ** 2) / 2 * 4 * 40
    assert len(r["warnings"]) == 1 and "sloped" in r["warnings"][0]
    assert float(r["warnings"][0].split()[0]) == pytest.approx(steps, rel=0.03)
    cam.finish_3d(r, 6, "ball", stepover=0.6)
    # nothing is left to say about the slope; the ball goes over the edge of the upright end, which is warned
    # of whether or not the wall's place on the raster makes it cut in (here it does not)
    assert len(r["warnings"]) == 1 and "can cut up to" in r["warnings"][0] and "is left" not in r["warnings"][0]
    assert r["verification"]["material_left_mm3"] < 0.02 * steps


def test_cam_cuts_a_floor_just_above_a_level():
    """A floor 0.02 mm above a 3 mm level was skipped by the finishing, which left the roughing allowance on it."""
    part = Box(60, 40, 10, align=LOW) + Pos(-15, 0, 10) * Box(30, 40, 1.98, align=LOW)
    r = cam.generate(part)
    assert -2.98 in r["levels"] and r["verification"]["max_left_mm"] == 0


def test_cam_drills_only_what_it_can_reach():
    """A counterbore on the far side is not drilled through the part, and the web between two holes stays."""
    base = Box(60, 40, 10, align=LOW)
    cbore = base - Pos(0, 0, -1) * Cylinder(1.5, 40, align=LOW) - Pos(0, 0, 5) * Cylinder(2.5, 40, align=LOW)
    r = cam.generate(cbore, setup="-Z")
    assert [h["diameter"] for h in r["holes"]] == [3.0] and r["verification"]["gouge_mm"] == 0
    web = base - Pos(0, 0, 7) * Cylinder(2.5, 10, align=LOW) - Pos(0, 0, -1) * Cylinder(2.5, 4, align=LOW)
    r = cam.generate(web)
    assert r["holes"][0]["depth"] == pytest.approx(3) and r["verification"]["gouge_mm"] == 0


def test_the_drill_comes_down_at_rapid_above_what_the_mill_left():
    """The 3 mm hole starts at the floor of a 5 mm square pocket the 6 mm tool cannot enter: R is above the part."""
    part = Box(60, 40, 10, align=LOW) - Pos(0, 0, 5) * Box(5, 5, 9, align=LOW) - Cylinder(1.5, 40)
    r = cam.generate(part)
    assert r["operations"][-1]["cycles"][0]["r"] == pytest.approx(-1 + 1)


def cuts(r, kind=None):
    """(from, to) of every cutting move in the mill's operations, or in those of one kind: stock coordinates."""
    out = []
    for op in r["operations"]:
        last = None
        for how, p in op.get("moves", []) if kind in (None, op["kind"]) else []:
            p = np.array(p, float)
            if how != "rapid" and last is not None:
                out.append((last, p))
            last = p
    return out


def along(moves, step=0.05):
    """Points no further apart than step on those moves."""
    return np.vstack([a + (b - a) * np.linspace(0, 1, max(2, math.ceil(np.linalg.norm(b - a) / step) + 1))[:, None]
                      for a, b in moves])


@pytest.mark.parametrize("diameter, tolerance", [(3, 0.2), (6, 0.25), (10, 0.3)])
def test_the_finishing_pass_does_not_nick_a_round_boss(diameter, tolerance):
    """The raster's outline ran inside the true circle in places: a 3 mm tool cut 0.03 mm into an 8 mm radius."""
    boss = Box(60, 40, 10, align=LOW) + Pos(0, 0, 10) * Cylinder(8, 8, align=LOW)
    r = cam.generate(boss, tool_diameter=diameter, tolerance=tolerance)
    q = along(cuts(r))
    q = q[(q[:, 2] < -1.01) & (q[:, 2] > -8.99)]  # beside the boss: its top is at -1, the plate's at -9
    assert len(q) and np.hypot(q[:, 0] - 31, q[:, 1] - 21).min() >= 8 + diameter / 2 - 1e-3
    assert r["warnings"] == []


@pytest.mark.parametrize("diameter", [4, 6])
def test_the_levels_on_a_dome_stay_outside_it(diameter):
    """At a depth h under the top of a 16 mm sphere it is sqrt(2 16 h - h^2) wide: the tool's edge stays outside that.
    The mesh of a curved face lies inside the face, by up to 0.07 mm here."""
    from build123d import Sphere
    r = cam.generate(Box(60, 40, 6, align=LOW) + (Sphere(16) & Box(60, 40, 40, align=LOW)), tool_diameter=diameter)
    q = along(cuts(r))
    q = q[(q[:, 2] < -1.01) & (q[:, 2] > -10.99)]  # (the plate's top is 10 mm under the dome's)
    h = -1 - q[:, 2]
    assert len(q) and (np.hypot(q[:, 0] - 31, q[:, 1] - 21) - np.sqrt(32 * h - h ** 2)).min() >= diameter / 2 - 1e-3


@pytest.mark.parametrize("at", [0.0, 0.05, 0.1, 0.13])  # against the raster: on a cell's centre, or between two
def test_a_wall_thinner_than_the_raster_stays(at):
    """A 0.15 mm wall between two 8 mm deep pockets (cells of 0.2 mm) was milled away when no cell centre fell on it."""
    part = (Box(60, 40, 12, align=LOW) - Pos((at - 28) / 2, 0, 4) * Box(28 + at, 30, 8, align=LOW)
            - Pos((at + 28.15) / 2, 0, 4) * Box(27.85 - at, 30, 8, align=LOW))
    assert part.volume == pytest.approx(60 * 40 * 12 - (56 - 0.15) * 30 * 8)

    def beside(moves):  # (how far the tool's axis is from the wall, z), below the wall's top at z = -1
        q = along(moves)
        q = q[(q[:, 2] < -1.001) & (np.abs(q[:, 1] - 21) < 11.9)]
        return np.maximum(np.maximum(at + 31 - q[:, 0], q[:, 0] - at - 31.15), 0), q[:, 2]
    r = cam.generate(part)
    assert r["cell"] > 0.15 and beside(cuts(r))[0].min() >= 3 - 1e-3
    for tool in ("flat", "ball"):
        cam.finish_3d(r, 6, tool)
        away, z = beside(cuts(r, "finish3d"))
        over = away < 1.5
        top = -1.0 if tool == "flat" else -1 - 3 + np.sqrt(9 - away[over] ** 2)
        assert np.all(z[over] >= top - 1.0)  # (a raster surface: steep faces are followed to about a cell across)


def test_the_warning_after_a_3d_finish_names_what_is_left_to_do():
    """It recommended the finish that had just been done, and gave the roughing tool's diameter."""
    from build123d import Sphere
    dome = Box(60, 40, 6, align=LOW) + (Sphere(16) & Box(60, 40, 40, align=LOW))
    r = cam.generate(dome)
    assert len(r["warnings"]) == 1 and "cam_finish_3d" in r["warnings"][0]
    cam.finish_3d(r, 6, "flat", stepover=3)  # steps on the slope
    assert len(r["warnings"]) == 1 and "after the 3D finish" in r["warnings"][0]
    assert "cam_finish_3d" not in r["warnings"][0] and "smaller stepover" in r["warnings"][0]

    pocket = Box(60, 40, 10, align=LOW) - Pos(0, 0, 4) * Box(30, 20, 6, align=LOW)
    r = cam.generate(pocket)
    assert "the 6 mm flat end mill does not fit" in r["warnings"][0]
    cam.finish_3d(r, 3, "flat")
    assert "the 3 mm flat end mill does not fit" in r["warnings"][0]


@pytest.mark.parametrize("tool, direction, tolerance", [("ball", "x", 0.2), ("ball", "y", 0.2), ("flat", "x", 0.2), ("flat", "x", 0.1)])
def test_the_3d_finish_says_how_far_it_can_cut_into_a_wall(tool, direction, tolerance):
    """The path crosses a wall on the raster and cut 0.31 mm into this one, under a text that said it could not. How deep
    the tool's side is in the wall follows from the block's own flat sides, along the path."""
    x0, x1, y0, y1 = 21.137, 41.137, 12.579, 29.879  # the block on the plate; its top is at -1, the plate's at -13
    part = Box(50, 50, 8, align=LOW) + Pos((x0 + x1) / 2 - 26, (y0 + y1) / 2 - 26, 8) * Box(x1 - x0, y1 - y0, 12, align=LOW)
    r = cam.generate(part, tolerance=tolerance)
    assert not [w for w in r["warnings"] if "can cut up to" in w]
    cam.finish_3d(r, 6, tool, direction=direction)
    q = along(cuts(r, "finish3d"))
    away = np.hypot(np.maximum(np.maximum(x0 - q[:, 0], q[:, 0] - x1), 0), np.maximum(np.maximum(y0 - q[:, 1], q[:, 1] - y1), 0))
    under = -1 - q[:, 2]  # the block's top over the tool's tip: a ball is its full width from 3 mm up
    wide = np.full(len(q), 3.0) if tool == "flat" else np.sqrt(9 - (3 - np.clip(under, 0, 3)) ** 2)
    into = np.where((under > 1e-6) & (away > 0), wide - away, 0.0).max()
    (said,) = [float(re.search(r"up to ([\d.]+) mm", w).group(1)) for w in r["warnings"] if "can cut up to" in w]
    assert 0.5 * tolerance < into <= said == pytest.approx(2 * tolerance)


def test_the_3d_finish_of_a_gentle_slope_has_no_warning_about_walls():
    """A cone at 45 degrees on a plate: nothing steep."""
    from build123d import Cone
    r = cam.generate(Box(50, 50, 8, align=LOW) + Pos(0, 0, 8) * Cone(14, 4, 10, align=LOW))
    cam.finish_3d(r, 6, "ball")
    assert not [w for w in r["warnings"] if "can cut up to" in w]


def test_roughing_reaches_round_the_part_with_the_stock_it_leaves():
    """3 mm of stock around the block and 2 to leave: the 6 mm tool's centre goes 5 mm from the block, 2 mm outside
    the stock, all the way round and down to the last level."""
    r = cam.generate(Box(60, 40, 10, align=LOW), leave=2.0, stock_margin=3.0)
    q = along(cuts(r, "rough"))
    q = q[q[:, 2] <= min(r["levels"]) + 1e-6]
    assert q[:, :2].min(axis=0) == pytest.approx([-2, -2], abs=1.1) and (q[:, :2].min(axis=0) <= -2).all()
    assert q[:, :2].max(axis=0) == pytest.approx([68, 48], abs=1.1) and (q[:, :2].max(axis=0) >= 48).all()
    gap = np.hypot(np.maximum(np.maximum(3 - q[:, 0], q[:, 0] - 63), 0), np.maximum(np.maximum(3 - q[:, 1], q[:, 1] - 43), 0))
    assert gap.min() >= 5 - 1e-3


def test_a_ring_around_a_pin_as_high_as_the_part_is_not_drilled():
    """The pin fills the hole's axis right up to its top: a drill there would go through the pin."""
    ring = Box(60, 40, 12, align=LOW) - Pos(0, 0, 6) * Cylinder(8, 20, align=LOW) + Cylinder(3, 12, align=LOW)
    r = cam.generate(ring)
    assert r["holes"] == [] and r["verification"]["gouge_mm"] == 0


def test_the_wall_is_finished_in_one_pass_a_level():
    """Round a 60 x 40 block the 6 mm tool's centre goes 2 (60 + 40) + 2 pi 3 = 218.8 mm; it went round twice."""
    r = cam.generate(Box(60, 40, 20, align=LOW))
    for z in (-6.0, -12.0, -21.0):
        way = sum(np.linalg.norm(b[:2] - a[:2]) for a, b in cuts(r, "finish") if a[2] == b[2] == z)
        assert way == pytest.approx(200 + 6 * math.pi, abs=1)
    assert r["verification"]["material_left_mm3"] == 0


# --- weldment cut list: the bar to order, not the sketch line

def frame(points, closed=True, **member):
    """A structural member (20 mm square tube unless told otherwise) along a run of lines."""
    call("new_part", {"name": "Frame"})
    sk = call("create_sketch", {"plane": "Front"})["sketch"]
    for a, b in zip(points, points[1:] + points[:1] if closed else points[1:]):
        call("sketch_line", {"sketch": sk, "start": a, "end": b})
    return call("structural_member", {"sketch": sk, "width": 20, "thickness": 2, **member})["feature"]


def cut_list():
    return [(i["length"], i["qty"], i["end_angles"]) for i in call("weldment_cut_list", {})["items"]]


def test_the_cut_list_gives_the_length_to_order(tmp_path):
    rect = [[0, 0], [200, 0], [200, 100], [0, 100]]
    for profile in ("square_tube", "pipe", "solid_bar", "angle"):  # 10 mm more at each end, out to the corner
        frame(rect, profile=profile, height=20)
        assert cut_list() == [(pytest.approx(120, abs=1e-3), 2, [45, 45]), (pytest.approx(220, abs=1e-3), 2, [45, 45])]
    path = str(tmp_path / "frame.oswprt")
    call("save_part", {"path": path})
    call("close_document", {"name": "Frame"})
    call("open_part", {"path": path})
    assert [i[0] for i in cut_list()] == pytest.approx([120, 220], abs=1e-3)  # worked out again when a file opens

    frame(rect, corner="none")  # butted at the sketch points
    assert cut_list() == [(100, 2, [0, 0]), (200, 2, [0, 0])]
    frame(rect[:3], closed=False)  # two sides: one mitered corner, two square ends
    assert cut_list() == [(110, 1, [0, 45]), (210, 1, [0, 45])]
    # an equilateral triangle: half of 20 mm over tan 30 more at each end, cut 60 degrees from square
    h = 150 * math.sqrt(3)
    frame([[0, 0], [300, 0], [150, h]])
    (length, n, ends), = cut_list()
    assert n == 3 and ends == [60, 60] and length == pytest.approx(300 + 2 * 10 / math.tan(math.radians(30)), abs=1e-3)


def test_the_cut_list_of_trimmed_and_copied_members():
    """A bar cut in two by the bar it crosses is two pieces: (100 - 10) / 2 = 45 mm each, cut square."""
    def bar(a, b, width, profile="solid_bar", thickness=1):
        sk = call("create_sketch", {"plane": "Front"})["sketch"]
        call("sketch_line", {"sketch": sk, "start": a, "end": b})
        return call("structural_member", {"sketch": sk, "profile": profile, "width": width, "thickness": thickness,
                                          "merge": False})["feature"]
    call("new_part", {"name": "Cross"})
    bar([-50, 0], [50, 0], 10)
    S.APP.doc.edit_feature(bar([0, -50], [0, 50], 10), {"trim": True})
    assert cut_list() == [(45, 2, [0, 0]), (100, 1, [0, 0])]
    # a 10 mm pipe shaped to sit on a 40 mm round bar: its sides reach down to sqrt(20^2 - 5^2) from the axis
    call("new_part", {"name": "Cope"})
    bar([-50, 0], [50, 0], 40, "pipe", 0)
    S.APP.doc.edit_feature(bar([0, 0], [0, 80], 10, "pipe"), {"trim": True})
    assert cut_list() == [(pytest.approx(80 - math.sqrt(375), abs=1e-3), 1, [0, None]), (100, 1, [0, 0])]


def bar(a, b, trim=False, **kw):
    """A structural member along one line in the open part, not merged with what is there."""
    sk = call("create_sketch", {"plane": "Front"})["sketch"]
    call("sketch_line", {"sketch": sk, "start": a, "end": b})
    f = call("structural_member", {"sketch": sk, "merge": False, **{"width": 10, "thickness": 1, **kw}})["feature"]
    if trim:
        S.APP.doc.edit_feature(f, {"trim": True})
    return f


def bodies():
    return sorted(round(b.volume, 1) for b in S.APP.doc.body.solids())


HOLLOW = 40 ** 2 - 36 ** 2  # mm2 of the 40 x 40 x 2 tube the others run into; a 10 x 10 x 1 tube has 36


def test_the_stub_inside_a_hollow_member_is_cut_off_too():
    """A tube from the axis of a 40 mm tube outwards: 100 - 20 = 80 mm. The 18 mm left between the walls inside was
    a second piece in the model and in the list."""
    call("new_part", {"name": "Butt"})
    bar([-100, 0], [100, 0], profile="square_tube", width=40, thickness=2)
    bar([0, 0], [0, 100], trim=True)
    assert cut_list() == [(80, 1, [0, 0]), (200, 1, [0, 0])]
    assert bodies() == pytest.approx([36 * 80, HOLLOW * 200])

    call("new_part", {"name": "Through"})  # crossing it: one piece on each side
    bar([-100, 0], [100, 0], profile="square_tube", width=40, thickness=2)
    bar([0, -100], [0, 100], trim=True)
    assert cut_list() == [(80, 2, [0, 0]), (200, 1, [0, 0])]
    assert bodies() == pytest.approx([36 * 80, 36 * 80, HOLLOW * 200])

    call("new_part", {"name": "Pipes"})  # equal pipes: the saddle reaches back to the axis, so 100 mm
    bar([-100, 0], [100, 0], profile="pipe", width=40, thickness=2)
    bar([0, 0], [0, 100], profile="pipe", width=40, thickness=1, trim=True)
    assert cut_list() == [(100, 1, [0, None]), (200, 1, [0, 0])] and len(bodies()) == 2


def test_members_that_belong_inside_or_between_others_stay():
    call("new_part", {"name": "Posts"})  # a rail through two posts: outside, between and outside
    for x in (0, 200):
        bar([x, -100], [x, 100], profile="square_tube", width=40, thickness=2)
    bar([-100, 0], [300, 0], trim=True)
    assert cut_list() == [(80, 2, [0, 0]), (160, 1, [0, 0]), (200, 2, [0, 0])]

    call("new_part", {"name": "Telescope"})  # a tube along inside a wider one touches nothing: whole
    bar([0, 0], [200, 0], profile="square_tube", width=40, thickness=2)
    bar([50, 0], [300, 0], trim=True)
    assert cut_list() == [(250, 1, [0, 0]), (200, 1, [0, 0])]

    call("new_part", {"name": "Pinned"})  # the same with a 10 mm bar through both at x = 100: 45 mm inside stays
    bar([0, 0], [200, 0], profile="square_tube", width=40, thickness=2)
    bar([100, -30], [100, 30], profile="solid_bar", height=10)
    bar([50, 0], [300, 0], trim=True)
    assert cut_list() == [(60, 1, [0, 0]), (45, 1, [0, 0]), (195, 1, [0, 0]), (200, 1, [0, 0])]

    call("new_part", {"name": "Spreader"})  # a brace put across inside the tube, wall to wall: 36 mm
    bar([-100, 0], [100, 0], profile="square_tube", width=40, thickness=2)
    bar([0, -19], [0, 19], trim=True)
    assert cut_list() == [(36, 1, [0, 0]), (200, 1, [0, 0])]


@pytest.mark.parametrize("angle", [8, 20, 25, 40, 90, 150])
def test_a_sharp_corner_is_mitred_to_its_point(angle):
    """20 mm tubes meeting at an angle reach 10 / tan(angle / 2) past the sketch point, cut 90 - angle / 2 degrees from
    square. Below about 28 degrees they stopped at 40 mm. The miter takes off what it adds: A L each, A = 144 mm2."""
    t = math.radians(angle)
    frame([[400, 0], [0, 0], [400 * math.cos(t), 400 * math.sin(t)]], closed=False, merge=False)
    assert cut_list() == [(pytest.approx(400 + 10 / math.tan(t / 2), abs=1e-3), 2, [0, pytest.approx(90 - angle / 2, abs=0.01)])]
    assert S.APP.doc.body.volume == pytest.approx(2 * 144 * 400, rel=1e-6)


def test_a_corner_too_sharp_to_mitre_is_refused():
    t = math.radians(4)
    with pytest.raises(S.CommandError, match="meet at 4 degrees: too sharp for a miter"):
        frame([[400, 0], [0, 0], [400 * math.cos(t), 400 * math.sin(t)]], closed=False)


Z, C = ([[0, 0], [0, 100], [200, 100], [200, 200]], [[500, 0], [500, 100], [700, 100], [700, 0]])


def middles(**member):
    """[(quantity, turn)] of the 200 mm middle members of a Z-frame and a C-frame, which are cut 45 degrees at both
    ends: parallel cuts in the Z, long points on one side in the C."""
    call("new_part", {"name": "ZC"})
    for points in (Z, C):
        sk = call("create_sketch", {"plane": "Front"})["sketch"]
        for a, b in zip(points, points[1:]):
            call("sketch_line", {"sketch": sk, "start": a, "end": b})
        call("structural_member", {"sketch": sk, "merge": False, "width": 20, "thickness": 2, **member})
    return sorted((i["qty"], i["turn"]) for i in call("weldment_cut_list", {})["items"] if i["length"] == 220)


@pytest.mark.parametrize("member", [{}, {"profile": "pipe"}, {"profile": "solid_bar", "height": 20}])
def test_a_z_and_a_c_are_not_the_same_piece(member):
    """No way of turning a bar makes parallel cuts into opposed ones, whatever the profile."""
    assert middles(**member) == [(1, 0), (1, 180)]


def test_pieces_share_a_row_when_one_can_be_turned_into_the_other():
    """The two uprights of a Z-frame, and the four sides of a square frame, are the same piece turned over or about."""
    frame(Z, closed=False, merge=False)
    assert cut_list() == [(110, 2, [0, 45]), (220, 1, [45, 45])]
    frame([[0, 0], [200, 0], [200, 200], [0, 200]])
    assert cut_list() == [(220, 4, [45, 45])]


@pytest.mark.parametrize("profile, width, height, legs, rows", [
    ("square_tube", 20, 20, (200, 200), [(210, 4)]), ("pipe", 20, 20, (200, 200), [(210, 4)]),
    ("rect_tube", 40, 20, (210, 200), [(220, 2), (220, 2)])])
def test_a_miter_across_the_other_side_of_a_flat_profile_is_another_piece(profile, width, height, legs, rows):
    """Two right-angled corners, one lying flat and one standing. A square tube or a pipe turns a quarter from one to
    the other. A 40 x 20 tube is cut across its 20 mm side in one (10 mm more than the 210 mm line) and across its 40
    in the other (20 more than 200): the same length and angles, but not the same piece."""
    call("new_part", {"name": "Ls"})
    for y, L, (dy, dz) in ((0, legs[0], (1, 0)), (600, legs[1], (0, 1))):
        sk = call("create_3d_sketch", {"points": [[0, y, 0], [L, y, 0], [L, y + L * dy, L * dz]]})["sketch"]
        call("structural_member", {"sketch": sk, "merge": False, "profile": profile, "width": width, "height": height,
                                   "thickness": 2})
    assert cut_list() == [(length, n, [0, 45]) for length, n in rows]


# --- sheet metal: an edge flange's bend

def test_the_cut_list_dialog_shows_the_end_cuts():
    """A Z (parallel cuts) and a picture frame's side have the same length and angles: only the turn tells them apart."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not installed")
    web = Path(S.__file__).parent / "web" / "js"
    items = [{"end_angles": [45, 45], "turn": 180}, {"end_angles": [45, 45], "turn": 0}, {"end_angles": [0, 22.5], "turn": None},
             {"end_angles": [0, None], "turn": None}]
    code = f"import {{ cutEnds }} from {json.dumps((web / 'lib' / 'helpers.js').as_uri())}; console.log(JSON.stringify({json.dumps(items)}.map(cutEnds)))"
    r = subprocess.run([node, "--input-type=module", "-e", code], capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout) == ["Ends: 45° and 45°, turned 180°", "Ends: 45° and 45°, turned 0°", "Ends: square and 22.5°",
                                    "Ends: square and shaped to fit"]
    dialog = (web / "mixins" / "tree.js").read_text(encoding="utf-8").split("async cutList()")[1].split("rotateComponentDialog")[0]
    assert "cutEnds(i)" in dialog


@pytest.mark.parametrize("angle, radius, length, flip", [(90, 2, 30, False), (60, 3, 12.5, True)])
def test_the_bend_of_a_flange_on_a_short_edge(angle, radius, length, flip, tmp_path):
    """An L-shaped sheet, 2 mm thick, K 0.5: the flange stands on its 40 mm step, not on the full 60 mm side."""
    call("new_part", {"name": "Bracket"})
    sk = call("create_sketch", {"plane": "Front"})["sketch"]
    pts = [[0, 0], [100, 0], [100, 40], [80, 40], [80, 60], [0, 60]]
    for a, b in zip(pts, pts[1:] + pts[:1]):
        call("sketch_line", {"sketch": sk, "start": a, "end": b})
    call("base_flange", {"sketch": sk, "thickness": 2, "bend_radius": 2, "k_factor": 0.5})
    sheet = (100 * 60 - 20 * 20) * 2
    edge = next(e["id"] for e in call("get_topology", {})["edges"] if abs(e["length"] - 40) < 1e-6
                and e["point"][0] == pytest.approx(100) and e["point"][2] == pytest.approx(2))
    call("edge_flange", {"edge": edge, "length": length, "angle": angle, "bend_radius": radius, "flip": flip})
    phi = math.radians(angle)
    assert call("get_mass_properties", {})["volume"] == pytest.approx(
        sheet + 40 * 2 * (phi * (radius + 1) + length), rel=1e-6)
    (bend,) = call("sheet_metal_info", {})["bends"]
    allowance = phi * (radius + 0.5 * 2)
    assert (bend["length"], bend["angle"], bend["allowance"]) == (length, pytest.approx(angle), pytest.approx(allowance))
    flat = call("flatten", {})
    (bend,) = flat["bends"]
    assert math.dist(*bend["flat_line"]) == pytest.approx(40)
    assert [p[0] for p in bend["flat_line"]] == pytest.approx([100 + allowance / 2] * 2)
    assert flat["bounding_box"]["max"][0] == pytest.approx(100 + allowance + length, abs=1e-5)
    assert call("get_mass_properties", {})["volume"] == pytest.approx(sheet + 40 * 2 * (allowance + length), rel=1e-6)


# --- ISO 286 fits

def test_m6_holes_over_250_mm_follow_the_standards_special_case():
    """ISO 286-1 table 3: ES of M is -ei(m) + delta, but note 4 sets M6 over 250 up to 315 mm to -9, not -11.
    The neighbouring sizes and classes follow the rule (values from the table and its delta columns)."""
    def hole(size, cls):
        h = call("fit_calculator", {"size": size, "hole": cls, "shaft": "h6"})["hole"]
        return round(h["upper"] * 1000), round(h["lower"] * 1000)
    assert hole(250.1, "M6") == hole(300, "M6") == hole(315, "M6") == (-9, -9 - 32)
    assert hole(250, "M6") == (-17 + 9, -17 + 9 - 29)
    assert hole(315.1, "M6") == (-21 + 11, -21 + 11 - 36)
    assert hole(300, "M7") == (-20 + 20, -52) and hole(300, "M8") == (-20 + 29, 9 - 81)
    assert hole(300, "K6") == (-4 + 9, 5 - 32) and hole(300, "N6") == (-34 + 9, -25 - 32)
    assert hole(300, "P6") == (-56 + 9, -47 - 32)


# --- a study of several materials: each against its own yield strength

def pulled_bars(*bars):
    """Bars along x, side by side and apart: (name, material, width, force in N), 50 long and 10 deep, each held at
    one end and pulled at the other, so the stress in each is force / (10 x width)."""
    for name, material, width, _force in bars:
        call("new_part", {"name": name})
        sk = call("create_sketch", {"plane": "Right"})["sketch"]
        call("sketch_rectangle", {"sketch": sk, "corner1": [0, 0], "corner2": [width, 10]})
        call("extrude", {"sketch": sk, "depth": 50})
        call("set_material", {"name": material})
    call("new_assembly", {"name": "Rig"})
    for k, (name, *_rest) in enumerate(bars):
        call("insert_component", {"source": name, "position": [0, 40 * k, 0]})
    faces = [f for f in call("get_topology", {})["faces"] if f["type"] == "plane"]
    for name, _material, _width, force in bars:
        mine = [f for f in faces if f["id"].startswith(name)]
        call("simulation_add_fixture", {"face": next(f["id"] for f in mine if f["normal"][0] < -0.99)})
        call("simulation_add_force", {"face": next(f["id"] for f in mine if f["normal"][0] > 0.99), "force": [force, 0, 0]})


@pytest.mark.parametrize("mesh", ["tetrahedral", "voxel"])
def test_the_safety_factor_pairs_each_material_with_its_own_stress(mesh, tmp_path):
    """Steel at 40 MPa and aluminium at 10 MPa: the steel governs with its own yield strength over 40, not the
    aluminium's. (The clamped ends raise the peak a little over force / area, hence the tolerance.)"""
    from openswx.analysis import fea_tet
    if mesh == "tetrahedral" and not fea_tet.available():
        pytest.skip("needs the tetrahedral mesher")
    pulled_bars(("Steel", "AISI 1020", 5, 2000), ("Alu", "6061-T6 (SS)", 10, 1000))
    steel, alu = (S.APP.documents[n].material["yield_strength"] for n in ("Steel", "Alu"))
    assert steel / 40 < alu / 10 and alu < steel
    r = call("simulation_run", {"element_size": 2.5, "mesh": mesh})
    assert r["governing"]["component"].startswith("Steel") and r["yield_strength"] == steel
    assert r["governing"]["max_von_mises"] == pytest.approx(r["max_von_mises"])
    assert r["factor_of_safety"] == pytest.approx(steel / r["max_von_mises"])
    assert r["factor_of_safety"] == pytest.approx(steel / 40, rel=0.25)
    probes = call("simulation_probe", {"points": [[25, 2.5, 5], [25, 45, 5]]})["probes"]
    assert [p["component"].split("-")[0] for p in probes] == ["Steel", "Alu"]
    assert [p["factor_of_safety"] for p in probes] == pytest.approx([steel / 40, alu / 10], rel=0.03)
    path = tmp_path / "study.html"
    assert call("simulation_report", {"path": str(path)})["factor_of_safety"] == r["factor_of_safety"]
    text = path.read_text(encoding="utf-8")
    assert "set by Steel" in text and f"yield strength {alu:.4g} MPa" in text


def test_the_weaker_material_can_govern_below_the_highest_stress():
    """Steel at 40 MPa, aluminium at 35: the highest stress is in the steel, the lowest margin in the aluminium."""
    pulled_bars(("Steel", "AISI 1020", 5, 2000), ("Alu", "6061-T6 (SS)", 10, 3500))
    alu = S.APP.documents["Alu"].material["yield_strength"]
    r = call("simulation_run", {"element_size": 2.5, "mesh": "voxel"})
    assert r["governing"]["component"].startswith("Alu") and r["yield_strength"] == alu
    assert r["governing"]["max_von_mises"] < r["max_von_mises"]
    assert r["factor_of_safety"] == pytest.approx(alu / 35, rel=0.25)


def test_one_material_in_every_component_gives_the_plain_factor():
    pulled_bars(("One", "AISI 1020", 5, 2000), ("Two", "AISI 1020", 10, 1000))
    r = call("simulation_run", {"element_size": 2.5, "mesh": "voxel"})
    assert r["factor_of_safety"] == S.APP.documents["One"].material["yield_strength"] / r["max_von_mises"]


def two_bars(mesh, how, poisson=(0.0, 0.0), h=5.0, soft_first=True, force=6000.0):
    """Two 10 x 10 x 40 bars, 69 and 207 GPa, bonded end to end (pulled by `force`) or side by side (each pulled in
    proportion to its stiffness, so both stretch the same): the static result."""
    from build123d import Compound
    from openswx.analysis import fea, fea_tet
    if mesh == "tetrahedral" and not fea_tet.available():
        pytest.skip("needs the tetrahedral mesher")
    soft = Box(10, 10, 40, align=LOW)
    stiff = (Pos(0, 0, 40) if how == "end" else Pos(10, 0, 0)) * Box(10, 10, 40, align=LOW)
    regions, yields = [(soft, 1.0, 1.0, poisson[0]), (stiff, 3.0, 1.0, poisson[1])], [("Soft", 30.0), ("Stiff", 350.0)]
    if not soft_first:
        regions, yields = regions[::-1], yields[::-1]
    body = Compound([soft, stiff]) if mesh == "tetrahedral" else soft.fuse(stiff)

    def ends(z):
        return [f for f in body.faces() if abs(f.center().Z - z) < 1e-6 and abs(f.normal_at().Z) > 0.99]
    top = ends(80 if how == "end" else 40)
    share = [1.0] if len(top) == 1 else [0.25 if f.center().X < 5 else 0.75 for f in top]
    loads = [(f, (0, 0, force * k)) for f, k in zip(top, share)]
    solve = fea_tet.solve_static if mesh == "tetrahedral" else fea.solve_static
    return solve(body, {"elastic_modulus": 69000.0, "poisson": poisson[0], "yield_strength": 30.0}, ends(0), loads, h,
                 regions=regions, yields=yields)


@pytest.mark.parametrize("mesh", ["tetrahedral", "voxel"])
@pytest.mark.parametrize("soft_first", [True, False])
def test_two_materials_bonded_end_to_end(mesh, soft_first):
    """F / A = 60 MPa in both, and F L / A (1 / E1 + 1 / E2) long: exact in one dimension (no lateral strain)."""
    r = two_bars(mesh, "end", soft_first=soft_first)
    assert r["max_displacement"] == pytest.approx(60 * 40 * (1 / 69000 + 1 / 207000), rel=1e-6)
    assert r["max_von_mises"] == pytest.approx(60, rel=1e-6)
    assert r["factor_of_safety"] == pytest.approx(30 / 60, rel=1e-6) and r["governing"]["component"] == "Soft"


def test_the_stress_beside_a_joint_is_not_averaged_over_it():
    """Side by side the stresses are 6000 / 100 / 4 = 15 and 45 MPa. The mean of the two at the joint, 30, would put
    the soft bar's factor at 30 / 30 = 1 and not at 30 / 15 = 2."""
    r = two_bars("tetrahedral", "side")
    assert r["max_von_mises"] == pytest.approx(45, rel=1e-6)
    assert r["governing"]["component"] == "Soft" and r["governing"]["max_von_mises"] == pytest.approx(15, rel=1e-6)
    assert r["factor_of_safety"] == pytest.approx(2, rel=1e-6)


@pytest.mark.parametrize("first", [69000.0, 200000.0])
def test_a_round_bar_of_two_materials_in_the_voxel_mesh(first):
    """The cells cut by the round surface belong to the bar they are part of, also where their centre is outside it:
    they were all given the first material. F / A (L1 / E1 + L2 / E2), 3000 N on 5 mm radius, over the middle 60 mm."""
    from openswx.analysis import fea
    low = Cylinder(5, 40, align=LOW)
    high = Pos(0, 0, 40) * low
    second = 269000.0 - first
    body = low.fuse(high)
    ends = [next(f for f in body.faces() if abs(f.center().Z - z) < 1e-6 and abs(f.normal_at().Z) > 0.99) for z in (0, 80)]
    r = fea.solve_static(body, {"elastic_modulus": first, "poisson": 0.3, "yield_strength": 200.0}, [ends[0]],
                         [(ends[1], (0, 0, 3000))], 2.0, regions=[(low, 1.0), (high, second / first)])
    g = r["_grid"]
    P = g["sys"]["coords"]
    low_end, high_end = (np.average(g["U"][(abs(P[:, 2] - z) < 1e-6) & (np.hypot(P[:, 0], P[:, 1]) < 5), 2]) for z in (10, 70))
    assert high_end - low_end == pytest.approx(3000 / (math.pi * 25) * (30 / first + 30 / second), rel=0.015)


@pytest.mark.parametrize("mesh", ["tetrahedral", "voxel"])
def test_each_component_has_its_own_poisson_ratio(mesh):
    """Two bars apart under 60 MPa narrow by nu sigma / E over 10 mm: 0.1 and 0.4 were both taken as 0.1."""
    from build123d import Compound
    from openswx.analysis import fea, fea_tet
    if mesh == "tetrahedral" and not fea_tet.available():
        pytest.skip("needs the tetrahedral mesher")
    a = Box(10, 10, 60, align=LOW)
    b = Pos(30, 0, 0) * a
    body = Compound([a, b])

    def ends(z):
        return [f for f in body.faces() if abs(f.center().Z - z) < 1e-6 and abs(f.normal_at().Z) > 0.99]
    solve = fea_tet.solve_static if mesh == "tetrahedral" else fea.solve_static
    r = solve(body, {"elastic_modulus": 70000.0, "poisson": 0.1, "yield_strength": 200.0}, ends(0),
              [(f, (0, 0, 6000)) for f in ends(60)], 5.0, regions=[(a, 1.0, 1.0, 0.1), (b, 2.0, 1.0, 0.4)],
              yields=[("A", 200.0), ("B", 200.0)])
    g = r["_grid"]
    P = g["coords"] if mesh == "tetrahedral" else g["sys"]["coords"]
    for x, nu, E in ((0, 0.1, 70000), (30, 0.4, 140000)):
        half = [np.average(g["U"][(abs(P[:, 0] - x - side) < 1e-6) & (abs(P[:, 2] - 30) < 6), 0]) for side in (-5, 5)]
        assert half[0] - half[1] == pytest.approx(nu * 60 / E * 10, rel=0.01)


def test_fatigue_uses_each_components_own_material():
    """Steel and aluminium at 300 and 150 MPa, fully reversed. S = a N^b through 0.9 Su at 1000 cycles and the endurance
    limit: 0.5 Su at 1e6 for steel, 0.35 Su at 5e8 for aluminium. It took the assembly's material, which has none."""
    pulled_bars(("Steel", "AISI 1020", 5, 15000), ("Alu", "6061-T6 (SS)", 10, 15000))
    r = call("simulation_run", {"element_size": 2.5, "mesh": "voxel"})
    peaks = {name.split("-")[0]: float(vm.max()) for name, _at, vm in S.APP.sim_result[1]["_materials_at"]}
    assert max(peaks.values()) == pytest.approx(r["max_von_mises"])
    assert [peaks["Steel"], peaks["Alu"]] == pytest.approx([300, 150], rel=0.25)  # (raised at the clamped ends)

    def life(su, limit, end, stress):
        b = -math.log10(0.9 * su / (limit * su)) / math.log10(end / 1e3)
        return min((stress / (0.9 * su / 1e3 ** b)) ** (1 / b), math.inf) if stress > limit * su else math.inf
    su = {n: S.APP.documents[n].material["tensile_strength"] for n in ("Steel", "Alu")}
    want = {"Steel": life(su["Steel"], 0.5, 1e6, peaks["Steel"]), "Alu": life(su["Alu"], 0.35, 5e8, peaks["Alu"])}
    worst = min(want, key=want.get)
    f = call("fatigue_run", {"cycles": 1e5})
    assert f["governing"].startswith(worst) and f["min_life_cycles"] == pytest.approx(want[worst], rel=1e-9)
    assert f["damage"] == pytest.approx(1e5 / want[worst], rel=1e-9)
    assert min(min(v) for v in call("fatigue_results", {})["log_life"].values()) == pytest.approx(math.log10(want[worst]), abs=0.01)

    S.APP.documents["Steel"].material["tensile_strength"] = None  # not known: said, and the other is judged
    call("simulation_run", {"element_size": 2.5, "mesh": "voxel"})
    f = call("fatigue_run", {"cycles": 1e5})
    assert f["governing"].startswith("Alu") and f["min_life_cycles"] == pytest.approx(want["Alu"], rel=1e-9)
    assert [n.split("-")[0] for n in f["components_without_tensile_strength"]] == ["Steel"]


def stacked(mesh, force, connector="contact", kn=1e5, h=5.0, top_held=False):
    """A 10 mm wide block 20 high standing on a 20 mm cube that is held below, pushed at its top (top_held: at its
    side, and its top is held)."""
    from build123d import Compound
    from openswx.analysis import fea, fea_tet
    if mesh == "tetrahedral" and not fea_tet.available():
        pytest.skip("needs the tetrahedral mesher")
    low, high = Box(20, 20, 20, align=LOW), Pos(0, 0, 20) * Box(10, 10, 20, align=LOW)

    def end(sol, sgn):
        return max(sol.faces(), key=lambda f: sgn * f.center().Z)
    con = {"a": end(low, 1), "b": end(high, -1), "axis": [0, 0, 1]}
    con |= {"contact": True} if connector == "contact" else {"kn": kn, "kt": kn}
    solve = fea_tet.solve_static if mesh == "tetrahedral" else fea.solve_static
    return solve(Compound([low, high]), {"elastic_modulus": 200000.0, "poisson": 0.29, "yield_strength": 350.0},
                 [end(low, -1), *([end(high, 1)] if top_held else [])],
                 [(max(high.faces(), key=lambda f: f.center().X) if top_held else end(high, 1), force)], h, connectors=[con])


@pytest.mark.parametrize("mesh", ["tetrahedral", "voxel"])
def test_a_block_only_pushed_on_by_contact_is_held_when_the_load_presses_it_down(mesh):
    """The voxel mesh joined the lower block to itself where the two touch, and gave 1e10 mm for the upper one."""
    r = stacked(mesh, (0, 0, -1000))
    assert r["reaction"] == pytest.approx([0, 0, 1000], abs=1e-3) and r["contact_pairs_closed"] > 0
    column, cube = 1000 / 100 * 20 / 200000, 1000 / 400 * 20 / 200000  # F L / (A E) of each
    assert column + cube < r["max_displacement"] < 2 * (column + cube)  # (and the dent the column makes in the cube)
    # a spring holds it sideways too: 100 N / 1e4 N/mm, and it leans by 100 x 20 / (1e4 x 10^2 / 12) over 20 mm
    r = stacked(mesh, (100, 0, 0), "spring", kn=1e4)
    assert r["reaction"] == pytest.approx([-100, 0, 0], abs=1e-3) and 0.01 < r["max_displacement"] < 0.01 + 0.48


def sunk(r, middle, half, low, high):
    """(mean height, mean downward movement) of the mesh nodes inside a block, between two heights. (The corner nodes of
    cells the surface cuts are outside it, and move more where a load is put on them, contact or not.)"""
    g = r["_grid"]
    P = g["coords"] if "coords" in g else g["sys"]["coords"]
    x = np.abs(P[:, :2] - middle).max(axis=1)
    on = (x < half - 0.01) & (P[:, 2] > low) & (P[:, 2] < high)
    return P[on, 2].mean(), -g["U"][on, 2].mean()


def dent(force, side, E, nu):
    """Mean movement of a square under an even pressure on a half-space (Timoshenko & Goodier, art. 139): 0.95 F (1 -
    nu^2) / (E side). The body under it is no half-space and its own squash is counted as well: an upper limit."""
    return 0.95 * force * (1 - nu ** 2) / (E * side)


@pytest.mark.parametrize("h", [5.0, 4.5, 3.5, 3.0, 2.7])  # (only 5 divides the height)
def test_voxel_contact_measures_the_gap_between_the_faces(h):
    """The grids' nodes lie up to a cell off the faces, by another amount in each body: two touching blocks were a
    millimetre apart or inside each other, and 1 N gave 15,000 MPa. Pushed at its side the upper block is a beam held at
    its top, F L^3 / (3 E I) with all the load at the far end being the most it can give; its bending stress is
    F L / 2 over I / c = 10^3 / 6, and the clamped edge raises that a few times."""
    r = stacked("voxel", (-1, 0, 0), h=h, top_held=True)
    assert r["max_displacement"] < 1 * 20 ** 3 / (3 * 200000 * 10 ** 4 / 12)
    assert r["max_von_mises"] < 5 * 1 * 10 / (10 ** 3 / 6)
    r = stacked("voxel", (0, 0, -1000), h=h)
    z, down = sunk(r, (0, 0), 5, 24, 36)
    columns = 1000 / 200000 * (20 / 20 ** 2 + (z - 20) / 10 ** 2)  # F L / (A E) of the cube and of the block up to z
    assert columns < down < columns + dent(1000, 10, 200000, 0.29)
    assert r["reaction"] == pytest.approx([0, 0, 1000], abs=1e-3)


def test_the_height_of_a_face_over_a_point():
    """A flat face 1 mm up is 1 mm away, a tilted one follows its slope, and the underside of a ball of radius 5 that
    rests at height 2 is 2 + 5 - sqrt(25 - d^2) up at a distance d from the middle. Past its edge a face is nowhere."""
    from build123d import Rot, Sphere
    from openswx.analysis.fea import crossings
    up = np.array([0.0, 0.0, 1.0])
    at = np.array([[0.0, 0.0, 0.0], [2.5, 0.0, 0.0], [0.0, -2.9, 0.5]])

    def heights(face):
        return [min((t for t, n in c if n[2] < 0), default=None) for c in crossings(face, up, at)]
    flat = min((Pos(0, 0, 1) * Box(6, 6, 2, align=LOW)).faces(), key=lambda f: f.center().Z)
    assert heights(flat) == pytest.approx([1, 1, 0.5], abs=1e-9)
    tilted = min((Rot(0, 30, 0) * Box(6, 6, 2, align=LOW)).faces(), key=lambda f: f.normal_at().Z)
    assert heights(tilted) == pytest.approx([0, -2.5 * math.tan(math.radians(30)), -0.5], abs=1e-9)
    ball = (Pos(0, 0, 7) * Sphere(5)).faces()[0]
    assert heights(ball) == pytest.approx([2, 7 - math.sqrt(25 - 2.5 ** 2), 7 - math.sqrt(25 - 2.9 ** 2) - 0.5], abs=1e-6)
    assert crossings(flat, up, np.array([[3.1, 0.0, 0.0], [0.0, -4.0, 0.0]])) == [[], []]


# --- contact only where the faces lie over each other

def solve_pair(mesh, solids, faces, fixed, load, h, swap=False):
    """Two bodies in contact: fixed and load as solve_static takes them; swap: the second face picked first."""
    from build123d import Compound
    from openswx.analysis import fea, fea_tet
    if mesh == "tetrahedral" and not fea_tet.available():
        pytest.skip("needs the tetrahedral mesher")
    a, b = faces
    ax = [*a.normal_at(a.center())] if a.geom_type.name == "PLANE" else [-c for c in b.normal_at(b.center())]
    con = {"a": b, "b": a, "axis": [-c for c in ax]} if swap else {"a": a, "b": b, "axis": ax}
    solve = fea_tet.solve_static if mesh == "tetrahedral" else fea.solve_static
    return solve(Compound(list(solids)), {"elastic_modulus": 200000.0, "poisson": 0.29, "yield_strength": 350.0}, [fixed], [load], h,
                 connectors=[{**con, "contact": True}])


def side(sol, way, axis="Z"):
    """The face of a solid furthest along an axis (way: 1), or back along it (-1)."""
    return max(sol.faces(), key=lambda f: way * getattr(f.center(), axis))


def overhang(middle, length=40, height=20):
    """A 20 mm cube around x = 0 and on it a block of that length with its middle at x = middle."""
    low, high = Box(20, 20, 20, align=LOW), Pos(middle, 0, 20) * Box(length, 20, height, align=LOW)
    return (low, high), (side(low, 1), side(high, -1)), side(low, -1), high


@pytest.mark.parametrize("mesh", ["tetrahedral", "voxel"])
@pytest.mark.parametrize("swap", [False, True])
def test_a_beam_that_hangs_over_too_far_tips(mesh, swap):
    """60 mm long and 45 of them past the edge of the cube, with 1000 N down on its far end: nothing holds the other
    end down. With the beam's face picked first it was held by the air under it, at a safety factor of 5 or 25."""
    solids, faces, held, beam = overhang(25, 60, 10)
    with pytest.raises(ValueError, match="body 2 is not held: the loads make it turn or tip over"):
        solve_pair(mesh, solids, faces, held, (side(beam, 1, "X"), (0, 0, -1000)), 5.0, swap)


@pytest.mark.parametrize("mesh, h", [("tetrahedral", 6.0), ("voxel", 4.0), ("voxel", 3.0)])
@pytest.mark.parametrize("swap", [False, True])
def test_a_block_tips_when_its_load_is_past_the_edge(mesh, h, swap):
    """The load is spread over the top, so it acts at the block's middle: 10.2 mm out is over the edge at 10, 9.8 is not.
    Held, it leans on the edge: more than the 1000 x 20 / (200000 x 400) mm that the cube gives under a central load."""
    solids, faces, held, high = overhang(10.2)
    with pytest.raises(ValueError, match="body 2 is not held: the loads make it turn or tip over"):
        solve_pair(mesh, solids, faces, held, (side(high, 1), (0, 0, -1000)), h, swap)
    solids, faces, held, high = overhang(9.8)
    r = solve_pair(mesh, solids, faces, held, (side(high, 1), (0, 0, -1000)), h, swap)
    assert r["reaction"] == pytest.approx([0, 0, 1000], abs=1e-3)
    assert r["max_displacement"] > 1000 * 20 / (200000 * 400)


@pytest.mark.parametrize("mesh", ["tetrahedral", "voxel"])
def test_the_order_of_the_faces_does_not_change_the_answer(mesh):
    """Plates that lie over each other in part, with the load where they do: 20 x 20 mm of contact at the corner."""
    low, high = Box(40, 40, 10, align=LOW), Pos(20, 20, 10) * Box(40, 40, 10, align=LOW)
    boss = Pos(10, 10, 20) * Box(10, 10, 5, align=LOW)
    high = (high + boss).solids()[0]
    got = [solve_pair(mesh, (low, high), (side(low, 1), side(high, -1)), side(low, -1), (side(high, 1), (0, 0, -1000)), 5.0, swap)
           for swap in (False, True)]
    for r in got:
        assert r["reaction"] == pytest.approx([0, 0, 1000], abs=1e-3)
    for key in ("max_displacement", "max_von_mises", "contact_pairs_closed"):
        assert got[0][key] == pytest.approx(got[1][key], rel=1e-6)


@pytest.mark.parametrize("swap", [False, True])
def test_contact_points_stay_inside_the_overlap(swap):
    """The pressure spread over a whole plate from a block in its corner. The overlap here is x 0..20, y 0..20: no point
    is outside it, its corners are in, and there is a point near every place in it."""
    from openswx.analysis.fea import contact_points
    low, high = Box(40, 40, 10, align=LOW), Pos(20, 20, 10.5) * Box(40, 40, 10, align=LOW)
    a, b = side(low, 1), side(high, -1)
    c = contact_points({"a": b, "b": a, "axis": [0, 0, -1]} if swap else {"a": a, "b": b, "axis": [0, 0, 1]}, 4.0)
    x = c["a"][:, :2]
    assert x.min() > -1e-3 and x.max() < 20 + 1e-3
    for corner in ((0, 0), (0, 20), (20, 0), (20, 20)):
        assert np.linalg.norm(x - corner, axis=1).min() < 1e-3
    for u in range(1, 20, 3):
        for v in range(1, 20, 3):
            assert np.linalg.norm(x - (u, v), axis=1).min() < 2.0
    assert c["gap"] == pytest.approx(np.full(len(x), 0.5), abs=1e-9)


@pytest.mark.parametrize("mesh, h", [("voxel", 2.0), ("voxel", 3.5), ("tetrahedral", 4.0)])
@pytest.mark.parametrize("width", [20, 13])
def test_contact_between_components_of_an_assembly(mesh, h, width):
    """The faces of a component as it is placed are other copies than those of the body that is solved, and the blocks'
    touching faces lie in one place (at the same width they differ in nothing but their side): the voxel mesh joined a
    block to itself and called the upper one not held. F / E (L / A + L / A), and at 13 mm the dent in the wider one."""
    from openswx.analysis import fea_tet
    if mesh == "tetrahedral" and not fea_tet.available():
        pytest.skip("needs the tetrahedral mesher")
    for name, w in (("Low", 20), ("High", width)):
        block(name, w, w, 17)
        call("set_material", {"name": "AISI 1020"})
    call("new_assembly", {"name": "Stack"})
    call("insert_component", {"source": "Low", "position": [0.1, 0.2, 0.3]})
    call("insert_component", {"source": "High", "position": [0.1 + (20 - width) / 2, 0.2 + (20 - width) / 2, 17.3]})
    faces = call("get_topology", {})["faces"]

    def face(name, up):
        return next(f["id"] for f in faces if f["id"].startswith(name) and f["normal"][2] * up > 0.99)
    call("simulation_add_fixture", {"face": face("Low", -1)})
    call("simulation_add_contact", {"face1": face("Low", 1), "face2": face("High", -1)})
    call("simulation_add_force", {"face": face("High", 1), "force": [0, 0, -1000]})
    r = call("simulation_run", {"mesh": mesh, "element_size": h})
    steel = S.APP.documents["Low"].material
    E, nu = steel["elastic_modulus"], steel["poisson"]
    z, down = sunk(S.APP.sim_result[1], (10.1, 10.2), width / 2, 20, 31)
    columns = 1000 / E * (17 / 20 ** 2 + (z - 17.3) / width ** 2)
    assert r["reaction"] == pytest.approx([0, 0, 1000], abs=1e-3) and r["contact_pairs_closed"] > 0
    if width == 20:  # (one bar of an even section; in 3.5 mm voxels one solid bar of this size comes out 16% off too)
        assert down == pytest.approx(columns, rel=0.2 if h == 3.5 else 0.15)
    else:
        assert columns < down < columns + dent(1000, 13, E, nu)


def round_contact(kind):
    """(solids, the two faces, way the contact pushes, face held, face loaded) of bodies that touch on round faces."""
    from build123d import Cone, Rot, Sphere

    def curved(sol, name):
        return next(f for f in sol.faces() if f.geom_type.name == name)

    def end(sol, sgn):
        return max(sol.faces(), key=lambda f: sgn * f.center().Z)
    if kind in ("loose pin", "fitted pin"):
        plate = (Box(40, 40, 12, align=LOW) - Cylinder(6, 12, align=LOW)).solids()[0]
        pin = Pos(0, 0, -4) * Cylinder(5.95 if kind == "loose pin" else 6, 20, align=LOW)
        return (plate, pin), (curved(pin, "CYLINDER"), curved(plate, "CYLINDER")), (1, 0, 0), min(plate.faces(), key=lambda f: f.center().X), end(pin, 1)
    if kind == "ball in a socket":
        base = (Box(40, 40, 20, align=LOW) - Pos(0, 0, 20) * Sphere(8)).solids()[0]
        ball = (Pos(0, 0, 20) * Sphere(8) + Pos(0, 0, 20) * Cylinder(3, 20, align=LOW)).solids()[0]
        return (base, ball), (curved(base, "SPHERE"), curved(ball, "SPHERE")), (0, 0, 1), end(base, -1), end(ball, 1)
    if kind == "cone in a cone":
        base = (Box(40, 40, 20, align=LOW) - Cone(4, 12, 20, align=LOW)).solids()[0]
        plug = Cone(4, 12, 20, align=LOW)
        return (base, plug), (curved(base, "CONE"), curved(plug, "CONE")), (1, 0, 0), min(base.faces(), key=lambda f: f.center().X), end(plug, 1)
    plate = Box(40, 40, 10, align=LOW)
    if kind == "ball on a plate":  # (its foot is cut off, so that there is a face to load; the touching end is whole)
        top = (Pos(0, 0, 18) * Sphere(8) & Pos(0, 0, 10) * Box(40, 40, 12, align=LOW)).solids()[0]
        return (plate, top), (end(plate, 1), curved(top, "SPHERE")), (0, 0, 1), end(plate, -1), end(top, 1)
    if kind == "roller on a plate":
        top = (Pos(0, 0, 18) * Rot(90, 0, 0) * Cylinder(8, 20) & Pos(0, 0, 10) * Box(40, 40, 12, align=LOW)).solids()[0]
        return (plate, top), (end(plate, 1), curved(top, "CYLINDER")), (0, 0, 1), end(plate, -1), end(top, 1)
    # two shallow cylinders, 100 mm radius over 20 mm: at most asin(10 / 100) = 5.7 degrees off
    drum = Pos(0, 0, 105) * Rot(90, 0, 0) * Cylinder(100, 40)
    low = (Box(20, 20, 10, align=LOW) - drum).solids()[0]
    top = (Pos(0, 0, 5) * Box(20, 20, 15, align=LOW) & drum).solids()[0]
    return (low, top), (curved(low, "CYLINDER"), curved(top, "CYLINDER")), (0, 0, 1), end(low, -1), end(top, 1)


def solve_round(kind, mesh, force, swap=False, name=None):
    from build123d import Compound
    from openswx.analysis import fea, fea_tet
    if mesh == "tetrahedral" and not fea_tet.available():
        pytest.skip("needs the tetrahedral mesher")
    solids, (a, b), axis, held, loaded = round_contact(kind)
    con = {"a": b, "b": a, "axis": [-c for c in axis]} if swap else {"a": a, "b": b, "axis": list(axis)}
    solve = fea_tet.solve_static if mesh == "tetrahedral" else fea.solve_static
    return solve(Compound(solids), {"elastic_modulus": 200000.0, "poisson": 0.29, "yield_strength": 350.0}, [held], [(loaded, force)], 3.0,
                 connectors=[{**con, "contact": True, **({"name": name} if name else {})}])


@pytest.mark.parametrize("mesh", ["tetrahedral", "voxel"])
@pytest.mark.parametrize("swap", [False, True])
@pytest.mark.parametrize("kind", ["loose pin", "fitted pin", "ball in a socket", "cone in a cone"])
def test_contact_on_faces_that_wrap_round_is_refused(kind, swap, mesh):
    """A contact pushes along one direction. In a hole the push turns with the wall, and a pin was moved 1.8 mm against
    the load."""
    axis = round_contact(kind)[2]
    with pytest.raises(ValueError, match="contact 1 .*wrap round.*simulation_add_bolt"):
        solve_round(kind, mesh, tuple(1000 * c for c in axis), swap)


@pytest.mark.parametrize("kind, mesh", [("ball on a plate", "voxel"), ("roller on a plate", "voxel"), ("shallow cylinders", "voxel"),
                                        ("shallow cylinders", "tetrahedral"), ("ball on a plate", "tetrahedral"), ("roller on a plate", "tetrahedral")])
@pytest.mark.parametrize("swap", [False, True])
def test_contact_that_pushes_one_way_is_still_solved(kind, swap, mesh):
    """Where one of the faces is flat, or both nearly are, the push is along its normal however round the other is."""
    r = solve_round(kind, mesh, (0, 0, -1000), swap)
    assert r["reaction"] == pytest.approx([0, 0, 1000], abs=1e-3) and r["contact_pairs_closed"] > 0
    assert 0 < r["max_displacement"] < 0.1


@pytest.mark.parametrize("plate_first", [False, True])
def test_a_round_face_pushes_along_the_flat_one_it_is_on(plate_first):
    """Through the commands: whichever is picked first, the push is across the plate, not along the normal at the
    middle of the round face, which is anywhere."""
    from openswx.commands.support import _resolve_study
    block("Plate", 40, 40, 10)
    call("new_part", {"name": "Roller"})
    call("create_sketch", {"plane": "Right"})
    call("sketch_circle", {"sketch": "Sketch1", "center": [0, 0], "radius": 8})
    call("extrude", {"sketch": "Sketch1", "depth": 20})
    call("new_assembly", {"name": "Rolling"})
    call("insert_component", {"source": "Plate", "position": [0, 0, 0]})
    call("insert_component", {"source": "Roller", "position": [10, 20, 18]})
    call("rotate_component", {"name": "Roller-1", "axis": [1, 0, 0], "angle_deg": 70})  # (so that its middle does not look down)
    faces = call("get_topology", {})["faces"]
    top = next(f["id"] for f in faces if f["id"].startswith("Plate") and f["normal"][2] > 0.99)
    skin = next(f["id"] for f in faces if f["id"].startswith("Roller") and f["type"] == "cylinder")
    call("simulation_add_contact", {"face1": top if plate_first else skin, "face2": skin if plate_first else top})
    (contact,) = _resolve_study(S.APP.active_doc)[2]
    assert contact["axis"] == pytest.approx([0, 0, 1 if plate_first else -1], abs=1e-9)


@pytest.mark.parametrize("mesh", ["tetrahedral", "voxel"])
def test_a_pin_in_a_hole_is_refused_by_name_and_runs_with_a_bolt(mesh):
    """The way round that the message gives has to work: 1000 N on the pin comes out at the plate's held edge."""
    from openswx.analysis import fea_tet
    if mesh == "tetrahedral" and not fea_tet.available():
        pytest.skip("needs the tetrahedral mesher")
    block("Plate", 40, 40, 12)
    for name, r, depth in (("Plate", 6, 12), ("Pin", 5.95, 20)):
        if name == "Pin":
            call("new_part", {"name": name})
        else:
            call("activate_document", {"name": name})
        sk = call("create_sketch", {"plane": "Front"})["sketch"]
        call("sketch_circle", {"sketch": sk, "center": [20, 20], "radius": r})
        call("extrude" if name == "Pin" else "cut_extrude", {"sketch": sk, "depth": depth, **({} if name == "Pin" else {"reverse": True})})
        call("set_material", {"name": "AISI 1020"})
    call("new_assembly", {"name": "Joint"})
    call("insert_component", {"source": "Plate", "position": [0, 0, 0]})
    call("insert_component", {"source": "Pin", "position": [0, 0, -4]})
    faces = call("get_topology", {})["faces"]
    hole, pin = (next(f["id"] for f in faces if f["id"].startswith(name) and f["type"] == "cylinder") for name in ("Plate", "Pin"))
    call("simulation_add_fixture", {"face": next(f["id"] for f in faces if f["id"].startswith("Plate") and f["normal"][0] < -0.99)})
    call("simulation_add_force", {"face": next(f["id"] for f in faces if f["id"].startswith("Pin") and f["normal"][2] > 0.99), "force": [1000, 0, 0]})
    call("simulation_add_contact", {"face1": pin, "face2": hole})
    with pytest.raises(Exception, match=r"contact 1 \(Pin-1 to Plate-1\)"):
        call("simulation_run", {"mesh": mesh, "element_size": 6 if mesh == "tetrahedral" else 3})
    S.APP.active_doc.study["connectors"].clear()
    call("simulation_add_bolt", {"hole1": pin, "hole2": hole})
    r = call("simulation_run", {"mesh": mesh, "element_size": 6 if mesh == "tetrahedral" else 3})
    assert r["reaction"] == pytest.approx([-1000, 0, 0], abs=1e-2) and r["max_displacement"] < 0.05


def standing(overlap, block_first, force):
    """A 20 mm cube on a 40 x 40 x 20 block that is held below, let into it by `overlap`, in contact and loaded on top."""
    for name, w in (("Low", 40), ("High", 20)):
        block(name, w, w, 20)
        call("set_material", {"name": "AISI 1020"})
    call("new_assembly", {"name": "Let in"})
    call("insert_component", {"source": "Low", "position": [0, 0, 0]})
    call("insert_component", {"source": "High", "position": [10, 10, 20 - overlap]})
    faces = call("get_topology", {})["faces"]

    def face(name, way):
        up = 1 if way == "up" else -1
        return next(f["id"] for f in faces if f["id"].startswith(name) and f["normal"][2] * up > 0.99)
    call("simulation_add_fixture", {"face": face("Low", "down")})
    picked = [face("Low", "up"), face("High", "down")]
    call("simulation_add_contact", dict(zip(("face1", "face2"), picked[::-1] if block_first else picked)))
    call("simulation_add_force", {"face": face("High", "up"), "force": [0, 0, force]})


@pytest.mark.parametrize("mesh, h", [("voxel", 4.0), ("tetrahedral", 7.0)])
@pytest.mark.parametrize("overlap", [1e-5, 0.01])
@pytest.mark.parametrize("block_first", [False, True])
def test_contact_between_blocks_that_overlap_a_little(mesh, h, overlap, block_first):
    """The overlap turned the contact round: it pulled, and let go of a block pressed on. The contact takes the overlap
    out by lifting the block that far; then it is F L / (A E) of both blocks, and at most a dent more."""
    from openswx.analysis import fea_tet
    if mesh == "tetrahedral" and not fea_tet.available():
        pytest.skip("needs the tetrahedral mesher")
    standing(overlap, block_first, -1000)
    r = call("simulation_run", {"mesh": mesh, "element_size": h})
    steel = S.APP.documents["Low"].material
    z, down = sunk(S.APP.sim_result[1], (20, 20), 10, 22, 38)
    columns = 1000 / steel["elastic_modulus"] * (20 / 40 ** 2 + (z - 20 + overlap) / 20 ** 2)
    assert columns < down + overlap < columns + dent(1000, 20, steel["elastic_modulus"], steel["poisson"])
    assert r["reaction"] == pytest.approx([0, 0, 1000], abs=1e-3)


@pytest.mark.parametrize("mesh, h", [("voxel", 4.0), ("tetrahedral", 7.0)])
@pytest.mark.parametrize("overlap", [1e-5, 0.01])
@pytest.mark.parametrize("block_first", [False, True])
def test_contact_between_overlapping_blocks_does_not_pull(mesh, h, overlap, block_first):
    from openswx.analysis import fea_tet
    if mesh == "tetrahedral" and not fea_tet.available():
        pytest.skip("needs the tetrahedral mesher")
    standing(overlap, block_first, 1000)
    with pytest.raises(Exception, match=r"High-1 is not held: the loads make it slide along \[0, 0, 1\]"):
        call("simulation_run", {"mesh": mesh, "element_size": h})


def test_contact_pushes_out_of_the_first_face_at_any_angle():
    """Two blocks touch, so the way from one face to the other is a round-off of either sign: in a tilted assembly the
    contact pulled in half of the positions. The first block's top looks up its own z."""
    from openswx.commands.support import _resolve_study
    for name, w in (("Low", 20), ("High", 13)):
        block(name, w, w, 17.1)
    call("new_assembly", {"name": "Tilted"})
    call("insert_component", {"source": "Low", "position": [0, 0, 0]})
    call("insert_component", {"source": "High", "position": [1, 1, 17.1]})
    faces = call("get_topology", {})["faces"]
    top, foot = (next(f["id"] for f in faces if f["id"].startswith(name) and f["normal"][2] * up > 0.99)
                 for name, up in (("Low", 1), ("High", -1)))
    call("simulation_add_contact", {"face1": top, "face2": foot})
    asm = S.APP.active_doc
    for k in range(20):
        turn = [0.02 * k, 0.31, -0.013 * k]
        R = asm.component("Low-1").matrix(np.array([*turn, 0, 0, 0]))[0]
        for name, at in (("Low-1", [0, 0, 0.7 * k]), ("High-1", [1, 1, 0.7 * k + 17.1])):
            asm.component(name).x = np.array([*turn, *(R @ at)])
        (contact,) = _resolve_study(asm)[2]
        assert contact["axis"] == pytest.approx(R[:, 2], abs=1e-9)


@pytest.mark.parametrize("mesh, h", [("tetrahedral", 6.0), ("tetrahedral", 5.0), ("tetrahedral", 3.5), ("voxel", 5.0), ("voxel", 2.5)])
def test_a_block_pressed_straight_down_does_not_slide(mesh, h):
    """Nothing holds the upper block sideways and nothing pushes it there, so where it ends up was left to round-off:
    0.0011 mm at 6 mm elements, 0.017 mm on another machine. The model is symmetric: its middle stays on the axis."""
    r = stacked(mesh, (0, 0, -1000), h=h)
    g = r["_grid"]
    P = g["coords"] if mesh == "tetrahedral" else g["sys"]["coords"]
    sideways = g["U"][P[:, 2] > 20.01][:, :2].mean(axis=0)
    assert np.abs(sideways).max() < 0.01 * 1000 / 100 * 20 / 200000  # 1% of what the load squashes it by


@pytest.mark.parametrize("mesh", ["tetrahedral", "voxel"])
@pytest.mark.parametrize("force, how", [((100, 0, -1000), r"slide along \[1, 0, 0\]"), ((0, 0, 100), r"slide along \[0, 0, 1\]")])
def test_a_block_the_load_can_push_away_is_refused(mesh, force, how):
    """Contact without friction holds nothing sideways and does not pull: the answer was about 1e11 mm, unsaid."""
    with pytest.raises(ValueError, match=f"body 2 is not held: the loads make it {how}"):
        stacked(mesh, force)


@pytest.mark.parametrize("mesh", ["tetrahedral", "voxel"])
@pytest.mark.parametrize("stiff, soft", [(1e7, 0.5), (1e10, 0.01)])
def test_a_soft_spring_holds_beside_a_stiff_one(mesh, stiff, soft):
    """Springs in a row under 10 N: 10 / stiff + 10 / soft (the blocks give 1e-4 mm). The soft one was lost beside the
    stiff one, and its block refused as not held."""
    from build123d import Compound
    from openswx.analysis import fea, fea_tet
    if mesh == "tetrahedral" and not fea_tet.available():
        pytest.skip("needs the tetrahedral mesher")
    row = [Pos(0, 0, 20 * k) * Box(10, 10, 10, align=LOW) for k in range(3)]

    def end(sol, sgn):
        return max(sol.faces(), key=lambda f: sgn * f.center().Z)
    springs = [{"a": end(row[k], 1), "b": end(row[k + 1], -1), "axis": [0, 0, 1], "kn": kn, "kt": kn} for k, kn in enumerate((stiff, soft))]
    solve = fea_tet.solve_static if mesh == "tetrahedral" else fea.solve_static
    material = {"elastic_modulus": 200000.0, "poisson": 0.29, "yield_strength": 350.0}
    r = solve(Compound(row), material, [end(row[0], -1)], [(end(row[2], 1), (0, 0, -10))], 5.0, connectors=springs)
    assert r["max_displacement"] == pytest.approx(10 / stiff + 10 / soft, rel=1e-4)
    assert r["reaction"] == pytest.approx([0, 0, 10], abs=1e-4)
    springs[1]["kt"] = 0  # nothing across: a push that way is refused, and one along it is not
    r = solve(Compound(row), material, [end(row[0], -1)], [(end(row[2], 1), (0, 0, -10))], 5.0, connectors=springs)
    assert r["max_displacement"] == pytest.approx(10 / stiff + 10 / soft, rel=1e-4)
    with pytest.raises(ValueError, match=r"body 3 is not held: the loads make it slide along \[1, 0, 0\]"):
        solve(Compound(row), material, [end(row[0], -1)], [(end(row[2], 1), (10, 0, 0))], 5.0, connectors=springs)


@pytest.mark.parametrize("command", ["simulation_run", "frequency_run"])
def test_a_component_whose_material_has_no_poisson_ratio_is_named(command):
    pulled_bars(("Steel", "AISI 1020", 5, 2000), ("Odd", "6061-T6 (SS)", 10, 1000))
    S.APP.documents["Odd"].material["poisson"] = None
    with pytest.raises(Exception, match="Poisson ratio.* to Odd-1's part first"):
        call(command, {"mesh": "voxel", "element_size": 5})


@pytest.mark.parametrize("mesh, h", [("tetrahedral", 6.0), ("voxel", 4.0)])
@pytest.mark.parametrize("swap", [False, True])
@pytest.mark.parametrize("force", [-1000, 1000])
def test_faces_that_look_away_from_each_other_are_refused(mesh, h, swap, force):
    """The underside of the lower block and the top of the upper one: the 40 mm between them was taken for an overlap,
    and pushed out with 2e9 N."""
    solids, _faces, _held, high = overhang(0, 20)
    faces = side(solids[0], -1), side(high, 1)
    with pytest.raises(ValueError, match="contact 1: the two faces look away from each other"):
        solve_pair(mesh, solids, faces, side(solids[0], 1, "X"), (side(high, 1), (0, 0, force)), h, swap)


@pytest.mark.parametrize("swap", [False, True])
def test_faces_that_do_not_lie_over_each_other_are_refused(swap):
    solids, faces, held, high = overhang(45)
    with pytest.raises(ValueError, match="contact 1: no part of the two faces lies over the other"):
        solve_pair("voxel", solids, faces, held, (side(high, 1), (0, 0, -1000)), 4.0, swap)


@pytest.mark.parametrize("mesh, h", [("tetrahedral", 6.0), ("voxel", 4.0)])
@pytest.mark.parametrize("swap", [False, True])
@pytest.mark.parametrize("force", [-1000, 1000])
def test_a_block_that_stands_on_its_edge_is_refused(mesh, h, swap, force):
    """A cube turned by 25 degrees on a plate: 8 to 16 mm pressed on, and held when pulled off."""
    from build123d import Rot
    plate, cube = Box(60, 60, 10, align=LOW), Rot(0, 25, 0) * Box(20, 20, 20, align=LOW)
    cube = Pos(0, 0, 10 - cube.bounding_box().min.Z) * cube
    foot, top = (max(cube.faces(), key=lambda f: way * f.normal_at().Z) for way in (-1, 1))
    with pytest.raises(ValueError, match="contact 1: where the two faces first touch they are 25 degrees off each other"):
        solve_pair(mesh, (plate, cube), (side(plate, 1), foot), side(plate, -1), (top, (0, 0, force)), h, swap)


@pytest.mark.parametrize("mesh, h", [("tetrahedral", 6.0), ("voxel", 4.0)])
@pytest.mark.parametrize("swap", [False, True])
@pytest.mark.parametrize("force", [-1000, 1000])
def test_a_flat_bar_in_a_bore_is_refused(mesh, h, swap, force):
    """A 12 mm square bar in a bore of radius 10: its flat side meets the bore at its two edges, 6 mm off the middle, where
    the bore's wall is turned by asin(6 / 10) = 37 degrees. One face is flat, so it was solved, and gave 0.5 to 17 mm."""
    tube = (Cylinder(15, 30, align=LOW) - Cylinder(10, 30, align=LOW)).solids()[0]
    bar = Box(12, 12, 30, align=LOW)
    bore = next(f for f in tube.faces() if f.geom_type.name == "CYLINDER" and f.radius < 11)
    with pytest.raises(ValueError, match="contact 1: where the two faces first touch they are 37 degrees off each other"):
        solve_pair(mesh, (tube, bar), (bore, side(bar, 1, "X")), side(tube, -1), (side(bar, 1), (force, 0, 0)), h, swap)


@pytest.mark.parametrize("mesh", ["tetrahedral", "voxel"])
@pytest.mark.parametrize("swap", [False, True])
def test_contact_on_a_shallow_curve_settles(mesh, swap):
    """A foot with a radius of 100 mm on a plate: the points closed and opened in turn, 30 times, and where they stood
    was given as the result (0.81 mm). Less than all the load down a strip one element wide: F L / (A E)."""
    from build123d import Rot
    drum = Pos(0, 0, 110) * Rot(90, 0, 0) * Cylinder(100, 40)
    foot = (Pos(0, 0, 10) * Box(20, 20, 15, align=LOW) & drum).solids()[0]
    plate = Box(40, 40, 10, align=LOW)
    curve = next(f for f in foot.faces() if f.geom_type.name == "CYLINDER")
    r = solve_pair(mesh, (plate, foot), (side(plate, 1), curve), side(plate, -1), (side(foot, 1), (0, 0, -1000)), 3.0, swap)
    assert r["reaction"] == pytest.approx([0, 0, 1000], abs=1e-3)
    assert 0 < r["max_displacement"] < 1000 * 25 / (3 * 20 * 200000)


@pytest.mark.parametrize("mesh", ["tetrahedral", "voxel"])
def test_contact_that_does_not_settle_gives_no_result(mesh, monkeypatch):
    from openswx.analysis import fea
    monkeypatch.setattr(fea, "CONTACT_STEPS", 2)
    solids, faces, held, high = overhang(9)  # (leans on the edge: takes about ten steps)
    with pytest.raises(ValueError, match="the contact did not settle in 2 steps"):
        solve_pair(mesh, solids, faces, held, (side(high, 1), (0, 0, -1000)), 5.0)


@pytest.mark.parametrize("mesh, h", [("tetrahedral", 6.0), ("voxel", 5.0)])
def test_a_loose_body_is_refused_without_connectors_too(mesh, h):
    """Two blocks 10 mm apart, the lower one held: a load on the upper one moved it by 5.9e11 mm, at a plausible safety
    factor. With the load on the lower one it has an answer, F L / (A E), and the upper one stays where it is."""
    from build123d import Compound
    from openswx.analysis import fea, fea_tet
    if mesh == "tetrahedral" and not fea_tet.available():
        pytest.skip("needs the tetrahedral mesher")
    solve = fea_tet.solve_static if mesh == "tetrahedral" else fea.solve_static
    low, high = Box(20, 20, 20, align=LOW), Pos(0, 0, 30) * Box(20, 20, 20, align=LOW)
    steel = {"elastic_modulus": 200000.0, "poisson": 0.0, "yield_strength": 350.0}
    with pytest.raises(ValueError, match=r"body 2 is not held: the loads make it slide along \[0, 0, -1\]"):
        solve(Compound([low, high]), steel, [side(low, -1)], [(side(high, 1), (0, 0, -1000))], h)
    r = solve(Compound([low, high]), steel, [side(low, -1)], [(side(low, 1), (0, 0, -1000))], h)
    assert r["reaction"] == pytest.approx([0, 0, 1000], abs=1e-3)
    P = r["_grid"]["coords"] if mesh == "tetrahedral" else r["_grid"]["sys"]["coords"]
    U = r["_grid"]["U"]
    assert -U[np.abs(P[:, 2] - 20) < 0.1, 2].mean() == pytest.approx(1000 * 20 / (200000 * 400), rel=0.01)
    assert np.abs(U[P[:, 2] > 25]).max() < 1e-9


def trough():
    """A shaft of radius 8, flat on top, in a groove with sides at 45 degrees: (groove, shaft), its two contacts."""
    from build123d import Rot
    axis = 30 - 10 * math.sqrt(2) + 8 * math.sqrt(2)
    groove = (Box(60, 30, 30, align=LOW) - Pos(0, 0, 30) * Rot(0, 45, 0) * Box(20, 30, 20)).solids()[0]
    shaft = (Pos(0, 0, axis) * Rot(90, 0, 0) * Cylinder(8, 30) & Pos(0, 0, 10) * Box(60, 60, axis + 5 - 10, align=LOW)).solids()[0]
    sides = [f for f in groove.faces() if abs(abs(f.normal_at(f.center()).X) - math.sqrt(0.5)) < 1e-6]
    round_ = next(f for f in shaft.faces() if f.geom_type.name == "CYLINDER")
    return groove, shaft, [(f, round_) for f in sides]


def solve_contacts(mesh, solids, contacts, fixed, load, h, swap=False):
    from build123d import Compound
    from openswx.analysis import fea, fea_tet
    if mesh == "tetrahedral" and not fea_tet.available():
        pytest.skip("needs the tetrahedral mesher")
    solve = fea_tet.solve_static if mesh == "tetrahedral" else fea.solve_static
    out = []
    for a, b in contacts:
        ax = [*a.normal_at(a.center())]
        out.append({"a": b, "b": a, "axis": [-c for c in ax], "contact": True} if swap else {"a": a, "b": b, "axis": ax, "contact": True})
    return solve(Compound(list(solids)), {"elastic_modulus": 200000.0, "poisson": 0.29, "yield_strength": 350.0}, fixed, [load], h,
                 connectors=out)


@pytest.mark.parametrize("mesh, h", [("tetrahedral", 6.0), ("voxel", 3.0)])
@pytest.mark.parametrize("swap", [False, True])
def test_a_shaft_in_a_groove(mesh, h, swap):
    """Pressed into the groove it is held. Pushed sideways 5 mm above its middle it would turn on the spot, because the
    pushes of both sides go through the middle: the rim seemed to stop it after 1.4 mm."""
    groove, shaft, contacts = trough()
    r = solve_contacts(mesh, (groove, shaft), contacts, [side(groove, -1)], (side(shaft, 1), (0, 0, -1000)), h, swap)
    assert r["reaction"] == pytest.approx([0, 0, 1000], abs=1e-3) and 0 < r["max_displacement"] < 0.01
    with pytest.raises(ValueError, match="body 2 is not held: the loads make it turn or tip over"):
        solve_contacts(mesh, (groove, shaft), contacts, [side(groove, -1)], (side(shaft, 1), (300, 0, -1000)), h, swap)


@pytest.mark.parametrize("mesh, h, swap", [("tetrahedral", 4.0, False), ("voxel", 3.0, False), ("voxel", 3.0, True)])
def test_a_foot_with_a_wide_curve_rocks_under_its_load(mesh, h, swap):
    """Radius 100, and the load 15 mm up and 3 mm to one side: it rolls until it stands under the load, by 3 / 100 rad
    (the points of contact are half an element apart, so give or take h / 4 / 100). The same load on a roller of radius
    8 is above its middle, and rolls it away."""
    from build123d import Rot
    plate = Box(60, 40, 10, align=LOW)
    drum = Pos(0, 0, 110) * Rot(90, 0, 0) * Cylinder(100, 40)
    foot = (Pos(3, 0, 10) * Box(30, 20, 15, align=LOW) & drum).solids()[0]
    curve = next(f for f in foot.faces() if f.geom_type.name == "CYLINDER")
    r = solve_contacts(mesh, (plate, foot), [(side(plate, 1), curve)], [side(plate, -1)], (side(foot, 1), (0, 0, -1000)), h, swap)
    g = r["_grid"]
    P = g["coords"] if mesh == "tetrahedral" else g["sys"]["coords"]
    on = (P[:, 2] > 14) & (P[:, 2] < 24.9) & (np.abs(P[:, 0] - 3) < 14) & (np.abs(P[:, 1]) < 9.9)
    slope = np.polyfit(P[on, 0], g["U"][on, 2], 1)[0]
    assert -slope == pytest.approx(3 / 100, abs=h / 4 / 100)

    roller = (Pos(0, 0, 18) * Rot(90, 0, 0) * Cylinder(8, 20) & Pos(1, 0, 10) * Box(12, 40, 12, align=LOW)).solids()[0]
    curve = max((f for f in roller.faces() if f.geom_type.name == "CYLINDER"), key=lambda f: -f.bounding_box().min.Z)
    with pytest.raises(ValueError, match="body 2 is not held: the loads make it turn or tip over"):
        solve_contacts(mesh, (plate, roller), [(side(plate, 1), curve)], [side(plate, -1)], (side(roller, 1), (0, 0, -1000)), h, swap)


# --- what contact has to solve, in both meshes and whichever face comes first

@pytest.mark.parametrize("mesh, h", [("tetrahedral", 6.0), ("voxel", 5.0)])
@pytest.mark.parametrize("swap", [False, True])
def test_three_blocks_on_each_other(mesh, h, swap):
    """60 mm of steel under 1000 N on 20 x 20: F L / (A E)."""
    row = [Pos(0, 0, 20 * k) * Box(20, 20, 20, align=LOW) for k in range(3)]
    contacts = [(side(row[k], 1), side(row[k + 1], -1)) for k in (0, 1)]
    r = solve_contacts(mesh, row, contacts, [side(row[0], -1)], (side(row[2], 1), (0, 0, -1000)), h, swap)
    assert r["max_displacement"] == pytest.approx(1000 * 60 / (400 * 200000), rel=0.03)
    assert r["reaction"] == pytest.approx([0, 0, 1000], abs=1e-3)


@pytest.mark.parametrize("mesh, h", [("tetrahedral", 6.0), ("voxel", 5.0)])
@pytest.mark.parametrize("swap", [False, True])
def test_a_gap_closes_first(mesh, h, swap):
    low, high = Box(20, 20, 20, align=LOW), Pos(0, 0, 20.05) * Box(20, 20, 20, align=LOW)
    r = solve_pair(mesh, (low, high), (side(low, 1), side(high, -1)), side(low, -1), (side(high, 1), (0, 0, -1000)), h, swap)
    assert r["max_displacement"] == pytest.approx(0.05 + 1000 * 40 / (400 * 200000), rel=0.001)


@pytest.mark.parametrize("mesh, h, swap", [("tetrahedral", 5.0, False), ("voxel", 2.5, False), ("voxel", 2.5, True)])
def test_two_leaves_share_a_load_only_when_it_presses_them_together(mesh, h, swap):
    """Beams of 100 x 10 x 10, held at one end, one on the other. 100 N down on the end of the upper one bends both,
    F L^3 / (3 E 2 I), and 100 N up bends it alone, F L^3 / (3 E I); shear adds a little."""
    low, high = Box(100, 10, 10, align=LOW), Pos(0, 0, 10) * Box(100, 10, 10, align=LOW)
    one = 100 * 100 ** 3 / (3 * 200000 * 10 ** 4 / 12)
    for force, want in ((-100, one / 2), (100, one)):
        r = solve_contacts(mesh, (low, high), [(side(low, 1), side(high, -1))], [side(low, -1, "X"), side(high, -1, "X")],
                           (side(high, 1, "X"), (0, 0, force)), h, swap)
        assert r["max_displacement"] == pytest.approx(want, rel=0.02)


@pytest.mark.parametrize("mesh, h", [("tetrahedral", 6.0), ("voxel", 4.0)])
@pytest.mark.parametrize("swap", [False, True])
@pytest.mark.parametrize("placed", ["tilted", "mirrored"])
def test_a_column_on_a_block_wherever_it_stands(mesh, h, swap, placed):
    """14 x 14 on 20 x 20, off its middle, turned in space or as a mirrored copy, whose faces are inside out: F L / (A E)
    of both, and at most the dent of the column more."""
    from build123d import Location, Plane, mirror
    low, high = Box(20, 20, 20, align=LOW), Pos(2, 1, 20) * Box(14, 14, 20, align=LOW)
    if placed == "tilted":
        at = Location((3, 4, 5), (17, 33, -41))
        low, high = (at * b for b in (low, high))
        back = lambda x: (x - o) @ axes.T  # noqa: E731
        o = np.array([*at.position])
        axes = np.array([[*(at * Pos(*np.eye(3)[k])).position] for k in range(3)]) - o
    else:
        low, high = (mirror(b, about=Plane.YZ).solids()[0] for b in (low, high))
        o, axes = np.zeros(3), np.diag([-1.0, 1.0, 1.0])
        back = lambda x: x * [-1, 1, 1]  # noqa: E731
    up = axes[2]

    def end(sol, way):
        return max(sol.faces(), key=lambda f: way * (np.array([*f.normal_at(f.center())]) @ up))
    r = solve_pair(mesh, (low, high), (end(low, 1), end(high, -1)), end(low, -1), (end(high, 1), tuple(-1000 * up)), h, swap)
    g = r["_grid"]
    P = back(g["coords"] if mesh == "tetrahedral" else g["sys"]["coords"])
    on = (np.abs(P[:, :2] - (2, 1)).max(axis=1) < 6.9) & (P[:, 2] > 24) & (P[:, 2] < 36)
    z, down = P[on, 2].mean(), -(g["U"][on] @ up).mean()
    columns = 1000 / 200000 * (20 / 20 ** 2 + (z - 20) / 14 ** 2)
    assert 0.85 * columns < down < columns + dent(1000, 14, 200000, 0.29)
    assert r["reaction"] == pytest.approx(list(1000 * up), abs=1e-3)


@pytest.mark.parametrize("mesh", ["tetrahedral", "voxel"])
def test_a_ball_a_roller_and_a_dome_the_same_from_both_sides(mesh):
    """The ball picked first tipped over in the tetrahedral mesh, and the roller gave 0.14 mm. A
    ball sinks in by (9 F^2 / (16 R E*^2))^(1/3) (Hertz; 1 / E* = 2 (1 - nu^2) / E), a mesh coarser than the place it
    touches by less, and a roller of the same radius too; the bodies' own squash is a few 1e-4 mm. The same whichever
    face comes first."""
    from build123d import Sphere

    def hertz(radius):
        return (9 * 1000 ** 2 / (16 * radius * (200000 / 2 / (1 - 0.29 ** 2)) ** 2)) ** (1 / 3)
    for kind in ("ball on a plate", "roller on a plate")[:1 if mesh == "tetrahedral" else 2]:
        got = [solve_round(kind, mesh, (0, 0, -1000), swap) for swap in (False, True)]
        assert 0 < got[0]["max_displacement"] < hertz(8)
        assert got[0]["max_displacement"] == pytest.approx(got[1]["max_displacement"], rel=1e-6)
        assert got[0]["reaction"] == pytest.approx([0, 0, 1000], abs=1e-3)
    if mesh == "tetrahedral":  # (slow, and no different)
        return
    plate = Box(40, 40, 10, align=LOW)
    dome = (Pos(0, 0, 40) * Sphere(30) & Pos(0, 0, 10) * Box(20, 20, 15, align=LOW)).solids()[0]
    curve = next(f for f in dome.faces() if f.geom_type.name == "SPHERE")
    got = [solve_pair(mesh, (plate, dome), (side(plate, 1), curve), side(plate, -1), (side(dome, 1), (0, 0, -1000)), 3.0, swap)
           for swap in (False, True)]
    assert 0 < got[0]["max_displacement"] < hertz(30)
    assert got[0]["max_displacement"] == pytest.approx(got[1]["max_displacement"], rel=1e-6)


def foot_on_bed(bed=300, angle=0.0, scale=1.0, middle=False):
    """A 20 mm cube on a square plate of that width, 20 thick (middle: with a 100 mm block between them), turned about y:
    the solids, their contacts, the face held, the face loaded, and the way up."""
    from build123d import Rot
    row = [(bed, 20), *([(100, 20)] if middle else []), (20, 20)]
    solids, z = [], 0
    for wide, high in row:
        solids.append(Rot(0, angle, 0) * Pos(0, 0, z * scale) * Box(wide * scale, wide * scale, high * scale, align=LOW))
        z += high
    up = np.array([math.sin(math.radians(angle)), 0, math.cos(math.radians(angle))])

    def end(sol, way):
        return max(sol.faces(), key=lambda f: way * (np.array([*f.normal_at(f.center())]) @ up))
    return (solids, [(end(a, 1), end(b, -1)) for a, b in zip(solids, solids[1:])], [end(solids[0], -1)], end(solids[-1], 1), up)


@pytest.mark.parametrize("mesh, h, angle, digits", [
    *(("tetrahedral", 20.0, *c) for c in ((0, 4), (37, 2))),
    *(("voxel", 10.0, *c) for c in ((0, 4), (30, 3), (37, 3), (12.5, 3), (30, 2), (37, 2), (12.5, 2)))])
@pytest.mark.parametrize("middle", [False, True])
def test_a_small_part_on_a_large_one_takes_a_load_as_typed(mesh, h, middle, angle, digits):
    """1000 N straight down on a foot, typed with two to four decimals, is up to 0.007 N to the side. The further the
    model outweighed the foot, the less of that it took to be refused. The foot is squashed by F L / (A E)."""
    solids, contacts, held, top, up = foot_on_bed(angle=angle, middle=middle)
    force = np.round(-1000 * up, digits) + (0 if angle else np.array([1e-4, 0, 0]))
    r = solve_contacts(mesh, solids, contacts, held, (top, tuple(force)), h)
    assert r["reaction"] == pytest.approx(list(1000 * up), abs=0.02)
    if not angle:
        columns = 1000 * 20 / (400 * 200000)
        assert columns < r["max_displacement"] < columns + (3 if middle else 2) * dent(1000, 20, 200000, 0.29)


@pytest.mark.parametrize("bed", [40, 300])
@pytest.mark.parametrize("h, scale", [(10.0, 1.0), (5.0, 1.0), (1.0, 0.1), (100.0, 10.0)])
def test_how_far_to_the_side_a_load_may_point(bed, h, scale):
    """A hundred thousandth of it, whatever the foot stands on, the mesh and the size."""
    if bed == 300 and h == 5.0:
        h = 7.0
    solids, contacts, held, top, _up = foot_on_bed(bed, scale=scale)
    r = solve_contacts("voxel", solids, contacts, held, (top, (0.009, 0, -1000)), h)
    assert r["reaction"][2] == pytest.approx(1000, abs=1e-3)
    for side_force in (0.011, 0.1, 10):
        with pytest.raises(ValueError, match=r"body 2 is not held: the loads make it slide along \[1, 0, 0\]"):
            solve_contacts("voxel", solids, contacts, held, (top, (side_force, 0, -1000)), h)


@pytest.mark.parametrize("mesh, h", [("tetrahedral", 10.0), ("voxel", 5.0)])
@pytest.mark.parametrize("bed", [20, 200])
def test_the_edge_a_part_tips_over_is_sharp(mesh, h, bed):
    """A block with its middle a thousandth of a millimetre past the edge of the plate under it tips, and one that far
    inside does not, also when the plate is much larger."""
    for miss in (-0.001, 0.001):
        low = Pos(10 - bed / 2, 0, 0) * Box(bed, bed, 20, align=LOW)  # (its edge is at x = 10)
        high = Pos(10 + miss, 0, 20) * Box(40, 20, 20, align=LOW)
        study = (mesh, (low, high), [(side(low, 1), side(high, -1))], [side(low, -1)], (side(high, 1), (0, 0, -1000)), h)
        if miss < 0:
            assert solve_contacts(*study)["reaction"] == pytest.approx([0, 0, 1000], abs=1e-3)
        else:
            with pytest.raises(ValueError, match="body 2 is not held: the loads make it turn or tip over"):
                solve_contacts(*study)


@pytest.mark.parametrize("mesh, plate, kind", [("tetrahedral", 40, "roller"), *(("voxel", p, k) for p in (40, 120) for k in ("roller", "ball"))])
def test_how_far_off_its_middle_a_roller_may_be_loaded(mesh, plate, kind):
    """A hundredth of an element, 0.03 mm here, whatever plate it is on: its load is no better placed than that. It was
    refused at 0.01 mm, and on the larger plate at 0.003."""
    from build123d import Rot, Sphere
    low = Box(plate, plate, 10, align=LOW)
    whole = Pos(0, 0, 18) * (Sphere(8) if kind == "ball" else Rot(90, 0, 0) * Cylinder(8, 20))
    for off in (0.003, 0.01, 0.028, 0.033, 0.3):
        top = (whole & Pos(off, 0, 10) * Box(10, 9 if kind == "ball" else 40, 12, align=LOW)).solids()[0]
        curve = min((f for f in top.faces() if f.geom_type.name != "PLANE"), key=lambda f: f.bounding_box().min.Z)
        study = (mesh, (low, top), [(side(low, 1), curve)], [side(low, -1)], (side(top, 1), (0, 0, -1000)), 3.0)
        if off < 0.03:
            r = solve_contacts(*study)
            assert r["reaction"] == pytest.approx([0, 0, 1000], abs=1e-3) and r["max_displacement"] < 0.05
        else:
            with pytest.raises(ValueError, match="body 2 is not held: the loads make it turn or tip over"):
                solve_contacts(*study)


@pytest.mark.parametrize("h", [4.0, 3.0, 2.5, 1.5])
@pytest.mark.parametrize("middle, wide", [(5, 10), (4, 7)])
def test_a_voxel_load_acts_at_the_middle_of_its_face(h, middle, wide):
    """A stiff block on soft springs, loaded on a boss off its middle, leans by the moment over the springs' own: F e /
    (k x^2), with x^2 the mean over n + 1 rows of springs h apart, h^2 ((n + 1)^2 - 1) / 12. The load used to act at the
    middle of the grid nodes near the face, which lie up to a cell beside it: up to 25% off here."""
    from build123d import Compound
    from openswx.analysis import fea
    low, high = Box(20, 20, 10, align=LOW), Pos(0, 0, 20) * Box(20, 20, 20, align=LOW)
    high = (high + Pos(middle, 0, 40) * Box(wide, 20, 6, align=LOW)).solids()[0]
    spring = {"a": side(low, 1), "b": side(high, -1), "kn": 2000.0, "kt": 2000.0, "axis": [0, 0, 1]}
    r = fea.solve_static(Compound([low, high]), {"elastic_modulus": 200000.0, "poisson": 0.0, "yield_strength": 350.0},
                         [side(low, -1)], [(side(high, 1), (0, 0, -100))], h, connectors=[spring])
    P, U = r["_grid"]["sys"]["coords"], r["_grid"]["U"]
    on = (P[:, 2] > 22) & (P[:, 2] < 38) & (np.abs(P[:, :2]).max(axis=1) < 9.9)
    lean = -np.polyfit(P[on, 0], U[on, 2], 1)[0]
    rows = math.ceil(20 / h - 1e-3) + 1
    assert lean == pytest.approx(100 * middle / (2000 * h ** 2 * (rows ** 2 - 1) / 12), rel=0.005)


def solve_loads(mesh, solids, contacts, fixed, loads, h):
    """As solve_contacts, with several loads."""
    from build123d import Compound
    from openswx.analysis import fea, fea_tet
    if mesh == "tetrahedral" and not fea_tet.available():
        pytest.skip("needs the tetrahedral mesher")
    solve = fea_tet.solve_static if mesh == "tetrahedral" else fea.solve_static
    return solve(Compound(list(solids)), {"elastic_modulus": 200000.0, "poisson": 0.29, "yield_strength": 350.0}, fixed, loads, h,
                 connectors=[{"a": a, "b": b, "axis": [*a.normal_at(a.center())], "contact": True} for a, b in contacts])


@pytest.mark.parametrize("mesh, h", [("tetrahedral", 6.0), ("voxel", 2.5)])
@pytest.mark.parametrize("kind", ["roller", "ball"])
def test_a_load_elsewhere_does_not_hold_a_roller(mesh, h, kind):
    """100 N on it, 1 mm off its middle, rolls it away, also when a post beside it carries 2000 N or the bed 100 kN: how
    far off it may be was taken from all loads together."""
    from build123d import Rot, Sphere
    bed, post = Box(40, 40, 10, align=LOW), Pos(100, 0, 0) * Box(20, 20, 20, align=LOW)
    whole = Pos(0, 0, 18) * (Sphere(8) if kind == "ball" else Rot(90, 0, 0) * Cylinder(8, 20))

    def study(off, *others):
        top = ((whole & Pos(0, 0, 10) * Box(30, 30, 14.5, align=LOW)) + Pos(off, 0, 24) * Box(4, 8, 5, align=LOW)).solids()[0]
        curve = max((f for f in top.faces() if f.geom_type.name != "PLANE"), key=lambda f: f.area)
        return (mesh, (bed, top, post), [(side(bed, 1), curve)], [side(bed, -1), side(post, -1)],
                [(side(top, 1), (0, 0, -100)), *others], h)
    on_post, on_bed = (side(post, 1), (0, 0, -2000)), (side(bed, 1, "X"), (0, 0, -1e5))
    for others in ((), (on_post,), (on_bed,)):
        with pytest.raises(ValueError, match="body 2 is not held: the loads make it turn or tip over"):
            solve_loads(*study(1.0, *others))
    r = solve_loads(*study(0.0, on_post))
    assert r["reaction"] == pytest.approx([0, 0, 2100], abs=1e-2)


@pytest.mark.parametrize("mesh, h", [("tetrahedral", 10.0), ("voxel", 5.0)])
@pytest.mark.parametrize("where", ["nowhere", "post", "bed", "squeezed"])
def test_a_sideways_load_counts_against_its_own_body(mesh, h, where):
    """0.0009 N of 100 N may be left over and 0.5 N not, whatever 100 kN do elsewhere, or pressing on the block itself from
    both sides: those cancel, and press it on nothing."""
    bed, foot, post = Box(60, 60, 20, align=LOW), Pos(0, 0, 20) * Box(20, 20, 20, align=LOW), Pos(100, 0, 0) * Box(20, 20, 20, align=LOW)
    others = {"nowhere": [], "post": [(side(post, 1), (0, 0, -1e5))], "bed": [(side(bed, 1, "X"), (0, 0, -1e5))],
              "squeezed": [(side(foot, 1, "Y"), (0, -1e5, 0)), (side(foot, -1, "Y"), (0, 1e5, 0))]}[where]
    for push in (0.0009, 0.5):
        study = (mesh, (bed, foot, post), [(side(bed, 1), side(foot, -1))], [side(bed, -1), side(post, -1)],
                 [(side(foot, 1), (push, 0, -100)), *others], h)
        if push < 0.001:
            total = 100 + (1e5 if where in ("post", "bed") else 0)
            assert solve_loads(*study)["reaction"][2] == pytest.approx(total, rel=1e-6)
        else:
            with pytest.raises(ValueError, match=r"body 2 is not held: the loads make it slide along \[1, 0, 0\]"):
                solve_loads(*study)


@pytest.mark.parametrize("mesh, h", [("tetrahedral", 10.0), ("voxel", 5.0)])
def test_a_load_that_comes_through_another_part_counts(mesh, h):
    """A slab with no load of its own on a cube, and a block with 1000 N on the slab: past the cube's edge by a thousandth
    of a millimetre it tips the slab. Inside, the slab is held, and stays so beside 100 kN on another part."""
    cube, slab = Box(20, 20, 20, align=LOW), Pos(5, 0, 20) * Box(50, 20, 10, align=LOW)
    post = Pos(100, 0, 0) * Box(20, 20, 20, align=LOW)
    for middle in (9.999, 10.001):
        block_ = Pos(middle, 0, 30) * Box(10, 10, 10, align=LOW)
        study = (mesh, (cube, slab, block_, post), [(side(cube, 1), side(slab, -1)), (side(slab, 1), side(block_, -1))],
                 [side(cube, -1), side(post, -1)], [(side(block_, 1), (0, 0, -1000)), (side(post, 1), (0, 0, -1e5))], h)
        if middle < 10:
            assert solve_loads(*study)["reaction"] == pytest.approx([0, 0, 101000], abs=1e-2)
        else:
            with pytest.raises(ValueError, match="body [23] is not held: the loads make it turn or tip over"):
                solve_loads(*study)


@pytest.mark.parametrize("small, held", [((0, 0, -10), True), ((0.003, 0, -10), False)])
def test_rounding_on_one_part_does_not_count_for_another(small, held):
    """Two feet on a bed, 100 kN and 10 N. 0.5 N to the side is five millionths of the large load and may stay. 0.003 N is
    more than a hundred thousandth of the small one: a load as small as that needs three more decimals."""
    bed = Box(120, 60, 20, align=LOW)
    feet = [Pos(x, 0, 20) * Box(20, 20, 20, align=LOW) for x in (-30, 30)]
    study = ("voxel", (bed, *feet), [(side(bed, 1), side(f, -1)) for f in feet], [side(bed, -1)],
             [(side(feet[0], 1), (0.5, 0, -1e5)), (side(feet[1], 1), small)], 5.0)
    if held:
        assert solve_loads(*study)["reaction"][2] == pytest.approx(100010, abs=1e-2)
    else:
        with pytest.raises(ValueError, match=r"body 3 is not held: the loads make it slide along \[1, 0, 0\]"):
            solve_loads(*study)


@pytest.mark.parametrize("mesh, sizes", [("tetrahedral", (10.0,)), ("voxel", (4.0, 5.0, 7.0))])
@pytest.mark.parametrize("angle", [5, 12.5, 30, 37])
def test_a_rounded_load_gives_the_same_stress_as_the_exact_one(mesh, sizes, angle):
    """What the rounding left over was held by the few nodes that keep a loose block in place, one of them in a cell that
    the block barely enters: 32,000 MPa instead of 57. The two forces differ by a hundred thousandth."""
    solids, contacts, held, top, up = foot_on_bed(60, angle)
    solids[1] = Pos(*(np.array([math.cos(math.radians(angle)), 0, -math.sin(math.radians(angle))]) * 3)) * Pos(0, 2, 0) * solids[1]
    top = max(solids[1].faces(), key=lambda f: np.array([*f.normal_at(f.center())]) @ up)
    contacts = [(contacts[0][0], max(solids[1].faces(), key=lambda f: -np.array([*f.normal_at(f.center())]) @ up))]
    for h in sizes:
        rounded, right = (solve_contacts(mesh, solids, contacts, held, (top, tuple(force)), h)
                          for force in (np.round(-1000 * up, 2), -1000 * up))
        assert rounded["max_von_mises"] == pytest.approx(right["max_von_mises"], rel=1e-3)
        assert rounded["max_displacement"] == pytest.approx(right["max_displacement"], rel=1e-3)
        assert np.abs(rounded["_grid"]["U"] - right["_grid"]["U"]).max() < 1e-3 * right["max_displacement"]


@pytest.mark.parametrize("mesh, h", [("tetrahedral", 8.0), ("voxel", 5.0)])
@pytest.mark.parametrize("kt", [0.0, 1e4])
@pytest.mark.parametrize("angle", [0, 25])
def test_a_spring_does_not_hold_up_the_two_blocks_it_joins(mesh, h, kt, angle):
    """Two blocks on a bed, 10 mm apart with a spring between their sides. The bed ends at x = -20 and the left one, from
    -40 to -10, carries 1000 N at -25: 5 mm past the edge, 5 N m. 100 N on the right one, 30 mm inside, are 3 N m
    against it: both tip, joined or not. 1000 N there are 30 N m, and they stand. The spring's ends are
    apart, and turning both together stretched it, as if it was tied to the ground."""
    from build123d import Rot
    turn = Rot(0, angle, 0)
    up, along = (np.array([*(turn * Pos(*p)).position]) for p in ((0, 0, 1), (1, 0, 0)))

    def end(sol, way):
        return max(sol.faces(), key=lambda f: np.array([*f.normal_at(f.center())]) @ way)
    bed, left, right = (turn * b for b in (Pos(10, 0, 0) * Box(60, 40, 20, align=LOW), Pos(-25, 0, 20) * Box(30, 24, 15, align=LOW),
                                           Pos(10, 0, 20) * Box(20, 20, 20, align=LOW)))
    from build123d import Compound
    from openswx.analysis import fea, fea_tet
    if mesh == "tetrahedral" and not fea_tet.available():
        pytest.skip("needs the tetrahedral mesher")
    solve = fea_tet.solve_static if mesh == "tetrahedral" else fea.solve_static
    joints = [{"a": end(bed, up), "b": end(b, -up), "axis": list(up), "contact": True} for b in (left, right)]
    joints.append({"a": end(left, along), "b": end(right, -along), "axis": list(along), "kn": 1e4, "kt": kt})
    study = lambda other: solve(Compound([bed, left, right]), {"elastic_modulus": 200000.0, "poisson": 0.29, "yield_strength": 350.0},  # noqa: E731
                                [end(bed, -up)], [(end(left, up), tuple(-1000 * up)), (end(right, up), tuple(-other * up))], h, connectors=joints)
    with pytest.raises(ValueError, match="is not held: the loads make it turn or tip over"):
        study(100)
    assert study(1000)["reaction"] == pytest.approx(list(2000 * up), abs=0.1)


# --- tolerances on drawings

@pytest.mark.parametrize("units", ["mm", "in"])
def test_a_drawing_shows_geometric_tolerances_finish_and_welds_as_typed(units):
    """Two decimal places turned a flatness of 0.005 into 0.01 and one of 0.0004 into 0. A roughness is in its own
    unit and a weld's size is text: neither changes with the drawing's units."""
    block("Plate", 60, 40, 5)
    call("set_units", {"units": units})
    call("drawing_new", {})
    for k, (tolerance, shown) in enumerate([(0.005, "0.005"), (0.0004, "0.0004"), (0.125, "0.125"), (0.1, "0.1"), (2, "2")]):
        gid = call("drawing_add_gdt", {"characteristic": "flatness", "tolerance": tolerance, "x": 200, "y": 40 + 10 * k})["gdt"]["id"]
        svg = call("create_drawing", {})["svg"]
        cells = re.findall(rf'<rect data-ann="{gid}"[^>]*/><text[^>]*>([^<]*)<', svg.replace("\n", ""))
        assert cells[1] == shown
    call("drawing_add_surface_finish", {"x": 200, "y": 100, "ra": 1.6})
    call("drawing_add_weld_symbol", {"x": 150, "y": 60, "leader": [140, 80], "size": "1/4", "length": "2-6"})
    svg = call("create_drawing", {})["svg"]
    assert ">Ra 1.6<" in svg and ">1/4<" in svg and ">2-6<" in svg


# --- statics: what the parts have to stand on

def joint(a, b, axis, kn, kt=0.0, **more):
    return {"a": a, "b": b, "axis": list(axis), "kn": kn, "kt": kt, **more}


def solve_study(mesh, solids, contacts, fixed, loads, h, joints=()):
    """As solve_loads, with springs and bolts too."""
    from build123d import Compound
    from openswx.analysis import fea, fea_tet
    if mesh == "tetrahedral" and not fea_tet.available():
        pytest.skip("needs the tetrahedral mesher")
    solve = fea_tet.solve_static if mesh == "tetrahedral" else fea.solve_static
    return solve(Compound(list(solids)), {"elastic_modulus": 200000.0, "poisson": 0.29, "yield_strength": 350.0}, fixed, loads, h,
                 connectors=[{"a": a, "b": b, "axis": [*a.normal_at(a.center())], "contact": True} for a, b in contacts] + list(joints))


def loaded_roller(off, bottom=0.0, kind="roller"):
    """Radius 8, resting at that height, with its load on a boss that far off its middle: (solid, round face)."""
    from build123d import Rot, Sphere
    whole = Pos(0, 0, bottom + 8) * (Sphere(8) if kind == "ball" else Rot(90, 0, 0) * Cylinder(8, 20))
    top = ((whole & Pos(0, 0, bottom) * Box(30, 30, 14.5, align=LOW)) + Pos(off, 0, bottom + 14) * Box(4, 8, 5, align=LOW)).solids()[0]
    return top, max((f for f in top.faces() if f.geom_type.name != "PLANE"), key=lambda f: f.area)


@pytest.mark.parametrize("mesh, h", [("tetrahedral", 6.0), ("voxel", 6.0)])
@pytest.mark.parametrize("where", ["bottom to top", "between the faces"])
def test_a_spring_that_only_pulls_down_does_not_stop_a_side_load(mesh, h, where):
    """A block on another, pressed on with 1000 N and held by a spring that has no stiffness across it. 300 N to the side
    disappeared: the reaction was 1000 N straight up, at a safety factor of 55."""
    low, high = Box(24, 24, 20, align=LOW), Pos(0, 0, 20) * Box(20, 20, 10, align=LOW)
    ends = (side(low, -1), side(high, 1)) if where == "bottom to top" else (side(low, 1), side(high, -1))
    study = lambda push: solve_study(mesh, (low, high), [(side(low, 1), side(high, -1))], [side(low, -1)],  # noqa: E731
                                     [(side(high, 1), (push, 0, -1000))], h, [joint(*ends, (0, 0, 1), 1e5)])
    assert study(0)["reaction"] == pytest.approx([0, 0, 1000], abs=1e-3)
    for push in (1, 50, 300):
        with pytest.raises(ValueError, match=r"body 2 is not held: the loads make it slide along \[1, 0, 0\]"):
            study(push)


@pytest.mark.parametrize("mesh, h", [("tetrahedral", 7.0), ("voxel", 4.0)])
@pytest.mark.parametrize("off", [0, 1, 3])
def test_a_load_on_the_slab_under_a_roller_does_not_hold_the_roller(mesh, h, off):
    """100 N that far off its middle, on a loose slab with 10 kN: the slab's load excused the roller's, which moved 1 to 6 mm."""
    bed, slab = Pos(0, 0, -8) * Box(90, 60, 8, align=LOW), Box(70, 40, 10, align=LOW)
    top, curve = loaded_roller(off, 10)
    study = (mesh, (bed, slab, top), [(side(bed, 1), side(slab, -1)), (side(slab, 1), curve)], [side(bed, -1)],
             [(side(top, 1), (0, 0, -100)), (side(slab, 1, "Y"), (0, 0, -5000)), (side(slab, -1, "Y"), (0, 0, -5000))], h)
    if off:
        with pytest.raises(ValueError, match="body 3 is not held: the loads make it turn or tip over"):
            solve_study(*study)
    else:
        assert solve_study(*study)["reaction"] == pytest.approx([0, 0, 10100], abs=1e-2)


@pytest.mark.parametrize("mesh, h", [("tetrahedral", 7.0), ("voxel", 4.0)])
@pytest.mark.parametrize("off", [0, 1, 3])
def test_pressing_on_its_ends_does_not_hold_a_roller(mesh, h, off):
    """A held wall at one end and a loose block with 5 kN at the other. Without friction they push along the roller, and
    nothing stops it from turning about itself."""
    bed, wall, pusher = Pos(0, 0, -8) * Box(60, 60, 8, align=LOW), Pos(0, -15, 0) * Box(30, 10, 20, align=LOW), Pos(0, 20, 0) * Box(14, 20, 14, align=LOW)
    top, curve = loaded_roller(off)

    def end(sol, way):
        return max((f for f in sol.faces() if f.geom_type.name == "PLANE" and way * f.normal_at().Y > 0.9), key=lambda f: f.area)
    study = (mesh, (bed, top, wall, pusher), [(side(bed, 1), curve), (end(wall, 1), end(top, -1)), (end(pusher, -1), end(top, 1)),
                                             (side(bed, 1), side(pusher, -1))], [side(bed, -1), side(wall, -1)],
             [(side(top, 1), (0, 0, -100)), (side(pusher, 1), (0, 0, -100)), (side(pusher, 1, "Y"), (0, -5000, 0))], h)
    if off:
        with pytest.raises(ValueError, match="body 2 is not held: the loads make it turn or tip over"):
            solve_study(*study)
    else:
        assert solve_study(*study)["reaction"] == pytest.approx([0, 5000, 200], abs=1e-2)


@pytest.mark.parametrize("part, stands", [(0.009, True), (0.0125, False)])
@pytest.mark.parametrize("turn", [(0, 0, 0), (25, 35, -40), (45, 0, 45)])
def test_the_hundredth_of_an_element_is_the_same_at_any_angle(turn, part, stands):
    """A ball may be loaded that part of an element off its middle; set at an angle it was 1.4 times as much."""
    from build123d import Location
    place, h = Location((3, 4, 5), turn), 4.0
    bed = Pos(0, 0, -8) * Box(40, 40, 8, align=LOW)
    top, curve = loaded_roller(part * h, kind="ball")
    down = tuple((place * Pos(0, 0, -100)).position - place.position)
    study = ("voxel", (place * bed, place * top), [(place * side(bed, 1), place * curve)], [place * side(bed, -1)], [(place * side(top, 1), down)], h)
    if stands:
        assert solve_study(*study)["reaction"] == pytest.approx([-c for c in down], abs=5e-3)
    else:
        with pytest.raises(ValueError, match="body 2 is not held: the loads make it turn or tip over"):
            solve_study(*study)


@pytest.mark.parametrize("off", [0, 2])
def test_a_plate_on_a_round_post_stands_only_on_its_top(off):
    """A plate over a held bar of radius 20. Loaded 2 mm to the side it tilts, and slides off: contact has no friction."""
    from build123d import Rot
    bar = (Pos(0, 0, 0) * Rot(90, 0, 0) * Cylinder(20, 20) & Pos(0, 0, 5) * Box(60, 60, 30, align=LOW)).solids()[0]
    curve = next(f for f in bar.faces() if f.geom_type.name == "CYLINDER")
    plate = (Pos(0, 0, 20) * Box(30, 16, 5, align=LOW) + Pos(off, 0, 25) * Box(4, 8, 4, align=LOW)).solids()[0]
    study = ("voxel", (bar, plate), [(side(plate, -1), curve)], [side(bar, -1)], [(side(plate, 1), (0, 0, -100))], 2.5)
    if off:
        with pytest.raises(ValueError, match="body 2 is not held: the loads make it turn or tip over"):
            solve_study(*study)
    else:
        assert solve_study(*study)["reaction"] == pytest.approx([0, 0, 100], abs=1e-3)


@pytest.mark.parametrize("off", [2.0, 5.4])
def test_a_wide_dome_rocks_until_it_stands(off):
    """Radius 109 on a plate, its load at most 21 mm up: it stands off R / (R - 21) = 1.24 off from its middle, which is well
    inside the dome."""
    from build123d import Sphere
    dome = (Pos(0, 0, 119) * Sphere(109) & Pos(0, 0, 10) * Box(28, 28, 17.6, align=LOW)).solids()[0]
    dome = (dome + Pos(off, 0, 25.6) * Box(4, 8, 5, align=LOW)).solids()[0]
    curve = next(f for f in dome.faces() if f.geom_type.name == "SPHERE")
    plate = Box(60, 60, 10, align=LOW)
    r = solve_study("voxel", (plate, dome), [(side(plate, 1), curve)], [side(plate, -1)], [(side(dome, 1), (0, 0, -43))], 4.0)
    assert r["reaction"] == pytest.approx([0, 0, 43], abs=1e-4)


@pytest.mark.parametrize("turn, h", [((17, 33, -41), 4.0), ((20, -10, 5), 3.0), ((20, -10, 5), 3.5)])
def test_a_load_on_a_small_tilted_face_in_the_voxel_mesh(turn, h):
    """10 N on a boss of 6 x 8 mm. Set at an angle, part of it was put on voxels with next to nothing in them: 0.004, 51 and
    90 mm. The beam bends by F l^3 / (48 E I) = 1e-4 mm if it only stands on its ends."""
    from build123d import Location
    place = Location((3, 4, 5), turn)
    low, high = Box(30, 30, 15, align=LOW), (Pos(0, 0, 15) * Box(44, 20, 8, align=LOW) + Pos(5, 0, 23) * Box(6, 8, 4, align=LOW)).solids()[0]
    down = tuple((place * Pos(0, 0, -10)).position - place.position)
    try:
        r = solve_study("voxel", (place * low, place * high), [(place * side(low, 1), place * side(high, -1))], [place * side(low, -1)],
                        [(place * side(high, 1), down)], h)
    except ValueError as e:
        assert "so there is no result to give" in str(e)
        return
    assert r["max_displacement"] < 1e-3
    assert r["reaction"] == pytest.approx([-c for c in down], abs=1e-3)


@pytest.mark.parametrize("decimals, down", [(2, 10), (2, 1000), (4, 10)])
def test_loads_that_cancel_but_for_their_rounding(decimals, down):
    """1000 N against three times 333.33: 0.01 N is left over, and each of the three may be off by half of its last decimal."""
    bed, block_ = Pos(0, 0, -8) * Box(60, 60, 8, align=LOW), Box(20, 30, 20, align=LOW)
    for y in (-10, 0, 10):
        block_ = block_ + Pos(11, y, 0) * Box(2, 6, 20, align=LOW)
    block_ = block_.solids()[0]
    ends = [f for f in block_.faces() if f.normal_at(f.center()).X > 0.9 and abs(f.center().X - 12) < 1e-6]
    loads = [(side(block_, 1), (0, 0, -down)), (side(block_, -1, "X"), (1000, 0, 0)), *((f, (-round(1000 / 3, decimals), 0, 0)) for f in ends)]
    r = solve_study("voxel", (bed, block_), [(side(bed, 1), side(block_, -1))], [side(bed, -1)], loads, 5.0)
    assert r["reaction"] == pytest.approx([0, 0, down], abs=0.02)


@pytest.mark.parametrize("preload", [0, 1000])
def test_a_joint_on_too_few_nodes_gives_an_error_and_not_a_wrong_reaction(preload):
    """A bolt in a 3 mm hole in 8 mm voxels ties one line of nodes, and the block can swing on it. 10 N to the side came out as a
    reaction of 95 N."""
    hole = lambda z, high: Pos(0, 0, z) * Cylinder(1.5, high, align=LOW)  # noqa: E731
    low, high = (Box(30, 30, 20, align=LOW) - hole(0, 20)).solids()[0], (Pos(0, 0, 22) * Box(30, 30, 10, align=LOW) - hole(22, 10)).solids()[0]
    walls = [next(f for f in b.faces() if f.geom_type.name == "CYLINDER") for b in (low, high)]
    study = lambda h: solve_study("voxel", (low, high), [], [side(low, -1)], [(side(high, 1, "X"), (10, 0, -100))], h,  # noqa: E731
                                  [joint(*walls, (0, 0, 1), 1e5, 1e5, preload=preload)])
    with pytest.raises(ValueError, match="do not balance in the solution|is not held"):
        study(8.0)
    assert study(3.0)["reaction"] == pytest.approx([-10, 0, 100], abs=1e-3)


@pytest.mark.parametrize("mesh, h", [("tetrahedral", 8.0), ("voxel", 5.0)])
@pytest.mark.parametrize("safety", [0.97, 1.03, 3.0])
def test_a_block_kept_from_tipping_by_its_neighbour_across_a_gap(mesh, h, safety):
    """1000 N acts 5 mm past the edge of the bed, and a spring joins the block to one 30 mm on, whose load keeps it down with
    5000 N mm over the 50 mm from the edge to its middle. A spring pulled across by ends that lie apart left a couple to the
    ground: with 3% to spare the block was refused, or leaned over by 11 mm."""
    bed, left = Pos(0, 0, 0) * Box(80, 40, 20, align=LOW), Pos(-45, 0, 20) * Box(30, 24, 15, align=LOW)
    right, need = Pos(10, 0, 20) * Box(20, 20, 20, align=LOW), 5000 / 50 * safety
    study = (mesh, (bed, left, right), [(side(bed, 1), side(left, -1)), (side(bed, 1), side(right, -1))], [side(bed, -1)],
             [(side(left, 1), (0, 0, -1000)), (side(right, 1), (0, 0, -need))], h, [joint(side(left, 1, "X"), side(right, -1, "X"), (1, 0, 0), 1e5, 1e5)])
    if safety < 1:
        with pytest.raises(ValueError, match="is not held: the loads make it turn or tip over"):
            solve_study(*study)
    else:
        r = solve_study(*study)
        assert r["reaction"] == pytest.approx([0, 0, 1000 + need], abs=1e-2)
        assert r["max_displacement"] < 0.05


@pytest.mark.parametrize("past", [False, True])
@pytest.mark.parametrize("large", [1e3, 1e7])
def test_a_small_load_beside_a_very_large_one_is_judged_by_itself(large, past):
    """A slab without a load of its own carries a block with the large load. A small block with 0.001 N stands on the bed, or on
    the slab with its middle 2 mm past the edge, where it tips over."""
    bed, slab = Pos(0, 0, -8) * Box(120, 60, 8, align=LOW), Pos(-20, 0, 0) * Box(60, 40, 10, align=LOW)
    block, small = Pos(-20, 0, 10) * Box(20, 20, 10, align=LOW), Pos(*((12, 0, 10) if past else (45, 0, 0))) * Box(12, 12, 6, align=LOW)
    study = ("voxel", (bed, slab, block, small), [(side(bed, 1), side(slab, -1)), (side(slab, 1), side(block, -1)),
             (side(slab if past else bed, 1), side(small, -1))], [side(bed, -1)], [(side(block, 1), (0, 0, -large)), (side(small, 1), (0, 0, -1e-3))], 5.0)
    if past:
        with pytest.raises(ValueError, match="body 4 is not held: the loads make it turn or tip over"):
            solve_study(*study)
    else:
        assert solve_study(*study)["reaction"][2] == pytest.approx(large + 1e-3, abs=1e-8 * large, rel=0)


@pytest.mark.parametrize("size", [0.05, 1.0, 50.0])
@pytest.mark.parametrize("load", [1e-3, 1e3, 1e7])
def test_the_edge_is_where_it_is_at_any_size_and_load(size, load):
    """Blocks of 1 mm to 2 m. The load is a hundredth of the block inside the edge, or as far outside."""
    from openswx.analysis.statics import Study

    def study(x, others=()):
        """A 20 x 20 plate, held, and a block on it with its load at x; the edge is at 10."""
        def corners(x0, x1, z0, z1):
            return np.array([(x, y, z) for x in (x0, x1) for y in (-10, 10) for z in (z0, z1)], float) * size
        coords = np.vstack([corners(-10, 10, 0, 20), corners(-10, 30, 20, 40)])
        body, F = np.repeat([0, 1], 8), np.zeros((16, 3))
        top = np.array([9, 11, 13, 15])  # (the four at z = 40, two at x = -10 and two at 30)
        F[top, 2] = -load * np.array([(30 - x) / 80] * 2 + [(x + 10) / 80] * 2)
        from scipy.sparse import csr_matrix
        points = np.array([(x_, y, 20.0) for x_ in (-10, 10) for y in (-10, 10)]) * size
        rows, cols, vals = [], [], []
        for k, p in enumerate(points):  # each corner of the overlap, in the edges of both bodies through it
            for nodes, sign in ((np.nonzero((body == 0) & (coords[:, 2] > 19 * size))[0], -1), (np.nonzero((body == 1) & (coords[:, 2] < 21 * size))[0], 1)):
                line = nodes[np.abs(coords[nodes, 1] - p[1]) < 1e-9 * size]
                lo, hi = coords[line, 0]
                for node, w in zip(line, ((hi - p[0]) / (hi - lo), (p[0] - lo) / (hi - lo))):
                    rows.append(k)
                    cols.append(3 * node + 2)
                    vals.append(sign * w)
        contact = {"B": csr_matrix((vals, (rows, cols)), shape=(4, 48)), "at": points, "gap": np.zeros(4),
                   "pairs": [{"rows": slice(0, 4), "bodies": [0, 1], "faces": (None, None), "ax": np.array([0, 0, 1.0]), "round": False,
                              "first": np.ones(4, bool)}]}
        return Study(coords, body, ["plate", "block"], np.arange(0, 8, 2), [], F.ravel(), [(1, np.array([x, 0, 40.0]) * size, np.array([0, 0, -load]))],
                     4 * size, contact)
    F = study(9.8).balance().reshape(-1, 3)
    assert F[8:].sum(axis=0) == pytest.approx([0, 0, -load], rel=1e-9, abs=1e-9 * load)
    with pytest.raises(ValueError, match="block is not held: the loads make it turn or tip over"):
        study(10.2).balance()


def test_a_result_that_something_else_holds_up_is_an_error():
    """The forces are added up after the solution: a hundredth of the load on a node that nothing holds is not let pass."""
    from openswx.analysis.statics import Study
    coords = np.array([(x, y, z) for x in (0, 10) for y in (0, 10) for z in (0, 10)], float)
    F, left = np.zeros((8, 3)), np.zeros((8, 3))
    F[1::2, 2], left[::2, 2] = -25, 25
    study = Study(coords, np.zeros(8, int), ["block"], [0, 2, 4, 6], [], F.ravel(), [(0, np.array([5, 5, 10.0]), np.array([0, 0, -100.0]))], 5.0)
    none = np.zeros(24)
    assert study.check_result(none, left.ravel(), none) == pytest.approx([0, 0, 100])
    left[0, 2], left[1, 2] = 24, 1
    with pytest.raises(ValueError, match="the forces on block do not balance in the solution"):
        study.check_result(none, left.ravel(), none)


@pytest.mark.parametrize("value, size, error", [(866.03, 1000, 0.005), (-0.5, 10, 0.01), (0.0, 1e5, 1e-7), (1e5, 1e5, 1e-7),
                                                (866.0254037844386, 1000, 1e-9)])
def test_how_far_off_a_typed_number_may_be(value, size, error):
    """Half of its last decimal, and at most a thousandth of the load. Zero, a whole number and a computed one are exact."""
    from openswx.analysis.statics import typed_error
    assert typed_error(value, size) == pytest.approx(error, rel=1e-6)


# --- pushes are spread as finely as the mesh is, and loads over the face itself


@pytest.mark.parametrize("kind, h, near", [("plain", 6.0, 0.15), ("plain", 2.5, 0.15), ("tilted", 6.0, 0.3), ("near the edge", 6.0, 0.25),
                                           ("on a larger one", 6.0, 0.35)])
def test_the_stress_at_a_hole_in_a_contact_is_about_that_of_one_piece(kind, h, near):
    """Two plates pressed together at the wall of a hole, cut through its middle. They do not part, so the peak is about the
    same with the plates bonded. The contact pushed at points half an element apart, on the much smaller elements round the
    hole, and the peak was seven times as high here."""
    from build123d import Compound, Location
    from openswx.analysis import fea_tet
    if not fea_tet.available():
        pytest.skip("needs the tetrahedral mesher")
    corner, place = (Align.MIN,) * 3, Location((3, 4, 5), (23, -37, 51)) if kind == "tilted" else Location()
    hole = Pos(3.7 if kind == "near the edge" else 4.5, 0, 0) * Cylinder(3, 40)
    low = (Pos(-4, 0, 0) * Box(17, 9, 4, align=corner) if kind == "on a larger one" else Box(9, 9, 4, align=corner)) - hole
    low, high = (place * b.solids()[0] for b in (low, Pos(0, 0, 4) * Box(9, 9, 4, align=corner) - hole))
    up = np.array([*((place * Pos(0, 0, 1)).position - place.position)])

    def end(solid, way):
        return max((f for f in solid.faces() if f.geom_type.name == "PLANE"), key=lambda f: way * np.array([*f.center()]) @ up)

    def wall(solid):
        return next(f for f in solid.faces() if f.geom_type.name == "CYLINDER")
    a, b = end(low, 1), end(high, -1)
    contact, bonded = (fea_tet.solve_static(
        Compound([low, high]), {"elastic_modulus": 200000.0, "poisson": 0.29, "yield_strength": 350.0}, [end(low, -1)],
        [(wall(high), tuple(-1000 * up)), (wall(low), tuple(1000 * up))], h, connectors=c)["max_von_mises"]
        for c in ([{"a": a, "b": b, "axis": [*up], "contact": True}], None))
    assert contact == pytest.approx(bonded, rel=near)


@pytest.mark.parametrize("h", [4.0, 1.7])
def test_contact_points_stand_for_the_area_they_are_on(h):
    """Two 20 x 20 plates that share 14 x 20 mm, less a hole of radius 3 in one: the points' areas add up to that, and their middle
    is its middle."""
    from openswx.analysis.fea import contact_points
    low, high = (Box(20, 20, 5, align=LOW) - Pos(4, 2, 0) * Cylinder(3, 20)).solids()[0], Pos(6, 0, 5) * Box(20, 20, 5, align=LOW)
    c = contact_points({"a": side(low, 1), "b": side(high, -1), "axis": [0, 0, 1]}, h)
    area, hole = c["stiff"] * h, 9 * math.pi
    assert area.sum() == pytest.approx(280 - hole, rel=1e-3)
    assert area @ c["a"][:, :2] / area.sum() == pytest.approx([(3 * 280 - 4 * hole) / (280 - hole), -2 * hole / (280 - hole)], abs=2e-3)


def test_closing_a_few_more_contact_points_solves_the_same_equations():
    """The matrix is not factored anew for a few points that open or close: against a dense solution of the whole."""
    from scipy.sparse import csr_matrix, diags
    from openswx.analysis.fea import Closing, _sym_lu
    rng = np.random.default_rng(3)
    base, B, k = diags(rng.uniform(1, 3, 60)).tocsr(), csr_matrix(rng.normal(size=(40, 60))), rng.uniform(1, 30, 40)
    solver, factors = Closing(base, B, k, lambda A: factors.append(1) or _sym_lu(A)), []
    closed = rng.random(40) < 0.5
    for _ in range(12):
        b = rng.normal(size=60)
        whole = base.toarray() + B[closed].T.toarray() @ np.diag(k[closed]) @ B[closed].toarray()
        assert solver.solve(closed, b) == pytest.approx(np.linalg.solve(whole, b), rel=1e-7, abs=1e-9)
        closed = closed ^ (rng.random(40) < 0.05)
    assert len(factors) < 6


def test_the_old_factor_is_gone_before_a_new_one_is_made():
    """The two together took twice the memory: 4.3 GB for two plates with a hole."""
    import weakref
    from scipy.sparse import csr_matrix, identity
    from openswx.analysis.fea import Closing, _sym_lu
    made = []

    class Factor:
        def __init__(self, A):
            assert not [f for f in made if f() is not None]
            made.append(weakref.ref(self))
            self.solve = _sym_lu(A).solve
    n = 300  # (every point opens or closes at once: more than are put into a solution)
    solver, closed = Closing(identity(n, format="csr"), csr_matrix(identity(n)), np.ones(n), Factor), np.zeros(n, bool)
    for _ in range(4):
        assert solver.solve(closed, np.ones(n)) == pytest.approx(np.where(closed, 0.5, 1.0))
        closed = ~closed
    assert len(made) == 4


@pytest.mark.parametrize("shape", ["hole", "boss", "countersink"])
@pytest.mark.parametrize("kind", ["contact", "spring"])
def test_a_voxel_load_on_a_face_that_goes_all_the_way_round(kind, shape):
    """The middle of such a face is on its axis, not on the face, and the study stopped there. 1000 N on a spring of 100,000 N/mm
    is 0.01 mm, and the 30 mm block and its boss squash by little more."""
    from build123d import Cone
    bed, block = Box(40, 40, 10, align=LOW), Pos(0, 0, 10) * Box(30, 30, 20, align=LOW)
    top = {"hole": block - Pos(0, 0, 10) * Cylinder(5, 20, align=LOW), "boss": block + Pos(0, 0, 30) * Cylinder(6, 10, align=LOW),
           "countersink": block - Pos(0, 0, 24) * Cone(3, 9, 6, align=LOW)}[shape].solids()[0]
    face = next(f for f in top.faces() if f.geom_type.name in ("CYLINDER", "CONE"))
    pair = (side(bed, 1), min((f for f in top.faces() if f.geom_type.name == "PLANE"), key=lambda f: f.center().Z))
    r = solve_study("voxel", (bed, top), [pair] if kind == "contact" else [], [side(bed, -1)], [(face, (0, 0, -1000))], 4.0,
                    [] if kind == "contact" else [joint(*pair, (0, 0, 1), 1e5, 1e5)])
    assert r["reaction"] == pytest.approx([0, 0, 1000], abs=1e-3)
    spring = 0.01 if kind == "spring" else 0.0
    assert spring < r["max_displacement"] < spring + 0.003


@pytest.mark.parametrize("h", [2.5, 2.7])
def test_a_load_on_a_tilted_part_in_the_voxel_mesh_stays_out_of_nearly_empty_cells(h):
    """Two 20 mm cubes at an angle to the grid under 4000 N shorten by F L / (A E) = 0.002 mm. The load was put on every node
    near the face, some with next to nothing behind them, and those went 0.03 and 0.2 mm."""
    from build123d import Location
    place = Location((3, 4, 5), (23, -37, 51))
    low, high = Box(20, 20, 20, align=LOW), Pos(0, 0, 20) * Box(20, 20, 20, align=LOW)
    down = np.array([*((place * Pos(0, 0, -1)).position - place.position)])
    r = solve_study("voxel", (place * low, place * high), [(place * side(low, 1), place * side(high, -1))], [place * side(low, -1)],
                    [(place * side(high, 1), tuple(4000 * down))], h)
    assert 0.0015 < r["max_displacement"] < 0.008


@pytest.mark.parametrize("h", [6.0, 5.0])
@pytest.mark.parametrize("off", [0, 5, 10, 18])
def test_a_ring_foot_holds_a_load_inside_the_ring_in_a_coarse_mesh(h, off):
    """It touches along a circle of radius 15. Elements as wide as the ring saw little of that, and it tipped with its load 5 mm
    off the middle; 18 mm is outside."""
    from build123d import Torus
    bed = Box(80, 60, 10, align=LOW)
    ring = Pos(0, 0, 13) * Torus(15, 3) & Pos(0, 0, 10) * Box(60, 60, 3, align=LOW)
    foot = (ring + Pos(0, 0, 13) * Cylinder(17, 6, align=LOW) + Pos(off, 0, 18) * Box(6, 6, 6, align=LOW)).solids()[0]
    curve = max((f for f in foot.faces() if f.geom_type.name == "TORUS"), key=lambda f: f.area)
    study = ("voxel", (bed, foot), [(side(bed, 1), curve)], [side(bed, -1)], [(side(foot, 1), (0, 0, -1000))], h)
    if off < 15:
        assert solve_study(*study)["reaction"] == pytest.approx([0, 0, 1000], abs=1e-3)
    else:
        with pytest.raises(ValueError, match="body 2 is not held: the loads make it turn or tip over"):
            solve_study(*study)


@pytest.mark.parametrize("force, digits, stands", [(1, 3, True), (100, 2, True), (1, 1, False)])
def test_a_small_load_typed_with_few_decimals(force, digits, stands):
    """Straight down on a foot at 37 degrees. 1 N with three decimals is off by up to half a thousandth. With one it is two
    hundredths off, a slide as far as anyone can tell, and the error says how to give a load along the face's normal."""
    solids, contacts, held, top, up = foot_on_bed(angle=37)
    study = ("voxel", solids, contacts, held, [(top, tuple(np.round(-force * up, digits)))], 10.0)
    if stands:
        assert solve_study(*study)["reaction"] == pytest.approx(list(force * up), abs=2e-3 * force)
    else:
        with pytest.raises(ValueError, match="slide along .* give it as a magnitude"):
            solve_study(*study)


@pytest.mark.parametrize("angle", [0, 30, 45, 90])
def test_the_outline_of_points_on_one_line_is_its_two_ends(angle):
    """With the round-off of a tilted part in them one end came out twice, and a shaft that lies in a groove tipped over."""
    from openswx.analysis.statics import outline
    rng, turn = np.random.default_rng(1), math.radians(angle)
    for _ in range(200):
        line = np.outer(np.linspace(-15, 15, 11), [math.cos(turn), math.sin(turn)]) + rng.uniform(-10, 10, 2)
        ends = outline(line + rng.uniform(-1e-14, 1e-14, line.shape))
        assert {0, 10} <= set(ends.tolist())


# --- parts that balance only because the loads may be off a little


def pressed(mesh, down, left, right, turn=(0, 0, 0), digits=None):
    """A 30 mm block on a held plate with 1000 N down, and these forces on its two sides (N), all of it turned."""
    from build123d import Location
    place = Location((3, 4, 5), turn)
    bed, block = place * Box(60, 40, 10, align=LOW), place * (Pos(0, 0, 10) * Box(30, 30, 20, align=LOW))
    x, z = (np.array([*(place * Pos(*e)).position - place.position]) for e in ((1, 0, 0), (0, 0, 1)))

    def end(solid, way, axis):
        return max(solid.faces(), key=lambda f: way * np.array([*f.center()]) @ axis)
    loads = [(end(block, 1, z), -down * z), (end(block, -1, x), left * x), (end(block, 1, x), -right * x)]
    loads = [(f, tuple(v if digits is None else np.round(v, digits))) for f, v in loads if np.linalg.norm(v)]
    return solve_study(mesh, (bed, block), [(end(bed, 1, z), end(block, -1, z))], [end(bed, -1, z)], loads, 6.0 if mesh == "tetrahedral" else 4.0)


@pytest.mark.parametrize("mesh", ["tetrahedral", "voxel"])
def test_a_part_that_only_just_balances_is_named_with_what_is_left(mesh):
    """100.5 N against 100.4: 0.1 N is left, which could be rounding and could be meant."""
    assert re.search(r"body 2 \(0\.1 N\)", pressed(mesh, 1000, 100.5, 100.4)["warning"])


def test_a_lever_that_only_just_balances_is_named_with_the_moment_left():
    """The two ends of a beam on a round support, 195 mm out, carry 100.5 and 100.4 N: 0.1 x 195 = 19.5 N mm are left. A load
    0.02 mm off the middle of a roller leaves 1000 x 0.02 = 20 N mm."""
    from build123d import Rot
    bed, beam = Box(60, 40, 10, align=LOW), Pos(0, 0, 18) * Rot(90, 0, 0) * Cylinder(8, 20) + Pos(0, 0, 20) * Box(400, 20, 10, align=LOW)
    beam = (beam + Pos(-195, 0, 30) * Box(10, 20, 5, align=LOW) + Pos(195, 0, 30) * Box(10, 20, 5, align=LOW)).solids()[0]
    ends = sorted((f for f in beam.faces() if abs(f.center().Z - 35) < 1e-6), key=lambda f: f.center().X)
    curve = max((f for f in beam.faces() if f.geom_type.name == "CYLINDER"), key=lambda f: f.area)
    r = solve_study("voxel", (bed, beam), [(side(bed, 1), curve)], [side(bed, -1)], [(ends[0], (0, 0, -100.5)), (ends[1], (0, 0, -100.4))], 10.0)
    assert float(re.search(r"body 2 \((\S+) N mm\)", r["warning"])[1]) == pytest.approx(19.5, abs=0.6)
    roller, curve = loaded_roller(0.02, 10.0)
    r = solve_study("voxel", (bed, roller), [(side(bed, 1), curve)], [side(bed, -1)], [(side(roller, 1), (0, 0, -1000))], 3.0)
    assert float(re.search(r"body 2 \((\S+) N mm\)", r["warning"])[1]) == pytest.approx(20, abs=1)


@pytest.mark.parametrize("mesh", ["tetrahedral", "voxel"])
@pytest.mark.parametrize("turn, digits", [((0, 0, 0), None), ((23, -37, 51), None), ((23, -37, 51), 3), ((23, -37, 51), 2)])
def test_an_ordinary_study_has_no_such_warning(mesh, turn, digits):
    """What the decimals of a load on a tilted face leave over is always there, and is not said."""
    assert "warning" not in pressed(mesh, 1000, 100.5, 100.5, turn, digits)


@pytest.mark.parametrize("command", ["simulation_run", "frequency_run", "buckling_run", "simulation_convergence"])
def test_a_study_that_runs_out_of_memory_says_what_to_do(command, monkeypatch):
    from openswx.analysis import fea, fea_tet

    def full(*_a, **_k):
        raise MemoryError("Unable to allocate 3.1 GiB")
    for module in (fea, fea_tet):
        for name in ("solve_static", "solve_modal", "solve_buckling"):
            monkeypatch.setattr(module, name, full)
    S.call("new_part", {"name": "Bar"})
    sketch = S.call("create_sketch", {"plane": "Front"})["sketch"]
    S.call("sketch_rectangle", {"sketch": sketch, "corner1": [0, 0], "corner2": [10, 10]})
    S.call("extrude", {"sketch": sketch, "depth": 40})
    S.call("set_material", {"name": "AISI 1020"})
    ends = {round(f["normal"][2]): f["id"] for f in S.call("get_topology", {})["faces"] if abs(f["normal"][2]) > 0.99}
    S.call("simulation_add_fixture", {"face": ends[-1]})
    S.call("simulation_add_force", {"face": ends[1], "force": [0, 0, -100]})
    with pytest.raises(S.CommandError, match="not enough memory.*larger element_size"):
        S.call(command, {})
