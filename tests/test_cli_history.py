"""The command line says when a SOLIDWORKS part's feature history was not rebuilt, and why (issue #24)."""
import json
from pathlib import Path

import pytest

from core_helpers import *  # noqa: F401,F403
from openswx import session as S
from openswx.__main__ import main

REASON = "Fillet1: feature type moSomethingNew_c is not supported yet"


def _refuse(monkeypatch):
    import openswx.exchange.sw_rebuild as sw_rebuild

    def refuse(path, config=None, timeout=300.0, progress=None):
        raise sw_rebuild.RebuildError(REASON)
    monkeypatch.setattr(sw_rebuild, "rebuild_isolated", refuse)


def _stored_volume(path):
    from openswx.exchange.sldprt import read_sldprt
    return read_sldprt(path)[0].volume


def test_convert_warns_when_the_history_is_not_rebuilt(tmp_path, monkeypatch, capsys):
    path = _sw_part(tmp_path, "fil_r5")
    _refuse(monkeypatch)
    out = tmp_path / "out.step"
    assert main(["convert", path, str(out)]) == 0
    assert out.exists()
    cap = capsys.readouterr()
    assert cap.out.strip().splitlines() == [str(out.resolve())]
    assert "feature history was not rebuilt" in cap.err and "moSomethingNew_c" in cap.err
    assert cap.err.startswith("openswx: warning: ")


def test_check_reports_why_the_history_was_not_rebuilt(tmp_path, monkeypatch, capsys):
    path = _sw_part(tmp_path, "fil_r5")
    _refuse(monkeypatch)
    assert main(["check", path]) == 0  # (the exit code is unchanged)
    cap = capsys.readouterr()
    report = json.loads(cap.out)
    assert report["history"] == {"rebuilt": False, "reason": REASON}
    assert len(report["warnings"]) == 1 and "not rebuilt" in report["warnings"][0]
    assert "not rebuilt" in cap.err


def test_check_summarises_a_rebuilt_history(tmp_path, monkeypatch, capsys):
    import openswx.exchange.sw_rebuild as sw_rebuild
    from openswx.core.document import PartDocument
    path = _sw_part(tmp_path, "fil_r5")

    def in_process(p, config=None, timeout=300.0, progress=None):
        doc = PartDocument(Path(p).stem)
        report = sw_rebuild.rebuild_part(p, doc, config)
        return doc.to_dict(), report
    monkeypatch.setattr(sw_rebuild, "rebuild_isolated", in_process)
    assert main(["check", path]) == 0
    cap = capsys.readouterr()
    report = json.loads(cap.out)
    assert report["history"]["rebuilt"] is True and report["history"]["imported"] == []
    assert report["history"]["stored_volume_mm3"] == pytest.approx(_stored_volume(path), rel=1e-6)
    assert "warnings" not in report
    assert cap.err == ""


def test_no_history_asked_no_warning(tmp_path, monkeypatch, capsys):
    path = _sw_part(tmp_path, "fil_r5")
    _refuse(monkeypatch)
    assert main(["convert", path, str(tmp_path / "out.step"), "--no-history"]) == 0
    assert capsys.readouterr().err == ""
    S.new_part("Blk")
    sk = S.create_sketch("Top")["sketch"]
    S.sketch_rectangle(sk, [-10, -10], [10, 10])
    S.extrude(sk, depth=5)
    src = S.save_part(str(tmp_path / "Blk"))["saved"]
    S.close_document("Blk")
    capsys.readouterr()
    assert main(["check", src]) == 0
    cap = capsys.readouterr()
    assert "history" not in json.loads(cap.out) and cap.err == ""


def test_massprops_stdout_stays_json(tmp_path, monkeypatch, capsys):
    path = _sw_part(tmp_path, "fil_r5")
    _refuse(monkeypatch)
    assert main(["massprops", path]) == 0
    cap = capsys.readouterr()
    assert json.loads(cap.out)["volume"] == pytest.approx(_stored_volume(path), rel=1e-6)
    assert "feature history was not rebuilt" in cap.err


def test_require_history_fails_the_check_when_the_history_is_not_rebuilt(tmp_path, monkeypatch, capsys):
    path = _sw_part(tmp_path, "fil_r5")
    _refuse(monkeypatch)
    assert main(["check", path, "--require-history"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["history"] == {"rebuilt": False, "reason": REASON}


def test_require_history_passes_a_rebuilt_history_and_files_without_one(tmp_path, monkeypatch, capsys):
    import openswx.exchange.sw_rebuild as sw_rebuild
    from openswx.core.document import PartDocument
    path = _sw_part(tmp_path, "fil_r5")

    def in_process(p, config=None, timeout=300.0, progress=None):
        doc = PartDocument(Path(p).stem)
        return doc.to_dict(), sw_rebuild.rebuild_part(p, doc, config)
    monkeypatch.setattr(sw_rebuild, "rebuild_isolated", in_process)
    assert main(["check", path, "--require-history"]) == 0
    S.new_part("Blk")
    sk = S.create_sketch("Top")["sketch"]
    S.sketch_rectangle(sk, [-10, -10], [10, 10])
    S.extrude(sk, depth=5)
    src = S.save_part(str(tmp_path / "Blk"))["saved"]
    S.close_document("Blk")
    capsys.readouterr()
    assert main(["check", src, "--require-history"]) == 0  # (no SOLIDWORKS history to require)


def test_the_feature_tree_keeps_why_the_history_was_not_rebuilt(tmp_path, monkeypatch):
    """The open warning is a toast in the app; the tree carries the reason for as long as the part is open,
    and after it is saved and opened again."""
    path = _sw_part(tmp_path, "fil_r5")
    _refuse(monkeypatch)
    res = S.call("open_part", {"path": path})
    assert "not rebuilt" in res["warning"]
    flagged = [f for f in S.call("get_model", {})["features"] if f.get("history_not_rebuilt")]
    assert [f["type"] for f in flagged] == ["import"] and flagged[0]["history_not_rebuilt"] == REASON
    saved = S.call("save_part", {"path": str(tmp_path / "flat.oswprt")})["saved"]
    S.call("close_document", {"name": res["model"]["name"]})
    S.call("open_part", {"path": saved})
    again = [f for f in S.call("get_model", {})["features"] if f.get("history_not_rebuilt")]
    assert [f["history_not_rebuilt"] for f in again] == [REASON]
