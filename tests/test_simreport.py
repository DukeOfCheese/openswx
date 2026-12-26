"""Result probes and the static study report."""
import pytest

from openswx import session as S

pytestmark = pytest.mark.slow


def cantilever():
    S.new_part("Beam")
    sk = S.create_sketch("Front")["sketch"]
    S.sketch_rectangle(sk, [0, 0], [10, 10])
    S.extrude(sk, 100)
    S.set_material("Plain Carbon Steel")
    faces = S.get_topology()["faces"]
    root = next(f for f in faces if f["normal"][2] < -0.99)["id"]
    tip = next(f for f in faces if f["normal"][2] > 0.99)["id"]
    S.simulation_add_fixture(root)
    S.simulation_add_force(tip, force=[0, -100, 0])
    return S.simulation_run(element_size=2.5)


def test_probe_follows_beam_theory():
    r = cantilever()
    E, inertia = S.APP.doc.material["elastic_modulus"], 10 ** 4 / 12
    tip_theory = 100 * 100 ** 3 / (3 * E * inertia)
    p = S.simulation_probe([[5, 5, 100], [5, 5, 50], [5, 5, 0], [5, 9.9, 2]])["probes"]
    assert p[0]["displacement_size"] == pytest.approx(tip_theory, rel=0.05)
    assert p[0]["displacement"][1] < 0  # it bends the way the load points
    # deflection at mid span of an end-loaded cantilever: 5/16 of the tip's
    assert p[1]["displacement_size"] == pytest.approx(tip_theory * 5 / 16, rel=0.06)
    assert p[2]["displacement_size"] < 0.01 * tip_theory  # held at the root
    assert p[3]["von_mises"] > 3 * p[1]["von_mises"]  # the outer fibre at the root against the neutral axis (coarse mesh)
    assert p[3]["factor_of_safety"] == pytest.approx(r["yield_strength"] / p[3]["von_mises"], rel=1e-3)
    with pytest.raises(S.CommandError):
        S.simulation_probe([])
    S.set_custom_property("Rev", "B")  # the model changed: the results are stale
    with pytest.raises(S.CommandError, match="run the static study"):
        S.simulation_probe([[5, 5, 50]])


def test_report(tmp_path):
    r = cantilever()
    out = S.simulation_report(str(tmp_path / "beam"), probes=[[5, 5, 100]])
    page = (tmp_path / "beam.html").read_text(encoding="utf-8")
    assert out["saved"].endswith("beam.html") and out["factor_of_safety"] == pytest.approx(r["factor_of_safety"])
    assert out["force_balance_pct"] < 0.01  # the reactions balance the load
    for text in ("Beam - static study", "Plain Carbon Steel", "Maximum von Mises stress", "Fixture 1", "Load 1",
                 "force [0, -100, 0] N", "Probes", "does not yield", "data:image/png;base64,", r["mesh"]):
        assert text in page
    S.new_part("NoStudy")
    with pytest.raises(S.CommandError):
        S.simulation_report(str(tmp_path / "none"))


def block_on_base(connector, gap=0.0, held="under", **values):
    """A 20 mm square block over a 40 mm one, with 5 MPa on its top: 5 x 20 x 20 = 2000 N down. The base is held
    under it, or by the face the connector is on."""
    for name, side in (("Base", 40), ("Block", 20)):
        S.new_part(name)
        sk = S.create_sketch("Front")["sketch"]
        S.sketch_rectangle(sk, [0, 0], [side, side])
        S.extrude(sk, 10)
        S.set_material("AISI 1020")
    S.new_assembly("Stack")
    S.insert_component("Base")
    S.insert_component("Block", position=[10, 10, 10 + gap])
    face = {(f["id"].split("-")[0], round(f["normal"][2])): f["id"] for f in S.get_topology()["faces"] if abs(f["normal"][2]) > 0.99}
    S.simulation_add_fixture(face["Base", -1 if held == "under" else 1])
    S.simulation_add_pressure(face["Block", 1], 5)
    connector(face["Base", 1], face["Block", -1], **values)


@pytest.mark.parametrize("mesh", ["tetrahedral", "voxel"])
@pytest.mark.parametrize("connector, case", [
    (S.simulation_add_contact, {}), (S.simulation_add_contact, {"gap": 0.05}),
    (S.simulation_add_contact, {"gap": 0.05, "held": "contact"}),  # (closing the gap pushes on nodes that are held)
    (S.simulation_add_spring, {"normal_stiffness": 1e5, "shear_stiffness": 1e5}),
], ids=["contact", "gap", "gap on the held face", "spring"])
def test_the_report_gives_the_loads_the_user_applied(tmp_path, mesh, connector, case):
    from openswx.analysis import fea_tet
    if mesh == "tetrahedral" and not fea_tet.available():
        pytest.skip("needs the tetrahedral mesher")
    block_on_base(connector, **case)
    r = S.simulation_run(element_size=5, mesh=mesh)
    assert r["applied"] == pytest.approx([0, 0, -2000], abs=1e-6)
    assert r["reaction"] == pytest.approx([0, 0, 2000], abs=0.01)
    assert S.simulation_report(str(tmp_path / "r"))["force_balance_pct"] < 0.001
    assert "[0.0, 0.0, -2000.0] N" in (tmp_path / "r.html").read_text(encoding="utf-8")


@pytest.mark.parametrize("mesh", ["tetrahedral", "voxel"])
@pytest.mark.parametrize("contact", [False, True])
def test_a_preload_is_not_a_load_on_the_study(mesh, contact):
    """A bolt pulls its two ends together with equal and opposite forces: they add nothing to what the fixture holds."""
    from build123d import Align, Box, Compound, Pos

    from openswx.analysis import fea, fea_tet
    if mesh == "tetrahedral" and not fea_tet.available():
        pytest.skip("needs the tetrahedral mesher")
    low = (Align.CENTER, Align.CENTER, Align.MIN)
    base, block = Box(20, 20, 20, align=low), Pos(0, 0, 20) * Box(10, 10, 20, align=low)
    top, bottom = (lambda s: s.faces().sort_by().last), (lambda s: s.faces().sort_by().first)
    joint = {"a": top(base), "b": bottom(block), "axis": [0, 0, 1]}
    connectors = [{**joint, "kn": 10.0, "kt": 1e4, "preload": 300.0}, *([{**joint, "contact": True}] if contact else [])]
    solve = fea_tet.solve_static if mesh == "tetrahedral" else fea.solve_static
    r = solve(Compound([base, block]), {"elastic_modulus": 200000.0, "poisson": 0.29, "yield_strength": 350.0},
              [bottom(base)], [(top(block), (0, 0, -1000))], 5.0, connectors=connectors)
    assert r["applied"] == pytest.approx([0, 0, -1000], abs=1e-6)
    assert r["reaction"] == pytest.approx([0, 0, 1000], abs=0.01)


def test_the_report_and_the_result_name_a_part_that_only_just_balances(tmp_path):
    """Pushed from both sides with 100.5 and 100.4 N, on a contact without friction."""
    block_on_base(S.simulation_add_contact)
    sides = {round(f["normal"][0]): f["id"] for f in S.get_topology()["faces"] if f["id"].startswith("Block") and abs(f["normal"][0]) > 0.99}
    S.simulation_add_force(sides[-1], force=[100.5, 0, 0])
    S.simulation_add_force(sides[1], force=[-100.4, 0, 0])
    r = S.simulation_run(element_size=5, mesh="voxel")
    S.simulation_report(str(tmp_path / "r"))
    assert "Block-1 (0.1 N)" in r["warning"] and "Block-1 (0.1 N)" in (tmp_path / "r.html").read_text(encoding="utf-8")


def test_convergence_study():
    cantilever()
    E, inertia = S.APP.doc.material["elastic_modulus"], 10 ** 4 / 12
    tip = 100 * 100 ** 3 / (3 * E * inertia)
    c = S.simulation_convergence(element_sizes=[5, 2.5, 5 / 3])
    assert [r["element_size"] for r in c["runs"]] == [5, 2.5, pytest.approx(5 / 3, abs=1e-4)]
    assert c["runs"][0]["elements"] < c["runs"][1]["elements"] < c["runs"][2]["elements"]
    assert c["displacement_converged"] and c["displacement_change_pct"] < 5
    assert c["runs"][-1]["max_displacement"] == pytest.approx(tip, rel=0.03)  # beam theory
    # the built-in end of a cantilever is a singular corner: the peak stress keeps climbing
    assert c["runs"][-1]["max_von_mises"] > c["runs"][0]["max_von_mises"]
    assert S.simulation_probe([[5, 5, 100]])["probes"][0]["displacement_size"] == pytest.approx(tip, rel=0.03)  # the finest run is current
    auto = S.simulation_convergence(refinements=2)
    assert len(auto["runs"]) == 2 and auto["runs"][1]["element_size"] == pytest.approx(auto["runs"][0]["element_size"] * 2 / 3, rel=1e-3)
    with pytest.raises(S.CommandError):
        S.simulation_convergence(element_sizes=[2.5])
    with pytest.raises(S.CommandError):
        S.simulation_convergence(refinements=9)
