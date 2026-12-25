"""Building a feature leaves everything built before it as it was: the document keeps those bodies and builds on them
again after Undo, Delete, Suppress or an edit.

The kernel's booleans widen the tolerances of the shapes they are given, most where two surfaces nearly coincide. Here
that is a ring and a quarter tube lying in its skin, turned by 5.7e-4 degrees: joined in place, the ring's tolerance
grows from 1e-7 mm to over 100 mm, and the next feature then swallows most of the part."""
import base64
import hashlib
import math

import pytest

from openswx import session as S
from openswx.core import features, naming
from openswx.core.document import PartDocument
from openswx.core.features import Ctx, encode_shape

R, OUTER, INNER = 60.0, 30.0, 27.0  # mm: the ring's radius, the tube's outer and inner radius
RING = 2 * math.pi**2 * R * OUTER**2
TUBE = 2 * math.pi**2 * R * (OUTER**2 - INNER**2) / 4
BLOCK = 10.0 * 12.0 * 14.0
TURN = 5.7e-4  # degrees


def _profile(*radii):
    sk = S.call("create_sketch", {"plane": "Front"})["sketch"]
    for r in radii:
        S.call("sketch_circle", {"sketch": sk, "center": [R, 0], "radius": r})
    S.call("sketch_line", {"sketch": sk, "start": [0, -50], "end": [0, 50], "construction": True})
    return sk


def _ring_and_tube():
    S.call("new_part", {"name": "P"})
    S.call("revolve", {"sketch": _profile(OUTER)})
    S.call("revolve", {"sketch": _profile(OUTER, INNER), "angle": 90, "merge": False})
    a = math.radians(TURN)  # about the centre of the ring's section, (R, 0, 0)
    S.call("move_copy_body", {"bodies": [1], "axis": [0, 0, 1], "angle": TURN,
                              "translate": [R - R * math.cos(a), -R * math.sin(a), 0]})
    assert S.APP.active_doc.body.volume == pytest.approx(RING + TUBE, rel=1e-6)


@pytest.mark.parametrize("mode", ["subtract", "add"])
@pytest.mark.parametrize("back", ["undo", "delete", "suppress"])
def test_a_feature_taken_back_leaves_the_part_as_before(mode, back):
    _ring_and_tube()
    S.call("combine_bodies", {"main": 0, "tools": [1], "mode": mode})
    name = S.APP.active_doc.features[-1]["name"]
    if back == "undo":
        S.call("undo", {})
    else:
        S.call(f"{back}_feature", {"name": name})
    sk = S.call("create_sketch", {"plane": "Top"})["sketch"]
    S.call("sketch_rectangle", {"sketch": sk, "corner1": [150, 0], "corner2": [160, 12]})
    S.call("extrude", {"sketch": sk, "depth": 14})
    doc = S.APP.active_doc
    assert not [k for k, v in doc.state.items() if v.get("status") == "error"]
    assert doc.body.volume == pytest.approx(RING + TUBE + BLOCK, rel=1e-6)


def _prints(value) -> list[str]:
    """What the kernel writes for every shape in a value: geometry, topology and tolerances."""
    if hasattr(value, "wrapped") and value.wrapped is not None:
        return [hashlib.sha256(base64.b64decode(encode_shape(value))).hexdigest()]
    if isinstance(value, dict):
        return [p for v in value.values() for p in _prints(v)]
    if isinstance(value, (list, tuple)):
        return [p for v in value for p in _prints(v)]
    return []


def _held(ctx: Ctx) -> dict:
    return {k: _prints(getattr(ctx, k)) for k in ("body", "surfaces", "tools", "curves", "hollow")}


def _near_shapes():
    from build123d import Axis, Edge, Face, Plane, Solid, Wire

    def pipe(r, angle):
        return Solid.revolve(Face(Wire(Edge.make_circle(r, Plane((R, 0, 0), x_dir=(1, 0, 0), z_dir=(0, 1, 0))))), angle, Axis.Z)
    tube = (pipe(OUTER, 90) - pipe(INNER, 90)).rotate(Axis((R, 0, 0), (0, 1, 0)), TURN).solids()[0]
    return pipe(OUTER, 360), tube


@pytest.mark.parametrize("where", ["body", "surfaces", "tools", "hollow"])
def test_nothing_a_builder_can_reach_is_changed(monkeypatch, where):
    """A builder that hands an earlier shape to a boolean, from wherever the build state holds it."""
    ring, tube = _near_shapes()
    ctx = Ctx(body=ring if where == "body" else None)
    if where == "surfaces":
        ctx.surfaces["Before"] = ring
    elif where == "tools":
        ctx.tools["Before"] = [("add", ring)]
    elif where == "hollow":
        ctx.hollow["Before"] = [(ring, (0, 0, 1))]
    before = _held(ctx)

    def reach(c, p, name):
        got = {"body": lambda: c.body, "surfaces": lambda: c.surfaces["Before"], "tools": lambda: c.tools["Before"][0][1],
               "hollow": lambda: [x for v in c.hollow.values() for x in v][0][0]}[where]()
        c.info[name] = {"volume": got.cut(tube).volume}
    monkeypatch.setitem(features.BUILDERS, "reach", reach)
    features.build(ctx, "reach", {}, "Reach1")
    assert _held(ctx) == before
    held = {"body": ctx.body, "surfaces": ctx.surfaces.get("Before"), "tools": ctx.tools.get("Before", [(0, 0)])[0][1],
            "hollow": ctx.hollow.get("Before", [(0,)])[0][0]}[where]
    assert held is ring  # (not a copy: what is kept per shape, such as its display mesh, still answers)
    assert type(ctx.surfaces) is dict and type(ctx.tools) is dict


def test_a_builder_sees_shared_edges_as_shared(monkeypatch):
    """The copies a builder works on hang together as the originals do: a face still shares its edges with the next."""
    from build123d import Solid
    ctx = Ctx(tools={"Before": [("add", s) for s in Solid.make_box(2, 3, 4).faces()]})
    seen = []
    monkeypatch.setitem(features.BUILDERS, "look", lambda c, p, n: seen.extend(t for _, t in c.tools["Before"]))
    features.build(ctx, "look", {}, "Look1")
    assert len({hash(e) for f in seen for e in f.edges()}) == 12  # a box has 12 edges, each in two of its faces


def test_a_feature_that_fails_or_does_nothing_keeps_the_body(monkeypatch):
    ring, tube = _near_shapes()
    ctx = Ctx(body=ring)

    def fail(c, p, name):
        c.body.cut(tube)
        raise features.FeatureError("no")
    monkeypatch.setitem(features.BUILDERS, "fail", fail)
    before = _held(ctx)
    with pytest.raises(features.FeatureError):
        features.build(ctx, "fail", {}, "Fail1")
    assert ctx.body is ring and _held(ctx) == before


def test_a_builder_finds_faces_by_name(monkeypatch):
    """The body a builder works on is named as the document's is, its faces being others."""
    from build123d import Solid
    doc = PartDocument("t")
    doc.add_feature("import", {"brep": encode_shape(Solid.make_box(10, 20, 30)), "op": "add"}, name="Block")
    named = {naming.label_of_face(f, doc.body): f.center() for f in doc.body.faces()}
    assert len(named) == 6 and None not in named
    got = []
    monkeypatch.setitem(features.BUILDERS, "look", lambda c, p, n: got.append(c.body))
    features.build(doc.ctx, "look", {}, "Look1")
    assert not {hash(f) for f in got[0].faces()} & {hash(f) for f in doc.body.faces()}
    for label, centre in named.items():
        assert (naming.find_face(got[0], label).center() - centre).length < 1e-9


def test_faces_keep_their_names_and_references(monkeypatch):
    """A feature that leaves five faces of a block alone leaves their names alone; a reference made before finds them."""
    from openswx.core.geom import face_ref, resolve_face
    S.call("new_part", {"name": "N"})
    sk = S.call("create_sketch", {"plane": "Top"})["sketch"]
    S.call("sketch_rectangle", {"sketch": sk, "corner1": [0, 0], "corner2": [40, 30]})
    S.call("extrude", {"sketch": sk, "depth": 20})
    doc: PartDocument = S.APP.active_doc
    refs = {naming.label_of_face(f, doc.body): (face_ref(f, doc.body), f.center()) for f in doc.body.faces()}
    assert len(refs) == 6 and None not in refs
    hole = S.call("create_sketch", {"plane": "Top"})["sketch"]
    S.call("sketch_circle", {"sketch": hole, "center": [20, 15], "radius": 5})
    S.call("cut_extrude", {"sketch": hole, "end_condition": "ThroughAllBoth"})
    names = {naming.label_of_face(f, doc.body) for f in doc.body.faces()}
    assert set(refs) < names and len(names) == 7  # the six of before and the hole's wall
    for name, (ref, centre) in refs.items():  # (the hole is in the middle: it does not move a face's centre)
        assert (resolve_face(doc.body, ref).center() - centre).length < 1e-6, name


def test_undo_gives_back_the_very_body(monkeypatch):
    """The body after Undo is the one shown before, so its display mesh is not made again."""
    from openswx.core import geom
    S.call("new_part", {"name": "M"})
    sk = S.call("create_sketch", {"plane": "Top"})["sketch"]
    S.call("sketch_rectangle", {"sketch": sk, "corner1": [0, 0], "corner2": [40, 30]})
    S.call("extrude", {"sketch": sk, "depth": 20})
    doc = S.APP.active_doc
    shown = doc.body
    doc.mesh()
    made = []
    real = geom._tessellate
    monkeypatch.setattr(geom, "_tessellate", lambda *a: (made.append(a[0]), real(*a))[1])
    hole = S.call("create_sketch", {"plane": "Top"})["sketch"]
    doc.mesh()
    assert doc.body is shown and not made  # (a sketch does not change the body)
    S.call("sketch_circle", {"sketch": hole, "center": [20, 15], "radius": 5})
    S.call("cut_extrude", {"sketch": hole, "end_condition": "ThroughAllBoth"})
    doc.mesh()
    assert len(made) == 1
    S.call("undo", {})
    doc.mesh()
    assert doc.body is shown and len(made) == 1
