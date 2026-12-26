"""Dimension values that cannot be a size are refused, and a file that holds one opens with the fault shown."""
import json
import math

import pytest
from fastapi.testclient import TestClient

from openswx import session as S

PLATE = 60 * 40 * 10 - math.pi * 5**2 * 10  # mm3: the plate below with its hole


def plate():
    """60 x 40 x 10 with a hole of radius 5; returns its lines and the names of the 60 and the 40."""
    S.new_part("Plate")
    sk = S.create_sketch("Top")["sketch"]
    lines = S.sketch_rectangle(sk, [0, 0], [60, 40])["result"]["entities"]
    S.sketch_circle(sk, [30, 20], 5)
    long, short = (S.sketch_dimension(sk, "length", [ln], v)["result"]["dimension"] for ln, v in ((lines[0], 60), (lines[1], 40)))
    S.extrude(sk, 10)
    assert vol() == pytest.approx(PLATE, rel=1e-6)
    return lines, long, short


def vol():
    return S.get_mass_properties()["volume"]


def model():
    """What a refused command must leave alone (the rebuild's own answers and counters aside)."""
    d = S.APP.doc.to_dict()
    for f in d["features"]:
        if f["type"] == "sketch":
            f["params"]["sketch"].pop("~solved", None)
    d.pop("journal", None)
    return json.dumps(d, sort_keys=True, default=str)


def refused(name, args, match):
    """The command fails with `match`, and the part, its volume and its Undo steps are as before."""
    before, volume, undo = model(), vol(), len(S.APP.doc._undo)
    with pytest.raises(S.CommandError, match=match):
        S.call(name, args)
    assert model() == before and len(S.APP.doc._undo) == undo
    assert vol() == pytest.approx(volume, rel=1e-9) and not S.APP.doc.summary()["errors"]
    S.APP.doc.mesh()


def two_lines(degrees=60.0):
    """A fixed 20 mm line along x and a second 20 mm line from its start, `degrees` away."""
    S.new_part("Lines")
    sk = S.create_sketch("Front")["sketch"]
    a = S.sketch_line(sk, [0, 0], [20, 0])["result"]
    t = math.radians(degrees)
    b = S.sketch_line(sk, a["points"][0], [20 * math.cos(t), 20 * math.sin(t)])["result"]
    S.sketch_relation(sk, "fix", [a["entity"]])
    return sk, a, b


def between(p, q, sk="Sketch1"):
    s = S.APP.doc.ctx.sketches[sk][0]
    (x1, y1), (x2, y2) = s.coords(p), s.coords(q)
    return x2 - x1, y2 - y1


@pytest.mark.parametrize("value", [-5, 0, "=-5", "=5-5", float("nan"), float("inf")])
def test_a_length_that_is_no_size_is_refused(value):
    _, _, short = plate()
    refused("set_dimension", {"dimension": short, "value": value}, "length must be greater than 0|must be a finite number|not a number")
    refused("set_dimension", {"dimension": short, "value": value, "configurations": "this"},
            "length must be greater than 0|must be a finite number|not a number")
    S.set_dimension(short, 30)
    assert vol() == pytest.approx(60 * 30 * 10 - math.pi * 25 * 10, rel=1e-6)


@pytest.mark.parametrize("value", [-5, 0])
def test_a_new_dimension_that_is_no_size_is_refused(value):
    S.new_part("P")
    sk = S.create_sketch("Top")["sketch"]
    line = S.sketch_rectangle(sk, [0, 0], [60, 40])["result"]["entities"][0]
    circle = S.sketch_circle(sk, [30, 20], 5)["result"]["entity"]
    S.extrude(sk, 10)
    for kind, ref in (("length", line), ("distance", line), ("radius", circle), ("diameter", circle)):
        refused("sketch_dimension", {"sketch": sk, "kind": kind, "refs": [ref], "value": value}, "must be greater than 0")


def test_radius_and_diameter():
    plate()
    d = S.sketch_dimension("Sketch1", "diameter", [next(e for e in labels() if e.startswith("Circle"))])["result"]["dimension"]
    for v in (-10, 0):
        refused("set_dimension", {"dimension": d, "value": v}, "diameter must be greater than 0")
    S.set_dimension(d, 20)
    assert vol() == pytest.approx(60 * 40 * 10 - math.pi * 10**2 * 10, rel=1e-6)


def labels(sk="Sketch1"):
    return [e["label"] for e in S.get_feature(sk)["sketch"]["entities"].values()]


@pytest.mark.parametrize("kind,axis", [("hdistance", 0), ("vdistance", 1)])
def test_a_distance_may_be_zero_but_not_negative(kind, axis):
    sk, a, b = two_lines()
    d = S.sketch_dimension(sk, kind, [a["points"][1], b["points"][1]])["result"]["dimension"]
    with pytest.raises(S.CommandError, match="distance cannot be negative"):
        S.call("set_dimension", {"dimension": d, "value": -7})
    S.set_dimension(d, 0)
    assert between(a["points"][1], b["points"][1])[axis] == pytest.approx(0, abs=1e-6)  # mm
    S.set_dimension(d, 7)
    assert abs(between(a["points"][1], b["points"][1])[axis]) == pytest.approx(7, abs=1e-6)


def test_points_may_be_no_distance_apart_unless_a_line_disappears():
    sk, a, b = two_lines()
    d = S.sketch_dimension(sk, "distance", [a["points"][1], b["points"][1]])["result"]["dimension"]
    S.set_dimension(d, 0)
    assert math.hypot(*between(a["points"][1], b["points"][1])) < 1e-6
    S.APP.doc.mesh()
    S.sketch_delete(sk, d.split("@")[0])
    for name, args in (("sketch_relation", {"relation": "coincident", "refs": b["points"]}),  # (the ends of one line)
                       ("sketch_dimension", {"kind": "distance", "refs": b["points"], "value": 0})):
        with pytest.raises(S.CommandError, match="Line.* no length"):
            S.call(name, {"sketch": sk, **args})
        assert not S.APP.doc.summary()["errors"]
        S.APP.doc.mesh()


@pytest.mark.parametrize("value", [0, 30, 90, 180])
def test_angles_from_0_to_180_degrees(value):
    sk, a, b = two_lines()
    d = S.sketch_dimension(sk, "angle", [a["entity"], b["entity"]])["result"]["dimension"]
    S.set_dimension(d, value)
    dx, dy = between(*b["points"])
    assert abs(math.degrees(math.atan2(dy, dx))) == pytest.approx(value, abs=1e-5)
    for bad in (-30, 181, 270):
        with pytest.raises(S.CommandError, match="angle must be between 0 and 180"):
            S.call("set_dimension", {"dimension": d, "value": bad})


def test_equations_and_global_variables():
    _, _, short = plate()
    S.set_global_variable("gap", 20)
    refused("set_equation", {"target": short, "expression": '"gap"-25'}, "length must be greater than 0")
    S.set_equation(short, '"gap"*2')
    assert vol() == pytest.approx(PLATE, rel=1e-6)
    for v in (0, -20):
        refused("set_global_variable", {"name": "gap", "expression": v}, "length must be greater than 0")
    S.set_global_variable("gap", 15)
    assert vol() == pytest.approx(60 * 30 * 10 - math.pi * 25 * 10, rel=1e-6)
    S.set_global_variable("offset", -3)  # (a variable by itself may be anything)
    S.set_equation("D1@Boss-Extrude1", '"gap"')
    refused("set_global_variable", {"name": "gap", "expression": "-1"}, "must be greater than 0")


def test_a_dimension_that_another_equation_follows():
    lines, long, short = plate()
    S.set_equation("D1@Boss-Extrude1", f'"{long}"-"{short}"-10')  # (60 - 40 - 10: 10 deep, as it was)
    refused("set_dimension", {"dimension": short, "value": 55}, "Boss-Extrude1: depth cannot be -5")
    refused("set_equation", {"target": long, "expression": "45"}, "Boss-Extrude1: depth cannot be -5")
    runs = S.design_study({long: [60, 30, 60], short: [40, 15, 40]}, measures=["size_y"], mode="paired")["runs"]
    assert [r["size_y"] for r in runs] == pytest.approx([10, 5, 10], abs=1e-6)  # mm (30 before 15 is refused at first)


def test_clearing_an_equation_that_gives_no_size_keeps_the_last_one():
    _, _, short = plate()
    d = S.APP.doc.to_dict()
    d["features"][0]["params"]["sketch"]["dimensions"][1]["expr"] = "=2-7"  # (a file saved before it was refused)
    S.APP.doc.load_dict(d)
    assert "length must be greater than 0" in S.APP.doc.summary()["errors"]["Sketch1"]
    S.clear_equation(short)
    assert vol() == pytest.approx(PLATE, rel=1e-6) and not S.APP.doc.summary()["errors"]


def test_configuration_values_and_design_tables():
    _, _, short = plate()
    S.add_configuration("Small")
    S.activate_configuration("Default")
    for name in ("Small", "Default"):  # (one not shown and the one shown)
        for v in (-5, 0, "=2-7"):
            refused("set_configuration_value", {"configuration": name, "target": short, "value": v}, "length must be greater than 0")
            refused("set_dimension", {"dimension": short, "value": v, "configurations": [name]}, "length must be greater than 0")
            refused("apply_design_table", {"columns": [short], "rows": [{"name": name, "values": [v]}]}, "length must be greater than 0")
        refused("set_configuration_value", {"configuration": name, "target": "Boss-Extrude1.depth", "value": -1}, "must be greater than 0")
    assert S.APP.doc.design_table is None
    S.set_configuration_value("Small", short, 20)
    S.activate_configuration("Small")
    assert vol() == pytest.approx(60 * 20 * 10 - math.pi * 25 * 10, rel=1e-6)


def test_edit_feature_with_a_sketch_that_holds_no_size():
    plate()
    sketch = json.loads(json.dumps(S.APP.doc.find("Sketch1")["params"]["sketch"]))
    sketch["dimensions"][1]["value"] = -5
    refused("edit_feature", {"name": "Sketch1", "params": {"sketch": sketch}}, "length must be greater than 0")
    refused("edit_feature", {"name": "Boss-Extrude1", "params": {"depth": 0}}, "must be greater than 0")


def test_a_study_sets_its_variables_together():
    """From 50 - 40 to 20 - 10: setting either variable first gives a negative depth on the way there or back."""
    plate()
    S.set_global_variable("h", 50)
    S.set_global_variable("w", 40)
    S.set_equation("D1@Boss-Extrude1", '"h"-"w"')
    runs = S.design_study({"h": [50, 20, 50], "w": [40, 10, 40]}, measures=["volume"], mode="paired")["runs"]
    assert [r["rebuilds"] for r in runs] == [True] * 3
    assert [r["volume"] for r in runs] == pytest.approx([PLATE] * 3, rel=1e-6)  # (10 deep each time)


def saved_with(tmp_path, *values):
    """A plate saved by a version that took any value: the 60 and the 40 (or the 40 only) hold `values`."""
    plate()
    d = S.APP.doc.to_dict()
    sketch = d["features"][0]["params"]["sketch"]
    sketch.pop("~solved", None)
    for dim, v in zip(reversed(sketch["dimensions"]), values):
        dim["value"] = v
    path = tmp_path / "held.oswprt"
    path.write_text(json.dumps(d), encoding="utf-8")
    return str(path)


@pytest.mark.parametrize("value", [0, -5])
def test_a_file_saved_with_no_size_opens_with_the_fault_shown(tmp_path, value):
    from openswx.server.web_server import create_app
    path = saved_with(tmp_path, value)
    S.new_part("Other")
    S.extrude(_square(), 7)
    with TestClient(create_app(mount_mcp=False, token=None), base_url="http://127.0.0.1:8765") as c:
        r = c.post("/api/command", json={"name": "open_part", "args": {"path": path}})
        assert r.status_code == 200, r.text
        for url in ("/api/mesh", "/api/mesh.bin"):
            assert c.get(url).status_code == 200
        mesh = c.get("/api/mesh").json()
    assert not mesh["faces"]  # (not the other part's)
    shown = S.APP.doc.summary()
    assert shown["path"] and shown["name"].startswith("Plate")
    assert "length must be greater than 0" in shown["errors"]["Sketch1"]
    assert "Sketch1 has an error" in shown["errors"]["Boss-Extrude1"]
    assert next(s for s in mesh["sketches"] if s["name"] == "Sketch1")["entities"]  # (what is left can be seen)
    dim = S.get_feature("Sketch1")["sketch"]["dimensions"][1]
    assert dim["value"] == value  # (as saved, to be corrected)
    S.set_dimension(f"{dim['label']}@Sketch1", 40)
    assert vol() == pytest.approx(PLATE, rel=1e-6) and not S.APP.doc.summary()["errors"]


def _square():
    sk = S.create_sketch("Top")["sketch"]
    S.sketch_rectangle(sk, [0, 0], [3, 3])
    return sk


def test_two_faults_in_a_file_are_repaired_one_at_a_time(tmp_path):
    S.open_part(saved_with(tmp_path, 0, -5))
    names = [f"{d['label']}@Sketch1" for d in S.get_feature("Sketch1")["sketch"]["dimensions"]]
    S.set_dimension(names[1], 40)
    assert "Sketch1" in S.APP.doc.summary()["errors"]
    S.set_dimension(names[0], 60)
    assert vol() == pytest.approx(PLATE, rel=1e-6) and not S.APP.doc.summary()["errors"]


def test_a_collapsed_line_in_a_file_is_a_rebuild_error(tmp_path):
    """No dimension to blame: the two ends of a line are saved in one place."""
    S.new_part("P")
    sk = S.create_sketch("Top")["sketch"]
    S.sketch_line(sk, [0, 0], [10, 0])
    S.sketch_line(sk, [0, 5], [10, 5])
    d = S.APP.doc.to_dict()
    sketch = d["features"][0]["params"]["sketch"]
    sketch.pop("~solved", None)
    ends = next(iter(sketch["entities"].values()))
    sketch["points"][ends["p2"]]["xy"] = list(sketch["points"][ends["p1"]]["xy"])
    path = tmp_path / "flat.oswprt"
    path.write_text(json.dumps(d), encoding="utf-8")
    S.open_part(str(path))
    assert "no length" in S.APP.doc.summary()["errors"]["Sketch1"]
    assert len(S.APP.doc.mesh()["sketches"][0]["entities"]) == 1  # (the other line)
    S.sketch_delete(sk, "Line3" if "Line3" in labels(sk) else labels(sk)[0])
    assert not S.APP.doc.summary()["errors"]


def test_undo_and_a_repeated_rebuild_keep_the_fault(tmp_path):
    """The rebuild cache gives the same state for a fault as building it did."""
    S.open_part(saved_with(tmp_path, 0))
    first = S.APP.doc.summary()["errors"]
    S.APP.doc.rebuild()
    assert S.APP.doc.summary()["errors"] == first and S.APP.doc.mesh()["sketches"]
