"""Application-level commands (same registry as session.py, which re-exports them): document recovery."""
from __future__ import annotations

import contextlib
import json
from pathlib import Path

from openswx.system import recovery, shareask, shares
from openswx.core import integrals, sources
from openswx.core.document import DocumentError, PartDocument, sizes_judged_later
from openswx import session as _S
from openswx.session import APP, command

__all__ = ["list_recovered", "recover_document", "discard_recovered", "save_diagnostic_report", "batch", "start_job", "job_status", "cancel_job", "import_sw_configurations", "agent_connection_info"]


@command(mutates=False, category="document")
def list_recovered() -> dict:
    """Document Recovery: documents with unsaved changes left by an openswx session that crashed or was killed
    (autosaved copies). Each has an id for recover_document / discard_recovered."""
    return {"recovered": [{k: e[k] for k in ("id", "name", "kind", "path", "saved")} for e in recovery.recovered()]}


def _mine(name: str, entries: list[dict]) -> None:
    """Refuse an agent with a workspace the autosaved copies of documents that are not in it."""
    for e in entries:
        if not e["path"] or not _S.in_reach(e["path"]):
            _S.only_the_user(name, f"{e['name']} is not a document of the agent workspace")


@command(category="document")
def recover_document(id: str, network_shares: dict | None = None) -> dict:
    """Open a recovered document (id from list_recovered). It opens with unsaved changes under its old name and
    file path, so Save writes it back to where it belongs; the autosaved copy is then removed. An assembly shows its
    parts as they were autosaved; changes their files do not have go into a new file beside it when it is saved, which
    that save names. When the document's file is open in another tab, `path` is null and Save asks for one. `warning`
    says so, and names the parts whose file is on a network share, which is not looked at, and the Insert Part features
    whose file was not read. A part with an Insert Part feature whose file is on a share the user has not allowed is not
    opened: see open_part, also for network_shares. An agent with a workspace can recover only documents whose file is in it."""
    entry = next((e for e in recovery.recovered() if e["id"] == id), None)
    if entry is None:
        raise DocumentError(f"no recovered document {id!r}; see list_recovered")
    _mine("recover_document", [entry])
    from openswx.commands.document import _not_inserted, _shown_again
    data = json.loads(Path(entry["file"]).read_text(encoding="utf-8"))
    file = Path(entry["file"])
    with shareask.opening(network_shares) as ask:
        waiting = ask.about(file, look=lambda scan: scan.document(data, file.parent, components=False), title=entry["name"])
        if waiting is not None:
            return waiting
        name, n = entry["name"], 1
        while name in APP.documents:
            n += 1
            name = f"{entry['name']} (recovered {n})" if n > 2 else f"{entry['name']} (recovered)"
        if entry["kind"] == "assembly":
            from openswx.core.assembly import AssemblyDocument
            doc = AssemblyDocument(name)
            doc.live_docs = APP.documents
        else:
            doc = PartDocument(name)
        data["name"] = name
        shares.note_parts(data)
        taken = sources.owner(APP.documents, entry["path"]) if entry["path"] else None
        doc.path = None if taken is not None else entry["path"]  # (two documents never have the same file)
        doc.load_dict(data)
        doc.dirty = True
        doc.changed_by_agent = entry.get("changed_by_agent", False)  # (then it goes on waiting for the user's Save)
        doc._undo.clear()
        if entry["kind"] == "assembly":
            doc.note_unsaved(entry.get("unsaved", ()))
        model = doc.summary()
        APP.documents[name] = doc
        APP.active = name
        if entry["kind"] != "assembly":
            sources.recovered(doc)
        _shown_again()
        recovery.discard(id)
        out = {"recovered": name, "path": doc.path, "model": model,
               **(_not_inserted(doc) if entry["kind"] != "assembly" else {})}
        from openswx.core.assembly import parts_said
        wrong = parts_said([(c["name"], c["part_warning"]) for c in model.get("components", ()) if "part_warning" in c])
        if taken is not None:
            out["warning"] = (f"{entry['path']} is open as {APP.name_of(taken)}, so the recovered {name} has no file: saving it "
                              f"asks for a new one.")
        away = [c.name for c in getattr(doc, "components", ()) if isinstance(c.file, str) and shares.share_of(c.file)]
        if away:
            more = f" and {len(away) - 5} more" if len(away) > 5 else ""
            out["warning"] = (f"{out['warning']} " if "warning" in out else "") + (f"{', '.join(away[:5])}{more}: shown as autosaved, not read from the network share."
                              + (f" To see the files as they are there, close this assembly first and then open its own "
                                 f"file, {entry['path']}" if entry["path"] else ""))
        if wrong:  # (unsaved work is taken as it is: refusing would leave no way to it)
            out["warning"] = " ".join(filter(None, [out.get("warning"), f"{wrong}."]))
        return out


@command(category="document")
def discard_recovered(id: str | None = None) -> dict:
    """Delete a recovered document's autosaved copy (id from list_recovered), or all of them when no id is given.
    An agent with a workspace can do that only for documents whose file is in it."""
    _mine("discard_recovered", [e for e in recovery.recovered() if id is None or e["id"] == id])
    return {"discarded": recovery.discard(id)}


@command(mutates=False, category="document")
def save_diagnostic_report(path: str, include_documents: bool = False) -> dict:
    """Help > Save Diagnostic Report: a .zip with the application log (commands, timings, error tracebacks),
    the program and library versions and the recent command history - what a bug report needs. The open
    documents are added only with include_documents=True (they are your design data)."""
    from openswx.system import applog
    extra = {"versions.json": json.dumps(applog.versions(), indent=1),
             "activity.json": json.dumps(APP.log[-200:], indent=1, default=str),
             "documents.json": json.dumps([{"name": n, "kind": getattr(d, "kind", "part"), "dirty": d.dirty,
                                            "features": len(getattr(d, "features", []))} for n, d in APP.documents.items()], indent=1)}
    if include_documents:
        for n, d in APP.documents.items():
            ext = "oswasm" if getattr(d, "kind", "part") == "assembly" else "oswprt"
            extra[f"documents/{n}.{ext}"] = json.dumps(d.to_dict(), indent=1)
    return {"saved": applog.write_report(path, extra), "contents": sorted(extra)}


@command(category="edit")
def batch(commands: list[dict], atomic: bool = True) -> dict:
    """Run several commands in one call: `commands` is a list of {"name": ..., "args": {...}}. With atomic
    (default) the first failure puts every open document back as it was before the batch and reports which
    command failed; on success the whole batch is one Undo step. Returns each command's result in order.
    Much faster for an agent than one round trip per sketch entity."""
    from openswx import session as S
    if not commands:
        raise DocumentError("batch needs at least one command")
    for i, c in enumerate(commands):
        if not isinstance(c, dict) or c.get("name") not in S.COMMANDS:
            raise DocumentError(f"command {i + 1}: unknown command {c.get('name') if isinstance(c, dict) else c!r}")
        if c["name"] in ("batch", "undo", "redo"):
            raise DocumentError(f"command {i + 1}: {c['name']} cannot be used inside a batch")
        why = S.not_for_agents(c["name"], c.get("args"))
        if why is not None:
            raise DocumentError(f"command {i + 1}: {why}")
    before = {n: (d, d.snapshot(), list(d._undo), list(d._redo), d.dirty, getattr(d, "path", None),
                  getattr(d, "drawing_path", None), d.__dict__.get("stands_for"), getattr(d, "follows_files", None)) for n, d in APP.documents.items()}
    sources_back = sources.keep()
    active = APP.active
    results = []
    states = {id(d): (d, d.state) for d in APP.documents.values() if hasattr(d, "size_fault_since")}
    later = sizes_judged_later if atomic else contextlib.nullcontext  # (linked values: judged together, at the end)
    try:
        for i, c in enumerate(commands):
            refusal = S.view_only_refusal(c["name"])  # (each command as if called alone: view-only mode's gate)
            if refusal is not None:
                raise DocumentError(f"command {i + 1} ({c['name']}) failed: {refusal}"
                                    + ("; nothing was changed" if atomic else f"; the {i} before it were kept"))
            try:
                args = c.get("args") or {}
                args = dict(args) if isinstance(args, dict) else args  # (not a dict: the call says so, below)
                if isinstance(args, dict) and S.by_agent():  # (an agent's workspace and file names)
                    waiting = S.check_agent_files(c["name"], args)
                    if waiting is not None:  # (asked about before the batch began, unless something changed since)
                        raise S.CommandError(waiting["message"])
                S._TL.in_batch = True
                try:
                    with later():
                        results.append(S.COMMANDS[c["name"]]["fn"](**args))
                finally:
                    S._TL.in_batch = False
            except (S.CommandError, TypeError) as exc:
                raise DocumentError(f"command {i + 1} ({c['name']}) failed: {exc}"
                                    + ("; nothing was changed" if atomic else f"; the {i} before it were kept")) from exc
            for d in APP.documents.values():  # (one opened or made by this command: as it came)
                if hasattr(d, "size_fault_since"):
                    states.setdefault(id(d), (d, d.state))
        for d, was in states.values() if atomic else ():
            if APP.name_of(d) is not None and (problem := d.size_fault_since(was)):
                raise DocumentError(f"{problem}, after all {len(commands)} commands; nothing was changed")
    except DocumentError:
        if atomic:
            APP.documents.clear()
            sources_back()
            for n, (d, was, undo, redo, dirty, path, drawing_path, stands, follows) in before.items():
                if follows is not None:
                    d.put_back(was, undo, redo, follows)
                else:  # (an assembly)
                    now = d.snapshot()
                    if now.text != was.text or now.sources != was.sources:
                        d.restore(was)
                    d._undo[:], d._redo[:] = undo, redo  # (whole: a full list drops its oldest steps for new ones)
                if stands is not None:
                    d.stands_for = stands
                d.dirty, d.path = dirty, path
                if getattr(d, "drawing_path", None) != drawing_path:
                    from openswx.commands.document import _drawing_file
                    _drawing_file(d, drawing_path)
                APP.documents[n] = d
            APP.active = active
        raise
    firsts, dropped = {}, []
    for d, _was, undo, *_ in before.values():  # one Undo step: back to before the batch
        known = {id(s) for s in undo}
        new = [s for s in d._undo if id(s) not in known]
        if new and APP.name_of(d) is not None:
            firsts[id(d)] = new[0]
            dropped.append((d, new))
            d._undo[:] = [*undo, new[0]][-len(d._undo):]  # (no more steps than the document keeps)
    from openswx.commands.assembly import one_step
    for d, new in dropped:
        one_step(d, new[0], new, firsts)
    return {"results": results, "count": len(results)}


@command(mutates=False, category="tools")
def start_job(name: str, args: dict | None = None) -> dict:
    """Start a long command (simulation_run, cfd_external, cfd_internal, plastics_fill, cam_generate, ...) in the
    background and return at once with a job id. Poll job_status(id) for its progress and, when it is done,
    its result; cancel_job(id) asks it to stop. The application stays usable meanwhile. Any command can be started
    this way; the solvers named above also let other commands run while they compute."""
    from openswx.system import jobs
    from openswx import session as S
    if name not in S.COMMANDS:
        raise DocumentError(f"unknown command {name!r}")
    if name in ("start_job", "batch"):
        raise DocumentError(f"{name} cannot run as a job")
    why = S.not_for_agents(name, args)
    if why is not None:
        raise DocumentError(why)
    origin, document = getattr(S._TL, "origin", "agent"), S.for_document()
    gets_it, answers = S.served(), getattr(S._TL, "answers", {})  # (a script's job goes by what the script said)

    def run():
        S._TL.answers = answers
        return S.call(name, args or {}, origin, document, served=gets_it)
    jid = jobs.start(name, run)
    return jobs.public(jobs.get(jid))


@command(mutates=False, category="tools", lock=False)  # (answers while the job's own command holds the lock)
def job_status(id: str | None = None) -> dict:
    """A background job's state (running / done / error / cancelled), progress (0-1, when the solver reports
    it), seconds so far and - once done - its result. cancel_too_late: true is there when the job was cancelled
    but finished first: it is then done (or error), and what it did was kept - the changed document, the file it
    wrote, or a study's or CAM result that later commands use. cancelled means that it stopped, or that its
    result was dropped. Without an id: every job of this session."""
    from openswx.system import jobs
    if id is None:
        return {"jobs": [jobs.public(j, with_result=False) for j in jobs.all_jobs()]}
    job = jobs.get(id)
    if job is None:
        raise DocumentError(f"no job {id!r}")
    return jobs.public(job)


@command(mutates=False, category="tools", lock=False)
def cancel_job(id: str) -> dict:
    """Ask a running job to stop. One that reports progress stops at its next step and ends as cancelled; any
    other finishes what it is doing. One that finished all the same ends as done with cancel_too_late: true, and
    what it did was kept (undo it if it is not wanted); only a calculation that leaves nothing behind (harmonic_run,
    plastics_gate_advisor, thickness_analysis, ...) ends as cancelled then too, its result dropped. Returns the
    job's state now and cancel_requested (false: it had ended already); job_status(id) says how it ended."""
    from openswx.system import jobs
    job = jobs.get(id)
    if job is None:
        raise DocumentError(f"no job {id!r}")
    return {**jobs.public(job, with_result=False), "cancel_requested": jobs.cancel(id)}


@command(category="configurations")
def import_sw_configurations(path: str, limit: int = 12) -> dict:
    """Bring the other configurations of a SOLIDWORKS part (.sldprt) into the active part, which was opened
    from that file. Each configuration that has geometry stored in the file becomes an openswx configuration
    of the same name showing that geometry as an imported body (the editable history, where it was rebuilt,
    belongs to the configuration the file was saved in, and is suppressed in the others). Configurations
    SOLIDWORKS had not rebuilt before saving carry no geometry and are listed under `without_geometry` in the
    file's own tools; they cannot be imported. limit: at most this many configurations (each is read and
    stored in the part).
    In a cloud document an agent's call is asked about first ({needs: "inserted_files"}): the user
    answers in the openswx window, then call it again."""
    from pathlib import Path as _P

    from openswx.commands.support import _read_foreign
    from openswx.core.features import encode_shape
    from openswx.exchange.sldprt import configurations
    doc = APP.doc
    p = _P(path)
    if p.suffix.lower() != ".sldprt" or not p.is_file():
        raise DocumentError(f"{path!r} is not a SOLIDWORKS part file")
    cfgs = configurations(str(p))
    others = [c for c in cfgs if not c["active"]]
    if not cfgs:
        raise DocumentError("the file lists no configuration with stored geometry")
    if not others:
        return {"configurations": list(doc.configurations), "imported": [], "note": "the file stores geometry for its active configuration only"}
    base = [f["name"] for f in doc.features]
    doc._checkpoint()
    n_undo = len(doc._undo)
    imported, failed = [], []
    try:
        for c in others[:limit]:
            name = c["name"]
            while name in doc.configurations:
                name += " (SW)"
            try:
                shape, _notes = _read_foreign(str(p), c["id"])
                if not shape.solids():
                    raise ValueError("no solid body in this configuration")
            except Exception as exc:  # noqa: BLE001 - one configuration that cannot be read does not lose the others
                failed.append({"configuration": c["name"], "reason": str(exc)[:200]})
                continue
            feat = doc.add_feature("import", {"brep": encode_shape(shape), "source": f"{p.name} [{c['name']}]"})
            for other in doc.configurations.values():  # this body shows in its own configuration only
                other.setdefault("suppressed", {})[feat["name"]] = True
            doc.configurations[name] = {"suppressed": {**{b: True for b in base}, **{i["feature"]: True for i in imported},
                                                       feat["name"]: False}, "values": {}}
            for i in imported:  # ... and the bodies of the configurations imported before it are hidden here too
                doc.configurations[i["name"]]["suppressed"][feat["name"]] = True
            imported.append({"name": name, "feature": feat["name"], **integrals.of(shape).shown})
    finally:
        del doc._undo[n_undo:]  # one Undo step for the lot
    doc.rebuild()
    doc.dirty = True
    return {"configurations": list(doc.configurations), "active": doc.active_config, "imported": imported, "failed": failed,
            "skipped_over_limit": [c["name"] for c in others[limit:]]}


@command(mutates=False, category="document", mcp=False)
def agent_connection_info(port: int = 8765) -> dict:
    """Help > Agent (MCP) Setup: how agents connect to this installation. `stdio` is the command a chat app such
    as Claude Desktop starts (with openswx open it relays to the open window, so the edits show live there);
    `http` is the endpoint for clients that can reach this computer (Claude Code); `claude_desktop_config` is
    where Claude Desktop keeps its MCP servers on this system; `token` is this user's secret for the HTTP endpoint
    and `token_command` the full command that prints it (shown only in the app's own window: not an MCP tool, and
    refused on view-only links)."""
    import os
    import sys
    from openswx.server import security
    if getattr(sys, "frozen", False):  # desktop build: the console executable sits next to the app
        exe = Path(sys.executable).with_name("openswx-cli.exe" if os.name == "nt" else "openswx-cli")
        command, args = str(exe), ["mcp"]
        token_command = f'"{exe}" token' if " " in str(exe) else f"{exe} token"
    else:
        command, args = sys.executable, ["-m", "openswx", "mcp"]
        token_command = (f'"{sys.executable}"' if " " in sys.executable else sys.executable) + " -m openswx token"
    if port != 8765:
        args += ["--port", str(port)]
    if sys.platform == "darwin":
        cfg = Path.home() / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
    elif os.name == "nt":
        cfg = Path(os.environ.get("APPDATA", Path.home())) / "Claude" / "claude_desktop_config.json"
    else:
        cfg = Path.home() / ".config" / "Claude" / "claude_desktop_config.json"
    return {"stdio": {"command": command, "args": args}, "http": f"http://127.0.0.1:{port}/mcp",
            "claude_desktop_config": str(cfg), "token": security.user_token(), "token_command": token_command}
