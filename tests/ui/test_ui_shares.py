"""The question about network shares in a real browser: the user's own open, an AI agent's request, the file openswx was
started with, and the list in User Settings. The server runs in this process, so that the `share` fixture of the Python
tests stands in for the two shares: no test reaches a network. Needs Playwright, like test_ui_smoke.py."""

import json
import os
import socket
import threading
import time
import urllib.error
import urllib.request

import pytest

sync_api = pytest.importorskip("playwright.sync_api", reason="Playwright is not installed")
uvicorn = pytest.importorskip("uvicorn", reason="needs uvicorn")

from core_helpers import S  # noqa: E402
from test_network_shares import LIB, PARTS, _native_part, is_the_part_on_the_share, kit  # noqa: E402,F401
from test_stored_paths import HOST, OTHER, _saved_block, share  # noqa: E402,F401

from openswx.system import shareask, shares  # noqa: E402

TOKEN = "ui-shares-token-0123456789abcdefghijklmnopqrstuv"
PAGE_KEY = os.environ["OPENSWX_PAGE_KEY"]  # (set in conftest)
READY = 700  # ms after which a click on a question counts (QUIET in shares.js, and a little)
MARKUP = '<img src=x onerror="window.hacked=1">'

pytestmark = pytest.mark.usefixtures("share")


@pytest.fixture(scope="module")
def browser():
    with sync_api.sync_playwright() as p:
        try:
            b = p.chromium.launch()
        except Exception as exc:  # noqa: BLE001 - no browser binary on this machine
            pytest.skip(f"no browser to drive: {exc}")
        yield b
        b.close()


@pytest.fixture
def server(kit, monkeypatch):  # noqa: F811
    from openswx.server import web_server
    monkeypatch.setattr(web_server, "_UI_EVAL", True)
    S.APP.log.clear()  # (what the fixtures did is not news to the page)
    app = web_server.create_app(mount_mcp=False, token=TOKEN, page_key=PAGE_KEY)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error", lifespan="off"))
    thread = threading.Thread(target=srv.run, daemon=True)
    thread.start()
    for _ in range(200):
        if srv.started:
            break
        time.sleep(0.05)
    assert srv.started
    yield f"http://127.0.0.1:{port}"
    srv.should_exit = srv.force_exit = True
    thread.join(10)


@pytest.fixture
def new_page(browser, server):
    """Opens a page of its own (its own cookies, as a second window has); no page may end with a script error."""
    contexts, errors = [], []

    def make(**kw):
        ctx = browser.new_context(viewport={"width": 1280, "height": 760}, **kw)
        contexts.append(ctx)
        p = ctx.new_page()
        p.on("pageerror", lambda e: errors.append(str(e)))
        p.goto(f"{server}/?token={TOKEN}&page={PAGE_KEY}")
        p.wait_for_function("window.app && app.version >= 0 && app.netAsked")
        return p
    yield make
    for ctx in contexts:
        ctx.close()
    assert not errors, errors


@pytest.fixture
def page(new_page):
    return new_page()


@pytest.fixture
def agent(server):
    """What an AI agent sends: a command with the token alone."""
    def call(name, **args):
        req = urllib.request.Request(f"{server}/api/command", json.dumps({"name": name, "args": args}).encode(),
                                     {"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"})
        try:
            return json.loads(urllib.request.urlopen(req, timeout=30).read())
        except urllib.error.HTTPError as exc:
            return json.loads(exc.read())
    return call


@pytest.fixture
def two(tmp_path, share):  # noqa: F811
    """An assembly with a part on each of two shares; the second file's name is markup."""
    part = _saved_block(tmp_path / "Block.oswprt", 10)
    _saved_block(share.folder / "Block.oswprt", 20)
    f = tmp_path / "two.oswasm"
    f.write_text(json.dumps({"format": "openswx-assembly", "version": 1, "name": "two", "mates": [], "components": [
        {"name": f"Block-{i}", "part": part, "x": [0.0] * 6, "fixed": True, "file": file}
        for i, file in enumerate((HOST + "/Block.oswprt", OTHER + "/" + MARKUP.replace("/", "")), 1)]}), encoding="utf-8")
    share.touched.clear()
    return str(f)


def ask(page):
    box = page.locator("#ask-box")
    box.locator(".mb-foot button").first.wait_for()
    return box


def press(page, label):
    """A click on a button of the question, once clicks count."""
    page.wait_for_timeout(READY)
    page.locator("#ask-box").get_by_role("button", name=label, exact=True).click()


def closed(page):
    page.locator("#ask").wait_for(state="hidden")


def start_open(page, path):
    """The user opens `path`; the result is in window.done once it is settled."""
    page.evaluate("p => { window.done = undefined; app.openPath(p).then(ok => { window.done = ok; }); }", path)


def outcome(page):
    page.wait_for_function("window.done !== undefined")
    return page.evaluate("window.done")


def volume():
    return S.APP.asm.components[0].doc(S.APP.documents).body.volume


def toasts(page):
    return page.locator("#toasts .toast").all_inner_texts()


def requests():
    return S.call("network_share_requests", {}, "ui")["requests"]


def review(page):
    page.locator("#net-notice:not(.quiet)").wait_for()
    page.locator("#net-notice button").click()
    return ask(page)


# ------------------------------------------------------------------------------------------- the user's own open


@pytest.mark.parametrize("label,side", [("Load once", 20), ("Always allow", 20), ("Open without them", 10)])
def test_one_share_each_button(page, kit, share, label, side):  # noqa: F811
    start_open(page, kit)
    box = ask(page)
    text = box.inner_text()
    assert "kit.oswasm" in text and PARTS in text and "1 file: Block.oswprt" in text
    assert "sign-in details" in text and "only allow servers you know" in text and "agent" not in text
    assert box.get_by_role("button").all_inner_texts() == ["Open without them", "Load once", "Always allow", "Cancel"]
    assert share.touched == [] and "kit" not in S.APP.documents
    press(page, label)
    assert outcome(page) is True
    page.wait_for_function("app.model.name === 'kit'")
    assert volume() == pytest.approx(side ** 3)
    assert shares.allowed_path().exists() == (label == "Always allow") and bool(share.touched) == (side == 20)


@pytest.mark.parametrize("how", ["Escape", "Cancel"])
def test_closing_opens_nothing_and_says_nothing(page, kit, share, how):  # noqa: F811
    start_open(page, kit)
    ask(page)
    if how == "Escape":
        page.wait_for_timeout(READY)
        page.keyboard.press("Escape")
    else:
        press(page, "Cancel")
    assert outcome(page) is False
    closed(page)
    assert share.touched == [] and "kit" not in S.APP.documents and toasts(page) == []


def test_no_stray_key_or_early_click_answers(page, kit, share):  # noqa: F811
    start_open(page, kit)
    ask(page)
    assert page.evaluate("document.activeElement.id") == "ask-box"
    page.evaluate("document.querySelectorAll('#ask-box .mb-foot button').forEach(b => b.click())")  # (at once)
    page.keyboard.press("Escape")
    page.wait_for_timeout(READY)
    for key in ("Enter", "Space", "o", "l", "a", "y", "Control+s", "Delete", "ArrowDown"):
        page.keyboard.press(key)
    assert page.locator("#ask").is_visible() and share.touched == [] and page.evaluate("window.done") is None
    page.keyboard.press("Tab")
    assert page.evaluate("document.activeElement.textContent") == "Open without them"  # (the first stop allows nothing)
    page.keyboard.press("Tab")
    page.keyboard.press("Enter")  # Load once, chosen with the keyboard
    assert outcome(page) is True and volume() == pytest.approx(20 ** 3)


def test_a_press_begun_before_the_question_counts_is_no_answer(page, kit, share):  # noqa: F811
    start_open(page, kit)
    b = ask(page).get_by_role("button", name="Load once").bounding_box()
    page.mouse.move(b["x"] + 5, b["y"] + 5)
    page.mouse.down()
    page.wait_for_timeout(READY)
    page.mouse.up()
    page.wait_for_timeout(100)
    assert page.locator("#ask").is_visible() and share.touched == []


def test_several_shares_each_need_a_choice(page, two, share):  # noqa: F811
    start_open(page, two)
    box = ask(page)
    assert box.locator("fieldset").count() == 2 and box.locator("input:checked").count() == 0
    assert box.get_by_role("group", name=PARTS).count() == 1 and box.get_by_role("group", name=LIB).count() == 1
    assert box.locator("img").count() == 0 and "<img src=x" in box.inner_text()
    box.get_by_role("group", name=PARTS).get_by_label("Load once").check()
    press(page, "OK")
    lib = box.get_by_role("group", name=LIB)
    assert "Choose what to do" in lib.inner_text() and "Choose what to do" not in box.get_by_role("group", name=PARTS).inner_text()
    assert share.touched == [] and page.evaluate("document.activeElement.name") == "ask-1"
    lib.get_by_label("Open without them").check()
    press(page, "OK")
    assert outcome(page) is True and volume() == pytest.approx(20 ** 3)
    assert not any("other.invalid" in t for t in share.touched) and page.evaluate("window.hacked") is None


def test_a_further_share_is_asked_about_next(page, tmp_path, share):  # noqa: F811
    _saved_block(share.other / "Block.oswprt", 30)
    inner = _native_part(share.folder, "Inner", OTHER + "/Block.oswprt")
    f = tmp_path / "deep.oswasm"
    f.write_text(json.dumps({"format": "openswx-assembly", "version": 1, "name": "deep", "mates": [], "components": [
        {"name": "Inner-1", "part": json.loads(inner.read_text(encoding="utf-8")) | {"features": []}, "x": [0.0] * 6,
         "fixed": True, "file": HOST + "/Inner.oswprt"}]}), encoding="utf-8")
    share.touched.clear()
    start_open(page, str(f))
    ask(page)
    press(page, "Load once")
    page.locator("#ask-box", has_text="also needs files").wait_for()
    assert LIB in page.locator("#ask-box").inner_text() and not any("other.invalid" in t for t in share.touched)
    press(page, "Load once")
    assert outcome(page) is True and volume() == pytest.approx(30 ** 3)


def test_a_double_click_on_a_file_asks_once(page, kit):  # noqa: F811
    page.evaluate("p => { window.n = 0; for (const i of [1, 2]) app.openPath(p).then(() => { window.n++; }); }", kit)
    ask(page)
    press(page, "Open without them")
    page.wait_for_function("window.n === 2")
    assert not page.locator("#ask").is_visible()


# --------------------------------------------------------------------------------------- every way to open a file


def test_an_upload_asks(page, kit):  # noqa: F811
    page.set_input_files("#fileinput", kit)
    assert "kit" in ask(page).inner_text()
    press(page, "Open without them")
    page.wait_for_function("app.model.components?.length === 1")


def test_the_desktop_open_dialog_asks(page, kit):  # noqa: F811
    page.evaluate("p => { window.pywebview = {api: {pick_file: async () => ({path: p})}}; app.openFile(); }", kit)
    ask(page)
    press(page, "Load once")
    page.wait_for_function("app.model.name === 'kit'")
    page.evaluate("delete window.pywebview")
    assert volume() == pytest.approx(20 ** 3)


def test_the_file_browser_asks(page, kit, tmp_path, monkeypatch):  # noqa: F811
    from openswx.commands import files
    from openswx.files.local import Local
    monkeypatch.setattr(files, "_root", lambda root: Local(tmp_path, "local"))
    page.evaluate("() => { app.fbOpenEntry({root: 'local', key: 'kit.oswasm', name: 'kit.oswasm', kind: 'assembly', can: ['open']}); }")
    ask(page)
    press(page, "Load once")
    page.wait_for_function("app.model.name === 'kit'")
    assert volume() == pytest.approx(20 ** 3)


def test_inserting_goes_into_the_assembly_it_was_asked_for(page, kit, share):  # noqa: F811
    page.evaluate("async () => { await app.run('new_assembly', {name: 'Mine'}); }")
    page.evaluate("p => { app.insertComponent(p); }", kit)
    ask(page)
    S.call("new_part", {"name": "Agents"}, "agent")  # (another document comes up meanwhile)
    page.wait_for_function("app.model.name === 'Agents'")
    press(page, "Load once")
    page.wait_for_timeout(300)
    for _ in range(100):
        if S.APP.documents["Mine"].components:
            break
        time.sleep(0.05)
    assert len(S.APP.documents["Mine"].components) == 1 and share.touched


def test_replacing_keeps_the_dialog_when_the_question_is_closed(page, tmp_path, share):  # noqa: F811
    _saved_block(share.folder / "Block.oswprt", 20)
    part = str(_native_part(tmp_path, "Mine", HOST + "/Block.oswprt"))
    page.evaluate("p => app.run('new_assembly', {name: 'Rig'}).then(() => app.run('insert_component', {source: p}))",
                  str(tmp_path / "Block.oswprt"))
    page.wait_for_function("app.model.components?.length === 1")
    page.locator("#tree [data-component]").first.click(button="right")
    page.locator("#ctxmenu").get_by_text("Replace Component...").click()
    page.locator("#rcs").fill(part)
    share.touched.clear()
    page.locator("#modal-box .primary").click()
    ask(page)
    press(page, "Cancel")
    closed(page)
    assert page.locator("#rcs").input_value() == part and share.touched == []  # (the dialog and what was typed are still there)
    page.locator("#modal-box .primary").click()
    ask(page)
    press(page, "Load once")
    page.locator("#modal").wait_for(state="hidden")
    assert volume() == pytest.approx(20 ** 3)


def test_open_part_from_an_assembly_asks(page, kit, share):  # noqa: F811
    start_open(page, kit)
    ask(page)
    press(page, "Open without them")
    assert outcome(page) is True
    share.touched.clear()
    page.locator("#tree [data-component]").first.click(button="right")
    page.locator("#ctxmenu").get_by_text("Open Part", exact=True).click()
    ask(page)
    assert share.touched == []
    press(page, "Load once")
    page.wait_for_function("app.model.name === 'Block'")
    assert S.APP.active_doc.body.volume == pytest.approx(20 ** 3)


def test_a_recovered_document_asks_and_its_copy_stays_when_closed(new_page, tmp_path, monkeypatch):
    """A part with an Insert Part feature: there is no copy of the file it inserts."""
    from openswx.system import recovery
    file = str(_native_part(tmp_path, "host", HOST + "/Block.oswprt"))
    entries = [{"id": "x1", "name": "Left open", "kind": "part", "path": None, "file": file, "saved": 1}]
    monkeypatch.setattr(recovery, "recovered", lambda: entries)
    page = new_page()
    page.locator("#modal-box .primary").click()
    assert "Left open" in ask(page).inner_text()
    press(page, "Cancel")
    closed(page)
    assert os.path.exists(file) and "Left open" not in S.APP.documents and toasts(page) == []
    page.evaluate("app.checkRecovery()")
    page.locator("#modal-box .primary").click()
    ask(page)
    press(page, "Load once")
    page.wait_for_function("app.model.name === 'Left open'")
    assert S.APP.active_doc.body.volume == pytest.approx(20 ** 3)


def test_a_recovered_assembly_comes_back_with_its_autosaved_parts(new_page, kit, share, monkeypatch):  # noqa: F811
    from openswx.system import recovery
    entries = [{"id": "x1", "name": "Left open", "kind": "assembly", "path": None, "file": kit, "saved": 1}]
    monkeypatch.setattr(recovery, "recovered", lambda: entries)
    page = new_page()
    page.locator("#modal-box .primary").click()
    page.wait_for_function("app.model.name === 'Left open'")
    assert not page.locator("#ask").is_visible() and share.touched == [] and volume() == pytest.approx(10 ** 3)


@pytest.mark.parametrize("label", ["Load once", "Cancel"])
def test_a_check_out_asks(page, kit, monkeypatch, label):  # noqa: F811
    from openswx.commands.more import pdm
    monkeypatch.setattr(pdm, "_pdm", lambda work: {"name": "kit.oswasm", "path": kit, "version": 3})
    page.evaluate("() => { app.run('pdm_check_out', {name: 'kit.oswasm'}).then(r => { window.r = r.result; }); }")
    ask(page)
    press(page, label)
    page.wait_for_function("window.r")
    r = page.evaluate("window.r")
    assert (r["name"], r["version"]) == ("kit.oswasm", 3) and ("kit" in S.APP.documents) == (label == "Load once")
    assert toasts(page) == (["kit.oswasm is checked out, but not open"] if label == "Cancel" else [])


def test_a_sync_issues_copy_asks(page, kit, monkeypatch):  # noqa: F811
    commands = pytest.importorskip("openswx.collab.commands_collab")
    monkeypatch.setattr(commands, "_issue", lambda id: ("http://127.0.0.1", {"id": id, "kind": "refused", "copy": kit}))
    page.evaluate("() => { app.fbIssueOpen({id: 'i1'}); }")
    ask(page)
    press(page, "Load once")
    page.wait_for_function("app.model.name === 'kit'")
    assert volume() == pytest.approx(20 ** 3)


def test_the_design_library_inserts_and_asks(page, kit, monkeypatch):  # noqa: F811
    real = S.COMMANDS["list_design_library"]
    listed = {"folder": "Library", "features": [], "parts": [{"name": "kit", "path": kit}]}
    monkeypatch.setitem(S.COMMANDS, "list_design_library", {**real, "fn": lambda: listed})
    page.evaluate("app.run('new_assembly', {name: 'Mine'}).then(() => app.designLibraryDialog())")
    page.locator("#modal-box [data-lp]").click()
    ask(page)
    press(page, "Load once")
    page.locator("#modal").wait_for(state="hidden")
    assert len(S.APP.documents["Mine"].components) == 1


# ------------------------------------------------------------------------------------------------ an agent's request


def test_an_agents_question_waits_behind_a_notice(page, kit, agent):  # noqa: F811
    """Nothing is taken from the user: not the focus, not a click made as the notice appears, not the open dialog."""
    page.evaluate("app.modal('Mine', '<input id=\"typing\">', () => {})")
    page.locator("#typing").fill("half a")
    r = agent("open_part", path=kit)["result"]
    assert r["waiting_for"] == "user" and "has been asked in the openswx window" in r["message"]
    notice = page.locator("#net-notice")
    notice.wait_for()
    assert "quiet" in notice.get_attribute("class")
    assert notice.evaluate("n => getComputedStyle(n).pointerEvents") == "none"
    page.keyboard.type(" word")
    assert page.locator("#typing").input_value() == "half a word" and not page.locator("#ask").is_visible()
    box = review(page)
    text = box.inner_text()
    assert "An AI agent asked to open kit.oswasm" in text and PARTS in text and kit in text
    assert box.get_by_role("button").all_inner_texts() == ["Open without them", "Load once", "Always allow", "Refuse", "Not now"]
    page.evaluate("document.querySelectorAll('#ask-box .mb-foot button').forEach(b => b.click())")  # (too soon)
    page.wait_for_timeout(READY)
    page.keyboard.press("Enter")
    page.keyboard.press("Escape")
    closed(page)
    assert len(requests()) == 1 and notice.is_visible()  # (not answered: it stays within reach)
    assert page.locator("#typing").input_value() == "half a word" and page.locator("#modal").is_visible()
    assert page.evaluate("document.activeElement.id") == "typing"


def test_the_notice_covers_no_control_and_goes_with_a_server_that_forgot(page, kit, agent, monkeypatch):  # noqa: F811
    agent("open_part", path=kit)
    page.locator("#net-notice").wait_for()
    for _ in range(2):  # (the task pane closed, then open)
        page.evaluate("app.toast('Something else')")
        n, *others = [page.locator(s).last.bounding_box() for s in ("#net-notice", ".vcube", "#toasts .toast", "#taskpane")]
        for o in others:
            assert n["x"] + n["width"] <= o["x"] or n["y"] + n["height"] <= o["y"]
        page.locator('.tp-tab[data-pane="help"]').click()
    monkeypatch.setattr(shareask, "REVISION", [0])  # (openswx was started again: the page connects to it anew)
    monkeypatch.setattr(shareask, "_open", {})
    page.evaluate("app.connect()")
    page.locator("#net-notice").wait_for(state="detached")


def test_an_open_sketch_stays(page, kit, agent):  # noqa: F811
    page.evaluate("""async () => { await app.run('new_part', {name: 'Sk'}); await app.run('create_sketch', {plane: 'Front'});
        await app.enterSketch('Sketch1'); }""")
    page.wait_for_function("app.sk.active")
    agent("open_part", path=kit)
    review(page)
    press(page, "Refuse")
    closed(page)
    assert page.evaluate("app.sk.active && app.sk.name") == "Sketch1"


@pytest.mark.parametrize("label,side", [("Load once", 20), ("Always allow", 20), ("Open without them", 10), ("Refuse", None)])
def test_the_agent_hears_the_answer(page, kit, agent, label, side):  # noqa: F811
    agent("open_part", path=kit)
    review(page)
    press(page, label)
    closed(page)
    page.locator("#net-notice").wait_for(state="detached")
    assert requests() == [] and "kit" not in S.APP.documents  # (the agent opens it, not the page)
    assert toasts(page) == ["Refused: the agent cannot open kit.oswasm" if side is None else "The agent can go on with kit.oswasm"]
    again = agent("open_part", path=kit)
    if side is None:
        assert not again["ok"] and "the user refused" in again["error"]
    else:
        assert again["ok"] and "needs" not in again["result"] and volume() == pytest.approx(side ** 3)


@pytest.mark.parametrize("label", ["Allow for now", "Always allow", "Refuse"])
@pytest.mark.parametrize("name,does", [("open_part", "read"), ("save_part", "write")])
def test_a_path_an_agent_names_itself(page, share, agent, name, does, label):  # noqa: F811
    """The question says what the agent wants to do there, with the whole path; nothing is looked at before the answer."""
    _saved_block(share.folder / "Block.oswprt", 20)
    share.touched.clear()
    path = HOST + "/Block.oswprt"
    assert agent(name, path=path)["result"]["waiting_for"] == "user"
    page.locator("#net-notice").wait_for()
    assert f"An AI agent wants to {does} Block.oswprt on a network share." in page.locator("#net-notice").inner_text()
    box = review(page)
    text = box.inner_text()
    assert "An AI agent wants to use a network share" in text and f"{does.capitalize()} {path}" in text and PARTS in text
    assert box.get_by_role("button").all_inner_texts() == ["Allow for now", "Always allow", "Refuse", "Not now"]
    press(page, label)
    closed(page)
    assert share.touched == [] and requests() == []
    assert toasts(page)[-1:] == ["Refused: the agent cannot use Block.oswprt" if label == "Refuse" else "The agent can go on with Block.oswprt"]
    if label == "Refuse":
        assert "the user refused" in agent(name, path=path)["error"]
    elif name == "open_part":
        assert agent(name, path=path)["ok"] and "Block" in S.APP.documents


def test_the_paths_of_a_batch_are_text(page, share, agent):  # noqa: F811
    agent("batch", commands=[{"name": "import_file", "args": {"path": HOST + "/" + MARKUP.replace("/", "")}},
                             {"name": "export_file", "args": {"path": OTHER + "/a.step"}}])
    page.locator("#net-notice").wait_for()
    assert "read and write" in page.locator("#net-notice").inner_text()
    box = review(page)
    assert box.locator("img").count() == 0 and page.evaluate("window.hacked") is None
    assert [t.split()[0] for t in box.locator(".ask-path").all_inner_texts()] == ["Read", "Write"]
    assert box.locator("fieldset").count() == 2 and "Open without them" not in box.inner_text()
    assert box.evaluate("b => b.scrollWidth <= b.clientWidth")


def test_several_requests_wait_in_order(page, kit, two, agent):  # noqa: F811
    agent("open_part", path=kit)
    agent("open_part", path=two)
    page.locator("#net-notice", has_text="2 files").wait_for()
    assert "kit.oswasm" in review(page).inner_text()
    press(page, "Refuse")
    page.locator("#net-notice", has_text="two.oswasm").wait_for()
    box = review(page)
    assert box.locator("fieldset").count() == 2
    for g in box.locator("fieldset").all():
        g.get_by_label("Open without them").check()
    press(page, "OK")
    page.locator("#net-notice").wait_for(state="detached")
    assert requests() == [] and "needs" not in agent("open_part", path=two)["result"]


def test_answered_in_one_window_gone_from_the_other(page, new_page, kit, agent):  # noqa: F811
    other = new_page()
    agent("open_part", path=kit)
    review(other)
    review(page)
    press(page, "Refuse")
    closed(other)
    other.locator("#net-notice").wait_for(state="detached")
    assert toasts(other) == ["That question is closed: it was answered in another window, or the file has changed."]
    assert len(toasts(page)) == 1 and "Refused" in toasts(page)[0]


def test_an_answer_that_cannot_be_given_keeps_the_question(page, kit, agent):  # noqa: F811
    agent("open_part", path=kit)
    box = review(page)
    page.route("**/api/command", lambda r: r.abort())
    press(page, "Load once")
    box.locator(".ask-failed", has_text="not answering").wait_for()
    page.unroute("**/api/command")
    press(page, "Load once")
    closed(page)
    assert requests() == []


def test_names_are_text_and_a_long_share_is_shown_whole(page, tmp_path, share, agent):  # noqa: F811
    part = _saved_block(tmp_path / "Block.oswprt", 10)
    long = "//" + "a" * 60 + "." + "b" * 60 + ".invalid/" + "s" * 78 + "zz"
    f = tmp_path / "&lt;b&gt;'.oswasm"
    f.write_text(json.dumps({"format": "openswx-assembly", "version": 1, "name": "x", "mates": [], "components": [
        {"name": "A-1", "part": part, "x": [0.0] * 6, "file": long + "/" + MARKUP.replace("/", "")}]}), encoding="utf-8")
    share.touched.clear()
    agent("open_part", path=str(f))
    page.locator("#net-notice", has_text="&lt;b&gt;'.oswasm").wait_for()
    for width in (1280, 375):
        page.set_viewport_size({"width": width, "height": 760})
        box = review(page)
        assert long.replace("/", "\\") in box.inner_text() and "<img src=x" in box.inner_text() and box.locator("img").count() == 0
        fits = box.locator(".ask-name").evaluate("""n => { const r = n.getBoundingClientRect();
            return n.scrollWidth <= n.clientWidth && r.left >= 0 && r.right <= innerWidth; }""")
        assert fits and box.locator(".mb-foot").evaluate("f => f.scrollWidth <= f.clientWidth")
        press(page, "Not now")
        closed(page)
    assert page.evaluate("window.hacked") is None and share.touched == []


# --------------------------------------------------------------------------------- the file openswx was started with


@pytest.mark.parametrize("label", ["Load once", "Cancel"])
def test_the_file_openswx_starts_with(new_page, kit, label):  # noqa: F811
    shareask.at_start(kit, S.call("open_part", {"path": kit}, "ui"))
    page = new_page()
    text = ask(page).inner_text()
    assert "kit.oswasm uses files" in text and "agent" not in text
    press(page, label)
    closed(page)
    page.locator("#net-notice").wait_for(state="detached")
    if label == "Load once":
        page.wait_for_function("app.model.name === 'kit'")
    else:
        page.wait_for_function("app.api('/api/command', {name: 'network_share_requests', args: {}}).then(r => !r.result.requests.length)")
    assert requests() == [] and ("kit" in S.APP.documents) == (label == "Load once")


# -------------------------------------------------------------------------------------------------------- settings


def test_user_settings_lists_and_removes_a_share(page, kit):  # noqa: F811
    S.call("open_part", {"path": kit, "network_shares": {PARTS: "always"}}, "ui")
    shares.allow_always(LIB)
    page.evaluate("app.userSettingsDialog()")
    rows = page.locator("#modal-box .us-shares .us-root")
    rows.first.wait_for()
    assert [PARTS in t or LIB in t for t in rows.all_inner_texts()] == [True, True] and "always allowed" in rows.first.inner_text()
    page.get_by_role("button", name=f"Remove {PARTS}").click()
    assert rows.count() == 1 and LIB in rows.inner_text()
    page.locator("#modal-box .mb-foot .btn", has_text="Cancel").click()
    assert len(S.call("allowed_network_shares", {}, "ui")["shares"]) == 2  # (Cancel keeps it)
    page.evaluate("app.userSettingsDialog()")
    page.get_by_role("button", name=f"Remove {PARTS}").click()
    page.locator("#modal-box .mb-foot .primary").click()
    page.locator("#modal").wait_for(state="hidden")
    assert [s["share"] for s in S.call("allowed_network_shares", {}, "ui")["shares"]] == [LIB]


def _edit_part(page, component):
    """A right click on the component in the tree, and Edit Part."""
    page.locator("#tree .t-row", has_text=component).first.click(button="right")
    page.get_by_text("Edit Part (in context)", exact=True).click()
    page.wait_for_function("app.model?.in_context")


def _tab(page, name):
    page.locator("#doctabs").get_by_text(name, exact=True).click()
    page.wait_for_function("n => app.model?.name === n && !app.model.in_context", arg=name)


def _component(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)["components"][0]


def test_a_left_out_part_keeps_its_link_and_a_changed_one_says_where_it_went(page, kit, tmp_path):  # noqa: F811
    start_open(page, kit)
    ask(page)
    press(page, "Open without them")
    assert outcome(page)
    _edit_part(page, "Block-1")
    page.locator("#toasts .toast.warn", has_text="copy of the part stored in the assembly").wait_for()
    _tab(page, "kit")
    page.evaluate("app.save()")
    page.locator("#toasts .toast", has_text="Saved").first.wait_for()
    assert is_the_part_on_the_share(kit, _component(kit)["file"]) and not (tmp_path / "Block (2).oswprt").exists()
    page.evaluate("document.querySelectorAll('#toasts .toast').forEach(t => t.remove())")
    _edit_part(page, "Block-1")
    page.evaluate("app.run('edit_feature', { name: 'Boss-Extrude1', params: { depth: 7 } })")
    page.wait_for_function("app.model?.dirty")
    _tab(page, "kit")
    page.evaluate("app.save()")
    page.locator("#toasts .toast.warn", has_text="saved as a new part").wait_for()
    assert any("with Block (2).oswprt" in t for t in toasts(page))
    assert _component(kit)["file"] == "Block (2).oswprt"


def test_what_was_left_out_is_said_to_the_reader(page, kit, tmp_path, share):  # noqa: F811
    host = str(_native_part(tmp_path, "host", HOST + "/Block.oswprt"))
    for path, what in ((kit, "The part file of Block-1 was not loaded"), (host, "is missing from this part")):
        page.evaluate("document.querySelectorAll('#toasts .toast').forEach(t => t.remove())")
        start_open(page, path)
        ask(page)
        press(page, "Open without them")
        assert outcome(page)
        said = page.locator("#toasts .toast.warn", has_text=what).inner_text()
        assert "which you left out" in said and "choose Load once or Always allow" in said and "the user" not in said
