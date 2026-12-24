"""The page's side of regions (web/js), run in node with its imports stubbed."""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")

JS = Path(__file__).resolve().parent.parent / "openswx" / "web" / "js"

STUBS = """
const THREE = {}, SPECS = {}, el = () => ({}), icon = () => "";
const escapeHtml = (s) => s;
"""


def run(tmp_path, module: str, script: str):
    """Run `script` (with `install` and `App`) against web/js/<module>.js; what it prints, as JSON."""
    source = re.sub(r"^import .*$", "", (JS / f"{module}.js").read_text(encoding="utf-8"), flags=re.M)
    (tmp_path / "m.mjs").write_text(STUBS + source, encoding="utf-8")
    install = {"collab": "installCollab", "files": "installBrowser"}[module]
    (tmp_path / "t.mjs").write_text(f"""
const nodes = {{}};
const node = (name) => nodes[name] ||= {{ name, innerHTML: "", value: "", isConnected: true,
  querySelector: (s) => node(name + " " + s), querySelectorAll: () => [], addEventListener() {{}} }};
globalThis.document = {{ querySelector: (s) => node(s), querySelectorAll: () => [] }};
const {{ {install}: install }} = await import("./m.mjs");
class App {{}}
App.prototype.newPartChoosers = [];
install(App);
const app = new App();
{script}
""", encoding="utf-8")
    r = subprocess.run(["node", str(tmp_path / "t.mjs")], capture_output=True, encoding="utf-8", cwd=tmp_path,
                       timeout=60)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def test_the_team_page_shows_the_organisations_region(tmp_path):
    html = run(tmp_path, "collab", """
const box = node("box");
app.collabDrawTeam(box, { id: "ob", name: "B", role: "member" }, null, {},
  { org: { id: "ob", region_name: "Europe" }, members: [], invites: [], project_members: null });
console.log(JSON.stringify(box.innerHTML));
""")
    assert "Region: Europe" in html


JOIN = """
const state = { view: "cloud|", trail: [{ root: "cloud", key: "" }], listing: { entries: [] }, kids: new Map() };
let listed = 0, full = 0, trees = 0;
app.homeOpen = true;
app.fbState = () => state;
app.fbCloudChanged = () => { full++; };
app.fbDrawTree = () => { trees++; };
app.fbLoad = async (first) => { if (first) throw new Error("drawn from the start"); listed++;
  if (listed >= THERE_AT) state.listing = { entries: [{ key: "org:ob" }] }; };
app.collabCmd = async () => ({ org: { id: "ob", name: "B" }, role: "member" });
app.toast = () => {};
const body = node("body");
app.fbAccountWire(body);
body.querySelector("#cl-code").value = "tok";
const started = Date.now();
await body.querySelector("#cl-join").onclick();
const clicked = Date.now() - started;
MEANWHILE
await new Promise((r) => setTimeout(r, 6500));
console.log(JSON.stringify({ listed, full, trees, clicked }));
"""


@pytest.mark.parametrize("there_at", [1, 3, 99])
def test_a_joined_organisation_is_listed_again_until_it_is_there(tmp_path, there_at):
    got = run(tmp_path, "files", JOIN.replace("THERE_AT", str(there_at)).replace("MEANWHILE", ""))
    assert got["clicked"] < 400  # (the page is not held up)
    assert got["full"] == 1  # (the page is drawn once, for the join; after that only the list)
    if there_at == 99:
        assert 3 <= got["listed"] <= 8  # (gives up after about five seconds)
    else:
        assert got["listed"] == there_at and got["trees"] == 1


@pytest.mark.parametrize("view", ["@recent", "@issues", "local|"])
def test_listing_again_stops_when_another_page_is_shown(tmp_path, view):
    trail = '[{ root: "local", key: "" }]' if view == "local|" else "[]"
    got = run(tmp_path, "files", JOIN.replace("THERE_AT", "99").replace(
        "MEANWHILE", f'state.view = "{view}"; state.trail = {trail};'))
    assert got["listed"] == 0 and got["full"] == 1


def test_a_code_being_typed_outlives_a_new_listing(tmp_path):
    got = run(tmp_path, "files", """
const state = { trail: [{ root: "cloud", key: "" }], info: new Map(), sel: null, me: {} };
app.fbState = () => state;
for (const f of ["fbBar", "fbBanner", "fbDropTarget", "fbAccountWire", "fbLive"]) app[f] = () => {};
app.fbAccountHtml = () => "";
const body = node("#home .fb-body"), code = () => body.querySelector("#cl-code");
let html = "", focused = 0, caret = null;
Object.defineProperty(body, "innerHTML", { get: () => html, set: (v) => { html = v;
  nodes["#home .fb-body #cl-code"] = { value: "", focus() { focused++; }, setSelectionRange(a, b) { caret = [a, b]; } }; } });
body.innerHTML = "";
Object.assign(code(), { value: "half a co", selectionStart: 4, selectionEnd: 4 });
document.activeElement = code();
app.fbDrawList({ entries: [{ root: "cloud", key: "org:oa", name: "A", kind: "folder" }] });
console.log(JSON.stringify({ value: code().value, focused, caret }));
""")
    assert got == {"value": "half a co", "focused": 1, "caret": [4, 4]}


def test_the_cloud_list_marks_an_organisation_that_cannot_be_reached(tmp_path):
    html = run(tmp_path, "files", """
const state = { trail: [{ root: "cloud", key: "" }], info: new Map(), sel: null, me: {} };
app.fbState = () => state;
for (const f of ["fbBar", "fbBanner", "fbDropTarget", "fbAccountWire", "fbLive"]) app[f] = () => {};
app.fbAccountHtml = () => "";
app.fbDrawList({ entries: [
  { root: "cloud", key: "org:oa", name: "A", kind: "folder", sync: null },
  { root: "cloud", key: "org:ob", name: "B", kind: "folder", sync: { offline: true, unavailable: true } }] });
console.log(JSON.stringify(node("#home .fb-body").innerHTML));
""")
    rows = dict(re.findall(r'data-key="(org:o.)"(.*?)</tr>', html, re.S))
    assert "Cannot be reached" in rows["org:ob"] and "Cannot be reached" not in rows["org:oa"]
