// Keep individual topology for picking, but submit one surface and one set of
// line segments per occurrence. Faces retain separate vertices at sharp edges.
import * as THREE from "three";

function batch(objects, lines) {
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
      for (const i of geo.index.array) index[next++] = offset + i;
    }
    obj.batchRange = { colors, offset, count: pos.count };
    offset += pos.count;
  }
  const geo = new THREE.BufferGeometry();
  geo.setAttribute("position", new THREE.BufferAttribute(positions, 3));
  if (normals) geo.setAttribute("normal", new THREE.BufferAttribute(normals, 3));
  geo.setAttribute("color", colors);
  geo.setIndex(new THREE.BufferAttribute(index, 1));
  const mat = objects[0].material.clone();
  mat.color.setHex(0xffffff);
  mat.vertexColors = true;
  return lines ? new THREE.LineSegments(geo, mat) : new THREE.Mesh(geo, mat);
}

export function paint(obj, hex) {
  const color = obj.material.color.setHex(hex);
  if (!obj.batchRange) return;
  const { colors, offset, count } = obj.batchRange;
  for (let i = offset; i < offset + count; i++) colors.setXYZ(i, color.r, color.g, color.b);
  colors.needsUpdate = true;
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
