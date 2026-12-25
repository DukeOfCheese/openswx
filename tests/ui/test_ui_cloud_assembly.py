"""A cloud assembly on the page: loading progress, the tree's markers and placeholders, the update banner, the Review
panel, Insert Component from the Cloud, Open Subassembly and the lock a component drag takes.

The page is real; the cloud assembly is faked on it: a local new assembly whose summary is given the cloud fields
(`cloud_updates`, each component's `cloud`), a faked /api/collab status, and a command API that records what the page
asks (`window.CALLS`) and answers from `window.STUB`. Needs Playwright with Chromium.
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
TOKEN = "ui-cloudasm-token-0123456789abcdefghijklmnopqrstuv"
PAGE_KEY = os.environ["OPENSWX_PAGE_KEY"]  # (set in conftest)
NOW = time.time()

HELPERS = """
window.T = {
  run: (n, a) => window.app.api('/api/command', {name: n, args: a || {}}),
  open: () => !document.querySelector('#modal').classList.contains('hidden'),
  title: () => document.querySelector('#modal-box .mb-title').innerText,
  text: () => document.querySelector('#modal-box').innerText,
  close: () => document.querySelector('#modal').classList.add('hidden'),
  ok: () => document.querySelector('#modal-box .mb-foot .primary').click(),
  bar: () => { const b = document.querySelector('#asmcloud'); return b.classList.contains('hidden') ? null : b.innerText.replace(/\\s+/g, ' ').trim(); },
};
window.CALLS = []; window.STUB = {};
"""

# the page's command API: what STUB answers is recorded and returned; the rest goes to the server
STUBBING = """
() => {
  if (window.REAL_API) return;
  window.REAL_API = window.app.api.bind(window.app); window.REAL_REFRESH = window.app.refresh.bind(window.app);
  window.app.refresh = async () => {};
  window.app.api = async (path, body) => {
    if (path === '/api/command' && body.name in window.STUB) {
      window.CALLS.push({name: body.name, args: body.args});
      const s = window.STUB[body.name];
      return {ok: true, result: typeof s === 'function' ? s(body.args) : s};
    }
    return window.REAL_API(path, body);
  };
}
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
        page.evaluate("async () => { await T.run('new_assembly', {name: 'CloudAsm'}); await window.app.refresh(); }")
        page.evaluate(STUBBING)
        yield page
        assert errors == [], errors
        browser.close()


_REVISION = [20000]


def status(loading=None, role="editor", online=True, view_only=None):
    _REVISION[0] += 1  # (each status a new revision: the page applies only what is newer)
    return {"revision": _REVISION[0], "documents": [{
        "document": "CloudAsm", "document_id": "a1", "cloud_name": "CloudAsm", "state": "online" if online else "offline",
        "connected": online, "online": online, "pending": 0, "held": 0, "role": role, "read_only": role == "viewer",
        "read_only_reason": None, "view_only": view_only, "sync_state": "Up to date", "sync_issues": 0, "can_undo": False,
        "can_redo": False, "kind": "assembly", "loading": loading, "rev": _REVISION[0],
        "you": {"client_id": "c-me", "name": "Ada", "colour": "#2f6fd6"},
        "peers": [{"client_id": "c-me", "name": "Ada", "colour": "#2f6fd6", "you": True}],
        "locks": {}, "broken": {}, "conflicts": [], "notices": [], "recent": [], "versions": []}]}


def cloud(document, seq=5, placeholder=None, deleted=False, update=None, version=None):
    return {"document": document, "seq": seq, "version": version, "placeholder": placeholder, "deleted": deleted,
            "update": update, "pending_repin": False}


def comp(name, cl, subassembly=False, fixed=False):
    return {"name": name, "fixed": fixed, "link": None, "dof": 0, "derived": None, "subassembly": subassembly,
            "pose": [0, 0, 0, 0, 0, 0], "position": [0, 0, 0], "rotation_deg": [0, 0, 0], "envelope": False,
            "speedpak": False, "cloud": cl}


@pytest.fixture
def show(page):
    """show(components, banner, **status): the page as an open cloud assembly with these."""
    current = {"v": status()}
    page.route("**/api/collab", lambda route: route.fulfill(json=current["v"]))
    page.evaluate("() => { window.CALLS.length = 0; window.STUB = {}; }")

    def go(components=(), banner=None, **kw):
        current["v"] = status(**kw)
        page.evaluate("""([comps, banner]) => {
            const m = window.app.model;
            m.cloud_document_id = 'a1'; m.cloud_updates = banner; m.components = comps; m.mates = [];
            window.app.refreshCollab();
        }""", [list(components), banner])
        # (the event stream may put the real status back meanwhile: ask again until the faked one is what the page has)
        page.wait_for_function("(rev) => { const d = window.app.cl.byId.get('a1'); if (d?.rev === rev) return true; "
                               "window.app.refreshCollab(); return false; }", arg=current["v"]["revision"])
        page.evaluate("window.app.renderTree()")
    yield go
    page.unroute("**/api/collab")
    page.evaluate("() => { T.close(); const m = window.app.model; delete m.cloud_document_id; delete m.cloud_updates; m.components = []; "
                  "window.app.refreshCollab(); }")


def calls(page, name):
    return page.evaluate("(n) => window.CALLS.filter((c) => c.name === n).map((c) => c.args)", name)


def row_text(page, name):
    return page.evaluate("(n) => document.querySelector(`#tree .t-row[data-component='${n}']`).innerText.replace(/\\s+/g, ' ').trim()", name)


# ------------------------------------------------------------------------------------------------ loading and the tree


def test_loading_progress_is_shown_while_the_parts_resolve(page, show):
    show([], None, loading={"done": 3, "total": 12})
    page.wait_for_function("T.bar() === 'Loading parts 3 of 12'")
    show([], None)
    page.wait_for_function("T.bar() === null")


def test_markers_for_a_newer_version_and_for_newer_edits_differ(page, show):
    show([comp("Plate-1", cloud("d1", update="version", version="Rev A")), comp("Bracket-1", cloud("d2", update="edits")),
          comp("Shaft-1", cloud("d3"))], None)
    ver = page.get_attribute("#tree .t-row[data-component='Plate-1'] .asm-upd", "data-kind")
    edit = page.get_attribute("#tree .t-row[data-component='Bracket-1'] .asm-upd", "data-kind")
    assert (ver, edit) == ("version", "edits")
    assert page.get_attribute("#tree .t-row[data-component='Plate-1'] .asm-upd", "title") != \
        page.get_attribute("#tree .t-row[data-component='Bracket-1'] .asm-upd", "title")
    assert page.query_selector("#tree .t-row[data-component='Shaft-1'] .asm-upd") is None


def test_placeholders_say_why_and_a_deleted_part_says_deleted(page, show):
    show([comp("Secret-1", cloud("d1", placeholder="no_access")), comp("Away-1", cloud("d2", placeholder="not_here")),
          comp("Gone-1", cloud("d3", deleted=True))], None)
    assert "Not available" in row_text(page, "Secret-1")
    assert page.get_attribute("#tree .t-row[data-component='Secret-1'] .asm-ph", "title") == "This part is not available to you"
    assert page.get_attribute("#tree .t-row[data-component='Away-1'] .asm-ph", "title") == "Not on this computer"
    assert "Deleted" in row_text(page, "Gone-1")


def test_open_subassembly_opens_the_cloud_document(page, show):
    show([comp("Gearbox-1", cloud("d9", seq=7), subassembly=True)], None)
    page.evaluate("() => { window.STUB.collab_open = {document_id: 'd9'}; }")
    page.click("#tree .t-row[data-component='Gearbox-1']", button="right")
    items = page.eval_on_selector_all("#ctxmenu .cx-item", "(r) => r.map((x) => x.innerText.trim())")
    assert "Open Subassembly" in items
    page.click("#ctxmenu .cx-item:has-text('Open Subassembly')")
    page.wait_for_function("window.CALLS.some((c) => c.name === 'collab_open')")
    assert calls(page, "collab_open") == [{"document_id": "d9"}]


# ------------------------------------------------------------------------------------------------ the banner


def test_banner_offers_review_and_update_all(page, show):
    show([comp("Plate-1", cloud("d1", update="edits"))], {"text": "2 parts have newer changes", "as_of": None, "review": True})
    page.wait_for_function("T.bar() && T.bar().startsWith('2 parts have newer changes')")
    assert page.inner_text("#asmcloud .ac-review") == "Review" and page.inner_text("#asmcloud .ac-all") == "Update all"
    assert "as of" not in page.evaluate("T.bar()")


def test_offline_banner_says_as_of_and_update_is_disabled_with_a_tooltip(page, show):
    show([comp("Plate-1", cloud("d1", update="edits"))],
         {"text": "2 parts have newer changes", "as_of": NOW, "review": False}, online=False)
    page.wait_for_function("T.bar() && T.bar().includes('(as of ')")
    assert page.is_disabled("#asmcloud .ac-review") and page.is_disabled("#asmcloud .ac-all")
    assert "collaboration server" in page.get_attribute("#asmcloud .ac-all", "title")


def test_a_viewers_banner_has_neither_button(page, show):
    show([comp("Plate-1", cloud("d1", update="edits"))],
         {"text": "1 part has newer changes", "as_of": None, "review": False}, role="viewer")
    page.wait_for_function("T.bar() && T.bar().startsWith('1 part has newer changes')")
    assert page.query_selector("#asmcloud .ac-review") is None and page.query_selector("#asmcloud .ac-all") is None


# ------------------------------------------------------------------------------------------------ the review


BANNER = {"text": "3 parts have newer changes", "as_of": None, "review": True}
MOUNT = {"document": "d1", "name": "Motor mount", "kind": "part", "components": ["Mount-1", "Mount-2"],
         "pinned": {"seq": 41, "versions": ["Rev A"]}, "head_seq": 58, "latest_version": None, "update": "edits",
         "changes": 17, "targets": [{"seq": 58, "label": "latest", "cannot": None}], "authors": ["Ada L", "Sam K"],
         "last_time": NOW - 7200, "failing": {"58": ["Concentric3"]}, "cannot": None, "nested_updates": None}
PLATE = {"document": "d2", "name": "Base plate", "kind": "part", "components": ["Plate-1"],
         "pinned": {"seq": 12, "versions": []}, "head_seq": 25, "latest_version": {"seq": 20, "name": "Rev B"},
         "update": "version", "changes": 13, "targets": [{"seq": 25, "label": "latest", "cannot": None},
                                                         {"seq": 20, "label": "Rev B", "cannot": None}],
         "authors": ["Ada L"], "last_time": NOW - 600, "failing": {"25": ["Hole1"], "20": []}, "cannot": None, "nested_updates": None}
GEARBOX = {"document": "d3", "name": "Gearbox", "kind": "assembly", "components": ["Gear-1"],
           "pinned": {"seq": 3, "versions": []}, "head_seq": 9, "latest_version": None, "update": "edits", "changes": 6,
           "targets": [{"seq": 9, "label": "latest", "cannot": "latest uses this assembly: cannot update"}],
           "authors": [], "last_time": NOW - 60, "failing": {}, "cannot": "latest uses this assembly: cannot update",
           "nested_updates": 2}
COMPS = [comp("Mount-1", cloud("d1", 41, update="edits")), comp("Mount-2", cloud("d1", 41, update="edits")),
         comp("Plate-1", cloud("d2", 12, update="version")), comp("Gear-1", cloud("d3", 3, update="edits"), subassembly=True)]


def open_review(page, docs):
    page.evaluate("(docs) => { window.STUB.collab_updates = {as_of: null, documents: docs}; }", docs)
    page.click("#asmcloud .ac-review")
    page.wait_for_function("T.open() && T.title() === 'Newer changes'")


def test_review_lists_each_document_as_in_the_sketch(page, show):
    show(COMPS, BANNER)
    open_review(page, [MOUNT, PLATE, GEARBOX])
    mount = page.inner_text(".ar-row[data-doc='d1']").replace("\n", " ")
    assert "Motor mount" in mount and "Rev A (seq 41)" in mount and "latest (seq 58)" in mount
    assert "17 changes" in mount and "by AL, SK" in mount and "2 h ago" in mount
    assert "⚠ 1 mate would fail: Concentric3" in mount
    assert page.query_selector(".ar-row[data-doc='d1'] .ar-hist") is not None
    plate = page.inner_text(".ar-row[data-doc='d2']").replace("\n", " ")
    assert "seq 12" in plate and "⚠ 1 mate would fail: Hole1" in plate
    gear = page.inner_text(".ar-row[data-doc='d3']").replace("\n", " ")
    assert "latest uses this assembly: cannot update" in gear
    assert page.is_disabled(".ar-row[data-doc='d3'] .ar-check") and not page.is_checked(".ar-row[data-doc='d3'] .ar-check")
    assert page.is_checked(".ar-row[data-doc='d1'] .ar-check") and page.is_checked(".ar-row[data-doc='d2'] .ar-check")
    # the target dropdown offers the latest and the latest named version; choosing one changes the mate line
    assert page.eval_on_selector_all(".ar-row[data-doc='d2'] .ar-target option", "(o) => o.map((x) => x.textContent)") == \
        ["latest (seq 25)", "Rev B (seq 20)"]
    page.select_option(".ar-row[data-doc='d2'] .ar-target", label="Rev B (seq 20)")
    assert "✓ all mates still resolve" in page.inner_text(".ar-row[data-doc='d2']").replace("\n", " ")
    assert page.inner_text("#modal-box .mb-foot .primary") == "Update 3 components"


def test_review_updates_the_checked_components(page, show):
    show(COMPS, BANNER)
    open_review(page, [MOUNT, PLATE, GEARBOX])
    page.uncheck(".ar-row[data-doc='d2'] .ar-check")
    assert page.inner_text("#modal-box .mb-foot .primary") == "Update 2 components"
    page.evaluate("() => { window.STUB.collab_update = {updated: ['Mount-1', 'Mount-2'], failing_mates: ['Concentric3']}; }")
    page.evaluate("T.ok()")
    page.wait_for_function("window.CALLS.some((c) => c.name === 'collab_update')")
    assert calls(page, "collab_update") == [{"components": ["Mount-1", "Mount-2"], "target": "latest"}]


def test_review_updates_a_row_to_its_chosen_version(page, show):
    show(COMPS, BANNER)
    open_review(page, [PLATE])
    page.select_option(".ar-row[data-doc='d2'] .ar-target", label="Rev B (seq 20)")
    page.evaluate("() => { window.STUB.collab_update = {updated: ['Plate-1'], failing_mates: []}; }")
    page.evaluate("T.ok()")
    page.wait_for_function("window.CALLS.some((c) => c.name === 'collab_update')")
    assert calls(page, "collab_update") == [{"components": ["Plate-1"], "target": 20}]


def test_review_history_asks_for_the_changes_between_the_pin_and_the_target(page, show):
    show(COMPS, BANNER)
    open_review(page, [MOUNT])
    page.evaluate("""() => { window.STUB.collab_history = {document_id: 'd1', seq: null, versions: [], history: [
        {seq: 57, author: {id: 'u1', name: 'Ada L'}, time: %s, command: 'extrude'}]}; }""" % (NOW - 100))
    page.click(".ar-row[data-doc='d1'] .ar-hist")
    page.wait_for_function("T.open() && T.title().startsWith('History')")
    assert calls(page, "collab_history") == [{"document_id": "d1", "after": 41, "before": 59, "limit": 500}]
    assert "extrude" in page.evaluate("T.text()") and "Ada L" in page.evaluate("T.text()")


def test_update_all_updates_at_once_when_no_mate_would_fail(page, show):
    show(COMPS, BANNER)
    page.evaluate("""(docs) => { window.STUB.collab_updates = {as_of: null, documents: docs};
                                 window.STUB.collab_update = {updated: ['Plate-1'], failing_mates: []}; }""",
                  [{**PLATE, "failing": {"25": [], "20": []}}])
    page.click("#asmcloud .ac-all")
    page.wait_for_function("window.CALLS.some((c) => c.name === 'collab_update')")
    assert calls(page, "collab_update") == [{"components": ["Plate-1"], "target": "latest"}]
    assert not page.evaluate("T.open()")


def test_update_all_asks_first_when_mates_would_fail(page, show):
    show(COMPS, BANNER)
    page.evaluate("""(docs) => { window.STUB.collab_updates = {as_of: null, documents: docs};
                                 window.STUB.collab_update = {updated: ['Mount-1', 'Mount-2'], failing_mates: ['Concentric3']}; }""", [MOUNT])
    page.click("#asmcloud .ac-all")
    page.wait_for_function("T.open()")
    assert "Concentric3" in page.evaluate("T.text()")
    assert calls(page, "collab_update") == []
    page.evaluate("T.ok()")
    page.wait_for_function("window.CALLS.some((c) => c.name === 'collab_update')")
    assert calls(page, "collab_update") == [{"components": ["Mount-1", "Mount-2"], "target": "latest"}]


def test_a_mate_openswx_cannot_use_shows_failing_without_edits(page, show):
    show([comp("Plate-1", cloud("d1"), fixed=True)], None)
    page.evaluate("""() => { window.app.model.mates = [{id: 'm9', name: 'm9', type: null, error: true, malformed: true}];
        window.app.renderTree(); }""")
    row = page.locator("#tree .t-row.error:has-text('m9')")
    assert row.count() == 1 and "cannot use" in row.locator(".badge").get_attribute("title")
    row.click(button="right")
    for item in ("Edit Feature", "Flip Alignment", "Edit Value"):
        assert not page.locator(f"#ctxmenu .cx-item:has-text('{item}')").is_visible()


def test_motion_study_leaves_out_a_mate_openswx_cannot_use(page, show):
    show([comp("Plate-1", cloud("d1"), fixed=True)], None)
    page.evaluate("""() => { window.app.model.mates = [
        {id: 'm9', name: 'Distance9', type: 'distance', error: true, malformed: true},
        {id: 'm1', name: 'Distance1', type: 'distance', value: 5, a: {component: 'Plate-1'}, b: {component: 'Plate-1'}}];
        window.app.motionDialog(); }""")
    page.wait_for_selector("#mom")
    assert page.eval_on_selector_all("#mom option", "(r) => r.map((o) => o.value)") == ["Distance1"]
    page.evaluate("document.querySelector('#modal').classList.add('hidden')")


# ------------------------------------------------------------------------------------------------ insert from the Cloud


DOCS = {"documents": [
    {"id": "p1", "name": "Bolt", "kind": "part", "project_id": "pr1", "project": "Hardware", "path": "Hardware › Fasteners",
     "seq": 4, "kept": True},
    {"id": "g1", "name": "Gearbox", "kind": "assembly", "project_id": "pr1", "project": "Hardware", "path": "Hardware",
     "seq": 9, "kept": False}], "offline": False, "here_only": False, "failed": []}


def test_insert_component_lists_the_cloud_and_refuses_a_local_file(page, show):
    show([], None)
    page.evaluate("(d) => { window.STUB.collab_insertable = d; window.STUB.collab_fetch_state = {document_id: 'p1', seq: 4}; "
                  "window.STUB.insert_component = {component: 'Bolt-1'}; }", DOCS)
    page.evaluate("window.app.insertComponentDialog()")
    page.wait_for_selector(".ai-doc[data-id='p1']")
    assert "Hardware › Fasteners" in page.inner_text(".ai-doc[data-id='p1']")
    assert "Gearbox" in page.inner_text(".ai-doc[data-id='g1']")
    assert page.query_selector("#compfile") is None
    assert "a local part cannot go into a cloud assembly: move it to the Cloud first" in page.evaluate("T.text()")
    # an empty assembly places the first component at the origin: fetched, then inserted pinned to its latest state
    page.click(".ai-doc[data-id='p1']")
    page.wait_for_function("window.CALLS.some((c) => c.name === 'insert_component')")
    assert calls(page, "collab_fetch_state") == [{"document_id": "p1"}]  # (the latest now, not as listed)
    assert calls(page, "insert_component") == [{"document_id": "p1", "seq": 4, "position": [0, 0, 0]}]


def test_replace_component_offers_the_cloud_list(page, show):
    show([comp("A&B-1", cloud("d1"), fixed=True)], None)
    page.evaluate("(d) => { window.STUB.collab_insertable = d; window.STUB.collab_fetch_state = {document_id: 'p1', seq: 4}; "
                  "window.STUB.replace_component = {replaced: ['Plate-1']}; }", DOCS)
    page.click("#tree .t-row[data-component='A&B-1']", button="right")
    page.click("#ctxmenu .cx-item:has-text('Replace Component')")
    page.wait_for_selector(".ai-doc[data-id='p1']")
    assert page.query_selector("#rcs") is None and page.query_selector("#comppos") is None
    assert "Replace A&B-1 from the Cloud" in page.inner_text("#modal")  # (escaped once, by modal())
    page.check("#rca")
    page.click(".ai-doc[data-id='p1']")
    page.wait_for_function("window.CALLS.some((c) => c.name === 'replace_component')")
    assert calls(page, "collab_fetch_state") == [{"document_id": "p1"}]  # (the latest now, not as listed)
    assert calls(page, "replace_component") == [{"name": "A&B-1", "document_id": "p1", "seq": 4, "all_instances": True}]


def test_insert_component_offline_says_only_this_computers_parts_are_listed(page, show):
    show([], None, online=False)
    page.evaluate("""() => { window.STUB.collab_insertable = {documents: [{id: 'p1', name: 'Bolt', kind: 'part', project_id: 'pr1',
        project: 'Hardware', path: 'Hardware', seq: 4, kept: true}], offline: true, here_only: true, failed: [],
        note: 'cannot reach the server: from what is on this computer only'}; }""")
    page.evaluate("window.app.insertComponentDialog()")
    page.wait_for_selector(".ai-doc[data-id='p1']")
    assert "from what is on this computer only" in page.evaluate("T.text()")


# ------------------------------------------------------------------------------------------------ dragging


def test_dragging_a_component_locks_it_then_moves_it_then_lets_go(page, show):
    show([comp("Plate-1", cloud("d2", 12))], None)
    page.evaluate("""() => { window.STUB.collab_lock = {granted: ['Plate-1'], denied: {}};
                            window.STUB.collab_unlock = {released: ['Plate-1']}; window.STUB.move_component = {}; }""")
    page.evaluate("""async () => {
        const a = window.app; a.startCompDrag({x: 10, y: 10}, {id: 'Plate-1/Face0'});
        a.moveCompDrag({x: 90, y: 60}); await a.endCompDrag();
    }""")
    names = page.evaluate("window.CALLS.map((c) => c.name)")
    assert names == ["collab_lock", "move_component", "collab_unlock"], names
    assert calls(page, "collab_lock")[0]["features"] == ["Plate-1"] and calls(page, "collab_lock")[0]["document"] == "a1"
    assert calls(page, "collab_unlock")[0]["features"] == ["Plate-1"]


def test_a_component_someone_else_holds_is_not_moved(page, show):
    show([comp("Plate-1", cloud("d2", 12))], None)
    page.evaluate("""() => { window.STUB.collab_lock = {granted: [], denied: {'Plate-1': 'Sam'}};
                            window.STUB.collab_unlock = {released: []}; window.STUB.move_component = {}; }""")
    page.evaluate("""async () => {
        const a = window.app; a.startCompDrag({x: 10, y: 10}, {id: 'Plate-1/Face0'});
        a.moveCompDrag({x: 90, y: 60}); await a.endCompDrag();
    }""")
    assert page.evaluate("window.CALLS.map((c) => c.name)") == ["collab_lock"]
    assert "Sam" in page.inner_text("#toasts")


def test_share_on_a_local_assembly_asks_about_changed_files_then_shares(page, show):
    page.evaluate("""() => {
        window.STUB.collab_projects = {orgs: [{id: 'o1', name: 'Robotics', projects: [{id: 'pr1', name: 'Rover', role: 'owner'}]}]};
        window.STUB.collab_enable = (a) => a.changed_files ? {shared: true, name: 'Cart', project: 'Rover'}
            : {needs: 'changed_files', shared: false, changed: [
                {path: 'C:/docs/Arm.oswasm', name: 'Arm', kind: 'assembly', doc_id: 'd9'},
                {path: 'C:/docs/Bolt.oswprt', name: 'Bolt', kind: 'part', doc_id: 'd8'}]};
    }""")
    page.evaluate("window.app.collabShareDialog()")
    page.wait_for_function("T.open() && T.title() === 'Share This Assembly'")
    page.evaluate("T.ok()")
    page.wait_for_function("T.open() && T.title() === 'Changed since copied'")
    text = page.evaluate("T.text()")
    assert "Arm.oswasm changed since it was copied to the Cloud as Arm." in text
    assert "Bolt.oswprt changed since it was copied to the Cloud as Bolt." in text
    assert "Use the cloud assembly" in text and "Upload this file as a new assembly" in text
    assert "Use the cloud part" in text and "Upload this file as a new part" in text
    page.click("#modal-box .mb-foot .btn:text-is('Continue')")  # (nothing picked yet: it stays)
    assert page.evaluate("T.open() && T.title()") == "Changed since copied"
    page.click("#modal-box input[name='fb-ch-0'][value='cloud']")
    page.click("#modal-box input[name='fb-ch-1'][value='upload']")
    page.click("#modal-box .mb-foot .btn:text-is('Continue')")
    page.wait_for_function("document.querySelector('#toasts').innerText.includes('is shared in')")
    enables = calls(page, "collab_enable")
    assert "changed_files" not in enables[0]
    assert enables[1]["changed_files"] == {"C:/docs/Arm.oswasm": "cloud", "C:/docs/Bolt.oswprt": "upload"}
    assert not page.evaluate("T.open()")


def share_stub(page, enable: str) -> None:
    page.evaluate("""(enable) => {
        window.CALLS.length = 0;
        window.STUB.collab_projects = {orgs: [{id: 'o1', name: 'Robotics', projects: [{id: 'pr1', name: 'Rover', role: 'owner'}]}]};
        window.STUB.collab_enable = eval(enable);
        document.querySelector('#toasts').replaceChildren();
    }""", enable)


def test_a_share_that_stopped_early_is_not_called_shared(page, show):
    share_stub(page, """(a) => ({shared: false, name: 'Cart', project: 'Rover', document_id: null,
        items: [{name: 'Cart', state: 'failed', reason: 'the server stopped answering'}, {name: 'Pin', state: 'ok'}]})""")
    page.evaluate("window.app.collabShareDialog()")
    page.wait_for_function("T.open() && T.title() === 'Share This Assembly'")
    page.evaluate("T.ok()")
    page.wait_for_function("document.querySelector('#toasts').innerText.includes('not shared yet')")
    text = page.inner_text("#toasts")
    assert "Cart: failed (the server stopped answering)" in text and "Pin: ok" not in text
    assert "is shared in" not in text
    page.evaluate("T.close()")


def test_cancel_in_the_changed_files_dialog_of_a_share_sends_no_second_enable(page, show):
    share_stub(page, """(a) => ({needs: 'changed_files', shared: false, changed: [
        {path: 'C:/docs/Arm.oswasm', name: 'Arm', kind: 'assembly', doc_id: 'd9'}]})""")
    page.evaluate("window.app.collabShareDialog()")
    page.wait_for_function("T.open() && T.title() === 'Share This Assembly'")
    page.evaluate("T.ok()")
    page.wait_for_function("T.open() && T.title() === 'Changed since copied'")
    page.click("#modal-box .mb-foot .btn:text-is('Cancel')")
    page.wait_for_function("!T.open() || T.title() !== 'Changed since copied'")
    assert len(calls(page, "collab_enable")) == 1
    assert "is shared in" not in page.inner_text("#toasts")
    page.evaluate("T.close()")


def test_a_denied_drag_stops_at_once(page, show):
    show([comp("Plate-1", cloud("d2", 12))], None)
    page.evaluate("""() => { window.STUB.collab_lock = {granted: [], denied: {'Plate-1': 'Sam'}};
                            window.STUB.collab_unlock = {released: []}; }""")
    page.evaluate("""async () => {
        const a = window.app; a.startCompDrag({x: 10, y: 10}, {id: 'Plate-1/Face0'});
        a.moveCompDrag({x: 90, y: 60}); await new Promise((r) => setTimeout(r, 50));
        window.DENIED = a.compDrag.denied; await a.endCompDrag();
    }""")
    assert page.evaluate("window.DENIED") is True
    assert "Sam" in page.inner_text("#toasts")


def test_review_shows_initials_and_a_failing_update_still_refreshes(page, show):
    show(COMPS, BANNER)
    open_review(page, [MOUNT, PLATE])
    assert "by AL, SK" in page.inner_text(".ar-row[data-doc='d1']").replace("\n", " ")
    page.select_option(".ar-row[data-doc='d2'] .ar-target", label="Rev B (seq 20)")
    page.evaluate("""() => { window.REFRESHED = 0; const r = window.app.refresh; window.app.refresh = async () => { window.REFRESHED++; };
        window.STUB.collab_update = (a) => { if (a.target === 20) throw new Error('x'); return {updated: a.components, failing_mates: []}; }; }""")
    page.evaluate("""() => { const api = window.app.api; window.app.api = async (p, b) => {
        if (b && b.name === 'collab_update' && b.args.target === 20) { window.CALLS.push({name: 'collab_update', args: b.args}); return {ok: false, error: 'refused'}; }
        return api(p, b); }; }""")
    page.evaluate("T.ok()")
    page.wait_for_function("window.REFRESHED > 0")
    assert len(calls(page, "collab_update")) == 2
    assert "refused" in page.inner_text("#toasts")
