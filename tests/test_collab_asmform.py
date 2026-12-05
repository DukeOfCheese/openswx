"""Tests: filling a cloud assembly from pinned states, renaming components and mates inside our own changes,
and the engine's operations on a dict."""
import copy
import json
from pathlib import Path

import pytest

from openswx.collab import asmform
from openswx.collab.patch import PatchError
from core_helpers import S
from openswx.core.assembly import AssemblyDocument, plane_ref
from openswx.core.document import PartDocument
from openswx.exchange import migrate

A, B, C = "a" * 32, "b" * 32, "c" * 32


def ref(doc, seq=1, **kw):
    return {"document": doc, "seq": seq, **kw}


def comp(cid, name, r):
    return {"id": cid, "name": name, "ref": r, "x": [0, 0, 0, 0, 0, 0], "fixed": False}


def content(*comps):
    return {"format": "openswx-assembly", "version": 1, "name": "T", "components": list(comps), "mates": []}


def part(name):
    return PartDocument(name).to_dict()


def recorder(states):
    calls = []

    def state(doc, seq):
        calls.append((doc, seq))
        return states.get((doc, seq))

    return state, calls


def test_fill_puts_each_state_in_its_components():
    pa, pb = part("A"), part("B")
    state, calls = recorder({(A, 1): pa, (B, 2): pb})
    c = content(comp("c1", "A-1", ref(A)), comp("c2", "A-2", ref(A)), comp("c3", "B-1", ref(B, 2)))
    out = asmform.fill(c, state, lambda d, s: "not_here")
    assert [x["part"] for x in out["components"]] == [pa, pa, pb]
    assert sorted(calls) == [(A, 1), (B, 2)]
    assert all("~placeholder" not in x for x in out["components"])
    assert "part" not in c["components"][0]  # (the input is left as it was)
    asm = AssemblyDocument("T")
    asm.load_dict(out, solve=False)
    assert [x.name for x in asm.components] == ["A-1", "A-2", "B-1"]
    assert all(x.placeholder is None for x in asm.components)


def test_a_subassembly_is_filled_recursively():
    pa = part("A")
    sub = content(comp("s1", "A-1", ref(A)))
    state, _ = recorder({(A, 1): pa, (B, 1): sub})
    out = asmform.fill(content(comp("c1", "Sub-1", ref(B))), state, lambda d, s: "not_here")
    inner = out["components"][0]["part"]
    assert inner["components"][0]["part"] == pa
    assert "part" not in sub["components"][0]
    asm = AssemblyDocument("T")
    asm.load_dict(out, solve=False)
    assert asm.components[0].is_subassembly


def test_unavailable_states_become_placeholders_with_the_reason():
    state, calls = recorder({})
    out = asmform.fill(content(comp("c1", "A-1", ref(A))), state, lambda d, s: "not_here")
    c = out["components"][0]
    assert c["~placeholder"] == "not_here" and c["part"] == asmform.placeholder_part()
    assert calls == [(A, 1)]
    asm = AssemblyDocument("T")
    asm.load_dict(out, solve=False)
    assert asm.components[0].placeholder == "not_here"


@pytest.mark.parametrize("bad", [
    {"document": "../x", "seq": 1}, {"document": "a" * 33, "seq": 1}, {"document": "", "seq": 1},
    {"document": "a\0b", "seq": 1}, {"document": 5, "seq": 1},
    {"document": A, "seq": -1}, {"document": A, "seq": True}, {"document": A, "seq": 1.5},
    {"document": A, "seq": 2 ** 60}, {"document": A, "seq": "3"},
    {"document": A, "seq": 1, "version": "v" * 201}, {"document": A, "seq": 1, "version": 5},
])
def test_hostile_refs_are_never_asked_for(bad):
    state, calls = recorder({(A, 1): part("A")})
    out = asmform.fill(content(comp("c1", "A-1", bad)), state, lambda d, s: "not_here")
    assert calls == []
    assert out["components"][0]["~placeholder"] == "no_access"
    assert asmform.valid_ref(bad) is None
    assert asmform.refs_of(content(comp("c1", "A-1", bad))) == []


def test_valid_ref_gives_document_and_seq():
    assert asmform.valid_ref(ref(A, 7, version="v1")) == (A, 7)
    assert asmform.valid_ref(ref(A, 0, version=None)) == (A, 0)


def test_a_state_that_contains_itself_stops_at_the_limit():
    me = content(comp("c1", "Me-1", ref(A)))
    state, calls = recorder({(A, 1): me})
    out = asmform.fill(content(comp("c0", "Me-1", ref(A))), state, lambda d, s: "not_here")
    assert calls == [(A, 1)]
    node, depth = out["components"][0], 1
    while node["part"].get("components"):
        node, depth = node["part"]["components"][0], depth + 1
    assert depth == asmform.MAX_NESTING  # (assembly levels; the 17th is the placeholder)
    assert node["~placeholder"] == "no_access" and node["part"] == asmform.placeholder_part()


def test_refs_in_finds_refs_in_any_frame_and_caps_them():
    frame = {"t": "change", "ops": [{"op": "set", "path": ["components", "c1", "ref"], "value": ref(A, 3)},
                                    {"op": "insert", "list": ["components"], "item": comp("c9", "X-1", ref(B))}]}
    assert asmform.refs_in(frame) == [(A, 3), (B, 1)]
    frame2 = {"ops": [{"item": {"id": str(i), "ref": ref(f"{i:032x}", i)}} for i in range(5000)]}
    got = asmform.refs_in(frame2)
    assert len(got) == asmform.MAX_STATES == 4096 and len(set(got)) == 4096
    assert got[0] == (f"{0:032x}", 0)
    assert asmform.refs_of(content(comp("1", "a", ref(A)), comp("2", "b", ref(B)), comp("3", "c", ref(A)))) == [(A, 1), (B, 1)]


def _live():
    return {"components": [comp("c1", "Bracket-1", ref(A)), comp("c2", "Bracket-2", ref(A))],
            "mates": [], "features": [], "configurations": {"Default": {"suppressed": [], "mate_values": {}}},
            "display_states": {}, "alternate_positions": {}, "explode": {"steps": [], "active": False}}


def test_renaming_a_component_rewrites_every_reference_it_wrote():
    live = _live()
    d = copy.deepcopy(live)
    d["mates"] = [{"id": "m1", "name": "M", "a": {"component": "Bracket-2"}, "b": {"component": "Other-1"},
                   "a2": {"component": "Bracket-2"}, "b2": {"component": "Bracket-2"}}]
    d["features"] = [{"id": "f1", "type": "linear", "seeds": ["Bracket-2", "X"], "components": ["Bracket-2"]}]
    d["components"].append({**comp("c3", "Bracket-3", ref(A)), "derived": {"feature": "f1", "seed": "Bracket-2"}})
    d["configurations"]["Cfg"] = {"suppressed": ["Bracket-2", "Y"], "mate_values": {}}
    d["display_states"]["DS"] = {"hidden": ["Bracket-2"]}
    d["explode"] = {"steps": [{"name": "S", "components": ["Bracket-2"]}], "active": True}
    d["alternate_positions"]["Alt"] = {"Bracket-2": [1, 2, 3], "Z": [0, 0, 0]}
    asmform.rename_component(d, live, "Bracket-2", "Bracket-9")
    m = d["mates"][0]
    assert [m[k]["component"] for k in ("a", "b", "a2", "b2")] == ["Bracket-9", "Other-1", "Bracket-9", "Bracket-9"]
    assert d["features"][0]["seeds"] == ["Bracket-9", "X"] and d["features"][0]["components"] == ["Bracket-9"]
    assert d["components"][2]["derived"]["seed"] == "Bracket-9"
    assert d["configurations"]["Cfg"]["suppressed"] == ["Bracket-9", "Y"]
    assert d["display_states"]["DS"]["hidden"] == ["Bracket-9"]
    assert d["explode"]["steps"][0]["components"] == ["Bracket-9"]
    assert d["alternate_positions"]["Alt"] == {"Bracket-9": [1, 2, 3], "Z": [0, 0, 0]}


def test_references_written_by_others_keep_the_old_name():
    live = _live()
    live["mates"] = [{"id": "m1", "name": "M", "a": {"component": "Bracket-2"}, "b": {"component": "Bracket-1"}}]
    live["features"] = [{"id": "f1", "type": "linear", "seeds": ["Bracket-2"]}]
    live["configurations"]["Cfg"] = {"suppressed": ["Bracket-2"], "mate_values": {}}
    live["display_states"]["DS"] = {"hidden": ["Bracket-2"]}
    live["alternate_positions"]["Alt"] = {"Bracket-2": [1, 2, 3]}
    live["explode"] = {"steps": [{"name": "S", "components": ["Bracket-2"]}], "active": True}
    d = copy.deepcopy(live)
    d["mates"].append({"id": "m2", "name": "N", "a": {"component": "Bracket-2"}, "b": {"component": "Bracket-1"}})
    asmform.rename_component(d, live, "Bracket-2", "Bracket-9")
    assert d["mates"][0] == live["mates"][0]  # (equal to live's: written by someone else)
    assert d["mates"][1]["a"]["component"] == "Bracket-9"
    assert d["features"] == live["features"] and d["configurations"] == live["configurations"]
    assert d["display_states"] == live["display_states"] and d["explode"] == live["explode"]
    assert d["alternate_positions"] == live["alternate_positions"]


def test_renaming_a_mate_rewrites_mate_values():
    live = _live()
    live["configurations"]["Old"] = {"suppressed": [], "mate_values": {"Distance1": 5}}
    d = copy.deepcopy(live)
    d["configurations"]["Default"]["mate_values"] = {"Distance1": 3, "Angle1": 10}
    d["configurations"]["New"] = {"suppressed": [], "mate_values": {"Distance1": 7}}
    asmform.rename_mate(d, live, "Distance1", "Distance2")
    assert d["configurations"]["Default"]["mate_values"] == {"Distance2": 3, "Angle1": 10}
    assert d["configurations"]["New"]["mate_values"] == {"Distance2": 7}
    assert d["configurations"]["Old"]["mate_values"] == {"Distance1": 5}  # (not ours)


def test_apply_ops_on_a_dict():
    d = {"name": "T", "mates": [{"id": "m1", "v": 1}, {"id": "m2", "v": 2}],
         "configurations": {"Default": {"suppressed": []}}}
    before = copy.deepcopy(d)
    out = asmform.apply_ops(d, [
        {"op": "set", "path": ["name"], "value": "U"},
        {"op": "set", "path": ["configurations", "Cfg"], "value": {"suppressed": ["x"]}},
        {"op": "set", "path": ["mates", "m2", "v"], "value": 20},
        {"op": "insert", "list": ["mates"], "item": {"id": "m3", "v": 3}, "pos": "p", "index": 0},
        {"op": "move", "list": ["mates"], "id": "m1", "pos": "q", "index": 2},
        {"op": "remove", "list": ["mates"], "id": "m2"},
        {"op": "unset", "path": ["configurations", "Default"]},
    ])
    assert d == before and out is not d
    assert out["name"] == "U" and out["configurations"] == {"Cfg": {"suppressed": ["x"]}}
    assert [m["id"] for m in out["mates"]] == ["m3", "m1"]
    out2 = asmform.apply_ops(d, [{"op": "insert", "list": ["mates"], "item": {"id": "m4"}, "pos": "p"},
                                 {"op": "unset", "path": ["mates", "m1"]}])
    assert [m["id"] for m in out2["mates"]] == ["m2", "m4"]
    for bad in ({"op": "remove", "list": ["mates"], "id": "zz"},
                {"op": "move", "list": ["mates"], "id": "zz", "pos": "p"},
                {"op": "set", "path": ["mates", "zz", "v"], "value": 1},
                {"op": "unset", "path": ["nothing"]},
                {"op": "insert", "list": ["mates"], "item": {"id": "m1"}, "pos": "p"},
                {"op": "insert", "list": ["mates"], "item": {"id": "n"}, "pos": "p", "index": 9},
                {"op": "insert", "list": ["name"], "item": {"id": "n"}, "pos": "p"},
                {"op": "set", "path": ["name", "deeper"], "value": 1},
                {"op": "frob", "path": ["name"]}):
        with pytest.raises(PatchError):
            asmform.apply_ops(d, [bad])
    assert d == before


def test_parts_in_the_last_assembly_level_are_filled():
    state, _ = recorder({(A, 1): content(comp("c1", "Me-1", ref(A)), comp("p", "P-1", ref(B))), (B, 1): part("B")})
    out = asmform.fill(content(comp("c0", "Me-1", ref(A))), state, lambda d, s: "not_here")
    node = out["components"][0]
    for _ in range(asmform.MAX_NESTING - 2):
        node = node["part"]["components"][0]
    last = node["part"]  # (the 16th assembly)
    assert last["components"][0]["~placeholder"] == "no_access"
    assert last["components"][1]["part"] == part("B") and "~placeholder" not in last["components"][1]


def test_fill_asks_for_at_most_max_states():
    comps = [comp(str(i), f"P-{i}", ref(f"{i:032x}", i)) for i in range(asmform.MAX_STATES + 10)]
    state, calls = recorder({(f"{i:032x}", i): part("P") for i in range(len(comps))})
    out = asmform.fill(content(*comps), state, lambda d, s: "not_here")
    assert len(calls) == asmform.MAX_STATES
    ph = [c for c in out["components"] if c.get("~placeholder")]
    assert len(ph) == 10 and all(c["~placeholder"] == "no_access" for c in ph)


def test_renames_skip_malformed_shapes():
    live = _live()
    for bad in (None, 5, "x", [], {}):
        d = {"mates": bad, "features": bad, "components": bad, "configurations": bad, "display_states": bad,
             "alternate_positions": bad, "explode": bad}
        asmform.rename_component(d, live, "A", "B")
        asmform.rename_mate(d, live, "A", "B")
    d = {"mates": [5, None, {"id": "m", "a": 7, "b": {"component": "A"}}, {"a": {"component": "A"}}],
         "features": [{"id": "f", "seeds": "A", "components": 3}, []],
         "components": [{"id": "c", "derived": 4}, {"id": "e", "derived": {"seed": "A"}}],
         "configurations": {"K": 5, "L": {"suppressed": "A", "mate_values": [1]}},
         "display_states": {"D": {"hidden": None}}, "alternate_positions": {"P": "x"},
         "explode": {"steps": [7, {"components": None}]}}
    asmform.rename_component(d, {}, "A", "B")
    asmform.rename_mate(d, {}, "A", "B")
    assert d["mates"][2]["b"]["component"] == "B" and d["mates"][3]["a"]["component"] == "B"
    assert d["components"][1]["derived"]["seed"] == "B"


def test_a_rename_that_collides_keeps_both_keys():
    d = {"alternate_positions": {"Alt": {"A": [1], "B": [2]}},
         "configurations": {"C": {"mate_values": {"M1": 1, "M2": 2}}}}
    asmform.rename_component(d, {}, "A", "B")
    asmform.rename_mate(d, {}, "M1", "M2")
    assert d["alternate_positions"]["Alt"] == {"A": [1], "B": [2]}
    assert d["configurations"]["C"]["mate_values"] == {"M1": 1, "M2": 2}


@pytest.mark.parametrize("op", [
    {"op": "set", "path": ["mates", 3, "v"], "value": 1},
    {"op": "set", "path": [], "value": 1},
    {"op": "set", "path": ["name"]},
    {"op": "insert", "list": ["mates"], "item": 5, "pos": "p"},
    {"op": "insert", "list": ["mates"], "item": {"id": "n"}, "pos": "p", "index": True},
    {"op": "insert", "list": ["mates"], "item": {"id": "n"}, "pos": "p", "index": -1},
    {"op": "insert", "list": ["mates"], "item": {"id": "n"}, "pos": "p", "index": "1"},
    {"op": "move", "list": ["mates"], "id": "m1", "pos": "p", "index": -1},
    {"op": "move", "list": ["mates"], "id": "m1", "pos": "p", "index": True},
    {"op": "remove", "list": ["mates"]},
    {"op": "remove", "list": ["nope"], "id": "m1"},
    {"op": "unset", "path": ["mates", "m1", "nope"]},
    {"op": "insert", "list": ["bad"], "item": {"id": "n"}, "pos": "p"},
    {"op": "set", "path": ["bad", "x"], "value": 1},
    {},
])
def test_apply_ops_refuses_hostile_ops(op):
    d = {"name": "T", "mates": [{"id": "m1"}, 7], "bad": 5}
    before = copy.deepcopy(d)
    with pytest.raises(PatchError):
        asmform.apply_ops(d, [op])
    assert d == before
    with pytest.raises(PatchError):
        asmform.apply_ops({"mates": "no"}, [{"op": "insert", "list": ["mates"], "item": {"id": "n"}, "pos": "p"}])
    with pytest.raises(PatchError):
        asmform.apply_ops(d, [{"op": "set", "path": "name", "value": 1}])


# ---- cloud_form: a local assembly's cloud form without building it ----

NATIVE = Path(__file__).parent / "data" / "native"


def _box(name, size):
    S.new_part(name)
    sk = S.create_sketch("Front")["sketch"]
    S.sketch_rectangle(sk, [0, 0], [size, size])
    S.extrude(sk, depth=size)


def _pattern():
    _box("Cube", 10)
    _box("Slider", 5)
    S.new_assembly("Line")
    S.insert_component("Cube")
    S.insert_component("Slider", position=[50, 0, 0])
    S.component_pattern(["Slider-1"], "linear", count=3, spacing=20, direction=[0, 1, 0])
    return S.APP.asm.to_dict()


def _mirror():
    _box("Cube", 10)
    _box("Slider", 5)
    S.new_assembly("Mirrored")
    S.insert_component("Cube")
    S.insert_component("Slider", position=[50, 0, 0])
    asm = S.APP.asm
    asm.add_mate("coincident", {"component": "Cube-1", "plane": plane_ref("Front")},
                 {"component": "Slider-1", "plane": plane_ref("Front")}, aligned=True)
    S.mirror_components(["Slider-1"], plane="Right")
    S.save_alternate_position("Out")
    S.save_display_state("Quiet", ["Cube-1"])
    asm.add_explode_step(["Slider-1"], [0, 1, 0], 30)
    asm.add_configuration("Light")
    asm.suppress_component("Slider-2", True, "Light")
    return asm.to_dict()


def _nested():
    inner = _pattern()
    _box("Cube", 10)
    S.new_assembly("Outer")
    S.insert_component("Cube")
    d = S.APP.asm.to_dict()
    d["components"].append({"name": "Sub-1", "part": inner, "link": None, "x": [0, 0, 0, 0, 20, 0], "fixed": False})
    return d


def _pair():
    return json.loads((NATIVE / "v1_pair.oswasm").read_text(encoding="utf-8"))


def _refs(i, c=None):
    return {"document": f"{i + 1:032x}", "seq": i + 1}


def _counter(monkeypatch):
    n = iter(range(1, 10 ** 6))
    make = lambda: f"new.{next(n)}"  # noqa: E731
    monkeypatch.setattr("openswx.collab.ids.new_id", make)
    monkeypatch.setattr("openswx.core.assembly.new_id", make)
    return make


def _oracle(d):
    asm = AssemblyDocument()
    asm.load_dict(d, solve=False)
    for i, c in enumerate(asm._all_components()):
        c.ref = _refs(i)
    return asm.to_dict(cloud=True)


def _noid(d):
    d = copy.deepcopy(d)
    for k in ("components", "mates", "features"):
        for x in d.get(k) or ():
            x.pop("id", None)
    return d


def _damaged(d):
    d = copy.deepcopy(d)
    d["configurations"] = {"Default": 5, "Odd": {"suppressed": "x"}, "Light": {"suppressed": ["nobody"]}}
    d["active_config"] = "Light"
    d["display_state"] = "no"
    d["mates"] = [5, {"id": "m1", "name": "M", "type": "nope"}, *d.get("mates", [])]
    d["components"][0]["x"] = "far"
    d["components"][0]["fixed"] = 1
    d["components"][0]["note"] = "kept"
    d["components"][0]["~marker"] = 1
    d["components"][0]["derived"] = {}
    d["extra_key"] = {"a": 1}
    d["journal"] = []
    d["active_alternate_position"] = 4
    return d


BUILDERS = {"pair": _pair, "pattern": _pattern, "mirror": _mirror, "nested": _nested}


@pytest.mark.parametrize("variant", ["", "noid", "damaged"])
@pytest.mark.parametrize("which", list(BUILDERS))
def test_cloud_form_matches_the_loaded_document(monkeypatch, which, variant):
    d = BUILDERS[which]()
    d = {"": d, "noid": _noid(d), "damaged": _damaged(d)}[variant]
    before = copy.deepcopy(d)
    _counter(monkeypatch)
    want = _oracle(d)
    _counter(monkeypatch)  # (the counter starts again)
    got = asmform.cloud_form(d, _refs)
    assert got == want
    assert json.dumps(got, sort_keys=True, default=str) == json.dumps(want, sort_keys=True, default=str)
    assert d == before
    assert all("part" not in c and "link" not in c and "file" not in c for c in got["components"])


def test_cloud_form_builds_no_geometry(monkeypatch):
    d = _pattern()

    def refuse(*a, **k):
        raise AssertionError("a part was built")

    monkeypatch.setattr(PartDocument, "load_dict", refuse)
    got = asmform.cloud_form(d, _refs)
    assert [c["name"] for c in got["components"]][:2] == ["Cube-1", "Slider-1"]


def test_an_instance_follows_its_seed_and_asks_for_no_ref():
    d = _pattern()
    asked = []
    got = asmform.cloud_form(d, lambda i, c: asked.append(c["name"]) or _refs(i))
    derived = [c for c in d["components"] if c.get("derived")]
    assert derived and not set(asked) & {c["name"] for c in derived}
    seed_ref = next(c["ref"] for c in got["components"] if c["name"] == "Slider-1")
    assert all(c["ref"] == seed_ref for c in got["components"] if c.get("derived"))


def test_existing_ids_are_kept(monkeypatch):
    d = _mirror()
    ids_in = [c["id"] for c in d["components"]], [m["id"] for m in d["mates"]]
    _counter(monkeypatch)
    got = asmform.cloud_form(d, _refs)
    assert ([c["id"] for c in got["components"]], [m["id"] for m in got["mates"]]) == ids_in


def test_missing_ids_come_from_the_given_function():
    d = _noid(_mirror())
    n = iter(range(1, 1000))
    got = asmform.cloud_form(d, _refs, new_id=lambda: f"mine.{next(n)}")
    made = [c["id"] for c in got["components"]] + [m["id"] for m in got["mates"]] + [f["id"] for f in got["features"]]
    assert len(made) == len(set(made)) and all(x.startswith("mine.") for x in made)


def test_duplicate_component_names_are_refused():
    d = _pair()
    d["components"][1]["name"] = d["components"][0]["name"]
    with pytest.raises(ValueError, match="two components are named v1_bracket-1"):
        asmform.cloud_form(d, _refs)


@pytest.mark.parametrize("change", [
    lambda d: d["components"][0].pop("name"),
    lambda d: d["components"][0].update(name=""),
    lambda d: d["components"][0].update(name=5),
    lambda d: d["components"][0].update(derived=[1]),
    lambda d: d["components"].append(7),
    lambda d: d.update(components="no"),
    lambda d: d.update(format="openswx-part"),
])
def test_a_hostile_file_is_refused(change):
    d = _pair()
    change(d)
    with pytest.raises(ValueError):
        asmform.cloud_form(d, _refs)


def test_a_newer_format_is_refused():
    d = _pair()
    d["version"] = migrate.CURRENT["openswx-assembly"] + 1
    with pytest.raises(ValueError, match="newer"):
        asmform.cloud_form(d, _refs)
    with pytest.raises(ValueError):
        asmform.cloud_form([], _refs)
