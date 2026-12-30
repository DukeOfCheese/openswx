"""Things that go wrong only when two happen at once. Each test forces the overlap at the critical point (a hook
that runs the other side there), never by sleeping and hoping."""

import asyncio
import itertools
import json
import os
import threading
import time
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from openswx import session as S
from openswx.server import web_server
from openswx.server.web_server import create_app
from openswx.system import autosave, jobs, recent, recovery, safefile, settings, snapshots

URL = "http://127.0.0.1:8765"
WAIT = 0.4  # how long the other side gets at the critical point: done by then, unless a lock (rightly) holds it off


class Meanwhile:
    """Runs `fn` on another thread at the critical point: call it there. It goes on once fn is done, or after WAIT
    when fn has to wait for what the caller holds; `end()` then waits for it and raises what it raised."""

    def __init__(self, fn):
        self.fn, self.thread, self.result, self.error, self.held_off = fn, None, None, None, False

    def _run(self):
        try:
            self.result = self.fn()
        except BaseException as exc:  # noqa: BLE001 - raised by end()
            self.error = exc

    def __call__(self):
        if self.thread is None:  # (once)
            self.thread = threading.Thread(target=self._run, daemon=True)
            self.thread.start()
            self.thread.join(WAIT)
            self.held_off = self.thread.is_alive()

    def end(self):
        assert self.thread is not None, "the overlap did not happen"
        self.thread.join(20)
        assert not self.thread.is_alive(), "deadlock"
        if self.error is not None:
            raise self.error
        return self.result


def before(monkeypatch, owner, name, hook):
    """Run `hook` each time just before `owner.name` does its work."""
    real = getattr(owner, name)

    def wrapped(*args, **kwargs):
        hook()
        return real(*args, **kwargs)
    monkeypatch.setattr(owner, name, wrapped)
    return real


def block(name, depth=5):
    S.new_part(name)
    sk = S.create_sketch("Top")["sketch"]
    S.sketch_rectangle(sk, [0, 0], [40, 20])
    S.extrude(sk, depth)
    return S.APP.documents[name]


# --- commands --------------------------------------------------------------------------------------------------

def test_a_command_is_recorded_in_the_document_it_changed(monkeypatch):
    """Another client switches documents the moment a command has let go of the lock."""
    a, b = block("A"), block("B")
    S.activate_document("A")
    was = len(b.journal)
    switch = Meanwhile(lambda: S.call("activate_document", {"name": "B"}))
    before(monkeypatch, S, "_journal", switch)
    S.call("set_custom_property", {"name": "Rev", "value": "7"})
    switch.end()
    assert a.properties["Rev"] == "7" and "Rev" not in b.properties
    assert a.journal[-1] == {"command": "set_custom_property", "args": {"name": "Rev", "value": "7"}}
    assert len(b.journal) == was


def test_a_preview_as_the_last_document_closes():
    """The panel's preview arrives after its document was closed: it runs on a copy like any other."""
    block("Only")
    S.close_document("Only")
    r = S.preview("reference_plane", {"reference": "Front", "offset": 10})
    assert None not in S.APP.documents
    assert r["ok"], r
    assert [f["type"] for d in S.APP.documents.values() for f in d.features] == []


def test_two_clients_edit_at_once():
    doc = block("Shared")
    n, start = 12, threading.Barrier(2)
    errors = []

    def edit(who):
        start.wait(10)
        try:
            for i in range(n):
                S.call("set_custom_property", {"name": f"{who}{i}", "value": str(i)}, who)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)
    ts = [threading.Thread(target=edit, args=(w,)) for w in ("ui", "agent")]
    [t.start() for t in ts]
    [t.join(30) for t in ts]
    assert not errors
    want = {f"{w}{i}": str(i) for w in ("ui", "agent") for i in range(n)}
    assert {k: v for k, v in doc.properties.items() if k in want} == want
    assert len([j for j in doc.journal if j["command"] == "set_custom_property"]) == 2 * n
    for _ in range(2 * n):
        S.undo()
    assert not set(want) & set(doc.properties)


def test_undo_while_a_preview_is_computed(monkeypatch):
    doc = block("P")
    real = S.call
    undo = Meanwhile(lambda: real("undo", {}))

    def call(name, *args, **kwargs):
        if name == "reference_plane":
            undo()
        return real(name, *args, **kwargs)
    monkeypatch.setattr(S, "call", call)
    assert S.preview("reference_plane", {"reference": "Front", "offset": 10})["ok"]
    undo.end()
    assert undo.held_off and S.APP.documents["P"] is doc
    assert [f["type"] for f in doc.features] == ["sketch"]


# --- the server ------------------------------------------------------------------------------------------------

def test_state_is_of_one_moment(monkeypatch):
    """Another client switches documents between the two halves of GET /api/state."""
    block("A"), block("B")
    switch = Meanwhile(lambda: S.call("activate_document", {"name": "A"}))
    entry = S.COMMANDS["list_documents"]
    monkeypatch.setitem(S.COMMANDS, "list_documents", {**entry, "fn": lambda: (switch(), entry["fn"]())[1]})
    with TestClient(create_app(mount_mcp=False, token=None), base_url=URL) as c:
        st = c.get("/api/state").json()
    switch.end()
    assert st["model"]["name"] == st["documents"]["active"] == "B"


def test_download_while_a_preview_is_shown(monkeypatch):
    """Save from the browser while a feature panel previews: the file has the part, not the unconfirmed feature."""
    doc = block("P")
    with TestClient(create_app(mount_mcp=False, token=None), base_url=URL) as c:
        get = Meanwhile(lambda: c.get("/api/download").json())
        real = type(doc).mesh

        def mesh(self, *args, **kwargs):  # (the preview has added its feature to the copy)
            get()
            return real(self, *args, **kwargs)
        monkeypatch.setattr(type(doc), "mesh", mesh)
        assert S.preview("reference_plane", {"reference": "Front", "offset": 10})["ok"]
        got = get.end()
    assert [f["type"] for f in got["features"]] == ["sketch", "extrude"]


def _stream(app, page=None):
    async def connected():
        return False
    events = next(r.endpoint for r in app.routes if getattr(r, "path", None) == "/api/events")
    return events(SimpleNamespace(scope={}, is_disconnected=connected), page=page)


def _collab(monkeypatch, **attrs):
    import sys
    mod = ModuleType("openswx.collab.doc")
    mod.CLIENTS, mod.REVISION = {}, [1]
    mod.status = lambda: {"revision": mod.REVISION[0], "documents": []}
    for k, v in attrs.items():
        setattr(mod, k, v)
    monkeypatch.setitem(sys.modules, "openswx.collab.doc", mod)
    return mod


def test_a_change_while_an_event_is_put_together_is_announced(monkeypatch):
    """A command finishes while the event stream reads the collaboration status: the page must hear of it."""
    def status():
        if not edited:
            edited.append(1)
            S.APP.bump("extrude", {}, True)
        return {"revision": 1, "documents": []}
    edited = []
    _collab(monkeypatch, status=status)
    app = create_app(mount_mcp=False, token=None)

    async def go():
        stream = (await _stream(app)).body_iterator
        seen = 0
        while seen < S.APP.version:
            seen = json.loads((await asyncio.wait_for(anext(stream), 3)).removeprefix("data: "))["version"]
        await stream.aclose()
    asyncio.run(go())
    assert edited


def test_a_page_that_reconnected_keeps_its_locks_for_the_whole_grace(monkeypatch):
    """The stream drops, comes back and drops again: the first drop's timer must not free the locks."""
    freed, timers = [], []
    _collab(monkeypatch, release_owner=freed.append)
    page = "page-0123456789"

    async def sleep(seconds):
        if seconds != 7.0:
            return await asyncio.sleep(0)
        ev = asyncio.Event()
        timers.append(ev)
        await ev.wait()
    monkeypatch.setenv("OPENSWX_COLLAB_PAGE_GRACE", "7")
    monkeypatch.setattr(web_server, "asyncio", SimpleNamespace(
        sleep=sleep, to_thread=asyncio.to_thread, get_running_loop=asyncio.get_running_loop))
    app = create_app(mount_mcp=False, token=None)

    async def until(cond):
        for _ in range(500):
            if cond():
                return True
            await asyncio.sleep(0.005)
        return False

    async def visit():
        stream = (await _stream(app, page)).body_iterator
        await anext(stream)
        await stream.aclose()

    async def go():
        await visit()
        assert await until(lambda: len(timers) == 1)
        await visit()
        assert await until(lambda: len(timers) == 2)
        timers[0].set()
        for _ in range(20):
            await asyncio.sleep(0.005)
        assert freed == []  # (the page was here a moment ago)
        timers[1].set()
        assert await until(lambda: freed == [page])
    asyncio.run(go())


def test_first_requests_at_once_make_one_document():
    paths = ["/api/state", "/api/mesh", "/api/mesh.bin", "/api/download", "/", "/api/state", "/api/download"]
    start = threading.Barrier(len(paths))
    got = {}
    with TestClient(create_app(mount_mcp=False, token=None), base_url=URL) as c:
        def get(i):
            start.wait(10)
            got[i] = c.get(paths[i]).status_code
        ts = [threading.Thread(target=get, args=(i,)) for i in range(len(paths))]
        [t.start() for t in ts]
        [t.join(30) for t in ts]
    assert got == dict.fromkeys(range(len(paths)), 200)
    assert len(S.APP.documents) == 1


def test_close_while_its_mesh_is_fetched(monkeypatch):
    doc = block("Going")
    close = Meanwhile(lambda: S.call("close_document", {"name": "Going"}))
    real = type(doc).mesh

    def mesh(self, *args, **kwargs):
        close()
        return real(self, *args, **kwargs)
    monkeypatch.setattr(type(doc), "mesh", mesh)
    with TestClient(create_app(mount_mcp=False, token=None), base_url=URL) as c:
        m = c.get("/api/mesh").json()
    close.end()
    assert close.held_off and len(m["faces"]) == 6 and "Going" not in S.APP.documents


# --- jobs -----------------------------------------------------------------------------------------------------

def test_cancel_at_the_moment_a_job_finishes():
    """A cancel that is answered "yes" is never followed by "done"."""
    gate = threading.Event()
    jid = jobs.start("work", lambda: gate.wait(10))
    cancel = Meanwhile(lambda: jobs.cancel(jid))

    class Flag(threading.Event):
        def is_set(self):
            was = super().is_set()
            cancel()  # (just after the job looked whether it was cancelled)
            return was
    jobs.get(jid)["cancel"] = Flag()
    gate.set()
    jobs.wait(jid, 10)
    assert cancel.end() == (jobs.get(jid)["state"] == "cancelled")


def test_a_failed_job_is_never_seen_without_its_reason():
    seen = []

    class Odd(Exception):
        def __str__(self):  # (the reason is being written down: what does a poll say now?)
            seen.append(jobs.public(jobs._TL.job))
            return "no room"

    def work():
        raise Odd
    jid = jobs.start("work", work)
    jobs.wait(jid, 10)
    assert jobs.public(jobs.get(jid))["error"] == "no room"
    assert seen and all(s["state"] == "running" for s in seen)


def test_a_step_that_cannot_be_recorded_is_not_a_failed_command(monkeypatch):
    """The command went through: a macro or journal that cannot take it is logged, and it is logged once, as done."""
    class Full(list):
        def append(self, item):
            raise RuntimeError("no room")
    doc = S.new_part("Work") and S.APP.documents["Work"]
    monkeypatch.setattr(S.APP, "macro", Full())
    warned = []
    monkeypatch.setattr(S._LOG, "exception", lambda msg, *a: warned.append(msg % a))
    monkeypatch.setattr(S.APP, "log", [])  # (it keeps the last 200 commands: a full one does not grow)
    monkeypatch.setattr(S, "_journal", lambda name, arguments: Full().append(name))
    S.set_custom_property("Rev", "1")
    assert doc.properties["Rev"] == "1" and doc.dirty
    assert [e["ok"] for e in S.APP.log] == [True]
    assert len(warned) == 2 and doc.journal is None  # (a script with a step missing is not offered)


# --- settings, recent files -------------------------------------------------------------------------------------

@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENSWX_HOME", str(tmp_path / "home"))
    return tmp_path / "home"


def test_two_threads_change_settings(home, monkeypatch):
    other = Meanwhile(lambda: settings.update({"units": "in"}))
    real = settings.json.dumps
    monkeypatch.setattr(settings, "json", SimpleNamespace(
        loads=json.loads, dumps=lambda *a, **k: (other(), real(*a, **k))[1]))  # (read, changed, not yet written)
    settings.update({"image_width": 640})
    other.end()
    assert settings.get("units") == "in" and settings.get("image_width") == 640


def test_a_settings_file_open_elsewhere_for_a_moment(home, monkeypatch):
    """On Windows a file someone reads just then cannot be replaced: tried again, as for documents."""
    settings.update({"units": "in"})
    real, fails = os.replace, [1]

    def replace(src, dst):
        if fails and str(dst).endswith("settings.json"):
            fails.pop()
            raise PermissionError(13, "in use", str(dst))
        return real(src, dst)
    monkeypatch.setattr(os, "replace", replace)
    settings.update({"image_width": 640})
    assert not fails and settings.get("units") == "in" and settings.get("image_width") == 640


def unreadable(monkeypatch, times):
    """settings.json cannot be read the next `times` times (another program is replacing it)."""
    real, left = Path.read_text, [times]

    def read_text(self, *args, **kwargs):
        if self.name == "settings.json" and left[0] > 0:
            left[0] -= 1
            raise PermissionError(13, "in use", str(self))
        return real(self, *args, **kwargs)
    monkeypatch.setattr(Path, "read_text", read_text)
    monkeypatch.setattr(safefile, "WAIT", 0)
    return left


@pytest.mark.parametrize("change", ["update", "reset"])
def test_a_settings_file_that_cannot_be_read_for_a_moment(home, monkeypatch, change):
    settings.update({"units": "in"})
    f = home / "settings.json"
    f.write_text(json.dumps({"units": "in", "future_key": [1]}))
    left = unreadable(monkeypatch, 2)
    settings.update({"image_width": 640}) if change == "update" else settings.reset()
    assert left == [0]
    assert json.loads(f.read_bytes()) == ({"units": "in", "image_width": 640, "future_key": [1]} if change == "update"
                                          else {"future_key": [1]})


@pytest.mark.parametrize("change", [{"values": {"image_width": 640}}, {"reset": True}])
def test_a_settings_file_that_cannot_be_read_is_left_alone(home, monkeypatch, change):
    settings.update({"units": "in"})
    was = (home / "settings.json").read_bytes()
    left = unreadable(monkeypatch, 1000)
    with pytest.raises(S.CommandError, match="cannot be read"):
        S.call("set_settings", change)
    assert (home / "settings.json").read_bytes() == was
    assert settings.get("units") == "mm"  # (looked up meanwhile: the default, without waiting again)
    before_ = left[0]
    settings.get("units")
    assert before_ - left[0] == 1
    left[0] = 0
    assert settings.get("units") == "in"


@pytest.mark.parametrize("damaged", [b'{"units": "in",', b"[1]", b"\xff\xfe{"])
def test_a_damaged_settings_file_is_set_aside_when_settings_change(home, damaged):
    home.mkdir()
    (home / "settings.json").write_bytes(damaged)
    assert settings.get("units") == "mm" and (home / "settings.json").read_bytes() == damaged  # (a look changes nothing)
    settings.update({"image_width": 640})
    assert json.loads((home / "settings.json").read_text()) == {"image_width": 640}
    assert [f.read_bytes() for f in home.glob("settings.json.damaged-*")] == [damaged]


def test_a_damaged_settings_file_put_right_just_before_it_is_set_aside(home, monkeypatch):
    """Another openswx writes a whole file after this one has read the damaged one: that file is the one changed."""
    home.mkdir()
    f = home / "settings.json"
    f.write_text("{not json")
    real, fixes = json.loads, [json.dumps({"units": "in"})]

    def loads(text):  # (the damaged text has been read, and not yet acted on)
        if fixes and text == "{not json":
            f.write_text(fixes.pop())
        return real(text)
    monkeypatch.setattr(settings, "json", SimpleNamespace(loads=loads, dumps=json.dumps))
    settings.update({"image_width": 640})
    assert not fixes and json.loads(f.read_text()) == {"units": "in", "image_width": 640}
    assert not list(home.glob("settings.json.damaged-*"))


def test_a_settings_file_saved_with_a_byte_order_mark(home):
    home.mkdir()
    (home / "settings.json").write_text('{"units": "in"}', encoding="utf-8-sig")
    assert settings.get("units") == "in"
    settings.update({"image_width": 640})
    assert json.loads((home / "settings.json").read_text()) == {"units": "in", "image_width": 640}
    assert not list(home.glob("settings.json.damaged-*"))


def test_clearing_recent_files_while_one_is_added(home, monkeypatch, tmp_path):
    recent.add(tmp_path / "old.oswprt")
    clear = Meanwhile(recent.clear)
    before(monkeypatch, recent, "_write", clear)  # (the list was read, and not yet written)
    recent.add(tmp_path / "new.oswprt")
    clear.end()
    assert "old.oswprt" not in [e["name"] for e in recent.entries()]


# --- undo snapshots -------------------------------------------------------------------------------------------

def test_the_last_other_snapshot_of_a_body_goes_while_one_is_made(monkeypatch):
    """Closing a part frees its undo steps at any moment, also while another part with the same body makes one."""
    body = "b" * 5000
    held = [snapshots.pack({"brep": body})]
    real = json.dumps
    monkeypatch.setattr(snapshots, "json", SimpleNamespace(loads=json.loads, dumps=lambda v: (held.clear(), real(v))[1]))
    s = snapshots.pack({"brep": body, "n": 2})
    assert not held
    assert snapshots.unpack(s) == {"brep": body, "n": 2}


# --- recovery ---------------------------------------------------------------------------------------------------

@pytest.fixture
def recovering(home):
    recovery.clean_exit()
    yield home / "recovery"
    recovery.clean_exit()


def _threads():
    return [t for t in threading.enumerate() if t.name == "openswx-autosave"]


def test_two_first_changes_start_one_recovery_thread(recovering, monkeypatch):
    other = Meanwhile(lambda: recovery.start(S.APP))
    monkeypatch.setattr(recovery, "interval", lambda: (other(), 60.0)[1])
    had = set(_threads())
    recovery.start(S.APP)
    other.end()
    new = set(_threads()) - had
    recovery.clean_exit()
    assert len(new) == 1


def test_exit_while_a_recovery_copy_is_written(recovering, monkeypatch):
    """A normal exit leaves nothing to recover, whatever the recovery thread was doing."""
    block("Work")
    leave = Meanwhile(recovery.clean_exit)
    before(monkeypatch, recovery, "_write", leave)
    recovery.save_now(S.APP)
    leave.end()
    assert not list(recovering.glob("*")) and recovery.recovered() == []


def test_a_recovery_pass_that_starts_as_the_program_ends(recovering, monkeypatch):
    block("Work")
    monkeypatch.setattr(recovery, "interval", lambda: 0.01)
    leave = Meanwhile(recovery.clean_exit)
    passes = []
    real = recovery.save_now

    def save_now(*args, **kwargs):
        leave()
        try:
            return real(*args, **kwargs)
        finally:
            passes.append(1)
    monkeypatch.setattr(recovery, "save_now", save_now)
    recovery._state["version"] = -1
    recovery.start(S.APP)
    end = time.monotonic() + 10
    while not passes and time.monotonic() < end:
        time.sleep(0.01)
    leave.end()
    assert passes and not list(recovering.glob("*"))


def test_a_recovery_copy_that_could_not_be_written_is_tried_again(recovering, monkeypatch):
    """The folder is busy for one pass (a virus scanner has the file): the next pass writes it, with no new edit."""
    block("Work")
    monkeypatch.setattr(recovery, "interval", lambda: 0.01)
    fails, tried, real = [1], [], recovery._write

    def write(path, text):
        tried.append(path.name)
        if fails:
            fails.pop()
            raise PermissionError(13, "in use", str(path))
        return real(path, text)
    monkeypatch.setattr(recovery, "_write", write)
    recovery._state["version"] = -1
    recovery.start(S.APP)
    end = time.monotonic() + 6
    while not list(recovering.glob("*/Work.json")) and time.monotonic() < end:
        time.sleep(0.02)
    assert tried and list(recovering.glob("*/Work.json"))


# --- autosave ---------------------------------------------------------------------------------------------------

@pytest.fixture
def autosaving(home):
    settings.update({"autosave_local": True})
    yield
    autosave.cancel_all(10)


def test_save_and_edit_while_an_autosave_is_written(autosaving, monkeypatch, tmp_path):
    """Autosave has staged version 1 when the user saves version 2 and goes on to 3: 1 must not replace 2."""
    p = tmp_path / "Part.oswprt"
    doc = block("Part")
    S.save_part(str(p))
    monkeypatch.setattr(autosave, "schedule_changed", lambda app: None)  # (this test runs the pass itself)
    S.set_custom_property("Rev", "1")

    def user():
        S.set_custom_property("Rev", "2")
        S.save_part()
        S.set_custom_property("Rev", "3")
    go = Meanwhile(user)
    before(monkeypatch, autosave, "_write", go)
    autosave._save(S.APP, doc)
    go.end()
    assert json.loads(p.read_text(encoding="utf-8"))["properties"]["Rev"] == "2"
    assert doc.dirty
    assert autosave._save(S.APP, doc) == "saved" and not doc.dirty
    assert json.loads(p.read_text(encoding="utf-8"))["properties"]["Rev"] == "3"


def test_closing_while_an_autosave_is_written(autosaving, monkeypatch, tmp_path):
    p = tmp_path / "Part.oswprt"
    doc = block("Part")
    S.save_part(str(p))
    monkeypatch.setattr(autosave, "schedule_changed", lambda app: None)
    S.set_custom_property("Rev", "1")
    real, go = autosave._write, Meanwhile(lambda: S.call("close_document", {"name": "Part"}))

    def write(path, data):
        tmp = real(path, data)
        go()
        return tmp
    monkeypatch.setattr(autosave, "_write", write)
    autosave._save(S.APP, doc)
    go.end()
    assert json.loads(p.read_text(encoding="utf-8"))["properties"]["Rev"] == "1"
    assert not S.APP.documents and not list(tmp_path.glob("*.tmp"))


def test_exit_while_an_autosave_is_written(autosaving, monkeypatch, tmp_path):
    p = tmp_path / "Part.oswprt"
    doc = block("Part")
    S.save_part(str(p))
    monkeypatch.setattr(autosave, "schedule_changed", lambda app: None)
    S.set_custom_property("Rev", "1")
    go = Meanwhile(lambda: autosave.flush_all(S.APP))
    before(monkeypatch, autosave, "_commit", go)
    autosave._save(S.APP, doc)
    go.end()
    assert json.loads(p.read_text(encoding="utf-8"))["properties"]["Rev"] == "1"
    assert not doc.dirty and not list(tmp_path.glob("*.tmp"))


def test_exit_while_an_older_autosave_lands(autosaving, monkeypatch, tmp_path):
    """The last write at exit finds the file replaced by the autosave thread's older state: it is written again."""
    p = tmp_path / "Part.oswprt"
    doc = block("Part")
    S.save_part(str(p))
    monkeypatch.setattr(autosave, "schedule_changed", lambda app: None)
    S.set_custom_property("Rev", "1")
    older = json.dumps(doc.to_dict(), indent=1)
    S.set_custom_property("Rev", "22")
    go = Meanwhile(lambda: p.write_text(older, encoding="utf-8"))
    before(monkeypatch, autosave, "_write", go)
    autosave.flush_all(S.APP)
    go.end()
    assert json.loads(p.read_text(encoding="utf-8"))["properties"]["Rev"] == "22" and not doc.dirty


@pytest.fixture
def never_settles(monkeypatch):
    """The part's file looks changed at every look, as on a drive that gives another time or id each time."""
    looks = itertools.count()
    monkeypatch.setattr(autosave, "_stamp", lambda path: next(looks))
    stagings = []
    before(monkeypatch, autosave, "_write", lambda: stagings.append(S.lock_held()))
    return stagings


def rev(p):
    return json.loads(p.read_text(encoding="utf-8"))["properties"].get("Rev")


def edited(p, monkeypatch):
    doc = block(p.stem)
    S.save_part(str(p))
    with monkeypatch.context() as m:
        m.setattr(autosave, "schedule_changed", lambda app: None)
        S.set_custom_property("Rev", "1")
    return doc


def test_the_autosave_thread_with_a_file_that_never_settles(autosaving, never_settles, monkeypatch, tmp_path):
    monkeypatch.setattr(autosave, "DEBOUNCE", 0.01)
    doc = edited(tmp_path / "Part.oswprt", monkeypatch)
    autosave.schedule_changed(S.APP)
    assert autosave.wait_idle(10), "it never stops trying"
    assert rev(tmp_path / "Part.oswprt") == "1" and not doc.dirty
    assert never_settles == [False, False, True]  # (the last time with the command lock held throughout)


def test_closing_with_a_file_that_never_settles(autosaving, never_settles, monkeypatch, tmp_path):
    edited(tmp_path / "Part.oswprt", monkeypatch)
    S.call("close_document", {"name": "Part"})
    assert rev(tmp_path / "Part.oswprt") == "1" and not list(tmp_path.glob("*.tmp"))


@pytest.mark.parametrize("wait, stagings", [(5.0, [False, False, True]), (0.0, [True])])
def test_exit_with_a_file_that_never_settles(autosaving, never_settles, monkeypatch, tmp_path, wait, stagings):
    """Out of time, it goes straight to the last try (which waits for no lock)."""
    monkeypatch.setattr(autosave, "EXIT_WAIT", wait)
    doc = edited(tmp_path / "Part.oswprt", monkeypatch)
    autosave.flush_all(S.APP)
    assert rev(tmp_path / "Part.oswprt") == "1" and not doc.dirty and never_settles == stagings


def test_exit_does_not_wait_past_its_deadline(autosaving, never_settles, monkeypatch, tmp_path):
    """A command takes the lock while the exit writes, and keeps it: the exit gives up at its deadline and says so."""
    monkeypatch.setattr(autosave, "EXIT_WAIT", 0.3)
    doc = edited(tmp_path / "Part.oswprt", monkeypatch)
    release, warned = threading.Event(), []

    def command():
        with S.APP.lock:
            taken.set()
            release.wait(20)
    taken, t = threading.Event(), threading.Thread(target=command, daemon=True)
    before(monkeypatch, autosave, "_write", lambda: (t.is_alive() or t.start(), taken.wait(10)))
    monkeypatch.setattr(autosave._LOG, "warning", lambda msg, *a, **k: warned.append(msg % a))
    t0 = time.monotonic()
    autosave.flush_all(S.APP)
    took = time.monotonic() - t0
    release.set()
    t.join(10)
    assert took < 5 and doc.dirty and rev(tmp_path / "Part.oswprt") is None
    assert len(warned) == 1 and "not written" in warned[0] and not list(tmp_path.glob("*.tmp"))


def test_two_saves_to_one_file(tmp_path):
    p, start, errors = tmp_path / "Part.oswprt", threading.Barrier(2), []
    block("Part")

    def save():
        start.wait(10)
        try:
            S.call("save_part", {"path": str(p)})
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)
    ts = [threading.Thread(target=save) for _ in range(2)]
    [t.start() for t in ts]
    [t.join(20) for t in ts]
    assert not errors and [f.name for f in tmp_path.iterdir()] == ["Part.oswprt"]
    assert [f["type"] for f in json.loads(p.read_text(encoding="utf-8"))["features"]] == ["sketch", "extrude"]
