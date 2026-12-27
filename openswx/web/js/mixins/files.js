// Documents and files (new, open, save, export, import), materials, appearances, options, MCP and About.

import { icon } from "../icons.js";
import { el, escapeHtml } from "../propman.js";
import { $ } from "../lib/dom.js";

const OPEN_TYPES = "openswx and CAD files (*.oswprt;*.oswasm;*.oswdrw;*.step;*.stp;*.igs;*.iges;*.x_t;*.x_b;*.stl;*.3mf;*.FCStd;*.sldprt;*.sldasm;*.slddrw)";

const MIXIN = {
  // New Part: a chooser registered in newPartChoosers (e.g. local or cloud) may take it over by returning true
  async newPart() {
    for (const choose of this.newPartChoosers) if (await choose.call(this) === true) return;
    await this.once("new_part", () => this.run("new_part")); this.vp.setView("trimetric"); this.vp.zoomFit();
  },

  // Runs fn unless the last one asked for under `key` is still at work: a double-click gets that one's result
  // instead of making a second document or sketch.
  once(key, fn) {
    const at = (this.atWork ||= new Map());
    if (!at.has(key)) at.set(key, fn().finally(() => at.delete(key)));
    return at.get(key);
  },

  bindFileInput() {
    const fi = $("#fileinput");
    this.loadFileFormats();
    fi.onchange = async () => {
      const f = fi.files[0], doc = this.fileDoc ?? this.docId(); this.fileDoc = null; if (!f) return; // (the box can stay open for long)
      const size = f.size; // (asked now: of a file deleted before anyone asked, the browser says 0)
      // Open: the file is staged on the server, then opened as a job (a SOLIDWORKS history rebuild shows its progress)
      const open = this.fileMode !== "import";
      // The File itself is the body, so it is not read into the page's memory. The type is set: fetch would send the File's own.
      const headers = { "Content-Type": "application/octet-stream", "X-Openswx-Filename": encodeURIComponent(f.name), "X-Openswx-Mode": open ? "stage" : this.fileMode };
      if (doc) headers["X-Openswx-Document"] = doc;
      const res = await this.api("/api/upload", f, headers);
      fi.value = "";
      // A file moved, deleted or written again since it was picked cannot be sent. Reading one byte of it then fails, or, of a
      // file that is gone, gives nothing.
      if (res.unsent && (await f.slice(0, 1).arrayBuffer().then((b) => b.byteLength, () => -1)) !== Math.min(size, 1)) {
        return this.toast(`${f.name} was moved, deleted or changed after you picked it. Pick it again.`, "err");
      }
      if (!res.ok) return this.toast(res.error, "err");
      if (open) return this.openPath(res.result.path);
      if (res.result?.warning) this.toast(res.result.warning, "warn");
      await this.refresh(); this.vp.zoomFit();
    };
  },

  // Every Open (dialog, upload, Home's recent files) goes through here: the open runs as a job (its toast shows
  // progress), and its outcome is always said: an error when nothing opened, a warning when it opened only in
  // part (a SOLIDWORKS part's stored body instead of its history, an assembly with components left out).
  // Resolves to true when a document opened.
  // shares: what the user has answered already about the network shares it uses (see shares.js).
  async openPath(path, shares = null) {
    const res = await this.commandOrJob("open_part", { path, ...(shares ? { network_shares: shares } : {}) });
    await this.refresh();
    if (!res.ok) { this.toast(res.error, "err"); return false; }
    if (res.result?.warning) this.toast(res.result.warning, "warn");
    if (res.result?.already_open) this.saidOpen(res.result);
    else if (res.result?.open_drawing) this.dwg.open(res.result.open_id); // (that one, whatever is active by now)
    this.vp.zoomFit(false);
    return true;
  },

  // a file that is open already, with unsaved changes: its tab was shown, not the file read again
  saidOpen(r) {
    this.toast(r.note, "warn");
    if (r.open_drawing) this.dwg.open(r.open_id);
  },

  // an address of the server that gives something of the active document, for the one the page means
  forDoc(url) { return `${url}${url.includes("?") ? "&" : "?"}document=${encodeURIComponent(this.docId() || "")}`; },

  // The formats the server opens and exports (list_file_formats: the built-in ones and those plugins added). The
  // Open dialog's filter, the Export menu and Save As follow it; until it arrives the page's own list stands.
  async loadFileFormats() {
    const r = await this.api("/api/command", { name: "list_file_formats", args: {} }).catch(() => null);
    if (!r?.ok) return;
    this.fileFormats = r.result;
    $("#fileinput").accept = r.result.open.join(",");
  },

  pluginExports() { return (this.fileFormats?.formats || []).filter((f) => f.plugin && f.export); },

  // the export format a Save As path names by its extension (null: an openswx document)
  exportFormatFor(path) {
    const ext = (/\.[^./\\]+$/.exec(path || "")?.[0] || "").toLowerCase();
    return (this.fileFormats?.formats || []).find((f) => f.export && f.extensions.includes(ext)) || null;
  },

  openFile(mode = "open") {
    if (this.desk && mode === "open") return this.openFromDesktop();
    this.fileMode = mode; this.fileDoc = this.docId(); $("#fileinput").click();
  },

  // The desktop shell's own Open dialog picks the file; it opens as a job, like an upload in a browser
  async openFromDesktop() {
    let pick;
    try { pick = await this.desk.pick_file("open", "", [OPEN_TYPES, "All files (*.*)"]); } catch (err) { return this.toast(String(err?.message || err), "err"); }
    if (!pick?.path) return;
    await this.openPath(pick.path);
  },

  // Save: to the document's file; a document never saved to a file (no path yet) gets Save As instead, as in
  // any desktop program. Cancelling the dialog leaves it unsaved, without a message. `doc`: the document's open_id,
  // which is not always the page's (a tab being closed, or a drawing's part while the page shows another one).
  async save(as = false, doc = this.docId()) {
    let m = await this.modelOf(doc);
    if (!m) return;
    if (this.collabDoc?.(m)) return this.collabSave(as, m); // (a cloud part: kept by the server; Save As writes a local copy)
    const copy = !!this.viewOnly(m); // (a view-only file is never saved over: Save is Save a Copy)
    if (m.path && !as && !copy) {
      const res = await this.commandOrJob("save_part", {}, { document: doc });
      if (res.ok) { await this.refresh(); this.saidSaved(res.result); if (res.result.warning) this.toast(res.result.warning, "warn"); return; }
      await this.refresh();
      m = await this.modelOf(doc, { quiet: true });
      if (!m || m.path) return this.toast(res.error, "err"); // (a real failure: a read-only file, say)
      // (the page's model was behind: the document has no file after all, so this is a Save As)
    }
    if (this.desk) return this.deskCallFor(doc, "save_as");
    const def = copy ? this.copyPathFor(m.path || `${m.name}.oswprt`) : m.path || `${m.name}.oswprt`;
    const exts = (this.fileFormats?.export || [".step", ".stl"]).join(" ");
    this.modal(copy ? "Save a Copy" : "Save As", `<div class="field"><label>File path on this computer</label><input id="savepath" value="${escapeHtml(def)}"></div><div class="pm-msg">Saved as an openswx document (.oswprt / .oswasm), or exported when the name ends in ${escapeHtml(exts)}.</div>`,
      async () => {
        const path = $("#savepath").value, fmt = this.exportFormatFor(path);
        const r = fmt ? await this.run("export_file", { path, format: fmt.id }) : await this.run("save_part", { path });
        if (r?.ok) this.saidSaved(r.result);
      }, "save", { document: doc });
  },

  // what was written: the document's file, and those of the parts an assembly saves with it
  saidSaved(r) {
    const parts = (r.parts || []).map((p) => p.split(/[\\/]/).pop());
    const more = parts.length > 5 ? ` and ${parts.length - 5} more` : "";
    this.toast(escapeHtml(`Saved ${r.saved || r.exported || r.path}${parts.length ? `, with ${parts.slice(0, 5).join(", ")}${more}` : ""}`));
  },

  // the open document `doc` as get_model gives it: the page's own, or asked for when the page shows another one
  // (null, after a message, when it cannot be had: it is closed, say)
  async modelOf(doc, { quiet = false } = {}) {
    if (this.model && this.model.open_id === doc) return this.model;
    const r = await this.api("/api/command", { name: "get_model", args: { include_volume: false }, document: doc });
    if (!r.ok && !quiet) this.toast(r.error, "err");
    return r.ok ? r.result : null;
  },

  // "Bracket.oswprt" -> "Bracket copy.oswprt": where Save a Copy of a view-only file suggests writing
  copyPathFor(path) {
    const m = String(path).match(/^(.*?)(\.[^.\\/]+)?$/);
    return `${m[1]} copy${m[2] || ".oswprt"}`;
  },

  // a file path from the native dialog (desktop) or typed in (browser, server-side path)
  async askPath(kind, name, types, label) {
    if (this.desk) { const r = await this.desk.pick_file(kind, name, types); return r?.path || null; }
    return new Promise((res) => this.modal(label, `<div class="field"><label>File path (on this computer)</label><input id="askp" value="${escapeHtml(name)}" style="width:100%"></div>`,
      () => res($("#askp").value.trim() || null), "open"));
  },

  async importDxf() {
    const doc = this.docId(), into = this.sk.active ? this.sk.name : null;
    const path = await this.askPath("open", "", ["DXF/DWG drawing (*.dxf;*.dwg)"], "Import DXF/DWG");
    if (!path) return;
    const plane = this.selection.find((s) => s.kind === "plane")?.id || "Front";
    const r = await this.run("import_dxf", { path, plane, sketch: into }, { document: doc });
    this.toast(`Imported ${r?.result?.result?.entities?.length ?? 0} entities into ${escapeHtml(r?.result?.result?.sketch)}`);
    this.vp.zoomFit();
  },

  async exportSketchDxf() {
    const sk = this.sk.active ? this.sk.name : this.selectedSketch();
    if (!sk) return this.toast("Select a sketch (or edit one) to export.");
    const doc = this.docId(), path = await this.askPath("save", `${sk}.dxf`, ["DXF drawing (*.dxf)", "DWG drawing (*.dwg)"], "Export Sketch as DXF/DWG");
    if (path) { const r = await this.run("export_sketch_dxf", { sketch: sk, path }, { document: doc }); this.toast(`Saved ${escapeHtml(r.result.path)}`); }
  },

  async exportFlatDxf() {
    const doc = this.docId(), path = await this.askPath("save", `${this.model.name}-flat.dxf`, ["DXF drawing (*.dxf)"], "Export Flat Pattern");
    if (path) { const r = await this.run("export_flat_pattern_dxf", { path }, { document: doc }); this.toast(`Saved ${escapeHtml(r.result.path)}`); }
  },

  deskCall(fn, ...args) { return this.deskCallFor(this.docId(), fn, ...args); },

  async deskCallFor(doc, fn, ...args) {
    let r; // (every one of these takes the document last: the native dialog can stay up for long)
    try { r = await this.desk[fn](...args, doc ?? null); } catch (err) { // (the shell raised: say so, never fail silently)
      return this.toast(String(err?.message || err), "err");
    }
    if (r?.cancelled) return;
    if (r && !r.ok) return this.toast(r.error, "err");
    await this.refresh();
    if (r?.result?.saved || r?.result?.exported || r?.result?.path) this.saidSaved(r.result);
    if (r?.result?.warning) this.toast(r.result.warning, "warn");
  },

  exportAs(fmt) { if (this.desk) return this.deskCall("export", fmt); return this.downloadExport(this.forDoc(`/api/download?format=${fmt}`)); },

  // fetched, not opened in a new tab, so that what the export has to say is shown
  async downloadExport(url) {
    const format = new URL(url, location.href).searchParams.get("format") || "";
    const running = el("div", "toast", `Exporting ${escapeHtml(format.toUpperCase())}…`);
    $("#toasts").append(running); // (stays until the file or the reason has arrived: a large part takes a while)
    let r, file;
    try {
      r = await fetch(url);
      // an error's body may be plain text (a crash in the server): that is an answer too
      file = r.ok ? await r.blob() : await r.json().catch(() => ({}));
    } catch {
      return this.toast("openswx did not send the file. Check that it is still running, then try again.", "err");
    } finally {
      running.remove();
    }
    if (!r.ok) {
      const detail = Array.isArray(file.detail) ? file.detail.map((d) => d.msg || JSON.stringify(d)).join("; ") : file.detail;
      return this.toast(detail || file.error || `openswx could not export that (error ${r.status}).`, "err");
    }
    const named = r.headers.get("Content-Disposition") || "";
    const utf = /filename\*=utf-8''([^;]+)/i.exec(named), plain = /filename="([^"]*)"/i.exec(named);
    const a = el("a"), href = URL.createObjectURL(file);
    a.href = href;
    a.download = utf ? decodeURIComponent(utf[1]) : plain?.[1] || "export";
    a.click();
    setTimeout(() => URL.revokeObjectURL(href), 60000);
    const said = r.headers.get("X-Openswx-Warning");
    if (said) this.toast(decodeURIComponent(said), "warn");
  },

  makeDrawing() { this.dwg.open(); },

  // Material dialog as in SOLIDWORKS: the library tree (categories, then the Custom Materials library) on the
  // left, the selected material's properties on the right; library values can be edited for this part, and
  // a material can be saved to Custom Materials for other parts
  async materialDialog() {
    if (this.editBlocked()) return; // (view only: ui.js)
    const doc = this.docId(), was = this.model;
    const lib = (await this.run("list_materials", {}, { quiet: true }).catch(() => null))?.result || {};
    const cats = {}; for (const [n, m] of Object.entries(lib)) (cats[m.category] ||= []).push(n);
    const order = Object.keys(cats).sort((a, b) => (a === "Custom Materials") - (b === "Custom Materials") || a.localeCompare(b));
    const curM = was.material || {}, cur = curM.name;
    const F = [["density", "Mass density", "kg/m³"], ["elastic_modulus", "Elastic modulus", "N/mm²"], ["poisson", "Poisson's ratio", "N/A"],
      ["yield_strength", "Yield strength", "N/mm²"], ["tensile_strength", "Tensile strength", "N/mm²"], ["thermal_conductivity", "Thermal conductivity", "W/(m·K)"],
      ["specific_heat", "Specific heat", "J/(kg·K)"]];
    let sel = cur && lib[cur] ? cur : null;
    this.modal("Material", `<div class="mat-dlg"><div class="mat-tree" id="mattree"></div><div class="mat-right">
      <div class="field"><label>Name</label><input id="matname"></div><div class="field"><label>Category</label><input id="matcat" disabled></div>
      <table class="mat-props" id="matprops"></table>
      <div class="pm-row"><button class="btn" id="matsave">Save to Custom Materials</button><button class="btn" id="matdel">Delete</button></div>
      <div class="pm-msg" id="matmsg"></div></div></div>`, async () => {
      const props = {}; for (const [k] of F) { const v = parseFloat($(`#mp_${k}`).value); if (Number.isFinite(v)) props[k] = v; }
      const name = $("#matname").value.trim() || "Custom", base = lib[name];
      const edited = base ? Object.fromEntries(Object.entries(props).filter(([k, v]) => +base[k] !== v)) : props;
      await this.run("set_material", { name, density_kg_m3: null, properties: Object.keys(edited).length ? edited : null });
    }, "material", { document: doc });
    const show = (name) => {
      sel = name; const m = name ? lib[name] : curM;
      $("#matname").value = name || cur || "Custom"; $("#matcat").value = m?.category || "(custom, this part only)";
      $("#matprops").innerHTML = `<tr><th>Property</th><th>Value</th><th>Units</th></tr>` + F.map(([k, l, u]) =>
        `<tr><td>${l}</td><td><input id="mp_${k}" value="${escapeHtml(m?.[k] ?? (name === cur ? curM[k] : ""))}"></td><td>${u}</td></tr>`).join("");
      $("#matdel").style.display = m?.category === "Custom Materials" ? "" : "none";
      document.querySelectorAll("#mattree .mt-mat").forEach((r) => r.classList.toggle("selected", r.dataset.n === name));
    };
    const tree = $("#mattree");
    tree.innerHTML = `<div class="mt-root">${icon("material")} openswx Materials</div>` + order.map((c) => `<div class="mt-cat" data-c="${escapeHtml(c)}">▸ ${escapeHtml(c)}</div>
      <div class="mt-list hidden">${cats[c].sort().map((n) => `<div class="mt-mat" data-n="${escapeHtml(n)}">${icon("material")} ${escapeHtml(n)}</div>`).join("")}</div>`).join("");
    tree.querySelectorAll(".mt-cat").forEach((c) => { c.onclick = () => { const l = c.nextElementSibling; l.classList.toggle("hidden"); c.textContent = `${l.classList.contains("hidden") ? "▸" : "▾"} ${c.dataset.c}`; }; });
    tree.querySelectorAll(".mt-mat").forEach((r) => { r.onclick = () => show(r.dataset.n); r.ondblclick = () => $("#modal-box .mb-foot .primary").click(); });
    if (sel) { const r = tree.querySelector(`.mt-mat[data-n="${CSS.escape(sel)}"]`); r?.parentElement.classList.remove("hidden"); r?.parentElement.previousElementSibling && (r.parentElement.previousElementSibling.textContent = `▾ ${lib[sel].category}`); }
    show(sel);
    $("#matsave").onclick = async () => {
      const name = $("#matname").value.trim(), props = { color: lib[sel]?.color };
      for (const [k] of F) { const v = parseFloat($(`#mp_${k}`).value); if (Number.isFinite(v)) props[k] = v; }
      const r = await this.api("/api/command", { name: "save_custom_material", args: { name, properties: props } });
      $("#matmsg").textContent = r.ok ? `Saved "${name}" to Custom Materials.` : r.error; $("#matmsg").classList.toggle("err", !r.ok);
      if (r.ok) { $("#modal").classList.add("hidden"); this.materialDialog(); }
    };
    $("#matdel").onclick = async () => { await this.run("delete_custom_material", { name: sel }); $("#modal").classList.add("hidden"); this.materialDialog(); };
  },

  appearanceDialog() { // Edit Appearance: part, selected feature or selected face
    if (this.editBlocked()) return; // (view only: ui.js)
    const face = this.selection.find((s) => s.kind === "face"), feat = this.selection.find((s) => s.kind === "feature" && !["sketch", "plane"].includes(s.type));
    const target = face ? "face" : feat ? "feature" : "part";
    const ap = this.model.appearance || {}, cur = (target === "feature" ? ap.features?.[feat.id] : target === "part" ? ap.part : null) || this.model.material?.color || "#c4cad3";
    const swatches = ["#c4cad3", "#8e9399", "#b4b8bd", "#c9a94a", "#c17a4a", "#2b2b2b", "#f4f4f0", "#d0312d", "#e8792f", "#e3c31d", "#2f9e44", "#1d6fd6", "#6a3fb5", "#e05aa0"];
    this.modal("Appearance", `<p>Applies to: <b>${target === "face" ? `Face ${escapeHtml(face.id)}` : target === "feature" ? escapeHtml(feat.id) : escapeHtml(this.model.name)}</b></p>
      <div class="field"><label>Colour</label><input id="apcol" type="color" value="${escapeHtml(cur)}"></div>
      <div style="display:flex;flex-wrap:wrap;gap:4px;margin:6px 0">${swatches.map((c) => `<span class="swatch" data-c="${c}" style="width:20px;height:20px;border:1px solid #888;background:${c};cursor:pointer"></span>`).join("")}</div>
      <label class="pm-check"><input id="apclr" type="checkbox"> Remove appearance</label>`, async () => {
      await this.run("set_appearance", { color: $("#apclr").checked ? null : $("#apcol").value, target, feature: feat?.id ?? null, face: face?.id ?? null });
    }, "appearance");
    document.querySelectorAll(".swatch").forEach((sw) => { sw.onclick = () => { $("#apcol").value = sw.dataset.c; }; });
  },

  propertiesDialog() { // File > Properties: custom properties
    if (this.editBlocked()) return; // (view only: ui.js)
    const cur = this.model.properties || {};
    const props = { Description: "", PartNo: "", Author: "", Revision: "", ...cur };
    this.modal("Summary Information - Custom Properties", `<table class="prop-tab" style="width:100%">${Object.entries(props).map(([k, v]) =>
      `<tr><td><input class="pk" value="${escapeHtml(k)}"></td><td><input class="pv" value="${escapeHtml(v)}" style="width:100%"></td></tr>`).join("")}
      <tr><td><input class="pk" placeholder="New property"></td><td><input class="pv" style="width:100%"></td></tr></table>`, async () => {
      const keys = [...document.querySelectorAll(".pk")], vals = [...document.querySelectorAll(".pv")];
      const gone = new Set(Object.keys(cur));
      for (let i = 0; i < keys.length; i++) {
        const k = keys[i].value.trim(), v = vals[i].value;
        if (!k) continue;
        gone.delete(k);
        if ((cur[k] ?? "") !== v) await this.run("set_custom_property", { name: k, value: v || null });
      }
      for (const k of gone) await this.run("set_custom_property", { name: k, value: null });
    }, "properties");
  },

  optionsDialog() {
    const u = this.model?.units || "mm";
    this.modal("System Options", `<div class="field"><label>Document units</label><select id="optunits">${[["mm", "MMGS (millimetre, gram, second)"], ["cm", "CGS (centimetre, gram, second)"], ["m", "MKS (metre, kilogram, second)"], ["in", "IPS (inch, pound, second)"], ["ft", "FPS (foot, pound, second)"]]
      .map(([k, l]) => `<option value="${k}" ${k === u ? "selected" : ""}>${l}</option>`).join("")}</select></div>
      <div class="field"><label>Polygon sides (sketch tool)</label><input id="polys" type="number" min="3" value="${this.polygonSides}"></div>
      <label class="pm-check"><input type="checkbox" id="optrel" ${this.showRelations ? "checked" : ""}> Display sketch relations</label>`, () => {
      this.polygonSides = Math.max(3, parseInt($("#polys").value) || 6); this.showRelations = $("#optrel").checked; this.vp.dirty = true;
      if ($("#optunits").value !== u) this.run("set_units", { units: $("#optunits").value });
    }, "options");
  },

  async mcpDialog() {
    const port = parseInt(location.port || "80", 10);
    const r = await this.api("/api/command", { name: "agent_connection_info", args: { port } });
    const info = r.ok ? r.result : { stdio: { command: "openswx-cli", args: ["mcp"] }, http: `${location.origin}/mcp`, claude_desktop_config: "claude_desktop_config.json" };
    const desktop = { mcpServers: { openswx: info.stdio } };
    this.modal("Connect an agent (MCP)", `<p><b>Claude Desktop</b> (and other chat apps that start local MCP servers): add this to
      <code>${escapeHtml(info.claude_desktop_config)}</code> (Claude Desktop: Settings &gt; Desktop App &gt; Extensions &gt; Manage &gt; Edit Config), then restart it.
      While openswx is open, the agent works in this window and you watch its edits live.</p>
      <pre class="code">${escapeHtml(JSON.stringify(desktop, null, 1))}</pre>
      <p><b>Claude Code</b> (and clients that reach this computer over HTTP):</p>
      <pre class="code" id="mcp-cc">claude mcp add --transport http openswx ${escapeHtml(location.origin)}/mcp --header "Authorization: Bearer <span id="mcp-tok">••••••••</span>"</pre>
      ${info.token ? `<div style="display:flex;gap:8px;margin:6px 0 10px"><button class="btn" id="mcp-show">Show token</button><button class="btn" id="mcp-copy">Copy command</button></div>` : ""}
      <p>The token is your openswx secret (keep it to yourself): requests without it are refused. In a terminal,
      <code>${escapeHtml(info.token_command || "openswx token")}</code> prints it.</p>
      <p><b>Claude on the web (claude.ai)</b> connects to MCP servers from Anthropic's servers, which cannot reach an app on
      this computer: use Claude Desktop or Claude Code.</p>`, null, "agent");
    // the Claude Code block shows the token masked; its Copy button copies the command with the real token
    const tok = $("#mcp-tok"), show = $("#mcp-show"), cc = $("#mcp-cc");
    if (info.token) cc.dataset.copy = `claude mcp add --transport http openswx ${location.origin}/mcp --header "Authorization: Bearer ${info.token}"`;
    else tok.textContent = "<token>";
    const reveal = (on) => { tok.textContent = on ? info.token : "••••••••"; show.textContent = on ? "Hide token" : "Show token"; };
    if (show) show.onclick = () => reveal(tok.textContent !== info.token);
    this.addCopyButtons($("#modal-box .mb-body"), (c) => { if (c === cc && show) reveal(true); }); // (copy blocked: show the token to select)
    const copy = $("#mcp-copy"); // (the same copy as the block's own button, on the row under it)
    if (copy) copy.onclick = () => cc.parentElement.querySelector(".copy-btn").click();
  },

  // a Copy button on every code block and inline code in `root` (dialogs that show commands or config to paste).
  // It copies the element's data-copy when it has one (e.g. a command whose secret is shown masked), else its text;
  // onFail(element) runs when the clipboard refuses, so the dialog can help the user select the text instead.
  addCopyButtons(root, onFail = null) {
    for (const c of root.querySelectorAll("pre.code, code")) {
      const b = el("button", "copy-btn", "Copy"); b.type = "button"; b.title = "Copy to the clipboard";
      b.onclick = async () => {
        const ok = await this.copyText(c.dataset.copy ?? c.textContent);
        if (!ok) onFail?.(c);
        b.textContent = ok ? "Copied" : "Select and copy"; b.classList.toggle("done", ok);
        setTimeout(() => { b.textContent = "Copy"; b.classList.remove("done"); }, 1500);
      };
      if (c.tagName === "PRE") { const w = el("div", "copy-wrap"); c.replaceWith(w); w.append(c, b); } else c.after(b);
    }
  },

  async copyText(text) {
    try { await navigator.clipboard.writeText(text); return true; } catch { /* (no clipboard API here: the old way) */ }
    const t = el("textarea", ""); t.value = text; t.style.cssText = "position:fixed;opacity:0"; document.body.append(t); t.select();
    try { return document.execCommand("copy"); } catch { return false; } finally { t.remove(); }
  },

  async checkUpdates() {
    const r = await this.api("/api/command", { name: "check_for_updates", args: {} });
    if (!r.ok) return this.toast(r.error, "err");
    const u = r.result;
    this.modal("Check for Updates", `<p>This is openswx ${escapeHtml(u.current)}.</p><p>${escapeHtml(u.error || u.message)}</p>${u.update_available && u.url ? `<p><a href="${escapeHtml(u.url)}" target="_blank" rel="noopener">${escapeHtml(u.url)}</a></p>` : ""}`, null, "help");
  },

  async diagnosticReport() {
    const path = await this.askPath("save", "openswx-report.zip", ["Zip archive (*.zip)"], "Save Diagnostic Report");
    if (!path) return;
    const r = await this.api("/api/command", { name: "save_diagnostic_report", args: { path } });
    if (r.ok) this.toast(`Saved ${escapeHtml(r.result.saved)} (log, versions, recent commands; no documents).`); else this.toast(r.error, "err");
  },

  about() { this.modal("About openswx", `<p><b>openswx</b> ${escapeHtml($("#app").dataset.release)}, open-source parametric CAD with a familiar layout and a built-in MCP server for agents.</p><p>Geometry: OpenCASCADE (via build123d/nanocct). Not affiliated with Dassault Systèmes.</p><p>Licensed under the Apache License 2.0; third-party notices are in the NOTICE file that comes with openswx.</p>`, null, "help"); },
};

export function installFiles(App) {
  Object.assign(App.prototype, MIXIN);
}
