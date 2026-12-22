"""Dialogs can be dragged by their title bar, in a real browser (issue #50: the Section View dialog covered the
part being sectioned). The dialog stays inside the window, a drag never starts from its inputs, it reopens where
it was left, and a double-click on the title puts it back in the middle. Needs Playwright, like test_ui_smoke.py."""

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
TOKEN = "ui-dialogs-token-0123456789abcdefghijklmnopqrstuv"
W, H = 1400, 800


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
        page = browser.new_page(viewport={"width": W, "height": H})
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(f"{server}/?token={TOKEN}")
        page.wait_for_function("window.app && window.app.version >= 0")
        page.evaluate("""async () => {
            const run = (n, a) => window.app.api('/api/command', {name: n, args: a || {}});
            await run('new_part', {name: 'Block'});
            const sk = (await run('create_sketch', {plane: 'Top'})).result.sketch;
            await run('sketch_rectangle', {sketch: sk, corner1: [0, 0], corner2: [40, 20]});
            await run('extrude', {sketch: sk, depth: 10});
            await window.app.refresh(); window.app.homeHide();
        }""")
        yield page
        assert not errors, errors
        browser.close()


def box(page):
    return page.locator("#modal-box").bounding_box()


def open_section(page):
    page.evaluate("window.app.sectionDialog()")
    page.wait_for_selector("#modal:not(.hidden) #svp")
    page.wait_for_function("document.querySelector('#sva').textContent.includes('Section area')")


def drag(page, x, y, dx, dy):
    page.mouse.move(x, y)
    page.mouse.down()
    page.mouse.move(x + dx / 2, y + dy / 2, steps=4)
    page.mouse.move(x + dx, y + dy, steps=4)
    page.mouse.up()


def test_section_view_dialog_drags_by_its_title(page):
    open_section(page)
    start = box(page)
    # it opens in the middle of the window, as before
    assert abs(start["x"] + start["width"] / 2 - W / 2) < 2 and abs(start["y"] + start["height"] / 2 - H / 2) < 2
    title = page.locator("#modal-box .mb-title").bounding_box()
    drag(page, title["x"] + 60, title["y"] + title["height"] / 2, -300, 150)
    moved = box(page)
    assert moved["x"] == pytest.approx(start["x"] - 300, abs=1)
    assert moved["y"] == pytest.approx(start["y"] + 150, abs=1)
    assert moved["width"] == pytest.approx(start["width"], abs=1)
    # the dialog still works after the drag: the offset slider changes the section
    page.locator("#svo").fill("5")
    page.wait_for_function("document.querySelector('#sva').textContent.includes('Section area')")


def test_dialog_stays_inside_the_window(page):
    title = page.locator("#modal-box .mb-title").bounding_box()
    drag(page, title["x"] + 60, title["y"] + title["height"] / 2, -5000, -5000)
    b = box(page)
    assert 0 <= b["x"] <= 8 and 0 <= b["y"] <= 8
    title = page.locator("#modal-box .mb-title").bounding_box()
    drag(page, title["x"] + 60, title["y"] + title["height"] / 2, 5000, 5000)
    b = box(page)
    assert W - 8 <= b["x"] + b["width"] <= W and H - 8 <= b["y"] + b["height"] <= H


def test_drag_does_not_start_from_inputs(page):
    before = box(page)
    sel = page.locator("#svo").bounding_box()  # the slider in the body
    page.mouse.move(sel["x"] + 4, sel["y"] + sel["height"] / 2)
    page.mouse.down()
    page.mouse.move(sel["x"] - 200, sel["y"] - 200, steps=5)
    page.mouse.up()
    after = box(page)
    assert after["x"] == pytest.approx(before["x"], abs=1) and after["y"] == pytest.approx(before["y"], abs=1)


def test_dialog_reopens_where_it_was_left_and_double_click_recentres(page):
    title = page.locator("#modal-box .mb-title").bounding_box()
    drag(page, title["x"] + 60, title["y"] + title["height"] / 2, -200, -100)
    left = box(page)
    page.locator("#modal-box .mb-foot .btn", has_text="Cancel").click()
    assert page.locator("#modal").is_hidden()
    open_section(page)
    again = box(page)
    assert again["x"] == pytest.approx(left["x"], abs=1) and again["y"] == pytest.approx(left["y"], abs=1)
    page.locator("#modal-box .mb-title").dblclick(position={"x": 60, "y": 10})
    centred = box(page)
    assert abs(centred["x"] + centred["width"] / 2 - W / 2) < 2 and abs(centred["y"] + centred["height"] / 2 - H / 2) < 2
    page.locator("#modal-box .mb-foot .btn", has_text="Cancel").click()


def test_recovery_closes_while_busy_and_keeps_unchecked_copies_on_failure(page, server):
    # Hold a restore request open so a slow disk or a large document is not needed.
    calls, pending = [], []
    copies = [{"id": name, "name": name, "kind": "part", "saved": 1} for name in ("Spare", "Plate")]

    def command(route):
        data = route.request.post_data_json
        if data["name"] == "list_recovered":
            route.fulfill(json={"ok": True, "result": {"recovered": copies}})
        elif data["name"] == "recover_document":
            calls.append(data["args"]["id"])
            pending.append(route)
        elif data["name"] == "discard_recovered":
            calls.append(data["args"]["id"])
            route.fulfill(json={"ok": True})
        else:
            route.continue_()

    tab = page.context.browser.new_page()
    try:
        tab.route("**/api/command", command)
        tab.goto(f"{server}/?token={TOKEN}")
        dialog = tab.locator("#modal")
        dialog.locator(".rcv").first.uncheck()
        dialog.get_by_role("button", name="OK").click()
        dialog.wait_for(state="hidden", timeout=3000)
        tab.get_by_text("Recovering Plate", exact=False).wait_for(timeout=3000)
        assert calls == ["Plate"]
        pending.pop().fulfill(json={"ok": False, "error": "Damaged copy"})
        tab.locator("#toasts .err", has_text="Damaged copy").wait_for()
        tab.wait_for_function("app.version >= 0")
        assert calls == ["Plate"]

        tab.reload()
        dialog.locator(".rcv").first.press("Escape")
        tab.wait_for_function("app.version >= 0")
        assert dialog.is_hidden() and calls == ["Plate"]
    finally:
        tab.close()
