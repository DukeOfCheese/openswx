"""Tests: patching an open part with the engine's operations (openswx/collab/patch.py).

The operations come from a real engine: an `Engine` on the second document is told the first was made from it
(`local_change`), and undoing that gives the operations that turn the first document into the second, as the
engine would hand them to the open document.
"""
import json

import pytest
from openswx_collab_core import Engine

from openswx import session as S
from openswx.collab import patch
from openswx.collab import protected
from openswx.core import document as D
from openswx.core.document import PartDocument


def plain(d: dict) -> dict:
    return json.loads(json.dumps(d, default=str))


def shared(d: dict) -> dict:
    """The document without the keys operations never carry."""
    return protected.strip(plain(d))


def ops_between(before: dict, after: dict) -> list[dict]:
    """The engine's operations that turn `before` into `after`."""
    engine = Engine("user1234.client12", after, 0)
    assert engine.local_change(before, [], "c1", "edit", False, 0) is not None
    ops, _frame, _record = engine.undo("c2", False, 0)
    assert plain(engine.live()) == after
    return ops


def check(before: dict, after: dict, kind: str | None = None):
    """Patch a document showing `before` with the operations to `after`; the result is `after`. Returns what
    apply_ops returned. `kind`: an operation the engine must have used (so each kind is covered)."""
    doc = PartDocument()
    doc.load_dict(before)
    assert plain(doc.to_dict()) == before
    ops = ops_between(before, after)
    assert kind is None or kind in {op["op"] for op in ops}, [op["op"] for op in ops]
    first = patch.apply_ops(doc, ops)
    assert shared(doc.to_dict()) == shared(after)
    return first


def block_part():
    """Sketch1 (a dimensioned rectangle) -> Boss-Extrude1; the document as it travels."""
    S.new_part()
    sk = S.create_sketch("Top")["sketch"]
    rect = S.sketch_rectangle(sk, [0, 0], [50, 30])["result"]
    S.sketch_relation(sk, "coincident", ["ORIGIN", rect["points"][0]])
    S.sketch_dimension(sk, "length", [rect["entities"][0]], 50)
    S.extrude(sk, depth=10)
    return sk


def three_features():
    """Sketch1 -> Boss-Extrude1 -> Sketch2 (a circle on Front) -> Boss-Extrude2."""
    block_part()
    sk2 = S.create_sketch("Front")["sketch"]
    S.sketch_circle(sk2, [10, 5], 3)
    S.extrude(sk2, depth=5)
    return sk2


def now() -> dict:
    return plain(S.APP.doc.to_dict())


def test_a_new_feature():
    block_part()
    before = now()
    sk2 = S.create_sketch("Front")["sketch"]
    S.sketch_circle(sk2, [10, 5], 3)
    after = now()
    assert check(before, after, "insert") == 2


def test_a_moved_feature():
    three_features()
    S.create_sketch("Right")
    S.sketch_circle(S.APP.doc.features[-1]["name"], [0, 5], 2)
    before = now()
    S.reorder_feature("Sketch3", "Boss-Extrude1")
    after = now()
    assert [f["name"] for f in after["features"]] == ["Sketch1", "Boss-Extrude1", "Sketch3", "Sketch2",
                                                       "Boss-Extrude2"]
    assert check(before, after, "move") == 2


def test_a_renamed_feature():
    block_part()
    before = now()
    S.rename_feature("Sketch1", "Base")
    after = now()
    assert check(before, after, "set") == 0


def test_a_dimension_edit():
    block_part()
    before = now()
    S.set_dimension("D1@Sketch1", 60)
    after = now()
    assert check(before, after) == 0


def test_a_sketch_entity_added():
    sk = block_part()
    before = now()
    S.sketch_circle(sk, [10, 10], 3)
    after = now()
    assert check(before, after) == 0


def test_a_property_change():
    block_part()
    before = now()
    S.set_custom_property("Material code", "AL-6061")
    after = now()
    assert after["properties"] != before["properties"]
    check(before, after)


def test_a_property_change_rebuilds_nothing():
    block_part()
    before = now()
    S.set_custom_property("Material code", "AL-6061")
    after = now()
    assert check(before, after) is None


def test_an_edit_to_the_third_feature_rebuilds_from_it():
    sk2 = three_features()
    assert [f["name"] for f in S.APP.doc.features][2] == sk2
    before = now()
    S.sketch_circle(sk2, [20, 5], 2)
    after = now()
    assert check(before, after) == 2


def test_a_deleted_feature_rebuilds_from_where_it_was():
    three_features()
    before = now()
    S.delete_feature("Boss-Extrude2")
    after = now()
    assert check(before, after, "remove") == 2  # (its sketch went with it)


def test_keys_no_feature_depends_on_rebuild_nothing():
    block_part()
    S.set_custom_property("Finish", "anodised")
    before = now()
    after = json.loads(json.dumps(before))
    del after["properties"]["Finish"]  # (an unset)
    after["appearance"]["part"] = "#336699"
    after["named_views"] = {"Mine": {"eye": [1, 2, 3]}}
    after["render"] = {"background": "white"}
    after["pmi"] = [{"type": "note", "text": "deburr"}]
    after["future_key"] = {"from": "a newer openswx"}  # (unknown to this version: kept in _extra, unused)
    after["features"][0]["params"]["sketch"]["~solved"]["status"]["dof"] = 99  # (a sketch's last answer)
    assert check(before, after, "unset") is None


def test_keys_the_rebuild_reads_rebuild_everything():
    block_part()
    before = now()
    after = json.loads(json.dumps(before))
    after["variables"] = {"width": "40"}
    assert check(before, after) == 0


def test_the_rebuild_after_a_patch_starts_at_the_first_touched_feature(monkeypatch):
    three_features()
    before = now()
    S.edit_feature("Boss-Extrude2", {"depth": 8})
    after = now()
    doc = PartDocument()
    doc.load_dict(before)
    assert patch.apply_ops(doc, ops_between(before, after)) == 3
    built = []
    for kind in ("sketch", "extrude"):
        real = D.BUILDERS[kind]
        monkeypatch.setitem(D.BUILDERS, kind, lambda ctx, p, name, real=real: (built.append(name), real(ctx, p, name)))
    doc.rebuild()  # (the hash chain picks up where the operations first touched the tree)
    assert built == ["Boss-Extrude2"]
    assert doc.state["Boss-Extrude2"]["status"] == "ok"
    assert D.mass_properties(doc.body, 1.0)["volume"] == pytest.approx(D.mass_properties(S.APP.doc.body, 1.0)["volume"])


def test_operations_that_do_not_fit_the_document_are_refused():
    block_part()
    doc = PartDocument()
    doc.load_dict(now())
    with pytest.raises(patch.PatchError):
        patch.apply_ops(doc, [{"op": "set", "path": ["features", "no-such-id", "name"], "value": "X"}])
    with pytest.raises(patch.PatchError):
        patch.apply_ops(doc, [{"op": "remove", "list": ["features"], "id": "no-such-id"}])


# ---------------------------------------------------------------- review fixes: validation, defaults, atomic, rollback
def simple_part(ids: list[str]) -> dict:
    """A part of empty sketches with the given ids (no geometry: patching does not build anything)."""
    doc = PartDocument()
    d = plain(doc.to_dict())
    d["features"] = [feature(i) for i in ids]
    return plain(opened(d).to_dict())  # (as it shows once open: the rebuild adds each sketch's answer)


def opened(d: dict) -> PartDocument:
    doc = PartDocument()
    doc.load_dict(d)
    return doc


def feature(i: str, **over) -> dict:
    return {"id": i, "name": f"S-{i}", "type": "sketch", "params": {"plane": "Front"}, "suppressed": False, **over}


def test_a_batch_of_inserts_removes_and_moves():
    before = simple_part(["a", "b", "c", "d", "e", "f"])
    after = json.loads(json.dumps(before))
    by = {f["id"]: f for f in after["features"]}
    after["features"] = [by["f"], feature("n1"), by["a"], by["c"], feature("n2"), by["d"], by["b"]]
    ops = ops_between(before, after)
    assert {"insert", "remove", "move"} <= {op["op"] for op in ops}, ops
    assert check(before, after) == 0


def test_a_batch_that_starts_late_rebuilds_from_where_it_starts():
    before = simple_part(["a", "b", "c", "d", "e", "f"])
    after = json.loads(json.dumps(before))
    by = {f["id"]: f for f in after["features"]}
    after["features"] = [by["a"], by["b"], by["c"], by["f"], feature("n1"), by["d"]]  # (e gone, f moved up)
    assert check(before, after) == 3


def test_hostile_indexes_and_duplicate_inserts_are_refused_and_change_nothing():
    doc = opened(simple_part(["a", "b"]))
    was = plain(doc.to_dict())
    for op in ({"op": "insert", "list": ["features"], "item": feature("n"), "pos": "x", "index": 3},
               {"op": "insert", "list": ["features"], "item": feature("n"), "pos": "x", "index": -1},
               {"op": "insert", "list": ["features"], "item": feature("n"), "pos": "x", "index": True},
               {"op": "insert", "list": ["features"], "item": feature("n"), "pos": "x", "index": "1"},
               {"op": "insert", "list": ["features"], "item": feature("a"), "pos": "x", "index": 0},
               {"op": "insert", "list": ["features"], "item": {"name": "no id"}, "pos": "x", "index": 0},
               {"op": "move", "list": ["features"], "id": "a", "pos": "x", "index": 2},
               {"op": "frobnicate", "path": ["features"]},
               {"op": "set", "path": [], "value": 1},
               {"op": "set", "path": ["features", 3], "value": 1}):
        with pytest.raises(patch.PatchError):
            patch.apply_ops(doc, [op])
        assert plain(doc.to_dict()) == was, op


def test_a_batch_whose_third_operation_fails_changes_nothing():
    doc = opened(simple_part(["a", "b", "c"]))
    doc.rollback = 2
    was = plain(doc.to_dict())
    ops = [{"op": "set", "path": ["properties", "x"], "value": "1"},
           {"op": "insert", "list": ["features"], "item": feature("n"), "pos": "x", "index": 0},
           {"op": "set", "path": ["features", "no-such-id", "name"], "value": "X"}]
    with pytest.raises(patch.PatchError):
        patch.apply_ops(doc, ops)
    assert plain(doc.to_dict()) == was
    longer = ops[:2] + [{"op": "set", "path": ["features", "b", "params", "plane"], "value": "Top"},
                        {"op": "remove", "list": ["features"], "id": "a"},
                        {"op": "unset", "path": ["features", "c", "type"]}]  # (the result is what fails)
    with pytest.raises(patch.PatchError):
        patch.apply_ops(doc, longer)
    assert plain(doc.to_dict()) == was


@pytest.mark.parametrize("item", [
    {"id": "n", "name": "S-n", "type": "sketch", "params": {}},  # (no suppressed: rebuild reads it unguarded)
    feature("n", params=["not", "a", "map"]),
    feature("n", type=5),
    feature("n", name=None),
    feature("n", suppressed="yes"),
    feature("n", suppressed=2),
])
def test_an_inserted_feature_load_dict_would_refuse_is_refused(item):
    doc = opened(simple_part(["a"]))
    was = plain(doc.to_dict())
    with pytest.raises(patch.PatchError):
        patch.apply_ops(doc, [{"op": "insert", "list": ["features"], "item": item, "pos": "x", "index": 1}])
    assert plain(doc.to_dict()) == was
    doc.rebuild()  # (still builds)


@pytest.mark.parametrize("op", [
    {"op": "set", "path": ["features", "a"], "value": {"id": "a", "name": "S-a", "type": "sketch", "params": 1,
                                                        "suppressed": False}},
    {"op": "set", "path": ["features", "a", "type"], "value": None},
    {"op": "unset", "path": ["features", "a", "suppressed"]},
    {"op": "set", "path": ["features", "a", "id"], "value": 7},
    {"op": "set", "path": ["configurations", "Default"], "value": "all of them"},
    {"op": "set", "path": ["configurations", "Default", "suppressed"], "value": ["S-a"]},
    {"op": "set", "path": ["units"], "value": 5},
    {"op": "set", "path": ["features"], "value": {"not": "a list"}},
])
def test_a_set_that_makes_a_part_load_dict_would_refuse_is_refused(op):
    doc = opened(simple_part(["a"]))
    was = plain(doc.to_dict())
    with pytest.raises(patch.PatchError):
        patch.apply_ops(doc, [op])
    assert plain(doc.to_dict()) == was


def test_patched_features_and_configurations_are_stored_as_load_dict_stores_them():
    doc = opened(simple_part(["a"]))
    patch.apply_ops(doc, [
        {"op": "insert", "list": ["features"], "item": feature("n", suppressed=1), "pos": "x", "index": 1},
        {"op": "set", "path": ["features", "a", "suppressed"], "value": 0},
        {"op": "set", "path": ["configurations", "Long"], "value": {"suppressed": {"S-a": 1}, "values": {}}},
    ])
    assert [f["suppressed"] for f in doc.features] == [False, True]
    assert all(type(f["suppressed"]) is bool for f in doc.features)
    assert doc.configurations["Long"]["suppressed"] == {"S-a": True}
    assert type(doc.configurations["Long"]["suppressed"]["S-a"]) is bool
    assert plain(opened(plain(doc.to_dict())).to_dict()) == plain(doc.to_dict())


def test_unsetting_a_top_level_key_gives_load_dicts_default():
    before = simple_part(["a"])
    before["units"] = "in"
    before["configurations"]["Long"] = {"suppressed": {}, "values": {}}
    doc = opened(before)
    patch.apply_ops(doc, [{"op": "unset", "path": ["units"]}, {"op": "unset", "path": ["configurations"]},
                          {"op": "unset", "path": ["appearance"]}, {"op": "unset", "path": ["study"]}])
    missing = {k: v for k, v in before.items() if k not in ("units", "configurations", "appearance", "study")}
    assert doc.units == "mm" and doc.configurations == {"Default": {"suppressed": {}, "values": {}}}
    assert shared(doc.to_dict()) == shared(opened(missing).to_dict())
    doc.rebuild()  # (the active configuration is still there)


def test_the_rollback_bar_stays_on_the_same_feature():
    doc = opened(simple_part(["a", "b", "c", "d"]))
    doc.rollback = 2  # (after b)

    def active():
        return [f["id"] for f in doc.features[:doc.rollback]]

    def run(op):
        patch.apply_ops(doc, [{"pos": "x", **op}])

    run({"op": "insert", "list": ["features"], "item": feature("n"), "index": 0})
    assert active() == ["n", "a", "b"]
    run({"op": "remove", "list": ["features"], "id": "a"})
    assert active() == ["n", "b"]
    run({"op": "move", "list": ["features"], "id": "d", "index": 0})
    assert active() == ["d", "n", "b"]
    run({"op": "move", "list": ["features"], "id": "n", "index": 3})
    assert active() == ["d", "b"]
    run({"op": "insert", "list": ["features"], "item": feature("m"), "index": 2})
    assert active() == ["d", "b"]  # (right at the bar: after it, rolled back)
    run({"op": "remove", "list": ["features"], "id": "c"})  # (after the bar: no change)
    assert active() == ["d", "b"]
    patch.apply_ops(doc, [{"op": "set", "path": ["features"], "value": [feature("z")]}])
    assert doc.rollback == 1  # (a whole new list: the bar stays inside it)


def test_a_length_from_somebody_else_that_is_no_size_is_a_rebuild_error():
    """What a peer (an older openswx) sent cannot be refused: the fault is shown, and corrected like any other."""
    block_part()
    before = now()
    after = plain(before)
    after["features"][0]["params"]["sketch"]["dimensions"][0]["value"] = -5
    doc = PartDocument()
    doc.load_dict(before)
    patch.apply_ops(doc, ops_between(before, after))
    doc.rebuild()
    assert "length must be greater than 0" in doc.summary()["errors"]["Sketch1"]
    assert doc.mesh()["sketches"]
    doc.set_dimension("D1@Sketch1", 40)
    assert not doc.summary()["errors"] and doc.body.volume == pytest.approx(40 * 30 * 10, rel=1e-6)
