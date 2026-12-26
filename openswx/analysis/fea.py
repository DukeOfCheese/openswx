"""Linear static stress analysis (Simulation > Static) on a voxel hexahedral mesh.

The solid is voxelised on a uniform grid (columns ray-cast through the B-rep), meshed with 8-node
hexahedra enhanced with Wilson-Taylor incompatible modes (no shear locking in bending), assembled with
scipy.sparse and solved directly. On a uniform grid every element has the same 24x24 stiffness, so the
assembly is fully vectorised. Boundary faces are stair-stepped at the voxel size: results converge as
the element size shrinks (report element_size with any number you rely on).
"""

from __future__ import annotations

import math

import numpy as np
from scipy.sparse import coo_matrix

_CORNERS = np.array([(-1, -1, -1), (1, -1, -1), (1, 1, -1), (-1, 1, -1),
                     (-1, -1, 1), (1, -1, 1), (1, 1, 1), (-1, 1, 1)], float)


def _D(E: float, nu: float) -> np.ndarray:
    lam = E * nu / ((1 + nu) * (1 - 2 * nu))
    mu = E / (2 * (1 + nu))
    D = np.zeros((6, 6))
    D[:3, :3] = lam
    D[np.arange(3), np.arange(3)] += 2 * mu
    D[3, 3] = D[4, 4] = D[5, 5] = mu
    return D


def _B_from_grads(dN: np.ndarray) -> np.ndarray:
    """dN: (n, 3) shape-function gradients -> strain-displacement matrix (6, 3n), Voigt xx yy zz xy yz zx."""
    n = dN.shape[0]
    B = np.zeros((6, 3 * n))
    for a in range(n):
        dx, dy, dz = dN[a]
        c = 3 * a
        B[0, c], B[1, c + 1], B[2, c + 2] = dx, dy, dz
        B[3, c], B[3, c + 1] = dy, dx
        B[4, c + 1], B[4, c + 2] = dz, dy
        B[5, c], B[5, c + 2] = dz, dx
    return B


def _grads(xi, eta, zeta, h):
    """Hex8 gradients (8, 3) and incompatible-mode gradients (3, 3) at a natural point, box element size h."""
    s = 2.0 / np.asarray(h, float)  # d(natural)/d(physical)
    dN = np.empty((8, 3))
    for a, (xa, ya, za) in enumerate(_CORNERS):
        dN[a] = [xa * (1 + eta * ya) * (1 + zeta * za) / 8 * s[0],
                 ya * (1 + xi * xa) * (1 + zeta * za) / 8 * s[1],
                 za * (1 + xi * xa) * (1 + eta * ya) / 8 * s[2]]
    dP = np.diag([-2 * xi * s[0], -2 * eta * s[1], -2 * zeta * s[2]])  # P_k = 1 - xi_k^2
    return dN, dP


def element_stiffness(h, E: float, nu: float) -> np.ndarray:
    """24x24 stiffness of a box hex with incompatible modes (statically condensed)."""
    D = _D(E, nu)
    g = 1 / math.sqrt(3)
    vol = np.prod(h) / 8  # det J
    Kcc, Kci, Kii = np.zeros((24, 24)), np.zeros((24, 9)), np.zeros((9, 9))
    for xi in (-g, g):
        for eta in (-g, g):
            for zeta in (-g, g):
                dN, dP = _grads(xi, eta, zeta, h)
                B, G = _B_from_grads(dN), _B_from_grads(dP)
                Kcc += B.T @ D @ B * vol
                Kci += B.T @ D @ G * vol
                Kii += G.T @ D @ G * vol
    return Kcc - Kci @ np.linalg.solve(Kii, Kci.T)


def voxelize(body, h: float, sub: int = 4):
    """Voxel grid over the part for the finite-cell method. Each column is ray-cast sub x sub times through
    the B-rep. Returns (inside fraction (nx, ny, nz), inside flags at sub^3 midpoints per cell
    (nx, ny, nz, sub^3) ordered x-major, grid origin, n)."""
    from nanocct.gp import gp_Dir, gp_Lin, gp_Pnt
    from nanocct.IntCurvesFace import IntCurvesFace_ShapeIntersector
    bb = body.bounding_box()
    lo = np.array([bb.min.X, bb.min.Y, bb.min.Z]) - 1e-6
    size = np.array([bb.max.X, bb.max.Y, bb.max.Z]) + 1e-6 - lo
    n = np.maximum(1, np.ceil(size / h - 1e-3).astype(int))  # 1e-3 cell slack: exact multiples stay exact
    origin = lo + (size - n * h) / 2  # centre the grid on the part
    inter = IntCurvesFace_ShapeIntersector()
    inter.Load(body.wrapped, 1e-7)
    offs = (np.arange(sub) + 0.5) / sub
    zs = origin[2] + (np.arange(n[2])[:, None] + offs[None, :]) * h  # (nz, sub) sample heights
    flags = np.zeros((*n, sub, sub, sub), bool)
    for i in range(n[0]):
        for j in range(n[1]):
            for a_, oa in enumerate(offs):
                for b_, ob in enumerate(offs):
                    x = origin[0] + (i + oa) * h + 1.3e-7
                    y = origin[1] + (j + ob) * h + 1.7e-7
                    inter.Perform(gp_Lin(gp_Pnt(x, y, origin[2] - 1), gp_Dir(0, 0, 1)), -1e9, 1e9)
                    if not inter.IsDone() or inter.NbPnt() < 2:
                        continue
                    w = sorted(inter.WParameter(k) + origin[2] - 1 for k in range(1, inter.NbPnt() + 1))
                    inside = np.zeros_like(zs, bool)
                    for a, b in zip(w[0::2], w[1::2]):
                        inside |= (zs > a) & (zs < b)
                    flags[i, j, :, a_, b_, :] = inside
    flags = flags.reshape(*n, sub ** 3)
    return flags.mean(axis=3), flags, origin, n


def _cell_point_matrices(h, E, nu, sub):
    """Per midpoint (x-major, sub^3): B'DB (24x24), B'DG (24x9), G'DG (9x9) times the point weight."""
    D = _D(E, nu)
    w = np.prod(h) / sub ** 3
    xi = -1 + (2 * np.arange(sub) + 1) / sub
    cc, ci, ii = [], [], []
    for a in xi:
        for b in xi:
            for c in xi:
                dN, dP = _grads(a, b, c, h)
                B, G = _B_from_grads(dN), _B_from_grads(dP)
                cc.append(B.T @ D @ B * w)
                ci.append(B.T @ D @ G * w)
                ii.append(G.T @ D @ G * w)
    return np.array(cc), np.array(ci), np.array(ii)


def _region_of(solid, regions):
    """The regions with all but this solid's own left out (as None, so that the others keep their numbers): a body
    meshed by itself takes no factor from the body it touches."""
    c = solid.center()
    for k, reg in enumerate(regions or []):
        if (reg[0].center() - c).length < 1e-6 and abs(reg[0].volume - solid.volume) <= 1e-9 * solid.volume:
            return [reg if q == k else None for q in range(len(regions))]
    return regions


def strength(material: dict, vm: np.ndarray, region: np.ndarray, yields: list | None) -> dict:
    """The factor of safety from the von Mises stress of each element. yields: [(name, yield strength or None)]
    per region of a study with several materials; then it is the lowest ratio of a region's own yield strength to
    the highest stress in it, `yield_strength` is that region's, and `governing` says which one it is."""
    if not yields:
        ys, top = material.get("yield_strength") or material.get("tensile_strength") or 0.0, float(vm.max())
        return {"factor_of_safety": float(ys / top) if ys and top > 0 else None, "yield_strength": ys}
    rows = []
    for k, (name, ys) in enumerate(yields):
        mine = vm[region == k]
        top = float(mine.max()) if len(mine) else 0.0
        if ys and top > 0:
            rows.append((ys / top, name, ys, top))
    out = {"factor_of_safety": None, "yield_strength": min((ys for _, ys in yields if ys), default=0.0)}
    if rows:
        fos, name, ys, top = min(rows)
        out = {"factor_of_safety": float(fos), "yield_strength": ys,
               "governing": {"component": name, "yield_strength": ys, "max_von_mises": top}}
    unknown = sorted({name for name, ys in yields if not ys})
    return {**out, **({"components_without_yield": unknown} if unknown else {})}


def material_stresses(vm: np.ndarray, region: np.ndarray, yields: list | None) -> list:
    """[(name, elements of that region, von Mises stress in each)] for a study with several materials."""
    return [(name, np.nonzero(region == k)[0], vm[region == k]) for k, (name, _ys) in enumerate(yields or [])]


def connector_axis(con: dict) -> np.ndarray:
    """The unit axis of a spring or bolt connector: x when none was given."""
    ax = np.asarray(con.get("axis") if con.get("axis") is not None else [1.0, 0.0, 0.0], float)
    return ax / np.linalg.norm(ax)


def connector_rows(con: dict, coords: np.ndarray, a: np.ndarray, share: np.ndarray, b: np.ndarray, weight: np.ndarray) -> dict:
    """A spring or bolt connector as springs that each stretch one way, on either mesh. Node a[i] has that share of the
    stiffness (kn along the axis, kt across it) and is tied to the point of the other face at nodes b[i] with those weights.
    Only the ways with a stiffness are in it. Returns C, how fast each spring stretches with the nodes' displacements
    (springs, 3 nodes), and its stiffness k: C' k C is what the solver adds; and for the statics (Study.joints) the
    point halfway along each, how far apart its ends are, the way it pulls and a node of the body at either end."""
    from scipy.sparse import csr_matrix
    ax = connector_axis(con)
    e1 = np.cross(ax, np.eye(3)[int(np.argmin(np.abs(ax)))])
    e1 /= np.linalg.norm(e1)
    ways = [(w, k) for w, k in ((ax, con["kn"]), (e1, con["kt"]), (np.cross(ax, e1), con["kt"])) if k > 0]
    m, nodes, coef = len(a), np.column_stack([a, b]), np.column_stack([-np.ones(len(a)), weight])
    rows, cols, vals = [], [], []
    for s, (way, _k) in enumerate(ways):
        for d in range(3):
            rows.append(np.repeat(s * m + np.arange(m), nodes.shape[1]))
            cols.append(3 * nodes.ravel() + d)
            vals.append(coef.ravel() * way[d])
    empty = [np.zeros(0)]
    C = csr_matrix((np.concatenate(vals or empty), (np.concatenate(rows or empty), np.concatenate(cols or empty))),
                   shape=(len(ways) * m, 3 * len(coords)))
    far = np.einsum("ip,ipd->id", weight, coords[b])
    return {"C": C, "k": np.concatenate([k * share for _w, k in ways] or empty), "at": np.tile(0.5 * (coords[a] + far), (len(ways), 1)),
            "apart": np.tile(far - coords[a], (len(ways), 1)),
            "way": np.repeat([w for w, _k in ways], m, axis=0).reshape(-1, 3), "a": np.tile(a, len(ways)), "b": np.tile(b[:, 0], len(ways))}


def connector_stiffness(springs: list, nn: int):
    """The stiffness matrix of all connectors together, from their connector_rows()."""
    from scipy.sparse import csr_matrix, diags
    return sum((s["C"].T @ diags(s["k"]) @ s["C"] for s in springs), csr_matrix((3 * nn, 3 * nn))).tocsr()


def settled(free: np.ndarray, loose: np.ndarray) -> np.ndarray:
    """The unknowns to solve for when the model has loose motions (statics.Study.loose): without friction a block pressed on
    a plate may as well lie anywhere on it, the matrix is singular, and what came out sideways was round-off. As many
    unknowns are left out (held at zero) as there are motions, the ones that pin them best. The loads balance and push
    nothing those ways, so this holds no load; at_rest() then takes the motion out of the answer."""
    if not loose.shape[1]:
        return free
    from scipy.linalg import qr
    _, order = qr(loose[free].T, mode="r", pivoting=True)
    return np.delete(free, order[:loose.shape[1]])


def at_rest(U: np.ndarray, loose: np.ndarray, fixed_dofs) -> np.ndarray:
    """The displacements with the least movement among those that differ by a loose motion: the bodies stay put."""
    if not loose.shape[1]:
        return U
    U = U - loose @ np.linalg.lstsq(loose, U, rcond=None)[0]
    U[fixed_dofs] = 0.0
    return U


def pieces(conn: np.ndarray, nn: int) -> np.ndarray:
    """The piece each node is of, in a mesh whose bodies share their nodes where they touch: 0, 1, ..."""
    from scipy.sparse.csgraph import connected_components
    rows = np.repeat(conn[:, 0], conn.shape[1])
    return connected_components(coo_matrix((np.ones(conn.size), (rows, conn.ravel())), shape=(nn, nn)), directed=False)[1]


def body_of(face, solids: list) -> int:
    """Which of the solids the face belongs to. Where two bodies touch, a face of each lies in the same place and only
    their outward normals differ. The face may be another copy of the solid's own (an assembly places its parts anew
    each time it is asked), so the places are compared when none is the same object."""
    from openswx.core.geom import face_normal
    for q, sol in enumerate(solids):
        if any(face.is_same(f) for f in sol.faces()):
            return q
    c, area = face.center(), face.area
    n = face_normal(face, c)
    near = 1e-6 * max(1.0, face.bounding_box().diagonal)
    for q, sol in enumerate(solids):
        for f in sol.faces():
            at = f.center()
            if (at - c).length < near and abs(f.area - area) <= 1e-6 * area and face_normal(f, at).dot(n) > 0.999:
                return q
    return min(range(len(solids)), key=lambda q: solids[q].distance_to(c))


ONE_WAY = 15.0  # degrees a contact face may turn from the contact's axis, and the two faces from each other where they
# touch: the push along the axis is then within 1 - cos 15 = 3.4% of the one along the other face's normal


def turned(face, ax: np.ndarray) -> float:
    """The most a face's normal is off the line of ax anywhere on it, in degrees."""
    if face.geom_type.name == "PLANE":
        normals = [face.normal_at(face.center())]
    else:  # a grid over the face's parameters, without the points that are trimmed away
        at = [(u, v) for u in np.linspace(0.001, 0.999, 9) for v in np.linspace(0.001, 0.999, 9)]
        near = 1e-5 * max(1.0, face.bounding_box().diagonal)
        on = [(u, v) for u, v in at if face.distance_to(face.position_at(u, v)) < near]
        normals = [face.normal_at(u, v) for u, v in on or at]
    return max(math.degrees(math.acos(min(1.0, abs(np.array([*n]) @ ax)))) for n in normals)


def check_one_way(contacts: list) -> None:
    """Refuse a contact that pushes in more than one direction. It is solved along one axis, and where two faces touch
    they have one normal between them, so it is right when either face keeps to the axis: a ball or a roller on a flat
    plate is, however round. When both turn away, as a pin and its hole do, the push would go the wrong way."""
    for k, con in enumerate(contacts, 1):
        ax = np.asarray(con["axis"], float)
        ax = ax / np.linalg.norm(ax)
        if all(turned(con[f], ax) > ONE_WAY for f in "ab"):
            raise ValueError(f"{con.get('name') or f'contact {k}'} is between faces that wrap round, such as a pin in a hole, and "
                             "contact here pushes along one direction only: join a pin to its hole with a bolt connector "
                             "(simulation_add_bolt) on the two round faces, which holds both ways, or put the contact on flat faces")


def contact_axis(con: dict) -> np.ndarray:
    """The way a contact pushes, from its first face to its second: the same line whichever is picked first. A flat face
    gives it, the larger one if both are; between two curved faces it is halfway between their normals."""
    from openswx.core.geom import face_normal
    a, b = con["a"], con["b"]
    na, nb = (np.array([*face_normal(f, f.center())]) for f in (a, b))
    flat_a, flat_b = (f.geom_type.name == "PLANE" for f in (a, b))
    if flat_a and (not flat_b or a.area >= b.area * (1 - 1e-9)):
        return na
    if flat_b:
        return -nb
    if na @ nb < -0.5:
        return (na - nb) / np.linalg.norm(na - nb)
    ax = np.asarray(con["axis"], float)
    return ax / np.linalg.norm(ax)


def crossings(face, ax: np.ndarray, points: np.ndarray) -> list:
    """Where the line along ax through each point goes through the face: [(distance along ax, outward normal)] of each,
    empty where the face does not lie over the point."""
    from nanocct.BRepAdaptor import BRepAdaptor_Surface
    from nanocct.gp import gp_Dir, gp_Lin, gp_Pnt, gp_Vec
    from nanocct.IntCurvesFace import IntCurvesFace_ShapeIntersector
    from nanocct.TopAbs import TopAbs_REVERSED
    inter = IntCurvesFace_ShapeIntersector()
    inter.Load(face.wrapped, 1e-5)
    surf = BRepAdaptor_Surface(face.wrapped)
    side = -1.0 if face.wrapped.Orientation() == TopAbs_REVERSED else 1.0
    mid = 0.5 * (surf.FirstUParameter() + surf.LastUParameter()), 0.5 * (surf.FirstVParameter() + surf.LastVParameter())

    def normal(u, v):
        for step in (0.0, 1e-5):  # (at the pole of a sphere one of the directions has no length: look beside it)
            p, du, dv = gp_Pnt(), gp_Vec(), gp_Vec()
            surf.D1(u + step * (mid[0] - u), v + step * (mid[1] - v), p, du, dv)
            n = np.cross([du.X(), du.Y(), du.Z()], [dv.X(), dv.Y(), dv.Z()])
            if np.linalg.norm(n) > 1e-9 * max(1e-9, du.Magnitude() + dv.Magnitude()) ** 2:
                break
        return side * n / (np.linalg.norm(n) or 1.0)
    way, out = gp_Dir(*map(float, ax)), []
    for p in points:
        inter.Perform(gp_Lin(gp_Pnt(*map(float, p)), way), -1e9, 1e9)
        out.append([(inter.WParameter(i), normal(inter.UParameter(i), inter.VParameter(i)))
                    for i in range(1, inter.NbPnt() + 1)] if inter.IsDone() else [])
    return out


def _lowest(f, lo: float, mid: float, hi: float) -> float:
    """Where f, lower at mid than at lo and hi, is lowest: by parabolas through three points."""
    x = [lo, mid, hi]
    y = [f(c) for c in x]
    for _ in range(4):
        d1, d2 = (x[1] - x[0]) * (y[1] - y[2]), (x[1] - x[2]) * (y[1] - y[0])
        if not np.isfinite(d1 - d2) or abs(d1 - d2) < 1e-15:
            break
        new = x[1] - 0.5 * ((x[1] - x[0]) * d1 - (x[1] - x[2]) * d2) / (d1 - d2)
        val = f(new) if x[0] < new < x[2] else math.inf
        if not val < y[1]:
            break
        side = 0.1 * max(abs(new - x[1]), 1e-3 * (x[2] - x[0]))
        x = [max(x[0], new - side), new, min(x[2], new + side)]
        y = [f(x[0]), val, f(x[2])]
    return x[1]


def clip(poly: np.ndarray, a: np.ndarray, b: np.ndarray) -> np.ndarray:
    """What is left of each convex polygon (P, corners, 2) on the left of its line a to b. A corner may be there more than once,
    so that all have as many."""
    after, along = np.roll(poly, -1, axis=1), (b - a)[:, None]
    d, d1 = (along[..., 0] * (q[..., 1] - a[:, None, 1]) - along[..., 1] * (q[..., 0] - a[:, None, 0]) for q in (poly, after))
    cross = d * d1 < 0
    at = poly + np.where(cross, d / np.where(cross, d - d1, 1.0), 0.0)[..., None] * (after - poly)
    keep = np.stack([d >= 0, cross], 2).reshape(len(poly), -1)
    most = max(1, int(keep.sum(axis=1).max(initial=1)))
    order = np.argsort(~keep, axis=1, kind="stable")[:, :most]
    order = np.where(np.arange(most) < keep.sum(axis=1)[:, None], order, order[:, :1])  # (filled up with its first corner)
    return np.take_along_axis(np.stack([poly, at], 2).reshape(len(poly), -1, 2), order[..., None], axis=1)


def fans(poly: np.ndarray, middle: np.ndarray) -> np.ndarray:
    """The areas of the triangles between the middle of each polygon (P, corners, 2) and its sides."""
    v = poly - middle[:, None]
    w = np.roll(v, -1, axis=1)
    return 0.5 * (v[..., 0] * w[..., 1] - v[..., 1] * w[..., 0])


def overlaps(A: np.ndarray, B: np.ndarray) -> tuple:
    """Where the convex polygons A (n, corners, 2) and B lie over each other: (polygons, which of A, which of B)."""
    A, B = (np.where((fans(T, T[:, 0]).sum(axis=1) < 0)[:, None, None], T[:, ::-1], T) for T in (A, B))
    (alo, ahi), (blo, bhi) = ((T.min(axis=1), T.max(axis=1)) for T in (A, B))
    pairs = [np.zeros((0, 2), int)]
    for k in range(0, len(A), 500):
        i, j = np.nonzero(((alo[k:k + 500, None] < bhi) & (ahi[k:k + 500, None] > blo)).all(axis=2))
        pairs.append(np.column_stack([i + k, j]))
    i, j = np.concatenate(pairs).T
    poly = A[i]
    for c in range(B.shape[1]):
        poly = clip(poly, B[j, c], B[j, (c + 1) % B.shape[1]])
    area, whole = fans(poly, poly[:, 0]).sum(axis=1), np.minimum(fans(A, A[:, 0]).sum(axis=1)[i], fans(B, B[:, 0]).sum(axis=1)[j])
    on = area > 1e-9 * whole
    return poly[on], i[on], j[on]


def middles(poly: np.ndarray) -> np.ndarray:
    """The centre of area of polygons (P, corners, 2)."""
    part = fans(poly, poly[:, 0])[..., None]
    return (part * (poly[:, :1] + poly + np.roll(poly, -1, axis=1))).sum(axis=1) / (3 * part.sum(axis=1))


def outline_triangles(face) -> tuple:
    """A face as triangles (n, 3, 3), for a mesh that does not have the face in it."""
    from nanocct.BRepBuilderAPI import BRepBuilderAPI_Copy
    from build123d import Face
    size = face.bounding_box().diagonal  # (of a copy: the triangles it is shown with may be coarser)
    points, tri = Face(BRepBuilderAPI_Copy(face.wrapped, True, False).Shape()).tessellate(1e-4 * size, 0.1)
    return np.array([[*p] for p in points])[np.array(tri)], None


def spread_over(face, h: float) -> tuple[np.ndarray, np.ndarray]:
    """Points over a face, at most h apart, and the part of its area each stands for: (points, weights). Their middle is the
    face's own: whether a part tips over depends on where its load is."""
    from build123d import CenterOf
    T, _ = outline_triangles(face)
    while True:  # halve the triangles across their longest side until none is longer than h
        side = np.linalg.norm(np.roll(T, -1, axis=1) - T, axis=2)
        k, row = np.argmax(side, axis=1), np.arange(len(T))
        long = side[row, k] > h
        if not long.any():
            break
        a, b, c = (T[row, (k + n) % 3][long] for n in range(3))
        T = np.concatenate([T[~long], np.stack([a, 0.5 * (a + b), c], 1), np.stack([0.5 * (a + b), b, c], 1)])
    at, w = T.mean(axis=1), np.linalg.norm(np.cross(T[:, 1] - T[:, 0], T[:, 2] - T[:, 0]), axis=1)
    w = w / w.sum()
    off = at - w @ at
    miss = np.array([*face.center(CenterOf.MASS)]) - w @ at  # (of a curved face, whose triangles are flat)
    return at, w * (1 + off @ (np.linalg.pinv(off.T @ (w[:, None] * off), rcond=1e-9) @ miss))


def contact_points(con: dict, h: float, triangles=outline_triangles) -> dict:
    """The places where the two faces of a contact lie over each other, seen along its axis, as close together as the mesh is
    there: the corners and middles of the pieces that the faces' mesh triangles cut out of each other (their outline decides
    when a part tips over the edge) and, on a curved face, the crests, where it touches first. Nothing is taken beyond the edge
    of either face, and the places do not depend on which face comes first. triangles(face) -> (corners (n, 3, 3), the size of
    the elements they are of, or None to cut the face up half an element apart). Returns ax, the points on each face (a, b), the
    gap between them (negative where they overlap), the angle in degrees between the faces there, the outward normals of both
    (na, nb), and the area each stands for over the size of the elements there (stiff)."""
    from build123d import Plane
    from scipy.spatial import cKDTree
    from openswx.analysis.statics import outline
    ax = contact_axis(con)
    line = ax if tuple(np.round(ax, 9)) > (0, 0, 0) else -ax  # (one frame for either order)
    faces = (con["a"], con["b"]) if ax is line else (con["b"], con["a"])  # (in one order too, to the last digit)
    ways = []
    for f in faces:  # along the longest straight edge across the axis
        for e in f.edges():
            if e.geom_type.name == "LINE":
                t = np.array([*e.tangent_at(0)])
                if abs(t @ ax) < 1e-6:
                    ways.append((round(e.length, 6), *np.round(t if tuple(np.round(t, 9)) > (0, 0, 0) else -t, 9)))
    e1 = np.array(max(ways)[1:]) if ways else np.cross(line, np.eye(3)[int(np.argmin(np.abs(np.round(line, 9))))])
    e1 = e1 - line * (line @ e1)
    e1 /= np.linalg.norm(e1)
    frame = np.stack([e1, np.cross(line, e1), line])
    flat = Plane(origin=(0, 0, 0), x_dir=tuple(frame[0]), z_dir=tuple(frame[2]))
    boxes = [flat.to_local_coords(f).bounding_box() for f in faces]
    lo = np.max([[b.min.X, b.min.Y] for b in boxes], axis=0)
    hi = np.min([[b.max.X, b.max.Y] for b in boxes], axis=0)
    none = {"ax": ax, "a": np.zeros((0, 3)), "b": np.zeros((0, 3)), "gap": np.zeros(0), "angle": np.zeros(0), "stiff": np.zeros(0)}
    if (hi - lo < 1e-6).any():
        return none
    size = hi - lo
    flats = [(np.array([*f.center()]), np.array([*f.normal_at(f.center())])) if f.geom_type.name == "PLANE" else None for f in faces]

    def meet(uv, known=True) -> list:
        """(place, height on the first face, on the second, gap, angle, normal of the first, of the second) at each place where
        the faces look at each other, else None. known: the places are on both faces, so a flat one does not have to be asked."""
        uv = np.asarray(uv, float).reshape(-1, 2)
        at, both, out = uv @ frame[:2], [], []
        for f, p in zip(faces, flats):
            both.append([[(t, p[1])] for t in ((p[0] - at) @ p[1]) / (line @ p[1])] if p and known else crossings(f, line, at))
        for p, ha, hb in zip(uv, *both):
            pairs = [(tb - ta, ta, tb, na, nb) for ta, na in ha for tb, nb in hb if na @ line > 1e-3 and nb @ line < -1e-3]
            if pairs:
                g, ta, tb, na, nb = min(pairs, key=lambda c: abs(c[0]))
                out.append((p, ta, tb, g, math.degrees(math.acos(max(-1.0, min(1.0, -(na @ nb))))), na, nb))
            else:
                out.append(None)
        return out

    seen = []
    for f in faces:
        T, element = triangles(f)
        P, z = T @ frame[:2].T, T @ line
        wide = np.abs(fans(P, P[:, 0]).sum(axis=1)) > 1e-6 * np.linalg.norm(np.cross(T[:, 1] - T[:, 0], T[:, 2] - T[:, 0]), axis=1)
        P, z = P[wide], z[wide]  # (not those seen edge on)
        slope = np.einsum("nij,nj->ni", np.linalg.inv(P[:, 1:] - P[:, :1]), z[:, 1:] - z[:, :1])
        if element is None:
            n = np.ceil(size / (h / math.sqrt(2)) - 1e-6).astype(int)
            while np.prod(n) > 3000:
                n = np.maximum(1, n * 0.8).astype(int)
            u, v = (np.linspace(lo[c], hi[c], n[c] + 1) for c in (0, 1))
            cells = np.array([[(a, c), (b, c), (b, d), (a, d)] for a, b in zip(u, u[1:]) for c, d in zip(v, v[1:])])
            pieces, i, patch = overlaps(P, cells)
            element = np.full(len(pieces), h)
        else:
            pieces, i, element, patch = P, np.arange(len(P)), element[wide], None
        seen.append((pieces, element, patch, lambda p, k, P=P, z=z, slope=slope, i=i: z[i[k], 0] + (slope[i[k]] * (p - P[i[k], 0])).sum(axis=1)))
    poly, i, j = overlaps(seen[0][0], seen[1][0])
    middle, local = middles(poly), np.minimum(seen[0][1][i], seen[1][1][j])
    # (of a face that folds over itself, or goes all the way round, only what looks at the other face)
    za, zb = seen[0][3](middle, i), seen[1][3](middle, j)
    on = np.array([c is not None and max(abs(c[1] - a), abs(c[2] - b)) < 0.5 * e for c, a, b, e in zip(meet(middle), za, zb, local)], bool)
    if not on.any():
        return none
    poly, middle, local, patch = poly[on], middle[on], local[on], (np.arange(len(poly)) if seen[0][2] is None else seen[0][2][i])[on]
    patch = np.unique(patch, return_inverse=True)[1]  # (all pieces in a cell are one patch: a face's own triangles are long and thin)
    corners = []
    for k in np.split(np.argsort(patch, kind="stable"), np.cumsum(np.bincount(patch))[:-1]):
        c = poly[k].reshape(-1, 2)
        c = c[(c != np.roll(c, 1, axis=0)).any(axis=1)]
        corners.append(c if len(k) == 1 else c[outline(c)])
    part = fans(poly, middle).sum(axis=1)
    area = np.bincount(patch, part)
    local = np.bincount(patch, part * local) / area
    middle = np.column_stack([np.bincount(patch, part * middle[:, c]) / area for c in (0, 1)])
    # a sixth on the corners and the rest where an even pressure keeps its middle; on a triangle one that varies evenly does too
    many = np.array([len(c) for c in corners])
    of, corner = np.repeat(np.arange(len(many)), many), np.concatenate(corners)
    mean = np.column_stack([np.bincount(of, corner[:, c]) / many for c in (0, 1)])
    at = np.concatenate([(middle - mean / 6) * 6 / 5, corner])
    share = np.concatenate([area * 5 / 6 / local, (area / local / 6 / many)[of]])
    inward = np.concatenate([middle, middle[of]])
    _, one, same = np.unique(np.round(at / (1e-6 * h)), axis=0, return_index=True, return_inverse=True)
    share, inward = np.bincount(same.ravel(), share), inward[one]
    got = meet(at[one])
    missed = [k for k, c in enumerate(got) if c is None]  # (a corner of the mesh may be a hair beyond the edge of the face)
    for k, c in zip(missed, meet(at[one][missed] + 1e-3 * (inward[missed] - at[one][missed]))):
        got[k] = c
    stiff = share[[c is not None for c in got]]
    got = [c for c in got if c]
    if not all(flats):
        inset = np.minimum(1e-5, size / 4)

        def along(c, step):
            n = max(4, math.ceil(size[c] / step - 1e-6))
            return np.linspace(lo[c] + inset[c], hi[c] - inset[c], min(n, 77) + 1)
        gap = lambda p: next((c[3] for c in meet([p], known=False) if c), math.nan)  # noqa: E731
        crests, step = [], h / 2
        for c in (0, 1):  # in rows half an element apart, each looked at closely enough to see a narrow ring
            rows, fine = along(1 - c, h / 2), along(c, min(h / 2, size.max() / 40))
            place = lambda t, r, c=c: (t, r) if c == 0 else (r, t)  # noqa: E731
            high = np.array([q[3] if q else np.nan for q in meet([place(t, r) for r in rows for t in fine], known=False)]).reshape(len(rows), -1)
            for r, g in zip(rows, high):
                for k in range(1, len(fine) - 1):
                    if g[k] <= g[k - 1] and g[k] <= g[k + 1] and g[k] < max(g[k - 1], g[k + 1]) - 1e-9:
                        crests.append(place(_lowest(lambda t, r=r, place=place: gap(place(t, r)), fine[k - 1], fine[k], fine[k + 1]), r))
        found = [c for c in meet(crests, known=False) if c]
        if found:  # and the lowest of all: down each way in turn from the lowest crest
            u, v = min(found, key=lambda c: c[3])[0]
            for _ in range(4):
                u = _lowest(lambda c: gap((c, v)), u - step / 2, u, u + step / 2)
                v = _lowest(lambda c: gap((u, c)), v - step / 2, v, v + step / 2)
            found += [c for c in meet([(u, v)], known=False) if c]
            crests = np.array([c[0] for c in found])  # (each for the places up to a quarter of an element beside it)
            beside = [len(c) for c in cKDTree(crests).query_ball_point(crests, h / 4)]
            far = cKDTree(crests).query([c[0] for c in got])[0] > h / 4
            got, stiff = [c for c, f in zip(got, far) if f] + found, np.concatenate([stiff[far], h / 4 / np.array(beside)])
    base = np.array([c[0] for c in got]) @ frame[:2]
    ta, tb, g, angle, na, nb = (np.array([c[k] for c in got]) for k in range(1, 7))
    a, b = (base + ta[:, None] * line, na), (base + tb[:, None] * line, nb)
    (a, na), (b, nb) = (a, b) if ax is line else (b, a)
    return {"ax": ax, "a": a, "b": b, "gap": g, "angle": angle, "na": na, "nb": nb, "stiff": stiff}


def look_away(points: dict, con: dict, solids: list) -> bool:
    """Whether the faces of a contact are the far sides of the two bodies, such as the underside of the lower block and
    the top of the upper one. Their normals point at each other's place then as they do where bodies overlap a little,
    but just behind one face there is only its own body, and not the other as in an overlap."""
    from nanocct.BRepClass3d import BRepClass3d_SolidClassifier
    from nanocct.gp import gp_Pnt
    from nanocct.TopAbs import TopAbs_IN, TopAbs_ON
    deep = np.nonzero(points["gap"] < -1e-3)[0][:200]
    if not len(deep):
        return False
    inside = BRepClass3d_SolidClassifier(solids[body_of(con["b"], solids)].wrapped)
    both = 0
    for k in deep:
        inside.Perform(gp_Pnt(*map(float, points["a"][k] + 1e-3 * points["gap"][k] * points["ax"])), 1e-7)
        both += inside.State() in (TopAbs_IN, TopAbs_ON)
    return both < len(deep) / 2


def contacts_of(contacts: list, solids: list, h: float, E: float, nn: int, shapes, triangles=outline_triangles) -> dict:
    """The contacts as equations: B, how fast each contact point opens with the nodes' displacements (points, 3 nodes),
    the gap of each, its stiffness when closed (N/mm: a layer ten times as stiff as an element), which contact it is of, and
    where it is (at); and for the statics (Study) the pairs, one for each contact: its rows, the two bodies and faces, the axis,
    which points touch first and the middle of them (touch), whether a face is curved (round), how far that one's
    normal leans off the axis at each point, and the radius of each face (negative: hollow, inf: flat).
    shapes(face, points, ax) -> (nodes, weights) of the points in the mesh of the face's body, one row each. triangles: see
    contact_points(). Contacts whose faces cannot press on each other are refused."""
    from scipy.sparse import csr_matrix
    rows, cols, vals, gaps, stiff, of, at, pairs = [], [], [], [], [], [], [], []
    n = 0
    for k, con in enumerate(contacts):
        c = contact_points(con, h, triangles)
        name = con.get("name") or f"contact {k + 1}"
        many = len(c["gap"])
        if not many:
            raise ValueError(f"{name}: no part of the two faces lies over the other and looks at it, so they cannot press on each "
                             "other: pick the two faces that touch")
        if look_away(c, con, solids):
            raise ValueError(f"{name}: the two faces look away from each other, one on the far side of each body, so they cannot "
                             "press on each other: pick the two faces that touch")
        first = c["gap"] <= c["gap"].min() + 1e-6 * h
        angle = c["angle"][first].min()
        if angle > ONE_WAY:
            raise ValueError(f"{name}: where the two faces first touch they are {angle:.0f} degrees off each other, an edge against a "
                             f"face, and contact here pushes along one direction only (up to {ONE_WAY:.0f} degrees): turn a part so "
                             "that the faces meet flat, or put the contact on faces that do")
        for face, points, sgn in ((con["b"], c["b"], 1.0), (con["a"], c["a"], -1.0)):
            nodes, w = shapes(face, points, c["ax"])
            row = np.repeat(n + np.arange(many), nodes.shape[1])
            for d in range(3):
                rows.append(row)
                cols.append(3 * nodes.ravel() + d)
                vals.append(sgn * w.ravel() * c["ax"][d])
        middle = 0.5 * (c["a"] + c["b"])
        touch, leans, radius = middle[first].mean(axis=0), [], []
        for f, points, normals in (("a", c["a"], c["na"]), ("b", c["b"], c["nb"])):
            lean = normals - (normals @ c["ax"])[:, None] * c["ax"]
            size = np.linalg.norm(lean, axis=1)
            on = size > 0.01
            leans.append(lean)
            radius.append(math.inf)
            for _ in range(2 if con[f].geom_type.name != "PLANE" and on.any() else 0):  # its normals meet in the middle of the curve,
                radius[-1] = float(np.median(((points - touch) * lean).sum(axis=1)[on] / size[on] ** 2))
                touch = (middle - radius[-1] * lean)[first].mean(axis=0)  # and it touches straight below that
        most = max((0, 1), key=lambda f: 1 / radius[f])  # the face that bulges most
        pairs.append({"rows": slice(n, n + many), "bodies": [body_of(con[f], solids) for f in "ab"], "faces": (con["a"], con["b"]), "ax": c["ax"],
                      "first": first, "touch": touch, "round": min(map(abs, radius)) < math.inf, "lean": leans[most], "radius": radius})
        n += many
        gaps.append(c["gap"])
        stiff.append(10 * E * c["stiff"])
        of.append(np.full(many, k))
        at.append(middle)
    B = csr_matrix((np.concatenate(vals), (np.concatenate(rows), np.concatenate(cols))), shape=(n, 3 * nn))
    return {"B": B, "pairs": pairs, "gap": np.concatenate(gaps), "k": np.concatenate(stiff), "of": np.concatenate(of), "at": np.concatenate(at)}


SLIVER = 0.05  # a voxel that is filled less than this is tied to the ground to keep the matrix regular, see solve_loads()


def let_go(pull: float, before: float, total: float) -> bool:
    """Whether springs that are only there to help the solver pull no more: nothing, or as little as it gets."""
    return pull <= 1e-10 * total or pull <= 1e-6 * total and pull > 0.9 * before


CONTACT_STEPS = 200


class Closing:
    """Solves base + the springs k of the closed contact points (rows of B) for one set of closed points after another. From one
    to the next few points change, so a matrix that is factored is kept, and the points that are different since are put
    into the solution by Woodbury's formula: a solution for each, against a new factor for the whole. It is checked, and
    factored anew when the result is not as good."""

    def __init__(self, base, B, k: np.ndarray, factor):
        self.base, self.B, self.k, self.factor = base, B, k, factor
        self.closed, self.lu, self.most = None, None, min(max(20, base.shape[0] // 30), 10 ** 7 // max(1, base.shape[0]))  # (80 MB)

    def matrix(self, closed: np.ndarray):
        from scipy.sparse import diags
        C = self.B[closed]
        return (self.base + C.T @ diags(self.k[closed]) @ C).tocsr()

    def solve(self, closed: np.ndarray, b: np.ndarray) -> np.ndarray:
        if self.lu is not None:
            other = np.nonzero(closed != self.closed)[0]
            new = [p for p in other if p not in self.moves]
            if len(self.moves) + len(new) <= self.most:
                if new:
                    self.moves.update(zip(new, self.lu.solve(self.B[new].T.toarray()).T))
                x = self.changed(other, closed, self.lu.solve(b))
                left = b - self.times(closed, x)
                x = x + self.changed(other, closed, self.lu.solve(left))
                if np.abs(b - self.times(closed, x)).max() <= 1e-11 * np.abs(b).max():
                    return x
        self.lu, self.moves = None, {}  # (before the new one is made: together they take twice the memory)
        self.lu, self.closed = self.factor(self.matrix(closed).tocsc()), closed.copy()
        return self.lu.solve(b)

    def times(self, closed: np.ndarray, x: np.ndarray) -> np.ndarray:
        return self.base @ x + self.B.T @ (np.where(closed, self.k, 0.0) * (self.B @ x))

    def changed(self, other: np.ndarray, closed: np.ndarray, x: np.ndarray) -> np.ndarray:
        """x, solved with the matrix that is factored, for the matrix with the `other` points the other way."""
        if not len(other):
            return x
        Z, C = np.array([self.moves[p] for p in other]), self.B[other]
        return x - np.linalg.solve(np.diag(np.where(closed[other], 1.0, -1.0) / self.k[other]) + C @ Z.T, C @ x) @ Z


def close_contact(K, ground, F: np.ndarray, free: np.ndarray, con: dict, soft: float, factor) -> tuple:
    """The displacements with the contact points as springs that only push, by Newton's method: solve with the points
    that are closed now, then with those that are closed after it. Where that goes round in circles, go each way only as
    far as the energy falls: it is convex, so this settles. Weak springs (soft) keep a separated body from drifting on the
    way, as ground does, see solve_loads(). They pull towards the last place the contact settled at, and it is solved again from
    there until they pull no more, so they hold nothing in the result. factor: a matrix -> a solver. Returns (displacements,
    which points are closed, steps)."""
    B, gap, k = con["B"], con["gap"], con["k"]
    weak = (ground + soft * (B.T @ B)).tocsr()
    base = (K + weak).tocsr()
    total = np.linalg.norm(F.reshape(-1, 3), axis=1).sum()
    small = 1e-9 * total
    rest, U, load = np.zeros(len(F)), np.zeros(len(F)), F
    closed = np.zeros(len(gap), bool)  # (first whether the loads just part them, then from the points that touch)
    best, seen, plain = (0.5 * (k * np.minimum(gap, 0) ** 2).sum(), U), set(), True
    lu, pulled = Closing(base[free][:, free], B[:, free], k, factor), math.inf
    for it in range(1, CONTACT_STEPS + 1):
        C = B[closed]
        new = np.zeros(len(F))
        new[free] = lu.solve(closed, (load - C.T @ (k[closed] * gap[closed]))[free])
        sep = gap + B @ new
        wrong = (sep <= 0) != closed
        off, on = (np.bincount(con["of"], k * np.abs(sep) * w) for w in (wrong, closed & ~wrong))
        if (off <= 1e-6 * on + small).all():  # (each contact by the force it carries itself)
            pulled, before = np.abs(weak @ (new - rest)).max(), pulled
            if let_go(pulled, before, total):
                return new, closed, it
            rest, U, load, seen, plain = new, new, F + weak @ new, set(), True
            best = (math.inf, new)
            continue
        if plain:
            seen.add(closed.tobytes())
            energy = 0.5 * new @ (base @ new) - load @ new + 0.5 * (k * np.minimum(sep, 0) ** 2).sum()
            best = min(best, (energy, new), key=lambda c: c[0])
            closed, U = gap <= 1e-9 if it == 1 and (gap <= 1e-9).any() else sep <= 0, best[1]
            if closed.tobytes() in seen:
                plain, closed = False, gap + B @ U <= 1e-12
            continue
        d = new - U
        s0, ds = gap + B @ U, B @ d
        a0, a1 = d @ (base @ U - load), d @ (base @ d)

        def slope(t):
            return a0 + t * a1 + (k * np.minimum(s0 + t * ds, 0)) @ ds
        t0, t1 = 0.0, 1.0
        if slope(1.0) > 0:
            for _ in range(80):
                t = 0.5 * (t0 + t1)
                t0, t1 = (t0, t) if slope(t) > 0 else (t, t1)
        U = U + t1 * d
        closed = gap + B @ U <= 1e-12
    raise ValueError(f"the contact did not settle in {CONTACT_STEPS} steps, so there is no result to give: try another "
                     "element_size, or hold the parts with a fixture or a connector as well")


def body_names(body: np.ndarray, node_region, yields: list | None) -> list[str]:
    """A name for each body of a separate mesh: its component's, or its number."""
    out = []
    for q in range(int(body.max()) + 1):
        k = int(node_region[np.argmax(body == q)]) if yields else -1
        out.append(yields[k][0] if k >= 0 else f"body {q + 1}")
    return out


def _build_structural_separate(body, E: float, nu: float, element_size, target_elements, regions):
    """Mesh every solid on its own grid (no shared nodes, so bodies interact only through connectors or
    contact) and merge the systems block-diagonally."""
    from openswx.core import integrals
    from scipy.sparse import block_diag
    h = float(element_size) if element_size else (abs(integrals.volume(body)) / target_elements) ** (1 / 3)
    subs = [_build_structural(sol, E, nu, h, target_elements, _region_of(sol, regions)) for sol in body.solids()]
    node0 = np.cumsum([0] + [m["nn"] for m in subs])
    e0 = np.cumsum([0] + [len(m["fr"]) for m in subs])
    coords = np.vstack([m["coords"] for m in subs])
    conn = np.vstack([m["conn"] + node0[k] for k, m in enumerate(subs)])
    edofs = np.vstack([m["edofs"] + 3 * node0[k] for k, m in enumerate(subs)]).astype(np.int32)

    solids = list(body.solids())

    def nodes_near(face):  # a face belongs to exactly one body: search only that body's grid
        k = body_of(face, solids)
        return [n_ + int(node0[k]) for n_ in subs[k]["nodes_near"](face)]

    lookup = []
    for m in subs:
        at = np.full(m["n"], -1)
        at[m["I"], m["J"], m["K"]] = np.arange(len(m["I"]))
        lookup.append(at)

    def shapes(face, points, _ax):
        """(nodes, weights) of points on a face in its own body's grid, which moves them as the cell they lie in. A cell
        that is less than 35% filled is too soft to be pushed on: the nearest one that is filled is carried on there."""
        from scipy.spatial import cKDTree
        q = body_of(face, solids)
        m, at = subs[q], lookup[q]
        x = (points - m["origin"]) / h
        filled = m["fr"] >= min(0.35, m["fr"].max())
        cell = np.full(len(points), -1)
        for step in np.stack(np.meshgrid(*[(-1e-4, 1e-4)] * 3), -1).reshape(-1, 3):  # (on a side: of either cell)
            c = np.floor(x + step).astype(int)
            inside = ((c >= 0) & (c < at.shape)).all(axis=1)
            e = np.where(inside, at[tuple(np.where(inside[:, None], c, 0).T)], -1)
            cell = np.where((e >= 0) & filled[e] & ((cell < 0) | (m["fr"][e] > m["fr"][cell])), e, cell)
        ijk = np.stack([m["I"], m["J"], m["K"]], 1)
        out = cell < 0
        if out.any():
            cell[out] = np.nonzero(filled)[0][cKDTree(ijk[filled] + 0.5).query(x[out])[1]]
        t = (x - ijk[cell])[:, None, :]
        w = np.prod(np.where(_CORNERS[None] > 0, t, 1 - t), axis=2)
        return m["conn"][cell] + int(node0[q]), w

    parts = [{"origin": m["origin"], "n": m["n"], "elem_ijk": np.stack([m["I"], m["J"], m["K"]], 1), "used": m["used"],
              "node0": int(node0[k]), "nn": m["nn"], "e0": int(e0[k]), "ne": len(m["fr"])} for k, m in enumerate(subs)]

    def cat(key):
        return np.concatenate([m[key] for m in subs])

    return dict(h=h, hh=subs[0]["hh"], frac=None, mask=np.ones(int(e0[-1]), bool), I=cat("I"), J=cat("J"), K=cat("K"),
                used=None, conn=conn, nn=int(node0[-1]), coords=coords, edofs=edofs, fr=cat("fr"), scale=cat("scale"),
                rho_scale=cat("rho_scale"), nu=cat("nu"), region=cat("region"), ground=cat("ground"), Kg=block_diag([m["Kg"] for m in subs]).tocsr(), origin=subs[0]["origin"],
                n=subs[0]["n"], nodes_near=nodes_near, parts=parts, shapes=shapes)


def stresses(m: dict, U: np.ndarray, E: float) -> tuple[np.ndarray, np.ndarray]:
    """Stress components (elements, 6) and von Mises stress of each element at its centre, where the incompatible
    modes vanish; each element with its own material's modulus and Poisson ratio."""
    B0 = _B_from_grads(_grads(0, 0, 0, m["hh"])[0])
    sig = np.zeros((len(m["edofs"]), 6))
    for v in np.unique(m["nu"]):
        own = m["nu"] == v
        sig[own] = (_D(E, v) @ B0 @ U[m["edofs"][own]].T).T * m["scale"][own][:, None]
    sx, sy, sz, txy, tyz, tzx = sig.T
    return sig, np.sqrt(0.5 * ((sx - sy) ** 2 + (sy - sz) ** 2 + (sz - sx) ** 2) + 3 * (txy ** 2 + tyz ** 2 + tzx ** 2))


def _build_structural(body, E: float, nu: float, element_size, target_elements, regions, keep: bool = False):
    """Finite-cell voxel mesh + assembled stiffness. regions: [(solid, E factor[, density factor[, Poisson ratio]])];
    what a region leaves out is as the study's material. keep: also
    return the element matrices (Kall) and their global rows / cols, to reassemble with per-element factors."""
    from openswx.core import integrals
    h = float(element_size) if element_size else (abs(integrals.volume(body)) / target_elements) ** (1 / 3)
    frac, flags, origin, n = voxelize(body, h)
    mask = frac > 0.0  # finite-cell method: cut cells are integrated over their inside part only
    if mask.sum() > 60000:
        raise ValueError(f"{int(mask.sum())} elements is too many; increase element_size")
    if mask.sum() < 8:
        raise ValueError("element size too large for this part")
    hh = np.array([h, h, h])
    # element -> node indices on the full (nx+1)(ny+1)(nz+1) grid
    I, J, K = np.nonzero(mask)
    off = (_CORNERS + 1) / 2
    nid = lambda i, j, k: (i * (n[1] + 1) + j) * (n[2] + 1) + k  # noqa: E731
    conn = np.stack([nid(I + int(o[0]), J + int(o[1]), K + int(o[2])) for o in off], axis=1)  # (E, 8)
    used, conn = np.unique(conn, return_inverse=True)
    conn = conn.reshape(-1, 8)
    nn = len(used)
    gi = used // ((n[1] + 1) * (n[2] + 1))
    gj = (used // (n[2] + 1)) % (n[1] + 1)
    gk = used % (n[2] + 1)
    coords = origin + np.stack([gi, gj, gk], axis=1) * h
    edofs = (3 * conn[:, :, None] + np.arange(3)).reshape(-1, 24).astype(np.int32)
    rows = np.repeat(edofs, 24, axis=1).ravel()
    cols = np.tile(edofs, (1, 24)).ravel()
    fr = frac[I, J, K]
    scale = np.ones(len(I))  # per-element modulus factor (multi-material assemblies, bonded)
    rho_scale = np.ones(len(I))
    nus = np.full(len(I), float(nu))
    region = np.full(len(I), -1)  # which of the regions each element is made of
    if regions:
        from nanocct.BRepClass3d import BRepClass3d_SolidClassifier
        from nanocct.TopAbs import TopAbs_IN, TopAbs_ON
        from nanocct.gp import gp_Pnt
        cen = origin + (np.stack([I, J, K], 1) + 0.5) * h
        for k, reg in enumerate(regions):
            if reg is None:
                continue
            solid = reg[0]
            cls = BRepClass3d_SolidClassifier(solid.wrapped)
            for e, c in enumerate(cen):
                cls.Perform(gp_Pnt(*map(float, c)), 1e-6)
                if cls.State() in (TopAbs_IN, TopAbs_ON):
                    region[e] = k
        inside, cut = region >= 0, region < 0
        if inside.any() and cut.any():  # a cut cell with its centre outside every body: as the nearest cell inside
            from scipy.spatial import cKDTree
            region[cut] = region[inside][cKDTree(cen[inside]).query(cen[cut])[1]]
        for k, reg in enumerate(regions):
            if reg is not None:
                scale[region == k] = reg[1]
                rho_scale[region == k] = reg[2] if len(reg) > 2 else reg[1]
                nus[region == k] = reg[3] if len(reg) > 3 else nu
    Kall, stay = np.empty((len(I), 24, 24)), np.zeros(len(I))  # (stay: what ties the nodes of slivers to the ground)
    for v in np.unique(nus):
        Ke = element_stiffness(hh, E, v)
        Kall[nus == v] = Ke
        cut = np.nonzero((fr < 1.0) & (nus == v))[0]
        if not len(cut):
            continue
        cc, ci, ii = _cell_point_matrices(hh, E, v, round(flags.shape[3] ** (1 / 3)))
        fl = flags[I[cut], J[cut], K[cut]].astype(float)  # (Nc, q)
        Kcc = np.einsum("eq,qij->eij", fl, cc)
        Kci = np.einsum("eq,qij->eij", fl, ci)
        Kii = np.einsum("eq,qij->eij", fl, ii)
        Kii += np.eye(9)[None] * (1e-9 * np.trace(ii.sum(0)) + 1e-30)  # tiny cut cells: keep Kii invertible
        Kall[cut] = Kcc - Kci @ np.linalg.solve(Kii, np.transpose(Kci, (0, 2, 1)))
        stay[cut] = 1e-8 * np.trace(Ke) / 24 * (fr[cut] < SLIVER)
        Kall[cut] += np.eye(24)[None] * stay[cut][:, None, None]  # stabilise slivers
    ground = np.bincount(edofs.ravel(), np.repeat(stay * scale, 24), 3 * nn)
    kept = {"Kall": Kall.copy(), "rows": rows, "cols": cols} if keep else {}
    Kall *= scale[:, None, None]
    data = Kall.reshape(-1)
    Kg = coo_matrix((data, (rows, cols)), shape=(3 * nn, 3 * nn)).tocsr()
    del rows, cols, data

    def nodes_near(face):
        from build123d import Vector
        fb = face.bounding_box()
        lo = np.array([fb.min.X, fb.min.Y, fb.min.Z]) - 0.75 * h
        hi = np.array([fb.max.X, fb.max.Y, fb.max.Z]) + 0.75 * h
        cand = np.nonzero(np.all((coords >= lo) & (coords <= hi), axis=1))[0]
        return [int(c) for c in cand if face.distance_to(Vector(*coords[c])) <= 0.75 * h]

    return dict(h=h, hh=hh, frac=frac, mask=mask, I=I, J=J, K=K, used=used, conn=conn, nn=nn, coords=coords,
                edofs=edofs, fr=fr, scale=scale, rho_scale=rho_scale, nu=nus, region=region, Kg=Kg, ground=ground, origin=origin, n=n, nodes_near=nodes_near,
                **kept)


SLIVER_FILL = 0.1  # cut cells this empty hold only a few inside points: under-integrated, with hourglass modes


def mass_fill(fr: np.ndarray) -> np.ndarray:
    """Per-element mass weights: the inside fraction, except that slivers carry none (their share spread over
    the rest, keeping the total): a sliver's mass on its near-zero-energy modes would give spurious low
    frequencies and runaway nodes under inertial loads."""
    w = np.where(fr >= SLIVER_FILL, fr, 0.0)
    s = w.sum()
    return w * (fr.sum() / s) if s > 0 else fr


def solve_static(body, material: dict, fixtures: list, loads: list, element_size: float | None = None,
                 target_elements: int = 12000, regions: list | None = None, connectors: list | None = None,
                 yields: list | None = None) -> dict:
    """fixtures: list of Faces (fixed geometry). loads: list of (Face, force vector [N]) - pressure is
    pre-converted to a force. connectors: [{"a": Face, "b": Face, "kn": N/mm, "kt": N/mm, "axis": vec|None,
    "preload": N}] - each node of face a is tied to its nearest node of face b by a share of the stiffness
    (kn along the axis, kt across it), so the connection also carries moments. yields: (name, yield strength) of
    each region, see strength(). Units: mm, N, MPa."""
    from openswx.analysis.statics import Study
    E, nu = material.get("elastic_modulus"), material.get("poisson")
    if not E or nu is None:
        raise ValueError("assign a library material (with elastic modulus and Poisson ratio) first")
    if not fixtures:
        raise ValueError("add at least one fixture (fixed face)")
    if not loads:
        raise ValueError("add at least one load")
    check_one_way([c for c in connectors or [] if c.get("contact")])
    separate = any(c.get("contact") for c in connectors or []) or bool(connectors and len(body.solids()) > 1)
    m = (_build_structural_separate if separate else _build_structural)(body, E, nu, element_size, target_elements, regions)
    h, mask, I, J, K = m["h"], m["mask"], m["I"], m["J"], m["K"]
    used, conn, nn, coords, fr, Kg = (m[k] for k in ("used", "conn", "nn", "coords", "fr", "Kg"))
    origin, n, nodes_near = m["origin"], m["n"], m["nodes_near"]
    fixed = set()
    for f in fixtures:
        fixed.update(nodes_near(f))
    if not fixed:
        raise ValueError("no mesh nodes found on the fixed faces; reduce element_size")
    F, typed = np.zeros(3 * nn), []
    adj = np.bincount(conn.ravel(), minlength=nn).astype(float)  # tributary weight: elements sharing the node

    def put(face, points, share, force) -> int:
        """Add a force at points of a face to F, as the cells there carry it. Returns a node of its body."""
        nodes, shape = m["shapes"](face, points, None)
        np.add.at(F.reshape(-1, 3), nodes.ravel(), np.outer((share[:, None] * shape).ravel(), force))
        return nodes[0, 0]
    for face, force in loads:
        force = np.asarray(force, float)
        if m.get("parts"):  # (on the nodes near the face it would be beside its place, and part of it on nearly empty cells)
            points, share = spread_over(face, h / 2)
            typed.append((put(face, points, share, force), share @ points, force))
            continue
        nodes = nodes_near(face)
        if not nodes:
            raise ValueError("no mesh nodes found on a loaded face; reduce element_size")
        w = adj[nodes] / adj[nodes].sum()
        for c, wc in zip(nodes, w):
            F[3 * c: 3 * c + 3] += force * wc
        typed.append((nodes[0], w @ coords[nodes], force))
    contacts = [c for c in connectors or [] if c.get("contact")]
    springs = []
    for con in connectors or []:  # spring / bolt connectors between faces of separate bodies
        if con.get("contact"):
            continue
        na, nb = nodes_near(con["a"]), nodes_near(con["b"])
        if not na or not nb:
            raise ValueError("no mesh nodes on a connector face; reduce element_size")
        ax = connector_axis(con)
        Pp = np.eye(3) - np.outer(ax, ax)
        to = []
        for i in na:  # pair with the nearest node of b measured across the axis (bolts: same radial position)
            dvec = coords[nb] - coords[i]
            to.append(nb[int(np.argmin(np.linalg.norm(dvec @ Pp, axis=1) + 1e-6 * np.linalg.norm(dvec, axis=1)))])
        springs.append(connector_rows(con, coords, np.array(na), np.full(len(na), 1 / len(na)), np.array(to)[:, None], np.ones((len(na), 1))))
        if con.get("preload"):  # bolt pretension: equal and opposite clamping forces along the axis
            (pa, wa), (pb, wb) = spread_over(con["a"], h / 2), spread_over(con["b"], h / 2)
            pull = ax * (np.sign((wb @ pb - wa @ pa) @ ax) or 1.0) * con["preload"]
            put(con["a"], pa, wa, pull)
            put(con["b"], pb, wb, -pull)
    fdofs = np.array(sorted(3 * c + d for c in fixed for d in range(3)))
    free = np.setdiff1d(np.arange(3 * nn), fdofs)

    of = np.repeat(np.arange(len(m["parts"])), [p["nn"] for p in m["parts"]]) if m.get("parts") else pieces(conn, nn)
    at = np.full(nn, -1)
    at[conn] = m["region"][:, None]
    contact = contacts_of(contacts, list(body.solids()), h, E, nn, m["shapes"]) if contacts else None
    study = Study(coords, of, body_names(of, at, yields), fixed, springs, F, [(of[c], p, f) for c, p, f in typed], h, contact)
    if springs:
        Kg = Kg + connector_stiffness(study.springs, nn)
    U, reaction, info = solve_loads(Kg, m["ground"], study, free, fdofs, E, _sym_lu if contacts else _factor)
    sig, vm = stresses(m, U, E)
    disp = np.linalg.norm(U.reshape(-1, 3), axis=1)
    return {"element_size": h, "elements": int(mask.sum()), "nodes": int(nn), "dofs": int(len(free)),
            "mesh_volume": float(fr.sum() * h ** 3),
            "max_displacement": float(disp.max()), "max_von_mises": float(vm.max()),
            **strength(material, vm, m["region"], yields), "reaction": reaction.tolist(), "applied": F.reshape(-1, 3).sum(axis=0).tolist(),
            "_materials_at": material_stresses(vm, m["region"], yields),
            **info,
            "_grid": {"origin": origin, "h": h, "n": n, "mask": mask, "elem_ijk": np.stack([I, J, K], 1),
                      "vm": vm, "U": U.reshape(-1, 3), "used": used, "sig": sig, "sys": m, "free": free,
                      "parts": m.get("parts")}}


def _factor(A):
    """A solver for a symmetric matrix (condensed cut cells carry a little asymmetry), by conjugate gradients when it is large."""
    if A.shape[0] <= 90000:  # direct: symmetric minimum-degree ordering is ~10x faster than the default here
        return _sym_lu(A)
    from types import SimpleNamespace
    from scipy.sparse import diags
    from scipy.sparse.linalg import cg

    def solve(b):  # Jacobi-preconditioned: keeps memory bounded
        x, info = cg(A.tocsr(), b, M=diags(1 / A.diagonal()), rtol=1e-9, maxiter=50000)
        if info != 0:
            raise ValueError("the iterative solver did not converge; check fixtures (rigid-body motion?)")
        return x
    return SimpleNamespace(solve=solve)


def solve_loads(K, ground, study, free: np.ndarray, fdofs, E: float, factor) -> tuple:
    """A static study on either mesh, study a statics.Study: refused when the loads move a part, solved with the loads that
    balance, and its forces added up afterwards. ground: the part of K that ties nodes to the ground only to keep the matrix
    regular (0: none); it holds nothing in the result. factor: a matrix -> a solver. Returns (displacements, reaction,
    {contact_pairs_closed, contact_iterations} with contact, and a warning when a part is only just held, see Study.only_just())."""
    from scipy.sparse import csr_matrix, diags
    con, info, nn = study.contact, {}, len(study.body)
    ground = csr_matrix((3 * nn, 3 * nn)) if ground is None else diags(ground).tocsr()
    F = study.balance()
    loose = study.loose()
    free = settled(free, loose)
    push = np.zeros(len(F))
    if con:
        U, closed, steps = close_contact(K - ground, ground, F, free, con, 1e-6 * E * study.h / len(con["gap"]), factor)
        info = {"contact_pairs_closed": int(closed.sum()), "contact_iterations": steps}
    else:
        U, pull, solver = np.zeros(len(F)), math.inf, factor(K[free][:, free].tocsc())
        total = np.linalg.norm(F.reshape(-1, 3), axis=1).sum()
        for _ in range(20):
            rest, U, before = U, np.zeros(len(F)), pull
            U[free] = solver.solve((F + ground @ rest)[free])
            pull = np.abs(ground @ (U - rest)).max()
            if let_go(pull, before, total):
                break
    if not np.all(np.isfinite(U)):
        raise ValueError("the model is not fully restrained (rigid-body motion): add fixtures")
    if study.warning:
        info["warning"] = study.warning
    U = at_rest(U, loose, fdofs)
    if con:
        push = -con["B"].T @ (closed * con["k"] * (con["gap"] + con["B"] @ U))
    left = (K - ground) @ U - F - push
    joints = -connector_stiffness(study.springs, nn) @ U
    return U, study.check_result(U, left, push + joints), info


def _geometric_basis(h):
    """Q[p] (6 x 24 x 24): geometric stiffness of a full box cell per unit stress component, Voigt order
    xx yy zz xy yz zx; K_sigma = sum_p sigma_p Q[p] for a constant element stress."""
    g = 1 / math.sqrt(3)
    w = np.prod(h) / 8
    pairs = [(0, 0), (1, 1), (2, 2), (0, 1), (1, 2), (2, 0)]
    Q = np.zeros((6, 24, 24))
    for a in (-g, g):
        for b in (-g, g):
            for c in (-g, g):
                dN, _ = _grads(a, b, c, h)  # (8, 3)
                for pi, (i, j) in enumerate(pairs):
                    blk = np.outer(dN[:, i], dN[:, j])  # (8, 8): dN_a/dx_i dN_b/dx_j
                    if i != j:
                        blk = blk + blk.T  # symmetric stress tensor: S_ij = S_ji
                    Q[pi] += np.kron(blk, np.eye(3)) * w
    return Q


def solve_buckling(body, material: dict, fixtures: list, loads: list, modes: int = 3,
                   element_size: float | None = None, target_elements: int = 12000) -> dict:
    """Linear buckling: load factors lambda (critical load = lambda x applied loads) and mode shapes from
    K phi = lambda (-K_sigma) phi, K_sigma built from the static stresses of the applied loads."""
    from scipy.sparse.linalg import eigsh
    st = solve_static(body, material, fixtures, loads, element_size, target_elements)
    g = st["_grid"]
    m, sig, free = g["sys"], g["sig"], g["free"]
    Q = _geometric_basis(m["hh"])
    Ks = np.einsum("ep,pab->eab", sig * m["fr"][:, None], Q)  # cut cells: scaled by their inside fraction
    edofs = m["edofs"]
    rows = np.repeat(edofs, 24, axis=1).ravel()
    cols = np.tile(edofs, (1, 24)).ravel()
    nn = m["nn"]
    KS = coo_matrix((Ks.reshape(-1), (rows, cols)), shape=(3 * nn, 3 * nn)).tocsr()
    A = m["Kg"][free][:, free].tocsc()
    A = (A + A.T) * 0.5
    B = -KS[free][:, free].tocsc()
    B = (B + B.T) * 0.5
    k = max(1, min(int(modes), len(free) - 2))
    vals, vecs = eigsh(B, k=k, M=A, which="LA")  # mu = 1 / lambda; A is SPD
    order = np.argsort(-vals)
    lam = [float(1 / v) for v in vals[order] if v > 0]
    if not lam:
        raise ValueError("no buckling under these loads (the structure is not in compression)")
    shapes = []
    for c in order[: len(lam)]:
        U = np.zeros(3 * nn)
        U[free] = vecs[:, c]
        U = U.reshape(-1, 3)
        shapes.append(U / (np.abs(U).max() or 1.0))
    return {"element_size": st["element_size"], "elements": st["elements"], "load_factors": lam,
            "_grid": {**{k2: v for k2, v in g.items() if k2 != "sys"}, "shapes": shapes}}


def solve_modal(body, material: dict, fixtures: list, modes: int = 5, element_size: float | None = None,
                target_elements: int = 12000, regions: list | None = None) -> dict:
    """Frequency study: natural frequencies (Hz) and mode shapes, K phi = w^2 M phi with a lumped mass matrix
    (each cell's inside mass shared by its 8 nodes). Units: mm, N, tonne (density kg/m^3 * 1e-12)."""
    from scipy.sparse import diags
    from scipy.sparse.linalg import eigsh
    E, nu, rho = material.get("elastic_modulus"), material.get("poisson"), material.get("density")
    if not E or nu is None or not rho:
        raise ValueError("assign a library material (elastic modulus, Poisson ratio, density) first")
    if not fixtures:
        raise ValueError("add at least one fixture (unrestrained modal analysis is not supported)")
    m = _build_structural(body, E, nu, element_size, target_elements, regions)
    h, nn, conn, fr, Kg = m["h"], m["nn"], m["conn"], m["fr"], m["Kg"]
    me = rho * 1e-12 * mass_fill(fr) * m["rho_scale"] * h ** 3 / 8  # tonne per node per element
    mass = np.bincount(conn.ravel(), weights=np.repeat(me, 8), minlength=nn)
    Mdiag = np.repeat(mass, 3)
    fixed = set()
    for f in fixtures:
        fixed.update(m["nodes_near"](f))
    if not fixed:
        raise ValueError("no mesh nodes found on the fixed faces; reduce element_size")
    fdofs = np.array(sorted(3 * c + d for c in fixed for d in range(3)))
    free = np.setdiff1d(np.arange(3 * nn), fdofs)
    A = Kg[free][:, free].tocsc()
    A = (A + A.T) * 0.5
    k = max(1, min(int(modes), len(free) - 2))
    vals, vecs = eigsh(A, k=k, M=diags(Mdiag[free]).tocsc(), sigma=0.0, which="LM")
    order = np.argsort(vals)
    vals, vecs = vals[order], vecs[:, order]
    freqs = np.sqrt(np.clip(vals, 0, None)) / (2 * math.pi)
    shapes = []
    for c in range(k):
        U = np.zeros(3 * nn)
        U[free] = vecs[:, c]
        U = U.reshape(-1, 3)
        U /= np.abs(U).max() or 1.0
        shapes.append(U)
    return {"element_size": h, "elements": int(m["mask"].sum()), "frequencies_hz": [float(f) for f in freqs],
            "mass_kg": float(mass.sum() * 1000),
            "_grid": {"origin": m["origin"], "h": h, "n": m["n"], "mask": m["mask"],
                      "elem_ijk": np.stack([m["I"], m["J"], m["K"]], 1), "used": m["used"], "shapes": shapes,
                      "vm": np.zeros(len(m["I"]))}}


def map_to_mesh(result: dict, mesh: dict) -> dict:
    """Per tessellation vertex: von Mises stress of the containing (or nearest active) element and the
    trilinearly interpolated displacement vector (vectorised; boundary vertices that fall in an empty voxel
    of the stair-stepped mesh use the nearest active neighbour). Separately meshed bodies (contact) map each
    vertex to the body grid it lies in."""
    g = result["_grid"]
    if g.get("kind") == "tet":  # curvature-based tetrahedral mesh (fea_tet)
        from openswx.analysis.fea_tet import map_to_mesh as tet_map
        return tet_map(g, mesh)
    if not g.get("parts"):
        st, du, _ = _map_grid(g, mesh)
        return {"stress": st, "displacement": du}
    best = None
    for part in g["parts"]:
        sub = {"origin": part["origin"], "h": g["h"], "n": part["n"], "elem_ijk": part["elem_ijk"], "used": part["used"],
               "U": g["U"][part["node0"]: part["node0"] + part["nn"]], "vm": g["vm"][part["e0"]: part["e0"] + part["ne"]]}
        st, du, dist = _map_grid(sub, mesh)
        if best is None:
            best = (st, du, dist)
            continue
        for fid in st:
            for q in range(len(st[fid])):
                if dist[fid][q] < best[2][fid][q]:
                    best[0][fid][q], best[1][fid][q], best[2][fid][q] = st[fid][q], du[fid][q], dist[fid][q]
    return {"stress": best[0], "displacement": best[1]}


def _map_grid(g: dict, mesh: dict):
    origin, h, n = g["origin"], g["h"], g["n"]
    eidx = -np.ones(n, int)
    eidx[tuple(g["elem_ijk"].T)] = np.arange(len(g["elem_ijk"]))
    used = g["used"]  # sorted (np.unique)
    U, vm = g["U"], g["vm"]
    corners = np.array([(0, 0, 0), (1, 0, 0), (0, 1, 0), (1, 1, 0), (0, 0, 1), (1, 0, 1), (0, 1, 1), (1, 1, 1)])
    shifts = np.array([(a, b, c) for a in (-1, 0, 1) for b in (-1, 0, 1) for c in (-1, 0, 1)])
    out_s, out_u, out_d = {}, {}, {}
    for f in mesh["faces"]:
        v = np.asarray(f["v"], float).reshape(-1, 3)
        rel = (v - origin) / h
        ijk = np.clip(np.floor(rel).astype(int), 0, n - 1)
        e = eidx[ijk[:, 0], ijk[:, 1], ijk[:, 2]]
        for q in np.nonzero(e < 0)[0]:  # few boundary vertices: search the 3x3x3 neighbourhood
            cand = np.clip(ijk[q] + shifts, 0, n - 1)
            ce = eidx[cand[:, 0], cand[:, 1], cand[:, 2]]
            ok = ce >= 0
            if ok.any():
                d = ((cand[ok] + 0.5 - rel[q]) ** 2).sum(axis=1)
                k = int(np.argmin(d))
                ijk[q], e[q] = cand[ok][k], ce[ok][k]
        good = e >= 0
        t = np.clip(rel - ijk, 0, 1)
        disp = np.zeros((len(v), 3))
        for oa, ob, oc in corners:
            w = np.where(oa, t[:, 0], 1 - t[:, 0]) * np.where(ob, t[:, 1], 1 - t[:, 1]) * np.where(oc, t[:, 2], 1 - t[:, 2])
            node = ((ijk[:, 0] + oa) * (n[1] + 1) + ijk[:, 1] + ob) * (n[2] + 1) + ijk[:, 2] + oc
            pos = np.clip(np.searchsorted(used, node), 0, len(used) - 1)
            disp += (w * good)[:, None] * U[pos]
        out_s[f["id"]] = np.round(np.where(good, vm[np.maximum(e, 0)], 0.0), 4).tolist()
        out_u[f["id"]] = np.round(disp, 7).tolist()
        out_d[f["id"]] = np.where(good, np.linalg.norm(rel - (ijk + 0.5), axis=1), 1e9).tolist()
    return out_s, out_u, out_d


def refine_mesh(mesh: dict, h: float, max_tris: int = 400000) -> dict:
    """Split display triangles (midpoint 1->4) until no edge is longer than h, so result colours follow the
    analysis mesh instead of being smeared across large planar triangles."""
    faces = []
    total = 0
    for f in mesh["faces"]:
        v = [tuple(f["v"][i:i + 3]) for i in range(0, len(f["v"]), 3)]
        tris = [tuple(f["t"][i:i + 3]) for i in range(0, len(f["t"]), 3)]
        index = {p: i for i, p in enumerate(v)}

        def mid(a, b):
            p = tuple((x + y) / 2 for x, y in zip(v[a], v[b]))
            if p not in index:
                index[p] = len(v)
                v.append(p)
            return index[p]

        for _ in range(12):
            longest = max((max(math.dist(v[a], v[b]), math.dist(v[b], v[c]), math.dist(v[c], v[a])) for a, b, c in tris), default=0)
            if longest <= h or total + len(tris) * 4 > max_tris:
                break
            nxt = []
            for a, b, c in tris:
                if max(math.dist(v[a], v[b]), math.dist(v[b], v[c]), math.dist(v[c], v[a])) <= h:
                    nxt.append((a, b, c))
                    continue
                ab, bc, ca = mid(a, b), mid(b, c), mid(c, a)
                nxt += [(a, ab, ca), (ab, b, bc), (ca, bc, c), (ab, bc, ca)]
            tris = nxt
        total += len(tris)
        faces.append({"id": f["id"], "v": [c for p in v for c in p], "t": [i for t in tris for i in t]})
    return {"faces": faces}


def _thermal_point_matrices(h, sub):
    """Per midpoint (x-major, sub^3): grad(N)' grad(N) (8x8) times the point weight; and exact Gauss Ke."""
    w = np.prod(h) / sub ** 3
    xi = -1 + (2 * np.arange(sub) + 1) / sub
    pts = []
    for a in xi:
        for b in xi:
            for c in xi:
                dN, _ = _grads(a, b, c, h)
                pts.append(dN @ dN.T * w)
    g = 1 / math.sqrt(3)
    Ke = np.zeros((8, 8))
    for a in (-g, g):
        for b in (-g, g):
            for c in (-g, g):
                dN, _ = _grads(a, b, c, h)
                Ke += dN @ dN.T * np.prod(h) / 8
    return np.array(pts), Ke


def _thermal_system(body, conductivity, temperatures, heat, convection, element_size, target_elements):
    """Conduction matrix (W/K), load vector (W), convection diagonal and node data on the voxel mesh."""
    from openswx.core import integrals
    if not conductivity:
        raise ValueError("assign a library material (with thermal conductivity) first")
    k = conductivity / 1000.0  # W/(mm K)
    h = float(element_size) if element_size else (abs(integrals.volume(body)) / target_elements) ** (1 / 3)
    frac, flags, origin, n = voxelize(body, h)
    mask = frac > 0.0
    if mask.sum() > 80000:
        raise ValueError(f"{int(mask.sum())} elements is too many; increase element_size")
    hh = np.array([h, h, h])
    pts, Ke = _thermal_point_matrices(hh, round(flags.shape[3] ** (1 / 3)))
    I, J, K = np.nonzero(mask)
    off = (_CORNERS + 1) / 2
    nid = lambda i, j, kk: (i * (n[1] + 1) + j) * (n[2] + 1) + kk  # noqa: E731
    conn = np.stack([nid(I + int(o[0]), J + int(o[1]), K + int(o[2])) for o in off], axis=1)
    used, conn = np.unique(conn, return_inverse=True)
    conn = conn.reshape(-1, 8)
    nn = len(used)
    gi, gj, gk = used // ((n[1] + 1) * (n[2] + 1)), (used // (n[2] + 1)) % (n[1] + 1), used % (n[2] + 1)
    coords = origin + np.stack([gi, gj, gk], axis=1) * h
    fr = frac[I, J, K]
    Kall = np.broadcast_to(Ke, (len(I), 8, 8)).copy()
    cut = np.nonzero(fr < 1.0)[0]
    if len(cut):
        Kall[cut] = np.einsum("eq,qij->eij", flags[I[cut], J[cut], K[cut]].astype(float), pts)
    Kall *= k
    rows = np.repeat(conn, 8, axis=1).ravel()
    cols = np.tile(conn, (1, 8)).ravel()
    Kg = coo_matrix((Kall.reshape(-1), (rows, cols)), shape=(nn, nn)).tocsr()
    rhs = np.zeros(nn)

    def nodes_near(face):
        from build123d import Vector
        fb = face.bounding_box()
        lo = np.array([fb.min.X, fb.min.Y, fb.min.Z]) - 0.75 * h
        hi = np.array([fb.max.X, fb.max.Y, fb.max.Z]) + 0.75 * h
        cand = np.nonzero(np.all((coords >= lo) & (coords <= hi), axis=1))[0]
        sel = [int(c) for c in cand if face.distance_to(Vector(*coords[c])) <= 0.75 * h]
        if not sel:
            raise ValueError("no mesh nodes on a boundary face; reduce element_size")
        return sel

    from scipy.sparse import diags
    adj = np.bincount(conn.ravel(), minlength=nn).astype(float)  # tributary weight: elements sharing the node
    conv_diag = np.zeros(nn)
    for face, hc, tamb in convection:  # Robin: h A (T - Tamb), area shared by tributary weight
        sel = nodes_near(face)
        ha = hc * 1e-6 * integrals.area(face) * adj[sel] / adj[sel].sum()  # W/(m^2 K) -> W/(mm^2 K)
        conv_diag[sel] += ha
        rhs[sel] += ha * tamb
    for face, q in heat:
        sel = nodes_near(face)
        rhs[sel] += q * adj[sel] / adj[sel].sum()
    fixed, groups = {}, []
    for face, tv in temperatures:
        sel = nodes_near(face)
        groups.append(sel)
        for c in sel:
            fixed[c] = tv
    # lumped volume per node (mm^3): each element's material volume shared equally by its 8 corners
    vnode = np.bincount(conn.ravel(), weights=np.repeat(fr * h ** 3 / 8.0, 8), minlength=nn)
    return {"K": Kg + diags(conv_diag), "rhs": rhs, "fixed": fixed, "groups": groups, "vnode": vnode, "h": h, "n": n, "nn": nn,
            "origin": origin, "IJK": np.stack([I, J, K], 1), "used": used, "elements": int(mask.sum())}


def _sym_lu(A):
    from scipy.sparse.linalg import splu
    return splu(((A + A.T) * 0.5).tocsc(), permc_spec="MMD_AT_PLUS_A", diag_pivot_thresh=0.0,
                options={"SymmetricMode": True})


def solve_thermal(body, conductivity: float, temperatures: list, heat: list, convection: list,
                  element_size: float | None = None, target_elements: int = 12000) -> dict:
    """Steady-state conduction. conductivity in W/(m K); temperatures: [(Face, T degC)]; heat: [(Face, W)] into
    the part; convection: [(Face, h W/(m^2 K), T_ambient)]. Units: mm, W, degC."""
    if not temperatures and not convection:
        raise ValueError("add a temperature or a convection boundary (otherwise the temperature is undefined)")
    sy = _thermal_system(body, conductivity, temperatures, heat, convection, element_size, target_elements)
    Kg, rhs, fixed, nn = sy["K"], sy["rhs"], sy["fixed"], sy["nn"]
    T = np.zeros(nn)
    fd = np.array(sorted(fixed), int)
    T[fd] = [fixed[c] for c in fd]
    free = np.setdiff1d(np.arange(nn), fd)
    A = Kg[free][:, free].tocsc()
    b = rhs[free] - Kg[free][:, fd] @ T[fd] if len(fd) else rhs[free]
    T[free] = _sym_lu(A).solve(b)
    if not np.all(np.isfinite(T)):
        raise ValueError("thermal model is not constrained")
    react = Kg @ T - rhs  # at a fixed node: the heat (W) the boundary must supply to hold its temperature
    flow = react[fd].sum() if len(fd) else 0.0
    # heat into the part through each temperature boundary (positive in, negative out); a node shared by two
    # boundaries is counted with the one listed first
    seen, per = set(), []
    for sel in sy["groups"]:
        own = [c for c in sel if c not in seen]
        seen.update(own)
        per.append(float(react[own].sum()))
    return {"element_size": sy["h"], "elements": sy["elements"], "nodes": int(nn), "max_temperature": float(T.max()),
            "min_temperature": float(T.min()), "heat_through_fixed_faces": float(-flow),
            "heat_in_per_temperature_boundary": per,
            "_grid": {"origin": sy["origin"], "h": sy["h"], "n": sy["n"], "elem_ijk": sy["IJK"], "T": T,
                      "used": sy["used"]}}


def solve_thermal_transient(body, conductivity: float, density: float, specific_heat: float, temperatures: list,
                            heat: list, convection: list, initial: float, duration: float, steps: int = 50,
                            element_size: float | None = None, target_elements: int = 12000) -> dict:
    """Transient conduction from a uniform initial temperature (degC) over `duration` seconds in `steps`
    implicit steps (BDF2 after one backward-Euler step: second order, unconditionally stable), lumped heat capacity rho*c per node. density kg/m^3,
    specific_heat J/(kg K); loads as in solve_thermal. Returns the history of min/max/mean temperature
    and the final field."""
    if not specific_heat or not density:
        raise ValueError("the material needs a density and a specific heat for a transient study")
    if duration <= 0 or steps < 1:
        raise ValueError("duration must be positive and steps at least 1")
    sy = _thermal_system(body, conductivity, temperatures, heat, convection, element_size, target_elements)
    Kg, rhs, fixed, nn = sy["K"], sy["rhs"], sy["fixed"], sy["nn"]
    from scipy.sparse import diags
    C = density * 1e-9 * specific_heat * sy["vnode"]  # J/K per node
    dt = duration / steps
    T = np.full(nn, float(initial))
    fd = np.array(sorted(fixed), int)
    T[fd] = [fixed[c] for c in fd]
    free = np.setdiff1d(np.arange(nn), fd)
    # first step backward Euler, then BDF2 (second order, also unconditionally stable)
    lu1 = _sym_lu((diags(C / dt) + Kg)[free][:, free].tocsc())
    lu2 = _sym_lu((diags(1.5 * C / dt) + Kg)[free][:, free].tocsc()) if steps > 1 else None
    Kfd = Kg[free][:, fd] if len(fd) else None
    w = sy["vnode"] / sy["vnode"].sum()
    hist = [{"time": 0.0, "max": float(T.max()), "min": float(T.min()), "mean": float(w @ T)}]
    Tprev = None
    for i in range(1, steps + 1):
        cf = C[free] / dt
        b = (cf * T[free] if Tprev is None else cf * (2.0 * T[free] - 0.5 * Tprev)) + rhs[free]
        if Kfd is not None:
            b -= Kfd @ T[fd]
        Tprev = T[free].copy()
        T[free] = (lu1 if i == 1 else lu2).solve(b)
        hist.append({"time": i * dt, "max": float(T.max()), "min": float(T.min()), "mean": float(w @ T)})
    if not np.all(np.isfinite(T)):
        raise ValueError("transient thermal solution diverged")
    return {"element_size": sy["h"], "elements": sy["elements"], "nodes": int(nn), "time_step": dt,
            "max_temperature": float(T.max()), "min_temperature": float(T.min()), "history": hist,
            "_grid": {"origin": sy["origin"], "h": sy["h"], "n": sy["n"], "elem_ijk": sy["IJK"], "T": T,
                      "used": sy["used"]}}


def map_temperature(result: dict, mesh: dict) -> dict:
    """Trilinearly interpolated temperature at every display-mesh vertex."""
    g = result["_grid"]
    if g.get("kind") == "tet":
        from openswx.analysis.fea_tet import map_to_mesh as tet_map
        return {"temperature": tet_map(g, mesh, key="T")["stress"]}
    origin, h, n, used, T = g["origin"], g["h"], g["n"], g["used"], g["T"]
    eidx = -np.ones(n, int)
    eidx[tuple(g["elem_ijk"].T)] = np.arange(len(g["elem_ijk"]))
    shifts = np.array([(a, b, c) for a in (-1, 0, 1) for b in (-1, 0, 1) for c in (-1, 0, 1)])
    corners = np.array([(0, 0, 0), (1, 0, 0), (0, 1, 0), (1, 1, 0), (0, 0, 1), (1, 0, 1), (0, 1, 1), (1, 1, 1)])
    out = {}
    for f in mesh["faces"]:
        v = np.asarray(f["v"], float).reshape(-1, 3)
        rel = (v - origin) / h
        ijk = np.clip(np.floor(rel).astype(int), 0, n - 1)
        e = eidx[ijk[:, 0], ijk[:, 1], ijk[:, 2]]
        for q in np.nonzero(e < 0)[0]:
            cand = np.clip(ijk[q] + shifts, 0, n - 1)
            ce = eidx[cand[:, 0], cand[:, 1], cand[:, 2]]
            ok = ce >= 0
            if ok.any():
                kq = int(np.argmin(((cand[ok] + 0.5 - rel[q]) ** 2).sum(axis=1)))
                ijk[q], e[q] = cand[ok][kq], ce[ok][kq]
        t = np.clip(rel - ijk, 0, 1)
        val = np.zeros(len(v))
        for oa, ob, oc in corners:
            w = np.where(oa, t[:, 0], 1 - t[:, 0]) * np.where(ob, t[:, 1], 1 - t[:, 1]) * np.where(oc, t[:, 2], 1 - t[:, 2])
            node = ((ijk[:, 0] + oa) * (n[1] + 1) + ijk[:, 1] + ob) * (n[2] + 1) + ijk[:, 2] + oc
            val += w * T[np.clip(np.searchsorted(used, node), 0, len(used) - 1)]
        out[f["id"]] = np.round(np.where(e >= 0, val, np.nan if False else val), 4).tolist()
    return {"temperature": out}
