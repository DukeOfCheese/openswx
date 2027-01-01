"""Simulation and evaluation commands (same registry as session.py, which re-exports them).

Moved out of session.py; helpers come from it by name, and other commands through `_S` at call time."""

from __future__ import annotations

from typing import Literal

from openswx import session as _S
from openswx.commands.support import (
    NO_MEMORY,
    _direction,
    _eval_body,
    _surfaces_left_out,
    _face,
    _plane_spec,
    _resolve_study,
    _sim_doc,
    _study_body,
    _study_key,
    _where_solved,
    _sim_face,
    _study_edit,
    _thermal,
)
from openswx.session import (
    APP,
    DocumentError,
    Vec3,
    command,
    unlocked,
)  # noqa: F401
from openswx.commands.support import says_part_warnings

__all__ = ["draft_analysis", "thickness_analysis", "undercut_analysis", "clearance_verification",
           "curvature_analysis", "section_view", "section_properties", "check_geometry", "body_interference",
           "simulation_add_fixture", "simulation_add_force", "simulation_add_pressure", "simulation_add_spring",
           "simulation_add_contact", "simulation_add_bolt", "simulation_clear", "simulation_run",
           "simulation_results", "frequency_run", "frequency_mode_shape", "buckling_run", "buckling_mode_shape",
           "thermal_add_temperature", "thermal_add_heat_power", "thermal_add_convection", "thermal_clear",
           "thermal_run", "thermal_results"]


@command(mutates=False, category="evaluate")
def draft_analysis(direction: str | Vec3 = "Y", angle: float = 1.0) -> dict:
    """Evaluate > Draft Analysis: classify each face against the pull direction ('X'/'Y'/'Z', [x, y, z] or a
    plane name = its normal): positive / negative draft (>= angle deg), requires draft, or straddle."""
    from build123d import Vector
    from openswx.analysis.evaluate import draft_analysis as da
    if isinstance(direction, str):
        d = {"X": (1, 0, 0), "Y": (0, 1, 0), "Z": (0, 0, 1)}.get(direction.upper())
        if d is None:
            from openswx.core.features import resolve_plane
            d = tuple(resolve_plane(APP.doc.ctx, direction).z_dir)
    else:
        d = tuple(direction)
    return da(_eval_body(), Vector(*d), angle)


@command(mutates=False, category="evaluate")
def thickness_analysis(target: float = 1.0) -> dict:
    """Evaluate > Thickness Analysis: the wall thickness through the material from every face; faces
    thinner than `target` mm are listed (min_thickness per face, the part's minimum)."""
    from openswx.analysis.evaluate import thickness_analysis as ta
    return ta(_eval_body(), target)


@command(mutates=False, category="evaluate")
def undercut_analysis(direction: str | Vec3 = "Y") -> dict:
    """Evaluate > Undercut Detection: for a mold pulled along +/- direction ('X'/'Y'/'Z', [x, y, z] or a
    plane name), each face is direction1 / direction2 / side (free) or undercut (blocked by the part)."""
    from build123d import Vector
    from openswx.analysis.evaluate import undercut_analysis as ua
    return ua(_eval_body(), Vector(*_direction(direction)))


@command(mutates=False, category="evaluate")
@says_part_warnings
def clearance_verification(min_clearance: float = 1.0, components: list[str] | None = None) -> dict:
    """Evaluate > Clearance Verification (assemblies): the gap between every pair of components (or those
    listed); pairs closer than min_clearance mm - touching or interfering included - are reported. Envelopes
    are left out unless listed, and an exploded view is ignored."""
    from openswx.analysis.evaluate import clearance_verification as cv
    asm = APP.asm
    if components:
        listed = [asm.component(n) for n in dict.fromkeys(components)]  # (a name that is not there is refused)
        shapes = [(c.name, b.moved(c.location(asm.shown_pose(c)))) for c in listed
                  if (b := asm._local_body(c, shown=True)) is not None]
    else:
        shapes = [(c.name, s) for c, s in asm.assembled_shapes()]
    return cv(shapes, min_clearance)


@command(mutates=False, category="evaluate")
def curvature_analysis() -> dict:
    """Evaluate > Curvature: maximum principal curvature (1/mm) per tessellation vertex of each face."""
    from openswx.analysis.evaluate import curvature_analysis as ca
    return ca(_eval_body())


@command(mutates=False, category="evaluate", mcp=False)
def section_view(plane: str = "Front", offset: float = 0.0, flip: bool = False) -> dict:
    """Evaluate > Section View: cut plane ('Front'/'Top'/'Right', a reference plane or 'FaceN') offset along
    its normal; returns the plane and the cross-section cap mesh and area. `warning` names an assembly's components made of
    surfaces only, which have no cross-section."""
    from openswx.analysis.evaluate import section_view as sv
    from openswx.core.features import resolve_plane
    from build123d import Plane
    doc = APP.active_doc
    ctx = getattr(doc, "ctx", None)
    if ctx is None:
        from openswx.core.features import Ctx
        ctx = Ctx()
    pl = resolve_plane(ctx, _plane_spec(doc, plane) if getattr(doc, "kind", "part") == "part" else plane)
    pl = Plane(origin=pl.origin + pl.z_dir * offset, x_dir=pl.x_dir, z_dir=pl.z_dir)
    return {**sv(_eval_body(), pl, flip), **_surfaces_left_out(doc)}


@command(mutates=False, category="evaluate")
def section_properties(plane: str = "Front", offset: float = 0.0) -> dict:
    """Area of the body's cross-section on a plane (Section Properties), e.g. for a cut through a part."""
    r = _S.section_view(plane, offset)
    return {k: r[k] for k in ("area", "origin", "normal", "warning") if k in r}


@command(mutates=False, category="evaluate")
def check_geometry() -> dict:
    """Tools > Check: B-rep validity, open shells, very short edges, minimum edge length and radius."""
    from openswx.analysis.evaluate import check_geometry as cg
    return cg(_eval_body())


@command(mutates=False, category="evaluate")
def body_interference() -> dict:
    """Interference between the solid bodies of a multibody part (pairs and overlap volume, mm3). `estimate` is true beside a
    volume that is not known, because some faces of the overlap do not fit together."""
    from openswx.analysis.evaluate import body_interference as bi
    return bi(_eval_body())


@command(category="simulation")
def simulation_add_fixture(face: str) -> dict:
    """Simulation > Fixture (Fixed Geometry): clamp a face ('FaceN') of the active part."""
    ref = _sim_face(face)
    return _study_edit(lambda st: st["fixtures"].append(ref))


@command(category="simulation")
def simulation_add_force(face: str, force: Vec3 | None = None, magnitude: float | None = None) -> dict:
    """Simulation > Force on a face: a total force vector [Fx, Fy, Fz] in N, or `magnitude` N normal to the
    face pushing into it. Spread uniformly over the face."""
    if force is None and magnitude is None:
        raise DocumentError("give a force vector or a magnitude")
    ref = _sim_face(face)
    return _study_edit(lambda st: st["loads"].append({"type": "force", "face": ref, "force": force, "magnitude": magnitude}))


@command(category="simulation")
def simulation_add_pressure(face: str, pressure: float) -> dict:
    """Simulation > Pressure on a face in MPa (N/mm^2), acting into the face."""
    ref = _sim_face(face)
    return _study_edit(lambda st: st["loads"].append({"type": "pressure", "face": ref, "pressure": pressure}))


@command(category="simulation")
def simulation_add_spring(face1: str, face2: str, normal_stiffness: float, shear_stiffness: float | None = None) -> dict:
    """Simulation > Connectors > Spring between two faces of separate bodies/components: total stiffness in
    N/mm along the line joining the faces (normal) and across it (shear, default = normal)."""
    r1, r2 = _sim_face(face1), _sim_face(face2)
    return _study_edit(lambda st: st.setdefault("connectors", []).append(
        {"type": "spring", "a": r1, "b": r2, "kn": normal_stiffness, "kt": shear_stiffness if shear_stiffness is not None else normal_stiffness}))


@command(category="simulation")
def simulation_add_contact(face1: str, face2: str) -> dict:
    """Simulation > Contact > No Penetration (frictionless) between facing faces of separate bodies or
    components: they may separate but not pass through each other (iterative, compression only). The contact pushes along
    one direction, so one of the faces has to be flat, or both nearly so (within 15 degrees): a block, ball or roller
    on a plate. Only the parts of the faces that lie over each other press, and the order of the two does not matter.
    The study refuses faces that wrap round, such as a pin in its hole (use simulation_add_bolt there), that look away
    from each other, or that first touch at more than 15 degrees, such as a flat bar in a bore or a block on its edge."""
    r1, r2 = _sim_face(face1), _sim_face(face2)
    return _study_edit(lambda st: st.setdefault("connectors", []).append({"type": "contact", "a": r1, "b": r2}))


@command(category="simulation")
def simulation_add_bolt(hole1: str, hole2: str, diameter: float | None = None, preload: float = 0.0,
                        bolt_material: str = "AISI 1020") -> dict:
    """Simulation > Connectors > Bolt between two coaxial hole faces (cylindrical 'FaceN') of separate
    bodies/components: axial stiffness E A / L and shear G A / L of a bolt of `diameter` (default the hole
    diameter) over the grip length L between the holes, optional preload (N, clamping)."""
    from openswx.core.materials import lookup
    m = lookup(bolt_material)
    if not m:
        raise DocumentError(f"unknown bolt material {bolt_material!r}")
    r1, r2 = _sim_face(hole1), _sim_face(hole2)
    return _study_edit(lambda st: st.setdefault("connectors", []).append(
        {"type": "bolt", "a": r1, "b": r2, "diameter": diameter, "preload": preload, "E": m["elastic_modulus"],
         "nu": m["poisson"]}))


@command(category="simulation")
def simulation_clear(fixtures: bool = True, loads: bool = True) -> dict:
    """Remove the study's fixtures and/or loads."""
    def f(st):
        if fixtures:
            st["fixtures"] = []
        if loads:
            st["loads"] = []
            st["connectors"] = []
    return _study_edit(f)




def _mesh_kind(mesh: str) -> str:
    """auto: tetrahedral when the mesher is installed, else voxel."""
    from openswx.analysis import fea_tet
    if mesh == "auto":
        return "tetrahedral" if fea_tet.available() else "voxel"
    if mesh == "tetrahedral" and not fea_tet.available():
        raise DocumentError("the tetrahedral mesher is not installed (pip install netgen-mesher); use mesh='voxel'")
    return mesh


@command(mutates=False, category="simulation")
@says_part_warnings
def simulation_run(element_size: float | None = None, mesh: Literal["auto", "tetrahedral", "voxel"] = "auto") -> dict:
    """Run the linear static study; returns max displacement (mm), max von Mises stress (MPa), factor of
    safety (material yield / max stress), reactions (N). In an assembly the factor of safety is the lowest of
    each component's own yield strength over the highest stress in it: `governing` names that component with its
    yield strength and stress, `yield_strength` is its, and `components_without_yield` lists components whose
    material has no yield or tensile strength, which are not in the factor. mesh: tetrahedral = quadratic tetrahedra graded to the
    faces' curvature, accurate peak stresses at fillets and holes (needs the optional Netgen mesher); voxel =
    hexahedral grid, stair-stepped at curved faces (stresses there approximate). Both handle bonded assemblies,
    springs, bolts and frictionless contact; a study whose loads can push a component away, tip it over an edge or
    roll it (contact only pushes, along its normal) is refused, naming the component, and so is contact between faces
    that wrap round, such as a pin in a hole (simulation_add_bolt joins those), or that does not settle.
    When the forces of the solution do not balance the loads it gives an error instead of a result. A `warning` names a part that
    balances only when a small rest of its loads (N or N mm) is taken for rounding. auto = tetrahedral when it is installed.
    Smaller element_size = more accurate and slower (default: ~12k elements)."""
    from openswx.analysis.fea import solve_static
    doc = _sim_doc()
    body = _study_body(doc)
    if body is None:
        raise DocumentError("the document has no body")
    fixtures, loads, connectors = _resolve_study(doc)
    material, regions, yields = getattr(doc, "material", None), None, None
    if getattr(doc, "kind", "part") == "assembly":  # bonded components, each with its own part material
        mats = []
        for c, shape in doc.assembled_shapes(shown=False):
            m = getattr(c.doc(doc.live_docs), "material", {}) or {}
            if not m.get("elastic_modulus") or m.get("poisson") is None:
                raise DocumentError(f"assign a library material (with elastic modulus and Poisson ratio) to {c.name}'s part first")
            mats.append((c, shape, m))
        material = dict(mats[0][2])
        # (the density factor plays no part here)
        regions = [(sol, m["elastic_modulus"] / material["elastic_modulus"], 1.0, m["poisson"])
                   for _, shape, m in mats for sol in shape.solids()]
        yields = [(c.name, m.get("yield_strength") or m.get("tensile_strength") or None) for c, shape, m in mats for _ in shape.solids()]
    from openswx.analysis import fea_tet
    mesh = _mesh_kind(mesh)  # (with connectors both meshes keep the bodies apart: they touch only through them)
    key = _study_key(doc)
    try:
        with unlocked():
            if mesh == "tetrahedral":
                r = fea_tet.solve_static(body, material, fixtures, loads, element_size or doc.study.get("element_size"),
                                         regions=regions, connectors=connectors, yields=yields)
            else:
                r = solve_static(body, material, fixtures, loads, element_size or doc.study.get("element_size"),
                                 regions=regions, connectors=connectors, yields=yields)
                r["mesh"] = "voxel (hexahedral, finite-cell)"
    except ValueError as exc:
        raise DocumentError(str(exc)) from exc
    except MemoryError as exc:
        raise DocumentError(NO_MEMORY) from exc
    if regions:
        r["_materials"] = {c.name: m for c, _, m in mats}
        r["_yields"] = [(reg[0], name, ys) for reg, (name, ys) in zip(regions, yields)]
    APP.sim_result = (key, r)
    out = {k: v for k, v in r.items() if not k.startswith("_")}
    if regions:
        out["bonded_components"] = len(regions)
    return out


@command(mutates=False, category="simulation", mcp=False)
def simulation_results() -> dict:
    """Per-vertex von Mises stress and displacement on the display mesh for the last simulation_run (UI plot)."""
    from openswx.analysis.fea import map_to_mesh
    cached = getattr(APP, "sim_result", None)
    if not cached or cached[0] != _study_key(_sim_doc()):
        raise DocumentError("run the study first (the model changed since the last run)")
    r = cached[1]
    from openswx.analysis.fea import refine_mesh
    mesh = refine_mesh(_sim_doc().mesh(), 2 * r["element_size"])
    for f in mesh["faces"]:
        f["v"] = [round(c, 4) for c in f["v"]]
    out = map_to_mesh(r, _where_solved(_sim_doc(), mesh))
    out["faces"] = mesh["faces"]  # the refined display mesh the per-vertex values refer to
    out.update({k: v for k, v in r.items() if not k.startswith("_")})
    return out


@command(mutates=False, category="simulation")
@says_part_warnings
def frequency_run(modes: int = 5, element_size: float | None = None, mesh: Literal["auto", "tetrahedral", "voxel"] = "auto") -> dict:
    """Frequency study: the first `modes` natural frequencies (Hz) of the part / bonded assembly with the
    study's fixtures (material density and modulus from the library). mesh: as for simulation_run
    (tetrahedral: consistent mass on curvature-based quadratic tetrahedra)."""
    from openswx.analysis import fea_tet
    from openswx.analysis.fea import solve_modal
    doc = _sim_doc()
    body = _study_body(doc)
    if body is None:
        raise DocumentError("the document has no body")
    fixtures, _loads, _con = _resolve_study(doc)
    material, regions = getattr(doc, "material", None), None
    if getattr(doc, "kind", "part") == "assembly":
        mats = []
        for c, shape in doc.assembled_shapes(shown=False):
            m = getattr(c.doc(doc.live_docs), "material", {}) or {}
            if not (m.get("elastic_modulus") and m.get("density")) or m.get("poisson") is None:
                raise DocumentError(f"assign a library material (with elastic modulus, Poisson ratio and density) to {c.name}'s part first")
            mats.append((shape, m))
        material = dict(mats[0][1])
        regions = [(sol, m["elastic_modulus"] / material["elastic_modulus"], m["density"] / material["density"], m["poisson"])
                   for shape, m in mats for sol in shape.solids()]
    key = _study_key(doc)
    try:
        with unlocked():
            solver = fea_tet.solve_modal if _mesh_kind(mesh) == "tetrahedral" else solve_modal
            r = solver(body, material, fixtures, modes, element_size or doc.study.get("element_size"), regions=regions)
    except ValueError as exc:
        raise DocumentError(str(exc)) from exc
    except MemoryError as exc:
        raise DocumentError(NO_MEMORY) from exc
    APP.modal_result = (key, r)
    return {k: v for k, v in r.items() if not k.startswith("_")}


@command(mutates=False, category="simulation", mcp=False)
def frequency_mode_shape(mode: int = 1) -> dict:
    """Normalised mode shape (per display-mesh vertex displacement) of the last frequency_run (UI plot)."""
    from openswx.analysis.fea import map_to_mesh, refine_mesh
    cached = getattr(APP, "modal_result", None)
    if not cached or cached[0] != _study_key(_sim_doc()):
        raise DocumentError("run the frequency study first")
    r = cached[1]
    if not 1 <= mode <= len(r["frequencies_hz"]):
        raise DocumentError(f"mode must be 1..{len(r['frequencies_hz'])}")
    g = dict(r["_grid"], U=r["_grid"]["shapes"][mode - 1])
    mesh = refine_mesh(_sim_doc().mesh(), 2 * r["element_size"])
    out = map_to_mesh({"_grid": g}, _where_solved(_sim_doc(), mesh))
    return {"faces": mesh["faces"], "displacement": out["displacement"], "frequency_hz": r["frequencies_hz"][mode - 1],
            "mode": mode}


@command(mutates=False, category="simulation")
@says_part_warnings
def buckling_run(modes: int = 3, element_size: float | None = None, mesh: Literal["auto", "tetrahedral", "voxel"] = "auto") -> dict:
    """Buckling study (linear): load factors for the study's fixtures and loads; critical load = factor x the
    applied loads (a factor below 1 means the part buckles under them). mesh: as for simulation_run."""
    from openswx.analysis import fea_tet
    from openswx.analysis.fea import solve_buckling
    doc = APP.doc
    if doc.body is None:
        raise DocumentError("the part has no body")
    fixtures, loads, _con = _resolve_study(doc)
    key, body = _study_key(doc), doc.body  # (read before the lock is let go: it can be edited while this runs)
    try:
        with unlocked():
            solver = fea_tet.solve_buckling if _mesh_kind(mesh) == "tetrahedral" else solve_buckling
            r = solver(body, doc.material, fixtures, loads, modes, element_size or doc.study.get("element_size"))
    except ValueError as exc:
        raise DocumentError(str(exc)) from exc
    except MemoryError as exc:
        raise DocumentError(NO_MEMORY) from exc
    APP.buckling_result = (key, r)
    return {k: v for k, v in r.items() if not k.startswith("_")}


@command(mutates=False, category="simulation", mcp=False)
def buckling_mode_shape(mode: int = 1) -> dict:
    """Normalised buckling mode shape per display-mesh vertex of the last buckling_run (UI plot)."""
    from openswx.analysis.fea import map_to_mesh, refine_mesh
    cached = getattr(APP, "buckling_result", None)
    if not cached or cached[0] != _study_key(APP.doc):
        raise DocumentError("run the buckling study first")
    r = cached[1]
    if not 1 <= mode <= len(r["load_factors"]):
        raise DocumentError(f"mode must be 1..{len(r['load_factors'])}")
    g = dict(r["_grid"], U=r["_grid"]["shapes"][mode - 1])
    mesh = refine_mesh(APP.doc.mesh(), 2 * r["element_size"])
    out = map_to_mesh({"_grid": g}, mesh)
    return {"faces": mesh["faces"], "displacement": out["displacement"], "load_factor": r["load_factors"][mode - 1],
            "mode": mode}


@command(category="simulation")
def thermal_add_temperature(face: str, temperature: float) -> dict:
    """Thermal study: hold a face ('FaceN') at a fixed temperature (degC)."""
    ref = _face(APP.doc, face)
    return _study_edit(lambda st: _thermal(APP.doc)["temperatures"].append({"face": ref, "value": temperature}))


@command(category="simulation")
def thermal_add_heat_power(face: str, watts: float) -> dict:
    """Thermal study: heat power (W) entering the part through a face (negative = removed)."""
    ref = _face(APP.doc, face)
    return _study_edit(lambda st: _thermal(APP.doc)["heat"].append({"face": ref, "value": watts}))


@command(category="simulation")
def thermal_add_convection(face: str, coefficient: float, ambient: float = 20.0) -> dict:
    """Thermal study: convection on a face, film coefficient in W/(m^2 K) to an ambient temperature (degC)."""
    ref = _face(APP.doc, face)
    return _study_edit(lambda st: _thermal(APP.doc)["convection"].append({"face": ref, "h": coefficient, "ambient": ambient}))


@command(category="simulation")
def thermal_clear() -> dict:
    """Remove all thermal loads and boundary conditions."""
    return _study_edit(lambda st: st.__setitem__("thermal", {"temperatures": [], "heat": [], "convection": []}))


@command(mutates=False, category="simulation")
@says_part_warnings
def thermal_run(element_size: float | None = None, transient: bool = False, duration: float = 60.0,
                steps: int = 50, initial_temperature: float = 20.0, mesh: Literal["auto", "tetrahedral", "voxel"] = "auto") -> dict:
    """Run the thermal study (material thermal conductivity; mesh as for simulation_run). Steady state by default:
    returns min/max temperature (degC), the heat (W) into the part through each
    temperature boundary (heat_in_per_temperature_boundary, in the order added; negative = out) and their net sum.
    transient=True: the part starts at initial_temperature (degC) and is integrated over `duration` seconds in
    `steps` implicit steps using the material density and specific heat; returns the min/max/mean
    temperature history and the final field."""
    from openswx.analysis import fea_tet
    from openswx.analysis.fea import solve_thermal, solve_thermal_transient
    from openswx.core.geom import resolve_face
    kind = _mesh_kind(mesh)
    doc = APP.doc
    if doc.body is None:
        raise DocumentError("the part has no body")
    th = _thermal(doc)
    rf = lambda r: resolve_face(doc.body, r)  # noqa: E731
    loads = ([(rf(x["face"]), x["value"]) for x in th["temperatures"]],
             [(rf(x["face"]), x["value"]) for x in th["heat"]],
             [(rf(x["face"]), x["h"], x["ambient"]) for x in th["convection"]])
    key, body = _study_key(doc), doc.body  # (read before the lock is let go: it can be edited while this runs)
    try:
        if transient:
            from openswx.core.materials import lookup
            mat = doc.material
            cp = mat.get("specific_heat") or (lookup(mat.get("name") or "") or {}).get("specific_heat")
            with unlocked():
                solver = fea_tet.solve_thermal_transient if kind == "tetrahedral" else solve_thermal_transient
                r = solver(body, mat.get("thermal_conductivity"), mat.get("density"), cp, *loads,
                                            initial=initial_temperature, duration=duration, steps=steps,
                                            element_size=element_size)
        else:
            with unlocked():
                solver = fea_tet.solve_thermal if kind == "tetrahedral" else solve_thermal
                r = solver(body, doc.material.get("thermal_conductivity"), *loads, element_size)
    except ValueError as exc:
        raise DocumentError(str(exc)) from exc
    except MemoryError as exc:
        raise DocumentError(NO_MEMORY) from exc
    APP.thermal_result = (key, r)
    return {k: v for k, v in r.items() if not k.startswith("_")}


@command(mutates=False, category="simulation", mcp=False)
def thermal_results() -> dict:
    """Temperature per display-mesh vertex for the last thermal_run (UI plot)."""
    from openswx.analysis.fea import map_temperature, refine_mesh
    cached = getattr(APP, "thermal_result", None)
    if not cached or cached[0] != _study_key(APP.doc):
        raise DocumentError("run the thermal study first (the model changed since the last run)")
    r = cached[1]
    mesh = refine_mesh(APP.doc.mesh(), 2 * r["element_size"])
    out = map_temperature(r, mesh)
    out["faces"] = mesh["faces"]
    out.update({k: v for k, v in r.items() if not k.startswith("_")})
    return out
