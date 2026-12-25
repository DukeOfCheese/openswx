"""Tests: sketch (split out of the former test_core.py; shared helpers in core_helpers.py)."""
from core_helpers import *  # noqa: F401,F403


def test_reference_plane_sketch():
    S.new_part()
    S.reference_plane("Top", offset=30)
    sk = S.create_sketch("Plane1")["sketch"]
    S.sketch_circle(sk, [0, 0], 5)
    S.extrude(sk, depth=10)
    bb = S.get_mass_properties()["bounding_box"]
    assert bb["min"][1] == pytest.approx(30) and bb["max"][1] == pytest.approx(40)


def test_sketch_offset_mirror_fillet():
    s = Sketch()
    lines = s.add_rectangle([0, 0], [40, 20])
    s.offset_entities(lines, 5)
    assert s.profiles(STD_PLANES["Front"])[0].area == pytest.approx(50 * 30 - 40 * 20)
    s = Sketch()
    lines = s.add_rectangle([0, 0], [40, 20])
    s.fillet_corner(s.entities[lines[0]]["p2"], 5)
    assert s.solve()["state"] == "under_defined"
    assert s.profiles(STD_PLANES["Front"])[0].area == pytest.approx(800 - (25 - PI * 25 / 4))
    s = Sketch()
    cl = s.add_centerline([0, -10], [0, 30])
    c = s.add_circle([10, 5], 3)
    m = s.mirror_entities([c], cl)
    s.solve()
    assert s.points[s.entities[m[0]]["c"]] == pytest.approx([-10, 5], abs=1e-7)


def test_sketch_trim_extend():
    s = Sketch()
    h = s.add_line([0, 0], [100, 0])
    s.add_line([30, -10], [30, 10])
    s.add_line([70, -10], [70, 10])
    pieces = s.trim(h, [50, 0])  # remove the middle part between the two crossings
    assert len(pieces) == 2
    lengths = sorted(round(abs(s.coords(s.entities[p]["p2"])[0] - s.coords(s.entities[p]["p1"])[0]), 6) for p in pieces)
    assert lengths == [30, 30]
    s2 = Sketch()
    c = s2.add_circle([0, 0], 10)
    s2.add_line([-20, 0], [20, 0])
    arc = s2.trim(c, [0, 10])[0]  # remove the upper half
    a = s2.entities[arc]
    assert s2.coords(a["s"])[1] == pytest.approx(0, abs=1e-9) and s2.coords(a["e"])[1] == pytest.approx(0, abs=1e-9)
    mid = s2.coords(a["c"])
    assert mid == pytest.approx([0, 0])
    s3 = Sketch()
    ln = s3.add_line([0, 0], [10, 0])
    s3.add_line([40, -5], [40, 5])
    s3.extend(ln, [9, 0])
    assert s3.coords(s3.entities[ln]["p2"]) == pytest.approx([40, 0])


def test_sketch_and_curve_patterns():
    block()
    S.hole(top_face(), [[-40, 0]], diameter=4, end_condition="ThroughAll")
    pts = S.create_sketch(top_face())["sketch"]
    for x, y in ([-40, 0], [-20, 10], [0, -15], [30, 5]):
        S.sketch_point(pts, [x, y])
    S.sketch_pattern(["Hole1"], pts)
    assert vol() == pytest.approx(120000 - 4 * PI * 4 * 20)
    block()
    S.hole(top_face(), [[-40, -20]], diameter=4, end_condition="ThroughAll")
    path = S.create_sketch(top_face())["sketch"]
    S.sketch_line(path, [-40, -20], [40, -20])
    S.curve_pattern(["Hole1"], path, count=5)
    assert vol() == pytest.approx(120000 - 5 * PI * 4 * 20)


def test_sketch_ellipse_spline_text():
    S.new_part()
    sk = S.create_sketch("Front")["sketch"]
    S.sketch_ellipse(sk, [0, 0], [20, 0], 10)
    S.extrude(sk, depth=5)
    assert vol() == pytest.approx(PI * 20 * 10 * 5, rel=1e-6)
    S.new_part()
    sk = S.create_sketch("Front")["sketch"]
    sp = S.sketch_spline(sk, [[0, 0], [20, 10], [40, 0], [20, -10]], closed=True)
    assert len(sp["result"]["points"]) == 4
    S.extrude(sk, depth=5)
    assert 0 < vol() < 40 * 20 * 5
    S.new_part()
    sk = S.create_sketch("Front")["sketch"]
    S.sketch_text(sk, [0, 0], "OB", height=20)
    S.extrude(sk, depth=2)
    v = vol()
    assert v > 0
    S.new_part()  # the counter of the O is a hole, not filled
    sk = S.create_sketch("Front")["sketch"]
    S.sketch_text(sk, [0, 0], "O", height=20)
    S.extrude(sk, depth=2)
    o = S.get_topology()
    assert sum(1 for f in o["faces"] if abs(f["normal"][2]) < 0.5) >= 2  # outer and inner side walls


def test_sketch_patterns_and_convert():
    S.new_part()
    sk = S.create_sketch("Front")["sketch"]
    c = S.sketch_circle(sk, [0, 0], 5)["result"]["entity"]
    S.sketch_linear_pattern(sk, [c], spacing=20, count=3)
    S.extrude(sk, depth=10)
    assert vol() == pytest.approx(3 * PI * 25 * 10)
    S.new_part()
    sk = S.create_sketch("Front")["sketch"]
    c = S.sketch_circle(sk, [20, 0], 2)["result"]["entity"]
    S.sketch_circular_pattern(sk, [c], [0, 0], count=6)
    S.extrude(sk, depth=10)
    assert vol() == pytest.approx(6 * PI * 4 * 10)
    block()
    sk = S.create_sketch(top_face())["sketch"]
    S.sketch_convert_entities(sk, faces=[top_face()])
    S.extrude(sk, depth=10)
    assert vol() == pytest.approx(120000 + 100 * 60 * 10)
    block()
    sk = S.create_sketch("Front")["sketch"]
    r = S.sketch_intersection_curve(sk)
    assert len(r["result"]["entities"]) == 4 and r["status"]["state"] == "fully_defined"


def test_3d_sketch_and_helix_paths():
    S.new_part()
    prof = S.create_sketch("Front")["sketch"]
    S.sketch_circle(prof, [0, 0], 5)
    p3 = S.create_3d_sketch([[0, 0, 0], [0, 0, 50]])
    assert p3["sketch"] == "3DSketch1" and p3["info"]["length"] == pytest.approx(50)
    S.add_3d_sketch_segment("3DSketch1", [[0, 0, 50], [0, 30, 50]])
    assert S.get_model()  # rebuilt fine
    S.sweep(prof, "3DSketch1")
    assert vol() > PI * 25 * 50
    hx = S.helix(pitch=10, radius=20, revolutions=3)["info"]
    assert hx["length"] == pytest.approx(3 * math.hypot(2 * PI * 20, 10), rel=1e-4)
    assert hx["start"] == pytest.approx([20, 0, 0], abs=1e-6)


def test_sketch_tangent_arc_circle_3pt_split_transform():
    """Tangent Arc leaves a line tangentially (centre on the normal, tangent relation); Perimeter Circle through
    3 points; Split Entities; Move/Copy, Rotate and Scale Entities (radius scales too); a profile closed with a
    tangent arc extrudes to the expected area."""
    S.new_part()
    sk = S.create_sketch("Front")["sketch"]
    X = lambda: S.APP.doc.ctx.sketches[sk][0]  # noqa: E731 (the sketch is rebuilt after each edit)
    E = lambda label: X().entities[X().resolve(label)]  # noqa: E731 (commands give labels)
    r = S.sketch_line(sk, [0, 0], [40, 0])["result"]
    arc = S.sketch_tangent_arc(sk, r["points"][1], [40, 20])["result"]["entity"]
    assert X().coords(E(arc)["c"]) == pytest.approx([40, 10])
    assert any(rel["type"] == "tangent" and X().resolve(arc) in rel["refs"] for rel in X().relations)
    assert X().coords(E(arc)["e"]) == pytest.approx([40, 20])  # counterclockwise round the right
    S.sketch_line(sk, E(arc)["e"], [0, 20])
    S.sketch_line(sk, [0, 20], r["points"][0])
    S.extrude(sk, depth=1)
    assert S.APP.doc.body.volume == pytest.approx(40 * 20 + PI * 100 / 2)  # rectangle + half disc

    sk = S.create_sketch("Front")["sketch"]
    c = S.sketch_circle_3pt(sk, [100, 0], [120, 20], [100, 40])["result"]["entity"]
    assert X().coords(E(c)["c"]) == pytest.approx([100, 20]) and E(c)["r"] == pytest.approx(20)
    ln = S.sketch_line(sk, [0, -50], [40, -50])["result"]["entity"]
    assert S.sketch_split(sk, ln, [10, -50])["result"]["entities"][0] == ln  # (the first half keeps the line)
    assert X().coords(E(ln)["p2"]) == pytest.approx([10, -50])
    cp = S.sketch_transform(sk, [c], move=[0, 50], copy=True)["result"]["entities"][0]
    assert X().coords(E(cp)["c"]) == pytest.approx([100, 70])
    S.sketch_transform(sk, [c], rotate=90, center=[0, 0])
    assert X().coords(E(c)["c"]) == pytest.approx([-20, 100])
    S.sketch_transform(sk, [c], scale=2, center=[0, 0])
    assert X().coords(E(c)["c"]) == pytest.approx([-40, 200]) and E(c)["r"] == pytest.approx(40)


def test_curves_sweep_twist_guide_loft_centerline_sketch_chamfer_conic():
    """Projected curve, composite curve and curve through XYZ points; a twisted sweep keeps its volume and
    turns the end; a guide curve scales the profile (a cone frustum); a loft along a centreline; sketch
    chamfer; a conic (parabola) bounds the exact area."""
    S.new_part()
    sk = S.create_sketch("Top")["sketch"]
    S.sketch_rectangle(sk, [0, 0], [100, 60])
    S.extrude(sk, depth=20)
    above = S.reference_plane("Top", offset=50)["feature"]
    s3 = S.create_sketch(above)["sketch"]
    S.sketch_circle(s3, [50, 30], 10)
    pc = S.projected_curve(s3)
    assert pc["length"] == pytest.approx(2 * PI * 10)
    assert all(abs(e.position_at(0.3).Y - 20) < 1e-6 for e in S.APP.doc.ctx.curves[pc["feature"]])  # on the top face
    nfaces = len(S.APP.doc.body.faces())
    assert S.split_line(s3)["new_faces"] == 1  # the top face split in two along the circle
    assert len(S.APP.doc.body.faces()) == nfaces + 1 and S.APP.doc.body.volume == pytest.approx(100 * 60 * 20)
    xyz = S.curve_through_points([[0, 0, 0], [10, 5, 0], [20, 0, 5], [30, -5, 10]])
    a = S.create_sketch("Front")["sketch"]
    S.sketch_line(a, [30, 0], [60, 0])
    xyz_end = S.APP.doc.ctx.curves[xyz["feature"]][0].position_at(1)
    assert tuple(xyz_end) == pytest.approx((30, -5, 10))
    l1 = S.curve_through_points([[0, 0, 0], [10, 0, 0]])["feature"]
    l2 = S.curve_through_points([[10, 0, 0], [10, 10, 0]])["feature"]
    assert S.composite_curve([l1, l2])["length"] == pytest.approx(20)
    with pytest.raises(S.CommandError):
        S.composite_curve([l1, S.curve_through_points([[50, 0, 0], [60, 0, 0]])["feature"]])

    S.new_part()
    path = S.create_sketch("Front")["sketch"]
    S.sketch_line(path, [0, 0], [0, 100])
    prof = S.create_sketch("Top")["sketch"]
    S.sketch_rectangle(prof, [-5, -5], [5, 5])
    S.sweep(prof, path, twist=45)
    b = S.APP.doc.body
    assert b.volume == pytest.approx(10000, rel=1e-6) and b.is_valid
    top = [f for f in b.faces() if abs(f.center().Y - 100) < 1e-6][0]
    assert sorted(round(abs(c), 3) for v in top.vertices() for c in (v.X, v.Z)) == pytest.approx([0, 0, 0, 0, 7.071, 7.071, 7.071, 7.071])

    S.new_part()
    path = S.create_sketch("Front")["sketch"]
    S.sketch_line(path, [0, 0], [0, 100])
    guide = S.create_sketch("Front")["sketch"]
    S.sketch_line(guide, [5, 0], [15, 100])
    prof = S.create_sketch("Top")["sketch"]
    S.sketch_circle(prof, [0, 0], 5)
    S.sweep(prof, path, guide=guide)
    assert S.APP.doc.body.volume == pytest.approx(PI * 100 / 3 * (25 + 225 + 75), rel=1e-5)

    S.new_part()
    p2 = S.reference_plane("Top", offset=80)["feature"]
    sq = S.create_sketch("Top")["sketch"]
    S.sketch_rectangle(sq, [-10, -10], [10, 10])
    ci = S.create_sketch(p2)["sketch"]
    S.sketch_circle(ci, [0, 0], 8)
    cl = S.create_sketch("Front")["sketch"]
    S.sketch_line(cl, [0, 0], [0, 80])
    S.loft([sq, ci], centerline=cl)
    b = S.APP.doc.body
    assert b.is_valid and 80 * PI * 64 < b.volume < 80 * 400

    S.new_part()
    sk = S.create_sketch("Front")["sketch"]
    S.sketch_rectangle(sk, [0, 0], [40, 20])
    pts = S.APP.doc.ctx.sketches[sk][0].points
    corner = next(k for k, v in pts.items() if tuple(v) == (40.0, 20.0))
    S.sketch_chamfer(sk, corner, 5)
    S.extrude(sk, depth=10)
    assert S.APP.doc.body.volume == pytest.approx((800 - 12.5) * 10)

    S.new_part()
    s = S.create_sketch("Front")["sketch"]
    S.sketch_line(s, [0, 0], [40, 0])
    S.sketch_conic(s, [40, 0], [0, 40], [40, 40], rho=0.5)
    S.sketch_line(s, [0, 40], [0, 0])
    S.extrude(s, depth=1)
    assert S.APP.doc.body.volume == pytest.approx(800 + 2 / 3 * 800)  # triangle + 2/3 of the parabola's chord triangle


def test_smart_dimension_placement_and_supplementary_angle():
    """Smart Dimension as placed in the UI: the label position is kept (and can be moved), an angle placed on
    the other side of the lines measures 180 - their angle and drives them that way, and a sloped line's
    horizontal extent is a horizontal distance between its end points."""
    import math
    S.new_part()
    sk = S.create_sketch("Front")["sketch"]
    a = S.sketch_line(sk, [0, 0], [40, 0])["result"]
    b = S.sketch_line(sk, "P2", [30, 30])["result"]
    S.sketch_relation(sk, "fix", [a["entity"]])
    d = S.sketch_dimension(sk, "angle", [a["entity"], b["entity"]], position=[-10, 5], supplement=True)["result"]
    assert d["value"] == pytest.approx(135) and not d["driven"]
    S.set_dimension(d["dimension"], 120)
    det = S.get_feature(sk)["sketch"]
    by_label = {label: det["points"][pid] for pid, label in det["point_labels"].items()}
    end = by_label[b["points"][1]]
    assert math.degrees(math.atan2(end[1], end[0])) == pytest.approx(60, abs=1e-4)
    S.sketch_move_dimension(sk, d["dimension"], [-20, 8])
    dims = S.get_feature(sk)["params"]["sketch"]["dimensions"]
    assert dims[0]["pos"] == [-20, 8] and dims[0]["supplement"]
    c = S.sketch_line(sk, [50, 0], [80, 20])["result"]
    h = S.sketch_dimension(sk, "hdistance", c["points"], position=[65, 30])["result"]
    assert h["value"] == pytest.approx(30)
    S.set_dimension(h["dimension"], 45)
    det = S.get_feature(sk)["sketch"]
    pts = {label: det["points"][pid] for pid, label in det["point_labels"].items()}
    assert pts[c["points"][1]][0] - pts[c["points"][0]][0] == pytest.approx(45, abs=1e-6)


def test_parent_child_and_edit_sketch_plane():
    S.new_part()
    sk = S.create_sketch("Top")["sketch"]
    S.sketch_rectangle(sk, [0, 0], [40, 20])
    S.extrude(sk, depth=10)
    assert S.parent_child("Boss-Extrude1") == {"feature": "Boss-Extrude1", "parents": [sk], "children": []}
    assert S.parent_child(sk)["children"] == ["Boss-Extrude1"]
    S.edit_sketch_plane(sk, "Front")  # the block now stands on the Front plane
    bb = S.get_mass_properties()["bounding_box"]
    assert not S.get_model()["errors"]
    assert bb["max"][2] - bb["min"][2] == pytest.approx(10)


def test_converted_entity_dangles_when_its_edge_goes():
    """Convert Entities keeps a reference to the model edge; when a change removes the edge the sketch entity
    is dangling (SOLIDWORKS shows it brown)."""
    S.new_part()
    sk = S.create_sketch("Top")["sketch"]
    S.sketch_rectangle(sk, [0, 0], [40, 20])
    S.extrude(sk, depth=10)
    hole = S.hole(top_face(), [[10, 10]], diameter=6, end_condition="ThroughAll")
    hole_name = hole.get("feature") if isinstance(hole, dict) and "feature" in hole else S.get_model()["features"][-1]["name"]
    circle = next(e["id"] for e in S.get_topology()["edges"] if e["type"] == "circle")
    sk2 = S.create_sketch("Front")["sketch"]
    made = S.sketch_convert_entities(sk2, edges=[circle])["result"]["entities"]
    st = S.get_feature(sk2)["sketch"]["status"]
    assert not st.get("dangling")
    S.suppress_feature(hole_name, True)
    det = S.get_feature(sk2)["sketch"]
    st, ids = det["status"], [next(k for k, e in det["entities"].items() if e["label"] == m) for m in made]
    assert st["dangling"] == ids and st["entities"][ids[0]] == "dangling"


# --- input and solved output apart (part format 2) ---------------------------------------------------------

def _changed(a, b, path=()):
    """The paths at which two JSON values differ."""
    if isinstance(a, dict) and isinstance(b, dict):
        out = []
        for k in set(a) | set(b):
            out += _changed(a.get(k), b.get(k), path + (k,)) if k in a and k in b else [path + (k,)]
        return out
    if isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
        return [p for i, (x, y) in enumerate(zip(a, b)) for p in _changed(x, y, path + (i,))]
    return [] if a == b else [path]


def _sketch_input(name="Sketch1"):
    import copy
    return copy.deepcopy(S.APP.doc.find(name)["params"]["sketch"])


def _dimensioned_rectangle():
    S.new_part()
    sk = S.create_sketch("Front")["sketch"]
    S.sketch_rectangle(sk, [0, 0], [30, 20])
    S.sketch_dimension(sk, "length", ["Line5"], 40)
    S.sketch_dimension(sk, "length", ["Line6"], 25)
    return sk


def test_a_dimension_edit_writes_only_that_dimension():
    sk = _dimensioned_rectangle()
    before = _sketch_input(sk)
    S.set_dimension(f"D1@{sk}", 50)
    after = _sketch_input(sk)
    i = next(n for n, d in enumerate(after["dimensions"]) if d["label"] == "D1")
    changed = _changed(before, after)
    assert ("dimensions", i, "value") in changed
    assert all(p == ("dimensions", i, "value") or p[0] == "~solved" for p in changed), changed
    # the solver's answer is output: the rectangle is 50 wide there, the drawn points stay as drawn
    xs = [q[0] for q in after["~solved"]["points"].values()]
    assert max(xs) - min(xs) == pytest.approx(50)
    assert sorted({q["xy"][0] for q in after["points"].values()}) == pytest.approx([0, 30])


def test_dragging_a_point_writes_that_point():
    """An undimensioned sketch: dragging a line's end writes that point (and the answer), nothing else; geometry
    not tied to it (the rectangle) is not touched."""
    S.new_part()
    sk = S.create_sketch("Front")["sketch"]
    S.sketch_rectangle(sk, [0, 0], [30, 20])
    S.sketch_line(sk, [50, 0], [60, 5])  # Line13: P14, P15
    before = _sketch_input(sk)
    S.sketch_move_point(sk, "P15", [65, 8])  # (a label)
    after = _sketch_input(sk)
    pid = next(k for k, q in after["points"].items() if q["label"] == "P15")
    changed = _changed(before, after)
    assert changed and all(p[:3] == ("points", pid, "xy") or p[0] == "~solved" for p in changed), changed
    assert after["points"][pid]["xy"] == [65.0, 8.0]


def _big_rectangle():
    """A 30 x 20 rectangle drawn at the origin, dimensioned to 400 x 250: its input is far from what is shown."""
    sk = _dimensioned_rectangle()
    S.set_dimension(f"D1@{sk}", 400)
    S.set_dimension(f"D2@{sk}", 250)
    return sk


def _shown(sk):
    d = S.get_feature(sk)["sketch"]
    return {label: d["points"][pid] for pid, label in d["point_labels"].items()}


def test_a_drag_moves_what_is_tied_to_the_point_with_it():
    """Dragging a corner of a dimensioned rectangle moves the rectangle by the drag (the corner lands where it
    was put); it does not jump back towards where the rectangle was first drawn."""
    sk = _big_rectangle()
    p1, p3 = _shown(sk)["P1"], _shown(sk)["P3"]
    assert p3[0] - p1[0] == pytest.approx(400) and p3[1] - p1[1] == pytest.approx(250)
    S.sketch_move_point(sk, "P3", [p3[0] + 10, p3[1] + 10])
    q = _shown(sk)
    assert q["P3"] == pytest.approx([p3[0] + 10, p3[1] + 10], abs=1e-6)
    assert q["P1"] == pytest.approx([p1[0] + 10, p1[1] + 10], abs=1e-6)
    # and the answer holds when the part is rebuilt (solved from the input again)
    S.APP.doc._rb_cache.clear()
    S.APP.doc.rebuild()
    assert _shown(sk)["P3"] == pytest.approx([p3[0] + 10, p3[1] + 10], abs=1e-6)


def test_fillet_and_trim_on_a_far_dimensioned_sketch_keep_its_place():
    sk = _big_rectangle()
    p1, p3 = _shown(sk)["P1"], _shown(sk)["P3"]
    S.sketch_fillet(sk, "P4", 10)  # (the corner of the two undimensioned sides)
    q = _shown(sk)
    assert q["P1"] == pytest.approx(p1, abs=1e-6) and q["P3"] == pytest.approx(p3, abs=1e-6)
    sk = _big_rectangle()
    S.sketch_line(sk, [p1[0] + 100, p1[1] - 50], [p1[0] + 100, p3[1] + 50])  # a line across the rectangle
    S.sketch_trim(sk, "Line7", [p1[0] + 50, p3[1]])  # the top edge, left of that line
    q = _shown(sk)  # (within the solver's tolerance: the first answer was 1e-5 short of exact)
    assert q["P1"] == pytest.approx(p1, abs=1e-4) and q["P3"] == pytest.approx(p3, abs=1e-4)


def test_opening_a_saved_part_does_not_solve_its_sketches_again(tmp_path, monkeypatch):
    from openswx.core import sketch as sketch_mod
    _big_rectangle()
    S.save_part(str(tmp_path / "solved.oswprt"))
    sketch_mod._SOLVES.clear()
    sketch_mod._SOLVES_HELD[0] = 0
    calls = []
    real = sketch_mod.Sketch._solve
    monkeypatch.setattr(sketch_mod.Sketch, "_solve", lambda self: calls.append(1) or real(self))
    S.open_part(str(tmp_path / "solved.oswprt"))
    assert not calls and S.get_model()["volume_mm3"] == 0  # (the answer stored with the sketch is for its input)
    S.set_dimension("D1@Sketch1", 300)  # (an edit does solve)
    assert calls


def test_the_solve_memo_is_bounded_by_points(monkeypatch):
    from openswx.core import sketch as sketch_mod
    monkeypatch.setattr(sketch_mod, "_SOLVES", {})
    monkeypatch.setattr(sketch_mod, "_SOLVES_HELD", [0])
    monkeypatch.setattr(sketch_mod, "_SOLVES_POINTS", 50)
    for i in range(4):
        s = Sketch()
        for k in range(5):
            s.add_line([i * 100 + k, 0], [i * 100 + k, 10])  # 10 points
        s.add_dimension("length", [next(iter(s.entities))], 12)
    assert sum(len(v[0]) for v in sketch_mod._SOLVES.values()) <= 50 == sketch_mod._SOLVES_POINTS
    assert sketch_mod._SOLVES_HELD[0] == sum(len(v[0]) for v in sketch_mod._SOLVES.values())
    # an answer cut short by the time limit is not kept
    monkeypatch.setattr(sketch_mod, "_SOLVES", {})
    monkeypatch.setattr(sketch_mod.Sketch, "_solve", lambda self: True)
    s = Sketch()
    s.add_line([0, 0], [1, 1])
    s.solve()
    assert not sketch_mod._SOLVES and "key" not in s.to_dict()["~solved"]


def test_points_are_maps_with_labels_and_the_solver_starts_from_input():
    s = Sketch()
    line = s.add_line([0, 0], [10, 0])
    d = s.to_dict()
    p1 = s.entities[line]["p1"]
    assert d["points"][p1] == {"xy": [0.0, 0.0], "label": "P2"} and "labels" not in d and "status" not in d
    assert d["entities"][line]["label"] == "Line1"
    s.add_dimension("length", [line], 20)
    d = s.to_dict()
    assert d["points"][s.entities[line]["p2"]]["xy"] == [10.0, 0.0]  # input: as drawn
    sp = d["~solved"]["points"]
    assert sp[s.entities[line]["p2"]][0] - sp[s.entities[line]["p1"]][0] == pytest.approx(20)
    assert d["~solved"]["status"]["state"] == "under_defined"
    # a sketch read back shows the solved geometry and solves from the drawn one: the same answer
    t = Sketch(d)
    assert t.points[s.entities[line]["p2"]] == pytest.approx(sp[s.entities[line]["p2"]], abs=1e-9)
    t.solve()
    assert t.to_dict() == d
    # circles: the radius drawn is input, the solved one output
    c = s.add_circle([50, 0], 5)
    s.add_dimension("radius", [c], 8)
    d = s.to_dict()
    assert d["entities"][c]["r"] == 5.0 and d["~solved"]["r"][c] == pytest.approx(8)


def test_expressions_name_dimensions_by_label():
    sk = _dimensioned_rectangle()
    d1 = next(d for d in _sketch_input(sk)["dimensions"] if d["label"] == "D1")
    assert d1["id"].count(".") == 2  # a new-form id; its name in expressions is its label
    out = _sketch_input(sk)["~solved"]["values"]
    assert out[d1["id"]] == pytest.approx(40)  # (output keyed by id)
    s2 = S.create_sketch("Front")["sketch"]
    c = S.sketch_circle(s2, [100, 0], 5)["result"]["entity"]
    S.sketch_dimension(s2, "radius", [c], 5)
    S.set_equation(f"D1@{s2}", f'"D1@{sk}" / 4')
    assert S.APP.doc.dim_values[f"D1@{s2}"] == pytest.approx(10)
    S.set_dimension(f"D1@{sk}", 60)
    assert S.APP.doc.dim_values[f"D1@{s2}"] == pytest.approx(15)
    assert _sketch_input(s2)["~solved"]["r"][S.APP.doc.find(s2)["params"]["sketch"]["dimensions"][0]["refs"][0]] == pytest.approx(15)


def test_sketch_commands_accept_labels_and_return_them():
    S.new_part()
    sk = S.create_sketch("Front")["sketch"]
    r = S.sketch_rectangle(sk, [0, 0], [40, 20])["result"]
    assert r["entities"][:4] == ["Line5", "Line6", "Line7", "Line8"] and r["points"] == ["P1", "P2", "P3", "P4"]
    assert S.sketch_line(sk, "P1", [-10, -10])["result"] == {"entity": "Line13", "points": ["P1", "P14"]}
    S.sketch_set_construction(sk, ["Line13"])
    S.sketch_fillet(sk, "P3", 3)
    cl = S.sketch_centerline(sk, [-20, -5], [-20, 30])["result"]["entity"]
    assert S.sketch_mirror(sk, ["Line5"], cl)["result"]["entities"]
    S.sketch_delete(sk, "Line13")
    S.sketch_transform(sk, ["Line5"], move=[0, 0], center="P1")
    det = S.get_feature(sk)["sketch"]
    assert {e["label"] for e in det["entities"].values()} >= {"Line5", "Line6", "Line7", "Line8"}
    assert "Line13" not in {e["label"] for e in det["entities"].values()}


def test_axis_references_are_stored_as_ids():
    S.new_part()
    sk = S.create_sketch("Front")["sketch"]
    cl = S.sketch_centerline(sk, [0, -10], [0, 30])["result"]["entity"]
    S.sketch_rectangle(sk, [5, 0], [15, 20])
    S.revolve(sk, axis=f"{sk}/{cl}", angle=90)
    eid = S.APP.doc.find(sk)["params"]["sketch"]["entities"]
    cid = next(k for k, e in eid.items() if e["label"] == cl)
    assert S.APP.doc.find("Revolve1")["params"]["axis"] == f"{sk}/{cid}"
    assert vol() == pytest.approx(PI / 4 * (15 ** 2 - 5 ** 2) * 20, rel=1e-6)
    # a revolved surface about a line of another sketch, named by its label
    s2 = S.create_sketch("Front")["sketch"]
    S.sketch_line(s2, [20, 0], [20, 10])
    S.revolved_surface(s2, f"{sk}/{cl}", 360)
    f = S.APP.doc.find(S.get_model()["features"][-1]["name"])
    assert f["params"]["axis"] == f"{sk}/{cid}" and S.APP.doc.state[f["name"]]["status"] == "ok"


def test_axis_references_are_ids_on_every_path():
    S.new_part()
    sk = S.create_sketch("Front")["sketch"]
    cl = S.sketch_centerline(sk, [0, -10], [0, 30])["result"]["entity"]
    other = S.sketch_centerline(sk, [-30, -10], [-30, 30])["result"]["entity"]
    S.sketch_rectangle(sk, [5, 0], [15, 20])
    S.revolve(sk, axis=cl, angle=90)  # (a bare label: a line of the profile sketch)
    ents = S.APP.doc.find(sk)["params"]["sketch"]["entities"]
    ids = {e["label"]: k for k, e in ents.items()}
    assert S.APP.doc.find("Revolve1")["params"]["axis"] == ids[cl]
    S.edit_feature("Revolve1", {"axis": f"{sk}/{other}"})  # (edit_feature stores parameters as given, but by id)
    assert S.APP.doc.find("Revolve1")["params"]["axis"] == f"{sk}/{ids[other]}"
    # a sketch that is not built (rolled back) still resolves, from its parameters
    S.APP.doc.rollback = 0
    S.APP.doc.rebuild()
    S.APP.doc.edit_feature("Revolve1", {"axis": f"{sk}/{cl}"})
    assert S.APP.doc.find("Revolve1")["params"]["axis"] == f"{sk}/{ids[cl]}"


def _two_big_rectangles():
    """Two rectangles in one sketch, each drawn small and dimensioned large (P1-P4 and P13-P16)."""
    S.new_part()
    sk = S.create_sketch("Front")["sketch"]
    S.sketch_rectangle(sk, [0, 0], [30, 20])
    S.sketch_rectangle(sk, [100, 0], [130, 20])
    S.sketch_dimension(sk, "length", ["Line5"], 400)
    S.sketch_dimension(sk, "length", ["Line6"], 250)
    S.sketch_dimension(sk, "length", ["Line17"], 300)
    S.sketch_dimension(sk, "length", ["Line18"], 150)
    return sk


def _input_of(sk, labels):
    import json
    pts = _sketch_input(sk)["points"]
    return json.dumps({q["label"]: q["xy"] for q in pts.values() if q["label"] in labels}, sort_keys=True)


def _reopens_the_same(sk, tmp_path):
    """Saved and opened afresh (the stored answers' keys dropped, nothing memoised), the sketch solves from its
    input to exactly what was shown."""
    import json
    from openswx.core import sketch as sketch_mod
    shown = _shown(sk)
    S.save_part(str(tmp_path / "d.oswprt"))
    d = json.loads((tmp_path / "d.oswprt").read_text())
    for f in d["features"]:
        if f["type"] == "sketch":
            f["params"]["sketch"]["~solved"].pop("key", None)
    (tmp_path / "e.oswprt").write_text(json.dumps(d))
    sketch_mod._SOLVES.clear()
    sketch_mod._SOLVES_HELD[0] = 0
    S.open_part(str(tmp_path / "e.oswprt"))
    assert _shown(sk) == shown


OTHER = ("P13", "P14", "P15", "P16")


def test_a_drag_leaves_unconnected_geometry_alone(tmp_path):
    sk = _two_big_rectangles()
    other = _input_of(sk, OTHER)
    p3 = _shown(sk)["P3"]
    S.sketch_move_point(sk, "P3", [p3[0] + 10, p3[1] + 10])
    assert _input_of(sk, OTHER) == other  # (byte for byte)
    assert _shown(sk)["P3"] == pytest.approx([p3[0] + 10, p3[1] + 10], abs=1e-6)
    _reopens_the_same(sk, tmp_path)


def test_an_entity_drag_leaves_unconnected_geometry_alone(tmp_path):
    sk = _two_big_rectangles()
    other = _input_of(sk, OTHER)
    p1 = _shown(sk)["P1"]
    S.sketch_drag_entity(sk, "Line5", p1, [p1[0] + 5, p1[1] - 5])
    assert _input_of(sk, OTHER) == other
    assert _shown(sk)["P1"] == pytest.approx([p1[0] + 5, p1[1] - 5], abs=1e-6)
    _reopens_the_same(sk, tmp_path)


def test_a_fillet_and_a_trim_leave_unconnected_geometry_alone(tmp_path):
    sk = _two_big_rectangles()
    other = _input_of(sk, OTHER)
    S.sketch_fillet(sk, "P4", 10)
    assert _input_of(sk, OTHER) == other
    (tmp_path / "fillet").mkdir()
    _reopens_the_same(sk, tmp_path / "fillet")
    p1, p3 = _shown(sk)["P1"], _shown(sk)["P3"]
    S.sketch_line(sk, [p1[0] + 100, p1[1] - 50], [p1[0] + 100, p3[1] + 50])
    S.sketch_trim(sk, "Line7", [p1[0] + 50, p3[1]])
    assert _input_of(sk, OTHER) == other
    _reopens_the_same(sk, tmp_path)


def _same_points(a, b, tol=1e-9):
    assert set(a) == set(b)
    for k in a:
        assert a[k] == pytest.approx(b[k], abs=tol), k


def _xs(sk, labels):
    q = _shown(sk)
    return sorted({round(q[name][0], 6) for name in labels})


def test_deleting_a_dimension_keeps_what_it_moved(tmp_path):
    """A 10 wide rectangle dimensioned to 50 is shown 50 wide; deleting the dimension leaves it 50 wide (it does
    not snap back to as drawn), and the part saved and opened afresh shows the same."""
    S.new_part()
    sk = S.create_sketch("Front")["sketch"]
    S.sketch_rectangle(sk, [0, 0], [10, 5])
    S.sketch_dimension(sk, "length", ["Line5"], 50)  # (the bottom edge, P1-P2)
    shown = _shown(sk)
    xs = _xs(sk, ("P1", "P2", "P3", "P4"))
    assert xs[-1] - xs[0] == pytest.approx(50)
    S.sketch_delete(sk, "D1")
    _same_points(_shown(sk), shown)
    S.APP.doc._rb_cache.clear()
    S.APP.doc.rebuild()
    assert _xs(sk, ("P1", "P2", "P3", "P4")) == pytest.approx(xs, abs=1e-6)
    _reopens_the_same(sk, tmp_path)


def test_deleting_a_relation_keeps_what_it_moved(tmp_path):
    """A line (0,0)-(10,3) made horizontal sits at y = 1.5; deleting the relation leaves it there."""
    S.new_part()
    sk = S.create_sketch("Front")["sketch"]
    S.sketch_line(sk, [0, 0], [10, 3])  # Line1: P2, P3
    rel = S.sketch_relation(sk, "horizontal", ["Line1"])["result"]["relation"]
    q = _shown(sk)
    assert q["P2"][1] == pytest.approx(1.5) and q["P3"][1] == pytest.approx(1.5)
    S.sketch_delete(sk, rel)
    _same_points(_shown(sk), q)
    S.APP.doc._rb_cache.clear()
    S.APP.doc.rebuild()
    assert _shown(sk)["P3"] == pytest.approx(q["P3"], abs=1e-6)
    _reopens_the_same(sk, tmp_path)


def test_deleting_an_entity_with_its_dimension_keeps_the_rest(tmp_path):
    """Deleting a dimensioned rectangle side removes its dimension too; the rest of the rectangle stays where
    the dimension had put it."""
    S.new_part()
    sk = S.create_sketch("Front")["sketch"]
    S.sketch_rectangle(sk, [0, 0], [10, 5])
    S.sketch_dimension(sk, "length", ["Line5"], 50)
    S.sketch_dimension(sk, "length", ["Line6"], 30)
    shown = _shown(sk)
    S.sketch_delete(sk, "Line6")
    d = S.get_feature(sk)["sketch"]
    assert [x["label"] for x in d["dimensions"]] == ["D1"]
    _same_points(_shown(sk), shown)  # (all four corners are still used, and stay put)
    _reopens_the_same(sk, tmp_path)


def test_removing_entities_keeps_what_their_relations_moved():
    s = Sketch()
    a = s.add_line([0, 0], [10, 3])
    b = s.add_line([20, 0], [30, 0])
    s.add_relation("parallel", [a, b])
    s.solve()
    shown = {p: list(s.points[p]) for p in (s.entities[a]["p1"], s.entities[a]["p2"])}
    s.remove_entities([b])
    s.solve()
    _same_points({p: s.points[p] for p in shown}, shown)


def test_a_dimension_driven_by_an_equation_shows_the_value_it_has(tmp_path):
    """=80 made the line 80 mm long, and the dimension on it went on saying 50. The same for a value one
    configuration has of its own. (What the file keeps, 50 and the equation, is not changed by showing it.)"""
    def shown():
        sk = S.get_feature("Sketch1")["sketch"]
        d = sk["dimensions"][0]
        assert sk["~solved"]["values"][d["id"]] == d["value"]
        line = sk["entities"][d["refs"][0]]
        return d["value"], math.dist(sk["points"][line["p1"]], sk["points"][line["p2"]])
    S.new_part()
    S.create_sketch("Front")
    S.sketch_rectangle("Sketch1", [0, 0], [40, 20])
    S.sketch_dimension("Sketch1", "length", ["Line5"], 50)
    S.set_equation("D1@Sketch1", "=80")
    assert shown() == pytest.approx((80, 80))
    S.set_global_variable("w", 30)
    S.set_equation("D1@Sketch1", '="w"*2')
    assert shown() == pytest.approx((60, 60))
    S.set_global_variable("w", 35)
    assert shown() == pytest.approx((70, 70))
    assert S.APP.doc.find("Sketch1")["params"]["sketch"]["dimensions"][0]["value"] == 50
    S.clear_equation("D1@Sketch1")
    assert shown() == pytest.approx((70, 70))
    S.add_configuration("Long")
    S.set_dimension("D1@Sketch1", 90, configurations="this")
    assert shown() == pytest.approx((90, 90))
    S.activate_configuration("Default")
    assert shown() == pytest.approx((70, 70))


def driven_width():
    """A 50 x 20 x 10 block whose width D1@Sketch1 is given by an equation (80); a function that measures the width."""
    S.new_part()
    S.create_sketch("Front")
    S.sketch_rectangle("Sketch1", [0, 0], [50, 20])
    S.sketch_dimension("Sketch1", "length", ["Line5"], 50)
    S.sketch_dimension("Sketch1", "length", ["Line6"], 20)
    S.extrude("Sketch1", 10)
    S.set_global_variable("w", 40)
    S.set_equation("D1@Sketch1", '="w"*2')
    return lambda: S.get_mass_properties()["volume"] / 200


def equations():
    return {e["target"]: e["expression"] for e in S.get_equations()["equations"]}


def test_a_number_typed_over_an_equation_replaces_it():
    """The number was stored beside the equation, which went on winning, and nobody was told."""
    width = driven_width()
    assert width() == pytest.approx(80)
    got = S.set_dimension("D1@Sketch1", 60)
    assert width() == pytest.approx(60) and equations() == {}
    assert len(got["notes"]) == 1 and '"w"*2' in got["notes"][0] and "removed" in got["notes"][0]
    S.undo()  # one step: the equation and its size are back
    assert width() == pytest.approx(80) and equations() == {"D1@Sketch1": '="w"*2'}
    S.redo()
    assert width() == pytest.approx(60) and equations() == {}
    assert "notes" not in S.set_dimension("D1@Sketch1", 55)  # nothing else changed: nothing to say
    with pytest.raises(S.CommandError):
        S.set_dimension("D1@Sketch1", "60 mm wide")


def test_a_dimension_can_be_given_a_formula():
    width = driven_width()
    S.set_dimension("D1@Sketch1", '="w"+5')
    assert width() == pytest.approx(45) and equations() == {"D1@Sketch1": '="w"+5'}
    with pytest.raises(S.CommandError):
        S.set_dimension("D1@Sketch1", '="nothing"*2')
    assert width() == pytest.approx(45) and equations() == {"D1@Sketch1": '="w"+5'}
    S.add_configuration("Long")
    S.set_dimension("D1@Sketch1", '="w"*3', configurations="this")
    assert width() == pytest.approx(120)
    assert S.get_feature("Sketch1")["sketch"]["dimensions"][0]["expr"] == '="w"*3'  # (the one in effect)
    with pytest.raises(S.CommandError):
        S.set_dimension("D1@Sketch1", '="nothing"', configurations="this")
    assert width() == pytest.approx(120)
    S.activate_configuration("Default")
    assert width() == pytest.approx(45)


def test_a_dimension_of_the_configurations_is_not_lost_without_a_word():
    width = driven_width()
    S.add_configuration("Long")
    S.set_configuration_value("Long", "D1@Sketch1", 200)
    # only in this configuration: the equation still drives the other
    got = S.set_dimension("D1@Sketch1", 150, configurations="this")
    assert "notes" not in got and width() == pytest.approx(150)
    assert "expr" not in S.get_feature("Sketch1")["sketch"]["dimensions"][0]
    S.activate_configuration("Default")
    assert width() == pytest.approx(80)
    got = S.set_dimension("D1@Sketch1", 90, configurations="this")
    assert "Default" in got["notes"][0] and width() == pytest.approx(90)
    assert equations() == {"D1@Sketch1": '="w"*2'}  # (Long would use it if it had no value of its own)
    # in all of them: their own values go, and the reply says whose
    S.set_configuration_value("Default", "D1@Sketch1", None)
    got = " ".join(S.set_dimension("D1@Sketch1", 70)["notes"])
    assert "equation" in got and "Long" in got and "Default" not in got
    assert width() == pytest.approx(70)
    S.activate_configuration("Long")
    assert width() == pytest.approx(70)
    S.undo()
    assert S.APP.doc.configurations["Long"]["values"] == {"D1@Sketch1": 150} and "D1@Sketch1" in equations()
    with pytest.raises(S.CommandError, match="configuration"):
        S.set_dimension("D1@Sketch1", 60, configurations=[])
    S.set_dimension("D1@Boss-Extrude1", 20, configurations="this")  # (a feature's size: in named configurations)
    assert width() == pytest.approx(80 * 2)


def test_a_dimension_of_the_design_table_is_not_lost_without_a_word():
    width = driven_width()
    S.apply_design_table(["D1@Sketch1"], [{"name": "Default", "values": [""]}, {"name": "Short", "values": [30]}])
    S.activate_configuration("Default")
    assert not any("design table" in n for n in S.set_dimension("D1@Sketch1", 65, configurations="this").get("notes", []))
    got = " ".join(S.set_dimension("D1@Sketch1", 60)["notes"])
    assert "Short" in got and "design table" in got
    S.activate_configuration("Short")
    assert width() == pytest.approx(60)
    assert S.get_design_table()["rows"][1]["values"] == [30]
    assert any("design table" in n for n in S.set_dimension("D1@Sketch1", 35, configurations="this")["notes"])


def test_clearing_an_equation_keeps_the_value():
    """It went back to the number typed before the equation."""
    width = driven_width()
    S.clear_equation("D1@Sketch1")
    assert width() == pytest.approx(80) and equations() == {}
    S.undo()
    assert width() == pytest.approx(80) and equations() == {"D1@Sketch1": '="w"*2'}
    # a configuration with a value of its own is active: the equation's value is kept for the others
    S.add_configuration("Long")
    S.set_configuration_value("Long", "D1@Sketch1", 200)
    S.clear_equation("D1@Sketch1")
    assert width() == pytest.approx(200)
    S.activate_configuration("Default")
    assert width() == pytest.approx(80)
    # a formula only this configuration has
    S.set_configuration_value("Default", "D1@Sketch1", '="w"+1')
    S.clear_equation("D1@Sketch1")
    S.set_global_variable("w", 10)
    assert width() == pytest.approx(41)
    # a feature's size, by either name
    S.set_configuration_value("Default", "D1@Sketch1", None)
    for name in ("D1@Boss-Extrude1", "Boss-Extrude1.depth"):
        S.set_global_variable("w", 10)
        S.set_equation(name, '="w"*3')
        S.clear_equation(name)
        S.set_global_variable("w", 5)
        assert S.get_mass_properties()["volume"] == pytest.approx(80 * 20 * 30), name


@pytest.mark.parametrize("formula", ['=sqrt("w"-30)*10', '=10*0**("w"-30)', '=("w"-30)**0.5*10', '=10/("w"-29)'])
def test_an_equation_that_no_longer_has_a_value_can_be_cleared(formula):
    S.new_part("Broken")
    S.create_sketch("Front")
    S.sketch_circle("Sketch1", [0, 0], 25)
    S.sketch_dimension("Sketch1", "diameter", ["Circle1"], 50)
    S.set_global_variable("w", 40)
    S.set_equation("D1@Sketch1", formula)
    S.set_global_variable("w", 29)
    S.clear_equation("D1@Sketch1")
    assert not S.get_equations()["equations"]
    S.set_dimension("D1@Sketch1", 60)
    assert S.APP.doc.dim_values["D1@Sketch1"] == 60


def test_a_dimension_without_a_value_is_refused_with_a_message():
    S.new_part("Nothing")
    S.create_sketch("Front")
    S.sketch_circle("Sketch1", [0, 0], 25)
    S.sketch_dimension("Sketch1", "diameter", ["Circle1"], 50)
    with pytest.raises(Exception, match="is not a number"):
        S.set_dimension("D1@Sketch1", None)
