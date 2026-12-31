// Questions about the files of inserted parts and components, and about what an AI agent wants to do in the Cloud:
// - may what an AI agent wants to take into the Cloud go there, and may a file that was not chosen on this computer go into the Cloud, as the shape of an inserted part or as a component of an
//   assembly (the command returns the question, `needs`, and is made again after the answer; an AI agent's is kept by the server and a notice says so);
// - may an AI agent change who can get at something in the Cloud, or delete something there (asked in the same way);
// - what to do with a drive that answers slowly, asked by the same notice.
// Names of files and drives come from documents somebody else made: text only, always escaped.

import { escapeHtml } from "../propman.js";
import { $ } from "../lib/dom.js";

const NEEDS = "inserted_files";
const name = (text) => `<bdi>${escapeHtml(text)}</bdi>`; // (as in shares.js)
const folder = (path) => String(path || "").replace(/[^\\/]*$/, "");
const names = (list) => list.slice(0, 5).map(name).join(", ") + (list.length > 5 ? ` and ${list.length - 5} more` : "");
// what stands for a component's file that is left out (insertask.py, _both)
const COPY = { other: "Without it, the copy stored in the assembly is used. If you saved this assembly here, that can be an earlier version of your file.", same: "The copy stored in the assembly is the same as this file, so going without it uploads the same.",
  none: "The assembly has no copy of it. Without it, this component has no shape in the Cloud.",
  some: "Without it, each component uses its own copy in the assembly. Those that have none get no shape in the Cloud." };
// what an agent wants to take into the Cloud (insertask.py, going)
const count = (n, more = "") => `${n} ${more}file${n === 1 ? "" : "s"}`;
const goesText = (q) => {
  if (q.goes.kind === "access") return `An AI agent wants to ${escapeHtml(q.goes.title)}: <b>${name(q.goes.name)}</b>.`;
  const g = q.goes, more = g.count - 1;
  const what = g.folder ? `the folder <b>${name(g.name)}</b>${g.count ? ` with ${count(g.count)}` : ""}` : `<b>${name(g.name)}</b>${more > 0 ? ` and ${count(more, "more ")}` : ""}`;
  const project = (q.project ? `the ${g.library ? "library" : "project"} <b>${name(q.project)}</b>${g.org ? ` of <b>${name(g.org)}</b>` : ""}` : g.library ? "a library" : "")
    + (g.library ? ", which every member of the organisation can open," : "");
  return `An AI agent wants to ${g.kind} ${what} to ${g.into ? `the cloud document <b>${name(g.into)}</b>${project ? ` in ${project}` : ""}` : project ? `${project} in the Cloud` : "the Cloud"}${g.server ? ` at <b>${name(g.server)}</b>` : ""}.`;
};
const account = (g) => (g.account ? `<p><bdi>${escapeHtml(g.account)}</bdi></p>` : "");
const fileList = (list) => `<ul class="ask-share">${list.map(([n, path]) => `<li><bdi class="ask-name">${escapeHtml(n)}</bdi>${folder(path) ? `
  <div class="ask-files">in <bdi dir="ltr">${escapeHtml(folder(path))}</bdi></div>` : ""}</li>`).join("")}</ul>`;
const isComponent = (f) => f.kind === "component";
const drives = (list) => (list.length === 1 ? list[0].drive : `${list.length} drives`);

const MIXIN = {
  // Runs a command through `call()`. While its answer is this question the user is asked, and it is made again.
  async askingFiles(call) {
    for (;;) {
      const res = await call();
      if (!res.ok || res.result?.needs !== NEEDS || !res.result.id) return res;
      const q = res.result, choice = await this.askInserted(q);
      const told = await this.answerInserted(q.id, choice || "refuse");
      if (!choice) return { ok: false, cancelled: true, error: "" };
      if (!told.ok) return told;
    }
  },

  answerInserted(id, answer) {
    return this.api("/api/command", { name: "answer_inserted_files", args: { id, answer } });
  },

  // After any question that is open. Resolves with "upload", "without", "refuse" (an agent's), or null.
  askInserted(q, { agent = false, back = null, send = null } = {}) {
    const turn = (this.shareTurn || Promise.resolve()).then(() => {
      if (agent && !this.insAsked.some((r) => r.id === q.id)) return null; // (gone while it waited its turn)
      if (q.goes?.kind === "access") return this.askAccess(q, back, send);
      if (q.goes) return this.askGoing(q, back, send);
      const one = q.files.length === 1, shapes = !q.files.some(isComponent); // (else files of components, which go as they are)
      const inside = q.files.some((f) => !isComponent(f) && f.used.some((u) => !q.parts.includes(u)));
      const into = q.project ? `the project <b>${name(q.project)}</b> in the Cloud` : "the Cloud";
      const intro = shapes ? `${agent ? "An AI agent wants to store" : "This stores"} the shape of ${one ? "this file" : "these files"} in ${into}, for everyone who can open the part.`
        : `${agent ? "An AI agent wants to put" : "This puts"} ${one ? "this file" : "these files"} into ${into}, for everyone who can open the assembly.`;
      const body = `<p>${intro} You have not chosen ${one ? "it" : "them"} ${shapes ? "" : "for this assembly "}on this computer:</p>
        <ul class="ask-share">${q.files.map((f) => `<li><bdi class="ask-name">${escapeHtml(f.name)}</bdi>
          <div class="ask-files">${folder(f.path) ? `in <bdi dir="ltr">${escapeHtml(folder(f.path))}</bdi><br>` : ""}used by ${names(f.used)}${isComponent(f) && q.without ? `<br>${COPY[f.copy] || ""}` : ""}${f.leaves ? "<br>If you upload it, the file on this computer goes to the recycle bin." : ""}</div></li>`).join("")}</ul>
        ${!q.parts.length && q.without ? "" : q.without ? `<p class="muted">Without ${one ? "it" : "them"}, ${names(q.parts)} ${q.parts.length === 1 ? "has" : "have"} no shape in the Cloud until you use Update from File.${inside ? " An inserted file that uses a file listed here stays out as a whole." : ""}</p>`
          : `<p class="muted">The inserted file cannot be stored without ${one ? "it" : "them"}.</p>`}
        <p class="muted">If you upload ${one ? "it" : "them"}, that counts for this ${shapes ? "part" : q.parts.length ? "assembly and its parts" : "assembly"} from now on, also in another project.</p>`;
      return this.askBox({ title: shapes ? "Shapes of files on this computer" : "Files on this computer", body, id: agent ? q.id : null, back, send }, ({ button, answer, leave }) => {
        button(shapes ? (one ? "Upload its shape" : "Upload their shapes") : one ? "Upload it" : "Upload them", () => answer("upload"));
        if (q.without) button(one ? "Go without it" : "Go without them", () => answer("without"));
        if (agent) button("Refuse", () => answer("refuse"));
        button(agent ? "Not now" : "Cancel", leave);
      });
    });
    this.shareTurn = turn.catch(() => null);
    return turn;
  },

  // An agent wants to change who can get at something in the Cloud, or delete something there: all that is sent, and what follows from it (insertask.py, access).
  askAccess(q, back, send) {
    const body = `<p>${goesText(q)}</p>
      <ul class="ask-share">${q.goes.facts.map((f) => `<li><div class="ask-files">${escapeHtml(f.label)}</div><bdi class="ask-name">${escapeHtml(f.text)}</bdi></li>`).join("")}</ul>
      ${account(q.goes)}${q.goes.notes.map((n) => `<p>${escapeHtml(n)}</p>`).join("")}
      <p class="muted">The agent can do this once. It has to ask again for anything else.</p>`;
    return this.askBox({ title: "An AI agent asks", body, id: q.id, back, send }, ({ button, answer, leave }) => {
      button("Allow", () => answer("upload"));
      button("Refuse", () => answer("refuse"));
      button("Not now", leave);
    });
  },

  // An agent wants to take something into the Cloud: what goes, what leaves this computer, and in the same question the files
  // that the user did not choose on this computer.
  askGoing(q, back, send) {
    const g = q.goes, one = q.files.length === 1, plain = g.files.length === 1 && !g.folder && !q.files.length;
    const body = `<p>${goesText(q)} Everyone who can open ${g.into ? "it" : "it there"} then sees what is in ${g.count === 1 && !g.folder ? "it" : "them"}.</p>
      ${account(g)}${g.notes.map((n) => `<p>${escapeHtml(n)}</p>`).join("")}
      ${plain ? (folder(g.files[0].path) ? `<p class="muted">It is in <bdi dir="ltr">${escapeHtml(folder(g.files[0].path))}</bdi></p>` : "")
        : g.files.length ? `<p>What goes:</p>${fileList(g.files.map((f) => [f.name, f.path]))}` : ""}
      ${g.count > g.files.length ? `<p class="muted">and ${g.count - g.files.length} more</p>` : ""}
      ${g.leaving.length ? `<p>${g.leaving.length === 1 ? "This file on this computer goes" : "These files on this computer go"} to the recycle bin:</p>${fileList(g.leaving.map((p) => [String(p).replace(/^.*[\\/]/, ""), p]))}` : ""}
      ${q.files.length ? `<p>You have not chosen ${one ? "this file" : "these files"} on this computer:</p>
        <ul class="ask-share">${q.files.map((f) => `<li><bdi class="ask-name">${escapeHtml(f.name)}</bdi>
          <div class="ask-files">${folder(f.path) ? `in <bdi dir="ltr">${escapeHtml(folder(f.path))}</bdi><br>` : ""}used by ${names(f.used)}${isComponent(f) && q.without ? `<br>${COPY[f.copy] || ""}` : ""}</div></li>`).join("")}</ul>
        ${q.parts.length && q.without ? `<p class="muted">Without ${one ? "it" : "them"}, ${names(q.parts)} ${q.parts.length === 1 ? "has" : "have"} no shape in the Cloud until you use Update from File.</p>` : ""}
        <p class="muted">If you allow ${one ? "it" : "them"}, your choice of ${one ? "this file" : "these files"} counts from now on.</p>` : ""}
      <p class="muted">The agent can do this once. It has to ask again for anything else.</p>`;
    return this.askBox({ title: "An AI agent asks", body, id: q.id, back, send }, ({ button, answer, leave }) => {
      button("Allow", () => answer("upload"));
      if (q.without) button(one ? "Go without it" : "Go without them", () => answer("without"));
      button("Refuse", () => answer("refuse"));
      button("Not now", leave);
    });
  },

  // the full list of what agents wait for, from the event stream or an answer
  insertedRequests(list) {
    this.insAsked = list;
    this.closeAnswered();
    this.drawNetNotice();
  },

  async reviewInserted(r, back) {
    const send = async (answer) => {
      const res = await this.answerInserted(r.id, answer);
      if (!res.ok) {
        const now = await this.api("/api/command", { name: "inserted_file_requests", args: {} });
        if (now.ok) this.insertedRequests(now.result.requests);
        if (this.insAsked.some((x) => x.id === r.id)) return res.error;
        this.toast(res.error, "warn");
        return null;
      }
      this.insertedRequests(res.result.requests);
      this.toast(answer === "refuse" ? "Refused. The agent is told so if it asks again." : "The agent can go on");
      return null;
    };
    await this.askInserted(r, { agent: true, back, send });
  },

  // What the notice says when no network share waits: { kind, text, buttons }, or null.
  insertedNotice() {
    const r = this.insAsked?.[0], slow = this.slowList?.find((d) => !d.check);
    if (r) {
      const more = r.files.length - 1, review = [["Review", (back) => this.reviewInserted(this.insAsked[0], back)]];
      if (r.goes) return { kind: "inserted", text: `${goesText(r)} It needs your answer.`, buttons: review };
      return { kind: "inserted", text: `An AI agent wants to ${r.files.some(isComponent) ? "put" : "store the shape of"} <b>${name(r.files[0].name)}</b>${more ? ` and ${more} more file${more === 1 ? "" : "s"}` : ""} in the Cloud. It needs your answer.`,
        buttons: review };
    }
    if (!slow) return null;
    const choose = (check) => this.answerSlow([slow.drive], check);
    return { kind: `slow ${slow.drive}`, text: `<b>${name(slow.drive)}</b> is slow: looking at the inserted files there took ${Number(slow.seconds).toFixed(1)} s. openswx does this on every change, to see whether they are newer.
      With "Check only on Rebuild" it looks when you rebuild or it needs the file again. Until then a part uses the version read last, also if another part read it. To go back, click the drive in the status bar at the bottom.`,
      buttons: [["Keep checking", () => choose("always")], ["Check only on Rebuild", () => choose("rebuild")]] };
  },

  // the drives that were slow and what the user chose for each, from the event stream or an answer
  slowDrives(list) {
    this.slowList = list;
    const less = list.filter((d) => d.check === "rebuild"), b = $("#sb-slow");
    b.classList.toggle("hidden", !less.length);
    b.textContent = less.length ? `${drives(less)} ${less.length === 1 ? "is" : "are"} checked only on Rebuild` : "";
    b.title = less.length ? `${less.map((d) => d.drive).join("\n")}\nUntil you rebuild, a part uses the version of an inserted file that was read last, also if another part read it. Click to check on every change again.` : "";
    b.onclick = () => this.answerSlow(less.map((d) => d.drive), "always");
    this.drawNetNotice();
  },

  async answerSlow(which, check) {
    for (const drive of which) {
      const r = await this.api("/api/command", { name: "answer_slow_drive", args: { drive, check } });
      if (!r.ok) return this.toast(r.error, "err");
      this.slowDrives(r.result.drives);
    }
    const what = which.length === 1 ? `<b>${name(which[0])}</b>` : `${which.length} drives`;
    this.toast(check === "rebuild" ? `Inserted files on ${what} are checked only on Rebuild. Click the drive in the status bar to go back.`
      : `Inserted files on ${what} are checked on every change`);
  },
};

export function installInserted(App) {
  Object.assign(App.prototype, MIXIN);
}
