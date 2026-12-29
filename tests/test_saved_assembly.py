"""SOLIDWORKS assemblies open as they were saved: the configuration, virtual components, what is hidden, suppressed or left
out of the bill of materials, and components whose part has no body stored."""

import csv
import json
import math
import struct
from pathlib import Path

import pytest
from build123d import import_step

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


def test_the_mark_of_a_part_without_a_body_goes_when_it_gets_one(tmp_path):
    _part(tmp_path, "block", {0: "cut_thru"})
    _part(tmp_path, "ghost", {0: ""})
    S.call("open_part", {"path": _write(tmp_path / "asm.SLDASM", _xml({"a": "asm.SLDASM", "p": "block.SLDPRT", "g": "ghost.SLDPRT"}, [
        ("part", "p", {}, []), ("ghost", "g", {}, []), ("top", "a", {}, [_ref("block", "part"), _ref("ghost", "ghost")])]))})
    assert S.call("get_model", {})["components"][1]["import_issue"] == "No stored body"
    S.call("edit_in_context", {"component": "ghost-1"})
    sketch = S.call("create_sketch", {"plane": "Top"})["sketch"]
    S.call("sketch_rectangle", {"sketch": sketch, "corner1": [0, 0], "corner2": [10, 10]})
    S.call("extrude", {"sketch": sketch, "depth": 5})
    assert "import_issue" not in S.call("return_to_assembly", {})["components"][1] and _volumes()["ghost-1"] == pytest.approx(500)


def _with_a_sheet(folder: Path, monkeypatch) -> None:
    """The block, and 50 mm above it a sheet of 10 x 20 mm that is a component of its own."""
    from build123d import Face
    _part(folder, "block", {0: "cut_thru"})
    _part(folder, "sheet", {0: "cut_thru"})
    real = support._read_foreign
    monkeypatch.setattr(support, "_read_foreign", lambda path, config: (Face.make_rect(10, 20), []) if Path(path).stem == "sheet" else real(path, config))
    S.call("open_part", {"path": _write(folder / "asm.SLDASM", _xml({"a": "asm.SLDASM", "p": "block.SLDPRT", "s": "sheet.SLDPRT"}, [
        ("part", "p", {}, []), ("sheet", "s", {}, []), ("top", "a", {}, [_ref("block", "part"), _ref("sheet", "sheet", at=(0, 0, 50))])]))})


@pytest.mark.parametrize("ext", ["step", "iges", "brep", "stl", "glb"])
def test_a_component_of_surfaces_is_exported(tmp_path, monkeypatch, ext):
    _with_a_sheet(tmp_path, monkeypatch)
    r = S.call("export_file", {"path": str(tmp_path / f"out.{ext}")})
    assert "warning" not in r
    if ext in ("step", "brep", "iges"):
        from build123d import import_brep, import_step
        out = support._read_iges(r["exported"])[0] if ext == "iges" else (import_step if ext == "step" else import_brep)(r["exported"])
        assert sum(f.area for f in out.faces()) - sum(f.area for s in out.solids() for f in s.faces()) == pytest.approx(200)
        assert max(f.center().Z for f in out.faces()) == pytest.approx(50)
    elif ext == "stl":  # (80 bytes, the count of triangles, 50 bytes for each: normal and corners; two of them are the sheet)
        raw = Path(r["exported"]).read_bytes()
        n = struct.unpack_from("<I", raw, 80)[0]
        assert sum(raw[84 + 50 * k:134 + 50 * k][20:24] == struct.pack("<f", 50) for k in range(n)) == 2
    else:  # (without the sheet there are two triangles less)
        import json

        def corners(path) -> int:
            raw = Path(path).read_bytes()
            data = json.loads(raw[20:20 + struct.unpack_from("<I", raw, 12)[0]])
            return sum(data["accessors"][p["indices"]]["count"] for m in data["meshes"] for p in m["primitives"])
        S.call("delete_component", {"name": "sheet-1"})
        assert corners(r["exported"]) - corners(S.call("export_file", {"path": str(tmp_path / "less.glb")})["exported"]) == 6


def test_what_uses_solids_names_the_components_of_surfaces(tmp_path, monkeypatch):
    _with_a_sheet(tmp_path, monkeypatch)
    said = "1 component is left out, having surfaces and no solid: sheet-1"
    for command, args in (("export_file", {"path": str(tmp_path / "out.x_t")}), ("export_file", {"path": str(tmp_path / "out.3mf")}),
                          ("check_interference", {}), ("section_view", {}), ("section_properties", {}), ("create_drawing", {}),
                          ("drawing_new", {}), ("drawing_add_view", {"orientation": "top", "x": 50, "y": 50}), ("defeature", {})):
        assert S.call(command, args)["warning"] == said, command
    assert "warning" not in S.call("section_view", {})  # (the simplified part is the active document now)


def test_components_share_the_colours_they_do_not_change(tmp_path, monkeypatch):
    """What is as long as the part has faces is in memory once, and still each component's list is its own."""
    path = _two_configurations(tmp_path)
    _part(tmp_path, "block", {0: "cut_thru"})
    real = support._sw_properties

    def coloured(part, *args):
        real(part, *args)
        part.appearance["faces"] = [{"index": 0, "ref": {"kind": "face"}, "color": "#ff0000"}]
    monkeypatch.setattr(support, "_sw_properties", coloured)
    S.call("open_part", {"path": path})
    a, b = (c.part["appearance"]["faces"] for c in S.APP.asm.components)
    assert a is not b and a[0] is b[0]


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


def test_a_subassembly_in_its_own_file_hands_its_hidden_state_down(tmp_path):
    _part(tmp_path, "block", {0: "cut_thru"})
    _write(tmp_path / "group.SLDASM", _xml({"g": "group.SLDASM", "p": "block.SLDPRT"},
                                           [("part", "p", {}, []), ("group", "g", {}, [_ref("block", "part")])]))
    path = _write(tmp_path / "asm.SLDASM", _xml({"a": "asm.SLDASM", "g": "group.SLDASM"}, [
        ("group", "g", {}, []), ("top", "a", {}, [_ref("group", "group", swHidden="YES"), _ref("group", "group", 2)])]))
    m = S.call("open_part", {"path": path})["model"]
    assert [c["name"] for c in m["components"]] == ["group-1/block-1", "group-2/block-1"]
    assert m["hidden_components"] == ["group-1/block-1"]


def test_one_embedded_document_has_the_limits_of_a_file(tmp_path, monkeypatch):
    """Also when all of them together may be larger."""
    pin = _sw_package({"Contents/Config-0-Partition": _partition("cut_thru")})
    inner = _sw_package({"VirtualComp/Pin-sldprt": pin, **{f"x{i}": bytes(100_000) for i in range(4)}})
    top = tmp_path / "top.SLDASM"
    top.write_bytes(_sw_package({"VirtualComp/Sub-sldasm": inner}))
    names = ("Sub^top.SLDASM", "Pin^Sub.SLDPRT")
    assert Path(sldprt.Embedded(tmp_path).file(str(top), names)).read_bytes() == pin
    monkeypatch.setattr(limits, "MAX_TOTAL", 300_000)
    monkeypatch.setattr(limits, "MAX_EMBEDDED", 1_200_000)
    with pytest.raises(ValueError, match="more than 300000 bytes"):
        sldprt.Embedded(tmp_path).file(str(top), names)
    monkeypatch.setattr(limits, "MAX_TOTAL", 1000)
    with pytest.raises(ValueError, match="more than 1000 bytes"):
        sldprt.Embedded(tmp_path).cut("Attachments/Config-0_caBodyPartition_1", _partition("cut_thru"))


def test_a_file_is_read_once_for_all_its_configurations(tmp_path, monkeypatch):
    """1,000 names that it does not have: one read, and a few notes with short names."""
    _part(tmp_path, "block", {0: "cut_thru"})
    _write(tmp_path / "group.SLDASM", _xml({"g": "group.SLDASM", "p": "block.SLDPRT"},
                                           [("part", "p", {}, []), ("group", "g", {}, [_ref("block", "part")])], [(0, "Only", "group", True)]))
    n = 1000
    path = _write(tmp_path / "asm.SLDASM", _xml({"a": "asm.SLDASM", "g": "group.SLDASM"}, [
        ("group", "g", {}, []), ("top", "a", {}, [_ref("group", "group", i + 1, swConfigurationName=f"{i}" + "x" * 200) for i in range(n)])]))
    read = []
    real = sldprt.read_streams
    monkeypatch.setattr(sldprt, "read_streams", lambda p, *a: read.append(Path(p).name) or real(p, *a))
    looked = []
    refs = sldprt._TreeFile.parts
    monkeypatch.setattr(sldprt._TreeFile, "parts", lambda self, m: looked.append(self) or refs(self, m))
    tree = sldprt.assembly_tree(path)
    assert len(tree["components"]) == n and sorted(read) == ["asm.SLDASM", "group.SLDASM"]
    assert len({id(f) for f in looked}) == 2  # (and what a use asks of the file is worked out once)
    assert len(tree["notes"]) == 6 and tree["notes"][5] == "and 995 more like these" and max(map(len, tree["notes"])) < 200
    monkeypatch.setattr(limits, "MAX_TREE_XML", (tmp_path / "asm.SLDASM").stat().st_size)
    with pytest.raises(ValueError, match="bytes of XML"):
        sldprt.assembly_tree(path)


def _cancelled(monkeypatch, after: int) -> list:
    """Cancel is pressed after so many reports of progress."""
    from openswx.system import jobs
    calls = []

    def progress(*args):
        calls.append(args)
        if len(calls) > after:
            raise jobs.Cancelled("cancelled")
    monkeypatch.setattr(jobs, "progress", progress)
    return calls


def test_the_cuts_of_many_configurations_are_read_once_and_can_be_cancelled(tmp_path, monkeypatch):
    from openswx.system import jobs
    _part(tmp_path, "block", {0: "cut_thru"})
    _write(tmp_path / "group.SLDASM", _xml({}, []))
    says = {"swAssemblyFeatureEffectedComponents": "p"}
    path = _write(tmp_path / "asm.SLDASM", _xml({"a": "asm.SLDASM", "g": "group.SLDASM", "p": "block.SLDPRT"}, [
        ("part", "p", {}, []), *((f"m{i}", "g", {**says, "swConfigurationId": i}, [_ref("block", "part", swID="1")]) for i in range(100)),
        ("top", "a", {}, [_ref("group", f"m{i}", i + 1) for i in range(100)])]))
    tree = sldprt.assembly_tree(path)
    read = []
    real = sldprt.read_streams
    monkeypatch.setattr(sldprt, "read_streams", lambda p, *a: read.append(Path(p).name) or real(p, *a))
    assert support._assembly_cuts(Path(path), tree, sldprt.Embedded(tmp_path)) == ({}, []) and read == ["group.SLDASM"]
    with monkeypatch.context() as m:
        calls = _cancelled(m, after=10)
        with pytest.raises(jobs.Cancelled):
            support._assembly_cuts(Path(path), tree, sldprt.Embedded(tmp_path))
        assert len(calls) == 11
        with pytest.raises(jobs.Cancelled):
            sldprt.assembly_tree(path)


def test_only_what_is_read_again_counts_for_the_whole_assembly(tmp_path, monkeypatch):
    """Any number of files opens; a part that is read once more, for its other configuration, counts."""
    import os
    path = _write(tmp_path / "asm.SLDASM", _xml({"a": "asm.SLDASM", "p": "block.SLDPRT"}, [
        ("one", "p", _config("One", 0), []), ("two", "p", _config("Two", 1), []),
        ("top", "a", {}, [_ref("block", "one"), _ref("block", "two", 2)])]))
    _part(tmp_path, "block", {0: "cut_thru", 1: "cut_blind8"})
    assert len(S.call("open_part", {"path": path})["model"]["components"]) == 2
    monkeypatch.setattr(limits, "MAX_OPENED", 100)
    r = S.call("open_part", {"path": path}, "ui")
    assert len(r["model"]["components"]) == 1 and "1 of 2 components could not be opened" in r["warning"]
    assert "over the limit" in r["warning"]
    docs = sldprt.Embedded(tmp_path / "scratch")
    docs.read(str(tmp_path / "block.SLDPRT"))
    os.link(tmp_path / "block.SLDPRT", tmp_path / "other.SLDPRT")  # (the same file under another name)
    for name in ("other.SLDPRT", "BLOCK.SLDPRT" if os.name == "nt" else "block.SLDPRT"):
        with pytest.raises(ValueError, match="over the limit"):
            docs.read(str(tmp_path / name))


def test_documents_in_an_assembly_count_from_the_first_read(tmp_path, monkeypatch):
    """A small file can hold many of them, and each can unpack to much."""
    monkeypatch.setattr(limits, "MAX_OPENED", 100)
    (tmp_path / "0-0.sldprt").write_bytes(_sw_package({"x": bytes(200)}))
    with pytest.raises(ValueError, match="over the limit"):
        sldprt.Embedded(tmp_path).read(str(tmp_path / "0-0.sldprt"))


def test_the_number_of_documents_in_an_assembly_has_a_limit(tmp_path, monkeypatch):
    from openswx.system import jobs
    monkeypatch.setattr(limits, "MAX_EMBEDDED_COUNT", 5)
    for n in (5, 6):
        (tmp_path / f"{n}.SLDASM").write_bytes(_sw_package({f"VirtualComp/P{i}-sldprt": b"x" for i in range(n)}))
        (tmp_path / f"s{n}").mkdir()
    five = sldprt.Embedded(tmp_path / "s5")
    assert Path(five.file(str(tmp_path / "5.SLDASM"), ("P4^5.SLDPRT",))).read_bytes() == b"x"
    six = sldprt.Embedded(tmp_path / "s6")
    read = []
    real = sldprt.read_streams
    monkeypatch.setattr(sldprt, "read_streams", lambda p, *a: read.append(p) or real(p, *a))
    for name in ("P0^6.SLDPRT", "P1^6.SLDPRT"):
        with pytest.raises(ValueError, match="more than 5 documents"):
            six.file(str(tmp_path / "6.SLDASM"), (name,))
    assert len(read) == 1 and list((tmp_path / "s6").iterdir()) == []
    (tmp_path / "s").mkdir()
    _cancelled(monkeypatch, after=2)
    with pytest.raises(jobs.Cancelled):
        sldprt.Embedded(tmp_path / "s").file(str(tmp_path / "5.SLDASM"), ("P4^5.SLDPRT",))
    assert len(list((tmp_path / "s").iterdir())) == 2


def test_the_bodies_kept_for_cuts_have_a_limit_together(tmp_path, monkeypatch):
    """Two subassemblies with a cut each: past the limit, the second's parts are shown whole, and that is said."""
    _part(tmp_path, "block", {0: "cut_blind8"})
    body = _partition("cut_thru")
    says = {**_config("Cut", 3), "swAssemblyFeatureEffectedComponents": "p"}
    for g in ("one", "two"):
        _write(tmp_path / f"{g}.SLDASM", _xml({}, []), **{"Contents/Config-3-Attachment": _cut(12, "block-1", BODY), "Attachments/" + BODY: body})
    path = _write(tmp_path / "asm.SLDASM", _xml({"a": "asm.SLDASM", "1": "one.SLDASM", "2": "two.SLDASM", "p": "block.SLDPRT"}, [
        ("part", "p", {}, []), *((g, k, says, [_ref("block", "part", swID="12")]) for g, k in (("one", "1"), ("two", "2"))),
        ("top", "a", {}, [_ref("one", "one"), _ref("two", "two")])]))
    for most, second in ((2 * len(body), THROUGH), (2 * len(body) - 1, BLIND)):
        monkeypatch.setattr(limits, "MAX_CUT_BODIES", most)
        r = S.call("open_part", {"path": path}, "ui")
        assert list(_volumes().values()) == pytest.approx([THROUGH, second])
        assert ("the cuts made in two-1 are not shown" in r.get("warning", "")) == (second == BLIND)


def test_the_names_of_stored_bodies_are_gone_through_once(tmp_path):
    streams = {**{f"Attachments/Config-{c}_caBodyPartition_{i}": b"" for c in (0, 1, 10) for i in range(c + 1)}, "Attachments/x": b""}
    stored = sldprt.cut_streams(streams)
    assert {c: len(names) for c, names in stored.items()} == {"0": 1, "1": 2, "10": 11}
    for c, n in ((0, 1), (1, 2), (10, 11), (2, 0)):
        assert sldprt.assembly_cuts(streams, c, set()) == sldprt.assembly_cuts({}, c, set(), stored=stored) == ({}, n)
    assert len(stored["1"]) == 2


def test_the_names_of_all_components_have_a_limit_together(tmp_path, monkeypatch):
    path = _write(tmp_path / "asm.SLDASM", _xml({"a": "asm.SLDASM", "p": "block.SLDPRT"}, [
        ("part", "p", {}, []), ("top", "a", {}, [_ref("block", "part", i) for i in range(1, 4)])]))
    monkeypatch.setattr(limits, "MAX_ALL_NAMES", 3 * len("block-1"))
    assert len(sldprt.assembly_tree(path)["components"]) == 3
    monkeypatch.setattr(limits, "MAX_ALL_NAMES", 3 * len("block-1") - 1)
    with pytest.raises(ValueError, match="names of the assembly's components"):
        sldprt.assembly_tree(path)


def test_a_virtual_component_that_is_not_there_is_looked_for_once(tmp_path, monkeypatch):
    top = tmp_path / "top.SLDASM"
    top.write_bytes(_sw_package({f"VirtualComp/{i}-sldprt": b"x" for i in range(20)}))
    docs = sldprt.Embedded(tmp_path)
    calls = []
    for name in ("_one", "_own_name"):
        real = getattr(sldprt.Embedded, name)
        monkeypatch.setattr(sldprt.Embedded, name, lambda *a, name=name, real=real: calls.append(name) or real(*a))
    for _ in range(3):
        with pytest.raises(ValueError, match="the virtual component Pin is not stored"):
            docs.file(str(top), ("Pin^top.SLDPRT",))
    assert calls == ["_one"] + ["_own_name"] * 20
    with pytest.raises(ValueError, match="not stored"):  # (another name: the documents are not read again)
        docs.file(str(top), ("Nut^top.SLDPRT",))
    assert calls[21:] == ["_one"]
    with pytest.raises(ValueError, match="longer than 1000"):
        docs.file(str(top), ("P" * 1001,))


def test_what_unpacked_the_documents_is_let_go(tmp_path):
    import gc
    import weakref
    docs = sldprt.Embedded(tmp_path)
    (tmp_path / "top.SLDASM").write_bytes(_sw_package({"VirtualComp/Pi-sldprt": _sw_package({"nothing": b"x"})}))
    with pytest.raises(ValueError):
        docs.file(str(tmp_path / "top.SLDASM"), ("Pin^top.SLDPRT",))
    gone = weakref.ref(docs)
    del docs
    gc.collect()
    assert gone() is None


def test_the_length_of_a_components_name_has_a_limit(tmp_path):
    """With the names of the subassemblies it is in."""
    def tree(name: str) -> str:
        return _write(tmp_path / "asm.SLDASM", _xml({"a": "asm.SLDASM", "g": "group.SLDASM", "p": "block.SLDPRT"}, [
            ("part", "p", {}, []), ("group", "g", {}, [_ref("block", "part")]), ("top", "a", {}, [_ref(name, "group")])]))
    [c] = sldprt.assembly_tree(tree("A" * (4096 - len("-1/block-1"))))["components"]
    assert len(c["name"]) == 4096
    with pytest.raises(ValueError, match="longer than 4096"):
        sldprt.assembly_tree(tree("A" * 4096))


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


def _bom() -> list[tuple]:
    return [(r["part"], r["qty"]) for r in S.call("assembly_bom", {})["bom"]]


def _kept(folder: Path) -> None:
    """The open assembly, saved, closed and opened again."""
    saved = S.call("save_part", {"path": str(folder / "kept.oswasm")})["saved"]
    S.call("close_document", {})
    S.call("open_part", {"path": saved})


def _same_named(folder: Path, bodies=("cut_thru", "cut_blind8")) -> str:
    """a/plate.SLDPRT twice and b/plate.SLDPRT, another part, twice: once left out of the bill of materials, as is tool."""
    for sub, body in zip("ab", bodies):
        (folder / sub).mkdir()
        _part(folder / sub, "plate", {0: body})
    _part(folder, "tool", {0: "cut_thru"})
    files = {"t": "asm.SLDASM", "a": str(folder / "a" / "plate.SLDPRT"), "b": str(folder / "b" / "plate.SLDPRT"), "x": "tool.SLDPRT"}
    out = {"swExcludeFromBOM": "YES"}
    return _write(folder / "asm.SLDASM", _xml(files, [
        ("one", "a", {}, []), ("two", "b", {}, []), ("tool", "x", {}, []),
        ("top", "t", {}, [_ref("tool", "tool", **out), _ref("plate", "one", at=(0, 0, 100)), _ref("plate", "two", 2, at=(0, 0, 200)),
                          _ref("plate", "one", 3, at=(0, 0, 300)), _ref("plate", "two", 4, at=(0, 0, 400), **out)])]))


def test_two_files_of_one_name_and_a_part_left_out_of_the_bom(tmp_path):
    S.call("open_part", {"path": _same_named(tmp_path)})
    for again in (False, True):
        if again:
            _kept(tmp_path)
        assert [c.name for c in S.APP.asm.components] == ["tool-1", "plate-1", "plate-2", "plate-3", "plate-4"]
        assert _bom() == [("plate", 2), ("plate (2)", 1)]
        assert [(p["part"], p["components"]) for p in S.call("build_guide", {})["parts"]] == [
            ("plate", ["plate-1", "plate-3"]), ("plate (2)", ["plate-2"])]
        S.call("drawing_new", {})
        view = S.call("drawing_add_view", {"orientation": "isometric", "x": 200, "y": 150})["view"]["id"]
        balloons = S.call("drawing_auto_balloon", {"view": view})["balloons"]
        assert len(balloons) == 2 and {b["component"] for b in balloons} <= {"plate-1", "plate-2", "plate-3"}
    from openswx.commands.build import _parts
    assert [p["doc"].body.volume for p in _parts(S.APP.asm)] == [pytest.approx(THROUGH), pytest.approx(BLIND)]


def test_two_files_of_one_name_without_a_body_are_two_parts(tmp_path):
    path = _same_named(tmp_path, ("", ""))
    _part(tmp_path / "b", "plate", {0: "", 1: ""})  # (another file: two of the same content count as one)
    _part(tmp_path, "tool", {0: "cut_thru"})
    S.call("open_part", {"path": path})
    assert _bom() == [("plate", 2), ("plate (2)", 1)]
    _kept(tmp_path)
    assert _bom() == [("plate", 2), ("plate (2)", 1)]


def test_a_virtual_part_counts_with_itself_and_not_with_a_file_of_its_name(tmp_path):
    """pin is stored in the assembly file, used twice; a file pin.SLDPRT beside it is another part."""
    _part(tmp_path, "pin", {0: "cut_blind8"})
    inside = _sw_package({"Contents/Config-0-Partition": _partition("cut_thru")})
    virtual = {"swIsVirtualComponent": "YES"}
    path = _write(tmp_path / "asm.SLDASM", _xml({"t": "asm.SLDASM", "v": "C:\\Temp\\pin.SLDPRT", "f": "pin.SLDPRT"}, [
        ("inside", "v", {}, []), ("file", "f", {}, []),
        ("top", "t", {}, [_ref("pin", "inside", **virtual), _ref("pin", "inside", 2, at=(0, 0, 100), **virtual),
                          _ref("pin", "file", 3, at=(0, 0, 200))])]), **{"VirtualComp/pin-sldprt": inside})
    S.call("open_part", {"path": path})
    assert _volumes() == {"pin-1": pytest.approx(THROUGH), "pin-2": pytest.approx(THROUGH), "pin-3": pytest.approx(BLIND)}
    assert _bom() == [("pin", 2), ("pin (2)", 1)]
    origins = [c.source.origin for c in S.APP.asm.components]
    S.call("close_document", {})
    S.call("open_part", {"path": path})  # (unpacked to another folder: the same part all the same)
    assert [c.source.origin for c in S.APP.asm.components] == origins
    _kept(tmp_path)
    assert _bom() == [("pin", 2), ("pin (2)", 1)]


def _insert(path) -> None:
    S.call("insert_component", {"source": str(path)})


def _project(folder: Path) -> Path:
    """proj/rig.oswasm of proj/block.SLDPRT."""
    folder.mkdir()
    _part(folder, "block", {0: "cut_thru"})
    S.call("new_assembly", {"name": "rig"})
    _insert(folder / "block.SLDPRT")
    S.call("save_part", {"path": str(folder / "rig.oswasm")})
    S.call("close_document", {})
    return folder


def test_a_solidworks_part_is_known_after_the_project_moved(tmp_path):
    moved = _project(tmp_path / "proj").rename(tmp_path / "proj_moved")
    S.call("open_part", {"path": str(moved / "rig.oswasm")})
    _insert(moved / "block.SLDPRT")
    assert _bom() == [("block", 2)]


def test_a_solidworks_part_changed_since_is_known_by_its_place(tmp_path):
    moved = _project(tmp_path / "proj").rename(tmp_path / "proj_moved")
    _part(moved, "block", {0: "cut_blind8"})
    (moved / "sub").mkdir()
    _part(moved / "sub", "block", {0: "", 1: "cut_thru"})
    S.call("open_part", {"path": str(moved / "rig.oswasm")})
    _insert(moved / "block.SLDPRT")
    assert _bom() == [("block", 2)]
    _part(moved / "sub", "block", {0: "cut_thru", 1: "cut_blind8"})
    _insert(moved / "sub" / "block.SLDPRT")
    assert _bom() == [("block", 2), ("block (2)", 1)]


def test_a_solidworks_part_put_in_again_has_its_number_again(tmp_path):
    _part(tmp_path, "block", {0: "cut_thru"})
    _part(tmp_path, "tool", {0: "cut_thru"})
    S.call("new_assembly", {"name": "rig"})
    for name in ("tool", "block"):
        _insert(tmp_path / f"{name}.SLDPRT")
    S.call("drawing_new", {})
    S.call("drawing_edit_bom", {"part": "block", "part_number": "B-1"})
    S.call("delete_component", {"name": "block-1"})
    _kept(tmp_path)
    _insert(tmp_path / "block.SLDPRT")
    assert [(r["part"], r["part_number"]) for r in S.call("drawing_info", {})["sheets"][0]["tables"][0]["rows"]] == [
        ("tool", "tool"), ("block", "B-1")]


def test_an_assembly_file_does_not_say_where_a_part_outside_its_folder_was(tmp_path):
    """Nor lets a guess be checked: the digest is of what the part file holds."""
    import hashlib
    _part(tmp_path, "block", {0: "cut_thru"})
    folder = tmp_path / "proj"
    folder.mkdir()
    S.call("new_assembly", {"name": "rig"})
    _insert(tmp_path / "block.SLDPRT")
    S.call("save_part", {"path": str(folder / "rig.oswasm")})
    kept = json.loads((folder / "rig.oswasm").read_text(encoding="utf-8"))["components"][0]
    assert kept["origin"] == hashlib.sha256((tmp_path / "block.SLDPRT").read_bytes()).hexdigest()[:32]
    assert "origin_at" not in kept and str(tmp_path.name) not in json.dumps({k: v for k, v in kept.items() if k != "part"})


@pytest.mark.parametrize("listed", [True, False])
def test_the_parts_of_a_subassembly_left_out_of_the_bom_are_left_out(tmp_path, listed):
    """Also when the outer file does not list them and the group's own file is read."""
    _part(tmp_path, "block", {0: "cut_thru"})
    inside = [_ref("block", "part"), _ref("block", "part", 2, at=(0, 0, 50))]
    _write(tmp_path / "group.SLDASM", _xml({"g": "group.SLDASM", "p": "block.SLDPRT"}, [("part", "p", {}, []), ("group", "g", {}, inside)]))
    path = _write(tmp_path / "asm.SLDASM", _xml({"t": "asm.SLDASM", "g": "group.SLDASM", "p": "block.SLDPRT"}, [
        ("part", "p", {}, []), ("group", "g", {}, inside if listed else []),
        ("top", "t", {}, [_ref("group", "group", swExcludeFromBOM="YES"), _ref("block", "part", 2, at=(0, 0, 100))])]))
    S.call("open_part", {"path": path})
    assert len(S.APP.asm.components) == 3 and _bom() == [("block", 1)]
    _kept(tmp_path)
    assert _bom() == [("block", 1)]


def _refs(*rows, start=1) -> list[str]:
    """(size, its id, attributes) for each component `flange`, 100 mm apart."""
    return [_ref("flange", f"m{i}", n, at=(0, 0, 100 * n), **_config(name, i), **more)
            for n, (name, i, *rest) in enumerate(rows, start) for more in [rest[0] if rest else {}]]


NPS1, NPS4 = ("NPS1", 2), ("NPS4", 7)  # flange: NPS1 has a hole 8 mm deep (BLIND), NPS4 one right through (THROUGH)


def _flanges(folder: Path, *rows, name="rig", sizes=(NPS1, NPS4)) -> str:
    """An assembly of components of flange.SLDPRT, a part in two sizes. A list among `rows` is a subassembly of its own."""
    _part(folder, "flange", {2: "cut_blind8", 7: "cut_thru"}, [(i, n, "YES" if i == 2 else "NO") for n, i in sizes])
    files = {"t": f"{name}.SLDASM", "p": "flange.SLDPRT", "g": "group.SLDASM"}
    models = [(f"m{i}", "p", _config(n, i), []) for n, i in sizes]
    top = [r for r in rows if not isinstance(r, list)]
    inside = [r for r in rows if isinstance(r, list)]
    refs = _refs(*top)
    for r in inside:
        models.append(("group", "g", {}, _refs(*r)))
        refs.append(_ref("group", "group", at=(500, 0, 0)))
    return _write(folder / f"{name}.SLDASM", _xml(files, [*models, ("top", "t", {}, refs)]))


def _built(folder: Path) -> dict:
    """{part: (quantity, the volume of the body in its .step)} as `build_files` wrote them."""
    r = S.call("build_files", {"folder": str(folder)})
    assert not r["failed"]
    with open(folder / "parts.csv", encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    steps = {row["Part"]: next(n for n in r["files"] if n.endswith(".step") and n in row["Files"]) for row in rows}
    assert len(set(steps.values())) == len(rows)
    return {row["Part"]: (int(row["Quantity"]), pytest.approx(import_step(folder / steps[row["Part"]]).volume, rel=1e-6)) for row in rows}


def _numbers() -> list[tuple]:
    return [(r["part"], r["part_number"]) for r in S.call("drawing_info", {})["sheets"][0]["tables"][0]["rows"]]


BOTH = [("flange (NPS1)", 1), ("flange (NPS4)", 2)]


def test_each_size_of_a_part_is_a_row_with_its_own_build_file(tmp_path):
    S.call("open_part", {"path": _flanges(tmp_path, NPS4, NPS1, NPS4)})
    for again in (False, True):
        if again:
            _kept(tmp_path)
        assert sorted(_bom()) == BOTH
        guide = {p["part"]: p["components"] for p in S.call("build_guide", {})["parts"]}
        assert guide == {"flange (NPS4)": ["flange-1", "flange-3"], "flange (NPS1)": ["flange-2"]}
        assert _built(tmp_path / f"build{again}") == {"flange (NPS4)": (2, THROUGH), "flange (NPS1)": (1, BLIND)}
        S.call("export_bom", {"path": str(tmp_path / "bom.csv")})
        assert "flange (NPS4)" in (tmp_path / "bom.csv").read_text(encoding="utf-8-sig")
        S.call("drawing_new", {})
        view = S.call("drawing_add_view", {"orientation": "isometric", "x": 200, "y": 150})["view"]["id"]
        balloons = S.call("drawing_auto_balloon", {"view": view})["balloons"]
        assert len(balloons) == 2 and "flange-2" in {b["component"] for b in balloons}
        from openswx.drawing import drawing
        assert str(drawing._balloons(S.APP.asm, lambda x, y: (x, y), S.APP.asm.body)).count("<text") == 2


def test_sizes_with_the_same_body_are_two_rows(tmp_path):
    path = _flanges(tmp_path, NPS1, NPS4)
    _part(tmp_path, "flange", {2: "cut_thru", 7: "cut_thru"}, [(2, "NPS1", "YES"), (7, "NPS4", "NO")])
    S.call("open_part", {"path": path})
    assert _bom() == [("flange (NPS1)", 1), ("flange (NPS4)", 1)]
    _kept(tmp_path)
    assert _bom() == [("flange (NPS1)", 1), ("flange (NPS4)", 1)]


def test_a_size_counts_together_in_and_out_of_a_subassembly(tmp_path):
    S.call("open_part", {"path": _flanges(tmp_path, NPS1, NPS4, [NPS4, NPS4])})
    assert len(S.APP.asm.components) == 4 and sorted(_bom()) == [("flange (NPS1)", 1), ("flange (NPS4)", 3)]


def test_one_size_alone_has_the_plain_name(tmp_path):
    S.call("open_part", {"path": _flanges(tmp_path, NPS4, NPS4)})
    assert _bom() == [("flange", 2)]
    _kept(tmp_path)
    assert _bom() == [("flange", 2)]
    assert _built(tmp_path / "build") == {"flange": (2, THROUGH)}


def test_a_part_number_stays_with_its_size(tmp_path):
    """One size is there first, under the plain name; a second one comes (the part inserted from its file shows NPS1, the
    size it was saved in), and goes again."""
    S.call("open_part", {"path": _flanges(tmp_path, NPS4)})
    S.call("drawing_new", {})
    S.call("drawing_edit_bom", {"part": "flange", "part_number": "F-4", "item": 1})
    _insert(tmp_path / "flange.SLDPRT")
    assert _numbers() == [("flange (NPS4)", "F-4"), ("flange (NPS1)", "flange (NPS1)")]
    S.call("undo", {})
    assert _numbers() == [("flange", "F-4")]
    S.call("redo", {})
    S.call("drawing_edit_bom", {"part": "flange (NPS1)", "part_number": "F-1", "item": 1})
    want = [("flange (NPS1)", "F-1"), ("flange (NPS4)", "F-4")]
    assert _numbers() == want
    _kept(tmp_path)
    assert _numbers() == want
    S.call("delete_component", {"name": "flange-1"})  # (NPS4)
    assert _numbers() == [("flange", "F-1")]
    S.call("drawing_edit_bom", {"part": "flange", "description": "small"})  # (under the name the other one had once)
    _kept(tmp_path)
    assert _numbers() == [("flange", "F-1")]


def test_a_size_put_in_again_has_its_number_and_another_has_not(tmp_path):
    S.call("open_part", {"path": _flanges(tmp_path, NPS1, NPS4)})
    S.call("drawing_new", {})
    S.call("drawing_edit_bom", {"part": "flange (NPS1)", "part_number": "F-1"})
    S.call("drawing_edit_bom", {"part": "flange (NPS4)", "part_number": "F-4"})
    S.call("delete_component", {"name": "flange-1"})
    assert _numbers() == [("flange", "F-4")]
    S.call("drawing_edit_bom", {"part": "flange", "description": "large"})
    _kept(tmp_path)
    _insert(tmp_path / "flange.SLDPRT")  # (NPS1)
    assert sorted(_numbers()) == [("flange (NPS1)", "F-1"), ("flange (NPS4)", "F-4")]


def test_the_number_of_a_size_that_is_gone_is_not_the_other_ones(tmp_path):
    S.call("open_part", {"path": _flanges(tmp_path, NPS4)})
    S.call("drawing_new", {})
    S.call("drawing_edit_bom", {"part": "flange", "part_number": "F-4"})
    _part(tmp_path, "other", {0: "cut_thru"})
    _insert(tmp_path / "other.SLDPRT")
    S.call("delete_component", {"name": "flange-1"})
    _insert(tmp_path / "flange.SLDPRT")  # (NPS1)
    assert _numbers() == [("other", "other"), ("flange", "flange")]
    S.call("drawing_edit_bom", {"part": "flange", "part_number": "F-1"})
    assert _numbers() == [("other", "other"), ("flange", "F-1")]
    held = S.APP.asm.drawing["sheets"][0]["tables"][0]["rows"]
    assert sorted(r["part_number"] for r in held.values() if "part_number" in r) == ["F-1", "F-4"]


def test_sizes_after_pack_and_go(tmp_path):
    S.call("open_part", {"path": _flanges(tmp_path, NPS1, NPS4, NPS4)})
    S.call("drawing_new", {})
    S.call("drawing_edit_bom", {"part": "flange (NPS4)", "part_number": "F-4"})
    S.call("pack_and_go", {"folder": str(tmp_path / "packed")})
    S.call("close_document", {})
    S.call("open_part", {"path": str(next((tmp_path / "packed").glob("*.oswasm")))})
    assert _bom() == BOTH and _numbers() == [("flange (NPS1)", "flange (NPS1)"), ("flange (NPS4)", "F-4")]
    assert _built(tmp_path / "build") == {"flange (NPS1)": (1, BLIND), "flange (NPS4)": (2, THROUGH)}


def test_a_size_left_out_of_the_bom(tmp_path):
    """It is in the assembly all the same, so the other one says its size."""
    S.call("open_part", {"path": _flanges(tmp_path, NPS1, (*NPS4, {"swExcludeFromBOM": "YES"}), NPS1)})
    assert _bom() == [("flange (NPS1)", 2)]
    assert _built(tmp_path / "build") == {"flange (NPS1)": (2, BLIND)}


def test_the_size_of_patterned_and_replaced_components(tmp_path):
    S.call("open_part", {"path": _flanges(tmp_path, NPS1, NPS4)})
    S.APP.asm.add_component_pattern("linear", ["flange-2"], 3, 50.0)
    assert sorted(_bom()) == [("flange (NPS1)", 1), ("flange (NPS4)", 3)]
    _kept(tmp_path)
    assert sorted(_bom()) == [("flange (NPS1)", 1), ("flange (NPS4)", 3)]
    S.call("replace_component", {"name": "flange-2", "source": str(tmp_path / "flange.SLDPRT")})  # (with NPS1)
    assert sorted(_volumes().values()) == [pytest.approx(v) for v in (BLIND, BLIND, THROUGH, THROUGH)][::-1]
    assert sorted(_bom()) == [("flange (NPS1)", 2), ("flange (NPS4)", 2)]
    S.call("undo", {})
    assert sorted(_bom()) == [("flange (NPS1)", 1), ("flange (NPS4)", 3)]


def test_a_size_edited_in_the_assembly_is_a_part_of_its_own(tmp_path):
    """Both get the same edit, which tells them from the file's sizes and not from each other."""
    S.call("open_part", {"path": _flanges(tmp_path, NPS1, NPS4, NPS1)})
    for name in ("flange-2", "flange-3"):
        S.call("edit_in_context", {"component": name})
        S.call("set_custom_property", {"name": "Finish", "value": "Black"})
        S.call("return_to_assembly", {})
    assert [q for _, q in _bom()] == [1, 1, 1] and len({p for p, _ in _bom()}) == 3
    assert list(_built(tmp_path / "build").values()) == [(1, BLIND), (1, THROUGH), (1, BLIND)]


@pytest.mark.parametrize("one,two,rows,files", [
    ("1", "2", ["flange (size 1)", "flange (size 2)"], ["flange (size 1)", "flange (size 2)"]),
    ("NPS1/2", "NPS1_2", ["flange (NPS1/2)", "flange (NPS1_2)"], ["flange (NPS1_2)", "flange (NPS1_2) (2)"]),
    ("Long", "long", ["flange (Long)", "flange (long)"], ["flange (Long)", "flange (long) (2)"]),
    ("1/2&quot; pipe", "a:b*?", ['flange (1/2" pipe)', "flange (a:b*?)"], ["flange (1_2_ pipe)", "flange (a_b__)"]),
])
def test_names_of_sizes_and_of_their_files(tmp_path, one, two, rows, files):
    S.call("open_part", {"path": _flanges(tmp_path, (one, 2), (two, 7), sizes=((one, 2), (two, 7)))})
    assert _bom() == [(r, 1) for r in rows]
    got = S.call("build_files", {"folder": str(tmp_path / "out")})
    assert not got["failed"] and [f[:-5] for f in got["files"] if f.endswith(".step")] == files
    assert all((tmp_path / "out" / f"{f}.step").is_file() for f in files)


def test_long_names_of_sizes_give_files_that_can_be_written(tmp_path):
    one, two = "w" * 300 + "1", "w" * 300 + "2"
    S.call("open_part", {"path": _flanges(tmp_path, (one, 2), (two, 7), sizes=((one, 2), (two, 7)))})
    assert _bom() == [(f"flange ({one})", 1), (f"flange ({two})", 1)]
    built = S.call("build_files", {"folder": str(tmp_path / "out")})
    steps = [f for f in built["files"] if f.endswith(".step")]
    assert not built["failed"] and len(steps) == 2 and all(len(f.encode("utf-8")) < 200 for f in steps)
    assert [import_step(tmp_path / "out" / f).volume for f in steps] == [pytest.approx(BLIND), pytest.approx(THROUGH)]


def test_a_size_is_not_taken_for_another_part(tmp_path):
    """Another flange.SLDPRT, one named after a size, and a size called 2."""
    sizes = (("2", 2), ("NPS4", 7))
    S.call("open_part", {"path": _flanges(tmp_path, *sizes, sizes=sizes)})
    (tmp_path / "b").mkdir()
    _part(tmp_path / "b", "flange", {0: "cut_blind8"})
    _part(tmp_path, "flange (NPS4)", {0: "cut_thru", 1: "cut_blind8"})
    _insert(tmp_path / "b" / "flange.SLDPRT")
    _insert(tmp_path / "flange (NPS4).SLDPRT")
    want = [("flange (size 2)", 1), ("flange (NPS4)", 1), ("flange (2)", 1), ("flange (NPS4) (2)", 1)]
    assert _bom() == want
    _kept(tmp_path)
    assert _bom() == want


@pytest.mark.parametrize("names,rows", [
    ([], [("flange", 2)]), ([(2, "Default", "YES")], [("flange", 2)]),  # (no list; a list of one)
    ([(2, "NPS1", "YES"), (9, "NPS9", "NO")], [("flange", 1), ("flange (NPS1)", 1)])])  # (one the part does not list)
def test_a_size_that_is_not_known_is_not_said(tmp_path, names, rows):
    path = _flanges(tmp_path, NPS1, NPS4)
    _part(tmp_path, "flange", {2: "cut_blind8", 7: "cut_thru"}, names)
    S.call("open_part", {"path": path})
    assert sorted(_bom()) == rows


def test_a_size_that_is_not_stored_is_said_with_its_build_file(tmp_path):
    """The body of another one is shown, and written: the file must not be taken for that size."""
    path = _write(tmp_path / "rig.SLDASM", _xml({"t": "rig.SLDASM", "p": "flange.SLDPRT"}, [
        ("m", "p", _config("NPS4", 7), []),
        ("top", "t", {}, [_ref("flange", "m", **_config("NPS9", 9)), _ref("flange", "m", 2, at=(0, 0, 100), **_config("NPS4", 7))])]))
    _part(tmp_path, "flange", {7: "cut_thru"}, [(7, "NPS4", "YES"), (9, "NPS9", "NO")])
    S.call("open_part", {"path": path})
    _kept(tmp_path)
    r = S.call("build_files", {"folder": str(tmp_path / "out")})
    assert _bom() == [("flange (NPS9)", 1), ("flange (NPS4)", 1)]
    said = [w for w in r["warnings"] if "another configuration" in w]
    assert len(said) == 1 and said[0].startswith("flange (NPS9)")


def _as_601abf9(path) -> None:
    """The .oswasm as the version before wrote it: everything but the size."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    for c in data["components"]:
        assert c.pop("bom_size", None)
    Path(path).write_text(json.dumps(data), encoding="utf-8")


def test_an_assembly_saved_before_keeps_one_row(tmp_path):
    S.call("open_part", {"path": _flanges(tmp_path, NPS1, NPS4)})
    saved = S.call("save_part", {"path": str(tmp_path / "kept.oswasm")})["saved"]
    S.call("close_document", {})
    _as_601abf9(saved)
    S.call("open_part", {"path": saved})
    assert _bom() == [("flange", 2)]
    S.call("drawing_new", {})
    S.call("drawing_edit_bom", {"part": "flange", "part_number": "F-0"})
    _kept(tmp_path)
    assert _numbers() == [("flange", "F-0")]


def test_a_component_another_version_changed_does_not_keep_the_size(tmp_path):
    """0.8.0 writes the keys it does not know back, also when the component has another part; an instance it makes has none."""
    S.call("open_part", {"path": _flanges(tmp_path, NPS1, NPS4)})
    S.APP.asm.add_component_pattern("linear", ["flange-2"], 2, 50.0)
    saved = Path(S.call("save_part", {"path": str(tmp_path / "kept.oswasm")})["saved"])
    S.call("close_document", {})
    data = json.loads(saved.read_text(encoding="utf-8"))
    for k in ("bom_name", "bom_id", "bom_for", "bom_size", "origin", "origin_at"):
        data["components"][2].pop(k)
    saved.write_text(json.dumps(data), encoding="utf-8")
    S.call("open_part", {"path": str(saved)})
    assert _bom() == [("flange (NPS1)", 1), ("flange (NPS4)", 2)]
    S.call("close_document", {})
    data["components"][0]["part"] = {**data["components"][0]["part"], "name": "bolt"}
    saved.write_text(json.dumps(data), encoding="utf-8")
    S.call("open_part", {"path": str(saved)})
    assert _bom()[0] == ("bolt", 1) and S.APP.asm.components[0].source.size is None


def test_the_size_is_not_sent_to_the_cloud(tmp_path):
    from openswx.collab import asmform
    S.call("open_part", {"path": _flanges(tmp_path, NPS1, NPS4)})
    data = json.loads(Path(S.call("save_part", {"path": str(tmp_path / "kept.oswasm")})["saved"]).read_text(encoding="utf-8"))
    assert [c["bom_size"] for c in data["components"]] == ["NPS1", "NPS4"]
    form = asmform.cloud_form(data, lambda i, c: {"document": f"d{i}", "seq": 1})
    assert not any(k.startswith(("bom_", "origin")) for c in form["components"] for k in c)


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
    # one face named twice, and where the "middle" of that face is in the middle of the other part
    S.call("open_part", {"path": _cylinders(tmp_path, width(0), [refs[0], _ref("cyl", "part", 2, at=(200, 15, 0))])}, "ui")
    r = S.call("get_model", {})
    assert r["mates"] == [] and r["import_warning"] == "0 of 1 mates imported"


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


@pytest.mark.parametrize("inner,count", [("{}, ", 1), ("moDerivedSurfIdRep_c,31,<{}>, ", 0)])
def test_a_face_that_was_not_made_from_another_one_is_not_taken_for_one(tmp_path, inner, count):
    """No feature 31 made a face of the cylinder: its cap 32,1 is not the face that is meant."""
    mates = (_tag(b"moMateCoincident") + _text("Coincident1") + _text(inner.format(_cap(1).strip(", "))) + _text("cyl-1@asm")
             + _text(_cap(0)) + _text("cyl-2@asm"))
    path = _cylinders(tmp_path, mates, [_ref("cyl", "part"), _ref("cyl", "part", 2, at=(0, 30, 0))])
    assert len(S.call("open_part", {"path": path})["model"]["mates"]) == count


NAMED, FILED = 0x8009, 0x800f  # (references to the classes of what has a mate's name and a document's)


def _string(text: str, holder: int = 0) -> bytes:
    """A string as SOLIDWORKS writes it: the class of what holds it, a mark, how long it is, UTF-16."""
    return struct.pack("<H", holder) + b"\xff\xfe\xff" + bytes([len(text)]) + text.encode("utf-16-le")


def _pair(name: str, a: str, b: str, *after: bytes) -> bytes:
    return bytes(4) + _string(name, NAMED) + _string(_cap(1)) + _string(a) + _string(_cap(0)) + _string(b) + b"".join(after)


@pytest.mark.parametrize("after", [("E:\\old\\cyl.SLDPRT", "cyl"), ("E:\\old\\cyl.SLDPRT",), ("E:\\old\\cyl.SLDPRT", "cyl", "Default"),
                                   ("Default",), ()])
def test_a_documents_strings_do_not_take_a_mates_name(tmp_path, after):
    """After a mate can come the documents it uses: a path, a name or a configuration, or any of them. Whatever comes, the
    next mate starts with its own name, however it is called."""
    names = ["Coincident1", "7", "Käfig", "Coincident4"]
    documents = b"".join(_string(t, FILED) for t in after)
    raw = _tag(b"moMateCoincident") + b"".join(
        _pair(n, f"cyl-{k}@asm", f"cyl-{k + 1}@asm", documents, bytes(4), _string("D1", NAMED)) for k, n in enumerate(names, 1))
    refs = [_ref("cyl", "part", k + 1, at=(0, 30 * k, 0)) for k in range(5)]
    r = S.call("open_part", {"path": _cylinders(tmp_path, raw, refs)}, "ui")
    assert [(m["name"], m["a"]["component"], m["b"]["component"]) for m in r["model"]["mates"]] == \
        [(n, f"cyl-{k}", f"cyl-{k + 1}") for k, n in enumerate(names, 1)]
    assert "warning" not in r and r["notes"][0] == "4 of 4 mates imported"


def test_several_references_in_one_string_and_a_folder_of_mates():
    """The lines of one string are the references before a component; the end of a folder in the tree is no mate."""
    raw = (_tag(b"moMateCoincident") + bytes(4) + _string("Coincident1", NAMED) + _string(_cap(1) + "\n" + _cap(0)) + _string("cyl-1@asm")
           + b"\0\0\x22\x80" + _string("Pins", NAMED) + b"\0\0\x22\x80" + _string("Folder1___EndTag___", NAMED))
    with pytest.MonkeyPatch.context() as m:
        m.setattr(sldprt, "read_streams", lambda p: {"Contents/Config-0-MatesList": raw})
        [mate] = sldprt.assembly_mates("a.SLDASM")
    [ref] = mate["refs"]
    assert (mate["name"], ref["numbers"], ref["previous"]) == ("Coincident1", [32, 0, 0], [([32, 1, 0], None)])


def test_a_default_name_is_a_mate_also_right_after_a_document():
    """In a list whose strings have no stated class."""
    raw = (_tag(b"moMateCoincident") + _text("Coincident1") + _text(_cap(1)) + _text("cyl-1@asm") + _text("E:\\old\\cyl.SLDPRT")
           + _text("Coincident2") + _text(_cap(1)) + _text("cyl-2@asm"))
    with pytest.MonkeyPatch.context() as m:
        m.setattr(sldprt, "read_streams", lambda p: {"Contents/Config-0-MatesList": raw})
        assert [x["name"] for x in sldprt.assembly_mates("a.SLDASM")] == ["Coincident1", "Coincident2"]


def test_a_mate_between_a_component_and_itself_is_refused(tmp_path):
    raw = _tag(b"moMateParallel") + _pair("Parallel1", "cyl-1@asm", "cyl-1@asm")
    r = S.call("open_part", {"path": _cylinders(tmp_path, raw, [_ref("cyl", "part"), _ref("cyl", "part", 2, at=(0, 30, 0))])}, "ui")
    assert r["model"]["mates"] == [] and "mate Parallel1: names cyl-1 on both sides (not imported)" in r["notes"]


def _group_of_cylinders(folder: Path, mates: bytes) -> str:
    """cyl-1 in group-1, and beside it cyl-2, 30 mm along Y."""
    from test_open_feedback import _good_part
    _good_part(folder, "cyl")
    return _write(folder / "asm.SLDASM", _xml({"a": "asm.SLDASM", "g": "group.SLDASM", "p": "cyl.SLDPRT"}, [
        ("part", "p", {}, []), ("group", "g", {}, [_ref("cyl", "part")]),
        ("top", "a", {}, [_ref("group", "group"), _ref("cyl", "part", 2, at=(0, 30, 0))])], [(0, "Saved", "top", True)]),
        **{"Contents/Config-0-MatesList": mates})


@pytest.mark.parametrize("introduced", [False, True])
@pytest.mark.parametrize("plane,count", [("Right Plane", 1), ("Plane7", 0)])
def test_a_plane_of_a_part_in_a_subassembly_is_a_side_of_the_mate(tmp_path, plane, count, introduced):
    """Both parts have the same Right Plane as the assembly. The mate is between them, or it is said not to be imported."""
    raw = _tag(b"moMateCoincident") + bytes(4) + _string("Coincident1", NAMED)
    for name, part in (("Right Plane", "cyl-2@asm"), (plane, "group-1@asm/cyl-1@group")):
        raw += (_string(part) if introduced else b"") + _string(f"{name}@{part}")
    r = S.call("open_part", {"path": _group_of_cylinders(tmp_path, raw)}, "ui")
    assert [{m["a"]["component"], m["b"]["component"]} for m in r["model"]["mates"]] == [{"cyl-2", "group-1/cyl-1"}] * count
    assert r["notes"][0] == f"{count} of 1 mates imported" and r.get("warning") == (None if count else "0 of 1 mates imported")


@pytest.mark.parametrize("other", [_string("cyl-1@asm"), _string(_cap(1))], ids=["component", "face"])
def test_a_side_that_cannot_be_read_is_not_taken_for_the_assembly(tmp_path, other):
    """A component of which nothing is named, and a face without a component."""
    raw = (_tag(b"moMateCoincident") + bytes(4) + _string("Coincident1", NAMED) + _string("cyl-2@asm") + _string("Right Plane@cyl-2@asm")
           + other + bytes(4) + _string("Coincident2", NAMED) + other + _string("cyl-2@asm") + _string("Right Plane@cyl-2@asm"))
    r = S.call("open_part", {"path": _cylinders(tmp_path, raw, [_ref("cyl", "part"), _ref("cyl", "part", 2, at=(0, 30, 0))])}, "ui")
    assert r["model"]["mates"] == [] and r["warning"] == "0 of 2 mates imported"
    raw = _tag(b"moMateCoincident") + bytes(4) + _string("Coincident1", NAMED) + _string(_cap(1)) + _string("Right Plane@cyl-2@asm")
    r = S.call("open_part", {"path": _cylinders(tmp_path, raw, [_ref("cyl", "part"), _ref("cyl", "part", 2, at=(0, 30, 0))])}, "ui")
    assert r["model"]["mates"] == [] and r["warning"] == "0 of 1 mates imported"


@pytest.mark.parametrize("introduced", [False, True])
def test_a_mate_that_names_one_component_is_to_the_assembly(tmp_path, introduced):
    raw = (_tag(b"moMateCoincident") + bytes(4) + _string("Coincident1", NAMED) + (_string("cyl-2@asm") if introduced else b"")
           + _string("Right Plane@cyl-2@asm"))
    r = S.call("open_part", {"path": _cylinders(tmp_path, raw, [_ref("cyl", "part"), _ref("cyl", "part", 2, at=(0, 30, 0))])}, "ui")
    [m] = r["model"]["mates"]
    assert {m["a"]["component"], m["b"]["component"]} == {"cyl-2", "(assembly)"} and "warning" not in r


@pytest.mark.parametrize("limit,most,why", [("MAX_MATE_LIST", 100, "bytes"), ("MAX_MATES", 3, "more than 3 mates"),
                                            ("MAX_MATE_STRINGS", 10, "more than 10 strings")])
def test_the_list_of_mates_has_limits(tmp_path, monkeypatch, limit, most, why):
    """Past one of them the assembly opens without mates, which is said."""
    raw = _tag(b"moMateCoincident") + b"".join(_pair(f"Coincident{k}", "cyl-1@asm", "cyl-2@asm") for k in range(4))
    path = _cylinders(tmp_path, raw, [_ref("cyl", "part"), _ref("cyl", "part", 2, at=(0, 30, 0))])
    assert len(S.call("open_part", {"path": path})["model"]["mates"]) == 4
    monkeypatch.setattr(limits, limit, most)
    r = S.call("open_part", {"path": path}, "ui")
    assert len(r["model"]["components"]) == 2 and r["model"]["mates"] == []
    assert "mates not read: " in r["warning"] and why in r["warning"]


def test_the_lines_of_a_string_count_and_reading_them_can_be_cancelled(monkeypatch):
    from openswx.system import jobs
    raw = _tag(b"moMateCoincident") + b"\0\0\xff\xfe\xff\xff" + struct.pack("<H", 5000) + "\n".encode("utf-16-le") * 5000
    monkeypatch.setattr(sldprt, "read_streams", lambda p: {"Contents/Config-0-MatesList": raw})
    calls = _cancelled(monkeypatch, after=2)
    with pytest.raises(jobs.Cancelled):
        sldprt.assembly_mates("a.SLDASM")
    assert len(calls) == 3
    monkeypatch.setattr(jobs, "progress", lambda *a: None)
    monkeypatch.setattr(limits, "MAX_MATE_STRINGS", 4000)
    with pytest.raises(ValueError, match="more than 4000 strings"):
        sldprt.assembly_mates("a.SLDASM")


def test_cancel_stops_wherever_the_mates_are(tmp_path, monkeypatch):
    """At every report of progress from the mates on, reading them, finding their faces and trying the solve."""
    from openswx.system import jobs
    raw = _tag(b"moMateCoincident") + b"".join(_pair(f"Coincident{k}", "cyl-1@asm", "cyl-2@asm") for k in range(2))
    path = _cylinders(tmp_path, raw, [_ref("cyl", "part"), _ref("cyl", "part", 2, at=(0, 30, 0))])
    said, stop = [], [None]

    def progress(fraction=None, message=None):
        if said or message == "reading the mates":
            said.append(message)
        if stop[0] is not None and len(said) == stop[0]:
            raise jobs.Cancelled("cancelled")
    monkeypatch.setattr(jobs, "progress", progress)
    assert len(support._open_sldasm_native(Path(path))[0].mates) == 2
    n = len(said)
    assert n >= 9  # (the start, two for each mate as it is read, unfolded, looked at and fitted, and a round of the trial)
    for k in range(1, n + 1):
        said.clear()
        stop[0] = k
        with pytest.raises(jobs.Cancelled):
            support._open_sldasm_native(Path(path))


def test_the_trial_goes_on_until_the_parts_stay(tmp_path, monkeypatch):
    """The first solve moves next to nothing and the second one does."""
    from openswx.core.assembly import AssemblyDocument
    real, rounds = AssemblyDocument.solve, []

    def solve(self, *args, **kwargs):
        out = real(self, *args, **kwargs)
        if all(c.fixed for c in self.components):  # (adding the mate solves too)
            return out
        rounds.append(1)
        for c in self.components:
            c.x[3] = c.x[3] if c.fixed else [1e-7, 5.0][min(len(rounds), 2) - 1]
        return out
    monkeypatch.setattr(AssemblyDocument, "solve", solve)
    raw = _tag(b"moMateCoincident") + _pair("Coincident1", "cyl-1@asm", "cyl-2@asm")
    r = S.call("open_part", {"path": _cylinders(tmp_path, raw, [_ref("cyl", "part"), _ref("cyl", "part", 2, at=(0, 30, 0))])}, "ui")
    assert len(rounds) == 2 and [c["fixed"] for c in r["model"]["components"]] == [True, True] and "cyl-2" in r["warning"]


@pytest.mark.parametrize("shift,fixed", [(0.0, False), (0.05, False), (0.2, True)])
def test_components_stay_free_when_solving_hardly_moves_them(tmp_path, monkeypatch, shift, fixed):
    """The mate leaves the second cylinder free to slide. Where solving ends is not where it is shown."""
    from openswx.core.assembly import AssemblyDocument
    real = AssemblyDocument.solve

    def solve(self, *args, **kwargs):
        out = real(self, *args, **kwargs)
        for c in self.components:
            c.x[3] = c.x[3] if c.fixed else shift
        return out
    monkeypatch.setattr(AssemblyDocument, "solve", solve)
    raw = _tag(b"moMateCoincident") + _pair("Coincident1", "cyl-1@asm", "cyl-2@asm")
    r = S.call("open_part", {"path": _cylinders(tmp_path, raw, [_ref("cyl", "part"), _ref("cyl", "part", 2, at=(0, 30, 0))])}, "ui")
    assert [c["fixed"] for c in r["model"]["components"]] == [True, fixed] and not r["model"]["errors"]
    assert [c.x[3:].tolist() for c in S.APP.asm.components] == [[0, 0, 0], [0, 30, 0]]
    assert r.get("warning") == ("1 component is kept fixed, because solving the mates would move parts: cyl-2" if fixed else None)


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
    says = {**_config("Cut", 3), **({"swAssemblyFeatureEffectedComponents": "p" if scope is True else scope} if scope else {})}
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
    assert _bom() == [("block", 3)]  # (cut or not, in the group or beside it, it is the same part)
    saved = S.call("save_part", {"path": str(tmp_path / "kept.oswasm")})["saved"]
    S.call("close_document", {})
    S.call("open_part", {"path": saved})
    assert _volumes() == want


@pytest.mark.parametrize("record", [_cut(12, "block-2", BODY), _cut(15, "block-1", BODY), _cut(15, "block-2", BODY.replace("-3_", "-9_")),
                                    _cut(12, "block-1", "x") + _cut(15, "block-2", BODY), _cut(15, "block-2", BODY)[:-9], b""])
def test_a_record_that_names_no_single_component_changes_nothing(tmp_path, record):
    """The body that is stored for a cut is nobody's then, which is said."""
    r = S.call("open_part", {"path": _cut_group(tmp_path, record, {BODY: _partition("cut_thru")})}, "ui")
    assert list(_volumes().values()) == pytest.approx([BLIND] * 3)
    assert r["warning"] == ("group-1 has cuts through 1 more part, for example in a subassembly, that could not be matched and are "
                            "not shown")


@pytest.mark.parametrize("suppressed", [False, True])
def test_a_cut_through_a_part_in_a_subassembly_is_said_unless_it_is_suppressed(tmp_path, suppressed):
    """The outer assembly's own cut goes through a part of the group. It is not shown, and nobody is told of a part that is
    not there; nor of the body for another configuration."""
    _part(tmp_path, "block", {0: "cut_blind8"})
    body = BODY.replace("-3_", "-0_")
    refs = [_ref("block", "part", 1, swID="12"), _ref("block", "part", 2, swID="15", swSuppressed="YES" if suppressed else "NO")]
    path = _write(tmp_path / "asm.SLDASM", _xml({"a": "asm.SLDASM", "g": "group.SLDASM", "p": "block.SLDPRT"}, [
        ("part", "p", {}, []), ("group", "g", {}, refs),
        ("top", "a", {"swAssemblyFeatureEffectedComponents": "p"}, [_ref("group", "group", swID="7")])]),
        **{"Contents/Config-0-Attachment": _cut(15, "block-2", body), "Attachments/" + body: _partition("cut_thru"),
           "Attachments/" + BODY: _partition("cut_thru")})
    r = S.call("open_part", {"path": path}, "ui")
    assert list(_volumes().values()) == pytest.approx([BLIND] * (1 if suppressed else 2))
    assert suppressed == ("warning" not in r) and (suppressed or "asm.SLDASM has cuts through 1 more part" in r["warning"])


def test_a_part_that_no_cut_may_go_through_has_no_mark(tmp_path):
    """The record of a part outside the cuts' scope names a body that is not in the file: nothing is missing."""
    path = _cut_group(tmp_path, _cut(15, "block-2", BODY), {}, scope="other")
    r = S.call("open_part", {"path": path}, "ui")
    assert "warning" not in r and [c.get("import_issue") for c in r["model"]["components"]] == [None] * 3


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
