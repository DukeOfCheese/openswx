"""Tests: the assembly model for cloud assemblies - ids, the cloud form, mate names from the next free number,
loading without solving, shared state documents and the active alternate position."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from core_helpers import S, _cyl_part
from openswx.core.assembly import AssemblyDocument, plane_ref, valid_ref
from openswx.core.document import DocumentError, PartDocument

NATIVE = Path(__file__).parent / "data" / "native"
DOC_A, DOC_B = "a" * 32, "0123456789abcdef" * 2


def _box(name, size):
    S.new_part(name)
    sk = S.create_sketch("Front")["sketch"]
    S.sketch_rectangle(sk, [0, 0], [size, size])
    S.extrude(sk, depth=size)


def _pair(mate=True):
    """Cube-1 (fixed) and Slider-1 at x = 50, with Front planes coincident (aligned) when `mate`."""
    _box("Cube", 10)
    _box("Slider", 5)
    S.new_assembly("Line")
    S.insert_component("Cube")
    S.insert_component("Slider", position=[50, 0, 0])
    asm = S.APP.asm
    if mate:
        asm.add_mate("coincident", {"component": "Cube-1", "plane": plane_ref("Front")},
                     {"component": "Slider-1", "plane": plane_ref("Front")}, aligned=True)
    return asm


def _plane(comp, name):
    return {"component": comp, "plane": plane_ref(name)}


def _all_ids(asm):
    d = asm.to_dict()
    return ([c["id"] for c in d["components"]], [m["id"] for m in d["mates"]], [f["id"] for f in d["features"]])


def test_ids_are_made_once_and_kept():
    asm = _pair()
    S.component_pattern(["Slider-1"], "linear", count=3, spacing=20, direction=[0, 1, 0])
    comps, mates, feats = _all_ids(asm)
    every = comps + mates + feats
    assert len(comps) == 4 and len(mates) == 1 and len(feats) == 1
    assert all(isinstance(i, str) and i for i in every) and len(set(every)) == len(every)
    assert [c.id for c in asm.components] == comps
    again = AssemblyDocument("Again")
    again.load_dict(asm.to_dict())
    assert _all_ids(again) == (comps, mates, feats)
    S.undo()  # (undo reloads from a snapshot: the ids come back)
    assert _all_ids(S.APP.asm) == (comps[:2], mates, [])
    old = AssemblyDocument("v1")
    old.load_dict(json.loads((NATIVE / "v1_pair.oswasm").read_text(encoding="utf-8")))
    ids = [c.id for c in old.components]
    assert all(isinstance(i, str) and i for i in ids) and len(set(ids)) == len(ids)
    assert [c["id"] for c in old.to_dict()["components"]] == ids


def test_cloud_form_has_refs_and_no_part_copies():
    asm = _pair()
    S.component_pattern(["Slider-1"], "linear", count=3, spacing=20, direction=[0, 1, 0])
    asm.component("Cube-1").ref = {"document": DOC_A, "seq": 3}
    asm.component("Slider-1").ref = {"document": DOC_B, "seq": 1, "version": "v2"}
    file_form, cloud = asm.to_dict(), asm.to_dict(cloud=True)
    for cd in cloud["components"]:
        want = {"id", "name", "ref", "x", "fixed"} | ({"derived"} if cd["name"] in ("Slider-2", "Slider-3") else set())
        assert set(cd) == want, cd["name"]
    by = {cd["name"]: cd for cd in cloud["components"]}
    assert by["Cube-1"]["ref"] == {"document": DOC_A, "seq": 3}
    for n in ("Slider-1", "Slider-2", "Slider-3"):  # (instances carry their seed's ref)
        assert by[n]["ref"] == {"document": DOC_B, "seq": 1, "version": "v2"}
    assert cloud["mates"] == file_form["mates"] and cloud["features"] == file_form["features"]
    # the file form keeps what it wrote before, and the ref
    fc = {cd["name"]: cd for cd in file_form["components"]}
    assert {"name", "part", "link", "x", "fixed", "id", "ref"} <= set(fc["Cube-1"])
    assert fc["Slider-2"]["ref"] == {"document": DOC_B, "seq": 1, "version": "v2"}
    asm.component("Cube-1").ref = None  # (a component with no pin: no ref in either form)
    assert "ref" not in asm.to_dict(cloud=True)["components"][0] and "ref" not in asm.to_dict()["components"][0]


def test_mate_names_take_the_next_free_number():
    asm = _pair(mate=False)
    assert asm._mate_name("Coincident") == "Coincident1"
    for p in ("Front", "Right", "Top"):
        asm.add_mate("coincident", _plane("Cube-1", p), _plane("Slider-1", p), aligned=True)
    assert [m["name"] for m in asm.mates] == ["Coincident1", "Coincident2", "Coincident3"]
    asm.delete_mate("Coincident2")
    assert asm._mate_name("Coincident") == "Coincident4"
    assert asm._mate_name("Distance") == "Distance1"
    m = asm.add_mate("coincident", _plane("Cube-1", "Right"), _plane("Slider-1", "Right"), aligned=True)
    assert m["name"] == "Coincident4" and asm.mate_counter == 4
    names = [m["name"] for m in asm.mates]
    with pytest.raises(Exception, match="over-defined"):
        asm.add_mate("distance", _plane("Cube-1", "Right"), _plane("Slider-1", "Right"), value=5, aligned=True)
    assert [m["name"] for m in asm.mates] == names and asm.mate_counter == 4
    asm.suppress_component("Slider-1")  # (parked mates count too)
    assert not asm.mates and asm._mate_name("Coincident") == "Coincident5"


def test_loading_without_solving_keeps_positions_as_given():
    asm = _pair()
    d = asm.to_dict()
    d["components"][1]["x"] = [0.1, 0.0, 0.0, 50.0, 3.0, 7.0]  # (off the Front plane: breaks Coincident1)
    given = [cd["x"] for cd in d["components"]]
    b = AssemblyDocument("B")
    b.load_dict(d, solve=False)
    assert [c.x.tolist() for c in b.components] == given
    assert b.status["failing"] == ["Coincident1"]
    assert b.evaluate()["failing"] == ["Coincident1"]
    assert [c.x.tolist() for c in b.components] == given
    assert [cd["x"] for cd in b.to_dict(cloud=True)["components"]] == given
    b.load_dict(d)  # (solving: the slider goes back onto the plane)
    assert b.status["failing"] == [] and b.component("Slider-1").x[5] == pytest.approx(0, abs=1e-6)


def test_evaluate_moves_nothing():
    _cyl_part("Nut", 5, 10, box=15)
    _cyl_part("Bolt", 5, 40)
    S.new_assembly("ScrewAsm")
    S.insert_component("Nut")
    S.insert_component("Bolt", position=[3, 5, 2])
    cyl = lambda c: [f["id"] for f in S.get_topology()["faces"] if f["id"].startswith(c) and f["type"] == "cylinder"][0]  # noqa: E731
    S.add_mate("screw", cyl("Nut"), cyl("Bolt"), value=2.0)
    for _ in range(3):
        S.rotate_component("Bolt-1", [0, 0, 1], 120)
    asm = S.APP.asm
    st = asm.solve()
    xs = [c.x.copy() for c in asm.components]
    unwrap = json.dumps([m.get("unwrap") for m in asm.mates])
    assert asm.mates[0].get("unwrap")
    ev = asm.evaluate()
    assert ev["failing"] == st["failing"] and ev["state"] == st["state"] and ev["dof"] == st["dof"]
    assert all((c.x == x).all() for c, x in zip(asm.components, xs))
    assert json.dumps([m.get("unwrap") for m in asm.mates]) == unwrap
    assert not any("_pending" in m for m in asm.mates)


def _many():
    """5 components of PA on one state, 2 of PB on another, each face-mated (parallel) to PA-1: the file form."""
    _box("PA", 10)
    _box("PB", 4)
    S.new_assembly("Many")
    for i in range(5):
        S.insert_component("PA", position=[20.0 * i, 0, 0])
    for i in range(2):
        S.insert_component("PB", position=[0, 30.0 * (i + 1), 0])
    top = lambda c: next(f["id"] for f in S.get_topology()["faces"] if f["id"].startswith(c + "/") and f["normal"][2] > 0.99)  # noqa: E731
    for n in ["PA-2", "PA-3", "PA-4", "PA-5", "PB-1", "PB-2"]:
        S.add_mate("parallel", top("PA-1"), top(n))
    d = S.APP.asm.to_dict()
    for cd in d["components"]:
        cd["link"] = None
        cd["ref"] = {"document": DOC_A, "seq": 3} if cd["name"].startswith("PA") else {"document": DOC_B, "seq": 1}
    return d


@pytest.mark.parametrize("solve", [True, False])
def test_instances_of_one_state_share_one_document(monkeypatch, solve):
    d = _many()
    calls = []
    real = PartDocument.load_dict
    monkeypatch.setattr(PartDocument, "load_dict", lambda self, *a, **k: (calls.append(self.name), real(self, *a, **k))[1])
    asm = AssemblyDocument("Many")
    asm.load_dict(d, solve=solve)  # (the mates load documents: shared before they do)
    assert len(asm.mates) == 6 and asm.status["failing"] == []
    assert len(calls) == 2
    assert asm.body is not None and len(asm.body.solids()) == 7
    assert len({id(c._doc) for c in asm.components}) == 2 and len(calls) == 2
    asm.share_state_docs()  # (again, as after a remote change: nothing loads)
    assert len({id(c._doc) for c in asm.components}) == 2 and len(calls) == 2


@pytest.mark.parametrize("loaded", [True, False])
def test_a_changed_part_is_not_shared(loaded):
    d = _many()
    asm = AssemblyDocument("Many")
    asm.load_dict({**d, "mates": []}, solve=False)
    if loaded:
        asm.body  # noqa: B018
    pb = asm.component("PB-1").part
    asm.replace_component("PA-1", pb, None)  # (the lead of PA's state takes another part)
    vol = lambda c: c.doc().body.volume  # noqa: E731
    assert vol(asm.component("PA-1")) == pytest.approx(4 ** 3)
    for n in ("PA-2", "PA-3", "PA-4", "PA-5"):  # (the others keep their own part, still one document)
        assert vol(asm.component(n)) == pytest.approx(10 ** 3)
    assert len({id(asm.component(n)._doc) for n in ("PA-2", "PA-3", "PA-4", "PA-5")}) == 1


@pytest.mark.parametrize("junk", ["junk", [1, 2], [1, 2, 3, 4, 5, "6"], None, [0, 0, 0, 0, 0, True]])
def test_unshowable_positions_are_written_back_unchanged(junk):
    asm = _pair()
    d = asm.to_dict()
    d["components"][1]["x"] = junk
    b = AssemblyDocument("B")
    b.load_dict(d)
    s = b.component("Slider-1")
    assert s.x.tolist() == [0.0] * 6
    assert "Coincident1" in b.status["failing"]
    assert b.to_dict(cloud=True)["components"][1]["x"] == junk
    assert b.to_dict()["components"][1]["x"] == junk
    b.load_dict(d, solve=False)
    assert b.evaluate()["failing"] == ["Coincident1"] and b.to_dict(cloud=True)["components"][1]["x"] == junk
    b.move("Slider-1", position=[50, 0, 0])  # (a local command places it: its own value from then on)
    assert b.to_dict(cloud=True)["components"][1]["x"][3:] == pytest.approx([50, 0, 0], abs=1e-6)
    assert "x" not in b.component("Slider-1").raw and b.status["failing"] == []


@pytest.mark.parametrize("bad", ["a" * 32, {"document": "A" * 32, "seq": 1}, {"document": "a" * 31, "seq": 1},
                                 {"document": DOC_A, "seq": True}, {"document": DOC_A, "seq": -1},
                                 {"document": DOC_A, "seq": 2 ** 53}, {"document": DOC_A, "seq": 1.0},
                                 {"document": DOC_A, "seq": 1, "version": ""}, {"document": DOC_A, "seq": 1, "version": "a\0"},
                                 {"document": DOC_A, "seq": 1, "version": "v" * 201}, {"document": DOC_A, "seq": 1, "x": 1},
                                 {"seq": 1}, []])
def test_a_malformed_ref_is_written_back_and_never_used(bad):
    asm = _pair()
    d = asm.to_dict()
    d["components"][1]["ref"] = bad
    b = AssemblyDocument("B")
    b.load_dict(d, solve=False)
    s = b.component("Slider-1")
    assert s.ref is None and s.state_key is None and s.raw == {"ref": bad}
    assert b.to_dict(cloud=True)["components"][1]["ref"] == bad and b.to_dict()["components"][1]["ref"] == bad
    assert valid_ref({"document": DOC_A, "seq": 2 ** 53 - 1, "version": "v" * 200}) and not valid_ref(bad)


@pytest.mark.parametrize("change", [{"derived": "x"}, {"derived": [1]}, {"name": None}, {"name": ""}, {"name": 3}, "drop name"])
def test_a_component_without_a_name_or_with_a_bad_derived_is_refused(change):
    asm = _pair()
    d = asm.to_dict()
    if change == "drop name":
        del d["components"][1]["name"]
    else:
        d["components"][1] |= change
    for solve in (True, False):
        with pytest.raises(DocumentError):
            AssemblyDocument("B").load_dict(d, solve=solve)


def test_unknown_component_fields_and_markers():
    asm = _pair()
    d = asm.to_dict()
    d["components"][1] |= {"future": {"a": 1}, "~placeholder": "no_access", "~deleted": True}
    b = AssemblyDocument("B")
    b.load_dict(d, solve=False)
    s = b.component("Slider-1")
    assert s.placeholder == "no_access" and s.deleted is True and s.raw == {"future": {"a": 1}}
    assert b.component("Cube-1").placeholder is None and b.component("Cube-1").deleted is False
    for form in (b.to_dict(), b.to_dict(cloud=True)):
        cd = form["components"][1]
        assert cd["future"] == {"a": 1} and "~placeholder" not in cd and "~deleted" not in cd


def test_an_active_alternate_position_shows_poses_without_moving():
    asm = _pair(mate=False)
    S.save_alternate_position("Out")
    S.move_component("Slider-1", position=[50, 0, 0])
    asm.alternate_positions["Out"]["Slider-1"] = [0, 0, 0, 0, 40, 0]
    xs = [c.x.tolist() for c in asm.components]
    cloud = asm.to_dict(cloud=True)["components"]

    def poses():
        return {c["name"]: c["pose"] for c in asm.summary()["components"]}

    def slider_min_y():
        return next(s for c, s in asm.world_shapes() if c.name == "Slider-1").bounding_box().min.Y

    before = poses()
    asm.active_alternate_position = "Out"
    assert poses()["Slider-1"] == [0, 0, 0, 0, 40, 0] and poses()["Cube-1"] == before["Cube-1"]
    assert slider_min_y() == pytest.approx(40)
    assert [c.x.tolist() for c in asm.components] == xs and asm.to_dict(cloud=True)["components"] == cloud
    assert asm.to_dict()["active_alternate_position"] == "Out"
    asm.active_alternate_position = None
    assert poses() == before and slider_min_y() == pytest.approx(0)
    assert "active_alternate_position" not in asm.to_dict()

    # the command: a cloud assembly sets the view; name=None clears it
    asm._collab = SimpleNamespace(closed=False, view_only=lambda: None)
    S.show_alternate_position("Out")
    assert asm.active_alternate_position == "Out" and [c.x.tolist() for c in asm.components] == xs
    S.show_alternate_position(None)
    assert asm.active_alternate_position is None and poses() == before
    with pytest.raises(Exception, match="no alternate position"):
        S.show_alternate_position("Nowhere")
    asm._collab = None  # (a local assembly: the components move, nothing is left active)
    asm.active_alternate_position = "Out"
    S.show_alternate_position("Out")
    assert asm.active_alternate_position is None and asm.component("Slider-1").x.tolist() == [0, 0, 0, 0, 40, 0]


def test_a_mirror_instance_follows_the_active_alternate_position():
    asm = _pair(mate=False)
    S.mirror_components(["Slider-1"], plane="Right")  # (Slider-2: x in [-55, -50])
    asm.alternate_positions = {"Out": {"Slider-1": [0, 0, 0, 50, 40, 0]}}

    def mirror_min_y():
        return next(s for c, s in asm.world_shapes() if c.name == "Slider-2").bounding_box().min.Y
    assert mirror_min_y() == pytest.approx(0)
    asm.active_alternate_position = "Out"
    assert mirror_min_y() == pytest.approx(40)
    assert asm.evaluate()["failing"] == [] and asm.component("Slider-1").x.tolist() == [0, 0, 0, 50, 0, 0]
