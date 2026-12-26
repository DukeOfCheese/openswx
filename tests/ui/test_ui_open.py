"""Opening files in a real browser never fails silently (issue #54): a file that opens shows its document and
tab, a file from which nothing opens shows an error and leaves the open documents as they were, and a file that
opens only in part (an assembly with components left out) shows a warning. Needs Playwright, like
test_ui_smoke.py. The SOLIDWORKS containers are synthesised around a Parasolid partition (tests/data/xt)."""

import json
import os
import socket
import struct
import subprocess
import sys
import time
import urllib.request
import zlib
from pathlib import Path

import pytest

sync_api = pytest.importorskip("playwright.sync_api", reason="Playwright is not installed")

ROOT = Path(__file__).resolve().parent.parent.parent
XT = ROOT / "tests" / "data" / "xt" / "drafted_cylinder_partition.xtp"
TOKEN = "ui-open-token-0123456789abcdefghijklmnopqrstuvwx"
PAGE_KEY = os.environ["OPENSWX_PAGE_KEY"]  # (set in conftest)
NS = "http://www.solidworks.com/sw2003/schema"
IDENTITY = "1 0 0 0 0 1 0 0 0 0 1 0 0 0 0 1"


def _package(streams: dict) -> bytes:
    """A minimal SOLIDWORKS 2015+ style package: deflated records with nibble-swapped names."""
    out = b""
    for name, data in streams.items():
        nm = bytes(((c & 0x0F) << 4) | (c >> 4) for c in name.encode())
        z = zlib.compressobj(9, zlib.DEFLATED, -15)
        payload = z.compress(data) + z.flush()
        out += b"\0\0\0\0\x14\x00\x06\x00\x08\x00" + struct.pack("<5I", 0, zlib.crc32(data), len(payload), len(data), len(nm)) + nm + payload
    return out


@pytest.fixture(scope="module")
def files(tmp_path_factory):
    d = tmp_path_factory.mktemp("files")
    body = struct.pack("<I", 0) + bytes(16) + zlib.compress(XT.read_bytes())
    (d / "Cyl.SLDPRT").write_bytes(_package({"Contents/Config-0-Partition": body}))
    (d / "Hollow.SLDPRT").write_bytes(_package({"Contents/Something-Else": b"not geometry"}))
    parts = ["Cyl", "Gone"]  # (Gone: no file beside the assembly)
    xml = (f'<?xml version="1.0" encoding="UTF-8"?><swSolidWorks xmlns="{NS}"><swHeader>'
           r'<swFile id="3" swDocType="ASSEMBLY" swPath="D:\elsewhere\Rig.SLDASM"/>'
           + "".join(f'<swFile id="{10 + i}" swDocType="PART" swPath="D:\\elsewhere\\{p}.SLDPRT"/>' for i, p in enumerate(parts))
           + '</swHeader><swModelList>'
           + "".join(f'<swModel id="{20 + i}" swName="{p}" swConfigurationId="0" swFileRef="{10 + i}"/>' for i, p in enumerate(parts))
           + '<swModel id="2" swName="Rig" swFileRef="3">'
           + "".join(f'<swReference id="{30 + i}" swName="{p}" swReferenceNumber="1" swComponentName="{p}" swSuppressed="NO" '
                     f'swHidden="NO" swModelRef="{20 + i}" swConfigurationId="0" swTransform="{IDENTITY}"/>' for i, p in enumerate(parts))
           + '</swModel></swModelList></swSolidWorks>')
    (d / "Rig.SLDASM").write_bytes(_package({"swXmlContents/COMPINSTANCETREE": xml.encode()}))
    return d


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = dict(os.environ, OPENSWX_HOME=str(tmp_path_factory.mktemp("home")), OPENSWX_TEST_TRASH=str(tmp_path_factory.mktemp("trash")), OPENSWX_TOKEN=TOKEN,
               OPENSWX_AUTOSAVE="off", OPENSWX_LOG="off", OPENSWX_PLUGINS="off", OPENSWX_SHOW_HOME="0")
    proc = subprocess.Popen([sys.executable, "-m", "openswx", "serve", "--port", str(port)], cwd=ROOT, env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    base = f"http://127.0.0.1:{port}"
    try:
        for _ in range(240):
            try:
                urllib.request.urlopen(base + "/api/health", timeout=1).read()
                break
            except OSError:
                time.sleep(0.5)
        else:
            raise RuntimeError("the server did not start")
        yield base
    finally:
        proc.kill()
        proc.wait(10)


@pytest.fixture(scope="module")
def page(server):
    with sync_api.sync_playwright() as p:
        try:
            browser = p.chromium.launch()
        except Exception as exc:  # noqa: BLE001 - no browser binary on this machine
            pytest.skip(f"no browser to drive: {exc}")
        page = browser.new_page(viewport={"width": 1400, "height": 800})
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(f"{server}/?token={TOKEN}&page={PAGE_KEY}")
        page.wait_for_function("window.app && window.app.version >= 0")
        page.evaluate(HELPERS)
        page.evaluate("async () => { await T.run('new_part', {name: 'Kept'}); await window.app.refresh(); }")
        yield page
        assert not errors, errors
        browser.close()


HELPERS = """
window.T = {
  run: (n, a) => window.app.api('/api/command', {name: n, args: a || {}}),
  tabs: () => [...document.querySelectorAll('#doctabs .dt-tab')].map(t => t.dataset.name),
  toasts: (kind) => [...document.querySelectorAll(`#toasts .toast.${kind}`)].map(t => t.textContent),
  clear: () => document.querySelectorAll('#toasts .toast').forEach(t => t.remove()),
  open: async (path) => { T.clear(); const ok = await window.app.openPath(path); return {ok, model: window.app.model.name, tabs: T.tabs(), err: T.toasts('err'), warn: T.toasts('warn')}; },
};
"""


def test_a_file_that_opens_shows_its_document(page, files):
    r = page.evaluate("p => T.open(p)", str(files / "Cyl.SLDPRT"))
    assert r["ok"] and r["model"] == "Cyl" and "Cyl" in r["tabs"]
    assert not r["err"]
    # (no feature tree in this file: the stored body opens, and the user hears the history was not rebuilt)
    assert len(r["warn"]) == 1 and "feature history was not rebuilt" in r["warn"][0]


def test_a_file_from_which_nothing_opens_shows_an_error(page, files):
    """The reporter's case: the command used to answer ok and nothing appeared, without a word."""
    before = page.evaluate("T.tabs()")
    r = page.evaluate("p => T.open(p)", str(files / "Hollow.SLDPRT"))
    assert r["ok"] is False and r["tabs"] == before and r["model"] == "Cyl"
    assert len(r["err"]) == 1 and "Hollow.SLDPRT could not be opened" in r["err"][0]


def test_an_assembly_with_a_missing_component_shows_a_warning(page, files):
    r = page.evaluate("p => T.open(p)", str(files / "Rig.SLDASM"))
    assert r["ok"] and r["model"] == "Rig" and "Rig" in r["tabs"] and not r["err"]
    assert len(r["warn"]) == 1 and r["warn"][0].startswith("1 of 2 components could not be opened") and "Gone-1" in r["warn"][0]


@pytest.mark.parametrize("count", [2, 60])
def test_component_selection_in_tree_and_view(page, tmp_path, count):
    """Repeated blocks with nested names, both individual meshes and large assembly batches."""
    from build123d import Box
    from openswx.core.document import PartDocument
    from openswx.core.features import encode_shape

    part = PartDocument("Block")
    part.add_feature("import", {"brep": encode_shape(Box(10, 10, 10))})
    components = [{"name": f"Row-{i}/Block-1", "part": part.to_dict(), "fixed": True,
                   "x": [0, 0, 0, 20 * (i % 10), 20 * (i // 10), 0]} for i in range(count)]
    path = tmp_path / f"Blocks{count}.oswasm"
    path.write_text(json.dumps({"format": "openswx-assembly", "version": 1, "name": path.stem, "components": components}))
    assert page.evaluate("p => T.open(p)", str(path))["ok"]
    page.evaluate("""() => {
        const v = app.vp;
        v._setView("front", false);
        v.zoomFit(false);
        T.colors = name => [...v.faces.values()].filter(f => f.userData.id.startsWith(name + "/")).map(f => {
            const range = f.batchRange;
            return range ? range.colors.getX(range.offset) : f.material.color.r;
        });
    }""")
    first, last = components[0]["name"], components[-1]["name"]
    base = page.evaluate("T.colors", first)
    rows = page.locator("#tree [data-component]")
    rows.first.click()
    highlighted = page.evaluate("T.colors", first)
    assert len(highlighted) == 6 and all(a != b for a, b in zip(base, highlighted))
    assert page.evaluate("T.colors", last) == base

    def click(x, y, z):
        sx, sy, _ = page.evaluate("p => app.vp.toScreen(p)", [x, y, z])
        page.locator("#view").click(position={"x": sx, "y": sy})

    x, y, _ = components[-1]["x"][3:]
    click(x, y, 5)
    selected = page.locator("#tree [data-component].selected")
    assert selected.get_attribute("data-component") == last
    assert selected.evaluate("r => r.getBoundingClientRect().bottom <= r.parentElement.getBoundingClientRect().bottom + 1")
    assert page.evaluate("app.selection[0].kind") == "face"
    assert page.evaluate("T.colors", first) == base
    assert len(set(page.evaluate("T.colors", last))) == 2  # picked face stands out from its siblings
    rows.first.click(modifiers=["ControlOrMeta"])
    assert selected.count() == 2
    rows.first.click(modifiers=["ControlOrMeta"])
    assert selected.get_attribute("data-component") == last
    click(x + 5, y, 5)
    assert page.evaluate("app.selection[0].kind") == "edge"
    assert selected.get_attribute("data-component") == last
    click(x - 10, y, 5)
    assert selected.count() == 0 and page.evaluate("T.colors", last) == base


def test_dragging_a_component_keeps_a_large_assembly_in_batches(page, tmp_path):
    """The dragged component is one of the bodies drawn: it moves, and is picked, where the mouse takes it, and
    nothing is drawn or uploaded piece by piece, neither then nor after zebra stripes."""
    from build123d import Box
    from openswx.core.document import PartDocument
    from openswx.core.features import encode_shape

    part = PartDocument("Block")
    part.add_feature("import", {"brep": encode_shape(Box(10, 10, 10))})
    components = [{"name": f"Block-{i + 1}", "part": part.to_dict(), "fixed": i == 0,
                   "x": [0, 0, 0, 20 * (i % 10), 20 * (i // 10), 0]} for i in range(60)]
    path = tmp_path / "Floating.oswasm"
    path.write_text(json.dumps({"format": "openswx-assembly", "version": 1, "name": path.stem, "components": components}))
    assert page.evaluate("p => T.open(p)", str(path))["ok"]
    page.wait_for_function("app.model.name === 'Floating' && app.vp.faces.size === 360 && !app.refreshing")
    page.evaluate("""() => {
        const v = app.vp;
        v._setView("front", false);
        v.zoomFit(false);
        T.drawn = () => { v.renderer.render(v.scene, v.camera); const i = v.renderer.info; return [i.render.calls, i.memory.geometries]; };
    }""")
    box = page.locator("#view").bounding_box()

    def screen(x, y):
        sx, sy, _ = page.evaluate("p => app.vp.toScreen(p)", [x, y, 5])
        return sx, sy

    def picked(x, y):
        return page.evaluate("p => app.vp.pick(...p)?.id.split('/')[0]", list(screen(x, y)))

    before = page.evaluate("T.drawn()")
    (x0, y0), (x1, y1) = screen(20, 20), screen(30, 30)  # (Block-12, to between four others)
    page.mouse.move(box["x"] + x0, box["y"] + y0)
    page.mouse.down()
    page.mouse.move(box["x"] + x1, box["y"] + y1, steps=4)
    assert picked(30, 30) == "Block-12" and picked(18, 18) is None
    assert page.evaluate("T.drawn()") == before
    page.mouse.up()
    page.wait_for_function("Math.abs(app.model.components[11].pose[3] - 30) < 1 && !app.refreshing")
    assert picked(30, 30) == "Block-12"
    page.evaluate("app.toggleZebra()")
    assert page.evaluate("T.drawn()") == before
    page.evaluate("app.toggleZebra()")
    assert page.evaluate("T.drawn()") == before


def test_component_tools_use_the_highlighted_occurrences(page):
    """Two picks on one occurrence and a tree row with the same leaf name give exactly two targets."""
    calls = page.evaluate("""async () => {
        const tools = Object.create(app), calls = [];
        tools.selection = [{kind: "face", id: "Left/Plate/Face1"}, {kind: "edge", id: "Left/Plate/Edge2"},
                           {kind: "component", id: "Right/Plate"}];
        tools.run = async (name, args) => { calls.push([name, args.components || args.component]); };
        tools.componentPatternDialog("linear");
        await document.querySelector("#modal-box .primary").onclick();
        tools.mirrorComponentsDialog();
        await document.querySelector("#modal-box .primary").onclick();
        tools.explodeDialog();
        await document.querySelector("#modal-box .primary").onclick();
        await tools.smartFasteners();
        return calls;
    }""")
    both = ["Left/Plate", "Right/Plate"]
    assert calls == [["component_pattern", both], ["mirror_components", both], ["explode_step", both],
                     ["smart_fasteners", "Left/Plate"], ["smart_fasteners", "Right/Plate"]]


def test_open_part_from_tree_face_and_edge_reuses_the_tab(page, tmp_path):
    from build123d import Box
    from openswx.core.document import PartDocument
    from openswx.core.features import encode_shape

    plate = PartDocument("Plate")
    plate.add_feature("import", {"brep": encode_shape(Box(20, 10, 5))})
    path = tmp_path / "Pair.oswasm"
    components = [{"name": f"Frame-{i}/Plate-1", "part": plate.to_dict(), "fixed": True,
                   "x": [0, 0, 0, 30 * i, 0, 0]} for i in range(2)]
    path.write_text(json.dumps({"format": "openswx-assembly", "version": 1, "name": path.stem, "components": components}))
    assert page.evaluate("p => T.open(p)", str(path))["ok"]
    tabs = page.evaluate("T.tabs()")
    page.locator("#tree [data-component]").last.click(button="right")
    menu = page.locator("#ctxmenu").get_by_text("Open Part", exact=True)
    menu.click(timeout=5000)
    page.wait_for_function("app.model.name === 'Plate (copy)' && app.vp.faces.size === 6")
    for x, kind in ((30, "face"), (40, "edge")):
        page.locator("#doctabs .dt-tab[data-name='Pair']").click()
        page.wait_for_function("app.model.name === 'Pair' && app.vp.faces.size === 12")
        page.evaluate("() => { app.vp._setView('front', false); app.vp.zoomFit(false); }")
        sx, sy, _ = page.evaluate("x => app.vp.toScreen([x, 0, 2.5])", x)
        assert page.evaluate("p => app.vp.pick(...p).kind", [sx, sy]) == kind
        page.locator("#view").click(button="right", position={"x": sx, "y": sy})
        menu.click(timeout=5000)
        page.wait_for_function("app.model.name === 'Plate (copy)'")
        assert page.evaluate("T.tabs()") == tabs + ["Plate (copy)"]


def test_open_part_opens_the_parts_own_file_and_the_view_shows_its_edits(page, tmp_path):
    from build123d import Box
    from openswx.core.document import PartDocument
    from openswx.core.features import encode_shape

    plate = PartDocument("Rail")
    plate.add_feature("import", {"brep": encode_shape(Box(20, 10, 5))})
    plate.save(str(tmp_path / "Rail.oswprt"))
    path = tmp_path / "Bench.oswasm"
    path.write_text(json.dumps({"format": "openswx-assembly", "version": 1, "name": path.stem, "components": [
        {"name": f"Rail-{i}", "part": plate.to_dict(), "file": "Rail.oswprt", "fixed": True, "x": [0, 0, 0, 30 * i, 0, 0]}
        for i in (1, 2)]}))
    assert page.evaluate("p => T.open(p)", str(path))["ok"]
    page.locator("#tree [data-component='Rail-2']").click(button="right")
    page.locator("#ctxmenu").get_by_text("Open Part", exact=True).click(timeout=5000)
    page.wait_for_function("app.model.name === 'Rail' && app.vp.faces.size === 6")
    assert page.evaluate("app.model.path").endswith("Rail.oswprt")
    face = page.evaluate("[...app.vp.faces.keys()][0]")
    page.evaluate("f => app.run('shell', { thickness: 1, faces_to_remove: [f] })", face)
    page.locator("#doctabs .dt-tab[data-name='Bench']").click()
    page.wait_for_function("app.model.name === 'Bench' && app.vp.faces.size === 22")  # (both occurrences, hollow)
