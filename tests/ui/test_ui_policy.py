"""The page as users get it, under its Content-Security-Policy: what a sketch needs most (typing dimensions) and the
main dialogs, driven by the mouse and the keyboard. Any use of what the policy refuses fails the test.

A dimension typed in the Modify box was read with Function(...), which the policy blocks: the box turned red and nothing
changed, in the released program too. No test saw it, for they all asked the server to allow eval."""

import math

import pytest
from test_ui_smoke import HELPERS, PAGE_KEY, TOKEN, server, sync_api  # noqa: F401 - the server, as the smoke tests start it

WATCH = """window.refused = [];
document.addEventListener('securitypolicyviolation', (e) => window.refused.push(`${e.violatedDirective}: ${e.blockedURI} ${e.sourceFile}:${e.lineNumber}`));"""


@pytest.fixture(scope="module")
def tab(server):  # noqa: F811
    with sync_api.sync_playwright() as p:
        try:
            browser = p.chromium.launch()
        except Exception as exc:  # noqa: BLE001 - no browser binary on this machine
            pytest.skip(f"no browser to drive: {exc}")
        tab = browser.new_page(viewport={"width": 1400, "height": 850})
        tab.add_init_script(WATCH)
        tab.said = []
        tab.on("console", lambda m: tab.said.append(m.text) if m.type == "error" else None)
        tab.on("pageerror", lambda e: tab.said.append(str(e)))
        got = tab.goto(f"{server}/?token={TOKEN}&page={PAGE_KEY}")
        assert "'unsafe-eval'" not in got.headers["content-security-policy"]
        tab.wait_for_function("window.app && window.app.version >= 0")
        tab.evaluate(HELPERS)
        yield tab
        browser.close()


@pytest.fixture
def page(tab):
    """A new part each time; nothing the test did may have been refused, or have put an error in the console."""
    tab.said.clear()
    tab.evaluate("async () => { window.refused.length = 0; await T.run('new_part', {name: 'Typed'}); await app.refresh(); }")
    yield tab
    assert tab.evaluate("window.refused") == []
    assert tab.said == []


def sketch(page, *made):
    """A sketch on the front plane with what is given, opened for editing and in view."""
    page.evaluate("""async (made) => { await T.run('create_sketch', {plane: 'Front'});
        for (const [name, args] of made) { const r = await T.run(name, {sketch: 'Sketch1', ...args}); if (!r.ok) throw new Error(r.error); }
        await app.refresh(); await app.enterSketch('Sketch1'); app.vp.zoomFit(false); }""", list(made))
    page.wait_for_function("app.sk.active && app.sk.detail && !app.vp.anim2 && !app.vp.anim")
    page.wait_for_timeout(300)


def spot(page, u, v):
    """Where a point of the sketch is on the screen."""
    return page.evaluate("([u, v]) => { const [x, y] = app.sk.scr(u, v), b = document.querySelector('#view').getBoundingClientRect(); return [b.left + x, b.top + y]; }", [u, v])


def click(page, u, v):
    page.mouse.move(*spot(page, u, v))
    page.mouse.click(*spot(page, u, v))


def tool(page, name):
    page.locator("#cm-buttons").get_by_text(name, exact=True).click()


def enter(page, text):
    """Types in the Modify box, as shown with its content selected, and presses Enter."""
    page.locator("#modify input").wait_for()
    page.keyboard.type(text)
    page.keyboard.press("Enter")
    page.locator("#modify").wait_for(state="detached")
    page.wait_for_function("!app.refreshing")


def dimension(page, *spots, text):
    """Smart Dimension: click what it measures, then where the dimension goes, and type its value."""
    page.locator("#cm-buttons").get_by_text("Dimension").click()
    for u, v in spots:
        click(page, u, v)
    enter(page, text)


def drawn(page):
    """The entities of the sketch by label, with the places of their points; and the values the dimensions show."""
    sk = page.evaluate("async () => (await T.run('get_feature', {name: 'Sketch1'})).result.sketch")
    at = {**sk["points"], "ORIGIN": [0, 0]}
    ents = {e["label"]: {k: at[v] if isinstance(v, str) and v in at else v for k, v in e.items()} for e in sk["entities"].values()}
    return ents, page.locator(".dim-label").all_inner_texts()


def length(line):
    return math.dist(line["p1"], line["p2"])


RECTANGLE = ["sketch_rectangle", {"corner1": [0, 0], "corner2": [50, 30]}]


def lines(page):
    """(width, height) of the rectangle."""
    sizes = [(abs(e["p1"][0] - e["p2"][0]), abs(e["p1"][1] - e["p2"][1])) for e in drawn(page)[0].values() if e["type"] == "line"]
    return max(w for w, _ in sizes), max(h for _, h in sizes)


def test_a_dimension_is_typed_when_made_and_later(page):
    sketch(page, RECTANGLE)
    dimension(page, (20, 0), (20, 8), text="80")
    assert lines(page) == pytest.approx((80, 30))
    page.locator(".dim-label", has_text="80").wait_for()
    page.locator(".dim-label", has_text="80").dblclick()
    enter(page, "(25.4+4.6)*2")
    assert lines(page) == pytest.approx((60, 30))
    page.locator(".dim-label", has_text="60").wait_for()
    # what is no value stays in the box, marked, and nothing changes
    page.locator(".dim-label", has_text="60").dblclick()
    page.locator("#modify input").wait_for()
    for wrong in ("80+", "1/0", "alert(1)", "2 3", ""):
        page.locator("#modify input").fill(wrong)
        page.keyboard.press("Enter")
        assert "red" in page.locator("#modify input").get_attribute("style")
    page.keyboard.press("Escape")
    assert page.locator("#modify").count() == 0 and lines(page) == pytest.approx((60, 30))


def test_a_dimension_shows_the_value_its_equation_gives(page):
    sketch(page, RECTANGLE)
    dimension(page, (20, 0), (20, 8), text="=80")
    assert lines(page) == pytest.approx((80, 30))
    page.locator(".dim-label", has_text="80").wait_for()
    assert drawn(page)[1] == ["80"]
    page.locator(".dim-label").dblclick()
    page.locator("#modify input").wait_for()
    assert page.locator("#modify input").input_value() == "80"
    page.keyboard.press("Escape")


def test_an_inch_document_takes_inches_and_other_units(page):
    page.evaluate("async () => { await T.run('set_units', {units: 'in'}); await app.refresh(); }")
    sketch(page, RECTANGLE)
    dimension(page, (20, 0), (20, 8), text="3")
    assert lines(page)[0] == pytest.approx(3 * 25.4)
    for typed, mm in (("50.8mm", 50.8), ("1/2 ft", 152.4), ('2"', 50.8), ("4.5 cm", 45)):
        page.locator(".dim-label").dblclick()
        enter(page, typed)
        assert lines(page)[0] == pytest.approx(mm), typed


def test_an_angle_is_typed_in_degrees(page):
    sketch(page, ["sketch_line", {"start": "ORIGIN", "end": [50, 0]}], ["sketch_line", {"start": "ORIGIN", "end": [40, 25]}],
           ["sketch_relation", {"relation": "horizontal", "refs": ["Line1"]}])
    dimension(page, (30, 0), (24, 15), (35, 9), text="90/2")
    slopes = [math.degrees(math.atan2(e["p2"][1] - e["p1"][1], e["p2"][0] - e["p1"][0])) for e in drawn(page)[0].values() if e["type"] == "line"]
    assert sorted(slopes) == pytest.approx([0, 45], abs=1e-6)
    page.locator(".dim-label", has_text="45.00°").dblclick()
    enter(page, "30°")
    page.locator(".dim-label", has_text="30.00°").wait_for()


def test_the_sizes_of_a_sketch_fillet_and_chamfer(page):
    sketch(page, RECTANGLE)
    tool(page, "Sketch Fillet")
    enter(page, "2*3")
    click(page, 50, 30)
    page.wait_for_function("Object.values(app.sk.detail.sketch.entities).some((e) => e.type === 'arc')")
    arc = next(e for e in drawn(page)[0].values() if e["type"] == "arc")
    assert math.dist(arc["c"], arc["s"]) == pytest.approx(6)
    tool(page, "Sketch Chamfer")
    enter(page, "10/4")
    click(page, 0, 30)
    page.wait_for_function("Object.keys(app.sk.detail.sketch.entities).length === 6")  # (four sides, the fillet, the chamfer)
    ends = [sorted([e["p1"], e["p2"]]) for e in drawn(page)[0].values() if e["type"] == "line"]
    assert any(e == [pytest.approx([0, 27.5]), pytest.approx([2.5, 30])] for e in ends)


def test_the_rho_of_a_conic(page):
    sketch(page, RECTANGLE)
    tool(page, "Conic")
    for u, v in ((10, 8), (40, 8), (25, 24)):
        click(page, u, v)
    enter(page, "0.3+0.1")
    page.wait_for_function("Object.values(app.sk.detail.sketch.entities).some((e) => e.type === 'conic')")
    assert next(e for e in drawn(page)[0].values() if e["type"] == "conic")["rho"] == pytest.approx(0.4)


def test_a_dimension_shown_on_the_model_is_typed_too(page):
    page.evaluate("""async (made) => { await T.run('create_sketch', {plane: 'Front'}); const r = await T.run(made[0], {sketch: 'Sketch1', ...made[1]});
        await T.run('sketch_dimension', {sketch: 'Sketch1', kind: 'length', refs: ['Line5'], value: 50}); await T.run('extrude', {sketch: 'Sketch1', depth: 10});
        await app.refresh(); app.vp.zoomFit(false); }""", RECTANGLE)
    page.locator("#tree .t-row", has_text="Boss-Extrude1").dblclick()
    page.locator(".dim-label").first.click()
    enter(page, "120/2")
    page.locator(".dim-label", has_text="60").wait_for()
    assert page.evaluate("async () => (await T.run('get_mass_properties')).result.volume") == pytest.approx(60 * 30 * 10)


STUDY = """async () => { const block = async (name, side) => {
        await T.run('new_part', {name}); await T.run('create_sketch', {plane: 'Front'});
        await T.run('sketch_rectangle', {sketch: 'Sketch1', corner1: [0, 0], corner2: [side, side]});
        await T.run('extrude', {sketch: 'Sketch1', depth: 10}); await T.run('set_material', {name: 'AISI 1020'}); };
    await block('Base', 40); await block('Block', 20); await T.run('new_assembly', {name: 'Stack'});
    await T.run('insert_component', {source: 'Base'}); await T.run('insert_component', {source: 'Block', position: [10, 10, 10]});
    const faces = (await T.run('get_topology')).result.faces;
    const face = (part, z) => faces.find((f) => f.id.startsWith(part) && Math.round(f.normal[2]) === z).id;
    await T.run('simulation_add_fixture', {face: face('Base', -1)}); await T.run('simulation_add_pressure', {face: face('Block', 1), pressure: 5});
    await T.run('simulation_add_contact', {face1: face('Base', 1), face2: face('Block', -1)}); await app.refresh(); setTimeout(() => app.simRun()); }"""


def test_the_warning_of_a_contact_study_can_be_read(page):
    """Its icon had no size and took the whole width of the dialog, 479 px, with the words below out of sight."""
    page.evaluate(STUDY)
    warning = page.get_by_role("alert").filter(has_text="tip over")
    warning.wait_for(timeout=90000)
    for size in ({"width": 1024, "height": 600}, {"width": 1600, "height": 960}):
        page.set_viewport_size(size)
        page.wait_for_timeout(100)
        body, whole = page.locator("#modal-box .mb-body").bounding_box(), warning.bounding_box()
        mark, words = warning.locator("svg").bounding_box(), warning.locator("span").bounding_box()
        assert mark["width"] == mark["height"] == 18
        assert mark["x"] + mark["width"] <= words["x"] and abs(mark["y"] - words["y"]) < 4  # (beside the words, at their top)
        assert words["width"] > 300 and whole["height"] < 120
        assert body["y"] <= whole["y"] and whole["y"] + whole["height"] <= body["y"] + body["height"]  # (seen without scrolling)
    page.set_viewport_size({"width": 1400, "height": 850})
    page.evaluate("T.close()")


def test_an_icon_no_style_gives_a_size_is_small(page):
    got = page.evaluate("""async () => { const { icon } = await import('/static/js/icons.js'); const d = document.createElement('div');
        d.innerHTML = icon('warning') + '<span>Words</span>'; document.body.append(d); const r = d.firstChild.getBoundingClientRect(); d.remove(); return [r.width, r.height]; }""")
    assert got == [16, 16]


@pytest.mark.parametrize("method, title", [
    ("optionsDialog", "System Options"), ("userSettingsDialog", "User Settings"), ("toleranceDialog", "Dimension Tolerances"),
    ("reviewDialog", "Design Review"), ("requirementsDialog", "Requirements"), ("mcpDialog", "Connect an agent"),
    ("about", "About openswx"), ("equationsDialog", "Equation"), ("materialDialog", "Material"), ("propertiesDialog", "Properties"),
    ("sectionDialog", "Section View"), ("renderDialog", "Render"), ("customizeKeyboardDialog", "Keyboard"),
    ("designTableDialog", "Design Table"), ("appearanceDialog", "Appearance"), ("photosDialog", "Photo"),
])
def test_the_dialogs_open(page, method, title):
    page.evaluate("""async (method) => { await T.run('create_sketch', {plane: 'Front'}); await T.run('sketch_rectangle', {sketch: 'Sketch1', corner1: [0, 0], corner2: [50, 30]});
        await T.run('extrude', {sketch: 'Sketch1', depth: 10}); await app.refresh();
        setTimeout(() => app[method]()); }""", method)  # (from a timer: see conftest.py)
    page.wait_for_function("T.open()")
    assert title in page.evaluate("T.text()")
    page.wait_for_timeout(200)
    page.evaluate("T.close()")
