"""Hide/Show of planes from the FeatureManager tree, in a real browser (issue #53): hiding all three standard planes
hides all three, whichever were clicked first; clicking a hidden plane shows it only while it is selected; the
tree marks hidden items. Needs Playwright, like test_ui_smoke.py."""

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
TOKEN = "ui-planes-token-0123456789abcdefghijklmnopqrstuv"
PAGE_KEY = os.environ["OPENSWX_PAGE_KEY"]  # (set in conftest)


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = dict(os.environ, OPENSWX_HOME=str(tmp_path_factory.mktemp("home")), OPENSWX_TEST_TRASH=str(tmp_path_factory.mktemp("trash")), OPENSWX_TOKEN=TOKEN,
               OPENSWX_AUTOSAVE="off", OPENSWX_LOG="off", OPENSWX_PLUGINS="off", OPENSWX_SHOW_HOME="0", OPENSWX_UI_EVAL="1")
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
            await T.run('new_part', {name: 'Planes'});
            const sk = (await T.run('create_sketch', {plane: 'Front'})).result.sketch;
            await T.run('sketch_rectangle', {sketch: sk, corner1: [0, 0], corner2: [40, 20]});
            await T.run('extrude', {sketch: sk, depth: 6});
            await T.run('reference_plane', {reference: 'Top', offset: 30});
            await window.app.refresh(); window.app.homeHide();
        }""")
        yield page
        assert not errors, errors
        browser.close()


HELPERS = """
window.T = {
  run: (n, a) => window.app.api('/api/command', {name: n, args: a || {}}),
  docs: async () => (await window.app.api('/api/state')).documents.documents.map(d => d.name),
  shown: () => Object.fromEntries([...window.app.vp.planeObjs].map(([n, g]) => [n, g.visible])),
  stored: () => Object.fromEntries((window.app.mesh.planes || []).map(p => [p.name, !!p.hidden])),
  marked: () => [...document.querySelectorAll('#tree .t-row.t-hidden .lbl')].map(e => e.textContent),
};
"""


def row(page, label):
    return page.locator("#tree .t-row", has=page.locator(".lbl", has_text=label)).first


def hide_show(page, label):
    """Right-click the tree row, then Hide / Show: what the reporter did."""
    before = page.evaluate("window.app.version")
    row(page, label).click(button="right")
    page.click("#ctxmenu .cx-item:has-text('Hide / Show')")
    page.wait_for_function("v => window.app.version > v", arg=before)


def clear_selection(page):
    """Click away: the pointer leaves the tree (hovering a plane's row previews it too) and nothing is selected."""
    page.mouse.move(700, 4)
    page.evaluate("window.app.setSelection([])")


def expect_shown(page, expected):
    """The planes on screen settle to `expected` (a dict, or a subset of the planes); fails after 5 s if not."""
    try:
        page.wait_for_function("e => Object.entries(e).every(([n, v]) => T.shown()[n] === v)", arg=expected, timeout=5000)
    except sync_api.TimeoutError:
        pass
    shown = page.evaluate("T.shown()")
    assert {n: shown.get(n) for n in expected} == expected


def test_hiding_all_three_planes_hides_all_three(page):
    expect_shown(page, {"Front": True, "Top": True, "Right": True, "Plane1": True})
    for label in ("Front Plane", "Top Plane", "Right Plane"):
        row(page, label).click()  # (selected first, as a user picks the plane to hide)
        hide_show(page, label)
    assert page.evaluate("T.stored()") == {"Front": True, "Top": True, "Right": True, "Plane1": False}
    expect_shown(page, {"Front": False, "Top": False, "Right": False, "Plane1": True})


def test_tree_marks_hidden_planes(page):
    assert page.evaluate("T.marked()") == ["Front Plane", "Top Plane", "Right Plane"]


def test_clicking_a_hidden_plane_shows_it_only_while_selected(page):
    row(page, "Top Plane").click()
    expect_shown(page, {"Top": True})  # (shown while selected, as in SOLIDWORKS)
    row(page, "Right Plane").click()
    expect_shown(page, {"Front": False, "Top": False, "Right": True, "Plane1": True})
    clear_selection(page)
    expect_shown(page, {"Front": False, "Top": False, "Right": False, "Plane1": True})
    assert page.evaluate("T.stored()") == {"Front": True, "Top": True, "Right": True, "Plane1": False}


def test_show_again_then_hide_again(page):
    hide_show(page, "Top Plane")
    clear_selection(page)
    expect_shown(page, {"Top": True})
    assert "Top Plane" not in page.evaluate("T.marked()")
    row(page, "Front Plane").click()  # (picking another plane leaves Top as it is)
    clear_selection(page)
    expect_shown(page, {"Front": False, "Top": True, "Right": False, "Plane1": True})
    row(page, "Top Plane").click()
    hide_show(page, "Top Plane")
    expect_shown(page, {"Top": False})  # (hidden at once, though it was selected)


def test_plane_feature_hides_from_the_tree(page):
    row(page, "Plane1").click()
    hide_show(page, "Plane1")
    expect_shown(page, {"Plane1": False})
    assert "Plane1" in page.evaluate("T.marked()")
    row(page, "Plane1").click()
    expect_shown(page, {"Plane1": True})
    clear_selection(page)
    expect_shown(page, {"Plane1": False})


def test_hidden_state_survives_rebuild_and_document_switch(page):
    page.evaluate("""async () => {
        await T.run('rebuild'); await T.run('new_part', {name: 'Other'});
        await T.run('activate_document', {name: 'Planes'}); await window.app.refresh();
    }""")
    page.wait_for_function("window.app.model.name === 'Planes'")
    expect_shown(page, {"Front": False, "Top": False, "Right": False, "Plane1": False})
    assert page.evaluate("T.marked()") == ["Front Plane", "Top Plane", "Right Plane", "Plane1"]
