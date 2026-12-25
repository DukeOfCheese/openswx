"""Commands that look at a model, or build something else from it, leave it as it was.

The kernel's booleans and sections widen the tolerances of the shapes they are given (tests/
test_features_keep_earlier_bodies.py): an interference check of a ring and a quarter tube lying in its skin, turned by
2e-3 degrees, made the next feature on the ring lose most of it."""
import base64
import hashlib
import math

import pytest

from openswx import session as S
from openswx.core.features import encode_shape

R, OUTER, INNER = 60.0, 30.0, 27.0  # mm: the ring's radius, the tube's outer and inner radius
RING = 2 * math.pi**2 * R * OUTER**2
TUBE = 2 * math.pi**2 * R * (OUTER**2 - INNER**2) / 4
BLOCK = 10.0 * 12.0 * 14.0
TURN = 2e-3  # degrees


def _print(body) -> str:
    """What the kernel writes for a body: geometry, topology and tolerances."""
    return hashlib.sha256(base64.b64decode(encode_shape(body))).hexdigest()


def _profile(*radii) -> str:
    sk = S.call("create_sketch", {"plane": "Front"})["sketch"]
    for r in radii:
        S.call("sketch_circle", {"sketch": sk, "center": [R, 0], "radius": r})
    S.call("sketch_line", {"sketch": sk, "start": [0, -50], "end": [0, 50], "construction": True})
    return sk


def _ring(name="Ring"):
    S.call("new_part", {"name": name})
    S.call("revolve", {"sketch": _profile(OUTER)})
    return S.APP.active_doc


def _turned_by(degrees: float = TURN) -> list[float]:
    """Where a part turned by that much about Z has to go for the centre of the ring's section to stay where it is."""
    a = math.radians(degrees)
    return [R - R * math.cos(a), -R * math.sin(a), 0]


def _tube(body: int, **params):
    S.call("revolve", {"sketch": _profile(OUTER, INNER), "angle": 90, **params})
    S.call("move_copy_body", {"bodies": [body], "axis": [0, 0, 1], "angle": TURN, "translate": _turned_by()})
    return S.APP.active_doc


def _add_block(volume: float) -> None:
    """The next feature on the active part, which holds `volume`: a block that stands in the ring's side."""
    sk = S.call("create_sketch", {"plane": "Top"})["sketch"]
    S.call("sketch_rectangle", {"sketch": sk, "corner1": [150, 0], "corner2": [160, 12]})
    S.call("extrude", {"sketch": sk, "depth": 14})
    assert S.APP.active_doc.body.volume == pytest.approx(volume + BLOCK, rel=1e-6)


@pytest.fixture
def two_bodies():
    _ring()
    return _tube(1, merge=False)


def _other_part():
    ring = S.APP.active_doc
    S.call("new_part", {"name": "Tube"})
    _tube(0)
    return S.call("compare_documents", {"a": ring.name, "b": "Tube"})


LOOKS = {
    "body_interference": lambda: S.call("body_interference", {}),
    "section_view": lambda: S.call("section_view", {"plane": "Front", "offset": 1e-5}),
    "compare_documents": _other_part,
    "defeature": lambda: S.call("defeature", {"max_hole_diameter": 100, "max_fillet_radius": 100}),
    "sketch_intersection_curve": lambda: S.call("sketch_intersection_curve",
                                                {"sketch": S.call("create_sketch", {"plane": "Front"})["sketch"]}),
}


@pytest.mark.parametrize("look", LOOKS)
def test_looking_at_a_part_leaves_its_body_as_it_was(two_bodies, look):
    before = _print(two_bodies.body)
    LOOKS[look]()
    assert _print(two_bodies.body) == before


def test_a_part_can_be_built_on_after_an_interference_check(two_bodies):
    S.call("body_interference", {})
    _add_block(RING + TUBE)


@pytest.fixture
def ring_and_tube_parts(tmp_path):
    parts = [_ring()]
    S.call("save_part", {"path": str(tmp_path / "Ring.oswprt")})
    S.call("new_part", {"name": "Tube"})
    parts.append(_tube(0))
    S.call("save_part", {"path": str(tmp_path / "Tube.oswprt")})
    S.call("new_assembly", {"name": "Both"})
    for name in ("Ring", "Tube"):
        S.call("insert_component", {"source": str(tmp_path / f"{name}.oswprt")})
    asm = S.APP.active_doc
    return asm, [asm._source_and_mirror(c, False)[0] for c in asm.components]


def test_an_interference_check_leaves_the_parts_as_they_were(ring_and_tube_parts):
    _, parts = ring_and_tube_parts
    before = [_print(p.body) for p in parts]
    found = S.call("check_interference", {})["interferences"]
    assert len(found) == 1
    assert [_print(p.body) for p in parts] == before
    assert S.call("check_interference", {})["interferences"] == found  # (the second check found something else)
    S.call("activate_document", {"name": "Ring"})
    _add_block(RING)


def test_an_assembly_cut_leaves_the_part_and_its_names_as_they_were():
    """A hole of the assembly's that meets a part's own hole, a hair beside it."""
    from openswx.core import naming
    S.call("new_part", {"name": "Plate"})
    sk = S.call("create_sketch", {"plane": "Front"})["sketch"]
    S.call("sketch_rectangle", {"sketch": sk, "corner1": [0, 0], "corner2": [40, 30]})
    S.call("sketch_circle", {"sketch": sk, "center": [20, 15], "radius": 5})
    S.call("extrude", {"sketch": sk, "depth": 10})
    S.call("new_assembly", {"name": "A"})
    S.call("insert_component", {"source": "Plate"})
    asm = S.APP.active_doc
    part = asm._source_and_mirror(asm.components[0], False)[0]
    before, names = _print(part.body), {naming.label_of_face(f, part.body) for f in part.body.faces()}
    asm.add_cut("hole", position=[20 + 1e-6, 15, 20], direction=[0, 0, -1], diameter=10 + 2e-5, through=True)
    asm.add_cut("hole", position=[8, 8, 20], direction=[0, 0, -1], diameter=4, through=True)
    cut = asm._local_body(asm.components[0])
    assert _print(part.body) == before
    assert cut.volume == pytest.approx(10 * (40 * 30 - math.pi * 25 - math.pi * 4), rel=1e-5)
    sides = [f for f in cut.faces() if f.geom_type.name == "PLANE" and abs(f.normal_at().Z) < 0.5]
    assert len(sides) == 4 and {naming.label_of_face(f) for f in sides} < names  # (a mate on one finds it by name)


def test_an_inserted_part_leaves_the_one_kept_for_the_next_rebuild(tmp_path):
    from openswx.core import advanced
    _ring()
    path = str(tmp_path / "ring.oswprt")
    S.call("save_part", {"path": path})
    S.call("new_part", {"name": "Host"})
    S.call("revolve", {"sketch": _profile(OUTER, INNER), "angle": 90})
    doc = S.APP.active_doc
    feature = doc.add_feature("insert_part", {"path": path, "position": _turned_by(), "rotation": [0, 0, TURN], "merge": True})
    kept = [v[0] for k, v in advanced._PART_CACHE.items() if k[0] == path]
    assert len(kept) == 1
    doc.edit_feature(feature["name"], {"position": [500, 0, 0], "rotation": [0, 0, 0]})  # (clear of the tube)
    sk = S.call("create_sketch", {"plane": "Top"})["sketch"]
    S.call("sketch_rectangle", {"sketch": sk, "corner1": [650, 0], "corner2": [660, 12]})
    S.call("extrude", {"sketch": sk, "depth": 14})
    assert doc.body.volume == pytest.approx(TUBE + RING + BLOCK, rel=1e-6)


def test_a_section_drawing_leaves_the_part_as_it_was(two_bodies):
    before = _print(two_bodies.body)
    S.call("create_drawing", {})
    assert _print(two_bodies.body) == before


def test_a_broken_out_section_leaves_the_part_as_it_was(two_bodies):
    """Cut out of the drawing with a cylinder that runs along the tube's inner wall."""
    import numpy as np
    from openswx.drawing.drawing_sheets import views
    before = _print(two_bodies.body)
    front = (np.array([0.0, 0, 1]), np.array([0.0, 1, 0]), np.array([1.0, 0, 0]))
    views._broken_out(two_bodies.body, front, [{"center": [R, 0], "radius": INNER + 1e-6, "depth": 30}])
    assert _print(two_bodies.body) == before
