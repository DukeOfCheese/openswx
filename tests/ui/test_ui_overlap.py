"""The page when two things happen at once, in a real browser: a double-click on what opens or makes something, a
document switched or changed while an answer is on its way. Answers are held back at the critical point (`Hold`), so
nothing depends on timing. Needs Playwright, like test_ui_smoke.py."""

import os
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest

sync_api = pytest.importorskip("playwright.sync_api", reason="Playwright is not installed")

ROOT = Path(__file__).resolve().parent.parent.parent
TOKEN = "ui-overlap-token-0123456789abcdefghijklmnopqrstu"
PAGE_KEY = os.environ["OPENSWX_PAGE_KEY"]  # (set in conftest)

HELPERS = """
window.T = {
  run: async (n, a) => { const r = await window.app.api('/api/command', {name: n, args: a || {}}); if (!r.ok) throw new Error(r.error); return r.result; },
  docs: async () => (await T.run('list_documents')).documents.map(d => d.name),
  block: async (name, depth, twice) => {
    await T.run('new_part', {name});
    const sk = (await T.run('create_sketch', {plane: 'Top'})).sketch;
    await T.run('sketch_rectangle', {sketch: sk, corner1: [0, 0], corner2: [40, 20]});
    await T.run('sketch_dimension', {sketch: sk, refs: ['Line1'], value: 40}).catch(() => {});
    await T.run('extrude', {sketch: sk, depth});
  },
};
// hold the answers to one command until T.release(): {command, times}
const real = window.fetch;
T.hold = (command, times = 1) => {
  T.held = []; let open; const gate = new Promise((r) => { open = r; });
  T.release = () => { open(); window.fetch = real; };
  window.fetch = async (path, init) => {
    const mine = times > 0 && init?.body && JSON.parse(init.body).name === command;
    if (mine) times--;
    const r = await real(path, init);
    if (mine) { T.held.push(command); await gate; }
    return r;
  };
};
"""


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = dict(os.environ, OPENSWX_HOME=str(tmp_path_factory.mktemp("home")), OPENSWX_TOKEN=TOKEN, OPENSWX_AUTOSAVE="off",
               OPENSWX_TEST_TRASH=str(tmp_path_factory.mktemp("trash")), OPENSWX_LOG="off", OPENSWX_PLUGINS="off",
               OPENSWX_SHOW_HOME="0", OPENSWX_UI_EVAL="1")
    proc = subprocess.Popen([sys.executable, "-m", "openswx", "serve", "--port", str(port)], cwd=ROOT, env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    base = f"http://127.0.0.1:{port}"
    try:
        for _ in range(240):
            try:
                urllib.request.urlopen(base + "/api/health", timeout=1).read()
                break
            except OSError:
                time.sleep(0.5)
        else:
            raise RuntimeError("the server did not start")
        yield base
    finally:
        proc.kill()
        proc.wait(10)


@pytest.fixture(scope="module")
def browser():
    with sync_api.sync_playwright() as p:
        try:
            b = p.chromium.launch()
        except Exception as exc:  # noqa: BLE001 - no browser binary on this machine
            pytest.skip(f"no browser to drive: {exc}")
        yield b
        b.close()


@pytest.fixture(scope="module")
def tab(server, browser):
    page = browser.new_page(viewport={"width": 1400, "height": 800})
    page.set_default_timeout(15000)
    page.goto(f"{server}/?token={TOKEN}&page={PAGE_KEY}")
    page.wait_for_function("window.app && window.app.version >= 0")
    page.evaluate(HELPERS)
    return page


@pytest.fixture
def page(tab):
    """The tab with two parts open, Long (active) and Short, whose features have the same names."""
    errors = []
    listen = lambda e: errors.append(str(e))  # noqa: E731
    tab.on("pageerror", listen)
    tab.evaluate("""async () => {
        app.cancelAll(); if (app.sk.active) await app.exitSketch(true);
        for (const n of await T.docs()) await T.run('close_document', {name: n});
        await T.block('Short', 5); await T.block('Long', 50);
        await app.refresh(); app.homeHide();
    }""")
    tab.wait_for_function("app.model.name === 'Long' && !app.refreshing")
    yield tab
    tab.remove_listener("pageerror", listen)
    assert not errors, errors


def switch_while_held(page):
    page.wait_for_function("T.held.length === 1")
    page.evaluate("app.switchDocument('Short')")
    page.wait_for_function("app.model.name === 'Short' && !app.refreshing")


@pytest.mark.parametrize("button, made", [("part", 1), ("assembly", 1)])
def test_double_click_on_new(page, button, made):
    n = len(page.evaluate("T.docs()"))
    page.evaluate("app.homeShow('recent')")
    page.dblclick(f"#home .hm-action[data-act={button}]", force=True, no_wait_after=True)
    page.wait_for_function("(n) => app.docs.documents.length > n && !app.refreshing", arg=n)
    page.evaluate("app.refresh()")
    page.evaluate("document.querySelector('#modal').classList.add('hidden')")
    assert len(page.evaluate("T.docs()")) == n + made


def test_double_click_on_new_part_in_homes_folder_browser(page):
    page.evaluate("app.homeShow('local')")
    b = page.locator("#home .fb-act[data-act=part]")
    b.wait_for()
    b.evaluate("(b) => { b.click(); b.click(); }")
    page.wait_for_function("app.docs.documents.length > 2 && !app.refreshing && !app.homeOpen")
    assert len(page.evaluate("T.docs()")) == 3


def test_double_click_on_a_cloud_part(page):
    """collab_open lets other commands run while it waits for the server, so a second one is not absorbed there."""
    asked = page.evaluate("""async () => {
        const real = window.fetch; let n = 0, open; const gate = new Promise((r) => { open = r; });
        window.fetch = async (path, init) => {
            if (!init?.body || typeof init.body !== 'string' || JSON.parse(init.body).name !== 'collab_open') return real(path, init);
            n++; await gate;
            return new Response(JSON.stringify({ok: true, result: {}}), {headers: {'Content-Type': 'application/json'}});
        };
        try {
            const both = [app.collabHomeOpen('d1'), app.collabHomeOpen('d1')];
            open(); await Promise.all(both); return n;
        } finally { window.fetch = real; }
    }""")
    assert asked == 1


@pytest.mark.parametrize("how", ["app.commandOrJob('files_open', {root: 'cloud', key: 'doc:x'})",
                                 "app.fbJob('files_open', {root: 'cloud', key: 'doc:x'}, 'Opening')"])
def test_a_job_cancelled_too_late_says_that_it_was_done(page, how):
    """It is not shown as cancelled: its result is used, and a message says that what it did was kept."""
    got = page.evaluate("""async (how) => {
        document.querySelector('#toasts').replaceChildren();
        const real = window.fetch;
        const answers = {start_job: {id: 'j1', state: 'running'}, job_status: {id: 'j1', state: 'done', seconds: 1,
            cancel_too_late: true, message: 'finished before it could be cancelled; what it did was kept', result: {opened: 'x'}}};
        window.fetch = async (path, init) => {
            const name = typeof init?.body === 'string' ? JSON.parse(init.body).name : null;
            if (!answers[name]) return real(path, init);
            return new Response(JSON.stringify({ok: true, result: answers[name]}), {headers: {'Content-Type': 'application/json'}});
        };
        try { return await eval(how); } finally { window.fetch = real; }
    }""", how)
    assert got == {"ok": True, "result": {"opened": "x"}}
    page.locator("#toasts .toast", has_text="Opening: finished before it could be cancelled; what it did was kept").wait_for()


def test_double_click_on_a_recent_file(page, tmp_path):
    f = tmp_path / "Block.step"
    page.evaluate("(p) => T.run('export_file', {path: p})", str(f))
    page.evaluate("(p) => T.run('open_part', {path: p})", str(f))  # (now a recent file)
    page.evaluate("T.run('close_document', {name: 'Block'}).then(() => app.refresh())")
    page.evaluate("app.homeShow('recent')")
    row = page.locator("#home .hm-file", has_text="Block.step")
    row.wait_for()
    row.evaluate("(r) => { r.click(); r.click(); }")
    page.wait_for_function("app.docs.documents.length > 2 && !app.refreshing && !app.homeOpen")
    # (a second open would be a job of its own: none is running, and none made a second document)
    page.wait_for_function("T.run('job_status').then((s) => s.jobs.every((j) => j.state !== 'running'))")
    assert sorted(page.evaluate("T.docs()")) == ["Block", "Long", "Short"]


def test_sketch_asked_for_twice(page):
    page.evaluate("Promise.all([app.createSketch('Front'), app.createSketch('Front')])")
    assert page.evaluate("app.model.features.filter((f) => f.type === 'sketch').length") == 2  # (the block's, and one)
    assert page.evaluate("app.sk.active && app.newSketch === app.sk.name")


def test_edit_feature_while_the_document_is_switched(page):
    """The panel must not open for a feature of the part just left: OK would change the same-named one here."""
    page.evaluate("""() => { T.hold('get_feature');
        T.done = app.editFeature(app.model.features.find((f) => f.type === 'extrude').name); }""")
    switch_while_held(page)
    page.evaluate("async () => { T.release(); await T.done; }")
    assert page.evaluate("[!!app.pm.active, app.editing]") == [False, None]


def test_dimensions_shown_while_the_document_is_switched(page):
    page.evaluate("""() => { T.hold('get_feature');
        T.done = app.showFeatureDims(app.model.features.find((f) => f.type === 'extrude').name, true); }""")
    switch_while_held(page)
    page.evaluate("async () => { T.release(); await T.done; }")
    assert page.evaluate("app.sk.showDims") is None


def test_which_feature_made_a_face_asked_while_the_model_changes(page):
    """The answer for the model before must not be kept as the one for the model now."""
    page.evaluate("() => { app._owners = null; T.hold('face_features'); T.done = app.faceOwners(); }")
    page.wait_for_function("T.held.length === 1")
    page.evaluate("""async () => {
        const face = (await T.run('get_topology')).faces.find((f) => f.normal && Math.abs(f.normal[1]) > 0.9).id;
        const sk = (await T.run('create_sketch', {plane: face})).sketch;
        await T.run('sketch_circle', {sketch: sk, center: [10, 10], radius: 3});
        await T.run('extrude', {sketch: sk, depth: 5}); await app.refresh(); T.release(); await T.done; }""")
    assert page.evaluate("app.faceOwners().then((m) => new Set(Object.values(m)).size)") == 2


def test_measure_answers_out_of_order(page):
    """The panel shows what is selected now, whichever answer comes last."""
    page.evaluate("""() => {
        app.measureOpen = true; document.querySelector('#measure-panel')?.remove();
        const p = document.createElement('div'); p.id = 'measure-panel'; p.innerHTML = '<div class="mp-body"></div>'; document.body.append(p);
        T.hold('measure_items');
        app.selection = [{kind: 'face', id: 'Face0'}]; T.done = app.updateMeasure(); }""")
    page.wait_for_function("T.held.length === 1")
    page.evaluate("""async () => { app.selection = [{kind: 'face', id: 'Face1'}]; await app.updateMeasure(); T.release(); await T.done; }""")
    shown = page.inner_text("#measure-panel .mp-body")
    page.evaluate("() => { app.selection = []; app.measureOpen = false; document.querySelector('#measure-panel').remove(); }")
    assert "Face1" in shown and "Face0" not in shown


def test_leaving_a_sketch_while_it_is_loaded(page):
    """Its answer comes after the user has left: the view does not turn to face the sketch after all."""
    page.evaluate("() => { T.turned = 0; app.vp.normalTo = function (...a) { T.turned++; return Object.getPrototypeOf(this).normalTo.apply(this, a); }; T.hold('get_feature'); T.done = app.enterSketch('Sketch1'); }")
    page.wait_for_function("T.held.length === 1")
    page.evaluate("async () => { await app.exitSketch(true); T.release(); await T.done; delete app.vp.normalTo; }")
    assert page.evaluate("[!!app.sk.active, T.turned]") == [False, 0]


@pytest.mark.parametrize("what", ["sketch", "feature", "dimensions"])
def test_saved_under_another_name_while_it_is_loaded(page, tmp_path, what):
    """Save As renames the part; it is still the same part, so what was asked for opens."""
    page.evaluate("""(what) => { T.turned = 0; app.vp.normalTo = function (...a) { T.turned++; return Object.getPrototypeOf(this).normalTo.apply(this, a); };
        T.hold('get_feature'); const ex = app.model.features.find((f) => f.type === 'extrude').name;
        T.done = what === 'sketch' ? app.enterSketch('Sketch1') : what === 'feature' ? app.editFeature(ex) : app.showFeatureDims(ex, true); }""", what)
    page.wait_for_function("T.held.length === 1")
    page.evaluate("(p) => T.run('save_part', {path: p}).then(() => app.refresh())", str(tmp_path / "Renamed.oswprt"))
    page.wait_for_function("app.model.name === 'Renamed' && !app.refreshing")
    page.evaluate("async () => { T.release(); await T.done; delete app.vp.normalTo; }")
    if what == "sketch":
        assert page.evaluate("[app.sk.name, T.turned, document.querySelector('#sb-editing').textContent, app.tab]") == [
            "Sketch1", 1, "Editing Sketch1", "Sketch"]
    elif what == "feature":
        assert page.evaluate("[!!app.pm.active, app.editing]") == [True, "Boss-Extrude1"]
    else:
        assert page.evaluate("app.sk.showDims && app.sk.showDims.feature") == "Boss-Extrude1"


def test_edit_feature_as_its_part_gives_way_to_another(page):
    """The only part open is closed and another made before the page looks again: it could be a rename by the list."""
    page.evaluate("T.run('close_document', {name: 'Short'}).then(() => app.refresh())")
    page.wait_for_function("app.docs.documents.length === 1 && !app.refreshing")
    page.evaluate("() => { T.hold('get_feature'); T.done = app.editFeature('Boss-Extrude1'); }")
    page.wait_for_function("T.held.length === 1")
    page.evaluate("""async () => {
        app.refreshOnce = async () => {};
        await T.run('close_document', {name: 'Long'}); await T.block('Other', 5);
        delete app.refreshOnce; await app.refresh(); }""")
    page.wait_for_function("app.model.name === 'Other' && !app.refreshing")
    page.evaluate("async () => { T.release(); await T.done; }")
    assert page.evaluate("[!!app.pm.active, app.editing]") == [False, None]


def test_a_sketch_loaded_late_does_not_replace_the_one_open(page):
    """Long's Sketch1 is still being fetched when the user switches to Short and opens its Sketch1."""
    page.evaluate("() => { T.hold('get_feature'); T.done = app.enterSketch('Sketch1'); }")
    switch_while_held(page)
    page.evaluate("app.enterSketch('Sketch1')")
    shorts = page.evaluate("T.run('get_feature', {name: 'Sketch1'}).then((f) => f.id)")
    assert page.evaluate("app.sk.detail.id") == shorts
    page.evaluate("async () => { T.release(); await T.done; }")
    assert page.evaluate("[app.sk.active && app.sk.name, app.sk.detail.id]") == ["Sketch1", shorts]


def test_home_opened_while_the_page_starts(server, browser, page):
    """Home is off at start-up; the user opens it before the page has read its settings: it stays."""
    p = browser.new_page(viewport={"width": 1400, "height": 800})
    held = []

    def hold(r):
        if (r.request.post_data_json or {}).get("name") == "get_settings":
            held.append(r)
        else:
            r.continue_()
    p.route("**/api/command", hold)
    p.goto(f"{server}/?token={TOKEN}&page={PAGE_KEY}")
    p.wait_for_function("window.app && window.app.version >= 0")
    p.click("#brand")
    assert held and p.evaluate("app.homeOpen")
    p.evaluate("() => { const real = app.homeHide; window.hidden_ = 0; app.homeHide = function () { window.hidden_++; return real.call(this); }; }")
    waiting, held = held, []  # (asked for by the start-up check and the user settings)
    with p.expect_response(lambda r: "get_settings" in (r.request.post_data or "")):
        for r in waiting:
            r.continue_()
    p.evaluate("app.api('/api/state')")  # (a turn round the server: the start-up check has had its answers)
    p.evaluate("new Promise((r) => requestAnimationFrame(() => setTimeout(r)))")
    assert p.evaluate("[app.homeOpen, window.hidden_]") == [True, 0]
    p.close()


def test_a_mark_sent_twice(page):
    page.evaluate("""async () => {
        app.markStart(); const m = app.marking;
        Object.assign(m, {loop: [[10, 10], [60, 10], [60, 60]], loop3: [[0, 0, 0], [1, 0, 0], [1, 1, 0]], faces: ['Face0'], edges: [],
          point: [0, 0, 0], picture: app.markPicture([[10, 10], [60, 10], [60, 60]]), step: 'note'});
        app.markForm(m); m.form.querySelector('textarea').value = 'Round this';
        m.form.requestSubmit(); m.form.requestSubmit(); }""")
    page.wait_for_function("(app.marks || []).length > 0 && !app.marking && !app.refreshing")
    page.evaluate("app.loadMarks()")
    assert page.evaluate("app.marks.length") == 1


def test_a_tab_closed_with_a_double_click(page):
    page.evaluate("""() => { const x = document.querySelector("#doctabs .dt-tab[data-name='Long'] .dt-close"); app.docs.documents.forEach((d) => { d.dirty = false; }); x.click(); x.click(); }""")
    page.wait_for_function("app.docs.documents.length === 1 && !app.refreshing")
    assert page.evaluate("T.docs()") == ["Short"]
