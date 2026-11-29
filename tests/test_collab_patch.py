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
from openswx.core import document as D
from openswx.core.document import PartDocument


# top-level keys the server owns and the engine never writes (oswx-core's op::PROTECTED): per user
PROTECTED = {"rollback", "active_config", "display_state", "journal", "name", "next_id", "counters"}


def plain(d: dict) -> dict:
    return json.loads(json.dumps(d, default=str))


def shared(d: dict) -> dict:
    """The document without the keys operations never carry."""
    return {k: v for k, v in plain(d).items() if k not in PROTECTED}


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
