// A cloud assembly on the page (mixed into the App class by installAsmCloud()): the loading progress and the update
// banner over the part, the Review panel (what newer changes would do before they are taken), Insert Component from
// the Cloud, and the lock a component drag takes. The tree's markers and placeholders are drawn by
// mixins/tree.js (renderAssemblyTree) with asmMarks() from here.
//
// The backend decides everything: the open assembly's status carries `loading` ({done, total}) while its parts are
// fetched, its summary carries `cloud_updates` (the banner) and each component's `cloud` (pin, placeholder, deleted,
// update), and collab_updates / collab_update / collab_insertable do the rest.

import { el, escapeHtml } from "./propman.js";
import { icon } from "./icons.js";

const $ = (s) => document.querySelector(s);
const esc = (s) => escapeHtml(String(s ?? ""));
const PLACEHOLDER = "Not available";
const WHY = { no_access: "This part is not available to you", not_here: "Not on this computer" };
const UPDATE_TITLE = { version: "A newer named version of this part is available", edits: "This part has newer changes" };
const OFFLINE_TIP = "Updating needs the collaboration server: it is not reachable now";
const VIEWER_TIP = "You can only view this assembly: ask a project owner for edit access";
const initials = (n) => String(n || "").trim().split(/\s+/).map((w) => w[0]).join("").slice(0, 3).toUpperCase();
const LOCAL_REFUSAL = "a local part cannot go into a cloud assembly: move it to the Cloud first";
const NOTE_TIME = (t) => { const d = new Date(t * 1000); return isNaN(d) ? "" : d.toLocaleString(); };
const ago = (t) => {
  if (typeof t !== "number") return "";
  const s = Math.max(0, Date.now() / 1000 - t);
  if (s < 60) return "just now";
  if (s < 3600) return `${Math.floor(s / 60)} min ago`;
  if (s < 86400) return `${Math.floor(s / 3600)} h ago`;
  return `${Math.floor(s / 86400)} d ago`;
};
const plural = (n, one, many) => `${n} ${n === 1 ? one : many}`;
const target = (e, i) => e.targets[Math.min(Math.max(i, 0), e.targets.length - 1)];
const pinText = (e) => `${e.pinned.versions?.length ? `${esc(e.pinned.versions[e.pinned.versions.length - 1])} (seq ${e.pinned.seq})` : `seq ${e.pinned.seq}`}`;

const MIXIN = {
  // is the open document a cloud assembly (the summary carries the cloud fields, or it is live in the collab status)?
  asmIsCloud() {
    const m = this.model;
    return !!m && m.kind === "assembly" && ("cloud_updates" in m || !!m.cloud_document_id);
  },

  // a component's markers in the tree: [element...] for the pending update, the placeholder and the deleted mark
  asmMarks(c) {
    const cl = c.cloud, out = [];
    if (!cl) return out;
    if (cl.placeholder) {
      const b = el("span", "asm-ph", PLACEHOLDER);
      b.title = WHY[cl.placeholder] || PLACEHOLDER;
      out.push(b);
    }
    if (cl.deleted) { const b = el("span", "asm-del", "Deleted"); b.title = "This part was deleted in the Cloud"; out.push(b); }
    if (cl.update) {
      const b = el("span", "asm-upd", cl.update === "version" ? "▲" : "●");
      b.dataset.kind = cl.update; b.title = UPDATE_TITLE[cl.update] || "Newer changes";
      out.push(b);
    }
    return out;
  },

  // the strip over the part: "Loading parts N of M" while the tree resolves, else the update banner
  asmCloudRender() {
    const bar = $("#asmcloud");
    if (!bar) return;
    const d = this.asmIsCloud() ? this.collabDoc?.() : null, m = this.model;
    const loading = d?.loading, ban = m?.cloud_updates;
    const offline = !!d && d.online === false, viewer = d?.role === "viewer";
    const sig = !this.asmIsCloud() ? "" : JSON.stringify([loading || null, ban || null, offline, viewer]);
    if (sig === (this.asmSig ?? "")) return;
    this.asmSig = sig;
    bar.innerHTML = "";
    if (loading && typeof loading.total === "number") {
      bar.append(el("span", "ac-loading", `Loading parts ${loading.done ?? 0} of ${loading.total}`));
    } else if (ban && ban.text) {
      bar.append(el("span", "ac-text", esc(ban.text)));
      if (ban.as_of) bar.append(el("span", "ac-asof", `(as of ${esc(NOTE_TIME(ban.as_of))})`));
      if (!viewer) {
        const mk = (cls, label, fn) => {
          const b = el("button", `ac-btn ${cls}`, label); b.type = "button";
          if (offline || !ban.review) { b.disabled = true; b.title = offline ? OFFLINE_TIP : VIEWER_TIP; } else b.onclick = fn;
          bar.append(b);
        };
        mk("ac-review", "Review", () => this.asmReview());
        mk("ac-all", "Update all", () => this.asmUpdateAll());
      }
    }
    bar.classList.toggle("hidden", !bar.childNodes.length);
    requestAnimationFrame(() => this.vp.resize());
  },

  async asmCommand(name, args, doc = this.docId()) { // doc: the assembly it is for (its open_id)
    const r = await this.api("/api/command", { name, args, document: doc }).catch((e) => ({ ok: false, error: String(e) }));
    if (!r.ok) { this.toast(r.error || `${name} failed`, "err"); throw new Error(r.error); }
    return r.result;
  },

  // ---------------------------------------------------------------- Review and Update
  async asmReview() {
    const doc = this.docId();
    let res;
    try { res = await this.asmCommand("collab_updates", {}, doc); } catch { return; }
    const docs = res.documents || [];
    if (!docs.length) return this.toast("No part has newer changes");
    const pick = docs.map((e) => e.targets?.length ? 0 : -1);
    const rows = docs.map((e, i) => `<div class="ar-row" data-doc="${esc(e.document)}" data-i="${i}"></div>`).join("");
    this.modal("Newer changes", `<div class="ar-list">${rows}</div>`, async () => {
      const groups = new Map(); // (one change per target: "latest" for most)
      for (const [i, e] of docs.entries()) {
        const box = document.querySelector(`.ar-row[data-i="${i}"] .ar-check`);
        if (!box?.checked || pick[i] < 0) continue;
        const t = target(e, pick[i]), key = t.label === "latest" ? "latest" : t.seq;
        groups.set(key, [...(groups.get(key) || []), ...e.components]);
      }
      let failed = null;
      try { for (const [key, components] of groups) await this.asmCommand("collab_update", { components, target: key }, doc); }
      catch (err) { failed = err; } // (asmCommand showed it; what was updated before it still shows)
      await this.refresh();
      this.refreshCollab();
      if (failed) throw failed;
    }, "refresh", { document: doc });
    const box = $("#modal-box"); box.classList.add("ar-box");
    const count = () => {
      let n = 0;
      for (const [i, e] of docs.entries()) if (box.querySelector(`.ar-row[data-i="${i}"] .ar-check`)?.checked) n += e.components.length;
      const ok = box.querySelector(".mb-foot .primary");
      if (ok) { ok.textContent = n ? `Update ${plural(n, "component", "components")}` : "Update"; ok.disabled = !n; }
    };
    const draw = (i) => {
      const e = docs[i], row = box.querySelector(`.ar-row[data-i="${i}"]`);
      const keep = row.querySelector(".ar-check")?.checked ?? !e.cannot;
      const t = pick[i] >= 0 ? target(e, pick[i]) : null;
      const cannot = e.cannot || t?.cannot || null, failing = t ? (e.failing?.[String(t.seq)] || []) : [];
      const sel = e.targets.length > 1 ? `<select class="ar-target" aria-label="Update to">${e.targets.map((x, k) =>
        `<option value="${k}"${k === pick[i] ? " selected" : ""}>${esc(x.label)} (seq ${x.seq})</option>`).join("")}</select>` : "";
      const to = t ? (sel || `${esc(t.label)} (seq ${t.seq})`) : "";
      const meta = [plural(e.changes ?? 0, "change", "changes"), e.authors?.length ? `by ${esc((e.initials || e.authors.map(initials)).join(", "))}` : "", ago(e.last_time)]
        .filter(Boolean).join(" · ");
      const mates = cannot ? `<span class="ar-cannot">${esc(cannot)}</span>`
        : t?.error ? `<span class="ar-warn">${esc(t.error)}</span>`
        : failing.length ? `<span class="ar-warn">⚠ ${plural(failing.length, "mate", "mates")} would fail: ${esc(failing.join(", "))}</span>`
        : `<span class="ar-ok">✓ all mates still resolve</span>`;
      row.innerHTML = `<label class="ar-head"><input type="checkbox" class="ar-check"${keep && !cannot && !t?.error ? " checked" : ""}${cannot || t?.error ? " disabled" : ""}>
        <b>${esc(e.name)}</b>${e.kind === "assembly" ? " (sub)" : ""} <span class="ar-pin">pinned ${pinText(e)} → ${to}</span></label>
        <div class="ar-meta">${meta} <button type="button" class="ar-hist btn">History</button></div>
        <div class="ar-mates">${mates}${e.nested_updates ? ` <span class="ar-nested">${plural(e.nested_updates, "of its own parts has", "of its own parts have")} newer changes</span>` : ""}</div>`;
      row.querySelector(".ar-check").onchange = count;
      row.querySelector(".ar-hist").onclick = () => this.asmHistory(e, target(e, Math.max(pick[i], 0)));
      const s = row.querySelector(".ar-target");
      if (s) s.onchange = () => { pick[i] = +s.value; draw(i); count(); };
    };
    docs.forEach((_, i) => draw(i));
    count();
  },

  async asmHistory(e, t) {
    let res;
    try { res = await this.asmCommand("collab_history", { document_id: e.document, after: e.pinned.seq, before: t.seq + 1, limit: 500 }); }
    catch { return; }
    const rows = (res.history || []).map((h) => `<div class="ar-h"><b>${esc(h.command || "change")}</b> · ${esc(h.author?.name || "")}
      · <span class="muted">${esc(typeof h.time === "number" ? NOTE_TIME(h.time) : "")}</span></div>`).join("") || "<i>No changes in that range</i>";
    this.modal(`History of ${e.name}`, `<div class="ar-hlist">${rows}</div>`, null, "history");
  },

  // Update all: the same check first; asks only when mates would fail
  async asmUpdateAll() {
    const doc = this.docId();
    let res;
    try { res = await this.asmCommand("collab_updates", {}, doc); } catch { return; }
    const docs = (res.documents || []).filter((e) => !e.cannot);
    if (!docs.length) return this.toast("Nothing can be updated now");
    const components = docs.flatMap((e) => e.components);
    const would = docs.flatMap((e) => {
      const f = e.failing?.[String(e.head_seq)] || [];
      return f.length ? [`${e.name}: ${f.join(", ")}`] : [];
    });
    const go = async () => { await this.asmCommand("collab_update", { components, target: "latest" }, doc); await this.refresh(); this.refreshCollab(); };
    if (!would.length) return go().catch(() => {});
    this.modal("Update all", `<p>${would.length === 1 ? "Updating would leave mates failing in one part" : `Updating would leave mates failing in ${would.length} parts`} (they stay in the assembly, and undo takes the update back):</p>
      <ul>${would.map((w) => `<li>${esc(w)}</li>`).join("")}</ul>`, go, "refresh", { document: doc });
  },

  // ---------------------------------------------------------------- Insert (or Replace) Component from the Cloud
  // replace: the name of the component Replace Component swaps (the chosen document's state, in the same place)
  async asmCloudInsertDialog({ replace } = {}) {
    const doc = this.docId();
    this.modal(replace ? `Replace ${replace} from the Cloud` : "Insert Component from the Cloud", "<p>Loading the Cloud…</p>", null, "insert_comp");
    const body = $("#modal-box .mb-body");
    let res;
    try { res = await this.asmCommand("collab_insertable", {}, doc); }
    catch { $("#modal").classList.add("hidden"); return; }
    const docs = res.documents || [];
    const failed = (res.failed || []).map((f) => `<div class="muted">${esc(f.project)}: could not be listed</div>`).join("");
    body.innerHTML = `${res.note ? `<p class="muted">${esc(res.note)}</p>` : ""}
      <div class="field"><input id="ai-filter" placeholder="Filter" aria-label="Filter"></div>
      <div class="pm-list ai-list">${(() => {
        const row = (d) => `<button class="pm-rel ai-doc" data-id="${esc(d.id)}" data-name="${esc(d.name)}">${icon(d.kind === "assembly" ? "assembly" : "part")}
          <span>${esc(d.name)}</span><span class="ai-path">${esc(d.path || d.project)}${d.kept ? " · on this computer" : ""}</span></button>`;
        const libs = docs.filter((d) => d.library === true), rest = docs.filter((d) => d.library !== true);
        const group = (title, list) => `<div class="ai-group">${title ? `<div class="ai-head">${icon("library")}<span>${title}</span></div>` : ""}${list.map(row).join("")}</div>`;
        return !docs.length ? "<i>No parts or assemblies to insert</i>"
          : libs.length ? group("Libraries", libs) + (rest.length ? group("Other documents", rest) : "") : group("", rest);
      })()}</div>${failed}
      <p class="ai-local muted">${esc(LOCAL_REFUSAL)}</p>
      ${replace ? `<label class="pm-check"><input id="rca" type="checkbox"> All instances</label>`
        : `<div class="field"><label>Position X, Y, Z (mm): blank to click where it goes</label><input id="comppos" value=""></div>`}`;
    $("#ai-filter").oninput = (e) => {
      const q = e.target.value.trim().toLowerCase();
      body.querySelectorAll(".ai-doc").forEach((b) => b.classList.toggle("hidden", !!q && !`${b.dataset.name} ${b.textContent}`.toLowerCase().includes(q)));
      body.querySelectorAll(".ai-group").forEach((g) => g.classList.toggle("hidden", !g.querySelector(".ai-doc:not(.hidden)")));
    };
    body.querySelectorAll(".ai-doc").forEach((b) => {
      const d = docs.find((x) => x.id === b.dataset.id);
      b.onclick = async () => {
        const pos = replace ? "" : $("#comppos").value;
        const all = replace ? $("#rca").checked : false;
        let got;
        try { got = await this.asmCommand("collab_fetch_state", { document_id: d.id }, doc); } // (the latest now, not as listed: it waits for edits still being sent)
        catch { return; }
        $("#modal").classList.add("hidden");
        const seq = got.seq ?? d.seq;
        if (replace) return this.run("replace_component", { name: replace, document_id: d.id, ...(seq != null ? { seq } : {}), all_instances: all }, { document: doc });
        this.startPlacing({ document_id: d.id, ...((got.seq ?? d.seq) != null ? { seq: got.seq ?? d.seq } : {}), name: d.name }, pos, doc);
      };
    });
    $("#ai-filter").focus();
  },

  // ---------------------------------------------------------------- dragging a component
  // take the lock on a component's name for a drag, in the cloud assembly `doc` (its document id); true when granted
  // (a toast says who holds it otherwise)
  async asmCloudLock(name, doc) {
    const r = await this.api("/api/command", { name: "collab_lock", args: { features: [name], document: doc, owner: this.cl?.page } })
      .catch((e) => ({ ok: false, error: String(e) }));
    if (!r.ok) { this.toast(`${name} cannot be moved: ${r.error}`, "err"); return false; }
    const who = r.result?.denied?.[name];
    if (who) { this.toast(`<b>${esc(name)}</b> is being edited by <b>${esc(who)}</b>: it can be moved when they let go`, "cl-locked"); return false; }
    return true;
  },

  asmCloudUnlock(name, doc) {
    return this.api("/api/command", { name: "collab_unlock", args: { features: [name], document: doc, owner: this.cl?.page } }).catch(() => {});
  },
};

export function installAsmCloud(App) {
  Object.assign(App.prototype, MIXIN);
}
