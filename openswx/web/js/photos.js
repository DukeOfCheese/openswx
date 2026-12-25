// Reference photos (Insert > Reference Photos): a picture on a plane at real size, to sketch over and to model from.
// The dialog scales it: click two points on the picture and type how far apart they really are.

import * as THREE from "three";
import { escapeHtml } from "./propman.js";
import { $ } from "./lib/dom.js";

const MIXIN = {
  async photosDialog() {
    if (!this.photos?.length) return this.photoAdd();
    this.modal("Reference Photos", `${this.photos.map((p) => `<div class="ph-row"><img src="${escapeHtml(this.photoData.get(p.id))}" alt=""><div><b>${escapeHtml(p.name)}</b><div class="muted">${escapeHtml(p.plane)}, ${p.size.map((v) => v.toFixed(1)).join(" x ")} mm${p.frame ? "" : ". Its plane is gone"}</div></div>
      <button class="btn" data-edit="${escapeHtml(p.id)}">Edit...</button><button class="btn" data-hide="${escapeHtml(p.id)}">${p.visible ? "Hide" : "Show"}</button><button class="btn" data-del="${escapeHtml(p.id)}">Delete</button></div>`).join("")}
      <button class="btn" id="ph-add">Add Photo...</button>`, null, "photo", { document: this.photosOf });
    const box = $("#modal-box"), again = () => (this.photos.length ? this.photosDialog() : $("#modal").classList.add("hidden"));
    const on = (what, fn) => box.querySelectorAll(`[data-${what}]`).forEach((b) => { b.onclick = () => fn(this.photos.find((p) => p.id === b.dataset[what])); });
    on("edit", (p) => this.photoEdit(p.id));
    on("hide", async (p) => { await this.run("edit_reference_photo", { id: p.id, visible: !p.visible }); again(); });
    on("del", async (p) => { await this.run("delete_reference_photo", { id: p.id }); again(); });
    $("#ph-add").onclick = () => this.photoAdd();
  },

  async photoAdd() {
    const doc = this.docId(); // (before the list closes: the document that one was for)
    $("#modal").classList.add("hidden");
    const path = await this.askPath("open", "", ["Picture (*.png;*.jpg;*.jpeg;*.bmp;*.gif;*.tif;*.tiff)"], "Reference Photo");
    if (!path) return;
    const plane = this.selection.find((s) => s.kind === "plane")?.id || "Front";
    const r = await this.run("add_reference_photo", { path, plane }, { document: doc }).catch(() => null);
    if (!r || this.photosOf !== doc) return; // (the page has gone to another document: its photo of that id is not this one)
    this.photoLook(r.result.photo); this.photoEdit(r.result.photo.id);
  },

  photoLook(p) { // straight at the photo, all of it in view
    if (!p?.frame) return;
    const z = new THREE.Vector3(...p.frame.x).cross(new THREE.Vector3(...p.frame.y));
    this.vp.normalTo(z.toArray(), p.frame.x);
    this.vp.zoomFit(false, new THREE.Box3().setFromPoints(this.photoCorners(p)));
  },

  photoCorners(p) {
    const o = new THREE.Vector3(...p.frame.origin), x = new THREE.Vector3(...p.frame.x), y = new THREE.Vector3(...p.frame.y), [w, h] = p.pixels;
    return [[0, h], [w, h], [w, 0], [0, 0]].map((q) => { // (from the lower left, anticlockwise)
      const [u, v] = p.pixel_to_plane.map(([a, b, c]) => a * q[0] + b * q[1] + c);
      return o.clone().addScaledVector(x, u).addScaledVector(y, v);
    });
  },

  photoEdit(id) {
    const p = this.photos.find((q) => q.id === id); if (!p) return;
    const pts = [], doc = this.photosOf;
    this.modal(p.name || "Reference Photo", `<p>To set the size, click two points on the picture and type how far apart they really are. A third click starts again.</p>
      <div class="ph-pick"><img src="${escapeHtml(this.photoData.get(id))}" alt="${escapeHtml(p.name)}" draggable="false"><svg viewBox="0 0 ${+p.pixels[0]} ${+p.pixels[1]}"></svg></div>
      <div class="field"><label for="ph-len">Distance between the points (mm)</label><input id="ph-len" type="number" min="0" step="any" disabled></div>
      <div class="field"><label for="ph-w">Width of the whole picture (mm)</label><input id="ph-w" type="number" min="0" step="any" value="${+p.size[0].toFixed(4)}"></div>
      <div class="field"><label for="ph-x">Middle, across (mm)</label><input id="ph-x" type="number" step="any" value="${escapeHtml(p.center[0])}"></div>
      <div class="field"><label for="ph-y">Middle, up (mm)</label><input id="ph-y" type="number" step="any" value="${escapeHtml(p.center[1])}"></div>
      <div class="field"><label for="ph-r">Turned (degrees)</label><input id="ph-r" type="number" step="any" value="${escapeHtml(p.rotation)}"></div>
      <div class="field"><label for="ph-o">How solid</label><input id="ph-o" type="range" min="0.1" max="1" step="0.05" value="${escapeHtml(p.opacity)}"></div>`,
    async () => {
      const num = (s) => Number($(s).value), args = { id, center: [num("#ph-x"), num("#ph-y")], rotation: num("#ph-r"), opacity: num("#ph-o") };
      if (pts.length === 2) {
        if (!(num("#ph-len") > 0)) { this.toast("Type the distance between the two points.", "err"); $("#ph-len").focus(); throw new Error("no distance"); }
        Object.assign(args, { known_points: pts, known_length: num("#ph-len") });
      } else if ($("#ph-w").value !== $("#ph-w").defaultValue) args.width = num("#ph-w");
      const r = await this.run("edit_reference_photo", args);
      if (this.photosOf === doc) this.photoLook(r.result.photo);
    }, "photo", { document: doc });
    const img = $(".ph-pick img"), svg = $(".ph-pick svg"), R = p.pixels[0] / 90;
    img.onclick = (e) => {
      const b = img.getBoundingClientRect();
      if (pts.length === 2) pts.length = 0;
      pts.push([((e.clientX - b.left) / b.width) * p.pixels[0], ((e.clientY - b.top) / b.height) * p.pixels[1]]);
      svg.innerHTML = `${pts.length === 2 ? `<line x1="${pts[0][0]}" y1="${pts[0][1]}" x2="${pts[1][0]}" y2="${pts[1][1]}"/>` : ""}${pts.map((q) => `<circle cx="${q[0]}" cy="${q[1]}" r="${R}"/>`).join("")}`;
      const two = pts.length === 2;
      $("#ph-len").disabled = !two; $("#ph-w").disabled = two;
      if (two) $("#ph-len").focus();
    };
  },

  // after every refresh: the photos where they lie now (each picture is fetched once: it never changes)
  async loadPhotos() {
    const doc = this.model?.open_id, any = this.model?.reference_photos?.length;
    if (this.photoDoc !== doc) { this.photoData = new Map(); this.photoDoc = doc; }
    const ask = (args) => this.api("/api/command", { name: "list_reference_photos", args, document: doc }).catch(() => null);
    const r = any ? await ask({}) : null, list = r?.ok ? r.result.photos : [];
    for (const p of list) {
      const key = p.picture;
      if (this.photoData.get(`${p.id}#`) === key) continue; // (undo and delete can give an id to another picture)
      const one = await ask({ id: p.id });
      if (one?.ok) { this.photoData.set(p.id, `data:image/jpeg;base64,${one.result.jpeg_base64}`); this.photoData.set(`${p.id}#`, key); }
    }
    if (this.model?.open_id !== doc) return;
    this.photos = list; this.photosOf = doc;
    this.vp.setPhotos(list.filter((p) => p.visible && p.frame && this.photoData.has(p.id)).map((p) => ({ src: this.photoData.get(p.id), opacity: p.opacity, corners: this.photoCorners(p) })));
  },
};

export function installPhotos(App) {
  for (const [k, fn] of Object.entries(MIXIN)) App.prototype[k] = fn;
}
