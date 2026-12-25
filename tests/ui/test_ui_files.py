"""Home's file browser in a real browser (web/js/files.js): one tree with Recent, the Local folders, the Cloud and
Sync issues; breadcrumbs, open, rename (F2), delete (Del), New Folder, Show in Explorer/Finder, the sync state
column, the offline banner, the Sync issues list, and Preferences' extra Local folders. Then, against a real
openswx-collab server: folders in a project, dragging a local part onto a cloud folder (Move to Cloud), the
assembly prompt, dragging a cloud part out (Copy to this computer), a folder move's progress and deleting a
cloud folder.

Needs Playwright with Chromium, like test_ui_smoke.py. The Cloud steps also need the collab extra and the Rust
server program (tests/collab_server.py), and are skipped without them. Tests in each part run in order and share
the server and page.
"""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

sync_api = pytest.importorskip("playwright.sync_api", reason="Playwright is not installed")

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "tests"))
from collab_server import SERVER_BIN, SKIP_REASON, Server, free_port, remove_tree, wait_http  # noqa: E402

TOKEN = "ui-files-token-0123456789abcdefghijklmnopqrstuvw"
PAGE_KEY = os.environ["OPENSWX_PAGE_KEY"]  # (set in conftest)
PASSWORD = "correct horse"

HELPERS = """
window.T = {
  run: (n, a) => window.app._realApi('/api/command', {name: n, args: a || {}}),
  open: () => !document.querySelector('#modal').classList.contains('hidden'),
  text: () => document.querySelector('#modal-box').innerText,
  ok: () => document.querySelector('#modal-box .mb-foot .primary').click(),
  rows: () => [...document.querySelectorAll('#home .fb-row .fb-name')].map((e) => e.textContent.trim()),
  nodes: () => [...document.querySelectorAll('#home .fb-tree .fb-node > .fb-label')].map((e) => e.textContent.trim()),
  crumbs: () => [...document.querySelectorAll('#home .fb-crumb')].map((e) => e.textContent.trim()),
  calls: [],
  // answer some commands with canned results (and remember every call to them): {name: (args) => result}
  fake: (table) => {
    const app = window.app;
    app.api = async (url, body) => {
      const f = body && table[body.name];
      if (!f) return app._realApi(url, body);
      T.calls.push({name: body.name, args: body.args});
      const r = f(body.args || {});
      return r && r.__error ? {ok: false, error: r.__error} : {ok: true, result: r};
    };
  },
  real: () => { window.app.api = window.app._realApi; T.calls = []; },
};
"""
SHOWN = "!document.querySelector('#home').classList.contains('hidden')"
HIDDEN = "document.querySelector('#home').classList.contains('hidden')"


def start_openswx(home: Path, docs: Path, trash: Path, extra_env: dict | None = None):
    """openswx in its own process; what it sends to the recycle bin goes into `trash` (OPENSWX_TEST_TRASH, tests
    only), never the test machine's."""
    port = free_port()
    env = dict(os.environ, OPENSWX_HOME=str(home), OPENSWX_DOCUMENTS=str(docs), OPENSWX_TEST_TRASH=str(trash),
               OPENSWX_TOKEN=TOKEN,
               OPENSWX_AUTOSAVE="off", OPENSWX_LOG="off", OPENSWX_PLUGINS="off", OPENSWX_SHOW_HOME="1",
               OPENSWX_UI_EVAL="1", PYTHONPATH=os.pathsep.join([str(ROOT), os.environ.get("PYTHONPATH", "")]),
               **(extra_env or {}))
    proc = subprocess.Popen([sys.executable, "-m", "openswx", "serve", "--port", str(port)], cwd=ROOT, env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return f"http://127.0.0.1:{port}", proc


def load(page, url):
    page.goto(url)
    page.wait_for_function("window.app && window.app.version >= 0 && window.app.cl")
    page.evaluate("window.app._realApi = window.app._realApi || window.app.api")
    page.evaluate(HELPERS)


def make_part(page, path: Path, name: str) -> None:
    """A real part (a block) saved at path, then closed; Home is shown again where it was (a new part hides it)."""
    page.evaluate("""async ([path, name]) => {
        await T.run('new_part', {name});
        const sk = (await T.run('create_sketch', {plane: 'Top'})).result.sketch;
        await T.run('sketch_rectangle', {sketch: sk, corner1: [0, 0], corner2: [20, 10]});
        await T.run('extrude', {sketch: sk, depth: 5});
        await T.run('save_part', {path});
        await T.run('close_document', {name});
        await window.app.refresh();
    }""", [str(path), name])
    page.evaluate("window.app.homeShow()")
    page.wait_for_function(SHOWN)


def node(id_: str) -> str:
    return f"#home .fb-node[data-id='{id_}'] > .fb-label"


def row(name: str) -> str:
    return f"#home .fb-row:has(.fb-name:text-is('{name}'))"


@pytest.fixture(scope="module")
def browser():
    """One Playwright for the module (a second sync_playwright cannot start while the first runs).

    OPENSWX_UI_BROWSER picks the engine: chromium (the default), webkit or firefox; an unknown name fails here.
    """
    name = os.environ.get("OPENSWX_UI_BROWSER", "chromium")
    with sync_api.sync_playwright() as p:
        if name not in ("chromium", "webkit", "firefox"):
            pytest.fail(f"OPENSWX_UI_BROWSER={name!r} is not a browser (chromium, webkit or firefox)")
        try:
            b = getattr(p, name).launch()
        except Exception as exc:  # noqa: BLE001 - no browser binary on this machine
            if os.environ.get("CI"):  # (a CI run that tests nothing must not pass)
                pytest.fail(f"no {name} to drive: {exc}")
            pytest.skip(f"no {name} to drive: {exc}")
        yield b
        b.close()


def new_page(browser):
    page = browser.new_context(viewport={"width": 1280, "height": 800}).new_page()
    page.errors = []
    page.on("pageerror", lambda e: page.errors.append(str(e)))
    return page


# ============================================================================ Local, signed out: no server needed
@pytest.fixture(scope="module")
def local(tmp_path_factory, browser):
    home, docs = tmp_path_factory.mktemp("home"), tmp_path_factory.mktemp("docs")
    extra, trash = tmp_path_factory.mktemp("extra"), tmp_path_factory.mktemp("trash")
    base, proc = start_openswx(home, docs, trash)
    try:
        wait_http(base + "/api/health", proc, "openswx", tries=480)
        page = new_page(browser)
        load(page, f"{base}/?token={TOKEN}&page={PAGE_KEY}")
        yield {"page": page, "docs": docs, "extra": extra, "base": base, "trash": trash}
        page.context.close()
    finally:
        proc.kill()
        proc.wait(10)


def test_the_tree_has_recent_the_documents_folder_the_cloud_sign_in_and_sync_issues(local):
    page, docs = local["page"], local["docs"]
    (docs / "Brackets").mkdir()
    make_part(page, docs / "Base plate.oswprt", "Base plate")
    make_part(page, docs / "Brackets" / "Lid.oswprt", "Lid")
    (docs / "notes.txt").write_text("not an openswx file", encoding="utf-8")
    load(page, local["base"] + "/")
    page.wait_for_function(SHOWN)
    page.wait_for_selector(node("@issues"))
    assert page.evaluate("T.nodes()") == ["Recent", docs.name, "Cloud", "Sync issues0"]
    assert page.inner_text("#home .fb-node[data-id='@issues'] .fb-count") == "0"
    # Recent, with New Part / New Assembly / Open and the tutorials, is where Home starts
    assert page.evaluate("[...document.querySelectorAll('#home .hm-action b')].map(e => e.textContent)") == \
        ["New Part", "New Assembly", "Open…"]
    assert page.evaluate("document.querySelectorAll('#home .hm-tut').length") > 0
    # signed out, the Cloud is a sign-in prompt
    page.click(node("cloud|"))
    page.wait_for_selector("#home #cl-srv")
    assert page.evaluate("T.crumbs()") == ["Cloud"]


def test_a_local_folder_lists_folders_first_with_breadcrumbs(local):
    page, docs = local["page"], local["docs"]
    page.click(node("local|"))
    page.wait_for_function("T.rows().length === 2")
    assert page.evaluate("T.rows()") == ["Brackets", "Base plate.oswprt"]  # (folders first; notes.txt not shown)
    assert page.evaluate("T.crumbs()") == [docs.name]
    page.dblclick(row("Brackets"))
    page.wait_for_function("T.rows().join() === 'Lid.oswprt'")
    assert page.evaluate("T.crumbs()") == [docs.name, "Brackets"]
    assert page.locator("#home .fb-bar [data-act='assembly']").is_visible()  # (New Assembly: Local only)
    page.click(f"#home .fb-crumb:text-is('{docs.name}')")
    page.wait_for_function("T.rows().includes('Base plate.oswprt')")


def test_new_folder(local):
    page, docs = local["page"], local["docs"]
    page.click("#home .fb-bar [data-act='folder']")
    page.wait_for_function("T.open() && document.querySelector('#fb-name')")
    page.fill("#fb-name", "Fixtures")
    page.evaluate("T.ok()")
    page.wait_for_selector(row("Fixtures"))
    assert (docs / "Fixtures").is_dir()


def test_f2_renames(local):
    page, docs = local["page"], local["docs"]
    page.click(row("Fixtures"))
    page.keyboard.press("F2")
    page.wait_for_function("T.open() && document.querySelector('#fb-name')?.value === 'Fixtures'")
    page.fill("#fb-name", "Jigs")
    page.evaluate("T.ok()")
    page.wait_for_selector(row("Jigs"))
    assert (docs / "Jigs").is_dir() and not (docs / "Fixtures").exists()
    # the dialog gone, the keys are the list's again without a click (the renamed row has the focus)
    page.wait_for_function("document.activeElement?.closest?.('#home .fb-row')?.innerText.includes('Jigs')")
    page.keyboard.press("F2")
    page.wait_for_function("T.open() && document.querySelector('#fb-name')?.value === 'Jigs'")
    page.keyboard.press("Escape")  # (at once: the focus may not be in the dialog yet, and Escape still closes it)
    page.wait_for_function("!T.open() && document.activeElement?.closest?.('#home .fb-row') !== null")
    assert page.evaluate("window.app.homeOpen")  # (the Escape was the dialog's, not Home's)
    page.keyboard.press("F2")
    page.wait_for_function("T.open() && document.activeElement?.id === 'fb-name'")
    page.evaluate("document.activeElement.blur()")  # (as after a click on the dialog's text: the focus on the page)
    page.keyboard.press("Escape")
    page.wait_for_function("!T.open()")
    assert page.evaluate("window.app.homeOpen")


def test_an_unchanged_listing_leaves_the_rows_in_place(local):
    """A row replaced just as it is pressed loses the drag: going back to a folder drew the remembered listing and
    then, a moment later, the same one again."""
    page, docs = local["page"], local["docs"]
    (docs / "Still").mkdir()
    page.evaluate("window.app.homeShow('local')")
    page.wait_for_selector(row("Still"))
    page.click(node("@recent"))
    page.evaluate("""() => {  // the fresh listing waits until it is let go
        const real = app.api; window.__held = new Promise((r) => { window.__letGo = r; }); window.__listed = 0;
        app.api = async (p, b) => { const r = await real.call(app, p, b);
            if (b?.name === 'files_list') { await window.__held; window.__listed++; } return r; };
        window.__undo = () => { app.api = real; };
    }""")
    try:
        page.click(node("local|"))
        page.wait_for_selector(row("Still"))
        page.evaluate("document.querySelectorAll('#home .fb-row').forEach((r) => { r.__first = true; })")
        page.evaluate("window.__letGo()")
        page.wait_for_function("window.__listed > 0")
        assert page.evaluate("[...document.querySelectorAll('#home .fb-row')].every((r) => r.__first)")
        # two fetches of one folder at once (after a copy or a move, and going there): the later answer is the same
        kept = page.evaluate("""async () => {
            const fb = app.fbState(), real = app.api, answers = [];
            app.api = async (p, b) => { const r = await real.call(app, p, b);
                if (b?.name === 'files_list') await new Promise((go) => answers.push(go)); return r; };
            const until = async (n) => { while (answers.length < n) await new Promise((r) => setTimeout(r, 10)); };
            fb.cache.delete(fb.view);
            const one = app.fbLoad(true); await until(1);
            const two = app.fbLoad(true); await until(2);
            answers[0](); await one;
            const rows = [...document.querySelectorAll('#home .fb-row')];
            answers[1](); await two;
            app.api = real;
            return rows.length > 0 && rows.every((r) => r.isConnected);
        }""")
        assert kept
        (docs / "Newer").mkdir()  # (a listing that did change is still drawn)
        page.click(node("local|"))
        page.wait_for_selector(row("Newer"))
    finally:
        page.evaluate("window.__undo()")
        for name in ("Still", "Newer"):
            if (docs / name).exists():
                (docs / name).rmdir()


def test_move_to_from_the_menu_moves_into_another_folder_of_the_root(local):
    page, docs = local["page"], local["docs"]
    (docs / "Moving").mkdir()
    (docs / "Moving" / "Inner").mkdir()
    (docs / "Target").mkdir()
    page.evaluate("window.app.fbDrawView()")
    page.wait_for_selector(row("Moving"))
    page.click(row("Moving"), button="right")
    page.click("#ctxmenu .cx-item:has-text('Move to…')")
    page.wait_for_function("T.open() && document.querySelector('#fb-into')")
    options = page.evaluate("[...document.querySelectorAll('#fb-into option')].map((o) => o.textContent)")
    assert f"{docs.name} › Target" in options and f"{docs.name} › Brackets" in options
    assert not any("Moving" in o for o in options) and docs.name not in options  # (not into itself, nor where it is)
    page.select_option("#fb-into", label=f"{docs.name} › Target")
    page.evaluate("T.ok()")
    page.wait_for_function("!T.rows().includes('Moving')")
    assert (docs / "Target" / "Moving" / "Inner").is_dir() and not (docs / "Moving").exists()
    # the keys work again after the dialog, with no row clicked (the moved row is gone: the list has the focus)
    page.wait_for_function("!T.open() && document.activeElement?.classList.contains('fb-body')")
    page.keyboard.press("ArrowDown")
    page.wait_for_function("document.querySelector('#home .fb-row.selected')?.innerText.includes('Brackets')")


def test_move_to_says_when_the_folder_list_was_cut_short_and_is_disabled_where_it_cannot_work(local):
    page, docs = local["page"], local["docs"]
    (docs / "Shelf").mkdir(exist_ok=True)
    page.evaluate("window.app.fbDrawView()")
    page.wait_for_selector(row("Shelf"))
    page.evaluate("""() => { const app = window.app, real = app.fbFolders;  // (as past MAX_COUNT_LISTS listings)
        app.fbFolders = async function (...a) { const out = await real.apply(this, a); out.partial = true; return out; }; }""")
    try:
        page.click(row("Shelf"), button="right")
        page.click("#ctxmenu .cx-item:has-text('Move to…')")
        page.wait_for_function("T.open() && document.querySelector('#fb-into')")
        assert "there are more" in page.evaluate("T.text()")
        page.keyboard.press("Escape")
        page.wait_for_function("!T.open()")
    finally:
        page.evaluate("delete window.app.fbFolders")
    # a cloud part reached outside its project (Recent, Sync issues): no project's folders to list
    page.evaluate("""() => window.app.fbMenu({clientX: 200, clientY: 200}, {root: 'cloud', key: 'doc:d1', kind: 'part',
        name: 'Remote', path: [], can: ['open', 'move']})""")
    item = page.locator("#ctxmenu .cx-item:has-text('Move to…')")
    assert "off" in item.get_attribute("class") and "project" in item.get_attribute("title")
    item.click()  # (does nothing: no dialog)
    page.wait_for_timeout(300)
    assert not page.evaluate("T.open()")
    page.evaluate("document.querySelector('#ctxmenu').classList.add('hidden')")


def test_a_second_del_while_counting_says_so_and_a_newer_banner_is_not_written_over(local):
    page = local["page"]
    page.evaluate("""() => { const app = window.app;
        app.fbBanner('info', 'Old news');  // (what the banner said when Del was pressed)
        app.api = (url, body) => body?.name === 'files_list' && body.args.root === 'cloud'
          ? new Promise((r) => setTimeout(() => r({ok: true, result: {entries: []}}), 600)) : app._realApi(url, body);
        window.__del = app.fbDelete({root: 'cloud', key: 'folder:f1', kind: 'folder', name: 'Big', path: [], can: ['delete']}); }""")
    try:
        page.wait_for_function("document.querySelector('#home .fb-banner').innerText.includes('Counting what is in Big')")
        page.evaluate("window.app.fbDelete({root: 'cloud', key: 'folder:f2', kind: 'folder', name: 'Other', path: [], can: ['delete']})")
        page.wait_for_function("[...document.querySelectorAll('#toasts .toast')].some((t) => t.innerText.includes('Still counting what is in Big'))")
        page.evaluate("window.app.fbBanner('warn', 'Newer news')")  # (a listing refresh meanwhile)
        page.wait_for_function("T.open()")
        assert "Big" in page.evaluate("T.text()") and "Other" not in page.evaluate("T.text()")
        assert "Old news" not in page.evaluate("document.querySelector('#home .fb-banner').innerText")  # (not put back)
    finally:
        page.evaluate("T.real(); window.app.fbBanner(null)")
        if page.evaluate("T.open()"):
            page.keyboard.press("Escape")
            page.wait_for_function("!T.open()")


def test_del_deletes_after_a_confirmation_and_leaves_the_model_alone(local):
    page, docs = local["page"], local["docs"]
    page.evaluate("() => { window.app.cl.delSel = window.app.deleteSelection; window.app.deleteSelection = () => { window.__delSel = true; }; }")
    page.click(row("Jigs"))
    page.keyboard.press("Delete")
    page.wait_for_function("T.open()")
    assert "Jigs" in page.evaluate("T.text()") and "recycle bin" in page.evaluate("T.text()").lower()
    page.evaluate("T.ok()")
    page.wait_for_function("!T.rows().includes('Jigs')")
    assert not (docs / "Jigs").exists() and (local["trash"] / "Jigs").is_dir()  # (in the recycle bin)
    assert page.evaluate("window.__delSel || null") is None  # (the key went to the browser, not to the model's selection)
    page.evaluate("() => { window.app.deleteSelection = window.app.cl.delSel; }")


def test_keys_on_a_focused_button_are_the_button_s_not_the_list_s(local):
    page, docs = local["page"], local["docs"]
    page.click(row("Base plate.oswprt"))
    page.focus("#home .fb-bar [data-act='folder']")
    page.keyboard.press("Delete")
    page.keyboard.press("F2")
    assert not page.evaluate("T.open()")  # (nothing asked to delete or rename the selected file)
    assert (docs / "Base plate.oswprt").exists()
    page.keyboard.press("Enter")  # (the button's own: New Folder, not opening the file)
    page.wait_for_function("T.open() && document.querySelector('#fb-name')?.value === 'New Folder'")
    page.click("#modal-box .mb-foot .btn:text-is('Cancel')")
    assert page.evaluate("window.app.homeOpen")


def test_show_in_explorer_or_finder_on_a_local_entry(local):
    page = local["page"]
    page.evaluate("T.fake({files_reveal: (a) => ({revealed: a.key})})")
    page.click(row("Base plate.oswprt"), button="right")
    item = "#ctxmenu .cx-item:has-text('Show in')"
    page.wait_for_selector(item)
    assert page.inner_text(item) in ("Show in Explorer", "Show in Finder", "Show in File Manager")
    page.click(item)
    page.wait_for_function("T.calls.length === 1")
    assert page.evaluate("T.calls[0]") == {"name": "files_reveal", "args": {"root": "local", "key": "Base plate.oswprt"}}
    page.evaluate("T.real()")


def test_double_click_opens_a_local_part(local):
    page = local["page"]
    page.dblclick(row("Base plate.oswprt"))
    page.wait_for_function(HIDDEN)
    page.wait_for_function("window.app.model.name === 'Base plate'")
    page.keyboard.press("Control+Shift+H")
    page.wait_for_function(SHOWN)


def test_preferences_add_folder_adds_a_local_root_and_remove_takes_it_away(local):
    page, extra = local["page"], local["extra"]
    page.keyboard.press("Escape")
    page.evaluate("window.app.userSettingsDialog()")
    page.wait_for_selector("#modal-box #us-root-add")
    page.click("#us-root-add")
    page.fill("#us-root-path", str(extra))  # (in a browser: typed; the desktop app picks it in a folder dialog)
    page.press("#us-root-path", "Enter")  # (Enter adds it: not the dialog's OK)
    page.wait_for_selector("#modal-box .us-root")
    assert page.evaluate("T.open()")
    assert str(extra) in page.inner_text("#modal-box .us-roots")
    page.evaluate("T.ok()")
    page.wait_for_function("!T.open()")
    page.evaluate("window.app.homeShow()")
    page.wait_for_selector(node("local:1|"))
    assert extra.name in page.evaluate("T.nodes()")
    page.keyboard.press("Escape")
    page.evaluate("window.app.userSettingsDialog()")
    page.wait_for_selector("#modal-box .us-root .us-root-rm")
    page.click("#modal-box .us-root .us-root-rm")
    page.wait_for_function("!document.querySelector('#modal-box .us-root')")
    page.evaluate("T.ok()")
    page.wait_for_function("!T.open()")
    page.evaluate("window.app.homeShow()")
    page.wait_for_selector(node("@issues"))
    assert extra.name not in page.evaluate("T.nodes()")


STATES = ["Up to date", "3 waiting", "Offline, 2 waiting", "Not on this computer", "View only", "Sync issue",
          "Out of date"]
CLOUD_FAKE = """(states) => {
  const signedIn = {signed_in: true, server: 'https://collab.example', user: 'Ada'};
  const doc = (i, w) => ({root: 'cloud', key: 'doc:d' + i, name: 'Part ' + i, kind: 'part', path: ['Org', 'Proj', 'Part ' + i],
    size: null, modified: 1700000000, doc_id: 'd' + i, role: 'editor', online: i === 0 ? ['Ada Lovelace'] : [],
    sync: {state: w, offline: OFF || undefined}, can: OFF ? ['open'] : ['move', 'open', 'rename']});
  let OFF = false;
  window.T.setOffline = (v) => { OFF = v; };
  T.fake({
    files_roots: () => ({roots: [{root: 'local', key: '', name: 'docs', kind: 'folder', path: [], can: ['create', 'mkdir', 'open']},
      {root: 'cloud', key: '', name: 'Cloud', kind: 'folder', path: [], sync: signedIn, can: ['open']}]}),
    files_list: (a) => {
      if (a.root !== 'cloud') return null;
      if (!a.key) return {parent: {root: 'cloud', key: '', name: 'Cloud', path: [], sync: signedIn, can: ['open']},
        entries: [{root: 'cloud', key: 'org:o1', name: 'Org', kind: 'folder', path: ['Org'], role: 'owner', can: ['open']}], unreadable: false};
      if (a.key === 'org:o1') return {parent: {root: 'cloud', key: 'org:o1', name: 'Org', path: ['Org'], role: 'owner', can: ['open']},
        entries: [{root: 'cloud', key: 'project:p1', name: 'Proj', kind: 'folder', path: ['Org', 'Proj'], role: 'editor', can: ['create', 'mkdir', 'open']}], unreadable: false};
      return {parent: {root: 'cloud', key: 'project:p1', name: 'Proj', kind: 'folder', path: ['Org', 'Proj'], role: 'editor',
                       sync: OFF ? {offline: true, saved_at: 1700000000} : null, can: OFF ? ['open'] : ['create', 'mkdir', 'open']},
              entries: [...states.map((w, i) => doc(i, w)),
                        {root: 'cloud', key: 'doc:gone', name: 'Old', kind: 'part', path: ['Org', 'Proj', 'Old'], doc_id: 'gone', sync: {gone: true}, can: ['open']}],
              unreadable: false};
    },
    collab_status: () => ({available: true, signed_in: true, server: 'https://collab.example', user: {id: 'u1', name: 'Ada'}, documents: []}),
    collab_members: () => ({members: [], invites: []}),
    collab_project_members: () => ({members: []}),
  });
}"""


def test_the_sync_state_column_shows_each_state_and_here_now(local):
    page = local["page"]
    page.evaluate(CLOUD_FAKE, STATES)
    page.evaluate("window.app.homeShow('cloud')")
    page.dblclick(row("Org"))
    page.dblclick(row("Proj"))
    page.wait_for_function("T.rows().length === 8")
    assert page.evaluate("T.crumbs()") == ["Cloud", "Org", "Proj"]
    got = page.evaluate("[...document.querySelectorAll('#home .fb-row .fb-sync')].map((e) => [e.innerText.trim(), e.dataset.s])")
    assert [g[0] for g in got] == STATES + ["Gone from the server"]
    assert [g[1] for g in got] == ["up", "waiting", "offline", "nothere", "view", "issue", "stale", "gone"]
    assert page.get_attribute(f"{row('Part 0')} .cl-dot", "title") == "Ada Lovelace"
    assert page.locator("#home .fb-bar [data-act='assembly']").is_visible()  # (an editor makes one here)
    assert not page.locator("#home .fb-banner").is_visible()
    assert page.is_enabled("#home .fb-bar [data-act='folder']")


def test_offline_a_banner_says_so_and_write_actions_are_disabled(local):
    page = local["page"]
    page.evaluate("T.setOffline(true); window.app.homeRender()")
    page.wait_for_selector("#home .fb-banner.offline")
    assert "Offline" in page.inner_text("#home .fb-banner") and "saved on this computer" in page.inner_text("#home .fb-banner")
    for act in ("folder", "part"):
        assert page.is_disabled(f"#home .fb-bar [data-act='{act}']"), act
    page.click(row("Part 1"))
    page.keyboard.press("F2")
    page.keyboard.press("Delete")
    assert not page.evaluate("T.open()")  # (no rename, no delete)
    page.click(row("Part 1"), button="right")
    page.wait_for_selector("#ctxmenu:not(.hidden) .cx-item")
    items = page.evaluate("[...document.querySelectorAll('#ctxmenu .cx-item')].map((e) => e.innerText.trim())")
    assert "Open" in items and not any(i.startswith(("Rename", "Delete", "Move")) for i in items)
    page.mouse.click(5, 790)
    page.evaluate("document.querySelector('#ctxmenu').classList.add('hidden')")  # (a click at the edge may not reach the page's handler)
    page.evaluate("T.setOffline(false); T.real()")


def test_home_shown_again_while_a_file_opens_stays_shown(local):
    page, docs = local["page"], local["docs"]
    make_part(page, docs / "Slow one.oswprt", "Slow one")
    page.evaluate("window.app.homeShow('local')")
    page.wait_for_selector(row("Slow one.oswprt"))
    page.evaluate("document.querySelector('#ctxmenu').classList.add('hidden')")  # (an earlier test's menu may still be up)
    page.evaluate("""() => {
        const app = window.app, real = app._realApi;
        app.api = async (url, body) => {
          if (body && body.name === 'files_open') await new Promise((r) => setTimeout(r, 500));
          return real(url, body);
        };
    }""")
    try:
        page.dblclick(row("Slow one.oswprt"))
        page.evaluate("window.app.homeShow()")  # (before the open answers)
        page.wait_for_function("window.app.model.name === 'Slow one'")
        page.wait_for_function("!window.app.fbOpening")  # (fbOpenEntry has run to its end)
        page.evaluate("new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r)))")
        assert page.evaluate(SHOWN)
    finally:
        page.evaluate("window.app.api = window.app._realApi")


def offline_editor_listing(page, role):
    """A cloud project listing, offline, whose parent entry has this role (any value, as a hostile server sends it)."""
    page.evaluate("""(role) => {
      const signedIn = {signed_in: true, server: 'https://collab.example', user: 'Ada'};
      const proj = {root: 'cloud', key: 'project:p1', name: 'Proj', kind: 'folder', path: ['Org', 'Proj'], can: ['open']};
      if (role !== null) proj.role = role;  // (null: the field is missing)
      const org = {root: 'cloud', key: 'org:o1', name: 'Org', kind: 'folder', path: ['Org'], role: 'owner', can: ['open']};
      T.fake({
        files_roots: () => ({roots: [{root: 'local', key: '', name: 'docs', kind: 'folder', path: [], can: ['create', 'mkdir', 'open']},
          {root: 'cloud', key: '', name: 'Cloud', kind: 'folder', path: [], sync: signedIn, can: ['open']}]}),
        files_list: (a) => {
          if (a.root !== 'cloud') return null;
          if (!a.key) return {parent: {root: 'cloud', key: '', name: 'Cloud', path: [], sync: signedIn, can: ['open']}, entries: [org], unreadable: false};
          if (a.key === 'org:o1') return {parent: org, entries: [proj], unreadable: false};
          return {parent: {...proj, sync: {offline: true, saved_at: 1700000000}}, entries: [], unreadable: false};
        },
        collab_status: () => ({available: true, signed_in: true, server: 'https://collab.example', user: {id: 'u1', name: 'Ada'}, documents: []}),
        collab_members: () => ({members: [], invites: []}),
        collab_project_members: () => ({members: []}),
      });
    }""", role)
    page.evaluate("window.app.homeShow('cloud')")
    page.wait_for_function(SHOWN)
    page.click(node("cloud|"))
    page.dblclick(row("Org"))
    page.dblclick(row("Proj"))
    page.wait_for_selector("#home .fb-banner.offline")


def test_new_assembly_is_disabled_not_hidden_offline(local):
    page = local["page"]
    page.evaluate("window.app.api = window.app._realApi")
    page.evaluate(CLOUD_FAKE, STATES)
    page.evaluate("window.app.homeShow('cloud')")
    page.wait_for_function(SHOWN)
    page.click(node("cloud|"))
    page.dblclick(row("Org"))
    page.dblclick(row("Proj"))
    page.wait_for_function("T.rows().length === 8")
    btn = "#home .fb-bar [data-act='assembly']"
    assert page.is_visible(btn) and page.is_enabled(btn)
    page.evaluate("T.setOffline(true); window.app.homeRender()")
    page.wait_for_selector("#home .fb-banner.offline")
    assert page.is_visible(btn) and page.is_disabled(btn)
    assert page.get_attribute(btn, "title") == "Needs a connection to the server"
    page.evaluate("T.setOffline(false); window.app.homeRender()")
    page.wait_for_function("!document.querySelector('#home .fb-banner.offline')")
    assert page.is_visible(btn) and page.is_enabled(btn)
    page.evaluate("T.real()")


@pytest.mark.parametrize("role", ["viewer", None, 5, "<b>x</b>"])
def test_offline_new_assembly_is_not_offered_for_a_role_that_is_not_an_editor_s(local, role):
    page = local["page"]
    page.evaluate("window.app.api = window.app._realApi")
    offline_editor_listing(page, role)
    assert page.locator("#home .fb-bar [data-act='assembly']").count() == 0
    assert not page.evaluate("[...document.querySelectorAll('#home .fb-bar b')].length")
    page.evaluate("T.real()")


ISSUES = """() => {
  const issues = [
    {id: 'i1', kind: 'held', doc_id: 'd1', part: 'Bracket', when: null, why: 'changes kept on this computer and not sent', who: [], copy: null, copy_exists: false, actions: ['open', 'dismiss']},
    {id: 'i2', kind: 'refused', doc_id: 'd2', part: 'Lid', when: 1700000000, why: 'Bob changed Fillet1 first', who: ['Bob'], copy: 'C:/x/Lid (your edits).oswprt', copy_exists: true, actions: ['open', 'apply', 'dismiss']},
  ];
  T.fake({
    collab_issues: () => ({issues: issues.filter((i) => !i.gone), count: issues.filter((i) => !i.gone).length}),
    collab_issue_apply: (a) => { issues.find((i) => i.id === a.id).gone = true; return {applied: true, changed: true, pending: 1, document_id: 'd2'}; },
    collab_issue_dismiss: (a) => { issues.find((i) => i.id === a.id).gone = true; return {dismissed: a.id, copy_deleted: !!a.delete_copy}; },
    collab_issue_open: (a) => ({opened: a.id}),
  });
}"""


def test_sync_issues_open_at_the_issue_with_open_apply_again_and_dismiss(local):
    page = local["page"]
    page.keyboard.press("Escape")
    page.evaluate(ISSUES)
    page.evaluate("window.app.collabOpenSyncIssues('i2')")  # (a refusal's toast, or the status bar)
    page.wait_for_function(SHOWN)
    page.wait_for_selector("#home .fb-issue[data-id='i2'].selected")
    assert page.inner_text("#home .fb-node[data-id='@issues'] .fb-count") == "2"
    assert page.evaluate("T.crumbs()") == ["Sync issues"]
    assert "Bob changed Fillet1 first" in page.inner_text("#home .fb-issue[data-id='i2']")
    assert page.locator("#home .fb-issue[data-id='i1'] .fb-iapply").count() == 0  # (only a refused change applies again)
    page.click("#home .fb-issue[data-id='i2'] .fb-iapply")
    page.wait_for_function("!document.querySelector(\"#home .fb-issue[data-id='i2']\")")
    assert {"name": "collab_issue_apply", "args": {"id": "i2"}} in page.evaluate("T.calls")
    assert page.inner_text("#home .fb-node[data-id='@issues'] .fb-count") == "1"
    page.click("#home .fb-issue[data-id='i1'] .fb-idismiss")
    page.wait_for_function("T.open()")
    page.evaluate("T.ok()")
    page.wait_for_function("!document.querySelector('#home .fb-issue')")
    assert {"name": "collab_issue_dismiss", "args": {"id": "i1", "delete_copy": False}} in page.evaluate("T.calls")
    page.evaluate("T.real()")


def test_new_assembly_in_a_cloud_folder_for_an_editor_and_assemblies_listed_with_their_state(local):
    page = local["page"]
    page.evaluate("""() => {
  const signedIn = {signed_in: true, server: 'https://collab.example', user: 'Ada'};
  const f = (key, name, path, role, can) => ({root: 'cloud', key, name, kind: 'folder', path, role, can});
  const proj = f('project:p1', 'Proj', ['Org', 'Proj'], 'editor', ['create', 'mkdir', 'open']);
  const view = f('project:p2', 'Look', ['Org', 'Look'], 'viewer', ['open']);
  const sub = f('folder:f1', 'Sub', ['Org', 'Proj', 'Sub'], 'editor', ['create', 'mkdir', 'open']);
  const asm = {root: 'cloud', key: 'doc:a1', name: 'Rover asm', kind: 'assembly', path: ['Org', 'Proj', 'Rover asm'], size: null,
    modified: 1700000000, doc_id: 'a1', role: 'editor', online: [], sync: {state: 'Partly on this computer'}, can: ['move', 'open', 'rename']};
  const at = {'': [{root: 'cloud', key: 'org:o1', name: 'Org', kind: 'folder', path: ['Org'], role: 'owner', can: ['open']}],
    'org:o1': [proj, view], 'project:p1': [sub, asm], 'project:p2': [], 'folder:f1': []};
  const here = {'': {root: 'cloud', key: '', name: 'Cloud', path: [], sync: signedIn, can: ['open']}, 'project:p1': proj, 'project:p2': view, 'folder:f1': sub};
  T.fake({
    files_roots: () => ({roots: [{root: 'local', key: '', name: 'docs', kind: 'folder', path: [], can: ['create', 'mkdir', 'open']},
      {root: 'cloud', key: '', name: 'Cloud', kind: 'folder', path: [], sync: signedIn, can: ['open']}]}),
    files_list: (a) => (a.root !== 'cloud' ? null : {parent: here[a.key || ''] || {root: 'cloud', key: a.key, name: 'Org', path: ['Org'], role: 'owner', can: ['open']},
      entries: at[a.key || ''] || [], unreadable: false}),
    collab_new_assembly: (a) => ({document_id: 'new1', name: a.name, project: 'Proj'}),
    collab_status: () => ({available: true, signed_in: true, server: 'https://collab.example', user: {id: 'u1', name: 'Ada'}, documents: []}),
    collab_members: () => ({members: [], invites: []}),
    collab_project_members: () => ({members: []}),
  });
}""")
    page.evaluate("window.app.homeShow('cloud')")
    page.wait_for_function(SHOWN)
    page.click(node("cloud|"))
    page.dblclick(row("Org"))
    page.dblclick(row("Look"))
    page.wait_for_function("T.crumbs().join('/') === 'Cloud/Org/Look'")
    assert not page.locator("#home .fb-bar [data-act='assembly']").count()  # (a viewer does not see it)
    page.click(".fb-crumb:text-is('Org')")
    page.dblclick(row("Proj"))
    page.wait_for_selector(row("Rover asm"))
    assert page.locator(f"{row('Rover asm')} .fb-sync").inner_text().strip() == "Partly on this computer"
    assert page.get_attribute(f"{row('Rover asm')} .fb-sync", "data-s") == "nothere"
    page.dblclick(row("Sub"))
    page.wait_for_function("T.crumbs().join('/') === 'Cloud/Org/Proj/Sub'")
    page.click("#home .fb-bar [data-act='assembly']")
    page.wait_for_function("T.open() && document.querySelector('#cl-aname')")
    assert "New Cloud Assembly" in page.evaluate("T.text()")
    page.fill("#cl-aname", "Frame")
    page.evaluate("T.ok()")
    page.wait_for_function("T.calls.some((c) => c.name === 'collab_new_assembly')")
    got = page.evaluate("T.calls.find((c) => c.name === 'collab_new_assembly').args")
    assert got == {"project": "p1", "name": "Frame", "folder": "f1"}
    page.wait_for_function(HIDDEN)
    page.evaluate("T.real()")


def test_the_move_dialogs_name_a_windows_file_by_its_name(local):
    page = local["page"]
    folder = "C:" + chr(92) + "docs" + chr(92) + "Rigs" + chr(92)  # (C:\docs\Rigs\, as Windows writes it)
    page.evaluate("""(p) => { window.app.fbAskMove({moving: [], unsaved: [], complete: true, assemblies: [p]},
        {name: 'Brackets'}); }""", folder + "Cart.oswasm")
    page.wait_for_function("T.open() && T.text().includes('Move to the Cloud')", timeout=30000)
    text = page.evaluate("T.text()")
    assert "Cart.oswasm" in text and folder not in text  # (the file's name, not its whole path)
    page.click("#modal-box .mb-foot .btn:text-is('Cancel')")
    page.wait_for_function("!T.open()", timeout=30000)
    page.evaluate("""(p) => { window.app.fbAskChanged([{path: p, name: 'Arm', kind: 'assembly', doc_id: 'd1'}]); }""",
                  folder + "Arm.oswasm")
    page.wait_for_function("T.open() && T.text().includes('Changed since copied')", timeout=30000)
    text = page.evaluate("T.text()")
    assert "Arm.oswasm changed since it was copied to the Cloud as Arm." in text and folder not in text
    page.click("#modal-box .mb-foot .btn:text-is('Cancel')")
    page.wait_for_function("!T.open()", timeout=30000)


def test_no_script_errors(local):
    assert local["page"].errors == []


# ============================================================================ the Cloud, on a real server
@pytest.fixture(scope="module")
def cloud(tmp_path_factory, browser):
    if SERVER_BIN is None:
        pytest.skip(SKIP_REASON)
    pytest.importorskip("openswx_collab_core")
    pytest.importorskip("websockets")
    httpx = pytest.importorskip("httpx")
    server = Server()
    home = Path(tempfile.mkdtemp(prefix="openswx-ui-files-"))
    proc = None
    try:
        server.start()
        docs = home / "docs"
        docs.mkdir()
        base, proc = start_openswx(home / "home", docs, home / "trash", {"OPENSWX_COLLAB_PAGE_GRACE": "1"})
        wait_http(base + "/api/health", proc, "openswx", tries=1200)
        http = httpx.Client(base_url=server.url, timeout=30)
        tok = http.post("/api/auth/register", json={"email": "ada@example.com", "password": PASSWORD, "name": "Ada"}).json()["token"]
        http.post("/api/orgs", json={"name": "Robotics"}, headers={"Authorization": f"Bearer {tok}"}).raise_for_status()
        page = new_page(browser)
        load(page, f"{base}/?token={TOKEN}&page={PAGE_KEY}")
        r = page.evaluate("async ([u, p]) => T.run('collab_sign_in', {server: u, email: 'ada@example.com', password: p})",
                          [server.url, PASSWORD])
        assert r["ok"], r
        org = page.evaluate("async () => (await T.run('collab_projects')).result.orgs[0].id")
        assert page.evaluate("async (org) => (await T.run('collab_create_project', {name: 'Rover', org})).ok", org)
        yield {"page": page, "docs": docs, "base": base, "server": server, "trash": home / "trash"}
        assert page.errors == [], page.errors
        page.context.close()
    finally:
        if proc is not None:
            proc.kill()
            proc.wait(20)
        server.remove()
        remove_tree(home)


def go_rover(page):
    page.evaluate("window.app.homeShow('cloud')")
    page.wait_for_function(SHOWN)
    page.click(node("cloud|"))
    page.dblclick(row("Robotics"))
    page.dblclick(row("Rover"))
    page.wait_for_function("JSON.stringify(T.crumbs()) === JSON.stringify(['Cloud', 'Robotics', 'Rover'])")


def ensure_brackets(page) -> None:
    """The Brackets folder under Rover (made by the first cloud test; a test run alone makes it here)."""
    go_rover(page)
    if page.locator(row("Brackets")).count():
        return
    page.click("#home .fb-bar [data-act='folder']")
    page.wait_for_function("T.open() && document.querySelector('#fb-name')")
    page.fill("#fb-name", "Brackets")
    page.evaluate("T.ok()")
    page.wait_for_selector(row("Brackets"))


def expand_to(page, label: str) -> str:
    """Expand the Cloud tree down to the node called label (under Robotics › Rover); its selector."""
    page.evaluate("window.app.fbReveal()")
    sel = f"#home .fb-tree .fb-node:has(> .fb-label > .fb-text:text-is('{label}')) > .fb-label"
    page.wait_for_selector(sel)
    return sel


def test_a_project_s_folders_and_new_folder_in_the_cloud(cloud):
    page = cloud["page"]
    go_rover(page)
    page.wait_for_selector("#home .fb-bar [data-act='assembly']")  # (the owner makes one here, as a part)
    page.click("#home .fb-bar [data-act='folder']")
    page.wait_for_function("T.open() && document.querySelector('#fb-name')")
    page.fill("#fb-name", "Brackets")
    page.evaluate("T.ok()")
    page.wait_for_selector(row("Brackets"))


def test_dragging_a_local_part_onto_a_cloud_folder_moves_it_to_the_cloud(cloud):
    page, docs = cloud["page"], cloud["docs"]
    ensure_brackets(page)  # (a run of the drag tests alone makes the folder here)
    make_part(page, docs / "Plate.oswprt", "Plate")
    page.dblclick(row("Brackets"))  # (the tree knows the way down to it)
    page.wait_for_function("T.crumbs().at(-1) === 'Brackets'")
    target = expand_to(page, "Brackets")
    page.click(node("local|"))
    page.wait_for_selector(row("Plate.oswprt"))
    page.drag_and_drop(row("Plate.oswprt"), target)
    page.wait_for_function("!document.querySelector(\"#home .fb-row[data-key='Plate.oswprt']\")", timeout=30000)
    assert page.evaluate("window.app.fb.hint") == "Move to Cloud"
    cloud["plate"] = True  # (the next drag test finds the part in the cloud; run alone, it puts it there itself)
    assert not (docs / "Plate.oswprt").exists() and (cloud["trash"] / "Plate.oswprt").exists()  # (in the recycle bin once the server had it)
    page.click(target)
    page.wait_for_selector(row("Plate"))
    assert page.inner_text(f"{row('Plate')} .fb-sync").strip() in STATES


def test_the_assembly_prompt_offers_copy_to_cloud_instead_and_move_anyway(cloud):
    page, docs = cloud["page"], cloud["docs"]
    ensure_brackets(page)
    page.dblclick(row("Brackets"))  # (the tree knows the way down to it, as it did after the test before)
    page.wait_for_function("T.crumbs().at(-1) === 'Brackets'")
    make_part(page, docs / "Wheel.oswprt", "Wheel")
    target = expand_to(page, "Brackets")  # (while Brackets is the folder shown: the tree opens the way down to it)
    (docs / "Cart.oswasm").write_text(json.dumps({"components": [{"name": "w", "file": "Wheel.oswprt", "part": {}}]}),
                                      encoding="utf-8")
    page.click(node("local|"))
    page.wait_for_selector(row("Wheel.oswprt"))
    page.drag_and_drop(row("Wheel.oswprt"), target)
    page.wait_for_function("T.open() && T.text().includes('Cart.oswasm')", timeout=30000)
    buttons = page.evaluate("[...document.querySelectorAll('#modal-box .mb-foot .btn')].map((b) => b.textContent)")
    assert "Copy to Cloud instead" in buttons and "Move anyway" in buttons
    page.click("#modal-box .mb-foot .btn:text-is('Copy to Cloud instead')")
    page.wait_for_function("!T.open()")
    page.wait_for_function("document.querySelector('#toasts').innerText.includes('Wheel')", timeout=30000)
    assert (docs / "Wheel.oswprt").exists()  # (copied: the assembly keeps working)
    page.click(expand_to(page, "Brackets"))
    page.wait_for_selector(row("Wheel"))


MOVING = """[{name: 'Arm', kind: 'assembly', source: 'Arm.oswasm', how: 'new', detail: '', folder: '', leaves: true},
              {name: 'Pin', kind: 'part', source: 'Pin.oswprt', how: 'reused', detail: 'already in the Cloud', folder: 'parts', leaves: true}]"""


def fake_move(page, answer: str) -> None:
    """files_move and files_copy as jobs the page starts, answered by `answer` (args => result); the calls are in JOBS."""
    page.evaluate("""(answer) => { window.JOBS = []; const f = eval(answer);
        T.fake({start_job: (a) => { JOBS.push(a); return {id: 'j' + JOBS.length}; },
                job_status: (a) => ({state: 'done', result: f(JOBS[+a.id.slice(1) - 1].args)})}); }""", answer)


def transfers(page) -> int:
    """How many transfers (fbTransfer: its dialogs, its jobs and the re-listing after them) have ended on the page.
    The first call wraps fbTransfer to count them. A test waits for the count to go up before it drags again or puts
    the real commands back (T.real), so nothing of one transfer is still running into the next."""
    return page.evaluate("""() => { const a = window.app;
        if (!a.__fbTransfer) {
            a.__fbTransfer = a.fbTransfer; window.__transfers = 0;
            a.fbTransfer = async function (...args) {
                try { return await a.__fbTransfer.apply(this, args); } finally { window.__transfers++; } };
        }
        return window.__transfers; }""")


def ended(page, before: int) -> None:
    """Wait until a transfer started after transfers() gave `before` has ended."""
    page.wait_for_function(f"window.__transfers > {before}", timeout=30000)


def drag_arm(page, docs: Path) -> None:
    (docs / "Arm.oswasm").write_text("{}", encoding="utf-8")
    page.click(node("local|"))
    page.wait_for_selector(row("Arm.oswasm"))
    page.drag_and_drop(row("Arm.oswasm"), expand_to(page, "Brackets"))


def buttons(page) -> list[str]:
    return page.evaluate("[...document.querySelectorAll('#modal-box .mb-foot .btn')].map((b) => b.textContent)")


def test_moving_a_local_assembly_shows_what_goes_and_cancel_sends_nothing_more(cloud):
    page, docs = cloud["page"], cloud["docs"]
    fake_move(page, f"""(a) => a.confirm_assemblies ? {{items: [{{name: 'Arm', state: 'ok'}}]}}
        : {{needs: 'confirm_assemblies', moved: false, moving: {MOVING}, changed: [], leaving: ['Arm.oswasm'],
           unsaved: ['Arm'], assemblies: [], parts: [], complete: true}}""")
    n = transfers(page)
    drag_arm(page, docs)
    page.wait_for_function("T.open() && T.text().includes('Move to the Cloud')", timeout=30000)
    text = page.evaluate("T.text()")
    assert "These go to Brackets:" in text
    assert "Arm" in text and "assembly" in text and "Pin" in text and "already in the Cloud" in text and "in parts" in text
    assert "Unsaved changes to Arm are saved first." in text
    assert "The files go to the recycle bin once the server has the whole assembly." in text
    assert buttons(page) == ["Move", "Cancel"]
    page.click("#modal-box .mb-foot .btn:text-is('Cancel')")
    ended(page, n)
    assert not page.evaluate("T.open()")
    assert [j["args"].get("confirm_assemblies") for j in page.evaluate("JOBS")] == [None]


def test_move_asks_again_with_move_and_other_users_offer_copy_instead(cloud):
    page, docs = cloud["page"], cloud["docs"]
    fake_move(page, f"""(a) => a.confirm_assemblies ? {{items: [{{name: 'Arm', state: 'ok'}}]}}
        : {{needs: 'confirm_assemblies', moved: false, moving: {MOVING}, changed: [], leaving: ['Arm.oswasm'],
           unsaved: [], assemblies: ['C:/docs/Cart.oswasm'], parts: [], complete: true}}""")
    n = transfers(page)
    drag_arm(page, docs)
    page.wait_for_function("T.open() && T.text().includes('Move to the Cloud')", timeout=30000)
    assert "Cart.oswasm" in page.evaluate("T.text()")
    assert "Unsaved changes" not in page.evaluate("T.text()")
    assert buttons(page) == ["Copy to Cloud instead", "Move anyway", "Cancel"]
    page.click("#modal-box .mb-foot .btn:text-is('Move anyway')")
    ended(page, n)  # (its toast, then the folders listed again: only then the next drag)
    assert "Moved to the Cloud: Arm" in page.inner_text("#toasts")
    assert [j["args"].get("confirm_assemblies") for j in page.evaluate("JOBS")] == [None, "move"]
    # the plain dialog's Move gives the same answer
    fake_move(page, f"""(a) => a.confirm_assemblies ? {{items: [{{name: 'Arm', state: 'ok'}}]}}
        : {{needs: 'confirm_assemblies', moved: false, moving: {MOVING}, changed: [], leaving: [], unsaved: [],
           assemblies: [], parts: [], complete: true}}""")
    n = transfers(page)
    drag_arm(page, docs)
    page.wait_for_function("T.open() && T.text().includes('Move to the Cloud')", timeout=30000)
    page.click("#modal-box .mb-foot .btn:text-is('Move')")
    ended(page, n)  # (not only the second job sent: the transfer over, before the real commands come back)
    assert len(page.evaluate("JOBS")) == 2 and page.evaluate("JOBS")[1]["args"]["confirm_assemblies"] == "move"
    page.evaluate("T.real()")


def test_a_changed_file_is_asked_about_and_the_answers_go_back(cloud):
    page, docs = cloud["page"], cloud["docs"]
    fake_move(page, f"""(a) => !a.confirm_assemblies ? {{needs: 'confirm_assemblies', moved: false, moving: {MOVING},
          changed: [], leaving: [], unsaved: [], assemblies: [], parts: [], complete: true}}
        : !a.changed_files ? {{needs: 'changed_files', moved: false, changed: [
            {{path: 'C:/docs/Arm.oswasm', name: 'Arm', kind: 'assembly', doc_id: 'd1'}},
            {{path: 'C:/docs/Pin.oswprt', name: 'Pin', kind: 'part', doc_id: 'd2'}}]}}
        : {{items: [{{name: 'Arm', state: 'ok'}}]}}""")
    n = transfers(page)
    drag_arm(page, docs)
    page.wait_for_function("T.open() && T.text().includes('Move to the Cloud')", timeout=30000)
    page.click("#modal-box .mb-foot .btn:text-is('Move')")
    page.wait_for_function("T.open() && T.text().includes('Changed since copied')", timeout=30000)
    text = page.evaluate("T.text()")
    assert "Arm.oswasm changed since it was copied to the Cloud as Arm." in text
    assert "Pin.oswprt changed since it was copied to the Cloud as Pin." in text
    assert "Use the cloud assembly" in text and "Upload this file as a new assembly" in text
    assert "Use the cloud part" in text and "Upload this file as a new part" in text
    assert buttons(page) == ["Continue", "Cancel"]
    page.click("#modal-box input[name='fb-ch-0'][value='upload']")
    page.click("#modal-box input[name='fb-ch-1'][value='cloud']")
    page.click("#modal-box .mb-foot .btn:text-is('Continue')")
    ended(page, n)  # (the third job, its toast and the folders listed again: only then the next drag)
    assert len(page.evaluate("JOBS")) == 3
    last = page.evaluate("JOBS")[2]["args"]
    assert last["confirm_assemblies"] == "move"
    assert last["changed_files"] == {"C:/docs/Arm.oswasm": "upload", "C:/docs/Pin.oswprt": "cloud"}
    # Cancel there sends nothing more
    n = transfers(page)
    drag_arm(page, docs)
    page.wait_for_function("T.open() && T.text().includes('Move to the Cloud')", timeout=30000)
    page.click("#modal-box .mb-foot .btn:text-is('Move')")
    page.wait_for_function("T.open() && T.text().includes('Changed since copied')", timeout=30000)
    page.click("#modal-box .mb-foot .btn:text-is('Cancel')")
    ended(page, n)
    assert not page.evaluate("T.open()") and len(page.evaluate("JOBS")) == 5
    page.evaluate("T.real()")


def test_nothing_to_move_says_that_only_parts_and_assemblies_go(cloud):
    page = cloud["page"]
    fake_move(page, "(a) => ({items: [], moved: false})")
    n = transfers(page)
    page.evaluate("""() => window.app.fbTransfer({root: 'local', key: 'Notes.txt', name: 'Notes.txt', kind: 'file'},
        {root: 'cloud', key: null, name: 'Brackets'}, 'move')""")
    page.wait_for_function("document.querySelector('#toasts').innerText.includes("
                           "'Nothing to move: only parts and assemblies go into the Cloud')", timeout=30000)
    ended(page, n)
    page.evaluate("T.real()")


def test_a_move_that_keeps_asking_says_it_did_not_go(cloud):
    page = cloud["page"]
    page.evaluate("document.querySelector('#toasts').replaceChildren()")
    fake_move(page, "(a) => ({needs: 'something_new', moved: false})")
    n = transfers(page)
    page.evaluate("""() => window.app.fbTransfer({root: 'local', key: 'Arm.oswasm', name: 'Arm.oswasm', kind: 'assembly'},
        {root: 'cloud', key: null, name: 'Brackets'}, 'move')""")
    page.wait_for_function("document.querySelector('#toasts').innerText.includes('did not go')", timeout=30000)
    text = page.inner_text("#toasts")
    assert "something_new" in text and "Nothing was moved" in text and "Nothing to move" not in text
    ended(page, n)
    page.evaluate("T.real()")
    page.evaluate("document.querySelector('#toasts').replaceChildren()")


HOSTILE = "<img src=x onerror=alert(1)>"


def test_names_with_html_in_the_move_dialogs_and_the_issue_lines_are_shown_as_text(cloud):
    page = cloud["page"]
    page.evaluate("""() => { window.__alerts = 0; window.alert = () => { window.__alerts++; }; }""")
    moving = "[{name: %r, kind: 'assembly', source: 'x', how: 'new', detail: %r, folder: %r, leaves: true}]" % (HOSTILE, HOSTILE, HOSTILE)
    fake_move(page, f"""(a) => !a.confirm_assemblies ? {{needs: 'confirm_assemblies', moved: false, moving: {moving},
          changed: [], leaving: [], unsaved: [{HOSTILE!r}], assemblies: ['C:/d/{HOSTILE}.oswasm'], parts: [], complete: true}}
        : {{needs: 'changed_files', moved: false, changed: [{{path: 'C:/d/{HOSTILE}.oswprt', name: {HOSTILE!r}, kind: 'part', doc_id: 'd'}}]}}""")
    n = transfers(page)
    page.evaluate("""() => { window.app.fbTransfer({root: 'local', key: 'Arm.oswasm', name: 'Arm.oswasm', kind: 'assembly'},
        {root: 'cloud', key: null, name: %r}, 'move'); }""" % HOSTILE)  # (not awaited: it waits for the dialogs)
    page.wait_for_function("T.open() && T.text().includes('Move to the Cloud')", timeout=30000)
    assert page.evaluate("document.querySelectorAll('#modal-box img').length") == 0
    assert page.evaluate("T.text()").count(HOSTILE) >= 4
    assert page.evaluate("window.__alerts") == 0
    page.click("#modal-box .mb-foot .btn:text-is('Move anyway')")
    page.wait_for_function("T.open() && T.text().includes('Changed since copied')", timeout=30000)
    assert page.evaluate("document.querySelectorAll('#modal-box img').length") == 0
    assert HOSTILE in page.evaluate("T.text()")
    page.click("#modal-box .mb-foot .btn:text-is('Cancel')")
    ended(page, n)
    assert not page.evaluate("T.open()")
    assert page.evaluate("window.__alerts") == 0, "after the changed dialog"
    page.evaluate("""(h) => { T.fake({collab_issues: () => ({count: 1, issues: [{id: 'move-2', kind: 'move_failed', doc_id: null,
        part: h, when: 1700000000, why: h, who: [], copy: null, created: [h], not_created: [h], actions: ['dismiss']}]})}); }""", HOSTILE)
    page.evaluate("window.app.homeShow('issues')")
    page.wait_for_selector("#home .fb-issue[data-id='move-2']")
    assert page.evaluate("document.querySelectorAll('#home .fb-issue img').length") == 0
    assert page.inner_text("#home .fb-issue[data-id='move-2']").count(HOSTILE) >= 3
    assert page.evaluate("window.__alerts") == 0
    page.evaluate("T.real()")


def test_a_failed_assembly_move_in_sync_issues_says_what_is_in_the_cloud(cloud):
    page = cloud["page"]
    page.evaluate("""() => { T.fake({collab_issues: () => ({count: 1, issues: [{id: 'move-1', kind: 'move_failed', doc_id: null,
        part: 'Arm', when: 1700000000, why: 'Pin.oswprt: kept, it changed meanwhile', who: [], copy: null,
        created: ['Pin', 'Arm'], not_created: ['Cart'], actions: ['dismiss']}]})}); }""")
    page.evaluate("window.app.homeShow('issues')")
    page.wait_for_selector("#home .fb-issue[data-id='move-1']")
    text = page.inner_text("#home .fb-issue[data-id='move-1']")
    assert "In the Cloud: Pin, Arm" in text and "Not sent: Cart" in text
    page.evaluate("T.real()")


def test_copying_a_cloud_assembly_out_says_what_was_copied_and_what_was_skipped(cloud):
    page = cloud["page"]
    fake_move(page, """(a) => ({items: [{name: 'Robot', source: 'Robot', state: 'ok'},
        {name: 'Gear', source: 'Gear', state: 'skipped', reason: 'not available: you cannot read it'}]})""")
    n = transfers(page)
    page.evaluate("""() => window.app.fbTransfer({root: 'cloud', key: 'doc:d1', name: 'Robot', kind: 'assembly'},
        {root: 'local', key: null, name: 'Documents'}, 'copy')""")
    page.wait_for_function("document.querySelector('#toasts').innerText.includes('Copied to this computer: Robot')", timeout=30000)
    assert "Gear: skipped (not available: you cannot read it)" in page.inner_text("#toasts")
    assert page.evaluate("JOBS")[0]["name"] == "files_copy"
    ended(page, n)
    page.evaluate("T.real()")
    page.evaluate("document.querySelector('#toasts').replaceChildren()")  # (the next test waits for its own toast)


def test_dragging_a_cloud_part_onto_a_local_folder_copies_it(cloud):
    page, docs = cloud["page"], cloud["docs"]
    ensure_brackets(page)
    page.dblclick(row("Brackets"))
    page.wait_for_function("T.crumbs().at(-1) === 'Brackets'")
    if not cloud.get("plate"):  # (run alone: put the part there first, through the same drag)
        make_part(page, docs / "Plate.oswprt", "Plate")
        target = expand_to(page, "Brackets")
        page.click(node("local|"))
        page.wait_for_selector(row("Plate.oswprt"))
        page.drag_and_drop(row("Plate.oswprt"), target)
        page.wait_for_function("!document.querySelector(\"#home .fb-row[data-key='Plate.oswprt']\")", timeout=30000)
    page.click(expand_to(page, "Brackets"))
    page.wait_for_selector(row("Plate"))
    (docs / "Plate.oswprt").unlink(missing_ok=True)  # (the copy must be made by the drag, not found already)
    page.drag_and_drop(row("Plate"), node("local|"))
    page.wait_for_function("document.querySelector('#toasts').innerText.includes('Copied to this computer')", timeout=30000)
    assert page.evaluate("window.app.fb.hint") == "Copy to this computer"
    assert (docs / "Plate.oswprt").exists()
    # (the cloud part stays: the toast comes before the folder is listed again, so wait for that listing)
    sync_api.expect(page.locator(row("Plate"))).to_have_count(1, timeout=30000)


def test_moving_a_folder_shows_its_progress(cloud):
    page, docs = cloud["page"], cloud["docs"]
    (docs / "Batch").mkdir()
    for n in ("A", "B", "C"):
        make_part(page, docs / "Batch" / f"{n}.oswprt", n)
    page.evaluate("""() => { window.__progress = false; new MutationObserver(() => {
        if (document.querySelector('#home .fb-progress:not(.hidden)')) window.__progress = true; })
        .observe(document.querySelector('#home'), {subtree: true, childList: true, attributes: true}); }""")
    page.click(node("local|"))
    page.wait_for_selector(row("Batch"))
    page.drag_and_drop(row("Batch"), expand_to(page, "Rover"))
    page.wait_for_function("!document.querySelector(\"#home .fb-row[data-key='Batch']\")", timeout=60000)
    assert page.evaluate("window.__progress") is True
    assert all((cloud["trash"] / f"{n}.oswprt").exists() for n in "ABC") and (cloud["trash"] / "Batch").is_dir()
    page.click(expand_to(page, "Rover"))
    page.dblclick(row("Batch"))
    page.wait_for_function("T.rows().join() === 'A,B,C'")


def test_deleting_a_cloud_folder_names_it_and_how_many_parts_it_removes(cloud):
    page = cloud["page"]
    go_rover(page)
    page.click(row("Batch"))
    page.keyboard.press("Delete")
    page.wait_for_function("T.open()")
    text = page.evaluate("T.text()")
    assert "Batch" in text and "3 parts" in text and "everyone" in text
    page.evaluate("T.ok()")
    page.wait_for_function("!T.rows().includes('Batch')", timeout=30000)


def test_double_click_opens_a_cloud_part(cloud):
    page = cloud["page"]
    # (the open is waited for to its end: Home is hidden once the part's model arrives, and again as the open
    # finishes, which would otherwise hide the Home the next test opens)
    page.evaluate("""() => { window.OPENED = []; const open = window.app.fbOpenEntry.bind(window.app);
      window.app.fbOpenEntry = async (x) => { try { return await open(x); } finally { window.OPENED.push(x.name); } }; }""")
    try:
        page.dblclick(row("Brackets"))
        page.dblclick(row("Plate"))
        page.wait_for_function("window.OPENED.includes('Plate')", timeout=30000)
    finally:
        page.evaluate("() => { delete window.app.fbOpenEntry; }")
    assert page.evaluate(HIDDEN)
    page.wait_for_function("window.app.collabDoc()?.document === 'Plate'", timeout=30000)


def test_new_assembly_in_a_live_cloud_folder_creates_it_there_and_opens_it(cloud):
    page = cloud["page"]
    ensure_brackets(page)
    page.dblclick(row("Brackets"))
    page.wait_for_function("T.crumbs().join('/') === 'Cloud/Robotics/Rover/Brackets'")
    page.click("#home .fb-bar [data-act='assembly']")
    page.wait_for_function("T.open() && document.querySelector('#cl-aname')")
    page.fill("#cl-aname", "Frame")
    # Home opened again before New Assembly has ended (its refresh can take another pass, held here) stays: its end
    # hid that Home too, now and then in this test
    page.evaluate("""() => { const app = window.app, run = app.run.bind(app), hold = new Promise((r) => { window.RELEASE = r; });
      app.run = async (...a) => { delete app.run; const r = await run(...a); await hold;
        setTimeout(() => { window.ENDED = true; }, 0); return r; }; }""")
    page.evaluate("T.ok()")
    page.wait_for_function(HIDDEN, timeout=30000)
    page.wait_for_function("window.app.collabDoc()?.document === 'Frame'", timeout=30000)
    assert page.evaluate("(async () => (await T.run('get_model')).result.components)()") == []  # (an assembly: empty, not a part)
    page.evaluate("window.app.homeShow('cloud')")
    page.evaluate("window.RELEASE()")
    page.wait_for_function("window.ENDED", timeout=30000)
    assert page.evaluate(SHOWN)
    page.wait_for_function("T.crumbs().join('/') === 'Cloud/Robotics/Rover/Brackets' && T.rows().includes('Frame')", timeout=30000)
    assert page.get_attribute(f"{row('Frame')} .fb-sync", "data-s") in ("up", "waiting")
    svg = "e => e.closest('.fb-row').querySelector('svg').innerHTML"
    assert "#icon-assembly" in page.eval_on_selector(f"{row('Frame')} .fb-name", svg)  # (the assembly's icon, not a part's)
