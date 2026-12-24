"""CAM: 3-axis milling and drilling toolpaths for a part, with G-code (like SOLIDWORKS CAM / CAMWorks Standard).

The part is seen from the tool side as a height map (the highest material over each point, from the
tessellated body). Z-level roughing clears every level down to the part's bottom with a zig-zag and a
contour pass that keep `leave` mm of stock on walls and floors, going around the outside of the part however
thin the stock is there; finishing then takes the walls (a contour
pass at each level) and the flat floors (found from the B-rep's upward planar faces) to size. The raster only
finds the way: the distance from the tool centre to the part is measured to the part's own outline above the
cutting level (_Outline), so walls thinner than a cell count too. The tool keeps the tool radius, `leave` and a
margin of about a quarter of a cell (_slack: the tessellation, the straight chords of the path and the
interpolation between cells) away, so what is not exact leaves material and never cuts into the part. Only a
3D finish (finish_3d) works on the height map alone, and beside a steep wall is exact to within a cell. Holes along the tool axis (B-rep cylinders,
grouped by axis and radius, reachable from above) are drilled with canned cycles and left out of the
milling. A stock-removal simulation on the same raster reports gouges (none expected) and the material left,
with a warning that gives the amount and the reason where it is more than the raster's precision.
"""

from __future__ import annotations

import math

import numpy as np

# cutting speed for carbide tools (m/min) and chip load per tooth as a fraction of the tool diameter
MATERIALS = {
    "aluminum": (300.0, 0.010), "brass": (200.0, 0.008), "plastic": (250.0, 0.012), "mild_steel": (120.0, 0.006),
    "stainless": (80.0, 0.004), "titanium": (50.0, 0.004), "cast_iron": (100.0, 0.006)}
MAX_RPM = 18000
RAPID = 10000.0  # mm/min, for the time estimate
TOOL_CHANGE_S = 10.0
POSTS = ("fanuc", "linuxcnc", "grbl")


def feeds(material: str, diameter: float, flutes: int = 3, drill: bool = False) -> dict:
    """Spindle speed and feeds from the material's cutting speed and chip load (a starting point)."""
    vc, k = MATERIALS[material]
    if drill:
        vc *= 0.6
    rpm = min(MAX_RPM, vc * 1000 / (math.pi * diameter))
    if drill:
        f = rpm * 2 * k * diameter  # feed per revolution ~ two chip loads
        return {"rpm": round(rpm), "feed": round(f, 1), "plunge": round(f, 1)}
    f = rpm * k * diameter * flutes
    return {"rpm": round(rpm), "feed": round(f, 1), "plunge": round(f * 0.3, 1)}


def setup_rotation(setup: str) -> np.ndarray:
    """Rotation taking part coordinates to machine coordinates (the tool comes down from machine +Z)."""
    s = setup.upper().strip()
    R = {"+Z": np.eye(3), "-Z": np.diag([1.0, -1.0, -1.0]),
         "+Y": np.array([[1.0, 0, 0], [0, 0, -1], [0, 1, 0]]), "-Y": np.array([[1.0, 0, 0], [0, 0, 1], [0, -1, 0]]),
         "+X": np.array([[0.0, 0, -1], [0, 1, 0], [1, 0, 0]]), "-X": np.array([[0.0, 0, 1], [0, 1, 0], [-1, 0, 0]])}
    if s not in R:
        raise ValueError("setup must be +Z, -Z, +X, -X, +Y or -Y (the side the tool comes from)")
    return R[s]


def _mesh(body, tolerance: float):
    """The body's triangles, at most `tolerance` mm off its faces. On a copy: the body may carry a coarser mesh for
    the display, and build123d's own tolerance is relative to the size of each edge."""
    from build123d import Compound
    from nanocct.BRepBuilderAPI import BRepBuilderAPI_Copy
    from nanocct.BRepMesh import BRepMesh_IncrementalMesh
    copy = BRepBuilderAPI_Copy(body.wrapped, False, False).Shape()
    BRepMesh_IncrementalMesh(copy, tolerance, False, 0.5, True)
    return Compound(copy).tessellate(1e9)  # (only reads the mesh that is there)


def heightmap(V: np.ndarray, T: np.ndarray, x0: float, y0: float, cell: float, n: tuple) -> np.ndarray:
    """Highest triangle over each cell centre (machine coordinates); -inf where there is none."""
    H = np.full(n, -np.inf)
    for at, m, z, _up in _triangles(V, T, x0, y0, cell, n, 1e-9):
        sub = H[at]
        np.maximum(sub, np.where(m, z, -np.inf), out=sub)
    return H


def thickness(V: np.ndarray, T: np.ndarray, grid) -> np.ndarray:
    """Solid material along the tool axis through each cell (upward triangles less downward ones). Sampled a
    hair off the cell centres, so that a line never runs along an edge two triangles share."""
    out = np.zeros(grid.n)
    dx, dy = grid.cell * 1.234e-4, grid.cell * 2.718e-4
    for at, m, z, up in _triangles(V, T, grid.x0 + dx, grid.y0 + dy, grid.cell, grid.n, 0.0):
        out[at] += np.where(m, z if up else -z, 0.0)
    return out


def _triangles(V, T, x0, y0, cell, n, tol):
    """The cells under each triangle: (index of the block, mask in it, height there, faces up)."""
    nx, ny = n
    P = V[T]  # (m, 3, 3)
    a, b, c = P[:, 0], P[:, 1], P[:, 2]
    area = (b[:, 0] - a[:, 0]) * (c[:, 1] - a[:, 1]) - (c[:, 0] - a[:, 0]) * (b[:, 1] - a[:, 1])
    keep = np.abs(area) > 1e-12  # vertical triangles have no top area
    lo = np.floor((P[keep, :, :2].min(axis=1) - [x0, y0]) / cell - 0.5).astype(int) + 1
    hi = np.floor((P[keep, :, :2].max(axis=1) - [x0, y0]) / cell - 0.5).astype(int)
    for pa, pb, pc, ar, (i0, j0), (i1, j1) in zip(a[keep], b[keep], c[keep], area[keep], lo, hi):
        i0, j0, i1, j1 = max(i0, 0), max(j0, 0), min(i1, nx - 1), min(j1, ny - 1)
        if i1 < i0 or j1 < j0:
            continue
        X = x0 + (np.arange(i0, i1 + 1) + 0.5) * cell
        Y = y0 + (np.arange(j0, j1 + 1) + 0.5) * cell
        X, Y = np.meshgrid(X, Y, indexing="ij")
        w0 = ((pb[0] - X) * (pc[1] - Y) - (pc[0] - X) * (pb[1] - Y)) / ar
        w1 = ((pc[0] - X) * (pa[1] - Y) - (pa[0] - X) * (pc[1] - Y)) / ar
        w2 = 1 - w0 - w1
        m = (w0 >= -tol) & (w1 >= -tol) & (w2 >= -tol)
        if not m.any():
            continue
        yield (slice(i0, i1 + 1), slice(j0, j1 + 1)), m, w0 * pa[2] + w1 * pb[2] + w2 * pc[2], ar > 0


# marching squares: corners b0 (i, j), b1 (i+1, j), b2 (i+1, j+1), b3 (i, j+1); edges B, R, T, L
_SEGS = {1: [("L", "B")], 2: [("B", "R")], 3: [("L", "R")], 4: [("R", "T")], 6: [("B", "T")], 7: [("L", "T")],
         8: [("T", "L")], 9: [("B", "T")], 11: [("R", "T")], 12: [("L", "R")], 13: [("B", "R")], 14: [("L", "B")]}
_SADDLE = {5: ([("B", "R"), ("T", "L")], [("L", "B"), ("R", "T")]),  # (centre inside, centre outside)
           10: ([("L", "B"), ("R", "T")], [("B", "R"), ("T", "L")])}


def contours(G: np.ndarray, x0: float, y0: float, cell: float) -> list[np.ndarray]:
    """Closed iso-lines G = 0 (G sampled at cell centres, negative along the border) as (k, 2) arrays."""
    nx, ny = G.shape
    ins = G >= 0
    b0, b1, b2, b3 = ins[:-1, :-1], ins[1:, :-1], ins[1:, 1:], ins[:-1, 1:]
    case = b0 * 1 + b1 * 2 + b2 * 4 + b3 * 8
    centre = (G[:-1, :-1] + G[1:, :-1] + G[1:, 1:] + G[:-1, 1:]) >= 0

    def edge(name, I, J):
        if name == "B":
            ia, ja, ib, jb, eid = I, J, I + 1, J, (J * nx + I) * 2
        elif name == "T":
            ia, ja, ib, jb, eid = I, J + 1, I + 1, J + 1, ((J + 1) * nx + I) * 2
        elif name == "L":
            ia, ja, ib, jb, eid = I, J, I, J + 1, (J * nx + I) * 2 + 1
        else:
            ia, ja, ib, jb, eid = I + 1, J, I + 1, J + 1, (J * nx + I + 1) * 2 + 1
        ga, gb = G[ia, ja], G[ib, jb]
        t = ga / (ga - gb)
        x = x0 + (ia + t * (ib - ia) + 0.5) * cell
        y = y0 + (ja + t * (jb - ja) + 0.5) * cell
        return eid, np.stack([x, y], 1)

    ids, pts = [], []
    jobs = [(case == c, s) for c, s in _SEGS.items()]
    for c, (yes, no) in _SADDLE.items():
        jobs += [((case == c) & centre, yes), ((case == c) & ~centre, no)]
    for mask, segs in jobs:
        I, J = np.nonzero(mask)
        if not len(I):
            continue
        for a, b in segs:
            ea, pa = edge(a, I, J)
            eb, pb = edge(b, I, J)
            ids.append(np.stack([ea, eb], 1))
            pts.append(np.stack([pa, pb], 1))
    if not ids:
        return []
    ids, pts = np.concatenate(ids), np.concatenate(pts)
    point, nbr = {}, {}
    for k, (ea, eb) in enumerate(ids.tolist()):
        point[ea], point[eb] = pts[k, 0], pts[k, 1]
        nbr.setdefault(ea, []).append(eb)
        nbr.setdefault(eb, []).append(ea)
    seen, out = set(), []
    for start in nbr:
        if start in seen:
            continue
        loop, prev, cur = [start], None, start
        seen.add(start)
        while True:
            nxt = [e for e in nbr[cur] if e != prev]
            if not nxt:
                break
            prev, cur = cur, nxt[0]
            if cur == start or cur in seen:
                break
            seen.add(cur)
            loop.append(cur)
        if len(loop) > 2:
            out.append(np.array([point[e] for e in loop]))
    return out


def simplify(P: np.ndarray, tol: float, closed: bool = True) -> np.ndarray:
    """Ramer-Douglas-Peucker; a closed loop comes back closed (last point = first)."""
    if closed:
        P = np.vstack([P, P[:1]])
    keep = np.zeros(len(P), bool)
    keep[0] = keep[-1] = True
    stack = [(0, len(P) - 1)]
    while stack:
        i, j = stack.pop()
        if j <= i + 1:
            continue
        a, b = P[i], P[j]
        d = b - a
        L = math.hypot(*d)
        seg = P[i + 1:j] - a
        dist = np.abs(seg[:, 0] * d[1] - seg[:, 1] * d[0]) / L if L > 1e-12 else np.hypot(seg[:, 0], seg[:, 1])
        k = int(np.argmax(dist))
        if dist[k] > tol:
            m = i + 1 + k
            keep[m] = True
            stack += [(i, m), (m, j)]
    return P[keep]


def find_holes(body, R: np.ndarray, max_diameter: float) -> list[dict]:
    """Cylindrical holes along the machine Z axis: [{x, y, diameter, top, bottom}] (machine coordinates,
    before the origin shift). Faces of one hole (split cylinders) are grouped by axis and radius."""
    from nanocct.BRepAdaptor import BRepAdaptor_Surface
    from nanocct.BRepTools import BRepTools
    from nanocct.GeomAbs import GeomAbs_Cylinder
    groups = {}
    for f in body.faces():
        ad = BRepAdaptor_Surface(f.wrapped)
        if ad.GetType() != GeomAbs_Cylinder:
            continue
        cyl = ad.Cylinder()
        ax = cyl.Axis().Direction()
        d = R @ np.array([ax.X(), ax.Y(), ax.Z()])
        if abs(d[2]) < 0.9999:
            continue
        r = cyl.Radius()
        if 2 * r > max_diameter + 1e-9:
            continue
        loc = cyl.Axis().Location()
        o = R @ np.array([loc.X(), loc.Y(), loc.Z()])
        c = f.center()
        nn = R @ np.array(tuple(f.normal_at(c)))
        pc = R @ np.array([c.X, c.Y, c.Z])
        if np.dot(nn[:2], o[:2] - pc[:2]) <= 0:  # normal away from the axis: a boss, not a hole
            continue
        u0, u1, _v0, _v1 = BRepTools.UVBounds_s(f.wrapped)
        bb = f.bounding_box()
        corners = np.array([[x, y, z] for x in (bb.min.X, bb.max.X) for y in (bb.min.Y, bb.max.Y)
                            for z in (bb.min.Z, bb.max.Z)]) @ R.T
        key = (round(o[0], 3), round(o[1], 3), round(r, 4))
        g = groups.setdefault(key, {"x": o[0], "y": o[1], "diameter": 2 * r, "top": -np.inf, "bottom": np.inf, "span": 0.0})
        g["top"] = max(g["top"], corners[:, 2].max())
        g["bottom"] = min(g["bottom"], corners[:, 2].min())
        g["span"] += u1 - u0
    return [g for g in groups.values() if g["span"] >= 2 * math.pi - 1e-3]


def _runs(row: np.ndarray, xs: np.ndarray) -> list[tuple[float, float]]:
    """Intervals of a row where the field is >= 0, ends interpolated to the zero crossing."""
    ins = row >= 0
    if not ins.any():
        return []
    d = np.diff(ins.astype(np.int8))
    starts = list(np.nonzero(d == 1)[0] + 1)
    ends = list(np.nonzero(d == -1)[0])
    if ins[0]:
        starts.insert(0, 0)
    if ins[-1]:
        ends.append(len(row) - 1)
    out = []
    for s, e in zip(starts, ends):
        a = xs[s] if s == 0 else xs[s - 1] + (xs[s] - xs[s - 1]) * row[s - 1] / (row[s - 1] - row[s])
        b = xs[e] if e == len(row) - 1 else xs[e] + (xs[e + 1] - xs[e]) * row[e] / (row[e] - row[e + 1])
        if b - a > 1e-6:
            out.append((a, b))
    return out


def _along(A: np.ndarray, B: np.ndarray, step: float) -> np.ndarray:
    """Points on the segments A-B (k, 3), ends included, at most `step` apart in plan."""
    n = np.ceil(np.hypot(*(B - A)[:, :2].T) / step).astype(int) + 2
    first = np.repeat(np.cumsum(n) - n, n)
    t = (np.arange(n.sum()) - first) / np.repeat(n - 1, n)
    return np.repeat(A, n, axis=0) + np.repeat(B - A, n, axis=0) * t[:, None]


def _lifted(z: np.ndarray, by: float, floors: list) -> np.ndarray:
    """Heights raised by what a curved face can be above its mesh, but never past a flat floor: what ends at the
    floor's height does not stand above it."""
    out = z + by
    for f in floors:
        out = np.where((z <= f + 1e-6) & (out > f), np.maximum(z, f), out)
    return out


class _Outline:
    """The edge, in plan, of the part's material above any height: points at most half a cell apart on the mesh
    edges above it and on the section there. Unlike the height map it misses nothing between cell centres. V is
    lifted (_lifted)."""

    def __init__(self, V, T, grid):
        self.grid, self.P = grid, V[T]
        e = np.unique(np.sort(np.vstack([T[:, [0, 1]], T[:, [1, 2]], T[:, [2, 0]]]), axis=1), axis=0)
        self.edges = _along(V[e[:, 0]], V[e[:, 1]], grid.cell / 2)

    def add_circle(self, x, y, radius, z):
        a = np.linspace(0, 2 * math.pi, int(4 * math.pi * radius / self.grid.cell) + 8)
        self.edges = np.vstack([self.edges, np.stack([x + radius * np.cos(a), y + radius * np.sin(a), np.full(len(a), z)], 1)])

    def at(self, z, over):
        """The points (k, 2) for the material above z; over: the cells it covers (what lies well inside them is
        left out)."""
        from scipy.ndimage import binary_erosion
        up = self.P[:, :, 2] > z
        cut = up.any(axis=1) & ~up.all(axis=1)
        ends = []
        if cut.any():
            P, up = self.P[cut], up[cut]
            odd = np.argmax(up == (up.sum(axis=1) == 1)[:, None], axis=1)  # the corner alone on its side of z
            k = np.arange(len(P))
            for j in (1, 2):
                a, b = P[k, odd], P[k, (odd + j) % 3]
                ends.append(a + (b - a) * ((z - a[:, 2]) / (b[:, 2] - a[:, 2]))[:, None])
        Q = np.vstack([self.edges[self.edges[:, 2] > z]] + ([_along(*ends, self.grid.cell / 2)] if ends else []))[:, :2]
        return Q[~binary_erosion(over, np.ones((3, 3), bool))[self.grid.idx(Q[:, 0], Q[:, 1])]]

    def missed(self, H):
        """H with the heights of what lies between its cell centres, such as a wall thinner than a cell."""
        from scipy.ndimage import maximum_filter
        at = self.grid.idx(self.edges[:, 0], self.edges[:, 1])
        new = self.edges[:, 2] > maximum_filter(H, 3)[at] + 0.05 * self.grid.cell
        out = H.copy()
        np.maximum.at(out, (at[0][new], at[1][new]), self.edges[new, 2])
        return out


class _Grid:
    def __init__(self, x0, y0, cell, n):
        self.x0, self.y0, self.cell, self.n = x0, y0, cell, n
        self.xs = x0 + (np.arange(n[0]) + 0.5) * cell
        self.ys = y0 + (np.arange(n[1]) + 0.5) * cell
        self.X, self.Y = np.meshgrid(self.xs, self.ys, indexing="ij")

    def idx(self, x, y):
        i = np.clip(np.floor((np.asarray(x) - self.x0) / self.cell).astype(int), 0, self.n[0] - 1)
        j = np.clip(np.floor((np.asarray(y) - self.y0) / self.cell).astype(int), 0, self.n[1] - 1)
        return i, j


CHORD = 0.1  # how far the path's straight chords may be off its contour, in cells
MESH = 0.125  # how far the tessellation may be off the part's faces, in cells
LINK = 0.02  # how far a move between passes may be inside the limit, in cells


def _slack(cell: float, r: float) -> float:
    """What the tool stays away beyond its radius, for all that is not exact: the above, and the distance to the
    part taken straight between points a cell apart (it is off by at most cell squared / 8 r along each axis)."""
    return (CHORD + MESH + LINK) * cell + cell * cell / (2 * r)


def _clear_field(H, outline, grid, z, clearance, box):
    """>= 0 where the tool centre may go at level z: `clearance` away from material above z, inside the box. The
    distance is exact near the limit, and to the nearest cell elsewhere."""
    from scipy.ndimage import distance_transform_edt
    from scipy.spatial import cKDTree
    z += 1e-6  # (a floor at z is not above it)
    over = H > z
    P = outline.at(z, over)
    near = over.copy()
    near[grid.idx(P[:, 0], P[:, 1])] = True
    F = (distance_transform_edt(~near) * grid.cell if near.any() else np.full(H.shape, 1e9)) - clearance
    band = (np.abs(F) <= 2.5 * grid.cell) & ~over
    if band.any():
        F[band] = cKDTree(P).query(np.stack([grid.X[band], grid.Y[band]], 1))[0] - clearance
    return np.minimum.reduce([F, grid.X - box[0], box[2] - grid.X, grid.Y - box[1], box[3] - grid.Y])


def _passes_zigzag(F, grid, z, stepover, restrict=None):
    """Zig-zag rows (along X) over F >= 0 at level z; restrict: optional mask the rows must touch."""
    ys = np.arange(grid.ys[0] + stepover / 2, grid.ys[-1], stepover)
    passes = []
    for k, y in enumerate(ys):
        j = int(np.clip(round((y - grid.y0) / grid.cell - 0.5), 0, grid.n[1] - 1))
        for a, b in _runs(F[:, j], grid.xs):
            if restrict is not None:
                i0, _ = grid.idx(a, y)
                i1, _ = grid.idx(b, y)
                if not restrict[i0:i1 + 1, j].any():
                    continue
            y_ = float(grid.ys[j])
            p = [(a, y_, z), (b, y_, z)]
            passes.append(p if k % 2 == 0 else p[::-1])
    return passes


def _passes_contour(F, grid, z, r, stock):
    """Contour passes on F = 0 at level z, oriented with the cleared side on the left (the material wall
    on the right: climb milling with an M3 spindle). A loop that keeps a tool of radius r off the stock box cuts
    nothing and is left out."""
    out = []
    for P in contours(F, grid.x0, grid.y0, grid.cell):
        outside = np.maximum(np.maximum(stock[:2] - P, P - stock[2:]), 0.0)
        if np.hypot(*outside.T).min() >= r - 1e-6:
            continue
        P = simplify(P, CHORD * grid.cell)
        if len(P) < 3:
            continue
        d = P[1] - P[0]
        m = (P[0] + P[1]) / 2
        L = math.hypot(*d) or 1.0
        right = m + np.array([d[1], -d[0]]) / L * grid.cell
        i, j = grid.idx(right[0], right[1])
        if F[i, j] >= 0:
            P = P[::-1]
        out.append([(float(x), float(y), z) for x, y in P])
    return out


def _link(passes, ok, safe_z):
    """Order passes greedily (nearest start next) and join them: a feed move when the straight line stays in
    the cleared area at the same level, otherwise retract / rapid / plunge. Moves: (kind, (x, y, z))."""
    moves, todo, cur = [], list(passes), None
    while todo:
        k = 0 if cur is None else int(np.argmin([math.dist(cur[:2], p[0][:2]) for p in todo]))
        p = todo.pop(k)
        if cur is not None and abs(cur[2] - p[0][2]) < 1e-9 and ok(cur, p[0]):
            moves.append(("feed", p[0]))
        else:
            if cur is not None:
                moves.append(("rapid", (cur[0], cur[1], safe_z)))
            moves.append(("rapid", (p[0][0], p[0][1], safe_z)))
            moves.append(("plunge", p[0]))
        moves += [("feed", q) for q in p[1:]]
        cur = p[-1]
    if cur is not None:
        moves.append(("rapid", (cur[0], cur[1], safe_z)))
    return moves


def _segment_ok(F, grid):
    from scipy.ndimage import map_coordinates

    def ok(a, b):
        n = max(2, int(math.dist(a[:2], b[:2]) / (grid.cell * 0.5)) + 1)
        t = np.linspace(0, 1, n)
        at = [(a[k] + (b[k] - a[k]) * t - o) / grid.cell - 0.5 for k, o in ((0, grid.x0), (1, grid.y0))]
        return bool((map_coordinates(F, at, order=1, mode="nearest") >= -LINK * grid.cell).all())
    return ok


MAX_PASSES = 2000
MAX_CELLS = 40_000_000


def _levels(top, bottom, step, floors):
    """Cutting levels from the top down: every floor and the bottom exactly, and steps of `step` between them
    (a step closer than 0.05 mm to a floor is dropped, never the floor)."""
    exact = {round(float(v), 6) for v in [bottom, *(f for f in floors if bottom - 1e-9 <= f < top)]}
    steps = (round(float(v), 6) for v in np.arange(top - step, bottom - 1e-9, -step))
    return sorted(exact | {v for v in steps if all(abs(v - f) >= 0.05 for f in exact)}, reverse=True)


def _dilate(mask, dist, cell):
    from scipy.ndimage import distance_transform_edt
    if not mask.any():
        return mask
    return distance_transform_edt(~mask) * cell <= dist


def generate(body, setup: str = "+Z", tool_diameter: float = 6.0, flutes: int = 3, stepdown: float | None = None,
             stepover: float | None = None, leave: float = 0.3, stock_margin: float = 1.0, stock_top: float = 1.0,
             material: str = "aluminum", drill: bool = True, max_drill_diameter: float = 20.0,
             tolerance: float | None = None, safe_height: float = 5.0) -> dict:
    """Roughing, finishing and drilling for `body` seen from `setup`. Returns the operations (machine
    coordinates, origin at the stock's top front-left corner), tools, holes and the stock-removal check."""
    if material not in MATERIALS:
        raise ValueError(f"material must be one of {', '.join(MATERIALS)}")
    if tool_diameter <= 0 or leave < 0:
        raise ValueError("the tool diameter must be positive and the stock to leave not negative")
    if flutes < 1:
        raise ValueError("the tool needs at least one flute")
    if tolerance is not None and tolerance <= 0:
        raise ValueError("the tolerance must be positive")
    if (stepdown or 1) <= 0 or (stepover or 1) <= 0 or stock_margin < 0 or stock_top < 0:
        raise ValueError("the stepdown and stepover must be positive and the stock allowances not negative")
    R = setup_rotation(setup)
    r = tool_diameter / 2
    stepdown = stepdown or tool_diameter * 0.5
    stepover = stepover or tool_diameter * 0.45
    if stepover > tool_diameter * 0.95:
        raise ValueError("the stepover must be under the tool diameter")
    cell = float(tolerance or min(0.25, max(0.05, tool_diameter / 30)))
    verts, tris = _mesh(body, MESH * cell)
    V = np.array([(v.X, v.Y, v.Z) for v in verts]) @ R.T
    T = np.array(tris, dtype=int)
    plo, phi = V.min(axis=0), V.max(axis=0)
    # (a unit slip, metres for millimetres say, would otherwise work for hours, with nothing to stop it)
    passes = (phi[2] - plo[2] + stock_top) / stepdown
    if passes > MAX_PASSES:
        raise ValueError(f"that is {passes:,.0f} passes of {stepdown:g} mm from the top of the stock (at most "
                         f"{MAX_PASSES:,}): check stock_top and stepdown")
    cells = (phi[0] - plo[0] + 2 * stock_margin) * (phi[1] - plo[1] + 2 * stock_margin) / cell ** 2
    if cells > MAX_CELLS:
        raise ValueError(f"a raster of {cells:,.0f} cells is too fine for this part: set a larger tolerance (it is {cell:g} mm)")
    stock = np.array([plo[0] - stock_margin, plo[1] - stock_margin, phi[0] + stock_margin, phi[1] + stock_margin])
    shift = np.array([-stock[0], -stock[1], -(phi[2] + stock_top)])  # origin: stock top, front-left corner
    V = V + shift
    stock = stock + [shift[0], shift[1], shift[0], shift[1]]
    top_z, bottom_z = 0.0, float(plo[2] + shift[2])
    # the tool centre may go this far outside the stock: enough to pass around the part where it is widest (and
    # then clear of the stock, where the loop around the limit itself cuts nothing)
    around = r + leave + 3 * cell - stock_margin
    reach_out = max(r, around) if around > r * 0.5 else r * 0.5
    pad = max(r, reach_out) + 3 * cell
    x0, y0 = stock[0] - pad, stock[1] - pad
    n = (int(math.ceil((stock[2] - stock[0] + 2 * pad) / cell)), int(math.ceil((stock[3] - stock[1] + 2 * pad) / cell)))
    if n[0] * n[1] > 6e6:
        raise ValueError(f"the raster would have {n[0] * n[1]:,} cells: raise the tolerance")
    grid = _Grid(x0, y0, cell, n)
    H = heightmap(V, T, x0, y0, cell, n)
    part_H = H.copy()
    box = (stock[0] - reach_out, stock[1] - reach_out, stock[2] + reach_out, stock[3] + reach_out)
    safe_z = top_z + safe_height

    from nanocct.BRepAdaptor import BRepAdaptor_Surface
    from nanocct.GeomAbs import GeomAbs_Plane
    floors = []
    for f in body.faces():  # flat floors: upward planar faces
        if BRepAdaptor_Surface(f.wrapped).GetType() != GeomAbs_Plane:
            continue
        c = f.center()
        if (R @ np.array(tuple(f.normal_at(c))))[2] > 0.9999:
            floors.append(float((R @ np.array([c.X, c.Y, c.Z]))[2] + shift[2]))

    H = _lifted(H, MESH * cell, floors)
    outline = _Outline(np.column_stack([V[:, :2], _lifted(V[:, 2], MESH * cell, floors)]), T, grid)
    seen = outline.missed(H)
    whole_H = np.where(seen > H, seen, part_H)  # the part with what lies between the cell centres
    holes = []
    if drill:
        for h in find_holes(body, R, max_drill_diameter):
            h = {**h, "x": h["x"] + shift[0], "y": h["y"] + shift[1], "top": h["top"] + shift[2], "bottom": h["bottom"] + shift[2]}
            away = (grid.X - h["x"]) ** 2 + (grid.Y - h["y"]) ** 2
            core = away <= (h["diameter"] / 2 - 2 * cell) ** 2 if h["diameter"] > 4 * cell else np.zeros(n, bool)
            core[grid.idx(h["x"], h["y"])] = True
            solid = float(part_H[core].max())  # the highest material the drill would meet
            if solid > h["top"] - 1e-3:
                continue  # something above the hole: not reachable from this side
            h["bottom"] = max(h["bottom"], solid)  # (a second hole behind a web shares the axis: stop at the web)
            inside = away <= (h["diameter"] / 2 + cell) ** 2
            H[inside] = np.maximum(H[inside], h["top"])  # the mill leaves the hole to the drill
            outline.add_circle(h["x"], h["y"], h["diameter"] / 2, h["top"])
            holes.append({"x": round(float(h["x"]), 4), "y": round(float(h["y"]), 4), "diameter": round(float(h["diameter"]), 4),
                          "top": round(float(h["top"]), 4), "bottom": round(float(h["bottom"]), 4),
                          "through": bool(h["bottom"] <= bottom_z + 1e-3), "depth": round(float(h["top"] - h["bottom"]), 4)})

    mill = {"number": 1, "type": "flat end mill", "diameter": tool_diameter, "flutes": flutes, **feeds(material, tool_diameter, flutes)}
    tools, ops = [mill], []
    levels = _levels(top_z, bottom_z, stepdown, floors)
    rough = []
    for z in _levels(top_z, bottom_z, stepdown, [f + leave for f in floors]):  # roughing stops `leave` above floors
        F = _clear_field(H, outline, grid, z - leave, r + leave + _slack(cell, r), box)
        if (F >= 0).any():
            rough += _link(_passes_zigzag(F, grid, z, stepover) + _passes_contour(F, grid, z, r, stock), _segment_ok(F, grid), safe_z)
    ops.append({"name": f"Rough (Z-level, leave {leave:g} mm)", "kind": "rough", "tool": 1, "moves": rough})
    if leave > 0:
        fin = []
        for z in levels:
            F = _clear_field(H, outline, grid, z, r + _slack(cell, r), box)
            passes = []
            if any(abs(z - f) < 1e-6 for f in floors):
                passes = _passes_zigzag(F, grid, z, stepover, restrict=_dilate(np.abs(H - z) < 1e-3, r + stepover, cell))
            fin += _link(passes + _passes_contour(F, grid, z, r, stock), _segment_ok(F, grid), safe_z)
        ops.append({"name": "Finish walls and floors", "kind": "finish", "tool": 1, "moves": fin})

    # stock-removal check on the raster
    in_stock = (grid.X >= stock[0]) & (grid.X <= stock[2]) & (grid.Y >= stock[1]) & (grid.Y <= stock[3])
    S = np.where(in_stock, top_z, -np.inf)
    for op in ops:
        _sweep(S, grid, op["moves"], r)
    for d in sorted({h["diameter"] for h in holes}):
        t = {"number": len(tools) + 1, "type": "drill", "diameter": d, "flutes": 2, **feeds(material, d, 2, drill=True)}
        tools.append(t)
        hs = [h for h in holes if h["diameter"] == d]
        cycles = []
        for h in hs:
            depth = h["bottom"] - (1.0 + 0.3 * d if h["through"] else 0.0)  # through: the drill point breaks out
            away = (grid.X - h["x"]) ** 2 + (grid.Y - h["y"]) ** 2
            # the drill comes down at rapid to R: above whatever the mill had to leave over the hole
            start = max(h["top"], float(S[away <= (d / 2 + cell) ** 2].max()))
            cycles.append({"x": h["x"], "y": h["y"], "r": round(start + 1.0, 4), "z": round(depth, 4),
                           "peck": round(d, 3) if (start - depth) > 3 * d else None})
            S[away <= (d / 2 - cell) ** 2] = np.minimum(S[away <= (d / 2 - cell) ** 2], depth)  # the faceted wall
        ops.append({"name": f"Drill Ø{d:g} ({len(hs)} hole{'s' if len(hs) > 1 else ''})", "kind": "drill",
                    "tool": t["number"], "cycles": cycles})

    total = TOOL_CHANGE_S / 60 * len(tools)
    for op in ops:
        length, tmin = _op_time(op, tools[op["tool"] - 1])
        op["length_mm"], op["time_min"] = round(length, 1), round(tmin, 3)
        total += tmin
    result = {"setup": setup.upper(), "material": material, "cell": cell, "tool_diameter": tool_diameter, "leave": leave,
            "stock": {"size": [round(float(stock[2] - stock[0]), 3), round(float(stock[3] - stock[1]), 3),
                               round(float(phi[2] - plo[2] + stock_top), 3)], "margin": stock_margin, "top": stock_top},
            "tools": tools, "holes": holes, "levels": [round(z, 4) for z in levels], "operations": ops,
            "cycle_time_min": round(float(total), 2),
            "_R": R, "_shift": shift, "safe_z": safe_z, "_raster": (grid, part_H, S), "_whole": whole_H, "_bottom": bottom_z,
            "_hidden": np.where(np.isfinite(part_H), np.maximum(part_H - bottom_z - thickness(V, T, grid), 0.0), 0.0)}
    _verify(result)
    return result


def _mm3(v: float) -> str:
    return f"{v:.0f}" if v >= 100 else f"{v:.3g}"


def _verify(result: dict) -> None:
    """Compare the simulated stock with the part: sets `verification` and the `warnings`, which say what is
    left and why. A strip up to two cells wide along a wall is the raster's own precision, not a warning."""
    from scipy.ndimage import binary_opening
    grid, part_H, S = result["_raster"]
    cell, bottom = grid.cell, result["_bottom"]
    in_stock, part = np.isfinite(S), np.isfinite(part_H)
    part &= in_stock
    H = np.where(part, part_H, bottom)
    left = np.where(in_stock, S, bottom) - H  # negative where a drill breaks out below the part
    gouge = float(-left[part].min()) if part.any() else 0.0
    H = np.maximum(H, np.where(in_stock, result["_whole"], bottom))  # (what is there, but at no cell centre)
    left = np.maximum(np.where(in_stock, S, bottom) - H, 0.0)
    result["verification"] = {
        "gouge_mm": round(max(gouge, 0.0), 4), "max_left_mm": round(float(left[part].max()), 4) if part.any() else 0.0,
        "material_left_mm3": round(float(left.sum() * cell * cell), 2),
        "area_over_0.1mm_pct": round(100.0 * float((left[part] > 0.1).sum()) / max(1, int(part.sum())), 2)}

    def amount(height):  # (volume, greatest height) of what is more than the raster's precision
        seen = binary_opening(height > max(0.1, cell), np.ones((3, 3), bool))
        return (float(height[seen].sum() * cell * cell), float(height[seen].max())) if seen.any() else (0.0, 0.0)

    # the level the milling should have reached over each cell: the lowest one that is not below the part
    lv = np.array(sorted([*result["levels"], 0.0]))  # (0: the top of the stock)
    target = lv[np.searchsorted(lv, np.minimum(H - 1e-3, 0.0))]
    target = np.maximum(target, H)
    mill = min((t for t in result["tools"] if t["type"] != "drill"), key=lambda t: t["diameter"])
    finished = any(op["kind"] == "finish3d" for op in result["operations"])
    warnings = []
    if result["verification"]["gouge_mm"] > 2 * cell:
        warnings.append("the stock-removal check found the tool inside the part")
    vol, high = amount(np.maximum(H + left - target, 0.0))
    if vol:
        warnings.append(f"{_mm3(vol)} mm3 is left (up to {high:.3g} mm high) where the {mill['diameter']:g} mm {mill['type']} does "
                        "not fit, such as inside corners, narrow gaps and small holes: use a smaller tool there")
    vol, high = amount(np.minimum(H + left, target) - H)
    if vol:
        warnings.append(f"{_mm3(vol)} mm3 is left on sloped or curved faces (up to {high:.3g} mm high)"
                        + (" after the 3D finish: a smaller stepover or tool there, or less stock to leave, takes it down"
                           if finished else ": cam_finish_3d or a smaller stepdown takes it down"))
    vol, _ = amount(result["_hidden"])
    if vol:
        warnings.append(f"{_mm3(vol)} mm3 lies under other material and cannot be reached from {result['setup']}: "
                        "it needs another setup")
    into = max((op.get("wall_error_mm", 0.0) for op in result["operations"]), default=0.0)
    if into:
        warnings.append(f"the 3D finish can cut up to {into:g} mm (two raster cells) into walls and other steep faces, which the "
                        "stock-removal check does not see: a smaller tolerance in cam_generate makes that smaller")
    result["warnings"] = warnings


def _sweep(S, grid, moves, r):
    """Lower the stock height map to every feed / plunge position of a flat end mill of radius r."""
    from scipy.ndimage import distance_transform_edt
    from scipy.spatial import cKDTree
    pts, prev = [], None
    for kind, p in moves:
        if kind != "rapid" and prev is not None:
            a, b = np.array(prev if kind == "feed" else p), np.array(p)
            k = max(2, int(math.dist(a[:2], b[:2]) / (grid.cell * 0.5)) + 1)
            pts.append(a + (b - a) * np.linspace(0, 1, k)[:, None])
        prev = p
    if not pts:
        return
    P = np.vstack(pts)
    for z in np.unique(np.round(P[:, 2], 6)):
        Q = P[np.abs(P[:, 2] - z) < 1e-6]
        i, j = grid.idx(Q[:, 0], Q[:, 1])
        mark = np.zeros(S.shape, bool)
        mark[i, j] = True
        D = distance_transform_edt(~mark) * grid.cell
        band = np.abs(D - r) <= 1.5 * grid.cell  # (the tool's own edge: from where the tool is, not from its cell)
        D[band] = cKDTree(Q[:, :2]).query(np.stack([grid.X[band], grid.Y[band]], 1))[0]
        reach = D <= r
        np.minimum(S, np.where(reach, z, np.inf), out=S)


def _op_time(op, tool):
    if op["kind"] == "drill":
        length = 0.0
        for c in op["cycles"]:
            depth = c["r"] - c["z"]
            length += depth * (1 + (depth / c["peck"] if c["peck"] else 0))  # each peck goes back to R
        rap = sum(math.dist((a["x"], a["y"]), (b["x"], b["y"])) for a, b in zip(op["cycles"], op["cycles"][1:]))
        return length, length / tool["feed"] + rap / RAPID
    feed_len, tmin, prev = 0.0, 0.0, None
    for kind, p in op["moves"]:
        if prev is not None:
            d = math.dist(prev, p)
            if kind == "rapid":
                tmin += d / RAPID
            else:
                feed_len += d
                tmin += d / (tool["plunge"] if kind == "plunge" else tool["feed"])
        prev = p
    return feed_len, tmin


def _f(v):
    s = f"{v:.4f}".rstrip("0").rstrip(".")
    return "0" if s in ("-0", "") else s


def gcode(result: dict, post: str = "fanuc", program: int = 1000, name: str = "PART") -> str:
    """G-code for the operations: fanuc / linuxcnc (canned drilling cycles, G43 length offsets) or grbl (no
    tool changer: M0 pauses; drilling written out as moves)."""
    if post not in POSTS:
        raise ValueError(f"post must be one of {', '.join(POSTS)}")
    grbl = post == "grbl"
    tools, safe = result["tools"], result["safe_z"]
    L = [] if grbl else ["%", f"O{program} ({name.upper()[:40]})"]
    L.append(f"(openswx CAM - {name} - setup {result['setup']} - material {result['material']})")
    L.append(f"(stock {' x '.join(_f(v) for v in result['stock']['size'])} mm - origin: stock top, front-left corner)")
    for t in tools:
        L.append(f"(T{t['number']} {t['type']} D{_f(t['diameter'])} - S{t['rpm']} F{_f(t['feed'])})")
    L.append("G21 G90 G94 G17" + ("" if grbl else " G40 G49 G80"))
    if post == "linuxcnc":
        L.append("G64 P0.01")
    current = None
    for op in result["operations"]:
        t = tools[op["tool"] - 1]
        L.append(f"({op['name']})")
        first = current != t["number"]
        if first:
            if current is not None:
                L += ["M5", "M9"]
            L.append(f"M0 (load T{t['number']} {t['type']} D{_f(t['diameter'])})" if grbl else f"T{t['number']} M6")
            L += [f"S{t['rpm']} M3", "M8"]
            current = t["number"]
        if op["kind"] == "drill":
            cyc = op["cycles"]
            L.append(f"G0 X{_f(cyc[0]['x'])} Y{_f(cyc[0]['y'])}")
            L.append(f"G43 Z{_f(safe)} H{t['number']}" if not grbl and first else f"G0 Z{_f(safe)}")
            if grbl:
                for c in cyc:
                    L += [f"G0 X{_f(c['x'])} Y{_f(c['y'])}", f"G0 Z{_f(c['r'])}"]
                    z = c["r"]
                    while z > c["z"] + 1e-9:
                        z = max(c["z"], z - (c["peck"] or 1e9))
                        L.append(f"G1 Z{_f(z)} F{_f(t['feed'])}")
                        if z > c["z"] + 1e-9:
                            L.append(f"G0 Z{_f(c['r'])}")
                    L.append(f"G0 Z{_f(safe)}")
            else:
                for k, c in enumerate(cyc):
                    xy = f"X{_f(c['x'])} Y{_f(c['y'])}"
                    if k == 0:
                        q = f" Q{_f(c['peck'])}" if c["peck"] else ""
                        L.append(f"G98 {'G83' if c['peck'] else 'G81'} {xy} Z{_f(c['z'])} R{_f(c['r'])}{q} F{_f(t['feed'])}")
                    else:
                        L.append(xy)
                L.append("G80")
            continue
        last, started, feed = {}, False, None
        for kind, p in op["moves"]:
            x, y, z = (_f(v) for v in p)
            if kind == "rapid" and not started:
                L.append(f"G0 X{x} Y{y}")
                L.append(f"G43 Z{z} H{t['number']}" if not grbl and first else f"G0 Z{z}")
                started = True
            else:
                words = [f"{a}{v}" for a, v in (("X", x), ("Y", y), ("Z", z)) if last.get(a) != v]
                if not words:
                    continue
                if kind == "rapid":
                    L.append("G0 " + " ".join(words))
                else:
                    f = t["plunge"] if kind == "plunge" else t["feed"]
                    L.append(f"G1 {' '.join(words)}" + (f" F{_f(f)}" if f != feed else ""))
                    feed = f
            last = {"X": x, "Y": y, "Z": z}
    L += ["M5", "M9", f"G0 Z{_f(safe)}"]
    L += ["M30"] if grbl else ["G28 G91 Z0", "G90", "M30", "%"]
    return "\n".join(L) + "\n"


def toolpath_display(result: dict) -> list[dict]:
    """Operations as polylines in part coordinates for the 3-D view: [{op, kind, feed: [[x,y,z,...]], rapid}]."""
    Rt, shift = result["_R"].T, result["_shift"]

    def back(p):
        return [round(float(v), 4) for v in Rt @ (np.asarray(p, float) - shift)]

    out = []
    for op in result["operations"]:
        feed, rapid = [], []
        if op["kind"] == "drill":
            for c in op["cycles"]:
                feed.append(back((c["x"], c["y"], c["r"])) + back((c["x"], c["y"], c["z"])))
        else:
            cur, prev = [], None
            for kind, p in op["moves"]:
                if kind == "rapid":
                    if len(cur) > 3:
                        feed.append(cur)
                    cur = []
                    if prev is not None:
                        rapid.append(back(prev) + back(p))
                else:
                    if not cur and prev is not None:
                        cur = back(prev)
                    cur = cur + back(p)
                prev = p
            if len(cur) > 3:
                feed.append(cur)
        out.append({"op": op["name"], "kind": op["kind"], "feed": feed, "rapid": rapid})
    return out


def tool_profile(kind: str, radius: float, corner_radius: float, d: np.ndarray) -> np.ndarray:
    """Height of the tool's cutting surface above its tip at radial distance d from the axis (d <= radius):
    flat 0; ball r - sqrt(r2 - d2); bull nose flat in the middle with a corner radius."""
    if kind == "flat":
        return np.zeros_like(d)
    if kind == "ball":
        return radius - np.sqrt(np.maximum(radius * radius - d * d, 0.0))
    c = corner_radius
    e = np.maximum(d - (radius - c), 0.0)
    return c - np.sqrt(np.maximum(c * c - e * e, 0.0))


def drop_cutter(H: np.ndarray, cell: float, kind: str, radius: float, corner_radius: float = 0.0) -> np.ndarray:
    """Tool-tip height that just touches the height map H at every cell: the highest of (surface under the
    tool - the tool's own profile there), over the tool's footprint. The tool can go no lower without cutting
    into the part, so a path on this surface does not gouge, except at a wall: there the surface jumps from one
    cell to the next, and a straight move between the two is inside the wall by up to two cells."""
    k = int(math.floor(radius / cell))
    out = np.full(H.shape, -np.inf)
    nx, ny = H.shape
    for di in range(-k, k + 1):
        for dj in range(-k, k + 1):
            d = cell * math.hypot(di, dj)
            if d > radius:
                continue
            p = float(tool_profile(kind, radius, corner_radius, np.array(d)))
            src = H[max(0, di):nx + min(0, di), max(0, dj):ny + min(0, dj)]
            dst = out[max(0, -di):nx + min(0, -di), max(0, -dj):ny + min(0, -dj)]
            np.maximum(dst, src - p, out=dst)
    return out


def _thin(points: list[tuple], tol: float) -> list[tuple]:
    """A polyline with the points dropped that lie within tol of the chord that replaces them (greedy: each
    chord is stretched as far as every point it skips allows)."""
    if len(points) < 3:
        return points
    P = np.asarray(points, float)
    out, a, i = [points[0]], 0, 2
    while i < len(P):
        seg = P[i] - P[a]
        L = float(np.linalg.norm(seg))
        mid = P[a + 1:i] - P[a]
        dev = (np.linalg.norm(np.cross(mid, seg), axis=1) / L).max() if L > 1e-12 else np.linalg.norm(mid, axis=1).max()
        if dev > tol:
            a = i - 1
            out.append(points[a])
        i += 1
    out.append(points[-1])
    return out


STEEP = 4  # a path that climbs more than this many cells over one crosses a wall (76 degrees and up)


def finish_3d(result: dict, tool_diameter: float = 6.0, tool: str = "ball", corner_radius: float | None = None,
              stepover: float | None = None, direction: str = "x", leave: float = 0.0, flutes: int = 2) -> dict:
    """Add a 3D parallel finishing operation to a generate() result: straight passes `stepover` apart, the
    tool riding on the drop-cutter surface of the part. Returns the operation (also appended to the result)."""
    if tool not in ("ball", "bull", "flat"):
        raise ValueError("tool must be ball, bull or flat")
    if direction not in ("x", "y"):
        raise ValueError("direction must be x or y")
    r = tool_diameter / 2
    if r <= 0:
        raise ValueError("the tool diameter must be positive")
    c = 0.0
    if tool == "bull":
        c = float(corner_radius if corner_radius is not None else r / 4)
        if not 0 < c < r:
            raise ValueError("a bull-nose corner radius must be between 0 and the tool radius")
    grid, _, stock = result["_raster"]
    part_H = result["_whole"]
    cell = grid.cell
    if r < 2 * cell:
        raise ValueError(f"the tool is too small for this raster ({cell:g} mm cells): regenerate with a finer tolerance")
    stepover = float(stepover or (0.15 * tool_diameter if tool == "ball" else 0.4 * tool_diameter))
    if not 0 < stepover < tool_diameter:
        raise ValueError("the stepover must be between 0 and the tool diameter")
    finite = np.isfinite(part_H)
    if not finite.any():
        raise ValueError("there is no part under the tool")
    floor = float(part_H[finite].min())
    H = np.where(finite, part_H, floor)  # beside the part the tool may go down to its lowest level
    Z = drop_cutter(H, cell, tool, r, c) + leave
    if direction == "y":
        Z, xs, ys = Z.T, grid.ys, grid.xs
    else:
        xs, ys = grid.xs, grid.ys
    # passes over the part's own extent (plus the tool radius, so edges are finished from outside)
    rows = np.nonzero(finite.any(axis=0) if direction == "x" else finite.any(axis=1))[0]
    cols = np.nonzero(finite.any(axis=1) if direction == "x" else finite.any(axis=0))[0]
    pad = int(math.ceil(r / cell))
    j0, j1 = max(0, rows.min() - pad), min(len(ys) - 1, rows.max() + pad)
    i0, i1 = max(0, cols.min() - pad), min(len(xs) - 1, cols.max() + pad)
    step = max(1, int(round(stepover / cell)))
    safe = result["safe_z"]
    moves, flip, tol = [], False, cell * 0.05
    tip = np.full(Z.shape, -np.inf)  # minus the height of the tool's tip where it passes, for the check
    for j in range(j0, j1 + 1, step):
        idx = range(i1, i0 - 1, -1) if flip else range(i0, i1 + 1)
        line = [(float(xs[i]), float(ys[j]), float(Z[i, j])) for i in idx]
        line = _thin(line, tol)
        run = np.array(line[::-1] if flip else line)
        tip[i0:i1 + 1, j] = -np.interp(xs[i0:i1 + 1], run[:, 0], run[:, 2])
        if direction == "y":
            line = [(p[1], p[0], p[2]) for p in line]
        moves.append(("rapid", (line[0][0], line[0][1], safe)))
        moves.append(("plunge", line[0]))
        moves += [("feed", p) for p in line[1:]]
        moves.append(("rapid", (line[-1][0], line[-1][1], safe)))
        flip = not flip
    number = len(result["tools"]) + 1
    t = {"number": number, "type": {"ball": "ball end mill", "bull": "bull nose end mill", "flat": "flat end mill"}[tool],
         "diameter": tool_diameter, "flutes": flutes, **feeds(result["material"], tool_diameter, flutes)}
    if tool == "bull":
        t["corner_radius"] = c
    result["tools"].append(t)
    actual = step * cell
    scallop = (r - math.sqrt(max(r * r - (actual / 2) ** 2, 0.0))) if tool == "ball" else \
              (c - math.sqrt(max(c * c - min(actual / 2, c) ** 2, 0.0))) if tool == "bull" else 0.0
    op = {"name": f"Finish 3D parallel ({t['type']} D{tool_diameter:g}, stepover {actual:.3g} mm)", "kind": "finish3d",
          "tool": number, "moves": moves, "stepover": round(actual, 4), "scallop_mm": round(scallop, 5), "leave": leave}
    passes = Z[i0:i1 + 1, j0:j1 + 1]
    if max((float(np.abs(np.diff(passes, axis=k)).max()) for k in (0, 1) if passes.shape[k] > 1), default=0.0) > STEEP * cell:
        op["wall_error_mm"] = round(2 * cell, 4)  # one cell in finding the wall, one in climbing it
    length, tmin = _op_time(op, t)
    op["length_mm"], op["time_min"] = round(length, 1), round(tmin, 3)
    result["operations"].append(op)
    np.minimum(stock, -drop_cutter(tip.T if direction == "y" else tip, cell, tool, r, c), out=stock)
    _verify(result)
    result["cycle_time_min"] = round(float(result["cycle_time_min"] + tmin + TOOL_CHANGE_S / 60), 2)
    return op
