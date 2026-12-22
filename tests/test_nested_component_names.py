"""Parts inside a subassembly of an imported assembly are named "Row-1/Block-1" (exchange/sldprt.py): everything that
takes "Component/Face3" must find the part, not cut its name at the first slash."""

import pytest

from openswx import session as S


@pytest.fixture
def nested():
    S.call("new_part", {"name": "Block"})
    S.call("create_sketch", {"plane": "Front"})
    S.call("sketch_rectangle", {"sketch": "Sketch1", "corner1": [0, 0], "corner2": [20, 20]})
    S.call("extrude", {"sketch": "Sketch1", "depth": 10})
    S.call("new_assembly", {"name": "Top"})
    for x in (0, 50):
        S.call("insert_component", {"source": "Block", "position": [x, 0, 0]})
    for c, name in zip(S.APP.asm.components, ("Row-1/Block-1", "Row-1/Block-2")):
        c.name = name
    return S.APP.asm


def test_mate_by_face(nested):
    S.call("add_mate", {"type": "coincident", "entity1": "Row-1/Block-1/Face0", "entity2": "Row-1/Block-2/Face0"})
    m = nested.mates[-1]
    assert {m["a"]["component"], m["b"]["component"]} == {"Row-1/Block-1", "Row-1/Block-2"}


@pytest.mark.parametrize("a, b", [("Row-1/Block-1", "Row-1/Block-2"), ("Row-1/Block-1/Face0", "Row-1/Block-2/Face1")])
def test_lock_mate_takes_components_or_their_faces(nested, a, b):
    S.call("add_mate", {"type": "lock", "entity1": a, "entity2": b})
    assert nested.mates[-1]["a"]["component"] == "Row-1/Block-1"


def test_measure_between_faces(nested):
    r = S.call("measure_items", {"items": ["Row-1/Block-1/Face0", "Row-1/Block-2/Face0"]})
    assert r["items"][0]["id"] == "Row-1/Block-1/Face0"


def test_exported_viewer_names_the_component_of_each_edge(nested):
    from openswx.commands.more.viewer import viewer_payload
    assert {e["component"] for e in viewer_payload(nested)["edges"]} == {"Row-1/Block-1", "Row-1/Block-2"}


def test_an_unknown_component_is_named_whole(nested):
    with pytest.raises(S.CommandError, match="Row-1/Nope"):
        S.call("add_mate", {"type": "coincident", "entity1": "Row-1/Nope/Face0", "entity2": "Row-1/Block-2/Face0"})
