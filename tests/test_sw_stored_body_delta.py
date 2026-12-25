"""What a rebuilt SOLIDWORKS part takes from its stored body: reading the difference between the stored body and the
part so far must leave the part as it is, so that the saved document regenerates to the same body.

The shapes are openswx's own: a full ring (torus) as the part so far, and as the stored body a hollow quarter of it
turned by a few millionths of a radian. The two surfaces nearly coincide, and a boolean on them that may change its
arguments widens the ring's tolerance from 1e-7 mm to more than the ring's own size."""
from __future__ import annotations

import math

import pytest
from build123d import Axis, Compound, Edge, Face, Plane, Solid, Wire

from openswx.core.document import PartDocument
from openswx.core.features import body_key, encode_shape, same_body
from openswx.exchange.sw_rebuild import _base

R, OUTER, INNER = 60.0, 30.0, 27.0  # mm: the ring's radius, the pipe's outer and inner radius
RING = 2 * math.pi**2 * R * OUTER**2
ELBOW = 2 * math.pi**2 * R * (OUTER**2 - INNER**2) / 4
BLOCK = 10.0 * 12.0 * 14.0


def _tolerance(shape) -> float:
    from nanocct.ShapeAnalysis import ShapeAnalysis_ShapeTolerance
    return ShapeAnalysis_ShapeTolerance().Tolerance(shape.wrapped, 1)  # (1: the largest)


def _pipe(radius: float, angle: float) -> Solid:
    section = Face(Wire(Edge.make_circle(radius, Plane((R, 0, 0), x_dir=(1, 0, 0), z_dir=(0, 1, 0)))))
    return Solid.revolve(section, angle, Axis.Z)


def _elbow():
    """The hollow quarter ring, turned 5.7e-4 degrees about a line across its first end."""
    return (_pipe(OUTER, 90) - _pipe(INNER, 90)).rotate(Axis((R, 0, 0), (0, 1, 0)), 5.7e-4).solids()[0]


def _ring_part() -> PartDocument:
    path = Wire(Edge.make_circle(R))
    ring = Solid.sweep(Face(Wire(Edge.make_circle(OUTER, Plane((R, 0, 0), x_dir=(1, 0, 0), z_dir=(0, 1, 0))))), path)
    doc = PartDocument("t")
    doc.add_feature("import", {"brep": encode_shape(ring), "op": "add"}, name="Ring")
    assert doc.body.volume == pytest.approx(RING, rel=1e-6)
    return doc


def _reloaded(doc: PartDocument) -> PartDocument:
    again = PartDocument("again")
    again.load_dict(doc.to_dict())
    assert not [k for k, v in again.state.items() if v.get("status") == "error"]
    return again


def test_the_rest_of_a_part_leaves_the_body_before_it_alone():
    doc, stored = _ring_part(), _elbow()
    ring = doc.body
    before, key = _tolerance(ring), body_key(ring)
    assert _base._lump(doc, _base._Oracle(stored), "Rest") == "imported"
    assert _tolerance(ring) == pytest.approx(before) and same_body(key, body_key(ring))
    for d in (doc, _reloaded(doc)):
        assert d.body.volume == pytest.approx(ELBOW, rel=1e-6)


def test_an_imported_feature_regenerates_to_the_same_body(monkeypatch):
    """Only the block carries the feature's id, so only the block is added; it stands clear of the ring."""
    block = Solid.make_box(10, 12, 14, Plane((150, 0, 0)))
    doc, stored = _ring_part(), Compound([_elbow(), block])
    ring = doc.body
    before = _tolerance(ring)
    monkeypatch.setattr(_base, "_tagged_faces", lambda *a, **k: [block.faces()[0]])
    assert _base._import_delta(doc, _base._Oracle(stored), "", None, "Block", 1, {}) == "imported"
    assert _tolerance(ring) == pytest.approx(before)
    again = _reloaded(doc)
    for d in (doc, again):
        assert d.body.volume == pytest.approx(RING + BLOCK, rel=1e-6)
    assert same_body(body_key(doc.body), body_key(again.body))


def test_trying_a_feature_leaves_the_part_alone():
    doc = _ring_part()
    ring = doc.body
    before, key = _tolerance(ring), body_key(ring)
    _base._trial(doc, "import", {"brep": encode_shape(_elbow()), "op": "cut"}, "Try")
    assert doc.body is ring and [f["name"] for f in doc.features] == ["Ring"]
    assert _tolerance(ring) == pytest.approx(before) and same_body(key, body_key(ring))


def test_a_feature_taken_out_again_leaves_the_body_as_it_was_built():
    doc = _ring_part()
    before = _tolerance(doc.body)
    doc.add_feature("import", {"brep": encode_shape(_elbow()), "op": "cut"}, name="Wrong")
    _base._drop(doc, ["Wrong", "Wrong (cut)"])
    assert [f["name"] for f in doc.features] == ["Ring"]
    assert _tolerance(doc.body) == pytest.approx(before)
    assert doc.body.volume == pytest.approx(RING, rel=1e-6)


def test_only_pieces_that_reach_a_tagged_face_are_imported(monkeypatch):
    """Two blocks are missing. The tagged face belongs to one of them; the other is close to it but clear of it."""
    near = Solid.make_box(10, 12, 14, Plane((150, 0, 0)))
    other = Solid.make_box(3, 3, 3, Plane((160.5, 0, 0)))  # 0.5 mm from the face at x = 160
    doc = _ring_part()
    stored = Compound([_pipe(OUTER, 360), near, other])
    face = max(near.faces(), key=lambda f: f.center().X)
    monkeypatch.setattr(_base, "_tagged_faces", lambda *a, **k: [face])
    assert _base._import_delta(doc, _base._Oracle(stored), "", None, "Block", 1, {}) == "imported"
    assert doc.body.volume == pytest.approx(RING + BLOCK, rel=1e-6)


def test_two_features_are_taken_out_in_one_go():
    """The wrong cut and the block added after it: neither is built again on the way out."""
    from openswx.core import features
    doc = _ring_part()
    block = Solid.make_box(10, 12, 14, Plane((150, 0, 0)))
    doc.add_feature("import", {"brep": encode_shape(_elbow()), "op": "cut"}, name="Wrong")
    doc.add_feature("import", {"brep": encode_shape(block), "op": "add"}, name="Wrong (cut)")
    built, real = [], features.BUILDERS["import"]
    features.BUILDERS["import"] = lambda c, p, n: (built.append(n), real(c, p, n))[1]
    try:
        doc.__dict__["_rb_cache"].clear()
        _base._drop(doc, ["Wrong", "Wrong (cut)"])
    finally:
        features.BUILDERS["import"] = real
    assert built == ["Ring"]
    doc.add_feature("import", {"brep": encode_shape(block), "op": "add"}, name="Next")
    for d in (doc, _reloaded(doc)):
        assert d.body.volume == pytest.approx(RING + BLOCK, rel=1e-6)


def test_a_piece_against_a_tilted_round_face_is_found(monkeypatch):
    """The kernel's quick box of a tilted torus can stop short of it: a piece lying there still counts as touching."""
    ring = Solid.make_torus(40, 12)
    face = ring.faces()[0]
    bar = Solid.make_box(5, 5, 5, Plane((52, -2.5, -2.5)))  # its side lies against the ring's outermost circle
    doc = PartDocument("t")
    doc.add_feature("import", {"brep": encode_shape(ring), "op": "add"}, name="Ring")
    real = type(face).bounding_box

    def short(self, *a, **k):  # the ring's box 0.43 mm short at that side, the worst seen on tilted tori
        box = real(self, *a, **k)
        if self is face:
            from build123d import Vector
            return type("Short", (), {"min": box.min, "max": Vector(52 - 0.43, box.max.Y, box.max.Z), "diagonal": box.diagonal})()
        return box
    monkeypatch.setattr(type(face), "bounding_box", short)
    monkeypatch.setattr(_base, "_tagged_faces", lambda *a, **k: [face])
    assert _base._import_delta(doc, _base._Oracle(Compound([ring, bar])), "", None, "Bar", 1, {}) == "imported"


def test_the_same_difference_is_worked_out_once(monkeypatch):
    """A feature of which the stored body shows nothing comes in with the rest of the part: one comparison for both."""
    doc, stored = _ring_part(), Compound([_elbow(), Solid.make_box(10, 12, 14, Plane((150, 0, 0)))])
    far = Solid.make_box(1, 1, 1, Plane((900, 0, 0))).faces()[0]
    monkeypatch.setattr(_base, "_tagged_faces", lambda *a, **k: [far])
    cuts, real = [], type(stored).__sub__
    monkeypatch.setattr(type(stored), "__sub__", lambda a, b: (cuts.append(1), real(a, b))[1])
    oracle = _base._Oracle(stored)
    assert _base._import_delta(doc, oracle, "", None, "Nothing", 1, {}) == "present"
    first = len(cuts)
    assert _base._lump(doc, oracle, "Rest") == "imported" and len(cuts) == first
    assert doc.body.volume == pytest.approx(ELBOW + BLOCK, rel=1e-6)


def test_a_body_that_is_the_stored_one_is_not_measured_again(monkeypatch):
    doc, stored = _ring_part(), _elbow()
    oracle = _base._Oracle(stored)
    assert not _base._is_stored(doc, oracle)
    assert _base._lump(doc, oracle, "Rest") == "imported"
    assert _base._is_stored(doc, oracle)
    monkeypatch.setattr(_base, "_mesh_volume", lambda *a, **k: pytest.fail("measured"))
    assert _base._size(doc, oracle)[0] == pytest.approx(ELBOW, rel=1e-6) and _base._deviation(doc, oracle) == 0.0
    doc.add_feature("import", {"brep": encode_shape(Solid.make_box(10, 12, 14, Plane((150, 0, 0)))), "op": "add"}, name="More")
    assert not _base._is_stored(doc, oracle)


def test_scoring_a_body_leaves_it_alone():
    doc, stored = _ring_part(), _elbow()
    before, was, oracle = _tolerance(doc.body), _tolerance(stored), _base._Oracle(stored)
    oracle._common(doc.body, RING)
    assert _tolerance(doc.body) == pytest.approx(before) and _tolerance(stored) == pytest.approx(was)
    a, b = Solid.make_box(10, 10, 10), Solid.make_box(10, 10, 10, Plane((5, 0, 0)))
    assert _base._Oracle(a)._common(b, 1000.0) == pytest.approx(5 * 10 * 10, rel=1e-9)
