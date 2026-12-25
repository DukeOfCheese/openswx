"""Insert > Reference Photos in a real browser: shown on its plane, and scaled by clicking two points."""

import pytest
from test_ui_smoke import HELPERS, PAGE_KEY, TOKEN, page, server  # noqa: F401 - the server and the browser page

SHOTS = None  # (set to a folder by hand to look at the pages)


def test_scale_a_photo_by_two_points(server, page, tmp_path):  # noqa: F811
    ImageDraw = pytest.importorskip("PIL.ImageDraw")
    from PIL import Image
    im = Image.new("RGB", (800, 400), "#dfe7d5")
    d = ImageDraw.Draw(im)
    d.rounded_rectangle((200, 100, 600, 300), 40, fill="#50606e")
    d.ellipse((250, 170, 310, 230), fill="#dfe7d5")
    im.save(tmp_path / "plate.png")
    page.set_viewport_size({"width": 1400, "height": 850})
    page.goto(f"{server}/?token={TOKEN}&page={PAGE_KEY}")
    page.wait_for_function("window.app && window.app.version >= 0")
    page.evaluate(HELPERS)
    page.evaluate("async () => { await T.run('new_part', {name: 'Plate'}); await app.refresh(); app.photosDialog(); }")
    page.fill("#askp", str(tmp_path / "plate.png"))
    page.click("#modal .btn.primary")
    page.wait_for_selector(".ph-pick img")
    b = page.locator(".ph-pick img").bounding_box()
    for x in (200, 600):  # the plate's left and right sides
        page.mouse.click(b["x"] + b["width"] * x / 800, b["y"] + b["height"] / 2)
    page.fill("#ph-len", "50")
    if SHOTS:
        page.screenshot(path=f"{SHOTS}/photo_scale.png")
    page.click("#modal .btn.primary")
    page.wait_for_function("app.photos?.[0]?.size[0] > 95 && app.vp.groups.photos.children.length === 1")
    assert page.evaluate("app.photos[0].size[0]") == pytest.approx(100, rel=0.01)
    page.wait_for_function("app.vp.groups.photos.children[0].material.map.image?.width === 800")
    xs = page.evaluate("app.photoCorners(app.photos[0]).map(p => p.x)")
    assert max(xs) - min(xs) == pytest.approx(100, rel=0.01)
    page.wait_for_timeout(600)  # (the view turns to the photo)
    if SHOTS:
        page.screenshot(path=f"{SHOTS}/photo_view.png")
    page.evaluate("app.photosDialog()")
    page.click("#modal [data-hide]")
    page.wait_for_function("app.vp.groups.photos.children.length === 0")
    assert not page.errors


def test_what_a_file_says_is_not_read_as_html(page):  # noqa: F811
    page.evaluate("""() => {  // (a photo's id and picture come from the part's file, which can be anyone's)
        const bad = '"><i class="injected"></i>';
        app.photos = [{id: bad, name: bad, plane: bad, size: [10, 5], pixels: [2, 1], center: [0, 0], rotation: 0, opacity: 0.6, visible: true, frame: null}];
        app.photoData = new Map([[bad, bad]]);
        app.photosDialog();
    }""")
    assert page.locator("#modal .ph-row").count() == 1 and page.locator(".injected").count() == 0
    page.click("#modal [data-edit]")  # (the id still finds its photo)
    page.wait_for_selector(".ph-pick img", state="attached")
    assert page.locator(".injected").count() == 0
    page.evaluate("app.refresh()")
    assert not page.errors
