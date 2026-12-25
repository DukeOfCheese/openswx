"""Task Pane > Build it in a real browser: the parts, and the assembly shown a step at a time."""

from test_ui_smoke import HELPERS, PAGE_KEY, TOKEN, page, server  # noqa: F401 - the server and the browser page

SHOTS = None  # (set to a folder by hand to look at the pages)


def test_step_through_an_assembly(server, page):  # noqa: F811
    page.set_viewport_size({"width": 1400, "height": 850})
    page.goto(f"{server}/?token={TOKEN}&page={PAGE_KEY}")
    page.wait_for_function("window.app && window.app.version >= 0")
    page.evaluate(HELPERS)
    page.evaluate("""async () => {
        const box = async (name, x, y, z) => { await T.run('new_part', {name}); await T.run('create_sketch', {plane: 'Front'});
            await T.run('sketch_rectangle', {sketch: 'Sketch1', corner1: [0, 0], corner2: [x, y]}); await T.run('extrude', {sketch: 'Sketch1', depth: z}); };
        await box('Base', 60, 40, 5); await box('Post', 10, 10, 50);
        await T.run('new_assembly', {name: 'Stand'});
        await T.run('insert_component', {source: 'Base', position: [0, 0, 0]}); await T.run('insert_component', {source: 'Post', position: [0, 0, 20]});
        const f = (await T.run('get_topology')).result.faces, at = (c, z) => f.find(x => x.id.startsWith(c) && x.normal[2] * z > 0.99).id;
        const m = await T.run('add_mate', {type: 'coincident', entity1: at('Post-1', -1), entity2: at('Base-1', 1)});
        if (!m.ok) throw new Error(m.error);
        await app.refresh(); app.vp.zoomFit(false); app.buildIt();
    }""")
    page.wait_for_selector("#tp-build .bi-steps")
    text = page.inner_text("#tp-build")
    assert "Start with Base-1." in text and "Add Post-1 to Base-1" in text and "No supports." in text
    shown = "() => [...new Set([...app.vp.faces.values()].filter(m => m.visible).map(m => m.userData.id.split('/')[0]))].sort()"
    assert page.evaluate(shown) == ["Base-1", "Post-1"]
    page.click("#tp-build [data-act=next]")
    page.wait_for_selector("#tp-build [data-step='0'].on")
    assert page.evaluate(shown) == ["Base-1"]
    page.click("#tp-build [data-act=next]")
    page.wait_for_selector("#tp-build [data-step='1'].on")
    assert page.evaluate(shown) == ["Base-1", "Post-1"] and page.evaluate("[...app.vp.selFaces].every(f => f.startsWith('Post-1/')) && app.vp.selFaces.size === 6")
    if SHOTS:
        page.screenshot(path=f"{SHOTS}/build.png")
    page.click("#tp-build [data-step='0']")
    page.wait_for_selector("#tp-build [data-step='0'].on")
    page.fill("#tp-build [data-bed='0']", "4")  # (thinner than the base's thinnest side: a 20 mm bed takes it on edge)
    page.keyboard.press("Tab")
    page.wait_for_function("document.querySelector('#tp-build').innerText.includes('does not fit')")
    page.click(".tp-tab[data-pane=props]")  # leaving the pane: the whole model again
    assert page.evaluate(shown) == ["Base-1", "Post-1"] and page.evaluate("app.vp.selFaces.size") == 0
    assert not page.errors
