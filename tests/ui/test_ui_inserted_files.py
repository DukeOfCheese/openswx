"""Two questions about the files of inserted parts, by clicking in the page: whether the shape of a file that the user did
not choose goes into the Cloud, and what to do with a drive that answers slowly. The web server runs in this process, with
the made-up collaboration server of the Python tests. Needs Playwright, like test_ui_smoke.py."""

# ruff: noqa: F811 (fixtures are imported, then asked for by name)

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
pytest.importorskip("openswx_collab_core")
pytest.importorskip("httpx")
pytest.importorskip("msgpack")

from core_helpers import S  # noqa: E402
from test_collab_doc import _home  # noqa: E402, F401
from test_files_transfer import docs, events, net, server, trash  # noqa: E402, F401
from test_inserted_files_asked import received, shapes  # noqa: E402
from test_inserted_shapes import cube_file, go_cloud, host  # noqa: E402

from openswx.system import insertask, shares, slowdrives  # noqa: E402

TOKEN = "ui-inserted-token-0123456789abcdefghijklmnopqrs"
PAGE_KEY = os.environ["OPENSWX_PAGE_KEY"]  # (set in conftest)
READY = 700  # ms after which a click on a question counts (QUIET in shares.js, and a little)
MARKUP = "<img src=x onerror=window.hacked=1>"


@pytest.fixture(scope="module")
def browser():
    with sync_api.sync_playwright() as p:
        try:
            b = p.chromium.launch()
        except Exception as exc:  # noqa: BLE001 - no browser binary on this machine
            pytest.skip(f"no browser to drive: {exc}")
        yield b
        b.close()


@pytest.fixture(autouse=True)
def _as_at_the_start(_home, monkeypatch):
    monkeypatch.setattr(shares, "_inserted", set())
    insertask.reset()
    slowdrives.reset()
    yield
    insertask.reset()
    slowdrives.reset()


@pytest.fixture
def web(server, trash, net):
    from openswx.server import web_server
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
def new_page(browser, web):
    contexts, errors = [], []

    def make():
        ctx = browser.new_context(viewport={"width": 1280, "height": 760})
        contexts.append(ctx)
        p = ctx.new_page()
        p.on("pageerror", lambda e: errors.append(str(e)))
        p.goto(f"{web}/?token={TOKEN}&page={PAGE_KEY}")
        p.wait_for_function("window.app && app.version >= 0 && app.netAsked")
        return p
    yield make
    for ctx in contexts:
        ctx.close()
    assert not errors, errors


@pytest.fixture
def page(new_page):
    return new_page()


def agent(web, name, **args):
    req = urllib.request.Request(f"{web}/api/command", json.dumps({"name": name, "args": args}).encode(),
                                 {"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"})
    return json.loads(urllib.request.urlopen(req, timeout=30).read())


def ask(page):
    box = page.locator("#ask-box")
    box.locator(".mb-foot button").first.wait_for()
    return box


def press(page, label):
    page.wait_for_timeout(READY)
    page.locator("#ask-box").get_by_role("button", name=label, exact=True).click()


def notice(page, label=None):
    n = page.locator("#net-notice:not(.quiet)")
    n.wait_for()
    text = n.inner_text()
    if label:
        n.get_by_role("button", name=label, exact=True).click()
    return text


def start(page, js, *args):
    """Runs `js` (an async function of the page) as an action of the user; window.done is true once it is over."""
    page.evaluate("([js, args]) => { window.done = false; (0, eval)(js)(...args).catch(() => {}).then(() => { window.done = true; }); }",
                  [js, list(args)])


def over(page):
    page.wait_for_function("window.done")


def shown(page, doc):
    """Waits until the page shows the open part `doc` itself: one of an earlier test can have the same name."""
    page.wait_for_function("(id) => app.model.open_id === id", arg=S.open_id(doc))


def copy(page, key):
    start(page, """(key) => app.fbTransfer({root: "local", key, name: key, kind: "part"}, {root: "cloud", key: "project:p1", name: "P1"}, "move")""", key)


# ------------------------------------------------------------------------------------------- shapes into the Cloud


@pytest.mark.parametrize("label", ["Upload its shape", "Go without it", "Cancel"])
def test_moving_a_part_in(page, server, docs, tmp_path, label):
    secret = cube_file(tmp_path / "a & b" / "Secret & co.oswprt")
    received(docs / "Plate.oswprt", secret)
    copy(page, "Plate.oswprt")
    box = ask(page)
    text = box.inner_text()
    assert "Secret & co.oswprt" in text and str(secret.parent) in text and "used by Insert Part1 in Plate" in text
    assert "in the project " in text and "for everyone who can open the part" in text and "until you use Update from File" in text and "agent" not in text
    assert "If you upload it, that counts for this part from now on, also in another project." in text
    assert box.get_by_role("button").all_inner_texts() == ["Upload its shape", "Go without it", "Cancel"]
    assert server.contents == {}
    press(page, label)
    over(page)
    if label == "Cancel":
        assert server.contents == {} and (docs / "Plate.oswprt").exists() and insertask._open == {}
        assert page.locator("#toasts .toast.err").count() == 0
        return
    assert shapes(server) == {"Plate": [label == "Upload its shape"]}
    warned = "\n".join(page.locator("#toasts .toast.warn").all_inner_texts())
    assert ("has no shape in the cloud part" in warned) == (label == "Go without it")


def test_names_are_shown_as_text(page):
    """A file name with markup in it, which some systems allow; the question is given to the page directly."""
    page.evaluate("""(m) => { app.askInserted({id: "x", without: true, parts: [m, "P2"], files: [
        {name: m, path: "/x/" + m + "/f.oswprt", used: [m]}, {name: "B", path: "/x/B", used: ["Insert Part1 in Mid"]}]}); }""", MARKUP)
    box = ask(page)
    assert MARKUP in box.inner_text() and box.locator("img").count() == 0
    assert "stays out as a whole" in box.inner_text()
    assert box.get_by_role("button").all_inner_texts() == ["Upload their shapes", "Go without them", "Cancel"]
    press(page, "Cancel")
    page.evaluate("(m) => app.insertedRequests([{id: 'y', without: true, parts: [m], files: [{name: m, path: m, used: [m]}]}])", MARKUP)
    assert MARKUP in notice(page) and page.locator("#net-notice img").count() == 0
    page.evaluate("app.insertedRequests([])")
    page.evaluate("(m) => app.slowDrives([{drive: m, seconds: 2, check: null}, {drive: m, seconds: 2, check: 'rebuild'}])", MARKUP)
    assert MARKUP in notice(page) and page.locator("#net-notice img").count() == 0
    assert MARKUP in page.locator("#sb-slow").inner_text() and page.locator("#sb-slow img").count() == 0
    assert page.evaluate("window.hacked") is None


def test_move_to_cloud_on_the_open_part(page, server, docs, tmp_path):
    received(docs / "Plate.oswprt", cube_file(tmp_path / "Secret.oswprt"))
    S.call("open_part", {"path": str(docs / "Plate.oswprt")}, "ui")
    shown(page, S.APP.doc)
    start(page, """() => app.run("collab_enable", {project: "p1"})""")
    ask(page)
    press(page, "Upload its shape")
    over(page)
    assert shapes(server) == {"Plate": [True]}


def test_a_received_file_into_a_cloud_part(page, net, tmp_path):
    mid = received(tmp_path / "Mid.oswprt", cube_file(tmp_path / "Secret.oswprt"))
    doc = host()
    go_cloud(net)
    shown(page, doc)
    insert = """(path) => app.run("insert_part", {path, merge: false})"""
    start(page, insert, str(mid))
    box = ask(page)
    assert "used by Insert Part1 in Mid.oswprt" in box.inner_text()
    assert box.get_by_role("button").all_inner_texts() == ["Upload its shape", "Cancel"]
    press(page, "Cancel")
    over(page)
    assert len(doc.features) == 2
    start(page, insert, str(mid))
    ask(page)
    press(page, "Upload its shape")
    over(page)
    assert len(doc.features) == 3


def test_cancel_in_the_panel_leaves_it_open(page, net, tmp_path):
    mid = received(tmp_path / "Mid.oswprt", cube_file(tmp_path / "Secret.oswprt"))
    doc = host()
    go_cloud(net)
    shown(page, doc)
    page.evaluate("app.feature('insert_part')")
    page.wait_for_function("app.pm.active")
    start(page, "(path) => app.pmOK({path, merge: false})", str(mid))
    ask(page)
    press(page, "Cancel")
    over(page)
    assert page.evaluate("app.pm.active") and "Error" not in page.locator("#pm").inner_text()
    assert page.locator("#toasts .toast.err").count() == 0 and len(doc.features) == 2


@pytest.mark.parametrize("label", ["Upload its shape", "Go without it", "Refuse", "Not now"])
def test_an_agents_request(page, new_page, web, server, docs, tmp_path, label):
    received(docs / "Plate.oswprt", cube_file(tmp_path / "Secret.oswprt"))
    args = {"root": "local", "key": "Plate.oswprt", "to_root": "cloud", "to_key": "project:p1"}
    assert agent(web, "files_copy", **args)["result"]["waiting_for"] == "user"
    other = new_page()  # (opened after the request)
    assert "An AI agent wants to store the shape of Secret.oswprt in the Cloud" in notice(other)
    notice(page, "Review")
    assert "An AI agent wants to store" in ask(page).inner_text()
    press(page, label)
    page.locator("#ask").wait_for(state="hidden")
    if label == "Not now":
        assert "Secret.oswprt" in notice(page)
        return
    for p in (page, other):
        p.wait_for_function("!document.querySelector('#net-notice')")
    if label == "Refuse":
        with pytest.raises(urllib.error.HTTPError) as refused:
            agent(web, "files_copy", **args)
        assert b"the user refused" in refused.value.read() and server.contents == {}
        return
    agent(web, "files_copy", **args)
    assert shapes(server) == {"Plate": [label == "Upload its shape"]}


# ----------------------------------------------------------------------------------------------- slow drives


def slow(*names, seconds=2.34):
    w = slowdrives.Watch()
    w.took = dict.fromkeys(names, seconds)
    w.done()


def checks():
    return {d["drive"]: d["check"] for d in slowdrives.listed()}


def test_a_slow_drive_and_the_way_back(page, new_page):
    share = "\\\\nas\\parts"
    slow(share)
    text = notice(page)
    assert share in text and "2.3 s" in text and "on every change" in text and "the version read last" in text and "click the drive in the status bar" in text
    assert page.locator("#net-notice button").all_inner_texts() == ["Keep checking", "Check only on Rebuild"]
    assert not page.locator("#sb-slow").is_visible() and checks() == {share: None}
    notice(page, "Check only on Rebuild")
    page.wait_for_function("!document.querySelector('#net-notice')")
    assert checks() == {share: "rebuild"} and "Click the drive in the status bar to go back" in page.locator("#toasts").inner_text()
    later = new_page()  # (shows it as well)
    for p in (page, later):
        p.locator("#sb-slow").wait_for()
        assert p.locator("#sb-slow").inner_text() == f"{share} is checked only on Rebuild"
    slow(share)  # (asked once)
    page.wait_for_timeout(400)
    assert page.locator("#net-notice").count() == 0
    page.locator("#sb-slow").click()
    for p in (page, later):
        p.locator("#sb-slow").wait_for(state="hidden")
    assert checks() == {share: "always"} and page.locator("#net-notice").count() == 0


def test_two_slow_drives_are_asked_about_one_after_the_other(page):
    slow("Y:", "Z:")
    assert "Y:" in notice(page, "Check only on Rebuild")
    page.wait_for_function("document.querySelector('#net-notice')?.innerText.includes('Z:')")
    notice(page, "Check only on Rebuild")
    page.wait_for_function("document.querySelector('#sb-slow').innerText === '2 drives are checked only on Rebuild'")
    page.locator("#sb-slow").click()
    page.locator("#sb-slow").wait_for(state="hidden")
    assert checks() == {"Y:": "always", "Z:": "always"}


def test_keep_checking_is_not_shown_in_the_status_bar(page):
    slow("Z:")
    notice(page, "Keep checking")
    page.wait_for_function("!document.querySelector('#net-notice')")
    assert checks() == {"Z:": "always"} and not page.locator("#sb-slow").is_visible()
