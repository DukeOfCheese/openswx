"""Figures the program reports, checked against values worked out by hand: mixed materials, nested and suppressed
components, envelopes, exploded views, other units, edits in another tab. A wrong figure raises no error, so
nothing else would notice."""
import math
import re

import pytest

from openswx import session as S
from openswx.session import CommandError

call = S.call


def box(name, w, d, h, density=None):
    """A w x d x h block with a corner at the origin (density in kg/m3)."""
    S.new_part(name)
    sk = S.create_sketch("Front")["sketch"]
    S.sketch_rectangle(sk, [0, 0], [w, d])
    S.extrude(sk, depth=h)
    if density:
        S.set_material(name + " material", density)


def faces(normal, prefix=""):
    """The ids of the planar faces looking along `normal`."""
    return [f["id"] for f in call("get_topology", {})["faces"] if f["type"] == "plane" and f["id"].startswith(prefix)
            and sum(a * b for a, b in zip(f["normal"], normal)) > 0.99]


def pair():
    """A (1 g) at the origin and B (3 g) 5 mm along x: 10 mm cubes that share 5 x 10 x 10 = 500 mm3."""
    box("A", 10, 10, 10, 1000)
    box("B", 10, 10, 10, 3000)
    S.new_assembly("Pair")
    S.insert_component("A")
    S.insert_component("B", position=[5, 0, 0])


def bar(name, material, length=50.0):
    """A 10 x 10 mm bar along x."""
    S.new_part(name)
    sk = S.create_sketch("Right")["sketch"]
    S.sketch_rectangle(sk, [-5, 0], [5, 10])
    S.extrude(sk, depth=length)
    S.set_material(material)


def pull(force=1000.0, fixed="", loaded=""):
    """Hold the -x end and pull the +x end of the active document."""
    S.simulation_add_fixture(faces((-1, 0, 0), fixed)[0])
    S.simulation_add_force(faces((1, 0, 0), loaded)[-1], force=[force, 0, 0])


def texts(svg, dim=None):
    """The drawing's texts, or those of one dimension."""
    return re.findall(rf'<text data-dim="{dim}"[^>]*>([^<]*)<' if dim else r"<text[^>]*>([^<]*)<", svg)


# --- the volume in the model's summary

def test_model_volume_leaves_envelopes_out():
    pair()
    S.insert_component("B", position=[100, 0, 0])
    S.set_envelope("B-2", True)
    model, props = call("get_model", {}), call("get_mass_properties", {})
    assert model["volume_mm3"] == pytest.approx(2000) == props["volume"]
    assert model["bodies"] == 2 == props["bodies"]


def test_model_volume_follows_a_part_edited_two_levels_down():
    pair()
    S.new_assembly("Mid")
    S.insert_component("Pair")
    S.new_assembly("Top")
    S.insert_component("Mid")
    S.insert_component("Mid", position=[0, 0, 100])
    assert call("get_model", {})["volume_mm3"] == pytest.approx(2 * 2000)
    S.APP.active = "A"
    S.edit_feature("Boss-Extrude1", {"depth": 20})
    S.APP.active = "Top"
    assert call("get_mass_properties", {})["volume"] == pytest.approx(2 * 3000)
    assert call("get_model", {})["volume_mm3"] == pytest.approx(2 * 3000)


# --- an exploded view only moves the picture

def test_interference_is_found_while_the_view_is_exploded():
    pair()
    S.add_requirement("no clash", "interferences", "==", 0)
    S.explode_step(["B-1"], [1, 0, 0], 50)
    hits = call("check_interference", {})["interferences"]
    assert [h["volume"] for h in hits] == [pytest.approx(500)]
    assert call("check_requirements", {})["requirements"][0]["current"] == 1


def test_an_exploded_subassembly_is_whole_in_its_parent():
    pair()
    S.explode_step(["B-1"], [1, 0, 0], 50)
    box("C", 10, 10, 10)
    S.new_assembly("Top")
    S.insert_component("Pair")
    S.insert_component("C", position=[12, 0, 0])  # B reaches x = 15: 3 x 10 x 10 shared
    assert [h["volume"] for h in call("check_interference", {})["interferences"]] == [pytest.approx(300)]
    xs = [f["point"][0] for f in call("get_topology", {})["faces"] if f["id"].startswith("Pair-1/")]
    assert max(xs) == pytest.approx(15)


def test_clearance_is_measured_assembled_without_envelopes():
    box("A", 10, 10, 10)
    S.new_assembly("Gap")
    S.insert_component("A")
    S.insert_component("A", position=[12, 0, 0])  # 2 mm apart
    S.insert_component("A", position=[23, 0, 0])  # an envelope, 1 mm from the second
    S.set_envelope("A-3", True)
    S.explode_step(["A-2"], [1, 0, 0], 50)
    r = call("clearance_verification", {"min_clearance": 5})
    assert r["closest"] == {"components": ["A-1", "A-2"], "distance": pytest.approx(2)}
    assert len(r["violations"]) == 1


def test_clearance_refuses_a_component_that_is_not_there():
    pair()
    with pytest.raises(CommandError, match="nope"):
        call("clearance_verification", {"components": ["A-1", "nope"]})


# --- simulation of assemblies

def two_bars():
    """Steel and aluminium bars end to end. Pulled with 1 kN: stretch = F L / (E A) of each."""
    bar("Steel", "AISI 1020")
    bar("Alu", "6061-T6 (SS)")
    S.new_assembly("Bars")
    S.insert_component("Steel")
    S.insert_component("Alu", position=[50, 0, 0], fixed=True)
    pull(1000, "Steel", "Alu")
    e = [S.APP.documents[n].material["elastic_modulus"] for n in ("Steel", "Alu")]
    return sum(1000 * 50 / (m * 100) for m in e)


def test_studies_use_the_assembled_position():
    stretch = two_bars()
    S.explode_step(["Alu-1"], [0, 1, 0], 40)
    r = call("simulation_run", {"element_size": 5, "mesh": "voxel"})
    assert r["max_displacement"] == pytest.approx(stretch, rel=0.03)
    plot = S.simulation_results()  # the exploded bar's far end still shows the end's displacement
    ux = [u[0] for k, v in plot["displacement"].items() if k.startswith("Alu") for u in v]
    assert max(ux) == pytest.approx(stretch, rel=0.03)
    assert call("frequency_run", {"element_size": 5, "mesh": "voxel", "modes": 1})["frequencies_hz"][0] > 100


def test_envelopes_are_not_in_a_study():
    stretch = two_bars()
    weakest = min(S.APP.documents[n].material["yield_strength"] for n in ("Steel", "Alu"))
    bar("Soft", "ABS")
    S.APP.active = "Bars"
    S.insert_component("Soft", position=[0, 40, 0])
    S.set_envelope("Soft-1", True)
    r = call("simulation_run", {"element_size": 5, "mesh": "voxel"})
    assert r["bonded_components"] == 2
    assert r["yield_strength"] == pytest.approx(weakest)
    assert r["max_displacement"] == pytest.approx(stretch, rel=0.03)
    kg = call("frequency_run", {"element_size": 5, "mesh": "voxel", "modes": 1})["mass_kg"]
    assert kg == pytest.approx(call("get_mass_properties", {})["mass"] / 1000, rel=1e-3)


# --- a study's results belong to the document that was solved

def test_results_are_not_given_to_another_document():
    for name, length in (("One", 50.0), ("Two", 100.0)):
        bar(name, "AISI 1020", length)
        pull()
    assert S.APP.documents["One"].revision == S.APP.documents["Two"].revision  # (what hid the difference)
    S.APP.active = "One"
    call("simulation_run", {"element_size": 5, "mesh": "voxel"})
    assert call("simulation_probe", {"points": [[25, 5, 0]]})["probes"][0]["von_mises"] == pytest.approx(10, rel=0.05)
    S.APP.active = "Two"
    with pytest.raises(CommandError, match="run the static study"):
        call("simulation_probe", {"points": [[25, 5, 0]]})
    with pytest.raises(CommandError):
        call("fatigue_run", {})


def test_results_end_when_a_part_is_edited_in_its_own_tab():
    two_bars()
    call("simulation_run", {"element_size": 5, "mesh": "voxel"})
    S.APP.active = "Alu"
    S.edit_feature("Boss-Extrude1", {"depth": 100})
    S.APP.active = "Bars"
    with pytest.raises(CommandError, match="run the static study"):
        call("simulation_probe", {"points": [[25, 5, 0]]})


# --- the simulation report

def cells(path):
    page = path.read_text(encoding="utf-8")
    return page, dict(re.findall(r"<tr><th>([^<]*)</th><td>([^<]*)</td></tr>", page))


def test_simulation_report_gives_the_material_mass_and_mesh(tmp_path):
    bar("Rod", "AISI 1020")
    pull()
    mat = S.APP.doc.material
    call("simulation_run", {"element_size": 5, "mesh": "voxel"})
    result = S.APP.sim_result[1]
    call("simulation_report", {"path": str(tmp_path / "r.html")})
    page, row = cells(tmp_path / "r.html")
    assert float(row["Poisson ratio"]) == pytest.approx(mat["poisson"])
    assert float(row["Mass"].split()[0]) == pytest.approx(5000 * mat["density"] * 1e-6, rel=1e-3)  # g
    assert "Voxel" in page
    result["mesh"] = "tetrahedral (quadratic, curvature-based)"
    call("simulation_report", {"path": str(tmp_path / "r.html")})
    page, row = cells(tmp_path / "r.html")
    assert "Voxel" not in page and row["Mesh"].startswith("tetrahedral")


def test_simulation_report_names_each_components_material(tmp_path):
    two_bars()
    call("simulation_run", {"element_size": 5, "mesh": "voxel"})
    call("simulation_report", {"path": str(tmp_path / "r.html")})
    page, row = cells(tmp_path / "r.html")
    assert "AISI 1020" in page and "6061-T6 (SS)" in page and "None" not in page
    kg = sum(5000e-9 * S.APP.documents[n].material["density"] for n in ("Steel", "Alu"))
    assert float(row["Mass"].split()[0]) == pytest.approx(1000 * kg, rel=1e-3)


# --- design review and comparison

def test_review_reports_the_faces_without_draft():
    box("Block", 30, 20, 10)
    found = [f for f in call("review_model", {"draft_direction": "Z"})["findings"] if f["subject"] == "draft"]
    assert len(found) == 1 and found[0]["message"].startswith("4 face(s)")  # the four walls


def test_compare_sees_a_density_change(tmp_path):
    box("P", 10, 10, 10, 1000)
    S.save_part(str(tmp_path / "P.oswprt"))
    assert call("compare_documents", {"a": str(tmp_path / "P.oswprt")})["identical"] is True
    S.set_material("P material", 5000)
    r = call("compare_documents", {"a": str(tmp_path / "P.oswprt")})
    assert r["measures"]["mass"]["change"] == pytest.approx(4)
    assert r["identical"] is False


def test_compare_sees_a_changed_part_in_an_assembly(tmp_path):
    pair()
    S.save_part(str(tmp_path / "Pair.oswasm"))
    assert call("compare_documents", {"a": str(tmp_path / "Pair.oswasm")})["identical"] is True
    S.APP.active = "B"
    S.edit_feature("Boss-Extrude1", {"depth": 30})
    S.APP.active = "Pair"
    r = call("compare_documents", {"a": str(tmp_path / "Pair.oswasm")})
    assert r["measures"]["mass"]["change"] == pytest.approx(6)  # B: 3 g -> 9 g
    assert r["measures"]["surface_area"]["change"] == pytest.approx(4 * 10 * 20)
    assert r["identical"] is False


# --- costing

def test_costing_counts_holes_not_fillets():
    box("Plate", 100, 50, 20)
    top = faces((0, 0, 1))[0]
    S.hole(top, [[20, 20], [60, 20]], diameter=8, depth=10)
    assert call("costing", {})["holes"] == 2
    corners = [e["id"] for e in call("get_topology", {})["edges"] if e["type"] == "line" and abs(e["length"] - 20) < 1e-6]
    S.fillet(3, edges=corners)
    assert call("costing", {})["holes"] == 2


def test_costing_counts_every_bend():
    S.new_part("Sheet")
    sk = S.create_sketch("Top")["sketch"]
    S.sketch_rectangle(sk, [0, 0], [100, 50])
    S.base_flange(sk, 2, bend_radius=3, k_factor=0.4)
    sk = S.create_sketch("Top")["sketch"]
    S.sketch_line(sk, [30, 0], [30, 50])
    S.jog(sk, distance=15)  # a jog is two bends
    assert call("costing", {"method": "sheet_metal"})["bends"] == 2


def test_costing_uses_the_price_given_for_printing():
    box("Cube", 100, 100, 100, 1000)  # 1 kg
    r = call("costing", {"method": "additive", "price_per_kg": 40})
    assert {b["item"]: b["cost"] for b in r["breakdown"]}["Material"] == pytest.approx(40)


def test_a_hole_in_two_halves_is_one_hole():
    """STEP files from other programs often split a hole's wall into two half cylinders."""
    from build123d import Plane, Solid
    from openswx.analysis.analysis_more import _hole_faces
    block = Solid.make_box(40, 40, 10).cut(Solid.make_cylinder(5, 10, Plane((20, 20, 0))))
    halves = [s for piece in (Solid.make_box(20, 40, 10), Solid.make_box(20, 40, 10, Plane((20, 0, 0))))
              for s in block.intersect(piece).solids()]

    class Body:  # the two halves of the block, taken together
        def faces(self):
            return [f for s in halves for f in s.faces()]
    assert len(halves) == 2 and len(_hole_faces(Body())) == 1


# --- the bill of materials

def bom():
    return {r["part_number"]: r["qty"] for r in call("assembly_bom", {})["bom"]}


def test_bom_counts_a_replaced_component_as_its_new_part(tmp_path):
    box("New", 5, 5, 5)
    S.save_part(str(tmp_path / "New.oswprt"))
    S.close_document("New")
    box("Old", 10, 10, 10)
    S.new_assembly("Asm")
    S.insert_component("Old")
    S.insert_component("Old", position=[50, 0, 0])
    S.replace_component("Old-2", str(tmp_path / "New.oswprt"))
    assert bom() == {"Old": 1, "New": 1}


def test_automatic_drawing_leaves_envelopes_out_of_its_bom():
    pair()
    S.insert_component("B", position=[100, 0, 0])
    S.set_envelope("B-2", True)
    box("Room", 200, 200, 200)
    S.APP.active = "Pair"
    S.insert_component("Room", position=[-50, -50, -50])
    S.set_envelope("Room-1", True)
    shown = texts(call("create_drawing", {})["svg"])
    assert "Room" not in shown
    assert ["2", "B", "1"] in [shown[i:i + 3] for i in range(len(shown))]  # item 2, B, one of
    assert "3" not in shown  # (no third item, and no balloon for one)


# --- limits and fits

@pytest.mark.parametrize("dia, um", [(100, 35), (150, 40), (200, 46), (300, 52), (390, 57), (450, 63)])
def test_hole_annotations_use_the_iso_286_h7_limit(dia, um):
    """ISO 286-1 table 1, grade IT7."""
    S.new_part("Ring")
    sk = S.create_sketch("Top")["sketch"]
    S.sketch_rectangle(sk, [-250, -250], [250, 250])
    S.sketch_circle(sk, [0, 0], dia / 2)
    S.extrude(sk, depth=20)
    hole = next(p for p in call("dimxpert_auto", {})["pmi"] if p["type"] == "hole")
    assert hole["text"] == f"⌀{dia} H7 (+{um / 1000:.3f}/0)"
    c = next(c for c in call("inspection_characteristics", {})["characteristics"] if c["designator"] == "Hole diameter")
    assert c["max"] == pytest.approx(dia + um / 1000)


def test_a_hole_beyond_the_iso_286_table_has_no_made_up_limits():
    from openswx.analysis.analysis_more import _hole_tol
    from openswx.analysis.inspection import _iso286
    assert _hole_tol(600) == ""
    assert _iso286("⌀600", _hole_tol(600)) == (None, None)


# --- drawings in inches

def inch_plate():
    """A 2 x 1 in plate, 1 in thick, with a 0.5 in hole 0.4 in deep, and its standard views."""
    box("Plate", 50.8, 25.4, 25.4)
    S.hole(faces((0, 0, 1))[0], [[12.7, 12.7]], diameter=12.7, depth=10.16)
    S.set_units("in")
    S.drawing_new()
    return S.drawing_info()["sheets"][0]["views"][0]["id"]


@pytest.mark.parametrize("tol, shown", [
    ({"type": "symmetric", "plus": 0.254}, "2 ±0.01"),
    ({"type": "bilateral", "plus": 0.508, "minus": -0.254}, "2 +0.02/-0.01"),
    ({"type": "limit", "plus": 0.254, "minus": -0.254}, "2.01 / 1.99"),
    ({"type": "fit", "fit": "H7"}, "2 H7 (+0.0012/0)"),  # 50 to 80 mm: +0.030 mm
])
def test_tolerances_are_in_the_drawings_unit(tol, shown):
    dim = call("drawing_dimension_value", {"view": inch_plate(), "text": "2", "units": "in"})["dimension"]["id"]
    call("drawing_edit_dimension", {"id": dim, "tolerance": tol})
    assert texts(call("create_drawing", {})["svg"], dim) == [shown]
    S.set_units("mm")
    assert texts(call("create_drawing", {})["svg"], dim)[0].startswith("51.054" if tol["type"] == "limit" else "50.8 ")


def first_view():
    v = S.APP.doc.drawing["sheets"][0]["views"][0]
    from openswx.drawing import drawing_sheets as DS
    return v, DS.placement(S.APP.doc.drawing, v, DS.view_geometry(S.APP.doc, S.APP.doc.drawing, v)), DS


def test_a_hole_callout_follows_the_unit_and_the_hole():
    view = inch_plate()
    v, place, DS = first_view()
    x, y = place(12.7, 12.7)
    dim = call("drawing_add_dimension", {"view": view, "kind": "callout",
                                         "p1": [x + 6.35 * DS.view_scale(S.APP.doc.drawing, v), y]})["dimension"]["id"]
    assert texts(call("create_drawing", {})["svg"], dim) == ["⌀0.5 ↧0.4"]
    S.set_units("mm")
    assert texts(call("create_drawing", {})["svg"], dim) == ["⌀12.7 ↧10.16"]
    S.edit_feature("Hole1", {"depth": 15})
    assert texts(call("create_drawing", {})["svg"], dim) == ["⌀12.7 ↧15"]


@pytest.mark.parametrize("unit, shown", [("mm", "50.8"), ("cm", "5.08"), ("m", "0.0508"), ("in", "2"), ("ft", "0.1667")])
def test_dimensions_keep_their_precision_in_every_unit(unit, shown):
    dim = call("drawing_dimension_value", {"view": inch_plate(), "text": "2", "units": "in"})["dimension"]["id"]
    S.set_units(unit)
    assert texts(call("create_drawing", {})["svg"], dim) == [shown]


def test_angles_are_degrees_in_an_inch_drawing():
    inch_plate()
    call("create_drawing", {})
    v, place, DS = first_view()
    square = {"id": "Dim1", "view": v["id"], "kind": "angle", "l1": [[0, 0], [50, 0]], "l2": [[0, 0], [0, 25]],
              "at": [10, 10], "tol": {"type": "symmetric", "plus": 0.5}}
    assert texts("".join(DS._render_angle(S.APP.doc.drawing, v, square, place)), "Dim1") == ["90° ±0.5"]


def test_inspection_reads_an_override_in_the_drawings_unit():
    dim = call("drawing_dimension_value", {"view": inch_plate(), "text": "2", "units": "in"})["dimension"]["id"]
    call("drawing_edit_dimension", {"id": dim, "text": "2.000", "tolerance": {"type": "symmetric", "plus": 0.254}})
    c = next(c for c in call("inspection_characteristics", {})["characteristics"] if c["source"] == dim)
    assert (c["nominal"], c["min"], c["max"]) == (pytest.approx(50.8), pytest.approx(50.546), pytest.approx(51.054))


# --- measure

def test_centre_distance_of_parallel_holes_is_square_to_them():
    box("Plate", 100, 50, 20)
    S.hole(faces((0, 0, 1))[0], [[20, 20]], diameter=8, depth=10)
    # a second part, so that the two axes start at different heights
    box("Block", 10, 10, 10)
    S.hole(faces((0, 0, 1))[0], [[5, 5]], diameter=4, depth=5)
    S.new_assembly("Asm")
    S.insert_component("Plate")
    S.insert_component("Block", position=[45, 45, 60])
    cyl = [f["id"] for f in call("get_topology", {})["faces"] if f["type"] == "cylinder"]
    r = call("measure_items", {"items": cyl})  # axes at (20, 20) and (50, 50)
    assert r["center_distance"] == pytest.approx(math.hypot(30, 30))


def test_angle_between_an_edge_and_a_face_is_from_the_face():
    box("Block", 30, 20, 10)
    top = faces((0, 0, 1))[0]
    for e in [e for e in call("get_topology", {})["edges"] if e["type"] == "line"]:
        r = call("measure_items", {"items": [top, e["id"]]})
        up = abs(r["items"][1]["direction"][2]) > 0.5
        assert r["angle"] == pytest.approx(90 if up else 0)


# --- the viewer file

def test_viewer_measures_in_the_unit_it_names(tmp_path):
    box("Cube", 25.4, 25.4, 25.4)
    S.set_units("in")
    call("export_edrawing", {"path": str(tmp_path / "v.html")})
    page = (tmp_path / "v.html").read_text(encoding="utf-8")
    assert re.search(r'"unit_mm": ?25\.4', page) and "1 / M.unit_mm" in page


# --- toolpaths and harnesses belong to what they were made from

def test_toolpaths_are_not_given_to_a_new_part_of_the_same_name(tmp_path):
    box("Block", 20, 20, 10)
    call("cam_generate", {"tolerance": 0.25})
    call("cam_gcode", {"path": str(tmp_path / "a.nc")})
    S.close_document("Block")
    box("Block", 40, 30, 10)
    with pytest.raises(CommandError, match="generate the toolpaths first"):
        call("cam_gcode", {"path": str(tmp_path / "b.nc")})


def test_harness_lengths_follow_the_connectors(tmp_path):
    """Two 10 mm cubes joined by a straight wire: length = distance x 1.05 + 25 mm at each end."""
    box("Con", 10, 10, 10)
    S.new_assembly("Rig")
    S.insert_component("Con")
    S.insert_component("Con", position=[200, 0, 0], fixed=True)
    S.explode_step(["Con-2"], [1, 0, 0], 500)  # (only the picture)
    S.electrical_connector("J1", "Con-1")
    S.electrical_connector("J2", "Con-2")
    S.electrical_wires([{"id": "W1", "from": "J1-1", "to": "J2-1", "gauge": "20 AWG"}])
    r = call("electrical_harness", {"build": False, "current": 2.0})
    assert r["wires"][0]["length"] == pytest.approx(200 * 1.05 + 50)
    board = tmp_path / "board.svg"
    call("electrical_formboard", {"path": str(board)})
    assert "Drop V @2 A" in board.read_text(encoding="utf-8")
    S.delete_component("Con-2")
    S.insert_component("Con", position=[300, 0, 0], fixed=True)
    assert S.APP.asm.components[-1].name == "Con-2"
    with pytest.raises(CommandError, match="route the harness first"):
        call("electrical_formboard", {"path": str(board)})  # the old lengths
    assert call("electrical_harness", {"build": False})["wires"][0]["length"] == pytest.approx(300 * 1.05 + 50)


# --- a document edited while a study runs

SOLVERS = [  # the solver, the command that runs it, the command that shows the kept result
    ("openswx.analysis.fea.solve_static", "simulation_run", "simulation_results", {}),
    ("openswx.analysis.fea.solve_modal", "frequency_run", "frequency_mode_shape", {}),
    ("openswx.analysis.fea.solve_buckling", "buckling_run", "buckling_mode_shape", {}),
    ("openswx.analysis.fea.solve_thermal", "thermal_run", "thermal_results", {}),
    ("openswx.analysis.fea_more.solve_nonlinear", "nonlinear_run", "simulation_results", {}),
    ("openswx.analysis.fea_more.solve_drop", "drop_test_run", "simulation_results", {"height": 100, "impact_faces": ["Face0"]}),
    ("openswx.analysis.analysis_more.flow_study", "flow_simulation", "flow_results", {}),
    ("openswx.analysis.cfd.external_flow", "cfd_external", "cfd_results", {}),
    ("openswx.analysis.cfd.internal_flow", "cfd_internal", "cfd_results", {}),
    ("openswx.manufacturing.cam.generate", "cam_generate", "cam_toolpaths", {"tolerance": 0.25}),
    ("openswx.manufacturing.plastics.fill", "plastics_fill", "plastics_results", {"gates": [[5, 5, 0]]}),
]


@pytest.mark.parametrize("edited", ["during", "other part"])
@pytest.mark.parametrize("solver, run, show, args", SOLVERS, ids=[s[1] for s in SOLVERS])
def test_a_result_is_only_for_the_model_that_was_solved(monkeypatch, solver, run, show, args, edited):
    """The solver is replaced by one that edits the part before it answers, as a user can while it runs."""
    import importlib
    for name in ("Part", "Other"):
        bar(name, "AISI 1020", 20)
        S.simulation_add_fixture(faces((-1, 0, 0))[0])
    S.APP.active = "Part"
    module, function = solver.rsplit(".", 1)
    module = importlib.import_module(module)
    real, solved = getattr(module, function), []

    def solve(body, *a, **kw):
        solved.append(body.volume)
        if edited == "during":
            S.edit_feature("Boss-Extrude1", {"depth": 40})
        return real(body, *a, **kw) if function == "generate" else {}
    monkeypatch.setattr(module, function, solve)
    call(run, {**args, **({"mesh": "voxel"} if module.__name__.startswith("openswx.analysis.fea") else {})})
    assert solved == [pytest.approx(2000)]
    if edited == "other part":
        S.APP.active = "Other"
        assert S.APP.documents["Other"].revision == S.APP.documents["Part"].revision
    with pytest.raises(CommandError, match="first"):
        call(show, {})


def test_convergence_refuses_runs_of_two_different_models(monkeypatch):
    from openswx.analysis import fea_tet
    bar("Part", "AISI 1020", 20)
    pull()

    def solve(body, material, fixtures, loads, size, **kw):
        S.edit_feature("Boss-Extrude1", {"depth": 40})
        return {"element_size": size, "elements": 1, "dofs": 3, "max_displacement": 1.0, "max_von_mises": 1.0}
    monkeypatch.setattr(fea_tet, "available", lambda: False)
    monkeypatch.setattr("openswx.analysis.fea.solve_static", solve)
    with pytest.raises(CommandError, match="changed while the study ran"):
        call("simulation_convergence", {"element_sizes": [5, 2.5]})


# --- subassemblies that came from a file

def test_figures_follow_a_part_inside_a_subassembly_that_is_not_open(tmp_path):
    """Top > Mid > Rod from files, with only Rod open besides Top: Mid has no document of its own to follow."""
    box("Rod", 10, 10, 10, 1000)
    S.new_assembly("Mid")
    S.insert_component("Rod")
    S.new_assembly("Top")
    S.insert_component("Mid")
    call("save_part", {"path": str(tmp_path / "Top.oswasm")})
    S.APP.documents.clear()
    call("open_part", {"path": str(tmp_path / "Rod.oswprt")})
    call("open_part", {"path": str(tmp_path / "Top.oswasm")})
    top = S.APP.active_doc
    assert set(S.APP.documents) == {"Rod", "Top"} and top.components[0].link not in S.APP.documents
    assert call("get_model", {})["volume_mm3"] == pytest.approx(1000)
    from openswx.commands.support import _study_key
    before = _study_key(top)
    assert _study_key(top) == before
    S.APP.active = "Rod"
    S.edit_feature("Boss-Extrude1", {"depth": 40})
    S.APP.active = "Top"
    assert _study_key(top) != before  # (what every study, toolpath and harness result is kept under)
    assert call("get_model", {})["volume_mm3"] == pytest.approx(4000)
    assert call("get_mass_properties", {})["mass"] == pytest.approx(4)


# --- which cylinders are holes

def _plate(*cut):
    """A 60 x 40 x 10 plate less the given solids."""
    from build123d import Solid
    out = Solid.make_box(60, 40, 10)
    for c in cut:
        out = out.cut(c)
    return out


def _cyl(r, x, y):
    from build123d import Plane, Solid
    return Solid.make_cylinder(r, 10, Plane((x, y, 0)))


def _block(w, d, x, y):
    from build123d import Plane, Solid
    return Solid.make_box(w, d, 10, Plane((x, y, 0)))


HOLES = {  # the solids cut out of the plate, the holes costing counts, the holes DimXpert gives an H7 to
    "round": (lambda: [_cyl(5, 30, 20)], 1, 1),
    "keyway": (lambda: [_cyl(5, 30, 20), _block(3, 7, 28.5, 20)], 1, 0),
    "two keyways": (lambda: [_cyl(5, 30, 20), _block(3, 14, 28.5, 13)], 1, 0),
    "break-out left": (lambda: [_cyl(5, 3, 20)], 1, None),
    "break-out right": (lambda: [_cyl(5, 57, 20)], 1, None),
    "break-out front": (lambda: [_cyl(5, 30, 3)], 1, None),
    "break-out back": (lambda: [_cyl(5, 30, 37)], 1, None),
    "scallop left": (lambda: [_cyl(5, -2, 20)], 0, 0),
    "scallop right": (lambda: [_cyl(5, 62, 20)], 0, 0),
    "slot along x": (lambda: [_cyl(5, 20, 20), _cyl(5, 40, 20), _block(20, 10, 20, 15)], 0, 0),
    "slot along y": (lambda: [_cyl(5, 30, 15), _cyl(5, 30, 25), _block(10, 10, 25, 15)], 0, 0),
}


@pytest.mark.parametrize("name", HOLES)
def test_costing_counts_a_bore_that_is_more_than_half_round(name):
    from openswx.analysis.analysis_more import _hole_faces, dimxpert_scheme
    cut, holes, fits = HOLES[name]
    body = _plate(*cut())
    assert len(_hole_faces(body)) == holes
    if fits is not None:
        assert sum(p.get("count", 0) for p in dimxpert_scheme(body) if p["type"] == "hole") == fits


def test_the_two_layers_of_a_slot_end_are_not_a_hole():
    """Two half cylinders on one axis, one above the other on opposite sides: 360 degrees in all, but no bore."""
    from build123d import Plane, Solid
    from openswx.analysis.analysis_more import _hole_faces
    low = Solid.make_box(60, 40, 5).cut(Solid.make_cylinder(5, 5, Plane((30, 20, 0)))).cut(Solid.make_box(30, 10, 5, Plane((30, 15, 0))))
    high = Solid.make_box(60, 40, 5, Plane((0, 0, 5))).cut(Solid.make_cylinder(5, 5, Plane((30, 20, 5)))) \
        .cut(Solid.make_box(30, 10, 5, Plane((0, 15, 5))))

    class Body:
        def faces(self):
            return [*low.faces(), *high.faces()]
    assert _hole_faces(Body()) == []


def test_inspection_works_out_the_fit_an_old_note_names():
    """A scheme saved before the H7 table was right: ISO 286 gives H7 at 200 mm as +0.046/0."""
    from openswx.analysis import inspection
    box("Ring", 300, 300, 20)
    S.hole(faces((0, 0, 1))[0], [[150, 150]], diameter=200, depth=20)
    call("dimxpert_auto", {})
    doc = S.APP.doc
    hole = next(p for p in doc.pmi if p["type"] == "hole")
    for text, limits in (("⌀200 H7 (+0.040/0)", (0, 0.046)), ("⌀200 (+0.040/0)", (0, 0.04)), ("4X ⌀200 H8 (+0.060/0)", (0, 0.072))):
        hole["text"] = text
        item = next(i for i in inspection.collect(doc, doc.drawing) if i["source"] == hole["id"])
        assert (item["lower"], item["upper"]) == pytest.approx(limits), text


def test_a_dimension_says_what_its_tolerance_is_in():
    S.new_part("P")
    sk = S.create_sketch("Front")["sketch"]
    S.sketch_rectangle(sk, [0, 0], [10, 10])
    S.extrude(sk, depth=5, draft=3)
    S.linear_pattern(["Boss-Extrude1"], direction="X", spacing=30, count=2)
    units = {d["dimension"]: d["unit"] for d in call("get_dimension_tolerances", {"all_dimensions": True})["dimensions"]}
    assert units["D1@Boss-Extrude1"] == "mm" and units["D3@Boss-Extrude1"] == "deg"
    assert units["D1@LPattern1"] == "mm" and units["D2@LPattern1"] == ""
