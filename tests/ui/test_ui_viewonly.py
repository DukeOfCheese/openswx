"""View-only mode in the browser: for each reason (viewer role, the server's read_only, a newer format in the cloud,
changes held from another account, a newer format local file, a file you cannot write) the banner over the part
says why in its exact words, the edit tools (CommandManager features and sketch tools, Edit and Insert menus, the
tree's edit actions, undo / redo / rebuild) are hidden or off, and viewing, measuring, section views, export and
Save a Copy still work. A normal file shows none of it.

The local files are real (made through the commands, then changed on disk); the cloud reasons come from a faked
/api/collab status (the live viewer case is in test_ui_collab.py). Needs Playwright with Chromium.
"""

import json
import os
import socket
import stat
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest

sync_api = pytest.importorskip("playwright.sync_api", reason="Playwright is not installed")

ROOT = Path(__file__).resolve().parent.parent.parent
TOKEN = "ui-viewonly-token-0123456789abcdefghijklmnopqrstuv"
PAGE_KEY = os.environ["OPENSWX_PAGE_KEY"]  # (set in conftest)
VIEWER = "You can view this part. Ask a project owner for edit access."
NEWER = "Made with a newer openswx: update to edit."
HELD = "Changes held from another account: Sync issues"
READ_ONLY = "This file is read only on this computer: save a copy to edit it."

HELPERS = """
window.T = {
  run: (n, a) => window.app.api('/api/command', {name: n, args: a || {}}),
  open: () => !document.querySelector('#modal').classList.contains('hidden'),
  title: () => document.querySelector('#modal-box .mb-title').innerText,
  close: () => document.querySelector('#modal').classList.add('hidden'),
  ok: () => document.querySelector('#modal-box .mb-foot .primary').click(),
  tabs: () => [...document.querySelectorAll('#cm-tabs .cm-tab')].map((b) => b.textContent),
  tools: () => [...document.querySelectorAll('#cm-buttons button')].map((b) => b.title),
  menus: () => [...document.querySelectorAll('#menubar .menu-root')].filter((r) => !r.classList.contains('hidden'))
    .map((r) => r.dataset.menu),
  qa: (k) => document.querySelector(`.qa[data-k="${k}"]`).disabled,
  banner: () => { const b = document.querySelector('#viewonly'); return b.classList.contains('hidden') ? null : b.innerText.trim(); },
};
"""


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = dict(os.environ, OPENSWX_HOME=str(tmp_path_factory.mktemp("home")), OPENSWX_TEST_TRASH=str(tmp_path_factory.mktemp("trash")),
               OPENSWX_TOKEN=TOKEN, OPENSWX_AUTOSAVE="off", OPENSWX_LOG="off", OPENSWX_PLUGINS="off",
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
def page(server):
    with sync_api.sync_playwright() as p:
        try:
            browser = p.chromium.launch()
        except Exception as exc:  # noqa: BLE001 - no browser binary on this machine
            pytest.skip(f"no browser to drive: {exc}")
        page = browser.new_context(viewport={"width": 1280, "height": 800}).new_page()
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(f"{server}/?token={TOKEN}&page={PAGE_KEY}")
        page.wait_for_function("window.app && window.app.version >= 0")
        page.evaluate(HELPERS)
        yield page
        assert errors == [], errors
        browser.close()


@pytest.fixture(scope="module")
def files(page, tmp_path_factory):
    """A saved block part, and two copies of it: one of a newer format, one this user cannot write."""
    d = tmp_path_factory.mktemp("parts")
    plain = d / "Block.oswprt"
    page.evaluate("""async (path) => {
        await T.run('new_part');
        const sk = (await T.run('create_sketch', {plane: 'Top'})).result.sketch;
        await T.run('sketch_rectangle', {sketch: sk, corner1: [0, 0], corner2: [40, 20]});
        await T.run('extrude', {sketch: sk, depth: 6});
        await T.run('save_part', {path});
        await T.run('close_document');
    }""", str(plain))
    data = json.loads(plain.read_text())
    newer = d / "Newer.oswprt"
    newer.write_text(json.dumps({**data, "version": data["version"] + 1}))
    locked = d / "Locked.oswprt"
    locked.write_text(json.dumps(data))
    os.chmod(locked, stat.S_IREAD)
    yield {"plain": plain, "newer": newer, "locked": locked, "dir": d}
    os.chmod(locked, stat.S_IREAD | stat.S_IWRITE)


def open_file(page, path: Path) -> None:
    page.evaluate("async (p) => { await window.app.openPath(p); }", str(path))
    page.wait_for_function("(p) => window.app.model?.path === p", arg=str(path))


def assert_edit_tools_gone(page):
    assert page.evaluate("T.tabs()") == ["View"]
    assert page.evaluate("T.tools()") == ["Measure", "Mass Properties", "Section View", "Save a Copy"]
    menus = page.evaluate("T.menus()")
    assert "Edit" not in menus and "Insert" not in menus and "File" in menus and "View" in menus
    assert page.evaluate("T.qa('undo') && T.qa('redo') && T.qa('rebuild')")
    # the tree: right-click a feature offers only what looks
    page.click("#tree .t-row[data-feature='Boss-Extrude1']", button="right")
    items = page.eval_on_selector_all("#ctxmenu .cx-item", "(r) => r.map((x) => x.innerText.trim())")
    assert items and all(i in ("Parent/Child...", "Rollback", "Roll to Previous", "Roll to End") for i in items), items
    page.keyboard.press("Escape")
    page.evaluate("document.querySelector('#ctxmenu').classList.add('hidden')")
    # an edit started another way (a key, a double-click) says why and opens nothing
    page.evaluate("document.querySelectorAll('#toasts .toast').forEach((t) => t.remove())")
    page.evaluate("window.app.feature('fillet'); window.app.editFeature('Boss-Extrude1'); window.app.sketchCommand()")
    assert not page.evaluate("window.app.pm.active || window.app.sk.active || !!window.app.awaitPlane")


def assert_looking_works(page, tmp: Path):
    page.click("#cm-buttons button[title='Measure']")
    page.wait_for_selector("#measure-panel")
    page.click("#measure-panel .mp-x")
    page.click("#cm-buttons button[title='Section View']")
    page.wait_for_function("T.open() && document.querySelector('#sva').innerText.includes('Section area')")
    page.evaluate("T.close(); window.app.vp.setSection(null)")
    page.click("#cm-buttons button[title='Mass Properties']")
    page.wait_for_function("T.open() && T.title().startsWith('Mass Properties')")
    page.evaluate("T.close()")
    out = tmp / f"export-{time.monotonic_ns()}.stl"
    assert page.evaluate("async (p) => (await T.run('export_file', {path: p, format: 'stl'})).ok", str(out))
    assert out.stat().st_size > 0


def test_a_normal_file_shows_no_banner_and_every_tool(page, files):
    open_file(page, files["plain"])
    assert page.evaluate("T.banner()") is None
    assert "Features" in page.evaluate("T.tabs()") and "Sketch" in page.evaluate("T.tabs()")
    assert {"Edit", "Insert"} <= set(page.evaluate("T.menus()"))
    assert not page.evaluate("T.qa('rebuild')")


def test_a_newer_format_file_is_view_only_and_saves_a_copy(page, files):
    before = files["newer"].read_bytes()
    open_file(page, files["newer"])
    page.wait_for_function("(w) => T.banner() === w", arg=NEWER)
    assert page.get_attribute("#viewonly", "data-reason") == "newer_format"
    assert_edit_tools_gone(page)
    assert_looking_works(page, files["dir"])
    # an edit sent anyway (an agent's, say) is refused with the same words, and nothing changes
    r = page.evaluate("async () => T.run('edit_feature', {name: 'Boss-Extrude1', params: {depth: 9}})")
    assert not r["ok"] and NEWER in r["error"]
    # Save a Copy: Ctrl+S's Save opens it, next to the file; the file itself is never written
    page.evaluate("window.app.save()")
    page.wait_for_function("T.open() && T.title() === 'Save a Copy'")
    copy = page.input_value("#savepath")
    assert copy.endswith("Newer copy.oswprt")
    page.evaluate("T.ok()")
    page.wait_for_function("(p) => !T.open()", arg=copy)
    assert Path(copy).exists() and files["newer"].read_bytes() == before
    assert page.evaluate("T.banner()") == NEWER  # (still this file, still view only)


def test_a_file_you_cannot_write_is_view_only(page, files):
    open_file(page, files["locked"])
    page.wait_for_function("(w) => T.banner() === w", arg=READ_ONLY)
    assert page.get_attribute("#viewonly", "data-reason") == "read_only_file"
    assert_edit_tools_gone(page)
    assert_looking_works(page, files["dir"])
    page.evaluate("document.querySelectorAll('#toasts .toast').forEach((t) => t.remove())")
    page.evaluate("window.app.run('delete_feature', {name: 'Boss-Extrude1'}).catch(() => {})")
    page.wait_for_function("(w) => document.querySelector('#toasts').innerText.includes(w)", arg=READ_ONLY)
    assert "Boss-Extrude1" in page.evaluate("window.app.model.features.map((f) => f.name)")


def test_switching_to_an_editable_document_brings_the_tools_back(page, files):
    open_file(page, files["plain"])
    page.wait_for_function("T.banner() === null")
    assert "Features" in page.evaluate("T.tabs()")
    assert {"Edit", "Insert"} <= set(page.evaluate("T.menus()"))


_REVISION = [9100]


def _cloud(name, view_only, sync_state="View only", read_only=True, reason=None):
    _REVISION[0] += 1  # (each status a new revision: the page applies only what is newer)
    return {"revision": _REVISION[0], "documents": [{
        "document": name, "document_id": "d1", "cloud_name": name, "state": "online", "connected": True, "online": True,
        "pending": 0, "held": 0, "role": "viewer" if (view_only or {}).get("reason") == "viewer" else "editor",
        "read_only": read_only, "read_only_reason": reason, "view_only": view_only, "sync_state": sync_state,
        "sync_issues": 1 if sync_state == "Sync issue" else 0, "can_undo": False, "can_redo": False,
        "you": {"client_id": "c-me", "name": "Ada", "colour": "#2f6fd6"},
        "peers": [{"client_id": "c-me", "name": "Ada", "colour": "#2f6fd6", "you": True}],
        "locks": {}, "broken": {}, "conflicts": [], "notices": [], "recent": [], "versions": []}]}


@pytest.mark.parametrize("view_only,sync_state,reason,banner", [
    ({"reason": "viewer", "message": VIEWER}, "View only", "you have view access to this project", VIEWER),
    ({"reason": "read_only", "message": "View only: this file uses openswx file format 1 and this app uses 2; it is "
                                        "moved to format 2 before this app edits it."}, "View only",
     "this file uses openswx file format 1 and this app uses 2; it is moved to format 2 before this app edits it",
     "View only: this file uses openswx file format 1 and this app uses 2; it is moved to format 2 before this app "
     "edits it."),
    ({"reason": "newer_format", "message": NEWER}, "View only",
     "this file uses openswx file format 9 and this app uses 2; update openswx to edit it", NEWER),
    ({"reason": "held", "message": HELD}, "Sync issue", None, HELD),
], ids=["viewer", "server-read-only", "newer-format-cloud", "held"])
def test_each_cloud_reason_shows_its_banner_and_hides_the_edit_tools(page, files, view_only, sync_state, reason, banner):
    open_file(page, files["plain"])
    name = page.evaluate("window.app.model.name")
    current = {"v": _cloud(name, view_only, sync_state, reason=reason)}
    page.route("**/api/collab", lambda route: route.fulfill(json=current["v"]))
    try:
        page.evaluate("window.app.model.cloud_document_id = 'd1'; window.app.refreshCollab()")
        page.wait_for_function("(w) => T.banner() === w", arg=banner)
        assert page.get_attribute("#viewonly", "data-reason") == view_only["reason"]
        assert_edit_tools_gone(page)
        if sync_state == "View only":  # (the status bar: "View only (with the reason)")
            title = page.get_attribute("#sb-sync", "title")
            assert view_only["message"] in title and page.inner_text("#sb-sync") == "View only"
            assert view_only["message"] in page.get_attribute("#sb-sync", "aria-label")
        if view_only["reason"] == "held":  # ("Sync issues" opens the list)
            page.click("#viewonly .vo-link")
            page.wait_for_selector("#home:not(.hidden)")
            page.keyboard.press("Escape")
            page.wait_for_selector("#home.hidden", state="attached")
        current["v"] = _cloud(name, None, "Up to date", read_only=False)
        page.evaluate("window.app.refreshCollab()")
        page.wait_for_function("T.banner() === null")
        assert "Features" in page.evaluate("T.tabs()")
    finally:
        page.unroute("**/api/collab")
        page.evaluate("delete window.app.model.cloud_document_id; window.app.refreshCollab()")


def test_a_cloud_part_updated_to_this_format_says_so_in_the_banner(page, files):
    """The spec: openswx updates an older cloud part's format without asking, and the banner says it was updated
    (where it said the part could only be viewed), not a toast that goes by."""
    open_file(page, files["plain"])
    name = page.evaluate("window.app.model.name")
    old = {"reason": "read_only", "message": "View only: this file uses openswx file format 1 and this app uses 2; "
                                             "it is moved to format 2 before this app edits it."}
    current = {"v": _cloud(name, old, "View only", reason="format")}
    page.route("**/api/collab", lambda route: route.fulfill(json=current["v"]))
    text = "This part was updated to the part format of this openswx (format 2) and you can edit it"
    try:
        page.evaluate("window.app.model.cloud_document_id = 'd1'; window.app.refreshCollab()")
        page.wait_for_function("(w) => T.banner() === w", arg=old["message"])
        page.evaluate("document.querySelectorAll('#toasts .toast').forEach((t) => t.remove())")
        current["v"] = _cloud(name, None, "Up to date", read_only=False)
        current["v"]["documents"][0]["notices"] = [{"id": 1, "kind": "upgraded", "text": text, "time": time.time() + 5}]
        page.evaluate("window.app.refreshCollab()")
        page.wait_for_function("(w) => T.banner() === w", arg=text)
        assert page.get_attribute("#viewonly", "data-reason") == "upgraded"
        assert "Features" in page.evaluate("T.tabs()")  # (editable: the tools are back)
        assert page.evaluate("document.querySelectorAll('#toasts .cl-notice').length") == 0
        page.click("#viewonly .vo-x")
        page.wait_for_function("T.banner() === null")
        current["v"] = _cloud(name, None, "Up to date", read_only=False)
        current["v"]["documents"][0]["notices"] = [{"id": 1, "kind": "upgraded", "text": text, "time": time.time()}]
        page.evaluate("window.app.refreshCollab()")
        page.wait_for_timeout(300)
        assert page.evaluate("T.banner()") is None  # (said once)
    finally:
        page.unroute("**/api/collab")
        page.evaluate("delete window.app.model.cloud_document_id; window.app.refreshCollab()")
