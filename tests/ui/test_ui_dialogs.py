"""Dialogs can be dragged by their title bar, in a real browser (issue #50: the Section View dialog covered the
part being sectioned). The dialog stays inside the window, a drag never starts from its inputs, it reopens where
it was left, and a double-click on the title puts it back in the middle. Needs Playwright, like test_ui_smoke.py."""

import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from urllib.parse import quote

import pytest

sync_api = pytest.importorskip("playwright.sync_api", reason="Playwright is not installed")

ROOT = Path(__file__).resolve().parent.parent.parent
TOKEN = "ui-dialogs-token-0123456789abcdefghijklmnopqrstuv"
PAGE_KEY = os.environ["OPENSWX_PAGE_KEY"]  # (set in conftest)
W, H = 1400, 800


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
        page = browser.new_page(viewport={"width": W, "height": H})
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(f"{server}/?token={TOKEN}&page={PAGE_KEY}")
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


def test_recovery_shows_what_did_not_come_back(page):
    page.route("**/api/command", lambda route: route.fulfill(json={"ok": True, "result": {"warning": "Gear <b> was not found"}})
               if route.request.post_data_json["name"] == "recover_document" else route.continue_())
    page.evaluate("app.applyRecovery([{id: 'x', name: 'Kit'}], new Map([['x', true]]))")
    page.locator("#toasts .toast.warn", has_text="Gear <b> was not found").wait_for()
    page.unroute("**/api/command")


def test_one_document_that_cannot_be_recovered_does_not_stop_the_others(page):
    calls = []

    def command(route):
        data = route.request.post_data_json
        if data["name"] not in ("recover_document", "discard_recovered"):
            return route.continue_()
        calls.append((data["name"], data["args"]["id"]))
        route.fulfill(json={"ok": False, "error": "Damaged copy one"} if data["args"]["id"] == "a" else {"ok": True, "result": {}})
    page.route("**/api/command", command)
    page.evaluate("app.applyRecovery([{id: 'a', name: 'One'}, {id: 'b', name: 'Two'}, {id: 'c', name: 'Spare'}], "
                  "new Map([['a', true], ['b', true], ['c', false]]))")
    page.locator("#toasts .toast.err", has_text="Damaged copy one").wait_for()
    page.unroute("**/api/command")
    assert calls == [("recover_document", "a"), ("recover_document", "b")]


@pytest.mark.parametrize("how", ["open", "insert", "upload"])
def test_a_part_read_without_some_of_its_files_says_so(page, how):
    said = f"main.stp ({how}) was opened without <b>one</b>"  # (its own text: the page is shared, and a message stays a while)
    page.route("**/api/upload", lambda route: route.fulfill(json={"ok": True, "result": {"warning": said}}))
    page.route("**/api/command", lambda route: route.fulfill(json={"ok": True, "result": {"warning": said}})
               if route.request.post_data_json["name"] in ("open_part", "insert_part") else
               route.fulfill(json={"ok": True, "result": {"id": "j1"}}) if route.request.post_data_json["name"] == "start_job" else
               route.fulfill(json={"ok": True, "result": {"id": "j1", "state": "done", "result": {"warning": said}}})
               if route.request.post_data_json["name"] == "job_status" else route.continue_())
    if how == "open":
        page.evaluate("() => { app.openPath('main.stp'); }")
    elif how == "insert":
        page.evaluate("() => { app.run('insert_part', {path: 'main.stp'}, {quiet: true}); }")
    else:
        page.evaluate("app.fileMode = 'import'")
        page.locator("#fileinput").set_input_files({"name": "main.stp", "mimeType": "", "buffer": b"x"})
    page.locator("#toasts .toast.warn", has_text=said).first.wait_for()
    page.unroute("**/api/command")
    page.unroute("**/api/upload")


def test_a_picked_file_is_sent_as_it_is_and_opens(page, tmp_path):
    file = tmp_path / "Rond \u00e9t\u00e9 100%.oswprt"
    file.write_text(json.dumps({**page.evaluate("fetch('/api/download?format=oswprt').then((r) => r.json())"),
                                "name": "Sent"}), encoding="utf-8")
    page.evaluate("app.fileMode = 'open'")
    with page.expect_request(lambda r: r.url.endswith("/api/upload")) as sent:
        page.locator("#fileinput").set_input_files(str(file))
    headers = sent.value.all_headers()
    assert headers["content-type"] == "application/octet-stream" and headers["x-openswx-mode"] == "stage"
    assert headers["x-openswx-filename"] == quote(file.name, safe="!'()*") and int(headers["content-length"]) == file.stat().st_size
    page.wait_for_function("app.model.name.startsWith('Rond') && !app.refreshing && !app.opening?.size")


def command(page, name, args=None, document=None):
    r = page.evaluate("([name, args, document]) => app.api('/api/command', {name, args, document})", [name, args or {}, document])
    assert r["ok"], r
    return r["result"]


def test_an_import_goes_to_the_part_it_was_picked_for(page, tmp_path):
    step = tmp_path / "box.step"
    command(page, "new_part", {"name": "Source"})
    sk = command(page, "create_sketch", {"plane": "Top"})["sketch"]
    command(page, "sketch_rectangle", {"sketch": sk, "corner1": [0, 0], "corner2": [30, 20]})
    command(page, "extrude", {"sketch": sk, "depth": 5})
    command(page, "export_file", {"path": str(step), "format": "step"})
    command(page, "new_part", {"name": "Target"})
    page.evaluate("app.refresh()")
    target = page.evaluate("app.docId()")
    with page.expect_file_chooser() as chooser:
        page.evaluate("() => { app.openFile('import'); }")
    command(page, "new_part", {"name": "Other"})  # (the box stays open: meanwhile an agent makes another one active)
    page.evaluate("app.refresh()")
    assert page.evaluate("app.docId()") != target
    with page.expect_response("**/api/upload") as answer:
        chooser.value.set_files(str(step))
    assert answer.value.request.all_headers().get("x-openswx-document") == target
    assert answer.value.status == 200
    assert command(page, "get_mass_properties", document=target)["volume"] == pytest.approx(30 * 20 * 5, rel=1e-6)


@pytest.mark.parametrize("how", ["deleted", "changed"])
def test_a_file_that_is_gone_or_changed_since_it_was_picked_is_said(page, tmp_path, how):
    file = tmp_path / f"{how}.step"
    file.write_bytes(b"x" * 100_000)
    # holds the upload back until the file has been taken away
    page.evaluate("""() => { const real = window.fetch; window.release = null; window.fetch = async (url, options) => {
        if (url === '/api/upload') { window.fetch = real; await new Promise((r) => { window.release = r; }); }
        return real(url, options); }; }""")
    page.evaluate("app.fileMode = 'open'")
    page.locator("#fileinput").set_input_files(str(file))
    page.wait_for_function("!!window.release")
    if how == "deleted":
        file.unlink()
    else:
        was = file.stat().st_mtime
        file.write_bytes(b"y" * 100_001)
        os.utime(file, (was + 60, was + 60))
    page.evaluate("window.release()")
    page.locator("#toasts .toast.err", has_text=f"{how}.step").filter(has_text="Pick it again").wait_for()


def test_no_answer_for_a_file_that_is_still_there_is_said_as_before(page, tmp_path):
    file = tmp_path / "there.step"
    file.write_bytes(b"x" * 100)
    page.route("**/api/upload", lambda route: route.abort())
    page.evaluate("app.fileMode = 'open'")
    page.locator("#fileinput").set_input_files(str(file))
    page.locator("#toasts .toast.err", has_text="openswx is not answering").first.wait_for()
    page.unroute("**/api/upload")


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
        tab.goto(f"{server}/?token={TOKEN}&page={PAGE_KEY}")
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


# ------------------------------------------------------------------------------- values from a document are text

NOT_A_NUMBER = '7"><i class="from-doc">x</i>'


def _made_elements(page, show: str) -> int:
    """How many elements a dialog, panel or message made out of a document's values: `show` opens it."""
    page.evaluate("""async (show) => {
        document.querySelectorAll('.toast').forEach((t) => t.remove());
        await new Function('app', 'x', `return (async () => { ${show} })()`)(window.app, %s);
    }""" % json.dumps(NOT_A_NUMBER), show)
    page.wait_for_timeout(100)
    return page.evaluate("document.querySelectorAll('.from-doc').length")


@pytest.mark.parametrize("show", [
    "const was = app.run; app.run = async () => ({result: {}}); app.model.material = {name: 'Theirs', density: x, poisson: x};"
    " try { await app.materialDialog(); } finally { app.run = was; }",
    "app.selection = []; app.model.appearance = {part: x}; app.appearanceDialog();",
    "app.model.render = {exposure: x, background: x}; app.renderDialog();",
    "app.editMateValue({name: 'Distance1', type: 'distance', value: x});",
    "app.model.mates = [{name: 'Distance1', type: 'distance', value: x}]; app.motionDialog();",
    "app.editSketchPlane(x);",
    "const was = app.evalCall; app.evalCall = async () => ({requirements: [{name: 'r', quantity: x, op: x, value: x, current: x}]});"
    " try { await app.requirementsDialog(); } finally { app.evalCall = was; }",
    "const was = app.sk; app.sk = {active: true, name: 's', pts: () => ({}), detail: {sketch: {entities: {},"
    " relations: [{id: 'R1', type: x, refs: ['Line1']}]}}}; try { app.deleteRelationsPM(); } finally { app.sk = was; }"
    " if (!document.querySelector('#pm .pm-list .pm-sel-item')) throw new Error('no relation shown');",
    "const was = app.sk, sel = app.selection; app.sk = {active: true, name: 's', pts: () => ({}), detail: {sketch: {entities:"
    " {Line1: {type: x}}, relations: []}}}; app.selection = [{kind: 'sketch', id: 'Line1'}];"
    " try { app.renderSketchPM(); } finally { app.sk = was; app.selection = sel; }"
    " if (!document.querySelector('#pm .pm-sel-item')) throw new Error('nothing shown');",
], ids=["material", "appearance", "render", "mate", "motion", "sketch plane", "requirements", "relations", "sketch selection"])
def test_a_document_s_values_are_shown_as_text(page, show):
    try:
        assert _made_elements(page, show) == 0
    finally:
        page.evaluate("async () => { document.querySelector('#modal').classList.add('hidden'); app.closePM?.(); await app.refresh(); }")


def test_the_material_dialog_still_shows_its_numbers(page):
    page.evaluate("""async () => { await app.run('set_material', {name: '6061-T6 (SS)'}); await app.materialDialog(); }""")
    assert page.input_value("#mp_density") == "2700" and page.input_value("#matname") == "6061-T6 (SS)"
    page.evaluate("document.querySelector('#modal').classList.add('hidden')")
