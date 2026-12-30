// Document tabs: the strip over the graphics area, one tab per open document (part, assembly; a part with a
// drawing open shows the drawing icon). Click a tab to switch to it, middle-click or × to close it (asking to
// save when it has unsaved changes), drag to reorder, + for Home (New Part, New Assembly, Open, recent files).
// The Window menu still lists the same documents; View > Document Tabs hides the strip. The order is this page's own (the server keeps the order the
// documents were opened in): new documents go at the end, and a document renamed by Save As keeps its place.

import { icon } from "../icons.js";
import { el, escapeHtml } from "../propman.js";
import { $ } from "../lib/dom.js";

const DRAG_START = 5; // px the pointer moves before a press on a tab becomes a drag

const MIXIN = {
  buildDocTabs() {
    const strip = $("#doctabs");
    this.tabOrder = [];
    this.tabList = el("div", "dt-list"); this.tabList.setAttribute("role", "tablist"); this.tabList.setAttribute("aria-label", "Open documents");
    const add = el("button", "dt-new", icon("plus")); add.title = "New document (Home: new part, assembly or open a file)";
    add.setAttribute("aria-label", "New document"); add.onclick = () => this.homeShow("local");
    strip.append(this.tabList, add);
    // a mouse wheel scrolls the tabs sideways once they no longer fit
    this.tabList.addEventListener("wheel", (e) => {
      if (this.tabList.scrollWidth <= this.tabList.clientWidth || Math.abs(e.deltaX) > Math.abs(e.deltaY)) return;
      e.preventDefault(); this.tabList.scrollLeft += e.deltaY;
    }, { passive: false });
    this.tabList.addEventListener("keydown", (e) => this.docTabKey(e));
    // squeezed tabs drop the × except on the active one and under the pointer, as there is no room for it
    new ResizeObserver(() => this.docTabFit()).observe(this.tabList);
  },

  // the documents in tab order: kept from the last render, new ones at the end, a renamed one in its old place
  docTabDocs() {
    let docs = this.docs?.documents || [];
    if (!docs.length && this.model) docs = [{ name: this.model.name, path: this.model.path, dirty: this.model.dirty, kind: this.model.kind || "part" }];
    const names = docs.map((d) => d.name);
    const gone = this.tabOrder.filter((n) => !names.includes(n)), fresh = names.filter((n) => !this.tabOrder.includes(n));
    let order = this.tabOrder.slice();
    if (gone.length === 1 && fresh.length === 1) order[order.indexOf(gone[0])] = fresh.shift(); // (Save As renamed it)
    order = order.filter((n) => names.includes(n)).concat(fresh);
    this.tabOrder = order;
    return order.map((n) => docs.find((d) => d.name === n));
  },

  renderDocTabs() {
    if (!this.tabList) return;
    if (this.tabDrag) { this.tabsStale = true; return; } // (redrawn when the drag ends)
    const docs = this.docTabDocs(), active = this.model?.name;
    const key = JSON.stringify([active, docs.map((d) => [d.name, !!d.dirty, d.kind, !!d.drawing, d.path, !!d.not_autosaved])]);
    if (key === this.tabsKey) return;
    this.tabsKey = key;
    this.taskbarOrderSync(docs.map((d) => d.name));
    const focused = document.activeElement?.closest?.(".dt-tab")?.dataset.name;
    this.tabList.replaceChildren(...docs.map((d) => {
      const on = d.name === active, label = d.name.replace(/ > /g, " › ");
      const t = el("div", `dt-tab${on ? " active" : ""}${d.dirty ? " dirty" : ""}`);
      t.dataset.name = d.name;
      t.setAttribute("role", "tab"); t.setAttribute("aria-selected", String(on)); t.tabIndex = on ? 0 : -1;
      t.title = `${label}${d.dirty ? " (unsaved changes)" : ""}\n${d.path || "Not saved to a file yet"}${d.not_autosaved ? "\nNot saved automatically: an AI agent changed it. Save it yourself to keep the changes." : ""}`;
      const kind = d.drawing ? "drawing" : d.kind === "assembly" ? "assembly" : "part";
      t.innerHTML = `<span class="dt-icon">${icon(kind)}</span><span class="dt-name">${escapeHtml(label)}</span>`;
      const x = el("button", "dt-close", icon("tab_close")); x.tabIndex = -1;
      x.title = d.dirty ? "Close (has unsaved changes)" : "Close"; x.setAttribute("aria-label", `Close ${label}`);
      x.onclick = (e) => { e.stopPropagation(); this.closeDocTab(d.name); };
      x.onpointerdown = (e) => e.stopPropagation(); // (pressing × is not the start of a drag)
      t.append(x);
      t.onpointerdown = (e) => this.docTabPress(e, t);
      t.onauxclick = (e) => { if (e.button === 1) { e.preventDefault(); this.closeDocTab(d.name); } };
      t.onmousedown = (e) => { if (e.button === 1) e.preventDefault(); }; // (no auto-scroll cursor)
      return t;
    }));
    this.docTabFit();
    const act = this.tabList.querySelector(".dt-tab.active");
    act?.scrollIntoView({ block: "nearest", inline: "nearest" });
    if (focused) this.tabList.querySelector(`.dt-tab[data-name="${CSS.escape(focused)}"]`)?.focus();
  },

  // View > Document Tabs (User Settings > show_document_tabs). Hidden, the graphics area takes the strip's height
  // back; the Window menu and Next Document (Ctrl+Tab) still switch documents, and on Windows so does the taskbar.
  showDocTabs(on, save = true) {
    this.docTabsOff = !on;
    $("#doctabs").classList.toggle("hidden", !on);
    if (on) { this.tabsKey = null; this.renderDocTabs(); }
    if (save) this.api("/api/command", { name: "set_settings", args: { values: { show_document_tabs: !!on } } }).catch(() => {});
  },

  // Windows desktop app: the taskbar shows a preview per document (shell/taskbar.py), in the tabs' order
  taskbarOrderSync(names) {
    const order = JSON.stringify(names);
    if (order === this.taskbarOrder || !this.desk?.taskbar_order) return;
    this.taskbarOrder = order;
    this.desk.taskbar_order(names).then((ok) => { if (!ok) this.taskbarOrder = null; }, () => { this.taskbarOrder = null; });
  },

  docTabFit() {
    const t = this.tabList.querySelector(".dt-tab");
    this.tabList.classList.toggle("narrow", !!t && t.getBoundingClientRect().width < 130);
  },

  // press on a tab: a click switches to it; moving past DRAG_START drags it along the strip
  docTabPress(e, tab) {
    if (e.button !== 0) return;
    const x0 = e.clientX, id = e.pointerId; let dragging = false;
    // (on the window, not the tab: moving the tab in the strip would drop a pointer capture on it)
    const move = (ev) => {
      if (ev.pointerId !== id) return;
      if (!dragging && Math.abs(ev.clientX - x0) < DRAG_START) return;
      if (!dragging) { dragging = true; this.tabDrag = tab.dataset.name; tab.classList.add("dragging"); this.tabList.classList.add("dragging"); }
      // move the tab into the slot under the pointer: past the middle of a neighbour, swap with it
      const prev = tab.previousElementSibling, next = tab.nextElementSibling;
      if (prev) { const r = prev.getBoundingClientRect(); if (ev.clientX < r.left + r.width / 2) prev.before(tab); }
      if (next) { const r = next.getBoundingClientRect(); if (ev.clientX > r.left + r.width / 2) next.after(tab); }
      const L = this.tabList.getBoundingClientRect(); // (near an edge of a scrolled strip: scroll it)
      if (ev.clientX < L.left + 20) this.tabList.scrollLeft -= 8; else if (ev.clientX > L.right - 20) this.tabList.scrollLeft += 8;
    };
    const up = (ev) => {
      if (ev.pointerId !== id) return;
      window.removeEventListener("pointermove", move); window.removeEventListener("pointerup", up); window.removeEventListener("pointercancel", up);
      if (!dragging) { if (ev.type === "pointerup") this.activateDocTab(tab.dataset.name); return; }
      tab.classList.remove("dragging"); this.tabList.classList.remove("dragging");
      this.tabOrder = [...this.tabList.querySelectorAll(".dt-tab")].map((t) => t.dataset.name);
      this.tabDrag = null; this.tabsKey = null; this.taskbarOrderSync(this.tabOrder);
      if (this.tabsStale) { this.tabsStale = false; this.renderDocTabs(); }
    };
    window.addEventListener("pointermove", move); window.addEventListener("pointerup", up); window.addEventListener("pointercancel", up);
  },

  activateDocTab(name) {
    this.homeHide();
    if (name === this.model?.name) return;
    this.switchDocument(name).catch(() => {});
  },

  // arrows move along the tabs, Home / End to the ends, Enter or Space opens one, Delete closes it
  docTabKey(e) {
    const tab = e.target.closest?.(".dt-tab"); if (!tab) return;
    const tabs = [...this.tabList.querySelectorAll(".dt-tab")], i = tabs.indexOf(tab);
    const go = { ArrowLeft: i - 1, ArrowRight: i + 1, Home: 0, End: tabs.length - 1 }[e.key];
    if (go !== undefined) {
      e.preventDefault(); e.stopPropagation();
      const t = tabs[(go + tabs.length) % tabs.length]; tab.tabIndex = -1; t.tabIndex = 0; t.focus();
    } else if (e.key === "Enter" || e.key === " ") { e.preventDefault(); e.stopPropagation(); this.activateDocTab(tab.dataset.name); }
    else if (e.key === "Delete") { e.preventDefault(); e.stopPropagation(); this.closeDocTab(tab.dataset.name); }
  },

  // Close a document; with unsaved changes, ask first: Save (then close), Don't Save, or Cancel
  async closeDocTab(name = this.model?.name) {
    if (!name) return;
    const doc = (this.docs?.documents || []).find((d) => d.name === name);
    const cloud = this.cl?.all?.some((c) => c.document === name); // (a cloud part: the server keeps every change already)
    if (doc?.dirty && !cloud) {
      // (with "Save local parts automatically" on, closing a local part that has a file writes it either way. The
      // server is asked (an agent may have changed it), for a moment only: a long command holds its lock. With no
      // answer the settings this window last saw say, and without those the prompt says both cases.)
      let autosaved = false;
      if (doc.kind === "part" && doc.path && !doc.not_autosaved) {
        const s = await Promise.race([this.api("/api/command", { name: "get_settings", args: {} }).catch(() => null),
          new Promise((r) => setTimeout(() => r(null), 1500))]);
        if (s?.ok) this.userSettings = { ...(this.userSettings || {}), ...s.result.settings };
        autosaved = s?.ok || this.userSettings ? !!this.userSettings.autosave_local : null;
      }
      const answer = await this.askSaveChanges(name, autosaved, doc.kept_by);
      if (answer === "cancel") return;
      if (answer === "save") return this.saveThenClose(doc.open_id);
    }
    if (doc) await this.closeOpen(doc.open_id);
  },

  // Close the document with this open_id (whatever it is called by now). The server says what is shown next; the
  // view is only fitted when that is another document (refreshOnce does).
  async closeOpen(id) {
    try { await this.run("close_document", {}, { quiet: true, document: id }); } catch (err) {
      await this.refresh();
      if (this.docs.documents.some((d) => d.open_id === id)) this.toast(String(err.message || err), "err"); // (else: closed already)
    }
  },

  // autosaved: whether "Save local parts automatically" is on (null: not known); keptBy: the open assemblies that keep
  // the part, which has no file of its own, as it is now
  askSaveChanges(name, autosaved = false, keptBy = null) {
    return new Promise((resolve) => {
      const after = keptBy?.length ? `This part has no file of its own yet. If you don't save it, ${keptBy.map((n) => `<b>${escapeHtml(n)}</b>`).join(", ")} `
        + `${keptBy.length > 1 ? "keep" : "keeps"} it as it is now, and saving the assembly stores it there.` : autosaved ? "Save local parts automatically is on: closing it writes the changes to its file even if you don't save."
        : autosaved === null ? "If you don't save, your changes are lost, unless Save local parts automatically is on: then closing it writes them to its file."
        : "If you don't save, your changes are lost.";
      this.modal("Unsaved changes", `<p>Save the changes to <b>${escapeHtml(name.replace(/ > /g, " › "))}</b> before closing it?</p>
        <p class="pm-msg">${after}</p>`, null, "save");
      const box = $("#modal-box"), foot = box.querySelector(".mb-foot");
      const done = (a) => { $("#modal").classList.add("hidden"); resolve(a); };
      const save = el("button", "btn primary", "Save"); save.onclick = () => done("save");
      const drop = el("button", "btn", "Don't Save"); drop.onclick = () => done("discard");
      const cancel = el("button", "btn", "Cancel"); cancel.onclick = () => done("cancel");
      foot.replaceChildren(save, drop, cancel);
      box.onkeydown = (e) => { e.stopPropagation(); if (e.key === "Escape") done("cancel"); };
      save.focus(); setTimeout(() => save.focus()); // (now: a key pressed at once goes to the box)
    });
  },

  // Save the document (Save As when it has no file yet), then close it once it has no unsaved changes left.
  // Cancelling Save As keeps it open. It is this document that is saved, also when a drawing of another one is open.
  async saveThenClose(id) {
    const doc = () => (this.docs?.documents || []).find((d) => d.open_id === id); // (Save As may rename it after its file)
    if (id !== this.model?.open_id && doc()) await this.run("activate_document", { name: doc().name }).catch(() => {});
    if (!doc()) return;
    await this.save(false, id);
    while (!$("#modal").classList.contains("hidden")) await new Promise((r) => setTimeout(r, 150)); // (the Save As box)
    await this.refresh();
    if (doc() && !doc().dirty) await this.closeOpen(id);
  },
};

export function installDocTabs(App) {
  Object.assign(App.prototype, MIXIN);
}
