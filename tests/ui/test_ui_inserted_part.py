"""Update from File and Edit Feature on an inserted part, by clicking in the page."""

import json

from openswx import session as S
from openswx.core import inserted
from test_ui_smoke import HELPERS, PAGE_KEY, TOKEN, page, server  # noqa: F401 - the server and the browser page


def cube(path, side):
    S.new_part(path.stem)
    sk = S.create_sketch("Front")["sketch"]
    S.sketch_rectangle(sk, [0, 0], [side, side])
    S.extrude(sk, side)
    S.save_part(str(path))
    S.close_document(S.APP.active)
    return path


def show(server, page, path):  # noqa: F811
    page.goto(f"{server}/?token={TOKEN}&page={PAGE_KEY}")
    page.wait_for_function("window.app && window.app.version >= 0")
    page.evaluate(HELPERS)
    page.evaluate("async (path) => { await T.run('open_part', {path}); await app.refresh(); }", str(path))


def params(page):  # noqa: F811
    return page.evaluate("async () => (await T.run('get_feature', {name: 'Insert Part1'})).result.params")


def item(page, text):  # noqa: F811
    page.locator("#tree .t-row", has_text="Insert Part1").first.click(button="right")
    page.get_by_text(text, exact=True).first.click()


def test_update_from_file_asks_for_the_file_and_reads_it(server, page, tmp_path):  # noqa: F811
    f = cube(tmp_path / "Cube.oswprt", 10)
    S.new_part("Host")
    S.call("insert_part", {"path": str(f)}, "agent")
    data = S.APP.doc.to_dict()
    S.APP.documents.clear()
    data["features"][0][inserted.KEY] = inserted.read(str(f))
    (tmp_path / "Stored.oswprt").write_text(json.dumps(data), encoding="utf-8")
    cube(f, 20)
    show(server, page, tmp_path / "Stored.oswprt")
    volume = "async () => (await T.run('get_mass_properties')).result.volume"
    assert abs(page.evaluate(volume) - 10 ** 3) < 1e-3
    item(page, "Update from File...")
    page.wait_for_selector("#askp")
    assert "Cube.oswprt" in page.inner_text("#modal-box .mb-title")
    page.fill("#askp", str(f))
    page.click("#modal-box .mb-foot .btn.primary")
    page.wait_for_selector(".toast >> text=is updated from its file")
    assert abs(page.evaluate(volume) - 20 ** 3) < 1e-3
    item(page, "Update from File...")  # (given in this window by now: not asked again)
    page.wait_for_selector(".toast >> text=is up to date")
    assert not page.errors


def test_edit_feature_keeps_the_mirror_of_a_mirrored_part(server, page, tmp_path):  # noqa: F811
    f = cube(tmp_path / "Cube.oswprt", 10)
    S.new_part("Host")
    S.mirror_part(str(f), plane="Top", rotation_deg=[0, 0, 30])
    S.save_part(str(tmp_path / "Hand.oswprt"))
    S.APP.documents.clear()
    show(server, page, tmp_path / "Hand.oswprt")
    item(page, "Edit Feature")
    ok = page.locator("#pm .pm-btn[title=OK]")
    ok.wait_for()
    assert "mirrored" in page.inner_text("#pm")
    ok.click()
    ok.wait_for(state="hidden")
    assert params(page)["mirror"] == "Top" and params(page)["rotation"] == [0, 0, 30]
    assert not page.errors


def test_ok_says_when_the_file_was_changed_while_the_panel_was_open(server, page, tmp_path):  # noqa: F811
    f, other = cube(tmp_path / "Cube.oswprt", 10), cube(tmp_path / "Other.oswprt", 20)
    S.new_part("Host")
    S.insert_part(str(f))
    S.save_part(str(tmp_path / "Two.oswprt"))
    S.APP.documents.clear()
    show(server, page, tmp_path / "Two.oswprt")
    item(page, "Edit Feature")
    ok = page.locator("#pm .pm-btn[title=OK]")
    ok.wait_for()
    page.evaluate("async (path) => T.run('edit_feature', {name: 'Insert Part1', params: {path}})", str(other))
    ok.click()
    page.wait_for_selector("text=was changed by someone else meanwhile: open Edit Feature again")
    assert params(page)["path"] == str(other)


def test_the_tree_marks_a_component_whose_inserted_file_is_gone(server, page, tmp_path):  # noqa: F811
    bolt = cube(tmp_path / "bolt.oswprt", 10)
    S.new_part("host")
    S.sketch_rectangle(S.create_sketch("Top")["sketch"], [0, 0], [20, 20])
    S.extrude("Sketch1", 20)
    S.insert_part(str(bolt), position=[100, 0, 0])
    S.save_part(str(tmp_path / "host.oswprt"))
    S.new_assembly("a")
    S.insert_component(str(tmp_path / "host.oswprt"))
    S.save_part(str(tmp_path / "a.oswasm"))
    S.APP.documents.clear()
    bolt.unlink()
    show(server, page, tmp_path / "a.oswasm")
    badge = page.locator("#tree .t-row", has_text="host-1").first.locator(".badge")
    badge.wait_for()
    assert "Insert Part1 could not find bolt.oswprt" in badge.get_attribute("title")
    assert not page.errors
