"""Dimension values that cannot be a size are refused, and a file that holds one opens with the fault shown."""
import json
import math

import pytest
from fastapi.testclient import TestClient

from openswx import session as S
from openswx.core.document import PartDocument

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
    for name, args, why in (("sketch_relation", {"relation": "coincident", "refs": b["points"]}, "Line.* no length"),
                            ("sketch_dimension", {"kind": "distance", "refs": b["points"], "value": 0}, "length must be greater than 0")):
        with pytest.raises(S.CommandError, match=why):  # (the two ends of one line)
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
    refused("set_dimension", {"dimension": short, "value": 55}, "Boss-Extrude1 would fail: depth cannot be -5 mm")
    refused("set_equation", {"target": long, "expression": "45"}, "Boss-Extrude1 would fail: depth cannot be -5")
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
    assert shown["path"] and shown["name"] == "held"  # (the file's name)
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


def imported_plate(construction, shared_point=False):
    """A 60 x 40 x 10 plate as an importer writes it, whose sketch also holds a line with no length."""
    corners = [[0.0, 0.0], [60.0, 0.0], [60.0, 40.0], [0.0, 40.0]]
    points = {f"P{i}": c for i, c in enumerate(corners, 1)} | {"P5": [70.0, 5.0], "P6": [70.0, 5.0 + 5e-14]}
    ents = {f"Line{i}": {"type": "line", "p1": f"P{i}", "p2": f"P{i % 4 + 1}", "construction": False} for i in range(1, 5)}
    ents["Line9"] = {"type": "line", "p1": "P5", "p2": "P5" if shared_point else "P6", "construction": construction}
    doc = PartDocument("Imported")
    doc.add_feature("sketch", {"plane": "Top", "sketch": {"points": points, "entities": ents, "relations": [], "dimensions": [],
                                                          "counter": 9, "status": {}}}, name="Sketch1")
    return doc


@pytest.mark.parametrize("construction", [True, False])
@pytest.mark.parametrize("shared_point", [True, False])
def test_an_imported_line_with_no_length_does_not_cost_the_sketch(construction, shared_point):
    doc = imported_plate(construction, shared_point)
    assert doc.state["Sketch1"]["status"] == "ok"
    drawn = [e["label"] for e in doc.mesh()["sketches"][0]["entities"]]
    assert len(drawn) == 4 and "Line9" not in drawn
    if construction:
        doc.add_feature("extrude", {"sketch": "Sketch1", "depth": 10})
        assert doc.body.volume == pytest.approx(60 * 40 * 10, rel=1e-6)
    doc.edit_sketch("Sketch1", lambda sk: sk.add_line([100, 100], [110, 100], construction=True))  # (it can still be edited)
    again = PartDocument("Opened")
    again.load_dict(doc.to_dict())
    assert not again.summary()["errors"] and again.mesh()["sketches"]


def test_a_plate_with_an_empty_construction_line_goes_into_an_assembly(tmp_path):
    doc = imported_plate(True)
    doc.add_feature("extrude", {"sketch": "Sketch1", "depth": 10})
    path = doc.save(str(tmp_path / "plate.oswprt"))
    S.new_assembly("Holder")
    S.insert_component(path, [0, 0, 0])
    assert vol() == pytest.approx(24000, rel=1e-6)


def test_an_imported_dimension_of_a_line_with_no_length_is_left_out():
    from openswx.exchange.sw_rebuild.sketches import _sketch_dimensions
    data = {"points": {"P1": [1.0, 2.0], "P2": [1.0, 2.0], "P3": [9.0, 2.0]}, "relations": [], "dimensions": [],
            "entities": {"Line1": {"type": "line", "p1": "P1", "p2": "P2"}, "Line2": {"type": "line", "p1": "P2", "p2": "P3"}}}
    sk = {"refmap": {1: "l"}, "handles": {("l", 0): ("line", (0, 1)), ("l", 1): ("line", (1, 2))}, "point_order": [],
          "dimensions": [{"refs": [(1, 0)], "values": [0.0], "angle": False}, {"refs": [(1, 1)], "values": [0.008], "angle": False}]}
    lines = {frozenset((0, 1)): "Line1", frozenset((1, 2)): "Line2"}
    assert [(d["refs"], d["value"]) for d in _sketch_dimensions(sk, data, {}, lines, {})] == [(["Line2"], 8.0)]  # (0.008 m)


def batch(*commands, atomic=True):
    return S.call("batch", {"commands": [{"name": n, "args": a} for n, a in commands], "atomic": atomic})


def variables(**values):
    return [("set_global_variable", {"name": k, "expression": v}) for k, v in values.items()]


def test_linked_values_in_a_batch_are_judged_together():
    """Each batch goes from one valid part to another through a state that is not."""
    _, long, short = plate()
    batch(*variables(h=50, w=40, L=100, m=20))
    S.set_equation("D1@Boss-Extrude1", '"h"-"w"')
    S.set_equation(long, '"L"-2*"m"')
    batch(*variables(h=20, w=10))
    batch(*variables(L=30, m=5))
    assert vol() == pytest.approx(20 * 40 * 10 - math.pi * 25 * 10, rel=1e-6)
    before = model()
    with pytest.raises(S.CommandError, match="Boss-Extrude1 would fail: depth cannot be -10 mm.*nothing was changed"):
        batch(*variables(L=100, h=5, w=15))
    assert model() == before and not S.APP.doc.summary()["errors"]
    with pytest.raises(S.CommandError, match="depth cannot be -5 mm"):  # (each by itself)
        batch(*variables(h=5, w=2), atomic=False)
    with pytest.raises(S.CommandError, match="length must be greater than 0"):
        batch(("set_dimension", {"dimension": short, "value": -5}))
    assert model() == before


def test_two_dimensions_in_a_batch_with_a_depth_that_follows_both():
    _, long, short = plate()
    S.set_equation("D1@Boss-Extrude1", f'"{long}"-"{short}"-10')
    batch(("set_dimension", {"dimension": long, "value": 45}), ("set_dimension", {"dimension": short, "value": 25}))
    assert S.APP.doc.dim_values["D1@Boss-Extrude1"] == pytest.approx(10)
    assert not S.APP.doc.summary()["errors"]


def test_a_file_with_a_fault_can_be_opened_in_a_batch(tmp_path):
    path = saved_with(tmp_path, -5)
    batch(("open_part", {"path": path}), ("set_global_variable", {"name": "a", "expression": 1}))
    assert "Sketch1" in S.APP.doc.summary()["errors"]


@pytest.mark.parametrize("order", [(0, 1), (1, 0)])
def test_two_faulty_sketches_one_on_the_other(order):
    """Sketch2 lies on a face of the body Sketch1 makes, and each holds a -5."""
    from core_helpers import top_face
    plate()
    top = S.create_sketch(top_face())["sketch"]
    line = S.sketch_rectangle(top, [0, 0], [10, 10])["result"]["entities"][0]
    S.sketch_dimension(top, "length", [line], 10)
    S.extrude(top, 5)
    whole = vol()
    d = S.APP.doc.to_dict()
    for sketch in [f["params"]["sketch"] for f in d["features"] if f["type"] == "sketch"]:
        sketch.pop("~solved", None)
        sketch["dimensions"][0]["value"] = -5
    S.APP.doc.load_dict(d)
    for i in order:
        S.set_dimension(f"D1@Sketch{i + 1}", (60, 10)[i])
    assert not S.APP.doc.summary()["errors"]
    assert vol() == pytest.approx(whole, rel=1e-6)


def test_a_refused_size_is_given_in_the_units_of_the_document():
    _, _, short = plate()
    S.set_units("in")
    refused("set_dimension", {"dimension": short, "value": -127}, r"D2 cannot be -5 in: a length")
    refused("sketch_dimension", {"sketch": "Sketch1", "kind": "radius", "refs": [next(e for e in labels() if e[0] == "C")],
                                 "value": -25.4}, "cannot be -1 in: a radius")


def test_repeated_points_of_a_dxf_polyline_are_left_out(tmp_path):
    ezdxf = pytest.importorskip("ezdxf")
    drawing = ezdxf.new()
    drawing.modelspace().add_lwpolyline([(0, 0), (60, 0), (60, 0), (60, 40), (0, 40), (0, 0)], close=True)
    path = tmp_path / "plate.dxf"
    drawing.saveas(path)
    S.new_part("P")
    sk = S.create_sketch("Top")["sketch"]
    S.import_dxf(str(path), sk)
    S.extrude(sk, 10)
    assert vol() == pytest.approx(24000, rel=1e-6)


def test_undo_and_a_repeated_rebuild_keep_the_fault(tmp_path):
    """The rebuild cache gives the same state for a fault as building it did."""
    S.open_part(saved_with(tmp_path, 0))
    first = S.APP.doc.summary()["errors"]
    S.APP.doc.rebuild()
    assert S.APP.doc.summary()["errors"] == first and S.APP.doc.mesh()["sketches"]
