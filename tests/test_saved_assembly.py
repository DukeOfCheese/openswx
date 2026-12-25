"""SOLIDWORKS assemblies open as they were saved: the configuration, virtual components, what is hidden, suppressed or left
out of the bill of materials, and components whose part has no body stored."""

import json
import math
import struct
from pathlib import Path

import pytest

from core_helpers import SW_DATA, S, _sw_package, _sw_part
from test_stored_paths import HOST, share  # noqa: F401

from openswx.commands import support
from openswx.exchange import limits, sldprt

IDENTITY = "1 0 0 0 0 1 0 0 0 0 1 0 0 0 0 1"
BLIND = 100 * 60 * 20 - math.pi * 10 ** 2 * 8  # mm3: the test block 100 x 60 x 20 with a hole of 20 mm, 8 mm deep
THROUGH = 100 * 60 * 20 - math.pi * 10 ** 2 * 20  # and with the hole through it
CASES = Path(SW_DATA)


def _partition(name: str) -> bytes:
    return (CASES / f"{name}.partition").read_bytes()


def _no_body() -> bytes:
    """A partition stream that holds no geometry."""
    return struct.pack("<I", 0) + bytes(16)


def _features(*configs: tuple, own: str = "") -> bytes:
    """A part's own list of its configurations: (id, name, "YES" for the active one). `own`: its file."""
    return (f'<swFeatures><swFile swPath="{own}"/>' + "".join(
        f'<swConfiguration swID="{i}" swName="{n}" swMostRecentConfiguration="{a}"/>' for i, n, a in configs) + "</swFeatures>").encode()


def _ref(name: str, model: str, number: int = 1, at=(0, 0, 0), **more) -> str:
    x = " ".join(str(v / 1000) for v in at)
    return (f'<swReference swName="{name}" swComponentName="{name}" swReferenceNumber="{number}" swModelRef="{model}" '
            f'swTransform="1 0 0 0 0 1 0 0 0 0 1 0 {x} 1" ' + " ".join(f'{k}="{v}"' for k, v in more.items()) + "/>")


def _xml(files: dict[str, str], models: list[tuple], configs: list[tuple] = ()) -> bytes:
    """A component tree. files: id -> stored path; models: (id, file id, {attributes}, [references]); configs: (id, name,
    model id, active)."""
    out = '<swSolidWorks xmlns="http://www.solidworks.com/sw2003/schema"><swHeader>'
    out += "".join(f'<swFile id="{i}" swDocType="{"ASSEMBLY" if p.lower().endswith("asm") else "PART"}" swPath="{p}"/>'
                   for i, p in files.items()) + "</swHeader><swModelList>"
    for i, f, attrs, refs in models:
        out += f'<swModel id="{i}" swFileRef="{f}" ' + " ".join(f'{k}="{v}"' for k, v in attrs.items()) + ">" + "".join(refs) + "</swModel>"
    out += "</swModelList>"
    if configs:
        out += "<swConfigurationList>" + "".join(
            f'<swConfiguration swID="{i}" swName="{n}" swModelRef="{m}" swMostRecentConfiguration="{"YES" if a else "NO"}"/>'
            for i, n, m, a in configs) + "</swConfigurationList>"
    return (out + "</swSolidWorks>").encode()


def _config(name: str, i: int) -> dict:
    return {"swConfigurationName": name, "swConfigurationId": i}


def _write(path: Path, tree: bytes, **streams) -> str:
    path.write_bytes(_sw_package({"swXmlContents/COMPINSTANCETREE": tree, **streams}))
    return str(path)


def _part(folder: Path, name: str, configs: dict[int, str], names: list[tuple] = ()) -> None:
    """A part file: {configuration id: the test case whose body it has, "" for none}."""
    streams = {f"Contents/Config-{i}-Partition": _partition(c) if c else _no_body() for i, c in configs.items()}
    if names:
        streams["swXmlContents/Features"] = _features(*names)
    (folder / f"{name}.SLDPRT").write_bytes(_sw_package(streams))


def _volumes() -> dict:
    asm = S.APP.asm
    return {c.name: sum(s.volume for s in b.solids()) if (b := asm._local_body(c)) is not None else None for c in asm.components}


def _one(folder: Path, ref: str, model: dict, name="asm") -> str:
    """An assembly of one block."""
    return _write(folder / f"{name}.SLDASM", _xml({"a": f"{name}.SLDASM", "p": "block.SLDPRT"},
                                                  [("part", "p", model, []), ("top", "a", {}, [ref])]))


# ---------------------------------------------------------------------------------------------------- the configuration


def _two_configurations(folder: Path, name="asm") -> str:
    """Config 'Short' (first in the file) has one block, 'Long' (the one it was saved in) two, 200 mm apart."""
    return _write(folder / f"{name}.SLDASM", _xml(
        {"a": f"D:\\old\\{name}.SLDASM", "p": "D:\\old\\block.SLDPRT"},
        [("part", "p", _config("Default", 0), []),
         ("short", "a", _config("Short", 0), [_ref("block", "part")]),
         ("long", "a", _config("Long", 4), [_ref("block", "part"), _ref("block", "part", 2, at=(200, 0, 0))])],
        [(0, "Short", "short", False), (4, "Long", "long", True)]))


def test_an_assembly_opens_in_the_configuration_it_was_saved_in(tmp_path):
    _part(tmp_path, "block", {0: "cut_thru"})
    r = S.call("open_part", {"path": _two_configurations(tmp_path)}, "ui")
    m = r["model"]
    assert m["active_config"] == "Long" and "warning" not in r
    assert [(c["name"], c["position"]) for c in m["components"]] == [("block-1", [0, 0, 0]), ("block-2", [200, 0, 0])]
    assert m["dirty"] and not m["can_undo"]  # (opened, not saved here yet, and opening is no step to undo)
    saved = S.call("save_part", {"path": str(tmp_path / "kept.oswasm")})["saved"]
    S.call("close_document", {})
    again = S.call("open_part", {"path": saved})
    assert again["active_config"] == "Long" and len(again["components"]) == 2


def test_a_subassembly_is_shown_in_the_configuration_its_holder_uses(tmp_path):
    """The outer file does not list what is in it, so its own file is read: once in each configuration."""
    _part(tmp_path, "block", {0: "cut_thru"})
    _two_configurations(tmp_path, "group")
    top = _write(tmp_path / "top.SLDASM", _xml({"a": "top.SLDASM", "g": "group.SLDASM"}, [
        ("s", "g", _config("Short", 0), []), ("l", "g", _config("Long", 4), []), ("x", "g", _config("Gone", 9), []),
        ("top", "a", {}, [_ref("group", "s"), _ref("group", "l", 2), _ref("group", "x", 3)])]))
    tree = sldprt.assembly_tree(top)
    assert [c["name"] for c in tree["components"]] == ["group-1/block-1", "group-2/block-1", "group-2/block-2",
                                                      "group-3/block-1", "group-3/block-2"]
    assert tree["notes"] == ["group.SLDASM has no configuration Gone; it is shown as it was saved"]


def test_a_file_that_does_not_list_its_configurations_still_opens(tmp_path):
    _part(tmp_path, "block", {0: "cut_thru"})
    path = _write(tmp_path / "renamed.SLDASM", _xml({"a": "old.SLDASM", "p": "block.SLDPRT"}, [
        ("part", "p", {}, []), ("one", "a", _config("One", 0), [_ref("block", "part")]),
        ("two", "a", _config("Two", 1), [_ref("block", "part"), _ref("block", "part", 2)])]))
    r = S.call("open_part", {"path": path}, "ui")
    assert len(r["model"]["components"]) == 1
    assert r["warning"] == "renamed.SLDASM does not say which configuration it was saved in; One is shown"


@pytest.mark.parametrize("ref,model,expected", [
    (_config("Deep", 7), _config("Deep", 7), THROUGH), (_config("deep", 2), _config("Deep", 7), THROUGH),  # (its id is an old one)
    (_config("Deep", 7), _config("Deep", -1), THROUGH), (_config("Deep", -1), _config("Deep", -1), THROUGH),
    (_config("", -1), _config("Deep", 7), THROUGH), ({}, _config("Deep", 7), THROUGH), ({}, {}, BLIND),
    (_config("", -1), _config("", -1), BLIND),  # (nothing said: the one the part was saved in)
    (_config("A &lt;B&gt;", -1), _config("A &lt;B&gt;", -1), THROUGH)])
def test_a_component_is_shown_in_its_own_configuration(tmp_path, ref, model, expected):
    """A negative id is none, and an id in the assembly can be out of date: the part says which one has the name."""
    deep = "A &lt;B&gt;" if "&" in str(ref) else "Deep"
    _part(tmp_path, "block", {2: "cut_blind8", 7: "cut_thru"}, [(2, "Shallow", "YES"), (7, deep, "NO")])
    r = S.call("open_part", {"path": _one(tmp_path, _ref("block", "part", **ref), model)}, "ui")
    assert _volumes() == {"block-1": pytest.approx(expected)} and "warning" not in r


def test_the_configuration_the_assembly_links_to_stands_in_and_that_is_said(tmp_path):
    _part(tmp_path, "block", {3: "cut_thru"}, [(2, "Shallow", "NO"), (3, "Deep", "YES")])
    r = S.call("open_part", {"path": _one(tmp_path, _ref("block", "part", **_config("Shallow", 2)), _config("Deep", 3))}, "ui")
    assert _volumes() == {"block-1": pytest.approx(THROUGH)}
    assert r["model"]["components"][0]["import_issue"] == "Another configuration is shown" and "block-1" in r["warning"]


# ---------------------------------------------------------------------------------------- components without a stored body


@pytest.mark.parametrize("configs,wanted", [({0: ""}, _config("Default", 0)), ({5: "cut_thru"}, _config("Missing", 1))])
def test_a_component_without_a_stored_body_stays_in_the_tree_and_the_bom(tmp_path, configs, wanted):
    """A part that has no body, and one whose configuration has none stored: another one's is not shown instead."""
    _part(tmp_path, "block", {0: "cut_thru"})
    _part(tmp_path, "ghost", configs)
    path = _write(tmp_path / "asm.SLDASM", _xml({"a": "asm.SLDASM", "p": "block.SLDPRT", "g": "ghost.SLDPRT"}, [
        ("part", "p", {}, []), ("ghost", "g", wanted, []),
        ("top", "a", {}, [_ref("block", "part"), _ref("ghost", "ghost", at=(1, 2, 3), **wanted)])]))
    r = S.call("open_part", {"path": path}, "ui")
    assert _volumes() == {"block-1": pytest.approx(THROUGH), "ghost-1": None}
    ghost = r["model"]["components"][1]
    assert (ghost["position"], ghost["import_issue"]) == ([1, 2, 3], "No stored body")
    assert r["warning"] == "1 component is without a stored body: ghost-1"
    assert {b["part"]: b["qty"] for b in S.call("assembly_bom", {})["bom"]} == {"block": 1, "ghost": 1}
    assert r["model"]["volume_mm3"] == pytest.approx(THROUGH)
    S.call("get_mesh", {}), S.call("get_topology", {}), S.call("get_mass_properties", {}), S.call("build_guide", {})
    saved = S.call("save_part", {"path": str(tmp_path / "kept.oswasm")})["saved"]
    S.call("close_document", {})
    assert S.call("open_part", {"path": saved})["components"][1]["import_issue"] == "No stored body"
    S.call("replace_component", {"name": "ghost-1", "source": str(tmp_path / "block.SLDPRT")})
    assert "import_issue" not in S.call("get_model", {})["components"][1]


def test_a_part_of_surfaces_is_shown(tmp_path, monkeypatch):
    from build123d import Face
    _part(tmp_path, "block", {0: "cut_thru"})
    monkeypatch.setattr(support, "_read_foreign", lambda path, config: (Face.make_rect(10, 20), []))
    r = S.call("open_part", {"path": _one(tmp_path, _ref("block", "part"), {})}, "ui")
    assert r["model"]["components"][0]["import_issue"] == "No solid bodies" and r["model"]["volume_mm3"] == 0
    assert len(S.call("get_mesh", {})["faces"]) == 1


def test_a_part_without_a_body_is_told_from_one_that_cannot_be_read(tmp_path):
    from openswx.system import isolated
    _part(tmp_path, "ghost", {0: ""})
    with pytest.raises(sldprt.EmptyPartition, match="no bodies found in Contents/Config-0-Partition"):
        sldprt.read_sldprt(str(tmp_path / "ghost.SLDPRT"))
    with pytest.raises(sldprt.EmptyPartition):  # (from the child process too)
        isolated.compute(sldprt.read_sldprt, str(tmp_path / "ghost.SLDPRT"), None, doing="reading")
    with pytest.raises(sldprt.EmptyPartition, match="configuration 4"):
        sldprt.part_face_ids(str(tmp_path / "ghost.SLDPRT"), 4)


# ------------------------------------------------------------------------ virtual components, hidden and suppressed ones


def _nested(folder: Path, depth: int = 1) -> str:
    """A virtual part inside `depth` virtual subassemblies, one in the other, inside group.SLDASM, which top.SLDASM uses
    twice: hidden, and suppressed. The part's stream has its name cut short, so only the part itself tells it."""
    pin = _sw_package({"Contents/Config-7-Partition": _partition("cut_thru"),
                       "swXmlContents/Features": _features((7, "Long", "YES"), own="C:\\Temp\\A pin with a long name^Inner1_group.SLDPRT")})
    other = _sw_package({"Contents/Config-7-Partition": _partition("cut_blind8"),
                         "swXmlContents/Features": _features((7, "Long", "YES"), own="C:\\Temp\\A pin with a longer name^Inner1_group.SLDPRT")})
    doc = {"VirtualComp/A pin wi3-sldprt": pin, "VirtualComp/A pin wi4-sldprt": other}
    for i in range(1, depth + 1):
        doc = {f"VirtualComp/Inner{i}-sldasm": _sw_package({"swXmlContents/COMPINSTANCETREE": _xml({}, []), **doc})}
    (folder / "Group.SLDASM").write_bytes(_sw_package({"swXmlContents/COMPINSTANCETREE": _xml({}, []), **doc}))
    files = {"t": "D:\\old\\first.SLDASM", "g": "D:\\old\\Group.SLDASM", "p": "C:\\Temp\\A pin with a long name^Inner1_group.SLDPRT",
             **{f"i{i}": f"C:\\Temp\\Inner{i}^x.SLDASM" for i in range(1, depth + 1)}}
    virtual = {"swIsVirtualComponent": "YES"}
    models = [("pin", "p", _config("Long", 7), [])]
    for i in range(1, depth + 1):
        models.append((f"m{i}", f"i{i}", {}, [_ref("Pin", "pin", **virtual) if i == 1 else _ref(f"Inner{i - 1}", f"m{i - 1}", **virtual)]))
    models += [("group", "g", {}, [_ref(f"Inner{depth}", f"m{depth}", **virtual)]),
               ("top", "t", {}, [_ref("Group", "group", at=(20, 0, 0), swHidden="YES"), _ref("Group", "group", 2, swSuppressed="YES")])]
    return _write(folder / "Renamed.SLDASM", _xml(files, models, [(9, "Extended", "top", True)]))


def test_virtual_components_hidden_and_suppressed_subassemblies(tmp_path):
    r = S.call("open_part", {"path": _nested(tmp_path)}, "ui")
    m = r["model"]
    assert [(c["name"], c["position"]) for c in m["components"]] == [("Group-1/Inner1-1/Pin-1", [20, 0, 0])]
    assert m["hidden_components"] == ["Group-1/Inner1-1/Pin-1"] and "warning" not in r
    assert _volumes() == {"Group-1/Inner1-1/Pin-1": pytest.approx(THROUGH)}


def test_a_virtual_component_is_never_looked_for_on_the_disk(tmp_path, monkeypatch):
    looked = []
    real = sldprt._find_component
    monkeypatch.setattr(sldprt, "_find_component", lambda stored, *a: looked.append(stored) or real(stored, *a))
    sldprt.assembly_tree(_nested(tmp_path))
    assert looked == ["D:\\old\\Group.SLDASM"]


def test_virtual_components_have_limits(tmp_path, monkeypatch):
    """8 documents one in the other open, 9 do not, and unpacking them all counts together."""
    path = _nested(tmp_path, limits.MAX_EMBEDDED_DEPTH - 1)
    assert S.call("open_part", {"path": path})["model"]["volume_mm3"] == pytest.approx(THROUGH)
    with pytest.raises(S.CommandError, match="nested more than 8 deep"):
        S.call("open_part", {"path": _nested(tmp_path, limits.MAX_EMBEDDED_DEPTH)})
    monkeypatch.setattr(limits, "MAX_EMBEDDED", 1000)
    with pytest.raises(S.CommandError, match="over the limit"):
        S.call("open_part", {"path": _nested(tmp_path)})


def test_a_virtual_component_that_is_not_in_the_file_is_said(tmp_path):
    _part(tmp_path, "block", {0: "cut_thru"})
    path = _write(tmp_path / "asm.SLDASM", _xml({"a": "asm.SLDASM", "p": "block.SLDPRT", "v": "..\\..\\Pin^asm.SLDPRT"}, [
        ("part", "p", {}, []), ("pin", "v", {}, []),
        ("top", "a", {}, [_ref("block", "part"), _ref("Pin", "pin", swIsVirtualComponent="YES")])]))
    r = S.call("open_part", {"path": path}, "ui")
    assert r["warning"].startswith("1 of 2 components could not be opened and are left out: Pin-1: the virtual component Pin is not stored")


def test_a_virtual_component_in_a_file_on_a_share_waits_for_the_user(tmp_path, share):  # noqa: F811
    """The assembly lists the virtual part itself, but it is stored in the subassembly's file, which is on the share."""
    mine = tmp_path / "mine"
    mine.mkdir()
    _part(mine, "block", {0: "cut_blind8"})
    pin = _sw_package({"Contents/Config-0-Partition": _partition("cut_thru")})
    _write(share.folder / "Group.SLDASM", _xml({}, []), **{"VirtualComp/Pin-sldprt": pin})
    path = _write(mine / "asm.SLDASM", _xml(
        {"a": "asm.SLDASM", "p": "block.SLDPRT", "g": HOST + "/Group.SLDASM", "v": "C:\\Temp\\Pin^Group.SLDPRT"},
        [("part", "p", {}, []), ("pin", "v", {}, []), ("group", "g", {}, [_ref("Pin", "pin", swIsVirtualComponent="YES")]),
         ("top", "a", {}, [_ref("block", "part"), _ref("Group", "group")])]))
    share.touched.clear()
    asked = S.call("open_part", {"path": path}, "ui")
    name = "\\\\nowhere.invalid\\parts"
    assert asked["shares"] == [{"share": name, "files": 1, "examples": ["Group.SLDASM"]}] and share.touched == []
    r = S.call("open_part", {"path": path, "network_shares": {name: "skip"}}, "ui")
    assert "Group-1/Pin-1: file not found" in r["warning"] and share.touched == [] and list(_volumes()) == ["block-1"]
    S.call("open_part", {"path": path, "network_shares": {name: "once"}}, "ui")
    assert _volumes()["Group-1/Pin-1"] == pytest.approx(THROUGH)


# -------------------------------------------------------------------------------------------------- the bill of materials


def test_a_part_left_out_of_the_bom_is_left_out_everywhere(tmp_path):
    _part(tmp_path, "block", {0: "cut_thru"})
    _part(tmp_path, "tool", {0: "cut_blind8"})
    path = _write(tmp_path / "asm.SLDASM", _xml({"a": "asm.SLDASM", "p": "block.SLDPRT", "q": "tool.SLDPRT"}, [
        ("part", "p", {}, []), ("tool", "q", {}, []),
        ("top", "a", {}, [_ref("tool", "tool", swExcludeFromBOM="YES"), _ref("block", "part", at=(0, 0, 100))])]))
    r = S.call("open_part", {"path": path}, "ui")
    assert r["model"]["volume_mm3"] == pytest.approx(BLIND + THROUGH)  # (still there, and it weighs)
    saved = S.call("save_part", {"path": str(tmp_path / "kept.oswasm")})["saved"]
    S.call("close_document", {})
    S.call("open_part", {"path": saved})
    assert [b["part"] for b in S.call("assembly_bom", {})["bom"]] == ["block"]
    assert "tool" not in json.dumps(S.call("build_guide", {}))
    S.call("drawing_new", {})
    view = S.call("drawing_add_view", {"orientation": "isometric", "x": 200, "y": 150})["view"]["id"]
    balloons = S.call("drawing_auto_balloon", {"view": view})["balloons"]
    assert [b["component"] for b in balloons] == ["block-1"]
    from openswx.drawing import drawing
    assert str(drawing._balloons(S.APP.asm, lambda x, y: (x, y), S.APP.asm.body)).count("<text") == 1


# ------------------------------------------------------------------------------------------------------------- mates


def _tag(name: bytes) -> bytes:
    return b"\xff\xff\x01\x00" + struct.pack("<H", len(name)) + name


def _text(s: str) -> bytes:
    return b"\x05" + s.encode("utf-16-le")


def _cap(end: int) -> str:
    """A cap of the cylinder (30 mm high along Y from its origin): 0 at the bottom, 1 on top."""
    return f"moEndFaceSurfIdRep_c,32,{end},0, "


def _cylinders(folder: Path, mates: bytes, refs: list[str], name="asm", config=0) -> str:
    """An assembly of the test cylinder, `refs` in it, with a stored list of mates."""
    from test_open_feedback import _good_part
    _good_part(folder, "cyl")
    return _write(folder / f"{name}.SLDASM", _xml({"a": f"{name}.SLDASM", "p": "cyl.SLDPRT"}, [
        ("part", "p", {}, []), ("top", "a", {}, refs)], [(config, "Saved", "top", True)]),
        **{f"Contents/Config-{config}-MatesList": mates})


@pytest.mark.parametrize("config", [0, 6])
def test_a_mate_to_a_face_that_is_not_there_does_not_stop_the_open(tmp_path, config):
    """One side only (the other is the assembly's own plane), and that face is not in the part."""
    path = _cylinders(tmp_path, _tag(b"moMateCoincident") + _text("Coincident1") + _text("moEndFaceSurfIdRep_c,9999,1,0, ")
                      + _text("cyl-1@asm"), [_ref("cyl", "part")], config=config)
    r = S.call("open_part", {"path": path}, "ui")
    assert r["warning"] == "0 of 1 mates imported" and len(r["model"]["components"]) == 1


@pytest.mark.parametrize("stale,count", [(0, 1), (32, 1), (33, 0)])
def test_an_earlier_reference_names_the_face_when_the_last_does_not(tmp_path, stale, count):
    """Several references can stand before one component; at most 32 before the last one are kept."""
    old = b"".join(_text(f"moEndFaceSurfIdRep_c,{900 + i},0,0, ") for i in range(stale))
    path = _cylinders(tmp_path, _tag(b"moMateCoincident") + _text("Coincident1") + _text(_cap(1)) + _text("cyl-1@asm")
                      + _text(_cap(0)) + old + _text("cyl-2@asm"), [_ref("cyl", "part"), _ref("cyl", "part", 2, at=(0, 30, 0))])
    r = S.call("open_part", {"path": path}, "ui")
    assert [(m["type"], m["aligned"]) for m in r["model"]["mates"]] == [("coincident", False)] * count
    assert [c["position"] for c in r["model"]["components"]] == [[0, 0, 0], [0, 30, 0]]


def test_a_long_run_of_references_takes_linear_time():
    """What each reference keeps does not grow with the run."""
    refs = b"".join(_text(f"moEndFaceSurfIdRep_c,{i},0,0, ") for i in range(3000))
    path = Path("many.SLDASM")
    raw = {"Contents/Config-0-MatesList": _tag(b"moMateCoincident") + _text("Coincident1") + refs + _text("cyl-1@asm")}
    with pytest.MonkeyPatch.context() as m:
        m.setattr(sldprt, "read_streams", lambda p: raw)
        [ref] = sldprt.assembly_mates(str(path))[0]["refs"]
    assert ref["numbers"] == [2999, 0, 0] and [n[0] for n, _ in ref["previous"]] == list(range(2998, 2966, -1))


@pytest.mark.parametrize("order", [(0, 1, 2, 3), (0, 2, 1, 3)])
def test_a_width_mate_centres_two_parts(tmp_path, order):
    """Two cylinders side by side, each named by its two caps: their middle planes are the same. Both orders are in files."""
    def width(second: int) -> bytes:
        faces = [[(1, 0), (1, 1), (2, 0), (2, second)][i] for i in order]
        return _tag(b"moMateWidth") + _text("Width1") + b"".join(_text(_cap(e)) + _text(f"cyl-{i}@asm") for i, e in faces)
    refs = [_ref("cyl", "part"), _ref("cyl", "part", 2, at=(200, 0, 0))]
    r = S.call("open_part", {"path": _cylinders(tmp_path, width(1), refs)}, "ui")
    assert [m["type"] for m in r["model"]["mates"]] == ["width"] and not r["model"]["errors"] and "warning" not in r
    S.call("move_component", {"name": "cyl-2", "position": [200, 12, 0]})
    assert S.APP.asm.component("cyl-2").x[4] == pytest.approx(0, abs=1e-6)  # (solving brings it back)
    S.call("close_document", {})
    r = S.call("open_part", {"path": _cylinders(tmp_path, width(0), refs)}, "ui")  # (one face named twice)
    assert r["model"]["mates"] == [] and r["warning"] == "0 of 1 mates imported"


def test_a_mate_inside_a_subassembly(tmp_path):
    """Its path names every level; the names it held come again as text, which is no mate."""
    from test_open_feedback import _good_part
    _good_part(tmp_path, "cyl")
    mates = (_tag(b"moMateCoincident") + _text("Coincident1") + _text(_cap(1)) + _text("group-1@asm/cyl-2@group") + _text("cyl-2")
             + _text("group-1") + _text(_cap(0)) + _text("cyl-1@asm") + _text("Coincident2") + _text("Front@cyl-1@asm"))
    path = _write(tmp_path / "asm.SLDASM", _xml({"a": "asm.SLDASM", "g": "group.SLDASM", "p": "cyl.SLDPRT"}, [
        ("part", "p", {}, []), ("group", "g", {}, [_ref("cyl", "part", 2, at=(0, 5, 0))]),
        ("top", "a", {}, [_ref("group", "group", at=(0, 5, 0)), _ref("cyl", "part", at=(0, 40, 0))])]),
        **{"Contents/Config-0-MatesList": mates})
    r = S.call("open_part", {"path": path}, "ui")
    assert [(m["name"], m["a"]["component"], m["b"]["component"]) for m in r["model"]["mates"]] == [
        ("Coincident1", "group-1/cyl-2", "cyl-1"), ("Coincident2", "cyl-1", "(assembly)")]


def _placed(at: tuple, scale=1.0) -> bytes:
    return struct.pack("<IIB13d", 0, 1, 1, 1, 0, 0, 0, 1, 0, 0, 0, 1, *(v / 1000 for v in at), scale)


@pytest.mark.parametrize("third,scale,count", [((90, 0, 0), 1, 1), ((0, 30, 0), 1, 0), ((90, 0, 0), 2, 0)])
def test_a_renamed_component_is_found_where_it_was(tmp_path, third, scale, count):
    """A mate names a component as it was called before, and where it is: the only one there is meant, never one of two."""
    mates = (_tag(b"moMateCoincident") + _text("Coincident1") + _text(_cap(1)) + _text("cyl-1@asm") + b"\x01" + _text(_cap(0))
             + _text("old-7@asm") + _placed((0, 30, 0), scale))
    path = _cylinders(tmp_path, mates, [_ref("cyl", "part"), _ref("cyl", "part", 2, at=(0, 30, 0)), _ref("cyl", "part", 3, at=third)])
    r = S.call("open_part", {"path": path}, "ui")
    assert [m["b"]["component"] for m in r["model"]["mates"]] == ["cyl-2"] * count
    assert count or "mate Coincident1: old-7 not placed with a body" in r["notes"]


def test_only_a_sibling_that_is_alone_takes_an_old_name():
    from openswx.core.assembly import Component
    def at(name, x, turn=0.0):
        return Component(name, {}, None, [0, 0, turn, x, 0, 0], True)
    axes = (0, 1, 0, -1, 0, 0, 0, 0, 1)  # its X axis along Y: a quarter turn about Z
    parts = [at("other-1/new-1", 25, math.pi / 2), at("group-1/new-1", 25, math.pi / 2), at("group-1/new-2", 25)]
    find = support._Renamed(parts)
    place = (*axes, 0.025, 0, 0, 1)
    assert find.name("group-1/old-1", place) == "group-1/new-1" and find.name("old-1", place) == "old-1"
    assert find.name("group-1/new-2", place) == "group-1/new-2"  # (a component has that name)
    assert support._Renamed([*parts, at("group-1/new-3", 25, math.pi / 2)]).name("group-1/old-1", place) == "group-1/old-1"
    assert find.name("group-1/old-1", (*axes, float("nan"), 0, 0, 1)) == "group-1/old-1"


def test_a_face_made_from_another_one_is_told_from_it():
    """Code 55 and the feature that made it come first in a derived face's number."""
    text = _tag(b"moMateCoincident") + _text("Coincident1") + _text("moDerivedSurfIdRep_c,31,<moEndFaceSurfIdRep_c,32,0,0>, ")
    with pytest.MonkeyPatch.context() as m:
        m.setattr(sldprt, "read_streams", lambda p: {"Contents/Config-0-MatesList": text + _text("cyl-1@asm")})
        [ref] = sldprt.assembly_mates("a.SLDASM")[0]["refs"]
    assert (ref["derived"], ref["numbers"], ref["previous"]) == (31, [32, 0, 0], [])


def test_of_two_files_of_one_name_in_subfolders_the_first_is_taken(tmp_path):
    for sub, case in (("one", "cut_blind8"), ("two", "cut_thru")):
        (tmp_path / sub).mkdir()
        _part(tmp_path / sub, "block", {0: case})
    first = next(tmp_path.rglob("block.SLDPRT")).parent.name
    r = S.call("open_part", {"path": _one(tmp_path, _ref("block", "part"), {})}, "ui")
    assert _volumes() == {"block-1": pytest.approx({"one": BLIND, "two": THROUGH}[first])} and "warning" not in r


# ------------------------------------------------------------------------------------------- cuts made in an assembly


def _named(text: str) -> bytes:
    return b"\xff\xfe\xff" + bytes([len(text)]) + text.encode("utf-16-le")


def _cut(number: int, name: str, body: str) -> bytes:
    """The record of one component that a cut goes through: its id, a class reference, its name, then the body left of it."""
    return struct.pack("<IH", number, 0x800f) + _named(name) + b"moReplaceBodyPosition_c" + bytes(26) + _named(body)


BODY = "Config-3_caBodyPartition_00000000000ABC12"


def _cut_group(folder: Path, record: bytes, bodies: dict, listed=True, scope=True, group="group.SLDASM", name="asm") -> str:
    """An assembly with a group of two blind blocks, `record` in the group's own file, and one block beside
    it. listed: whether the outer file has the group's components too. scope: whether the group says it has cuts."""
    _part(folder, "block", {0: "cut_blind8"})
    refs = [_ref("block", "part", 1, swID="12"), _ref("block", "part", 2, at=(200, 0, 0), swID="15")]
    says = {**_config("Cut", 3), **({"swAssemblyFeatureEffectedComponents": "p"} if scope else {})}
    _write(folder / Path(group).name, _xml({"g": "group.SLDASM", "p": "block.SLDPRT"}, [("part", "p", {}, []), ("group", "g", says, refs)],
                                           [(3, "Cut", "group", True)]),
           **{"Contents/Config-3-Attachment": record, **{"Attachments/" + k: v for k, v in bodies.items()}})
    return _write(folder / f"{name}.SLDASM", _xml({"a": f"{name}.SLDASM", "g": group, "p": "block.SLDPRT"}, [
        ("part", "p", {}, []), ("group", "g", says, refs if listed else []),
        ("top", "a", {}, [_ref("group", "group", **_config("Cut", 9)), _ref("block", "part", 2, at=(0, 200, 0), swID="15")])]))


@pytest.mark.parametrize("listed", [True, False])
def test_a_cut_made_in_an_assembly_is_only_in_the_component_it_goes_through(tmp_path, listed):
    """The cut is in the subassembly's own file, also when the outer one lists the components."""
    path = _cut_group(tmp_path, _cut(15, "block-2", BODY), {BODY: _partition("cut_thru")}, listed)
    r = S.call("open_part", {"path": path}, "ui")
    want = {"group-1/block-1": pytest.approx(BLIND), "group-1/block-2": pytest.approx(THROUGH), "block-2": pytest.approx(BLIND)}
    assert _volumes() == want and "warning" not in r
    assert [b["qty"] for b in S.call("assembly_bom", {})["bom"]] == [2, 1]  # (cut or not, it is the same part: two in the group)
    saved = S.call("save_part", {"path": str(tmp_path / "kept.oswasm")})["saved"]
    S.call("close_document", {})
    S.call("open_part", {"path": saved})
    assert _volumes() == want


@pytest.mark.parametrize("record", [_cut(12, "block-2", BODY), _cut(15, "block-1", BODY), _cut(15, "block-2", BODY.replace("-3_", "-9_")),
                                    _cut(12, "block-1", "x") + _cut(15, "block-2", BODY), _cut(15, "block-2", BODY)[:-9], b""])
def test_a_record_that_names_no_single_component_changes_nothing(tmp_path, record):
    r = S.call("open_part", {"path": _cut_group(tmp_path, record, {BODY: _partition("cut_thru")})}, "ui")
    assert list(_volumes().values()) == pytest.approx([BLIND] * 3) and "warning" not in r


@pytest.mark.parametrize("case", ["missing", "damaged", "two bodies"])
def test_a_component_whose_cut_cannot_be_read_is_shown_whole(tmp_path, case):
    other = BODY.replace("C12", "C13")
    record = _cut(15, "block-2", BODY) + (_cut(15, "block-2", other) if case == "two bodies" else b"")
    bodies = {"missing": {}, "damaged": {BODY: _partition("cut_thru")[:2000]},
              "two bodies": {BODY: _partition("cut_thru"), other: _partition("cut_blind8")}}[case]
    r = S.call("open_part", {"path": _cut_group(tmp_path, record, bodies)}, "ui")
    assert list(_volumes().values()) == pytest.approx([BLIND] * 3)
    assert r["warning"] == "1 component is shown whole, because a cut made in the assembly could not be read: group-1/block-2"
    assert [c.get("import_issue") for c in r["model"]["components"]] == [None, "An assembly cut is missing", None]


def test_a_body_that_does_not_build_leaves_the_component_whole(tmp_path, monkeypatch):
    real = support._read_foreign

    def read(path, config):
        if path.endswith(".x_b"):
            raise support.DocumentError("no")
        return real(path, config)
    monkeypatch.setattr(support, "_read_foreign", read)
    r = S.call("open_part", {"path": _cut_group(tmp_path, _cut(15, "block-2", BODY), {BODY: _partition("cut_thru")})}, "ui")
    assert list(_volumes().values()) == pytest.approx([BLIND] * 3) and "group-1/block-2" in r["warning"]


def test_only_files_with_cuts_are_read_for_them_and_each_once(tmp_path, monkeypatch):
    path = _cut_group(tmp_path, _cut(15, "block-2", BODY), {BODY: _partition("cut_thru")}, scope=False)
    read = []
    real = sldprt.read_streams
    monkeypatch.setattr(sldprt, "read_streams", lambda p, *a: read.append(Path(p).name) or real(p, *a))
    S.call("open_part", {"path": path})
    assert "group.SLDASM" not in read and list(_volumes().values()) == pytest.approx([BLIND] * 3)
    path = _cut_group(tmp_path, _cut(15, "block-2", BODY), {BODY: _partition("cut_thru")}, name="other")
    read.clear()
    S.call("open_part", {"path": path})
    assert read.count("group.SLDASM") == 1


def test_a_cut_in_a_file_on_a_share_waits_for_the_user(tmp_path, share):  # noqa: F811
    """All the components are on this computer; only the file that has the cut is on the share."""
    mine = tmp_path / "mine"
    mine.mkdir()
    path = _cut_group(mine, _cut(15, "block-2", BODY), {BODY: _partition("cut_thru")}, group=HOST + "/group.SLDASM")
    (mine / "group.SLDASM").replace(share.folder / "group.SLDASM")
    share.touched.clear()
    asked = S.call("open_part", {"path": path}, "ui")
    name = "\\\\nowhere.invalid\\parts"
    assert asked["shares"] == [{"share": name, "files": 1, "examples": ["group.SLDASM"]}] and share.touched == []
    r = S.call("open_part", {"path": path, "network_shares": {name: "skip"}}, "ui")
    assert "the cuts made in group-1 are not shown: " in r["warning"] and share.touched == []
    assert list(_volumes().values()) == pytest.approx([BLIND] * 3)
    S.call("open_part", {"path": path, "network_shares": {name: "once"}}, "ui")
    assert _volumes()["group-1/block-2"] == pytest.approx(THROUGH)


def test_the_list_of_cuts_has_a_limit(tmp_path, monkeypatch):
    path = _cut_group(tmp_path, _cut(15, "block-2", BODY), {BODY: _partition("cut_thru")})
    monkeypatch.setattr(limits, "MAX_CUT_LIST", 50)
    r = S.call("open_part", {"path": path}, "ui")
    assert "the cuts made in group-1 are not shown: the list of cut components holds" in r["warning"]
    assert list(_volumes().values()) == pytest.approx([BLIND] * 3)


def test_the_bodies_of_cuts_count_together(tmp_path, monkeypatch):
    """All that is unpacked for one assembly has one limit; a component past it is shown whole."""
    bodies = {BODY: _partition("cut_thru"), BODY.replace("C12", "C13"): _partition("cut_thru")}
    size = sum(len(b["data"]) for b in sldprt.parasolid_blocks({"Partition": bodies[BODY]}))
    path = _cut_group(tmp_path, b"".join(_cut(n, f"block-{k}", b) for n, k, b in zip((12, 15), (1, 2), bodies)), bodies)
    S.call("open_part", {"path": path})
    assert list(_volumes().values()) == pytest.approx([THROUGH, THROUGH, BLIND])
    monkeypatch.setattr(limits, "MAX_EMBEDDED", int(1.5 * size))
    r = S.call("open_part", {"path": path}, "ui")
    assert list(_volumes().values()) == pytest.approx([THROUGH, BLIND, BLIND]) and "group-1/block-2" in r["warning"]


# --------------------------------------------------------------------------------------------- a part of sketches only


def test_a_part_of_sketches_only_opens_with_its_history(tmp_path, monkeypatch):
    """It has no body to compare the history with, which is told by the kind of error and not by its words."""
    from openswx.core.document import PartDocument
    from openswx.exchange import sw_rebuild, sw_tree
    path = _sw_part(tmp_path, "ext_mid")
    tree = sw_tree.read_tree(path, None)

    def none(path, config=None):
        raise sldprt.EmptyPartition("other words")
    monkeypatch.setattr(sldprt, "read_sldprt", none)
    with pytest.raises(sldprt.EmptyPartition):  # (its extrusion made a body, which is missing)
        sw_rebuild.rebuild._rebuild(path, PartDocument("p"), None, 60, trust_built=False)
    monkeypatch.setattr(sw_tree, "read_tree", lambda *a: [f for f in tree if f.get("cls") == "moProfileFeature_c"])
    doc = PartDocument("q")
    sw_rebuild.rebuild._rebuild(path, doc, None, 60, trust_built=False)
    assert [f["type"] for f in doc.features] == ["sketch"] and doc.body is None
