"""A generated folded bracket in an assembly. Only the stored bodies and isolated worker are substituted."""
import math
from pathlib import Path

import pytest
from build123d import Box

from core_helpers import S, _sw_package
from openswx.commands import support
from openswx.core.document import PartDocument
from openswx.exchange import sldprt, sw_rebuild
from openswx.exchange.sw_rebuild.sheet import rebuild_sheet
from openswx.system import jobs
from test_saved_assembly import BODY, _config, _cut, _features, _partition, _ref, _write, _xml
from test_sw_sheet import _bracket


def _fixture(tmp_path, monkeypatch, cut=False):
    folded, blank = _bracket()
    part = tmp_path / "Bracket.SLDPRT"
    part.write_bytes(_sw_package({
        "Contents/Config-1-Partition": bytes(20), "Contents/Config-4-Partition": bytes(20),
        "Contents/Config-7-Partition": bytes(20),
        "swXmlContents/Features": _features((1, "Short", "YES"), (4, "Long", "NO"), (7, "LongSM-FLAT-PATTERN", "NO")),
        "docProps/custom.xml": b"<properties><Material>Steel</Material></properties>"}))
    assembly = tmp_path / "Fixture.SLDASM"
    refs = [_ref("Bracket", "b", 1, swID="12"), _ref("Bracket", "b", 2, at=(200, 0, 0), swID="15"),
            _ref("Bracket", "s", 3, at=(400, 0, 0))]
    attrs = _config("Default", 3)
    extra = {}
    if cut:
        attrs["swAssemblyFeatureEffectedComponents"] = "p"
        extra = {"Contents/Config-3-Attachment": _cut(15, "Bracket-2", BODY), "Attachments/" + BODY: _partition("cut_thru")}
    _write(assembly, _xml({"a": assembly.name, "p": part.name}, [
        ("b", "p", _config("Long", 4), []), ("s", "p", _config("Short", 1), []), ("top", "a", attrs, refs)
    ], [(3, "Default", "top", True)]), **extra)
    calls = []

    def read(path, config):
        if Path(path).suffix.lower() == ".x_b":
            return Box(10, 10, 2), []
        return (folded if config == 4 else Box(20, 10, 2)), []

    def rebuild(path, config, progress, timeout, sheet_only):
        assert sheet_only
        calls.append(config)
        doc = PartDocument()
        report = rebuild_sheet(path, config, folded, doc)
        return doc.to_dict(), report

    monkeypatch.setattr(sldprt, "read_sldprt", lambda path, config: (blank, []))
    monkeypatch.setattr(support, "_read_foreign", read)
    monkeypatch.setattr(sw_rebuild, "rebuild_isolated", rebuild)
    return str(assembly), calls


def test_open_component_keeps_sheet_history_after_save(tmp_path, monkeypatch):
    path, calls = _fixture(tmp_path, monkeypatch)
    S.call("open_part", {"path": path})
    assert calls == [4]  # the two long brackets share one build, the active size has no matching blank
    saved = S.call("save_part", {"path": str(tmp_path / "Fixture.oswasm")})["saved"]
    S.call("close_document")
    S.call("open_part", {"path": saved})
    asm = S.APP.asm
    assert [asm._local_body(c).volume for c in asm.components] == pytest.approx([13000 + 192 * math.pi] * 2 + [400])
    assert S.call("open_component", {"component": "Bracket-2"})["sheet_metal"]
    assert S.APP.doc.properties["Material"] == "Steel"
    assert [f["type"] for f in S.APP.doc.features if f["type"] != "sketch"] == ["base_flange", "edge_flange", "cut_extrude"]
    assert S.call("flatten", {"flat": True})["model"]["volume_mm3"] == pytest.approx(13000 + 167 * math.pi)
    assert not S.call("flatten", {"flat": False})["model"]["errors"]


def test_history_off_uses_only_stored_bodies(tmp_path, monkeypatch):
    path, calls = _fixture(tmp_path, monkeypatch)
    S.call("open_part", {"path": path, "history": False})
    assert not calls
    assert all([f["type"] for f in c.part["features"]] == ["import"] for c in S.APP.asm.components)


def test_sheet_history_does_not_replace_an_assembly_cut(tmp_path, monkeypatch):
    path, calls = _fixture(tmp_path, monkeypatch, cut=True)
    S.call("open_part", {"path": path})
    assert calls == [4]
    asm = S.APP.asm
    assert [asm._local_body(c).volume for c in asm.components] == pytest.approx([13000 + 192 * math.pi, 200, 400])


@pytest.mark.parametrize("wrong_size", [False, True])
def test_unverified_sheet_keeps_its_stored_geometry(tmp_path, monkeypatch, wrong_size):
    path, _ = _fixture(tmp_path, monkeypatch)
    if wrong_size:
        # A verified tree for another size still cannot replace this occurrence.
        build = sw_rebuild.rebuild_isolated

        def wrong(*args, **kwargs):
            data, report = build(*args, **kwargs)
            base = next(f for f in data["features"] if f["type"] == "base_flange")
            base["params"]["thickness"] = 3
            return data, report

        monkeypatch.setattr(sw_rebuild, "rebuild_isolated", wrong)
    else:
        monkeypatch.setattr(sw_rebuild, "rebuild_isolated", lambda *a, **kw: ({}, {}))
    result = S.call("open_part", {"path": path})
    assert any("stored sheet metal body" in n for n in result["notes"])
    asm = S.APP.asm
    assert asm._local_body(asm.components[0]).volume == pytest.approx(13000 + 192 * math.pi)
    assert asm.components[0].part["features"][0]["type"] == "import"


def test_cancelling_sheet_history_stops_the_assembly_open(tmp_path, monkeypatch):
    path, _ = _fixture(tmp_path, monkeypatch)

    def cancel(*args, **kwargs):
        raise jobs.Cancelled()

    monkeypatch.setattr(sw_rebuild, "rebuild_isolated", cancel)
    with pytest.raises(jobs.Cancelled):
        support._open_sldasm_native(Path(path))
    assert "Fixture" not in S.APP.documents
