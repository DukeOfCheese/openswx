// Home's file browser: one component for every root of the file tree (openswx/files: the Local folders, then the
// Cloud), with Recent and Sync issues beside them. Mixed into the App class by installBrowser(); home.js shows and
// hides the page and draws Recent, collab.js the Cloud's sign-in, account and team parts.
//   * the tree on the left: Recent, each Local root, the Cloud (organisation › project › folders) and Sync issues
//     with its count; a caret opens a node, a click shows it;
//   * on the right: breadcrumbs, New Part / New Assembly (in the Cloud where New Part is) / New Folder / Open,
//     and the folder: name, the sync state of each cloud part, who is in it now, last change;
//   * double click opens; F2 renames, Del deletes (a cloud folder's confirmation names it and how many parts go),
//     Enter opens, Backspace goes up; a context menu has these and Move to… (a folder in the same root, or the same
//     cloud project), Move to Cloud, Copy to This Computer and Show in Explorer/Finder (a copy within one root is
//     not available yet: files_copy goes between roots);
//   * drag and drop within a root (a move) and between roots: a local part or folder onto a cloud project or folder
//     is moved into the Cloud (files_move, with the assembly check: "Copy to Cloud instead" or "Move anyway"); a
//     cloud part or folder onto a local folder is copied to this computer. Either runs as a job, with its
//     progress in the browser;
//   * offline, a cloud folder shows the listing saved on this computer with a banner, and what needs the server is
//     disabled; Sync issues lists what needs you, with Open, Apply again and Dismiss.
// Everything goes through the files_* and collab_issue* commands: the page never talks to the server itself.

import { icon } from "./icons.js";
import { el, escapeHtml } from "./propman.js";

const $ = (s) => document.querySelector(s);
const esc = (s) => escapeHtml(String(s ?? ""));
const REFRESH_MS = 10000; // a cloud folder on screen: listed again this often (who is in each part, new parts)
const KIND_ICON = { folder: "folder", part: "part", assembly: "assembly", file: "drawing" };
const entryIcon = (x) => (x.library ? "library" : KIND_ICON[x.kind] || "part");
const ISSUE_KIND = { refused: "Change refused", held: "Changes held", kept_copy: "Kept copy", move_failed: "Move failed", copy_failed: "Copy failed" };
const MAX_COUNT_LISTS = 400; // a cloud folder's delete confirmation, Move to…: at most this many folders listed
const LIST_AT_ONCE = 4; // those listings: this many at a time
const idOf = (e) => `${e.root}|${e.key || ""}`;
const isCloud = (e) => e?.root === "cloud";
const can = (e, what) => Array.isArray(e?.can) && e.can.includes(what);
const fileManager = () => (/Mac/.test(navigator.userAgent) ? "Finder" : /Windows/.test(navigator.userAgent) ? "Explorer" : "File Manager");
const initials = (name) => (String(name || "?").trim().split(/\s+/).slice(0, 2).map((w) => w[0]).join("") || "?").toUpperCase();

// the sync state's words (collab/syncstate.py) as a short class for the column
function stateOf(sync) {
  if (!sync) return null;
  if (sync.gone) return { words: "Gone from the server", s: "gone" };
  const w = sync.state;
  if (!w) return null;
  const s = w === "Up to date" ? "up" : /^\d+ waiting$/.test(w) ? "waiting" : /^Offline/.test(w) ? "offline"
    : w === "Not on this computer" || w === "Partly on this computer" ? "nothere" : w === "View only" ? "view" : w === "Sync issue" ? "issue" : w === "Out of date" ? "stale" : "other";
  return { words: w, s };
}

function when(t) {
  if (!t) return "";
  const d = new Date(t * 1000), now = new Date();
  if (isNaN(d)) return "";
  const time = d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  if (d.toDateString() === now.toDateString()) return `Today ${time}`;
  if (d.toDateString() === new Date(now - 864e5).toDateString()) return `Yesterday ${time}`;
  return d.toLocaleDateString([], { year: d.getFullYear() === now.getFullYear() ? undefined : "numeric", month: "short", day: "numeric" });
}

function size(n) {
  if (typeof n !== "number") return "";
  return n < 1024 ? `${n} B` : n < 1048576 ? `${Math.round(n / 1024)} KB` : `${(n / 1048576).toFixed(1)} MB`;
}

const MIXIN = {
  // the browser's state: kept while openswx runs, so Home comes back where it was
  fbState() {
    if (!this.fb) {
      this.fb = { view: "@recent", trail: [], expanded: new Set(), kids: new Map(), info: new Map(), parent: new Map(),
        cache: new Map(), roots: [], sel: null, listing: null, issues: [], hint: "", drag: null, job: null, lastCloud: null };
      window.addEventListener("focus", () => { if (this.homeOpen && this.fb.trail.length) this.fbLoad(false); }); // (no disk watcher)
    }
    return this.fb;
  },

  // where homeShow(tab) goes: "recent", "issues", "local" (the documents folder), "cloud" (where it was last)
  fbOpenAt(tab) {
    const fb = this.fbState();
    if (tab === "recent") { fb.view = "@recent"; fb.trail = []; }
    else if (tab === "local") this.fbSetTrail([fb.roots.find((r) => r.root === "local") || { root: "local", key: "", name: "Documents", kind: "folder", can: ["mkdir", "create", "open"] }]);
    else if (tab === "issues") { fb.view = "@issues"; fb.trail = []; }
    else if (tab === "cloud") {
      const root = fb.roots.find(isCloud) || { root: "cloud", key: "", name: "Cloud", kind: "folder", can: [] };
      this.fbSetTrail(fb.lastCloud || [root]);
    }
  },

  fbSetTrail(trail) {
    const fb = this.fbState();
    fb.trail = trail;
    fb.view = idOf(trail[trail.length - 1]);
    for (let i = 0; i < trail.length; i++) {
      fb.info.set(idOf(trail[i]), trail[i]);
      if (i) fb.parent.set(idOf(trail[i]), idOf(trail[i - 1]));
    }
    if (isCloud(trail[0])) fb.lastCloud = trail;
  },

  // ---------------------------------------------------------------- the page
  async fbRender(box) {
    const fb = this.fbState();
    box.innerHTML = `<div class="hm-side">
        <div class="hm-brand"><span class="brand-cube"></span><span class="brand-name">open<b>swx</b></span></div>
        <nav class="fb-tree" role="tree" aria-label="Files"></nav>
        <div class="hm-fill"></div>
        <button class="hm-tab hm-close" title="Close Home (Esc)">${icon("cancel")}<span>Close</span></button>
      </div>
      <section class="hm-panel fb-main">
        <div class="fb-top"><nav class="fb-crumbs" aria-label="Where you are"></nav><span class="hm-fill"></span><div class="fb-bar"></div></div>
        <div class="fb-banner hidden" role="status"></div>
        <div class="fb-progress hidden" role="status"><div><b class="fb-ptitle"></b> <span class="fb-pmsg"></span></div>
          <div class="fb-ptrack"><div class="fb-pbar"></div></div><button class="btn fb-pcancel">Cancel</button></div>
        <div class="fb-body" tabindex="-1"></div>
      </section>`;
    box.querySelector(".hm-close").onclick = () => this.homeHide();
    box.querySelector(".fb-pcancel").onclick = () => { if (fb.job) { this.api("/api/command", { name: "cancel_job", args: { id: fb.job.id } }); fb.job.msg = "cancelling…"; this.fbDrawProgress(); } };
    box.onkeydown = (e) => this.fbKey(e);
    this.fbDrawProgress();
    const r = await this.api("/api/command", { name: "files_roots", args: {} }).catch(() => null);
    fb.roots = r?.ok ? r.result.roots : fb.roots;
    for (const root of fb.roots) fb.info.set(idOf(root), root);
    if (fb.trail.length) { // (a root that went away, a Local folder removed in Preferences: back to Recent)
      const root = fb.roots.find((x) => x.root === fb.trail[0].root);
      if (!root) { fb.view = "@recent"; fb.trail = []; } else fb.trail[0] = root;
    }
    if (!box.isConnected) return;
    this.fbDrawTree();
    this.fbIssueCount();
    await this.fbDrawView();
  },

  // ---------------------------------------------------------------- the tree
  fbDrawTree() {
    const fb = this.fbState(), nav = $("#home .fb-tree");
    if (!nav) return;
    const node = (e, depth) => {
      const id = idOf(e), open = fb.expanded.has(id), kids = fb.kids.get(id);
      const canOpen = !(isCloud(e) && !e.key && e.sync?.signed_in === false);
      fb.info.set(id, fb.info.get(id) || e);
      return `<div class="fb-node${open ? " open" : ""}${fb.view === id ? " active" : ""}" data-id="${esc(id)}" role="treeitem" aria-expanded="${open}">
        <span class="fb-label" style="--d:${depth}">${canOpen ? '<span class="fb-caret" aria-hidden="true"></span>' : '<span class="fb-caret none"></span>'}${icon(isCloud(e) && !e.key ? "cloud" : e.library ? "library" : "folder")}<span class="fb-text">${esc(e.name)}</span></span>
        ${open && kids ? `<div class="fb-kids" role="group">${kids.map((k) => node(k, depth + 1)).join("")}</div>` : ""}</div>`;
    };
    const special = (id, label, ic, extra = "") => `<div class="fb-node${fb.view === id ? " active" : ""}" data-id="${id}" role="treeitem">
      <span class="fb-label" style="--d:0"><span class="fb-caret none"></span>${icon(ic)}<span class="fb-text">${label}</span>${extra}</span></div>`;
    const cloudOn = fb.roots.some(isCloud);
    nav.innerHTML = special("@recent", "Recent", "history") + fb.roots.map((e) => node(e, 0)).join("")
      + (cloudOn ? special("@issues", "Sync issues", "warning", `<span class="fb-count${fb.issues.length ? " some" : ""}">${fb.issues.length}</span>`) : "");
    for (const n of nav.querySelectorAll(".fb-node")) {
      const id = n.dataset.id, label = n.querySelector(":scope > .fb-label");
      label.onclick = (e) => {
        e.stopPropagation();
        if (e.target.closest(".fb-caret:not(.none)")) return this.fbToggle(id);
        this.fbGoNode(id);
      };
      if (!id.startsWith("@")) this.fbDropTarget(label, () => fb.info.get(id));
    }
  },

  async fbToggle(id) {
    const fb = this.fbState();
    if (fb.expanded.has(id)) fb.expanded.delete(id);
    else { fb.expanded.add(id); await this.fbKids(id); }
    this.fbDrawTree();
  },

  // the folders in a node (for the tree), from its listing
  async fbKids(id, fresh = false) {
    const fb = this.fbState();
    if (fb.kids.has(id) && !fresh) return;
    const e = fb.info.get(id);
    if (!e) return;
    const r = await this.api("/api/command", { name: "files_list", args: { root: e.root, key: e.key || null } }).catch(() => null);
    if (!r?.ok) { if (!fb.kids.has(id)) fb.kids.set(id, []); return; }
    const kids = r.result.entries.filter((x) => x.kind === "folder");
    for (const k of kids) { fb.info.set(idOf(k), k); fb.parent.set(idOf(k), id); }
    fb.kids.set(id, kids);
  },

  // the tree opened down to the folder shown (or to `trail`)
  async fbReveal(trail = null) {
    const fb = this.fbState();
    for (const e of trail || fb.trail) { const id = idOf(e); fb.expanded.add(id); await this.fbKids(id); }
    this.fbDrawTree();
  },

  fbGoNode(id) {
    const fb = this.fbState();
    if (id.startsWith("@")) { fb.view = id; fb.trail = []; fb.sel = null; }
    else {
      const trail = [];
      for (let at = id; at; at = fb.parent.get(at)) trail.unshift(fb.info.get(at));
      if (trail.some((x) => !x)) return;
      fb.sel = null;
      this.fbSetTrail(trail);
    }
    this.fbDrawTree();
    this.fbDrawView();
  },

  fbGo(trail) {
    this.fbState().sel = null;
    this.fbSetTrail(trail);
    this.fbDrawTree();
    this.fbDrawView();
  },

  // ---------------------------------------------------------------- the view on the right
  async fbDrawView() {
    const fb = this.fbState(), body = $("#home .fb-body");
    if (!body) return;
    clearInterval(fb.timer);
    this.fbBanner(null);
    this.fbCrumbs();
    this.fbBar(null);
    if (fb.view === "@recent") return this.homeRecentView(body);
    if (fb.view === "@issues") return this.fbIssuesView(body);
    const cur = fb.trail[fb.trail.length - 1];
    if (isCloud(cur) && !cur.key) {
      const st = await this.api("/api/command", { name: "collab_status", args: {} }).catch(() => null);
      if (!body.isConnected) return;
      if (!st?.ok) { body.innerHTML = `<p class="hm-empty">${esc(st?.error || "Could not read the collaboration status.")}</p>`; return; }
      if (st.result.available === false) { body.innerHTML = `<p class="hm-empty">${esc(st.result.message)}</p>`; return; }
      if (!st.result.signed_in) { this.cl.hc = null; fb.kids.clear(); return this.collabHomeSignIn(body, st.result); }
      fb.me = st.result.user || {};
      this.collabHomeCache(`${st.result.server}\n${fb.me.id || fb.me.email || ""}`);
    }
    await this.fbLoad(true);
    if (isCloud(cur) && /^(project|folder):/.test(cur.key || "")) {
      fb.timer = setInterval(() => {
        if (!this.homeOpen || fb.view !== idOf(cur)) { clearInterval(fb.timer); return; }
        this.fbLoad(false);
      }, this.cl.homeRefreshMs || REFRESH_MS); // (tests make it shorter)
    }
  },

  // list the folder shown: what was listed before draws at once, the fresh listing again only when it differs
  async fbLoad(first) {
    const fb = this.fbState(), cur = fb.trail[fb.trail.length - 1];
    if (!cur) return;
    const id = idOf(cur);
    let had = fb.cache.get(id);
    const body = $("#home .fb-body");
    if (first) {
      if (had) this.fbDrawList(had.value);
      else if (body) body.innerHTML = `<p class="hm-empty">Loading…</p>`;
    }
    const r = await this.api("/api/command", { name: "files_list", args: { root: cur.root, key: cur.key || null } }).catch((e) => ({ ok: false, error: String(e) }));
    if (fb.view !== id || !$("#home .fb-body")) return;
    had = fb.cache.get(id); // (another load of it may have been drawn meanwhile)
    if (!r?.ok) {
      if (had) { if (first) this.fbBanner("offline", `Offline: showing what was last loaded (${esc(r?.error || "no answer")})`); return; }
      $("#home .fb-body").innerHTML = `<p class="hm-empty">${esc(r?.error || "Could not list this folder.")}</p><button class="btn fb-retry">Try Again</button>`;
      $("#home .fb-retry").onclick = () => this.fbDrawView();
      return;
    }
    const sig = JSON.stringify(r.result); // (the same again: the rows stay, one being pressed or dragged must not go)
    if (!had || had.sig !== sig) { fb.cache.set(id, { value: r.result, sig }); this.fbDrawList(r.result); }
  },

  fbCrumbs() {
    const fb = this.fbState(), nav = $("#home .fb-crumbs");
    if (!nav) return;
    const items = fb.view === "@recent" ? [["Recent", null]] : fb.view === "@issues" ? [["Sync issues", null]] : fb.trail.map((e, i) => [e.name, i]);
    nav.innerHTML = items.map(([name, i], n) => `${n ? '<span class="fb-sep" aria-hidden="true">›</span>' : ""}<button class="fb-crumb"${n === items.length - 1 ? ' aria-current="page"' : ""} data-i="${i ?? ""}">${esc(name)}</button>`).join("");
    for (const b of nav.querySelectorAll(".fb-crumb")) {
      const i = b.dataset.i;
      if (i === "") continue;
      b.onclick = () => this.fbGo(fb.trail.slice(0, +i + 1));
      this.fbDropTarget(b, () => fb.trail[+i]);
    }
  },

  fbBanner(kind, html = "") {
    const b = $("#home .fb-banner");
    if (!b) return;
    b.className = `fb-banner${kind ? ` ${kind}` : " hidden"}`;
    b.innerHTML = kind ? html : "";
  },

  // the buttons over the folder: what can be made here (cur: the folder shown, null: none)
  fbBar(cur, offline = false) {
    const fb = this.fbState(), bar = $("#home .fb-bar");
    if (!bar) return;
    if (!cur) { bar.innerHTML = ""; return; }
    const cloud = isCloud(cur), kind = cloud ? (cur.key || "").split(":")[0] : "local";
    const need = offline ? ' title="Needs a connection to the server"' : "";
    const off = (ok) => (ok ? "" : " disabled");
    const btn = (act, ic, label, ok, tip = "") => `<button class="btn fb-act" data-act="${act}"${off(ok)}${!ok && need ? need : tip ? ` title="${esc(tip)}"` : ""}>${icon(ic)}<span>${label}</span></button>`;
    const inside = !cloud || kind === "project" || kind === "folder"; // (not in the Cloud's top or an organisation)
    // (offline the entry's `can` is cut down to open: an editor or owner still sees New Assembly, disabled; a role
    // that is anything else, as a listing can say, does not)
    const maker = !cloud || can(cur, "create");
    const showAsm = maker || (offline && ["owner", "editor"].includes(cur.role));
    bar.innerHTML = [
      inside ? btn("part", "part", "New Part", !cloud || can(cur, "create"), cloud ? "A new cloud part here" : "A new, empty part") : "",
      inside && showAsm ? btn("assembly", "assembly", "New Assembly", maker, cloud ? "A new cloud assembly here" : "Put parts together") : "", // (a viewer does not see it)
      inside ? btn("folder", "folder", "New Folder", can(cur, "mkdir") || (!cloud && !fb.listing?.unreadable)) : "",
      kind === "" && cloud ? btn("org", "people", "New Organisation…", !offline) : "",
      kind === "org" ? btn("project", "folder", "New Project…", !offline) : "",
      btn("open", "open", "Open…", true, "A part, assembly, drawing or CAD file on this computer"),
    ].join("");
    const act = {
      part: () => (cloud ? this.fbNewCloudPart(cur) : this.once("new_part", () => this.run("new_part")).then(() => { this.vp.setView("trimetric"); this.vp.zoomFit(); }).catch(() => {})),
      assembly: () => (cloud ? this.fbNewCloudAssembly(cur) : this.newAssembly()), folder: () => this.fbNewFolder(cur), open: () => this.openFile(),
      org: () => this.collabNewOrgDialog(), project: () => this.collabNewProjectDialog({ id: (cur.key || "").slice(4), name: cur.name }),
    };
    for (const b of bar.querySelectorAll(".fb-act")) b.onclick = () => act[b.dataset.act]();
  },

  // ---------------------------------------------------------------- the folder's list
  fbDrawList(res) {
    const fb = this.fbState(), body = $("#home .fb-body");
    if (!body) return;
    const cur = fb.trail[fb.trail.length - 1], cloud = isCloud(cur);
    const here = res.parent ? { ...cur, ...res.parent } : cur;
    if (res.parent) { fb.info.set(idOf(here), here); fb.trail[fb.trail.length - 1] = here; }
    fb.listing = res;
    const offline = !!here.sync?.offline;
    const unavailable = !!here.sync?.unavailable; // (only this organisation's region does not answer)
    this.fbBar(here, offline);
    this.fbBanner(offline ? "offline" : null, offline ? `${unavailable ? "This organisation cannot be reached" : "Offline"}: showing the listing saved on this computer${here.sync.saved_at ? ` (${esc(new Date(here.sync.saved_at * 1000).toLocaleString())})` : ""}; parts kept here open, and changes wait for the connection` : "");
    const list = res.entries || [];
    const kind = cloud ? (cur.key || "").split(":")[0] : "local";
    const head = cloud ? "<th>Name</th><th>Status</th><th>Here now</th><th>Changed</th>" : "<th>Name</th><th>Changed</th><th>Size</th>";
    const people = (x) => (x.online || []).slice(0, 8).map((n) => `<span class="cl-av cl-dot" title="${esc(n)}">${esc(initials(n))}</span>`).join("")
      + ((x.online || []).length > 8 ? `<span class="muted">+${x.online.length - 8}</span>` : "");
    const rowHtml = (x) => {
      const st = x.sync?.unavailable ? { s: "offline", words: "Cannot be reached" } : stateOf(x.sync), docAttr = x.doc_id ? ` data-doc="${esc(x.doc_id)}"` : "";
      const name = `<span class="hm-name">${icon(entryIcon(x))}<span class="fb-name">${esc(x.name)}</span></span>`;
      const cells = cloud
        ? `<td>${name}</td><td class="fb-sync"${st ? ` data-s="${st.s}"` : ""}>${st ? `<span class="fb-state"><span class="fb-dot"></span>${esc(st.words)}</span>` : ""}</td><td><div class="cl-here">${people(x)}</div></td><td class="hm-when">${esc(when(x.modified))}</td>`
        : `<td>${name}</td><td class="hm-when">${esc(when(x.modified))}</td><td class="hm-when">${esc(size(x.size))}</td>`;
      return `<tr class="fb-row hm-file${x.key === fb.sel ? " selected" : ""}" data-key="${esc(x.key)}"${docAttr} tabindex="-1" draggable="${can(x, "move") || (cloud && /^(doc|folder):/.test(x.key)) ? "true" : "false"}">${cells}</tr>`;
    };
    const empty = res.unreadable ? "This folder cannot be read." : unavailable ? "This organisation cannot be reached, so what is in it cannot be listed." : kind === "" ? "Your account is not in any organisation on this server yet. Ask its owner for an invitation (and join below), or start one."
      : kind === "org" ? "No projects in this organisation that you can open yet." : "Nothing here yet.";
    const typed = body.querySelector("#cl-code"); // (a code being typed outlives a new listing)
    const keep = typed?.value ? { value: typed.value, focus: document.activeElement === typed, at: [typed.selectionStart, typed.selectionEnd] } : null;
    body.innerHTML = `${kind === "" && cloud ? this.fbAccountHtml() : ""}
      ${list.length ? `<table class="hm-files fb-list${cloud ? " cloud" : ""}"><thead><tr>${head}</tr></thead><tbody>${list.map(rowHtml).join("")}</tbody></table>` : `<p class="hm-empty fb-empty">${empty}</p>`}
      ${kind === "" && cloud ? `<h2>Join with an invitation</h2><div class="cl-accept"><input id="cl-code" placeholder="Invitation code or link" autocomplete="off" spellcheck="false"><button class="btn" id="cl-join">Join</button></div>` : ""}
      ${cloud && (kind === "org" || kind === "project") ? `<div class="cl-team"></div>` : ""}`;
    const byKey = new Map(list.map((x) => [x.key, x]));
    for (const tr of body.querySelectorAll(".fb-row")) {
      const x = byKey.get(tr.dataset.key);
      tr.onclick = () => this.fbSelect(x.key);
      tr.ondblclick = () => this.fbOpenEntry(x);
      tr.oncontextmenu = (e) => { e.preventDefault(); e.stopPropagation(); this.fbSelect(x.key); this.fbMenu(e, x); };
      tr.ondragstart = (e) => { fb.drag = x; fb.hint = ""; e.dataTransfer.effectAllowed = "copyMove"; e.dataTransfer.setData("text/plain", x.name); };
      tr.ondragend = () => { fb.drag = null; this.fbHint(null); };
      if (x.kind === "folder") this.fbDropTarget(tr, () => x);
    }
    this.fbDropTarget(body, () => here, (e) => !e.target.closest(".fb-row"));
    body.oncontextmenu = (e) => { if (e.target.closest(".fb-row") || e.target.closest(".cl-team, .cl-acct, .cl-accept")) return; e.preventDefault(); this.fbMenu(e, null); };
    if (kind === "" && cloud) this.fbAccountWire(body);
    const code = keep && kind === "" && cloud ? body.querySelector("#cl-code") : null;
    if (code) {
      code.value = keep.value;
      if (keep.focus) { code.focus(); code.setSelectionRange(...keep.at); }
    }
    if (cloud && (kind === "org" || kind === "project")) {
      const org = kind === "org" ? here : fb.trail.find((e) => (e.key || "").startsWith("org:"));
      const proj = kind === "project" ? here : null;
      if (org) this.collabHomeTeam(body.querySelector(".cl-team"), { id: org.key.slice(4), name: org.name, role: org.role },
        proj ? { id: proj.key.slice(8), name: proj.name, role: proj.role } : null, fb.me || {});
    }
    this.fbLive();
  },

  // an open part's state as its client has it now (pushed with the collaboration state), over the listed one
  fbLive() {
    if (!this.homeOpen || !this.cl) return;
    for (const td of document.querySelectorAll("#home .fb-row[data-doc] .fb-sync")) {
      const d = this.cl.byId.get(td.parentElement.dataset.doc);
      if (!d?.sync_state || td.dataset.s === "gone") continue;
      const st = stateOf({ state: d.sync_state });
      if (td.dataset.s === st.s && td.innerText.trim() === st.words) continue;
      td.dataset.s = st.s; td.innerHTML = `<span class="fb-state"><span class="fb-dot"></span>${esc(st.words)}</span>`;
    }
  },

  fbAccountHtml() {
    const u = this.fbState().me || {};
    return `<div class="cl-acct"><span>Signed in as <b>${esc(u.name || u.email || "you")}</b> <span class="muted">${esc(u.email && u.name ? u.email : "")}</span></span>
      <span class="cl-stale hidden"></span><span class="hm-fill"></span><button class="btn" id="cl-hmeth">Sign-in Methods…</button><button class="btn" id="cl-hout">Sign Out</button></div>`;
  },

  fbAccountWire(body) {
    body.querySelector("#cl-hmeth").onclick = () => this.collabMethodsDialog();
    body.querySelector("#cl-hout").onclick = async () => { await this.collabSignOut(); this.fbCloudChanged(true); };
    body.querySelector("#cl-join").onclick = async () => {
      const code = body.querySelector("#cl-code").value.trim();
      if (!code) return this.toast("Paste the invitation code or link", "err");
      const j = await this.collabCmd("collab_accept_invite", { code });
      if (!j) return;
      this.toast(`You joined <b>${esc(j.org?.name)}</b> as ${esc(j.role)}`);
      const box = body.querySelector("#cl-code"); if (box) box.value = ""; // (used)
      this.fbCloudChanged(false);
      this.fbAwaitOrg(j.org?.id); // (not waited for: the page stays usable)
    };
  },

  // an organisation joined in another region is in the server's list about a second later: while the Cloud's top is
  // shown, it is listed again until the organisation is there, for about five seconds
  async fbAwaitOrg(id) {
    for (const wait of [500, 1000, 1500, 2000]) {
      await new Promise((r) => setTimeout(r, wait));
      const fb = this.fbState();
      if (!id || !this.homeOpen || fb.view !== "cloud|") return;
      if (!$("#home .fb-body #cl-code")) continue; // (still loading, or the sign-in form: nothing to draw over)
      await this.fbLoad(false);
      if (fb.listing?.entries?.some((x) => x.key === `org:${id}`)) {
        for (const k of [...fb.kids.keys()]) if (k.startsWith("cloud|")) fb.kids.delete(k);
        return this.fbDrawTree();
      }
    }
  },

  // something in the Cloud changed from this page (signed in or out, an organisation or project made, left): what was
  // kept of it is listed again; toRoot: back to the Cloud's top
  fbCloudChanged(toRoot = false) {
    const fb = this.fbState();
    for (const k of [...fb.cache.keys()]) if (k.startsWith("cloud|")) fb.cache.delete(k);
    for (const k of [...fb.kids.keys()]) if (k.startsWith("cloud|")) fb.kids.delete(k);
    if (toRoot) fb.lastCloud = null;
    if (toRoot && isCloud(fb.trail[0])) fb.trail = fb.trail.slice(0, 1);
    if (this.homeOpen) this.homeRender();
  },

  fbSelect(key) {
    const fb = this.fbState();
    fb.sel = key;
    for (const tr of document.querySelectorAll("#home .fb-row")) tr.classList.toggle("selected", tr.dataset.key === key);
    document.querySelector(`#home .fb-row.selected`)?.focus({ preventScroll: false });
  },

  // the keys' place (after a dialog closed): the selected row, else the list itself
  fbFocus() {
    ($("#home .fb-row.selected") || $("#home .fb-body"))?.focus({ preventScroll: true });
  },

  fbSelected() {
    const fb = this.fbState();
    return (fb.listing?.entries || []).find((x) => x.key === fb.sel) || null;
  },

  fbKey(e) {
    // only on the list itself (a row, or its body): a focused button keeps Enter, and Del never trashes the selected
    // file while focus is on a button or a team list
    const at = document.activeElement;
    if (!at?.closest?.("#home .fb-row") && !at?.classList?.contains("fb-body")) return;
    if (!$("#modal").classList.contains("hidden")) return;
    const fb = this.fbState(), x = this.fbSelected();
    const keys = ["F2", "Delete", "Enter", "Backspace", "ArrowUp", "ArrowDown"];
    if (!keys.includes(e.key) || !fb.trail.length) return;
    e.preventDefault(); e.stopPropagation(); // (the editor behind Home never gets these: Del must not delete a feature)
    const list = fb.listing?.entries || [];
    if (e.key === "ArrowUp" || e.key === "ArrowDown") {
      const i = list.findIndex((y) => y.key === fb.sel), j = Math.max(0, Math.min(list.length - 1, i + (e.key === "ArrowUp" ? -1 : 1)));
      if (list[j]) this.fbSelect(list[j].key);
      return;
    }
    if (e.key === "Backspace") { if (fb.trail.length > 1) this.fbGo(fb.trail.slice(0, -1)); return; }
    if (!x) return;
    if (e.key === "F2" && can(x, "rename")) this.fbRename(x);
    else if (e.key === "Delete" && can(x, "delete")) this.fbDelete(x);
    else if (e.key === "Enter") this.fbOpenEntry(x);
  },

  // ---------------------------------------------------------------- what can be done to an entry
  fbMenu(e, x) {
    const fb = this.fbState(), cur = fb.trail[fb.trail.length - 1];
    const items = [];
    if (x) {
      items.push([KIND_ICON[x.kind] || "open", "Open", () => this.fbOpenEntry(x)]);
      if (can(x, "rename")) items.push(["rename", "Rename (F2)", () => this.fbRename(x)]);
      if (can(x, "move") && (!isCloud(x) || /^(doc|folder):/.test(x.key))) {
        const why = this.fbMoveTop(x) ? null : "Open its project in Home first: Move to… lists that project's folders";
        items.push(["folder", "Move to…", () => this.fbMoveTo(x), why]);
      }
      if (can(x, "delete")) items.push(["trash", "Delete (Del)", () => this.fbDelete(x)]);
      const local = fb.roots.find((r) => r.root === "local"), cloud = fb.roots.find((r) => isCloud(r) && r.sync?.signed_in);
      if (!isCloud(x) && cloud && can(x, "move") && (x.kind === "folder" || /\.osw(prt|asm)$/i.test(x.name))) items.push("-", ["cloud", "Move to Cloud…", () => this.fbPickTarget(x)]);
      if (isCloud(x) && local && /^(doc|folder):/.test(x.key)) items.push("-", ["save", "Copy to This Computer", () => this.fbTransfer(x, local, "copy")]);
      if (x.kind === "folder" && can(x, "mkdir")) items.push(["folder", "New Folder Inside…", () => this.fbNewFolder(x)]);
      if (isCloud(x) && x.doc_id && /^doc:/.test(x.key)) items.push("-", ["assembly", "Used in…", () => this.fbUsedIn(x)]);
      if (isCloud(x) && x.role === "owner" && /^project:/.test(x.key)) {
        items.push("-", x.library ? ["folder", "Make a project", () => this.fbSetLibrary(x, false)] : ["library", "Make a library", () => this.fbSetLibrary(x, true)]);
      }
      if (!isCloud(x)) items.push("-", ["open", `Show in ${fileManager()}`, () => this.fbShowInFolder(x)]);
    } else if (cur) {
      if (can(cur, "mkdir") || !isCloud(cur)) items.push(["folder", "New Folder…", () => this.fbNewFolder(cur)]);
      if (!isCloud(cur)) items.push(["open", `Show in ${fileManager()}`, () => this.fbShowInFolder(cur)]);
      items.push(["rebuild", "Refresh", () => this.fbDrawView()]);
    }
    if (items.length) this.ctxMenu(e, items);
  },

  // Used in…: the assemblies (in projects you can open) that use this cloud part or subassembly
  async fbUsedIn(x) {
    const r = await this.api("/api/command", { name: "collab_used_in", args: { document_id: x.doc_id } }).catch((e) => ({ ok: false, error: String(e) }));
    if (!r.ok) return this.toast(r.error, "err");
    const asms = r.result.assemblies || [];
    const rows = asms.map((a) => {
      const comps = (a.components || []).map((c) => esc(c.component)).join(", ");
      return `<li class="ui-row"><b>${esc(a.name)}</b>${comps ? `<span class="ui-comps">as ${comps}</span>` : ""}</li>`;
    }).join("");
    this.modal(`${x.name} is used in`, asms.length ? `<ul class="ui-list">${rows}</ul>
      <p class="muted">Assemblies in projects you cannot open are not listed.</p>`
      : `<p>No assembly you can open uses <b>${esc(x.name)}</b>.</p><p class="muted">Assemblies in projects you cannot open are not listed.</p>`, null, "assembly");
  },

  // Make a library / Make a project (an owner's project). A library that assemblies elsewhere use is not converted:
  // the server says so, and a copy of it as a project is offered.
  async fbSetLibrary(x, library) {
    const id = (x.key || "").slice("project:".length);
    if (library) { // (it opens the project to the whole organisation: ask first; making it a project again narrows access)
      const yes = await this.fbChoice("Make a library", `<p>Every member of the organisation will be able to view <b>${esc(x.name)}</b>, and once other projects use its parts it can only be copied, not changed back.</p>`,
        [["Make a library", true, true]], "library");
      if (!yes) return;
    }
    const r = await this.api("/api/command", { name: "collab_set_library", args: { project: id, library } }).catch((e) => ({ ok: false, error: String(e) }));
    if (!r.ok) return this.toast(r.error, "err");
    if (r.result?.copy_instead) return this.fbCopyInstead(x, r.result.message);
    this.toast(library ? `<b>${esc(x.name)}</b> is now a library: every member of the organisation can open its parts` : `<b>${esc(x.name)}</b> is now a project: only its members can open it`);
    this.fbCloudChanged(false);
  },

  // the answer to "Make a project" on a used library: it stays a library for its users; a copy becomes the project
  async fbCopyInstead(x, message) {
    const id = (x.key || "").slice("project:".length);
    const name = await this.fbChoice("Make a copy", `<p>${esc(message || `${x.name} is used by assemblies in other projects.`)}</p>
      <p>It stays a library for them. A copy of it can be a project of its own.</p>
      <div class="field"><label>Name of the copy</label><input id="fb-copyname" value="${esc(`${x.name.slice(0, 190)} (copy)`)}" maxlength="200" spellcheck="false"></div>`,
    [["Make a copy", () => { const v = $("#fb-copyname").value.trim(); if (v) return v; this.toast("Give the copy a name", "err"); }, true]], "library");
    if (!name) return;
    const r = await this.api("/api/command", { name: "collab_copy_project", args: { project: id, name } }).catch((e) => ({ ok: false, error: String(e) }));
    if (!r.ok) return this.toast(r.error, "err");
    const n = r.result.pins_to_source || 0, lost = r.result.pins_dropped || 0;
    const notes = [];
    if (n > 0) notes.push(`${n} component${n === 1 ? "" : "s"} still use${n === 1 ? "s" : ""} the library's older states`);
    if (lost > 0) notes.push(`${lost} component${lost === 1 ? "" : "s"} lost ${lost === 1 ? "its" : "their"} part because it is in a project you cannot open`);
    this.toast(`<b>${esc(r.result.name)}</b> is a project now${notes.length ? `: ${notes.join("; ")}` : ""}`, "", { html: true });
    this.fbState().sel = `project:${r.result.id}`;
    this.fbCloudChanged(false);
  },

  async fbShowInFolder(x) {
    const r = await this.api("/api/command", { name: "files_reveal", args: { root: x.root, key: x.key || null } }).catch((err) => ({ ok: false, error: String(err) }));
    if (!r.ok) this.toast(r.error, "err");
  },

  async fbOpenEntry(x) {
    const fb = this.fbState();
    if (x.kind === "folder") return this.fbGo([...fb.trail, x]);
    if (!can(x, "open")) return this.toast(`${esc(x.name)} cannot be opened here`);
    const shown = this.homeShown; // (Home shown again while this opens stays: the user asked for it after the click)
    this.fbOpening = (this.fbOpening || 0) + 1;
    let r;
    try {
      r = await this.commandOrJob("files_open", { root: x.root, key: x.key });
      await this.refresh();
    } finally { this.fbOpening--; }
    if (!r.ok) return this.toast(r.error, "err");
    if (r.result?.warning) this.toast(r.result.warning, "warn");
    if (r.result?.already_open) this.saidOpen(r.result);
    if (x.doc_id) this.refreshCollab();
    if (this.homeShown === shown) this.homeHide();
    this.vp.zoomFit(false);
  },

  fbNameDialog(title, value, okLabel, fn) {
    this.modal(title, `<div class="field"><label>Name</label><input id="fb-name" value="${esc(value)}" maxlength="200" spellcheck="false"></div>`, async () => {
      const v = $("#fb-name").value.trim();
      if (!v) { this.toast("Give it a name", "err"); throw new Error("no name"); }
      const r = await fn(v);
      if (!r.ok) { this.toast(r.error, "err"); throw new Error(r.error); }
    }, okLabel);
    setTimeout(() => { const i = $("#fb-name"); if (!i) return; const dot = i.value.lastIndexOf("."); i.setSelectionRange(0, dot > 0 && title === "Rename" ? dot : i.value.length); });
  },

  fbNewFolder(at) {
    this.fbNameDialog("New Folder", "New Folder", "folder", async (name) => {
      const r = await this.api("/api/command", { name: "files_mkdir", args: { root: at.root, name, parent: at.key || null } });
      if (r.ok) await this.fbChanged([at]);
      return r;
    });
  },

  fbRename(x) {
    this.fbNameDialog("Rename", x.name, "rename", async (name) => {
      const ext = /\.[^.]+$/.exec(x.name)?.[0];
      if (!isCloud(x) && x.kind !== "folder" && ext && !/\.[^.]+$/.test(name)) name += ext; // (a Local file keeps its type)
      const r = await this.api("/api/command", { name: "files_rename", args: { root: x.root, key: x.key, name } });
      if (r.ok) { this.fbState().sel = r.result.key; await this.fbChanged([this.fbParentOf(x)]); }
      return r;
    });
  },

  fbParentOf(x) {
    const fb = this.fbState();
    return fb.info.get(fb.parent.get(idOf(x))) || fb.trail[fb.trail.length - 1];
  },

  async fbDelete(x) {
    let body;
    if (!isCloud(x)) body = `<p>Move <b>${esc(x.name)}</b>${x.kind === "folder" ? " and everything in it" : ""} to the recycle bin (Trash)? It can be put back from there.</p>`;
    else if (x.kind === "folder") {
      const fb = this.fbState();
      if (fb.counting) { this.toast(`Still counting what is in <b>${esc(fb.counting)}</b>…`); return; } // (one count at a time)
      fb.counting = x.name;
      const b = $("#home .fb-banner"), was = b && !b.classList.contains("hidden") ? [b.className.replace(/^fb-banner\s*/, ""), b.innerHTML] : null;
      // (mine: what the counting banner shows now. Once something else has written the banner, that stands: the
      // count no longer writes it, and what was there before is not put back)
      let mine = null;
      const say = (k) => {
        if (mine !== null && (!b?.isConnected || b.innerHTML !== mine)) return;
        this.fbBanner("info", `Counting what is in <b>${esc(x.name)}</b>…${k ? ` ${k} folder${k === 1 ? "" : "s"} looked at` : ""}`);
        mine = b?.innerHTML;
      };
      say(0);
      let n;
      try { n = await this.fbCountParts(x, say); } finally {
        fb.counting = false;
        if (b?.isConnected && !b.classList.contains("hidden") && b.innerHTML === mine) { if (was) this.fbBanner(...was); else this.fbBanner(null); }
      }
      const parts = n.partial ? `at least ${n.parts} part${n.parts === 1 ? "" : "s"}` : `${n.parts} part${n.parts === 1 ? "" : "s"}`;
      body = `<p>Delete the folder <b>${esc(x.name)}</b> and everything in it: <b>${parts}</b>${n.folders ? ` in ${n.folders + 1} folders` : ""}?</p>
        <p class="cl-warn">They are removed for everyone in the project, and cannot be got back from here.</p>`;
    } else body = `<p>Delete <b>${esc(x.name)}</b> from the Cloud?</p><p class="cl-warn">It is removed for everyone in the project, and cannot be got back from here.</p>`;
    this.modal("Delete", body, async () => {
      const r = await this.api("/api/command", { name: "files_delete", args: { root: x.root, key: x.key } });
      if (!r.ok) { this.toast(r.error, "err"); throw new Error(r.error); }
      const fb = this.fbState();
      fb.sel = null; fb.kids.delete(idOf(x)); fb.expanded.delete(idOf(x));
      await this.fbChanged([this.fbParentOf(x)]);
    }, "trash");
  },

  // how many parts a cloud folder holds, folders inside it included (listed LIST_AT_ONCE at a time, at most
  // MAX_COUNT_LISTS); progress(n): n folders looked at so far
  async fbCountParts(x, progress = null) {
    let parts = 0, folders = 0, lists = 0, partial = false;
    const queue = [x];
    while (queue.length) {
      if (lists >= MAX_COUNT_LISTS) { partial = true; break; }
      const batch = queue.splice(0, Math.min(LIST_AT_ONCE, MAX_COUNT_LISTS - lists));
      lists += batch.length;
      const got = await Promise.all(batch.map((f) => this.api("/api/command", { name: "files_list", args: { root: f.root, key: f.key } }).catch(() => null)));
      for (const r of got) {
        if (!r?.ok) { partial = true; continue; }
        for (const e of r.result.entries) { if (e.kind === "folder") { folders++; queue.push(e); } else parts++; }
      }
      progress?.(lists);
    }
    return { parts, folders, partial };
  },

  // New Part in a cloud project or folder: made in the project, then put in the folder
  fbNewCloudPart(at) {
    const proj = this.fbState().trail.find((e) => (e.key || "").startsWith("project:"))?.key || ((at.key || "").startsWith("project:") ? at.key : "");
    const pid = proj.slice(8);
    if (!pid) return this.toast("Open the project first: a cloud part is made in a project", "err");
    this.modal("New Cloud Part", `<div class="field"><label>Name</label><input id="cl-cname" value="Part" maxlength="200"></div>
      <p class="muted">Made in <b>${esc(at.name)}</b> on the server: everyone in the project can open it and edit it with you, whether or not you are online.</p>`, async () => {
      const shown = this.homeShown; // (as in fbOpenEntry)
      const r = await this.run("collab_new_part", { project: pid, name: $("#cl-cname").value.trim() || "Part" });
      if ((at.key || "").startsWith("folder:") && r.result?.document_id) {
        const m = await this.api("/api/command", { name: "files_move", args: { root: "cloud", key: `doc:${r.result.document_id}`, to_root: "cloud", to_key: at.key } });
        if (!m.ok) this.toast(`Made in the project, not in ${esc(at.name)}: ${esc(m.error)}`, "warn", { html: true });
      }
      this.fbChanged([at]);
      if (this.homeShown === shown) this.homeHide();
      this.vp.setView("trimetric"); this.vp.zoomFit(); this.refreshCollab();
    }, "part");
  },

  // a new assembly in the Cloud, in the project or folder shown (the same name field and the same place as New Part)
  fbNewCloudAssembly(at) {
    const proj = this.fbState().trail.find((e) => (e.key || "").startsWith("project:"))?.key || ((at.key || "").startsWith("project:") ? at.key : "");
    const pid = proj.slice(8);
    if (!pid) return this.toast("Open the project first: a cloud assembly is made in a project", "err");
    this.modal("New Cloud Assembly", `<div class="field"><label>Name</label><input id="cl-aname" value="Assem1" maxlength="200"></div>
      <p class="muted">Made in <b>${esc(at.name)}</b> on the server: everyone in the project can open it and edit it with you. Put the project's cloud parts into it with Insert.</p>`, async () => {
      const args = { project: pid, name: $("#cl-aname").value.trim() || "Assem1" };
      if ((at.key || "").startsWith("folder:")) args.folder = at.key.slice(7);
      const shown = this.homeShown; // (as in fbOpenEntry)
      await this.run("collab_new_assembly", args);
      this.fbChanged([at]);
      if (this.homeShown === shown) this.homeHide();
      this.vp.setView("trimetric"); this.vp.zoomFit(); this.refreshCollab();
    }, "assembly");
  },

  // after a change: the folders it touched are listed again (tree and list)
  async fbChanged(places) {
    const fb = this.fbState();
    for (const p of places) {
      if (!p) continue;
      const id = idOf(p);
      fb.cache.delete(id);
      if (fb.kids.has(id)) await this.fbKids(id, true);
    }
    this.fbDrawTree();
    if (fb.trail.length) await this.fbLoad(true);
  },

  // ---------------------------------------------------------------- drag and drop
  // what dropping `x` on the folder `to` does: {label, op ("move", "copy", "in")} or null
  fbDropAction(x, to) {
    if (!x || !to || (to.kind && to.kind !== "folder")) return null;
    if (idOf(x) === idOf(to)) return null;
    const fb = this.fbState();
    if (x.root === to.root) {
      if (!can(x, "move") || fb.parent.get(idOf(x)) === idOf(to)) return null;
      if (isCloud(to) && !/^(project|folder):/.test(to.key || "")) return null;
      return { label: "Move here", op: "move" };
    }
    if (!isCloud(x) && isCloud(to)) {
      if (!/^(project|folder):/.test(to.key || "") || !can(to, "create") || !can(x, "move")) return null;
      if (x.kind !== "folder" && !/\.osw(prt|asm)$/i.test(x.name)) return null; // (only parts and assemblies go into the Cloud, as in the menu)
      return { label: "Move to Cloud", op: "in" };
    }
    if (isCloud(x) && !isCloud(to)) {
      if (!/^(doc|folder):/.test(x.key || "")) return null;
      return { label: "Copy to this computer", op: "copy" };
    }
    return null; // (between two Local folders of different roots: not yet)
  },

  // el accepts drops of the dragged entry into the folder target() (only where ok(event) agrees)
  fbDropTarget(node, target, ok = null) {
    node.addEventListener("dragover", (e) => {
      const fb = this.fbState();
      if (ok && !ok(e)) return;
      const a = this.fbDropAction(fb.drag, target());
      if (!a) return;
      e.preventDefault(); e.stopPropagation();
      e.dataTransfer.dropEffect = a.op === "copy" ? "copy" : "move";
      fb.hint = a.label;
      node.classList.add("fb-drop");
      this.fbHint(a.label, e);
    });
    node.addEventListener("dragleave", () => { node.classList.remove("fb-drop"); });
    node.addEventListener("drop", (e) => {
      const fb = this.fbState(), x = fb.drag, to = target();
      if (ok && !ok(e)) return;
      const a = this.fbDropAction(x, to);
      node.classList.remove("fb-drop");
      this.fbHint(null);
      if (!a) return;
      e.preventDefault(); e.stopPropagation();
      fb.drag = null;
      if (a.op === "move") this.fbMove(x, to);
      else this.fbTransfer(x, to, a.op === "copy" ? "copy" : "move");
    });
  },

  fbHint(label, e = null) {
    let h = $("#fb-hint");
    if (!label) { h?.remove(); return; }
    if (!h) { h = el("div", ""); h.id = "fb-hint"; document.body.append(h); }
    h.textContent = label;
    if (e) { h.style.left = `${e.clientX + 14}px`; h.style.top = `${e.clientY + 14}px`; }
  },

  async fbMove(x, to) {
    const r = await this.api("/api/command", { name: "files_move", args: { root: x.root, key: x.key, to_root: to.root, to_key: to.key || null } });
    if (!r.ok) return this.toast(r.error, "err");
    const fb = this.fbState();
    fb.kids.delete(idOf(x)); fb.expanded.delete(idOf(x));
    await this.fbChanged([this.fbParentOf(x), to]);
  },

  // Move to… from the menu: into another folder of the same root (a cloud part or folder: of its project), as
  // dragging it there does
  // where Move to… looks for folders: the item's root, or a cloud item's project (in the trail: reached from Recent
  // or the Sync issues, it is not known, and the menu item is disabled)
  fbMoveTop(x) {
    const fb = this.fbState();
    return isCloud(x) ? fb.trail.find((e) => (e.key || "").startsWith("project:")) : fb.roots.find((r) => r.root === x.root);
  },

  async fbMoveTo(x) {
    const fb = this.fbState(), top = this.fbMoveTop(x);
    if (!top) return this.toast(`Open the project of ${x.name} in Home first to move it to another folder`, "err"); // (err: escaped)
    const from = fb.parent.get(idOf(x)) || idOf(fb.trail[fb.trail.length - 1]);
    const found = await this.fbFolders(top, x);
    const places = found.filter(([f]) => idOf(f) !== from && this.fbDropAction(x, f));
    if (!places.length) return this.toast(`There is no other folder to move ${esc(x.name)} into`, "err");
    const cut = found.partial ? `<p class="pm-msg">Only the first ${places.length} folders are listed: there are more. To move it deeper, open the folder above the one you want and drag it there.</p>` : "";
    this.modal("Move to", `<div class="field"><label>Move <b>${esc(x.name)}</b> into</label><select id="fb-into">${places.map(([, label], i) => `<option value="${i}">${esc(label)}</option>`).join("")}</select></div>${cut}`, async () => {
      await this.fbMove(x, places[+$("#fb-into").value][0]);
    }, "folder");
  },

  // the folders under `top`, itself first, as [entry, "top › a › b"]: listed LIST_AT_ONCE at a time, at most
  // MAX_COUNT_LISTS (past that, the list has `partial` set); `skip` and what is inside it are left out (a folder
  // never goes into itself)
  async fbFolders(top, skip) {
    const fb = this.fbState(), out = [[top, top.name]], queue = [[top, top.name]];
    let lists = 0;
    while (queue.length && lists < MAX_COUNT_LISTS) {
      const batch = queue.splice(0, Math.min(LIST_AT_ONCE, MAX_COUNT_LISTS - lists));
      lists += batch.length;
      const got = await Promise.all(batch.map(([f]) => this.api("/api/command", { name: "files_list", args: { root: f.root, key: f.key || null } }).catch(() => null)));
      got.forEach((r, i) => {
        if (!r?.ok) return;
        const [f, label] = batch[i];
        for (const e of r.result.entries) {
          if (e.kind !== "folder" || idOf(e) === idOf(skip)) continue;
          fb.info.set(idOf(e), e); fb.parent.set(idOf(e), idOf(f));
          const item = [e, `${label} › ${e.name}`];
          out.push(item); queue.push(item);
        }
      });
    }
    out.partial = queue.length > 0;
    return out;
  },

  // Move to Cloud… from the menu: pick the project or folder (the Cloud tree's projects and the folders opened in it)
  async fbPickTarget(x) {
    const fb = this.fbState();
    const r = await this.api("/api/command", { name: "files_list", args: { root: "cloud", key: null } }).catch(() => null);
    const orgs = r?.ok ? r.result.entries : [];
    const places = [];
    for (const o of orgs) {
      const p = await this.api("/api/command", { name: "files_list", args: { root: "cloud", key: o.key } }).catch(() => null);
      for (const proj of (p?.ok ? p.result.entries : []).filter((e) => !/^libs:/.test(e.key))) {
        fb.info.set(idOf(proj), proj); fb.parent.set(idOf(proj), idOf(o)); fb.info.set(idOf(o), o);
        if (can(proj, "create")) places.push([proj, `${o.name} › ${proj.name}`]);
        for (const f of fb.kids.get(idOf(proj)) || []) if (can(f, "create")) places.push([f, `${o.name} › ${proj.name} › ${f.name}`]);
      }
      // the organisation's libraries (Org › Libraries › Name): the "Libraries" place itself is never a target
      for (const libs of (p?.ok ? p.result.entries : []).filter((e) => e.library && /^libs:/.test(e.key))) {
        const l = await this.api("/api/command", { name: "files_list", args: { root: "cloud", key: libs.key } }).catch(() => null);
        fb.info.set(idOf(libs), libs); fb.parent.set(idOf(libs), idOf(o));
        for (const proj of l?.ok ? l.result.entries : []) {
          fb.info.set(idOf(proj), proj); fb.parent.set(idOf(proj), idOf(libs));
          if (can(proj, "create")) places.push([proj, `${o.name} › Libraries › ${proj.name}`]);
          for (const f of fb.kids.get(idOf(proj)) || []) if (can(f, "create")) places.push([f, `${o.name} › Libraries › ${proj.name} › ${f.name}`]);
        }
      }
    }
    if (!places.length) return this.toast("There is no project here that you can add parts to", "err");
    this.modal("Move to Cloud", `<div class="field"><label>Into</label><select id="fb-into">${places.map(([e, label], i) => `<option value="${i}">${esc(label)}</option>`).join("")}</select></div>
      <p class="muted">Each part or assembly becomes a cloud one there; its file on this computer goes to the recycle bin once the server has it.</p>`, async () => {
      this.fbTransfer(x, places[+$("#fb-into").value][0], "move");
    }, "cloud");
  },

  // between roots: Local → Cloud moves (op "move", with the assembly check) or copies, Cloud → Local copies. Runs as a
  // job with its progress in the browser; what went and what did not is said once it is done.
  async fbTransfer(x, to, op) {
    const name = op === "copy" && isCloud(x) ? "files_copy" : "files_move";
    let args = { root: x.root, key: x.key, to_root: to.root, to_key: to.key || null };
    const title = isCloud(x) ? `Copying ${x.name} to this computer` : `Moving ${x.name} to the Cloud`;
    let r = await this.askingFiles(() => this.fbJob(name, args, title));
    let copied = isCloud(x), jobTitle = title;
    // the command asks before it acts: which assemblies to keep working (confirm_assemblies), then which copy of a
    // file changed since it was copied (changed_files). Each answer goes back with the earlier ones.
    for (let asked = 0; r.ok && r.result?.needs && asked < 4; asked++) {
      if (r.result.needs === "confirm_assemblies") {
        const pick = r.result.moving ? await this.fbAskMove(r.result, to) : await this.fbAskAssemblies(r.result);
        if (!pick) return;
        copied = pick === "copy";
        args = { ...args, confirm_assemblies: pick };
        if (copied) jobTitle = `Copying ${x.name} to the Cloud`;
      } else if (r.result.needs === "changed_files") {
        const picked = await this.fbAskChanged(r.result.changed);
        if (!picked) return;
        args = { ...args, changed_files: picked };
      } else break;
      r = await this.askingFiles(() => this.fbJob(name, args, jobTitle));
    }
    if (!r.ok) { this.toast(r.error, "err"); return; }
    if (r.result?.needs) { this.toast(`${x.name} did not go: the answer to "${r.result.needs}" was still missing after ${4} tries. Nothing was moved.`, "err"); return; }
    const items = r.result.items || [];
    const done = items.filter((i) => i.state === "ok").map((i) => i.name);
    const where = isCloud(x) ? "Copied to this computer" : copied ? "Copied to the Cloud (the local files stay)" : "Moved to the Cloud";
    if (done.length) this.toast(`${where}: ${done.map(esc).join(", ")}`);
    if (r.result.warning) this.toast(r.result.warning, "warn"); // (inserted parts that went without their shape)
    const left = items.filter((i) => i.state !== "ok");
    if (left.length) this.toast(left.map((i) => `${i.name}: ${i.state}${i.reason ? ` (${i.reason})` : ""}`).join("; "), left.some((i) => i.state === "failed") ? "err" : "warn");
    if (!done.length && !left.length) this.toast("Nothing to move: only parts and assemblies go into the Cloud", "warn");
    const fb = this.fbState();
    if (!isCloud(x) && !copied) { fb.kids.delete(idOf(x)); fb.expanded.delete(idOf(x)); }
    await this.fbChanged([this.fbParentOf(x), to]);
    this.fbIssueCount();
  },

  // a dialog with your own buttons: [label, value, primary?] (a value that is a function is called: undefined keeps the
  // dialog open); Cancel is added (null). Resolves with the value.
  fbChoice(title, body, buttons, ic = "assembly") {
    return new Promise((resolve) => {
      this.modal(title, body, null, ic);
      const box = $("#modal-box"), foot = box.querySelector(".mb-foot"), close = foot.querySelector(".btn");
      const done = (v) => { $("#modal").classList.add("hidden"); this.modalRefocus(null); resolve(v); };
      close.textContent = "Cancel"; close.onclick = () => done(null);
      const made = buttons.map(([label, value, primary]) => {
        const b = el("button", primary ? "btn primary" : "btn", label);
        b.onclick = () => { const v = typeof value === "function" ? value() : value; if (v !== undefined) done(v); };
        return b;
      });
      foot.prepend(...made);
      box.onkeydown = (e) => { e.stopPropagation(); if (e.key === "Escape") done(null); };
    });
  },

  // an assembly move, before anything is done: what goes where, what is saved first, what leaves. "move", "copy"
  // (the local files stay) or null.
  fbAskMove(res, to) {
    const rows = (res.moving || []).map((m) => {
      const detail = m.detail || (m.how === "reused" ? "already in the Cloud" : "new");
      const file = String(m.source || ""), path = file && (m.link || !detail.includes(file)) ? `<div class="fb-mpath"><bdi dir="ltr">${esc(file)}</bdi></div>` : "";
      return `<tr><td><span class="fb-mname">${esc(m.name)}</span>${path}</td><td>${esc(m.kind || "")}</td><td>${esc(detail)}${m.leaves ? `<div class="fb-mleaves">${m.link ? "only the link" : "file"} goes to the recycle bin</div>` : ""}</td><td>${m.folder ? `in ${esc(m.folder)}` : ""}</td></tr>`;
    }).join("");
    const unsaved = (res.unsaved || []).length
      ? `<p>Unsaved changes to ${(res.unsaved || []).map((n) => `<b>${esc(String(n).split(/[\\/]/).pop())}</b>`).join(", ")} are saved first.</p>` : "";
    const others = (res.assemblies || []).map((p) => `<li title="${esc(p)}">${esc(String(p).split(/[\\/]/).pop())}</li>`).join("");
    const used = others || res.complete === false ? `${others ? `<p>These assemblies on this computer use files that leave:</p><ul class="fb-asms">${others}</ul>` : ""}
      ${res.complete === false ? `<p class="cl-warn">${esc(res.message || "Not every assembly could be checked: some may use these parts.")}</p>` : ""}
      <p><b>Copy to Cloud instead</b> keeps the local files, so the assemblies keep working. <b>Move anyway</b> sends them to the recycle bin once the server has them; the assemblies then show them as missing.</p>` : "";
    const buttons = others || res.complete === false
      ? [["Copy to Cloud instead", "copy", true], ["Move anyway", "move"]] : [["Move", "move", true]];
    return this.fbChoice("Move to the Cloud", `<p>These go to <b>${esc(to.name)}</b>:</p>
      <table class="fb-moving">${rows}</table>${unsaved}
      <p>The files go to the recycle bin once the server has the whole assembly.</p>${used}`, buttons);
  },

  // files changed since they were copied to the Cloud: for each, use the cloud document or upload the file as a new
  // one. Resolves with {path: "cloud" | "upload"} or null.
  fbAskChanged(changed) {
    const list = Array.isArray(changed) ? changed : [];
    const rows = list.map((c, i) => {
      const asm = c.kind === "assembly", file = String(c.path).split(/[\\/]/).pop();
      return `<div class="fb-changed" data-i="${i}"><p><b>${esc(file)}</b> changed since it was copied to the Cloud as <b>${esc(c.name)}</b>.</p>
        <label class="pm-check"><input type="radio" name="fb-ch-${i}" value="cloud"> ${asm ? "Use the cloud assembly" : "Use the cloud part"}</label>
        <label class="pm-check"><input type="radio" name="fb-ch-${i}" value="upload"> ${asm ? "Upload this file as a new assembly" : "Upload this file as a new part"}</label></div>`;
    }).join("");
    const read = () => {
      const out = {};
      for (let i = 0; i < list.length; i++) {
        const v = document.querySelector(`#modal-box input[name="fb-ch-${i}"]:checked`)?.value;
        if (!v) { this.toast("Choose what to do with each file", "err"); return undefined; }
        out[list[i].path] = v;
      }
      return out;
    };
    return this.fbChoice("Changed since copied", rows, [["Continue", read, true]]);
  },

  // the parts are used by local assemblies: Copy to Cloud instead, Move anyway, or neither (null)
  fbAskAssemblies(res) {
    const names = (res.assemblies || []).map((p) => `<li title="${esc(p)}">${esc(String(p).split(/[\\/]/).pop())}</li>`).join("");
    return new Promise((resolve) => {
      this.modal("Used by Assemblies", `${names ? `<p>These assemblies on this computer use ${res.parts?.length === 1 ? "this part" : "these parts"}:</p><ul class="fb-asms">${names}</ul>` : ""}
        ${res.complete === false ? `<p class="cl-warn">${esc(res.message || "Not every assembly could be checked: some may use these parts.")}</p>` : ""}
        <p><b>Copy to Cloud instead</b> keeps the local files, so the assemblies keep working. <b>Move anyway</b> sends them to the recycle bin once the server has them; the assemblies then show them as missing.</p>`, null, "assembly");
      const box = $("#modal-box"), foot = box.querySelector(".mb-foot"), close = foot.querySelector(".btn");
      const done = (v) => { $("#modal").classList.add("hidden"); this.modalRefocus(null); resolve(v); };
      const copy = el("button", "btn primary", "Copy to Cloud instead"), move = el("button", "btn", "Move anyway");
      copy.onclick = () => done("copy"); move.onclick = () => done("move");
      close.textContent = "Cancel"; close.onclick = () => done(null);
      foot.prepend(copy, move);
      box.onkeydown = (e) => { e.stopPropagation(); if (e.key === "Escape") done(null); };
    });
  },

  // a long files_* command as a job: its progress (and Cancel) shown in the browser
  async fbJob(name, args, title) {
    const fb = this.fbState();
    const st = await this.api("/api/command", { name: "start_job", args: { name, args } }).catch((e) => ({ ok: false, error: String(e) }));
    if (!st.ok) return st;
    fb.job = { id: st.result.id, title, msg: "", frac: 0 };
    this.fbDrawProgress();
    try {
      for (let wait = 100; ; wait = Math.min(400, wait * 2)) {
        await new Promise((r) => setTimeout(r, wait));
        const s = await this.api("/api/command", { name: "job_status", args: { id: fb.job.id } }).catch((e) => ({ ok: false, error: String(e) }));
        if (!s.ok) return s;
        const j = s.result;
        if (j.state === "done") {
          if (j.cancel_too_late) this.toast(`${title}: ${j.message}`, "warn");
          return { ok: true, result: j.result };
        }
        if (j.state !== "running") return { ok: false, error: j.state === "cancelled" ? `${title}: cancelled` : j.error };
        if (fb.job.msg !== "cancelling…") fb.job.msg = j.message || "";
        fb.job.frac = j.progress ?? 0;
        this.fbDrawProgress();
      }
    } finally { fb.job = null; this.fbDrawProgress(); }
  },

  fbDrawProgress() {
    const p = $("#home .fb-progress"), j = this.fbState().job;
    if (!p) return;
    p.classList.toggle("hidden", !j);
    if (!j) return;
    p.querySelector(".fb-ptitle").textContent = j.title;
    p.querySelector(".fb-pmsg").textContent = j.msg;
    p.querySelector(".fb-pbar").style.width = `${Math.round(j.frac * 100)}%`;
  },

  // ---------------------------------------------------------------- Sync issues
  async fbIssueCount() {
    const fb = this.fbState();
    if (!fb.roots.some(isCloud)) return;
    const r = await this.api("/api/command", { name: "collab_issues", args: {} }).catch(() => null);
    if (!r?.ok) return;
    fb.issues = r.result.issues || [];
    const c = $("#home .fb-node[data-id='@issues'] .fb-count");
    if (c) { c.textContent = String(fb.issues.length); c.classList.toggle("some", fb.issues.length > 0); }
    return fb.issues;
  },

  async fbIssuesView(body) {
    body.innerHTML = `<p class="hm-empty">Loading…</p>`;
    const list = await this.fbIssueCount();
    if (!body.isConnected || this.fbState().view !== "@issues") return;
    if (!list) { body.innerHTML = `<p class="hm-empty">The Sync issues list could not be read.</p>`; return; }
    const pick = this.cl?.issue || null;
    if (!list.length) { body.innerHTML = `<p class="hm-empty">Nothing needs you: every change of yours reached the server.</p>`; return; }
    body.innerHTML = `<p class="muted">Changes of yours that did not reach the server as they were, and copies kept of them. Apply again makes a refused edit again on the part as it is now.</p>
      <table class="hm-files fb-issues"><thead><tr><th>Part</th><th>What happened</th><th>When</th><th></th></tr></thead><tbody>${list.map((it) => `
      <tr class="fb-issue${it.id === pick ? " selected" : ""}" data-id="${esc(it.id)}"><td><span class="hm-name">${icon("warning")}${esc(it.part || "")}</span><div class="muted">${esc(ISSUE_KIND[it.copied ? "copy_failed" : it.kind] || it.kind)}</div></td>
        <td class="fb-why">${esc(it.why || "")}${(it.created || []).length ? `<div class="muted">In the Cloud: ${esc(it.created.join(", "))}</div>` : ""}${(it.not_created || []).length ? `<div class="muted">Not sent: ${esc(it.not_created.join(", "))}</div>` : ""}${it.copy ? `<div class="muted" title="${esc(it.copy)}">Kept copy: ${esc(String(it.copy).split(/[\\/]/).pop())}${it.copy_exists === false ? " (gone)" : ""}</div>` : ""}</td>
        <td class="hm-when">${esc(it.when ? when(it.when) : "Now")}</td>
        <td><div class="fb-iacts">${(it.actions || []).includes("open") ? `<button class="btn fb-iopen">Open</button>` : ""}${(it.actions || []).includes("apply") ? `<button class="btn primary fb-iapply">Apply again</button>` : ""}${(it.actions || []).includes("dismiss") ? `<button class="btn fb-idismiss">Dismiss</button>` : ""}</div></td></tr>`).join("")}</tbody></table>`;
    const byId = new Map(list.map((it) => [it.id, it]));
    for (const tr of body.querySelectorAll(".fb-issue")) {
      const it = byId.get(tr.dataset.id);
      tr.onclick = () => { if (this.cl) this.cl.issue = it.id; body.querySelectorAll(".fb-issue").forEach((x) => x.classList.toggle("selected", x === tr)); };
      tr.querySelector(".fb-iopen")?.addEventListener("click", () => this.fbIssueOpen(it));
      tr.querySelector(".fb-iapply")?.addEventListener("click", () => this.fbIssueApply(it));
      tr.querySelector(".fb-idismiss")?.addEventListener("click", () => this.fbIssueDismiss(it));
    }
    body.querySelector(".fb-issue.selected")?.scrollIntoView({ block: "nearest" });
  },

  async fbIssueOpen(it) {
    const shown = this.homeShown; // (as in fbOpenEntry)
    const r = await this.commandOrJob("collab_issue_open", { id: it.id });
    await this.refresh();
    if (!r.ok) return this.toast(r.error, "err");
    this.refreshCollab();
    if (this.homeShown === shown) this.homeHide();
    this.vp.zoomFit(false);
  },

  async fbIssueApply(it) {
    const r = await this.api("/api/command", { name: "collab_issue_apply", args: { id: it.id } }).catch((e) => ({ ok: false, error: String(e) }));
    await this.refresh();
    if (!r.ok) { this.toast(r.error, "err"); return; }
    this.toast(r.result?.changed === false ? `${esc(it.part)} has your edit already` : `Applied again on <b>${esc(it.part)}</b>: it goes to the server as a new change`);
    this.refreshCollab();
    if (this.fbState().view === "@issues") this.fbIssuesView($("#home .fb-body"));
  },

  fbIssueDismiss(it) {
    const held = it.kind === "held";
    this.modal("Dismiss", `<p>${held ? `Give up the changes to <b>${esc(it.part)}</b> that are held on this computer? A copy of them is kept in Sync copies.`
      : `Take this off the list? ${it.copy && it.copy_exists ? "The kept copy stays in Sync copies." : ""}`}</p>
      ${it.copy && it.copy_exists ? `<label class="pm-check"><input type="checkbox" id="fb-delcopy"> Also move the kept copy to the recycle bin</label>` : ""}`, async () => {
      const r = await this.api("/api/command", { name: "collab_issue_dismiss", args: { id: it.id, delete_copy: !!$("#fb-delcopy")?.checked } });
      if (!r.ok) { this.toast(r.error, "err"); throw new Error(r.error); }
      if (this.cl?.issue === it.id) this.cl.issue = null;
      this.refreshCollab();
      if (this.fbState().view === "@issues") this.fbIssuesView($("#home .fb-body"));
    }, "warning");
  },
};

export function installBrowser(App) {
  for (const [k, fn] of Object.entries(MIXIN)) App.prototype[k] = fn;
}
