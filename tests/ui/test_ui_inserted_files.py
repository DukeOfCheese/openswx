"""Two questions about the files of inserted parts, by clicking in the page: whether the shape of a file that the user did
not choose goes into the Cloud, and what to do with a drive that answers slowly. The web server runs in this process, with
the made-up collaboration server of the Python tests. Needs Playwright, like test_ui_smoke.py."""

# ruff: noqa: F811 (fixtures are imported, then asked for by name)

import json
import os
import shutil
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
from test_access_asked import signed_in_to_a_team  # noqa: E402
from test_collab_doc import _home  # noqa: E402, F401
from test_files_transfer import docs, events, net, server, trash  # noqa: E402, F401
from test_component_files_asked import COPY, SECRET, depths, rig  # noqa: E402
from test_files_asm_move import serve  # noqa: E402
from test_files_asm_plan import put_in  # noqa: E402
from test_inserted_files_asked import received, shapes  # noqa: E402
from test_inserted_shapes import cube_file, go_cloud, host  # noqa: E402

from openswx.collab import auth  # noqa: E402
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


@pytest.mark.parametrize("label", ["Upload them", "Go without them", "Cancel"])
def test_an_assembly_with_files_of_both_kinds(page, server, net, docs, tmp_path, label):
    """Copied by collab_enable: a component's file, and a file inserted in another component, in one question."""
    serve(server, net)
    secret = cube_file(tmp_path / "a & b" / "Secret & co.oswprt", SECRET)
    plate = received(docs / "Plate.oswprt", cube_file(tmp_path / "Other.oswprt"))
    S.call("open_part", {"path": str(put_in(rig(docs / "Rig.oswasm", secret, plate), plate))}, "ui")
    page.wait_for_function("app.model.name === 'Rig'")
    start(page, """() => app.run("collab_enable", {project: "p1"})""")
    box = ask(page)
    text = box.inner_text()
    assert "This puts these files into the project " in text and "for everyone who can open the assembly" in text
    assert str(secret.parent) in text and "used by Bolt-1 in Rig" in text and "used by Insert Part1 in Plate" in text
    assert text.count("the copy stored in the assembly is used") == 1
    assert "Without them, Insert Part1 in Plate has no shape in the Cloud until you use Update from File" in text
    assert "that counts for this assembly and its parts from now on" in text
    assert box.get_by_role("button").all_inner_texts() == ["Upload them", "Go without them", "Cancel"]
    press(page, label)
    over(page)
    assert page.locator("#ask-box").locator("button:visible").count() == 0
    if label == "Cancel":
        assert server.contents == {} and page.evaluate("app.model.name") == "Rig"
        return
    up = label == "Upload them"
    assert shapes(server)["Plate"] == [up] and (SECRET if up else COPY) in depths(server).values()


@pytest.mark.parametrize("copy,said", [("same", "is the same as this file"), ("none", "The assembly has no copy of it"),
                                       ("some", "Those that have none get no shape in the Cloud"),
                                       ("other", "Without it, the copy stored in the assembly is used. If you saved this assembly here, "
                                                 "that can be an earlier version of your file.")])
def test_what_stands_for_a_component_file(page, copy, said):
    page.evaluate("""(copy) => { app.askInserted({id: "x", without: true, parts: [], files: [
        {name: "B", path: "/x/B", used: ["B-1 in Rig"], kind: "component", copy}]}); }""", copy)
    box = ask(page)
    assert said in box.inner_text() and "Update from File" not in box.inner_text()
    assert box.get_by_role("button").all_inner_texts() == ["Upload it", "Go without it", "Cancel"]


def test_moving_an_assembly_asks_once(page, server, docs, tmp_path):
    """What the list of a move shows is not asked about again."""
    rig(docs / "Rig.oswasm", cube_file(tmp_path / "mine" / "Secret.oswprt", SECRET))
    start(page, """() => app.fbTransfer({root: "local", key: "Rig.oswasm", name: "Rig", kind: "assembly"}, {root: "cloud", key: "project:p1", name: "P1"}, "move")""")
    box = page.locator("#modal-box")
    box.get_by_role("button", name="Move", exact=True).wait_for()
    assert "Secret.oswprt; that file stays" in box.inner_text()
    box.get_by_role("button", name="Move", exact=True).click()
    over(page)
    assert list(depths(server).values()) == [SECRET]


def test_the_list_of_a_move_says_when_only_a_link_goes(page, server, docs):
    hidden = cube_file(docs / "Private" / "Hidden.oswprt", SECRET)
    rig(docs / "Box" / "Rig.oswasm", cube_file(docs / "Box" / "Nut.oswprt", 3.5))
    shutil.rmtree(docs / "Box" / "kept", ignore_errors=True)
    link = docs / "Box" / "L.oswprt"
    try:
        link.symlink_to(hidden)
    except OSError:
        pytest.skip("this system does not let the tests make links")
    start(page, """() => app.fbTransfer({root: "local", key: "Box", name: "Box", kind: "folder"}, {root: "cloud", key: "project:p1", name: "P1"}, "move")""")
    box = page.locator("#modal-box")
    box.get_by_role("button", name="Move", exact=True).wait_for()
    row = box.locator("tr", has_text=str(link)).inner_text()
    assert f"a link to {hidden}; that file stays" in row and "only the link goes to the recycle bin" in row and "file goes" not in row
    box.get_by_role("button", name="Move", exact=True).click()
    over(page)
    assert hidden.exists() and SECRET in depths(server).values()


@pytest.mark.parametrize("folder", [False, True])
def test_the_list_of_a_move_shows_each_path_and_what_goes_to_the_recycle_bin(page, server, docs, tmp_path, folder):
    nut, far = cube_file(docs / "Box" / "Parts" / "Nut & co.oswprt", 3.5), cube_file(tmp_path / "far" / "Far.oswprt", SECRET)
    asm = rig(docs / "Box" / "Jobs" / "Rig.oswasm", nut, far)
    shutil.rmtree(docs / "Box" / "kept")  # (what `rig` made the copies from)
    spare = cube_file(docs / "Box" / "Spare.oswprt", 6.5)
    x = {"root": "local", "key": "Box", "name": "Box", "kind": "folder"} if folder else {
        "root": "local", "key": "Box/Jobs/Rig.oswasm", "name": "Rig", "kind": "assembly"}
    start(page, """(x) => app.fbTransfer(x, {root: "cloud", key: "project:p1", name: "P1"}, "move")""", x)
    box = page.locator("#modal-box")
    box.get_by_role("button", name="Move", exact=True).wait_for()
    row = {f: box.locator("tr", has_text=str(f)).inner_text() for f in (asm, nut, far)}
    assert ["goes to the recycle bin" in row[f] for f in (asm, nut, far)] == [True, True, False]
    assert "that file stays" in row[far]
    assert box.locator("tr", has_text=str(spare)).count() == folder  # (no assembly uses it)
    table = box.locator("table.fb-moving")
    assert table.evaluate("(t) => t.scrollWidth <= t.closest('#modal-box').clientWidth")  # (long paths wrap)
    box.get_by_role("button", name="Move", exact=True).click()
    over(page)  # (nothing more was asked)
    assert depths(server)["Nut & co"] == 3.5 and depths(server)["Far"] == SECRET and far.exists() and not nut.exists()
    assert spare.exists() is not folder and ("Spare" in depths(server)) is folder


@pytest.mark.parametrize("label", ["Allow", "Go without it"])
def test_an_agents_move_asks_with_the_path_and_the_recycle_bin(page, web, server, docs, label):
    nut = cube_file(docs / "Private" / "Nut & co.oswprt", 3.5)
    rig(docs / "Jobs" / "Rig.oswasm", nut)
    args = {"root": "local", "key": "Jobs/Rig.oswasm", "to_root": "cloud", "to_key": "project:p1", "confirm_assemblies": "move"}
    said = agent(web, "files_move", **args)["result"]
    assert said["waiting_for"] == "user" and "Private" not in json.dumps(said) and server.contents == {}
    notice(page, "Review")
    box = ask(page)
    text = box.inner_text()
    assert "An AI agent wants to move Rig.oswasm and 1 more file to the project " in text and "You have not chosen this file on this computer" in text
    assert "Nut & co.oswprt" in text and str(nut.parent) in text and "the copy stored in the assembly is used" in text
    assert "These files on this computer go to the recycle bin:" in text
    assert box.get_by_role("button").all_inner_texts() == ["Allow", "Go without it", "Refuse", "Not now"]
    press(page, label)
    page.locator("#ask").wait_for(state="hidden")
    assert "needs" not in agent(web, "files_move", **args)["result"]
    up = label == "Allow"
    assert list(depths(server).values()) == [3.5 if up else COPY] and nut.exists() is not up


@pytest.mark.parametrize("label", ["Allow", "Refuse", "Not now"])
def test_an_agent_wants_to_copy_a_part(page, web, server, docs, label):
    nut = cube_file(docs / "Jobs" / "Nut & co.oswprt", 3.5)
    args = {"root": "local", "key": "Jobs/Nut & co.oswprt", "to_root": "cloud", "to_key": "project:p1"}
    assert agent(web, "files_copy", **args)["result"]["waiting_for"] == "user" and server.contents == {}
    assert "An AI agent wants to copy Nut & co.oswprt to the project " in notice(page, "Review")
    box = ask(page)
    text = box.inner_text()
    assert "An AI agent wants to copy Nut & co.oswprt to the project " in text and str(nut.parent) in text and "recycle bin" not in text
    assert box.get_by_role("button").all_inner_texts() == ["Allow", "Refuse", "Not now"]
    press(page, label)
    page.locator("#ask").wait_for(state="hidden")
    if label == "Refuse":
        with pytest.raises(urllib.error.HTTPError) as refused:
            agent(web, "files_copy", **args)
        assert b"the user refused" in refused.value.read() and page.locator("#net-notice:not(.quiet)").count() == 0
    else:
        assert ("needs" in agent(web, "files_copy", **args)["result"]) == (label == "Not now")
    if label == "Not now":
        assert "It needs your answer" in notice(page)
    assert list(depths(server).values()) == ([3.5] if label == "Allow" else [])


def test_an_agent_wants_to_move_a_folder(page, web, server, docs):
    a, b = (cube_file(docs / "Box" / f"{n}.oswprt", 3.5) for n in "AB")
    args = {"root": "local", "key": "Box", "to_root": "cloud", "to_key": "project:p1"}
    agent(web, "files_move", **args)
    notice(page, "Review")
    text = ask(page).inner_text()
    assert "wants to move the folder Box with 2 files to the project " in text and "These files on this computer go to the recycle bin:" in text
    gone = text.split("go to the recycle bin:")[1]
    assert "A.oswprt" in gone and "B.oswprt" in gone and str(a.parent) in gone and a.exists()
    press(page, "Allow")
    page.locator("#ask").wait_for(state="hidden")
    assert "needs" not in agent(web, "files_move", **args)["result"]
    assert sorted(depths(server)) == ["A", "B"] and not a.exists() and not b.exists()


def test_a_copy_says_nothing_of_the_recycle_bin(page, server, net, docs):
    serve(server, net)
    nut = cube_file(docs / "Private" / "Nut.oswprt", 3.5)
    S.call("open_part", {"path": str(rig(docs / "Jobs" / "Rig.oswasm", nut))}, "ui")
    page.wait_for_function("app.model.name === 'Rig'")
    start(page, """() => app.run("collab_enable", {project: "p1"})""")
    text = ask(page).inner_text()
    assert str(nut.parent) in text and "recycle bin" not in text
    press(page, "Cancel")
    over(page)
    assert server.contents == {} and nut.exists()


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
    page.evaluate("""(m) => { const goes = {kind: "move", name: m, into: m, org: m, server: m, folder: false, count: 2, files: [{name: m, path: "/x/" + m + "/f"}, {name: m, path: ""}],
        notes: [], account: "Signed in as " + m, leaving: ["/x/" + m + "/" + m]}; app.insertedRequests([{id: "z", without: true, project: m, parts: [m], goes, files: [{name: m, path: "/x/" + m + "/f", used: [m]}]}]); }""", MARKUP)
    assert notice(page, "Review").count(MARKUP) == 5 and page.locator("#net-notice img").count() == 0
    box = ask(page)
    assert box.inner_text().count(MARKUP) >= 12 and box.locator("img").count() == 0
    press(page, "Not now")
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


@pytest.mark.parametrize("label", ["Allow", "Go without it", "Refuse", "Not now"])
def test_an_agents_request(page, new_page, web, server, docs, tmp_path, label):
    received(docs / "Plate.oswprt", cube_file(tmp_path / "Secret.oswprt"))
    args = {"root": "local", "key": "Plate.oswprt", "to_root": "cloud", "to_key": "project:p1"}
    assert agent(web, "files_copy", **args)["result"]["waiting_for"] == "user"
    other = new_page()  # (opened after the request)
    assert "An AI agent wants to copy Plate.oswprt to the project " in notice(other)
    notice(page, "Review")
    text = ask(page).inner_text()
    assert "An AI agent wants to copy Plate.oswprt" in text and "Secret.oswprt" in text and "Without it, Insert Part1 in Plate has no shape" in text
    press(page, label)
    page.locator("#ask").wait_for(state="hidden")
    if label == "Not now":
        assert "Plate.oswprt" in notice(page)
        return
    for p in (page, other):
        p.wait_for_function("!document.querySelector('#net-notice')")
    if label == "Refuse":
        with pytest.raises(urllib.error.HTTPError) as refused:
            agent(web, "files_copy", **args)
        assert b"the user refused" in refused.value.read() and server.contents == {}
        return
    agent(web, "files_copy", **args)
    assert shapes(server) == {"Plate": [label == "Allow"]}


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


# --------------------------------------------------------------------------------- who can get at something in the Cloud


@pytest.fixture
def team(web, monkeypatch):  # (after the fixtures of the other tests, whose server it stands in for)
    return signed_in_to_a_team(monkeypatch)


ACCESS = {  # the command, its arguments -> (the notice, what the question shows, what the server gets)
    "invitation": ("collab_invite", {"org": "Robotics", "email": "new@example.com", "project": "Rover", "project_role": "viewer"},
                   "An AI agent wants to invite someone to an organisation: new@example.com.",
                   ["Email address\nnew@example.com", "Organisation\nRobotics", "Role in the organisation\nmember: opens its libraries", "Project\nRover",
                    "Role in the project\nviewer: opens its documents and cannot change them", "The agent gets the link and the code"], ("POST", "/api/orgs/o1/invites")),
    "role": ("collab_set_role", {"org": "Robotics", "user": "u2", "role": "admin"}, "An AI agent wants to change someone's role in an organisation: Bob.",
             ["Person\nBob", "Email address\nbob@example.com", "Role now\nmember: ", "New role\nadmin: manages members and invitations and owns every project in it"],
             ("PATCH", "/api/orgs/o1/members/u2")),
    "removal": ("collab_remove_member", {"org": "Robotics", "user": "u2"}, "An AI agent wants to remove someone from an organisation: Bob.",
                ["Person\nBob", "Email address\nbob@example.com", "They lose every project and library of the organisation at once"], ("DELETE", "/api/orgs/o1/members/u2")),
}


@pytest.mark.parametrize("label", ["Allow", "Refuse", "Not now"])
@pytest.mark.parametrize("how", ACCESS)
def test_an_agent_that_changes_who_has_access(team, page, web, how, label):
    command, args, said, shows, sent = ACCESS[how]
    told = agent(web, command, **args)["result"]
    assert told["needs"] == "inserted_files" and team.done == []
    assert said in notice(page, "Review")
    box = ask(page)
    text = box.inner_text()
    assert said in text and "Server\nhttp://collab.test:8787" in text and "The agent can do this once" in text
    assert "Signed in as Ada (id u1, no email address)" in text
    for part in shows:
        assert part in text, (part, text)
    assert box.get_by_role("button").all_inner_texts() == ["Allow", "Refuse", "Not now"]
    press(page, label)
    page.locator("#ask-box .mb-foot button").first.wait_for(state="hidden")
    assert team.done == []
    if label == "Allow":
        page.locator("#net-notice").wait_for(state="hidden")
        assert "needs" not in agent(web, command, **args)["result"] and [d[:2] for d in team.done] == [sent]
    elif label == "Refuse":
        page.locator("#net-notice").wait_for(state="hidden")
        with pytest.raises(urllib.error.HTTPError) as exc:
            agent(web, command, **args)
        assert "the user refused" in json.loads(exc.value.read())["error"] and team.done == []
    else:
        assert said in notice(page) and agent(web, command, **args)["result"]["needs"] == "inserted_files" and team.done == []


def test_names_of_people_and_places_are_shown_as_text(team, page, web):
    team.people["u2"] = [MARKUP, f"{MARKUP}@example.com", "member"]
    team.projects["p1"]["name"] = team.orgs["o1"]["name"] = MARKUP
    agent(web, "collab_set_project_role", project="p1", user="u2", role="viewer")
    assert MARKUP in notice(page, "Review") and page.locator("#net-notice img").count() == 0
    box = ask(page)
    assert box.inner_text().count(MARKUP) == 5 and box.locator("img").count() == 0
    press(page, "Refuse")
    assert page.evaluate("window.hacked") is None


@pytest.mark.parametrize("label", ["Allow", "Refuse"])
def test_an_agent_that_deletes_a_folder(team, page, web, label):
    top = team.folder("p1", MARKUP)
    inner = team.folder("p1", "Inner", top)
    for n in range(7):
        team.doc("p1", f"{MARKUP} {n}", inner)
    team.projects["p1"]["name"] = MARKUP
    args = {"root": "cloud", "key": f"folder:{top}"}
    assert agent(web, "files_delete", **args)["result"]["needs"] == "inserted_files"
    assert f"An AI agent wants to delete a folder in the Cloud: {MARKUP}." in notice(page, "Review") and page.locator("#net-notice img").count() == 0
    box = ask(page)
    text = box.inner_text()
    assert box.locator("img").count() == 0 and f"Folder\n{MARKUP}" in text and f"Project\n{MARKUP}" in text and "Folders in it\n1: Inner" in text
    assert "Documents in it\n7: " in text and f"{MARKUP} 4 and 2 more" in text and "Open now by\nBob" in text
    assert "This deletes it for everyone. openswx cannot bring it back." in text and team.done == []
    press(page, label)
    page.locator("#net-notice").wait_for(state="hidden")
    assert team.done == []
    if label == "Allow":
        assert agent(web, "files_delete", **args)["result"] == {"deleted": f"folder:{top}"} and [d[:2] for d in team.done] == [("DELETE", f"/api/folders/{top}")]
    else:
        with pytest.raises(urllib.error.HTTPError) as exc:
            agent(web, "files_delete", **args)
        assert "the user refused" in json.loads(exc.value.read())["error"] and team.done == [] and top in team.folders
    assert page.evaluate("window.hacked") is None


def test_what_tells_places_apart_and_other_letters(team, page, web):
    team.projects["p7"] = {"id": "p7", "name": "Rover", "org_id": "o1", "role": "viewer"}
    agent(web, "collab_invite", org="Robotics", email="new@ex\u0430mple.com", project="p1")
    notice(page, "Review")
    text = ask(page).inner_text()
    assert "Another project you can see has the same name. This one: id p1. The other: id p7." in text and "This address has letters other than a to z." in text
    press(page, "Refuse")


def test_a_library_that_files_go_into(page, web, server, docs):
    server.projects["p1"].update(name="Rover", kind="library")
    server.projects["p7"] = {"id": "p7", "name": "rover", "org_id": "o1", "role": "viewer"}
    cube_file(docs / "Nut.oswprt", 4)
    agent(web, "files_copy", root="local", key="Nut.oswprt", to_root="cloud", to_key="project:p1")
    said = "to the library Rover of Robotics, which every member of the organisation can open, in the Cloud at "
    assert said in notice(page, "Review")
    text = ask(page).inner_text()
    assert said in text and "Another project you can see has the same name. This one: id p1. The other: id p7." in text
    press(page, "Refuse")


def test_the_user_accepts_an_invitation(team, page):
    start(page, """async () => { window.got = await app.collabCmd("collab_accept_invite", {code: "http://collab.test:8787/invite/c0de"}); }""")
    over(page)
    assert page.evaluate("window.got.org.name") == "Lab" and team.done == [("POST", "/api/invites/accept", {"token": "c0de"})]


@pytest.mark.parametrize("linked, press_on, done", [([], "Add", "link_provider"), (["github"], "Remove", "unlink_provider")])
def test_the_user_adds_and_removes_a_sign_in(team, page, monkeypatch, linked, press_on, done):
    monkeypatch.setattr(auth, "providers", lambda: {"providers": linked or ["google"], "has_password": True})
    for name in ("link_provider", "unlink_provider"):
        monkeypatch.setattr(auth, name, lambda *a, name=name: team.done.append((name, *a)) or {"providers": []})
    page.evaluate("() => { const api = app.api.bind(app); app.api = (u, b, ...r) => b?.name === 'collab_server_info' ? Promise.resolve({ok: true, result: {oauth: ['github']}}) : api(u, b, ...r); }")
    start(page, "async () => { await app.collabMethodsDialog(); }")
    over(page)
    page.fill("#cl-mpw", "pw-of-the-account")
    page.locator('.cl-method-btn[data-p="github"]', has_text=press_on).click()
    page.wait_for_function("() => /GitHub (now signs in|removed)/.test(document.body.innerText)")
    assert team.done == [(done, "github", "pw-of-the-account")]


def test_the_users_own_change_asks_nothing(team, page):
    start(page, """async () => { window.got = await app.collabCmd("collab_set_role", {org: "o1", user: "u2", role: "admin"}); }""")
    over(page)
    assert page.evaluate("window.got.role") == "admin" and [d[:2] for d in team.done] == [("PATCH", "/api/orgs/o1/members/u2")]
    assert page.locator("#ask-box").locator("button:visible").count() == 0


def test_the_keys_stay_in_the_question(team, page, web):
    agent(web, "collab_invite", org="Robotics")
    notice(page, "Review")
    box, at = ask(page), "document.activeElement.textContent"
    for key, order in (("Tab", ["Allow", "Refuse", "Not now", "Allow", "Refuse"]), ("Shift+Tab", ["Allow", "Not now", "Refuse", "Allow", "Not now"])):
        seen = []
        for _ in order:
            page.keyboard.press(key)
            seen.append(page.evaluate(at))
        assert seen == order
    assert box.is_visible()
    press(page, "Not now")


def test_shift_tab_first_goes_to_the_last_button(team, page, web):
    agent(web, "collab_invite", org="Robotics")
    notice(page, "Review")
    ask(page)
    page.keyboard.press("Shift+Tab")
    assert page.evaluate("document.activeElement.textContent") == "Not now"
    press(page, "Not now")


def test_sync_issues_says_whether_a_copy_or_a_move_failed(page):
    page.evaluate("""() => { const real = app.api.bind(app), row = {kind: "move_failed", doc_id: null, part: "Arm", when: 1700000000, why: "it changed", who: [], copy: null, actions: ["dismiss"]};
        app.api = (url, body) => body?.name === "collab_issues" ? Promise.resolve({ok: true, result: {count: 2, issues: [{...row, id: "move-1", copied: true}, {...row, id: "move-2", copied: false}]}}) : real(url, body);
        app.homeShow("issues"); }""")
    for id_, says in (("move-1", "Copy failed"), ("move-2", "Move failed")):
        row = page.locator(f"#home .fb-issue[data-id='{id_}']")
        row.wait_for()
        assert says in row.inner_text()


@pytest.mark.parametrize("many", ["files", "goes", "leaving"])
def test_a_long_list_is_a_stop_of_the_keys(page, many):
    """The list scrolls: the arrow keys move it once it has the focus."""
    page.evaluate("""(many) => { const files = Array.from({length: 60}, (_, i) => ({name: `P${i}.oswprt`, path: `/x/P${i}.oswprt`, used: ["Rig"]}));
        const goes = {kind: "move", name: "Box", into: null, org: null, server: "s", folder: true, notes: [], account: "Signed in as Ada", count: 60,
                      files: many === "goes" ? files : [], leaving: many === "leaving" ? files.map((f) => f.path) : []};
        app.insertedRequests([{id: "z", without: false, project: "Rover", parts: [], files: many === "files" ? files : [], ...(many === "files" ? {} : {goes})}]); }""", many)
    notice(page, "Review")
    box = ask(page)
    at = "(() => { const a = document.activeElement; return a.matches('#ask ul') ? 'list' : a.matches('#ask .mb-body') ? 'text' : a.closest('#ask') && a.tagName === 'BUTTON' ? a.textContent : 'outside: ' + a.tagName; })()"

    def press_key(key):
        page.keyboard.press(key)
        return page.evaluate(at)
    first = [press_key("Tab")]
    while len(first) < 12 and first[-1] != "Not now":
        first.append(press_key("Tab"))
    assert "list" in first and first[-1] == "Not now" and not any(x.startswith("outside") for x in first)
    assert [press_key("Tab") for _ in first] == first  # (each round the same)
    assert press_key("Tab") == first[0] and press_key("Shift+Tab") == "Not now"  # (back over the start)
    assert [press_key("Shift+Tab") for _ in first] == [*reversed(first[:-1]), "Not now"]
    while press_key("Tab") != "list":
        pass
    page.keyboard.press("End")
    page.wait_for_function("document.activeElement.scrollTop > 0")
    assert box.is_visible()
    press(page, "Not now")
