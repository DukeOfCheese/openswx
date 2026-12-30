"""What a feature works on is a copy of what was built before it (features.own_copy, features.build). The copy has to be
the same shape in every way but one: its faces, edges and vertices are its own. Each property is checked by itself, for
every kind of shape, held either way round, where it was made, moved and mirrored, alone and in lists."""
import math
from pathlib import Path

import pytest
from build123d import Color, Compound, Location, Plane, RigidJoint, Solid, Vector, Vertex

from openswx import session as S
from openswx.core.features import own_copy

PLACE = Location((5, 6, 7), (10, 20, 30))
KINDS = ("vertices", "edges", "wires", "faces", "shells", "solids", "compounds")
PLACES = {"made": lambda s: s, "moved": lambda s: s.moved(PLACE), "mirrored": lambda s: s.mirror(Plane.YZ),
          "mirrored and moved": lambda s: s.mirror(Plane.YZ).moved(PLACE)}
HELD = {"alone": lambda s: own_copy(s), "listed": lambda s: own_copy([s, Solid.make_box(1, 1, 1)])[0],
        "nested": lambda s: own_copy([("add", [s]), None, 3.0])[0][1][0]}


def _turned(shape):
    import copy
    from build123d.topology.shape_core import downcast
    out = copy.copy(shape)
    out.wrapped = downcast(shape.wrapped.Reversed())
    return out


def _shapes(kind, place):
    """The parts of one kind of a plate with a hole, and each of them the other way round."""
    plate = PLACES[place]((Solid.make_box(20, 16, 5) - Solid.make_cylinder(3, 5).moved(Location((8, 7, 0)))).solids()[0])
    own = [Compound([plate])] if kind == "compounds" else list(getattr(plate, kind)())
    return own + [_turned(s) for s in own]


def _way(shape) -> str:
    return shape.wrapped.Orientation().name


@pytest.fixture(params=[(k, p, h) for k in KINDS for p in PLACES for h in HELD], ids=lambda c: "-".join(c))
def pairs(request):
    kind, place, held = request.param
    shapes = _shapes(kind, place)
    assert len({_way(s) for s in shapes}) == 2
    return [(s, HELD[held](s)) for s in shapes]


def test_a_copy_is_of_the_same_kind(pairs):
    assert all(type(a) is type(b) and a.wrapped.ShapeType() == b.wrapped.ShapeType() for a, b in pairs)


def test_a_copy_is_held_the_same_way_round(pairs):
    assert [_way(a) for a, _ in pairs] == [_way(b) for _, b in pairs]


def test_the_parts_of_a_copy_are_held_the_same_way_round(pairs):
    for a, b in pairs:
        for kind in ("faces", "edges", "vertices"):
            assert [_way(x) for x in getattr(a, kind)()] == [_way(x) for x in getattr(b, kind)()]


def test_a_copy_is_in_the_same_place(pairs):
    for a, b in pairs:
        assert a.wrapped.Location().IsEqual(b.wrapped.Location())
        assert [tuple(v) for v in a.vertices()] == [pytest.approx(tuple(v), abs=1e-12) for v in b.vertices()]


def test_a_copy_is_its_own_shape(pairs):
    assert not any(a.wrapped.IsPartner(b.wrapped) for a, b in pairs)
    assert not any(x.wrapped.IsPartner(y.wrapped) for a, b in pairs for x, y in zip(a.vertices(), b.vertices()))


@pytest.mark.parametrize("place", PLACES)
def test_a_copied_face_looks_the_same_way(place):
    for face in _shapes("faces", place):
        copied = own_copy(face)
        assert (face.normal_at() - copied.normal_at()).length < 1e-12
        assert copied.area == pytest.approx(face.area, rel=1e-12)


@pytest.mark.parametrize("place", PLACES)
def test_a_copied_edge_runs_the_same_way(place):
    for edge in _shapes("edges", place):
        copied = own_copy(edge)
        assert all((edge.position_at(t) - copied.position_at(t)).length < 1e-12 for t in (0, 0.3, 1))


@pytest.mark.parametrize("turned", [False, True])
@pytest.mark.parametrize("place", PLACES)
def test_a_copied_solid_holds_the_same_volume(place, turned):
    from nanocct.BRepGProp import BRepGProp
    from nanocct.GProp import GProp_GProps
    solid = _shapes("solids", place)[turned]
    got = GProp_GProps()
    BRepGProp.VolumeProperties_s(own_copy(solid).wrapped, got)  # (signed: turned round, it is less than nothing)
    assert got.Mass() == pytest.approx((-1 if turned else 1) * (20 * 16 * 5 - math.pi * 9 * 5), rel=1e-9)


@pytest.mark.parametrize("kind", ["vertices", "edges", "faces"])
def test_a_copy_has_the_same_tolerance_and_does_not_share_it(kind):
    from nanocct.BRep import BRep_Builder, BRep_Tool
    from nanocct.ShapeFix import ShapeFix_ShapeTolerance
    for shape in _shapes(kind, "moved"):
        ShapeFix_ShapeTolerance().SetTolerance(shape.wrapped, 0.0125)
        copied = own_copy(shape)
        assert BRep_Tool.Tolerance_s(copied.wrapped) == 0.0125
        update = {"vertices": "UpdateVertex", "edges": "UpdateEdge", "faces": "UpdateFace"}[kind]
        getattr(BRep_Builder(), update)(copied.wrapped, 0.5)
        assert BRep_Tool.Tolerance_s(copied.wrapped) == 0.5 and BRep_Tool.Tolerance_s(shape.wrapped) == 0.0125


def test_a_copy_keeps_label_and_colour(pairs):
    for shape, _ in pairs:
        shape.label, shape.color = "Rim", Color(0.1, 0.2, 0.3)
        copied = own_copy([shape])[0]
        assert copied.label == "Rim" and tuple(copied.color) == tuple(shape.color)


def test_a_copy_keeps_its_joints():
    solid = Solid.make_box(2, 3, 4).moved(PLACE)
    RigidJoint("top", solid, Location((1, 1, 4)))
    copied = own_copy(solid)
    assert copied.joints["top"].parent is copied and solid.joints["top"].parent is solid
    assert (copied.joints["top"].location.position - solid.joints["top"].location.position).length < 1e-12


def test_a_copied_assembly_keeps_its_parts_and_their_places():
    left, right = Solid.make_box(1, 2, 3), Solid.make_box(1, 2, 3).moved(Location((9, 0, 0)))
    left.label, right.label = "left", "right"
    whole = Compound(label="both", children=[left, _turned(right)]).moved(PLACE)
    copied = own_copy(whole)
    assert copied.label == "both" and [c.label for c in copied.children] == [c.label for c in whole.children]
    assert [_way(c) for c in copied.children] == [_way(c) for c in whole.children] == ["TopAbs_FORWARD", "TopAbs_REVERSED"]
    assert [_way(s) for s in copied.solids()] == [_way(s) for s in whole.solids()]
    assert copied.location == whole.location
    for a, b in zip(whole.solids(), copied.solids()):
        assert (a.center() - b.center()).length < 1e-12 and not a.wrapped.IsPartner(b.wrapped)
    assert len(whole.children) == 2


def test_shapes_copied_together_stay_joined():
    box = Solid.make_box(2, 3, 4).moved(PLACE)
    faces = own_copy([box, [_turned(f) for f in box.faces()], list(box.edges())])
    own = {hash(e) for e in faces[0].edges()}
    assert len(own) == 12
    assert {hash(e) for f in faces[1] for e in f.edges()} == own == {hash(e) for e in faces[2]}


def test_what_is_no_shape_stays_as_it_is():
    marker = object()
    assert own_copy([marker, (1, "a"), None]) == [marker, (1, "a"), None]
    assert tuple(own_copy([Vertex(1, 2, 3)])[0]) == (1, 2, 3)


# --- features on the faces and edges of a plate, some held one way round and some the other ---------------------------

W, H, D, R = 40.0, 10.0, 30.0, 6.0  # mm: along X, Y and -Z; the hole's radius
PLATE = W * D * H - math.pi * R * R * H
MIDDLE = Vector(W / 2, H / 2, -D / 2)


def _plate():
    S.call("new_part", {"name": "Plate"})
    sk = S.call("create_sketch", {"plane": "Top"})["sketch"]
    S.call("sketch_rectangle", {"sketch": sk, "corner1": [0, 0], "corner2": [W, D]})
    S.call("sketch_circle", {"sketch": sk, "center": [W / 2, D / 2], "radius": R})
    S.call("extrude", {"sketch": sk, "depth": H})
    return S.APP.active_doc


def _last() -> str:
    return S.APP.active_doc.features[-1]["name"]


def _solid_measures() -> tuple[float, Vector]:
    """Volume and centre of mass, solid by solid."""
    doc = S.APP.active_doc
    assert not [v["error"] for v in doc.state.values() if v.get("error")]
    solids = doc.body.solids()
    volume = sum(s.volume for s in solids)
    return volume, sum((s.center() * s.volume for s in solids), Vector()) * (1 / volume)


def _expect(volume: float, centre: Vector) -> None:
    got, at = _solid_measures()
    assert got == pytest.approx(volume, rel=1e-6)
    assert (at - centre).length < 1e-5


SIDES = {(-1, 0, 0): H * D, (1, 0, 0): H * D, (0, 0, -1): W * H, (0, 0, 1): W * H,  # outward normal: area
         (0, -1, 0): W * D - math.pi * R * R, (0, 1, 0): W * D - math.pi * R * R}


def _side(doc, normal) -> int:
    return next(i for i, f in enumerate(doc.body.faces())
                if f.geom_type.name == "PLANE" and (f.normal_at() - Vector(*normal)).length < 1e-6)


def test_the_sides_of_the_plate_are_held_both_ways_round():
    doc = _plate()
    assert {_way(doc.body.faces()[_side(doc, n)]) for n in SIDES} == {"TopAbs_FORWARD", "TopAbs_REVERSED"}


@pytest.mark.parametrize("normal", SIDES, ids=str)
def test_a_thickened_copy_of_a_side_lies_on_the_outside(normal):
    doc = _plate()
    S.call("offset_surface", {"distance": 0, "faces": [f"Face{_side(doc, normal)}"]})
    S.call("thicken", {"surface": _last(), "thickness": 2})
    added, n = SIDES[normal] * 2, Vector(*normal)
    centre = MIDDLE + Vector(n.X * W / 2, n.Y * H / 2, n.Z * D / 2) + n
    _expect(PLATE + added, (MIDDLE * PLATE + centre * added) * (1 / (PLATE + added)))


@pytest.mark.parametrize("normal", SIDES, ids=str)
def test_cut_with_a_surface_takes_off_the_side_it_faces(normal):
    doc = _plate()
    S.call("offset_surface", {"distance": -5, "faces": [f"Face{_side(doc, normal)}"]})
    S.call("cut_with_surface", {"surface": _last()})
    gone, n = SIDES[normal] * 5, Vector(*normal)
    centre = MIDDLE + Vector(n.X * W / 2, n.Y * H / 2, n.Z * D / 2) - n * 2.5
    _expect(PLATE - gone, (MIDDLE * PLATE - centre * gone) * (1 / (PLATE - gone)))


@pytest.mark.parametrize("order", [1, -1])
def test_a_pattern_of_a_solid_knit_from_surfaces(order):
    S.call("new_part", {"name": "Knit"})

    def rectangle(plane):
        sk = S.call("create_sketch", {"plane": plane})["sketch"]
        S.call("sketch_rectangle", {"sketch": sk, "corner1": [0, 0], "corner2": [10, 8]})
        return sk
    S.call("extruded_surface", {"sketch": rectangle("Top"), "depth": 6})
    walls = _last()
    S.call("planar_surface", {"sketch": rectangle("Top")})
    bottom = _last()
    S.call("reference_plane", {"reference": "Top", "offset": 6})
    S.call("planar_surface", {"sketch": rectangle(_last())})
    S.call("knit_surface", {"surfaces": [walls, bottom, _last()][::order], "form_solid": True})
    _expect(480, Vector(5, 3, -4))
    S.call("linear_pattern", {"features": [_last()], "direction": "X", "count": 3, "spacing": 25})
    assert len(S.APP.active_doc.body.solids()) == 3
    _expect(3 * 480, Vector(30, 3, -4))


def test_a_pattern_along_an_edge_runs_the_way_the_edge_does():
    ways = set()
    for i in range(len(_plate().body.edges())):
        doc = _plate()
        edge = doc.body.edges()[i]
        if edge.geom_type.name != "LINE":
            continue
        ways.add(_way(edge))
        run = edge.position_at(1) - edge.position_at(0)
        S.call("composite_curve", {"items": [f"Edge{i}"]})
        path = _last()
        sk = S.call("create_sketch", {"plane": "Top"})["sketch"]
        S.call("sketch_circle", {"sketch": sk, "center": [100, 100], "radius": 2})
        S.call("extrude", {"sketch": sk, "depth": 5, "merge": False})
        S.call("curve_pattern", {"features": [_last()], "path": path, "count": 2})
        ends = [s.center() for s in doc.body.solids() if s.volume < 100]
        want = [Vector(100, 2.5, -100), Vector(100, 2.5, -100) + run]
        if abs(run.Y) > 1:  # (straight up, the pins overlap in one)
            assert max(s.bounding_box().max.Y for s in doc.body.solids() if s.center().X > 90) == pytest.approx(5 + max(run.Y, 0))
        else:
            assert all(min((e - w).length for e in ends) < 1e-6 for w in want), i
    assert ways == {"TopAbs_FORWARD", "TopAbs_REVERSED"}


def test_a_part_saved_before_features_got_copies_opens_the_same():
    """tests/data/parts/thickened_side.oswprt: the plate with the copy of its side at x = 0 thickened by 2 mm, saved by 0.7.3."""
    S.call("open_part", {"path": str(Path(__file__).parent / "data" / "parts" / "thickened_side.oswprt")})
    added = H * D * 2
    _expect(PLATE + added, (MIDDLE * PLATE + Vector(-1, H / 2, -D / 2) * added) * (1 / (PLATE + added)))


@pytest.mark.parametrize("normal", SIDES, ids=str)
@pytest.mark.parametrize("mode", ["internal", "natural"])
def test_an_untrimmed_side_faces_the_way_the_side_does(normal, mode):
    doc = _plate()
    S.call("untrim_surface", {"faces": [f"Face{_side(doc, normal)}"], "mode": mode})
    untrimmed = [f for f in doc.ctx.surfaces[_last()].faces()]
    assert len(untrimmed) == 1 and not untrimmed[0].inner_wires()
    assert (untrimmed[0].normal_at() - Vector(*normal)).length < 1e-9


def test_an_untrimmed_round_face_keeps_its_side():
    """The wall of a hole faces the axis; the cylinder it lies on faces away from it."""
    _plate()
    sk = S.call("create_sketch", {"plane": "Top"})["sketch"]
    S.call("sketch_circle", {"sketch": sk, "center": [200, 200], "radius": 13})
    S.call("sketch_circle", {"sketch": sk, "center": [200, 200], "radius": 7})
    S.call("extrude", {"sketch": sk, "depth": 20, "merge": False})
    doc = S.APP.active_doc
    for radius, out in ((7, -1), (13, 1)):
        n = next(i for i, f in enumerate(doc.body.faces()) if f.geom_type.name == "CYLINDER" and abs(f.radius - radius) < 1e-9)
        for mode in ("internal", "natural"):
            S.call("untrim_surface", {"faces": [f"Face{n}"], "mode": mode})
            face = doc.ctx.surfaces[_last()].faces()[0]
            at = Vector(200 + radius, 10, -200)
            assert (face.normal_at(at) - Vector(out, 0, 0)).length < 1e-9, (radius, mode)
            assert face.geom_type.name == "CYLINDER" and face.area == pytest.approx(2 * math.pi * radius * 20)


def test_the_holes_in_a_round_face_are_filled():
    S.call("new_part", {"name": "Pin"})
    sk = S.call("create_sketch", {"plane": "Top"})["sketch"]
    S.call("sketch_circle", {"sketch": sk, "center": [0, 0], "radius": 13})
    S.call("extrude", {"sketch": sk, "depth": 40})
    across = S.call("create_sketch", {"plane": "Right"})["sketch"]
    S.call("sketch_circle", {"sketch": across, "center": [0, 20], "radius": 2})
    S.call("cut_extrude", {"sketch": across, "depth": 30})
    doc = S.APP.active_doc
    n, wall = next((i, f) for i, f in enumerate(doc.body.faces()) if f.geom_type.name == "CYLINDER" and abs(f.radius - 13) < 1e-9)
    assert wall.inner_wires() and wall.area < 2 * math.pi * 13 * 40 - 10
    S.call("untrim_surface", {"faces": [f"Face{n}"]})
    face = doc.ctx.surfaces[_last()].faces()[0]
    assert not face.inner_wires() and face.is_valid and wall.inner_wires()  # (the part's own face keeps its hole)
    assert wall.area < face.area <= 2 * math.pi * 13 * 40 + 1e-6
