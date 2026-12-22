"""Marks for the agent: a spot circled on the model, with a note (add_mark, list_marks, resolve_mark)."""
import asyncio
import base64
import json

import pytest

from openswx import session as S
from openswx.server import mcp_server as M

PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 20


def block():
    S.new_part()
    sk = S.create_sketch("Top")["sketch"]
    S.sketch_rectangle(sk, [0, 0], [40, 20])
    S.extrude(sk, 10)
    return S.get_topology()


def upright(topo):
    """An edge standing on the block (along Y, 10 mm)."""
    return next(e for e in topo["edges"] if abs(e["length"] - 10) < 1e-6)


def test_a_mark_still_points_at_its_edge_after_an_edit_renumbers_it():
    topo = block()
    e = upright(topo)
    S.call("add_mark", {"note": " Round this ", "edges": [e["id"]], "faces": [topo["faces"][0]["id"]], "point": e["point"]}, "ui")
    # an edit elsewhere: a fillet on another upright edge
    other = next(x for x in topo["edges"] if abs(x["length"] - 10) < 1e-6 and x["id"] != e["id"])
    S.fillet(2, [other["id"]])
    m, = S.list_marks()["marks"]
    assert m["note"] == "Round this" and m["model_changed_since"] and not m["done"]
    got = m["edges"][0]
    assert got["found"] and got["name"] == e["name"]
    now = next(x for x in S.get_topology()["edges"] if x["id"] == got["id"])
    assert now["point"] == pytest.approx(e["point"], abs=1e-6)
    # the id is usable as it is; the marked edge then goes, and the mark says so
    before = S.get_mass_properties()["volume"]
    S.fillet(3, [got["id"]])
    assert before - S.get_mass_properties()["volume"] == pytest.approx((1 - 3.141592653589793 / 4) * 9 * 10, rel=1e-6)
    assert S.list_marks()["marks"][0]["edges"][0]["found"] is False


def test_marks_are_not_edits_of_the_part():
    topo = block()
    doc = S.APP.doc
    doc.dirty = False
    n, revision, version = len(doc.journal or []), doc.revision, S.APP.version
    S.call("add_mark", {"note": "Here", "faces": [topo["faces"][0]["id"]]}, "ui")
    S.call("resolve_mark", {"id": "M1", "reply": "Did it"}, "agent")
    assert not doc.dirty and doc.revision == revision and len(doc.journal or []) == n
    assert S.APP.version > version and S.APP.log[-1]["origin"] == "agent"  # (the open windows hear of it)
    assert "marks" not in doc.to_dict()


def test_open_marks_show_in_the_model_until_resolved_and_can_be_deleted():
    topo = block()
    assert "open_marks" not in S.get_model()
    for note in ("One", "Two"):
        S.call("add_mark", {"note": note, "faces": [topo["faces"][0]["id"]]}, "ui")
    assert S.get_model()["open_marks"] == ["M1", "M2"]
    S.resolve_mark("M1", "Done as asked")
    assert S.get_model()["open_marks"] == ["M2"]
    assert [m["id"] for m in S.list_marks()["marks"]] == ["M2"]
    assert [m["id"] for m in S.list_marks(include_done=True)["marks"]] == ["M1", "M2"]
    assert S.call("show_marks", {}, "ui")["marks"][0]["reply"] == "Done as asked"
    assert S.call("delete_mark", {}, "ui")["deleted"] == ["M1"]
    S.resolve_mark("M2", "Which edge?", done=False)
    assert S.get_model()["open_marks"] == ["M2"]
    S.call("delete_mark", {"id": "M2"}, "ui")
    S.call("add_mark", {"note": "Three", "faces": [topo["faces"][0]["id"]]}, "ui")
    assert S.get_model()["open_marks"] == ["M3"]  # (a number is not used twice)


def test_bad_marks_are_refused():
    topo = block()
    face = topo["faces"][0]["id"]
    for args, why in (({"note": "  ", "faces": [face]}, "say what"), ({"note": "x", "faces": ["Face99"]}, "unknown face"),
                      ({"note": "x", "faces": [face], "picture": base64.b64encode(b"<svg>").decode()}, "must be a PNG"),
                      ({"note": "x", "faces": [face], "picture": "data:image/png;base64,%%%"}, "must be a PNG")):
        with pytest.raises(S.CommandError, match=why):
            S.call("add_mark", args, "ui")
    with pytest.raises(S.CommandError, match="no mark 'M7'"):
        S.list_marks("M7")
    assert S.list_marks()["marks"] == []


def test_a_mark_in_an_assembly_names_the_component():
    block()
    part = S.APP.active
    S.new_assembly("MarkedAsm")
    S.insert_component(part, [0, 0, 0])
    f = S.get_topology()["faces"][0]["id"]
    S.call("add_mark", {"note": "Move this", "faces": [f]}, "ui")
    got = S.list_marks()["marks"][0]["faces"][0]
    assert got["found"] and got["id"] == f and "/" in f


def test_agents_get_the_picture_as_an_image():
    topo = block()
    S.call("add_mark", {"note": "Here", "faces": [topo["faces"][0]["id"]],
                        "picture": "data:image/png;base64," + base64.b64encode(PNG).decode()}, "ui")
    S.call("add_mark", {"note": "No picture", "faces": [topo["faces"][0]["id"]]}, "ui")
    server = M.build_mcp()

    async def go():
        tools = {t.name: t for t in await server.list_tools()}
        assert {"list_marks", "resolve_mark"} <= set(tools) and "add_mark" not in tools
        assert tools["resolve_mark"].annotations.read_only_hint is False
        return await server.call_tool("list_marks", {"id": "M1"}), await server.call_tool("list_marks", {"id": "M2"})
    one, two = asyncio.run(go())
    text, image = one.content
    assert json.loads(text.text)["marks"][0]["note"] == "Here" and "png_base64" not in text.text
    assert image.type == "image" and base64.b64decode(image.data) == PNG
    assert len(two.content) == 1
