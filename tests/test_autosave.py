"""Autosave of local parts (openswx.system.autosave): a Preferences switch, off by default. On, a local part with a
file is written about two seconds after its last command, atomically, off the command path and on close; never a
preview's clone, never a half-done command, never a view-only or cloud part, and a change made while the write was
under way stays unsaved."""
import json
import os
import threading
import time
from types import SimpleNamespace

import pytest

from openswx import session as S
from openswx.session import APP
from openswx.system import autosave, settings


@pytest.fixture(autouse=True)
def _prefs(tmp_path_factory, monkeypatch):
    # xdist workers inherit the same OPENSWX_HOME. Keep this worker's autosave
    # preference out of other workers' Open Part and close-without-saving tests.
    monkeypatch.setenv("OPENSWX_HOME", str(tmp_path_factory.mktemp("autosave-prefs")))
    monkeypatch.setattr(autosave, "DEBOUNCE", 0.05)
    yield
    autosave.cancel_all()
    settings.reset()


def _on():
    S.set_settings({"autosave_local": True})


def _saved_block(tmp_path, name="block"):
    """A saved 40 x 20 x 6 block, open, with its file at tmp_path/name.oswprt."""
    S.new_part()
    sk = S.create_sketch("Top")["sketch"]
    S.sketch_rectangle(sk, [0, 0], [40, 20])
    S.extrude(sk, depth=6)
    p = tmp_path / f"{name}.oswprt"
    S.save_part(str(p))
    return p


def _same_as_document(p):
    return json.loads(p.read_text()) == json.loads(json.dumps(APP.active_doc.to_dict()))


def test_off_by_default_and_nothing_changes(tmp_path):
    assert settings.get("autosave_local") is False
    assert settings.SETTINGS["autosave_local"]["doc"] == "Save local parts automatically"
    p = _saved_block(tmp_path)
    before = p.read_bytes()
    S.set_material("Brass")
    assert autosave.wait_idle(2)
    assert p.read_bytes() == before and S.get_model()["dirty"]  # (as before: it waits for Save)
    S.save_part()
    assert not S.get_model()["dirty"] and p.read_bytes() != before


def test_written_after_the_last_command_not_before_and_once(tmp_path, monkeypatch):
    _on()
    p = _saved_block(tmp_path)
    monkeypatch.setattr(autosave, "DEBOUNCE", 0.4)
    writes = []
    real = autosave._write
    monkeypatch.setattr(autosave, "_write", lambda path, data: (writes.append(path), real(path, data))[1])
    before = p.read_bytes()
    for m in ("Brass", "Bronze", "Copper"):
        S.set_material(m)
        time.sleep(0.1)
    assert p.read_bytes() == before and writes == []  # (each command pushes the write back)
    assert autosave.wait_idle(5)
    assert len(writes) == 1 and _same_as_document(p)
    assert not S.get_model()["dirty"]  # (the file has it all)
    assert not list(tmp_path.glob("*.tmp"))


def test_an_untitled_part_is_not_written(tmp_path, monkeypatch):
    _on()
    monkeypatch.chdir(tmp_path)
    S.new_part()
    sk = S.create_sketch("Top")["sketch"]
    S.sketch_rectangle(sk, [0, 0], [10, 10])
    assert autosave.wait_idle(2)
    assert list(tmp_path.iterdir()) == [] and S.get_model()["dirty"]


def test_the_write_is_off_the_command_path_and_outside_the_lock(tmp_path, monkeypatch):
    _on()
    p = _saved_block(tmp_path)
    monkeypatch.setattr(autosave, "DEBOUNCE", 0.5)
    seen = {}
    real = autosave._write

    def write(path, data):
        seen["thread"] = threading.current_thread() is not threading.main_thread()
        got = APP.lock.acquire(blocking=False)  # (this thread holds nothing: another one could take the lock)
        if got:
            APP.lock.release()
        seen["lock_free"] = got
        return real(path, data)

    monkeypatch.setattr(autosave, "_write", write)
    t0 = time.perf_counter()
    S.set_material("Brass")
    assert time.perf_counter() - t0 < 0.4 and "thread" not in seen  # (the command returned; the write is later)
    assert autosave.wait_idle(5)
    assert seen == {"thread": True, "lock_free": True} and _same_as_document(p)


def test_a_preview_clone_is_never_written(tmp_path, monkeypatch):
    """Review focus 4: the write that falls due while a preview has its clone in APP.documents waits for it, and what
    it writes is the real document."""
    _on()
    p = _saved_block(tmp_path)
    real_doc = APP.active_doc
    S.set_material("Brass")  # (a write is pending now)
    real_call = S.call
    clones = []

    def slow(name, args):
        clones.append(APP.documents[APP.active])
        out = real_call(name, args)
        time.sleep(0.4)  # (the write is due meanwhile: it may not take the clone)
        return out

    monkeypatch.setattr(S, "call", slow)
    r = S.preview("extrude", {"sketch": "Sketch1", "depth": 99})
    monkeypatch.setattr(S, "call", real_call)
    assert r["ok"] and clones[0] is not real_doc and APP.documents[APP.active] is real_doc
    assert autosave.wait_idle(5)
    assert _same_as_document(p) and '"depth": 99' not in p.read_text() and len(json.loads(p.read_text())["features"]) == len(APP.active_doc.to_dict()["features"])
    assert S.get_feature("Boss-Extrude1")["params"]["depth"] == 6


def test_a_command_in_flight_is_never_written_half_done(tmp_path):
    _on()
    p = _saved_block(tmp_path)
    before = p.read_bytes()
    doc = APP.active_doc
    mid = {}

    @S.command(category="test")
    def _half_done():
        S.set_material("Brass")  # (the first half)
        doc.dirty = True
        autosave.schedule(APP, doc)  # (a write is due while the command is not finished)
        with S.unlocked():  # (a long computation: other threads get the lock)
            time.sleep(0.4)
            mid["file"] = p.read_bytes()
        S.set_material("Bronze")  # (the second half)

    try:
        S.call("_half_done", {})
    finally:
        S.COMMANDS.pop("_half_done", None)
    assert mid["file"] == before  # (not while it was running)
    assert autosave.wait_idle(5) and _same_as_document(p)
    assert "Bronze" in p.read_text() and "Brass" not in p.read_text()


def test_dirty_is_not_cleared_for_an_edit_the_file_does_not_hold(tmp_path, monkeypatch):
    _on()
    p = _saved_block(tmp_path)
    real = autosave._write
    state = {"n": 0, "dirty_after_first": None, "file_after_first": None}

    def write(path, data):
        state["n"] += 1
        if state["n"] == 1:
            S.set_material("Brass")  # (an edit between the snapshot and the write)
        return real(path, data)

    monkeypatch.setattr(autosave, "DEBOUNCE", 0.05)
    monkeypatch.setattr(autosave, "_write", write)
    S.set_material("Bronze")
    assert autosave.wait_idle(5)
    # two writes: the first held Bronze only (the edit came after its snapshot), the second has Brass too
    assert state["n"] == 2 and _same_as_document(p) and "Brass" in p.read_text() and not S.get_model()["dirty"]


def test_dirty_stays_when_the_edit_during_the_write_is_not_yet_saved(tmp_path, monkeypatch):
    _on()
    p = _saved_block(tmp_path)
    real = autosave._write
    seen = {}

    def write(path, data):
        if "first" not in seen:
            seen["first"] = True
            monkeypatch.setattr(autosave, "DEBOUNCE", 30)  # (no second write while this is looked at)
            S.set_material("Brass")
            tmp = real(path, data)
            seen["file_has_brass"] = "Brass" in p.read_text()
            return tmp
        return real(path, data)

    monkeypatch.setattr(autosave, "_write", write)
    S.set_material("Bronze")
    deadline = time.time() + 5
    while "file_has_brass" not in seen and time.time() < deadline:
        time.sleep(0.01)
    time.sleep(0.3)
    assert seen["file_has_brass"] is False and S.get_model()["dirty"]  # (not saved, so not marked so)
    autosave.flush_all()
    assert not S.get_model()["dirty"] and "Brass" in p.read_text()


def test_a_pending_write_is_flushed_when_the_part_is_closed(tmp_path, monkeypatch):
    _on()
    p = _saved_block(tmp_path)
    monkeypatch.setattr(autosave, "DEBOUNCE", 30)
    S.set_material("Brass")
    want = json.loads(json.dumps(APP.active_doc.to_dict()))
    assert json.loads(p.read_text()) != want
    S.close_document()
    assert json.loads(p.read_text()) == want
    assert autosave.pending() == 0


def test_flush_all_writes_every_pending_part_for_exit(tmp_path, monkeypatch):
    _on()
    p = _saved_block(tmp_path)
    monkeypatch.setattr(autosave, "DEBOUNCE", 30)
    S.set_material("Brass")
    autosave.flush_all()
    assert _same_as_document(p) and autosave.pending() == 0


def test_closing_with_autosave_off_discards_as_before(tmp_path, monkeypatch):
    p = _saved_block(tmp_path)
    before = p.read_bytes()
    monkeypatch.setattr(autosave, "DEBOUNCE", 30)
    S.set_material("Brass")
    S.close_document()
    assert p.read_bytes() == before


def test_view_only_and_cloud_parts_are_never_written(tmp_path):
    _on()
    p = _saved_block(tmp_path)
    before = p.read_bytes()
    doc = APP.active_doc
    doc.dirty = True
    doc.view_only = {"reason": "read_only_file", "message": "read only"}
    autosave.schedule(APP, doc)
    assert autosave.wait_idle(2) and p.read_bytes() == before
    doc.view_only = None
    doc._collab = SimpleNamespace(closed=False, view_only=lambda: None)  # (a cloud part: the server keeps it)
    autosave.schedule(APP, doc)
    assert autosave.wait_idle(2) and p.read_bytes() == before
    del doc._collab
    autosave.schedule(APP, doc)  # (and a normal one does)
    assert autosave.wait_idle(2) and _same_as_document(p)


def test_the_write_is_atomic_and_retries_a_sharing_violation(tmp_path, monkeypatch):
    _on()
    p = _saved_block(tmp_path)
    real = os.replace
    fails = {"n": 2}

    def replace(src, dst):
        if str(src).endswith(".tmp") and fails["n"]:
            fails["n"] -= 1
            raise PermissionError("in use")
        real(src, dst)

    from openswx.collab import store
    monkeypatch.setattr(store, "REPLACE_WAIT", 0.001)
    monkeypatch.setattr(os, "replace", replace)
    S.set_material("Brass")
    assert autosave.wait_idle(5)
    monkeypatch.setattr(os, "replace", real)
    assert fails["n"] == 0 and _same_as_document(p) and not list(tmp_path.glob("*.tmp"))


def test_a_failed_write_keeps_the_old_file_and_the_part_dirty(tmp_path, monkeypatch):
    _on()
    p = _saved_block(tmp_path)
    before = p.read_bytes()
    real = os.replace
    from openswx.collab import store
    monkeypatch.setattr(store, "REPLACE_WAIT", 0.001)

    def locked(src, dst):
        if str(src).endswith(".tmp"):
            raise PermissionError("locked")
        real(src, dst)

    monkeypatch.setattr(os, "replace", locked)
    S.set_material("Brass")
    assert autosave.wait_idle(5)
    monkeypatch.setattr(os, "replace", real)
    assert p.read_bytes() == before and S.get_model()["dirty"]
    S.save_part()  # (the user's own Save still works)
    assert not S.get_model()["dirty"]


def test_a_file_trashed_or_deleted_is_not_recreated(tmp_path):
    _on()
    p = _saved_block(tmp_path)
    p.unlink()  # (the user trashed it in Explorer, or files_delete removed it)
    S.set_material("Brass")
    assert autosave.wait_idle(5)
    assert not p.exists() and not list(tmp_path.glob("*.tmp")) and S.get_model()["dirty"]


def test_a_rename_between_snapshot_and_write_leaves_no_stale_copy(tmp_path, monkeypatch):
    _on()
    p = _saved_block(tmp_path)
    monkeypatch.setenv("OPENSWX_DOCUMENTS", str(tmp_path))  # (the "local" root of files_rename)
    new = tmp_path / "renamed.oswprt"
    real = autosave._write
    done = []

    def write(path, data):
        tmp = real(path, data)
        if not done:  # (files_rename runs after the snapshot, before the replace)
            done.append(1)
            S.call("files_rename", {"root": "local", "key": p.name, "name": new.name})
        return tmp

    monkeypatch.setattr(autosave, "_write", write)
    S.set_material("Brass")
    assert autosave.wait_idle(5)
    assert not p.exists() and not list(tmp_path.glob("*.tmp"))
    # (the rename was itself a command that scheduled the part: the new path is written by that, not the old one)
    assert json.loads(new.read_text()) == json.loads(json.dumps(APP.active_doc.to_dict()))
    assert "Brass" in new.read_text() and not S.get_model()["dirty"]


def test_two_writes_of_one_file_do_not_share_a_temp_name(tmp_path):
    p = _saved_block(tmp_path)
    a, b = autosave._write(str(p), b"{}"), autosave._write(str(p), b"{}")
    assert a != b and a.exists() and b.exists()
    a.unlink()
    b.unlink()


def test_dirty_stays_after_a_change_that_did_not_move_the_version(tmp_path, monkeypatch):
    """A change made to the part without a command (so app.version did not move) between the snapshot and the
    replace: the file lacks it, so the part stays unsaved."""
    _on()
    p = _saved_block(tmp_path)
    real = autosave._write
    seen = []

    def write(path, data):
        if not seen:
            seen.append(1)
            monkeypatch.setattr(autosave, "DEBOUNCE", 30)
            APP.active_doc.set_material("Brass", None, None)  # (straight on the document: no bump)
        return real(path, data)

    monkeypatch.setattr(autosave, "_write", write)
    S.set_material("Bronze")
    assert autosave.wait_idle(5)
    assert seen and "Brass" not in p.read_text() and S.get_model()["dirty"]


def test_a_temp_file_is_removed_when_a_check_raises(tmp_path, monkeypatch):
    _on()
    _saved_block(tmp_path)
    monkeypatch.setattr(autosave, "DEBOUNCE", 30)
    S.set_material("Brass")
    real = autosave.eligible
    calls = {"n": 0}

    def eligible(doc):
        calls["n"] += 1
        if calls["n"] == 3:  # (flush, the snapshot, then the check before the replace)
            raise RuntimeError("boom")
        return real(doc)

    monkeypatch.setattr(autosave, "eligible", eligible)
    autosave.flush(APP, APP.active_doc)
    assert calls["n"] == 3 and not list(tmp_path.glob("*.tmp"))


def test_an_orphaned_temp_file_is_swept_once_old(tmp_path, monkeypatch):
    _on()
    p = _saved_block(tmp_path)
    old = tmp_path / f"{p.name}.123.456.789.tmp"
    new = tmp_path / f"{p.name}.123.456.790.tmp"
    other = tmp_path / f"{p.name}.notours.tmp"
    for f in (old, new, other):
        f.write_bytes(b"{}")
    hour_ago = time.time() - autosave.STALE_TEMP - 60
    os.utime(old, (hour_ago, hour_ago))
    os.utime(other, (hour_ago, hour_ago))
    S.set_material("Brass")
    assert autosave.wait_idle(5) and _same_as_document(p)
    assert not old.exists() and new.exists() and other.exists()  # (only ours, and only old ones)


def test_flush_all_waits_for_a_held_lock_once_not_per_part(tmp_path, monkeypatch):
    _on()
    p1 = _saved_block(tmp_path, "one")
    S.set_material("Brass")
    p2 = _saved_block(tmp_path, "two")
    S.set_material("Brass")
    autosave.cancel_all()
    for d in APP.documents.values():
        d.dirty = True
    before = (p1.read_bytes(), p2.read_bytes())
    monkeypatch.setattr(autosave, "EXIT_WAIT", 0.3)
    holding, release = threading.Event(), threading.Event()

    def hold():
        with APP.lock:
            holding.set()
            release.wait(10)

    t = threading.Thread(target=hold)
    t.start()
    holding.wait(5)
    t0 = time.monotonic()
    try:
        autosave.flush_all()
        took = time.monotonic() - t0
    finally:
        release.set()
        t.join()
    assert took < 1.0  # (one EXIT_WAIT in all, not one per part)
    # (the lock was never free: neither part was written, and both still show they are unsaved)
    assert (p1.read_bytes(), p2.read_bytes()) == before
    assert all(d.dirty for d in APP.documents.values())


def test_a_part_changed_by_a_command_that_ends_on_another_is_written(tmp_path, monkeypatch):
    """Every part a command leaves unsaved is scheduled, not only the active one."""
    _on()
    p = _saved_block(tmp_path, "first")
    first = APP.active
    monkeypatch.setattr(autosave, "DEBOUNCE", 30)
    S.set_material("Brass")
    autosave.cancel_all()  # (as if that change had not been scheduled: only the active part was, before)
    _saved_block(tmp_path, "second")
    assert APP.active != first and APP.documents[first].dirty
    monkeypatch.setattr(autosave, "DEBOUNCE", 0.05)
    S.set_material("Bronze")  # (on the second part)
    assert autosave.wait_idle(5)
    assert "Brass" in p.read_text() and not APP.documents[first].dirty


def test_cancel_all_stops_the_thread_and_the_next_change_starts_another(tmp_path):
    """Between tests (conftest) nothing of autosave runs on: a write, or its read of the settings, behind the next
    test's back made that test's reset of settings.json fail on Windows (the file was open)."""
    _on()
    p = _saved_block(tmp_path)
    S.set_material("Brass")
    t = autosave._state["thread"]
    assert t is not None and t.is_alive()
    assert autosave.cancel_all(5)
    assert not t.is_alive() and autosave.pending() == 0
    S.set_material("Bronze")
    assert autosave._state["thread"] is not t and autosave.wait_idle(5)
    assert "Bronze" in p.read_text()


@pytest.mark.parametrize("meanwhile", ["later", "schedule"])
def test_cancel_all_holds_against_a_write_put_off_or_a_schedule_while_it_stops(tmp_path, monkeypatch, meanwhile):
    """A write under way that finds a command running ("later") is not put back once stopping, and a change
    scheduled while cancel_all stops the thread is dropped with the rest: cancel_all ends at once, nothing pending."""
    _on()
    p = _saved_block(tmp_path)
    doc = APP.active_doc
    inside, go = threading.Event(), threading.Event()

    def save(app, d, force=False, deadline=None):
        inside.set()
        go.wait(5)
        return "later"
    monkeypatch.setattr(autosave, "_save", save)
    S.set_material("Brass")
    assert inside.wait(5)
    got = []
    t = threading.Thread(target=lambda: got.append(autosave.cancel_all(5)))
    t.start()
    deadline = time.monotonic() + 5
    while not autosave._state["cancelling"] and time.monotonic() < deadline:
        time.sleep(0.005)
    if meanwhile == "schedule":
        doc.dirty = True
        autosave.schedule(APP, doc)
    t0 = time.monotonic()
    go.set()
    t.join(10)
    assert got == [True] and time.monotonic() - t0 < 2 and autosave.pending() == 0
    assert autosave._state["thread"] is None or not autosave._state["thread"].is_alive()
    assert p.exists()


def test_a_command_reads_the_setting_only_when_a_part_qualifies(tmp_path, monkeypatch):
    """schedule_changed runs after every command on whatever thread ran it: with no unsaved local part that has a
    file, it does not open settings.json."""
    _on()
    reads = []
    real = settings.get
    monkeypatch.setattr(settings, "get", lambda key: (reads.append(key), real(key))[1])
    S.new_part()
    sk = S.create_sketch("Top")["sketch"]
    S.sketch_rectangle(sk, [0, 0], [10, 10])  # (unsaved, but no file: nothing to write)
    assert "autosave_local" not in reads
