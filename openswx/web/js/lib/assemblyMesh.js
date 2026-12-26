// Keep individual topology for picking, but submit one surface and one set of
// line segments per occurrence. Faces retain separate vertices at sharp edges.
import * as THREE from "three";

const WHITE = [1, 1, 1];

// One geometry for all the objects. Each remembers its vertices in it, to be painted there.
function merge(objects, lines) {
  let vertices = 0, indices = 0;
  for (const { geometry } of objects) {
    const count = geometry.attributes.position.count;
    vertices += count;
    indices += lines ? 2 * Math.max(0, count - 1) : geometry.index.count;
  }
  const positions = new Float32Array(vertices * 3);
  const normals = lines ? null : new Float32Array(vertices * 3);
  const colors = new THREE.BufferAttribute(new Float32Array(vertices * 3), 3);
  const index = new Uint32Array(indices);
  let offset = 0, next = 0;
  for (const obj of objects) {
    const geo = obj.geometry, pos = geo.attributes.position;
    positions.set(pos.array, offset * 3);
    if (lines) {
      for (let i = 1; i < pos.count; i++) {
        index[next++] = offset + i - 1;
        index[next++] = offset + i;
      }
    } else {
      normals.set(geo.attributes.normal.array, offset * 3);
      const own = geo.index.array;
      for (let i = 0; i < own.length; i++) index[next++] = offset + own[i];
    }
    obj.batchRange = { colors, offset, count: pos.count };
    offset += pos.count;
  }
  const geo = new THREE.BufferGeometry();
  geo.setAttribute("position", new THREE.BufferAttribute(positions, 3));
  if (normals) geo.setAttribute("normal", new THREE.BufferAttribute(normals, 3));
  geo.setAttribute("color", colors);
  geo.setIndex(new THREE.BufferAttribute(index, 1));
  return geo;
}

function batch(objects, lines) {
  const geo = merge(objects, lines), mat = objects[0].material.clone();
  mat.color.setHex(0xffffff);
  mat.vertexColors = true;
  return lines ? new THREE.LineSegments(geo, mat) : new THREE.Mesh(geo, mat);
}

// Analysis colours per vertex are multiplied by the colour, as the material does for an object of its own.
export function paint(obj, hex) {
  const range = obj.batchRange, analysis = obj.userData.analysis;
  if (range && range.hex === hex && range.analysis === analysis) return;
  const color = obj.material.color.setHex(hex);
  if (!range) return;
  Object.assign(range, { hex, analysis });
  const { colors, offset, count } = range, own = Array.isArray(analysis) ? analysis : [];
  for (let i = 0, k = 3 * offset; i < count; i++) {
    const c = own[i] || WHITE;
    colors.array[k++] = color.r * c[0]; colors.array[k++] = color.g * c[1]; colors.array[k++] = color.b * c[2];
  }
  colors.needsUpdate = true;
}

// The faces' vertices have moved (a deformed shape).
export function moveVertices(parts) {
  for (const { body, faces } of parts.values()) {
    if (!body) continue;
    for (const name of ["position", "normal"]) {
      const all = body.geometry.attributes[name];
      for (const f of faces) all.array.set(f.geometry.attributes[name].array, 3 * f.batchRange.offset);
      all.needsUpdate = true;
    }
    body.geometry.boundingSphere = null; // (worked out again when it is drawn)
  }
}

// The faces have other vertices (a result's own triangles). They have to be painted again.
export function rebuildBodies(parts) {
  for (const { body, faces } of parts.values()) {
    if (!body) continue;
    body.geometry.dispose();
    body.geometry = merge(faces, false);
  }
}

export function buildBatches(groups, runs) {
  const parts = new Map();
  for (const kind of ["faces", "edges"]) {
    for (const { name, objects } of runs[kind]) {
      if (!parts.has(name)) parts.set(name, { faces: [], edges: [] });
      const target = parts.get(name)[kind];
      for (const object of objects) target.push(object);
    }
  }
  for (const part of parts.values()) {
    if (part.faces.length) groups.body.add(part.body = batch(part.faces, false));
    if (part.edges.length) groups.edges.add(part.lines = batch(part.edges, true));
  }
  return parts;
}
