"""Helpers the command modules share: selection specs, foreign-file readers, drawing and simulation edits."""
from __future__ import annotations

import functools
import copy
import logging
import math
import re
import tempfile
import time
import weakref
import zipfile
from contextlib import contextmanager, nullcontext
from pathlib import Path

from openswx.core import inserted, integrals
from openswx.core.assembly import NO_BODY, NO_SOLIDS
from openswx.core.document import DocumentError, PartDocument
from openswx.core.features import encode_shape
from openswx.core.geom import edge_ref, face_ref
from openswx.system import shareask, shares, slowdrives

_LOG = logging.getLogger("openswx")
NO_MEMORY = ("not enough memory to solve this mesh: use a larger element_size, or mesh='voxel' when small holes and rounds make the "
             "tetrahedral mesh fine")


def _face(doc: PartDocument, sel) -> dict:
    """Accept 'Face3' (from get_topology) or a reference dict."""
    if isinstance(sel, dict):
        return sel
    if doc.body is None:
        raise DocumentError("the part has no body yet")
    faces = doc.body.faces()
    if not re.fullmatch(r"(Face)?\d+", str(sel)):  # a persistent name from get_topology ('Boss-Extrude1:cap+')
        from openswx.core.naming import find_face
        hit = find_face(doc.body, str(sel))
        if hit is None:
            raise DocumentError(f"unknown face {sel!r}; call get_topology for current face ids and names")
        return face_ref(hit, doc.body)
    try:
        return face_ref(faces[int(str(sel).replace("Face", ""))], doc.body)
    except (ValueError, IndexError):
        raise DocumentError(f"unknown face {sel!r}; call get_topology for current face ids") from None


def _edge(doc: PartDocument, sel) -> dict:
    if isinstance(sel, dict):
        return sel
    if doc.body is None:
        raise DocumentError("the part has no body yet")
    edges = doc.body.edges()
    if "|" in str(sel):  # a persistent name from get_topology: the two faces the edge lies between
        from openswx.core.naming import find_edge
        hit = find_edge(doc.body, str(sel).split("|"))
        if hit is None:
            raise DocumentError(f"unknown edge {sel!r}; call get_topology for current edge ids and names")
        return edge_ref(hit, doc.body)
    try:
        return edge_ref(edges[int(str(sel).replace("Edge", ""))], doc.body)
    except (ValueError, IndexError):
        raise DocumentError(f"unknown edge {sel!r}; call get_topology for current edge ids") from None


def _is_edge_sel(s) -> bool:
    """'Edge7', or an edge's persistent name ('faceA|faceB')."""
    return isinstance(s, str) and (s.startswith("Edge") or "|" in s)


def _is_face_sel(s) -> bool:
    """'Face3', or a face's persistent name ('Boss-Extrude1:cap+': feature, colon, what made the face)."""
    return isinstance(s, str) and not _is_edge_sel(s) and (s.startswith("Face") or ":" in s)


def _plane_spec(doc: PartDocument, plane):
    if _is_face_sel(plane):
        return _face(doc, plane)
    return plane


def _axis_spec(doc: PartDocument, axis):
    """An axis or direction as given: an edge or face reference (a sketch line by label, `Sketch1/Line3`, is
    stored by id by PartDocument._stored_refs)."""
    if _is_edge_sel(axis):
        return _edge(doc, axis)
    if _is_face_sel(axis):
        return _face(doc, axis)
    return axis


def _dim_id(dim: str) -> tuple[str | None, str]:
    if "@" in dim:
        d, sk = dim.split("@", 1)
        return sk, d
    return None, dim


def _sw_properties(doc, info: dict, streams: dict, config: int | None = None) -> None:
    """Carry a SOLIDWORKS file's summary and custom properties (docProps) over as custom properties, and the material and
    colours saved for its configuration `config` (default: the active one), without replacing any the document already
    has. Who last saved the file is left out."""
    from openswx.exchange.sw_appearance import apply_appearance
    skip = {"lastmodifiedby", "last saved by", "revision", "totaltime"}
    for k, v in (info.get("properties") or {}).items():
        if isinstance(v, (str, int, float)) and str(v).strip() and k.lower() not in skip and k not in doc.properties:
            doc.properties[str(k)] = str(v)
    apply_appearance(doc, streams, config)
    doc.dirty = False


def _history_key(path: str, config: int | None, kind: str = "sldprt-history") -> str | None:
    """Where what was rebuilt of a part's configuration is kept: under its id also when none is asked for, so a part
    and an assembly that uses it share it."""
    from openswx.exchange.sldprt import active_configuration
    from openswx.system import cache
    return cache.key(path, kind, active_configuration(path) if config is None else config)


def _rebuilt_history(path: str, config: int | None = None):
    """Share the isolated rebuild and its content cache across part and assembly imports."""
    from openswx import session as S
    from openswx.exchange.sw_rebuild import RebuildError, rebuild_isolated
    from openswx.system import cache, jobs

    key = _history_key(path, config)
    hit = cache.get_json("history", key)
    if hit is not None and ("at" not in hit or _recent(hit["at"])):
        if not hit.get("ok"):
            raise RebuildError(hit["error"])
        jobs.progress(None, "loading the history rebuilt before")
        return hit["data"], hit["report"]

    def progress(fraction, message):
        jobs.progress(fraction, f"rebuilding {message}" if message and fraction is not None else message)

    try:
        with S.unlocked():
            data, report = rebuild_isolated(path, config=config, progress=progress)
    except RebuildError as exc:
        if not re.search(r"took longer|crashed", str(exc)):
            cache.put_json("history", key, {"ok": False, "error": str(exc),
                                            **({"at": time.time()} if getattr(exc, "sheet_unfinished", False) else {})})
        raise
    # (without the sheet metal features only by chance, a crash or too little time: they are tried again another day)
    cache.put_json("history", key, {"ok": True, "data": data, "report": report,
                                    **({"at": time.time()} if report.get("sheet_unfinished") else {})})
    return data, report


SHEET_ASSEMBLY_TIME = 300.0  # seconds that opening one assembly may spend on the sheet metal features of its components
SHEET_PART_TIME = 60.0  # and on those of one part
SHEET_RETRY = 86400.0  # seconds after which a part that crashed the kernel or ran out of time is tried again


def _recent(at: float) -> bool:
    return 0 <= time.time() - at < SHEET_RETRY


class _KeepStored(Exception):
    """A component stays as its stored body. The text says why, without file names or paths."""


class _OutOfSheetTime(_KeepStored):
    """... because the assembly's time ran out, not the part's own."""


class _SheetWork:
    """The sheet metal features of an assembly's components, while it opens: the time left for them and what to say."""

    def __init__(self):
        self.left = SHEET_ASSEMBLY_TIME
        self.late: list[str] = []
        self.kept: list[str] = []

    def component(self, name: str, part: PartDocument, path: str, config: int | None, progress) -> PartDocument:
        """`part` with its flanges and cuts, or as it is when they cannot be had."""
        from openswx.system import jobs
        name, began = shareask.shown(name), time.monotonic()
        try:
            if self.left <= 0:
                raise _OutOfSheetTime
            return _sheet_component(part, path, config, min(SHEET_PART_TIME, self.left), progress)
        except jobs.Cancelled:
            raise
        except _OutOfSheetTime:
            self.late.append(name)
        except Exception as exc:
            _LOG.debug("sheet metal features not rebuilt", exc_info=True)
            why = str(exc) if isinstance(exc, _KeepStored) else "its features could not be used"
            self.kept.append(f"{name}: using the stored sheet metal body ({why})")
        finally:
            self.left -= time.monotonic() - began
        return part

    def notes(self) -> list[str]:
        late = [_said_of(self.late, "shown with the stored sheet metal body, because the time for rebuilding sheet metal "
                                    "features ran out")] if self.late else []
        return self.kept[:5] + ([f"and {len(self.kept) - 5} more"] if len(self.kept) > 5 else []) + late


def _sheet_history(path: str, config: int | None, limit: float, progress):
    """(data, report) of a part's sheet metal history, made within `limit` seconds. What comes out is kept with the
    histories of parts; that there is none is kept apart, since the part may still open with another history. A refusal
    holds for as long as the file is the same. Running out of time or crashing can be chance: that holds for SHEET_RETRY,
    and running out of time only until there is more of it. A cancelled rebuild leaves nothing."""
    from openswx import session as S
    from openswx.exchange.sw_rebuild import RebuildError, rebuild_isolated
    from openswx.exchange.sw_rebuild.sheet import NOT_MATCHED
    from openswx.system import cache

    done = _history_key(path, config)
    hit = cache.get_json("history", done)
    if hit is not None and hit.get("ok") and hit["report"].get("flat_pattern"):
        progress(None, "loading the features rebuilt before")
        return hit["data"], hit["report"]
    key = _history_key(path, config, "sldprt-sheet")
    no = cache.get_json("sheet", key)
    if no is None or not (no["final"] or (_recent(no["at"]) and limit <= no["limit"])):
        try:
            with S.unlocked():
                data, report = rebuild_isolated(path, config=config, timeout=limit, progress=progress, sheet_only=True)
            if report.get("flat_pattern"):
                if _history_key(path, config) == done:  # (the file was not replaced meanwhile)
                    cache.put_json("history", done, {"ok": True, "data": data, "report": report})
                return data, report
            raise RebuildError(NOT_MATCHED)
        except RebuildError as exc:
            final, late = NOT_MATCHED in str(exc), "took longer" in str(exc)
            no = {"final": final, "at": time.time(), "limit": limit if late else SHEET_PART_TIME,
                  "why": NOT_MATCHED if final else f"it took longer than {limit:g} s" if late else "its rebuild failed"}
            if _history_key(path, config) == done:
                cache.put_json("sheet", key, no)
    raise (_KeepStored if no["limit"] >= SHEET_PART_TIME else _OutOfSheetTime)(no["why"])


def _sheet_component(part: PartDocument, path: str, config: int | None, limit: float, progress) -> PartDocument:
    """`part` with sheet features that match the component's saved configuration. The rebuild compared them point by
    point with the body in the file. Here, where the user waits, a few exact measures tell whether what came back is
    still that body: the file can have been replaced since its features were rebuilt."""
    from openswx.exchange.sw_rebuild.sheet import check_measures

    data, _ = _sheet_history(path, config, limit, progress)
    doc = PartDocument()
    doc.load_dict(data)
    if any(state.get("status") == "error" for state in doc.state.values()):
        raise _KeepStored("its features do not regenerate")
    try:
        check_measures(doc.body, part.body)
    except ValueError as exc:
        raise _KeepStored("its features give another body than the one stored") from exc
    doc.name, doc.origin = part.name, part.origin
    return doc


def _open_sldasm_native(p: Path, *, history: bool = True):
    """A SOLIDWORKS assembly as an openswx assembly without SOLIDWORKS, in the configuration it was saved in: the
    component tree from the file's XML summary, each part's B-rep from its embedded Parasolid data (the component's
    configuration), placed at its saved position, then the mates. Returns (assembly, notes, failed): failed lists
    "component: why" for each component that could not be opened; `import_warning` of the assembly's summary says in a
    sentence what is not as in the file. In a job, progress names the component being read (N of M)."""
    from openswx.exchange.sldprt import Embedded, assembly_tree
    from openswx.session import agent_workspace
    tree = shareask.tree_of(p) or assembly_tree(str(p), within=agent_workspace())
    with tempfile.TemporaryDirectory(prefix="openswx-assembly-") as scratch:  # (for the documents stored inside others)
        asm, notes, failed = _assemble(p, tree, Embedded(Path(scratch)), history)
    asm.name = APP.free_name(asm.name)
    APP.documents[asm.name] = asm
    APP.active = asm.name
    return asm, notes, failed


# what is said of a component that is not shown as in the file: the kind, its mark in the tree, how many have it
OTHER_SHOWN = "Another configuration is shown"
_IMPORT_ISSUES = {"no_body": (NO_BODY, "without a stored body"),
                  "surfaces": (NO_SOLIDS, "with surfaces only"),
                  "invalid": ("Invalid solid geometry", "with a solid that fails its check"),
                  "other": (OTHER_SHOWN, "shown in another configuration, the only one stored"),
                  "cut": ("An assembly cut is missing", "shown whole, because a cut made in the assembly could not be read")}


def _assemble(p: Path, tree: dict, embedded, history: bool):
    """The assembly `tree` (see sldprt.assembly_tree) of the file `p`; `embedded` unpacks its virtual components."""
    from scipy.spatial.transform import Rotation
    from openswx.core import partnames, sources
    from openswx.core.assembly import AssemblyDocument, Component
    from openswx.system import jobs
    asm = AssemblyDocument(p.stem)
    asm.live_docs = APP.documents
    if tree["configuration"] and tree["configuration"] not in asm.configurations:
        asm.add_configuration(tree["configuration"])
    parts, origins, placed, failed, hidden = {}, {}, {}, [], []
    sheets = _SheetWork() if history else None
    marked: dict[str, list[str]] = {k: [] for k in _IMPORT_ISSUES}
    comps = [c for c in tree["components"] if not c["suppressed"]]
    cuts, not_cut = _assembly_cuts(p, tree, embedded)
    for i, c in enumerate(comps):
        name = c["name"]
        jobs.progress(i / len(comps), f"reading component {name} ({i + 1} of {len(comps)})")
        if c["type"] != "PART" or not c["path"] or c["error"]:
            why = f" ({c['not_looked_at']})" if c["not_looked_at"] else ""
            failed.append(f"{name}: {c['error'] or ('file not found: ' + str(c['named']) + why if not c['path'] else 'not a part')}")
            continue
        cut = cuts.get(name)
        key = (c["path"], c["virtual"], c["configuration"], c["configuration_id"], c["linked_configuration"], cut and cut[:2])
        if key not in parts:
            try:
                def step(fraction, message, at=i, what=f"reading component {name} ({i + 1} of {len(comps)})"):
                    jobs.progress(None if fraction is None else (at + fraction) / len(comps), f"{what}: {message}" if message else None)
                parts[key] = _component_part(c, embedded, cut, sheets, step)
                if (c["path"], c["virtual"]) not in origins:  # (not of the file its body was unpacked to)
                    origins[c["path"], c["virtual"]] = sources.origin_of(c["path"], c["virtual"])
            except jobs.Cancelled:
                raise
            except Exception as exc:
                failed.append(f"{name}: {str(exc).strip() or 'its geometry could not be built'}")
                parts[key] = None
                continue
        if parts[key] is None:
            failed.append(f"{name}: {Path(c['stored_path'].replace(chr(92), '/')).name} could not be read (as above)")
            continue
        source, config, data, issues, size = parts[key]
        # placed directly (Euler angles lose information at gimbal lock), and all of them before anything is solved
        # (the parts' colours of single faces, a list as long as the part has faces, are never changed in place: not copied)
        own = copy.deepcopy(data, {id(item): item for item in data["appearance"]["faces"]})
        comp = Component(name, own, None, [*Rotation.from_matrix(c["rotation"]).as_rotvec(), *c["translation"]], True)
        comp.source.holder = weakref.ref(asm)
        comp.source.origin, comp.source.at = origins[c["path"], c["virtual"]]
        comp.source.size = size
        if c["exclude_from_bom"]:
            comp.raw["exclude_from_bom"] = True
        if c["configuration"]:
            comp.raw["source_configuration"] = c["configuration"]
        for kind in issues:
            marked[kind].append(name)
        if issues:
            comp.raw["import_issue"] = ". ".join(_IMPORT_ISSUES[k][0] for k in issues)
        if c["hidden"]:
            hidden.append(name)
        asm.components.append(comp)
        if "no_body" not in issues:
            placed[name] = (source, config)
    if not placed:
        why = failed[:3] or [f"{n}: no stored body" for n in marked["no_body"][:3]]
        raise DocumentError("no component could be read" + (f" ({'; '.join(why)})" if why else ""))
    if hidden:
        asm.save_display_state("Imported", hidden)
    partnames.settle(asm)
    asm.evaluate()
    jobs.progress(1.0, "reading the mates")
    notes, all_mates, held = _import_sldasm_mates(asm, p, placed, tree["configuration_id"])
    asm._undo.clear()  # (opening is no step to undo)
    asm.dirty = True
    said = [f"{len(failed)} of {len(comps)} components could not be opened and are left out: "
            + "; ".join(failed[:5]) + (f"; and {len(failed) - 5} more" if len(failed) > 5 else "")] if failed else []
    said += [_said_of(names, _IMPORT_ISSUES[k][1]) for k, names in marked.items() if names]
    said += tree["notes"] + not_cut + ([] if all_mates else notes[:1])
    if held:
        said.append(_said_of(held, "kept fixed, because solving the mates would move parts"))
    if said:
        asm._extra = {**getattr(asm, "_extra", {}), "import_warning": ". ".join(said)}
    return asm, tree["notes"] + not_cut + (sheets.notes() if sheets else []) + notes, failed


def _said_of(names: list[str], what: str) -> str:
    return (f"{len(names)} {'component is' if len(names) == 1 else 'components are'} {what}: {', '.join(names[:5])}"
            f"{f' and {len(names) - 5} more' if len(names) > 5 else ''}")


def _surfaces_left_out(doc) -> dict:
    """What the reply of a command that uses the solids of the document `doc` says of an assembly's components that are
    made of surfaces only."""
    names = [n for n, _ in doc.surface_shapes()] if getattr(doc, "kind", "part") == "assembly" else []
    return {"warning": _said_of(names, "left out, having surfaces and no solid")} if names else {}


def _assembly_cuts(p: Path, tree: dict, embedded) -> tuple[dict, list[str]]:
    """What the cuts made in the assembly `p` and its subassemblies leave of their own components, {component: (file of the
    assembly, stream, what it holds or None)}, and what to say of cuts that are not shown. Each file is read once, and only one
    whose tree says that it has cuts."""
    from openswx.exchange.sldprt import assembly_cuts, cut_streams
    from openswx.system import jobs
    owners = {s["name"]: s for s in tree["subassemblies"] if s["cuts"] and not s["suppressed"]}
    if tree["cuts"]:
        owners[""] = {"path": str(p), "virtual": (), "configuration_id": tree["configuration_id"]}
    held: dict[str, dict] = {}  # assembly -> {(id, name in it): component}
    gone, out_of_scope = set(), set()  # (id, name in its assembly) of suppressed components; names of those no cut may go through
    for c in tree["components"] if owners else ():
        owner, _, name = c["name"].rpartition("/")
        if c["id"] is None:
            continue
        if owner in owners and c["type"] == "PART":
            held.setdefault(owner, {})[c["id"], name] = c["name"]
            if not c["in_scope"]:
                out_of_scope.add(c["name"])
        if c["suppressed"]:
            gone.add((c["id"], name))
    wanted: dict[tuple, dict] = {}  # (file, virtual documents) -> {configuration: all that is asked of it}
    for owner, o in owners.items():
        wanted.setdefault((o["path"], o["virtual"]), {}).setdefault(o["configuration_id"], set()).update(held.get(owner, ()))
    read, why, unused = {}, {}, {}
    for (path, virtual), configs in wanted.items():
        jobs.progress(None, "reading the cuts made in the assembly")
        try:
            if path is None:
                raise ValueError("its file was not found")
            source = embedded.file(path, virtual)
            streams = embedded.read(source)
            stored = cut_streams(streams)
        except (OSError, ValueError) as exc:
            why.update({(path, virtual, config): str(exc) for config in configs})
            continue
        for config, instances in configs.items():
            jobs.progress(None)
            key = (path, virtual, config)
            try:
                if config is None or config < 0:
                    raise ValueError("its configuration is not known")
                bodies, left = assembly_cuts(streams, config, instances, gone, stored)
                embedded.held.take(sum(len(data) for _, data in bodies.values() if data is not None))
                unused[key] = left
                read[key] = {k: (source, *v) for k, v in bodies.items()}
            except ValueError as exc:
                why[key] = str(exc)
        del streams
    out, notes = {}, []
    for owner, o in owners.items():
        key, called = (o["path"], o["virtual"], o["configuration_id"]), shareask.shown(owner or p.name)
        if key in why:
            notes.append(f"the cuts made in {called} are not shown: {o.get('not_looked_at') or why[key]}")
        if unused.get(key):
            notes.append(f"{called} has cuts through {unused[key]} more {'part' if unused[key] == 1 else 'parts'}, for example in a "
                         f"subassembly, that could not be matched and are not shown")
        parts = held.get(owner, {})
        out.update({parts[k]: v for k, v in read.get(key, {}).items()
                    if k in parts and (v[2] is not None or parts[k] not in out_of_scope)})
    return out, notes[:5] + ([f"and in {len(notes) - 5} more"] if len(notes) > 5 else [])


def _component_part(c: dict, embedded, cut: tuple | None, sheets: _SheetWork | None,
                    progress) -> tuple[str, int | None, dict, list[str], str | None]:
    """(the file its faces are named in, the configuration shown, what an assembly keeps of the part, what is not as in the
    file: keys of _IMPORT_ISSUES, the name of its size) for the component `c` of `sldprt.assembly_tree`. cut: what a cut in
    an assembly leaves of it (`_assembly_cuts`); where that cannot be read, the part is shown as its own file has it.
    sheets: rebuilds sheet metal features and tells progress(fraction, message) how far it is; None: stored bodies only."""
    from openswx.exchange.sldprt import EmptyPartition, component_configuration, file_properties, size_name
    source = embedded.file(c["path"], c["virtual"])
    part = PartDocument(Path(c["stored_path"].replace(chr(92), "/")).stem if c["virtual"] else Path(c["path"]).stem)
    streams, config, body, issues = embedded.read(source), None, None, []
    wanted = [(c["configuration"], c["configuration_id"]), c["linked_configuration"]]
    try:
        config, other = component_configuration(streams, wanted)
        body = _cut_body(part, cut, embedded, Path(source).name) if cut is not None else None
        if cut is not None and body is None:
            issues.append("cut")
        if body is None:
            _import_file(part, source, config, surfaces=True)
    except EmptyPartition:  # (it is in the assembly all the same: in its tree and its bill of materials)
        issues.append("no_body")
    else:
        if part.body is None:
            raise DocumentError("no geometry")
        if other:
            issues.append("other")
        if not part.body.solids():
            issues.append("surfaces")
        elif not part.body.is_valid:
            issues.append("invalid")
    # A cut body belongs to its occurrence. The part's own history would put the removed material back.
    if sheets is not None and cut is None and not issues:
        from openswx.exchange.sldprt import configurations
        from openswx.exchange.sw_rebuild.sheet import flat_pattern
        if flat_pattern(configurations(source, streams), config) is not None:
            part = sheets.component(c["name"], part, source, config, progress)
    _sw_properties(part, {"properties": file_properties(streams)}, streams, config)
    return body or source, config, part.to_dict(), issues, size_name(streams, wanted)


def _cut_body(part, cut: tuple, embedded, source: str) -> str | None:
    """Give `part` the body of `cut` and return the file that has it, or None when it could not be read. source: the
    part's file, as its Imported feature names it."""
    from openswx.system import jobs
    if cut[2] is None:
        return None
    try:
        file = embedded.cut(cut[1], cut[2])
        feature = _import_file(part, file)
    except jobs.Cancelled:
        raise
    except Exception:  # (said of the component, which is shown without the cut)
        _LOG.debug("cut body not read: %s", cut[1], exc_info=True)
        return None
    feature["params"]["source"] = source
    return file


# mm, and 0.001 of a turned axis (0.06 degrees). Where the mates hold as saved, solving still shifts a part a little along what they
# leave free. That is no reason to fix it: it may be anywhere there. 0.1 mm is the medium general tolerance of the smallest
# parts (ISO 2768-1), so nobody can take it for a move. In the samples such shifts are at most 0.04, and the next is 1.3,
# where a part slides or turns to another place.
DRIFT = 0.1
# One solve ends where the mates hold, and the next one can start from there and go on, also far after a tiny step. So it is
# solved until a round moves nothing at all (in the samples the 2nd to the 4th), this many times at most.
SETTLE_ROUNDS = 10


def _import_sldasm_mates(asm, p: Path, placed: dict, config: int = 0) -> tuple[list[str], bool, list[str]]:
    """Rebuild the mates of the configuration `config`; returns (what to say of them, whether all were imported, the
    components kept fixed because solving would move parts).
    A mated entity is named in the file by a face (its SOLIDWORKS face id:
    FACE_ID_2001 attributes in the part's Parasolid data, matched to the component's face by position), a
    component reference plane / origin, or nothing (the assembly's own planes / origin,
    in a mate that names one component only). Mates on edges and
    vertices name a face too, so the face's straight edges and vertices are candidates as well; the saved
    positions satisfy every mate, so the first candidate pair (in the order the file's entity hint suggests)
    on which the mate holds there is taken. Distance / angle values are measured there; for edges and vertices
    the value must be one of the numbers in the mate's record (several edges of a face can hold a distance).
    Mated components are then freed (all but the first) unless solving would move one visibly (DRIFT)."""
    import itertools
    import math
    import numpy as np
    from openswx.core.assembly import ASSEMBLY, _mate_residual, plane_ref
    from openswx.core.geom import edge_ref, face_ref
    from openswx.exchange.sldprt import assembly_mates, face_geometry, match_face_ref, part_face_ids
    from openswx.system import jobs
    try:
        mates = assembly_mates(str(p), config)
    except jobs.Cancelled:
        raise
    except Exception as exc:
        return [f"mates not read: {exc}"], False, []
    notes, ids_cache, done = [], {}, 0
    frame = asm.component(ASSEMBLY)
    SUPPORTED = ("coincident", "concentric", "parallel", "perpendicular", "distance", "angle", "tangent")

    def local_face(ref):
        key = placed[ref["component"]]
        if key not in ids_cache:
            ids_cache[key] = part_face_ids(*key, body=asm._local_body(asm.component(ref["component"])))
        hit = None
        for numbers, derived in [(ref["numbers"], ref["derived"]), *ref["previous"]]:
            faces = ids_cache[key]
            if derived is not None:  # (55: a face made from another one, by the feature that follows)
                faces = [f for f in faces if f["ids"][:2] == [55, derived]]
            if (hit := match_face_ref(faces, numbers)) is not None:
                break
        hit = face_geometry(hit) if hit is not None else None
        if hit is None:
            return None
        c0 = np.array(hit["center"])
        best, bd = None, 1e-3
        for f in asm._local_body(asm.component(ref["component"])).faces():
            fc = f.center()
            d = float(np.linalg.norm(np.array([fc.X, fc.Y, fc.Z]) - c0))
            if d < bd:
                best, bd = f, d
        return best

    def origin(comp):
        return ({"component": comp.name, "vertex": [0.0, 0.0, 0.0]}, (comp, "vertex", np.zeros(3), np.zeros(3), 0.0))

    def std_plane(comp, nm):
        pr = plane_ref(nm)
        if pr is None:
            return None
        return ({"component": comp.name, "plane": pr}, (comp, "plane", np.array(pr["point"], float), np.array(pr["normal"], float), 0.0))

    def candidates(ref):
        """(mate entity reference, entity as the solver sees it) for what a SOLIDWORKS reference may name."""
        name = ref["component"]
        comp = asm.component(name)
        if ref["kind"] == "unread":
            return []
        if ref["kind"] == "refgeom":
            nm = ref.get("name", "")
            if nm.lower().startswith("origin"):
                return [origin(comp)]
            got = std_plane(comp, nm)
            return [got] if got else []
        face = local_face(ref)
        if face is None:
            return []
        body = asm._local_body(comp)
        out = {"face": [], "line": [], "point": []}
        fref = {"component": name, "face": face_ref(face, body)}
        try:
            out["face"].append((fref, asm._resolve_entity(comp, fref)))
        except Exception:  # (a face that is neither planar nor cylindrical)
            pass
        seen = []
        for e in face.edges():
            if e.geom_type.name.lower() == "line":
                q, d = e.position_at(0.5), e.tangent_at(0.5)
                out["line"].append(({"component": name, "line": edge_ref(e, body)},
                                    (comp, "line", np.array([q.X, q.Y, q.Z]), np.array([d.X, d.Y, d.Z]), 0.0)))
            for v in e.vertices():
                pt = np.array([v.X, v.Y, v.Z])
                if not any(np.allclose(pt, s, atol=1e-9) for s in seen):
                    seen.append(pt)
                    out["point"].append(({"component": name, "vertex": [float(x) for x in pt]}, (comp, "vertex", pt, np.zeros(3), 0.0)))
        hint = ref.get("entity", "face")
        return [c for k in [hint] + [k for k in ("face", "line", "point") if k != hint] for c in out[k]]

    assembly_side = [std_plane(frame, n) for n in ("Front", "Top", "Right")] + [origin(frame)]

    def listed(v, numbers, scale):  # a measured value among the record's numbers
        return any(abs(abs(v) * scale - abs(n)) <= 1e-9 * max(1.0, abs(n)) for n in numbers)

    def fit(typ, ca, cb, numbers):
        """(type, value, aligned, entity a, entity b, value confirmed) when the mate holds, else None."""
        (_ra, ea), (_rb, eb) = ca, cb
        Pa, Na = ea[0].to_world(ea[2]), ea[0].dir_to_world(ea[3])
        Pb, Nb = eb[0].to_world(eb[2]), eb[0].dir_to_world(eb[3])
        faces_only = {ea[1], eb[1]} <= {"plane", "axis"}
        value, aligned, sure = None, bool(np.dot(Na, Nb) > 0), True
        if faces_only:
            if typ == "coincident" and ea[1] == eb[1] == "axis":
                typ = "concentric"  # coincident cylindrical faces: same axis (and radius)
            if typ in ("coincident", "distance", "parallel") and ea[1] == eb[1] == "plane" and abs(float(np.dot(Na, Nb))) < 1 - 1e-6:
                return None  # (non-parallel faces: the mate is on an edge or vertex of them)
            if typ == "distance":
                if ea[1] != "plane" or eb[1] != "plane":
                    return None
                # openswx measures the signed gap along entity1's normal; an aligned pair is swapped to keep it positive
                value = float(np.dot(Pb - Pa, Na))
                if value < 0 and aligned:
                    (ca, ea, Pa, Na), (cb, eb, Pb, Nb) = (cb, eb, Pb, Nb), (ca, ea, Pa, Na)
                    value = float(np.dot(Pb - Pa, Na))
                sure = not numbers or listed(value, numbers, 1e-3)
            elif typ == "angle":  # openswx compares cos(angle) with n1 . n2 (signed)
                if ea[1] != "plane" or eb[1] != "plane":
                    return None
                value = math.degrees(math.acos(max(-1.0, min(1.0, float(np.dot(Na, Nb))))))
                sure = (not numbers or listed(math.radians(value), numbers, 1.0)
                        or listed(math.pi - math.radians(value), numbers, 1.0))
        else:
            if typ not in ("coincident", "distance", "parallel", "perpendicular"):
                return None
            if typ == "distance":
                try:
                    r = _mate_residual({"type": "distance", "value": 0.0}, ea, eb, ea[0].x, eb[0].x)
                except Exception:
                    return None
                value = float(r[-1])
                if abs(value) < 1e-9 or not listed(value, numbers, 1e-3):
                    return None  # (which edge / vertex is meant shows only through the value)
        mate = {"type": typ, "value": value, "aligned": aligned}
        try:
            if max(abs(v) for v in _mate_residual(mate, ea, eb, ea[0].x, eb[0].x)) > 1e-6:
                return None
        except Exception:
            return None
        return typ, value, aligned, ca, cb, sure

    def width_planes(sides):
        """The planar faces a width mate names, two of each component and those parallel and apart, else None."""
        planes = [next((c for c in side if c[1][1] == "plane"), None) for side in sides]
        if None in planes:
            return None
        one = planes[0][1][0]
        planes.sort(key=lambda c: c[1][0] is not one)  # (the file has them as a, a, b, b or as a, b, a, b)
        for (_, a), (_, b) in (planes[:2], planes[2:]):
            if a[0] is not b[0] or abs(np.dot(a[3], b[3])) < 1 - 1e-6 or abs(np.dot(a[2] - b[2], a[3])) < 1e-6:
                return None
        return None if planes[0][1][0] is planes[2][1][0] else planes

    mated, anchored = set(), set()
    expanded, renamed = [], _Renamed(asm.components)
    for m in mates:
        jobs.progress(None)
        for r in m["refs"]:
            if r["component"] not in placed and "transform" in r:
                r["component"] = renamed.name(r["component"], r["transform"])
        # a mate on more than two faces (coincident / parallel / concentric): each with the first
        if m["type"] in ("coincident", "parallel", "concentric") and len(m["refs"]) > 2:
            expanded += [{**m, "name": f"{m['name']}.{k}" if k > 1 else m["name"], "refs": [m["refs"][0], r]}
                         for k, r in enumerate(m["refs"][1:], 1)]
        else:
            expanded.append(m)
    for m in expanded:
        jobs.progress(None)
        typ = m["type"]
        width = typ == "width" and len(m["refs"]) == 4
        if not width and (typ not in SUPPORTED or not 1 <= len(m["refs"]) <= 2):
            notes.append(f"mate {m['name']} ({m['class']}) not imported")
            continue
        absent = list(dict.fromkeys(r["component"] for r in m["refs"] if r["component"] not in placed))
        if len({r["component"] for r in m["refs"]}) < len(m["refs"]) and not width:
            notes.append(f"mate {m['name']}: names {m['refs'][0]['component']} on both sides (not imported)")
            continue
        if absent:
            notes.append(f"mate {m['name']}: {', '.join(absent)} not placed with a body")
            continue
        try:
            sides = [candidates(r) for r in m["refs"]]
        except jobs.Cancelled:
            raise
        except Exception as exc:  # (a face that cannot be built stops this mate, not the assembly)
            notes.append(f"mate {m['name']}: a mated face could not be read ({exc})")
            continue
        if not all(sides):
            notes.append(f"mate {m['name']}: a mated face could not be identified")
            continue
        if len(sides) == 1:  # the other entity is the assembly's own plane / origin (origin to origin first)
            sides.append(assembly_side[::-1] if sides[0][0][1][1] == "vertex" else assembly_side)
        best, second = None, {}
        if width:
            planes = width_planes(sides)
            if planes is None:
                notes.append(f"mate {m['name']}: its two pairs of faces could not be identified")
                continue
            best, second = ("width", None, False, planes[0], planes[2], True), {"a2": planes[1][0], "b2": planes[3][0]}
        for ca, cb in itertools.islice(itertools.product(*sides), 0 if width else 20000):
            jobs.progress(None)
            got = fit(typ, ca, cb, m.get("numbers", []))
            if got and got[5]:
                best = got
                break
            best = best or got
        if best is None:
            if len(m["refs"]) == 1:
                anchored.add(m["refs"][0]["component"])
                notes.append(f"mate {m['name']}: anchors {m['refs'][0]['component']} to assembly reference geometry (kept fixed)")
            else:
                notes.append(f"mate {m['name']}: no reading of its entities holds at the saved position (not imported)")
            continue
        mtype, value, aligned, (a, ea), (b, eb), _ = best
        try:
            mate = asm.add_mate(mtype, a, b, value, aligned, **second)
        except jobs.Cancelled:
            raise
        except Exception as exc:
            notes.append(f"mate {m['name']}: {exc}")
            continue
        # the saved pose satisfies every SOLIDWORKS mate: one that does not hold there was misread
        try:
            ea, eb = asm._local_entity(a), asm._local_entity(b)
            extra = [asm._local_entity(e) for e in second.values()]
            bad = max(abs(v) for v in _mate_residual(mate, ea, eb, ea[0].x, eb[0].x, extra, [e[0].x for e in extra])) > 1e-6
        except Exception:
            bad = True
        if bad:
            asm.mates.remove(mate)
            notes.append(f"mate {m['name']}: does not hold at the saved position (not imported)")
            continue
        if m["name"] and all(x["name"] != m["name"] for x in asm.mates):
            mate["name"] = m["name"]  # keep the SOLIDWORKS mate name
        mated.update((a["component"], b["component"]))
        done += 1
    mated.discard(ASSEMBLY)
    held = []
    if done:
        before = {c.name: c.x.copy() for c in asm.components}
        ground = asm.components[0].name
        loose = [c for c in asm.components if c.name in mated and c.name != ground and c.name not in anchored]
        for c in loose:
            c.fixed = False

        def change(poses):  # compare poses, not rotation vectors (equivalent vectors differ near 180 deg)
            now = [(c.matrix(poses[c.name]), c.matrix()) for c in asm.components]
            return max(max(float(np.abs(R1 - R0).max()) * 100.0, float(np.abs(t1 - t0).max())) for (R0, t0), (R1, t1) in now)
        try:
            moved = 0.0
            for _ in range(SETTLE_ROUNDS):
                jobs.progress(None)
                last = {c.name: c.x.copy() for c in asm.components}
                asm.solve()
                moved = max(moved, change(before))
                if moved > DRIFT or change(last) == 0:
                    break
        except jobs.Cancelled:
            raise
        except Exception:
            moved = float("inf")
        for c in asm.components:  # (as the file has them: the trial moves them within its tolerance too)
            c.x[:] = before[c.name]
        if asm.evaluate()["failing"] or moved > DRIFT:
            held = [c.name for c in loose]
            for c in loose:
                c.fixed = True
            asm.evaluate()
            notes.append("mates imported, components kept fixed (solving them would move parts)")
    notes.insert(0, f"{done} of {len(expanded)} mates imported")
    return notes, done == len(expanded), held


class _Renamed:
    """The components of an assembly by where they are: the mates of a SOLIDWORKS file can name one as it was called before,
    and give its position."""

    def __init__(self, components):
        self.components, self.names, self.groups = components, {c.name for c in components}, {}

    def name(self, name: str, transform) -> str:
        """The component in the same subassembly as `name` that is alone at `transform`; `name` itself when there is
        none, or several, or when a component has that name."""
        import numpy as np
        if name in self.names:
            return name
        parent = name.rpartition("/")[0]
        if parent not in self.groups:
            beside = [c for c in self.components if c.name.rpartition("/")[0] == parent]
            self.groups[parent] = ([c.name for c in beside], *(np.array(v) for v in zip(*(c.matrix() for c in beside))))
        names, *poses = self.groups[parent]
        if not names:
            return name
        R, t = poses
        turn, move = np.array(transform[:9]).reshape(3, 3).T, np.array(transform[9:12]) * 1000.0
        hits = np.flatnonzero((np.abs(R - turn).max((1, 2)) < 1e-9) & (np.abs(t - move).max(1) < 1e-6))
        return names[hits[0]] if len(hits) == 1 else name


def _recreate_drawing(drw: dict) -> dict:
    """An openswx drawing of the active model with the SOLIDWORKS drawing's sheets and views: model views in
    their orientations, views without one projected from the model view before them (top, then right, as a
    standard three-view), at a standard scale that fits the model on an A3 sheet. Views whose sheet position
    and scale the file gives are placed there (on the smallest sheet that holds them), projected views on the
    side of their parent they sit on."""
    from openswx.commands.drawing import (drawing_add_gdt, drawing_add_note, drawing_add_sheet, drawing_add_view,
                                          drawing_new, drawing_projected_view, drawing_sheet_properties)
    from openswx.drawing.drawing import SHEETS
    doc = APP.active_doc
    body = doc.body
    size = max(tuple(body.bounding_box().max - body.bounding_box().min)) if body is not None else 100.0
    fit = next((s for s in (10, 5, 2, 1, 0.5, 0.2, 0.1, 0.05, 0.02, 0.01) if size * s <= 75), 0.01)  # room for 3 views
    by_sheet: dict = {}
    for v in drw["views"]:
        by_sheet.setdefault(v["sheet"], []).append(v)
    sheets = [s for s in drw["sheets"] if s in by_sheet] or drw["sheets"][:1]
    made, scale, notes, gdt = [], fit, 0, 0
    for i, name in enumerate(sheets):
        views = by_sheet.get(name, [])
        placed = [v["position"] for v in views if v.get("position")]
        fmt = drw.get("sheet_size") or next((f for f in ("A4", "A3", "A2", "A1", "A0") if all(
            x < SHEETS[f][0] - 10 and y < SHEETS[f][1] - 10 for x, y in placed)), "A0")
        height = SHEETS[fmt][1]
        scales = [v["scale"] for v in views if v.get("scale")]
        scale = max(set(scales), key=scales.count) if scales else fit
        if i == 0:
            drawing_new(sheet=fmt, scale=scale, standard_views=False)
            drawing_sheet_properties(name=name)
        else:
            drawing_add_sheet(size=fmt, name=name, scale=scale)
        parent, parent_at, sides, model_views, at_origin = None, None, [], 0, []
        for v in views:
            orient = v["orientation"] or (None if parent else "front")
            pos = (v["position"][0], height - v["position"][1]) if v.get("position") else None  # y down
            if not orient and pos and parent_at and min(abs(pos[0] - parent_at[0]), abs(pos[1] - parent_at[1])) > 1:
                orient = "isometric"  # not in line with the view before it: not a projection of it
            if orient:  # a model view: the first left of centre, others (often the isometric) top right
                x, y = pos or ((140.0, 170.0) if model_views == 0 else (330.0, 90.0 + 70.0 * (model_views - 1)))
                own = v.get("scale") if v.get("scale") and v["scale"] != scale else None
                parent = drawing_add_view(orient, x, y, scale=own)["view"]["id"]
                if pos:
                    at_origin.append((parent, pos))
                parent_at = pos
                model_views += 1
                sides = ["top", "right", "bottom", "left"]
                made.append({"sw": v["name"], "view": parent, "orientation": orient})
            elif sides:
                if pos and parent_at:  # the side it sits on, from the stored positions
                    dx, dy = pos[0] - parent_at[0], pos[1] - parent_at[1]
                    side = ("right" if dx > 0 else "left") if abs(dx) > abs(dy) else ("bottom" if dy > 0 else "top")
                    side = side if side in sides else sides[0]
                else:
                    side = sides[0]
                sides.remove(side)
                kw = {"x": pos[0], "y": pos[1]} if pos else {}
                pv = drawing_projected_view(parent, side, **kw)["view"]["id"]
                if pos:
                    at_origin.append((pv, pos))
                made.append({"sw": v["name"], "view": pv, "projected_from": parent})
            if v.get("dimensions") and made and made[-1]["sw"] == v["name"]:
                made[-1]["dimensions"] = _import_dimensions(made[-1]["view"], v["dimensions"])
        _origins_at(at_origin)
        for n in drw.get("notes", []):  # the sheet's notes, where SOLIDWORKS has them
            if n["sheet"] == name:
                drawing_add_note(n["text"], n["position"][0], height - n["position"][1], size=n.get("size", 3.5))
                notes += 1
        for g in drw.get("gdt", []):  # feature control frames
            if g["sheet"] == name:
                f = drawing_add_gdt(g["characteristic"], g["tolerance"], g["position"][0], height - g["position"][1],
                                    datums=g["datums"], diameter=g["diameter"], unit=g.get("unit"))["gdt"]
                if not g.get("unit"):  # (the file does not say: not a guess)
                    del f["unit"]
                gdt += 1
    return {"sheets": sheets, "views": made, "scale": scale, "notes": notes, "gdt": gdt}


def _origins_at(placed: list) -> None:
    """Place a sheet's views [(view, pos)] so the model origin is at pos (sheet mm, y down) - where SOLIDWORKS
    records a view - when that keeps every one of them on the sheet (an assembly's origin here need not be
    SOLIDWORKS'); else they stay centred there."""
    def f(st, DS):
        moves = []
        for view, pos in placed:
            v = DS.find_view(st, view)
            b, s = DS.view_geometry(APP.active_doc, st, v)["box"], DS.view_scale(st, v)
            x, y = pos[0] + (b[0] + b[2]) / 2 * s, pos[1] - (b[1] + b[3]) / 2 * s
            W, H = DS.D.SHEETS.get(DS.sheet_of(st, view).get("size", "A3"), DS.D.SHEETS["A3"])
            hw, hh = (b[2] - b[0]) * s / 2, (b[3] - b[1]) * s / 2
            if not (hw <= x <= W - hw and hh <= y <= H - hh):
                return
            moves.append((v, x, y))
        for v, x, y in moves:
            v["x"], v["y"] = x, y
    if placed:
        _views_edit(f)


def _import_dimensions(view: str, texts: list[str]) -> dict:
    """The SOLIDWORKS view's dimensions, by value, on what measures them in the recreated view."""
    from openswx.commands.drawing import drawing_dimension_value
    done, missed = 0, []
    for text in texts:
        try:
            drawing_dimension_value(view, text)
            done += 1
        except (DocumentError, CommandError):
            missed.append(text)
    return {"placed": done, "not_found": missed}


def _read_iges(path: str):
    """IGES: the solids in the file, or - for surface-only IGES (the usual case) - its faces sewn into a solid."""
    from build123d import Compound, Shape, Solid
    from nanocct.BRepBuilderAPI import BRepBuilderAPI_MakeSolid, BRepBuilderAPI_Sewing
    from nanocct.IFSelect import IFSelect_RetDone
    from nanocct.IGESControl import IGESControl_Reader
    from nanocct.TopAbs import TopAbs_SHELL
    from nanocct.TopExp import TopExp_Explorer
    from nanocct import TopoDS
    r = IGESControl_Reader()
    if r.ReadFile(path) != IFSelect_RetDone:
        raise DocumentError(f"cannot read IGES file {path}")
    r.TransferRoots()
    shape = Shape.cast(r.OneShape())
    if shape.solids():
        return shape, []
    sew = BRepBuilderAPI_Sewing(1e-3)
    for f in shape.faces():
        sew.Add(f.wrapped)
    sew.Perform()
    solids = []
    ex = TopExp_Explorer(sew.SewedShape(), TopAbs_SHELL)
    while ex.More():
        s = Solid(BRepBuilderAPI_MakeSolid(TopoDS.Shell(ex.Current())).Solid())
        if s.is_valid and s.volume < 0:  # inside-out shell
            s = Solid(s.wrapped.Reversed())
        if s.is_valid and abs(s.volume) > 1e-9:
            solids.append(s)
        ex.Next()
    if not solids:
        raise DocumentError("the IGES surfaces do not close into a solid (import the faces as a surface instead)")
    return Compound(solids), [f"sewed {len(shape.faces())} IGES faces into {len(solids)} solid(s)"]


MESH_FACE_LIMIT = 200_000


def _read_mesh(path: str):
    """A triangle mesh (.stl, .3mf) as solid bodies: every closed, consistently oriented mesh becomes a solid
    whose faces are its triangles, with coplanar neighbours merged into one planar face where that works."""
    from build123d import Compound, Mesher
    from openswx.exchange import limits
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        if path.lower().endswith(".3mf"):  # (a zip archive: the mesh library reads a copy of what was checked in it)
            path, whole = str(Path(tmp) / "mesh.3mf"), path
            try:
                limits.checked_zip(whole, path)
            except (zipfile.BadZipFile, ValueError) as exc:
                raise DocumentError(f"cannot read the mesh: {exc}") from exc
        try:
            shapes = Mesher().read(path)
        except Exception as exc:  # noqa: BLE001 - lib3mf reports unreadable files in its own ways
            raise DocumentError(f"cannot read the mesh: {exc}") from exc
    solids = [s for s in shapes if s.solids()]
    if not solids:
        raise DocumentError("the mesh is not a closed volume (open edges or inconsistent facets): no solid to import")
    notes = []
    if len(solids) < len(shapes):
        notes.append(f"{len(shapes) - len(solids)} open mesh(es) were left out (not closed volumes)")
    n = sum(len(s.faces()) for s in solids)
    if n > MESH_FACE_LIMIT:
        raise DocumentError(f"the mesh has {n} facets; over {MESH_FACE_LIMIT} is too many to edit as a solid "
                            "(decimate it first)")
    out = []
    for s in solids:
        try:
            c = s.clean()
            out.append(c if c.is_valid and abs(c.volume - s.volume) <= 1e-6 * max(1.0, abs(s.volume)) else s)
        except Exception:  # noqa: BLE001 - merging facets is a nicety: keep the triangles
            out.append(s)
    merged = sum(len(s.faces()) for s in out)
    notes.append(f"mesh of {n} facets imported as {len(out)} solid(s)" + (f", {merged} faces after merging coplanar facets" if merged < n else "")
                 + "; curved surfaces stay faceted")
    return (out[0] if len(out) == 1 else Compound(out)), notes


def _read_foreign(path: str, config: int | None = None):
    """(shape, notes) of a SOLIDWORKS part, Parasolid or IGES file. Read in a child process with a time limit
    (isolated.py), so a file the kernel hangs or crashes on costs that file and not the application; a body
    already in the disk cache is used directly."""

    from openswx.system import isolated
    if not isolated.available():
        return isolated.read_geometry_here(path, config)
    if path.lower().endswith(".sldprt"):
        from openswx.system import cache
        hit = cache.get_shape("body", cache.key(path, "sldprt-body", config))
        if hit is not None:
            return hit[0], hit[1].get("notes", [])
    try:
        return isolated.read_geometry(path, config)
    except isolated.IsolationError as exc:
        raise DocumentError(str(exc)) from exc


def _import_file(doc: PartDocument, path: str, config: int | None = None, surfaces: bool = False) -> dict:
    """Read a file into an Imported feature of `doc`. config: of a SOLIDWORKS part. surfaces: also a file that holds
    surfaces and no solid (a component of an assembly), which is refused otherwise."""
    from build123d import import_brep
    p = Path(path)
    ext, notes, warning = p.suffix.lower(), [], None
    from openswx.core import sources
    from openswx.system import recent
    from openswx.exchange import formats
    from openswx.exchange.sldprt import shown_size
    plugin = formats.plugin_format(ext)
    if plugin is not None and plugin.reader is None:
        raise DocumentError(f"{plugin.name} ({ext}) files can be exported but not read: plugin {plugin.plugin} has no reader")
    if plugin is not None:
        shape, notes = _read_plugin(plugin, str(p))
    elif ext in (".x_t", ".x_b", ".xmt_txt", ".xmt_bin", ".sldprt", ".igs", ".iges"):
        shape, notes = _read_foreign(str(p), config)
    elif ext in (".stl", ".3mf"):
        shape, notes = _read_mesh(str(p))
    elif ext == ".fcstd":
        from openswx.exchange.fcstd import FcstdError, read_fcstd
        try:
            shape, notes = read_fcstd(str(p))
        except FcstdError as exc:
            raise DocumentError(str(exc)) from exc
    elif ext in (".step", ".stp"):
        from openswx.exchange.step import StepFilesError, read_step
        try:
            got = read_step(p)
        except StepFilesError as exc:
            raise DocumentError(str(exc)) from exc
        shape, warning = got.shape, got.warning
    else:
        shape = import_brep(str(p))
    if not shape.solids() and not (surfaces and shape.faces()):
        raise DocumentError("file contains no solid bodies")
    params = {"brep": encode_shape(shape), "source": p.name, **({} if shape.solids() else {"op": "replace"})}
    if notes:
        params["notes"] = notes
    if warning:
        params["missing_files"] = warning
    if ext == ".sldprt" and not doc.features:
        doc.origin = sources.origin_of(p)  # (whichever of its configurations: see sources.Source)
        if recent._uploaded(p):  # (a copy the browser sent: where it is says nothing)
            doc.origin = (doc.origin[0], None)
        if config is None and not surfaces:  # (else the assembly it is read for knows)
            doc.origin_size = shown_size(str(p))
    return doc.add_feature("import", params)


def parts_warning(doc) -> str | None:
    """What to say beside anything made from the assembly `doc` when parts of it are incomplete or cannot be read."""
    if getattr(doc, "kind", "part") != "assembly":
        return None
    from openswx.core.assembly import parts_said
    said = parts_said([(c.name, why) for c, why in doc.part_warnings(counted=True).items()])
    return f"The result may be incomplete or wrong. {said}" if said else None


def says_part_warnings(fn):
    """For a command that gives a result from the active document, or writes it out: its result's "warning" names the
    components of an assembly whose parts are not right. Put it under @command."""
    @functools.wraps(fn)
    def made(*args, **kwargs):
        doc = APP.documents.get(APP.active)
        result = fn(*args, **kwargs)
        if not isinstance(result, dict) or "needs" in result or not (said := parts_warning(doc)):
            return result
        had = result.get("warning")
        if had and said in had:  # (from a command that this one ran)
            return result
        return {**result, "warning": f"{had.rstrip('.')}. {said}" if had else said}
    return made


def _warned(feat: dict | None) -> dict:
    """{"warning": ...} for a command's result when the file of the Imported or Insert Part feature `feat` was read
    without files it uses, else {}."""
    if feat is None:
        return {}
    text = APP.doc.state.get(feat["name"], {}).get("warning") if feat["type"] == "insert_part" else feat["params"].get("missing_files")
    return {"warning": text} if text else {}


def _read_plugin(fmt, path: str):
    """Run a plugin format's reader: (build123d shape, notes). Any failure becomes a DocumentError naming the plugin."""
    from build123d import Compound, Shape
    try:
        got = fmt.reader(path)
    except DocumentError:
        raise
    except Exception as exc:  # noqa: BLE001 - a plugin's own error, reported with its name
        raise DocumentError(f"{fmt.name} reader (plugin {fmt.plugin}) failed: {type(exc).__name__}: {exc}") from exc
    shape, notes = got if isinstance(got, tuple) else (got, [])
    if shape is not None and not isinstance(shape, Shape):  # a nanocct TopoDS_Shape
        if type(shape).__module__.split(".")[0] == "OCP":
            raise DocumentError(f"{fmt.name} reader (plugin {fmt.plugin}) returned an OCP shape; openswx now uses nanocct: "
                                "return a build123d Shape or a nanocct TopoDS_Shape")
        try:
            shape = Shape.cast(shape)
        except Exception as exc:  # noqa: BLE001 - not a shape the kernel knows
            raise DocumentError(f"{fmt.name} reader (plugin {fmt.plugin}) returned {type(shape).__name__}, not a shape: "
                                f"{exc}") from exc
    if shape is None:
        raise DocumentError(f"{fmt.name} reader (plugin {fmt.plugin}) returned nothing")
    if not isinstance(shape, Compound) and not hasattr(shape, "solids"):
        raise DocumentError(f"{fmt.name} reader (plugin {fmt.plugin}) returned {type(shape).__name__}, not a shape")
    return shape, [str(n) for n in (notes or [])]


def _eval_body():
    body = APP.active_doc.body
    if body is None:
        raise DocumentError("nothing to evaluate: the document has no body")
    return body


def _direction(direction) -> tuple:
    if isinstance(direction, str):
        d = {"X": (1, 0, 0), "Y": (0, 1, 0), "Z": (0, 0, 1)}.get(direction.upper())
        if d is None:
            from openswx.core.features import resolve_plane
            d = tuple(resolve_plane(APP.doc.ctx, direction).z_dir)
        return d
    if not any(direction):
        raise DocumentError("the direction must not be zero")
    return tuple(direction)


def _sim_doc():
    return APP.active_doc


def _sim_face(sel):
    """Part: 'FaceN' -> face ref; assembly: 'Comp/FaceN' -> {component, face}."""
    d = _sim_doc()
    if getattr(d, "kind", "part") == "assembly":
        return sel if isinstance(sel, dict) else d.face_ref_for(sel)
    return _face(d, sel)


def _study_edit(fn):
    doc = _sim_doc()
    doc._checkpoint()
    st = doc.study
    out = fn(st)
    doc.revision += 1
    doc.dirty = True
    APP.sim_result = None
    return {"study": out if out is not None else st}


def _study_key(doc) -> tuple:
    """What a study's results are kept under: this document as it is now. Two documents can have the same revision
    number, and an assembly changes when a part it shows is edited in its own tab. Take it before solving: the
    document can be edited while a study runs."""
    followed = doc._followed() if getattr(doc, "kind", "part") == "assembly" else None
    return weakref.ref(doc), doc.revision, followed


def _study_body(doc):
    """The body a study solves: an assembly's as assembled (no envelopes, no exploded view, no alternate position)."""
    if getattr(doc, "kind", "part") != "assembly":
        return doc.body
    from build123d import Compound
    sols = [s for _, shape in doc.assembled_shapes(shown=False) for s in shape.solids()]
    return Compound(sols) if sols else None


def _where_solved(doc, mesh: dict) -> dict:
    """The display mesh moved to where the study solved it, to look results up: an assembly may be on screen
    exploded or in an alternate position. The faces keep their ids."""
    if getattr(doc, "kind", "part") != "assembly":
        return mesh
    import numpy as np
    faces = []
    for f in mesh["faces"]:
        c = doc.component(doc.split_id(f["id"])[0])
        shown, off = doc.shown_pose(c), doc._explode_offset(c.name)
        if off.any() or shown is not c.x:
            R, t = c.matrix(np.asarray(shown, float))
            local = (np.asarray(f["v"], float).reshape(-1, 3) - off - t) @ R
            R, t = c.matrix()
            f = {**f, "v": (local @ R.T + t).ravel().tolist()}
        faces.append(f)
    return {**mesh, "faces": faces}


def _resolve_study(doc):
    from openswx.core.geom import face_normal, resolve_face
    body = doc.body
    if getattr(doc, "kind", "part") == "assembly":
        def rf(r):
            c = doc.component(r["component"])
            return resolve_face(doc._local_body(c), r["face"]).moved(c.location())
    else:
        rf = lambda r: resolve_face(body, r)  # noqa: E731
    fixtures = [rf(r) for r in doc.study["fixtures"]]
    loads = []
    for ld in doc.study["loads"]:
        face = rf(ld["face"])
        n = face_normal(face, face.center())
        if ld["type"] == "pressure":
            vecf = [-c * ld["pressure"] * integrals.area(face) for c in n]
        elif ld.get("force") is not None:
            vecf = list(ld["force"])
        else:
            vecf = [-c * ld["magnitude"] for c in n]
        loads.append((face, vecf))
    connectors = []
    for c in doc.study.get("connectors", []):
        fa, fb = rf(c["a"]), rf(c["b"])
        if c["type"] == "contact":
            na, nb = face_normal(fa, fa.center()), face_normal(fb, fb.center())
            # from face a towards face b: out of a when they look at each other, also where they touch or overlap a little
            axis = -nb if fb.geom_type.name == "PLANE" != fa.geom_type.name else na  # (a round face's middle looks anywhere)
            opposed = nb.dot(axis) < -0.5
            if not opposed and (fb.center() - fa.center()).dot(axis) < -1e-6:
                axis = -axis
            name = f"contact {sum(bool(x.get('contact')) for x in connectors) + 1}"
            if "component" in c["a"]:
                name += f" ({c['a']['component']} to {c['b']['component']})"
            connectors.append({"a": fa, "b": fb, "contact": True, "axis": list(axis), "name": name})
        elif c["type"] == "spring":
            axis = fb.center() - fa.center()
            connectors.append({"a": fa, "b": fb, "kn": c["kn"], "kt": c["kt"],
                               "axis": list(axis.normalized()) if axis.length > 1e-9 else None})
        else:  # bolt between coaxial holes
            circ = [e for e in fa.edges() if e.geom_type.name.lower() == "circle"]
            if not circ:
                raise DocumentError("bolt connectors need cylindrical hole faces")
            axis = circ[0].normal().normalized()
            L = abs((fb.center() - fa.center()).dot(axis)) or 1.0
            d = c.get("diameter") or 2 * circ[0].radius
            A = math.pi * d * d / 4
            G = c["E"] / (2 * (1 + c["nu"]))
            connectors.append({"a": fa, "b": fb, "kn": c["E"] * A / L, "kt": G * A / L, "axis": list(axis),
                               "preload": c.get("preload", 0.0)})
    return fixtures, loads, connectors


def _thermal(doc) -> dict:
    return doc.study.setdefault("thermal", {"temperatures": [], "heat": [], "convection": []})


def _context_meshes(asm, component: str) -> list[dict]:
    """The assembly's other components, placed in the edited component's frame (shown ghosted)."""
    from openswx.core.geom import tessellate
    comp = asm.component(component)
    inv = comp.location().inverse()
    out = []
    for c, shape in asm.world_shapes():
        if c.name == component:
            continue
        for f in tessellate(shape.moved(inv))["faces"]:
            out.append({"v": f["v"], "t": f["t"], "component": c.name})
    return out


def _measure_item(item):
    """A selection to measure: [x, y, z] (a vertex), Face#/Edge# of the part, or Component/Face# in an
    assembly. Returns (shape or None, info dict)."""
    from build123d import Vertex as _Vx
    from openswx.core.geom import geom_name
    if isinstance(item, (list, tuple)):
        p = [float(v) for v in item]
        return _Vx(*p), {"kind": "vertex", "id": "Vertex", "point": p}
    doc = APP.active_doc
    if getattr(doc, "kind", "part") == "assembly" or "/" in item:
        comp, sub = APP.asm.split_id(item)
        shapes = dict((c.name, sh) for c, sh in APP.asm.world_shapes())
        if comp not in shapes:
            raise DocumentError(f"no component {comp!r}")
        body, label = shapes[comp], item
    else:
        body, sub, label = doc.body, item, item
        if body is None:
            raise DocumentError("the part has no body")
    try:
        k = int(sub[4:])
        shape = body.faces()[k] if sub.startswith("Face") else body.edges()[k] if sub.startswith("Edge") else None
    except (ValueError, IndexError):
        shape = None
    if shape is None:
        raise DocumentError(f"cannot measure {item!r}")
    info = {"kind": "face" if sub.startswith("Face") else "edge", "id": label, "type": geom_name(shape)}
    if info["kind"] == "face":
        info["area"] = integrals.area(shape)
        if info["type"] == "plane":
            info["normal"] = list(shape.normal_at())
        if info["type"] == "cylinder":
            from nanocct.BRepAdaptor import BRepAdaptor_Surface
            cyl = BRepAdaptor_Surface(shape.wrapped).Cylinder()
            ax = cyl.Axis()
            info["radius"] = cyl.Radius(); info["diameter"] = 2 * cyl.Radius()
            info["axis"] = [ax.Direction().X(), ax.Direction().Y(), ax.Direction().Z()]
            info["center"] = [ax.Location().X(), ax.Location().Y(), ax.Location().Z()]
    else:
        info["length"] = shape.length
        if info["type"] == "circle":
            info["radius"] = shape.radius; info["diameter"] = 2 * shape.radius
            info["center"] = list(shape.arc_center)
        if info["type"] == "line":
            d = shape.position_at(1) - shape.position_at(0)
            info["direction"] = list(d.normalized())
        info["start"], info["end"] = list(shape.position_at(0)), list(shape.position_at(1))
    return shape, info


def _drawing_state(d=None) -> dict:
    d = d or APP.active_doc
    if not hasattr(d, "drawing") or d.drawing is None:
        d.drawing = {}
    return d.drawing


def _drawing_edit(fn, annotations: bool = False):
    """Run fn on the drawing state (annotations: on the active sheet's annotation lists when the drawing has
    sheets, else on the single automatic sheet)."""
    d = APP.active_doc
    d._checkpoint()
    st = _drawing_state(d)
    if annotations and st.get("sheets"):
        from openswx.drawing.drawing_sheets import active_sheet
        st = active_sheet(st)
    try:
        out = fn(st)
    except ValueError as exc:  # (drawing errors: no such view, a cut that misses the part, ...)
        raise DocumentError(str(exc)) from exc
    d.revision += 1
    d.dirty = True
    return out


def _drawing_unit(given: str | None = None) -> str:
    """The unit to store with an annotation's number: the one given, which has to be one we know (a drawing with
    another could not be made any more), else the active drawing's."""
    from openswx.drawing.drawing import UNIT_FACTORS
    if given is not None:
        if given not in UNIT_FACTORS:
            raise DocumentError(f"unknown unit {given!r}: use mm, cm, m, in or ft")
        return given
    units = getattr(APP.active_doc, "units", None)
    return units if units in UNIT_FACTORS else "mm"


def _tolerance_value(v) -> float:
    """A geometric tolerance: the size of a zone, so zero (as in zero at MMC) or more."""
    if not isinstance(v, (int, float)) or not math.isfinite(v) or v < 0:
        raise DocumentError(f"a geometric tolerance is a size of zero or more, not {v}")
    return v


def _next_ann(st: dict, prefix: str) -> str:
    sheets = APP.active_doc.drawing.get("sheets") or [st]
    used = {a["id"] for sh in sheets for k in ("notes", "datums", "gdt", "finishes", "welds") for a in sh.get(k, [])}
    i = 1
    while f"{prefix}{i}" in used:
        i += 1
    return f"{prefix}{i}"


def _views_edit(fn):
    """fn(st, module) on a drawing that has sheets; returns its result."""
    from openswx.drawing import drawing_sheets as DS

    def g(st):
        if not st.get("sheets"):
            raise DocumentError("this drawing has no sheets yet: start one with drawing_new")
        return fn(st, DS)
    return _drawing_edit(g)


def _beside(DS, st, parent: dict, view: dict) -> str:
    """The side of the parent a derived view goes on: the way its arrows point, as SOLIDWORKS places it."""
    fr, pfr = DS.frame(st, view), DS.frame(st, parent)
    lx, ly = DS.to2d(-fr[0], pfr)
    return ("right" if lx > 0 else "left") if abs(lx) >= abs(ly) else ("top" if ly > 0 else "bottom")


_PICK_MM = 3.0  # how near (sheet mm) a pick must be to a vertex or circle


def _line_dimension(st, DS, v, sh, g, did, k, q1, p2, tol, offset, text, at) -> dict:
    """Angle between two straight edges, or the distance between two parallel ones."""
    import numpy as np
    if p2 is None:
        raise DocumentError("pick two straight edges")
    l1 = DS.pick_line(g, q1, tol)
    l2 = DS.pick_line(g, DS.sheet_to_view(st, APP.active_doc, v, p2), tol)
    if l1 is None or l2 is None:
        raise DocumentError("pick points on two straight edges of the view")
    if l1 == l2:
        raise DocumentError("pick two different edges")
    d = {"id": did, "view": v["id"], "kind": k, "l1": [list(l1[0]), list(l1[1])], "l2": [list(l2[0]), list(l2[1])], "offset": offset}
    crossing = DS.lines_angle(l1, l2, q1)
    if k == "angle":
        if crossing is None:
            raise DocumentError("the edges are parallel: dimension the distance between them (line_distance)")
        if at is not None:
            d["at"] = list(DS.sheet_to_view(st, APP.active_doc, v, at))
        else:  # the angle between the edges as picked: each ray from the crossing towards its pick
            apex = crossing[0]
            q2 = DS.sheet_to_view(st, APP.active_doc, v, p2)
            rays = []
            for line, q in ((l1, q1), (l2, q2)):
                u = np.asarray(line[1], float) - np.asarray(line[0], float)
                u = u / max(1e-12, float(np.linalg.norm(u)))
                rays.append(u if float((np.asarray(q, float) - apex) @ u) >= 0 else -u)
            mid = rays[0] + rays[1]
            mid = mid / max(1e-9, float(np.linalg.norm(mid)))
            d["at"] = [float(c) for c in apex + mid * (offset + 10) / DS.view_scale(st, v)]
    elif crossing is not None:
        raise DocumentError("the edges are not parallel: dimension the angle between them")
    if text:
        d["text"] = text
    sh.setdefault("dims", []).append(d)
    return {**d, "value": DS.dim_value(d)}


def _hole_callout(st, DS, v, sh, g, did, q1, tol, offset, text, angle) -> dict:
    """Hole Callout: the hole's diameter and THRU or its depth, on a leader."""
    c = DS.pick_circle(g, q1, tol)
    if c is None:
        raise DocumentError("no hole seen end-on near that point")
    DS.D.use_units(APP.active_doc)
    callout = DS.hole_callout_text(APP.active_doc, st, v, *c)  # (written afresh each time the sheet is drawn)
    ang = angle if angle is not None else math.degrees(math.atan2(q1[1] - c[0][1], q1[0] - c[0][0]))
    d = {"id": did, "view": v["id"], "kind": "callout", "c": list(c[0]), "r": c[1], "angle": ang, "offset": offset,
         "callout": callout}
    if text:
        d["text"] = text
    sh.setdefault("dims", []).append(d)
    return {**d, "value": DS.dim_value(d)}


def _new_balloon(st, sh, view, q, x, y, component, text=None) -> dict:
    used = {b["id"] for s in st["sheets"] for b in s.get("balloons", [])}
    bid = next(f"Balloon{i}" for i in range(1, 9999) if f"Balloon{i}" not in used)
    b = {"id": bid, "view": view, "p": [float(q[0]), float(q[1])], "x": float(x), "y": float(y), "component": component}
    if text:
        b["text"] = text
    sh.setdefault("balloons", []).append(b)
    return b


def _asm_ref(sel):
    return sel if isinstance(sel, dict) else APP.asm.face_ref_for(sel)


_BOLT_LENGTHS = [6, 8, 10, 12, 16, 20, 25, 30, 35, 40, 45, 50, 55, 60, 65, 70, 80, 90, 100, 110, 120, 130, 140, 150]


def _sk(sketch: str, fn):
    """Run fn(Sketch) on a sketch and rebuild. The sketch items in its result are given by label (`Line3`,
    `P4`): what users and agents see and type; every sketch command also takes the id."""
    def run(sk):
        return _labelled(sk, fn(sk))
    return APP.doc.edit_sketch(sketch, run)


def _labelled(sk, v):
    if isinstance(v, str):
        return sk.label(v)
    if isinstance(v, list):
        return [_labelled(sk, x) for x in v]
    if isinstance(v, dict):
        return {k: _labelled(sk, x) for k, x in v.items()}
    return v


def _add_projected(sk, plane, edges, body=None) -> list[str]:
    """Add 3D edges to a sketch, projected onto its plane, as fixed lines/circles/arcs/splines. With the body,
    each keeps a reference to its model edge ("ext"): if a change removes that edge the entity is dangling."""
    import math as _m
    pts: dict[tuple, str] = {}

    def loc(v):
        q = plane.to_local_coords(v)
        return [q.X, q.Y]

    def pid(v):
        x, y = loc(v)
        key = (round(x, 6), round(y, 6))
        if key not in pts:
            pts[key] = sk.point_id([x, y])
            sk.add_relation("fix", [pts[key]])
        return pts[key]

    created = []
    for e in edges:
        kind = e.geom_type.name.lower()
        normal_ok = kind == "circle" and abs(abs(e.normal().dot(plane.z_dir)) - 1) < 1e-6
        if kind == "line":
            a, b = pid(e.position_at(0)), pid(e.position_at(1))
            if a != b:
                created.append(sk.add_line(a, b))
        elif normal_ok and e.is_closed:
            c = sk.point_id(loc(e.arc_center))
            sk.add_relation("fix", [c])
            eid = sk.add_circle(c, e.radius)
            sk.add_relation("fix", [eid])
            created.append(eid)
        elif normal_ok:
            c = sk.point_id(loc(e.arc_center))
            sk.add_relation("fix", [c])
            s0, s1 = pid(e.position_at(0)), pid(e.position_at(1))
            # arcs are CCW about the sketch normal: swap ends if the edge runs clockwise
            mid = loc(e.position_at(0.5))
            cc, a0 = sk.coords(c), sk.coords(s0)
            a1 = sk.coords(s1)
            ang = lambda q: _m.atan2(q[1] - cc[1], q[0] - cc[0])  # noqa: E731
            ccw = (ang(mid) - ang(a0)) % (2 * _m.pi) < (ang(a1) - ang(a0)) % (2 * _m.pi)
            created.append(sk.add_arc(c, s0, s1) if ccw else sk.add_arc(c, s1, s0))
        else:  # ellipses, B-splines, out-of-plane circles: spline through samples
            n = 16
            samp = [pid(e.position_at(0))] + [sk.point_id(loc(e.position_at(k / n))) for k in range(1, n)] \
                + [pid(e.position_at(1))]
            closed = samp[0] == samp[-1]
            eid = sk.add_spline(samp[:-1] if closed else samp, closed=closed)
            for q in sk.entities[eid]["pts"]:
                sk.add_relation("fix", [q])
            created.append(eid)
        if body is not None and created and "ext" not in sk.entities[created[-1]]:
            sk.entities[created[-1]]["ext"] = edge_ref(e)
    return created


def _up_to(doc, up_to):
    """Up-to target: a face id ('Face3') / face reference, or a vertex position [x, y, z]."""
    if up_to is None:
        return None
    if isinstance(up_to, (list, tuple)):
        return [float(v) for v in up_to]
    return _face(doc, up_to)


def _ext_params(sketch, depth, end_condition, reverse, draft, draft_outward, direction2_depth,
                direction2_end_condition, merge, start_offset, up_to=None, up_to_offset=0.0, reverse_offset=False):
    p = {"sketch": sketch, "depth": depth, "end_condition": end_condition, "reverse": reverse,
         "draft": draft, "draft_outward": draft_outward, "merge": merge, "start_offset": start_offset}
    if up_to is not None:
        p.update(up_to=_up_to(APP.doc, up_to), up_to_offset=up_to_offset, reverse_offset=reverse_offset)
    if direction2_depth is not None or direction2_end_condition is not None:
        p["direction2"] = {"depth": direction2_depth or depth, "end_condition": direction2_end_condition or "Blind"}
    return p


def _feat(ftype: str, params: dict) -> dict:
    feat = APP.doc.add_feature(ftype, params)
    return {"feature": feat["name"], "info": APP.doc.ctx.info.get(feat["name"]), "model": APP.doc.summary(), **_warned(feat)}


def _note_inserted(feat: dict) -> None:
    """The user, or an agent, has given the file of the inserted part `feat` (inserted.note_given, shares.note_inserted)."""
    if not getattr(_TL, "preview", False):
        inserted.note_given(APP.doc, feat["params"]["path"])
        shares.note_inserted(shares.whose(APP.doc), feat["id"], feat["params"]["path"])


@contextmanager
def _given_now(path):
    with slowdrives.every_file(), shares.given(path) as stored, inserted.giving(stored):
        yield stored


def _given_file(path, stored=None):
    """`shares.given(path)` for a feature that names a file. A path that is already in the document (`stored`) is not
    one the user gave now, and neither is a preview's, whose arguments can be someone else's draft."""
    if path == stored or getattr(_TL, "preview", False):
        return nullcontext(path)
    return _given_now(path)


def _point_spec(doc: PartDocument, pt):
    if _is_edge_sel(pt):
        return _edge(doc, pt)
    if _is_face_sel(pt):
        return _face(doc, pt)
    return pt


# Imported after the definitions above so either module can be imported first (session imports this one).
from openswx.session import APP, CommandError, _TL  # noqa: E402


def _context_now() -> dict | None:
    """APP.context (Edit Part in context) with the tab names of now, or None when there is none. A cloud one is held
    by its documents' ids: its names are found again (a rename changes them), and it is None while its assembly or
    part is not open here."""
    ctx = APP.context
    if not isinstance(ctx, dict):
        return None
    if isinstance(ctx.get("cloud"), dict):
        from openswx.collab.commands_collab import cloud_context_names
        names = cloud_context_names(ctx["cloud"])
        if names is None:
            return None
        ctx["assembly"], ctx["part"], ctx["component"] = names
        return ctx if ctx.get("assembly") in APP.documents else None
    held = ctx.get("local")
    if isinstance(held, dict):  # a local one is held by its two documents: their tabs are found by identity
        keys = {id(d): k for k, d in APP.documents.items()}
        asm_name, part_name = keys.get(id(held.get("assembly"))), keys.get(id(held.get("part")))
        if asm_name is None or part_name is None:
            APP.context = None  # (a document of it was closed: do not keep them alive)
            return None
        comp = next((c for c in getattr(held["assembly"], "components", ()) if c.id == held.get("component")), None)
        ctx["assembly"], ctx["part"] = asm_name, part_name
        ctx["component"] = comp.name if comp is not None else ctx.get("component")
        return ctx
    return ctx if ctx.get("assembly") in APP.documents else None
