// Mark for Agent: draw a loop round a spot on the model and say what to change there. The faces and edges in the
// loop, the outline and a picture of the view go to the program (add_mark), where an agent reads them
// (list_marks). Open marks show as numbered pins on the model and as a list in the Task Pane's Agent activity.

import * as THREE from "three";
import { icon } from "./icons.js";
import { el, escapeHtml } from "./propman.js";
import { $ } from "./lib/dom.js";

const SVG = "http://www.w3.org/2000/svg";
const INK = "#e8590c"; // (as --mark in base.css: the picture's canvas cannot read the token)

function inLoop(p, loop) {
  let inside = false;
  for (let i = 0, j = loop.length - 1; i < loop.length; j = i++) {
    const [xi, yi] = loop[i], [xj, yj] = loop[j];
    if ((yi > p[1]) !== (yj > p[1]) && p[0] < ((xj - xi) * (p[1] - yi)) / (yj - yi) + xi) inside = !inside;
  }
  return inside;
}

const box = (loop) => {
  const xs = loop.map((p) => p[0]), ys = loop.map((p) => p[1]);
  return { x0: Math.min(...xs), x1: Math.max(...xs), y0: Math.min(...ys), y1: Math.max(...ys) };
};

const MIXIN = {
  markStart() {
    if (!this.mesh?.faces?.length) return this.toast("There is no model to mark yet.");
    this.markCancel();
    if (this.sk.active) return this.toast("Exit the sketch first: marks go on the model.");
    this.marking = { loop: [], step: "draw" };
    this.graphics.classList.add("marking");
    this.prompt("Mark for Agent: draw a loop round the spot, or click it. Esc cancels.");
  },

  markCancel() {
    if (!this.marking) return;
    this.marking.form?.remove(); this.marking = null;
    this.graphics.classList.remove("marking"); this.prompt(""); this.renderMarks();
  },

  markDown(e) { if (this.marking.step === "draw" && e.button === 0) { this.marking.loop = [[e.x, e.y]]; this.marking.down = true; } },

  markMove(e) {
    const m = this.marking; if (!m.down) return;
    const last = m.loop[m.loop.length - 1];
    if (Math.hypot(e.x - last[0], e.y - last[1]) >= 3) { m.loop.push([e.x, e.y]); this.renderMarks(); }
  },

  markUp(e) {
    const m = this.marking; if (!m.down) return;
    m.down = false;
    const b = box(m.loop);
    if (m.loop.length < 3 || Math.max(b.x1 - b.x0, b.y1 - b.y0) < 10) { // a click: a small ring round the spot
      m.loop = Array.from({ length: 24 }, (_, i) => [e.x + 14 * Math.cos((i * Math.PI) / 12), e.y + 14 * Math.sin((i * Math.PI) / 12)]);
    }
    Object.assign(m, this.markHits(m.loop));
    if (!m.faces.length && !m.edges.length) { m.loop = []; this.renderMarks(); return this.toast("Nothing of the model is in that loop. Draw it round a part of the model."); }
    m.picture = this.markPicture(m.loop); m.step = "note"; m.doc = this.model.open_id; m.of = this.model.name;
    this.graphics.classList.remove("marking"); this.prompt("");
    this.markForm(m);
  },

  // What of the model you can see inside the loop, most enclosed first, and the loop as 3D points
  markHits(loop) {
    const vp = this.vp, b = box(loop), faces = new Map(), front = [];
    const meshes = [...vp.faces.values()].filter((f) => f.visible);
    const first = (x, y) => vp.ray(x, y).intersectObjects(meshes, false)[0];
    const step = Math.max(4, Math.max(b.x1 - b.x0, b.y1 - b.y0) / 20);
    for (let y = b.y0 + step / 2; y < b.y1; y += step) for (let x = b.x0 + step / 2; x < b.x1; x += step) {
      if (!inLoop([x, y], loop)) continue;
      const h = first(x, y); if (!h) continue;
      const id = h.object.userData.id; faces.set(id, (faces.get(id) || 0) + 1); front.push([x, y, h.point]);
    }
    const dir = new THREE.Vector3(0, 0, -1).applyQuaternion(vp.camera.quaternion);
    const depth = (p) => p.clone().sub(vp.camera.position).dot(dir);
    const edges = [];
    for (const [id, l] of vp.edges) {
      if (!l.visible || !vp.groups.edges.visible) continue;
      const p = l.userData.pts; let n = 0, inside = 0, seen = false;
      for (let i = 0; i + 5 < p.length; i += 3) {
        const a = new THREE.Vector3(p[i], p[i + 1], p[i + 2]), c = new THREE.Vector3(p[i + 3], p[i + 4], p[i + 5]);
        const sa = vp.toScreen(a), sc = vp.toScreen(c), k = Math.min(200, Math.max(1, Math.ceil(Math.hypot(sc[0] - sa[0], sc[1] - sa[1]) / 5)));
        for (let j = 0; j < k; j++) {
          const w = a.clone().lerp(c, (j + 0.5) / k), s = vp.toScreen(w); n++;
          if (!inLoop(s, loop)) continue;
          inside++;
          if (!seen) { const h = first(s[0], s[1]); seen = !h || depth(w) <= depth(h.point) + vp.viewHeight * 0.01; } // (not behind a face)
        }
      }
      if (inside && seen) edges.push([id, inside / n]);
    }
    const cx = (b.x0 + b.x1) / 2, cy = (b.y0 + b.y1) / 2; // the spot: the seen point nearest the loop's middle
    front.sort((p, q) => Math.hypot(p[0] - cx, p[1] - cy) - Math.hypot(q[0] - cx, q[1] - cy));
    const point = front[0]?.[2] || vp.screenToWorldOnTargetPlane(cx, cy);
    const plane = new THREE.Plane().setFromNormalAndCoplanarPoint(dir.clone().negate(), point), every = Math.ceil(loop.length / 60);
    const loop3 = loop.filter((_, i) => i % every === 0).map((p) => vp.ray(p[0], p[1]).ray.intersectPlane(plane, new THREE.Vector3())).filter(Boolean).map((v) => v.toArray());
    const rank = (list) => list.sort((p, q) => q[1] - p[1]).slice(0, 200).map(([id]) => id);
    return { faces: rank([...faces]), edges: rank(edges), point: point.toArray(), loop3 };
  },

  // The view with the loop drawn on it, at most 1200 px wide
  markPicture(loop) {
    const vp = this.vp, k = Math.min(1, 1200 / vp.w), c = document.createElement("canvas");
    c.width = Math.round(vp.w * k); c.height = Math.round(vp.h * k);
    const g = c.getContext("2d");
    g.fillStyle = "#eef1f5"; g.fillRect(0, 0, c.width, c.height);
    vp.renderer.render(vp.scene, vp.camera); // (drawn and read in one go: the buffer is not kept between frames)
    g.drawImage(vp.canvas, 0, 0, c.width, c.height);
    g.strokeStyle = INK; g.lineWidth = 3; g.lineJoin = "round"; g.beginPath();
    loop.forEach(([x, y], i) => (i ? g.lineTo(x * k, y * k) : g.moveTo(x * k, y * k))); g.closePath(); g.stroke();
    vp.dirty = true;
    return c.toDataURL("image/png");
  },

  markForm(m) {
    const f = el("form", "mark-form"), b = box(m.loop);
    const count = (n, w) => (n ? `${n} ${w}${n === 1 ? "" : "s"}` : "");
    f.innerHTML = `<label for="mark-note">What should the agent change here?</label>
      <textarea id="mark-note" rows="3" maxlength="2000" placeholder="Round these edges, 3 mm"></textarea>
      <div class="mark-foot"><span class="muted">${[count(m.faces.length, "face"), count(m.edges.length, "edge")].filter(Boolean).join(", ")} in the loop<span class="mark-of"></span></span>
      <button type="button" class="btn">Cancel</button><button type="submit" class="btn primary">Add Mark</button></div>`;
    f.querySelector("button").onclick = () => this.markCancel();
    f.onkeydown = (e) => { e.stopPropagation(); if (e.key === "Escape") this.markCancel(); if (e.key === "Enter" && !e.shiftKey && e.target.tagName === "TEXTAREA") { e.preventDefault(); f.requestSubmit(); } };
    f.onsubmit = async (e) => {
      e.preventDefault();
      const t = f.querySelector("textarea"), note = t.value.trim(); if (!note) return t.focus();
      if (m.sending) return; // (Enter twice: one mark)
      m.sending = true;
      const ok = await this.run("add_mark", { note, faces: m.faces, edges: m.edges, point: m.point, loop: m.loop3, picture: m.picture }, { document: m.doc }).catch(() => null);
      m.sending = false;
      if (!ok) return;
      this.markCancel(); await this.loadMarks();
      if ($("#taskpane").classList.contains("collapsed") || $("#tp-agent").classList.contains("hidden")) this.showTask("agent");
    };
    this.graphics.append(f); m.form = f;
    const w = f.offsetWidth, h = f.offsetHeight, right = b.x1 + 12 + w < this.vp.w;
    f.style.left = `${Math.max(8, right ? b.x1 + 12 : b.x0 - w - 12)}px`; f.style.top = `${Math.max(8, Math.min(b.y0, this.vp.h - h - 8))}px`;
    f.querySelector("textarea").focus(); this.renderMarks();
  },

  // A note being written stays, for the part its loop was drawn on, when the page goes to another document: the box
  // then says which part that is.
  markFor() {
    const m = this.marking; if (!m?.form) return;
    m.of = this.docs?.documents.find((d) => d.open_id === m.doc)?.name || m.of;
    m.form.querySelector(".mark-of").textContent = m.doc === this.model?.open_id ? "" : `, on ${m.of}`;
  },

  async loadMarks() {
    this.markFor();
    const doc = this.model?.open_id, r = await this.api("/api/command", { name: "show_marks", args: {}, document: doc }).catch(() => null);
    if (this.model?.open_id !== doc) return; // (the page has gone to another document: its own are on their way)
    const was = JSON.stringify(this.marks || []);
    this.marks = r?.ok ? r.result.marks : []; this.marksOf = doc;
    this.renderMarks();
    if (JSON.stringify(this.marks) !== was) this.renderTaskPane();
  },

  // the loop being drawn and the open marks, over the model (every frame the view changes)
  renderMarks() {
    if (!this.overlayMarks) {
      this.overlayMarks = document.createElementNS(SVG, "svg"); this.overlayMarks.setAttribute("class", "marks"); $("#overlay").append(this.overlayMarks);
      this.vp.frameHooks.push(() => this.renderMarks());
    }
    const host = this.overlayMarks, path = (pts) => `M${pts.map((p) => `${p[0].toFixed(1)} ${p[1].toFixed(1)}`).join("L")}`;
    const parts = [];
    if (this.marking?.loop.length && (!this.marking.doc || this.marking.doc === this.model?.open_id)) { // (once drawn it stays on the model while you turn the view)
      const m = this.marking, pts = m.loop3 ? m.loop3.map((p) => this.vp.toScreen(p)) : m.loop;
      parts.push(`<path d="${path(pts)}${m.down ? "" : "Z"}"/>`);
    }
    for (const m of this.marks || []) {
      if (m.done || !m.point) continue;
      const [x, y] = this.vp.toScreen(m.point);
      if (m.loop.length > 2) parts.push(`<path d="${path(m.loop.map((p) => this.vp.toScreen(p)))}Z"/>`);
      parts.push(`<g data-mark="${escapeHtml(m.id)}" transform="translate(${x.toFixed(1)} ${y.toFixed(1)})"><title>${escapeHtml(m.note)}</title><circle r="10"/><text y="4">${escapeHtml(m.id.slice(1))}</text></g>`);
    }
    const html = parts.join("");
    if (html === this.marksDrawn) return;
    this.marksDrawn = html; host.innerHTML = html;
    for (const g of host.querySelectorAll("g")) g.onclick = () => { if ($("#taskpane").classList.contains("collapsed") || $("#tp-agent").classList.contains("hidden")) this.showTask("agent"); };
  },

  marksHtml() {
    const marks = this.marks || [], open = marks.filter((m) => !m.done).length;
    return `<div class="tp-h">${icon("mark")} Marks for the agent</div>
      <div class="pm-msg">Circle a spot on the model and say what to change. Then ask your agent to look at your marks.</div>
      <div class="mark-acts"><button class="btn" data-act="new">New Mark</button>${open ? '<button class="btn" data-act="copy">Copy Request</button>' : ""}${open < marks.length ? '<button class="btn" data-act="clear">Clear Done</button>' : ""}</div>` +
      marks.map((m) => `<div class="mark-row ${m.done ? "done" : ""}"><b>${m.done ? "Done" : escapeHtml(m.id.slice(1))}</b><div><div>${escapeHtml(m.note)}</div>${m.reply ? `<div class="reply">Agent: ${escapeHtml(m.reply)}</div>` : ""}</div>
        <button class="mark-x" data-id="${escapeHtml(m.id)}" title="Delete mark" aria-label="Delete mark ${escapeHtml(m.id.slice(1))}">${icon("trash")}</button></div>`).join("");
  },

  bindMarks(host) {
    const act = { new: () => this.markStart(),
      copy: async () => this.toast(await this.copyText("I marked spots on the model that is open in openswx. Call list_marks, look at the picture of each one (list_marks with its id), do what its note says, and call resolve_mark when it is done.") ? "Copied. Paste it to your agent." : "Could not copy. Ask your agent to look at your marks in openswx."),
      clear: () => this.markDelete(null) };
    host.querySelectorAll("[data-act]").forEach((b) => { b.onclick = act[b.dataset.act]; });
    host.querySelectorAll(".mark-x").forEach((b) => { b.onclick = () => this.markDelete(b.dataset.id); });
  },

  async markDelete(id) { await this.run("delete_mark", { id }, { document: this.marksOf }).catch(() => null); },
};

export function installMarks(App) {
  for (const [k, fn] of Object.entries(MIXIN)) App.prototype[k] = fn;
}
