"""An assembly whose parts are not right says so: a part with a feature in error or an inserted file that is gone, and a
part that cannot be read at all. Volumes are those of the cubes the parts are made of: the host is 20 mm (8000 mm3) with
an inserted 10 mm cube (1000 mm3) beside it."""
import json

import pytest

from openswx import session as S
from openswx.collab.ids import new_id
from openswx.commands import document
from openswx.core import advanced
from openswx.core.assembly import AssemblyDocument, read_json
from openswx.core.document import DocumentError
from openswx.files import asmmove, asmplan
from openswx.system import recovery

HOST, BOLT = 20 ** 3, 10 ** 3
DOC_A, DOC_B = "a" * 32, "0123456789abcdef" * 2
NAME_REASON = "name must be a string, not int"


def _close_all():
    for name in list(S.APP.documents):
        S.APP.discard(name)


@pytest.fixture(autouse=True)
def nothing_open():
    _close_all()
    yield
    _close_all()


def _cube(name, side):
    S.new_part(name)
    sk = S.create_sketch("Top")["sketch"]
    S.sketch_rectangle(sk, [0, 0], [side, side])
    S.extrude(sk, depth=side)


def _host(folder):
    """bolt.oswprt, and host.oswprt with an Insert Part of it, both saved; the parts stay open."""
    _cube("bolt", 10)
    S.save_part(str(folder / "bolt.oswprt"))
    _cube("host", 20)
    S.insert_part(str(folder / "bolt.oswprt"), position=[100, 0, 0])
    S.save_part(str(folder / "host.oswprt"))


def _assembly(folder, names, assembly="a", positions=None):
    S.new_assembly(assembly)
    for i, n in enumerate(names):
        S.insert_component(str(folder / n), position=(positions or {}).get(i, [0, 200 * i, 0]))
    path = folder / f"{assembly}.oswasm"
    S.save_part(str(path))
    return path


def _open(path):
    """Open `path` as a new run of the program would: a part file read before is not remembered."""
    _close_all()
    advanced._PART_CACHE.clear()
    advanced._LAST.clear()
    return S.call("open_part", {"path": str(path)})


def _said(result, name):
    return next(c for c in result["components"] if c["name"] == name).get("part_warning")


def _take_away(folder):
    (folder / "bolt.oswprt").rename(folder / "away")


def _bring_back(folder):
    (folder / "away").rename(folder / "bolt.oswprt")


def test_a_missing_inserted_file_is_said_until_it_is_back(tmp_path):
    _host(tmp_path)
    path = _assembly(tmp_path, ["host.oswprt"])
    assert _open(path)["volume_mm3"] == pytest.approx(HOST + BOLT, rel=1e-6)
    assert "part_warning" not in S.get_model()["components"][0]
    _take_away(tmp_path)
    got = _open(path)
    assert got["volume_mm3"] == pytest.approx(HOST, rel=1e-6)
    assert "Insert Part1" in _said(got, "host-1")
    assert "host-1" in got["warning"] and "Insert Part1" in got["warning"]
    assert "host-1" in got["volume_warning"]
    mass = S.get_mass_properties()
    assert mass["volume"] == pytest.approx(HOST, rel=1e-6) and "host-1" in mass["warning"]
    assert got["dirty"] is False and S.get_model()["dirty"] is False
    _bring_back(tmp_path)
    S.rebuild()
    got = S.get_model()
    assert got["volume_mm3"] == pytest.approx(HOST + BOLT, rel=1e-6)
    assert _said(got, "host-1") is None and "volume_warning" not in got
    assert "warning" not in S.get_mass_properties()


def test_the_missing_part_file_of_a_component_is_said_too(tmp_path):
    _host(tmp_path)
    _cube("plate", 5)
    S.save_part(str(tmp_path / "plate.oswprt"))
    path = _assembly(tmp_path, ["host.oswprt", "plate.oswprt"])
    _take_away(tmp_path)
    (tmp_path / "plate.oswprt").unlink()
    got = _open(path)
    assert got["missing_files"] == ["plate-1"]
    assert "were not found" in got["warning"] and "host-1: " in got["warning"] and "Insert Part1" in got["warning"]


def test_it_goes_away_when_the_part_is_fixed_in_its_tab_or_the_component_is_suppressed(tmp_path):
    _host(tmp_path)
    path = _assembly(tmp_path, ["host.oswprt"])
    _take_away(tmp_path)
    _open(path)
    S.suppress_component("host-1")
    got = S.get_model()
    assert got["components"] == [] and got["suppressed_components"] == ["host-1"] and "volume_warning" not in got
    S.suppress_component("host-1", False)
    assert "Insert Part1" in _said(S.get_model(), "host-1")
    S.open_component("host-1")
    S.suppress_feature("Insert Part1")
    S.activate_document("a")
    got = S.get_model()
    assert _said(got, "host-1") is None and "volume_warning" not in got
    assert got["volume_mm3"] == pytest.approx(HOST, rel=1e-6)


def test_a_part_inside_a_subassembly_is_named(tmp_path):
    _host(tmp_path)
    _assembly(tmp_path, ["host.oswprt"], "sub")
    path = _assembly(tmp_path, ["sub.oswasm"], "top")
    _take_away(tmp_path)
    got = _open(path)
    said = _said(got, "sub-1")
    assert "host-1" in said and "Insert Part1" in said
    assert "sub-1" in got["warning"] and "sub-1" in S.get_mass_properties()["warning"]


def test_any_feature_in_error_counts(tmp_path):
    _cube("block", 20)
    S.fillet(2, edges=[S.get_topology()["edges"][0]["id"]])
    fillet = S.APP.doc.features[-1]["name"]
    S.save_part(str(tmp_path / "block.oswprt"))
    path = _assembly(tmp_path, ["block.oswprt"])
    data = json.loads((tmp_path / "block.oswprt").read_text(encoding="utf-8"))
    data["features"][-1]["params"]["radius"] = 500  # (larger than the cube: cannot be built)
    (tmp_path / "block.oswprt").write_text(json.dumps(data), encoding="utf-8")
    got = _open(path)
    assert f"{fillet} did not rebuild (" in _said(got, "block-1")
    assert got["volume_mm3"] == pytest.approx(HOST, rel=1e-6)


def test_instances_of_one_part_are_said_once(tmp_path):
    _host(tmp_path)
    path = _assembly(tmp_path, ["host.oswprt", "host.oswprt"])
    _take_away(tmp_path)
    got = _open(path)
    assert got["warning"].count("Insert Part1") == 1
    assert "host-1, host-2" in got["warning"]


def test_an_envelope_says_so_but_is_not_in_the_mass(tmp_path):
    _host(tmp_path)
    _cube("plate", 5)
    S.save_part(str(tmp_path / "plate.oswprt"))
    path = _assembly(tmp_path, ["plate.oswprt", "host.oswprt"])
    data = json.loads(path.read_text(encoding="utf-8"))
    data["components"][1]["envelope"] = True
    path.write_text(json.dumps(data), encoding="utf-8")
    _take_away(tmp_path)
    got = _open(path)
    assert "Insert Part1" in _said(got, "host-1")
    assert "volume_warning" not in got
    mass = S.get_mass_properties()
    assert mass["volume"] == pytest.approx(5 ** 3, rel=1e-6) and "warning" not in mass


def _damage(part, how):
    bad = json.loads(json.dumps(part))
    if how == "name":
        bad["features"] = [{"type": "sketch", "name": 5}]
    else:
        bad["features"][0]["params"] = None
    return bad


REASONS = {"name": NAME_REASON, "params": "params must be an object, not NoneType"}


def _two(folder, name, how, extra=None):
    """An assembly file with two parts only it has: a good "bolt" and a damaged one called `name`."""
    _cube("bolt", 10)
    good = S.APP.doc.to_dict()
    bad = {**_damage(good, how), "name": name}
    comps = [{"name": "bolt-1", "part": good, "link": None, "x": [0] * 6, "fixed": True},
             {"name": f"{name}-2", "part": bad, "link": None, "x": [0, 0, 0, 50, 0, 0], "fixed": False, **(extra or {})}]
    S.new_assembly("two")
    data = {**S.APP.asm.to_dict(), "components": comps}
    path = folder / "two.oswasm"
    path.write_text(json.dumps(data), encoding="utf-8")
    _close_all()
    return path, bad


@pytest.mark.parametrize("how", list(REASONS))
@pytest.mark.parametrize("name", ["bolt", "other"])
def test_a_damaged_part_is_refused_whatever_it_is_called(tmp_path, name, how):
    path, _ = _two(tmp_path, name, how)
    with pytest.raises(S.CommandError) as err:
        S.call("open_part", {"path": str(path)})
    assert f"component '{name}-2'" in str(err.value) and REASONS[how] in str(err.value)
    assert not S.APP.documents


@pytest.mark.parametrize("name", ["bolt", "other"])
def test_a_damaged_part_inside_a_subassembly_is_refused(tmp_path, name):
    path, _ = _two(tmp_path, name, "name")
    _cube("plate", 5)
    S.new_assembly("top")
    S.insert_component("plate")
    top = S.APP.asm.to_dict()
    sub = json.loads(path.read_text(encoding="utf-8"))
    top["components"].append({"name": "two-1", "part": sub, "link": None, "x": [0] * 6, "fixed": False})
    (tmp_path / "top.oswasm").write_text(json.dumps(top), encoding="utf-8")
    _close_all()
    with pytest.raises(S.CommandError) as err:
        S.call("open_part", {"path": str(tmp_path / "top.oswasm")})
    assert "two-1" in str(err.value) and f"{name}-2" in str(err.value) and NAME_REASON in str(err.value)
    S.new_assembly("into")
    with pytest.raises(S.CommandError, match=NAME_REASON):
        S.call("insert_component", {"source": str(path)})
    assert not S.APP.asm.components


def test_a_damaged_part_stops_compare(tmp_path):
    path, _ = _two(tmp_path, "bolt", "name")
    with pytest.raises(S.CommandError, match=NAME_REASON):
        S.call("compare_documents", {"a": str(path), "b": str(path)})


def _recover(monkeypatch, file, unsaved=()):
    entry = {"id": "x", "name": "two", "kind": "assembly", "file": str(file), "path": None, "unsaved": unsaved}
    monkeypatch.setattr(recovery, "recovered", lambda: [entry])
    return S.call("recover_document", {"id": "x"})


@pytest.mark.parametrize("filed", [False, True])
def test_recovery_takes_an_assembly_with_a_damaged_part_and_saving_keeps_it(tmp_path, monkeypatch, filed):
    path, bad = _two(tmp_path, "bolt", "name")
    data = json.loads(path.read_text(encoding="utf-8"))
    if filed:  # (the part has a file of its own, which the recovered copy is not: it is unsaved)
        _cube("bolt", 10)
        S.save_part(str(tmp_path / "bolt.oswprt"))
        data["components"][1]["file"] = "bolt.oswprt"
        _close_all()
    copy = tmp_path / "autosaved.oswasm"
    copy.write_text(json.dumps(data), encoding="utf-8")
    got = _recover(monkeypatch, copy)
    assert "bolt-2" in got["warning"] and NAME_REASON in got["warning"]
    assert NAME_REASON in _said(S.get_model(), "bolt-2") and _said(S.get_model(), "bolt-1") is None
    saved = S.save_part(str(tmp_path / "again.oswasm"))
    assert "bolt-2" in saved["warning"] and "Replace or delete that component" in saved["warning"]
    assert json.loads((tmp_path / "again.oswasm").read_text(encoding="utf-8"))["components"][1]["part"] == bad
    S.delete_component("bolt-2")
    assert "warning" not in S.save_part()
    _open(tmp_path / "again.oswasm")


def _recovered_with_file(tmp_path, monkeypatch, file=None):
    """A recovered assembly with a good bolt-1 (no file), and bolt-2: bolt.oswprt with unsaved changes that cannot be read."""
    path, bad = _two(tmp_path, "bolt", "name")
    _cube("bolt", 10)
    S.save_part(str(tmp_path / "bolt.oswprt"))
    _close_all()
    data = json.loads(path.read_text(encoding="utf-8"))
    data["components"][1]["file"] = file or str(tmp_path / "bolt.oswprt")  # (a whole path, as an autosaved copy has it)
    copy = tmp_path / "autosave" / "1.oswasm"  # (a folder of its own: recovery removes it)
    copy.parent.mkdir()
    copy.write_text(json.dumps(data), encoding="utf-8")
    _recover(monkeypatch, copy, ["bolt-2"])
    return bad


def test_saving_says_when_the_file_of_a_part_will_be_used_instead_of_its_damaged_changes(tmp_path, monkeypatch):
    _recovered_with_file(tmp_path, monkeypatch)
    said = S.save_part(str(tmp_path / "again.oswasm"))["warning"]
    assert "bolt-2" in said and "bolt.oswprt as last saved" in said and "may not open" not in said and str(tmp_path) not in said
    _close_all()
    assert "warning" not in S.open_part(str(tmp_path / "again.oswasm"))
    assert S.get_model()["volume_mm3"] == pytest.approx(2 * 10 ** 3)


@pytest.mark.parametrize("how", ["copy", "damaged file", "no JSON"])
def test_saving_promises_no_file_that_will_not_be_used(tmp_path, monkeypatch, how):
    bad = _recovered_with_file(tmp_path, monkeypatch)
    if how != "copy":
        (tmp_path / "bolt.oswprt").write_text(json.dumps(bad) if how == "damaged file" else "{", encoding="utf-8")
    again = tmp_path / "again.oswasm"
    asm = S.APP.active_doc
    said = (document._copied_there(asm, str(again)) if how == "copy" else S.save_part(str(again)))["warning"]
    assert "bolt-2" in said and "may not open this file again" in said and "as last saved" not in said
    _close_all()
    with pytest.raises(S.CommandError, match="bolt-2"):
        S.open_part(str(again))


def test_saving_does_not_look_for_a_part_file_on_a_share(tmp_path, monkeypatch):
    _recovered_with_file(tmp_path, monkeypatch, r"\\nowhere.invalid\parts\bolt.oswprt")
    monkeypatch.setattr("openswx.core.assembly.read_own", lambda f: pytest.fail(f"looked at {f}"))
    said = " ".join(document._unreadable_said(S.APP.active_doc))
    assert "bolt.oswprt as last saved" in said and "if that can be read" in said and "nowhere" not in said


def test_saving_an_assembly_shown_from_its_stored_picture_reads_no_part(tmp_path, monkeypatch):
    from openswx.core.assembly import AssemblyDocument, Component
    path, _ = _two(tmp_path, "bolt", "name")
    data = json.loads(path.read_text(encoding="utf-8"))
    data["components"] = data["components"][:1]
    path.write_text(json.dumps(data), encoding="utf-8")
    _open(path)
    read = []
    real = Component.doc
    monkeypatch.setattr(Component, "doc", lambda self, *a, **k: read.append(self.name) or real(self, *a, **k))
    S.save_part()
    with_check = len(read)
    read.clear()
    monkeypatch.setattr(AssemblyDocument, "frame_stored", lambda self: True)
    S.save_part()
    assert with_check > len(read)


def _unsuppressed(tmp_path, material=None):
    """An open assembly with a good bolt-1 and bolt-2, whose part cannot be read."""
    path, _ = _two(tmp_path, "bolt", "name")
    data = json.loads(path.read_text(encoding="utf-8"))
    if material:
        _cube("steel", 1)
        S.set_material(material)
        data["components"][0]["part"]["material"] = S.APP.doc.to_dict()["material"]
        _close_all()
    data["configurations"] = {"Default": {"suppressed": ["bolt-2"], "mate_values": {}}}
    path.write_text(json.dumps(data), encoding="utf-8")
    _open(path)
    S.suppress_component("bolt-2", False)


@pytest.mark.parametrize("command, args", [
    ("export_file", {"path": "a.step"}), ("export_file", {"path": "a.stl"}), ("export_edrawing", {"path": "a.html"}),
    ("composer_export", {"path": "c.html"}), ("check_interference", {}), ("clearance_verification", {}),
    ("assembly_bom", {}), ("export_bom", {"path": "b.csv"}),
    ("create_drawing", {"path": "d.svg"}), ("export_drawing", {"path": "d.pdf"}), ("export_handoff_pack", {"folder": "pack"}),
    ("pack_and_go", {"folder": "go"}), ("check_requirements", {})])
def test_what_is_made_from_the_assembly_says_that_a_part_is_wrong(tmp_path, command, args):
    _unsuppressed(tmp_path)
    if command == "composer_export":
        S.composer_add_step("lift", offsets={"bolt-1": [0, 0, 30]})
    args = {k: str(tmp_path / v) if k in ("path", "folder") else v for k, v in args.items()}
    got = S.call(command, args)
    said = got["warning"]
    assert "bolt-2" in said and "could not be read" in said and "bolt-1" not in said


def test_a_study_of_the_assembly_says_so_too(tmp_path):
    _unsuppressed(tmp_path, material="AISI 1020")
    faces = S.get_topology()["faces"]
    low, high = (next(f["id"] for f in faces if f["normal"][1] * s > 0.5) for s in (-1, 1))
    S.simulation_add_fixture(low)
    S.simulation_add_force(high, magnitude=100)
    assert "bolt-2" in S.simulation_run(element_size=5, mesh="voxel")["warning"]
    assert "bolt-2" in S.frequency_run(modes=1, element_size=5, mesh="voxel")["warning"]


def test_the_build_guide_of_an_assembly_says_so_or_refuses(tmp_path):
    _host(tmp_path)
    path = _assembly(tmp_path, ["host.oswprt"])
    _take_away(tmp_path)
    _open(path)
    assert any("host-1" in w and "bolt.oswprt" in w for w in S.build_guide()["warnings"])
    _close_all()
    _unsuppressed(tmp_path)
    with pytest.raises(S.CommandError, match="component 'bolt-2'"):
        S.build_guide()


def test_healthy_assemblies_get_no_warning(tmp_path):
    _cube("bolt", 10)
    S.new_assembly("two")
    S.insert_component("bolt")
    assert "warning" not in S.export_file(str(tmp_path / "a.step"))
    assert "warning" not in S.check_interference()


def test_connection_points_of_the_others_still_work(tmp_path):
    _unsuppressed(tmp_path)
    assert S.call("apply_mate_references", {})["mates"] == []
    assert S.call("magnetic_snap", {"component": "bolt-1"})["snapped"] is False
    S.electrical_connector("J1", "bolt-1")
    with pytest.raises(S.CommandError, match="bolt-2"):
        S.electrical_connector("J2", "bolt-2")


def test_balloons_and_the_bom_leave_the_unreadable_part_unmarked(tmp_path):
    _unsuppressed(tmp_path)
    assert [r["part"] for r in S.assembly_bom()["bom"]] == ["bolt", "bolt (2)"]
    assert [r["description"] for r in S.assembly_bom()["bom"]] == ["", ""]
    from openswx.drawing.drawing import _balloons
    asm = S.APP.asm
    assert len(asm.components) == 2
    svg = _balloons(asm, lambda x, y: (x, y), asm.body)
    assert sum("<circle" in s and 'r="0.6"' in s for s in svg) == 1  # (one leader: to the part that has a shape)


def test_a_repaired_part_open_in_its_tab_is_no_longer_said_to_be_unreadable(tmp_path):
    for name, side in (("bolt", 10), ("nut", 5)):
        _cube(name, side)
        S.save_part(str(tmp_path / f"{name}.oswprt"))
    path = _assembly(tmp_path, ["bolt.oswprt", "nut.oswprt"])
    S.suppress_component("nut-1")
    S.save_part(str(path))
    good = (tmp_path / "nut.oswprt").read_text(encoding="utf-8")
    data = json.loads(path.read_text(encoding="utf-8"))  # (the assembly's copy is damaged, and the file is away)
    data["components"][1]["part"] = _damage(data["components"][1]["part"], "name")
    path.write_text(json.dumps(data), encoding="utf-8")
    (tmp_path / "nut.oswprt").unlink()
    _open(path)
    S.suppress_component("nut-1", False)
    assert "could not be read" in _said(S.get_model(), "nut-1")
    (tmp_path / "nut.oswprt").write_text(good, encoding="utf-8")
    S.call("open_part", {"path": str(tmp_path / "nut.oswprt")})
    S.activate_document("a")
    got = S.get_model()
    assert _said(got, "nut-1") is None and "volume_warning" not in got
    assert got["volume_mm3"] == pytest.approx(10 ** 3 + 5 ** 3, rel=1e-6)


def test_the_warning_names_files_without_their_folders(tmp_path):
    _host(tmp_path)
    path = _assembly(tmp_path, ["host.oswprt"])
    _take_away(tmp_path)
    got = _open(path)
    assert _said(got, "host-1") == "Its part is incomplete: Insert Part1 could not find bolt.oswprt"
    for text in (got["warning"], got["volume_warning"], _said(got, "host-1"), S.export_file(str(tmp_path / "a.step"))["warning"]):
        assert tmp_path.name not in text


def test_moving_to_the_cloud_names_the_damaged_component(tmp_path):
    _unsuppressed(tmp_path)
    asm = S.APP.asm
    top = tmp_path / "two.oswasm"
    with pytest.raises(DocumentError, match=f"component 'bolt-2': .*{NAME_REASON}"):
        asmplan.gather([asmplan.Top(top, top, data=asm.to_dict(), live=asmplan.shown(asm))], roots=[tmp_path], within=None)
    assert not asmmove._lacks(asm.component("bolt-2"), {}, None, {})


def test_every_call_says_why_a_damaged_part_cannot_be_read(tmp_path):
    path, _ = _two(tmp_path, "bolt", "name")
    asm = AssemblyDocument("two")
    asm.load_dict(read_json(path.read_text(encoding="utf-8")))
    for _ in range(3):
        with pytest.raises(DocumentError, match=NAME_REASON):
            asm.component("bolt-2").doc()


def test_unsuppressing_a_damaged_part_keeps_the_assembly_usable_and_the_part_as_it_was(tmp_path):
    path, bad = _two(tmp_path, "bolt", "name")
    data = json.loads(path.read_text(encoding="utf-8"))
    data["configurations"] = {"Default": {"suppressed": ["bolt-2"], "mate_values": {}}}
    path.write_text(json.dumps(data), encoding="utf-8")
    _open(path)
    S.suppress_component("bolt-2", False)
    got = S.get_model()
    assert NAME_REASON in _said(got, "bolt-2") and _said(got, "bolt-1") is None
    assert got["volume_mm3"] == pytest.approx(BOLT, rel=1e-6)
    assert "bolt-2" in S.get_mass_properties()["warning"]
    assert S.get_mesh()["faces"]
    S.rebuild()
    S.save_part(str(path))
    saved = json.loads(path.read_text(encoding="utf-8"))["components"][1]["part"]
    assert saved == bad


@pytest.mark.parametrize("sub", [False, True])
def test_a_damaged_pinned_state_leaves_a_cloud_assembly_usable_and_unchanged(sub):
    _cube("bolt", 10)
    good = S.APP.doc.to_dict()
    bad = _damage(good, "name")
    ref = {"document": DOC_A, "seq": 1}
    comps = [{"id": new_id(), "name": "bolt-1", "ref": {"document": DOC_B, "seq": 1}, "x": [0] * 6, "fixed": True},
             {"id": new_id(), "name": "bolt-2", "ref": ref, "x": [0, 0, 0, 50, 0, 0], "fixed": False}]
    _close_all()
    S.new_assembly("cloud")
    base = {**S.APP.asm.to_dict(cloud=True), "components": comps}
    filled = json.loads(json.dumps(base))
    inner = bad
    if sub:
        inner = {**S.APP.asm.to_dict(cloud=True), "components": [
            {"id": new_id(), "name": "deep-1", "ref": ref, "x": [0] * 6, "fixed": True, "part": bad}]}
    filled["components"][0]["part"], filled["components"][1]["part"] = good, inner
    asm = AssemblyDocument("cloud")
    asm.load_dict(filled, solve=False, cloud=True)
    for _ in range(2):
        got = asm.summary()
        assert NAME_REASON in _said(got, "bolt-2") and _said(got, "bolt-1") is None
        assert got["volume_mm3"] == pytest.approx(BOLT, rel=1e-6)
    assert not sub or "deep-1" in _said(got, "bolt-2")
    assert asm.to_dict(cloud=True)["components"] == base["components"]
    assert asm.component("bolt-2").part == inner
    assert sub or asm.component("bolt-2").doc().body is None  # (a placeholder still gives a part with no body)
    with pytest.raises(DocumentError, match=NAME_REASON):  # (a state that cannot be read cannot be put in)
        asm.insert_state("x", bad, {"document": DOC_A, "seq": 2})
    assert len(asm.components) == 2
