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
