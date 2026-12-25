"""Libraries on the page: the "Library" box of the new-project dialogs, Insert Component from the Cloud listing the
libraries' parts first, "Used in…" and "Make a library" / "Make a project" in the file browser's menu, the copy a
used library offers instead of becoming a project, and Move to Cloud listing the libraries as targets.

The page is real and the collaboration server is faked on it: a command API that records what the page asks
(`window.CALLS`) and answers from `window.STUB` (as in test_ui_cloud_assembly.py). So this file runs without an
openswx-collab server program; it needs Playwright with Chromium.
"""

import contextlib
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
TOKEN = "ui-libraries-token-0123456789abcdefghijklmnopqrstuv"
PAGE_KEY = os.environ["OPENSWX_PAGE_KEY"]  # (set in conftest)

HELPERS = """
window.T = {
  open: () => !document.querySelector('#modal').classList.contains('hidden'),
  title: () => document.querySelector('#modal-box .mb-title').innerText,
  text: () => document.querySelector('#modal-box').innerText,
  close: () => document.querySelector('#modal').classList.add('hidden'),
  ok: () => document.querySelector('#modal-box .mb-foot .primary').click(),
  menu: () => [...document.querySelectorAll('#ctxmenu .cx-item')].map((e) => e.textContent.trim()),
  pick: (label) => [...document.querySelectorAll('#ctxmenu .cx-item')].find((e) => e.innerText.trim() === label).click(),
  calls: (name) => window.CALLS.filter((c) => c.name === name),
  entry: (o) => ({root: 'cloud', kind: 'folder', size: null, modified: null, online: [], sync: null, can: ['open'], ...o}),
};
window.CALLS = []; window.STUB = {};
"""

STUBBING = """
() => {
  if (window.REAL_API) return;
  window.REAL_API = window.app.api.bind(window.app);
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
def _page(server):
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
        page.evaluate(STUBBING)
        yield page
        assert errors == [], errors
        browser.close()


@pytest.fixture
def page(_page):
    _page.evaluate("() => { window.CALLS.length = 0; window.STUB = {}; T.close(); document.querySelector('#ctxmenu').classList.add('hidden'); }")
    return _page


def menu_for(page, entry):
    """The file browser's context menu for this entry (as a plain object)."""
    page.evaluate("(x) => window.app.fbMenu({clientX: 10, clientY: 10, preventDefault() {}}, T.entry(x))", entry)
    return page.evaluate("T.menu()")


PROJECT = {"key": "project:p1", "name": "Rover", "role": "owner", "can": ["open", "mkdir", "create"], "path": ["Robotics", "Rover"]}


def test_new_project_dialog_makes_a_library(page):
    page.evaluate("() => { window.STUB.collab_create_project = (a) => ({id: 'p9', name: a.name, org_id: 'o1', role: 'owner', kind: a.library ? 'library' : 'project'}); }")
    page.evaluate("window.app.collabNewProjectDialog({id: 'o1', name: 'Robotics'})")
    page.wait_for_selector("#cl-plib2")
    assert not page.is_checked("#cl-plib2")
    page.fill("#cl-pname2", "Fasteners")
    page.check("#cl-plib2")
    page.evaluate("T.ok()")
    page.wait_for_function("!T.open()")
    assert page.evaluate("T.calls('collab_create_project')") == [
        {"name": "collab_create_project", "args": {"name": "Fasteners", "org": "o1", "library": True}}]
    # unticked: a plain project, as before (no `library` sent)
    page.evaluate("window.app.collabNewProjectDialog({id: 'o1', name: 'Robotics'})")
    page.fill("#cl-pname2", "Rover")
    page.evaluate("T.ok()")
    page.wait_for_function("!T.open()")
    assert page.evaluate("T.calls('collab_create_project')[1].args") == {"name": "Rover", "org": "o1"}


@pytest.fixture
def refusal(monkeypatch):
    """What collab_create_project really answers when an older server makes a plain project for library=True
    (the command run against the fake older server of the Python tests), as the page's command result."""
    pytest.importorskip("openswx_collab_core")
    httpx = pytest.importorskip("httpx")
    sys.path.insert(0, str(ROOT / "tests"))
    try:
        from collab_fakes import SERVER, FakeServer
    finally:
        sys.path.remove(str(ROOT / "tests"))
    from openswx import session as S
    from openswx.collab import auth
    fake = FakeServer()
    mock = httpx.MockTransport(fake.handler)
    monkeypatch.setattr(auth, "server", lambda: SERVER)
    monkeypatch.setattr(auth, "token", lambda: "tok")
    monkeypatch.setattr(auth, "user", lambda: {"id": "u1", "name": "Ada"})
    monkeypatch.setattr(auth, "shared", lambda u=None, tok=None: contextlib.nullcontext(
        httpx.Client(base_url=u or SERVER, transport=mock)))
    got = S.collab_create_project(name="Fasteners", org="Robotics", library=True)
    assert got["library_refused"] is True
    return got


def stub_create(page, result):
    page.evaluate("""(r) => {
        const real = window.app.api;
        window.app.api = async (path, body) => body?.name === 'collab_create_project'
            ? (window.CALLS.push({name: body.name, args: body.args}), {ok: true, result: r}) : real(path, body);
        window.RESTORE_API = () => { window.app.api = real; };
    }""", result)


def test_new_project_dialog_closes_when_an_older_server_made_a_plain_project(page, refusal):
    stub_create(page, refusal)
    page.evaluate("window.app.collabNewProjectDialog({id: 'o1', name: 'Robotics'})")
    page.fill("#cl-pname2", "Fasteners")
    page.check("#cl-plib2")
    page.evaluate("T.ok()")
    page.wait_for_function("!T.open()")  # (closed: a second OK cannot make a second plain project)
    assert len(page.evaluate("T.calls('collab_create_project')")) == 1
    assert "does not know libraries" in page.evaluate("document.querySelector('#toasts').innerText")
    page.evaluate("window.RESTORE_API()")


def test_share_dialog_shares_into_the_plain_project_an_older_server_made(page, refusal):
    page.evaluate("""() => {
        window.STUB.collab_status = {available: true, server: 'http://x', signed_in: true};
        window.STUB.collab_projects = {orgs: [{id: 'o1', name: 'Robotics', projects: []}]};
        window.STUB.collab_enable = {shared: true, name: 'Part', project: 'Fasteners'};
    }""")
    stub_create(page, refusal)
    page.evaluate("window.app.collabShareDialog()")
    page.wait_for_selector("#cl-plib")
    page.select_option("#cl-proj", "__new")
    page.fill("#cl-pname", "Fasteners")
    page.check("#cl-plib")
    page.evaluate("T.ok()")
    page.wait_for_function("!T.open()")
    assert len(page.evaluate("T.calls('collab_create_project')")) == 1  # (no second project)
    assert page.evaluate("T.calls('collab_enable')[0].args.project") == refusal["id"]
    assert "does not know libraries" in page.evaluate("document.querySelector('#toasts').innerText")
    page.evaluate("window.RESTORE_API()")


def test_new_project_dialog_stays_open_on_another_error(page):
    page.evaluate("""() => {
        const real = window.app.api;
        window.app.api = async (path, body) => body?.name === 'collab_create_project'
            ? {ok: false, error: 'a project called that exists'} : real(path, body);
        window.RESTORE_API = () => { window.app.api = real; };
    }""")
    page.evaluate("window.app.collabNewProjectDialog({id: 'o1', name: 'Robotics'})")
    page.fill("#cl-pname2", "Fasteners")
    page.evaluate("T.ok()")
    page.wait_for_function("document.querySelector('#toasts').innerText.includes('exists')")
    assert page.evaluate("T.open()")
    page.evaluate("T.close(); window.RESTORE_API()")


def test_share_dialog_lists_only_projects_you_can_put_a_part_into(page):
    page.evaluate("""() => {
        window.STUB.collab_status = {available: true, server: 'http://x', signed_in: true};
        window.STUB.collab_projects = {orgs: [{id: 'o1', name: 'Robotics', projects: [
          {id: 'p1', name: 'Rover', role: 'owner', kind: 'project'},
          {id: 'p2', name: 'Fasteners', role: 'editor', kind: 'library'},
          {id: 'p3', name: 'Seals', role: 'viewer', kind: 'library'},
          {id: 'p4', name: 'Notes', role: 'viewer', kind: 'project'},
          {id: 'p5', name: 'Gaskets', role: null, kind: 'library'}]}, {id: 'o2', name: 'Elsewhere', projects: [
          {id: 'p6', name: 'Look only', role: 'viewer', kind: 'project'}]}]};
    }""")
    page.evaluate("window.app.collabShareDialog()")
    page.wait_for_selector("#cl-proj")
    assert page.evaluate("[...document.querySelectorAll('#cl-proj option')].map((o) => o.textContent)") == [
        "Rover (owner)", "Fasteners (library) (editor)", "New project..."]
    assert page.evaluate("[...document.querySelectorAll('#cl-proj optgroup')].map((o) => o.label)") == ["Robotics"]
    page.evaluate("T.close()")


def test_the_options_for_opening_still_list_view_only_projects(page):
    html = page.evaluate("window.app.collabProjectOptions([{id: 'o1', name: 'Robotics', projects: [{id: 'p3', name: 'Seals', role: 'viewer', kind: 'library'}]}])")
    assert "Seals (library) (viewer)" in html


def test_share_dialog_new_project_can_be_a_library(page):
    page.evaluate("""() => {
        window.STUB.collab_status = {available: true, server: 'http://x', signed_in: true};
        window.STUB.collab_projects = {orgs: [{id: 'o1', name: 'Robotics', projects: []}]};
        window.STUB.collab_create_project = (a) => ({id: 'p9', name: a.name});
        window.STUB.collab_enable = {shared: true, name: 'Part', project: 'Fasteners'};
    }""")
    page.evaluate("window.app.collabShareDialog()")
    page.wait_for_selector("#cl-plib")
    page.select_option("#cl-proj", "__new")
    page.fill("#cl-pname", "Fasteners")
    page.check("#cl-plib")
    page.evaluate("T.ok()")
    page.wait_for_function("!T.open()")
    assert page.evaluate("T.calls('collab_create_project')[0].args") == {"name": "Fasteners", "org": None, "library": True}


def test_insert_dialog_offers_libraries_first(page):
    docs = [
        {"id": "d1", "name": "Bracket", "kind": "part", "project": "Rover", "path": "Robotics › Rover", "seq": 3, "library": False},
        {"id": "d2", "name": "Bolt M5", "kind": "part", "project": "Fasteners", "path": "Robotics › Libraries › Fasteners", "seq": 1, "library": True},
        {"id": "d3", "name": "Nut M5", "kind": "part", "project": "Fasteners", "path": "Robotics › Libraries › Fasteners", "seq": 1, "library": True},
    ]
    # (collab_insertable lists the libraries' documents first; the dialog must also group them if the order is otherwise)
    page.evaluate("(d) => { window.STUB.collab_insertable = {documents: d}; }", [docs[0], docs[1], docs[2]])
    page.evaluate("window.app.asmCloudInsertDialog()")
    page.wait_for_selector(".ai-doc")
    heads = page.evaluate("[...document.querySelectorAll('.ai-head')].map((e) => e.textContent.trim())")
    assert heads == ["Libraries", "Other documents"]
    names = page.evaluate("[...document.querySelectorAll('.ai-doc')].map((e) => e.dataset.name)")
    assert names == ["Bolt M5", "Nut M5", "Bracket"]
    page.fill("#ai-filter", "nut")  # (the filter covers both; a group with nothing left goes)
    assert page.evaluate("[...document.querySelectorAll('.ai-doc:not(.hidden)')].map((e) => e.dataset.name)") == ["Nut M5"]
    assert page.evaluate("[...document.querySelectorAll('.ai-group:not(.hidden) .ai-head')].map((e) => e.textContent.trim())") == ["Libraries"]
    page.fill("#ai-filter", "bracket")
    assert page.evaluate("[...document.querySelectorAll('.ai-group:not(.hidden) .ai-head')].map((e) => e.textContent.trim())") == ["Other documents"]


def test_insert_dialog_without_libraries_has_no_headings(page):
    page.evaluate("() => { window.STUB.collab_insertable = {documents: [{id: 'd1', name: 'Bracket', kind: 'part', project: 'Rover', library: false}]}; }")
    page.evaluate("window.app.asmCloudInsertDialog()")
    page.wait_for_selector(".ai-doc")
    assert page.evaluate("document.querySelectorAll('.ai-head').length") == 0


def test_used_in_from_the_file_browser(page):
    doc = {"key": "doc:d2", "name": "Bolt M5", "kind": "part", "doc_id": "d2", "role": "editor", "can": ["open"]}
    page.evaluate("""() => { window.STUB.collab_used_in = {hidden: false, assemblies: [
        {id: 'a1', name: 'Rig <b>', project_id: 'p1', components: [{component: 'Bolt M5<1>', seq: 1}, {component: 'Bolt M5<2>', seq: 1}]}]}; }""")
    assert "Used in…" in menu_for(page, doc)
    page.evaluate("T.pick('Used in…')")
    page.wait_for_function("T.open() && T.text().includes('Rig')")
    assert page.evaluate("T.calls('collab_used_in')[0].args") == {"document_id": "d2"}
    assert "Rig <b>" in page.evaluate("T.text()") and page.evaluate("document.querySelectorAll('#modal-box .ui-row b').length") == 1  # (escaped: only the name's own tag)
    assert "Bolt M5<1>" in page.evaluate("T.text()")
    page.evaluate("T.close()")
    page.evaluate("() => { window.STUB.collab_used_in = {assemblies: [], hidden: false}; }")
    page.evaluate("window.app.fbUsedIn(T.entry({name: 'Bolt M5', doc_id: 'd2', key: 'doc:d2'}))")
    page.wait_for_function("T.open() && T.text().includes('No assembly you can open')")
    # (not offered on a project, a folder or a Local file)
    assert "Used in…" not in menu_for(page, {**PROJECT})
    assert "Used in…" not in menu_for(page, {"root": "local", "key": "a.oswprt", "name": "a.oswprt", "kind": "part", "can": ["open"]})


def test_owner_makes_a_project_a_library_from_the_file_browser(page):
    page.evaluate("(p) => { window.STUB.collab_set_library = (a) => ({id: a.project, name: 'Rover', kind: a.library ? 'library' : 'project', converted: true}); }", PROJECT)
    items = menu_for(page, PROJECT)
    assert "Make a library" in items and "Make a project" not in items
    page.evaluate("T.pick('Make a library')")
    page.wait_for_function("T.open() && T.title() === 'Make a library'")
    assert "Every member of the organisation will be able to view" in page.evaluate("T.text()")
    assert page.evaluate("T.calls('collab_set_library').length") == 0  # (asked first)
    page.click("#modal-box .mb-foot .primary")
    page.wait_for_function("T.calls('collab_set_library').length === 1")
    assert page.evaluate("T.calls('collab_set_library')[0].args") == {"project": "p1", "library": True}
    page.wait_for_function("document.querySelector('#toasts').innerText.includes('is now a library')")
    # a library offers the way back
    lib = {**PROJECT, "key": "project:p2", "library": True}
    items = menu_for(page, lib)
    assert "Make a project" in items and "Make a library" not in items
    page.evaluate("T.pick('Make a project')")
    page.wait_for_function("T.calls('collab_set_library').length === 2")
    assert page.evaluate("T.calls('collab_set_library')[1].args") == {"project": "p2", "library": False}


def test_cancelling_the_make_library_question_changes_nothing(page):
    page.evaluate("() => { window.STUB.collab_set_library = {id: 'p1', kind: 'library', converted: true}; }")
    menu_for(page, PROJECT)
    page.evaluate("T.pick('Make a library')")
    page.wait_for_function("T.open() && T.title() === 'Make a library'")
    page.click("#modal-box .mb-foot .btn:not(.primary)")
    page.wait_for_function("!T.open()")
    assert page.evaluate("T.calls('collab_set_library').length") == 0


@pytest.mark.parametrize("role", ["editor", "viewer", None])
def test_the_make_library_item_is_owners_only(page, role):
    assert not [i for i in menu_for(page, {**PROJECT, "role": role}) if i.startswith("Make a")]
    assert not [i for i in menu_for(page, {**PROJECT, "role": role, "library": True}) if i.startswith("Make a")]


def test_the_make_library_item_is_for_projects_only(page):
    doc = {"key": "doc:d1", "name": "Bracket", "kind": "part", "doc_id": "d1", "role": "owner", "can": ["open"]}
    folder = {"key": "folder:f1", "name": "Sub", "role": "owner", "can": ["open"]}
    libs = {"key": "libs:o1", "name": "Libraries", "role": "owner", "library": True, "can": ["open"]}
    for x in (doc, folder, libs):
        assert not [i for i in menu_for(page, x) if i.startswith("Make a")]


def test_make_a_project_of_a_used_library_offers_a_copy(page):
    lib = {**PROJECT, "key": "project:p2", "name": "Fasteners", "library": True}
    page.evaluate("""() => {
        window.STUB.collab_set_library = {converted: false, copy_instead: true, message: 'Used in: Rig (Rover)'};
        window.STUB.collab_copy_project = (a) => ({id: 'p7', from: a.project, name: a.name, org_id: 'o1', role: 'owner', kind: 'project', org_visible: true, documents: 3, folders: 1, pins_to_source: 2});
    }""")
    menu_for(page, lib)
    page.evaluate("T.pick('Make a project')")
    page.wait_for_function("T.open() && T.title() === 'Make a copy'")
    text = page.evaluate("T.text()")
    assert "Used in: Rig (Rover)" in text and "It stays a library for them." in text
    assert page.input_value("#fb-copyname") == "Fasteners (copy)"
    assert page.evaluate("[...document.querySelectorAll('#modal-box .mb-foot .btn')].map((b) => b.innerText)") == ["Make a copy", "Cancel"]
    assert page.evaluate("T.calls('collab_copy_project').length") == 0  # (nothing is copied before the click)
    page.fill("#fb-copyname", "Fasteners work")
    page.click("#modal-box .mb-foot .primary")
    page.wait_for_function("T.calls('collab_copy_project').length === 1")
    assert page.evaluate("T.calls('collab_copy_project')[0].args") == {"project": "p2", "name": "Fasteners work"}
    page.wait_for_function("document.querySelector('#toasts').innerText.includes('2 components still use the library')")
    assert page.evaluate("window.app.fbState().sel") == "project:p7"


def copy_toast(page, answer):
    lib = {**PROJECT, "key": "project:p2", "name": "Fasteners", "library": True}
    page.evaluate("""(a) => {
        window.STUB.collab_set_library = {converted: false, copy_instead: true, message: 'Used in: Rig'};
        window.STUB.collab_copy_project = () => a;
    }""", answer)
    menu_for(page, lib)
    page.evaluate("T.pick('Make a project')")
    page.wait_for_function("T.open() && T.title() === 'Make a copy'")
    page.click("#modal-box .mb-foot .primary")
    page.wait_for_function("T.calls('collab_copy_project').length === 1")
    page.wait_for_function("document.querySelector('#toasts').innerText.includes('is a project now')")
    return page.evaluate("document.querySelector('#toasts').lastElementChild.innerText")


COPY = {"id": "p7", "from": "p2", "name": "Fasteners (copy)", "org_id": "o1", "role": "owner", "kind": "project", "org_visible": True,
        "documents": 3, "folders": 1, "pins_to_source": 0}


@pytest.mark.parametrize("extra, said", [
    ({"pins_dropped": 0}, None),
    ({}, None),  # (an older server does not say)
    ({"pins_dropped": 1}, "1 component lost its part because it is in a project you cannot open"),
    ({"pins_dropped": 4}, "4 components lost their part because it is in a project you cannot open"),
    ({"pins_dropped": 2, "pins_to_source": 1}, "1 component still uses the library's older states; 2 components lost their part"),
])
def test_the_copy_says_how_many_components_lost_their_part(page, extra, said):
    toast = copy_toast(page, {**COPY, **extra})
    assert toast.startswith("Fasteners (copy) is a project now")
    if said is None:
        assert "lost" not in toast and toast.strip() == "Fasteners (copy) is a project now"
    else:
        assert said in toast


def test_a_project_name_with_html_is_shown_as_text_in_the_copy_toast(page):
    evil = "<img src=x onerror=window.PWNED=1>"
    toast = copy_toast(page, {**COPY, "name": evil, "pins_dropped": 1})
    assert evil in toast  # (as text)
    assert page.evaluate("document.querySelector('#toasts img') === null && window.PWNED === undefined")


def test_the_copy_dialog_cancels_and_needs_a_name(page):
    lib = {**PROJECT, "key": "project:p2", "name": "Fasteners", "library": True}
    page.evaluate("() => { window.STUB.collab_set_library = {converted: false, copy_instead: true, message: 'Used in: Rig'}; }")
    menu_for(page, lib)
    page.evaluate("T.pick('Make a project')")
    page.wait_for_function("T.open() && T.title() === 'Make a copy'")
    page.fill("#fb-copyname", "  ")
    page.click("#modal-box .mb-foot .primary")
    assert page.evaluate("T.open()")  # (a name is needed: the dialog stays)
    page.click("#modal-box .mb-foot .btn:not(.primary)")
    page.wait_for_function("!T.open()")
    assert page.evaluate("T.calls('collab_copy_project').length") == 0


def test_move_to_cloud_offers_libraries(page):
    org = {"root": "cloud", "key": "org:o1", "name": "Robotics", "kind": "folder", "role": "owner", "can": ["open"]}
    listings = {
        None: [org],
        "org:o1": [{"root": "cloud", "key": "libs:o1", "name": "Libraries", "kind": "folder", "library": True, "can": ["open"], "role": "owner"},
                   {"root": "cloud", "key": "project:p1", "name": "Rover", "kind": "folder", "role": "owner", "can": ["open", "mkdir", "create"]}],
        "libs:o1": [{"root": "cloud", "key": "project:p2", "name": "Fasteners", "kind": "folder", "library": True, "role": "owner", "can": ["open", "mkdir", "create"]},
                    {"root": "cloud", "key": "project:p3", "name": "Seals", "kind": "folder", "library": True, "role": "viewer", "can": ["open"]}],
    }
    page.evaluate("(l) => { window.STUB.files_list = (a) => ({entries: l[a.key ?? 'null'] || []}); }", {("null" if k is None else k): v for k, v in listings.items()})
    x = {"root": "local", "key": "a.oswprt", "name": "a.oswprt", "kind": "part", "can": ["open", "move"]}
    page.evaluate("(x) => window.app.fbPickTarget(T.entry(x))", x)
    page.wait_for_function("T.open() && document.querySelector('#fb-into')")
    options = page.evaluate("[...document.querySelectorAll('#fb-into option')].map((o) => o.textContent)")
    assert options == ["Robotics › Rover", "Robotics › Libraries › Fasteners"]  # (no "Libraries" itself; Seals is view only)


def test_library_entries_have_their_own_icon(page):
    assert page.evaluate("document.querySelector('#icons symbol#icon-library') !== null")
    page.evaluate("T.close()")
