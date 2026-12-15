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
