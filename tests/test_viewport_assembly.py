"""Exercise the viewport's geometry and picking without a browser or GPU."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from openswx import session as S


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_assembly_picking(tmp_path):
    from build123d import Box
    from openswx.core.features import encode_shape

    S.call("new_part", {"name": "Block"})
    S.APP.doc.add_feature("import", {"brep": encode_shape(Box(2, 2, 2))})
    S.call("new_assembly", {"name": "Pair"})
    S.call("insert_component", {"source": "Block"})
    S.call("insert_component", {"source": "Block", "position": [0, 0, 4]})
    frames = {"original": S.get_mesh()}
    S.call("move_component", {"name": "Block-2", "position": [5, 0, 4]})
    frames["moved"] = S.get_mesh()
    S.call("explode_step", {"components": ["Block-2"], "direction": [-1, 0, 0], "distance": 10})
    frames["exploded"] = S.get_mesh()
    S.call("set_exploded", {"exploded": False})
    frames["collapsed"] = S.get_mesh()
    (tmp_path / "frames.json").write_text(json.dumps(frames))

    web = Path(__file__).resolve().parents[1] / "openswx" / "web"
    # Resolve the page's import map against the same vendored Three.js.
    shutil.copytree(web / "js", tmp_path / "js")
    (tmp_path / "package.json").write_text('{"type":"module"}')
    three = tmp_path / "node_modules" / "three"
    three.mkdir(parents=True)
    (three / "package.json").write_text('{"type":"module","main":"index.js"}')
    shutil.copyfile(web / "vendor" / "three.module.min.js", three / "index.js")
    script = """
import { readFileSync } from "node:fs";
import assert from "node:assert/strict";
import * as THREE from "three";
import { Viewport } from "./js/viewport.js";

const vp = Object.create(Viewport.prototype);
Object.assign(vp, {
  w: 200, h: 200, viewHeight: 20, groups: {}, listeners: {}, style: "shaded_edges",
  camera: new THREE.OrthographicCamera(-10, 10, 10, -10, -100, 100),
  selection: [], sketchEnts: [], faces: new Map(), edges: new Map(), planeObjs: new Map(), refObjs: new Map(),
  hiddenComponents: new Set(), selectedParts: new Set(),
  selFaces: new Set(), hoverFaces: new Set(),
});
vp.camera.position.z = 20;
vp.camera.updateMatrixWorld();
for (const name of ["body", "edges", "sketch", "planes", "refs"]) vp.groups[name] = new THREE.Group();

const { original, moved, exploded, collapsed } = JSON.parse(readFileSync("frames.json"));
const moving = "Block-2";

// Exhaustive search in original mesh order, independent of the bounds index.
const exhaustive = Object.create(vp);
exhaustive._candidates = function* (kind) {
  for (const obj of this[kind].values()) if (obj.visible) yield obj;
};
function compare() {
  for (const x of [35, 40, 44, 50, 60, 90, 100, 110, 140, 150, 156, 160, 165]) {
    for (const y of [90, 100, 104, 110]) {
      for (const kinds of [null, ["face"], ["vertex"], ["edge"]]) {
        assert.deepEqual(vp.pick(x, y, {kinds}), exhaustive.pick(x, y, {kinds}));
      }
      assert.deepEqual(vp.pickAll(x, y), exhaustive.pickAll(x, y));
    }
  }
}

vp.setMesh(original);
assert.ok(vp.pick(100, 100).id.startsWith("Block-2/"));
compare();
vp.setMesh(moved);
assert.ok(vp.pick(100, 100).id.startsWith("Block-1/"));
assert.ok(vp.pick(150, 100).id.startsWith("Block-2/"));
compare();
vp.setHiddenComponents([moving]);
assert.equal(vp.pick(150, 100), null);
assert.equal(vp.pick(160, 100), null);
assert.equal(vp.pick(160, 110, {kinds: ["vertex"]}), null);
compare();
vp.setHiddenComponents([]);
vp.setMesh(exploded);
assert.equal(vp.pick(150, 100), null);
assert.ok(vp.pick(50, 100).id.startsWith("Block-2/"));
compare();
vp.setMesh(collapsed);
assert.ok(vp.pick(150, 100).id.startsWith("Block-2/"));
compare();

// At a corner several projected edges coincide. Cast once and skip the other block.
let queries = 0;
const faceHits = vp._faceHits.bind(vp);
vp._faceHits = ray => { queries++; return faceHits(ray); };
assert.equal(vp.pick(160, 110).kind, "edge");
assert.equal(queries, 1);
assert.equal([...vp._candidates("faces", vp.ray(150, 100).ray)].length, 6);
assert.equal([...vp._candidates("edges", vp._edgeAperture(160, 110, 5))].length, 12);
delete vp._faceHits;

// During playback the mesh itself stays put and only the object transform changes.
vp.setComponentPoses({[moving]: [0,0,0,-5,0,4]}, {[moving]: [0,0,0,5,0,4]});
assert.equal(vp.pick(150, 100), null);
assert.equal(vp.pick(50, 100).kind, "face");
assert.equal(vp.pick(60, 100).kind, "edge");
compare();
vp.setComponentPoses(null, {});
// All three edges are behind the same face. The last occurrence segment
// distinguishes nested instances with a common parent.
const front = "Frame-1/Rail-2", back = "Frame-1/Rail-3";
const face = {id: front + "/Face0", v: [-5,-5,1, 5,-5,1, 0,5,1], t: [0,1,2]};
const edges = [0, 1, 2].map(i => ({id: back + "/Edge" + i, p: [-1,0,0, 1,0,0]}));
vp.setMesh({faces: [face], edges});
assert.equal(vp.pick(100, 100).id, face.id);
assert.equal(vp.pickAll(100, 100).length, 4);
vp.setHiddenComponents([front]);
assert.equal(vp.pick(100, 104).id, edges[0].id);
assert.equal(vp.pick(100, 106), null);
vp.setHiddenComponents([]);
vp.setDeformation({[face.id]: [[10,0,0], [10,0,0], [10,0,0]]});
assert.equal(vp.pick(195, 100).id, face.id);
vp.setDeformation(null);
assert.equal(vp.pick(100, 100).id, face.id);

vp.setMesh(collapsed);
vp.camera = new THREE.PerspectiveCamera(60, 1, 0.1, 100);
vp.camera.position.z = 20;
vp.camera.updateMatrixWorld();
compare();

function checkBatches() {
  const front = "Frame-1/Rail-2", back = "Frame-1/Rail-3";
  const faces = [{ component: front, id: front + "/Face0", v: [-5,-5,1, 5,-5,1, 0,5,1], t: [0,1,2] }];
  const edges = Array.from({length: 1001}, (_, i) => ({
    id: back + "/Edge" + i, p: [-1,0,0, 0,0,0, 1,0,0],
  }));
  vp.setMesh({faces, edges});
  assert.equal(vp.groups.edges.children.length, 1);
  assert.equal(vp.groups.edges.children[0].geometry.index.count, 4 * edges.length);
  const surface = vp.batches.get(front).body.geometry.attributes.color;
  const lines = vp.batches.get(back).lines.geometry.attributes.color;
  const base = surface.getX(0), lineVersion = lines.version;
  vp.setSelection([{kind: "component", id: front}]);
  assert.notEqual(surface.getX(0), base);
  assert.equal(lines.version, lineVersion);
  vp.setSelection([{kind: "edge", id: back + "/Edge0"}]);
  assert.equal(surface.getX(0), base);
  assert.notEqual(lines.getZ(0), lines.getZ(3)); // The picked edge stands out from the rest of its component.
  vp.setSelection([]);
  assert.equal(lines.getZ(0), lines.getZ(3));
  vp.setHiddenComponents([front]);
  assert.equal(vp.batches.get(front).body.visible, false);
  assert.equal(vp.pick(100, 104).id, back + "/Edge0");
  vp.setHiddenComponents([]);
}
checkBatches();

// Two plates of one face each (the second at x 5..9), and enough edges to be drawn in batches.
function plates() {
  const plate = (name, x) => ({component: name, id: name + "/Face0", v: [x,-2,0, x+4,-2,0, x+4,2,0, x,2,0], t: [0,1,2, 0,2,3]});
  vp.setMesh({faces: [plate("Left-1", -9), plate("Right-1", 5)],
    edges: Array.from({length: 1001}, (_, i) => ({id: "Right-1/Edge" + i, p: [5,-2,0, 9,-2,0]}))});
}
const drawn = () => [...vp.groups.body.children, ...vp.groups.edges.children];
const geometries = () => drawn().map(o => o.geometry);
const color = (name, i = 0) => new THREE.Color().fromBufferAttribute(vp.batches.get(name).body.geometry.attributes.color, i).getHex();
const at = {"Left-1": [0,0,0,0,0,0], "Right-1": [0,0,0,0,0,0]};
vp.camera = new THREE.OrthographicCamera(-10, 10, 10, -10, -100, 100);
vp.camera.position.z = 20;
vp.camera.updateMatrixWorld();

// A drag moves the component's batch: nothing is split, built again or uploaded again.
plates();
const before = geometries();
assert.equal(before.length, 3);
const versions = () => geometries().flatMap(g => Object.values(g.attributes).map(a => a.version));
const uploaded = versions();
vp.setComponentPoses({"Right-1": [0,0,0,-3,5,0]}, at);
assert.deepEqual(geometries(), before);
assert.deepEqual(versions(), uploaded);
const { body, lines } = vp.batches.get("Right-1");
assert.deepEqual(new THREE.Vector3().setFromMatrixPosition(body.matrixWorld).toArray(), [-3, 5, 0]);
assert.deepEqual(lines.matrixWorld.toArray(), body.matrixWorld.toArray());
assert.ok(vp.batches.get("Left-1").body.matrixAutoUpdate);
assert.equal(vp.pick(170, 100), null);
assert.equal(vp.pick(140, 50).id, "Right-1/Face0"); // (its place in the picture: x 4, y 5)
assert.equal(vp.pick(140, 70).kind, "edge");
vp.setSelection([{kind: "component", id: "Right-1"}]);
assert.notEqual(color("Right-1"), color("Left-1"));
vp.setSelection([]);
compare();
// Another one is moved in the next frame: the first is back where it was.
vp.setComponentPoses({"Left-1": [0,0,Math.PI/2,0,0,0]}, at);
assert.equal(vp.pick(170, 100).id, "Right-1/Face0");
assert.equal(vp.pick(100, 170).id, "Left-1/Face0");
compare();
vp.setComponentPoses(null, {});
assert.equal(vp.pick(30, 100).id, "Left-1/Face0");
assert.deepEqual(geometries(), before);
compare();

// Zebra stripes and analysis colours are drawn by the batches, and leave them as they were.
const material = body.material, base = color("Left-1");
vp.zebraTex = new THREE.Texture();
vp.setZebra(true);
assert.ok(vp.groups.body.children.every(m => m.material.isMeshMatcapMaterial));
assert.equal(color("Left-1"), 0xffffff);
vp.setHover({kind: "face", id: "Left-1/Face0"});
assert.notEqual(color("Left-1"), 0xffffff);
vp.setHover(null);
assert.equal(color("Left-1"), 0xffffff);
vp.applyStyle("hlr"); // (a style chosen meanwhile is there afterwards)
vp.setZebra(false);
assert.equal(body.material, material);
assert.equal(material.emissive.getHex(), 0xffffff);
vp.applyStyle("shaded_edges");
assert.equal(material.emissive.getHex(), 0);
assert.equal(color("Left-1"), base);

// A section view that is turned on meanwhile still cuts the model afterwards.
vp.renderer = {};
vp.scene = new THREE.Scene();
vp.setZebra(true);
vp.setSection({normal: [0,0,1], origin: [0,0,5]});
vp.setZebra(false);
assert.equal(body.material, material);
assert.equal(material.clippingPlanes.length, 1);
assert.deepEqual(material.clippingPlanes[0].normal.toArray().map(v => v + 0), [0, 0, -1]);
vp.setSection(null);
assert.equal(material.clippingPlanes.length, 0);

vp.setAnalysis({"Left-1/Face0": 0x123456, "Right-1/Face0": [[1,0,0], [0,1,0], [0,0,1], [1,1,1]]});
assert.equal(color("Left-1"), 0x123456);
assert.deepEqual([0, 1, 2, 3].map(i => color("Right-1", i)), [0xff0000, 0x00ff00, 0x0000ff, 0xffffff]);
// Another result right after it replaces its colours.
vp.setAnalysis({"Right-1/Face0": [[0,0,1], [1,1,1], [1,0,0], [0,1,0]]});
assert.deepEqual([0, 1, 2, 3].map(i => color("Right-1", i)), [0x0000ff, 0xffffff, 0xff0000, 0x00ff00]);
vp.setAnalysis({"Right-1/Face0": [[1,0,0], [0,1,0], [0,0,1], [1,1,1]]});
vp.setSelection([{kind: "face", id: "Right-1/Face0"}]);
assert.equal(new THREE.Color(color("Right-1", 0)).g, 0); // (highlighted, each vertex still in its own colour)
assert.notEqual(color("Right-1", 0), 0xff0000);
vp.setSelection([]);
// Zebra's stripes are black and white over them, in either order, and the colours are there again afterwards.
vp.setZebra(true);
const white = [0xffffff, 0xffffff, 0xffffff, 0xffffff];
assert.deepEqual([0, 1, 2, 3].map(i => color("Right-1", i)), white);
vp.setAnalysis({"Left-1/Face0": 0x123456, "Right-1/Face0": [[0,0,1], [1,1,1], [1,0,0], [0,1,0]]});
assert.deepEqual([0, 1, 2, 3].map(i => color("Right-1", i)), white);
assert.equal(color("Left-1"), 0xffffff);
vp.setZebra(false);
assert.equal(color("Left-1"), 0x123456);
assert.deepEqual([0, 1, 2, 3].map(i => color("Right-1", i)), [0x0000ff, 0xffffff, 0xff0000, 0x00ff00]);
vp.setAnalysis(null);
assert.deepEqual([0, 1, 2, 3].map(i => color("Right-1", i)), [base, base, base, base]);
assert.deepEqual(geometries(), before);

// A deformed shape and a result's own triangles change the vertices of the batch, and it is put back.
const points = () => [...vp.batches.get("Left-1").body.geometry.attributes.position.array];
const rest = points();
vp.setDeformation({"Left-1/Face0": [[0,6,0], [0,6,0], [0,6,0], [0,6,0]]});
assert.deepEqual(points(), rest.map((v, i) => i % 3 === 1 ? v + 6 : v));
assert.equal(vp.pick(30, 40).id, "Left-1/Face0");
vp.setDeformation(null);
assert.deepEqual(points(), rest);
// Moved far away, the batch is drawn where it is now: a view of that place alone does not leave it out.
const left = vp.batches.get("Left-1").body;
const there = new THREE.Frustum().setFromProjectionMatrix(new THREE.Matrix4().makeOrthographic(-10, 10, 70, 50, -100, 100));
assert.equal(there.intersectsObject(left), false);
vp.setDeformation({"Left-1/Face0": Array(4).fill([0,60,0])});
assert.equal(there.intersectsObject(left), true);
vp.setDeformation(null);
assert.equal(there.intersectsObject(left), false);
// Edges come back after a deformed shape, but not in the style that has none.
assert.equal(vp.groups.edges.visible, true);
vp.applyStyle("shaded");
vp.setDeformation({"Left-1/Face0": Array(4).fill([0,6,0])});
vp.setDeformation(null);
assert.equal(vp.groups.edges.visible, false);
vp.applyStyle("shaded_edges");
let freed = 0;
left.geometry.addEventListener("dispose", () => freed++);
vp.setFaceGeometry([{id: "Left-1/Face0", v: [-9,-2,0, -5,-2,0, -9,2,0], t: [0,1,2]}]);
assert.equal(points().length, 9);
assert.equal(freed, 1); // (the geometry the result's triangles replace)
assert.equal(vp.pick(45, 85), null);
vp.setFaceGeometry(null);
assert.deepEqual(points(), rest);
assert.equal(vp.pick(45, 85).id, "Left-1/Face0");
assert.equal(color("Left-1"), base);
assert.equal(drawn().length, 3);

// The next mesh lets go of all of it, zebra's spare materials too.
vp.setZebra(true);
let gone = 0;
const held = [...drawn().flatMap(o => [o.geometry, o.material, o.userData.mat]), ...[...vp.faces.values(), ...vp.edges.values()].flatMap(o => [o.geometry, o.material])].filter(Boolean);
for (const x of held) x.addEventListener("dispose", () => { x.gone ||= ++gone; });
vp.zebraOn = false;
plates();
assert.equal(gone, held.length);

// A ray along the very outline of a part: the box must not be what misses it. Turned views, where the corner's
// place on the screen is rounded.
vp.setMesh(collapsed);
for (let i = 1; i < 60; i++) {
  vp.camera.quaternion.setFromEuler(new THREE.Euler(0.11 * i, 0.07 * i, 0));
  vp.camera.position.set(0, 0, 20).applyQuaternion(vp.camera.quaternion);
  vp.camera.updateMatrixWorld();
  for (const edge of vp.edges.values()) {
    const [x, y] = vp.toScreen(edge.userData.pts.slice(0, 3));
    for (const kinds of [["face"], ["edge"], ["vertex"]]) assert.deepEqual(vp.pick(x, y, {kinds}), exhaustive.pick(x, y, {kinds}));
  }
}

// The same stripes over analysis colours in a small model, whose faces are drawn one by one.
assert.equal(vp.batches, null);
const [oneId, one] = [...vp.faces][0], shades = [...Array(one.geometry.attributes.position.count)].map(() => [1, 0, 0]);
const striped = () => {
  assert.ok(one.material.isMeshMatcapMaterial);
  assert.equal(one.material.vertexColors, false);
  assert.equal(one.material.color.getHex(), 0xffffff);
};
vp.setAnalysis({[oneId]: shades});
vp.setZebra(true);
striped();
vp.setAnalysis({[oneId]: shades});
striped();
vp.setZebra(false);
assert.equal(one.material.vertexColors, true);
vp.setAnalysis(null);
assert.equal(one.material.vertexColors, false);
"""
    result = subprocess.run(["node", "--input-type=module"], input=script, cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
