"""Document, query, history, configuration and equation commands (same registry as session.py, which re-exports them).

Moved out of session.py; helpers come from it by name, and other commands through `_S` at call time."""

from __future__ import annotations

import json
import math
from typing import Literal

from openswx import session as _S
from openswx.core import inserted, partnames, sources
from openswx.core.features import END_CONDITIONS, mass_properties
from openswx.commands.support import (
    _context_meshes,
    _context_now,
    _edge,
    _face,
    _given_file,
    _import_file,
    _is_edge_sel,
    _is_face_sel,
    _note_inserted,
    _measure_item,
    _open_sldasm_native,
    _recreate_drawing,
    _rebuilt_history,
    _surfaces_left_out,
    _sw_properties,
    _warned,
)
from openswx.session import (
    APP,
    COMMANDS,
    DocumentError,
    PartDocument,
    Path,
    Vec3,
    _TL,
    command,
)  # noqa: F401
from openswx.system import shareask, shares, slowdrives
from openswx.commands.support import says_part_warnings

__all__ = ["new_part", "open_part", "save_part", "recent_files", "clear_recent_files", "save_drawing_document", "list_documents", "activate_document",
           "close_document", "import_file", "export_file", "list_file_formats", "get_model", "get_feature", "get_topology",
           "get_mass_properties", "list_end_conditions", "get_mesh", "get_activity", "measure", "save_named_view",
           "delete_named_view", "face_features", "measure_items", "undo", "redo", "rebuild", "edit_feature",
           "redefine_feature", "delete_feature", "get_design_table", "apply_design_table", "delete_design_table",
           "reorder_feature", "add_folder", "remove_folder", "rename_feature", "suppress_feature",
           "set_global_variable", "delete_global_variable", "set_equation", "clear_equation", "get_equations",
           "add_configuration", "activate_configuration", "delete_configuration", "set_configuration_value",
           "export_bom", "rollback", "set_material", "save_custom_material", "delete_custom_material",
           "list_materials", "set_appearance", "set_custom_property", "set_units", "parent_child", "get_view_image"]


@command(category="document")
def new_part(name: str | None = None) -> dict:
    """Create a new, empty part document (like File > New > Part) and make it active; it opens as a document tab.
    A design of several separate pieces is one part per piece, put together with new_assembly and
    insert_component (not several bodies in one part)."""
    doc = APP.new_document(name)
    from openswx.system import settings
    doc.units = settings.get("units")  # (Tools > Options: units of new documents)
    return doc.summary()


@command(category="document")
def open_part(path: str, history: bool = True, include_volume: bool = True, network_shares: dict | None = None) -> dict:
    """Open a document. .oswprt/.oswasm open natively; .step/.stp/.brep, IGES, Parasolid .x_t/.x_b, meshes
    (.stl, .3mf), FreeCAD .FCStd and formats added by plugins (list_file_formats) are imported as a base
    feature. .sldprt: with history (default) the feature tree is rebuilt as editable openswx features, checked
    against the file's embedded Parasolid body. A feature that cannot be rebuilt ends the editable history there
    (partial open): the features before it stay editable and the stored body comes in as one imported feature for
    the rest; feature_history.partial says where it stopped and why, and feature_history.notes why other features
    were imported or left out. When not even the first solid feature can be rebuilt, the stored body is imported
    as one feature. For sheet metal with a saved flat pattern, feature_history.flat_pattern gives the
    blank comparison and sheet_parameters says whether the bends use resolved parameters or measured geometry;
    not_rebuilt lists the features of the SOLIDWORKS file whose shape is part of the flanges' sketches.
    .sldasm: components at their saved positions, with the common mates. With history=True, supported
    sheet metal components keep their verified flanges and cuts. This takes at most five minutes for an assembly and one
    for a part; the components left then open as stored bodies and notes says so. With history=False, use stored bodies.
    Everything is read natively: openswx never uses SOLIDWORKS, installed or not.
    Rebuilding a .sldprt history can take a minute or two: started with start_job, the job's
    progress names the feature being rebuilt (feature N of M), and cancel_job stops the rebuild and opens the
    stored body as an imported part instead; reading the stored body or an assembly's components (component N
    of M) shows progress too. A file from which nothing can be opened is an error that says why. When the open
    falls back (a .sldprt whose history was asked for but not rebuilt, an .sldasm with components left out, an
    .oswasm whose part files are missing, an .oswprt with an Insert Part feature whose file was not read) the result has a "warning" saying what is missing. So does an .oswasm with a component whose
    part has a feature in error or an inserted part read with a warning (get_model's components say which:
    `part_warning`). An .oswasm with a part that cannot be read at all is not opened: the error names the component. An .oswprt/.oswasm
    saved by a newer openswx, or one this user cannot write, opens view only (get_model's view_only says why):
    edits are refused, and save_part needs a path (it saves a copy). An .oswprt, .oswasm or .oswdrw that is open
    already and has unsaved changes is not read again: its document is made active as it is, and the result has
    `already_open` (true) and a `note` that says so. To go back to the saved file, close_document (which gives the
    changes up, unless local parts are saved automatically) and open it again. For display, set include_volume
    to false to omit uncached volume_mm3; a self-contained assembly of imports whose viewport picture is stored
    on disk also leaves out the body count, without loading its parts. A file that uses others on a network share the user
    has not allowed is not opened: the result has `needs` ("network_shares"), the shares, and for an agent a message;
    the user is asked in the openswx window, and once they have answered the same call opens the file. network_shares
    is the user's answer ({share: "once", "always" or "skip"}): refused from an agent."""
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(path)
    with shareask.opening(network_shares) as ask:
        waiting = _ask_about(ask, p)
        if waiting is not None:
            return waiting
        APP.drop_throwaway()  # (an untouched Part1 made on demand gives way to the opened document)
        res = _open(p, history, include_volume)  # (a file from which nothing opens raises: an open that succeeds made a document)
        _recent(p)
        return res


def _ask_about(ask, p: Path) -> dict | None:
    """The question about network shares to return instead of opening the file `p` (see shareask), or None."""
    was = _open_from(p) if p.suffix.lower() in (".oswprt", ".oswasm") else None
    return None if was is not None and was.dirty else ask.about(p, was)  # (with changes: its tab is shown, nothing is read)


def _recent(p: Path) -> None:
    """Put the file `p`, just opened, in Recent. Not for an agent, or for a share allowed for one document, when that
    would make the share known: files in Recent count as the user's own (see shares)."""
    from openswx.system import recent
    if shares.share_of(p) is None or not (_S.by_agent() or shares.shares_of(p) & shares.allowed_now()):
        recent.add(p)


def _open_from(p: Path):
    """The open local document whose file is `p`, however the path is written (case, slashes, links), or None. A file
    sent by the browser arrives as a new temporary copy each time: the same one is known by its name and content."""
    from openswx.system import recent
    sent = p.name.lower() if recent._uploaded(p) else None
    for d in APP.documents.values():
        file = getattr(d, "path", None)
        if not file or getattr(getattr(d, "_collab", None), "closed", True) is False:
            continue
        if _same_file(p, file):
            return d
        q = Path(file)
        if sent is not None and q.name.lower() == sent and recent._uploaded(q):
            try:
                if q.read_bytes() == p.read_bytes():
                    return d
            except OSError:
                pass
    return None


def _already_open(d, include_volume: bool = True) -> dict:
    """Show the tab of `d`, whose file was opened again while it has unsaved changes: they stay as they are."""
    APP.active = APP.name_of(d)
    return {**_summary(d, include_volume), "already_open": True,
            "note": f"{d.name} is already open with unsaved changes, so its tab is shown as it is; the file was not "
                    f"read again"}


def _put(doc, was) -> None:
    """Make `doc`, just read from its file, an open document and the active one; in the tab of `was`, the document
    that file was open as (None: it was not open). When the file holds just what `was` does, it is the same document
    still; when another program changed it, its features may be other ones of the same names, so it is not."""
    if was is not None:
        doc.name = APP.name_of(was)
        _S.takes_place(doc, was, same=json.dumps(doc.to_dict()) == json.dumps(was.to_dict()))
    wanted = doc.name
    doc.name = wanted if was is not None else APP.free_name(wanted)  # (another file's document keeps its tab)
    APP.documents[doc.name] = doc
    APP.active = doc.name
    _shown_again()


def _shown_again() -> None:
    """After a document was opened, closed, saved or got another name: the open assemblies show what their parts are now."""
    sources.relink(APP.documents)
    for asm in _local_assemblies():
        asm.live_docs = APP.documents
        asm.follow_edits()


def _free_file(p: Path, but=None) -> None:
    """Refuse to write the document `but` to the file of another open document: two of them never have the same file."""
    d = sources.owner(APP.documents, p, but)
    if d is not None:
        raise DocumentError(f"{p.name} is open as {APP.name_of(d)}, so it was not replaced: close that document first, or save "
                            f"under another name")


def _local_assemblies() -> list:
    return [d for d in APP.documents.values() if getattr(d, "kind", "part") == "assembly" and not d.cloud]


def _open(p: Path, history: bool, include_volume: bool = True) -> dict:
    if not _S.by_agent():
        shares.remember(p)  # (the user's own file: before it loads parts from beside it)
    ext = p.suffix.lower()
    was = _open_from(p) if ext in (".oswprt", ".oswasm") else None
    if was is not None and was.dirty:
        return _already_open(was, include_volume)
    if ext == ".oswprt":
        doc = PartDocument.open(str(p), newer_ok=True)
        shares.note_parts({"features": doc.features})
        doc.view_only = _local_view_only(p, doc)
        _put(doc, was)
        return {**doc.summary(include_volume=include_volume), **_not_inserted(doc)}
    from openswx.exchange import formats
    fmt = formats.by_extension(ext)
    if fmt is None or not fmt.open:
        raise DocumentError(f"unsupported file type {ext}"
                            + (f": {fmt.name} files can be exported but not opened" if fmt is not None else ""))
    if fmt.import_ and fmt.id != "sldprt":  # neutral formats and plugin formats: a new part with an Imported feature
        doc = APP.new_document(p.stem)
        try:
            read = _import_file(doc, str(p))
        except Exception:
            APP.discard(APP.name_of(doc))  # (no empty part left behind by a file that would not read)
            raise
        return {**doc.summary(include_volume=include_volume), **_warned(read)}
    if ext == ".oswdrw":  # a drawing document: open (or reuse) its model, then show the drawing
        data = json.loads(p.read_text(encoding="utf-8"))
        from openswx.exchange import migrate
        try:
            data = migrate.migrate(data, "openswx-drawing")
        except migrate.FormatError as exc:
            raise DocumentError(f"{p.name}: {exc}") from exc
        ref = Path(shares.ordinary(data["model"]))
        if not shares.may_read(ref, p.parent):
            raise DocumentError(f"the drawing's model {ref} was not opened: {shares.why_not(ref)}")
        model = (ref if ref.is_absolute() else p.parent / ref).resolve()
        doc = next((d for d in APP.documents.values() if getattr(d, "path", None) and shares.real(d.path, d) == model), None)
        if doc is None:
            _S.confine("open_part", model, "drawing's model")  # (no argument names it: the drawing does)
            if not model.exists():
                raise DocumentError(f"the drawing's model {model} is missing")
            _S.open_part(str(model))
            doc = APP.active_doc
        else:
            APP.active = APP.name_of(doc)
            if doc.dirty and doc.drawing and _same_file(p, getattr(doc, "drawing_path", None)):
                return {**_already_open(doc), "open_drawing": True, "open_id": _S.open_id(doc)}  # (the drawing may be what has the changes)
            if doc.dirty and doc.drawing and doc.drawing != data.get("drawing"):
                doc._checkpoint()  # (a drawing that may have unsaved changes gives way to this one: Undo brings it back)
        doc.drawing = data.get("drawing") or {}
        if getattr(doc, "kind", "part") == "assembly":
            partnames.settle(doc)  # (which of its rows are of which part)
        _drawing_file(doc, str(p.resolve()))
        return {**doc.summary(include_volume=include_volume), "open_drawing": True, "open_id": _S.open_id(doc)}
    if ext == ".oswasm":
        from openswx.core.assembly import AssemblyDocument, parts_said, read_json
        from openswx.exchange import migrate
        from openswx.server.mesh_binary import FRAME_KIND
        asm = AssemblyDocument(p.stem)
        asm.live_docs = APP.documents
        raw = p.read_bytes()
        data = read_json(raw.decode("utf-8"))
        asm.newer_format = migrate.newer(data, "openswx-assembly")
        if asm.newer_format:
            asm.newer_source = raw  # (Save a copy writes the file as it was opened: see _save_original)
        shares.note_parts(data)
        asm.path = str(p)
        asm.load_dict(data)
        asm.name = sources.name_of_file(p, asm.name)
        missing = asm.refresh_from_files(_S.agent_workspace())  # (each part from its own file, as saved since)
        asm.dirty = False
        asm.view_only = _local_view_only(p, asm)
        if asm.view_only is None and asm.has_newer_parts():  # (its parts as they are: editing could rewrite them)
            asm.view_only = {"reason": "newer_format", "message": _S.VIEW_ONLY_WORDS["newer_format"]}
        if not missing:
            asm.cache_source(raw, FRAME_KIND)
        if include_volume or not asm.frame_stored():
            asm.check_parts()  # (before it is a tab: a file with a part that cannot be read is not opened)
        _put(asm, was)
        said = None
        if missing and not _S.by_agent():
            said = _not_loaded(missing, asm.not_loaded)
        elif missing:
            why = "".join(f"; {n}: {w}" for n, w in list(asm.not_loaded.items())[:5])
            said = "these components' part files were not found; the copies stored in the assembly are used" + why
        else:
            asm.cache_source(raw, FRAME_KIND)  # (again: taking the tab can have changed the revision)
        res = asm.summary(include_volume=include_volume)
        wrong = parts_said([(c["name"], c["part_warning"]) for c in res["components"] if "part_warning" in c])
        said = " ".join(filter(None, [said, f"{wrong}." if wrong else None]))
        return {**res, **({"missing_files": missing} if missing else {}), **({"warning": said} if said else {})}
    if ext == ".slddrw":  # a SOLIDWORKS drawing: open its model natively and recreate the sheets and views
        from openswx.exchange.sw_drawing import find_model, read_drawing
        drw = read_drawing(str(p))
        model = find_model(str(p), drw["models"], _S.agent_workspace())
        if model is None:
            raise DocumentError(f"{p.name}: its model ({', '.join(Path(m.replace(chr(92), '/')).name for m in drw['models']) or 'none named'}) "
                                "is not beside the drawing; put the part / assembly file next to it")
        res = _S.open_part(str(model), history)
        APP.active_doc.show_drawing = True  # the UI opens the drawing editor on the next refresh
        return {**_recreate_drawing(drw), "model_file": str(model), "open_drawing": True, "open_id": _S.open_id(APP.active_doc), "model": APP.active_doc.summary(include_volume=include_volume),
                "note": "sheets and views recreated from the SOLIDWORKS drawing (sheet size, view orientations, positions and scales), "
                        "dimensions placed by value on what measures them; notes and other annotations are not imported yet", "model_open": {k: v for k, v in res.items() if k != "model"}}
    if ext in (".sldprt", ".sldasm"):
        from openswx.exchange.sldprt import read_info, read_streams
        from openswx.system import jobs
        streams = read_streams(str(p))
        info = read_info(str(p), streams)
        native_error = None
        if ext == ".sldasm":
            streams = {}  # (its files are read one by one: they need not all be in memory)
            try:
                asm, notes, failed = _open_sldasm_native(p, history=history)
            except jobs.Cancelled:
                raise
            except Exception as exc:  # (said in the error below)
                native_error = str(exc)
            else:
                res = {"model": asm.summary(include_volume=include_volume), "geometry": "read natively (component tree + embedded Parasolid data)",
                       "notes": failed + notes, "solidworks_file": {k: v for k, v in info.items() if k != "streams"}}
                return {**res, **({"warning": res["model"]["import_warning"]} if "import_warning" in res["model"] else {})}
        history_error = None
        if ext == ".sldprt" and history:
            doc = None
            try:
                data, report = _rebuilt_history(str(p))
                doc = APP.new_document(p.stem)
                data["name"] = doc.name
                doc.load_dict(data)
                if any(v.get("status") == "error" for v in doc.state.values()):
                    raise DocumentError("the rebuilt history does not regenerate")
                # (both by the kernel's quick volume: the same body gives the same number, right or not)
                if "regenerated_volume" in report and abs((doc.body.volume if doc.body is not None else 0.0)
                                                          - report["regenerated_volume"]) > 1e-6 * max(1.0, report["regenerated_volume"]):
                    raise DocumentError("the rebuilt history regenerates to a different body")
            except Exception as exc:  # history not understood (or its rebuild cancelled): open the stored body instead
                if doc is not None:
                    APP.discard(APP.name_of(doc))
                history_error = str(exc)
                if isinstance(exc, jobs.Cancelled):
                    jobs.handled_cancel()  # (the open goes on with the stored body: the job ends with that result)
                    history_error = "its rebuild was cancelled"
            else:
                doc._undo.clear()
                doc.path, doc.dirty = None, False
                _sw_properties(doc, info, streams)
                return {"model": (model := doc.summary(include_volume=include_volume)),
                        "geometry": "feature history rebuilt from the file (editable)" + (
                            f" up to {report['partial']['feature']}; the stored body stands in for the rest"
                            if (report.get("partial") or {}).get("feature") else
                            "; the stored body corrects the result" if report.get("partial") else ""),
                        "feature_history": {"features": report["features"],
                                            **_history_volumes(model, report),
                                            "not_rebuilt": report["skipped"],
                                            "imported_geometry": report.get("imported", []),
                                            **({"sheet_parameters": report["sheet_parameters"],
                                                "flat_pattern": report["flat_pattern"]} if "flat_pattern" in report else {}),
                                            # partial open: where the editable history stops and why (the stored
                                            # body stands in for the rest); why features are imported or left out
                                            **({"partial": report["partial"]} if report.get("partial") else {}),
                                            **({"notes": report["notes"]} if report.get("notes") else {})},
                        "solidworks_file": {k: v for k, v in info.items() if k != "streams"}}
        if ext == ".sldprt":
            jobs.progress(None, "reading the stored body")
            doc = APP.new_document(p.stem)
            try:
                feat = _import_file(doc, str(p))
            except Exception as exc:  # unsupported geometry: said in the error below
                APP.discard(APP.name_of(doc))
                if isinstance(exc, jobs.Cancelled):
                    raise
                native_error = str(exc)
            else:
                if history_error:  # (kept on the feature, so the feature tree says so for as long as the part is open
                    # and after it is saved: the warning below is only seen once)
                    feat["params"]["history_not_rebuilt"] = history_error
                _sw_properties(doc, info, streams)
                res = {"model": doc.summary(include_volume=include_volume), "geometry": "read natively from the embedded Parasolid data",
                       "notes": feat["params"].get("notes", []) + ([f"feature history not rebuilt: {history_error}"]
                                                                   if history_error else []),
                       "solidworks_file": {k: v for k, v in info.items() if k != "streams"}}
                if history_error:  # (asked for the history and did not get it: the user must hear so)
                    res["warning"] = (f"Opened the body stored in {p.name}; its feature history was not rebuilt "
                                      f"({history_error}), so the part has one imported feature instead of editable ones.")
                return res
        # nothing could be opened: an error, never an "ok" with no document (issue #54)
        raise DocumentError(f"{p.name} could not be opened: {native_error or 'no geometry was found in it'}")
    raise DocumentError(f"unsupported file type {ext}")


def _some(names: list[str]) -> str:
    return ", ".join(names[:5]) + (f" and {len(names) - 5} more" if len(names) > 5 else "")


def _not_loaded(missing: list[str], reasons: dict[str, str]) -> str:
    """What to tell the user about the components `missing`, whose files were not read when their assembly was opened;
    `reasons`: why, for those that were not looked for."""
    by_reason: dict[str | None, list[str]] = {}
    for name in missing:
        by_reason.setdefault(reasons.get(name), []).append(name)
    said = [f"The part file of {_some(names)} was not {'found' if why is None else f'loaded: {why}'}."
            for why, names in by_reason.items()]
    return " ".join([*said, "The assembly shows the copies of these parts that are stored in it."])


def _not_inserted(doc) -> dict:
    """{"warning": ...} for a part just opened with an Insert Part feature that could not read its file, else {}."""
    failed = [(f["name"], doc.state.get(f["name"], {}).get("error")) for f in doc.features if f["type"] == "insert_part"]
    said = [f"{name} is missing from this part: {why}" for name, why in failed if why]
    return {"warning": ". ".join(said[:3] + ([f"{len(said) - 3} more are missing"] if len(said) > 3 else [])) + "."} if said else {}


def _drawing_file(doc, path: str | None) -> None:
    """The drawing in `doc` is now the one of the file `path` (None: it was never saved). The undo and redo states
    of the drawing before keep that one's file, so Undo brings both back (see _step) and no drawing is ever saved
    over another one's file. The files are remembered for as long as the document is open (see _drawing_target)."""
    was = getattr(doc, "drawing_path", None)
    if was != path:
        for s in (*doc._undo, *doc._redo):
            if not hasattr(s, "drawing_path"):
                s.drawing_path = was
            if s.drawing_path == path:
                del s.drawing_path  # (of this file: it follows when the drawing is saved under another name)
    doc.drawing_files = {*getattr(doc, "drawing_files", ()), *(f for f in (was, path) if f)}
    doc.drawing_path = path


def _drawing_target(doc, path: str | None) -> Path:
    """The file to save the drawing of `doc` in: `path`, else its own, else the one named after the model. Refused
    when that is the file of another drawing that was opened on the document."""
    own = getattr(doc, "drawing_path", None)
    dp = Path(path or own or Path(doc.path).with_suffix(".oswdrw")).resolve()
    if not _same_file(dp, own) and any(_same_file(dp, f) for f in getattr(doc, "drawing_files", ())):
        raise DocumentError(f"{dp.name} is another drawing of {doc.name}: save this one under another name (path)")
    return dp


def _local_view_only(p: Path, doc) -> dict | None:
    """Why a native file just opened is view only (session.view_only), or None: a newer format than this openswx
    reads (saving it with older rules could lose what the newer version added), or a file this user cannot write."""
    import os
    if getattr(doc, "newer_format", None):
        return {"reason": "newer_format", "message": _S.VIEW_ONLY_WORDS["newer_format"]}
    if not os.access(p, os.W_OK):
        return {"reason": "read_only_file", "message": _S.VIEW_ONLY_WORDS["read_only_file"]}
    return None


def _save_original(d, target: Path, content: dict | None) -> str:
    """Save a copy of a document of a newer format: its original, never this version's reading of it (which fills in
    defaults and coerces values by this version's rules, then would carry the newer version's marker). `content`:
    a cloud part's content as the server had it (a dict), or a local file's bytes as they were read when it was
    opened; failing both, the file it was opened from, copied byte for byte."""
    import shutil
    ext = ".oswasm" if getattr(d, "kind", "part") == "assembly" else ".oswprt"
    from openswx.system import safefile
    target = safefile.with_ext(target, ext)
    if isinstance(content, bytes):
        safefile.write_bytes(target, content)
    elif content is not None:
        safefile.write_text(target, json.dumps(content, indent=1))
    elif getattr(d, "path", None) and Path(d.path).is_file():
        shutil.copyfile(d.path, target)
    else:
        raise DocumentError(f"{d.name} was made with a newer openswx and its original content is not available here, "
                            f"so no copy can be saved without changing it; update openswx")
    shares.saved_inserted(shares.whose(d), target)
    return str(target)


def _newer_source(d):
    """What Save a copy of a view-only document of a newer format writes (see _save_original): the content kept when
    it was opened (a local file's bytes) or when its cloud part stopped syncing (the server's content). If that could
    not be kept then (an imported body not readable at that moment), it is tried again now."""
    src = getattr(d, "newer_source", None)
    c = getattr(d, "_collab", None)
    if src is None and c is not None:
        try:
            src = d.newer_source = c.original_content()
        except Exception:  # noqa: BLE001 - still not readable: _save_original says no copy can be saved
            src = None
    return src


def _same_file(a: Path, b) -> bool:
    import os
    if b is None:
        return False
    if not (shares.may_look(a) and shares.may_look(b)):
        return sources.path_key(a) == sources.path_key(b)
    try:
        return a.exists() and os.path.samefile(a, b)
    except OSError:
        return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


@command(category="document")
def save_part(path: str | None = None) -> dict:
    """Save the active document (part .oswprt or assembly .oswasm). path: the file to write (Save As); the
    extension is added when missing. A file that is open in another tab is not replaced: the error names that document
    (close it first, or use another name). The document is then named after the file (with a number when another open
    document has that name). Without path the document is written to the file it was opened from or last
    saved to; a document never saved to a file needs a path, and gets an error that says so. Later saves without
    path go to the file last written. A cloud part (live collaboration) is kept by its server and needs no
    saving: with a path, this writes a local copy of it, and it stays the cloud part. A view-only file (get_model's
    view_only) is never saved over: without a path (or with its own) this is refused, and with another path it
    writes a copy ("copy": true) and the open document stays the view-only one. An agent with a workspace writes only in it:
    for a document whose own file is elsewhere, saving without a path is refused and nothing is written, and a path in the
    workspace writes a copy ("copy": true) while the open document keeps its file, its name and its unsaved changes. Parts of
    an assembly whose files are elsewhere are not written either; the "warning" names those with unsaved changes. Saving an assembly writes the changed
    parts it shows to their own files, and a part that has none yet to one beside the assembly. Returns {"saved": path},
    with "parts" (those files, when there are any) and a "warning" that names each part whose changes its own file does
    not have (it was not loaded, or the assembly was recovered), and that is in a new file now. A part saved under another
    name leaves the assemblies that use it with the file they had; replace_component gives them the new one."""
    d = APP.active_doc
    if path:
        from openswx.system import safefile
        _free_file(safefile.with_ext(path, ".oswasm" if getattr(d, "kind", "part") == "assembly" else ".oswprt"), d)
    c = getattr(d, "_collab", None)
    vo = getattr(d, "view_only", None) if c is None or getattr(c, "closed", True) else None
    if vo is not None:
        from openswx.system import safefile
        ext = ".oswasm" if getattr(d, "kind", "part") == "assembly" else ".oswprt"
        target = safefile.with_ext(path, ext) if path else None
        if target is None or _same_file(target, getattr(d, "path", None)):
            raise DocumentError(f"{d.name} is view only: {vo['message']} It is never saved over; give a path to "
                                f"save a copy (Save As)")
        if vo["reason"] == "newer_format" and (getattr(d, "newer_format", None) or _newer_source(d) is not None):
            saved = _save_original(d, target, _newer_source(d))
        else:
            saved = d.save_copy(str(target))
        _recent(Path(saved))
        shares.remember(saved)
        return {"saved": saved, "copy": True}
    if c is not None and not getattr(c, "closed", True):
        if not path:
            raise DocumentError("cloud parts save automatically (every change goes to the server); give a path to "
                                "save a local copy")
        if _S.newer_format(d):  # (the server's content as it is: see _save_original)
            saved = _save_original(d, Path(path), c.original_content())
        else:
            saved = d.save_copy(path)
        _recent(Path(saved))
        shares.remember(saved)
        return {"saved": saved, "copy": True}
    if not path and not getattr(d, "path", None):
        kind = getattr(d, "kind", "part")
        raise DocumentError(f"{d.name} has never been saved to a file, so there is nowhere to save it: give the "
                            f"path argument (the file to write, e.g. {d.name}{'.oswasm' if kind == 'assembly' else '.oswprt'})")
    if d.path and not _S.in_reach(d.path):  # (the user's: an agent with a workspace saves copies of it there)
        if not path:
            raise DocumentError(f"{d.name} has its own file outside the agent workspace, so nothing was written: give a path in "
                                f"the workspace to save a copy there. The user can save {d.name} itself in openswx")
        return _copied_there(d, path)
    if path and getattr(d, "_auto", False) and getattr(d, "kind", "part") == "part" and not d.features and not d.path:
        from openswx.system import safefile
        if safefile.with_ext(path, ".oswprt").exists():  # (the part made on demand when nothing is open)
            raise DocumentError(f"no document is open, so {Path(path).name} was not replaced with an empty part: open or "
                                f"make a document first (new_part makes an empty one)")
    from openswx.core.assembly import rename_open
    left = _left_behind(d)
    saved = d.save(path)
    rename_open(APP.documents, d, APP.free_name(d.name, d))  # (named after its file, unless another open document has that name)
    APP.active = d.name
    _shown_again()
    _recent(Path(saved))
    shares.remember(saved)
    wrote = d.saved_parts if getattr(d, "kind", "part") == "assembly" else {"files": [], "changed": []}
    said = [*wrote["changed"], *([left.format(Path(saved).name)] if left else []), *_unreadable_said(d)]
    return {"saved": saved, **({"parts": wrote["files"]} if wrote["files"] else {}),
            **({"warning": " ".join(said)} if said else {})}


def _copied_there(d, path: str) -> dict:
    """Save a copy of the document `d` as it is shown, which stays open with its own file and unsaved changes."""
    asm = getattr(d, "kind", "part") == "assembly"
    saved = d.save_copy(path, as_shown=True) if asm else d.save_copy(path)
    _recent(Path(saved))
    shares.remember(saved)
    names = sorted({s.own_name(APP.documents) for s in d._sources() if s.file and s.not_in_file(APP.documents)}) if asm else []
    said = [f"These parts have unsaved changes, so the copy holds them itself and does not follow their files: {', '.join(names)}."] if names else []
    said += _unreadable_said(d, copied=True)
    return {"saved": saved, "copy": True, **({"warning": " ".join(said)} if said else {})}


def _unreadable_said(d, copied: bool = False) -> list[str]:
    """What to say about the saved assembly `d` when a part of it cannot be read: opening it is refused, or shows the
    part's own file in place of the changes that the assembly has of it. copied: a copy of it, which follows no file of
    a part with unsaved changes."""
    from openswx.core.assembly import first_few, read_own
    if getattr(d, "kind", "part") != "assembly" or d.frame_stored():  # (its picture is only kept with every part in it)
        return []
    names, files = [], {}
    for name in d.unreadable_components():
        s = d.component(name).source
        file = sources.whole(s.file, s.base) if s.file and s.unsaved and not copied else None
        away = file is not None and shares.share_of(str(file)) is not None  # (a share is not asked)
        if file is not None and (away or read_own(file) is not None):
            files[name] = inserted.file_name(s.file), away
        else:
            names.append(name)
    said = []
    if names:
        which = "that component" if len(names) == 1 else "those components"
        said.append(f"The part of {first_few(names, 5)} cannot be read, so openswx may not open this file again. Replace or "
                    f"delete {which}, then save again.")
    for file, away in dict.fromkeys(files.values()):
        who = first_few([n for n, f in files.items() if f == (file, away)], 5)
        said.append(f"The unsaved changes to the part of {who} cannot be read. When this assembly is opened again it uses "
                    f"{file} as last saved, without them"
                    + (", if that can be read then; if not, openswx may not open it." if away else "."))
    return said


def _left_behind(d) -> str | None:
    """What to say when the copy `d`, edited in the place of a part whose file is not loaded, is saved to a file of its
    own ({}: its name): as for any part saved under another name, the assembly keeps the one it has."""
    if getattr(d, "path", None):
        return None
    for asm in _local_assemblies():
        for c in asm._all_components():
            if c.source.doc is d and c.source.file:
                file = Path(shares.ordinary(c.source.file)).name
                return (f"{{}} is a part of its own now. {asm.name} still uses {file}, and shows its stored copy of it without "
                        f"these changes: use Replace Components there to use the new file.").replace("{}", "{0}")
    return None


@command(mutates=False, category="document")
def recent_files() -> dict:
    """Recently opened or saved documents, newest first (at most 15). A local file: path, name, folder, kind,
    when (opened_at), and whether the file still exists; open it with open_part(path). A cloud part (cloud:
    true, path: null): doc_id, name, folder (where it is in the Cloud: organisation, project, folders), server,
    kind, when; it keeps its entry when it is renamed or moved, and opens with collab_open(doc_id)."""
    from openswx.system import recent
    return {"recent": recent.entries()}


@command(mutates=False, category="document", mcp=False)
def clear_recent_files(path: str | None = None, doc_id: str | None = None) -> dict:
    """Forget one recent file (path), one recent cloud part (doc_id), or the whole list (neither). The files and
    cloud parts themselves are not touched."""
    from openswx.system import recent
    if path is None and doc_id is None:
        recent.clear()
    else:
        recent.remove(path=path, doc_id=doc_id)
    return {"recent": recent.entries()}


@command(category="document")
def save_drawing_document(path: str | None = None) -> dict:
    """Save the drawing as its own document (.oswdrw, like a SOLIDWORKS .slddrw) that refers to its part /
    assembly file by a relative path (save the model first); opening it opens the model with this drawing. Without
    path it is written to the drawing's own file, else beside the model under its name. The file of another drawing
    that was opened on this document is never written over. An agent with a workspace writes only in it: when the drawing
    would go elsewhere nothing is written, and with a path in the workspace a drawing whose own file is elsewhere is
    written as a copy ("copy": true)."""
    import os
    d = APP.active_doc
    if not getattr(d, "drawing", None) and d.body is None:  # (with a body, the automatic drawing can be saved as it is)
        raise DocumentError("this document has nothing to draw yet: add a feature or start a drawing with drawing_new")
    if not getattr(d, "path", None):
        raise DocumentError("save the part / assembly first: the drawing refers to its file")
    model = Path(d.path).resolve()
    dp = _drawing_target(d, path)
    if not _S.in_reach(dp):
        raise DocumentError(f"the drawing of {d.name} goes to a file outside the agent workspace, so nothing was written: give a "
                            f"path in the workspace")
    own = getattr(d, "drawing_path", None)
    copy = bool(own) and not _S.in_reach(own)
    try:
        ref = os.path.relpath(model, dp.parent)
    except ValueError:  # another drive: keep the full path
        ref = str(model)
    from openswx.system import safefile
    if getattr(d, "kind", "part") == "assembly" and not d.cloud:
        partnames.settle(d)
        partnames.keep_places(d, model.parent)
    safefile.write_text(dp, json.dumps({"format": "openswx-drawing", "version": 1, "model": ref, "drawing": d.drawing or {}}, indent=1))
    if not copy:  # (else it stays the drawing of the user's own file)
        d.drawing_path = str(dp)
    return {"saved": str(dp), "model": str(model), **({"copy": True} if copy else {})}


@command(mutates=False, category="document")
def list_documents() -> dict:
    """List the open documents and which one is active. Returns {"active": name, "documents": [{"name", "path"
    (the file, or null if never saved), "dirty" (unsaved changes), "kind" ("part" or "assembly"), "drawing" (true
    when a drawing document is open on it), "open_id" (tells it from every other document for as long as it is open,
    also after a rename), "replaces" (only when there are any: the open_ids of the documents that were open in this
    tab before it, whose file was read again or that became this cloud document), "kept_by" (only for a part without a
    file of its own: the open assemblies that keep it as it is now when it is closed), "not_autosaved" (only when true:
    an agent changed a part outside its workspace, so the part's file is written only when the user saves it)}]}, in the
    order they were opened."""
    from openswx.system import autosave
    return {"active": APP.active, "documents": [
        {"name": n, "open_id": _S.open_id(d), "path": d.path, "dirty": d.dirty, "kind": getattr(d, "kind", "part"), "drawing": bool(getattr(d, "drawing_path", None)),
         **({"replaces": _S.replaced(d)} if _S.replaced(d) else {}), **({"kept_by": k} if (k := sources.keep_it(APP.documents, d)) else {}),
         **({"not_autosaved": True} if autosave.held(d) else {})}
        for n, d in APP.documents.items()]}


def _history_volumes(model: dict, report: dict) -> dict:
    """The volumes of the rebuilt body and of the one stored in the file, mm3. The rebuild compares the two by the kernel's
    quick volume, which is off by as much for both: the difference it finds is taken from the model's own volume. None where
    that is not known; left out where the model's summary leaves it out."""
    if "volume_mm3" not in model:
        return {}
    v = model["volume_mm3"]
    return {"volume_mm3": v, "stored_volume_mm3": None if v is None else round(v + report["stored_volume"] - report["volume"], 6)}


def _summary(doc, include_volume: bool) -> dict:
    return doc.summary(include_volume=include_volume)


@command(category="document")
def activate_document(name: str, include_volume: bool = True) -> dict:
    """Make an open document the active one (its tab in the window): the one later commands act on. `name` is a
    document name from list_documents, e.g. a part to edit, then the assembly it is in. Returns its summary.
    For display, set include_volume to false to omit uncached volume_mm3 (and, for a self-contained assembly of
    imports whose viewport picture is stored on disk, the body count)."""
    if name not in APP.documents:
        raise DocumentError(f"no open document {name!r}")
    d = APP.documents[name]
    if getattr(d, "kind", "part") == "assembly" and not d.cloud:
        d.follow_edits()
    summary = _summary(d, include_volume)
    APP.active = name
    return summary


@command(category="document")
def close_document(name: str | None = None) -> dict:
    """Close a document (default: the active one). Unsaved changes are discarded, except that with "Save local
    parts automatically" on, a local part with a file is written before it closes, and an open assembly that uses a part
    without a file of its own keeps the part as it is. The active document stays active;
    when it is the one closed, the last one used before it is (else the one beside it). A part outside the agent workspace
    that an agent changed is closed by the user only, until they save it. Returns what list_documents does."""
    name = name or APP.active
    from openswx.system import autosave
    if _S.by_agent() and autosave.waits_for_save(APP.documents.get(name)):
        raise DocumentError(f"{name} has unsaved changes and its file is outside the agent workspace: the user has to save or close it")
    autosave.flush(APP, APP.documents.get(name))  # (a pending local autosave is written first; off: nothing)
    closed = APP.documents.get(name)
    APP.discard(name)
    if closed is not None:
        sources.closed(closed)
        _shown_again()
    if isinstance(APP.context, dict) and isinstance(APP.context.get("cloud"), dict):
        from openswx.collab.commands_collab import settle_cloud_context
        settle_cloud_context()  # (the part edited in a cloud assembly's context closed: as a return)
    return _S.list_documents.__wrapped__()


@command(category="document")
def import_file(path: str) -> dict:
    """Import a STEP (.step/.stp), IGES, BREP, Parasolid (.x_t/.x_b), SOLIDWORKS part (.sldprt, read natively),
    a closed triangle mesh (.stl, .3mf: becomes a faceted solid) or a file of a format a plugin added
    (list_file_formats shows them all) into the active part as an Imported feature. A STEP file that leaves parts to
    other STEP files is read with those in its folder or below; a "warning" lists the ones that are not there.
    In a cloud document an agent's call is asked about first ({needs: "inserted_files"}): the user
    answers in the openswx window, then call it again."""
    feat = _import_file(APP.doc, path)
    return {"feature": feat["name"], "model": APP.doc.summary(), **_warned(feat)}


@command(mutates=False, category="document")
@says_part_warnings
def export_file(path: str, format: str | None = None) -> dict:
    """Export the active part's (or assembly's) bodies to a file. format: "step", "iges" (solids), "stl", "3mf"
    (3D printing), "gltf" / "glb" (web / visualisation), "brep", "x_t" (Parasolid text: opens in SOLIDWORKS and
    other Parasolid-based CAD), or the id of a format a plugin added (list_file_formats lists every export);
    without format it is inferred from the path's extension. Returns {"exported": path, "format": id, "warning": names an
    assembly's components made of surfaces only when they are left out: x_t, 3mf and plugin formats take solids; also
    says that a .step has no solid or that its volume reads back different, or names an assembly's components whose
    parts are incomplete or cannot be read (so does the "warning" of the other commands that make something from it)}.
    A .step that would not hold the model's solid when it is read back is not written, nor is a .3mf whose mesh is not
    closed: the command fails."""
    from build123d import export_brep, export_gltf
    from openswx.exchange import formats
    body = APP.active_doc.body
    if body is None:
        raise DocumentError("nothing to export: the part has no body")
    key = (format or Path(path).suffix).lower().lstrip(".")
    spec = formats.by_id("x_t" if key == "xt" else key) if key else None
    if spec is None or not spec.export:
        raise DocumentError(f"unsupported export format {key!r}; exports: {', '.join(f.id for f in formats.all_formats() if f.export)}")
    fmt = spec.id
    left_out = _surfaces_left_out(APP.active_doc)
    if left_out and not spec.plugin and fmt in ("step", "iges", "brep", "stl", "gltf", "glb"):  # (these hold surfaces too)
        from build123d import Compound
        body, left_out = Compound([*body.solids(), *(s for _, s in APP.active_doc.surface_shapes())]), {}
    elif left_out and not body.solids():
        raise DocumentError(f"nothing to export: the assembly has surfaces and no solid, which {spec.name} cannot hold")
    from openswx.system import safefile
    safefile.check_writable(path)  # (several writers below only return False, or nothing, when they cannot write)
    ok, said = True, None
    if spec.plugin:
        try:
            spec.writer(body, str(path))
        except DocumentError:
            raise
        except Exception as exc:  # noqa: BLE001 - a plugin's own error, reported with its name
            raise DocumentError(f"{spec.name} writer (plugin {spec.plugin}) failed: {type(exc).__name__}: {exc}") from exc
    elif fmt == "step":
        from openswx.exchange.file_check import write_step
        said = write_step(body, path)
        if not body.solids():
            said = "the part has surfaces and no solid: the file holds surfaces"
    elif fmt == "iges":
        from nanocct.IGESControl import IGESControl_Writer
        w = IGESControl_Writer("MM", 1)  # 1: BRep solids (faces, shells and solids kept)
        w.AddShape(body.wrapped)
        w.ComputeModel()
        if not w.Write(str(path)):
            raise DocumentError("IGES export failed")
    elif fmt == "3mf":
        from openswx.exchange.file_check import write_3mf
        write_3mf(body, path)
    elif fmt in ("gltf", "glb"):
        ok = export_gltf(body, str(path), binary=fmt == "glb", linear_deflection=0.01, angular_deflection=0.1)
    elif fmt == "stl":
        from openswx.exchange.file_check import write_stl
        write_stl(body, path)
    elif fmt == "brep":
        ok = export_brep(body, path)
    elif fmt == "x_t":
        from openswx.exchange.parasolid_write import XTWriteError, write_xt
        try:
            write_xt(body, path)
        except XTWriteError as exc:
            raise DocumentError(f"Parasolid export: {exc}") from exc
    else:
        raise DocumentError(f"unsupported export format {fmt!r}")
    if ok is False or not Path(path).is_file():
        raise DocumentError(f"the {spec.name} file could not be written: '{Path(path)}'")
    if said:
        left_out = {**left_out, "warning": ". ".join(x for x in (left_out.get("warning"), said) if x)}
    return {"exported": str(Path(path).resolve()), "format": fmt, **left_out}


@command(mutates=False, category="document")
def list_file_formats() -> dict:
    """The file formats openswx can open (open_part), import into a part (import_file) and export (export_file),
    including those added by plugins. Returns {"formats": [{"id", "name", "extensions", "open", "import",
    "export", "native", "plugin"}], "open": [extensions], "import": [...], "export": [...]}; "id" is what
    export_file takes as format, "plugin" names the plugin that added the format (null: built in)."""
    from openswx.exchange import formats
    return formats.describe()


@command(mutates=False, category="query")
def get_model(include_volume: bool = True) -> dict:
    """Summary of the active document. Parts: FeatureManager tree (with status/errors), rollback, bodies,
    volume, configurations. Assemblies (kind='assembly'): components with positions/DOF and mates; a component whose
    part is incomplete or cannot be read has `part_warning` saying why, and volume_warning then says not to trust the
    volume. A cloud part
    (live collaboration) also has cloud_document_id: its document id, the key of its entry in collab_status.
    open_id tells the document from every other one for as long as it is open. view_only: null, or why the document can only be looked at ({"reason": "viewer" | "read_only" | "newer_format"
    | "held" | "read_only_file", "message": the words the page's banner shows}); its edits are refused with them.
    open_marks: spots the user circled for you that are not dealt with yet (see list_marks).
    reference_photos: ids of the photos to model from (list_reference_photos).
    For display, set include_volume to false to omit uncached volume_mm3 (and, for a self-contained assembly of
    imports whose viewport picture is stored on disk, the body count)."""
    out = _summary(APP.active_doc, include_volume)
    out["open_id"] = _S.open_id(APP.active_doc)
    out["view_only"] = _S.view_only(APP.active_doc)
    c = getattr(APP.active_doc, "_collab", None)
    if c is not None and not c.closed:
        out["cloud_document_id"] = c.doc_id
    if APP.is_throwaway(APP.active_doc):  # (the untouched part made on demand: the window may show Home over it)
        out["throwaway"] = True
    if getattr(APP.active_doc, "drawing_path", None):
        out["drawing_document"] = APP.active_doc.drawing_path
    if getattr(APP.active_doc, "show_drawing", False):  # once, after a SOLIDWORKS drawing was opened
        out["show_drawing"] = True
        APP.active_doc.show_drawing = False
    waiting = [m["id"] for m in getattr(APP.active_doc, "marks", ()) if not m["done"]]
    if waiting:
        out["open_marks"] = waiting
    if getattr(APP.active_doc, "photos", None):
        from openswx.commands.photos import usable
        out["reference_photos"] = [p["id"] for p in APP.active_doc.photos if usable(p)]
    ctx = _context_now()
    if ctx and ctx["part"] == APP.active:
        out["in_context"] = {"assembly": ctx["assembly"], "component": ctx["component"]}
    return out


@command(mutates=False, category="query")
def get_feature(name: str) -> dict:
    """Full definition of one feature (parameters, rebuild state; sketches include geometry,
    relations, dimensions and solve status)."""
    return APP.doc.feature_detail(name)


@command(mutates=False, category="query")
def get_topology() -> dict:
    """List current faces and edges with ids (Face0.., Edge0..), type, a point on each, normals,
    areas/lengths and radii. Use the ids for fillet, chamfer, shell, hole, sketch-on-face, etc.
    Ids are only valid until the next model change; `name`, where present, stays valid across edits
    (a face is named after the feature and sketch entity that made it, an edge 'faceA|faceB' after the two
    faces it lies between) and is accepted wherever an id is. In assemblies ids are 'Component/Face#'."""
    return APP.active_doc.topology()


@command(mutates=False, category="query")
def get_mass_properties() -> dict:
    """Mass properties of the active part or assembly (mm, g): volume, surface area, mass, centre of mass,
    inertia tensor at the centre of mass, bounding box and topology counts. When faces of an imported body do not fit
    together its volume cannot be told: volume, mass, surface area, centre and inertia are then null, and "warning" says
    why. A "warning" beside a number says by how much it can be out, which components of an assembly it only holds an
    estimate for, or which have a part that is incomplete or cannot be read (the numbers then cannot be trusted)."""
    d = APP.active_doc
    if getattr(d, "kind", "part") == "assembly":
        return d.mass_properties()
    return mass_properties(d.body, d.material["density"])


@command(mutates=False, category="query")
def list_end_conditions() -> dict:
    """End conditions accepted by extrude/cut/hole, with their SOLIDWORKS swEndConditions_e values."""
    from openswx.core.features import SUPPORTED_END_CONDITIONS
    return {k: {"sw_value": v, "supported": k in SUPPORTED_END_CONDITIONS} for k, v in END_CONDITIONS.items()}


@command(mutates=False, category="query", mcp=False)
def get_mesh() -> dict:
    """The active document's display mesh for the viewport: triangles per face (with face ids), edge polylines,
    sketch, plane and reference-geometry overlays."""
    m = APP.active_doc.mesh()
    ctx = _context_now()
    if ctx and ctx["part"] == APP.active:
        m["context"] = _context_meshes(APP.documents[ctx["assembly"]], ctx["component"])
    return m


@command(mutates=False, category="query")
def get_activity(limit: int = 30) -> dict:
    """Recent command log (from the UI and from agents)."""
    return {"version": APP.version, "log": APP.log[-limit:]}


@command(mutates=False, category="query")
def measure(a: str, b: str) -> dict:
    """Minimum distance between two selections (Face#/Edge# ids)."""
    body = APP.doc.body
    if body is None:
        raise DocumentError("the part has no body")

    def pick(s):
        from openswx.core.geom import resolve_edge, resolve_face
        if _is_edge_sel(s):
            return resolve_edge(body, _edge(APP.doc, s))
        if _is_face_sel(s):
            return resolve_face(body, _face(APP.doc, s))
        raise DocumentError(f"cannot measure {s!r}")
    sa, sb = pick(a), pick(b)
    return {"distance": sa.distance_to(sb), "a": a, "b": b}


@command(category="view")
def save_named_view(name: str, quaternion: list[float], target: Vec3, height: float, perspective: bool = False) -> dict:
    """Orientation dialog New View: save the current view (camera orientation quaternion [x, y, z, w], the
    point it looks at and the height of the view in mm) under a name, kept with the document."""
    doc = APP.active_doc
    if not name.strip():
        raise DocumentError("give the view a name")
    if name.strip().lower() in ("front", "back", "left", "right", "top", "bottom", "isometric", "trimetric", "dimetric"):
        raise DocumentError(f"{name!r} is a standard view")
    doc._checkpoint()
    views = getattr(doc, "named_views", None)
    if views is None:
        views = doc.named_views = {}
    views[name.strip()] = {"q": [float(v) for v in quaternion], "t": [float(v) for v in target], "h": float(height),
                           "perspective": bool(perspective)}
    doc.dirty = True
    return {"named_views": views}


@command(category="view")
def delete_named_view(name: str) -> dict:
    """Delete a saved view."""
    doc = APP.active_doc
    views = getattr(doc, "named_views", {}) or {}
    if name not in views:
        raise DocumentError(f"no saved view {name!r}")
    doc._checkpoint()
    del views[name]
    doc.dirty = True
    return {"named_views": views}


@command(mutates=False, category="query")
def face_features() -> dict:
    """Which feature made each face of the part: {"Face3": "Boss-Extrude1", ...} (assemblies: empty)."""
    doc = APP.active_doc
    return {"faces": doc.face_features() if hasattr(doc, "face_features") else {}}


@command(mutates=False, category="query")
def measure_items(items: list[str | Vec3]) -> dict:
    """Measure: one item gives its size (face area, radius/diameter, edge length,
    vertex XYZ); two give the minimum distance, the centre distance of circles/cylinders (parallel cylinders:
    square to their axes), dX/dY/dZ and the angle in degrees between planar faces, straight edges and cylinder
    axes (an edge or axis against a face: from the face, 90 = perpendicular to it). Items: Face#/Edge# ids (Component/Face# in an assembly) or
    [x, y, z] vertices."""
    import numpy as _np
    got = [_measure_item(i) for i in items]
    out = {"items": [g[1] for g in got]}
    if len(got) == 2:
        (sa, ia), (sb, ib) = got
        out["distance"] = sa.distance_to(sb)
        ref = lambda i: i.get("center") or i.get("point")
        pa, pb = ref(ia), ref(ib)
        if pa and pb:
            d = _np.array(pb) - _np.array(pa)
            if ia.get("axis") and ib.get("axis"):  # (each centre is any point of its axis: leave out the way along)
                u = _np.array(ia["axis"]) / _np.linalg.norm(ia["axis"])
                if _np.linalg.norm(_np.cross(u, ib["axis"])) < 1e-9 * _np.linalg.norm(ib["axis"]):
                    d = d - u * float(d @ u)
            out["center_distance" if ("center" in ia or "center" in ib) else "point_distance"] = float(_np.linalg.norm(d))
            out["dx"], out["dy"], out["dz"] = (float(v) for v in d)
        da = ia.get("normal") or ia.get("direction") or ia.get("axis")
        db = ib.get("normal") or ib.get("direction") or ib.get("axis")
        if da and db:
            c = abs(float(_np.dot(da, db)) / (_np.linalg.norm(da) * _np.linalg.norm(db)))
            out["angle"] = math.degrees(math.acos(min(1.0, c)))
            if ("normal" in ia) != ("normal" in ib):  # a line against a face: the normal is square to the face
                out["angle"] = 90.0 - out["angle"]
            if c > 1 - 1e-9 and "normal" in ia and "normal" in ib:  # parallel planes: their separation
                out["normal_distance"] = abs(float(_np.dot(_np.array(list(sb.center())) - _np.array(list(sa.center())), da)))
    return out


def _step(d, which: Literal["undo", "redo"]) -> str | None:
    """Undo or redo in document `d`. The states it goes through hold the name the document had then: naming is not
    undone, so it stays (nor what an assembly's parts hold or which files they have: see core/sources.py). The
    drawing of another file comes back with that file. A step that changed the parts of an assembly is taken in them
    too; returns a warning when it was not."""
    name, local = d.name, getattr(d, "kind", "part") == "assembly" and not d.cloud
    coming = (d._undo if which == "undo" else d._redo)[-1:]
    parts, warning = [], None
    if local and coming:
        from openswx.commands.assembly import step_parts
        d.live_docs = APP.documents
        parts, warning = step_parts(d, coming[0], which)
    getattr(d, which)()
    if parts:
        (d._redo if which == "undo" else d._undo)[-1].parts = parts
    d.name = name
    if coming and hasattr(coming[0], "drawing_path"):
        _drawing_file(d, coming[0].drawing_path)
    return warning


@command(category="edit")
def undo() -> dict:
    """Undo the last change to the active document. In a cloud document (live collaboration) this takes back
    your own last change only, and is refused when someone has changed the same thing since. Saving and the name it
    gave the document are not undone. In an assembly this undoes the assembly's own steps: the parts keep their
    changes and files. Only a Hole Series is taken out of all its parts; when one of them was changed, closed or saved under
    another name since, the parts are left as they are and a `warning` says so."""
    alt = _S.redirected("undo", APP.active_doc) if _S.COMMAND_HOOKS else None
    if alt is not None:
        return alt
    d = APP.active_doc
    warning = _step(d, "undo")
    return {**d.summary(), **({"warning": warning} if warning else {})}


@command(category="edit")
def redo() -> dict:
    """Redo the last undone change."""
    alt = _S.redirected("redo", APP.active_doc) if _S.COMMAND_HOOKS else None
    if alt is not None:
        return alt
    d = APP.active_doc
    warning = _step(d, "redo")
    return {**d.summary(), **({"warning": warning} if warning else {})}


@command(category="edit")
def rebuild() -> dict:
    """Force a full rebuild (Ctrl+Q): the files of inserted parts are looked at again, whatever drive they are on. In an
    assembly, those of the inserted parts in its parts and subassemblies. Returns {rebuild: {seconds, errors}, model}."""
    d = APP.active_doc
    changed = d.dirty
    with slowdrives.every_file():
        out = d.rebuild()
    if getattr(d, "kind", "part") != "assembly":  # (an assembly says itself whether a component moved)
        d.dirty = changed  # (the part names the same files; session._mark_dirty finds what else is new)
    return {"rebuild": out, "model": d.summary()}


@command(category="edit")
def edit_feature(name: str, params: dict) -> dict:
    """Change parameters of an existing feature (merged into its current parameters), e.g.
    edit_feature('Boss-Extrude1', {'depth': 25}). The model rebuilds; invalid edits are rejected."""
    feat = APP.doc.find(name)
    stored = feat["params"].get("path")
    if feat["type"] != "insert_part" or params.get("path", stored) == stored:
        APP.doc.edit_feature(name, params)
        return APP.doc.summary()
    if getattr(_TL, "preview", False):
        raise DocumentError("a preview never reads files: it cannot change the file of an inserted part")
    _not_from_before(feat, params["path"])
    if _S.by_agent():
        _S._check_workspace("insert_part", params)  # (as if inserted: an agent stays in its workspace)
    with _given_file(params["path"]) as file:
        APP.doc.edit_feature(name, {**params, "path": file})
    _note_inserted(APP.doc.find(name))
    return {**APP.doc.summary(), **_warned(APP.doc.find(name))}


def _not_from_before(feat: dict, path) -> None:
    """A file is read for an inserted part when it is given now. One that the part had before, and that this session did not
    give, is given with Update from File."""
    if inserted.was_shown(APP.doc, feat, path) and not shares.gave_inserted(shares.whose(APP.doc), feat["id"], path):
        raise DocumentError(f"{feat['name']} had this file before and names another one now: to use this one, call "
                            f"update_inserted_part with path")


def _given_in_panel(feat: dict, path, path_was: str | None) -> None:
    """The file that Edit Feature sends for `feat` is given by the user when it is not the one the panel was opened with
    (path_was). A cloud part needs path_was to tell; in a local part nobody else changes the file."""
    if feat["type"] != "insert_part":
        raise DocumentError(f"{feat['name']} is not an inserted part any more: open Edit Feature again")
    if path == inserted.path_of(feat):
        return
    if path == path_was:
        raise DocumentError(f"the file of {feat['name']} was changed by someone else meanwhile: open Edit Feature again")
    if path_was is None:
        if not APP.doc.follows_files:
            raise DocumentError(f"to give {feat['name']} another file, open Edit Feature again or call update_inserted_part with path")
        _not_from_before(feat, path)


@command(category="edit", mcp=False)
def redefine_feature(name: str, command_name: str, args: dict, path_was: str | None = None) -> dict:
    """Re-define a feature using the creation command's arguments (used by the UI's Edit Feature).
    The command runs on a scratch copy to translate selections into parameters. path_was: of an inserted part, the file
    it had when the panel was opened ("": none); needed to give one in a cloud part another file."""
    meta = COMMANDS.get(command_name)
    linked = (meta is not None and meta["mutates"] and meta["category"] in _S.FEATURE_CATEGORIES
              and command_name in _S.FILE_ARGS)  # (Insert Part, Mirror Part: a feature that names a file)
    if not (_S.feature_command(command_name) or (linked and not getattr(_TL, "preview", False))):
        raise DocumentError(f"{command_name!r} cannot redefine a feature (only commands that make one can"
                            f"{'; and a preview never reads files' if linked else ''})")
    doc = APP.doc
    target = doc.find(name)
    if linked:
        _given_in_panel(target, args.get("path"), path_was)
    if linked and _S.by_agent():
        _S._check_workspace(command_name, args)  # (as if called itself: an agent stays in its workspace)
    if linked:
        was = target["params"].get("path")
        with _given_file(args.get("path"), was):
            out = _redefine(doc, target, name, command_name, args)
        if args.get("path") != was:
            _note_inserted(doc.find(name))
        return out
    return _redefine(doc, target, name, command_name, args)


def _redefine(doc, target: dict, name: str, command_name: str, args: dict) -> dict:
    scratch = PartDocument(doc.name)
    scratch.shares_once = doc.shares_once
    scratch._stands_in = doc  # (what the user gave for that one: shares.whose)
    scratch.load_dict(doc.to_dict())
    if target["type"] == "insert_part" and (inserted.KEY in target or not doc.follows_files):
        path, shape = inserted.path_of(target), target.get(inserted.KEY)
        if shape is None and args.get("path") == path:
            raise DocumentError(f"{name}: {inserted.not_stored(path)}")
        scratch.follows_files, scratch._known_shapes = False, {path: shape}  # (the same file: not read again)
    # selections resolve against the model as it was before this feature (e.g. Delete Face's faces are gone after it)
    idx = scratch.index(name)
    if scratch.rollback is None or scratch.rollback > idx:
        scratch.rollback = idx
        scratch.rebuild()
    key = APP.active
    APP.documents[key] = scratch
    was_preview = getattr(_TL, "preview", False)  # (itself previewed, by the Edit Feature panel: it stays one)
    _TL.preview = True
    try:
        COMMANDS[command_name]["fn"](**args)
        made = scratch.features[-1 if scratch.rollback is None else scratch.rollback - 1]
    finally:
        _TL.preview = was_preview
        APP.documents[key] = doc
    if target["type"] == "sketch":
        raise DocumentError("use the sketch tools to edit a sketch")
    params = made["params"]
    if command_name == "mirror_part" and target["type"] == "insert_part" and target["params"].get("mirror"):
        kept = ("op", "merge") if "rotation_deg" in args else ("op", "merge", "rotation")  # (not among its arguments)
        params = {**params, **{k: target["params"][k] for k in kept if k in target["params"]}}
    if command_name == target["type"] == "edge_flange" and "bend_line" in params:
        # Edit Feature rebuilds the visible parameters. Keep the imported end profiles on the same bend.
        old = target["params"]
        if all(old.get(key) == params[key] for key in ("reference", "sketch", "bend_line")):
            params = {**params, **{key: old[key] for key in ("relief", "solidworks") if key in old}}
    doc.edit_feature(name, params, replace=True, shape=made.get(inserted.KEY))
    return {**doc.summary(), **_warned(doc.find(name))}


@command(category="edit")
def delete_feature(name: str, delete_absorbed_sketch: bool = True) -> dict:
    """Delete a feature by name (e.g. 'Boss-Extrude1'). delete_absorbed_sketch=True (default) also deletes the
    sketch it absorbed (the sketch that defines it); False keeps the sketch. Returns what was removed."""
    removed = APP.doc.delete_feature(name, delete_absorbed_sketch)
    return {"removed": removed, "model": APP.doc.summary()}


@command(mutates=False, category="configurations")
def get_design_table() -> dict:
    """The part's design table: columns (dimension names such as 'D1@Sketch1' / 'Boss-Extrude1.depth', or
    '$STATE@Feature') and a row per configuration."""
    return APP.doc.get_design_table()


@command(category="configurations")
def apply_design_table(columns: list[str], rows: list[dict]) -> dict:
    """Design Table: rows [{'name': configuration, 'values': [cell per column]}] create or update
    configurations; '$STATE@Feature' cells are 'S' (suppressed) or 'U'; empty cells keep the base value."""
    made = APP.doc.apply_design_table(columns, rows)
    return {"created": made, "model": APP.doc.summary()}


@command(category="configurations")
def delete_design_table() -> dict:
    """Delete the design table; the configurations it made stay."""
    APP.doc.delete_design_table()
    return APP.doc.summary()


@command(category="edit")
def reorder_feature(name: str, after: str | None = None) -> dict:
    """Move a feature (with the sketches it consumes) in the FeatureManager to just after `after` (None: the
    top). Refused when the feature would come before something it references, or vice versa."""
    APP.doc.reorder(name, after)
    return APP.doc.summary()


@command(category="edit")
def add_folder(name: str, features: list[str]) -> dict:
    """FeatureManager Add to New Folder: group the given features under a folder (display only)."""
    APP.doc.add_folder(name, features)
    return APP.doc.summary()


@command(category="edit")
def remove_folder(name: str) -> dict:
    """Dissolve a FeatureManager folder; its features stay in the tree."""
    APP.doc.remove_folder(name)
    return APP.doc.summary()


@command(category="edit")
def rename_feature(name: str, new_name: str) -> dict:
    """Rename a feature; references from other features are updated."""
    APP.doc.rename(name, new_name)
    return APP.doc.summary()


@command(category="edit")
def suppress_feature(name: str, suppressed: bool = True, configuration: str | None = None) -> dict:
    """Suppress (or unsuppress) a feature in a configuration (default: the active one)."""
    APP.doc.set_suppressed(name, suppressed, configuration)
    return APP.doc.summary()


@command(category="equations")
def set_global_variable(name: str, expression: str | float) -> dict:
    """Create or change a global variable (Equations > Global Variables), e.g. ('width', 120) or
    ('half', '"width"/2'). Use it in equations as "width"."""
    APP.doc.set_variable(name, expression)
    return APP.doc.equations()


@command(category="equations")
def delete_global_variable(name: str) -> dict:
    """Delete a global variable."""
    APP.doc.delete_variable(name)
    return APP.doc.equations()


@command(category="equations")
def set_equation(target: str, expression: str) -> dict:
    """Drive a dimension with an equation (SOLIDWORKS syntax): target 'D1@Sketch1' (sketch dimension) or
    'D1@Boss-Extrude1' (feature dimension: extrude D1=depth, revolve D1=angle, fillet D1=radius, shell
    D1=thickness, hole D1=diameter/D2=depth, pattern D1=spacing/D2=count, plane D1=offset). Expression may
    use global variables and other dimensions in quotes, + - * / ^, sin/cos/tan (degrees), sqrt, min, max."""
    APP.doc.set_equation(target, expression)
    return APP.doc.equations()


@command(category="equations")
def clear_equation(target: str) -> dict:
    """Remove the equation driving a dimension (it keeps its current value)."""
    APP.doc.clear_equation(target)
    return APP.doc.equations()


@command(mutates=False, category="equations")
def get_equations() -> dict:
    """List global variables, equations and the current value of every named dimension (D#@Feature)."""
    return APP.doc.equations()


@command(category="configurations")
def add_configuration(name: str, copy_from: str | None = None, derived_from: str | None = None) -> dict:
    """Add a configuration (copying suppression states/overrides from `copy_from`, default the active one)
    and make it active. Parts: per-configuration feature suppression and dimension values. Assemblies:
    per-configuration component suppression (suppress_component) and mate values (edit_mate while the
    configuration is active). derived_from (parts): instead of a copy, a derived configuration - it follows
    that parent's suppression states and values wherever it has none of its own, and keeps following when
    the parent changes."""
    if derived_from is not None:
        if getattr(APP.active_doc, "kind", "part") != "part":
            raise DocumentError("derived configurations are for parts")
        APP.active_doc.add_configuration(name, derived_from=derived_from)
        return APP.active_doc.summary()
    APP.active_doc.add_configuration(name, copy_from)  # (parts and assemblies both have configurations)
    return APP.active_doc.summary()


@command(category="configurations")
def activate_configuration(name: str) -> dict:
    """Show a configuration (ConfigurationManager double-click)."""
    APP.active_doc.activate_configuration(name)
    return APP.active_doc.summary()


@command(category="configurations")
def delete_configuration(name: str) -> dict:
    """Delete a configuration (not Default)."""
    APP.active_doc.delete_configuration(name)
    return APP.active_doc.summary()


@command(category="configurations")
def set_configuration_value(configuration: str, target: str, value: float | str) -> dict:
    """Override a dimension in one configuration, e.g. ('Long', 'D1@Boss-Extrude1', 80)."""
    APP.doc.set_configuration_value(configuration, target, value)
    return APP.doc.summary()


@command(mutates=False, category="document")
@says_part_warnings
def export_bom(path: str) -> dict:
    """Export the active assembly's bill of materials as CSV (item, part number, description, quantity)."""
    import csv
    rows = _S.assembly_bom()["bom"]
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["ITEM NO.", "PART NUMBER", "DESCRIPTION", "QTY."])
        for r in rows:
            w.writerow([r["item"], r["part_number"], r["description"], r["qty"]])
    return {"path": path, "rows": len(rows)}


@command(category="edit")
def rollback(to_feature: str | None = None) -> dict:
    """Move the rollback bar to just below `to_feature`; omit to roll forward to the end."""
    APP.doc.rollback_to(to_feature)
    return APP.doc.summary()


@command(category="edit")
def set_material(name: str, density_kg_m3: float | None = None, properties: dict | None = None) -> dict:
    """Assign a material. Library names (see list_materials, e.g. 'AISI 1020', '6061-T6 (SS)', 'ABS') bring
    their density, elastic modulus, Poisson ratio, strengths and colour; any other name needs a density.
    properties overrides any of: elastic_modulus, poisson, yield_strength, tensile_strength (MPa),
    thermal_conductivity, specific_heat, color."""
    APP.doc.set_material(name, density_kg_m3, properties)
    return APP.doc.summary()


@command(category="document")
def save_custom_material(name: str, properties: dict) -> dict:
    """Save a material to the user's Custom Materials library (kept across documents): density (kg/m^3)
    is required; elastic_modulus, poisson, yield_strength, tensile_strength, thermal_conductivity,
    specific_heat, color optional. A custom material of that name is replaced, by the user only when agents have a
    workspace."""
    from openswx.core.materials import custom_materials
    from openswx.core.materials import save_custom_material as _save
    if name.strip().lower() in {n.lower() for n in custom_materials()}:
        _S.only_the_user("save_custom_material", f"there is a custom material {name.strip()!r} already, and an agent with a workspace may not replace it")
    try:
        return {"material": _save(name, properties)}
    except ValueError as exc:
        raise DocumentError(str(exc)) from exc


@command(category="document")
def delete_custom_material(name: str) -> dict:
    """Remove a material from the Custom Materials library. An agent with a workspace cannot: the user does it."""
    _S.only_the_user("delete_custom_material", "an agent with a workspace may not delete a custom material")
    from openswx.core.materials import delete_custom_material as _del
    try:
        _del(name)
    except ValueError as exc:
        raise DocumentError(str(exc)) from exc
    return {"deleted": name}


@command(mutates=False, category="query")
def list_materials(category: str | None = None) -> dict:
    """The material library: density (kg/m^3), elastic modulus/yield/tensile strength (MPa), Poisson ratio,
    thermal conductivity (W/m K) and default colour, grouped by category."""
    from openswx.core.materials import library
    lib = library()
    return {n: m for n, m in lib.items() if category is None or m["category"].lower() == category.lower()}


@command(category="edit")
def set_appearance(color: str | None, target: Literal["part", "feature", "face"] = "part",
                   feature: str | None = None, face: str | None = None) -> dict:
    """Appearance: colour ('#rrggbb', or null to clear) the whole part, a feature's faces (`feature`) or one
    face (`face` 'FaceN'). Face colours beat feature colours, which beat the part colour."""
    doc = APP.doc
    ref = feature if target == "feature" else _face(doc, face) if target == "face" and face else None
    if target != "part" and ref is None:
        raise DocumentError(f"give the {target} to colour")
    doc.set_appearance(color, target, ref)
    return doc.summary()


@command(category="edit")
def set_custom_property(name: str, value: str | None) -> dict:
    """File > Properties: set a custom property (e.g. 'Description', 'PartNo', 'Author'); value null deletes
    it. Drawings use Description/PartNo/Author in the title block and BOM."""
    doc = APP.doc
    doc._checkpoint()
    if value is None:
        doc.properties.pop(name, None)
    else:
        doc.properties[name] = str(value)
    doc.revision += 1
    return {"properties": doc.properties}


@command(category="edit")
def set_units(units: Literal["mm", "cm", "m", "in", "ft"]) -> dict:
    """Document units (display in the UI and drawings). The API always takes and returns millimetres."""
    doc = APP.doc
    doc._checkpoint()
    doc.units = units
    doc.revision += 1
    return doc.summary()


@command(mutates=False, category="query")
def parent_child(name: str) -> dict:
    """Parent/Child relationships of a feature: the features it references (parents) and the features that
    reference it (children)."""
    doc = APP.doc
    feat = doc.find(name)
    names = {f["name"] for f in doc.features}

    def refs(v) -> set[str]:
        if isinstance(v, str):
            base = v.split("/")[0]
            return {base} if base in names else set()
        if isinstance(v, dict):
            return set().union(*(refs(x) for x in v.values())) if v else set()
        if isinstance(v, (list, tuple)):
            return set().union(*(refs(x) for x in v)) if v else set()
        return set()
    parents = sorted(refs(feat["params"]) - {feat["name"]}, key=doc.index)
    children = [f["name"] for f in doc.features if f is not feat and feat["name"] in refs(f["params"])]
    return {"feature": feat["name"], "parents": parents, "children": children}


@command(mutates=False, category="query")
def get_view_image(view: Literal["isometric", "front", "back", "top", "bottom", "left", "right", "trimetric"] = "isometric",
                   width: int = 800, height: int = 600, show_edges: bool = True) -> dict:
    """Render the active part to a PNG (base64) from a standard view, for visual checks."""
    from openswx.analysis.render import render_png
    png = render_png(APP.doc, view=view, width=width, height=height, edges=show_edges)
    import base64
    return {"png_base64": base64.b64encode(png).decode(), "view": view, "width": width, "height": height}
