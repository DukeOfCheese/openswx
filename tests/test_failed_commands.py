"""A command that fails leaves everything as it was: the document, Undo, Redo and "unsaved changes"; and whatever
went wrong, the caller (the page, an agent, a batch) gets a readable error, never a raw exception."""

import json

import pytest

from openswx import session as S


def state():
    d = S.APP.active_doc
    return json.dumps(d.to_dict(), default=str), len(d._undo), len(d._redo), d.dirty


@pytest.fixture
def part():
    S.call("new_part", {"name": "P"})
    S.call("create_sketch", {"plane": "Front"})
    S.call("sketch_rectangle", {"sketch": "Sketch1", "corner1": [0, 0], "corner2": [60, 40]})
    S.call("extrude", {"sketch": "Sketch1", "depth": 20})


@pytest.fixture
def assembly(part):
    S.call("new_assembly", {"name": "A"})
    for x in (0, 100):
        S.call("insert_component", {"source": "P", "position": [x, 0, 0]})


FAILING_ON_A_PART = [
    ("extrude", {"sketch": "Nope", "depth": 5}),
    ("fillet", {"radius": 500, "edges": ["Edge1"]}),
    ("reorder_feature", {"name": "Sketch1", "after": "Nope"}),
    ("add_configuration", {"name": "B", "copy_from": "Nope"}),
    ("sketch_rectangle", {"sketch": "Sketch1", "corner1": "F", "corner2": "G"}),
    ("sketch_line", {"sketch": "Sketch1", "start": [5], "end": [1, 1]}),
    ("drawing_add_view", {"orientation": "front", "x": 1, "y": 1}),
    ("apply_design_table", {"columns": [], "rows": [{}]}),
]


@pytest.mark.parametrize("name, args", FAILING_ON_A_PART, ids=[n for n, _ in FAILING_ON_A_PART])
def test_a_failed_command_changes_nothing_and_keeps_redo(part, name, args):
    S.call("undo")
    S.call("redo")
    S.call("set_units", {"units": "in"})
    S.call("undo")
    before = state()
    assert before[2] == 1  # one step to redo
    with pytest.raises(S.CommandError):
        S.call(name, args)
    assert state() == before
    S.call("redo")


@pytest.mark.parametrize("name, args", [
    ("fix_component", {"name": "Nope"}), ("add_mate", {"type": "lock", "entity1": "Nope/Face1", "entity2": "Nope"}),
    ("assembly_cut_extrude", {"profile": [], "depth": 5})])
def test_a_failed_assembly_command_changes_nothing(assembly, name, args):
    before = state()
    with pytest.raises(S.CommandError):
        S.call(name, args)
    assert state() == before


def test_a_failure_does_not_mark_a_saved_part_as_changed(part, tmp_path):
    S.call("save_part", {"path": str(tmp_path / "p.oswprt")})
    with pytest.raises(S.CommandError):
        S.call("extrude", {"sketch": "Nope", "depth": 5})
    assert not S.APP.active_doc.dirty


def test_the_next_feature_after_a_failure_is_not_numbered_past_it(part):
    with pytest.raises(S.CommandError):
        S.call("fillet", {"radius": 500, "edges": ["Edge1"]})
    S.call("fillet", {"radius": 1, "edges": ["Edge1"]})
    assert S.APP.active_doc.features[-1]["name"] == "Fillet1"


@pytest.fixture
def broken(monkeypatch):
    """A command with a defect: it changes the part, then stops with an error nobody expected."""
    def fail(name="broken"):
        S.APP.doc._checkpoint()
        S.APP.doc.features.pop()
        return [][1]
    fail.__name__ = "broken"
    S.command(category="tools")(fail)
    yield
    S.COMMANDS.pop("broken")


def test_a_defect_is_a_readable_error_and_is_undone(part, broken):
    before = state()
    with pytest.raises(S.CommandError, match="broken failed inside openswx .IndexError"):
        S.call("broken")
    assert state() == before


def test_a_defect_in_a_batch_puts_everything_back(part, broken):
    before = state()
    with pytest.raises(S.CommandError, match="command 2 .broken. failed.*nothing was changed"):
        S.call("batch", {"commands": [{"name": "fillet", "args": {"radius": 1, "edges": ["Edge1"]}}, {"name": "broken"}]})
    assert state() == before


def test_a_failed_batch_keeps_redo(part):
    S.call("undo")
    before = state()
    with pytest.raises(S.CommandError):
        S.call("batch", {"commands": [{"name": "create_sketch", "args": {"plane": "Top"}}, {"name": "extrude", "args": {"sketch": "Nope"}}]})
    assert state() == before


def test_the_web_api_always_answers_in_json(part, broken):
    from starlette.testclient import TestClient

    from openswx.server.web_server import create_app
    with TestClient(create_app(mount_mcp=False, token=None), base_url="http://127.0.0.1") as c:
        r = c.post("/api/command", json={"name": "broken", "args": {}})
        assert r.status_code == 400 and r.json()["ok"] is False and "broken failed inside openswx" in r.json()["error"]
        r = c.post("/api/command", json={"args": {}})  # no name at all
        assert r.status_code == 400 and r.json()["ok"] is False
        r = c.post("/api/preview", json={"name": "fillet", "args": {"radius": "x", "edges": 5}})
        assert r.json()["ok"] is False and r.json()["error"]
        r = c.post("/api/upload", json={"filename": "a.step", "data": "***"})
        assert r.json()["ok"] is False and r.json()["error"]


def test_a_missing_key_is_named_with_the_command(part):
    with pytest.raises(S.CommandError, match="apply_design_table: 'name' is missing"):
        S.call("apply_design_table", {"columns": [], "rows": [{}]})


@pytest.mark.parametrize("name, args, words", [
    ("sketch_line", {"sketch": "Sketch1", "start": [5], "end": [1, 1]}, "start must be a point"),
    ("sketch_line", {"sketch": "Sketch1", "start": ["a", 1], "end": [1, 1]}, "start must be a point"),
    ("sketch_spline", {"sketch": "Sketch1", "points": [10, 10]}, "points must be a list of points"),
    ("extrude", {"sketch": "Sketch1", "depth": [5]}, "depth must be a number")])
def test_a_wrong_shape_is_refused_before_anything_runs(part, name, args, words):
    with pytest.raises(S.CommandError, match=f"bad arguments for {name}: {words}"):
        S.call(name, args)


def test_section_view_of_an_assembly(assembly):
    """Two 60 x 40 x 20 blocks cut parallel to Front halfway through: twice 60 x 40."""
    assert S.call("section_properties", {"plane": "Front", "offset": 10})["area"] == pytest.approx(2 * 60 * 40)


@pytest.mark.parametrize("name, args, words", [
    ("undercut_analysis", {"direction": [0, 0, 0]}, "direction"),
    ("flow_simulation", {"direction": [0, 0, 0]}, "direction"),
    ("sketch_relation", {"sketch": "Sketch1", "relation": "coincident", "refs": []}, "coincident"),
    ("weld_bead", {"face1": "Face1", "face2": "Face1", "size": 2}, "two different faces"),
    ("cam_generate", {"tolerance": -1}, "tolerance"),
    ("print_orientation", {"bed": [[0, 0], [1, 1]]}, "bed must be a list of numbers")])
def test_input_that_makes_no_sense_gets_an_answer_that_does(part, name, args, words):
    with pytest.raises(S.CommandError, match=words) as e:
        S.call(name, args)
    assert "inside openswx" not in str(e.value)


@pytest.mark.parametrize("name, args, words", [
    ("hole_series", {"position": [10, 10, 0], "direction": [0, 0, 1], "diameters": []}, "diameter"),
    ("composer_add_step", {"name": "x", "offsets": "P-1"}, "offsets must be"),
    ("frequency_run", {}, "material")])
def test_the_same_in_an_assembly(assembly, name, args, words):
    with pytest.raises(S.CommandError, match=words) as e:
        S.call(name, args)
    assert "inside openswx" not in str(e.value) and "is missing" not in str(e.value)


def test_an_edit_made_while_a_command_computed_survives_its_failure(part, monkeypatch):
    """A long command lets others in while it computes (session.unlocked); if it then fails, their edits stay."""
    import threading

    def slow():
        with S.unlocked():
            t = threading.Thread(target=S.call, args=("create_sketch", {"plane": "Top"}))
            t.start()
            t.join(20)
        raise ValueError("no result")
    S.command(category="tools")(slow)
    try:
        with pytest.raises(S.CommandError, match="no result"):
            S.call("slow")
    finally:
        S.COMMANDS.pop("slow")
    assert [f["name"] for f in S.APP.active_doc.features] == ["Sketch1", "Boss-Extrude1", "Sketch2"]
    S.call("undo")
    assert len(S.APP.active_doc.features) == 2
