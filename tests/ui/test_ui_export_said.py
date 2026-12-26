"""What an export and Save Build Files have to say reaches the page."""

from test_ui_smoke import HELPERS, PAGE_KEY, TOKEN, page, server  # noqa: F401 - the server and the browser page


def start(server, page, name):  # noqa: F811
    page.goto(f"{server}/?token={TOKEN}&page={PAGE_KEY}")
    page.wait_for_function("window.app && window.app.version >= 0")
    page.evaluate(HELPERS)
    page.evaluate("""async (name) => { await T.run('new_part', {name}); await T.run('create_sketch', {plane: 'Front'});
        await T.run('sketch_rectangle', {sketch: 'Sketch1', corner1: [0, 0], corner2: [10, 20]});
        await T.run('extrude', {sketch: 'Sketch1', depth: 5}); await app.refresh(); }""", name)


def test_a_download_shows_the_warning(server, page):  # noqa: F811
    start(server, page, "Block")

    def warned(route):
        route.fulfill(body="ISO-10303-21;", headers={"Content-Disposition": 'attachment; filename="Block.step"',
                                                      "X-Openswx-Warning": "its%20volume%20%3Cb%3E%20differs"})
    page.route("**/api/download?**", warned)
    with page.expect_download() as got:
        page.evaluate("app.exportAs('step')")
    assert got.value.suggested_filename == "Block.step"
    page.wait_for_selector(".toast.warn")
    assert "its volume <b> differs" in page.inner_text(".toast.warn")
    assert not page.errors


def test_save_build_files_says_what_failed(server, page, tmp_path):  # noqa: F811
    start(server, page, "Plate")  # (the server keeps the other test's document)
    out = tmp_path / "out"
    (out / "Plate.step").mkdir(parents=True)  # (a folder where the file should go: it cannot be written)
    page.evaluate("(f) => { app.askPath = async () => f; return app.buildSave(); }", str(out))
    page.wait_for_selector(".toast.err")
    text = page.inner_text(".toast.err")
    assert "Plate.step" in text and "is a folder" in text
    assert not page.errors
