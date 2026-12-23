"""Opening a file never fails silently (issue #54): an open that loads nothing is an error, an open that falls
back (the stored body instead of the history, components left out) says so in its result, and a slow open
shows its progress the whole way through, assemblies included."""

import struct
import threading
import zlib

from core_helpers import *  # noqa: F401,F403
from core_helpers import XT_DATA, _sw_package, _sw_part

NS = "http://www.solidworks.com/sw2003/schema"
IDENTITY = "1 0 0 0 0 1 0 0 0 0 1 0 0 0 0 1"


def _cylinder_partition() -> bytes:
    return struct.pack("<I", 0) + bytes(16) + zlib.compress((XT_DATA / "drafted_cylinder_partition.xtp").read_bytes())


def _assembly(tmp_path, parts: list[str]) -> str:
    """An .sldasm whose component tree names `parts` (part files beside it), each placed once at the origin."""
    files = "".join(f'<swFile id="{10 + i}" swDocType="PART" swPath="D:\\elsewhere\\{p}.SLDPRT"/>' for i, p in enumerate(parts))
    models = "".join(f'<swModel id="{20 + i}" swName="{p}" swConfigurationId="0" swFileRef="{10 + i}"/>' for i, p in enumerate(parts))
    refs = "".join(f'<swReference id="{30 + i}" swName="{p}" swReferenceNumber="1" swComponentName="{p}" swSuppressed="NO" '
                   f'swHidden="NO" swModelRef="{20 + i}" swConfigurationId="0" swTransform="{IDENTITY}"/>' for i, p in enumerate(parts))
    xml = (f'<?xml version="1.0" encoding="UTF-8"?><swSolidWorks xmlns="{NS}"><swHeader>'
           r'<swFile id="3" swDocType="ASSEMBLY" swPath="D:\elsewhere\asm.SLDASM"/>' + files + '</swHeader><swModelList>'
           + models + '<swModel id="2" swName="asm" swFileRef="3">' + refs + '</swModel></swModelList></swSolidWorks>')
    f = tmp_path / "asm.SLDASM"
    f.write_bytes(_sw_package({"swXmlContents/COMPINSTANCETREE": xml.encode()}))
    return str(f)


def _good_part(tmp_path, name="cyl"):
    (tmp_path / f"{name}.SLDPRT").write_bytes(_sw_package({"Contents/Config-0-Partition": _cylinder_partition()}))
    return str(tmp_path / f"{name}.SLDPRT")


def _empty_part(tmp_path, name="empty"):
    """A SOLIDWORKS container with no body and no feature tree in it: nothing to open."""
    (tmp_path / f"{name}.SLDPRT").write_bytes(_sw_package({"Contents/Something-Else": b"not geometry"}))
    return str(tmp_path / f"{name}.SLDPRT")


def test_an_open_that_loads_nothing_is_an_error(tmp_path):
    """The reporter's last part: open_part answered ok with an empty message and nothing appeared. It must
    fail, say why, and leave the open documents as they were."""
    path = _empty_part(tmp_path)
    S.new_part("Kept")
    before = set(S.APP.documents)
    with pytest.raises(S.CommandError) as err:
        S.call("open_part", {"path": path}, "ui")
    assert "empty.SLDPRT" in str(err.value) and "could not be opened" in str(err.value)
    assert set(S.APP.documents) == before and S.APP.active == "Kept"
    last = S.APP.log[-1]
    assert last["command"] == "open_part" and last["ok"] is False and "could not be opened" in last["message"]


def test_an_assembly_with_no_readable_component_is_an_error(tmp_path):
    _empty_part(tmp_path, "a")
    path = _assembly(tmp_path, ["a"])
    S.new_part("Kept")
    before = set(S.APP.documents)
    with pytest.raises(S.CommandError) as err:
        S.call("open_part", {"path": path}, "ui")
    assert "asm.SLDASM" in str(err.value) and "no component could be read" in str(err.value)
    assert set(S.APP.documents) == before


def test_missing_components_are_a_warning(tmp_path):
    """An assembly that opens with some components left out opens, and its result (and the command log) says
    which ones and how many."""
    _good_part(tmp_path, "cyl")
    _empty_part(tmp_path, "broken")
    path = _assembly(tmp_path, ["cyl", "broken", "gone"])  # (gone: no file at all)
    r = S.call("open_part", {"path": path}, "ui")
    assert [c["name"] for c in r["model"]["components"]] == ["cyl-1"]
    assert r["warning"].startswith("2 of 3 components could not be opened")
    assert "broken-1" in r["warning"] and "gone-1" in r["warning"]
    assert S.APP.log[-1]["ok"] and S.APP.log[-1]["message"] == r["warning"]


def test_a_stored_body_fallback_is_a_warning(tmp_path):
    """No feature tree to rebuild: the stored body opens, and the result says the history was not rebuilt.
    Asked for without history, the stored body is what was wanted: no warning."""
    path = _good_part(tmp_path, "plain")
    r = S.call("open_part", {"path": path}, "ui")
    assert "natively" in r["geometry"] and [f["type"] for f in S.APP.doc.features] == ["import"]
    assert r["warning"].startswith("Opened the body stored in plain.SLDPRT; its feature history was not rebuilt")
    r = S.call("open_part", {"path": path, "history": False}, "ui")
    assert "warning" not in r


def test_a_rebuilt_history_has_no_warning(tmp_path):
    r = S.call("open_part", {"path": _sw_part(tmp_path, "ext_mid")}, "ui")
    assert r["geometry"].startswith("feature history rebuilt") and "warning" not in r


def test_job_status_answers_while_a_command_holds_the_lock():
    """The open's progress toast polls job_status; a part read under the command lock (the stored body, an
    assembly's components) used to hold every poll until the open was over, so no toast ever showed."""
    from openswx.system import jobs
    jid = jobs.start("demo", lambda: None)
    jobs.wait(jid, 10)
    held, release = threading.Event(), threading.Event()

    def hold():
        with S.APP.lock:
            held.set()
            release.wait(10)
    t = threading.Thread(target=hold)
    t.start()
    held.wait(5)
    answers = []
    try:
        poll = threading.Thread(target=lambda: answers.append(S.call("job_status", {"id": jid}, "ui")))
        poll.start()
        poll.join(3)
        assert answers and answers[0]["state"] == "done"
        cancel = threading.Thread(target=lambda: answers.append(S.call("cancel_job", {"id": jid}, "ui")))
        cancel.start()
        cancel.join(3)
        assert len(answers) == 2 and answers[1]["cancel_requested"] is False
    finally:
        release.set()
        t.join(10)


def test_an_assembly_open_reports_each_component(tmp_path):
    from openswx.system import jobs
    _good_part(tmp_path, "cyl")
    _good_part(tmp_path, "cyl2")
    path = _assembly(tmp_path, ["cyl", "cyl2"])
    seen = []
    real = jobs.progress
    jobs.progress = lambda fraction=None, message=None: (seen.append((fraction, message)), real(fraction, message))[1]
    try:
        job = jobs.wait(S.start_job("open_part", {"path": path})["id"], 120)
    finally:
        jobs.progress = real
    assert job["state"] == "done", job["error"]
    msgs = [m for _, m in seen if m]
    assert "reading component cyl-1 (1 of 2)" in msgs and "reading component cyl2-1 (2 of 2)" in msgs
    assert [f for f, m in seen if m and m.startswith("reading component")] == [0.0, 0.5]


def test_a_stored_body_open_reports_progress(tmp_path):
    from openswx.system import jobs
    path = _good_part(tmp_path, "body")
    seen = []
    real = jobs.progress
    jobs.progress = lambda fraction=None, message=None: (seen.append(message), real(fraction, message))[1]
    try:
        job = jobs.wait(S.start_job("open_part", {"path": path, "history": False})["id"], 120)
    finally:
        jobs.progress = real
    assert job["state"] == "done", job["error"]
    assert "reading the stored body" in seen


def test_assembly_active_configuration_nested_virtual_and_suppressed(tmp_path):
    """The first assembly in the model list is a child. The file has also been renamed."""
    part = _sw_package({"Contents/Config-7-Partition": _cylinder_partition()})
    child = _sw_package({"VirtualComp/Pin": part})
    (tmp_path / "Group.SLDASM").write_bytes(_sw_package({"VirtualComp/Nested": child}))
    _good_part(tmp_path, "cyl")
    xml = f"""<swSolidWorks xmlns="{NS}"><swHeader>
      <swFile id="a" swDocType="ASSEMBLY" swPath="D:\\old\\Original.SLDASM"/>
      <swFile id="b" swDocType="ASSEMBLY" swPath="D:\\old\\group.sldasm"/>
      <swFile id="c" swDocType="ASSEMBLY" swPath="Nested^Group.SLDASM"/>
      <swFile id="d" swDocType="PART" swPath="Pin^Nested_Group.SLDPRT"/>
      <swFile id="e" swDocType="PART" swPath="cyl.SLDPRT"/>
    </swHeader><swModelList>
      <swModel id="group" swFileRef="b">
        <swReference swName="Nested" swModelRef="nested" swIsVirtualComponent="YES"/>
      </swModel>
      <swModel id="nested" swFileRef="c">
        <swReference swName="Pin" swModelRef="pin" swIsVirtualComponent="YES" swConfigurationName="LONG" swConfigurationId="15"/>
      </swModel>
      <swModel id="pin" swFileRef="d" swConfigurationName="Long" swConfigurationId="7"/>
      <swModel id="cyl" swFileRef="e"/>
      <swModel id="other" swFileRef="a">
        <swReference swName="Short" swModelRef="cyl"/>
      </swModel>
      <swModel id="top" swFileRef="a">
        <swReference swName="Group" swModelRef="group" swHidden="YES" swTransform="1 0 0 0 0 1 0 0 0 0 1 0 0.02 0 0 1"/>
        <swReference swName="Group" swReferenceNumber="2" swModelRef="group" swSuppressed="YES"/>
        <swReference swName="Base" swModelRef="cyl"/>
      </swModel>
    </swModelList><swConfigurationList>
      <swConfiguration swID="0" swName="Default" swModelRef="other"/>
      <swConfiguration swID="9" swName="Extended" swMostRecentConfiguration="YES" swModelRef="top"/>
    </swConfigurationList></swSolidWorks>"""
    path = tmp_path / "Renamed.SLDASM"
    path.write_bytes(_sw_package({"swXmlContents/COMPINSTANCETREE": xml.encode()}))
    opened = S.call("open_part", {"path": str(path)})
    assert opened["model"]["active_config"] == "Extended"
    assert opened["model"]["hidden_components"] == ["Group-1/Nested-1/Pin-1"]
    assert [c["name"] for c in opened["model"]["components"]] == ["Group-1/Nested-1/Pin-1", "Base-1"]
    assert opened["model"]["components"][0]["position"] == pytest.approx([20, 0, 0])
    assert "warning" not in opened


def test_assembly_ambiguous_root_never_picks_first_child(tmp_path):
    from openswx.exchange.sldprt import assembly_tree
    xml = """<swSolidWorks><swHeader><swFile id="1" swDocType="ASSEMBLY" swPath="different.sldasm"/>
    </swHeader><swModelList><swModel id="2" swFileRef="1"><swReference/></swModel>
    <swModel id="3" swFileRef="1"><swReference/></swModel></swModelList></swSolidWorks>"""
    path = tmp_path / "unknown.SLDASM"
    path.write_bytes(_sw_package({"swXmlContents/COMPINSTANCETREE": xml.encode()}))
    with pytest.raises(ValueError, match="ambiguous"):
        assembly_tree(str(path))


def test_missing_component_configuration_does_not_substitute_stored_part(tmp_path):
    from openswx.exchange.sldprt import part_face_ids
    _good_part(tmp_path)
    path = tmp_path / "other.SLDPRT"
    path.write_bytes(_sw_package({"Contents/Config-9-Partition": _cylinder_partition()}))
    result = S.call("open_part", {"path": _assembly(tmp_path, ["cyl", "other"])})
    assert "configuration 0" in result["warning"]
    assert [c["name"] for c in result["model"]["components"]] == ["cyl-1"]
    with pytest.raises(ValueError, match="configuration 0"):
        part_face_ids(str(path), 0)


def test_reference_and_surface_parts_survive_reopen(tmp_path, monkeypatch):
    from build123d import Face
    from openswx.commands import support
    from openswx.exchange.sldprt import EmptyPartition

    def read(path, config):
        if path.endswith("reference.SLDPRT"):
            raise EmptyPartition("no stored bodies")
        return Face.make_rect(10, 20), []

    _good_part(tmp_path, "reference")
    _good_part(tmp_path, "sheet")
    monkeypatch.setattr(support, "_read_foreign", read)
    result = S.call("open_part", {"path": _assembly(tmp_path, ["reference", "sheet"])})
    assert [c["name"] for c in result["model"]["components"] if c.get("import_issue") == "No stored body"] == ["reference-1"]
    assert [c["name"] for c in result["model"]["components"] if c.get("import_issue") == "No solid bodies"] == ["sheet-1"]
    assert result["model"]["volume_mm3"] == 0
    assert "stored body" in result["warning"]
    saved = S.call("save_part", {"path": str(tmp_path / "again.oswasm")})["saved"]
    model = S.call("open_part", {"path": saved})
    assert model["import_warning"] == result["model"]["import_warning"]
    assert [c["import_issue"] for c in model["components"]] == ["No stored body", "No solid bodies"]
    assert len(S.call("assembly_bom", {})["bom"]) == 2
    assert {f["component"] for f in S.call("get_mesh", {})["faces"]} == {"sheet-1"}


def test_nested_mate_paths_and_repeated_component_metadata(tmp_path):
    from openswx.exchange.sldprt import assembly_mates
    cls = b"moMateCoincident"
    raw = b"\xff\xff\x01\x00" + struct.pack("<H", len(cls)) + cls
    for text in ("Coincident1", "moEndFaceSurfIdRep_c,32,1,0, ", "group-1@top/pin-2@group",
                 "pin-2", "moDerivedSurfIdRep_c,31,<moEndFaceSurfIdRep_c,32,0,0>, ", "plate-1@top"):
        raw += b"\x05" + text.encode("utf-16-le") + b"\x01"
    path = tmp_path / "group.SLDASM"
    path.write_bytes(_sw_package({"Contents/Config-3-MatesList": raw}))
    mates = assembly_mates(str(path), 3)
    assert len(mates) == 1
    assert mates[0]["refs"][1]["derived"] == 31
    assert mates[0]["refs"][1]["numbers"] == [32, 0, 0]
    assert [r["component"] for r in mates[0]["refs"]] == ["group-1/pin-2", "plate-1"]


def test_mate_pose_recovers_only_a_unique_sibling(tmp_path):
    from types import SimpleNamespace
    import numpy as np
    from openswx.commands.support import _renamed_component
    from openswx.exchange.sldprt import assembly_mates
    axes = (0, 1, 0, -1, 0, 0, 0, 0, 1)
    cls = b"moMateCoincident"
    raw = b"\xff\xff\x01\x00" + struct.pack("<H", len(cls)) + cls
    for text in ("Coincident1", "moEndFaceSurfIdRep_c,2,1,0, ", "group-1@top/old-1@group"):
        raw += b"\x05" + text.encode("utf-16-le")
    raw += struct.pack("<IIB13d", 0, 1, 1, *axes, .025, 0, 0, 1)
    path = tmp_path / "group.SLDASM"
    path.write_bytes(_sw_package({"Contents/Config-3-MatesList": raw}))
    ref = assembly_mates(str(path), 3)[0]["refs"][0]

    def component(name):
        return SimpleNamespace(name=name, matrix=lambda: (np.array(axes).reshape(3, 3).T, np.array([25, 0, 0])))

    parts = [component("other-1/block-1"), component("group-1/new-1")]
    assert _renamed_component(ref["component"], ref["transform"], parts) == "group-1/new-1"
    parts.append(component("group-1/block-2"))
    assert _renamed_component(ref["component"], ref["transform"], parts) is None


def test_exclude_from_bom_keeps_geometry_and_survives_save(tmp_path):
    from openswx.exchange.sldprt import read_streams
    from pathlib import Path
    _good_part(tmp_path)
    path = Path(_assembly(tmp_path, ["cyl"]))
    streams = read_streams(path)
    key = "swXmlContents/COMPINSTANCETREE"
    streams[key] = streams[key].replace(b"<swReference ", b'<swReference swExcludeFromBOM="YES" ')
    path.write_bytes(_sw_package(streams))
    result = S.call("open_part", {"path": str(path)})
    assert result["model"]["volume_mm3"] > 0
    saved = S.call("save_part", {"path": str(tmp_path / "excluded.oswasm")})["saved"]
    assert S.call("open_part", {"path": saved})["volume_mm3"] == result["model"]["volume_mm3"]
    assert S.call("assembly_bom", {})["bom"] == []


def test_mixed_local_bodies_keep_sheets_and_solid(tmp_path, monkeypatch):
    from build123d import Box, Compound, Face
    from openswx.commands import support
    _good_part(tmp_path)
    body = Compound([Box(2, 3, 4), Face.make_rect(1, 1)])
    monkeypatch.setattr(support, "_read_foreign", lambda path, config: (body, []))
    result = S.call("open_part", {"path": _assembly(tmp_path, ["cyl"])})
    assert result["model"]["volume_mm3"] == pytest.approx(24)
    assert len(S.call("get_mesh", {})["faces"]) == 7


def test_sheet_only_partition_requires_matching_local_sheet_inventory(monkeypatch):
    from types import SimpleNamespace
    from openswx.exchange import parasolid, sldprt
    partition = "Contents/Config-4-Partition"
    local = "Config-4-FeatureBodies/LocalBodies"
    streams = {partition: [(3, 2)], local: [(3, 2), (1, 6)]}

    def blocks(streams):
        name, data = next(iter(streams.items()))
        return [{"stream": name, "kind": "partition" if name == partition else "bodies", "data": item}
                for item in data]

    def read(item):
        kind, count = item
        nodes = {1: (12, {"body_type": kind}), 2: (13, {"body": 1})}
        nodes.update({i + 3: (14, {"shell": 2}) for i in range(count)})
        return SimpleNamespace(nodes=nodes)

    monkeypatch.setattr(sldprt, "parasolid_blocks", blocks)
    monkeypatch.setattr(parasolid, "read_xt_bytes", read)
    assert [b["stream"] for b in sldprt._body_blocks(streams, 4)] == [local, local]
    streams[local] = [(3, 3), (1, 6)]
    assert [b["stream"] for b in sldprt._body_blocks(streams, 4)] == [partition]
    streams[partition] = [(1, 12)]
    assert [b["data"] for b in sldprt._body_blocks(streams, 4)] == [(1, 12)]
