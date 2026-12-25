"""Weldment builders: structural members, end caps and gussets."""
from __future__ import annotations

import math

from build123d import Axis, Compound, Face, Location, Plane, Vector, extrude

from openswx.core.geom import resolve_face

from ._base import Ctx, FeatureError, _compound, _sketch, _solids, apply_op


MIN_MITER = 5.0  # degrees between two members: below this the points of the miter are over 20 widths long


def build_end_cap(ctx: Ctx, p: dict, name: str) -> None:
    """Weldments > End Cap: close the open ends of a structural member's tubes/pipes with plates of
    `thickness`, inset into the member end."""
    if ctx.body is None:
        raise FeatureError("no body")
    member = p["member"]
    info = ctx.info.get(member)
    if not info or "cut_list" not in info:
        raise FeatureError(f"{member} is not a structural member")
    t = float(p.get("thickness", 3.0))
    tools = [tl for _, tl in ctx.tools.get(member, [])]
    caps = []
    from build123d import Face as _F
    for tl in tools:
        for f in tl.faces():
            if f.geom_type.name.lower() != "plane" or not f.inner_wires():
                continue  # only hollow-section end faces (annulus / square ring)
            for iw in f.inner_wires():
                nrm = f.normal_at().normalized()
                cap = extrude(_F(iw), amount=t, dir=-nrm)
                caps.append(cap)
    if not caps:
        raise FeatureError("the member has no open (hollow) ends to cap")
    tool = caps[0]
    for c in caps[1:]:
        tool = tool.fuse(c)
    apply_op(ctx, "add", tool)
    ctx.tools[name] = [("add", tool)]
    ctx.info[name] = {"caps": len(caps)}


def build_gusset(ctx: Ctx, p: dict, name: str) -> None:
    """Weldments > Gusset: a triangular plate (legs d1, d2, `thickness`) in the corner between two
    perpendicular planar faces, centred on their common edge (or at `position` 0..1 along it)."""
    if ctx.body is None:
        raise FeatureError("no body")
    f1, f2 = resolve_face(ctx.body, p["face1"]), resolve_face(ctx.body, p["face2"])
    if f1.geom_type.name.lower() != "plane" or f2.geom_type.name.lower() != "plane":
        raise FeatureError("gusset faces must be planar")
    n1, n2 = f1.normal_at().normalized(), f2.normal_at().normalized()
    if abs(n1.dot(n2)) > 1e-6:
        raise FeatureError("gusset faces must be perpendicular")
    common = [e for e in f1.edges() if any(e.is_same(x) for x in f2.edges())]
    if common:
        e = common[0]
    else:  # faces of different members: use the line where their planes meet, clipped to face 1
        raise FeatureError("the two faces must share an edge (an inside corner)")
    pos = float(p.get("position", 0.5))
    c = e.position_at(pos)
    d1, d2, t = float(p.get("d1", 20.0)), float(p.get("d2", 20.0)), float(p.get("thickness", 3.0))
    ax = (e.position_at(1) - e.position_at(0)).normalized()
    from build123d import Edge as _E, Face as _F, Wire as _W
    P = [c, c + n2 * d1, c + n1 * d2]  # along face1 (away from face2 = +n2) and along face2 (+n1)
    tri = _F(_W([_E.make_line(P[0], P[1]), _E.make_line(P[1], P[2]), _E.make_line(P[2], P[0])]))
    tri = tri.moved(Location(ax * (-t / 2)))
    plate = extrude(tri, amount=t, dir=ax)
    apply_op(ctx, "add", plate)
    ctx.tools[name] = [("add", plate)]


def _member_profile(kind: str, w: float, h: float, t: float, plane: Plane):
    """Cross-section face (centred on the plane origin) for weldment structural members."""
    from build123d import Face as _F, Wire as _W
    if kind == "pipe":
        outer = _W.make_circle(w / 2, plane)
        return _F(outer, [_W.make_circle(w / 2 - t, plane)]) if t > 0 else _F(outer)
    rect = lambda a, b: _W.make_rect(a, b, plane)  # noqa: E731
    if kind in ("square_tube", "rect_tube"):
        return _F(rect(w, h), [rect(w - 2 * t, h - 2 * t)])
    if kind == "solid_bar":
        return _F(rect(w, h))
    if kind == "angle":  # L-section, heel at the origin corner
        pts = [(0, 0), (w, 0), (w, t), (t, t), (t, h), (0, h)]
        from build123d import Edge as _E
        P = [plane.from_local_coords((x - w / 2, y - h / 2)) for x, y in pts]
        return _F(_W([_E.make_line(P[i], P[(i + 1) % len(P)]) for i in range(len(P))]))
    raise FeatureError(f"unknown profile {kind!r}; use square_tube, rect_tube, pipe, angle or solid_bar")


def _symmetry(kind: str, w: float, h: float, faces, centre: Vector) -> dict:
    """How a bar of this profile can be turned and still be the same bar: `rotations` about its axis and `flips`
    end for end about an axis across it (degrees from the profile's x), or `round`: any of them."""
    if kind == "pipe":
        return {"round": True}
    if kind == "angle":
        return {"rotations": [0], "flips": [45] if abs(w - h) < 1e-9 else []}
    if kind != "sketch":
        return ({"rotations": [0, 90, 180, 270], "flips": [0, 45, 90, 135]} if abs(w - h) < 1e-9 else
                {"rotations": [0, 180], "flips": [0, 90]})
    edges = [e for f in faces for e in f.edges()]
    if all(e.geom_type.name == "CIRCLE" and (e.arc_center - centre).length < 1e-6 for e in edges):
        return {"round": True}
    own = Compound([f.moved(Location(centre * -1)) for f in faces])

    def same(axis, degrees):
        both = own.rotate(Axis((0, 0, 0), axis), degrees).intersect(own)
        area = sum(f.area for part in (both if isinstance(both, list) else [both] if both is not None else []) for f in part.faces())
        return abs(area - own.area) < 1e-6 * own.area
    turn = [math.radians(q) for q in (0, 45, 90, 135)]
    return {"rotations": [0] + [q for q in range(45, 360, 45) if same((0, 0, 1), q)],
            "flips": [round(math.degrees(q)) for q in turn if same((math.cos(q), math.sin(q), 0), 180)]}


def _end_shape(faces: list, flat, axis: Plane, side: int) -> dict:
    """One end of a member as numbers that turn with it, seen in the profile's plane: `m1` vectors turn with the
    bar, `m2` ones twice as fast, `m0` do not change. A flat cut is the direction and slope of its tilt; another
    one the area, centre and second moments of its faces (z outwards from the member's middle)."""
    if flat is not None:
        n = axis.to_local_coords(axis.origin + Vector(*flat))
        return {"m0": [], "m1": [[n.X / abs(n.Z), n.Y / abs(n.Z)]], "m2": []}
    from nanocct.BRepGProp import BRepGProp
    from nanocct.GProp import GProp_GProps
    from nanocct.gp import gp_Pnt
    p = GProp_GProps(gp_Pnt(0, 0, 0))
    BRepGProp.SurfaceProperties_s(Compound([f.moved(axis.location.inverse()) for f in faces]).wrapped, p)
    A, c, m = p.Mass(), p.CentreOfMass(), p.MatrixOfInertia()
    return {"m0": [math.sqrt(A), side * c.Z()], "m1": [[c.X(), c.Y()], [-side * m.Value(1, 3) / A, -side * m.Value(2, 3) / A]],
            "m2": [[(m.Value(2, 2) - m.Value(1, 1)) / 2 / A, -m.Value(1, 2) / A]]}


def same_cut(a: dict, b: dict, symmetry: dict) -> bool:
    """Whether two cut-list entries of one profile are the same piece: one can be turned (never mirrored) into the
    other without the profile showing it."""
    if abs(a["length"] - b["length"]) > 1e-3:
        return False
    A, B = ([[(k, complex(*v)) for k in (1, 2) for v in e[f"m{k}"]] for e in p["ends"]] for p in (a, b))
    Z, Y = ([e["m0"] for e in p["ends"]] for p in (a, b))

    def fits(E, M, spin):
        import cmath
        for (e, m), (f, n) in zip(zip(E, M), zip(B, Y)):
            if len(m) != len(n) or any(abs(x - y) > 1e-3 for x, y in zip(m, n)):
                return False
            size = max([1.0, *(abs(v) for _, v in f)])
            if any(abs(v * cmath.exp(1j * k * spin) - w) > 1e-4 * size for (k, v), (_, w) in zip(e, f)):
                return False
        return True

    def spins(E):  # a round bar: turn the first thing that shows a direction into place
        import cmath
        for k in (1, 2):
            for e, f in zip(E, B):
                for (q, v), (p, w) in zip(e, f):
                    if q == p == k and abs(v) > 1e-3 and abs(w) > 1e-3:
                        return [(cmath.phase(w) - cmath.phase(v)) / k]
        return [0.0]
    turned = [[(k, v.conjugate()) for k, v in e] for e in reversed(A)]  # end for end about the profile's x
    if symmetry.get("round"):
        return any(fits(E, M, q) for E, M in ((A, Z), (turned, Z[::-1])) for q in spins(E))
    return (any(fits(A, Z, math.radians(q)) for q in symmetry["rotations"])
            or any(fits(turned, Z[::-1], math.radians(2 * q)) for q in symmetry["flips"]))


def _pieces(tool, sec: Plane, centre: Vector, seg: str) -> list[dict]:
    """Cut-list entries of one member (sec: its profile's plane, z along it; centre: the profile's centre there):
    for each solid (a member cut in two is two pieces) the length of bar it takes, tip to tip along the axis, the
    angle of each end from a square cut (None: not one flat cut), how far the second flat cut is turned about the
    axis from the first (None when either is square or shaped) and the ends' shapes, for same_cut."""
    out = []
    d = sec.z_dir
    axis = Plane(origin=sec.from_local_coords(centre), x_dir=sec.x_dir, z_dir=d)
    for sol in tool.solids():
        ends, faces = {-1: set(), 1: set()}, {-1: [], 1: []}
        for f in sol.faces():
            n = f.normal_at().normalized()
            c = n.dot(d)
            if abs(c) < 1e-6:  # (the sides run along the axis)
                continue
            side = 1 if c > 0 else -1
            ends[side].add(tuple(round(v, 6) + 0.0 for v in n) if f.geom_type.name == "PLANE" else None)
            faces[side].append(f)
        cuts = [next(iter(s)) if len(s) == 1 else None for s in ends.values()]
        angles = [round(math.degrees(math.acos(min(1.0, abs(Vector(*c).normalized().dot(d))))), 2) if c else None for c in cuts]
        box = sol.moved(axis.location.inverse()).bounding_box()
        mid = Plane(origin=axis.origin + d * ((box.min.Z + box.max.Z) / 2), x_dir=axis.x_dir, z_dir=d)
        shapes = [_end_shape(faces[k], c, mid, k) for k, c in zip((-1, 1), cuts)]
        turn = None
        if all(angles):
            a, b = (math.degrees(math.atan2(e["m1"][0][1], e["m1"][0][0])) for e in shapes)
            turn = round((b - a) % 360, 2) % 360
        out.append({"segment": seg, "length": round(box.size.Z, 4), "end_angles": angles, "turn": turn, "ends": shapes})
    return out


def _trimmed(tool, body, d: Vector, hollows: list) -> list:
    """What is left of a member (along d) cut back by the bodies it runs into. The stub that is left inside a hollow
    member it runs into from the side goes too, unless that is all there is: a bar meant to sit in there. Bars that
    pass through anywhere else (between two posts, along inside a wider tube) stay in all their pieces."""
    def less(a, b):  # (cutting everything away gives None)
        left = a.cut(b)
        return list(left.solids()) if left is not None else []
    pieces = less(tool, body)
    kept = [p for p in pieces if not any(
        abs(along.dot(d)) < 1 - 1e-6 and full.is_inside(p.center())
        and sum(q.volume for q in less(p, full)) < 1e-6 * p.volume for full, along in hollows)]
    return kept or pieces


def build_structural_member(ctx: Ctx, p: dict, name: str) -> None:
    """Weldments > Structural Member: sweep a standard profile along every straight segment of a sketch.
    corner = "miter" (default): members meeting at a corner are extended and trimmed on the bisector plane
    (SOLIDWORKS end miter); "none": members stop at the sketch points. profile = "sketch" takes the profile
    from `profile_sketch` (its own x, y coordinates: x along the path sketch's normal, the segment's start at
    the origin); `segments` limits the members to those sketch lines; `trim` cuts the members back where they
    run into the bodies already there (members added after others, as at a frame's corners), and leaves nothing of
    them inside a tube they are butted to."""
    from build123d import Keep
    if p["sketch"] in ctx.curves:  # a 3D sketch: its lines (Edge1, Edge2, ...); profiles oriented about Z / X
        sk, plane = None, Plane.XY
    else:
        sk, plane = _sketch(ctx, p["sketch"])
    kind, w = p.get("profile", "square_tube"), float(p.get("width", 20.0))
    h, t = float(p.get("height", w)), float(p.get("thickness", 2.0))
    miter = p.get("corner", "miter") == "miter"
    own = None
    if kind == "sketch":
        psk, _ = _sketch(ctx, p["profile_sketch"])
        own = psk.profiles(Plane.XY)
        if not own:
            raise FeatureError("the profile sketch has no closed profile")
        bb = Compound(own).bounding_box()
        w = h = max(bb.size.X, bb.size.Y, 1e-3) + 2 * max(abs(bb.min.X), abs(bb.max.X), abs(bb.min.Y), abs(bb.max.Y))
    only = set(p.get("segments") or [])
    segs = []
    if sk is None:
        for i, e in enumerate(ctx.curves[p["sketch"]]):
            eid = f"Edge{i + 1}"
            if e.geom_type.name == "LINE" and (not only or eid in only):
                segs.append((eid, e.position_at(0), e.position_at(1)))
    for eid, e in (sk.entities.items() if sk is not None else []):
        if e["type"] != "line" or e.get("construction") or (only and eid not in only):
            continue
        a = plane.from_local_coords(Vector(*sk.coords(e["p1"]), 0))
        b = plane.from_local_coords(Vector(*sk.coords(e["p2"]), 0))
        if (b - a).length > 1e-9:
            segs.append((eid, a, b))
    if not segs:
        raise FeatureError("the sketch has no straight segments for structural members")
    key = lambda v: (round(v.X, 6), round(v.Y, 6), round(v.Z, 6))  # noqa: E731
    at: dict = {}
    for i, (_, a, b) in enumerate(segs):
        at.setdefault(key(a), []).append(i)
        at.setdefault(key(b), []).append(i)
    ext = 2.0 * max(w, h)
    centre = Vector(0, 0, 0)
    if own is not None:
        centre = sum((f.center() * f.area for f in own), Vector(0, 0, 0)) * (1 / sum(f.area for f in own))
    tools, secs, hollow = [], [], []
    for i, (eid, a, b) in enumerate(segs):
        d = (b - a).normalized()
        L = (b - a).length
        cuts = []  # (corner point, plane normal pointing away from this member)
        e0 = e1 = 0.0
        for end, P, inward in ((0, a, d), (1, b, -d)):
            others = [j for j in at[key(P)] if j != i]
            if not miter or len(others) != 1:
                continue
            _, oa, ob = segs[others[0]]
            dj = ((ob - oa) if key(oa) == key(P) else (oa - ob)).normalized()  # from P into the other member
            di = -inward  # along this member towards P
            if abs(di.dot(dj)) > 1 - 1e-9:
                continue  # collinear: no miter
            half = math.acos(max(-1.0, min(1.0, -di.dot(dj)))) / 2  # half the angle between the two members
            if math.degrees(2 * half) < MIN_MITER:
                raise FeatureError(f"{eid} and {segs[others[0]][0]} meet at {math.degrees(2 * half):.3g} degrees: too sharp "
                                   f"for a miter (at least {MIN_MITER:g}); use corner = none and trim one of them")
            # the outer corner of the profile meets its twin this far beyond the sketch point
            tip = max(ext, 1.05 * math.hypot(w, h) / 2 / math.tan(half))
            nrm = (di + dj).normalized()  # miter plane bisects the corner (contains inner and outer corner lines)
            cuts.append((P, nrm))
            if end == 0:
                e0 = tip
            else:
                e1 = tip
        sec = Plane(origin=a - d * e0, x_dir=plane.z_dir if abs(d.dot(plane.z_dir)) < 0.99 else plane.x_dir, z_dir=d)
        faces = [f.moved(Location(sec)) for f in own] if own is not None else [_member_profile(kind, w, h, t, sec)]

        def bar(faces):
            tool = None
            for f in faces:
                piece = extrude(f, amount=L + e0 + e1, dir=d)
                tool = piece if tool is None else tool.fuse(piece)
            for P, nrm in cuts:
                mid = a + d * (L / 2)
                keep = Keep.BOTTOM if (mid - P).dot(nrm) < 0 else Keep.TOP
                tool = tool.split(Plane(origin=P, z_dir=nrm), keep=keep)
            return tool
        tool = bar(faces)
        if any(f.inner_wires() for f in faces):  # with its hollow filled, for members trimmed against it later
            hollow.append((bar([Face(f.outer_wire()) for f in faces]), d))
        secs.append(sec)
        tools.append(tool)
    if p.get("trim") and ctx.body is not None:  # trimmed back where they run into the bodies already there
        inside = [x for xs in ctx.hollow.values() for x in xs]
        left = [(_trimmed(tl, ctx.body, sec.z_dir, inside), sec, seg) for tl, sec, seg in zip(tools, secs, segs)]
        left = [(_compound(ps), sec, seg) for ps, sec, seg in left if ps]
        if not left:
            raise FeatureError("the members lie entirely inside the existing bodies")
        tools, secs, segs = zip(*left)
    # what has to be cut, measured on the members as they were left by the miters and the trimming
    cut_list = [c for tl, sec, (eid, _a, _b) in zip(tools, secs, segs) for c in _pieces(tl, sec, centre, eid)]
    if p.get("merge", True):
        tool = tools[0]
        for tl in tools[1:]:
            tool = tool.fuse(tl)
        apply_op(ctx, "add", tool, True)
    else:  # one body per member, as SOLIDWORKS keeps them
        tool = _compound([sol for tl in tools for sol in tl.solids()])
        ctx.body = _compound((_solids(ctx.body) if ctx.body is not None else []) + list(tool.solids()))
    ctx.tools[name] = [("add", tool)]
    ctx.hollow[name] = hollow
    desc = {"square_tube": f"SQ TUBE {w:g} x {w:g} x {t:g}", "rect_tube": f"RECT TUBE {w:g} x {h:g} x {t:g}",
            "pipe": f"PIPE {w:g} OD x {t:g}", "angle": f"ANGLE {w:g} x {h:g} x {t:g}", "solid_bar": f"BAR {w:g} x {h:g}",
            "sketch": f"PROFILE {p.get('profile_sketch')}"}[kind]
    ctx.info[name] = {"members": len(tools), "profile": kind, "description": desc, "cut_list": cut_list, "symmetry": _symmetry(kind, w, h, own, centre),
                      "corner": "miter" if miter else "none"}
