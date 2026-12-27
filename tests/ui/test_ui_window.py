"""The drawing editor in the desktop window, saving its drawing, About, and the number boxes of the feature panels;
under the page's Content-Security-Policy, as test_ui_policy.py."""

import pytest
from test_ui_policy import RECTANGLE, click, page, sketch, tab  # noqa: F401 - the same page, under the same policy
from test_ui_smoke import server  # noqa: F401

import openswx

# the desktop shell's API, as far as the page's title bar uses it (shell/desktop.py)
DESKTOP = """(kind) => { window.asked = [];
    window.pywebview = {api: {window_chrome: async () => kind, window_control: async (a) => { window.asked.push(a); }}};
    app.chromeDone = false; return app.windowChrome(); }"""
NOT_DESKTOP = """() => { delete window.pywebview; document.querySelector('#winctl')?.remove();
    document.body.classList.remove('win-chrome', 'mac-chrome'); document.querySelector('.dw-title')?.classList.remove('pywebview-drag-region'); }"""

# every tool of the drawing editor that is not wholly in the window, is under the window's buttons, or is covered
UNREACHABLE = """(mac) => {
    const buttons = mac ? [{left: 0, top: 0, right: 78, bottom: 30}] : [...document.querySelectorAll('#winctl .wc')].map((b) => b.getBoundingClientRect());
    const tools = [...document.querySelectorAll('#drawing-pane .dw-bar button, #drawing-pane .dw-bar select, #drawing-pane .dw-tabs button')]
        .filter((b) => b.getClientRects().length);
    const name = (b) => b.title || b.innerText || b.tagName;
    return {tools: tools.length, bad: tools.filter((b) => {
        const r = b.getBoundingClientRect(), at = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
        return r.left < 0 || r.top < 0 || r.right > innerWidth || r.bottom > innerHeight || !b.contains(at)
            || buttons.some((w) => r.left < w.right && r.right > w.left && r.top < w.bottom && r.bottom > w.top);
    }).map(name)};
}"""

PART = """async (made) => { await T.run('create_sketch', {plane: 'Front'}); await T.run(made[0], {sketch: 'Sketch1', ...made[1]});
    await T.run('extrude', {sketch: 'Sketch1', depth: 40}); await app.refresh(); }"""


def open_drawing(page):  # noqa: F811
    page.locator(".menu-root", has_text="File").first.click()
    page.get_by_text("Make Drawing from Part/Assembly").click()
    page.locator("#drawing-pane .dw-host svg").wait_for()
    loaded(page)


def loaded(page):  # noqa: F811
    """Reads the drawing again and waits for it: what is measured next is not replaced under the test."""
    page.evaluate("() => app.dwg.open()")


@pytest.fixture
def drawing(page):  # noqa: F811
    page.evaluate(PART, RECTANGLE)
    open_drawing(page)
    yield page
    page.evaluate("() => { document.querySelector('#modal').classList.add('hidden'); app.dwg.close(); }")
    page.evaluate(NOT_DESKTOP)
    page.emulate_media(color_scheme=None)
    page.set_viewport_size({"width": 1400, "height": 850})


@pytest.mark.parametrize("kind", ["windows", "mac", ""])
def test_no_drawing_tool_is_under_the_window_buttons_or_out_of_reach(drawing, kind):
    drawing.evaluate("async () => { await T.run('drawing_new', {}); await app.dwg.load(); }")
    drawing.evaluate(DESKTOP, kind)
    drawing.evaluate("() => app.dwg.close()")
    open_drawing(drawing)
    for scheme in ("light", "dark"):
        drawing.emulate_media(color_scheme=scheme)
        for width, height in ((1024, 600), (1280, 720), (1920, 1080), (2560, 1440)):
            drawing.set_viewport_size({"width": width, "height": height})
            got = drawing.evaluate(UNREACHABLE, kind == "mac")
            assert got["tools"] > 35 and got["bad"] == [], (kind, scheme, width, got)
            sheet = drawing.locator(".dw-host svg").bounding_box()
            host = drawing.locator(".dw-host").bounding_box()
            assert sheet["y"] >= host["y"] and sheet["y"] + sheet["height"] <= host["y"] + host["height"] + 1, (width, sheet, host)
            assert sheet["height"] > 200, (width, sheet)


def test_the_drawing_editor_drags_the_desktop_window_by_its_title(drawing):
    assert not drawing.locator(".dw-title").is_visible()  # (in a browser there is no window to move)
    drawing.evaluate(DESKTOP, "windows")
    title = drawing.locator(".dw-title")
    assert title.inner_text() == f"Drawing of {drawing.evaluate('app.model.name')}"
    box = title.bounding_box()
    assert box["y"] == 0 and box["height"] == 30
    drawing.mouse.move(box["x"] + 100, 15)
    drawing.mouse.down()
    drawing.mouse.up()
    # (the shared page has been made a desktop window more than once by now, so one press may ask more than once)
    assert set(drawing.evaluate("window.asked")) == {"drag"}
    drawing.evaluate("window.asked.length = 0")
    drawing.locator(".dw-btn", has_text="Note").click()
    assert drawing.evaluate("window.asked") == []
    drawing.locator(".wc-minimize").click()
    assert drawing.evaluate("window.asked")[-1] == "minimize"


def test_save_drawing_saves_what_is_on_screen_and_opens_as_it_was(drawing, tmp_path):
    part, saved = tmp_path / "plate.oswprt", tmp_path / "plate.oswdrw"
    drawing.evaluate("async (p) => { await T.run('save_part', {path: p}); await app.refresh(); await app.dwg.load(); }", str(part))
    shown = drawing.locator(".dw-host").inner_html()
    drawing.locator(".dw-btn", has_text="Save Drawing").click()
    drawing.locator("#askp").fill(str(saved))
    drawing.locator("#modal-box .primary").click()
    drawing.locator("#toasts", has_text="Saved").wait_for()
    assert saved.exists()
    drawing.locator(".dw-btn", has_text="Close").click()
    drawing.evaluate("async (p) => { await T.run('close_document', {}); await app.refresh(); await app.openPath(p); }", str(saved))
    assert drawing.locator("#drawing-pane").is_visible()  # (opening the .oswdrw shows its drawing)
    loaded(drawing)  # (read again: not what the pane still held from before it was closed)
    assert drawing.evaluate("app.model.name") == "plate"
    assert drawing.locator(".dw-host").inner_html() == shown


ASKED = "**/api/drawing?*"
OTHER = """async (made) => { await T.run('new_part', {name: 'Other'}); await T.run('create_sketch', {plane: 'Front'});
    await T.run(made[0], {sketch: 'Sketch1', ...made[1]}); await T.run('extrude', {sketch: 'Sketch1', depth: 5}); await app.refresh(); }"""
ROUND = ["sketch_circle", {"center": [0, 0], "radius": 20}]


def until(page, done):  # noqa: F811
    for _ in range(400):
        if done():
            return
        page.wait_for_timeout(25)
    raise AssertionError("it did not happen")


def test_the_drawing_of_the_document_before_is_not_shown_while_the_next_one_is_read(drawing):
    drawing.locator(".dw-btn", has_text="Close").click()
    drawing.evaluate(OTHER, ROUND)
    held = []
    drawing.route(ASKED, held.append)
    try:
        drawing.evaluate("() => { app.dwg.open(); }")
        until(drawing, lambda: held)
        assert drawing.locator("#drawing-pane").is_visible()
        assert drawing.locator(".dw-host svg").count() == 0
        assert drawing.locator(".dw-host").inner_text() == "Loading the drawing…"
        held[0].continue_()
        drawing.locator(".dw-host svg").wait_for()
    finally:
        drawing.unroute(ASKED)


def test_an_older_answer_for_the_drawing_does_not_replace_a_newer_one(drawing):
    held = []

    def hold_the_first(route):
        if held:
            route.continue_()
        else:
            held.append((route, route.fetch()))  # (read now, handed to the page later)

    drawing.route(ASKED, hold_the_first)
    try:
        drawing.evaluate("() => { window.first = app.dwg.open(); }")
        until(drawing, lambda: held)
        drawing.evaluate("async () => { await T.run('drawing_add_note', {text: 'Deburr', x: 100, y: 100}); app.dwg.open(); }")
        note = drawing.locator(".dw-host svg", has_text="Deburr")
        note.wait_for()
        route, old = held[0]
        route.fulfill(response=old)
        drawing.evaluate("async () => { await window.first; }")
        assert note.count() == 1
    finally:
        drawing.unroute(ASKED)


def test_an_opened_drawing_is_shown_though_another_document_became_the_active_one(drawing, tmp_path):
    part, saved = tmp_path / "plate.oswprt", tmp_path / "plate.oswdrw"
    drawing.evaluate("""async ([p, d]) => { await T.run('save_part', {path: p}); await T.run('save_drawing_document', {path: d});
        await app.refresh(); await app.dwg.load(); await T.run('close_document', {}); await app.refresh(); }""", [str(part), str(saved)])  # (nothing still reading it)
    drawing.locator(".dw-btn", has_text="Close").click()
    drawing.evaluate(OTHER, ROUND)
    other = drawing.evaluate("app.model.name")
    held, released = [], []

    def hold(route):  # (the page asks what is open: answered once another document is the active one)
        if released:
            route.continue_()
        else:
            held.append(route)

    drawing.route("**/api/state?*", hold)
    try:
        drawing.evaluate("(p) => { window.opening = app.openPath(p); }", str(saved))
        until(drawing, lambda: any(d["name"] == "plate" and d["drawing"] for d in drawing.evaluate(
            "async () => (await T.run('list_documents')).result.documents")))
        drawing.evaluate("async (n) => { await T.run('activate_document', {name: n}); }", other)
        released.append(True)
        for route in held:
            route.continue_()
        drawing.evaluate("async () => { await window.opening; }")
        drawing.locator(".dw-host svg", has_text="plate").wait_for()
    finally:
        drawing.unroute("**/api/state?*")


def test_a_refused_geometric_tolerance_keeps_the_dialog_and_what_was_typed(drawing):
    drawing.evaluate("async () => { await T.run('drawing_new', {}); await app.dwg.load(); }")
    loaded(drawing)
    drawing.locator(".dw-btn", has_text="Geometric Tolerance").click()
    spot = drawing.locator(".dw-host svg").bounding_box()
    drawing.mouse.click(spot["x"] + spot["width"] / 2, spot["y"] + spot["height"] / 2)
    drawing.locator("#dwt").fill("-1")
    drawing.locator("#dwr").fill("B")
    drawing.locator("#modal-box .primary").click()
    drawing.locator("#modal-box .field-err", has_text="Tolerance: enter a number of zero or more.").wait_for()
    assert drawing.locator("#dwt").input_value() == "-1" and drawing.locator("#dwt").get_attribute("aria-invalid") == "true"
    assert drawing.locator("#dwr").input_value() == "B"
    drawing.locator("#dwt").fill("0")  # (zero is a tolerance: a perfect form at MMC)
    drawing.locator("#modal-box .primary").click()
    drawing.locator("#modal").wait_for(state="hidden")
    gdt = drawing.evaluate("async () => (await T.run('get_model')).result.drawing.sheets[0].gdt")
    assert [(g["tolerance"], g["datums"]) for g in gdt] == [(0, ["B"])]


def test_about_gives_the_version_of_the_program(page):  # noqa: F811
    page.locator(".menu-root", has_text="Help").first.click()
    page.get_by_text("About openswx").click()
    assert page.locator("#modal-box p").first.inner_text().startswith(f"openswx {openswx.__version__},")
    page.locator("#modal-box .mb-foot button").click()


def panel(page, name):  # noqa: F811
    page.evaluate("(name) => { setTimeout(() => app.editFeature(name)); }", name)
    page.locator("#pm input[data-number]").first.wait_for()


def box(page, key):  # noqa: F811
    return page.locator(f"#pm input[data-number={key}]")


def stored(page, key, name="Boss-Extrude1"):  # noqa: F811
    return page.evaluate("async ([name, key]) => (await T.run('get_feature', {name})).result.params[key]", [name, key])


def ok(page):  # noqa: F811
    page.locator("#pm .pm-btn[title=OK]").click()


@pytest.mark.parametrize("wrong", ["12,5", "10+", "1/0", "2 3", "abc", ""])
def test_a_size_box_refuses_what_is_no_number(page, wrong):  # noqa: F811
    page.evaluate(PART, RECTANGLE)
    panel(page, "Boss-Extrude1")
    depth = box(page, "depth")
    depth.click()
    depth.press("Control+a")
    depth.press("Delete")
    page.keyboard.type(wrong)
    depth.press("Enter")
    assert depth.input_value() == wrong and depth.get_attribute("aria-invalid") == "true"
    page.wait_for_timeout(800)  # (the preview asked for on opening has answered: the message stays by the box)
    assert page.locator("#pm .pm-msg.err").inner_text() == "D1: enter a number."
    ok(page)
    page.wait_for_timeout(200)
    assert page.evaluate("app.pm.active") and stored(page, "depth") == 40
    depth.fill("25")
    depth.press("Enter")
    page.wait_for_function("!app.pm.active && !app.refreshing")
    assert stored(page, "depth") == 25


@pytest.mark.parametrize("typed, shown, mm", [("10+2.5", "12.5", 12.5), ("(1+2)*4", "12", 12), ("1in", "25.4", 25.4), ("2 cm", "20", 20)])
def test_a_size_box_takes_sums_and_units(page, typed, shown, mm):  # noqa: F811
    page.evaluate(PART, RECTANGLE)
    panel(page, "Boss-Extrude1")
    depth = box(page, "depth")
    depth.fill(typed)
    depth.press("Tab")
    assert depth.input_value() == shown and depth.get_attribute("aria-invalid") is None
    ok(page)
    page.wait_for_function("!app.pm.active && !app.refreshing")
    assert stored(page, "depth") == pytest.approx(mm)


def test_a_size_box_in_inches_and_its_arrow_keys(page):  # noqa: F811
    page.evaluate("async () => { await T.run('set_units', {units: 'in'}); }")
    page.evaluate(PART, RECTANGLE)
    panel(page, "Boss-Extrude1")
    depth = box(page, "depth")
    depth.fill("25.4mm+1")
    depth.press("Tab")
    assert depth.get_attribute("aria-invalid") == "true"  # (a unit goes with the whole of what is typed, as in a dimension's box)
    depth.fill("50.8mm")
    depth.press("Tab")
    assert depth.input_value() == "2"
    depth.press("ArrowUp")
    assert float(depth.input_value()) == pytest.approx(2 + 1 / 25.4, abs=1e-6)
    depth.press("ArrowDown")
    depth.press("Enter")
    page.wait_for_function("!app.pm.active && !app.refreshing")
    assert stored(page, "depth") == pytest.approx(50.8, abs=1e-4)


def test_a_count_takes_no_unit_and_stays_a_whole_number(page):  # noqa: F811
    page.evaluate(PART, RECTANGLE)
    page.evaluate("() => { setTimeout(() => app.feature('linear_pattern')); }")
    count = box(page, "count")
    count.fill("2mm")
    count.press("Tab")
    assert count.get_attribute("aria-invalid") == "true"
    count.fill("7/2")
    count.press("Tab")
    assert count.input_value() == "4" and count.get_attribute("aria-invalid") is None
    page.locator("#pm .pm-btn[title=Cancel]").click()


# everything in the main title bar that is off the window, under its buttons or covered; and the room left to drag by
TITLEBAR = """(mac) => {
    const buttons = mac ? [{left: 0, top: 0, right: 78, bottom: 30}] : [...document.querySelectorAll('#winctl .wc')].map((b) => b.getBoundingClientRect());
    const things = [...document.querySelectorAll('#brand, #menubar .menu-root, #quickaccess button, #cmdsearch')].filter((e) => e.getClientRects().length);
    const bad = things.filter((e) => {
        const r = e.getBoundingClientRect(), at = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
        return r.left < 0 || r.right > innerWidth || !e.contains(at) || buttons.some((w) => r.left < w.right && r.right > w.left && r.top < w.bottom && r.bottom > w.top);
    }).map((e) => e.id || e.title || e.innerText.split('\\n')[0]);
    const title = document.querySelector('#doctitle'), r = title.getBoundingClientRect();
    return {things: things.length, bad, drag: r.width, draggable: document.elementFromPoint(r.left + r.width / 2, 15) === title,
            search: document.querySelector('#cmdsearch').getBoundingClientRect().width};
}"""


@pytest.mark.parametrize("kind", ["windows", "mac"])
def test_the_title_bar_stays_clear_of_the_window_buttons(page, kind):  # noqa: F811
    page.evaluate("async () => { await T.run('new_part', {name: 'A bracket for the left hand side of the rear gearbox mounting, second revision'}); await app.refresh(); }")
    page.evaluate(DESKTOP, kind)
    try:
        for width in (1000, 1024, 1199, 1200, 1280, 1920):
            page.set_viewport_size({"width": width, "height": 640})
            got = page.evaluate(TITLEBAR, kind == "mac")
            assert got["things"] > 15 and got["bad"] == [] and got["drag"] >= 40 and got["draggable"] and got["search"] >= 100, (width, got)
    finally:
        page.evaluate(NOT_DESKTOP)
        page.set_viewport_size({"width": 1400, "height": 850})


@pytest.mark.parametrize("wrong, typed, stored_as", [("12,5", "10+2.5", 12.5), ("", "1cm", 10), ("0", "4", 4)])
def test_a_drawing_dialog_reads_its_numbers_as_the_panels_do(drawing, wrong, typed, stored_as):
    drawing.evaluate("async () => { await T.run('drawing_new', {}); await app.dwg.load(); }")
    loaded(drawing)
    drawing.locator(".dw-btn", has_text="Note").first.click()
    spot = drawing.locator(".dw-host svg").bounding_box()
    drawing.mouse.click(spot["x"] + spot["width"] / 2, spot["y"] + spot["height"] / 2)
    drawing.locator("#dwn").fill("Deburr")
    drawing.locator("#dws").fill(wrong)
    drawing.locator("#modal-box .primary").click()
    assert drawing.locator("#dws").get_attribute("aria-invalid") == "true" and drawing.locator("#dws").input_value() == wrong
    drawing.locator("#modal-box .field-err", has_text="Height (mm): enter a number above 0").wait_for()
    assert drawing.evaluate("async () => (await T.run('get_model')).result.drawing.sheets[0].notes") in ([], None)
    drawing.locator("#dws").fill(typed)
    drawing.locator("#modal-box .primary").click()
    drawing.locator("#modal").wait_for(state="hidden")
    notes = drawing.evaluate("async () => (await T.run('get_model')).result.drawing.sheets[0].notes")
    assert [n["size"] for n in notes] == [stored_as]


def test_a_length_driven_by_an_equation_is_shown_as_its_text_in_inches(page):  # noqa: F811
    page.evaluate("async () => { await T.run('set_units', {units: 'in'}); await T.run('set_global_variable', {name: 'w', expression: 50}); }")
    page.evaluate(PART, RECTANGLE)
    page.evaluate("""async () => { const r = await T.run('set_equation', {target: 'D1@Boss-Extrude1', expression: '"w"/2'});
        if (!r.ok) throw new Error(r.error); await app.refresh(); }""")
    panel(page, "Boss-Extrude1")
    assert box(page, "depth").input_value() == '="w"/2'
    ok(page)
    page.wait_for_function("!app.pm.active && !app.refreshing")
    assert stored(page, "depth") == '="w"/2'


def test_the_first_click_after_a_wrong_value_counts(page):  # noqa: F811
    page.evaluate(PART, RECTANGLE)
    page.set_viewport_size({"width": 1024, "height": 600})
    try:
        panel(page, "Boss-Extrude1")
        page.wait_for_timeout(800)  # (the preview asked for on opening has answered: the panel has its full message)
        depth = box(page, "depth")
        depth.fill("12,5")
        draft = page.locator("#pm label.pm-check", has_text="Draft On/Off")
        at = draft.bounding_box()
        page.mouse.click(at["x"] + 8, at["y"] + at["height"] / 2)
        assert draft.locator("input").is_checked()
        # the click drew the panel again: what was typed is still there, marked, and OK does not take the old value
        assert depth.input_value() == "12,5" and depth.get_attribute("aria-invalid") == "true"
        page.locator("#pm .pm-msg.err", has_text="D1: enter a number").wait_for()
        ok(page)
        page.wait_for_timeout(200)
        assert page.evaluate("app.pm.active")
        page.locator("#pm .pm-btn[title=Cancel]").click()
    finally:
        page.set_viewport_size({"width": 1400, "height": 850})


def test_a_length_box_refuses_an_angle(page):  # noqa: F811
    page.evaluate(PART, RECTANGLE)
    panel(page, "Boss-Extrude1")
    depth = box(page, "depth")
    depth.fill("30deg")
    depth.press("Tab")
    assert depth.get_attribute("aria-invalid") == "true"
    page.locator("#pm .pm-btn[title=Cancel]").click()


def test_a_mate_s_value_is_an_angle_or_a_length_by_its_type(page):  # noqa: F811
    page.evaluate("async () => { await T.run('set_units', {units: 'in'}); await app.refresh(); }")
    page.evaluate("async () => { const {SPECS} = await import('/static/js/propman.js'); app.openPM(SPECS.mate); }")
    for kind, key, label, good, bad in (("Angle", "value", "Value", "30deg", "30mm"), ("Distance", "value", "Value (in)", "25.4mm", "30deg"),
                                        ("Limit angle", "lmax", "Maximum", "30deg", "1in")):
        page.locator("#pm .pm-radio label", has_text=kind).first.click()
        field = box(page, key)
        assert field.get_attribute("aria-label") == label
        field.fill(bad)
        field.press("Tab")
        assert field.get_attribute("aria-invalid") == "true", (kind, bad)
        field.fill(good)
        field.press("Tab")
        assert field.get_attribute("aria-invalid") is None, (kind, good)
        assert field.input_value() == ("1" if good == "25.4mm" else "30")
    page.locator("#pm .pm-btn[title=Cancel]").click()


def test_a_drawing_dialog_refuses_an_angle_for_a_length(drawing):
    drawing.evaluate("async () => { await T.run('drawing_new', {}); await app.dwg.load(); }")
    loaded(drawing)
    drawing.locator(".dw-btn", has_text="Note").first.click()
    spot = drawing.locator(".dw-host svg").bounding_box()
    drawing.mouse.click(spot["x"] + spot["width"] / 2, spot["y"] + spot["height"] / 2)
    drawing.locator("#dws").fill("30deg")
    drawing.locator("#modal-box .primary").click()
    assert drawing.locator("#dws").get_attribute("aria-invalid") == "true"


@pytest.mark.parametrize("made, where, wrong", [
    ([["sketch_rectangle", {"corner1": [0, 0], "corner2": [50, 30]}]], [(20, 0), (20, 8)], "30deg"),
    ([["sketch_line", {"start": "ORIGIN", "end": [50, 0]}], ["sketch_line", {"start": "ORIGIN", "end": [40, 25]}]],
     [(30, 0), (24, 15), (35, 9)], "30mm")])
def test_the_dimension_box_refuses_a_unit_of_the_wrong_kind(page, made, where, wrong):  # noqa: F811
    sketch(page, *made)
    page.locator("#cm-buttons").get_by_text("Dimension").click()
    for u, v in where:
        click(page, u, v)
    field = page.locator("#modify > input")
    field.wait_for()
    field.fill(wrong)
    field.press("Enter")
    page.wait_for_timeout(200)
    assert field.count() == 1 and "red" in field.get_attribute("style")
    field.press("Escape")


def test_edit_flange_angle_keeps_the_profile(page):  # noqa: F811
    name = page.evaluate("""async () => {
        await T.run("create_sketch", {});
        await T.run("sketch_rectangle", {sketch: "Sketch1", corner1: [0, 0], corner2: [100, 50]});
        const base = await T.run("base_flange", {sketch: "Sketch1", thickness: 2});
        await T.run("create_sketch", {});
        await T.run("sketch_rectangle", {sketch: "Sketch2", corner1: [-25, 0], corner2: [25, 30]});
        const bend = await T.run("edge_flange", {reference: base.result.feature, sketch: "Sketch2",
            bend_line: [[100, 50], [100, 0]], bend_radius: 3, k_factor: 0.25});
        await app.refresh();
        return bend.result.feature;
    }""")
    panel(page, name)
    box(page, "angle").fill("60")
    ok(page)
    page.wait_for_function("!app.pm.active && !app.refreshing")
    assert stored(page, "angle", name) == 60
    assert stored(page, "sketch", name) == "Sketch2"
    assert stored(page, "k_factor", name) == 0.25
    assert stored(page, "bend_line", name) == [[100, 50], [100, 0]]


def test_renaming_a_flange_to_a_standard_plane_says_why_not(page):  # noqa: F811
    name = page.evaluate("""async () => {
        await T.run("create_sketch", {});
        await T.run("sketch_rectangle", {sketch: "Sketch1", corner1: [0, 0], corner2: [100, 50]});
        const base = await T.run("base_flange", {sketch: "Sketch1", thickness: 2});
        await app.refresh();
        return base.result.feature;
    }""")
    page.evaluate("(name) => app.renameFeature(name)", name)
    page.locator("#rn").fill("Top")
    page.locator("#modal .btn.primary").click()
    page.get_by_text("is the name of a standard plane").wait_for()
    assert page.locator("#rn").input_value() == "Top"  # (the dialog stays for another name)
    assert page.evaluate("(name) => app.model.features.some((f) => f.name === name)", name)
    assert len(page.said) == 1 and "400" in page.said.pop()  # (the browser notes the refused request)
