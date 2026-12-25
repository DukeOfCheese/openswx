"""Hole Series drills the parts themselves: the holes are in the parts' files once the assembly is saved, all parts are
drilled or none, and one Undo in the assembly takes the holes out of all of them or says why it does not."""
import json
import os
from math import pi

import pytest

from core_helpers import S
from test_keep_open_work import _cube, _file, _missing, _rig, _stored, rig, ui  # noqa: F401  (rig is a fixture)

# The rig: two 10 mm blocks of one part and a 5 mm peg, 100 mm apart along X. The line runs along X through all three.
LINE = {"position": [0, 2.5, -2.5], "direction": [1, 0, 0]}
BLOCK, PEG = 10 ** 3 - pi * 1 ** 2 * 10, 5 ** 3 - pi * 0.5 ** 2 * 5  # (2 mm holes in the block, 1 mm in the peg)


def _drill(**more):
    return ui("hole_series", **LINE, **{"diameters": [2, 2, 1], **more})


def _volumes() -> dict:
    return {c.name: c.doc(S.APP.documents).body.volume for c in S.APP.asm.components}


def _is(volumes, block, peg):
    assert volumes == pytest.approx({"Block-1": block, "Block-2": block, "Peg-1": peg}, rel=1e-6)


def _reopened(path) -> dict:
    S.APP.documents.clear()
    ui("open_part", path=str(path))
    return _volumes()


def _part(path) -> float:
    S.APP.documents.clear()
    ui("open_part", path=str(path))
    return S.APP.doc.body.volume


def _refused(match, **more):
    """Hole Series fails and leaves everything as it was."""
    docs, active, said = dict(S.APP.documents), S.APP.active, {n: json.dumps(d.to_dict()) for n, d in S.APP.documents.items()}
    steps = {n: (list(d._undo), list(d._redo), d.dirty) for n, d in docs.items()}
    with pytest.raises(S.CommandError, match=match):
        S.call("hole_series", {**LINE, "diameters": [2, 2, 1], **more}, more.pop("origin", "ui"))
    assert list(S.APP.documents) == list(docs) and all(S.APP.documents[n] is d for n, d in docs.items())
    assert S.APP.active == active and {n: json.dumps(d.to_dict()) for n, d in docs.items()} == said
    assert {n: (d._undo, d._redo, d.dirty) for n, d in docs.items()} == steps


def test_the_holes_are_in_the_parts_files(rig):  # noqa: F811
    ui("open_part", path=str(rig))
    r = _drill()
    assert [(h["component"], h["part"], h["diameter"]) for h in r["holes"]] == \
        [("Block-1", "Block", 2), ("Block-2", "Block", 2), ("Peg-1", "Peg", 1)]
    assert r["parts"] == ["Block", "Peg"] and "warning" not in r
    assert S.APP.active == "Rig" and {"Block", "Peg"} <= set(S.APP.documents)
    _is(_volumes(), BLOCK, PEG)
    parts = rig.parent / "parts"
    assert {os.path.basename(p) for p in ui("save_part")["parts"]} == {"Block.oswprt", "Peg.oswprt"}
    assert [c["file"] for c in _stored(rig)] == ["parts/Block.oswprt", "parts/Block.oswprt", "parts/Peg.oswprt"]
    _is(_reopened(rig), BLOCK, PEG)
    assert _part(parts / "Block.oswprt") == pytest.approx(BLOCK, rel=1e-6)
    assert _part(parts / "Peg.oswprt") == pytest.approx(PEG, rel=1e-6)


def test_two_components_of_one_part_each_leave_their_hole_in_it(rig):  # noqa: F811
    ui("open_part", path=str(rig))
    ui("move_component", name="Block-2", position=[100, 0, 4])  # (the line passes 4 mm further along the block's Z)
    _drill(components=["Block-1", "Block-2"], diameters=[2])
    ui("save_part")
    _is(_reopened(rig), 10 ** 3 - 2 * pi * 1 ** 2 * 10, 5 ** 3)


def test_a_part_whose_file_is_missing_is_drilled_as_a_copy(rig):  # noqa: F811
    _missing(rig)
    ui("open_part", path=str(rig))
    said = _drill()["warning"]
    assert said.count("Block.oswprt was not opened") == 1 and "new file" in said
    assert str(rig.parent / "Block.oswprt") in ui("save_part")["warning"]
    _is(_reopened(rig), BLOCK, PEG)
    assert [c["file"] for c in _stored(rig)] == ["Block.oswprt", "Block.oswprt", "parts/Peg.oswprt"]


def test_a_part_only_the_assembly_has(tmp_path):
    ui("new_assembly", name="Rig")
    ui("route_pipe", points=[[0, 0, 0], [0, 0, 40]], outer_diameter=20, wall_thickness=2)
    path = tmp_path / "Rig.oswasm"
    ui("save_part", path=str(path))
    S.APP.documents.clear()
    ui("open_part", path=str(path))
    whole = S.APP.asm.body.volume
    assert whole == pytest.approx(pi * (10 ** 2 - 8 ** 2) * 40, rel=1e-6)
    ui("hole_series", position=[0, 0, 20], direction=[1, 0, 0], diameters=[3])
    drilled = S.APP.asm.body.volume
    assert 2 * pi * 1.5 ** 2 * 2 < whole - drilled < 1.05 * 2 * pi * 1.5 ** 2 * 2  # (two round walls 2 mm thick)
    ui("save_part")
    S.APP.documents.clear()
    ui("open_part", path=str(path))
    assert S.APP.asm.body.volume == pytest.approx(drilled, rel=1e-9)


# ------------------------------------------------------------------------------------------- all parts or none


@pytest.mark.parametrize("opened", [False, True])
def test_a_read_only_part_refuses_the_whole_series(rig, opened):  # noqa: F811
    peg = rig.parent / "parts" / "Peg.oswprt"
    peg.chmod(0o444)
    try:
        if os.access(peg, os.W_OK):
            pytest.skip("this user can write read-only files")
        if opened:
            ui("open_part", path=str(peg))
        ui("open_part", path=str(rig))
        _refused("Peg.*read only.*[Nn]othing was changed")
    finally:
        peg.chmod(0o644)


def test_a_part_of_a_newer_format_refuses_it(rig, monkeypatch):  # noqa: F811
    ui("open_part", path=str(rig))
    peg = rig.parent / "parts" / "Peg.oswprt"
    data = json.loads(peg.read_text(encoding="utf-8"))
    peg.write_text(json.dumps({**data, "version": 9999}), encoding="utf-8")
    _refused("Peg.*newer openswx")


def test_an_agent_is_refused_a_part_outside_its_workspace(rig, monkeypatch, tmp_path):  # noqa: F811
    ws = tmp_path / "ws"
    ws.mkdir()
    data = json.loads(rig.read_text(encoding="utf-8"))
    for c in data["components"]:
        c["file"] = str(rig.parent / c["file"])
    (ws / "Rig.oswasm").write_text(json.dumps(data), encoding="utf-8")
    monkeypatch.setenv("OPENSWX_WORKSPACE", str(ws))
    ui("open_part", path=str(ws / "Rig.oswasm"))
    with pytest.raises(S.CommandError, match="Block.*outside the agent workspace"):
        S.call("hole_series", {**LINE, "diameters": [2]}, "agent")
    assert list(S.APP.documents) == ["Rig"] and not S.APP.asm._undo


def test_a_hole_that_fails_in_the_last_part_leaves_none_in_the_others(rig, monkeypatch):  # noqa: F811
    ui("open_part", path=str(rig.parent / "parts" / "Block.oswprt"))
    ui("open_part", path=str(rig))
    from openswx.core.document import DocumentError, PartDocument
    real = PartDocument.add_feature

    def add(self, ftype, *args, **kwargs):
        if self.name == "Peg" and ftype == "cut_extrude":
            raise DocumentError("no cut")
        return real(self, ftype, *args, **kwargs)
    monkeypatch.setattr(PartDocument, "add_feature", add)
    _refused("Peg.*no cut")
    _is(_volumes(), 10 ** 3, 5 ** 3)


def test_a_part_only_the_assembly_has_is_put_back_too(tmp_path, monkeypatch):
    peg = _file(tmp_path / "Peg.oswprt", 5)
    ui("new_assembly", name="Rig")
    ui("route_pipe", points=[[-50, 2.5, -2.5], [-20, 2.5, -2.5]], outer_diameter=4, wall_thickness=1)
    ui("insert_component", source=str(peg))
    from openswx.core.document import DocumentError, PartDocument
    real = PartDocument.add_feature

    def add(self, ftype, *args, **kwargs):
        if self.name == "Peg":
            raise DocumentError("no cut")
        return real(self, ftype, *args, **kwargs)
    monkeypatch.setattr(PartDocument, "add_feature", add)
    before = S.APP.asm.body.volume
    _refused("Peg.*no cut", position=[0, 2.5, -3.9])
    assert S.APP.asm.body.volume == pytest.approx(before, rel=1e-9)


def test_a_subassembly_and_a_mirrored_component_are_refused(rig, tmp_path):  # noqa: F811
    ui("new_assembly", name="Top")
    ui("insert_component", source=str(tmp_path / "parts" / "Peg.oswprt"), position=[-50, 0, 0])
    ui("open_part", path=str(rig))
    ui("activate_document", name="Top")
    ui("insert_component", source="Rig")
    _refused("Rig-1.*subassembly")
    ui("mirror_components", components=["Peg-1"], plane="Right")
    mirrored = next(c.name for c in S.APP.asm.components if c.derived)
    _refused(f"{mirrored}.*Peg-1", components=["Peg-1", mirrored])


def test_cloud_parts_are_not_drilled_from_an_assembly(rig, monkeypatch):  # noqa: F811
    from types import SimpleNamespace
    ui("open_part", path=str(rig.parent / "parts" / "Peg.oswprt"))
    peg = S.APP.doc
    ui("open_part", path=str(rig))
    _drill(components=["Peg-1"])
    ui("undo")
    with monkeypatch.context() as m:
        m.setattr(peg, "_collab", SimpleNamespace(closed=False, view_only=lambda: None), raising=False)
        with pytest.raises(S.CommandError, match="Peg-1.*cloud"):
            _drill(components=["Peg-1"])
    _is(_volumes(), 10 ** 3, 5 ** 3)
    monkeypatch.setattr(type(S.APP.asm), "cloud", True)
    with pytest.raises(S.CommandError, match="cloud assembly.*edit_in_context"):
        _drill()


def test_a_component_that_is_not_there_is_named(rig):  # noqa: F811
    ui("open_part", path=str(rig))
    _refused("Bolt-1", components=["Peg-1", "Bolt-1"])


# -------------------------------------------------------------------------------------------------- one Undo


def test_one_undo_takes_the_holes_out_of_every_part(rig):  # noqa: F811
    ui("open_part", path=str(rig))
    ui("move_component", name="Peg-1", position=[250, 0, 0])
    _drill()
    assert "warning" not in ui("undo")
    _is(_volumes(), 10 ** 3, 5 ** 3)
    assert S.APP.active == "Rig" and S.APP.asm.component("Peg-1").x[3] == pytest.approx(250)
    assert "warning" not in ui("redo")
    _is(_volumes(), BLOCK, PEG)
    ui("save_part")
    ui("undo")  # (also after saving; saved again, the files have no holes)
    _is(_volumes(), 10 ** 3, 5 ** 3)
    ui("save_part")
    _is(_reopened(rig), 10 ** 3, 5 ** 3)


def test_one_undo_takes_the_holes_out_of_a_copy_too(rig):  # noqa: F811
    _missing(rig)
    ui("open_part", path=str(rig))
    _drill()
    assert "warning" not in ui("undo")
    _is(_volumes(), 10 ** 3, 5 ** 3)
    assert "warning" not in ui("save_part") and _stored(rig)[0]["file"] == "parts/Block.oswprt"  # (unchanged copy)


def test_a_part_has_one_undo_step_for_its_holes(rig):  # noqa: F811
    ui("open_part", path=str(rig))
    _drill()
    ui("activate_document", name="Block")
    ui("undo")
    assert S.APP.doc.body.volume == pytest.approx(10 ** 3)


@pytest.mark.parametrize("how", ["changed", "closed"])
def test_an_undo_that_cannot_reach_every_part_leaves_all_holes_and_says_so(rig, how):  # noqa: F811
    ui("open_part", path=str(rig))
    _drill()
    ui("save_part")
    ui("activate_document", name="Peg")
    if how == "changed":
        ui("set_custom_property", name="Note", value="mine")
    else:
        ui("close_document")
    ui("activate_document", name="Rig")
    said = ui("undo")["warning"]
    assert "Peg" in said and "Block" in said
    _is(_volumes(), BLOCK, PEG)


def test_a_batch_with_a_hole_series_is_one_undo_step(rig):  # noqa: F811
    ui("open_part", path=str(rig))
    drill = {"name": "hole_series", "args": {**LINE, "diameters": [2, 2, 1]}}
    other = {"name": "hole_series", "args": {**LINE, "position": [0, 4, -4], "diameters": [1]}}
    ui("batch", commands=[{"name": "move_component", "args": {"name": "Peg-1", "position": [250, 0, 0]}}, drill, other])
    _is(_volumes(), BLOCK - pi * 0.5 ** 2 * 10, PEG - pi * 0.5 ** 2 * 5)
    ui("undo")
    _is(_volumes(), 10 ** 3, 5 ** 3)
    assert S.APP.asm.component("Peg-1").x[3] == pytest.approx(200) and not S.APP.asm._undo
    with pytest.raises(S.CommandError):
        ui("batch", commands=[drill, {"name": "delete_component", "args": {"name": "nobody"}}])
    _is(_volumes(), 10 ** 3, 5 ** 3)


def test_the_script_of_a_drilled_part_is_not_offered_without_the_hole(rig):  # noqa: F811
    """Its holes were made from the assembly, so no list of the part's own commands makes it again."""
    ui("open_part", path=str(rig))
    _drill()
    ui("activate_document", name="Peg")
    assert S.APP.doc.journal is None
    ui("activate_document", name="Rig")
    ui("undo")
    assert S.APP.documents["Peg"].journal
