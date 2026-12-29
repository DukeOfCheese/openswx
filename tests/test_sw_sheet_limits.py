"""The sheet metal attempt never costs a part its ordinary history, nor an assembly more than its share of time."""
import copy
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_saved_assembly import _config, _features, _ref, _write, _xml
from test_sw_sheet import _bracket, _source

from core_helpers import S, _sw_package, _sw_part
from openswx.commands import support
from openswx.core.document import PartDocument
from openswx.exchange import sldprt, sw_rebuild
from openswx.exchange.sw_rebuild import RebuildError, sheet
from openswx.exchange.sw_rebuild import rebuild as rb
from openswx.system import jobs


# --- children that go wrong in the attempt (top level: the child process imports them by name)

def _in_child(attempt, *args, **kwargs):
    """The real worker, on a part that it takes for sheet metal with a flat pattern."""
    sheet._FLANGES, sheet.flat_pattern, sheet.rebuild_sheet = set(), lambda *a: 1, attempt
    rb._rebuild_worker(*args, **kwargs)


def _dies(*args, **kwargs):
    _in_child(lambda *a, **k: os._exit(3), *args, **kwargs)


def _hangs(*args, **kwargs):
    _in_child(lambda *a, **k: time.sleep(600), *args, **kwargs)


def _fails_then_dies_at_the_fillet(path, config, conn, avoid=frozenset(), budget=150.0):
    def attempt(*a, **k):
        with Path(path + ".tries").open("a", encoding="utf-8") as f:
            f.write("x")

    class Conn:
        close = conn.close

        def send(self, msg):
            conn.send(msg)
            if msg[:2] == ("feature", "Fillet1") and "Fillet1" not in avoid:
                os._exit(3)
    _in_child(attempt, path, config, Conn(), avoid, budget)


def _whole_history(data, report):
    """fil_r5: a 100 x 60 x 20 block with one edge rounded, as the ordinary rebuild gives it."""
    assert "flat_pattern" not in report and report["features"] == ["Sketch1", "Boss-Extrude1", "Fillet1"]
    assert [f["type"] for f in data["features"]] == ["sketch", "extrude", "fillet"]


def test_a_crash_in_the_attempt_leaves_the_ordinary_history(tmp_path, monkeypatch):
    monkeypatch.setattr(rb, "_rebuild_worker", _dies)
    said = []
    _whole_history(*rb.rebuild_isolated(_sw_part(tmp_path, "fil_r5"), progress=lambda f, m: said.append(m)))
    assert "starting again without the flat pattern" in said


def test_a_hang_in_the_attempt_leaves_the_ordinary_history(tmp_path, monkeypatch):
    monkeypatch.setattr(rb, "_rebuild_worker", _hangs)
    monkeypatch.setattr(rb, "SHEET_TIME", 0.5)
    monkeypatch.setattr(rb, "SHEET_GRACE", 0.5)
    _whole_history(*rb.rebuild_isolated(_sw_part(tmp_path, "fil_r5")))


def test_a_failed_attempt_is_not_made_again_after_a_crash(tmp_path, monkeypatch):
    monkeypatch.setattr(rb, "_rebuild_worker", _fails_then_dies_at_the_fillet)
    path = _sw_part(tmp_path, "fil_r5")
    _, report = rb.rebuild_isolated(path)
    assert report["imported"] == ["Fillet1"]
    assert Path(path + ".tries").read_text(encoding="utf-8") == "x"


@pytest.mark.parametrize("worker", [_dies, _hangs])
def test_only_the_attempt_was_asked_for(tmp_path, monkeypatch, worker):
    monkeypatch.setattr(rb, "_rebuild_worker", worker)
    with pytest.raises(RebuildError, match="crashed" if worker is _dies else "took longer than 8 s"):
        rb.rebuild_isolated(_sw_part(tmp_path, "fil_r5"), timeout=60 if worker is _dies else 8, sheet_only=True)


# --- the clock of rebuild_isolated, with children that are scripts: [(seconds before it, message)]; None: it dies

def _scripted(monkeypatch, *children):
    now, started = [0.0], []

    class Process:
        sentinel, pid = "process", 1

        def __init__(self, target, args, kwargs, daemon):
            self.script = copy.deepcopy(children[len(started)])
            started.append(SimpleNamespace(avoid=args[3], budget=args[4], at=now[0], process=self))

        def start(self): pass
        def join(self, timeout): pass
        def kill(self): self.script = [(0, None)]
        def is_alive(self): return not (self.script and self.script[0] == (0, None))

    class Pipe:
        def poll(self): return False
        def close(self): pass
        def recv(self): return started[-1].process.script.pop(0)[1]

    def wait(handles, timeout):
        script = started[-1].process.script
        if not script or script[0][0] > timeout:
            now[0] += timeout
            if script:
                script[0] = (script[0][0] - timeout, script[0][1])
            return []
        now[0] += script[0][0]
        script[0] = (0, script[0][1])
        return ["process"] if script[0][1] is None else [handles[0]]

    pipe = Pipe()
    monkeypatch.setattr("multiprocessing.get_context", lambda kind: SimpleNamespace(Pipe=lambda duplex: (pipe, pipe), Process=Process))
    monkeypatch.setattr("multiprocessing.connection.wait", wait)
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    return now, started


START, FAILED = ("sheet", True), ("sheet", False, True)  # (True: a refusal, not chance)
DONE = ("ok", {"features": []}, {})
SHEET = sheet.SHEET


def test_the_time_of_a_failed_attempt_does_not_count(monkeypatch):
    now, started = _scripted(monkeypatch, [(4, START), (50, FAILED), (290, DONE)])
    assert rb.rebuild_isolated("part", timeout=300)[1] == {}
    assert now[0] == 344 and len(started) == 1
    _scripted(monkeypatch, [(4, START), (50, FAILED), (297, DONE)])
    with pytest.raises(RebuildError, match="took longer than 300 s"):  # (4 + 297: what main allows too)
        rb.rebuild_isolated("part", timeout=300)


@pytest.mark.parametrize("first, spent", [
    ([(4, START), (30, None)], 34), ([(4, START)], 4 + sheet.SHEET_TIME + rb.SHEET_GRACE),
    ([(4, START), (30, ("error", "RebuildError: it does not regenerate", None))], 34)])
def test_the_ordinary_rebuild_starts_with_all_its_time(monkeypatch, first, spent):
    now, started = _scripted(monkeypatch, first, [(299, DONE)])
    rb.rebuild_isolated("part", timeout=300)
    assert [s.avoid for s in started] == [frozenset(), {SHEET}]
    assert started[1].at == spent and started[1].budget == started[0].budget
    assert now[0] == spent + 299


def test_a_cancel_is_heard_during_the_attempt(monkeypatch):
    now, _ = _scripted(monkeypatch, [(4, START)])

    def progress(fraction, message):
        if now[0] > 20:
            raise jobs.Cancelled
    with pytest.raises(jobs.Cancelled):
        rb.rebuild_isolated("part", progress=progress)
    assert now[0] < 21


def test_a_cancel_at_the_first_word_stops_the_child(tmp_path, monkeypatch):
    import multiprocessing
    from multiprocessing.context import SpawnProcess
    started, joined = [], []
    start, join = SpawnProcess.start, SpawnProcess.join
    monkeypatch.setattr(SpawnProcess, "start", lambda self: (started.append(self), start(self))[1])
    monkeypatch.setattr(SpawnProcess, "join", lambda self, timeout=None: (joined.append(self), join(self, timeout))[1])

    def cancel(fraction, message):
        raise jobs.Cancelled
    with pytest.raises(jobs.Cancelled):
        rb.rebuild_isolated(_sw_part(tmp_path, "fil_r5"), progress=cancel)
    assert joined == started and len(started) == 1
    assert started[0].exitcode is not None and started[0] not in multiprocessing.active_children()


@pytest.mark.parametrize("first, chance", [
    ([(4, START), (30, None)], True), ([(4, START)], True), ([(4, START), (30, ("sheet", False, False)), (9, DONE)], True),
    ([(4, START), (30, FAILED), (9, DONE)], False), ([(4, START), (9, ("ok", {}, {"flat_pattern": {}}))], False),
    ([(4, DONE)], False)])
def test_the_result_says_when_the_attempt_ended_by_chance(monkeypatch, first, chance):
    refused = ("error", "RebuildError: no", None)
    _scripted(monkeypatch, first, [(9, ("ok", {}, {}))])
    assert rb.rebuild_isolated("part")[1].get("sheet_unfinished", False) == chance
    if "flat_pattern" not in str(first):
        _scripted(monkeypatch, [(t, refused if m and m[0] == "ok" else m) for t, m in first], [(9, refused)])
        with pytest.raises(RebuildError) as caught:
            rb.rebuild_isolated("part")
        assert getattr(caught.value, "sheet_unfinished", False) == chance


def test_a_finished_attempt_is_not_called_unfinished_when_it_was_all_that_was_asked(monkeypatch):
    _scripted(monkeypatch, [(4, START), (9, ("ok", {}, {"flat_pattern": {}}))])
    assert rb.rebuild_isolated("part", sheet_only=True)[1] == {"flat_pattern": {}}


# --- the attempt watches its own time

class _Clock:
    """Every look at the clock takes a second."""

    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        self.now += 1
        return self.now


def test_the_attempt_stops_wherever_its_time_ends(monkeypatch):
    folded, blank = _bracket()
    _source(monkeypatch, blank)
    clock = _Clock()
    monkeypatch.setattr(sheet, "time", clock)
    assert sheet.rebuild_sheet("sample", None, folded, PartDocument()) is not None
    whole = int(clock.now)
    assert whole > 100  # (the edges, each landmark of the blank, the points of both comparisons)
    for limit in range(1, whole, 9):
        clock.now = 0.0
        monkeypatch.setattr(sheet, "_END", [limit])
        doc = PartDocument()
        with pytest.raises(sheet.OutOfTime):
            sheet.rebuild_sheet("sample", None, folded, doc)
        assert clock.now == limit + 1 and not doc.features


@pytest.mark.parametrize("step", [
    lambda body: sheet._cylinders(body, 2),
    lambda body: sheet._Oracle(body).deviation(body, tick=sheet._check_time),
    lambda body: sheet._allowance(body.faces()[0], *[sheet.Plane.XY] * 2, sheet._landmarks(body.faces()[0]), 3, 1.5, 2)])
def test_the_slow_loops_look_at_the_clock(monkeypatch, step):
    monkeypatch.setattr(sheet, "_END", [0.0])
    with pytest.raises(sheet.OutOfTime):
        step(_bracket()[0])


@pytest.mark.parametrize("attempt", ["refuses", "runs out of time", "breaks"])
def test_a_part_opens_as_before_when_the_attempt_fails(tmp_path, monkeypatch, attempt):
    path = _sw_part(tmp_path, "fil_r5")
    plain = PartDocument("fil_r5")
    before = sw_rebuild.rebuild_part(path, plain)
    given = []

    def fails(*args, **kwargs):
        given.append(sheet._END[0] - time.monotonic())
        if attempt != "refuses":
            raise sheet.OutOfTime("it took longer") if attempt == "runs out of time" else ZeroDivisionError
    monkeypatch.setattr(sheet, "_FLANGES", set())
    monkeypatch.setattr(sheet, "flat_pattern", lambda *a: 1)
    monkeypatch.setattr(sheet, "rebuild_sheet", fails)
    doc = PartDocument("fil_r5")
    after = sw_rebuild.rebuild_part(path, doc)
    assert given == [pytest.approx(sheet.SHEET_TIME, abs=30)] and sheet._END == [float("inf")]
    assert (after["features"], after["imported"], after["partial"]) == (before["features"], [], None)
    assert after["volume"] == pytest.approx(before["stored_volume"])
    assert [f["type"] for f in doc.features] == [f["type"] for f in plain.features]
    with pytest.raises(RebuildError):
        sw_rebuild.rebuild_part(path, PartDocument(), sheet_only=True)


# --- assemblies

LONG = 4  # the configuration with a flat pattern


def _assembly(tmp_path, monkeypatch, names, rebuild=None):
    """One component of each part in `names`: all are the bracket, in files of their own. rebuild(path, timeout, progress)
    stands in for the child process."""
    folded, blank = _bracket()
    monkeypatch.setattr(sldprt, "read_sldprt", lambda path, config: (blank, []))
    monkeypatch.setattr(support, "_read_foreign", lambda path, config: (_bracket()[0], []))
    good = PartDocument()
    with monkeypatch.context() as m:
        _source(m, blank)
        report = sheet.rebuild_sheet("sample", LONG, folded, good)
    for name in names:
        (tmp_path / f"{name}.SLDPRT").write_bytes(_sw_package({
            "Contents/Config-4-Partition": bytes(20), "Contents/Config-7-Partition": bytes(20),
            "swXmlContents/Features": _features((LONG, "Long", "YES"), (7, "LongSM-FLAT-PATTERN", "NO"), own=name)}))
    path = tmp_path / "Fixture.SLDASM"
    _write(path, _xml({"a": path.name, **{f"p{i}": f"{n}.SLDPRT" for i, n in enumerate(names)}}, [
        *((f"m{i}", f"p{i}", _config("Long", LONG), []) for i in range(len(names))),
        ("top", "a", _config("Default", 3), [_ref(n, f"m{i}", 1, at=(200 * i, 0, 0)) for i, n in enumerate(names)])],
        [(3, "Default", "top", True)]))
    calls = []

    def isolated(path, config=None, timeout=300.0, progress=None, sheet_only=False):
        calls.append(SimpleNamespace(part=Path(path).stem, timeout=timeout, sheet_only=sheet_only))
        if rebuild:
            rebuild(path, timeout, progress)
        return good.to_dict(), report
    monkeypatch.setattr(sw_rebuild, "rebuild_isolated", isolated)
    return str(path), calls


def _open(path):
    result = S.call("open_part", {"path": path})
    imported = [c.part["features"][0]["type"] == "import" for c in S.APP.asm.components]
    S.APP.documents.clear()
    return [n for n in result["notes"] if "mates" not in n], imported


@pytest.fixture
def clock(monkeypatch):
    at = SimpleNamespace(now=1000.0, day=1.8e9)
    monkeypatch.setattr(support, "time", SimpleNamespace(monotonic=lambda: at.now, time=lambda: at.day))
    return at


def test_many_sheet_parts_share_one_time(tmp_path, monkeypatch, clock):
    """Twelve parts whose rebuilds never end: each is stopped at its limit, and all together at the assembly's."""
    def hangs(path, timeout, progress):
        clock.now += timeout
        raise RebuildError(f"rebuilding the history took longer than {timeout:g} s")
    path, calls = _assembly(tmp_path, monkeypatch, [f"P{i}" for i in range(12)], hangs)
    start = clock.now
    notes, imported = _open(path)
    assert clock.now - start <= support.SHEET_ASSEMBLY_TIME
    assert [c.timeout for c in calls] == [60] * 5 and all(c.sheet_only for c in calls)
    assert imported == [True] * 12
    assert len(notes) == 6 and all("it took longer than 60 s" in n for n in notes[:5])
    assert notes[5].startswith("7 components are shown with the stored sheet metal body, because the time")
    assert notes[5].endswith(": P5-1, P6-1, P7-1, P8-1, P9-1 and 2 more")


def test_the_last_part_gets_what_is_left(tmp_path, monkeypatch, clock):
    """35 s each: eight fit in 300 s, the ninth is stopped after the 20 s that are left, the tenth is not tried."""
    def slow(path, timeout, progress):
        clock.now += min(35, timeout)
        if timeout < 35:
            raise RebuildError(f"rebuilding the history took longer than {timeout:g} s")
    path, calls = _assembly(tmp_path, monkeypatch, [f"P{i}" for i in range(10)], slow)
    start = clock.now
    notes, imported = _open(path)
    assert clock.now - start == support.SHEET_ASSEMBLY_TIME
    assert [c.timeout for c in calls] == [60] * 7 + [55, 20] and imported == [False] * 8 + [True] * 2
    assert len(notes) == 1 and notes[0].endswith(": P8-1, P9-1")


def test_notes_are_few_and_name_no_path(tmp_path, monkeypatch):
    def breaks(path, timeout, progress):
        raise OSError(f"cannot read {path}")
    path, _ = _assembly(tmp_path, monkeypatch, [f"P{i}" for i in range(7)], breaks)
    notes, _ = _open(path)
    assert len(notes) == 6 and notes[5] == "and 2 more"
    assert notes[0] == "P0-1: using the stored sheet metal body (its features could not be used)"
    assert not any(str(tmp_path) in n or "SLDPRT" in n for n in notes)


def test_progress_stays_within_the_component(tmp_path, monkeypatch):
    def tells(path, timeout, progress):
        said.append("start")
        for step in [(0.0, None), (None, "checking the flat pattern"), (None, None), (0.5, "halfway"), (1.0, None)]:
            progress(*step)
        said.append("end")
    said = []
    path, _ = _assembly(tmp_path, monkeypatch, ["A", "B", "C", "D"], tells)
    monkeypatch.setattr(jobs, "progress", lambda fraction=None, message=None: said.append((fraction, message)))
    _open(path)
    for i in range(4):
        a, b = [k for k, v in enumerate(said) if v == "start"][i], [k for k, v in enumerate(said) if v == "end"][i]
        name = f"reading component {'ABCD'[i]}-1 ({i + 1} of 4)"
        assert said[a + 1:b] == [(i / 4, None), (None, f"{name}: checking the flat pattern"), (None, None),
                                 (i / 4 + 0.125, f"{name}: halfway"), ((i + 1) / 4, None)]


def test_the_component_check_is_cheap_and_catches_another_body(tmp_path, monkeypatch):
    """The point by point comparison stays in the child. A file replaced since shows in the exact measures: here the hole
    is 1 mm further along, which changes neither volume, area nor extents."""
    path, _ = _assembly(tmp_path, monkeypatch, ["A"])

    def not_here(*args, **kwargs):
        raise AssertionError("the comparison ran in the application's process")
    monkeypatch.setattr(sheet._Oracle, "deviation", not_here)
    assert _open(path) == ([], [False])
    from build123d import Plane, Solid
    moved = _bracket()[0].fuse(Solid.make_cylinder(2, 2, Plane((103, 25, 15), z_dir=(1, 0, 0)))).clean()
    moved = moved.cut(Solid.make_cylinder(2, 10, Plane((100, 26, 15), z_dir=(1, 0, 0))))
    assert moved.volume == pytest.approx(_bracket()[0].volume)
    monkeypatch.setattr(support, "_read_foreign", lambda path, config: (moved, []))
    notes, imported = _open(path)
    assert imported == [True] and "another body than the one stored" in notes[0]


# --- what is remembered

@pytest.fixture
def cached(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENSWX_CACHE", str(tmp_path / "cache"))


def test_a_refusal_is_paid_for_once(tmp_path, monkeypatch, cached, clock):
    def refuses(path, timeout, progress):
        raise RebuildError(f"RebuildError: {sheet.NOT_MATCHED}")
    path, calls = _assembly(tmp_path, monkeypatch, ["A"], refuses)
    first = _open(path)
    clock.day += 400 * 86400
    assert _open(path) == first and len(calls) == 1
    assert sheet.NOT_MATCHED in first[0][0]


@pytest.mark.parametrize("why", ["the geometry kernel crashed while rebuilding the history",
                                 "rebuilding the history took longer than 60 s"])
def test_a_crash_or_a_timeout_is_tried_again_the_next_day(tmp_path, monkeypatch, cached, clock, why):
    def fails(path, timeout, progress):
        raise RebuildError(why)
    path, calls = _assembly(tmp_path, monkeypatch, ["A"], fails)
    first = _open(path)
    clock.day += 3600
    assert _open(path) == first and len(calls) == 1
    clock.day += 86400
    _open(path)
    assert len(calls) == 2


def test_a_part_stopped_early_is_tried_when_there_is_more_time(tmp_path, monkeypatch, cached, clock):
    def slow(path, timeout, progress):
        clock.now += min(20, timeout)
        if timeout < 20:
            raise RebuildError(f"rebuilding the history took longer than {timeout:g} s")
    path, calls = _assembly(tmp_path, monkeypatch, ["A"], slow)
    monkeypatch.setattr(support, "SHEET_ASSEMBLY_TIME", 10.0)
    assert _open(path)[1] == [True] and _open(path)[1] == [True] and len(calls) == 1
    monkeypatch.setattr(support, "SHEET_ASSEMBLY_TIME", 300.0)
    assert _open(path) == ([], [False]) and len(calls) == 2


def test_a_cancelled_rebuild_leaves_nothing_behind(tmp_path, monkeypatch, cached):
    state = [jobs.Cancelled]

    def cancelled(path, timeout, progress):
        if state:
            raise state.pop()
    path, calls = _assembly(tmp_path, monkeypatch, ["A"], cancelled)
    with pytest.raises(jobs.Cancelled):
        support._open_sldasm_native(Path(path))
    assert _open(path) == ([], [False]) and len(calls) == 2


@pytest.mark.parametrize("opens", [True, False])
@pytest.mark.parametrize("chance", [True, False])
def test_an_ordinary_history_after_a_crashed_attempt_is_kept_for_a_day(tmp_path, monkeypatch, cached, clock, opens, chance):
    path, calls = _sw_part(tmp_path, "fil_r5"), []

    def isolated(path, config=None, progress=None):
        calls.append(path)
        if not opens:
            exc = RebuildError("not understood")
            exc.sheet_unfinished = chance
            raise exc
        doc = PartDocument()
        report = rb.rebuild_part(path, doc, config)
        return doc.to_dict(), {**report, **({"sheet_unfinished": True} if chance else {})}
    monkeypatch.setattr(sw_rebuild, "rebuild_isolated", isolated)
    for later, count in [(0, 1), (3600, 1), (86400, 2 if chance else 1)]:
        clock.day += later
        assert ("feature_history" in S.call("open_part", {"path": path})) == opens
        assert len(calls) == count


@pytest.mark.parametrize("refused", [False, True])
def test_a_file_replaced_during_the_rebuild_is_not_remembered(tmp_path, monkeypatch, cached, refused):
    def replaces(path, timeout, progress):
        with open(path, "ab") as f:
            f.write(b"saved again")
        if refused:
            raise RebuildError(sheet.NOT_MATCHED)
    path, calls = _assembly(tmp_path, monkeypatch, ["A"], replaces)
    before = (tmp_path / "A.SLDPRT").read_bytes()
    _open(path)
    (tmp_path / "A.SLDPRT").write_bytes(before)
    _open(path)
    assert len(calls) == 2


def test_a_part_and_an_assembly_share_the_rebuild(tmp_path, monkeypatch, cached):
    """The part opens in its active configuration, which the assembly asks for by id."""
    path, calls = _assembly(tmp_path, monkeypatch, ["A", "B"])
    result = S.call("open_part", {"path": str(tmp_path / "A.SLDPRT")})
    assert result["feature_history"]["flat_pattern"]
    S.APP.documents.clear()
    assert _open(path) == ([], [False, False])
    assert [(c.part, c.sheet_only) for c in calls] == [("A", False), ("B", True)]
    assert "feature_history" in S.call("open_part", {"path": str(tmp_path / "B.SLDPRT")})
    assert len(calls) == 2
