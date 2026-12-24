"""Mates that cannot be met: a refused one changes nothing at all, and solving moves only what a mate holds."""

import copy
import math

import numpy as np
import pytest
from scipy.spatial.transform import Rotation

from openswx import session as S
from openswx.core import assembly as asm_mod
from openswx.system import snapshots

SIZES = {"Plate": (30, 20, 6), "Block": (14, 12, 9)}  # x, z, thickness (y) in mm; a hole along y through (6, -5)


def part(name: str) -> None:
    w, h, d = SIZES[name]
    S.call("new_part", {"name": name})
    sk = S.call("create_sketch", {"plane": "Top"})["sketch"]
    S.call("sketch_rectangle", {"sketch": sk, "corner1": [0, 0], "corner2": [w, h]})
    S.call("extrude", {"sketch": sk, "depth": d})
    hole = S.call("create_sketch", {"plane": "Top"})["sketch"]
    S.call("sketch_circle", {"sketch": hole, "center": [6, 5], "radius": 2})
    S.call("cut_extrude", {"sketch": hole, "end_condition": "ThroughAllBoth"})


@pytest.fixture
def asm():
    """Plate-1 (fixed, at the origin), Block-1, Block-2, Plate-2, and Block-3, which never gets a mate."""
    for name in SIZES:
        if name not in S.APP.documents:
            part(name)
    S.call("new_assembly", {"name": "Refusal"})
    for source, at in (("Plate", [0, 0, 0]), ("Block", [60, 0, 0]), ("Block", [120, 0, 0]), ("Plate", [180, 0, 0])):
        S.call("insert_component", {"source": source, "position": at})
    S.call("insert_component", {"source": "Block", "position": [240, 7, -3], "rotation_deg": [10, 20, 30]})
    return S.APP.asm


def face(asm, component: str, normal=None) -> str:
    """The id of a component's planar face with this normal in its part's coordinates; none: of its hole."""
    for f in asm.topology()["faces"]:
        if f["id"].startswith(component + "/"):
            ref = asm.face_ref_for(f["id"])
            _c, kind, _p, n, _r = asm._local_entity(ref)
            if kind == "axis" if normal is None else kind == "plane" and np.allclose(n, normal, atol=1e-6):
                return f["id"]
    raise AssertionError(f"no face {normal} on {component}")


def mate(asm, kind: str, a: tuple, b: tuple, **more) -> str:
    return S.call("add_mate", {"type": kind, "entity1": face(asm, *a), "entity2": face(asm, *b), **more})["mate"]


def contradict(asm, value: float = 5.0) -> None:
    """Block-1 on Plate-1's side and, kept as in a file that came so, `value` mm off that same side."""
    mate(asm, "coincident", ("Plate-1", (1, 0, 0)), ("Block-1", (-1, 0, 0)))
    asm.mates.append({**copy.deepcopy(asm.mates[-1]), "id": "kept", "name": "Kept", "type": "distance", "value": value})


def poses(asm) -> dict:
    return {c.name: c.x.tolist() for c in asm._all_components()}


def everything(asm) -> dict:
    return copy.deepcopy({"document": asm.to_dict(), "status": asm.status, "dirty": asm.dirty,
                          "working": [c.name for c in asm.components], "mates": asm.mates,
                          "undo": [snapshots.unpack(s) for s in asm._undo], "redo": [snapshots.unpack(s) for s in asm._redo]})


def busy(asm) -> None:
    """Mates of every sort of memory: a screw more than a turn on, a configuration's own value, something to redo."""
    mate(asm, "coincident", ("Plate-1", (1, 0, 0)), ("Block-1", (-1, 0, 0)))
    mate(asm, "screw", ("Plate-2",), ("Block-2",), value=4)
    # a turn and a quarter on, so 5 mm along the 4 mm pitch, from where the mate was made (placed there: turning it with
    # rotate_component takes seconds)
    screw, plate, block = asm.mates[-1], asm.component("Plate-2"), asm.component("Block-2")
    turned, axis = Rotation.from_rotvec([0, math.pi / 2, 0]), asm._local_entity(asm.mates[-1]["a"])[3]
    plate.x = np.array([0.0, 0, 0, 180, 0, 0])
    block.x = np.array([0, math.pi / 2, 0, *(np.array([186.0, 5, -5]) - turned.apply([6, 0, -5]))])
    screw["unwrap"] = {"a": 0.0, "b": 2.5 * math.pi * axis[1]}
    placed = block.x.copy()
    assert not asm.solve()["failing"]
    np.testing.assert_allclose(block.x, placed, atol=1e-6)
    assert abs(screw["unwrap"]["b"]) == pytest.approx(2.5 * math.pi)
    S.call("save_alternate_position", {"name": "Then"})
    S.call("add_configuration", {"name": "Other"})
    S.call("move_component", {"name": "Block-3", "position": [250, 1, 2]})
    S.call("undo")
    assert asm._redo


# --- a refusal changes nothing

def test_a_refused_mate_leaves_everything_as_it_was(asm):
    busy(asm)
    before, objects = everything(asm), [id(c) for c in asm.components]
    with pytest.raises(S.CommandError, match="cannot be satisfied"):
        mate(asm, "distance", ("Plate-1", (1, 0, 0)), ("Block-1", (-1, 0, 0)), value=5)
    assert everything(asm) == before
    assert [id(c) for c in asm.components] == objects  # (put back, not loaded and solved again)
    S.call("redo")
    assert poses(asm)["Block-3"][3:] == [250, 1, 2]


@pytest.mark.parametrize("kind, more", [("limit_distance", {"value": 5, "value2": 8}), ("angle", {"value": 40}),
                                        ("perpendicular", {}), ("concentric", {})])
def test_refusals_of_other_mates(asm, kind, more):
    """Block-1 lies flat against Plate-1's side: not 5 to 8 mm off it, nor at an angle to it."""
    busy(asm)
    before = everything(asm)
    with pytest.raises(S.CommandError):
        mate(asm, kind, ("Plate-1", (1, 0, 0)), ("Block-1", (-1, 0, 0)), **more)
    assert everything(asm) == before


def test_a_refused_redefinition_leaves_everything_as_it_was(asm):
    busy(asm)
    mate(asm, "coincident", ("Plate-1", (0, 1, 0)), ("Block-1", (0, 1, 0)), aligned=True)
    name = mate(asm, "coincident", ("Plate-1", (0, 0, 1)), ("Block-1", (0, 0, 1)), aligned=True)
    before = everything(asm)
    with pytest.raises(S.CommandError, match="cannot be satisfied"):
        S.call("redefine_mate", {"name": name, "type": "distance", "entity1": face(asm, "Plate-1", (1, 0, 0)),
                                 "entity2": face(asm, "Block-1", (-1, 0, 0)), "value": 5})
    assert everything(asm) == before


@pytest.mark.parametrize("command, args", [
    ("edit_mate", {"name": "Coincident1", "aligned": True}), ("delete_mate", {"name": "Coincident1"}),
    ("move_component", {"name": "Block-2", "position": [1, 2, 3], "rotation_deg": [5, 6, 7]}),
    ("rotate_component", {"name": "Block-2", "axis": [0, 1, 0], "angle_deg": 90}),
    ("fix_component", {"name": "Plate-2"}), ("replace_component", {"name": "Block-2", "source": "Plate"}),
    ("delete_component", {"name": "Block-2"}), ("insert_component", {"source": "Block"}),
    ("add_configuration", {"name": "Third"}), ("activate_configuration", {"name": "Default"}),
    ("delete_configuration", {"name": "Other"}), ("suppress_component", {"name": "Block-1"}),
    ("component_pattern", {"components": ["Block-3"], "kind": "linear", "count": 3}),
    ("mirror_component", {"components": ["Block-3"]}), ("show_alternate_position", {"name": "Then"})])
def test_a_command_the_solver_stops_leaves_everything_as_it_was(asm, monkeypatch, command, args):
    busy(asm)
    before = everything(asm)

    def stops(self, X, *args):  # (everything has moved, turned and been counted by now)
        assert len(self._undo) > len(before["undo"])
        self.components[1].x = self.components[1].x + 0.5
        raise asm_mod.DocumentError("no")
    monkeypatch.setattr(asm_mod.AssemblyDocument, "_mate_status", stops)
    monkeypatch.setattr(asm_mod.AssemblyDocument, "load_dict", None)  # (nothing is loaded and solved again)
    with pytest.raises(S.CommandError, match="no"):
        S.call(command, args)
    assert everything(asm) == before


def test_a_motion_study_leaves_the_turns_as_they_were(asm):
    busy(asm)
    name = mate(asm, "distance", ("Plate-1", (0, 1, 0)), ("Plate-2", (0, -1, 0)), value=5)
    before = everything(asm)
    frames = asm.motion(name, 5, 9, 3)
    assert [f["poses"]["Plate-2"][4] for f in frames] == pytest.approx([6 + 5, 6 + 7, 6 + 9], abs=1e-6)
    assert everything(asm) == before


# --- solving moves only what a mate holds

def test_a_kept_contradiction_moves_no_other_component(asm):
    mate(asm, "parallel", ("Block-2", (0, 1, 0)), ("Plate-2", (0, 1, 0)))
    contradict(asm)
    before = poses(asm)
    status = asm.solve()
    after = poses(asm)
    assert after["Block-3"] == before["Block-3"]
    for name in ("Block-2", "Plate-2"):  # (their own mate was met already)
        np.testing.assert_allclose(after[name], before[name], atol=1e-6)
    assert status["failing"] == ["Coincident1", "Kept"] and status["state"] == "over_defined"
    assert status["dof"]["Block-3"] == 6
    # least squares between 0 and 5 mm off the 30 mm plate: 2.5
    assert after["Block-1"][3] == pytest.approx(30 + 2.5, abs=1e-6)


def test_solving_a_contradiction_again_moves_nothing(asm):
    contradict(asm)
    asm.solve()
    before = poses(asm)
    for _ in range(3):
        assert asm.solve()["failing"] == ["Coincident1", "Kept"]
        assert poses(asm) == before


def test_a_contradiction_between_fixed_components_moves_nothing(asm):
    S.call("fix_component", {"name": "Block-1"})
    ref = {k: asm.face_ref_for(face(asm, c, n)) for k, c, n in (("a", "Plate-1", (1, 0, 0)), ("b", "Block-1", (-1, 0, 0)))}
    asm.mates.append({"id": "m", "name": "Never", "type": "coincident", "value": None, "aligned": False, **ref})
    before = poses(asm)
    assert asm.solve()["failing"] == ["Never"]
    assert poses(asm) == before


def test_a_group_that_can_be_met_is_met_beside_one_that_cannot(asm):
    contradict(asm)
    mate(asm, "distance", ("Plate-1", (0, 0, 1)), ("Block-2", (0, 0, -1)), value=11)
    p, q = (asm._local_entity(asm.face_ref_for(face(asm, c, n))) for c, n in (("Plate-1", (0, 0, 1)), ("Block-2", (0, 0, -1))))
    assert q[0].to_world(q[2])[2] - p[0].to_world(p[2])[2] == pytest.approx(11, abs=1e-6)
    assert asm.status["failing"] == ["Coincident1", "Kept"]


def test_a_contradictory_file_opens_with_its_mates_failing(asm, tmp_path):
    contradict(asm)
    before = poses(asm)
    path = str(tmp_path / "Kept.oswasm")
    S.call("save_part", {"path": path})
    S.call("close_document", {"name": S.APP.active})
    S.call("open_part", {"path": path})
    assert S.APP.asm.status["failing"] == ["Coincident1", "Kept"]
    for name in ("Plate-1", "Block-2", "Plate-2", "Block-3"):
        assert poses(S.APP.asm)[name] == before[name]


def test_evaluating_moves_nothing(asm):
    busy(asm)
    contradict(asm)
    before = everything(asm)
    assert asm.evaluate()["failing"] == ["Kept"]  # (Block-1 is on the side, not 5 mm off it)
    after = everything(asm)
    assert after["document"] == before["document"] and after["mates"] == before["mates"]


@pytest.mark.parametrize("locked", [False, True])
def test_a_retry_turns_only_the_group_that_fails(asm, locked):
    """Faces that look the same way start where no small step helps: the solver turns the component over and tries
    again. One without that mate stays, and so does one mated to it (locked)."""
    if locked:
        S.call("add_mate", {"type": "lock", "entity1": "Block-3", "entity2": "Block-2"})
    before = poses(asm)
    mate(asm, "coincident", ("Plate-1", (1, 0, 0)), ("Block-1", (1, 0, 0)))
    assert not asm.status["failing"]
    b = asm.component("Block-1")
    np.testing.assert_allclose(b.dir_to_world([1, 0, 0]), [-1, 0, 0], atol=1e-6)  # turned to face the plate
    assert b.to_world([14, 0, 0])[0] == pytest.approx(30, abs=1e-6)
    for name in ("Block-2", "Block-3", "Plate-2"):
        np.testing.assert_allclose(poses(asm)[name], before[name], atol=asm_mod.MET if locked else 0)


def test_a_turn_that_meets_nothing_is_not_kept(asm):
    """Two gaps for one pair of faces: turned over or not, 2.5 mm is missing on each side."""
    contradict(asm)
    S.call("move_component", {"name": "Block-1", "position": [32.5, 0, 0], "rotation_deg": [0, 0, 0]})
    np.testing.assert_allclose(asm.component("Block-1").x, [0, 0, 0, 32.5, 0, 0], atol=1e-6)


# --- what the solver leaves alone can still be moved

def test_a_component_without_mates_is_dragged_turned_and_followed(asm):
    contradict(asm)
    S.call("move_component", {"name": "Block-3", "position": [100, 50, 25], "rotation_deg": [0, 0, 90]})
    np.testing.assert_allclose(asm.component("Block-3").x, [0, 0, math.pi / 2, 100, 50, 25], atol=1e-9)
    S.call("rotate_component", {"name": "Block-3", "axis": [0, 0, 1], "angle_deg": -60})
    c = asm.component("Block-3")
    np.testing.assert_allclose(c.matrix()[0], Rotation.from_euler("z", 30, degrees=True).as_matrix(), atol=1e-6)
    np.testing.assert_allclose(c.x[3:], [100, 50, 25], atol=1e-6)
    S.call("component_pattern", {"components": ["Block-3"], "kind": "linear", "count": 3, "spacing": 40, "direction": [0, 1, 0]})
    S.call("move_component", {"name": "Block-3", "position": [0, 0, 80]})
    assert [asm.component(n).x[3:].tolist() for n in ("Block-4", "Block-5")] == [[0, 40, 80], [0, 80, 80]]
