"""The page and the server must mean the same document: an agent (or another window) activates another one while the
user works, and the page has not shown it yet. The page is kept from hearing of it (`T.unheard`), so nothing depends on
timing. Needs Playwright, like test_ui_smoke.py."""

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
TOKEN = "ui-right-document-token-0123456789abcdefghijklmnopqrstu"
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
// what an agent does to the documents behind the page's back: it hears of nothing until T.heard()
T.unheard = () => { T.refresh ||= app.refresh; app.refresh = async () => {}; };
T.heard = async () => { app.refresh = T.refresh; T.refresh = null; await app.refresh(); };
T.tab = async (name) => (await T.run('list_documents')).documents.find((d) => d.name === name);
T.model = async (name) => { // a document by name, and the active one left as it is
  const was = (await T.run('list_documents')).active;
  await T.run('activate_document', {name}); const m = await T.run('get_model'); m.depths = [];
  for (const f of m.features) if (f.type === 'extrude') m.depths.push((await T.run('get_feature', {name: f.name})).params.depth);
  await T.run('activate_document', {name: was}); return m;
};
T.away = async (name = 'Short') => { T.unheard(); await T.run('activate_document', {name}); };
// which document each command is sent for: [command, open_id]. `answers` are given instead of the server's, and the
// answers to `held` wait for T.release()
T.watch = (answers = {}, held = null) => {
  T.sent = []; let open, inner; const gate = new Promise((r) => { open = r; }), waits = held !== null;
  T.release = () => { held = null; open(); }; T.unwatch = () => { T.release(); window.fetch = real; };
  const say = (result) => new Response(JSON.stringify({ok: true, result}), {headers: {'Content-Type': 'application/json'}});
  window.fetch = async (path, init) => {
    const b = path === '/api/command' && init?.body ? JSON.parse(init.body) : null;
    if (!b) return real(path, init);
    if (b.name === 'job_status' && inner) return say({state: 'done', result: answers[inner]});
    const name = b.name === 'start_job' ? b.args.name : b.name;
    T.sent.push([name, b.document ?? null]);
    if (waits && name === held) await gate;
    if (!(name in answers)) return real(path, init);
    if (b.name === 'start_job') { inner = name; return say({id: 'job'}); }
    return say(answers[name]);
  };
};
T.sentFor = async (name) => { // the names of the documents `name` was sent for
  const docs = (await T.run('list_documents')).documents;
  return T.sent.filter((s) => s[0] === name).map((s) => docs.find((d) => d.open_id === s[1])?.name ?? s[1]);
};
T.show = async (name) => { await T.run('activate_document', {name}); await app.refresh(); }; // (the page follows)
0;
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
        if (T.unwatch) T.unwatch();
        if (T.refresh) await T.heard();
        delete app.desk; app.markCancel(); app.dwg.close(); document.querySelector('#modal').classList.add('hidden');
        document.querySelectorAll('.toast').forEach((t) => t.remove());
        app.cancelAll(); if (app.sk.active) await app.exitSketch(true);
        for (const n of await T.docs()) await T.run('close_document', {name: n});
        await T.block('Short', 5); await T.block('Long', 50);
        await app.refresh(); app.homeHide();
    }""")
    tab.wait_for_function("app.model.name === 'Long' && !app.refreshing")
    yield tab
    tab.remove_listener("pageerror", listen)
    assert not errors, errors


def model(page, name):
    return page.evaluate("(n) => T.model(n)", name)


def heard(page):
    page.evaluate("T.heard()")


def unchanged(page, name="Short", depth=5):
    m = model(page, name)
    assert [f["name"] for f in m["features"]] == ["Sketch1", "Boss-Extrude1"], m["features"]
    assert m["depths"] == [depth] and not m.get("properties")
    assert page.evaluate("(n) => T.tab(n)", name)["path"] is None


# --- 1. what the user does goes to the document they are looking at ---------------------------------------------

def test_save_writes_the_document_on_the_page(page, tmp_path):
    page.evaluate("(p) => T.run('save_part', {path: p})", str(tmp_path / "Long.oswprt"))
    page.evaluate("T.run('set_custom_property', {name: 'Rev', value: '7'}).then(() => app.refresh())")
    page.evaluate("T.away()")
    page.evaluate("app.save()")
    assert '"Rev"' in (tmp_path / "Long.oswprt").read_text(encoding="utf-8")
    assert page.evaluate("T.tab('Long')")["dirty"] is False
    heard(page)
    unchanged(page)


def test_save_as_writes_the_document_it_was_opened_for(page, tmp_path):
    """The agent's document is even on the page by the time OK is pressed."""
    page.evaluate("app.save(true)")
    page.fill("#savepath", str(tmp_path / "New.oswprt"))
    page.evaluate("T.run('activate_document', {name: 'Short'}).then(() => app.refresh())")
    page.wait_for_function("app.model.name === 'Short' && !app.refreshing")
    page.click("#modal-box .primary")
    page.wait_for_function("document.querySelector('#modal').classList.contains('hidden')")
    assert sorted(page.evaluate("T.docs()")) == ["New", "Short"]
    assert '"depth": 50' in (tmp_path / "New.oswprt").read_text(encoding="utf-8")
    assert page.evaluate("app.model.name") == "Short"
    unchanged(page)


def test_a_dialog_of_a_closed_document_is_refused(page, tmp_path):
    page.evaluate("app.save(true)")
    page.fill("#savepath", str(tmp_path / "New.oswprt"))
    page.evaluate("T.unheard(); T.run('close_document', {name: 'Long'})")
    page.click("#modal-box .primary")
    page.wait_for_function("[...document.querySelectorAll('.toast.err')].some((t) => /no longer open/.test(t.textContent))")
    assert not (tmp_path / "New.oswprt").exists() and page.evaluate("T.docs()") == ["Short"]
    page.evaluate("document.querySelector('#modal').classList.add('hidden')")
    heard(page)
    unchanged(page)


@pytest.mark.parametrize("edit", [False, True])
def test_feature_ok_and_its_preview(page, edit):
    if edit:
        page.evaluate("app.editFeature('Boss-Extrude1')")
    else:
        page.evaluate("""async () => { const sk = (await T.run('create_sketch', {plane: 'Front'})).sketch;
            await T.run('sketch_circle', {sketch: sk, center: [100, 0], radius: 3}); await app.refresh();
            app.setSelection([{kind: 'feature', id: sk, type: 'sketch'}]); app.feature('extrude'); }""")
    page.wait_for_function("app.pm.active")
    page.evaluate("T.away()")
    page.evaluate("""async () => { app.pm.values.depth = 33; T.asked = null; const real = app.api;
        app.api = async (...a) => { const r = await real.apply(app, a); if (a[0] === '/api/preview') T.asked = r; return r; };
        app.schedulePreview(app.pm.args()); }""")
    page.wait_for_function("T.asked")
    page.evaluate("delete app.api")
    assert page.evaluate("T.asked.ok"), page.evaluate("T.asked.error")
    page.evaluate("app.pmOK()")
    assert model(page, "Long")["depths"] == ([33] if edit else [50, 33])
    heard(page)
    unchanged(page)


def test_undo_redo_and_delete(page):
    n = len(model(page, "Long")["features"])
    page.evaluate("T.away()")
    page.evaluate("app.undoRedo('undo')")
    assert len(model(page, "Long")["features"]) == n - 1
    page.evaluate("app.undoRedo('redo')")
    assert len(model(page, "Long")["features"]) == n
    page.evaluate("app.setSelection([{kind: 'feature', id: 'Boss-Extrude1', type: 'extrude'}]); app.deleteSelection()")
    page.uncheck("#delabs")
    page.click("#modal-box .primary")
    page.wait_for_function("document.querySelector('#modal').classList.contains('hidden')")
    assert [f["name"] for f in model(page, "Long")["features"]] == ["Sketch1"]
    heard(page)
    unchanged(page)


def entities(page, name, sketch):
    return page.evaluate("""async ([n, s]) => { const id = (await T.tab(n)).open_id;
        const r = await app.api('/api/command', {name: 'get_feature', args: {name: s}, document: id});
        return Object.values(r.result.sketch.entities).map((e) => e.type).sort(); }""", [name, sketch])


def test_what_is_drawn_in_a_sketch(page):
    """Every step of it: the rectangle, and the relation its corner was placed with."""
    page.evaluate("app.enterSketch('Sketch1')")
    page.wait_for_function("app.sk.active && app.sk.detail")
    page.evaluate("T.away()")
    page.evaluate("app.run('sketch_circle', {sketch: app.sk.name, center: [5, 5], radius: 2})")
    assert entities(page, "Long", "Sketch1").count("circle") == 1
    assert entities(page, "Short", "Sketch1").count("circle") == 0
    page.evaluate("""() => { const E = app.sk.detail.sketch.entities;
        app.setSelection(Object.keys(E).filter((i) => E[i].type === 'line').map((id) => ({kind: 'sketch', id, sketch: 'Sketch1', type: 'line'}))); }""")
    page.evaluate("app.deleteSelection()")
    assert entities(page, "Long", "Sketch1").count("line") == 0
    assert entities(page, "Short", "Sketch1").count("line") == 4
    heard(page)
    unchanged(page)


def test_deleting_goes_on_in_its_sketch_when_the_page_moves_on(page):
    """Several items are several commands; after the first one the page shows the agent's document."""
    page.evaluate("app.enterSketch('Sketch1')")
    page.wait_for_function("app.sk.active && app.sk.detail")
    page.evaluate("""() => { const E = app.sk.detail.sketch.entities;
        app.setSelection(Object.keys(E).filter((i) => E[i].type === 'line').map((id) => ({kind: 'sketch', id, sketch: 'Sketch1', type: 'line'})));
        T.hold('sketch_delete'); T.doing = app.deleteSelection(); }""")
    page.wait_for_function("T.held.length === 1")
    page.evaluate("T.run('activate_document', {name: 'Short'}).then(() => app.refresh())")
    page.wait_for_function("app.model.name === 'Short' && !app.refreshing")
    page.evaluate("T.release(); T.doing")
    assert entities(page, "Long", "Sketch1").count("line") == 0
    assert entities(page, "Short", "Sketch1").count("line") == 4
    unchanged(page)


def test_a_dialogs_steps_all_go_to_its_document(page):
    page.evaluate("app.propertiesDialog()")
    page.locator("#modal-box .pk").last.wait_for()
    page.evaluate("""() => { const add = (k, v) => { const t = document.querySelector('.prop-tab'), r = t.insertRow();
          r.innerHTML = '<td><input class="pk"></td><td><input class="pv"></td>'; r.querySelector('.pk').value = k; r.querySelector('.pv').value = v; };
        add('One', '1'); add('Two', '2'); T.hold('set_custom_property'); document.querySelector('#modal-box .primary').click(); }""")
    page.wait_for_function("T.held.length === 1")
    page.evaluate("T.run('activate_document', {name: 'Short'}).then(() => app.refresh())")
    page.wait_for_function("app.model.name === 'Short' && !app.refreshing")
    page.evaluate("T.release()")
    page.wait_for_function("document.querySelector('#modal').classList.contains('hidden')")
    assert {k: v for k, v in model(page, "Long")["properties"].items() if k in ("One", "Two")} == {"One": "1", "Two": "2"}
    unchanged(page)


def test_a_new_sketch_is_not_entered_in_the_agents_document(page):
    page.evaluate("T.hold('create_sketch'); T.doing = app.createSketch('Front'); 0")
    page.wait_for_function("T.held.length === 1")
    page.evaluate("T.run('activate_document', {name: 'Short'}).then(() => app.refresh())")
    page.wait_for_function("app.model.name === 'Short' && !app.refreshing")
    page.evaluate("T.release(); T.doing")
    assert not page.evaluate("app.sk.active")
    unchanged(page)


def test_the_drawing_editor_keeps_to_its_document(page):
    page.evaluate("T.run('drawing_new', {}).then(() => app.refresh()).then(() => app.dwg.open())")
    page.wait_for_function("app.dwg.sheeted")
    page.evaluate("T.away()")
    page.evaluate("app.dwg.cmd('drawing_add_note', {text: 'Mine', x: 20, y: 20})")
    page.wait_for_function("/Mine/.test(app.dwg.host.textContent)")
    heard(page)
    page.wait_for_function("app.model.name === 'Short' && !app.refreshing")
    page.evaluate("app.dwg.load()")
    assert page.evaluate("/Mine/.test(app.dwg.host.textContent)")
    assert "Mine" in str(model(page, "Long")["drawing"]) and "Mine" not in str(model(page, "Short").get("drawing"))
    page.evaluate("app.dwg.close()")
    unchanged(page)


def test_the_desktop_dialogs_are_told_the_document(page):
    page.evaluate("""async () => { T.told = [];
        const desk = Object.fromEntries(['save_as', 'export', 'export_drawing', 'save_image', 'save_render'].map((f) =>
          [f, async (...a) => { T.told.push([f, ...a]); return {cancelled: true}; }]));
        Object.defineProperty(app, 'desk', {get: () => desk, configurable: true});
        T.id = (await T.tab('Long')).open_id; await T.away();
        await app.save(true); await app.exportAs('step'); await app.deskCall('save_image'); delete app.desk; }""")
    i = page.evaluate("T.id")
    assert i and page.evaluate("T.told") == [["save_as", i], ["export", "step", i], ["save_image", i]]
    heard(page)


# --- 2. a document in the place of another one of its name -------------------------------------------------------

def test_a_sketch_closes_when_another_document_takes_the_name(page):
    page.evaluate("app.enterSketch('Sketch1')")
    page.wait_for_function("app.sk.active && app.sk.detail")
    page.evaluate("""async () => { T.unheard(); await T.run('close_document', {name: 'Long'}); await T.block('Long', 20); await T.heard(); }""")
    assert page.evaluate("[app.model.name, app.sk.active]") == ["Long", False]


def test_a_sketch_stays_open_when_its_document_is_renamed(page, tmp_path):
    page.evaluate("app.enterSketch('Sketch1')")
    page.wait_for_function("app.sk.active && app.sk.detail")
    page.evaluate("(p) => T.run('save_part', {path: p}).then(() => app.refresh())", str(tmp_path / "Renamed.oswprt"))
    assert page.evaluate("[app.model.name, app.sk.active, app.sk.name]") == ["Renamed", True, "Sketch1"]
    page.evaluate("app.exitSketch(true)")


# --- 3. closing a tab ------------------------------------------------------------------------------------------------

def test_closing_a_tab_shows_the_last_used_one_and_another_tab_nothing(page):
    page.evaluate("""async () => { for (const n of ['A', 'B', 'C']) await T.block(n, 5);
        for (const n of await T.docs()) await T.run('activate_document', {name: n}).then(() => app.refresh());
        await T.run('activate_document', {name: 'A'}); await T.run('activate_document', {name: 'B'}); await app.refresh();
        T.fits = 0; const fit = app.vp.zoomFit; app.vp.zoomFit = function (...a) { T.fits++; return fit.apply(this, a); };
        for (const d of app.docs.documents) d.dirty = false;
        await app.closeDocTab('Long'); }""")
    assert page.evaluate("[app.model.name, T.fits]") == ["B", 0]
    page.evaluate("for (const d of app.docs.documents) d.dirty = false; app.closeDocTab('B')")
    page.wait_for_function("app.docs.documents.length === 3 && !app.refreshing")
    assert page.evaluate("app.model.name") == "A"
    page.evaluate("delete app.vp.zoomFit")


def test_save_and_close_of_a_tab_the_agent_left(page, tmp_path):
    page.evaluate("(p) => T.run('save_part', {path: p}).then(() => T.run('set_custom_property', {name: 'Rev', value: '7'})).then(() => app.refresh())",
                  str(tmp_path / "Long.oswprt"))
    page.evaluate("T.closing = app.closeDocTab('Long'); 0")
    page.locator("#modal-box .primary").wait_for()
    page.evaluate("T.run('activate_document', {name: 'Short'}).then(() => app.refresh())")
    page.click("#modal-box .primary")
    page.wait_for_function("app.docs.documents.length === 1 && !app.refreshing")
    assert page.evaluate("T.docs()") == ["Short"]
    assert '"Rev"' in (tmp_path / "Long.oswprt").read_text(encoding="utf-8")
    unchanged(page)


def drawing_open_beside(page, tmp_path, saved=True):
    """Long's drawing in the drawing pane, then Ctrl+Tab to Short; both have unsaved changes. Returns their files."""
    files = {n: tmp_path / f"{n}.oswprt" for n in ("Long", "Short")}
    for n, f in files.items() if saved else ():
        page.evaluate("([n, p]) => T.run('activate_document', {name: n}).then(() => T.run('save_part', {path: p}))", [n, str(f)])
    page.evaluate("""async () => { for (const n of ['Short', 'Long']) { await T.run('activate_document', {name: n}); await T.run('set_custom_property', {name: 'Rev', value: '7'}); }
        await T.run('drawing_new', {}); await app.refresh(); await app.dwg.open(); }""")
    page.keyboard.press("Control+Tab")
    page.wait_for_function("app.model.name === 'Short' && !app.refreshing && app.dwg.isOpen()")
    return files


def close_and_save(page):
    page.evaluate("T.closing = app.closeDocTab(); 0")
    page.locator("#modal-box", has_text="Save the changes to Short").wait_for()
    page.click("#modal-box .primary")


def test_saving_a_closing_tab_beside_a_drawing_saves_that_tab(page, tmp_path):
    files = drawing_open_beside(page, tmp_path)
    before = files["Long"].read_bytes()
    close_and_save(page)
    page.wait_for_function("app.docs.documents.length === 1 && !app.refreshing")
    assert '"Rev"' in files["Short"].read_text(encoding="utf-8")
    assert files["Long"].read_bytes() == before
    assert page.evaluate("T.docs()") == ["Long"] and page.evaluate("T.tab('Long')")["dirty"] is True


def test_save_as_of_a_closing_tab_beside_a_drawing_is_for_that_tab(page, tmp_path):
    drawing_open_beside(page, tmp_path, saved=False)
    close_and_save(page)
    page.locator("#savepath").wait_for()
    assert page.input_value("#savepath") == "Short.oswprt"
    page.fill("#savepath", str(tmp_path / "Kept.oswprt"))
    page.click("#modal-box .primary")
    page.wait_for_function("app.docs.documents.length === 1 && !app.refreshing")
    assert '"depth": 5' in (tmp_path / "Kept.oswprt").read_text(encoding="utf-8").replace("5.0", "5")
    assert page.evaluate("T.docs()") == ["Long"] and page.evaluate("T.tab('Long')")["path"] is None


def test_the_desktop_saves_the_closing_tab_beside_a_drawing(page, tmp_path):
    drawing_open_beside(page, tmp_path, saved=False)
    page.evaluate("""async () => { T.told = []; T.id = (await T.tab('Short')).open_id;
        const desk = {save_as: async (...a) => { T.told.push(a); return {cancelled: true}; }};
        Object.defineProperty(app, 'desk', {get: () => desk, configurable: true}); }""")
    close_and_save(page)
    page.wait_for_function("T.told.length")
    page.evaluate("T.closing")
    assert page.evaluate("[T.told, T.id]") == [[[page.evaluate("T.id")]], page.evaluate("T.id")]
    assert sorted(page.evaluate("T.docs()")) == ["Long", "Short"]  # (Save As was cancelled: it stays open)


def test_save_with_a_drawing_open_is_for_its_part(page, tmp_path):
    """Ctrl+S in the drawing pane: the drawing's part, by its own file, also when the page is on another tab."""
    files = drawing_open_beside(page, tmp_path)
    page.evaluate("(p) => T.run('activate_document', {name: 'Short'}).then(() => T.run('save_part', {path: p}))", str(tmp_path / "Short.oswprt"))
    before = files["Short"].read_bytes()
    page.evaluate("app.save()")
    assert '"Rev"' in files["Long"].read_text(encoding="utf-8") and files["Short"].read_bytes() == before
    page.evaluate("app.save(true)")
    assert Path(page.input_value("#savepath")) == files["Long"]


# --- 3b. one step taken after another document came up ------------------------------------------------------------

def mark(page):
    """A mark's loop drawn round the middle of the model, up to its note."""
    page.evaluate("""() => { app.vp.setView('isometric'); app.vp.zoomFit(false); const x = app.vp.w / 2, y = app.vp.h / 2;
        app.markStart(); app.markDown({x, y, button: 0}); app.markUp({x, y}); }""")
    page.fill("#mark-note", "Round this edge")


def marks(page, name):
    return page.evaluate("async (n) => (await app.api('/api/command', {name: 'show_marks', args: {}, document: (await T.tab(n)).open_id})).result.marks.map((m) => m.note)", name)


@pytest.mark.parametrize("shown", [False, True])
def test_a_mark_goes_on_the_part_it_was_drawn_on(page, shown):
    mark(page)
    page.evaluate("T.show('Short')" if shown else "T.away()")
    if shown:  # (what was typed is kept, and the box says which part it is for)
        assert page.input_value("#mark-note") == "Round this edge" and "Long" in page.inner_text(".mark-form")
        assert page.locator("svg.marks path").count() == 0
    page.click(".mark-form .primary")
    page.wait_for_function("!document.querySelector('.mark-form')")
    assert marks(page, "Long") == ["Round this edge"] and marks(page, "Short") == []
    if not shown:
        heard(page)
    page.wait_for_function("!app.refreshing && !app.marks.length")
    unchanged(page)


def test_a_mark_on_a_closed_part_is_refused_and_keeps_its_note(page):
    mark(page)
    page.evaluate("T.run('close_document', {name: 'Long'}).then(() => app.refresh())")
    page.click(".mark-form .primary")
    page.wait_for_function("[...document.querySelectorAll('.toast.err')].some((t) => /no longer open/.test(t.textContent))")
    assert page.input_value("#mark-note") == "Round this edge" and marks(page, "Short") == []
    unchanged(page)


def test_a_mark_is_deleted_from_the_part_it_is_listed_for(page):
    page.evaluate("""async () => { for (const name of ['Short', 'Long']) { await T.run('activate_document', {name}); await T.run('add_mark', {note: `On ${name}`}); }
        await app.refresh(); }""")
    page.evaluate("""async () => { T.watch({}, 'show_marks'); await T.run('activate_document', {name: 'Short'}); T.doing = app.refresh(); 0; }""")
    page.wait_for_function("app.model.name === 'Short' && T.sent.some((s) => s[0] === 'show_marks')")
    page.evaluate("T.doing2 = app.markDelete(app.marks[0].id); 0")  # (Long's marks are still the ones listed)
    page.wait_for_function("T.sent.some((s) => s[0] === 'delete_mark')")
    page.evaluate("T.release(); T.doing2")
    assert marks(page, "Long") == [] and marks(page, "Short") == ["On Short"]


@pytest.fixture
def assemblies(page):
    """Two assemblies with the same component names; the page shows the first."""
    page.evaluate("""async () => { for (const name of ['Asm2', 'Asm1']) { await T.run('new_assembly', {name});
          for (const x of [0, 100]) await T.run('insert_component', {source: 'Long', position: [x, 0, 0]}); }
        await app.refresh(); T.lock = [app.asmIsCloud, app.asmCloudLock, app.asmCloudUnlock]; }""")
    page.wait_for_function("app.model.name === 'Asm1' && !app.refreshing")
    yield page
    page.evaluate("for (const k of ['asmIsCloud', 'asmCloudLock', 'asmCloudUnlock']) delete app[k]; app.compDrag = null; 0")


def where(page, name):
    return page.evaluate("async (n) => (await T.model(n)).components.map((c) => c.pose.slice(3).map((v) => Math.round(v)))", name)


DRAG = "app.startCompDrag({x: 300, y: 300}, {id: 'Long-2/Face1'}); app.moveCompDrag({x: 420, y: 300}); 0"


def test_a_dragged_component_moves_in_its_own_assembly(assemblies):
    page, was = assemblies, where(assemblies, "Asm1")
    page.evaluate(DRAG)
    page.evaluate("T.away('Asm2')")
    page.evaluate("app.endCompDrag()")
    assert where(page, "Asm1") != was and where(page, "Asm2") == was
    heard(page)


def test_a_drag_ends_when_the_page_shows_another_assembly(assemblies):
    """Where the pointer is means nothing in the other view: nothing moves, in either."""
    page, was = assemblies, where(assemblies, "Asm1")
    page.evaluate(DRAG)
    page.evaluate("T.show('Asm2')")
    page.evaluate("app.moveCompDrag({x: 500, y: 200})")
    page.evaluate("app.endCompDrag()")
    assert where(page, "Asm1") == was and where(page, "Asm2") == was


def test_a_drag_that_waits_for_its_lock_moves_in_its_own_assembly(assemblies):
    page, was = assemblies, where(assemblies, "Asm1")
    page.evaluate("""() => { app.model.cloud_document_id = 'c1'; T.watch({collab_lock: {}, collab_unlock: {}}, 'collab_lock'); T.locks = []; const f = window.fetch;
        window.fetch = (p, i) => { const b = i?.body ? JSON.parse(i.body) : {}; if (/^collab_(un)?lock$/.test(b.name)) T.locks.push([b.name, b.args.document]); return f(p, i); }; }""")
    page.evaluate(DRAG)
    page.evaluate("T.doing = app.endCompDrag(); 0")
    page.evaluate("T.show('Asm2')")
    page.evaluate("T.release(); T.doing")
    assert where(page, "Asm1") != was and where(page, "Asm2") == was
    assert page.evaluate("T.locks") == [["collab_lock", "c1"], ["collab_unlock", "c1"]]


CLOUD = """app.model.cloud_document_id = 'c1'; app.cl.byId.set('c1', {document_id: 'c1', document: 'Long', cloud_name: 'Long', peers: []});"""
UPDATES = {"documents": [{"document": "d1", "name": "Plate", "components": ["Plate-1"], "pinned": {"seq": 1}, "head_seq": 2,
                          "targets": [{"seq": 2, "label": "latest"}], "failing": {"2": ["Mate1"]}}]}
PLACE = {"documents": [{"id": "d1", "name": "Plate", "kind": "part", "seq": 2}]}
PIPES = {"sizes": [{"size": "2", "od": 60.3}, {"size": "1", "od": 33.4}]}
OK_BUTTON = "document.querySelector('#modal-box .mb-foot .primary').click()"
# what is opened, what it waits for, what is done in it, the command that must be for Long, the answers made up
LATE = {
    "equations": ("app.equationsDialog()", "get_equations", "gvn.value = 'w'; gve.value = '4'; gvadd.click()", "set_global_variable", {}),
    "design table": ("app.designTableDialog()", "get_design_table", OK_BUTTON, "apply_design_table", {"apply_design_table": {}}),
    "design table, later": ("app.designTableDialog()", "get_equations", OK_BUTTON, "apply_design_table", {"apply_design_table": {}}),
    "bill of materials": ("app.bomDialog()", "assembly_bom", OK_BUTTON, "export_bom", {"assembly_bom": {"bom": []}, "export_bom": {"path": "x"}}),
    "material": ("app.materialDialog()", "list_materials", OK_BUTTON, "set_material", {}),
    "toolbox": ("app.toolboxDialog()", "list_fasteners", OK_BUTTON, "insert_fastener", {"insert_fastener": {}}),
    "assembly hole": ("app.selection = [{kind: 'face', id: 'Face1'}]; app.asmCutDialog('hole')", "get_topology", OK_BUTTON, "assembly_hole", {"assembly_hole": {}}),
    "assembly cut": ("app.selection = [{kind: 'face', id: 'Face1'}]; app.asmCutDialog('cut')", "get_topology", OK_BUTTON, "assembly_cut_extrude", {"assembly_cut_extrude": {}}),
    "tolerances": ("app.toleranceDialog()", "get_dimension_tolerances", "document.querySelector('.tt').value = 'symmetric'; document.querySelector('.tp').value = '1'; " + OK_BUTTON,
                   "set_dimension_tolerance", {"get_dimension_tolerances": {"dimensions": [{"dimension": "D1@Sketch1", "value": 40, "unit": "mm"}]}, "set_dimension_tolerance": {}}),
    "requirements": ("app.requirementsDialog()", "check_requirements", "rqn.value = 'Light'; " + OK_BUTTON, "add_requirement", {}),
    "design library": ("app.designLibraryDialog()", "list_design_library", "dlpart.click()", "add_part_to_design_library", {"add_part_to_design_library": {}}),
    "vault": ("app.pdmDialog()", "pdm_list", "pdci.click()", "pdm_check_in", {"pdm_check_in": {"name": "x", "version": 1}}),
    "pipe": ("app._pipeCat = null; app.pipeRouteDialog()", "list_pipe_standards", OK_BUTTON, "route_pipe_standard", {"list_pipe_standards": PIPES, "route_pipe_standard": {"cut_list": [], "parts": []}}),
    "fitting": ("app._pipeCat = null; app.fittingDialog()", "list_pipe_standards", OK_BUTTON, "insert_fitting", {"list_pipe_standards": PIPES, "insert_fitting": {}}),
    "inspection": ("app.inspectionDialog()", "inspection_characteristics", "ins_bal.click(); " + OK_BUTTON, "inspection_settings",
                   {"inspection_characteristics": {"summary": {"status": ""}, "characteristics": [], "general_tolerance": "m"}, "inspection_settings": {}}),
    "from-to list": ("app.fromToDialog()", "electrical_info", OK_BUTTON, "electrical_wires", {"electrical_info": {"wires": [], "connectors": {}}, "electrical_wires": {"wires": []}}),
    "title block": ("app.dwg.open().then(() => app.dwg.titleDialog())", "drawing_info", OK_BUTTON, "drawing_title_block", {"drawing_title_block": {}}),
    "drawing parts list": ("app.dwg.open().then(() => app.dwg.bomDialog())", "drawing_info", OK_BUTTON, "drawing_edit_bom",
                           {"drawing_info": {"sheets": [{"tables": [{"type": "bom", "rows": [{"item": 1, "part": "P", "part_number": "P", "description": "", "qty": 1}]}]}]}, "drawing_edit_bom": {}}),
    "sheet format": ("app.dwg.open().then(() => app.dwg.sheetFormatDialog())", "list_sheet_formats", OK_BUTTON, "drawing_set_sheet_format", {"drawing_set_sheet_format": {}}),
    "review updates": (CLOUD + "app.asmReview()", "collab_updates", OK_BUTTON, "collab_update", {"collab_updates": UPDATES, "collab_update": {}}),
    "update all": (CLOUD + "app.asmUpdateAll()", "collab_updates", OK_BUTTON, "collab_update", {"collab_updates": UPDATES, "collab_update": {}}),
    "replace from the cloud": (CLOUD + "app.asmCloudInsertDialog({replace: 'Plate-1'})", "collab_insertable", "document.querySelector('.ai-doc').click()", "replace_component",
                               {"collab_insertable": PLACE, "collab_fetch_state": {"seq": 2}, "replace_component": {}}),
    "replace, sent late": (CLOUD + "app.asmCloudInsertDialog({replace: 'Plate-1'}).then(() => document.querySelector('.ai-doc').click())", "collab_fetch_state", "0", "replace_component",
                           {"collab_insertable": PLACE, "collab_fetch_state": {"seq": 2}, "replace_component": {}}),
    "insert from the cloud": (CLOUD + "app.asmCloudInsertDialog().then(() => { comppos.value = '1, 2, 3'; document.querySelector('.ai-doc').click(); })", "collab_fetch_state", "0", "insert_component",
                              {"collab_insertable": PLACE, "collab_fetch_state": {"seq": 2}, "insert_component": {}}),
    "name a version": (CLOUD + "app.collabNameVersionDialog()", None, "document.querySelector('#cl-vname').value = 'Rev A'; " + OK_BUTTON, "collab_name_version", {"collab_name_version": {"name": "Rev A", "seq": 1}}),
    "name a version in the history": (CLOUD + "app.collabHistoryDialog()", "collab_history", "document.querySelector('#cl-vname').value = 'Rev A'; document.querySelector('#cl-vbtn').click()",
                                      "collab_name_version", {"collab_history": {"seq": 1}, "collab_name_version": {"name": "Rev A", "seq": 1}}),
    "share": ("app.collabShareDialog()", "collab_projects", OK_BUTTON, "collab_enable",
              {"collab_projects": {"orgs": [{"id": "o", "name": "O", "projects": [{"id": "p", "name": "P", "role": "owner"}]}]}, "collab_enable": {"name": "Long", "project": "P"}}),
}


@pytest.mark.parametrize("what", list(LATE))
def test_what_is_opened_late_is_for_the_document_it_was_opened_on(page, what):
    """It waits for an answer first, and the page has gone to the agent's document by the time it comes."""
    start, waits, act, command, answers = LATE[what]
    page.evaluate("""([answers, held]) => { const desk = {pick_file: async () => ({path: 'x'})};
        Object.defineProperty(app, 'desk', {get: () => desk, configurable: true}); T.watch(answers, held); }""", [answers, waits])
    page.evaluate("() => { " + start + "; }")
    if waits:
        page.wait_for_function("(n) => T.sent.some((s) => s[0] === n)", arg=waits)
    page.evaluate("T.show('Short')")
    page.evaluate("T.release()")
    page.wait_for_function("() => !document.querySelector('#modal').classList.contains('hidden') || T.sent.some((s) => s[0] === '%s')" % command)
    page.wait_for_timeout(50)
    page.evaluate("() => { " + act + "; }")
    page.wait_for_function("(n) => T.sent.some((s) => s[0] === n)", arg=command)
    assert set(page.evaluate("(n) => T.sentFor(n)", command)) == {"Long"}
    page.evaluate("T.unwatch()")
    page.wait_for_function("!app.refreshing")
    unchanged(page)


def test_equations_opened_again_after_a_change_are_the_same_documents(page):
    page.evaluate("app.equationsDialog()")
    page.fill("#gvn", "w")
    page.fill("#gve", "4")
    page.evaluate("T.watch({}, 'set_global_variable'); gvadd.click()")
    page.wait_for_function("T.sent.some((s) => s[0] === 'set_global_variable')")
    page.evaluate("T.show('Short')")
    page.evaluate("T.release()")
    page.locator("#modal-box .gvdel").wait_for()
    page.fill("#gvn", "h")
    page.fill("#gve", "5")
    page.click("#gvadd")
    page.wait_for_function("document.querySelectorAll('#modal-box .gvdel').length === 2")
    assert page.evaluate("T.sentFor('set_global_variable')") == ["Long", "Long"]
    unchanged(page)


def test_a_second_try_of_sharing_is_for_the_same_document(page):
    """Files changed since they were copied: it asks in a box of its own before it goes on."""
    page.evaluate("""() => { T.watch({collab_projects: {orgs: [{id: 'o', name: 'O', projects: [{id: 'p', name: 'P', role: 'owner'}]}]}, collab_enable: {needs: 'changed_files', changed: []}});
        app.fbAskChanged = async () => { document.querySelector('#modal').classList.add('hidden'); await T.show('Short'); return {}; }; }""")
    page.evaluate("app.collabShareDialog()")
    page.click("#modal-box .primary")
    page.wait_for_function("T.sent.filter((s) => s[0] === 'collab_enable').length === 2")
    page.evaluate("delete app.fbAskChanged")
    assert page.evaluate("T.sentFor('collab_enable')") == ["Long", "Long"]


def test_a_new_dimension_is_not_changed_in_the_agents_document(page):
    """Its box asks for the value once the dimension is there; the sketch of that name in the other part is not it."""
    page.evaluate("app.enterSketch('Sketch1')")
    page.wait_for_function("app.sk.active && app.sk.detail")
    page.evaluate("""() => { T.watch({sketch_dimension: {result: {dimension: 'D1@Sketch1', value: 20}}}, 'sketch_dimension');
        const E = app.sk.detail.sketch.entities; app.sk.setTool('smart_dim'); app.sk.dimPick = Object.keys(E).filter((i) => E[i].type === 'line').slice(1, 2);
        app.sk.dimSpec = (uv) => ({type: 'length', refs: app.sk.dimPick, pos: uv}); T.doing = app.sk.placeDim([20, -5], {x: 200, y: 200}); 0; }""")
    page.wait_for_function("T.sent.some((s) => s[0] === 'sketch_dimension')")
    page.evaluate("T.show('Short')")
    page.evaluate("async () => { T.release(); await T.doing; delete app.sk.dimSpec; }")
    assert page.locator("#modify").count() == 0
    unchanged(page)


def test_a_value_typed_in_inches_is_for_its_own_document(page):
    page.evaluate("T.run('set_units', {units: 'in'}).then(() => app.refresh())")
    page.evaluate("app.sk.openModify(200, 200, 'D1', 40, false, (v, scope, doc) => { T.got = [v, scope, doc]; }, 'D1@Sketch1')")
    page.fill("#modify input", "2")
    page.evaluate("T.show('Short')")
    page.press("#modify input", "Enter")
    assert page.evaluate("T.got[0]") == pytest.approx(50.8)
    assert page.evaluate("T.got[2]") == page.evaluate("T.tab('Long')")["open_id"]


def test_a_tree_drag_and_a_menu_end_when_another_document_is_shown(page):
    page.evaluate("app.ctxMenu({clientX: 100, clientY: 100}, [['trash', 'Suppress', () => app.run('suppress_feature', {name: 'Boss-Extrude1', suppressed: true})]])")
    page.evaluate("T.watch()")
    page.evaluate("document.querySelector('#rollbar').dispatchEvent(new PointerEvent('pointerdown', {bubbles: true}))")
    page.evaluate("T.show('Short')")
    page.evaluate("document.dispatchEvent(new PointerEvent('pointerup', {clientY: 0}))")
    page.evaluate("document.dispatchEvent(new PointerEvent('pointerup', {clientY: 9999}))")
    assert not page.locator("#ctxmenu").is_visible()
    page.wait_for_timeout(100)
    assert page.evaluate("T.sent.filter((s) => s[0] === 'rollback')") == []
    unchanged(page)


@pytest.mark.parametrize("other", [False, True])
def test_insert_components_opens_for_the_new_assembly_only(page, other):
    """An agent's assembly may be on the page by the time the new one is there: nothing is offered for that one."""
    page.evaluate("T.run('new_assembly', {name: 'Theirs'}).then(() => T.show('Long'))")
    page.evaluate("T.watch({}, 'new_assembly'); T.doing = app.newAssembly(); 0")
    page.wait_for_function("T.sent.some((s) => s[0] === 'new_assembly')")
    if other:  # (it comes up between the new assembly and the page's look at it)
        page.evaluate("""() => { const f = app.refresh.bind(app); app.refresh = async (...a) => { await T.run('activate_document', {name: 'Theirs'}); return f(...a); }; }""")
    page.evaluate("async () => { T.release(); await T.doing; delete app.refresh; }")
    assert page.evaluate("app.model.name === 'Theirs'") is other
    assert page.evaluate("app.dialogOpen()") is not other


def test_an_import_goes_into_the_document_it_was_chosen_for(page, tmp_path):
    """The file box can stay open for long."""
    page.evaluate("(p) => T.run('export_file', {path: p})", str(tmp_path / "Block.step"))
    with page.expect_file_chooser() as box:
        page.evaluate("app.openFile('import')")
    page.evaluate("T.show('Short')")
    box.value.set_files(str(tmp_path / "Block.step"))
    page.wait_for_function("async () => (await T.model('Long')).features.length === 3")
    unchanged(page)


# --- 3c. a command that opens or replaces a document -----------------------------------------------------------------

def vault(page, tmp_path):
    """Short checked in to a vault and closed; Long, saved, is shown with the PDM dialog open."""
    page.evaluate("""async (folder) => { for (const n of ['Long', 'Short']) { await T.run('activate_document', {name: n}); await T.run('save_part', {path: `${folder}/${n}.oswprt`}); }
        await T.run('pdm_set_vault', {path: `${folder}/vault`}); await T.run('pdm_check_in', {comment: 'first'}); await T.run('close_document', {name: 'Short'});
        await app.refresh(); await app.pdmDialog(); }""", tmp_path.as_posix())


def check_out(page):
    page.click("[data-po='Short.oswprt']")
    page.locator("[data-pu='Short.oswprt']").wait_for()  # (listed again, as checked out)
    page.wait_for_function("app.model.name === 'Short' && !app.refreshing && app.dialogOpen() && app.dialog.doc === app.model.open_id")


def in_vault(page):
    """Its files, and whether each is checked out."""
    return {f["name"]: bool(f["checked_out"]) for f in page.evaluate("T.run('pdm_list')")["files"]}


def test_check_in_after_check_out_is_for_the_part_that_was_opened(page, tmp_path):
    vault(page, tmp_path)
    check_out(page)
    assert in_vault(page) == {"Short.oswprt": True}
    page.click("#pdci")
    page.wait_for_function("[...document.querySelectorAll('.toast')].some((t) => /Checked in Short/.test(t.textContent))")
    assert in_vault(page) == {"Short.oswprt": False}
    # and again: the part is open now, without changes, so its file is read again
    page.locator("[data-po='Short.oswprt']").wait_for()
    check_out(page)
    page.evaluate("document.querySelectorAll('.toast').forEach((t) => t.remove())")
    page.click("#pdci")
    page.wait_for_function("document.querySelector('.toast')")
    assert "Checked in Short" in page.inner_text(".toast") and in_vault(page) == {"Short.oswprt": False}


def test_a_check_out_that_is_refused_leaves_the_dialog_for_its_document(page, tmp_path):
    vault(page, tmp_path)
    page.evaluate("async () => { for (const state of ['Pending Approval', 'Released']) await T.run('pdm_change_state', {name: 'Short.oswprt', state}); }")
    page.evaluate("T.was = app.dialog; 0")
    page.click("[data-po='Short.oswprt']")
    page.wait_for_function("document.querySelector('.toast.err') && app.dialog !== T.was")
    assert page.evaluate("app.dialogOpen() && app.dialog.doc === app.model.open_id && app.model.name") == "Long"


def add_note(page):
    """A note added in the drawing pane, then Save (both for the pane's document): what the page said."""
    page.evaluate("""async () => { document.querySelectorAll('.toast').forEach((t) => t.remove());
        await app.dwg.cmd('drawing_add_note', {text: 'Zebra', x: 20, y: 20}); await app.save(); }""")
    return page.evaluate("[...document.querySelectorAll('.toast.err')].map((t) => t.textContent)")


@pytest.mark.parametrize("how", ["part", "part, changed", "drawing", "drawing, part changed"])
def test_the_drawing_pane_goes_on_when_its_file_is_opened_again(page, tmp_path, how):
    part, drawing = tmp_path / "Long.oswprt", tmp_path / "Long.oswdrw"
    page.evaluate("""async ([p, d]) => { await T.run('drawing_new', {}); await T.run('save_part', {path: p}); await T.run('save_drawing_document', {path: d});
        await T.run('save_part', {path: p}); await app.refresh(); await app.dwg.open(); }""", [str(part), str(drawing)])
    if "changed" in how:  # (by another program: a different document in the same tab)
        text = part.read_text(encoding="utf-8")
        part.write_text(text.replace('"properties": {}', '"properties": {"Rev": "8"}'), encoding="utf-8")
        assert part.read_text(encoding="utf-8") != text
        page.evaluate("(p) => app.openPath(p)", str(part))
    if "drawing" in how:
        page.evaluate("(p) => app.openPath(p)", str(drawing))
    elif how == "part":
        page.evaluate("(p) => app.openPath(p)", str(part))
    assert page.evaluate("app.dwg.isOpen() && app.dwg.doc === app.model.open_id")
    assert add_note(page) == []
    assert "Zebra" in part.read_text(encoding="utf-8") and "Zebra" in page.inner_html("#drawing-pane")


def test_the_drawing_pane_of_a_closed_document_changes_nothing(page, tmp_path):
    """Closed, and its file opened again before the page looked: that is not the drawing on screen."""
    part = tmp_path / "Long.oswprt"
    page.evaluate("async (p) => { await T.run('drawing_new', {}); await T.run('save_part', {path: p}); await app.refresh(); await app.dwg.open(); }", str(part))
    before = part.read_bytes()
    page.evaluate("async (p) => { await T.run('close_document', {name: 'Long'}); await T.run('open_part', {path: p}); await app.refresh(); }", str(part))
    assert any("no longer open" in t for t in add_note(page))
    page.evaluate("T.run('close_document', {name: 'Long'}).then(() => app.refresh())")
    assert any("no longer open" in t for t in add_note(page))
    assert part.read_bytes() == before
    unchanged(page)


def test_a_sketch_closes_when_its_file_was_changed_and_opened_again(page, tmp_path):
    part = tmp_path / "Long.oswprt"
    page.evaluate("(p) => T.run('save_part', {path: p}).then(() => app.refresh()).then(() => app.enterSketch('Sketch1'))", str(part))
    page.wait_for_function("app.sk.active && app.sk.detail")
    page.evaluate("(p) => app.openPath(p)", str(part))
    assert page.evaluate("app.sk.active")  # (the same document: nothing changed)
    part.write_text(part.read_text(encoding="utf-8").replace('"properties": {}', '"properties": {"Rev": "8"}'), encoding="utf-8")
    page.evaluate("(p) => app.openPath(p)", str(part))
    assert page.evaluate("app.sk.active") is False


@pytest.fixture
def cloud_page(browser, tmp_path, monkeypatch):
    """A page of a server in this process, whose collaboration server is the fake one of test_files_transfer.py."""
    pytest.importorskip("openswx_collab_core")
    httpx = pytest.importorskip("httpx")
    import contextlib
    import threading

    import uvicorn
    from openswx.collab import auth
    from openswx.collab import doc as D
    from openswx.collab import ids
    from openswx.server import web_server
    from test_files_asm_move import serve
    from test_files_transfer import SERVER, FakeNet, Server

    monkeypatch.setenv("OPENSWX_HOME", str(tmp_path / "home"))
    fake, net = Server([]), FakeNet()
    mock = httpx.MockTransport(fake.handler)
    monkeypatch.setattr(web_server, "_UI_EVAL", True)  # (for wait_for_function)
    monkeypatch.setattr(auth, "server", lambda: SERVER)
    monkeypatch.setattr(auth, "token", lambda: "tok")
    monkeypatch.setattr(auth, "user", lambda: {"id": "u1", "name": "Ada"})
    monkeypatch.setattr(auth, "shared", lambda u=None, tok=None: contextlib.nullcontext(httpx.Client(base_url=u or SERVER, transport=mock)))
    D.set_network(net)
    ids._forget()  # (an earlier test's "no one is signed in" is remembered for the whole process)
    serve(fake, net)
    app = uvicorn.Server(uvicorn.Config(web_server.create_app(False, token=TOKEN), host="127.0.0.1", port=0, log_level="error"))
    thread = threading.Thread(target=app.run, daemon=True)
    thread.start()
    page = None
    try:
        until = time.time() + 20
        while not app.started and time.time() < until:
            time.sleep(0.05)
        port = app.servers[0].sockets[0].getsockname()[1]
        page = browser.new_page(viewport={"width": 1400, "height": 800})
        page.set_default_timeout(15000)
        page.goto(f"http://127.0.0.1:{port}/?token={TOKEN}&page={PAGE_KEY}")
        page.wait_for_function("window.app && window.app.version >= 0")
        page.evaluate(HELPERS)
        yield page
    finally:
        if page is not None:
            page.close()
        app.should_exit = app.force_exit = True
        thread.join(10)
        D.set_network(None)
        ids._forget()  # (nor may a later test go on as this one's user)


def test_the_drawing_pane_goes_on_when_its_assembly_becomes_the_cloud_one(cloud_page):
    page = cloud_page
    page.evaluate("""async () => { await T.block('Plate', 5); await T.run('new_assembly', {name: 'Rig'}); await T.run('insert_component', {source: 'Plate'});
        await app.refresh(); await app.dwg.open(); T.was = app.dwg.doc; }""")
    out = page.evaluate("app.run('collab_enable', {project: 'p1'}).then((r) => r.result)")
    assert out["shared"] is True and all(i["state"] == "ok" for i in out["items"]), out
    page.wait_for_function("!app.refreshing")
    assert page.evaluate("[app.model.name, !!app.model.cloud_document_id, app.dwg.doc !== T.was, app.dwg.doc === app.model.open_id]") == ["Rig", True, True, True]
    assert page.evaluate("app.api('/api/command', {name: 'get_model', args: {}, document: app.docId()}).then((r) => r.ok)")


# --- 4. a file that is open already ---------------------------------------------------------------------------------

@pytest.mark.parametrize("how", ["page", "home", "upload"])
def test_opening_an_open_file_shows_its_tab_and_says_so(page, tmp_path, how):
    file = tmp_path / "Long.oswprt"
    page.evaluate("(p) => T.run('save_part', {path: p})", str(file))
    if how == "upload":  # (the browser sends a copy each time)
        page.evaluate("T.run('close_document', {name: 'Long'}).then(() => app.refresh())")
        page.evaluate("app.fileMode = 'open'")
        page.set_input_files("#fileinput", str(file))
        page.wait_for_function("app.model.name === 'Long' && !app.refreshing && !app.opening?.size")
    page.evaluate("T.run('set_custom_property', {name: 'Rev', value: '7'}).then(() => T.run('activate_document', {name: 'Short'})).then(() => app.refresh())")
    if how == "page":
        page.evaluate("(p) => app.openPath(p)", str(file).upper() if sys.platform == "win32" else str(file))
    elif how == "home":
        page.evaluate("app.homeShow('recent')")
        page.locator("#home .hm-file", has_text="Long").first.click()
    else:
        page.set_input_files("#fileinput", str(file))
    page.wait_for_function("app.model.name === 'Long' && !app.refreshing")
    page.wait_for_function("[...document.querySelectorAll('.toast.warn')].some((t) => /already open/.test(t.textContent))")
    assert sorted(page.evaluate("T.docs()")) == ["Long", "Short"] and model(page, "Long")["properties"]["Rev"] == "7"
    page.evaluate("document.querySelectorAll('.toast').forEach((t) => t.remove())")
