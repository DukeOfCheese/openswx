"""Volume, area, centre and inertia of solids whose faces are B-splines with sudden changes of speed, and offsets of them:
imported tubes and blends are made of these. Every expected value is a closed form (Pappus for the bent tubes)."""
import math

import numpy as np
import pytest
from build123d import Box, Cylinder, Edge, Face, Location, Pos, Rot, Shape, Solid, Sphere, Torus, Vector, Wire
from nanocct import TopoDS
from nanocct.BRep import BRep_Builder
from nanocct.BRepBuilderAPI import (BRepBuilderAPI_MakeEdge, BRepBuilderAPI_MakeFace, BRepBuilderAPI_MakeSolid,
                                    BRepBuilderAPI_MakeWire, BRepBuilderAPI_Sewing)
from nanocct.BRepLib import BRepLib
from nanocct.Geom import Geom_BSplineCurve, Geom_BSplineSurface, Geom_Circle, Geom_OffsetSurface
from nanocct.Geom2d import Geom2d_BSplineCurve
from nanocct.GeomAbs import GeomAbs_C2
from nanocct.GeomConvert import GeomConvert
from nanocct.GeomFill import GeomFill_Pipe
from nanocct.BRepPrimAPI import BRepPrimAPI_MakePrism
from nanocct.gp import gp_Ax2, gp_Dir, gp_Pnt, gp_Pnt2d, gp_Vec
from nanocct.NCollection import (NCollection_Array1__double, NCollection_Array1__gp_Pnt, NCollection_Array1__gp_Pnt2d, NCollection_Array1__int,
                                 NCollection_Array2__double, NCollection_Array2__gp_Pnt)
from nanocct.ShapeFix import ShapeFix_Face
from nanocct.TopoDS import TopoDS_Face, TopoDS_Shell, TopoDS_Solid

from openswx import session as S
from openswx.core import integrals
from openswx.core.features import encode_shape, mass_properties
from openswx.core.features._base import assembly_mass_properties
from openswx.exchange.parasolid import _as_long_as_round, _Builder

W = math.sqrt(0.5)
CIRCLE = [(1, 0, 1), (1, 1, W), (0, 1, 1), (-1, 1, W), (-1, 0, 1), (-1, -1, W), (0, -1, 1), (1, -1, W), (1, 0, 1)]


def _array(kind, values):
    out = kind(1, len(values))
    for i, v in enumerate(values, 1):
        out.SetValue(i, v)
    return out


def _surface(rows, v_knots, v_mults, v_degree):
    """A B-spline surface with u round a circle of four arcs; `rows`: for each v pole a function (x, y) -> (point, weight)."""
    poles, weights = NCollection_Array2__gp_Pnt(1, 9, 1, len(rows)), NCollection_Array2__double(1, 9, 1, len(rows))
    for j, row in enumerate(rows, 1):
        for i, (x, y, w) in enumerate(CIRCLE, 1):
            p, wr = row(x, y)
            poles.SetValue(i, j, gp_Pnt(*(float(c) for c in p)))
            weights.SetValue(i, j, w * wr)
    return Geom_BSplineSurface(poles, weights, _array(NCollection_Array1__double, [0.0, 1.0, 2.0, 3.0, 4.0]),
                               _array(NCollection_Array1__double, v_knots), _array(NCollection_Array1__int, [3, 2, 2, 2, 3]),
                               _array(NCollection_Array1__int, v_mults), 2, v_degree, False, False)


def uneven_cylinder(r, h):
    """The wall of a cylinder, its height run through at three very different speeds."""
    z = [0.0, 0.9 * h, 0.95 * h, h]
    return _surface([lambda x, y, z=z_: ((r * x, r * y, z), 1.0) for z_ in z], [0.0, 1.0, 2.0, 3.0], [2, 1, 1, 2], 1)


def bent(r, straight, bend):
    """The wall of a tube: straight along +Z, a quarter turn of radius `bend` towards +X, straight along +X."""
    def line(z):
        return lambda x, y: ((r * x, r * y, z), 1.0)

    def out(d):
        return lambda x, y: ((bend + d, r * y, straight + bend - r * x), 1.0)

    def corner(x, y):  # (the middle pole of the quarter: where the tangents of its ends meet)
        return (r * x, r * y, straight + bend - r * x), W
    rows = [line(0.0), line(straight / 2), line(straight), corner, out(0.0), out(straight / 2), out(straight)]
    return _surface(rows, [0.0, 1.0, 1.2, 4.0], [3, 2, 2, 3], 2)


def solid_of(*walls):
    """A closed solid from one or two walls (the second is the bore), with flat ends."""
    faces = [Face(BRepBuilderAPI_MakeFace(w, 1e-6).Face()) for w in walls]
    rims = [[e for e in f.edges() if (e @ 0 - e @ 1).length < 1e-6] for f in faces]
    middle = [[(e @ 0 + e @ 0.5) * 0.5 for e in found] for found in rims]
    ends = [Face(Wire([rims[0][i]]), [Wire([e]) for e, m in zip(rims[-1], middle[-1]) if len(walls) > 1 and (m - middle[0][i]).length < 1e-3])
            for i in range(2)]
    sew = BRepBuilderAPI_Sewing(1e-4)
    for f in faces + ends:
        sew.Add(f.wrapped)
    sew.Perform()
    made = BRepBuilderAPI_MakeSolid(TopoDS.Shell(Shape.cast(sew.SewedShape()).shells()[0].wrapped)).Solid()
    BRepLib.OrientClosedSolid_s(made)
    return Solid(made)


def test_a_cylinder_whose_wall_changes_speed():
    r, h = 7.0, 40.0
    got = mass_properties(solid_of(uneven_cylinder(r, h)), 1000.0)
    v = math.pi * r * r * h
    assert got["volume"] == pytest.approx(v, rel=1e-8)
    assert got["surface_area"] == pytest.approx(2 * math.pi * r * (r + h), rel=1e-8)
    assert got["center_of_mass"] == pytest.approx([0, 0, h / 2], abs=1e-6)
    m = v * 1e-3  # (g, at 1000 kg/m3)
    side = m * (3 * r * r + h * h) / 12
    assert np.array(got["inertia_at_com"]) == pytest.approx(np.diag([side, side, m * r * r / 2]), rel=1e-7, abs=1e-4)
    assert "warning" not in got


@pytest.mark.parametrize("wall", [0.0, 0.25, 1.5])
def test_a_bent_tube(wall):
    """Pappus: cross-section times the length of the centre line; the bore is an offset of the outer wall."""
    r, straight, bend = 5.0, 60.0, 30.0
    outer = bent(r, straight, bend)
    solid = solid_of(outer, Geom_OffsetSurface(outer, -wall * _outward(outer))) if wall else solid_of(outer)
    length = 2 * straight + math.pi / 2 * bend
    section = math.pi * (r * r - (r - wall) ** 2 if wall else r * r)
    got = mass_properties(solid)
    assert got["volume"] == pytest.approx(section * length, rel=1e-6)
    sides = 2 * math.pi * r * length + (2 * math.pi * (r - wall) * length if wall else 0)
    assert got["surface_area"] == pytest.approx(sides + 2 * section, rel=1e-6)
    x, _, z = got["center_of_mass"]  # (the tube is its own mirror image in the plane that halves the bend)
    assert x - bend == pytest.approx(straight - z, abs=1e-4)
    assert integrals.volume(solid) == pytest.approx(section * length, rel=1e-6)
    assert "warning" not in got


def _outward(surface) -> int:
    """+1 where the surface's own normal points away from the tube's middle (at its first point, on the X axis)."""
    p, du, dv = gp_Pnt(), gp_Vec(), gp_Vec()
    surface.D1(0.01, 0.01, p, du, dv)
    return 1 if du.Crossed(dv).X() > 0 else -1


def test_a_flat_face_with_a_boundary_in_pieces():
    """A plane is no problem for the kernel, but its outline can be: a stadium drawn as one spline."""
    r, a, h = 3.0, 20.0, 5.0
    points = [(0, -r, 1), (a / 2, -r, 1), (a, -r, 1), (a + r, -r, W), (a + r, 0, 1), (a + r, r, W), (a, r, 1), (a / 2, r, 1), (0, r, 1),
              (-r, r, W), (-r, 0, 1), (-r, -r, W), (0, -r, 1)]
    curve = Geom_BSplineCurve(_array(NCollection_Array1__gp_Pnt, [gp_Pnt(float(x), float(y), 0.0) for x, y, _ in points]),
                              _array(NCollection_Array1__double, [float(w) for *_, w in points]),
                              _array(NCollection_Array1__double, [0.0, 1.0, 1.1, 1.2, 4.0, 4.5, 5.0]),
                              _array(NCollection_Array1__int, [3, 2, 2, 2, 2, 2, 3]), 2)
    solid = Solid.extrude(Face(Wire([Edge(BRepBuilderAPI_MakeEdge(curve).Edge())])), Vector(0, 0, h))
    section, round_ = 2 * r * a + math.pi * r * r, 2 * a + 2 * math.pi * r
    got = mass_properties(solid)
    assert got["volume"] == pytest.approx(section * h, rel=1e-8)
    assert got["surface_area"] == pytest.approx(2 * section + round_ * h, rel=1e-7)
    assert got["center_of_mass"] == pytest.approx([a / 2, 0, h / 2], abs=1e-6)


def test_ordinary_solids_keep_the_kernels_numbers():
    from nanocct.BRepGProp import BRepGProp
    from nanocct.GProp import GProp_GProps
    solid = (Location((5, 6, 7), (10, 20, 30)) * (Box(40, 30, 20) - Cylinder(5, 20))).solids()[0]
    v, a = GProp_GProps(), GProp_GProps()
    BRepGProp.VolumeProperties_s(solid.wrapped, v)
    BRepGProp.SurfaceProperties_s(solid.wrapped, a)
    got = mass_properties(solid, 1e6)  # (so that mass and volume are the same number)
    assert got["volume"] == pytest.approx(v.Mass(), rel=1e-12) == pytest.approx(24000 - math.pi * 500, rel=1e-9)
    assert got["surface_area"] == pytest.approx(a.Mass(), rel=1e-12)
    c, m = v.CentreOfMass(), v.MatrixOfInertia()
    assert got["center_of_mass"] == pytest.approx([c.X(), c.Y(), c.Z()], rel=1e-9)
    assert np.array(got["inertia_at_com"]) == pytest.approx(np.array([[m.Value(i, j) for j in (1, 2, 3)] for i in (1, 2, 3)]), rel=1e-9, abs=1e-4)


def test_an_ordinary_solid_piece_by_piece():
    """Both ways of working give the same for a solid the kernel gets right, wherever it lies."""
    solid = (Location((50, -60, 7), (10, 20, 30)) * (Box(40, 30, 20) - Cylinder(5, 20))).solids()[0]
    a, b = integrals._by_kernel(solid.wrapped), integrals._by_pieces(solid.wrapped)
    assert (b.volume, b.area) == pytest.approx((a.volume, a.area), rel=1e-7)
    assert b.centre == pytest.approx(a.centre, abs=1e-5) and b.inertia == pytest.approx(a.inertia, rel=1e-6, abs=1.0)
    assert b.apart < 1e-5 * a.volume


def test_copies_of_a_part_in_an_assembly():
    """Volume, centre and inertia of placed and turned copies: worked out once each, by the parallel axis theorem."""
    r, h, s = 7.0, 40.0, solid_of(uneven_cylinder(7.0, 40.0))
    v = math.pi * r * r * h
    parts = [(Location((x, 0, 0)) * s, 1000.0, f"Pin-{x}") for x in (-100, 100)] + [(Location((0, 0, 0), (90, 0, 0)) * s, 3000.0, "Bar-1")]
    got = assembly_mass_properties(parts)
    assert got["volume"] == pytest.approx(3 * v, rel=1e-7) and got["mass"] == pytest.approx(5 * v * 1e-3, rel=1e-7)
    centre = np.array([0, -h / 2 * 3 / 5, h / 2 * 2 / 5])  # (turned about X, the bar runs along -Y)
    assert got["center_of_mass"] == pytest.approx(centre, abs=1e-5)
    m = v * 1e-3
    side, spin = (3 * r * r + h * h) / 12, r * r / 2
    want = np.zeros((3, 3))
    for x, mass, own, at in ((-100, m, (side, side, spin), (-100, 0, h / 2)), (100, m, (side, side, spin), (100, 0, h / 2)),
                             (0, 3 * m, (side, spin, side), (0, -h / 2, 0))):
        d = np.array(at) - centre
        want += mass * (np.diag(own) + d @ d * np.eye(3) - np.outer(d, d))
    assert np.array(got["inertia_at_com"]) == pytest.approx(want, rel=1e-6, abs=1e-1)
    turned_over = integrals.volume(Solid(s.wrapped.Reversed()))
    assert turned_over == pytest.approx(-v, rel=1e-7)


def _without_a_side(solid, side: int):
    """The solid with one of its faces left out."""
    b, shell, out = BRep_Builder(), TopoDS_Shell(), TopoDS_Solid()
    b.MakeShell(shell)
    for i, f in enumerate(solid.faces()):
        if i != side:
            b.Add(shell, f.wrapped)
    b.MakeSolid(out)
    b.Add(out, shell)
    return Solid(out)


@pytest.mark.parametrize("side", range(3))
def test_a_solid_with_a_gap_has_no_volume(side):
    got = mass_properties(_without_a_side(solid_of(uneven_cylinder(7.0, 40.0)), side))
    assert all(got[k] is None for k in ("volume", "mass", "surface_area", "center_of_mass", "inertia_at_com"))
    assert "not known" in got["warning"] and got["bodies"] == 1


def test_whoever_reads_an_unknown_volume_says_so():
    S.new_part("Gap")
    S.APP.doc.add_feature("import", {"brep": encode_shape(_without_a_side(Box(10, 10, 10).solids()[0], 0))})
    S.APP.doc.rebuild()
    model, props = S.call("get_model", {}), S.call("get_mass_properties", {})
    assert model["volume_mm3"] is None and "not known" in model["volume_warning"] and props["volume"] is None
    for name, args in (("costing", {}), ("sustainability_report", {})):
        with pytest.raises(Exception, match="not known"):
            S.call(name, args)
    S.new_assembly("Holder")
    S.insert_component("Gap")
    assert S.get_model()["volume_mm3"] is None
    got = S.call("get_mass_properties", {})
    assert got["mass"] is None and "Gap-1" in got["warning"]


def _gap_part(name="Gap"):
    S.new_part(name)
    S.APP.doc.add_feature("import", {"brep": encode_shape(_without_a_side(Box(10, 10, 10).solids()[0], 0))})
    S.APP.doc.rebuild()


def test_a_total_with_an_unknown_part_says_so():
    """A large block hides the doubt about a small part: the total is good, and still says what it does not know."""
    _gap_part("Small")
    S.new_part("Large")
    sk = S.create_sketch("Front")["sketch"]
    S.sketch_rectangle(sk, [0, 0], [200, 300])
    S.extrude(sk, 400)
    S.new_assembly("Both")
    for part in ("Large", "Small", "Small"):
        S.insert_component(part)
    for got, key in ((S.call("get_mass_properties", {}), "volume"), (S.get_model(), "volume_mm3")):
        assert got[key] == pytest.approx(200 * 300 * 400, rel=1e-3)
        said = got.get("warning") or got["volume_warning"]
        assert "Small-1, Small-2 are not known" in said and "estimate" in said


def test_the_other_answers_with_an_unknown_volume(tmp_path):
    from openswx import api
    from openswx.commands.more.viewer import viewer_payload
    _gap_part()
    doc = S.APP.doc
    part = api.Part(_existing=doc.name)
    with pytest.warns(UserWarning, match="not known"):
        assert part.volume is None
    with pytest.warns(UserWarning, match="not known"):
        assert part.mass is None
    with pytest.warns(UserWarning, match="not known"):
        assert part.area is None
    shown = viewer_payload(doc)["properties"]
    assert shown["Mass"] == shown["Volume"] == "not known" and "do not fit together" in shown["Note"]
    with pytest.raises(Exception, match="not known"):
        S.call("plastics_fill", {"gates": [[5, 5, 0]]})
    with pytest.raises(Exception, match="not known"):
        S.add_requirement("Light", "mass", "<", 5)
    doc.requirements = [{"name": "Light", "quantity": "mass", "op": "<", "value": 5}]
    check = S.check_requirements()
    assert not check["ok"] and "not known" in check["requirements"][0]["error"]
    doc.requirements = []
    S.call("set_global_variable", {"name": "n", "expression": "1"})
    study = S.call("design_study", {"variables": {"n": [1, 2]}, "objective": {"quantity": "mass", "goal": "min"}})
    assert study["best"] is None and all(r["rebuilds"] and r["mass"] is None and "not known" in r["warning"] for r in study["runs"])


def test_two_models_with_unknown_volumes_are_not_called_the_same():
    from openswx.commands import review
    _gap_part("One")
    one = S.APP.doc
    S.new_part("Two")
    S.APP.doc.add_feature("import", {"brep": encode_shape(_without_a_side(Box(10, 10, 11).solids()[0], 0))})
    S.APP.doc.rebuild()
    two = S.APP.doc
    assert review._measure(one)["volume"] is review._measure(two)["volume"] is None
    assert not review._same(review._quick(one), review._quick(two))
    got = S.compare_documents("One", "One")
    assert got["identical"] and got["measures"]["volume"] == {"a": None, "b": None}
    assert "not known" in got["measures"]["warning"]["a"]
    assert got.get("material_added_mm3") is got.get("material_removed_mm3") is None


def test_the_window_opens_an_assembly_without_waiting_for_its_volume(monkeypatch):
    S.new_part("Pin")
    S.APP.doc.add_feature("import", {"brep": encode_shape(solid_of(uneven_cylinder(7.0, 40.0)))})
    S.APP.doc.rebuild()
    S.new_assembly("Pins")
    S.insert_component("Pin")
    S.APP.asm.__dict__.pop("_volumes", None)
    S.APP.asm.__dict__.pop("_mp_cache", None)
    with monkeypatch.context() as m:
        m.setattr(integrals, "of", None)  # (working one out now is an error)
        shown = S.call("activate_document", {"name": "Pins", "include_volume": False})
    assert "volume_mm3" not in shown and shown["bodies"] == 1
    want = pytest.approx(math.pi * 49 * 40, rel=1e-7)
    assert S.get_model()["volume_mm3"] == want
    assert S.get_model(include_volume=False)["volume_mm3"] == want  # (known by now)


@pytest.mark.parametrize("outside", [True, False])
def test_a_blend_round_a_closed_edge_covers_its_quarter_turn(outside):
    """The face between the two contact circles of a ball rolled round a ring, on either side of them. ShapeFix, which adds
    the face's seam, moved one of the circles by the length of the surface's v range: 1 here, as in the imported parts."""
    around, ball = 20.0, 3.0

    def circle(r, z):
        return Geom_Circle(gp_Ax2(gp_Pnt(0, 0, z), gp_Dir(0, 0, 1)), r)
    spine = GeomConvert.CurveToBSplineCurve_s(circle(around, 0.0))
    knots = [spine.Knot(i) for i in range(1, spine.NbKnots() + 1)]
    spine.SetKnots(_array(NCollection_Array1__double, [(k - knots[0]) / (knots[-1] - knots[0]) for k in knots]))
    pipe = GeomFill_Pipe(spine, ball)
    pipe.Perform(1e-7, False, GeomAbs_C2, 11, 1000)
    face, b = TopoDS_Face(), BRep_Builder()
    b.MakeFace(face, _Builder._periodic(_as_long_as_round(pipe.Surface())), 1e-7)
    rings = [BRepBuilderAPI_MakeWire(BRepBuilderAPI_MakeEdge(c).Edge()).Wire() for c in (circle(around + ball, 0.0), circle(around, ball))]
    rings[outside] = TopoDS.Wire(rings[outside].Reversed())
    for ring in rings:
        b.Add(face, ring)
    fix = ShapeFix_Face(face)
    fix.Perform()
    quarter = 2 * math.pi * (around * ball * math.pi / 2 + ball * ball)  # (Pappus)
    want = quarter if outside else 4 * math.pi ** 2 * around * ball - quarter
    assert integrals.area(Face(fix.Face())) == pytest.approx(want, rel=1e-6)


def _reader(nodes):
    made = _Builder.__new__(_Builder)
    made.nodes = nodes
    return made


@pytest.mark.parametrize("fins, rings", [([[9]], True), ([[9, 10, 11]], False), ([[9, 10, 11], [12]], True)])
def test_only_a_blend_between_closed_edges_is_made_longer(fins, rings):
    """`fins`: the fins of each loop of the face. A blend that ends somewhere has its seam or needs none."""
    nodes = {1: (14, {"surface": 5, "loop": 2}), 6: (14, {"surface": 7, "loop": 20}), 20: (15, {"fin": 21, "next": 0}),
             21: (17, {"forward": 21, "edge": 3})}  # (a face on another surface, with a ring)
    for i, loop in enumerate(fins):
        nodes[2 + i] = (15, {"fin": loop[0], "next": 3 + i if i + 1 < len(fins) else 0})
        for k, fin in enumerate(loop):
            nodes[fin] = (17, {"forward": loop[(k + 1) % len(loop)], "edge": 30})
    assert _reader(nodes)._between_rings(5) is rings
    last = 1 + len(fins)
    nodes[last] = (15, {**nodes[last][1], "next": 2})  # (a damaged file, whose last loop points back at the first)
    assert _reader(nodes)._between_rings(5) is rings


@pytest.mark.parametrize("whole", [True, False])
@pytest.mark.parametrize("edges", [1, 2, 3])
def test_rings_of_several_edges(edges, whole):
    """A ball rolled round a circle, between two rings of `edges` edges each. `whole`: every edge refers to the points of the
    whole circle, else to its own. The edges of the second loop run against the first. And a loop that comes back."""
    circle = GeomConvert.CurveToBSplineCurve_s(Geom_Circle(gp_Ax2(gp_Pnt(0, 0, 0), gp_Dir(0, 0, 1)), 20.0))
    pipe = GeomFill_Pipe(circle, 3.0)
    pipe.Perform(1e-7, False, GeomAbs_C2, 11, 1000)

    def ring(radius, z, against, back):
        def at(k):  # (metres)
            t = 2 * math.pi * k / 60 + 0.3
            return [radius * math.cos(t) / 1000, radius * math.sin(t) / 1000, z / 1000]
        stops = [60 * k // edges for k in range(edges)] + [60]
        ways = [(i, j, "-" if against else "+") for i, j in zip(stops, stops[1:])]
        if back:  # (all but the last one, and the same again on the way back)
            ways = ways[:-1] + [(i, j, "-") for i, j, _ in ways[-2::-1]]
        base, n = len(nodes) + 10, len(ways)
        for k, (i, j, sense) in enumerate(ways):
            fin, edge, curve, chart, start, end, other = (base + 10 * k + m for m in range(7))
            nodes[chart] = (40, {"hvec": [at(m) for m in range(0 if whole else i, (60 if whole else j) + 1, 2)]})
            nodes[curve] = (38, {"chart": chart, "sense": "+"})
            nodes[edge] = (16, {"curve": curve, "fin": fin})
            for v, m in ((start, i), (end, j)):
                nodes[v] = (18, {"point": 1000 + v})
                nodes[1000 + v] = (29, {"pvec": at(m)})
            step = -1 if against else 1
            nodes[fin] = (17, {"forward": base + 10 * ((k + step) % n), "edge": edge, "vertex": end, "other": other,
                               "sense": sense})
            nodes[other] = (17, {"vertex": start})
        return base

    def reader(*loops):
        for i, fin in enumerate(loops):
            nodes[2 + i] = (15, {"fin": fin, "next": 3 + i if i + 1 < len(loops) else 0})
        nodes[1] = (14, {"surface": 5, "loop": 2})
        return _reader(nodes)
    for against in (False, True):
        nodes = {}
        assert reader(ring(23.0, 0.0, against, False))._between_rings(5, pipe.Surface())
    if edges > 1:
        nodes = {}
        assert not reader(ring(23.0, 0.0, False, True))._between_rings(5, pipe.Surface())
        nodes = {}
        made = reader(ring(23.0, 0.0, False, False))
        for i in [i for i, (kind, _) in nodes.items() if kind == 40]:
            del nodes[i]  # (a damaged file: no points)
        assert not made._between_rings(5, pipe.Surface())
    nodes = {}
    first = ring(23.0, 0.0, False, False)
    nodes[first][1]["forward"] = 0  # (and one whose loop does not close)
    assert not reader(first)._between_rings(5, pipe.Surface())


@pytest.mark.parametrize("at", [15.3, 28.2, 50.0, 85.7])
def test_a_notch_in_an_outline_of_many_pieces(at):
    """The top edge of a 100 x 20 x 5 block is one spline of 99 pieces, with a notch 8 wide and 4 deep in one place. Its
    corners are knots of full multiplicity, the others are not."""
    across, deep = 8.0, 4.0
    corners = [(100.0, 20.0), (at + across / 2, 20.0), (at + across / 2, 20 - deep), (at - across / 2, 20 - deep), (at - across / 2, 20.0), (0.0, 20.0)]
    poles, knots, mults = [corners[0]], [0.0], [4]
    for (x0, y0), (x1, y1), pieces in zip(corners, corners[1:], (47, 1, 3, 1, 47)):
        for k in range(pieces):
            poles += [(x0 + (x1 - x0) * (k + t / 3) / pieces, y0 + (y1 - y0) * (k + t / 3) / pieces) for t in (1, 2, 3)]
            knots.append(knots[-1] + 1)
            mults.append(3 if k == pieces - 1 else 2)
            if k < pieces - 1:  # (C1 there: the pole at the knot is the middle of its neighbours, and falls out)
                poles.pop()
    mults[-1] = 4
    curve = Geom_BSplineCurve(_array(NCollection_Array1__gp_Pnt, [gp_Pnt(x, y, 0.0) for x, y in poles]),
                              _array(NCollection_Array1__double, knots), _array(NCollection_Array1__int, mults), 3)
    top = Edge(BRepBuilderAPI_MakeEdge(curve).Edge())
    front = Face(Wire([top, Edge.make_line((0, 20), (0, 0)), Edge.make_line((0, 0), (100, 0)), Edge.make_line((100, 0), (100, 20))]))
    solid = Solid.extrude(front, Vector(0, 0, 5))
    got = mass_properties(solid)
    assert got["volume"] == pytest.approx(5 * (2000 - across * deep), rel=1e-9) and "warning" not in got
    assert integrals.area(front) == pytest.approx(2000 - across * deep, rel=1e-9)  # (what face_info and measure show)


def test_spans_are_joined_only_where_one_polynomial_goes_through_them():
    """200 spans of a parabola with a dent in the 71st: the dent keeps its own cuts, the rest needs few."""
    cuts = np.linspace(0.0, 1.0, 201)
    ts = np.linspace(0.0, 1.0, 1001)
    dent = np.maximum(0.0, 1 - np.abs(ts - 0.3525) / 0.0025) ** 2 * 1e-4
    keep = integrals._needed(cuts, ts, np.stack([ts, ts * (1 - ts) + dent], axis=1))
    assert keep == sorted(set(keep)) and keep[0] == 0 and keep[-1] == 200
    assert {70, 71} <= set(keep) and len(keep) < 25
    assert integrals._needed(cuts, ts, np.stack([ts, ts * (1 - ts)], axis=1)) == [0, 200]


@pytest.mark.parametrize("weights", [None, [1.0, 2.0, 0.5, 1.5, 1.0, 3.0, 1.0]])
def test_points_along_a_spline_at_once(weights):
    """The same points as the kernel's, one at a time; also at the knots and beyond the ends."""
    at = NCollection_Array1__gp_Pnt2d(1, 7)
    for i, (x, y) in enumerate([(0, 0), (1, 3), (2, -1), (4, 2), (5, 5), (7, 1), (8, 0)], 1):
        at.SetValue(i, gp_Pnt2d(x, y))
    knots, mults = _array(NCollection_Array1__double, [0.0, 1.0, 2.5, 4.0]), _array(NCollection_Array1__int, [4, 1, 2, 4])
    curve = (Geom2d_BSplineCurve(at, knots, mults, 3) if weights is None
             else Geom2d_BSplineCurve(at, _array(NCollection_Array1__double, weights), knots, mults, 3))
    ts = np.array([-0.1, 0.0, 0.3, 1.0, 1.7, 2.5, 3.9, 4.0, 4.1])
    want = [(p.X(), p.Y()) for p in map(curve.Value, ts.tolist())]
    assert integrals._along_spline(curve, ts) == pytest.approx(np.array(want), abs=1e-12)


def _faces_without(solid, left_out):
    b, shell, out = BRep_Builder(), TopoDS_Shell(), TopoDS_Solid()
    b.MakeShell(shell)
    for f in solid.faces():
        if not left_out(f):
            b.Add(shell, f.wrapped)
    b.MakeSolid(out)
    b.Add(out, shell)
    return Solid(out)


def test_a_gap_that_looks_the_same_along_x_y_and_z():
    """The volumes seen along the three axes agree with each other for these, and are wrong."""
    cube = Solid.make_box(10, 10, 10)
    corner = _faces_without(cube, lambda f: max(tuple(f.center())) > 9.9)
    octant = (Sphere(10) & Pos(5, 5, 5) * Box(10, 10, 10)).solids()[0]
    ball = _faces_without(octant, lambda f: min(tuple(f.center())) > 1)
    big = Solid.make_box(20, 20, 20)
    cut = Solid.extrude(Face(Wire.make_polygon([(20, 20, 14), (20, 14, 20), (14, 20, 20)])), Vector(10, 10, 10))
    chamfered = _faces_without((big - cut).solids()[0], lambda f: min(tuple(f.normal_at())) > 0.5)
    for solid, faces in ((corner, 3), (ball, 3), (chamfered, 6)):
        assert len(solid.faces()) == faces
        got = mass_properties(solid)
        assert got["volume"] is None and "not known" in got["warning"]


def _sewn_short(length, width, thick, short):
    """A block of six spline faces, whose top ends `short` before two of the sides: sewn all the same, closed and valid."""
    def face(a, b, c, d):
        poles = NCollection_Array2__gp_Pnt(1, 3, 1, 2)  # (degree 1, with a knot in the middle)
        for i in range(3):
            for j, (p, q) in enumerate(((a, b), (d, c))):
                poles.SetValue(i + 1, j + 1, gp_Pnt(*(x + (y - x) * i / 2 for x, y in zip(p, q))))
        u, v = _array(NCollection_Array1__double, [0.0, 1.0, 2.0]), _array(NCollection_Array1__double, [0.0, 1.0])
        um, vm = _array(NCollection_Array1__int, [2, 1, 2]), _array(NCollection_Array1__int, [2, 2])
        return BRepBuilderAPI_MakeFace(Geom_BSplineSurface(poles, u, v, um, vm, 1, 1, False, False), 1e-6).Face()
    a, b, c, d = (0, 0, 0), (length, 0, 0), (length, width, 0), (0, width, 0)
    up = [(x, y, thick) for x, y, _ in (a, b, c, d)]
    top = [(min(x, length - short), min(y, width - short), z) for x, y, z in up]
    sewing = BRepBuilderAPI_Sewing(2.5 * short)
    for f in (face(a, d, c, b), face(*top), face(a, b, up[1], up[0]), face(b, c, up[2], up[1]), face(c, d, up[3], up[2]), face(d, a, up[0], up[3])):
        sewing.Add(f)
    sewing.Perform()
    solid = BRepBuilderAPI_MakeSolid(Shape.cast(sewing.SewedShape()).shells()[0].wrapped).Solid()
    BRepLib.OrientClosedSolid_s(solid)
    return Solid(solid)


@pytest.mark.parametrize("turn", [(0, 0, 0), (20, 35, 50), (45, 0, 0), (80, 3, 10)])
@pytest.mark.parametrize("length, width, thick, short", [(1000, 1000, 0.5, 0.01), (400, 400, 0.3, 0.01), (1000, 5, 5, 0.01), (1000, 1000, 1, 0.003)])
def test_a_hairs_gap_at_the_edge_of_a_thin_body(length, width, thick, short, turn):
    """The strip that is missing lies far from the middle, along itself: that costs no volume. What it can cost is its area
    times the thickness."""
    solid = _sewn_short(length, width, thick, short).moved(Location((5, 6, 7), turn))
    assert solid.is_valid and not integrals.quick(solid)
    volume, missing = length * width * thick, (length + width) * short * thick
    got = integrals.of(solid)
    assert abs(got.volume) == pytest.approx(volume, abs=missing) and got.known
    assert abs(abs(got.volume) - volume) <= got.apart <= 1.1 * missing
    assert mass_properties(solid)["volume"] is not None


@pytest.mark.parametrize("turn", [(0, 0, 0), (20, 35, 50), (35.26, 45, 0)])
def test_every_missing_side_is_noticed(turn):
    for block in (Solid.make_box(20, 14, 9), Solid.make_box(300, 200, 1), Solid.make_box(500, 5, 5)):
        for gone in [{i} for i in range(6)] + [{0, 1}, {2, 3}, {4, 5}]:  # (a side, and two that face each other)
            faces = iter(range(6))
            open_one = _faces_without(block, lambda f: next(faces) in gone).moved(Location((5, 6, 7), turn))
            assert mass_properties(open_one)["volume"] is None, (gone, turn)


def _solid_of(faces):
    """A solid of these faces as they are, whether they meet or not."""
    builder, shell, out = BRep_Builder(), TopoDS_Shell(), TopoDS_Solid()
    builder.MakeShell(shell)
    for f in faces:
        builder.Add(shell, f.wrapped)
    builder.MakeSolid(out)
    builder.Add(out, shell)
    return Solid(out)


def _box_under_a_sheet(reach, side, short, at, slid=(0, 0, 0)):
    """A 40x30x60 box about `at`, cut off 20 below its top by a flat spline sheet that goes on to `reach`, far to one side
    (so the box round the poles is far off the body). The face on the side `side` ends `short` below the sheet, or has
    `slid` along itself."""
    x, y, z = at
    ends = [-0.1 * reach, 1.9 * reach]
    poles = NCollection_Array2__gp_Pnt(1, 2, 1, 2)
    for i in (0, 1):
        for j in (0, 1):
            poles.SetValue(i + 1, j + 1, gp_Pnt(x + ends[i], y + ends[j], z + 10))
    k, m = _array(NCollection_Array1__double, [0.0, 1.0]), _array(NCollection_Array1__int, [2, 2])
    sheet = Geom_BSplineSurface(poles, k, k, m, m, 1, 1, False, False)
    below = Shape.cast(BRepPrimAPI_MakePrism(BRepBuilderAPI_MakeFace(sheet, 1e-7).Face(), gp_Vec(0, 0, -100)).Shape()).solids()[0]
    solid = (Pos(*at) * Box(40, 30, 60)).solids()[0].intersect(below).solids()[0]
    faces = solid.faces()
    whole = max(faces, key=lambda f: f.normal_at().dot(Vector(*side)))
    if any(slid):
        return _solid_of([f.moved(Location(slid)) if f.is_same(whole) else f for f in faces])
    if not short:
        return solid
    points = [Vector(*p) for p in {(round(v.X, 6), round(v.Y, 6), round(v.Z, 6)) for v in whole.vertices()}]
    points = [Vector(p.X, p.Y, p.Z - (short if p.Z > z else 0)) for p in points]
    points.sort(key=lambda p: (p.Z, p.X + p.Y))
    a, b, c, d = points
    less = Face(Wire.make_polygon([a, b, d, c], close=True))
    if less.normal_at().dot(Vector(*side)) < 0:
        less = Face(less.wrapped.Reversed())
    return _solid_of([less if f.is_same(whole) else f for f in faces])


@pytest.mark.parametrize("at", [(0, 0, 0), (500, -300, 200)])
@pytest.mark.parametrize("side, short", [((1, 0, 0), 0.01), ((-1, 0, 0), 0.01), ((0, 1, 0), 0.01), ((0, 1, 0), 0.001), ((1, 0, 0), 0)])
@pytest.mark.parametrize("reach", [1000, 3000])
def test_centre_and_inertia_with_a_hairs_gap(reach, side, short, at):
    """All about one point near the body: a strip of 0.01 mm costs its centre and inertia as little as its volume."""
    a, b, c = 40, 30, 40  # (what is left of the box, from z = -30 to 10)
    got = integrals.of(_box_under_a_sheet(reach, side, short, at))
    volume, missing = a * b * c, short * max(a, b) * max(a, b) / 2  # (the strip's area times how far it lies from the middle)
    assert got.known and got.warning is None
    assert got.volume == pytest.approx(volume, abs=missing + 1e-6 * volume)
    want = np.diag([b * b + c * c, a * a + c * c, a * a + b * b]) * volume / 12
    out = missing / volume + 1e-6
    np.testing.assert_allclose(got.centre, np.array(at) + (0, 0, -10), atol=out * 50, rtol=0)
    np.testing.assert_allclose(got.inertia, want, atol=out * volume * 50 ** 2 + 1e-6 * want.max(), rtol=0)


@pytest.mark.parametrize("at", [(0, 0, 0), (500, -300, 200)])
@pytest.mark.parametrize("side, slid", [((1, 0, 0), (0, 0.01, 0)), ((0, 1, 0), (0.01, 0, 0)), ((-1, 0, 0), (0, 0, 0.01))])
@pytest.mark.parametrize("reach", [1000, 3000])
def test_centre_and_inertia_with_a_face_that_slid_along_itself(reach, side, slid, at):
    """It leaves as much gap on one side as it sticks out on the other: nothing in the volume shows that."""
    a, b, c = 40, 30, 40
    got, volume = integrals.of(_box_under_a_sheet(reach, side, 0, at, slid)), a * b * c
    assert got.warning is None and got.volume == pytest.approx(volume)
    out = 0.01 * (b if side[0] else a) * c / volume  # (the face's area times how far it slid)
    np.testing.assert_allclose(got.centre, np.array(at) + (0, 0, -10), atol=out * 50, rtol=0)
    want = np.diag([b * b + c * c, a * a + c * c, a * a + b * b]) * volume / 12
    np.testing.assert_allclose(got.inertia, want, atol=out * volume * 50 ** 2, rtol=0)


@pytest.mark.parametrize("at", [(0, 0, 0), (500, -300, 200)])
def test_bodies_of_one_closed_face(at):
    """They have a corner or two at most, or none, and no edge but the seam."""
    ball, ring = 4 / 3 * math.pi * 1000, 2 * math.pi ** 2 * 30 * 25
    flat = ring * (30 ** 2 / 2 + 5 / 8 * 25)
    for solid, volume, inertia in ((Sphere(10), ball, [ball * 40] * 3), (Torus(30, 5), ring, [flat, flat, ring * (900 + 0.75 * 25)])):
        got = integrals._by_pieces(solid.solids()[0].moved(Location(at)).wrapped)
        assert got.volume == pytest.approx(volume) and got.warning is None
        np.testing.assert_allclose(got.centre, at, atol=1e-6)
        np.testing.assert_allclose(got.inertia, np.diag(inertia), atol=1e-6 * max(inertia))


def test_half_a_ball_without_its_flat_side():
    """Its two or three corners say nothing about how wide it is; a whole ball has its poles only."""
    half = Sphere(10).solids()[0].intersect(Pos(0, 0, 10) * Box(40, 40, 20)).solids()[0]
    assert mass_properties(half)["volume"] == pytest.approx(2 / 3 * math.pi * 1000)
    for turn in ((0, 0, 0), (20, 35, 50)):
        assert mass_properties(_faces_without(half, lambda f: f.geom_type.name == "PLANE").moved(Location((5, 6, 7), turn)))["volume"] is None


@pytest.mark.parametrize("bent_end", [0, 1])
def test_a_face_that_is_flat_where_it_starts(bent_end):
    """Waves that die away towards one end: how many points a line across needs is not seen at that end. The area against
    Gauss points between the knots all over the face, on the kernel's own derivatives."""
    n, m, degree = 14, 3, 8
    poles = NCollection_Array2__gp_Pnt(1, n, 1, m)
    for i in range(n):
        for j in range(m):
            z = 14.0 * (-1) ** i if j == (m - 1 if bent_end else 0) else 0.0
            poles.SetValue(i + 1, j + 1, gp_Pnt(40 * i / (n - 1), 30 * j / (m - 1), z))
    spans = n - degree
    surface = Geom_BSplineSurface(
        poles, _array(NCollection_Array1__double, [float(k) for k in range(spans + 1)]), _array(NCollection_Array1__double, [0.0, 1.0]),
        _array(NCollection_Array1__int, [degree + 1] + [1] * (spans - 1) + [degree + 1]), _array(NCollection_Array1__int, [m, m]),
        degree, m - 1, False, False)
    x, w = np.polynomial.legendre.leggauss(30)
    x, w = (1 + x) / 2, w / 2
    area = 0.0
    for u, wu in ((k / 2 + a / 2, b / 2) for k in range(2 * spans) for a, b in zip(x, w)):
        for v, wv in ((k / 2 + a / 2, b / 2) for k in range(2) for a, b in zip(x, w)):
            p, du, dv = gp_Pnt(), gp_Vec(), gp_Vec()
            surface.D1(float(u), float(v), p, du, dv)
            area += wu * wv * du.Crossed(dv).Magnitude()
    assert integrals.area(Face(BRepBuilderAPI_MakeFace(surface, 1e-7).Face())) == pytest.approx(area, rel=1e-6)


def test_facets_that_share_no_edges():
    """A box and a pyramid as loose triangles: closed all the same, and exact."""
    def loose(points, triangles):
        b, shell, out = BRep_Builder(), TopoDS_Shell(), TopoDS_Solid()
        b.MakeShell(shell)
        for t in triangles:
            b.Add(shell, Face(Wire.make_polygon([points[i] for i in t])).wrapped)
        b.MakeSolid(out)
        b.Add(out, shell)
        return Solid(out)
    base = [(3, 4, 5), (9, 4, 5), (9, 10, 5), (3, 10, 5), (6, 7, 14)]
    got = mass_properties(loose(base, [(0, 2, 1), (0, 3, 2), (0, 1, 4), (1, 2, 4), (2, 3, 4), (3, 0, 4)]), 1e6)
    m = 6 * 6 * 9 / 3
    assert got["volume"] == pytest.approx(m, rel=1e-12) and "warning" not in got
    assert got["surface_area"] == pytest.approx(36 + 4 * 6 * math.hypot(9, 3) / 2, rel=1e-12)
    assert got["center_of_mass"] == pytest.approx([6, 7, 5 + 9 / 4], rel=1e-12)
    side = m * (6 * 6 / 20 + 3 * 81 / 80)
    assert np.array(got["inertia_at_com"]) == pytest.approx(np.diag([side, side, m * 36 / 10]), rel=1e-9, abs=1e-7)


def _wavy(n, length=100.0, height=20.0, deep=1.5):
    """A block whose top is a dense surface: a wave along X, straight along Y. Its volume is a sum over the spline itself."""
    knots = [0.0] * 3 + np.linspace(0, 1, n - 2).tolist() + [1.0] * 3
    middle = [sum(knots[i + 1:i + 4]) / 3 for i in range(n)]
    z = [height + deep * math.sin(25 * m) for m in middle]
    poles = NCollection_Array2__gp_Pnt(1, n, 1, n)
    for i in range(n):
        for j in range(n):
            poles.SetValue(i + 1, j + 1, gp_Pnt(length * middle[i], length * middle[j], z[i]))
    k, m = _array(NCollection_Array1__double, sorted(set(knots))), _array(NCollection_Array1__int, [4] + [1] * (n - 4) + [4])
    top = BRepBuilderAPI_MakeFace(Geom_BSplineSurface(poles, k, k, m, m, 3, 3, False, False), 1e-6).Face()
    thick = 15.0
    solid = Shape.cast(BRepPrimAPI_MakePrism(top, gp_Vec(0, 0, -thick)).Shape()).solids()[0]
    return solid, length * length * thick


def test_a_dense_face_is_worked_out_once(monkeypatch):
    solid, want = _wavy(60)
    integrals._FACES.clear()
    assert abs(integrals.volume(solid)) == pytest.approx(want, rel=1e-9)
    real, dense = integrals._pieced, []

    def counted(face, ref):
        dense.append(integrals._same_face(face, ref) is not None)
        return real(face, ref)
    monkeypatch.setattr(integrals, "_pieced", counted)
    drilled = (solid - Pos(50, 0, 10) * Rot(90, 0, 0) * Cylinder(2, 20)).solids()[0]
    assert abs(integrals.volume(drilled)) == pytest.approx(want - math.pi * 4 * 10, rel=1e-7)
    assert dense and not any(dense)
    moved = (Pos(0, 0, 500) * solid).solids()[0]
    assert abs(integrals.volume(moved)) == pytest.approx(want, rel=1e-9)


def test_several_threads_at_once():
    from concurrent.futures import ThreadPoolExecutor
    kept = integrals._Kept(3)

    def use(i):
        kept.put(i % 7, i)
        got = kept.get(i % 5)
        return got is None or got % 7 == i % 5
    with ThreadPoolExecutor(8) as pool:
        assert all(pool.map(use, range(20_000))) and len(kept.items) == 3


def test_an_overlap_that_is_not_known_is_an_estimate(monkeypatch):
    S.new_part("Block")
    S.APP.doc.add_feature("import", {"brep": encode_shape(Solid.make_box(10, 10, 10))})
    S.APP.doc.add_feature("import", {"brep": encode_shape(Solid.make_box(10, 10, 10).moved(Location((6, 0, 0))))})
    S.new_assembly("Pair")
    S.insert_component("Block")
    S.insert_component("Block", position=[0, 0, 7])
    hits = S.call("check_interference", {})["interferences"]
    assert [set(h) for h in hits] == [{"a", "b", "volume"}]
    monkeypatch.setattr(integrals, "KNOWN", -1)  # (nothing counts as known)
    assert S.call("check_interference", {})["interferences"] == [{**hits[0], "estimate": True}]
    S.activate_document("Block")
    assert all(p["estimate"] is True for p in S.call("body_interference", {})["interferences"])
