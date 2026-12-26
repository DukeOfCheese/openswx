// Task Pane > Build it: the parts to make and to buy, how to print them, and the assembly one step at a time with
// the model showing what goes on (build_guide), and the files for it (build_files).

import { icon } from "./icons.js";
import { escapeHtml } from "./propman.js";
import { $ } from "./lib/dom.js";

const HOW = { make: "Make", buy: "Buy", sheet_metal: "Sheet metal", subassembly: "Put together first", nothing: "Nothing to make" };
const BED_KEY = "openswx.bed";

const MIXIN = {
  buildIt() {
    if ($("#taskpane").classList.contains("collapsed") || $("#tp-build").classList.contains("hidden")) this.showTask("build");
  },

  buildBed() {
    try { const b = JSON.parse(localStorage.getItem(BED_KEY)); if (Array.isArray(b) && b.length === 3 && b.every((v) => v > 0)) return b; } catch { /* (no storage: the default) */ }
    return [220, 220, 250];
  },

  async renderBuild() {
    const host = $("#tp-build"), key = `${this.model?.name}|${this.version}|${this.buildBed()}`;
    if (this.buildKey !== key) {
      if (this.guide?.document !== this.model?.name) this.buildAt = null;
      const r = await this.api("/api/command", { document: this.docId(), name: "build_guide", args: { bed: this.buildBed() } }).catch(() => null);
      if (!r?.ok) { host.innerHTML = `<div class="tp-h">${icon("build")} Build it</div><p class="muted">${escapeHtml(r?.error || "No answer from openswx.")}</p>`; return; }
      this.guide = r.result; this.buildKey = key;
      if (this.buildAt !== null && this.buildAt >= this.guide.steps.length) this.buildAt = null;
    }
    const g = this.guide, at = this.buildAt ?? null, bed = this.buildBed();
    const part = (p) => {
      const pr = p.print, tip = pr ? `Print with ${pr.up} up, ${pr.height.toFixed(1)} mm tall. ${pr.fits_bed ? "" : "Too big for this printer. "}${pr.needs_supports ? "Needs supports." : "No supports."}`
        : p.how === "nothing" ? p.note : p.how === "buy" ? p.description : "";
      return `<div class="bi-part"><b>${p.quantity} ×</b><div><div>${escapeHtml(p.part)}</div><div class="muted">${HOW[p.how]}${tip ? `. ${escapeHtml(tip)}` : ""}</div></div></div>`;
    };
    host.innerHTML = `<div class="tp-h">${icon("build")} Build it</div>
      ${g.warnings.map((w) => `<div class="bi-warn">${icon("warning")}<span>${escapeHtml(w)}</span></div>`).join("")}
      <h4>Parts</h4>${g.parts.map(part).join("") || '<p class="muted">There are no parts yet.</p>'}
      <div class="bi-bed"><label>Printer (mm)</label>${bed.map((v, i) => `<input type="number" min="1" value="${v}" data-bed="${i}" aria-label="Printer ${"XYZ"[i]}">`).join("")}</div>
      <button class="btn" data-act="files">Save Build Files...</button>
      ${g.steps.length ? `<h4>Put it together</h4><ol class="bi-steps">${g.steps.map((s, i) => `<li><button class="${i === at ? "on" : ""}" data-step="${i}" ${i === at ? 'aria-current="step"' : ""}>${escapeHtml(s.text)}</button></li>`).join("")}</ol>
        <div class="bi-nav"><button class="btn" data-act="prev" ${at === null ? "disabled" : ""}>Back</button><button class="btn primary" data-act="next" ${at === g.steps.length - 1 ? "disabled" : ""}>${at === null ? "Start" : "Next"}</button>
        <button class="btn" data-act="all" ${at === null ? "disabled" : ""}>Show All</button></div>
        <p class="muted">The order comes from ${g.steps_from === "exploded view" ? "the exploded view" : "the mates. Make an exploded view to set your own"}.</p>` : ""}`;
    const act = { files: () => this.buildSave(), prev: () => this.buildGo(at ? at - 1 : null), next: () => this.buildGo(at === null ? 0 : at + 1), all: () => this.buildGo(null) };
    host.querySelectorAll("[data-act]").forEach((b) => { b.onclick = act[b.dataset.act]; });
    host.querySelectorAll("[data-step]").forEach((b) => { b.onclick = () => this.buildGo(Number(b.dataset.step)); });
    host.querySelectorAll("[data-bed]").forEach((i) => { i.onchange = () => {
      const v = [...host.querySelectorAll("[data-bed]")].map((x) => Number(x.value));
      if (v.every((x) => x > 0)) { try { localStorage.setItem(BED_KEY, JSON.stringify(v)); } catch { /* (kept for this page only) */ } }
      this.renderBuild();
    }; });
    this.buildShow();
  },

  buildGo(i) { this.buildAt = i; this.renderBuild(); },

  // The model at the current step: what is on so far, with this step's parts highlighted. Your own hidden
  // components stay as they are and come back when the pane closes.
  buildShow() {
    const open = !$("#taskpane").classList.contains("collapsed") && !$("#tp-build").classList.contains("hidden");
    const step = open && this.guide?.document === this.model?.name ? this.guide.steps[this.buildAt ?? -1] : null;
    if (!step && !this.buildShown) return;
    this.buildShown = !!step;
    if (!step) { this.vp.setHiddenComponents([...this.hiddenComps]); return this.vp.setFeatureFaces(undefined, []); }
    const later = this.guide.steps.slice(this.buildAt + 1).flatMap((s) => s.add), now = new Set(step.add);
    this.vp.setHiddenComponents([...this.hiddenComps, ...later]);
    this.vp.setFeatureFaces(undefined, [...this.vp.faces.keys()].filter((id) => now.has(id.slice(0, id.lastIndexOf("/")))));
  },

  async buildSave() {
    const doc = this.docId(), folder = await this.askPath("save", `${this.model.name}-build`, ["Folder"], "Save Build Files (a folder)");
    if (!folder) return;
    const r = await this.run("build_files", { folder, bed: this.buildBed() }, { document: doc }).catch(() => null);
    if (r) this.buildSaid(r.result);
  },

  // the files written, what could not be written and why, and the warnings (those of a file first)
  buildSaid({ files, folder, failed, warnings }) {
    const ofFile = (w) => /^[^:]+\.(step|3mf): /.test(w);
    const said = [...failed.map((f) => `Not written: ${f.file}: ${f.reason}`), ...warnings.filter(ofFile), ...warnings.filter((w) => !ofFile(w))];
    const more = said.length > 6 ? [`and ${said.length - 6} more, listed in BUILD.md`] : [];
    const lines = [`${files.length} files in ${folder}`, ...said.slice(0, 6), ...more];
    this.toast(lines.map(escapeHtml).join("<br>"), failed.length ? "err" : warnings.length ? "warn" : "", { html: true });
  },
};

export function installBuild(App) {
  for (const [k, fn] of Object.entries(MIXIN)) App.prototype[k] = fn;
}
