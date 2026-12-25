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


def test_the_copy_a_trial_builds_on_keeps_the_face_names():
    """A trial finds the faces a feature refers to by name, on the copy as on the part's own body."""
    from openswx.core import naming
    doc = PartDocument("t")
    doc.add_feature("import", {"brep": encode_shape(Solid.make_box(10, 20, 30)), "op": "add"}, name="Block")
    named = {naming.label_of_face(f, doc.body): f.center() for f in doc.body.faces()}
    assert len(named) == 6 and None not in named
    twin = _base._own_copy(doc.body)
    assert not {hash(f) for f in twin.faces()} & {hash(f) for f in doc.body.faces()}
    for label, centre in named.items():
        assert (naming.find_face(twin, label).center() - centre).length < 1e-9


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
