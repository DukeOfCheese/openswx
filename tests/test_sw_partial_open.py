"""Partial open of SOLIDWORKS parts: the longest rebuilt prefix of the feature tree stays editable and the stored
Parasolid body stands in for the rest. The parts are synthetic containers made from the raw streams in
tests/data/sw (no .SLDPRT files); the trees are changed in memory to bring in features openswx cannot rebuild."""
from core_helpers import *  # noqa: F401,F403
from core_helpers import _sw_part

import pytest

import openswx.exchange.sw_tree as sw_tree
from openswx.core.document import PartDocument


def _tree(monkeypatch, change):
    """read_tree with `change(features) -> features` applied."""
    real = sw_tree.read_tree
    monkeypatch.setattr(sw_tree, "read_tree", lambda path, config=None: change(real(path, config)))


def _stored(path):
    """Volume and area of the Parasolid body stored in the file, read independently of the rebuild."""
    from openswx.exchange.sldprt import read_sldprt
    shape, _ = read_sldprt(path)
    return shape.volume, sum(f.area for f in shape.faces())


def _same_body(doc, path):
    vol, area = _stored(path)
    assert doc.body.volume == pytest.approx(vol, rel=1e-6)
    assert sum(f.area for f in doc.body.faces()) == pytest.approx(area, rel=1e-6)


def test_partial_open_stops_at_feature_it_cannot_rebuild(tmp_path, monkeypatch):
    """A feature that can neither be rebuilt nor read off the stored body no longer throws the history away: the
    features before it stay editable and one imported feature carries the stored body for it and the rest."""
    from openswx.exchange.sw_rebuild import REST, rebuild_part
    from openswx.exchange.sw_rebuild import rebuild as rb
    _tree(monkeypatch, lambda fs: [{**f, "cls": "moSomethingNew_c"} if f["name"] == "Fillet1" else f for f in fs])
    real = rb._import_delta
    monkeypatch.setattr(rb, "_import_delta", lambda doc, oracle, path, config, name, *a, **k:
                        None if name == "Fillet1" else real(doc, oracle, path, config, name, *a, **k))
    path = _sw_part(tmp_path, "fil_r5")
    doc = PartDocument("t")
    r = rebuild_part(path, doc)
    assert [(f["name"], f["type"]) for f in doc.features] == [("Sketch1", "sketch"), ("Boss-Extrude1", "extrude"),
                                                                 (REST, "import")]
    assert r["partial"] == {"feature": "Fillet1", "class": "moSomethingNew_c", "rest": ["Fillet1"],
                            "reason": "Fillet (moSomethingNew_c) not supported"}
    assert r["imported"] == [REST]
    _same_body(doc, path)  # the partial result is the stored body
    # the reason is kept on the document, through a save
    assert doc.history_report["partial"]["reason"] == "Fillet (moSomethingNew_c) not supported"
    again = PartDocument("t2")
    again.load_dict(doc.to_dict())
    assert again.history_report == doc.history_report and again.summary()["history_report"]["partial"]["feature"] == "Fillet1"
    _same_body(again, path)
    # and the prefix is editable: a deeper boss still gives a body (the stored material merged onto it)
    v0 = doc.body.volume
    depth = doc.find("Boss-Extrude1")["params"]["depth"]
    doc.edit_feature("Boss-Extrude1", {"depth": depth + 5.0})
    assert not any(s.get("status") == "error" for s in doc.state.values()) and doc.body.volume > v0


def test_unknown_feature_without_faces_is_left_out(tmp_path, monkeypatch):
    """A feature that is not decoded, with no face of the stored body carrying its id (or no id at all), is
    left out with a note when the body matches without it: the rest of the part stays fully editable."""
    from openswx.exchange.sw_rebuild import rebuild_part
    _tree(monkeypatch, lambda fs: fs + [{"name": "Gizmo1", "cls": "moSomethingNew_c", "id": 999, "params": []},
                                        {"name": "Gadget1", "cls": "moOtherNew_c", "id": None, "params": []}])
    path = _sw_part(tmp_path, "fil_r5")
    doc = PartDocument("t")
    r = rebuild_part(path, doc)
    assert [f["type"] for f in doc.features] == ["sketch", "extrude", "fillet"]
    assert r["neutral"] == ["Gizmo1", "Gadget1"] and not r["imported"] and r["partial"] is None
    assert "Gizmo (moSomethingNew_c) not supported" in r["notes"]["Gizmo1"]
    assert doc.history_report["neutral"] == ["Gizmo1", "Gadget1"]
    _same_body(doc, path)


def test_left_out_feature_that_changes_the_body_ends_the_history(tmp_path, monkeypatch):
    """A feature left out as neutral that did change the body (the finished body differs from the stored one):
    the part opens up to that feature, with the stored body standing in for it and what follows."""
    from openswx.exchange.sw_rebuild import REST, rebuild_part
    # the fillet, unknown and with an id no face carries: left out, so the box comes out without its rounds
    _tree(monkeypatch, lambda fs: [{**f, "cls": "moSomethingNew_c", "id": 999} if f["name"] == "Fillet1" else f
                                   for f in fs])
    path = _sw_part(tmp_path, "fil_r5")
    doc = PartDocument("t")
    r = rebuild_part(path, doc)
    assert [f["name"] for f in doc.features] == ["Sketch1", "Boss-Extrude1", REST]
    assert r["partial"]["feature"] == "Fillet1" and r["partial"]["class"] == "moSomethingNew_c"
    assert r["partial"]["reason"] == "Fillet (moSomethingNew_c) not supported; the body changes across it"
    assert doc.history_report["notes"]["Fillet1"] == r["partial"]["reason"]
    _same_body(doc, path)


def test_partial_open_needs_an_editable_base_feature(tmp_path, monkeypatch):
    """With nothing editable before the feature that fails (the first solid itself), there is no partial open:
    the part is refused, and opens as its stored body."""
    from openswx.exchange.sw_rebuild import RebuildError, rebuild_part
    from openswx.exchange.sw_rebuild import rebuild as rb
    _tree(monkeypatch, lambda fs: [{**f, "cls": "moSomethingNew_c"} if f["name"] == "Boss-Extrude1" else f for f in fs])
    monkeypatch.setattr(rb, "_import_delta", lambda *a, **k: None)
    with pytest.raises(RebuildError):
        rebuild_part(_sw_part(tmp_path, "fil_r5"), PartDocument("t"))


def test_open_part_reports_partial_open(tmp_path, monkeypatch):
    """open_part says where the editable history stops and why, and the document keeps it."""
    import openswx.exchange.sw_rebuild as swr
    from openswx.exchange.sw_rebuild import REST
    from openswx.exchange.sw_rebuild import rebuild as rb
    _tree(monkeypatch, lambda fs: [{**f, "cls": "moSomethingNew_c"} if f["name"] == "Fillet1" else f for f in fs])
    real = rb._import_delta
    monkeypatch.setattr(rb, "_import_delta", lambda doc, oracle, path, config, name, *a, **k:
                        None if name == "Fillet1" else real(doc, oracle, path, config, name, *a, **k))

    def in_process(path, config=None, timeout=300.0, progress=None):  # (the child process would not see the patched reader)
        doc = PartDocument("t")
        report = swr.rebuild_part(path, doc, config)
        return doc.to_dict(), report
    monkeypatch.setattr(swr, "rebuild_isolated", in_process)
    path = _sw_part(tmp_path, "fil_r5")
    res = S.call("open_part", {"path": path})
    fh = res["feature_history"]
    assert fh["partial"]["feature"] == "Fillet1" and fh["imported_geometry"] == [REST]
    assert "up to Fillet1" in res["geometry"]
    assert S.APP.active_doc.history_report["partial"]["reason"] == "Fillet (moSomethingNew_c) not supported"
    assert [f["name"] for f in res["model"]["features"]] == ["Sketch1", "Boss-Extrude1", REST]


def test_history_report_is_not_written_for_a_full_rebuild(tmp_path):
    """An unmodified rebuild has nothing to report: no partial open, no history_report on the document or in its
    file, so the files of ordinary parts do not change."""
    from openswx.exchange.sw_rebuild import rebuild_part
    doc = PartDocument("t")
    r = rebuild_part(_sw_part(tmp_path, "fil_r5"), doc)
    assert r["partial"] is None
    assert doc.history_report is None
    assert "history_report" not in doc.to_dict()


def test_unknown_surface_feature_is_not_left_out(tmp_path, monkeypatch):
    """A surface feature that is not decoded is never left out as neutral, even with no face carrying its id: its
    sheet can become part of a solid that a later knit or thicken makes (whose faces carry another id)."""
    from openswx.exchange.sw_rebuild import RebuildError, rebuild_part
    _tree(monkeypatch, lambda fs: fs + [{"name": "Surface-Trim1", "cls": "moTrimRefSurface_c", "id": 999, "params": []}])
    doc = PartDocument("t")
    try:
        r = rebuild_part(_sw_part(tmp_path, "fil_r5"), doc)
    except RebuildError:
        return  # (refused: the stored body opens, as before partial open)
    assert "Surface-Trim1" not in r["neutral"]


def _crash_in_partial_open(path, config, conn, avoid=frozenset(), budget=150.0):
    """A rebuild_isolated child that stops at a feature and crashes the kernel bringing the stored body in."""
    import os
    from openswx.exchange.sw_rebuild.rebuild import PARTIAL
    conn.send(("feature", "Draft1", 3, 9))
    conn.send(("feature", PARTIAL, "Draft1: no variant builds"))
    conn.close()
    os._exit(3)


def test_a_crash_bringing_in_the_stored_body_gives_up_the_partial_open(tmp_path, monkeypatch):
    """When the partial open itself crashes the geometry kernel, the rebuild is not tried again (the history was
    not going to be rebuilt anyway): rebuild_isolated says why the history stopped, and the stored body opens."""
    from openswx.exchange.sw_rebuild import RebuildError
    from openswx.exchange.sw_rebuild import rebuild as rb
    starts = []
    real = rb._rebuild_worker
    monkeypatch.setattr(rb, "_rebuild_worker", _crash_in_partial_open)
    import multiprocessing.context as mpc
    real_start = mpc.SpawnProcess.start
    monkeypatch.setattr(mpc.SpawnProcess, "start", lambda self: (starts.append(1), real_start(self))[1])
    with pytest.raises(RebuildError, match="Draft1: no variant builds; the geometry kernel failed bringing in the stored body"):
        rb.rebuild_isolated(_sw_part(tmp_path, "fil_r5"), timeout=60.0)
    assert len(starts) == 1 and real is not _crash_in_partial_open
