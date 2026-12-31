// The question whether a file may load the files it names on network shares. Looking at one makes Windows contact that
// server and sign in, so openswx opens nothing until the user has said what to do with each share. Two ways lead here:
// - the user's own open: the command returns the question (`needs`), and is made again with the answers;
// - an AI agent's, for a file that names such files or for a path it names itself (`paths`): the server keeps it as a request, a notice says so, and Review opens the question.
// Every name here comes from a file somebody else made: text only, always escaped.

import { icon } from "../icons.js";
import { el, escapeHtml } from "../propman.js";
import { $ } from "../lib/dom.js";
import { dragDialog } from "./ui.js";

const NEEDS = "network_shares";
const QUIET = 600; // ms after a question or a notice appears in which a click or a key does not count: it was meant for what was there before
// the commands that take the answers themselves; after any other, open_part opens the file its question names
const TAKE_ANSWERS = new Set(["open_part", "files_open", "insert_component", "replace_component", "open_component", "recover_document"]);
const CHOICES = [["skip", "Open without them"], ["once", "Load once"], ["always", "Always allow"]];

// for a path an agent names itself: there is nothing to open without it
const PATH_CHOICES = [["once", "Allow for now"], ["always", "Always allow"]];

const baseName = (path) => String(path || "").split(/[\\/]/).pop();
const name = (text) => `<bdi>${escapeHtml(text)}</bdi>`; // (a name's own writing direction does not reorder the words around it)
const files = (n) => `${n} file${n === 1 ? "" : "s"}`;

const shareHtml = (s) => {
  const some = (s.examples || []).map(name).join(", ");
  return `<bdi class="ask-name" dir="ltr">${escapeHtml(s.share)}</bdi>
    <div class="ask-files">${files(s.files)}${some ? `${s.files > s.examples.length ? ", for example " : ": "}${some}` : ""}</div>`;
};

const MIXIN = {
  // Runs an opening command through `call(name, args)`. While its answer is a question about network shares the user is
  // asked, and it is made again with every answer so far. Closing the question ends it: nothing opened, nothing to say.
  async askingShares(command, args, call, title = null) {
    let res = await call(command, args);
    if (!res.ok || res.result?.needs !== NEEDS) return res;
    const first = res.result, answers = { ...args.network_shares };
    const checkedOut = command === "pdm_check_out" ? { name: first.name, path: first.path, version: first.version } : null;
    for (let again = !!args.network_shares; res.ok && res.result?.needs === NEEDS; again = true) {
      const got = await this.askShares({ file: title || baseName(first.path), shares: res.result.shares, again });
      if (!got) {
        if (!checkedOut) return { ok: false, cancelled: true, error: "" };
        this.toast(`${escapeHtml(first.name)} is checked out, but not open`);
        return { ok: true, result: checkedOut };
      }
      Object.assign(answers, got);
      res = TAKE_ANSWERS.has(command) ? await call(command, { ...args, network_shares: answers })
        : await call("open_part", { path: first.path, include_volume: false, network_shares: answers });
    }
    return res.ok && checkedOut ? { ...res, result: { ...res.result, ...checkedOut } } : res;
  },

  // One question at a time: the next waits until this one is closed. Resolves with {share: answer}, or null.
  askShares(q) {
    const turn = (this.shareTurn || Promise.resolve()).then(() => this.sharesDialog(q));
    this.shareTurn = turn.catch(() => null);
    return turn;
  },

  // The question itself, in its own layer: a dialog, a panel or a sketch that is open stays as it is underneath.
  // `request`: the agent's (or the start's) request it is about. `send(answers, refuse)`: gives the answer to the
  // server; it resolves with the words for what went wrong, and the question then stays.
  sharesDialog({ file, shares, again = false, request = null, back = null, send = null }) {
    if (request && !this.netAsked.some((r) => r.id === request.id)) return Promise.resolve(null); // (gone while it waited its turn)
    const one = shares.length === 1, agent = request?.asked_by === "agent";
    const where = one ? "a network share" : "network shares", allowed = "you have not allowed yet";
    const paths = request?.paths, choices = paths ? PATH_CHOICES : CHOICES, title = paths ? "An AI agent wants to use a network share" : "Files on a network share";
    const why = paths ? `An AI agent wants to use ${paths.length === 1 ? "this path" : "these paths"} on ${where} ${allowed}:` : agent ? `An AI agent asked to open <b>${name(file)}</b>. It uses files on ${where} ${allowed}.`
      : again ? `<b>${name(file)}</b> also needs files on ${one ? "another network share" : "more network shares"} ${allowed}.`
        : `<b>${name(file)}</b> uses files on ${where} ${allowed}.`;
    const body = `<p>${why}</p>${paths ? paths.map((p) => `<p class="ask-path"><b>${escapeHtml(p.access[0].toUpperCase() + p.access.slice(1))}</b> ${name(p.path)}</p>`).join("")
        : request ? `<p class="muted ask-path">${name(request.path)}</p>` : ""}
        ${shares.map((s, i) => (one ? `<div class="ask-share">${shareHtml(s)}</div>`
          : `<fieldset class="ask-share" data-i="${i}"><legend>${shareHtml(s)}</legend><div class="ask-choices">${choices.map(([v, label]) =>
            `<label class="pm-check"><input type="radio" name="ask-${i}" value="${v}"> ${label}</label>`).join("")}</div>
            <div class="ask-err" role="alert"></div></fieldset>`)).join("")}
        <p>${paths ? "To do so" : "To load them"}, Windows contacts ${one ? "that server" : "those servers"} and may send your sign-in details, so only allow servers you know.</p>
        <p class="muted">${paths ? "Allow for now is for what is listed here, until openswx closes. Always allow is for every file on the share from now on, to read and to write."
          : "Load once is for this file only. Always allow is for every file from now on. Without them, parts can be missing or out of date."}</p>`;
    return this.askBox({ title, body, id: request?.id, back, send }, ({ box, button, answer, leave }) => {
      if (one) for (const [v, label] of choices) button(label, () => answer({ [shares[0].share]: v }));
      else {
        button("OK", () => {
          const answers = {}; let missing = null;
          for (const set of box.querySelectorAll("fieldset")) {
            const v = set.querySelector("input:checked")?.value;
            set.querySelector(".ask-err").textContent = v ? "" : "Choose what to do with this share.";
            if (v) answers[shares[+set.dataset.i].share] = v; else missing ||= set;
          }
          if (missing) missing.querySelector("input").focus(); else answer(answers);
        }, "btn primary");
        box.onchange = (e) => { e.target.closest("fieldset").querySelector(".ask-err").textContent = ""; };
      }
      if (agent) button("Refuse", () => answer({}, true));
      button(agent ? "Not now" : "Cancel", leave);
    });
  },

  // The frame of a question: `body` is its HTML, `buttons({ box, button, answer, leave })` adds what can be chosen.
  // Resolves with the answer, or null when it was closed. `id`: the request it is about.
  askBox({ title, body, id = null, back = null, send = null }, buttons) {
    return new Promise((resolve) => {
      const layer = $("#ask"), box = $("#ask-box");
      const from = back || document.activeElement, ready = performance.now() + QUIET;
      let pressed = 0, busy = false;
      box.onchange = null;
      box.innerHTML = `<div class="mb-title">${icon("warning")}<span id="ask-title">${title}</span></div>
        <div class="mb-body" id="ask-body">${body}<div class="ask-err ask-failed" role="alert"></div></div>
        <div class="mb-foot"></div>`;
      const foot = box.querySelector(".mb-foot"), failed = box.querySelector(".ask-failed");
      const under = [...document.body.children].filter((x) => x !== layer && x.id !== "toasts" && !x.inert);
      const close = (result) => {
        window.removeEventListener("keydown", keys, true);
        layer.classList.add("hidden"); box.innerHTML = "";
        for (const x of under) x.inert = false;
        this.netOpen = null;
        this.drawNetNotice();
        if (from?.isConnected && from !== document.body && from.getClientRects().length) from.focus();
        else if (this.homeOpen) this.fbFocus?.();
        resolve(result);
      };
      const answer = async (answers, refuse = false) => {
        if (!send) return close(answers);
        busy = true; failed.textContent = "";
        if (this.netOpen) this.netOpen.sent = true;
        const wrong = await send(answers, refuse);
        busy = false;
        if (!wrong) return close(answers);
        if (this.netOpen) this.netOpen.sent = false;
        failed.textContent = wrong;
      };
      const leave = () => close(null);
      const button = (label, does, cls = "btn") => {
        const b = el("button", cls, label);
        b.onclick = (e) => { if (!busy && performance.now() >= ready && (e.detail === 0 || pressed >= ready)) does(); };
        foot.append(b);
      };
      buttons({ box, button, answer, leave });
      // Keys: Escape closes; what is typed outside the dialog, and the program's shortcuts, go nowhere meanwhile
      const keys = (e) => {
        const inside = box.contains(e.target), shortcut = e.ctrlKey || e.metaKey || e.altKey;
        if (e.key === "Tab" && !shortcut) { // (round and round in the dialog, never on to the page or the browser)
          // what scrolls is a stop too, in every browser, so that the arrow keys can move it (not where its own inputs are)
          for (const x of box.querySelectorAll(".mb-body, .ask-share")) {
            if (x.scrollHeight <= x.clientHeight || getComputedStyle(x).overflowY === "visible") x.removeAttribute("tabindex");
            else x.tabIndex = x.querySelector("input") ? -1 : 0;
          }
          const all = [...box.querySelectorAll("button, input, select, textarea, a[href], summary, [tabindex='0']")].filter((x) => !x.disabled && x.getClientRects().length);
          const first = all[0], last = all[all.length - 1], at = document.activeElement;
          if (!inside || (e.shiftKey ? at === box || at === first || (at.type === "radio" && at.name === first.name) : at === last)) { e.preventDefault(); (e.shiftKey ? last : first)?.focus(); }
          e.stopPropagation();
          return;
        }
        if (e.key === "Escape") { if (!busy && !e.repeat && performance.now() >= ready) leave(); }
        else if (inside && !shortcut) return;
        else if (e.key === "Tab" || (inside && (e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "c")) return; // (into the dialog; copy)
        e.preventDefault(); e.stopPropagation();
      };
      window.addEventListener("keydown", keys, true);
      box.onkeydown = (e) => e.stopPropagation();
      box.onpointerdown = () => { pressed = performance.now(); };
      for (const x of under) x.inert = true;
      layer.classList.remove("hidden");
      dragDialog(box, box.querySelector(".mb-title"), title);
      box.focus(); // (the dialog, no button: Enter does nothing until one is chosen)
      this.netOpen = { id, close: leave, sent: false };
      this.drawNetNotice();
    });
  },

  // ---------------------------------------------------------------- requests kept by the server
  // The full list, from the event stream or an answer. One that is gone was answered on another page, or its file has
  // changed: its question closes.
  networkRequests(list) {
    const start = this.netAsked ? null : list.find((r) => r.asked_by === "user"); // (the page has just loaded)
    this.netAsked = list;
    this.closeAnswered();
    this.drawNetNotice();
    if (start) this.reviewRequest(start); // (the file openswx was started with: the user is waiting for it)
  },

  // the question that is open is about a request that is gone: it closes
  closeAnswered() {
    const open = this.netOpen;
    if (!open?.id || open.sent || [...(this.netAsked || []), ...(this.insAsked || [])].some((r) => r.id === open.id)) return;
    open.close();
    this.toast("That question is closed: it was answered in another window, or the file has changed.");
  },

  async loadNetRequests() {
    const r = await this.api("/api/command", { name: "network_share_requests", args: {} });
    if (r.ok) this.networkRequests(r.result.requests);
  },

  // The notice stays until every request is answered; it takes no focus, and a click made as it appears goes to what
  // is under it. One at a time: network shares, then inserted files, then slow drives (inserted.js).
  drawNetNotice() {
    const list = this.netAsked || [], first = list[0];
    const other = first ? null : this.insertedNotice();
    const text = other ? other.text : !first ? "" : list.length > 1 && list.some((r) => r.paths) ? `${list.length} questions about network shares wait for your answer. The first is about <b>${name(first.file)}</b>.`
      : first.paths ? `An AI agent wants to ${escapeHtml(first.paths.every((p) => p.access === first.access) ? first.access : "read and write")} <b>${name(first.file)}</b> on a network share. It needs your answer.`
      : list.length > 1 ? `${files(list.length)} cannot be opened until you answer a question about network shares. The first is <b>${name(first.file)}</b>.`
      : first.asked_by === "agent" ? `An AI agent asked to open <b>${name(first.file)}</b>, which uses files on a network share. It needs your answer.`
        : `<b>${name(first.file)}</b> is not open yet: it uses files on a network share.`;
    const old = $("#net-notice"), shown = text && !this.netOpen ? text : "";
    if (old && old.dataset.text === shown) return;
    if (!shown) return old?.remove();
    const kind = other?.kind || "shares";
    if (old && old.dataset.kind !== kind) old.remove(); // (another question, with other buttons: a click meant for the first does not count)
    const t = old?.isConnected ? old : el("div", "toast agent quiet");
    t.dataset.text = shown;
    if (!t.isConnected) {
      t.id = "net-notice"; t.dataset.kind = kind; t.setAttribute("role", "status");
      t.append(el("div"));
      let back = null;
      t.addEventListener("focusin", (e) => { if (!t.contains(e.relatedTarget)) back = e.relatedTarget; }); // (where the user was: the focus returns there)
      for (const [label, does] of other?.buttons || [["Review", (from) => this.reviewRequest(this.netAsked[0], from)]]) {
        const b = el("button", "btn", label);
        b.onclick = () => does(back);
        t.append(b);
      }
      setTimeout(() => t.classList.remove("quiet"), QUIET);
      document.body.append(t); // (not among the toasts: they come and go, and it would move)
    }
    t.firstChild.innerHTML = shown;
  },

  async reviewRequest(r, back = null) {
    const agent = r.asked_by === "agent", tell = (args) => this.api("/api/command", { name: "answer_network_share_request", args: { id: r.id, ...args } });
    const send = async (answers, refuse) => {
      const res = await tell(refuse ? { refuse: true } : { network_shares: answers });
      if (!res.ok) {
        await this.loadNetRequests();
        if (this.netAsked.some((x) => x.id === r.id)) return res.error;
        this.toast(res.error, "warn");
        return null;
      }
      this.networkRequests(res.result.requests);
      this.toast(refuse ? `Refused: the agent cannot ${r.paths ? "use" : "open"} <b>${name(r.file)}</b>` : `The agent can go on with <b>${name(r.file)}</b>`);
      return null;
    };
    const got = await this.askShares({ file: r.file, shares: r.shares, request: r, back, send: agent ? send : null });
    if (agent || !this.netAsked.some((x) => x.id === r.id)) return;
    // the file openswx was started with: this page opens it with the answer, or drops the question
    this.networkRequests(this.netAsked.filter((x) => x.id !== r.id));
    if (got) await this.openPath(r.path, got); else await tell({ refuse: true });
    await this.loadNetRequests();
  },
};

export function installShares(App) {
  Object.assign(App.prototype, MIXIN);
}
