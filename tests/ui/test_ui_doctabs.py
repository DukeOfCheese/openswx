"""Document tabs over the graphics area, in a real browser: one tab per open document with its kind and unsaved
marker, click to switch, drag to reorder, middle-click or x to close (asking to save first when there are unsaved
changes), + for Home, and squeezed tabs that scroll. Needs Playwright, like test_ui_smoke.py."""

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
TOKEN = "ui-doctabs-token-0123456789abcdefghijklmnopqrstu"
PAGE_KEY = os.environ["OPENSWX_PAGE_KEY"]  # (set in conftest)


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = dict(os.environ, OPENSWX_HOME=str(tmp_path_factory.mktemp("home")), OPENSWX_TEST_TRASH=str(tmp_path_factory.mktemp("trash")), OPENSWX_TOKEN=TOKEN,
               OPENSWX_AUTOSAVE="off", OPENSWX_LOG="off", OPENSWX_PLUGINS="off", OPENSWX_SHOW_HOME="0")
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
        page = browser.new_page(viewport={"width": 1400, "height": 800})
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(f"{server}/?token={TOKEN}&page={PAGE_KEY}")
        page.wait_for_function("window.app && window.app.version >= 0")
        page.evaluate(HELPERS)
        page.evaluate("""async () => {
            for (const n of await T.docs()) await T.run('close_document', {name: n});
            await T.run('new_part', {name: 'Bracket'});
            const sk = (await T.run('create_sketch', {plane: 'Top'})).result.sketch;
            await T.run('sketch_rectangle', {sketch: sk, corner1: [0, 0], corner2: [40, 20]});
            await T.run('extrude', {sketch: sk, depth: 6});
            await T.run('new_assembly', {name: 'Gearbox'});
            await T.run('new_part', {name: 'Shaft'});
            await window.app.refresh(); window.app.homeHide();
        }""")
        yield page
        assert not errors, errors
        browser.close()


HELPERS = """
window.T = {
  run: (n, a) => window.app.api('/api/command', {name: n, args: a || {}}),
  docs: async () => (await window.app.api('/api/state')).documents.documents.map(d => d.name),
  tabs: () => [...document.querySelectorAll('#doctabs .dt-tab')].map(t => t.dataset.name),
  tab: (n) => document.querySelector(`#doctabs .dt-tab[data-name="${n}"]`),
};
"""
TAB = "#doctabs .dt-tab[data-name='{}']"
MODAL_SHOWN = "!document.querySelector('#modal').classList.contains('hidden')"
MODAL_HIDDEN = "document.querySelector('#modal').classList.contains('hidden')"


def test_one_tab_per_document(page):
    assert page.evaluate("T.tabs()") == ["Bracket", "Gearbox", "Shaft"]
    assert page.evaluate("[...document.querySelectorAll('#doctabs .dt-tab.active')].map(t => t.dataset.name)") == ["Shaft"]
    icons = page.evaluate("T.tabs().map(n => T.tab(n).querySelector('.dt-icon use').getAttribute('href'))")
    assert icons == ["#icon-part", "#icon-assembly", "#icon-part"]
    # unsaved changes: Bracket has a feature, the two new documents have none
    assert page.evaluate("T.tabs().filter(n => T.tab(n).classList.contains('dirty'))") == ["Bracket"]
    # the strip sits right over the graphics area, between the two side panes
    strip, gfx = page.evaluate("""[document.querySelector('#doctabs'), document.querySelector('#graphics')]
        .map(e => { const r = e.getBoundingClientRect(); return [r.left, r.right, r.top, r.bottom]; })""")
    assert strip[3] == pytest.approx(gfx[2], abs=1)
    assert strip[0] == pytest.approx(gfx[0], abs=1) and strip[1] == pytest.approx(gfx[1], abs=1)
    # the active tab is the colour of the top of the view (light theme: #f8f9fb, where --view-bg starts)
    assert page.evaluate("getComputedStyle(T.tab('Shaft')).backgroundColor") == "rgb(248, 249, 251)"


def test_click_switches_document(page):
    page.click(TAB.format("Gearbox"))
    page.wait_for_function("window.app.model.name === 'Gearbox' && T.tab('Gearbox').classList.contains('active')")
    assert page.evaluate("window.app.model.kind") == "assembly"
    page.click(TAB.format("Bracket") + " .dt-name")
    page.wait_for_function("window.app.model.name === 'Bracket'")
    assert page.evaluate("T.tab('Bracket').getAttribute('aria-selected')") == "true"


def test_window_menu_still_lists_documents(page):
    page.click("#menubar .menu-root:has-text('Window')")
    items = page.evaluate("[...document.querySelectorAll('#menubar .menu-root.open .menu-item')].map(e => e.textContent)")
    page.click("#menubar .menu-root:has-text('Window')")  # (closes it again)
    page.wait_for_function("!document.querySelector('#menubar .menu-root.open')")
    for n in ("Bracket", "Gearbox", "Shaft"):
        assert any(n in i for i in items), items


def test_drag_reorders_tabs(page):
    src = page.locator(TAB.format("Shaft")).bounding_box()
    dst = page.locator(TAB.format("Bracket")).bounding_box()
    page.mouse.move(src["x"] + 30, src["y"] + src["height"] / 2)
    page.mouse.down()
    for x in range(int(src["x"] + 30), int(dst["x"] + 10), -20):
        page.mouse.move(x, src["y"] + src["height"] / 2)
    page.mouse.move(dst["x"] + 10, src["y"] + src["height"] / 2)
    page.mouse.up()
    assert page.evaluate("T.tabs()") == ["Shaft", "Bracket", "Gearbox"]
    assert page.evaluate("window.app.model.name") == "Bracket"  # (a drag is not a click: nothing switched)
    page.evaluate("window.app.tabsKey = null; window.app.renderDocTabs()")  # (the order survives a redraw)
    assert page.evaluate("T.tabs()") == ["Shaft", "Bracket", "Gearbox"]
    # the server's order is unchanged: the tabs are this window's own arrangement
    assert page.evaluate("T.docs()") == ["Bracket", "Gearbox", "Shaft"]


def test_middle_click_closes_a_saved_tab(page):
    page.click(TAB.format("Shaft"), button="middle")
    page.wait_for_function("!T.tabs().includes('Shaft')")
    assert page.evaluate("T.docs()") == ["Bracket", "Gearbox"]
    assert page.evaluate(MODAL_HIDDEN)  # (no unsaved changes: nothing to ask)


def test_close_with_unsaved_changes_asks(page):
    page.click(TAB.format("Bracket") + " .dt-close")
    page.wait_for_function(MODAL_SHOWN)
    assert "Bracket" in page.inner_text("#modal-box .mb-body")
    assert page.evaluate("[...document.querySelectorAll('#modal-box .mb-foot button')].map(b => b.textContent)") == \
        ["Save", "Don't Save", "Cancel"]
    page.click("#modal-box .mb-foot button:has-text('Cancel')")
    page.wait_for_function(MODAL_HIDDEN)
    assert page.evaluate("T.docs()") == ["Bracket", "Gearbox"]  # (Cancel kept it)
    page.click(TAB.format("Bracket") + " .dt-close")
    page.wait_for_function(MODAL_SHOWN)
    page.keyboard.press("Escape")  # (Escape is Cancel too)
    page.wait_for_function(MODAL_HIDDEN)
    assert "Bracket" in page.evaluate("T.docs()")
    page.click(TAB.format("Bracket") + " .dt-close")
    page.wait_for_function(MODAL_SHOWN)
    page.click("#modal-box .mb-foot button:has-text(\"Don't Save\")")
    page.wait_for_function("!T.tabs().includes('Bracket')")
    assert page.evaluate("T.docs()") == ["Gearbox"]


def test_closing_a_part_an_assembly_keeps_says_so(page):
    page.evaluate("""async () => {
        await T.run('new_part', {name: 'Pin'});
        const sk = (await T.run('create_sketch', {plane: 'Front'})).result.sketch;
        await T.run('sketch_circle', {sketch: sk, center: [0, 0], radius: 5});
        await T.run('extrude', {sketch: sk, depth: 5});
        await T.run('new_assembly', {name: 'Holder'});
        await T.run('insert_component', {source: 'Pin'});
        await window.app.refresh();
    }""")
    page.wait_for_function("T.tab('Pin')")
    page.click(TAB.format("Pin") + " .dt-close")
    page.wait_for_function(MODAL_SHOWN)
    body = page.inner_text("#modal-box .mb-body")
    assert "This part has no file of its own yet. If you don't save it, Holder keeps it as it is now" in body and "are lost" not in body
    page.click("#modal-box .mb-foot button:has-text(\"Don't Save\")")
    page.wait_for_function("!T.tabs().includes('Pin')")
    page.evaluate("T.run('close_document', {name: 'Holder'}).then(() => window.app.refresh())")
    page.wait_for_function("!T.tabs().includes('Holder')")


def test_save_then_close(page, tmp_path):
    path = tmp_path / "Plate.oswprt"
    page.evaluate("""async (path) => {
        await T.run('new_part', {name: 'Plate'});
        await T.run('save_part', {path});
        const sk = (await T.run('create_sketch', {plane: 'Front'})).result.sketch;
        await T.run('sketch_circle', {sketch: sk, center: [0, 0], radius: 10});
        await T.run('extrude', {sketch: sk, depth: 3});
        await window.app.refresh();
    }""", str(path))
    page.wait_for_function("T.tab('Plate') && T.tab('Plate').classList.contains('dirty')")
    size_before = path.stat().st_size
    page.click(TAB.format("Plate") + " .dt-close")
    page.wait_for_function(MODAL_SHOWN)
    page.click("#modal-box .mb-foot button:has-text('Save')")
    page.wait_for_function("!T.tabs().includes('Plate')")
    assert page.evaluate("T.docs()") == ["Gearbox"]
    assert path.stat().st_size > size_before  # (the saved file has the new extrusion in it)


def test_the_close_prompt_says_autosave_writes_a_local_part_anyway(page, tmp_path):
    path = tmp_path / "Washer.oswprt"
    page.evaluate("""async (path) => {
        await T.run('new_part', {name: 'Washer'});
        await T.run('save_part', {path});
        const sk = (await T.run('create_sketch', {plane: 'Front'})).result.sketch;
        await T.run('sketch_circle', {sketch: sk, center: [0, 0], radius: 8});
        await T.run('set_settings', {values: {autosave_local: true}});  // (after the edit: nothing scheduled)
        await window.app.refresh();
    }""", str(path))
    try:
        page.wait_for_function("T.tab('Washer') && T.tab('Washer').classList.contains('dirty')")
        page.click(TAB.format("Washer") + " .dt-close")
        page.wait_for_function(MODAL_SHOWN)
        body = page.inner_text("#modal-box .mb-body")
        assert "Save local parts automatically is on" in body and "are lost" not in body
        page.click("#modal-box .mb-foot button:has-text('Cancel')")
        page.wait_for_function(MODAL_HIDDEN)
        # (a part that waits for the user's own Save, list_documents' not_autosaved, is not written)
        assert "Not saved automatically" not in page.get_attribute(TAB.format("Washer"), "title")
        page.evaluate("window.app.docs.documents.find((d) => d.name === 'Washer').not_autosaved = true; window.app.renderDocTabs()")
        assert "Not saved automatically: an AI agent changed it." in page.get_attribute(TAB.format("Washer"), "title")
        page.click(TAB.format("Washer") + " .dt-close")
        page.wait_for_function(MODAL_SHOWN)
        assert "If you don't save, your changes are lost." in page.inner_text("#modal-box .mb-body")
        page.click("#modal-box .mb-foot button:has-text('Cancel')")
        page.wait_for_function(MODAL_HIDDEN)
    finally:
        page.evaluate("T.run('set_settings', {values: {autosave_local: false}})")
    page.click(TAB.format("Washer") + " .dt-close")
    page.wait_for_function(MODAL_SHOWN)
    assert "If you don't save, your changes are lost." in page.inner_text("#modal-box .mb-body")
    page.click("#modal-box .mb-foot button:has-text(\"Don't Save\")")
    page.wait_for_function("!T.tabs().includes('Washer')")


def test_the_close_prompt_without_an_answer_on_settings_never_says_the_changes_are_lost_for_sure(page, tmp_path):
    """get_settings can fail or wait behind a long command: the prompt then goes by the settings the window last saw,
    and says both cases when it has none."""
    path = tmp_path / "Shim.oswprt"
    page.evaluate("""async (path) => {
        await T.run('new_part', {name: 'Shim'});
        await T.run('save_part', {path});
        const sk = (await T.run('create_sketch', {plane: 'Front'})).result.sketch;
        await T.run('sketch_circle', {sketch: sk, center: [0, 0], radius: 5});
        await window.app.refresh();
        const app = window.app;
        app._realApi = app.api;
        app.api = (url, body) => body?.name === 'get_settings' ? Promise.reject(new Error('busy')) : app._realApi(url, body);
        app._seen = app.userSettings;
    }""", str(path))
    try:
        page.wait_for_function("T.tab('Shim') && T.tab('Shim').classList.contains('dirty')")
        for held, words in (("{autosave_local: true}", "Save local parts automatically is on: closing it writes"),
                            ("undefined", "lost, unless Save local parts automatically is on")):
            page.evaluate(f"window.app.userSettings = {held}")
            page.click(TAB.format("Shim") + " .dt-close")
            page.wait_for_function(MODAL_SHOWN)
            body = page.inner_text("#modal-box .mb-body")
            assert words in body and "your changes are lost." not in body
            page.click("#modal-box .mb-foot button:has-text('Cancel')")
            page.wait_for_function(MODAL_HIDDEN)
    finally:
        page.evaluate("window.app.api = window.app._realApi; window.app.userSettings = window.app._seen")
    page.click(TAB.format("Shim") + " .dt-close")
    page.wait_for_function(MODAL_SHOWN)
    page.click("#modal-box .mb-foot button:has-text(\"Don't Save\")")
    page.wait_for_function("!T.tabs().includes('Shim')")


def test_plus_opens_home(page):
    page.click("#doctabs .dt-new")
    page.wait_for_function("!document.querySelector('#home').classList.contains('hidden')")
    page.keyboard.press("Escape")
    page.wait_for_function("document.querySelector('#home').classList.contains('hidden')")


def test_many_tabs_shrink_then_scroll(page):
    page.evaluate("""async () => {
        for (let i = 1; i <= 16; i++) await T.run('new_part', {name: 'Part ' + i});
        await window.app.refresh();
    }""")
    widths = page.evaluate("T.tabs().map(n => T.tab(n).getBoundingClientRect().width)")
    assert len(widths) == 17
    assert max(widths) < 210  # (shrunk from their full width)
    assert min(widths) == pytest.approx(96, abs=1)  # (down to the smallest they go...)
    assert page.evaluate("(l => l.scrollWidth > l.clientWidth)(document.querySelector('#doctabs .dt-list'))")  # (...then scroll)
    # the active (last) tab is scrolled into view
    assert page.evaluate("""(() => { const l = document.querySelector('#doctabs .dt-list').getBoundingClientRect();
        const t = document.querySelector('#doctabs .dt-tab.active').getBoundingClientRect();
        return t.left >= l.left - 1 && t.right <= l.right + 1; })()""")
    # the + stays visible at the end of the strip
    plus = page.locator("#doctabs .dt-new").bounding_box()
    gfx = page.locator("#graphics").bounding_box()
    assert plus["x"] + plus["width"] <= gfx["x"] + gfx["width"] + 1


def view_menu_item(page, label):
    page.click("#menubar .menu-root:has-text('View')")
    item = page.locator("#menubar .menu-root.open .menu-item", has_text=label)
    text = item.first.text_content()
    return item.first, text


def test_view_menu_hides_and_shows_the_tabs(page):
    gfx_before = page.evaluate("document.querySelector('#graphics').getBoundingClientRect().height")
    strip_h = page.evaluate("document.querySelector('#doctabs').getBoundingClientRect().height")
    assert strip_h > 20
    item, text = view_menu_item(page, "Document Tabs")
    assert text.startswith("✓")  # (on by default, so checked)
    item.click()
    page.wait_for_function("document.querySelector('#doctabs').classList.contains('hidden')")
    assert page.evaluate("document.querySelector('#doctabs').getBoundingClientRect().height") == 0
    # the graphics area takes the strip's height back, and the 3D view's canvas follows it
    page.wait_for_function(f"document.querySelector('#graphics').getBoundingClientRect().height >= {gfx_before + strip_h - 1}")
    page.wait_for_function("(c => Math.abs(c.getBoundingClientRect().height - document.querySelector('#graphics').clientHeight) < 2)"
                           "(document.querySelector('#graphics canvas'))")
    # kept in User Settings, so it survives a restart: a fresh page opens with the tabs hidden
    page.wait_for_function("window.app.api('/api/command', {name: 'get_settings', args: {}})"
                           ".then(r => r.result.settings.show_document_tabs === false)")
    page.reload()
    page.wait_for_function("window.app && window.app.version >= 0")
    page.evaluate(HELPERS)
    page.wait_for_function("document.querySelector('#doctabs').classList.contains('hidden')")
    _, text = view_menu_item(page, "Document Tabs")
    assert not text.startswith("✓")
    page.click("#menubar .menu-root:has-text('View')")  # (closes it)
    # documents stay switchable without the tabs: the Window menu
    docs = page.evaluate("T.docs()")
    other = next(n for n in docs if n != page.evaluate("window.app.model.name"))
    page.click("#menubar .menu-root:has-text('Window')")
    page.locator("#menubar .menu-root.open .menu-item", has_text=other).first.click()
    page.wait_for_function(f"window.app.model.name === {other!r}")
    # and back on
    item, _ = view_menu_item(page, "Document Tabs")
    item.click()
    page.wait_for_function("!document.querySelector('#doctabs').classList.contains('hidden')")
    assert page.evaluate("T.tabs()") == docs or sorted(page.evaluate("T.tabs()")) == sorted(docs)
    assert page.evaluate("document.querySelector('#doctabs .dt-tab.active').dataset.name") == other
    page.wait_for_function("window.app.api('/api/command', {name: 'get_settings', args: {}})"
                           ".then(r => r.result.settings.show_document_tabs === true)")