"""Build a tree of sketched flanges using the folded and developed bodies as independent constraints."""
from __future__ import annotations

from collections import Counter
import math

import numpy as np
from build123d import GeomType, Plane, Vector
from nanocct.BRepAdaptor import BRepAdaptor_Surface
from scipy.interpolate import CubicSpline

from openswx.core.document import PartDocument
from openswx.core.features._base import known_mass_properties
from openswx.core.features.sheet_metal import panel_plane
from openswx.core.geom import faces_of_edge, plane_for_normal

from ._base import TOL, _PROGRESS, _Oracle, _log, _plane
from .sketches import _edges_sketch


def _landmarks(face):
    points = [v.center() for v in face.vertices()]
    points.extend(e.arc_center for e in face.edges() if e.geom_type == GeomType.CIRCLE)
    return points


def _allowance(panel, folded, developed, points, radius, angle, thickness):
    """Match corners and hole centres along the hinge. Only the translation across it is unknown."""
    local = [folded.to_local_coords(q) for q in _landmarks(panel)]
    shifts = Counter()
    for q in points:
        target = developed.to_local_coords(q)
        for p in local:
            if abs(p.X - target.X) > 1e-5:
                continue
            shift = target.Y - p.Y
            if angle * radius - 1e-6 <= shift <= angle * (radius + thickness) + 1e-6:
                shifts[round(shift, 7)] += 1
    if not shifts:
        raise ValueError("no matching landmarks on the flat pattern")
    best = shifts.most_common(2)
    if len(best) == 2 and best[0][1] == best[1][1]:
        raise ValueError("ambiguous bend allowance")
    return best[0][0]


def _relief(arc, hinge, sign, radius, angle, flat, developed, allowance):
    ends = [e for e in arc.edges() if e.geom_type != GeomType.LINE]
    if all(e.geom_type == GeomType.CIRCLE for e in ends):
        return None
    # The two ends may have different reliefs. Parameterise each by angle (folded)
    # or distance along the strip (flat), independent of the curve's own parameter.
    stations = np.linspace(0, 1, 65)

    def rails(edges, frame, flat):
        curves = []
        for edge in edges:
            samples = []
            for fraction in stations:
                p = frame.to_local_coords(edge.position_at(float(fraction)))
                s = p.Y / allowance if flat else math.atan2(p.Y, radius - sign * p.Z) / angle
                samples.append((s, p.X))
            s, x = zip(*sorted(samples))
            if abs(s[0]) > 1e-5 or abs(s[-1] - 1) > 1e-5:
                raise ValueError("split bend relief")
            curves.append(CubicSpline(s, x)(stations))
        if len(curves) != 2:
            raise ValueError("expected two bend ends")
        return np.column_stack(sorted(curves, key=lambda c: c[0])).tolist()

    folded = rails(ends, hinge, False)
    flat_ends = []
    for edge in flat.outer_wire().edges():
        a, b = sorted([developed.to_local_coords(edge.position_at(i)) for i in (0, 1)], key=lambda v: v.Y)
        if abs(a.Y) < 1e-5 and abs(b.Y - allowance) < 1e-5 and any(abs(a.X - x) < 1e-5 for x in folded[0]):
            flat_ends.append(edge)
    return {"folded": folded, "flat": rails(flat_ends, developed, True)}


def _sketch(doc, edges, frame, plane=None):
    rotation = np.array([list(v) for v in (frame.x_dir, frame.y_dir, frame.z_dir)]).T
    origin = np.array(list(frame.origin))
    sketch = _edges_sketch(edges, rotation, origin)
    if not sketch:
        raise ValueError("unsupported panel outline")
    params = {"plane": plane or _plane(rotation, origin), "sketch": sketch}
    return doc.add_feature("sketch", params, rebuild=False)["name"]


def _cylinders(shape, thickness):
    """Pair inside and outside skins. Unpaired cylinders include drillings and corner rounds."""
    cylinders = {face: BRepAdaptor_Surface(face.wrapped).Cylinder()
                 for face in shape.faces() if face.geom_type == GeomType.CYLINDER}
    return {face: c for face, c in cylinders.items()
            if any(abs(abs(c.Radius() - other.Radius()) - thickness) < 1e-5
                   and c.Axis().IsCoaxial(other.Axis(), 1e-7, 1e-5) for other in cylinders.values())}


def recognize(shape, blank, *, source=None):
    top, bottom = sorted((f for f in blank.faces() if f.geom_type == GeomType.PLANE),
                         key=lambda f: -f.area)[:2]
    thickness = (top.center() - bottom.center()).dot(top.normal_at())
    if thickness <= 0 or (top.normal_at() + bottom.normal_at()).length > 1e-6:
        raise ValueError("expected a flat sheet")
    # Either skin works. Choose the same side regardless of face enumeration order.
    if max(top.normal_at(), key=abs) < 0:
        top = bottom
    normal = top.normal_at()
    root = max((f for f in shape.faces() if f.geom_type == GeomType.PLANE
                and (normal - f.normal_at()).length < 1e-6
                and abs((f.center() - top.center()).dot(normal)) < 1e-5), key=lambda f: f.area)
    frame = plane_for_normal(normal * root.center().dot(normal), normal)
    points = _landmarks(top)
    cylinders = _cylinders(shape, thickness)
    doc = PartDocument()
    profile = _sketch(doc, root.outer_wire().edges(), frame)
    base = doc.add_feature("base_flange", {"sketch": profile, "thickness": thickness, "reverse": True},
                           rebuild=False)
    visited = set()
    bends = {}

    def visit(face, name, folded, flat):
        visited.add(face)
        holes = [e for wire in face.inner_wires() for e in wire.edges()]
        if holes:
            cut = _sketch(doc, holes, folded, name)
            # Stop at the opposite skin even when a later return overlaps this panel.
            doc.add_feature("cut_extrude", {"sketch": cut, "end_condition": "UpToNext"}, rebuild=False)
        for edge in face.outer_wire().edges():
            if edge.geom_type != GeomType.LINE:
                continue
            for arc in faces_of_edge(shape, edge):
                if arc not in cylinders or arc in visited:
                    continue
                visited.add(arc)
                other, = [e for e in arc.edges() if e.geom_type == GeomType.LINE and not e.is_same(edge)]
                child, = [f for f in faces_of_edge(shape, other) if f.geom_type == GeomType.PLANE]
                if child in visited:
                    raise ValueError("cyclic bend graph")
                cylinder = cylinders[arc]
                a, n = edge.position_at(0.5), face.normal_at()
                sign = 1 if (Vector(cylinder.Location()) - a).dot(n) > 0 else -1
                radius = cylinder.Radius() - (thickness if sign < 0 else 0)
                angle = math.acos(max(-1, min(1, n.dot(child.normal_at()))))
                axis = n.cross(child.normal_at()).normalized() * sign
                hinge = Plane(a, x_dir=axis, z_dir=n)
                line = [folded.to_local_coords(a + axis * (edge.length * side)) for side in (-0.5, 0.5)]
                start, end = [flat.from_local_coords(q) for q in line]
                developed = Plane((start + end) / 2, x_dir=end - start, z_dir=flat.z_dir)
                panel = panel_plane(hinge, sign, cylinder.Radius(), angle, None)
                ba = _allowance(child, panel, developed, points, radius, angle, thickness)
                k = round(min(1.0, max(0.0, (ba / angle - radius) / thickness)), 7)
                ba = angle * (radius + k * thickness)
                relief = _relief(arc, hinge, sign, cylinder.Radius(), angle, top, developed, ba)
                sk = _sketch(doc, child.outer_wire().edges(), panel)
                params = {"sketch": sk, "reference": name, "bend_line": [[q.X, q.Y] for q in line],
                          "flip": sign < 0, "angle": math.degrees(angle), "bend_radius": radius, "k_factor": k}
                if relief:
                    params["relief"] = relief
                if "bend_radius" not in base["params"]:
                    base["params"].update(bend_radius=radius, k_factor=k)
                flange = doc.add_feature("edge_flange", params, rebuild=False)
                bends[arc] = flange
                visit(child, flange["name"], panel, panel_plane(developed, sign, cylinder.Radius(), angle, ba))

    visit(root, base["name"], frame, frame)
    if not bends:
        raise ValueError("no paired bend cylinders")
    if source:
        from .sheet_history import bind_history
        bind_history(doc, *source, shape, bends)
    return doc


def check_body(body, stored):
    """Reject a plausible-looking reconstruction if either the material or the boundary moved."""
    if any(s is None or not s.is_valid or len(s.solids()) != 1 for s in (body, stored)):
        raise ValueError("expected one valid sheet solid")
    actual, reference = known_mass_properties(body), known_mass_properties(stored)
    if actual.get("warning") or reference.get("warning"):
        raise ValueError("cannot verify the sheet against an estimated volume")
    for key in ("volume", "surface_area"):
        if not math.isclose(actual[key], reference[key], rel_tol=1e-6):
            raise ValueError(f"sheet {key} differs from the stored body")
    deviation = _Oracle(stored).deviation(body)
    if not deviation <= TOL:
        raise ValueError(f"sheet boundary differs by {deviation:g} mm")
    return {"volume": actual["volume"], "stored_volume": reference["volume"],
            "area": actual["surface_area"], "stored_area": reference["surface_area"], "deviation": deviation}


def _verify_sheet(candidate, shape, blank):
    checks = []
    for flat, reference in [(True, blank), (False, shape)]:
        if _PROGRESS[0]:
            _PROGRESS[0].send(("stage", "checking the flat pattern" if flat else "checking the folded sheet"))
        candidate.flattened = flat
        errors = candidate.rebuild()["errors"]
        if errors:
            raise ValueError(str(errors))
        checks.append(check_body(candidate.body, reference))
    return checks


def flat_pattern(configs, config):
    """Match the requested folded configuration to a single saved development."""
    suffix = "sm-flat-pattern"
    active = [c for c in configs if (c["active"] if config is None else c["id"] == config)]
    if len(active) != 1 or active[0]["name"].casefold().endswith(suffix):
        return None
    patterns = [c for c in configs if c["name"].casefold().endswith(suffix)]
    if len(patterns) > 1 or len(configs) > 2:
        name = active[0]["name"].casefold() + suffix
        patterns = [c for c in patterns if c["name"].casefold() == name]
    return patterns[0]["id"] if len(patterns) == 1 else None


def rebuild_sheet(path, config, shape, doc, *, tree=None, sketches=None):
    """Only install a complete, independently checked pair. Otherwise continue the ordinary history pass."""
    from openswx.exchange.sldprt import configurations, read_sldprt

    try:
        pattern = flat_pattern(configurations(path), config)
        if pattern is None:
            return None
        if _PROGRESS[0]:
            _PROGRESS[0].send(("stage", "matching bends to the flat pattern"))
        blank, _ = read_sldprt(path, pattern)
    except Exception as exc:
        _log(f"sheet reconstruction skipped: {exc}")
        return None
    sources = [(path, config, tree, sketches), None] if tree else [None]
    for source in sources:
        try:
            candidate = recognize(shape, blank, source=source)
            flat_check, folded_check = _verify_sheet(candidate, shape, blank)
            break
        except Exception as exc:
            _log(f"sheet reconstruction skipped: {type(exc).__name__}: {exc}")
    else:
        return None
    data = candidate.to_dict()
    data["name"] = doc.name
    doc.load_dict(data)
    return {**folded_check, "features": [f["name"] for f in doc.features], "skipped": [], "imported": [],
            "partial": None, "neutral": [], "notes": {}, "flat_pattern": flat_check,
            "sheet_parameters": "resolved features" if source else "geometry"}
