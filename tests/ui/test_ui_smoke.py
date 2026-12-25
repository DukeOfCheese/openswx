"""UI smoke tests: the real page in a real browser against a real server.

Needs Playwright (`pip install playwright && playwright install chromium`); skipped where it is not
installed. CI installs it (see .github/workflows/test.yml). The steps are the ones first driven by hand:
open through the token link, build a part, and open each dialog that is not covered by any other test.
"""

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
TOKEN = "ui-smoke-token-0123456789abcdefghijklmnopqrstuv"
PAGE_KEY = os.environ["OPENSWX_PAGE_KEY"]  # (set in conftest)


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = dict(os.environ, OPENSWX_HOME=str(tmp_path_factory.mktemp("home")), OPENSWX_TEST_TRASH=str(tmp_path_factory.mktemp("trash")), OPENSWX_TOKEN=TOKEN,
               OPENSWX_AUTOSAVE="off", OPENSWX_LOG="off", OPENSWX_PLUGINS="off",
               OPENSWX_SHOW_HOME="0", OPENSWX_UI_EVAL="1")  # (Home has its own tests: test_ui_home.py)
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
def page(server):
    with sync_api.sync_playwright() as p:
        try:
            browser = p.chromium.launch()
        except Exception as exc:  # noqa: BLE001 - no browser binary on this machine
            pytest.skip(f"no browser to drive: {exc}")
        page = browser.new_page()
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.errors = errors
        yield page
        browser.close()


HELPERS = """
window.T = {
  run: (n, a) => window.app.api('/api/command', {name: n, args: a || {}}),
  open: () => !document.querySelector('#modal').classList.contains('hidden'),
  text: () => document.querySelector('#modal-box').innerText,
  close: () => document.querySelector('#modal').classList.add('hidden'),
  ok: () => document.querySelector('#modal-box .mb-foot .primary').click(),
};
"""


def test_page_needs_the_token_link(server, page):
    assert page.goto(server + "/").status == 401
    page.goto(f"{server}/?token={TOKEN}&page={PAGE_KEY}")
    page.wait_for_function("window.app && window.app.version >= 0")
    assert page.url.rstrip("/") == server  # the token left the address bar
    assert page.evaluate("[...document.querySelectorAll('#menubar .menu-root')].map(e => e.firstChild.textContent)") == \
        ["File", "Edit", "View", "Insert", "Tools", "Collaborate", "Window", "Help"]
    # the menus are always shown (not behind a click on the logo)
    assert page.evaluate("[...document.querySelectorAll('#menubar .menu-root')].every(e => e.getBoundingClientRect().width > 0)")
    page.evaluate(HELPERS)


def test_build_a_part_and_see_it(page):
    vol = page.evaluate("""async () => {
        await T.run('new_part', {name: 'UiPart'});
        await T.run('create_sketch', {plane: 'Top'});
        const r = await T.run('sketch_rectangle', {sketch: 'Sketch1', corner1: [0, 0], corner2: [40, 20]});
        await T.run('sketch_dimension', {sketch: 'Sketch1', kind: 'length', refs: [r.result.result.entities[0]], value: 40});
        await T.run('extrude', {sketch: 'Sketch1', depth: 6});
        await window.app.refresh();
        return window.app.model.volume_mm3;
    }""")
    assert abs(vol - 40 * 20 * 6) < 1e-6
    assert "UiPart" in page.title()
    assert page.evaluate("[...document.querySelectorAll('#tree *')].some(e => e.textContent.trim() === 'Boss-Extrude1')") or \
        "Boss-Extrude1" in page.inner_text("body")


@pytest.mark.parametrize("method, title", [
    ("optionsDialog", "System Options"), ("userSettingsDialog", "User Settings"), ("toleranceDialog", "Dimension Tolerances"),
    ("reviewDialog", "Design Review"), ("requirementsDialog", "Requirements"), ("mcpDialog", "Connect an agent"),
    ("about", "About openswx"), ("equationsDialog", "Equation"),
])
def test_dialogs_open(page, method, title):
    page.evaluate(f"async () => {{ T.close(); await window.app.{method}(); }}")
    page.wait_for_function("T.open()")
    assert title in page.evaluate("T.text()")
    page.evaluate("T.close()")


def test_tolerance_dialog_saves(page):
    page.evaluate("async () => { await window.app.toleranceDialog(); }")
    page.wait_for_function("T.open()")
    page.evaluate("""() => { const row = document.querySelector('#modal-box tr[data-i]');
        row.querySelector('.tt').value = 'symmetric'; row.querySelector('.tp').value = '0.1'; T.ok(); }""")
    page.wait_for_function("!T.open()")
    texts = page.evaluate("async () => (await T.run('get_dimension_tolerances')).result.dimensions.map(d => d.text)")
    assert texts == ["40 ±0.1"]


def test_tolerance_dialog_is_in_the_documents_units(page):
    """An inch user types 0.01 and means 0.01 in (0.254 mm); an angle stays in degrees, and a tolerance left alone
    keeps its value although the dialog shows it rounded."""
    page.evaluate("async () => { await T.run('set_units', {units: 'in'}); await window.app.refresh(); await window.app.toleranceDialog(); }")
    page.wait_for_function("T.open()")
    rows = page.evaluate("""() => Object.fromEntries([...document.querySelectorAll('#modal-box tr[data-i]')].map(r =>
        [r.cells[0].textContent, [r.cells[1].textContent, r.cells[2].textContent, r.querySelector('.tp').value]]))""")
    sketch = next(n for n in rows if n.endswith("@Sketch1"))
    assert rows[sketch] == ["1.5748", "in", "0.003937"]  # (40 mm and 0.1 mm)
    assert rows["D1@Boss-Extrude1"] == ["0.2362", "in", ""] and rows["D3@Boss-Extrude1"][1] == "°"
    # another client changes the units while the dialog is open: what it shows and takes is still inches
    page.evaluate("async () => { await T.run('set_units', {units: 'mm'}); await window.app.refresh(); }")
    page.evaluate("""() => { for (const r of document.querySelectorAll('#modal-box tr[data-i]')) {
        const plus = {'D1@Boss-Extrude1': '0.01', 'D3@Boss-Extrude1': '0.5'}[r.cells[0].textContent];
        if (plus) { r.querySelector('.tt').value = 'symmetric'; r.querySelector('.tp').value = plus; } } T.ok(); }""")
    page.wait_for_function("!T.open()")
    kept = page.evaluate("""async () => Object.fromEntries((await T.run('get_dimension_tolerances')).result.dimensions
        .map(d => [d.dimension, d.tolerance.plus]))""")
    page.evaluate("async () => { await T.run('set_units', {units: 'mm'}); await window.app.refresh(); }")
    assert kept[sketch] == 0.1
    assert kept["D1@Boss-Extrude1"] == pytest.approx(0.254) and kept["D3@Boss-Extrude1"] == 0.5


def test_a_study_runs_as_a_job_with_a_progress_toast(page):
    result = page.evaluate("""async () => {
        await T.run('set_material', {name: 'Plain Carbon Steel'});
        await T.run('simulation_add_fixture', {face: 'Face0'});
        await T.run('simulation_add_force', {face: 'Face1', magnitude: 100});
        const p = window.app.commandOrJob('simulation_run', {});
        await new Promise(r => setTimeout(r, 450));
        const toast = document.querySelector('#toasts').innerText;
        const sim = await p;
        return {toast, ok: sim.ok, keys: sim.ok ? Object.keys(sim.result) : sim.error, after: document.querySelector('#toasts').innerText};
    }""")
    assert result["ok"] and "elements" in result["keys"]
    assert "Static study" in result["toast"] and "Cancel" in result["toast"] and result["after"] == ""


def test_assembly_dialogs(server, page):
    # (alone, nothing earlier has loaded the page or made a part: it does both itself)
    if not page.evaluate("!!(window.app && window.T)"):
        page.goto(f"{server}/?token={TOKEN}&page={PAGE_KEY}")
        page.wait_for_function("window.app && window.app.version >= 0")
        page.evaluate(HELPERS)
    page.evaluate("""async () => {
        T.close();
        await T.run('new_part', {name: 'AsmPart'});
        const sk = (await T.run('create_sketch', {plane: 'Top'})).result.sketch;
        await T.run('sketch_rectangle', {sketch: sk, corner1: [0, 0], corner2: [20, 10]});
        await T.run('extrude', {sketch: sk, depth: 5});
        await T.run('new_assembly', {name: 'UiAsm'});
        await T.run('insert_component', {source: 'AsmPart'});
        await T.run('insert_component', {source: 'AsmPart', position: [60, 0, 0]});
        await window.app.refresh();
        await window.app.asmConfigDialog();
    }""")
    page.wait_for_function("T.open()")
    assert "AsmPart-1" in page.evaluate("T.text()") and "AsmPart-2" in page.evaluate("T.text()")
    page.evaluate("async () => { T.close(); await window.app.displayStatesDialog(); }")
    assert "No display states yet" in page.evaluate("T.text()")
    page.evaluate("T.close()")


def test_keyboard_shortcuts_can_be_changed(page):
    """Tools > Customize Keyboard: a new key for Zoom to Fit works at once, the old one no longer does, and
    the menus show the keys in use."""
    page.evaluate("async () => { T.close(); await T.run('new_part', {name: 'Keys'}); await window.app.refresh(); window.app.customizeKeyboardDialog(); }")
    page.wait_for_function("T.open()")
    assert "Zoom to fit" in page.evaluate("T.text()")
    page.click('.kb-in[data-id="zoom_fit"]')
    page.keyboard.press("Shift+F")
    assert page.input_value('.kb-in[data-id="zoom_fit"]') == "Shift+F"
    page.click('.kb-in[data-id="undo"]')
    page.keyboard.press("Shift+F")  # the same keys twice: a warning, and OK refuses
    assert "Shift+F is used by" in page.inner_text("#kb-warn")
    page.click('.kb-def[data-id="undo"]')
    assert page.inner_text("#kb-warn") == ""
    page.evaluate("T.ok()")
    page.wait_for_function("!T.open()")
    saved = page.evaluate("async () => (await T.run('get_settings')).result.settings.shortcuts")
    assert saved == {"zoom_fit": "Shift+F"}
    page.evaluate("""() => { window.__fits = 0; const f = window.app.vp.zoomFit.bind(window.app.vp);
        window.app.vp.zoomFit = (...a) => { window.__fits++; return f(...a); }; document.activeElement?.blur(); }""")
    page.keyboard.press("f")
    assert page.evaluate("window.__fits") == 0
    page.keyboard.press("Shift+F")
    assert page.evaluate("window.__fits") == 1
    assert page.evaluate("window.app.menuKeyLabel('Ctrl+S')") == "Ctrl+S"
    page.evaluate("async () => { await T.run('set_settings', {values: {shortcuts: {save: 'Ctrl+Alt+S'}}}); await window.app.loadUserSettings(); }")
    assert page.evaluate("window.app.menuKeyLabel('Ctrl+S')") == "Ctrl+Alt+S"
    page.evaluate("async () => { await T.run('set_settings', {reset: true}); await window.app.loadUserSettings(); }")


def test_view_colours_and_mouse_settings_apply(page):
    page.evaluate("""async () => {
        await T.run('create_sketch', {plane: 'Top'});
        await T.run('sketch_rectangle', {sketch: 'Sketch1', corner1: [0, 0], corner2: [30, 20]});
        await T.run('extrude', {sketch: 'Sketch1', depth: 5});
        await window.app.refresh();
        await T.run('set_settings', {values: {view_body_color: '#aa2200', view_background_top: '#101820',
                                              mouse_preset: 'onshape', mouse_zoom_reverse: true}});
        await window.app.loadUserSettings(); }""")
    got = page.evaluate("""() => {
        const vp = window.app.vp, faces = [...vp.faces.values()].filter((m) => !m.userData.own);
        return {bg: document.querySelector('#graphics').style.background, mouse: vp.mouse,
                faces: faces.length, colours: [...new Set(faces.map((m) => m.material.color.getHex()))]}; }""")
    assert "rgb(16, 24, 32)" in got["bg"]
    assert got["mouse"] == {"preset": "onshape", "zoomReverse": True}
    assert got["faces"] > 0 and got["colours"] == [0xAA2200]
    # onshape: a right drag turns the view; a right click without moving is still a right click
    turned = page.evaluate("""() => {
        const vp = window.app.vp, c = document.querySelector('#view'), b = c.getBoundingClientRect();
        let clicks = 0; vp.on('rightclick', () => clicks++);
        const ev = (type, x, buttons) => c.dispatchEvent(new PointerEvent(type, {bubbles: true, button: 2, buttons, pointerId: 1,
            clientX: b.left + x, clientY: b.top + 100}));
        const q0 = vp.camera.quaternion.clone();
        ev('pointerdown', 100, 2); ev('pointermove', 160, 2); ev('pointerup', 160, 0);
        const moved = !vp.camera.quaternion.equals(q0);
        ev('pointerdown', 100, 2); ev('pointerup', 100, 0);
        return {moved, clicks}; }""")
    assert turned == {"moved": True, "clicks": 1}
    page.evaluate("async () => { await T.run('set_settings', {reset: true}); await window.app.loadUserSettings(); }")
    assert page.evaluate("window.app.vp.mouse") == {"preset": "solidworks", "zoomReverse": False}
    assert page.evaluate("document.querySelector('#graphics').style.background") == ""  # back to the theme's own


def test_keyboard_navigation(page):
    """Alt+T goes to the FeatureManager tree and the arrows move through it; F10 opens the menu bar, the arrows
    move through it and Escape closes it."""
    page.evaluate("document.activeElement?.blur()")
    page.keyboard.press("Alt+T")
    first = page.evaluate("document.activeElement.classList.contains('t-row') && document.activeElement.innerText")
    assert first
    page.keyboard.press("ArrowDown")
    second = page.evaluate("document.activeElement.innerText")
    assert second and second != first
    page.keyboard.press("Escape")
    page.keyboard.press("F10")
    assert page.evaluate("document.querySelector('#menubar .menu-root.open').firstChild.textContent") == "File"
    page.keyboard.press("ArrowRight")
    assert page.evaluate("document.querySelector('#menubar .menu-root.open').firstChild.textContent") == "Edit"
    page.keyboard.press("ArrowDown")
    assert page.evaluate("document.querySelector('#menubar .kfocus').innerText").startswith("Redo")
    page.keyboard.press("Escape")
    assert page.evaluate("document.querySelector('#menubar .menu-root.open')") is None


def test_macos_desktop_menus_go_to_the_menu_bar(page):
    """In the macOS desktop app the page hands its menus to the shell (window.pywebview.api.set_native_menu) and
    hides its own menu bar once they are in the system menu bar; each item runs by id."""
    got = page.evaluate("""async () => {
        const real = Object.getOwnPropertyDescriptor(Navigator.prototype, 'platform');
        Object.defineProperty(navigator, 'platform', {get: () => 'MacIntel', configurable: true});
        let sent = null;
        window.pywebview = {api: {set_native_menu: async (m) => { sent = m; return true; }}};
        window.app.nativeMenuJson = null;
        await window.app.syncNativeMenu();
        const hidden = getComputedStyle(document.querySelector('#menubar')).display === 'none';
        const help = sent.find((m) => m.title === 'Help').items.find((i) => i.title === 'Keyboard Shortcuts');
        window.app.menuInvoke(help.id);
        const shown = !document.querySelector('#tp-help').classList.contains('hidden');
        window.app.showTask('help');  // (close it again)
        // the shell could not: the window keeps its own menu bar
        window.pywebview.api.set_native_menu = async () => false;
        window.app.nativeMenuJson = null;
        await window.app.syncNativeMenu();
        const back = getComputedStyle(document.querySelector('#menubar')).display !== 'none';
        delete window.pywebview; delete navigator.platform;
        return {titles: sent.map((m) => m.title), hidden, shown, back, hasSub: JSON.stringify(sent).includes('"items"')};
    }""")
    assert got["titles"] == ["File", "Edit", "View", "Insert", "Tools", "Collaborate", "Window", "Help"]
    assert got["hidden"] and got["shown"] and got["back"] and got["hasSub"]

def test_connect_an_agent_dialog_copies_every_code_section(page, server):
    page.context.grant_permissions(["clipboard-read", "clipboard-write"], origin=server)
    page.evaluate("async () => { T.close(); await window.app.mcpDialog(); }")
    page.wait_for_function("T.open()")
    assert "Settings > Desktop App > Extensions > Manage > Edit Config" in page.evaluate("T.text()")
    # (what each Copy button must copy: the shown text, except the Claude Code block, whose token is shown masked)
    codes = page.evaluate("[...document.querySelectorAll('#modal-box pre.code, #modal-box code')].map(c => c.dataset.copy ?? c.textContent)")
    assert len(codes) >= 4 and page.evaluate("document.querySelectorAll('#modal-box .copy-btn').length") == len(codes)
    for i, text in enumerate(codes):
        page.evaluate("i => document.querySelectorAll('#modal-box .copy-btn')[i].click()", i)
        page.wait_for_function("i => document.querySelectorAll('#modal-box .copy-btn')[i].textContent === 'Copied'", arg=i)
        assert page.evaluate("navigator.clipboard.readText()").replace("\r\n", "\n") == text  # (Windows: CRLF)
    assert '"mcpServers"' in codes[1] and codes[2].startswith("claude mcp add")
    assert codes[2].endswith(f'"Authorization: Bearer {TOKEN}"')  # (the real token, not the dots shown)
    assert TOKEN not in page.evaluate("T.text()")
    info = page.evaluate("async () => (await T.run('agent_connection_info', {port: 8765})).result")
    assert info["token_command"] in codes  # (the command that prints the token, not a fixed name)
    page.evaluate("navigator.clipboard.writeText('')")
    page.click("#mcp-copy")  # (the button row under the command: the same copy, real token)
    page.wait_for_function("async () => (await navigator.clipboard.readText()).length > 0")
    assert page.evaluate("navigator.clipboard.readText()") == codes[2]
    page.evaluate("T.close()")


def test_command_manager_keeps_its_height_on_every_tab(page):
    tops = page.evaluate("""async () => {
        const out = {};
        for (const t of [...document.querySelectorAll('#cm-tabs .cm-tab')].map(b => b.textContent)) {
            [...document.querySelectorAll('#cm-tabs .cm-tab')].find(b => b.textContent === t).click();
            await new Promise(requestAnimationFrame);
            out[t] = [document.querySelector('#cm-tabs').getBoundingClientRect().top, document.querySelector('#workspace').getBoundingClientRect().top];
        }
        document.querySelector('#cm-tabs .cm-tab').click();
        return out;
    }""")
    assert len(tops) > 5 and len({tuple(v) for v in tops.values()}) == 1, tops  # (the tabs and the workspace never move)


def test_agent_toasts(page):
    """An agent's command shows a tidy toast (no markup shown as text, readable command name), failures included;
    with the Agent activity pane open there is no toast (the pane lists it)."""
    got = page.evaluate("""async () => {
        document.querySelector('#toasts').innerHTML = '';
        const tp = document.querySelector('#taskpane');
        if (!tp.classList.contains('collapsed')) window.app.showTask('agent');  // (closed to start with)
        tp.classList.add('collapsed');
        window.app.onAgent({command: 'sketch_circle', ok: true});
        window.app.onAgent({command: 'extrude', ok: false, message: 'unknown sketch <Sketch9>'});
        const shown = [...document.querySelectorAll('#toasts .toast')].map((t) => t.innerText);
        const dot = !!document.querySelector('.tp-tab[data-pane="agent"] .dot');
        document.querySelector('#toasts').innerHTML = '';
        window.app.showTask('agent');
        window.app.onAgent({command: 'fillet', ok: true});
        const whileOpen = document.querySelectorAll('#toasts .toast').length;
        window.app.showTask('agent');  // (close it again)
        return {shown, dot, whileOpen};
    }""")
    assert got["shown"][0].replace(" ", " ") == "Agent Sketch circle"
    assert got["shown"][1].replace(" ", " ") == "Agent Extrude failed: unknown sketch <Sketch9>"
    assert "<b>" not in "".join(got["shown"]) and got["dot"]
    assert got["whileOpen"] == 0


IN_VIEW = """() => {  // is every corner of the model's box on screen?
    const v = window.app.vp, b = v.bbox, out = [];
    for (const x of [b.min.x, b.max.x]) for (const y of [b.min.y, b.max.y]) for (const z of [b.min.z, b.max.z]) {
        const [sx, sy] = v.toScreen([x, y, z]); out.push(sx >= 0 && sx <= v.w && sy >= 0 && sy <= v.h);
    }
    return out.every(Boolean);
}"""


def test_the_view_follows_what_an_agent_builds_until_you_take_the_camera(page):
    """After an agent's change the camera glides to keep the model framed; once you move the camera yourself it
    stays where you put it, until Zoom to Fit."""
    page.evaluate("""async () => {
        await T.run('new_part', {name: 'Follow'});
        await window.app.refresh(); window.app.vp.zoomFit(false);  // (a small box at the origin, framed)
        const sk = (await T.run('create_sketch', {plane: 'Top'})).result.sketch;
        await T.run('sketch_rectangle', {sketch: sk, corner1: [300, 300], corner2: [700, 500]});
        await T.run('extrude', {sketch: sk, depth: 40});
        await window.app.refresh();
    }""")
    assert page.evaluate(IN_VIEW) is False  # (built away from where the camera looks)
    assert page.evaluate("window.app.vp.followModel()") is True
    page.wait_for_function("!window.app.vp.anim2")
    assert page.evaluate(IN_VIEW) is True
    assert page.evaluate("window.app.vp.followModel()") is False  # (framed already: nothing moves)

    box = page.locator("#graphics canvas").first.bounding_box()
    page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    page.mouse.wheel(0, -300)  # (you zoom: the camera is yours)
    page.evaluate("""async () => {
        const sk = (await T.run('create_sketch', {plane: 'Top'})).result.sketch;
        await T.run('sketch_circle', {sketch: sk, center: [-900, -900], radius: 50});
        await T.run('extrude', {sketch: sk, depth: 40});
        await window.app.refresh();
    }""")
    held = page.evaluate("[window.app.vp.target.toArray(), window.app.vp.viewHeight]")
    assert page.evaluate("window.app.vp.followModel()") is False
    assert page.evaluate("[window.app.vp.target.toArray(), window.app.vp.viewHeight]") == held
    page.evaluate("window.app.vp.zoomFit(false)")  # (Zoom to Fit hands the camera back)
    page.evaluate("window.app.vp.followModel()")
    page.wait_for_function("!window.app.vp.anim2")
    assert page.evaluate(IN_VIEW) is True


def test_middle_drag_orbits_the_view(page):
    """Issue 25: holding the middle button (a wheel click) and dragging rotates the view; a wheel tick during the
    drag does not stop it, and the browser's middle-click autoscroll never takes the press."""
    page.evaluate("""async () => {
        await T.run('new_part', {name: 'Orbit'});
        const sk = (await T.run('create_sketch', {plane: 'Top'})).result.sketch;
        await T.run('sketch_rectangle', {sketch: sk, corner1: [-20, -20], corner2: [20, 20]});
        await T.run('extrude', {sketch: sk, depth: 20});
        await window.app.refresh(); window.app.vp.zoomFit(false);
    }""")
    quat = "window.app.vp.camera.quaternion.toArray().map((q) => q.toFixed(4))"
    box = page.locator("#graphics canvas").first.bounding_box()
    cx, cy = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    before = page.evaluate(quat)
    page.mouse.move(cx, cy)
    page.mouse.down(button="middle")
    page.mouse.move(cx + 60, cy + 10, steps=6)
    page.mouse.wheel(0, 1)  # (a wheel mouse often rolls a notch as it is pressed)
    page.mouse.move(cx + 120, cy + 20, steps=6)
    page.mouse.up(button="middle")
    after = page.evaluate(quat)
    assert after != before
    default_prevented = page.evaluate("""() => {
        const c = document.querySelector('#graphics canvas'), r = c.getBoundingClientRect(), out = {};
        for (const type of ['mousedown', 'auxclick']) {
            const e = new MouseEvent(type, {button: 1, buttons: type === 'mousedown' ? 4 : 0, bubbles: true, cancelable: true,
                                            clientX: r.left + 10, clientY: r.top + 10});
            c.dispatchEvent(e); out[type] = e.defaultPrevented;
        }
        return out;
    }""")
    assert default_prevented == {"mousedown": True, "auxclick": True}


def test_agent_setup_dialog_fits_without_sideways_scrolling(page):
    """Help > Agent (MCP) Setup: long paths, the JSON config and the claude mcp add command wrap inside the dialog."""
    wide = page.evaluate("""async () => {
        T.close(); await window.app.mcpDialog(); document.querySelector('#mcp-show')?.click();
        const box = document.querySelector('#modal-box');
        const right = box.getBoundingClientRect().right;
        const out = [...box.querySelectorAll('*')].filter((e) => e.scrollWidth > e.clientWidth + 1 && getComputedStyle(e).overflowX !== 'visible'
            || e.getBoundingClientRect().right > right + 1).map((e) => e.tagName);
        T.close();
        return out;
    }""")
    assert wide == []


def test_people_pane_lists_who_is_in_a_cloud_part(page):
    """A cloud part (a faked /api/collab status): the People tab shows with the count, its pane lists everyone with
    their tool and what they have open, clicking someone follows them; nothing is drawn over the view any more, and
    the tab goes when the part is no longer a cloud part."""
    name = page.evaluate("window.app.model.name")
    status = {"revision": 9001, "documents": [{
        "document": name, "document_id": "d1", "cloud_name": name, "state": "online", "connected": False, "pending": 0,
        "role": "owner", "read_only": False, "you": {"client_id": "c-me", "name": "Ada", "colour": "#2f6fd6"},
        "peers": [
            {"client_id": "c-me", "name": "Ada", "colour": "#2f6fd6", "you": True},
            {"client_id": "c-bob", "name": "Bob Lee", "colour": "#d0312d", "read_only": False,
             "presence": {"tool": "Editing Boss-Extrude1", "camera": {"q": [0, 0, 0, 1], "t": [0, 0, 0], "h": 100}}},
            {"client_id": "c-cy", "name": "Cy", "colour": "#e0a100", "read_only": True, "presence": None},
        ],
        "locks": {"f1": {"client_id": "c-bob", "name": "Bob Lee", "target": "Boss-Extrude1", "mine": False},
                  "f2": {"client_id": "c-bob", "name": "Bob Lee", "target": "Sketch1", "mine": False}},
        "broken": {}, "conflicts": [], "recent": [], "versions": []}]}
    empty = {"revision": 9002, "documents": []}
    current = {"v": status}
    page.route("**/api/collab", lambda route: route.fulfill(json=current["v"]))
    try:
        page.evaluate("T.close(); window.app.model.cloud_document_id = 'd1'; window.app.refreshCollab()")  # (by id)
        tab = '.tp-tab[data-pane="people"]'
        page.wait_for_selector(f"{tab}:not(.hidden)")
        assert page.inner_text(f"{tab} .tp-count") == "3"
        assert page.get_attribute(tab, "aria-label") == "People in this part: 3 online"
        assert not page.query_selector("#collabbar"), "the bar over the view is gone"
        assert not page.query_selector("#graphics .cl-av"), "no avatars drawn over the view"
        page.click(tab)
        page.wait_for_selector("#tp-people:not(.hidden) .pp-person")
        rows = page.eval_on_selector_all("#tp-people .pp-person", "(r) => r.map((x) => x.innerText.replace(/\\s+/g, ' ').trim())")
        assert rows[0].startswith("BL Bob Lee Editor Editing Boss-Extrude1") and "Sketch1" in rows[0], rows
        assert "Boss-Extrude1 Boss" not in rows[0].replace("Editing Boss-Extrude1", "")  # (open, but already said by the tool)
        assert rows[1].startswith("C Cy Viewer Looking around"), rows
        assert rows[2].startswith("A Ada (you) Owner"), rows
        assert "Online" in page.inner_text("#tp-people .pp-status")
        colour = page.get_attribute("#tp-people .pp-person[data-client='c-bob'] .cl-av", "style")
        assert "#d0312d" in colour.lower()
        page.click("#tp-people .pp-person[data-client='c-bob']")  # (follow Bob's view)
        assert page.evaluate("window.app.cl.follow") == "c-bob"
        assert page.get_attribute("#tp-people .pp-person[data-client='c-bob']", "aria-pressed") == "true"
        assert "Following Bob Lee" in page.inner_text("#tp-people .cl-following")
        page.focus("#tp-people .pp-person[data-client='c-bob']")
        page.keyboard.press("Enter")  # (keyboard: the same button stops following)
        assert page.evaluate("window.app.cl.follow") is None
        assert page.evaluate("document.activeElement?.dataset.client") == "c-bob"  # (focus stays on the person)
        current["v"] = empty
        page.evaluate("window.app.refreshCollab()")
        page.wait_for_selector(f"{tab}.hidden", state="attached")
        assert page.evaluate("document.querySelector('#taskpane').classList.contains('collapsed')")
    finally:
        page.unroute("**/api/collab")
        current["v"] = empty
        page.evaluate("window.app.cl.follow = null; delete window.app.model.cloud_document_id; window.app.refreshCollab()")


def test_save_on_a_never_saved_part_is_save_as(page, tmp_path):
    """Ctrl+S on a part with no file yet opens Save As (also while typing in a text box); Cancel leaves it unsaved
    without an error; after saving, Ctrl+S writes to that file without asking."""
    page.evaluate("""async () => { T.close(); document.querySelector('#toasts').innerHTML = '';
        await T.run('new_part', {name: 'NeverSaved'}); await T.run('create_sketch', {plane: 'Top'});
        await T.run('sketch_rectangle', {sketch: 'Sketch1', corner1: [0, 0], corner2: [10, 10]});
        await T.run('extrude', {sketch: 'Sketch1', depth: 2}); await window.app.refresh();
        document.querySelector('#cmdsearch').focus(); }""")
    page.keyboard.press("Control+s")
    page.wait_for_function("T.open()")
    assert "Save As" in page.evaluate("T.text()")
    page.click("#modal-box .mb-foot button:not(.primary)")  # Cancel
    page.wait_for_function("!T.open()")
    assert page.evaluate("window.app.model.path") is None
    assert page.evaluate("document.querySelectorAll('#toasts .toast.err').length") == 0
    page.evaluate("document.activeElement?.blur()")
    page.keyboard.press("Control+s")
    page.wait_for_function("T.open()")
    target = tmp_path / "NeverSaved.oswprt"
    page.fill("#savepath", str(target))
    page.evaluate("T.ok()")
    page.wait_for_function("window.app.model.path !== null")
    assert page.evaluate("window.app.model.path") == str(target) and target.is_file()
    saved = "[...document.querySelectorAll('#toasts .toast')].some(t => t.innerText.startsWith('Saved'))"
    page.wait_for_function(saved)
    page.evaluate("document.querySelector('#toasts').innerHTML = ''")  # (or the wait below could see this save's message)
    before = target.stat().st_mtime_ns
    os.utime(target, ns=(before - 10**9, before - 10**9))
    page.keyboard.press("Control+s")  # the file is known now: saved there, no dialog
    page.wait_for_function(saved)
    assert not page.evaluate("T.open()") and target.stat().st_mtime_ns > before - 10**9


def test_sketch_rows_show_and_toggle_visibility(page):
    """Issue #51: a sketch row says whether the sketch is shown or hidden (an eye at its end); the profile under
    its extrude is hidden, an unused sketch is shown; the eye and the context menu's Show / Hide change it."""
    page.evaluate("""async () => { T.close();
        await T.run('new_part', {name: 'SkVis'}); await T.run('create_sketch', {plane: 'Top'});
        await T.run('sketch_rectangle', {sketch: 'Sketch1', corner1: [0, 0], corner2: [10, 10]});
        await T.run('extrude', {sketch: 'Sketch1', depth: 2});
        await T.run('create_sketch', {plane: 'Front'}); await T.run('sketch_circle', {sketch: 'Sketch2', center: [30, 30], radius: 3});
        await window.app.refresh(); window.app.expanded.add('Boss-Extrude1'); window.app.renderTree(); }""")
    js_row = "[...document.querySelectorAll('#tree .t-row')].find(r => r.querySelector('.lbl')?.textContent.endsWith(%r))"
    state = lambda n: page.evaluate(f"(() => {{ const r = {js_row % n}; return r && [r.classList.contains('t-hidden'), r.querySelector('.vis')?.title]; }})()")  # noqa: E731
    assert state("Sketch1") == [True, "Hidden: click to show"]  # absorbed by Boss-Extrude1, nested under it
    assert state("Sketch2") == [False, "Shown: click to hide"]
    assert page.evaluate(f"parseFloat({js_row % 'Sketch1'}.style.paddingLeft) > parseFloat({js_row % 'Boss-Extrude1'}.style.paddingLeft)")
    page.evaluate(f"{js_row % 'Sketch1'}.querySelector('.vis').click()")
    page.wait_for_function(f"(() => {{ const r = {js_row % 'Sketch1'}; return r && !r.classList.contains('t-hidden'); }})()")
    assert page.evaluate("window.app.mesh.sketches.find(s => s.name === 'Sketch1').hidden") is False
    page.evaluate(f"(() => {{ const r = {js_row % 'Sketch1'}; r.dispatchEvent(new MouseEvent('contextmenu', {{bubbles: true, clientX: 50, clientY: 50}})); }})()")
    items = page.evaluate("[...document.querySelectorAll('#ctxmenu .cx-item')].map(i => i.innerText.trim())")
    assert "Hide" in items and "Show" not in items
    page.evaluate("[...document.querySelectorAll('#ctxmenu .cx-item')].find(i => i.innerText.trim() === 'Hide').click()")
    page.wait_for_function(f"(() => {{ const r = {js_row % 'Sketch1'}; return r && r.classList.contains('t-hidden'); }})()")


def test_a_macro_of_a_fillet_and_a_trim_from_the_page_replays_in_a_fresh_part(page, tmp_path):
    """The page sends sketch items by label (P4, Line5), not by their ids, which differ in every part: a macro
    recorded from the page replays in a new part."""
    macro = str(tmp_path / "corner.py")
    r = page.evaluate("""async (macro) => { T.close();
        await T.run('new_part', {name: 'MacroA'});
        await T.run('macro_start', {});
        await T.run('create_sketch', {plane: 'Top'});
        await T.run('sketch_rectangle', {sketch: 'Sketch1', corner1: [0, 0], corner2: [40, 20]});
        await T.run('sketch_line', {sketch: 'Sketch1', start: [20, -10], end: [20, 30]});
        await window.app.refresh(); await window.app.enterSketch('Sketch1');
        const D = window.app.sk.detail.sketch, byLabel = (l) => Object.keys(D.entities).find((id) => D.entities[id].label === l);
        const corner = Object.keys(D.point_labels).find((id) => D.point_labels[id] === 'P4');
        const line = Object.keys(D.entities).find((id) => D.entities[id].type === 'line' && !['Line5', 'Line6', 'Line7', 'Line8'].includes(D.entities[id].label));
        await window.app.run('sketch_fillet', {sketch: 'Sketch1', point: corner, radius: 3});
        await window.app.run('sketch_trim', {sketch: 'Sketch1', entity: line, pick: [20, -5]});
        await window.app.exitSketch(true);
        const st = await T.run('macro_stop', {path: macro});
        const ents = (await T.run('get_feature', {name: 'Sketch1'})).result.sketch.entities;
        return {ok: st.ok, corner, line, ids: [corner, line, byLabel('Line5')], arcs: Object.values(ents).filter((e) => e.type === 'arc').length,
                lines: Object.values(ents).filter((e) => e.type === 'line').length};
    }""", macro)
    assert r["ok"] and r["arcs"] == 1
    text = open(macro, encoding="utf-8").read()
    assert "'P4'" in text or '"P4"' in text
    assert r["corner"] not in text and r["line"] not in text  # (no ids in the macro)
    out = page.evaluate("""async (macro) => {
        await T.run('new_part', {name: 'MacroB'});
        const run = await T.run('run_macro', {path: macro});
        const ents = (await T.run('get_feature', {name: 'Sketch1'})).result.sketch.entities;
        return {ok: run.ok, error: run.error, arcs: Object.values(ents).filter((e) => e.type === 'arc').length,
                lines: Object.values(ents).filter((e) => e.type === 'line').length};
    }""", macro)
    assert out["ok"], out
    assert out["arcs"] == 1 and out["lines"] == r["lines"]


def test_no_script_errors(page):
    assert page.errors == []


def test_render_tools_hands_the_finished_picture_to_the_desktop(page):
    saved = page.evaluate("""async () => {
        const render = Object.create(app);
        let saved;
        Object.defineProperty(render, "desk", {value: {
            save_render: async url => { saved = url; return {cancelled: true}; }
        }});
        render.run = async () => {};
        render.renderPathTracedWithProgress = async () => "data:image/png;base64,abcd";
        render.renderDialog();
        await document.querySelector("#modal-box .primary").onclick();
        return saved;
    }""")
    assert saved == "data:image/png;base64,abcd"


def test_path_tracer_waits_for_the_last_tile_and_can_still_cancel(page):
    """Simulate a GPU that is still busy when the last tile has been queued."""
    result = page.evaluate("""async () => {
        const render = Object.create(app);
        async function trace(cancel) {
            const events = [];
            const gl = {
                TIMEOUT_EXPIRED: 1, CONDITION_SATISFIED: 2, WAIT_FAILED: 3,
                fenceSync: () => ({}), flush() {}, isContextLost: () => false,
                clientWaitSync() {
                    events.push("poll");
                    return events.length === 1 ? this.TIMEOUT_EXPIRED : this.CONDITION_SATISFIED;
                },
                deleteSync() { events.push("release"); }
            };
            const r = {setSize() {}, getContext: () => gl, domElement: {toDataURL() { events.push("read"); }}};
            const pt = {samples: 0, setScene() {}, reset() {}, renderSample() { this.samples += 0.25; }};
            render._pathTracer = {r, pt};
            await render.renderPathTraced({scene: "studio"}, 1, 1,
                n => { if (n === 1) events.push("done"); }, () => cancel && events.length > 0);
            return events;
        }
        return [await trace(false), await trace(true)];
    }""")
    assert result == [["poll", "poll", "release", "done", "read"], ["poll", "release"]]


def test_path_traced_render(page):
    """Render Tools' path tracer (vendored three-gpu-pathtracer) on the current part: a few samples at a
    quarter of the screen size, then checked to be a picture of something, not the background alone.
    Headless CI browsers emulate the GPU in software, where the tracer's first shader compile can take
    minutes: past the time limit the test is skipped rather than failed."""
    page.evaluate("""() => {
        window.__pt = {state: 'running'};
        (async () => {
            await T.run('activate_document', {name: 'UiPart'}); await window.app.refresh();
            const url = await window.app.renderPathTraced({scene: 'studio', floor: true, shadows: true, exposure: 1, background: null},
                                                          0.25, 4, (n, phase) => { window.__pt.phase = phase; });
            const img = new Image(); await new Promise((res, rej) => { img.onload = res; img.onerror = rej; img.src = url; });
            const c = document.createElement('canvas'); c.width = img.width; c.height = img.height;
            const g = c.getContext('2d'); g.drawImage(img, 0, 0); const d = g.getImageData(0, 0, c.width, c.height).data;
            let differ = 0, n = 0;
            for (let i = 0; i < d.length; i += 4 * 7) { n++; if (Math.abs(d[i] - d[0]) + Math.abs(d[i + 1] - d[1]) + Math.abs(d[i + 2] - d[2]) > 30) differ++; }
            window.__pt = {state: 'done', width: img.width, different: differ / n};
        })().catch(e => { window.__pt = {state: 'error', error: String(e)}; });
    }""")
    deadline = time.time() + 240
    while time.time() < deadline and page.evaluate("window.__pt.state") == "running":
        time.sleep(1)
    r = page.evaluate("window.__pt")
    if r["state"] == "running" or "no WebGL2" in r.get("error", ""):
        pytest.skip(f"path tracing not possible in this browser in time ({r})")
    assert r["state"] == "done", r
    assert r["width"] > 50 and r["different"] > 0.02  # the part is in the picture
