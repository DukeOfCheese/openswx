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
    page.goto(f"{server}/?token={TOKEN}")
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
