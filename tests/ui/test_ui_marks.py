"""Mark for Agent in a real browser: draw a loop round a corner of a block, write a note, and see what an agent gets."""

import base64
import struct

from test_ui_smoke import HELPERS, PAGE_KEY, TOKEN, page, server  # noqa: F401 - the server and the browser page

SHOTS = None  # (set to a folder by hand to look at the pages)


def test_draw_a_loop_and_the_agent_sees_the_edge(server, page):  # noqa: F811
    page.set_viewport_size({"width": 1400, "height": 850})
    page.goto(f"{server}/?token={TOKEN}&page={PAGE_KEY}")
    page.wait_for_function("window.app && window.app.version >= 0")
    page.evaluate(HELPERS)
    page.evaluate("""async () => {
        await T.run('new_part', {name: 'Marked'});
        await T.run('create_sketch', {plane: 'Top'});
        await T.run('sketch_rectangle', {sketch: 'Sketch1', corner1: [0, 0], corner2: [40, 20]});
        await T.run('extrude', {sketch: 'Sketch1', depth: 30});
        await app.refresh(); app.vp.setView('isometric');
    }""")
    page.wait_for_timeout(700)
    # the upright edge nearest the camera, and where its middle is on the page
    want = page.evaluate("""async () => {
        app.vp.zoomFit(false);
        const t = (await T.run('get_topology')).result.edges.filter(e => Math.abs(e.length - 30) < 1e-6);
        const s = t.map(e => ({name: e.name, id: e.id, s: app.vp.toScreen(e.point)})).sort((a, b) => a.s[2] - b.s[2])[0];
        const r = document.querySelector('#view').getBoundingClientRect();
        return {id: s.id, name: s.name, x: r.left + s.s[0], y: r.top + s.s[1]};
    }""")
    page.keyboard.press("m")
    x, y = want["x"], want["y"]
    corners = [(x - 30, y - 30), (x + 30, y - 30), (x + 30, y + 30), (x - 30, y + 30), (x - 30, y - 24)]
    page.mouse.move(*corners[0])
    page.mouse.down()
    for c in corners[1:]:
        page.mouse.move(*c, steps=6)
    page.mouse.up()
    page.wait_for_selector(".mark-form")
    assert "2 faces, 1 edge" in page.inner_text(".mark-form")
    if SHOTS:
        page.screenshot(path=f"{SHOTS}/form.png")
    page.keyboard.type("Round this edge, 3 mm")
    page.keyboard.press("Enter")
    page.wait_for_selector(".mark-row")
    assert "Round this edge, 3 mm" in page.inner_text("#tp-agent")
    assert page.locator("svg.marks g").count() == 1
    got = page.evaluate("async () => (await T.run('list_marks', {id: 'M1'})).result")
    mark = got["marks"][0]
    assert [e["name"] for e in mark["edges"]] == [want["name"]]
    png = base64.b64decode(got["png_base64"])
    w, h = struct.unpack(">II", png[16:24])
    assert 300 < w <= 1200 and h > 200
    # the model and the loop are both in the picture (not a blank canvas): their colours are there
    colours = page.evaluate("""async (b64) => {
        const i = new Image(); i.src = 'data:image/png;base64,' + b64; await i.decode();
        const c = document.createElement('canvas'); c.width = i.width; c.height = i.height; const g = c.getContext('2d'); g.drawImage(i, 0, 0);
        const d = g.getImageData(0, 0, c.width, c.height).data; let ink = 0, other = 0;
        for (let k = 0; k < d.length; k += 4) { if (d[k] > 215 && d[k + 1] < 120 && d[k + 2] < 50) ink++; else if (d[k] !== 0xee || d[k + 1] !== 0xf1) other++; }
        return [ink, other];
    }""", got["png_base64"])
    assert colours[0] > 200 and colours[1] > 5000
    if SHOTS:
        page.screenshot(path=f"{SHOTS}/listed.png")
        open(f"{SHOTS}/picture.png", "wb").write(png)
    # the agent's answer ticks it off
    page.evaluate("async () => { await T.run('resolve_mark', {id: 'M1', reply: 'Filleted, R3.'}); }")
    page.wait_for_function("document.querySelector('.mark-row.done')")
    assert "Filleted, R3." in page.inner_text("#tp-agent") and page.locator("svg.marks g").count() == 0
    assert not page.errors


def test_escape_leaves_marking_and_empty_space_is_refused(page):  # noqa: F811
    page.keyboard.press("m")
    assert page.evaluate("!!app.marking")
    page.keyboard.press("Escape")
    assert page.evaluate("!app.marking && !document.querySelector('#graphics').classList.contains('marking')")
    page.keyboard.press("m")
    r = page.evaluate("(() => { const r = document.querySelector('#view').getBoundingClientRect(); return [r.left, r.bottom]; })()")
    page.mouse.click(r[0] + 60, r[1] - 60)
    page.wait_for_function("[...document.querySelectorAll('.toast')].some(t => t.textContent.includes('Nothing of the model'))")
    assert page.locator(".mark-form").count() == 0
    page.keyboard.press("Escape")
    assert not page.errors
