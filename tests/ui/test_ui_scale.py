"""The page with many faces on screen, in a real browser: the work of highlighting is counted, not timed. Needs
Playwright, like test_ui_smoke.py."""

import os
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest

sync_api = pytest.importorskip("playwright.sync_api", reason="Playwright is not installed")

ROOT = Path(__file__).resolve().parent.parent.parent
TOKEN = "ui-scale-token-0123456789abcdefghijklmnopqrstuv"
PAGE_KEY = os.environ["OPENSWX_PAGE_KEY"]  # (set in conftest)


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = dict(os.environ, OPENSWX_HOME=str(tmp_path_factory.mktemp("home")), OPENSWX_TOKEN=TOKEN, OPENSWX_AUTOSAVE="off",
               OPENSWX_LOG="off", OPENSWX_PLUGINS="off", OPENSWX_SHOW_HOME="0", OPENSWX_UI_EVAL="1")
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
        page = browser.new_page(viewport={"width": 1000, "height": 700})
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(f"{server}/?token={TOKEN}&page={PAGE_KEY}")
        page.wait_for_function("window.app && window.app.version >= 0")
        yield page
        assert not errors, errors
        browser.close()


SCENE = """(components) => { // a display mesh of that many components, 6 faces and 2 edges each
  const faces = [], edges = [];
  for (let c = 0; c < components; c++) {
    for (let i = 0; i < 6; i++) faces.push({ id: `P-${c}/Face${i}`, type: 'plane', component: `P-${c}`, v: [c, i, 0, c + 1, i, 0, c, i + 1, 0], t: [0, 1, 2] });
    for (let i = 0; i < 2; i++) edges.push({ id: `P-${c}/Edge${i}`, p: [c, i, 0, c + 1, i, 0] });
  }
  window.app.vp.setMesh({ faces, edges, sketches: [], planes: [] });
}"""


def test_highlighting_reads_the_selection_once(page):
    """Selecting many faces looks at each selected item a few times, however many faces are on screen (it was once
    for every face and edge: a box selection in a large assembly took selection x scene steps)."""
    reads = {}
    for components in (20, 80):
        page.evaluate(SCENE, components)
        reads[components] = page.evaluate("""() => {
          let n = 0;
          const item = (id) => ({ get kind() { n++; return 'face'; }, id });
          window.app.vp.setSelection([...window.app.vp.faces.keys()].slice(0, 60).map(item));
          return n;
        }""")
    assert reads[20] == reads[80] <= 60 * 10


def test_highlight_colours(page):
    """What is coloured: the picked face apart from its component, the picked edge, a sketch item of the right
    sketch only, and nothing once the selection is cleared."""
    page.evaluate(SCENE, 3)
    got = page.evaluate("""() => {
      const vp = window.app.vp, col = (o) => o.material.color.getHex(), out = {};
      const face = (id) => col(vp.faces.get(id)), edge = (id) => col(vp.edges.get(id));
      const mark = (sketch) => { const c = { hex: null, setHex(h) { this.hex = h; } };
        return { userData: { id: 'e1', sketch, baseColor: 1 }, material: { color: c, dispose() {} } }; };
      const ents = [mark('Sketch1'), mark('Sketch2')], were = vp.sketchEnts;
      vp.setSelection([]); // (a new mesh keeps the selection)
      const plain = [face('P-0/Face0'), edge('P-0/Edge0')];
      vp.sketchEnts = ents;
      vp.setSelection([{ kind: 'face', id: 'P-1/Face2' }, { kind: 'edge', id: 'P-2/Edge1' }, { kind: 'sketch', id: 'e1', sketch: 'Sketch2' }]);
      out.others = [face('P-0/Face0'), edge('P-0/Edge0')].every((c, i) => c === plain[i]);
      out.face = face('P-1/Face2') !== face('P-1/Face3') && face('P-1/Face3') !== plain[0];
      out.edge = edge('P-2/Edge1') !== edge('P-2/Edge0') && edge('P-2/Edge0') !== plain[1];
      out.sketch = ents[0].material.color.hex === 1 && ents[1].material.color.hex !== 1;
      vp.setSelection([]);
      out.cleared = [...vp.faces.values()].every((m) => col(m) === plain[0]) && [...vp.edges.values()].every((l) => col(l) === plain[1]);
      vp.sketchEnts = were;
      return out;
    }""")
    assert got == {"others": True, "face": True, "edge": True, "sketch": True, "cleared": True}
