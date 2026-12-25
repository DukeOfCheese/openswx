"""Tests: interop formats (split out of the former test_core.py; shared helpers in core_helpers.py)."""
from core_helpers import *  # noqa: F401,F403


def test_save_open_and_step_roundtrip(tmp_path):
    block()
    path = S.save_part(str(tmp_path / "blk.oswprt"))["saved"]
    S.open_part(path)
    assert vol() == pytest.approx(120000)
    step = tmp_path / "blk.step"
    S.export_file(str(step))
    S.open_part(str(step))
    assert vol() == pytest.approx(120000, rel=1e-6)
    assert S.get_model()["features"][0]["type"] == "import"
    S.export_file(str(tmp_path / "blk.stl"))
    assert (tmp_path / "blk.stl").stat().st_size > 0


def test_iges_3mf_gltf(tmp_path):
    """IGES out and back in (solids exact; surface-only IGES is sewn into a solid), 3MF and glTF exports."""
    from nanocct.IGESControl import IGESControl_Writer
    S.new_part()
    sk = S.create_sketch("Top")["sketch"]
    S.sketch_rectangle(sk, [0, 0], [100, 60])
    S.sketch_circle(sk, [50, 30], 10)
    S.extrude(sk, depth=20)
    v = 100 * 60 * 20 - PI * 100 * 20
    assert S.export_file(str(tmp_path / "p.igs"))["format"] == "iges"
    w = IGESControl_Writer("MM", 0)  # faces only, as most CAD writes IGES
    w.AddShape(S.APP.doc.body.wrapped)
    w.ComputeModel()
    w.Write(str(tmp_path / "faces.iges"))
    for ext in ("3mf", "glb"):
        S.export_file(str(tmp_path / f"p.{ext}"))
        assert (tmp_path / f"p.{ext}").stat().st_size > 1000
    S.open_part(str(tmp_path / "p.igs"))
    assert S.APP.doc.body.volume == pytest.approx(v, rel=1e-6)
    S.open_part(str(tmp_path / "faces.iges"))
    assert len(S.APP.doc.body.solids()) == 1 and S.APP.doc.body.volume == pytest.approx(v, rel=1e-5)


def test_dxf_import_export(tmp_path):
    import ezdxf
    doc = ezdxf.new()
    msp = doc.modelspace()
    # 40 x 20 slot-ish outline: straight sides + two semicircular ends via bulges, and a 5 mm hole
    msp.add_lwpolyline([(0, 0, 0), (40, 0, 1), (40, 20, 0), (0, 20, 1)], format="xyb", close=True)
    msp.add_circle((20, 10), 5)
    src = tmp_path / "in.dxf"
    doc.saveas(src)
    S.new_part()
    r = S.import_dxf(str(src), plane="Front")
    sk = r["result"]["sketch"]
    S.extrude(sk, depth=2)
    area = 40 * 20 + PI * 10 ** 2 - PI * 5 ** 2
    assert vol() == pytest.approx(area * 2, rel=1e-6)
    out = S.export_sketch_dxf(sk, str(tmp_path / "out.dxf"))["path"]
    S.new_part()
    sk2 = S.import_dxf(out, plane="Front")["result"]["sketch"]
    S.extrude(sk2, depth=2)
    assert vol() == pytest.approx(area * 2, rel=1e-6)  # round trip
    # flat pattern DXF of a bent bracket = developed length
    S.new_part()
    s = S.create_sketch("Top")["sketch"]
    S.sketch_rectangle(s, [0, 0], [100, 50])
    S.base_flange(s, thickness=2, bend_radius=3, k_factor=0.5)
    edge = [e["id"] for e in S.get_topology()["edges"] if e["type"] == "line" and abs(e["point"][0] - 100) < 1e-6
            and abs(e["point"][1] - 2) < 1e-6][0]
    S.edge_flange(edge, length=30, angle=90)
    fp = S.export_flat_pattern_dxf(str(tmp_path / "flat"))
    BA = PI / 2 * (3 + 1)
    xs = [v for ln in ezdxf.readfile(fp["path"]).modelspace().query("LINE") for v in (ln.dxf.start.x, ln.dxf.end.x, ln.dxf.start.y, ln.dxf.end.y)]
    assert max(xs) - min(xs) == pytest.approx(100 + BA + 30, abs=1e-6)
    assert not S.get_model()["flattened"]  # back to the formed state


def test_dwg_needs_oda_converter(tmp_path):
    from ezdxf.addons import odafc
    S.new_part()
    sk = S.create_sketch("Front")["sketch"]
    S.sketch_circle(sk, [0, 0], 5)
    if odafc.is_installed():
        out = S.export_sketch_dxf(sk, str(tmp_path / "c.dwg"))["path"]
        assert out.endswith(".dwg")
    else:
        with pytest.raises(S.CommandError, match="ODA File Converter"):
            S.export_sketch_dxf(sk, str(tmp_path / "c.dwg"))


@pytest.mark.parametrize("name", ["block.x_t", "block.x_b", "drafted_cylinder.x_t", "torus.x_b", "sphere.x_t",
                                  "spline_extrude.x_b", "spline_revolve.x_t", "spline_drafted.x_t", "filleted_block.x_t",
                                  "shelled_box.x_b"])
def test_parasolid_reader(name):
    """Clean-room XT reader against SOLIDWORKS 2025 exports (Parasolid 36.1): volume and area match
    SOLIDWORKS' own mass properties."""
    import json
    from openswx.core.features import mass_properties
    from openswx.exchange.parasolid import read_xt_shape
    truth = json.loads((XT_DATA / "truth.json").read_text())[name.split(".")[0]]
    shape, notes = read_xt_shape(str(XT_DATA / name))
    mp = mass_properties(shape)
    assert shape.is_valid and not notes
    assert abs(mp["volume"] - truth["volume"]) / truth["volume"] < 1e-4
    assert abs(mp["surface_area"] - truth["area"]) / truth["area"] < 1e-4


def test_parasolid_writer_roundtrip(tmp_path):
    """openswx -> .x_t -> clean-room reader gives the same solid (SOLIDWORKS import of the same files is
    checked by tools/difftest/xt_roundtrip.py)."""
    from openswx.core.features import mass_properties
    from openswx.exchange.parasolid import read_xt_shape
    from openswx.exchange.parasolid_write import write_xt
    from build123d import Box, Cone, Cylinder, Sphere, Torus
    for shape in (Box(40, 30, 20) - Cylinder(5, 40), Sphere(10), Torus(20, 5), Cone(10, 4, 15),
                  Box(40, 40, 40) - Box(10, 10, 10)):
        write_xt(shape, str(tmp_path / "s.x_t"))
        back, _ = read_xt_shape(str(tmp_path / "s.x_t"))
        a, b = mass_properties(shape), mass_properties(back)
        assert back.is_valid and b["volume"] == pytest.approx(a["volume"], rel=1e-9)
        assert b["surface_area"] == pytest.approx(a["surface_area"], rel=1e-9)
    block()
    r = S.export_file(str(tmp_path / "blk.x_t"))
    assert r["format"] == "x_t"
    S.new_part()
    S.import_file(str(tmp_path / "blk.x_t"))
    assert vol() == pytest.approx(100 * 60 * 20)


def test_parasolid_rolling_ball_blend():
    """SOLIDWORKS fillet between a plane and a B-surface: BLENDED_EDGE (exact tube around the spine, the
    intersection of the offset supports), BLEND_BOUND contact curves (spine feet on the supports)."""
    import json
    from openswx.core.features import mass_properties
    from openswx.exchange.parasolid import read_xt_shape
    truth = json.loads((XT_DATA / "truth.json").read_text())["spline_fillet"]
    shape, notes = read_xt_shape(str(XT_DATA / "spline_fillet.x_t"))
    mp = mass_properties(shape)
    assert shape.is_valid and not notes
    assert abs(mp["volume"] - truth["volume"]) / truth["volume"] < 1e-4
    assert abs(mp["surface_area"] - truth["area"]) / truth["area"] < 3e-4


def test_parasolid_extent_counts_edge_circles():
    """The runaway-geometry check's reach: a pipe's full-circle edges have no vertices (5.5 m of pipe was
    rejected), so the edges' circles count; a construction circle no edge uses (500 m, on a sample bat)
    does not."""
    from types import SimpleNamespace
    from openswx.exchange.parasolid import _Builder
    nodes = {1: (31, {"centre": [0.0, 0.0, 5.4864], "radius": 0.05715}), 2: (16, {"curve": 1}),
             3: (31, {"centre": [0.0, 0.0, 0.0], "radius": 500.0}), 4: (29, {"pvec": [0.01, 0.0, 0.0]})}
    reach = _Builder(SimpleNamespace(nodes=nodes)).extent()
    assert reach == pytest.approx(2 * (5.4864 + 0.05715) * 1000 + 10)


def test_parasolid_band_of_ring_loops_on_closed_bspline():
    # an XT face between two vertex-less loops on a closed (not periodic) B-spline surface needs no seam in
    # Parasolid; OCC does, and ShapeFix only adds one on a periodic surface (foot_board.sldprt's 0.38 mm wall)
    from nanocct.BRep import BRep_Builder
    from nanocct.BRepBuilderAPI import BRepBuilderAPI_MakeEdge
    from nanocct.GeomConvert import GeomConvert
    from nanocct.Geom import Geom_Circle
    from nanocct.ShapeFix import ShapeFix_Face
    from nanocct import TopoDS
    from nanocct.TopoDS import TopoDS_Face, TopoDS_Wire
    from nanocct.gp import gp_Ax2, gp_Circ, gp_Dir, gp_Pnt, gp_Vec
    from build123d import Shape
    from openswx.exchange.parasolid import _Builder
    circ = GeomConvert.CurveToBSplineCurve_s(Geom_Circle(gp_Circ(gp_Ax2(gp_Pnt(0, 0, 0), gp_Dir(0, 0, 1)), 10.0)))
    circ.SetNotPeriodic()  # closed, not periodic: as XT stores it
    surf = _Builder._bspline_extrusion(circ, (0, 0, 1), 100.0)
    assert surf.IsUClosed() and not surf.IsUPeriodic()
    b = BRep_Builder()
    wires = []
    for z, rev in ((0.0, False), (5.0, True)):
        e = BRepBuilderAPI_MakeEdge(circ.Translated(gp_Vec(0, 0, z))).Edge()
        w = TopoDS_Wire()
        b.MakeWire(w)
        b.Add(w, TopoDS.Edge(e.Reversed()) if rev else e)
        wires.append(w)

    def band(s):
        f = TopoDS_Face()
        b.MakeFace(f, s, 1e-7)
        for w in wires:
            b.Add(f, w)
        fx = ShapeFix_Face(f)
        fx.Perform()
        return abs(Shape.cast(fx.Face()).area)
    assert all(_Builder._ring(w) for w in wires)
    assert band(surf) < 1e-6  # (as read before: one loop dropped, a zero-area face)
    # (OCC's default area integration is ~0.3 % off on rational B-spline faces)
    assert band(_Builder._periodic(surf)) == pytest.approx(2 * PI * 10 * 5, rel=1e-2)


@pytest.mark.parametrize("branch", [-1, 1])
def test_equal_cones_intersect_on_the_chart_branch(branch):
    """At x=0 the 45 degree cones centred at x=±3 meet at z² = y² + 9."""
    import math
    from nanocct.Geom import Geom_ConicalSurface
    from nanocct.gp import gp_Ax3, gp_Dir, gp_Pnt
    from openswx.exchange.parasolid import _cone_intersection, _param_on
    cones = [Geom_ConicalSurface(gp_Ax3(gp_Pnt(x, 0, 0), gp_Dir(0, 0, 1)), math.pi / 4, 0) for x in (-3, 3)]
    points = [gp_Pnt(0, y, branch * 5) for y in (4, -4)]
    curve = _cone_intersection(*cones, points)
    assert curve.Value(0).XYZ().Coord() == pytest.approx((0, 0, branch * 3))
    assert _param_on(curve, points[0]) < _param_on(curve, points[1])
    assert _cone_intersection(*cones, [points[0], gp_Pnt(0, 0, 0)]) is None


@pytest.mark.parametrize("kind, uv, expected", [
    (50, (0.003, 0.004), (3, 4, 0)),  # plane
    (51, (PI / 2, 0.004), (0, 2, 4)),  # cylinder
    (52, (PI / 2, 0.004), (0, 5, 4)),  # cone with tan(angle) = 3/4
    (53, (PI / 2, 0), (0, 2, 0)),  # sphere
    (68, (0.0, PI / 2), (0, 3, 0)),  # profile point (3, 0, 0) rotated around Z
])
def test_surface_curve_parameters_use_the_support_units(kind, uv, expected):
    from types import SimpleNamespace
    from build123d import Edge
    from openswx.exchange.parasolid import _Builder
    origin, z, x = (0, 0, 0), (0, 0, 1), (1, 0, 0)
    surface = {"pvec": origin, "centre": origin, "normal": z, "axis": z, "x_axis": x, "radius": .002,
               "sin_half_angle": .6, "cos_half_angle": .8, "base": origin, "profile": 7}
    nodes = {
        1: (kind, surface), 2: (134, {"nurbs": 3}),
        3: (125, {"bspline_vertices": 4, "vertex_dim": 2, "n_vertices": 2, "degree": 1,
                  "knots": 5, "knot_mult": 6, "rational": "F"}),
        4: (45, {"vertices": [*uv, uv[0] + .001, uv[1]]}),
        5: (128, {"knots": [0, 1]}), 6: (127, {"mult": [2, 2]}),
        7: (31, {"centre": (.002, 0, 0), "normal": (0, 1, 0), "x_axis": x, "radius": .001}),
    }
    reader = _Builder(SimpleNamespace(nodes=nodes))
    edge = reader._sp_edge({"surface": 1, "b_curve": 2}, 0, 0, "+")
    assert tuple(Edge(edge).position_at(0)) == pytest.approx(expected, abs=1e-6)
    if kind == 51:
        # One complete turn on the cylinder, described in decreasing order.
        nodes[4][1]["vertices"] = [0., 0., 2 * PI, 0.]
        ring = reader._sp_edge({"surface": 1, "b_curve": 2}, 0, 0, "+", (0., -1.))
        assert Edge(ring).tangent_at(0).Y < -.999


def test_reversing_ellipse_across_parameter_seam():
    from nanocct.Geom import Geom_Ellipse, Geom_TrimmedCurve
    from nanocct.gp import gp_Ax2, gp_Dir, gp_Pnt
    from openswx.exchange.parasolid import _along, _dist_on
    ellipse = Geom_Ellipse(gp_Ax2(gp_Pnt(), gp_Dir(0, 0, 1)), 100, 2)
    points = [ellipse.Value(t) for t in (0.2, 0.1, 0, -0.1)]
    curve = _along(Geom_TrimmedCurve(ellipse, 5.5, 7), points)
    assert all(_dist_on(curve, p) < 1e-7 for p in points)


def test_blend_chart_crosses_support_and_spine_seams():
    from nanocct.ElSLib import ElSLib
    from nanocct.Geom import Geom_Circle, Geom_ConicalSurface
    from nanocct.GeomConvert import GeomConvert
    from nanocct.gp import gp_Ax2, gp_Ax3
    from openswx.exchange.parasolid import _continuous_arc, _dist_on, _move_surface_seam, _param_on
    cone = Geom_ConicalSurface(gp_Ax3(), PI / 4, 2)
    spine = GeomConvert.CurveToBSplineCurve_s(Geom_Circle(gp_Ax2(), 2))
    points = [cone.Value(angle, 0) for angle in (-.2, -.1, .1, .2)]
    support = _move_surface_seam(cone, points)
    arc = _continuous_arc(spine, points)
    angles = [ElSLib.Parameters_s(support.Cone(), p)[0] for p in points]
    assert angles == pytest.approx([PI - .2, PI - .1, PI + .1, PI + .2])
    assert all(_dist_on(arc, p) < 1e-7 for p in points)
    params = [_param_on(arc, p) for p in points]
    assert params == sorted(params)
    assert _param_on(spine, points[0]) > _param_on(spine, points[-1])


def test_intersection_joins_only_contiguous_chart_segments():
    from types import SimpleNamespace
    from nanocct.Geom import Geom_Line, Geom_TrimmedCurve
    from nanocct.GeomConvert import GeomConvert
    from nanocct.gp import gp_Dir, gp_Pnt
    from openswx.exchange.parasolid import _join_chart
    line = Geom_Line(gp_Pnt(), gp_Dir(1, 0, 0))
    segments = [GeomConvert.CurveToBSplineCurve_s(Geom_TrimmedCurve(line, x, x + 1)) for x in (2, 0, 1)]
    inter = SimpleNamespace(IsDone=lambda: True, NbLines=lambda: len(segments), Line=lambda i: segments[i - 1])
    points = [gp_Pnt(x, 0, 0) for x in (.5, 1, 1.5, 2, 2.5)]
    curve = _join_chart(inter, points)
    assert curve.Value(curve.FirstParameter()).X() == pytest.approx(0.)
    assert curve.Value(curve.LastParameter()).X() == pytest.approx(3.)
    segments.pop()
    assert _join_chart(inter, [points[0], points[-1]]) is None


def test_blend_contact_follows_rolling_radius():
    from types import SimpleNamespace
    from nanocct.Geom import Geom_CylindricalSurface, Geom_Line
    from nanocct.gp import gp_Ax3, gp_Dir, gp_Pnt
    from openswx.exchange.parasolid import _Builder
    # From x=2 a rolling ball of radius 3 touches the far side of a unit cylinder.
    nodes = {1: (59, {"blend": 2, "boundary": 0}),
             2: (56, {"range": [-.003, None], "surface": [0, 3], "spine": 4})}
    reader = _Builder(SimpleNamespace(nodes=nodes))
    reader.surfaces[3] = Geom_CylindricalSurface(gp_Ax3(), 1)
    reader.curves[4] = Geom_Line(gp_Pnt(2, 0, 0), gp_Dir(0, 0, 1))
    points = [gp_Pnt(-1, 0, z) for z in (0, 1, 2)]
    curve = reader._contact_curve({"surface": [1, 3]}, points, points, samples=8)
    assert curve.Value(curve.FirstParameter()).X() == pytest.approx(-1.)


def test_spindle_torus_inner_sheet():
    """A major radius of -2 and tube radius 5 give a 3 mm inner sheet at the equator."""
    from types import SimpleNamespace
    from openswx.exchange.parasolid import _Builder
    surface = {"centre": (0, 0, 0), "axis": (0, 0, 1), "x_axis": (1, 0, 0),
               "major_radius": -.002, "minor_radius": .005}
    reader = _Builder(SimpleNamespace(nodes={1: (54, surface)}))
    torus = reader.surface(1)
    assert torus.Value(PI, PI).XYZ().Coord() == pytest.approx((3, 0, 0))
    assert 1 in reader.flipped


def test_trimmed_circle_decreasing_parameters_use_short_arc():
    from types import SimpleNamespace
    from build123d import Edge
    from openswx.exchange.parasolid import _Builder
    nodes = {
        1: (16, {"curve": 2, "fin": 4}),
        2: (133, {"basis_curve": 3, "parm_1": PI / 2, "parm_2": 0.}),
        3: (31, {"centre": (0, 0, 0), "radius": .002, "normal": (0, 0, 1), "x_axis": (1, 0, 0), "sense": "-"}),
        4: (17, {"other": 5, "vertex": 6}), 5: (17, {"other": 4, "vertex": 7}),
        6: (18, {"point": 8}), 7: (18, {"point": 9}),
        8: (29, {"pvec": (.002, 0, 0)}), 9: (29, {"pvec": (0, .002, 0)}),
    }
    edge = Edge(_Builder(SimpleNamespace(nodes=nodes)).edge(1))
    assert edge.length == pytest.approx(PI)


def test_tolerant_edge_keeps_distinct_face_trims():
    from types import SimpleNamespace
    from nanocct.BRep import BRep_Tool
    from nanocct.TopLoc import TopLoc_Location
    from openswx.exchange.parasolid import _Builder
    # A 1 mm edge on two planes. The second trim runs backwards and ends 0.2 microns high.
    nodes = {
        1: (16, {"curve": 0, "fin": 2, "tolerance": 5e-7}),
        2: (17, {"other": 3, "vertex": 4, "curve": 8}), 3: (17, {"other": 2, "vertex": 5, "curve": 9}),
        4: (18, {"point": 6}), 5: (18, {"point": 7}),
        6: (29, {"pvec": (.001, 0, 0)}), 7: (29, {"pvec": (0, 0, 0)}),
        8: (133, {"basis_curve": 10, "parm_1": 0., "parm_2": 1.}),
        9: (133, {"basis_curve": 11, "parm_1": 0., "parm_2": 1.}),
        10: (137, {"surface": 12, "b_curve": 14}), 11: (137, {"surface": 13, "b_curve": 15}),
        12: (50, {"pvec": (0, 0, 0), "normal": (0, 0, 1), "x_axis": (1, 0, 0)}),
        13: (50, {"pvec": (0, 0, 0), "normal": (0, -1, 0), "x_axis": (1, 0, 0)}),
        14: (134, {"nurbs": 16}), 15: (134, {"nurbs": 17}),
        18: (45, {"vertices": [0, 0, .001, 0]}), 19: (45, {"vertices": [.001, 2e-7, 0, 0]}),
        20: (128, {"knots": [0, 1]}), 21: (127, {"mult": [2, 2]}),
    }
    for i in (16, 17):
        nodes[i] = (125, {"bspline_vertices": i + 2, "vertex_dim": 2, "n_vertices": 2, "degree": 1,
                          "knots": 20, "knot_mult": 21, "rational": "F"})
    builder = _Builder(SimpleNamespace(nodes=nodes))
    edge = builder.edge(1)
    second, _, _ = BRep_Tool.CurveOnSurface_s(edge, builder.surface(13), TopLoc_Location())
    assert second.Value(1.).XY().Coord() == pytest.approx((1., .0002))


def _capped_wall(first, wall_radius=1.001, wall_limits=(1., 0.)):
    """The rim between a planar cap (z = 0, radius 1 mm) and the wall below it, a tolerant ring with no vertices. The
    two fins run round it in opposite directions; `first` is the edge's own fin (2 the cap's, 3 the wall's). Face 40
    is the wall down to a plain circle at z = -1."""
    from types import SimpleNamespace
    from nanocct.Geom import Geom_Circle
    from nanocct.GeomConvert import GeomConvert
    from nanocct.gp import gp_Ax2
    from openswx.exchange.parasolid import _Builder
    circle = GeomConvert.CurveToBSplineCurve_s(Geom_Circle(gp_Ax2(), wall_radius))
    circle.SetNotPeriodic()  # a wall that is closed but not marked periodic
    wall = _Builder._bspline_extrusion(circle, (0, 0, 1), 1.)
    weight = 2 ** -.5
    poles = [(1, 0), (1, 1), (0, 1), (-1, 1), (-1, 0), (-1, -1), (0, -1), (1, -1), (1, 0)]
    vertices = []
    for i, (x, y) in enumerate(poles):
        w = weight if i % 2 else 1.
        vertices.extend([.001 * x * w, .001 * y * w, w])
    nodes = {
        1: (16, {"curve": 0, "fin": first, "tolerance": 2e-6}),
        2: (17, {"other": 3, "vertex": 0, "curve": 8}),
        3: (17, {"other": 2, "vertex": 0, "curve": 9, "edge": 1, "forward": 3, "sense": "+" if first == 3 else "-"}),
        8: (133, {"basis_curve": 10, "parm_1": 0., "parm_2": 4.}),
        9: (133, {"basis_curve": 11, "parm_1": wall_limits[0], "parm_2": wall_limits[1]}),
        10: (137, {"surface": 12, "b_curve": 14}), 11: (137, {"surface": 13, "b_curve": 15}),
        12: (50, {"pvec": (0, 0, 0), "normal": (0, 0, 1), "x_axis": (1, 0, 0)}), 13: (124, {}),
        14: (134, {"nurbs": 16}), 15: (134, {"nurbs": 17}),
        16: (125, {"bspline_vertices": 18, "vertex_dim": 3, "n_vertices": 9, "degree": 2,
                   "knots": 20, "knot_mult": 21, "rational": "T"}),
        17: (125, {"bspline_vertices": 19, "vertex_dim": 2, "n_vertices": 2, "degree": 1,
                   "knots": 22, "knot_mult": 23, "rational": "F"}),
        18: (45, {"vertices": vertices}), 19: (45, {"vertices": [0, 0, 2 * PI, 0]}),
        20: (128, {"knots": [0, 1, 2, 3, 4]}), 21: (127, {"mult": [3, 2, 2, 2, 3]}),
        22: (128, {"knots": [0, 1]}), 23: (127, {"mult": [2, 2]}),
        40: (14, {"loop": 41, "surface": 13, "sense": "+"}), 41: (15, {"fin": 3, "next": 42}),
        42: (15, {"fin": 43, "next": 0}),
        43: (17, {"edge": 44, "vertex": 0, "other": 0, "forward": 43, "sense": "+", "curve": 0}),
        44: (16, {"curve": 45, "fin": 43, "tolerance": None}),
        45: (31, {"centre": (0, 0, -.001), "normal": (0, 0, 1), "x_axis": (1, 0, 0), "radius": wall_radius / 1000,
                  "sense": "+"}),
    }
    reader = _Builder(SimpleNamespace(nodes=nodes))
    reader.surfaces[13] = wall
    return reader, wall


@pytest.mark.parametrize("first", [2, 3])
def test_tolerant_ring_uses_planar_outline_and_wall_trim(first):
    from build123d import Face
    from nanocct import TopoDS
    from nanocct.BRep import BRep_Tool
    from nanocct.ShapeFix import ShapeFix_Face
    from nanocct.TopLoc import TopLoc_Location
    # The wall radius is 1 micron larger than the planar cap.
    reader, wall = _capped_wall(first)
    edge = reader.edge(1)
    assert BRep_Tool.Curve_s(edge)[0].Value(1).XYZ().Coord() == pytest.approx((0., 1., 0.), abs=1e-7)
    trim, _, _ = BRep_Tool.CurveOnSurface_s(edge, wall, TopLoc_Location())
    assert trim.Value(.25).XY().Coord() == pytest.approx((PI / 2, 0.))
    assert edge.Orientation().name == ("TopAbs_FORWARD" if first == 2 else "TopAbs_REVERSED")
    # The face is built on a periodic copy of the wall, and the trim has to be on that copy.
    face = TopoDS.Face(reader.face(40))
    surface = BRep_Tool.Surface_s(face)
    assert surface.IsUPeriodic()
    trim, _, _ = BRep_Tool.CurveOnSurface_s(edge, surface, TopLoc_Location())
    assert trim is not None and trim.Value(.25).XY().Coord() == pytest.approx((PI / 2, 0.))
    fix = ShapeFix_Face(face)
    fix.Perform()
    fixed = Face(fix.Face())
    assert fixed.area == pytest.approx(2 * PI * 1.001, rel=1e-2)  # (OCC integrates rational B-splines to about 0.3 %)
    assert fixed.normal_at((1.001, 0, -.5)).X == pytest.approx(1., abs=1e-6)


def test_revolved_half_circle_has_regular_spherical_chart():
    from types import SimpleNamespace
    from openswx.exchange.parasolid import _Builder
    nodes = {1: (68, {"base": (0, 0, 0), "axis": (0, 0, 1), "x_axis": (1, 0, 0), "profile": 2}),
             2: (31, {"centre": (0, 0, 0), "normal": (0, 1, 0), "x_axis": (0, 0, 1), "radius": .003})}
    reader = _Builder(SimpleNamespace(nodes=nodes))
    surface = reader.surface(1)
    assert reader._spherical_revolution(1, surface, []).Radius() == pytest.approx(3.)
    nodes[2][1]["centre"] = (.001, 0, 0)
    assert reader._spherical_revolution(1, surface, []) is None


def test_trimmed_arc_endpoint_beats_distant_stationary_point():
    from nanocct.Geom import Geom_Circle, Geom_TrimmedCurve
    from nanocct.gp import gp_Ax2, gp_Dir, gp_Pnt
    from openswx.exchange.parasolid import _param_on
    circle = Geom_Circle(gp_Ax2(gp_Pnt(), gp_Dir(0, 0, 1)), 2)
    arc = Geom_TrimmedCurve(circle, 0., 1.5 * PI)
    assert _param_on(arc, circle.Value(-.01)) == pytest.approx(0.)


def test_cone_apex_closes_full_turn():
    from math import sqrt
    from nanocct.BRep import BRep_Builder
    from nanocct.BRepBuilderAPI import BRepBuilderAPI_MakeVertex
    from nanocct.Geom import Geom_ConicalSurface
    from nanocct.TopoDS import TopoDS_Face
    from nanocct.gp import gp_Ax3
    from build123d import Face
    from openswx.exchange.parasolid import _Builder
    surface = Geom_ConicalSurface(gp_Ax3(), PI / 4, 2)
    vertex = BRepBuilderAPI_MakeVertex(surface.Apex()).Vertex()
    face = TopoDS_Face()
    BRep_Builder().MakeFace(face, surface, 1e-7)
    _Builder._cone_apex(face, surface, vertex)
    from nanocct.BRepTools import BRepTools
    assert len(Face(face).wires()) == 1
    assert BRepTools.UVBounds_s(face) == pytest.approx((0, 2 * PI, -2 * sqrt(2), -2 * sqrt(2)))


def test_spherical_zone_strips_retraced_seam_and_preserves_rings():
    from math import sqrt
    from nanocct.BRep import BRep_Builder
    from nanocct.BRepBuilderAPI import BRepBuilderAPI_MakeEdge
    from nanocct.Geom import Geom_SphericalSurface
    from nanocct.TopoDS import TopoDS_Wire
    from nanocct.gp import gp_Ax2, gp_Ax3, gp_Circ, gp_Dir, gp_Pnt
    from build123d import Wire
    from openswx.exchange.parasolid import _Builder
    sphere = Geom_SphericalSurface(gp_Ax3(), 5.)
    builder = BRep_Builder()
    rings = []
    for x in (-3., 3.):
        wire = TopoDS_Wire()
        builder.MakeWire(wire)
        circle = gp_Circ(gp_Ax2(gp_Pnt(x, 0, 0), gp_Dir(1, 0, 0)), sqrt(25 - x * x))
        builder.Add(wire, BRepBuilderAPI_MakeEdge(circle).Edge())
        seam = BRepBuilderAPI_MakeEdge(gp_Pnt(x, 0, 4), gp_Pnt(0, 0, 5)).Edge()
        builder.Add(wire, seam)
        builder.Add(wire, seam.Reversed())
        rings.append(wire)
    surface, cleaned = _Builder._spherical_zone(sphere, rings)
    assert surface.Position().Direction().Coord() == pytest.approx((1, 0, 0))
    assert [Wire(w).length for w in cleaned] == pytest.approx([8 * PI, 8 * PI])


def _xt_reader(nodes):
    from types import SimpleNamespace
    from openswx.exchange.parasolid import _Builder
    return _Builder(SimpleNamespace(nodes=nodes))


def _quarter_cylinder_cut(past, owner=16, vertex=None):
    """Curve 1: a radius 10 quarter cylinder (rational B-surface) cut by z = 5. The saved chart ends `past` mm beyond
    the patch, at an 'L' limit. Its edge ends there too, or at the angle `vertex`."""
    import math
    r, h = .010, .010
    poles = []
    for x, y, w in ((r, 0, 1), (r, r, 2 ** -.5), (0, r, 1)):
        for z in (0, h):
            poles += [x * w, y * w, z * w, w]
    angles = [i * PI / 16 for i in range(8)] + [PI / 2 + past / 10]
    chart = [(r * math.cos(a), r * math.sin(a), .005) for a in angles]
    end = chart[-1] if vertex is None else (r * math.cos(vertex), r * math.sin(vertex), .005)
    return _xt_reader({
        1: (38, {"surface": [2, 3], "chart": 4, "start": 0, "end": 5, "owner": 9, "sense": "+"}),
        9: (owner, {"fin": 20}), 20: (17, {"other": 21, "vertex": 22}), 21: (17, {"other": 20, "vertex": 23}),
        22: (18, {"point": 24}), 23: (18, {"point": 25}), 24: (29, {"pvec": end}), 25: (29, {"pvec": chart[0]}),
        2: (124, {"nurbs": 6}), 3: (50, {"pvec": (0, 0, .005), "normal": (0, 0, 1), "x_axis": (1, 0, 0)}),
        4: (40, {"hvec": chart}), 5: (41, {"type": "L", "hvec": chart[-1:]}),
        6: (126, {"n_u_vertices": 3, "n_v_vertices": 2, "vertex_dim": 4, "bspline_vertices": 7, "rational": "T",
                  "u_knots": 8, "u_knot_mult": 10, "v_knots": 8, "v_knot_mult": 11, "u_degree": 2, "v_degree": 1,
                  "u_periodic": "F", "v_periodic": "F"}),
        7: (45, {"vertices": poles}), 8: (128, {"knots": [0, 1]}),
        10: (127, {"mult": [3, 3]}), 11: (127, {"mult": [2, 2]})})


@pytest.mark.parametrize("past", [0., 1e-8, 1e-6, 1e-5])
def test_intersection_ending_just_past_its_surface_stays_exact(past):
    """The exact arc passes through the chart, so every point stays 10 mm from the axis."""
    import math
    reader = _quarter_cylinder_cut(past)
    curve = reader.curve(1)
    t0, t1 = curve.FirstParameter(), curve.LastParameter()
    points = [curve.Value(t0 + (t1 - t0) * k / 200) for k in range(201)]
    assert max(abs(math.hypot(p.X(), p.Y()) - 10) for p in points) < 1e-6
    assert not reader.warnings


def _spline_2d(first, uv, knots=(0, 1)):
    """Nodes first..first+4: a degree 1 parameter curve through `uv` pairs."""
    return {first: (134, {"nurbs": first + 1}),
            first + 1: (136, {"bspline_vertices": first + 2, "vertex_dim": 2, "n_vertices": len(uv) // 2, "degree": 1,
                              "knots": first + 3, "knot_mult": first + 4, "rational": "F"}),
            first + 2: (45, {"vertices": list(uv)}), first + 3: (128, {"knots": list(knots)}),
            first + 4: (127, {"mult": [2, 2]})}


@pytest.mark.parametrize("major", [.007, -.002])
def test_surface_curve_parameters_on_a_torus(major):
    """XT: ((R + r cos v) cos u, (R + r cos v) sin u, r sin v), also for the inner sheet with a negative R."""
    import math
    from build123d import Edge
    minor, u, v = .005, .4, .3
    reader = _xt_reader({
        1: (54, {"centre": (0, 0, 0), "axis": (0, 0, 1), "x_axis": (1, 0, 0), "major_radius": major, "minor_radius": minor}),
        **_spline_2d(10, [u, v, u + .5, v])})
    edge = Edge(reader._sp_edge({"surface": 1, "b_curve": 10}, 0, 0, "+"))
    for k, angle in ((0, u), (1, u + .5)):
        ring = 1000 * (major + minor * math.cos(v))
        expected = (ring * math.cos(angle), ring * math.sin(angle), 1000 * minor * math.sin(v))
        assert tuple(edge.position_at(k)) == pytest.approx(expected, abs=1e-6)


@pytest.mark.parametrize("profile_z", [1, -1])
@pytest.mark.parametrize("half", [1, -1])
@pytest.mark.parametrize("stated", [True, False])
def test_spherical_cap_on_either_half_of_the_profile(profile_z, half, stated):
    """A cap of height 1 on a sphere of radius 3 has area 2 pi 3 1. The sphere is a full circle revolved about its
    diameter; the half in use is given by the start and end parameters, or else by the side of the x axis. The normal
    of a revolution is profile direction x rotation, so it points outward where the profile runs against the axis."""
    import math
    from build123d import Face
    from nanocct.ShapeFix import ShapeFix_Face
    # the profile is z cos t + x sin t (profile_z = 1) or its negative: t in (0, pi) is the +x or the -x half
    first = 0. if profile_z == half else PI
    against_axis = first == 0. if profile_z == 1 else first == PI
    surface = {"base": (0, 0, 0), "axis": (0, 0, 1), "x_axis": (half, 0, 0), "profile": 2, "sense": "+",
               "start_param": first if stated else None, "end_param": first + PI if stated else None}
    reader = _xt_reader({
        1: (68, surface),
        2: (31, {"centre": (0, 0, 0), "normal": (0, 1, 0), "x_axis": (0, 0, profile_z), "radius": .003, "sense": "+"}),
        10: (14, {"loop": 11, "surface": 1, "sense": "+" if against_axis else "-"}), 11: (15, {"fin": 12, "next": 0}),
        12: (17, {"edge": 13, "vertex": 0, "other": 0, "forward": 12, "sense": "+", "curve": 0}),
        13: (16, {"curve": 14, "fin": 12, "tolerance": None}),
        14: (31, {"centre": (.002, 0, 0), "normal": (1, 0, 0), "x_axis": (0, 1, 0), "radius": math.sqrt(5) / 1000,
                  "sense": "+"})})
    fix = ShapeFix_Face(reader.face(10))
    fix.Perform()
    face = Face(fix.Face())
    assert face.area == pytest.approx(6 * PI, rel=1e-6)
    assert face.normal_at((3, 0, 0)).X == pytest.approx(1., abs=1e-6)


def _tolerant_edge(support, uv, limits, tolerance=5e-7):
    """A 10 mm edge along x with no curve of its own: its first face is the plane z = 0, the second is node 13."""
    plane = (50, {"pvec": (0, 0, 0), "normal": (0, 0, 1), "x_axis": (1, 0, 0)})
    return _xt_reader({
        1: (16, {"curve": 0, "fin": 2, "tolerance": tolerance}),
        2: (17, {"other": 3, "vertex": 4, "curve": 8}), 3: (17, {"other": 2, "vertex": 5, "curve": 9}),
        4: (18, {"point": 6}), 5: (18, {"point": 7}), 6: (29, {"pvec": (.010, 0, 0)}), 7: (29, {"pvec": (0, 0, 0)}),
        8: (133, {"basis_curve": 10, "parm_1": 0., "parm_2": 1.}),
        9: (133, {"basis_curve": 11, "parm_1": limits[0], "parm_2": limits[1]}),
        10: (137, {"surface": 12, "b_curve": 100}), 11: (137, {"surface": 13, "b_curve": 110}), 12: plane, 13: support,
        14: (67, {"section": 40, "sweep": (0, 0, 1), "sense": "+"}),
        40: (134, {"nurbs": 41}), 41: (136, {"bspline_vertices": 42, "vertex_dim": 3, "n_vertices": 2, "degree": 1,
                                             "knots": 43, "knot_mult": 44, "rational": "F"}),
        42: (45, {"vertices": [0, 0, 0, .010, 0, 0]}), 43: (128, {"knots": [0, 1]}), 44: (127, {"mult": [2, 2]}),
        **_spline_2d(100, [0, 0, .010, 0]), **_spline_2d(110, uv)})


def _stored_trim(reader, edge):
    from nanocct.BRep import BRep_Tool
    from nanocct.TopLoc import TopLoc_Location
    return BRep_Tool.CurveOnSurface_s(edge, reader.surface(13), TopLoc_Location())


_WALL = (67, {"section": 40, "sweep": (0, 0, 1), "sense": "+"})  # the wall y = 0; parameters (x / 10 mm, height in m)


@pytest.mark.parametrize("support, uv", [
    ((60, {"surface": 14, "offset": 0., "sense": "+"}), (1, 0, 0, 0)),  # an offset, not of a B-surface: not known
    ((56, {}), (1, 0, 0, 0)),  # a blend: the tube built here has parameters of its own
    (_WALL, (1, .015, 0, .015)),  # 15 mm above the edge
    (_WALL, (1, 6e-7, 0, 6e-7)),  # just outside the edge tolerance of 0.5 microns
    (_WALL, (1, 0, .5, 0)),  # half of the edge
])
def test_second_trim_off_the_edge_or_on_an_unmapped_support_is_left_out(support, uv):
    from build123d import Edge
    from nanocct.BRep import BRep_Tool
    from openswx.exchange.parasolid import _Builder
    reader = _tolerant_edge(support, uv, (0., 1.))
    if support[0] == 56:
        reader.surfaces[13] = _Builder._bspline_extrusion(reader.curve(40), (0, 0, 1), 20.)
    edge = reader.edge(1)
    assert _stored_trim(reader, edge)[0] is None
    assert Edge(edge).length == pytest.approx(10.)
    assert max(BRep_Tool.Tolerance_s(reader.vertex(i)) for i in (4, 5)) <= 1e-7


@pytest.mark.parametrize("uv, limits", [
    ((1, 4e-7, 0, 0), (0., 1.)), ((0, 0, 1, 4e-7), (1., 0.)), ((0, 0, 1, 4e-7), (0., 1.))])
def test_second_trim_within_the_edge_tolerance_is_kept(uv, limits):
    """Whichever way it is stored, the attached trim runs with the edge (from x = 0) and ends 0.4 microns high."""
    from nanocct.BRep import BRep_Tool
    reader = _tolerant_edge(_WALL, uv, limits)
    edge = reader.edge(1)
    trim, lo, hi = _stored_trim(reader, edge)
    assert trim.Value(lo).XY().Coord() == pytest.approx((0., 0.), abs=1e-9)
    assert trim.Value(hi).XY().Coord() == pytest.approx((1., 4e-4), abs=1e-9)
    assert BRep_Tool.Tolerance_s(reader.vertex(4)) < 1e-3


def test_second_trim_on_an_offset_b_surface_uses_the_parameters_of_its_base():
    """The base is the plane y = 1 over (0..1, 0..1), 10 mm by 5 mm, with its normal along -y; the offset is 1 mm."""
    reader = _tolerant_edge((60, {"surface": 50, "offset": .001, "sense": "+"}), (1, 0, 0, 0), (0., 1.))
    reader.nodes.update({
        50: (124, {"nurbs": 51, "sense": "+"}),
        51: (126, {"n_u_vertices": 2, "n_v_vertices": 2, "vertex_dim": 3, "bspline_vertices": 52, "rational": "F",
                   "u_knots": 43, "u_knot_mult": 44, "v_knots": 43, "v_knot_mult": 44, "u_degree": 1, "v_degree": 1,
                   "u_periodic": "F", "v_periodic": "F"}),
        52: (45, {"vertices": [0, .001, 0, 0, .001, .005, .010, .001, 0, .010, .001, .005]})})
    trim, lo, hi = _stored_trim(reader, reader.edge(1))
    assert trim.Value(lo).XY().Coord() == pytest.approx((0., 0.), abs=1e-9)
    assert trim.Value(hi).XY().Coord() == pytest.approx((1., 0.), abs=1e-9)


def test_second_trim_that_cannot_be_built_leaves_the_edge():
    from build123d import Edge
    reader = _tolerant_edge(_WALL, (1, 0, 0, 0), (.2, 1.2))  # past the end of its curve
    edge = reader.edge(1)
    assert Edge(edge).length == pytest.approx(10.)
    assert _stored_trim(reader, edge)[0] is None
    assert any("second face" in w for w in reader.warnings)


def test_ring_wall_trim_that_cannot_be_built_leaves_the_cap_outline():
    from build123d import Edge
    reader, wall = _capped_wall(2, wall_limits=(1.2, .2))
    assert Edge(reader.edge(1)).length == pytest.approx(2 * PI, rel=1e-6)
    assert any("second face" in w for w in reader.warnings)


def test_ring_wall_trim_off_the_cap_outline_is_left_out():
    from build123d import Edge
    from nanocct.BRep import BRep_Tool
    from nanocct.TopLoc import TopLoc_Location
    reader, wall = _capped_wall(2, wall_radius=1.01)  # 10 microns out, on an edge tolerance of 2
    edge = reader.edge(1)
    assert BRep_Tool.CurveOnSurface_s(edge, wall, TopLoc_Location())[0] is None
    assert Edge(edge).length == pytest.approx(2 * PI, rel=1e-6)


@pytest.mark.parametrize("support, uv, expected", [
    # section x = 10 mm t swept along z by a length in metres
    ((67, {"section": 40, "sweep": (0, 0, 1), "sense": "+"}), (.25, .004), (2.5, 0, 4)),
    # bilinear patch over (0..2, 0..3): (4 u, 4 v, u v), so its knots are neither lengths nor angles
    ((124, {"nurbs": 50}), (.5, 1.), (2, 4, .5)),
])
def test_surface_curve_parameters_on_swept_and_spline_supports(support, uv, expected):
    from build123d import Edge
    reader = _tolerant_edge(support, (*uv, uv[0] + .1, uv[1]), (0., 1.))
    reader.nodes.update({
        50: (126, {"n_u_vertices": 2, "n_v_vertices": 2, "vertex_dim": 3, "bspline_vertices": 51, "rational": "F",
                   "u_knots": 52, "u_knot_mult": 44, "v_knots": 53, "v_knot_mult": 44, "u_degree": 1, "v_degree": 1,
                   "u_periodic": "F", "v_periodic": "F"}),
        51: (45, {"vertices": [0, 0, 0, 0, .012, 0, .008, 0, 0, .008, .012, .006]}),
        52: (128, {"knots": [0, 2]}), 53: (128, {"knots": [0, 3]})})
    edge = Edge(reader._sp_edge({"surface": 13, "b_curve": 110}, 0, 0, "+"))
    assert tuple(edge.position_at(0)) == pytest.approx(expected, abs=1e-6)


def test_cone_tip_named_by_its_apex_has_the_whole_area():
    """Radius 3 at height 3: the lateral area is pi r l = pi 3 (3 sqrt 2)."""
    from build123d import Face
    from nanocct.ShapeFix import ShapeFix_Face
    half = 2 ** -.5
    reader = _xt_reader({
        1: (52, {"pvec": (0, 0, .003), "axis": (0, 0, 1), "x_axis": (1, 0, 0), "radius": .003, "sin_half_angle": half,
                 "cos_half_angle": half, "sense": "+"}),
        10: (14, {"loop": 11, "surface": 1, "sense": "+"}),
        11: (15, {"fin": 12, "next": 15}), 15: (15, {"fin": 16, "next": 0}),
        12: (17, {"edge": 13, "vertex": 0, "other": 0, "forward": 12, "sense": "-", "curve": 0}),
        16: (17, {"edge": 0, "vertex": 17, "other": 0, "forward": 16, "sense": "+", "curve": 0}),
        17: (18, {"point": 18}), 18: (29, {"pvec": (0, 0, 0)}),
        13: (16, {"curve": 14, "fin": 12, "tolerance": None}),
        14: (31, {"centre": (0, 0, .003), "normal": (0, 0, 1), "x_axis": (1, 0, 0), "radius": .003, "sense": "+"})})
    fix = ShapeFix_Face(reader.face(10))
    fix.Perform()
    assert Face(fix.Face()).area == pytest.approx(9 * PI * 2 ** .5, rel=1e-6)


def test_spherical_zone_across_the_stored_poles_has_the_area_between_its_cuts():
    """The planes x = -3 and x = 3 leave a zone of area 2 pi r h = 60 pi on a sphere of radius 5 whose stored axis
    is z. Each loop runs from its circle to the pole (0, 0, 5) and straight back."""
    from build123d import Face
    from nanocct.ShapeFix import ShapeFix_Face
    nodes = {1: (53, {"centre": (0, 0, 0), "radius": .005, "axis": (0, 0, 1), "x_axis": (1, 0, 0), "sense": "+"}),
             2: (18, {"point": 3}), 3: (29, {"pvec": (0, 0, .005)}),
             10: (14, {"loop": 20, "surface": 1, "sense": "+"})}
    for n, x in ((20, -3), (40, 3)):
        # the zone lies on the +x side of the first circle and on the -x side of the second
        circle_sense = "+" if x < 0 else "-"
        nodes.update({
            n: (15, {"fin": n + 1, "next": 40 if n == 20 else 0}),
            n + 1: (17, {"edge": n + 5, "vertex": n + 8, "other": n + 4, "forward": n + 2, "sense": circle_sense}),
            n + 2: (17, {"edge": n + 6, "vertex": 2, "other": n + 3, "forward": n + 3, "sense": "+"}),
            n + 3: (17, {"edge": n + 6, "vertex": n + 8, "other": n + 2, "forward": n + 1, "sense": "-"}),
            n + 4: (17, {"edge": n + 5, "vertex": n + 8, "other": n + 1, "forward": n + 4, "sense": "+"}),
            n + 5: (16, {"curve": n + 10, "fin": n + 1, "tolerance": None}),
            n + 6: (16, {"curve": n + 11, "fin": n + 2, "tolerance": None}),
            n + 8: (18, {"point": n + 9}), n + 9: (29, {"pvec": (x / 1000, 0, .004)}),
            n + 10: (31, {"centre": (x / 1000, 0, 0), "normal": (1, 0, 0), "x_axis": (0, 0, 1), "radius": .004,
                          "sense": "+"}),
            # the great circle through both poles, running from this vertex to the pole
            n + 11: (31, {"centre": (0, 0, 0), "normal": (0, -x / 3, 0), "x_axis": (x / 3, 0, 0), "radius": .005,
                          "sense": "+"})})
    fix = ShapeFix_Face(_xt_reader(nodes).face(10))
    fix.Perform()
    assert Face(fix.Face()).area == pytest.approx(60 * PI, rel=1e-6)


def test_far_limit_counts_for_an_edge_but_not_for_a_spine():
    """The chart of a radius 10 arc runs 2 mm past its quarter cylinder, to an 'L' limit. On an edge that end is a
    vertex the curve has to reach; on the spine of a blend it is artificial, and the exact arc is kept."""
    import math
    from openswx.exchange.parasolid import _dist_on
    for owner in (16, 56):
        reader = _quarter_cylinder_cut(2., owner)
        curve = reader.curve(1)
        end = reader._pnt(reader.nodes[5][1]["hvec"][0])
        assert (_dist_on(curve, end) < 1e-4) == (owner == 16)
    t0, t1 = curve.FirstParameter(), curve.LastParameter()
    points = [curve.Value(t0 + (t1 - t0) * k / 200) for k in range(201)]
    assert max(abs(math.hypot(p.X(), p.Y()) - 10) for p in points) < 1e-6


def test_blend_on_part_of_a_closed_spine_is_a_tube_open_at_both_ends():
    """A 0.3 mm ball rolls along part of the closed curve where a sphere (radius 5) meets a cylinder (radius 2, axis
    at x = 1). The chart runs through the curve's start point. A tube round the whole curve closes on itself there,
    and ShapeFix then laid some edges of the face a whole turn away (area -8e7 mm2 on a sample part)."""
    import math
    from nanocct.ShapeAnalysis import ShapeAnalysis_Surface
    chart = []
    for k in range(-8, 9):
        x, y = 1 + 2 * math.cos(k / 8), 2 * math.sin(k / 8)
        chart.append((x / 1000, y / 1000, math.sqrt(25 - x * x - y * y) / 1000))
    reader = _xt_reader({
        1: (56, {"spine": 2, "range": (-.0003, .0003), "surface": [3, 4]}),
        2: (38, {"surface": [3, 4], "chart": 5, "start": 0, "end": 0, "owner": 1, "sense": "+"}),
        3: (53, {"centre": (0, 0, 0), "radius": .005, "axis": (0, 0, 1), "x_axis": (1, 0, 0), "sense": "+"}),
        4: (51, {"pvec": (.001, 0, 0), "axis": (0, 0, 1), "x_axis": (1, 0, 0), "radius": .002, "sense": "+"}),
        5: (40, {"hvec": chart})})
    tube = reader.surface(1)
    assert reader.curve(2).IsPeriodic() and not reader.warnings
    u, _, start, end = tube.Bounds()
    assert tube.Value(u, start).Distance(tube.Value(u, end)) > 1.
    on_tube = ShapeAnalysis_Surface(tube)
    for h in chart:
        on_tube.ValueOfUV(reader._pnt(h), 1e-6)
        assert on_tube.Gap() == pytest.approx(.3, abs=1e-5)


def test_limit_beyond_the_vertices_of_its_edge_is_artificial():
    """The edge ends at 80 degrees; its chart runs on to an 'L' limit 2 mm past the surface. The exact arc is kept."""
    import math
    reader = _quarter_cylinder_cut(2., vertex=math.radians(80))
    curve = reader.curve(1)
    t0, t1 = curve.FirstParameter(), curve.LastParameter()
    points = [curve.Value(t0 + (t1 - t0) * k / 200) for k in range(201)]
    assert max(abs(math.hypot(p.X(), p.Y()) - 10) for p in points) < 1e-6
    assert not reader.warnings
