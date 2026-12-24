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


def _rigid(coords: np.ndarray, body: np.ndarray, n: int) -> tuple[np.ndarray, float]:
    """The motions of n rigid bodies as columns of (3 nodes, 6 n): along x, y, z and round them, for each body. Also the
    size of the model: rotations are in units of it, to compare with translations."""
    x = coords - coords.mean(axis=0)
    size = float(np.abs(x).max()) or 1.0
    x = x / size
    R = np.zeros((len(coords), 3, 6 * n))
    for q in range(n):
        own, c = body == q, 6 * q
        R[own, :, c:c + 3] = np.eye(3)
        X, Y, Z = x[own].T
        R[own, 1, c + 3], R[own, 2, c + 3] = -Z, Y
        R[own, 2, c + 4], R[own, 0, c + 4] = -X, Z
        R[own, 0, c + 5], R[own, 1, c + 5] = -Y, X
    return R.reshape(-1, 6 * n), size


def _spring_rates(tie: dict, coords: np.ndarray, body: np.ndarray, n: int, size: float) -> np.ndarray:
    """How fast a connector's springs stretch with the bodies' rigid motions (6 n), each at one place halfway between its
    ends. The solver's springs join nodes some way apart, and turning two bodies together stretches those: as if a hand
    held them up. A real connector turns with the bodies, and does not keep the pair of them from tipping."""
    rows = []
    x = (tie["at"] - coords.mean(axis=0)) / size
    for way in tie["ways"]:
        row = np.hstack([np.tile(way, (len(x), 1)), np.cross(x, way)])
        out = np.zeros((len(x), n, 6))
        out[np.arange(len(x)), body[tie["a"]]] -= row
        out[np.arange(len(x)), body[tie["b"]]] += row
        rows.append(out.reshape(len(x), -1))
    return np.concatenate(rows)


def _unresisted(flat: np.ndarray, fixed, ties: list, B=None) -> np.ndarray:
    """The rigid motions that neither the fixed nodes, the connectors nor the contacts B (taken to hold both ways) resist.
    ties: of each connector its matrix, or its _spring_rates()."""
    dofs = 3 * np.asarray(sorted(fixed), int)[:, None] + np.arange(3)
    f = flat[dofs.ravel()]
    Q = f.T @ f / max(1, len(dofs))
    for K in ties:
        Q += K.T @ K / len(K) if isinstance(K, np.ndarray) else flat.T @ (K @ flat)
    if B is not None and B.shape[0]:
        g = B @ flat
        Q += g.T @ g / len(g)
    w, v = np.linalg.eigh((Q + Q.T) / 2)
    return v[:, w < 1e-9 * w[-1]]


def _way(motion: np.ndarray, coords: np.ndarray, body: np.ndarray, size: float) -> tuple[int, np.ndarray, bool]:
    """Of a rigid motion: the body that moves most, the way its middle goes, and whether it turns more than it slides."""
    each = motion.reshape(-1, 6)
    q = int(np.argmax(np.linalg.norm(each, axis=1)))
    middle = (coords[body == q].mean(axis=0) - coords.mean(axis=0)) / size
    t = each[q, :3] + np.cross(each[q, 3:], middle)
    return q, t, bool(np.linalg.norm(each[q, 3:]) > 0.3 * np.linalg.norm(t))


def _own_frames(coords: np.ndarray, body: np.ndarray, n: int, size: float) -> tuple[np.ndarray, list, np.ndarray]:
    """For each body, how fast its middle goes and how fast it turns over its own length (half the diagonal of its box) in
    a rigid motion, as a matrix (6 n, 6 n); also the middles and the lengths. What works on these is a net force and a
    net moment over that length: the same for a small body on a large one as alone, in any mesh and any unit."""
    own, middles, lengths = np.zeros((6 * n, 6 * n)), [], np.zeros(n)
    for q in range(n):
        lo, hi = coords[body == q].min(axis=0), coords[body == q].max(axis=0)
        middles.append(0.5 * (lo + hi))
        lengths[q] = 0.5 * np.linalg.norm(hi - lo) or size
        x, y, z = (middles[q] - coords.mean(axis=0)) / size
        c = 6 * q
        own[c:c + 3, c:c + 3] = np.eye(3)
        own[c:c + 3, c + 3:c + 6] = [[0, z, -y], [-z, 0, x], [y, -x, 0]]
        own[c + 3:c + 6, c + 3:c + 6] = np.eye(3) * lengths[q] / size
    return own, middles, lengths


SIDEWAYS, TIPPING = 1e-5, 1e-6  # the part of its load that may push a body a way nothing holds, and that may tip it
OFF_MIDDLE = 0.01  # of an element: how far off the point it stands on a ball may be loaded, as the mesh places it no better
ROUND_OFF = 1e-10  # of all loads together


def left_over(coords: np.ndarray, body: np.ndarray, names: list, fixed, ties: list, B, F: np.ndarray, rates=None) -> tuple:
    """What the loads do that nothing balances, with each body as a rigid one. The fixed nodes and the connectors hold a
    body both ways, a contact point only pushes: the pushes, none of them a pull, are found that balance the loads best
    (least squares with positive unknowns, Lawson and Hanson), and the remainder is the motion that nothing stops,
    tipping over an edge included. B and rates: as in check_held.

    It is judged for each group of bodies that would move together, against the load on that group alone: a heavy part
    elsewhere excuses nothing. Bodies are of one group when a connector, or a contact that carries load, stands in the
    way of one moving without the other. The load on a group is the sum of the forces on it as arrows, so two that
    oppose each other count as nothing: they press it on nothing. Or it is what its neighbours put through it, half the
    sum of their pushes, for a part that is loaded only by those that stand on it.

    Returns (motions that nothing resists even both ways, as columns of (3 nodes, motions), groups), each group with its
    bodies, its load, the motion (6 n), and what is left over (6 n: force, and moment over the body's length, of each
    body): slides, along those motions, and all."""
    from scipy.optimize import nnls
    n = len(names)
    flat, size = _rigid(coords, body, n)
    still = flat @ _unresisted(flat, fixed, [t["matrix"] for t in ties], B)
    ties = [_spring_rates(t, coords, body, n, size) for t in ties]
    ways = _unresisted(flat, fixed, ties)
    if not ways.shape[1]:
        return still, []
    own = _own_frames(coords, body, n, size)[0]
    W = own @ ways
    ways = ways @ np.linalg.inv(np.linalg.cholesky(W.T @ W)).T
    left = ways.T @ (flat.T @ F)
    loose = _unresisted(flat, fixed, ties, B)
    free = np.linalg.qr(np.linalg.lstsq(ways, loose, rcond=None)[0])[0]
    slides = own @ ways @ (free @ (free.T @ left))
    contact = B is not None and B.shape[0] > 0
    G, push = np.zeros((0, 6 * n)), np.zeros(0)
    if contact:
        G = B @ flat if rates is None else rates
        A = ways.T @ G.T
        push = nnls(A, -left, maxiter=max(300, 10 * A.shape[1]))[0]
        left = left + A @ push
        G, push = G[push > 0], push[push > 0]
    motion = ways @ left
    each = [np.where(np.arange(6 * n) // 6 == q, motion, 0.0) for q in range(n)]
    speed = [np.linalg.norm(own @ m) for m in each]
    at = np.linalg.norm(G.reshape(len(G), n, 6)[:, :, :3], axis=2) > 1e-6  # which bodies each push is between
    joined = np.eye(n, dtype=bool)
    for q in range(n):
        if speed[q] <= 1e-9 * max(speed):
            continue
        for row in at[(np.abs(G @ each[q]) > 1e-3 * speed[q]) & at[:, q]]:
            joined[q, row] = True
        for T in ties:
            if np.linalg.norm(T @ each[q]) > 1e-3 * speed[q]:
                joined[q, np.abs(T).reshape(len(T), n, 6).max(axis=(0, 2)) > 0] = True
    held = np.array([np.linalg.norm(ways[6 * q:6 * q + 6]) < 1e-9 for q in range(n)])
    joined[held], joined[:, held] = False, False
    from scipy.sparse.csgraph import connected_components
    kind = connected_components(joined, directed=False)[1]
    loads = np.array([F.reshape(-1, 3)[body == q].sum(axis=0) for q in range(n)])
    all_left = own @ motion
    groups = []
    for g in np.unique(kind[~held]):
        mine = np.nonzero((kind == g) & ~held)[0]
        pushes = 0.0
        for q in np.setdiff1d(np.arange(n), mine):
            between = at[:, q] & at[:, mine].any(axis=1)
            pushes += np.linalg.norm(push[between] @ G[between][:, 6 * q:6 * q + 3])
        only = np.isin(np.arange(6 * n) // 6, mine)
        groups.append({"bodies": mine, "load": max(float(np.linalg.norm(loads[mine].sum(axis=0))), 0.5 * float(pushes)),
                       "motion": np.where(only, motion, 0.0), "slides": np.where(only, slides, 0.0),
                       "all": np.where(only, all_left, 0.0), "size": size, "free": ways @ free, "own": own})
    return still, groups


def _off_axis(group: dict, left: np.ndarray, motion: np.ndarray) -> float:
    """How far a group's load passes from the axis that a motion turns it round (mm): the work of what is left over on the
    motion, over how much it turns and the load."""
    turn = np.linalg.norm(motion.reshape(-1, 6)[:, 3:], axis=1).max() / group["size"]
    return float(left @ left) / (turn * group["load"]) if turn * group["load"] > 0 else math.inf


def _take_off(F: np.ndarray, coords: np.ndarray, body: np.ndarray, n: int, left: np.ndarray, size: float) -> np.ndarray:
    """The loads without a net force and moment on each body, (6 n) as left_over gives them. It is taken off where the body
    is loaded, by how much: spread over the few nodes that happen to be held it made peaks of 30,000 MPa."""
    _own, middles, lengths = _own_frames(coords, body, n, size)
    F = F.copy()
    for q in range(n):
        want = left[6 * q:6 * q + 6]
        if not want.any():
            continue
        nodes = np.nonzero(body == q)[0]
        x = (coords[nodes] - middles[q]) / lengths[q]
        J = np.zeros((len(nodes), 3, 6))
        J[:, :, :3] = np.eye(3)
        for k in range(3):
            J[:, :, 3 + k] = np.cross(np.eye(3)[k], x)
        load = np.linalg.norm(F.reshape(-1, 3)[nodes], axis=1)
        for w in (load, np.ones(len(nodes))):  # (a body with no load of its own: over all of it)
            if not w.any():
                continue
            Q = np.einsum("i,ikp,ikr->pr", w / w.sum(), J, J)
            z = np.linalg.lstsq(Q, want, rcond=1e-9)[0]
            if np.linalg.norm(Q @ z - want) <= 1e-6 * np.linalg.norm(want):
                F.reshape(-1, 3)[nodes] -= (w / w.sum())[:, None] * (J @ z)
                break
    return F


def check_held(coords: np.ndarray, body: np.ndarray, names: list, fixed, ties: list, B, F: np.ndarray, tol: float | None = None,
               rates=None, miss: float = 0.0) -> tuple[np.ndarray, np.ndarray]:
    """Refuse a study when the loads can move one of its bodies freely: such a motion has no answer (the solver's would
    be round-off, 1e11 mm say). See left_over() for how that is found. body: the body of each node, numbered as names.
    ties: the connectors, see unit_ties(). B: how fast each contact point opens with the nodes'
    displacements (None: no contact); rates: the same for the bodies' rigid motions, where it is not B's.

    Left over may be, of the load on the bodies that would move: SIDEWAYS along a motion that nothing resists even both
    ways, such as a block sliding on a plate. A force typed with two decimals is off by up to 0.005 N in each direction,
    0.0087 N in all, which is that part of 1000 N, and the least friction would hold it. And TIPPING of what has to be
    held by pushing: the solver has only weak springs for that, and a part past an edge has to be refused, so it is as
    little as the places of the contact points allow (1e-5 mm on a 20 mm block). tol: one number for both instead. miss:
    how far (mm) the load may pass from the axis it would turn a body round.

    Returns the motions that nothing resists and no load pushes, as the columns of (3 nodes, motions), for the solver
    has to choose among them, see settled(); and the loads without what was left over along those."""
    loose, groups = left_over(coords, body, names, fixed, ties, B, F, rates)
    noise = ROUND_OFF * np.linalg.norm(F.reshape(-1, 3), axis=1).sum()
    for g in groups:
        slides, rest = np.linalg.norm(g["slides"]), np.linalg.norm(g["all"] - g["slides"])
        if slides <= (tol or SIDEWAYS) * g["load"] + noise and rest <= (tol or TIPPING) * g["load"] + noise:
            continue
        if miss and _off_axis(g, g["all"], g["motion"]) <= miss:
            continue
        q, t, turns = _way(g["motion"], coords, body, g["size"])
        how = ("turn or tip over" if turns else
               "slide along [" + ", ".join(f"{c + 0.0:.2g}" for c in np.round(t / np.linalg.norm(t), 6)) + "]")
        raise ValueError(f"{names[q]} is not held: the loads make it {how}, and no fixture, connector or closed contact stops "
                         "that (contact is frictionless and only pushes): add a fixture or a connector")
    if not groups or tol:
        return loose, F
    return loose, _take_off(F, coords, body, len(names), sum(g["slides"] for g in groups), groups[0]["size"])


def balanced(coords: np.ndarray, body: np.ndarray, names: list, fixed, ties: list, B, F: np.ndarray, miss: float) -> np.ndarray:
    """The loads, put straight above the points B that touch first where they miss them by less than that (mm). A ball
    stands on one point, and it would roll until another one touched. A moment does it, so the force stays as it is."""
    for g in left_over(coords, body, names, fixed, ties, B, F)[1]:
        own, free, n = g["own"], g["free"], len(names)
        motion = free @ (free.T @ (own.T @ g["slides"]))
        if not g["slides"].any() or not _way(motion, coords, body, g["size"])[2] or _off_axis(g, g["slides"], motion) > miss:
            continue
        turns = np.concatenate([np.arange(6 * q + 3, 6 * q + 6) for q in g["bodies"]])
        left = np.zeros(6 * n)
        left[turns] = np.linalg.lstsq((own @ free)[turns].T, (own @ free).T @ g["slides"], rcond=1e-6)[0]
        F = _take_off(F, coords, body, n, left, g["size"])
    return F


def unit_ties(con: dict, ax: np.ndarray, places: tuple, matrix) -> list:
    """A connector for check_held, once along its axis and once across, where it has any stiffness that way: its matrix at
    1 N/mm (a soft spring holds a body as surely as a stiff one, it only gives more), matrix(connector), and its springs:
    places (points halfway along them, a node of the body at each end) and the ways they hold."""
    e1 = np.cross(ax, np.eye(3)[int(np.argmin(np.abs(ax)))])
    e1 /= np.linalg.norm(e1)
    return [{"matrix": matrix({**con, "kn": along, "kt": across, "preload": 0.0}), "at": places[0], "a": places[1], "b": places[2], "ways": ways}
            for along, across, k, ways in ((1.0, 0.0, con["kn"], [ax]), (0.0, 1.0, con["kt"], [e1, np.cross(ax, e1)])) if k > 0]


def settled(free: np.ndarray, loose: np.ndarray) -> np.ndarray:
    """The unknowns to solve for when the model has loose motions (check_held): without friction a block pressed on a
    plate may as well lie anywhere on it, the matrix is singular, and what came out sideways was round-off. As many
    unknowns are left out (held at zero) as there are motions, the ones that pin them best. Nothing pushes those
    ways, so this holds no load; at_rest() then takes the motion out of the answer."""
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


def contact_points(con: dict, h: float) -> dict:
    """The places where the two faces of a contact lie over each other, seen along its axis, half an element apart:
    a grid, the outlines (their corners decide when a part tips over the edge) and, on a curved face, the crests, where
    it touches first. Nothing is taken beyond the edge of either face, and the places do not depend on which face comes
    first. Returns ax, the points on each face (a, b), the gap between them (negative where they overlap), the angle in
    degrees between the faces there, the normal of the round face (turn), and the area each stands for."""
    from build123d import Plane
    ax = contact_axis(con)
    line = ax if tuple(np.round(ax, 9)) > (0, 0, 0) else -ax  # (one frame for either order)
    ways = []
    for f in (con["a"], con["b"]):  # along the longest straight edge across the axis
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
    boxes = [flat.to_local_coords(f).bounding_box() for f in (con["a"], con["b"])]
    lo = np.max([[b.min.X, b.min.Y] for b in boxes], axis=0)
    hi = np.min([[b.max.X, b.max.Y] for b in boxes], axis=0)
    none = {"ax": ax, "a": np.zeros((0, 3)), "b": np.zeros((0, 3)), "gap": np.zeros(0), "angle": np.zeros(0), "turn": np.zeros((0, 3)), "area": h * h / 4}
    if (hi - lo < -1e-6).any():
        return none
    size = np.maximum(hi - lo, 0)
    n = np.maximum(4, np.ceil(size / (h / 2) - 1e-6)).astype(int)
    while np.prod(n + 1) > 6000:
        n = np.maximum(4, n * 0.8).astype(int)
    inset = np.minimum(1e-5, size / 4)
    us, vs = (np.linspace(lo[c] + inset[c], hi[c] - inset[c], n[c] + 1) for c in (0, 1))
    step = float(max(size / n))

    round_b = con["b"].geom_type.name != "PLANE"

    def meet(uv):
        """[(uv, height on a, height on b, gap, angle, normal)] of the places where the faces look at each other; the normal
        is the round face's, if there is one, and points as ax does."""
        if not len(uv):
            return []
        at = np.asarray(uv, float) @ frame[:2]
        out = []
        for p, ha, hb in zip(uv, crossings(con["a"], ax, at), crossings(con["b"], ax, at)):
            pairs = [(tb - ta, ta, tb, na, nb) for ta, na in ha for tb, nb in hb if na @ ax > 1e-3 and nb @ ax < -1e-3]
            if pairs:
                g, ta, tb, na, nb = min(pairs, key=lambda c: abs(c[0]))
                out.append((p, ta, tb, g, math.degrees(math.acos(max(-1.0, min(1.0, -(na @ nb))))), -nb if round_b else na))
            else:
                out.append(None)
        return out
    edge = []
    for f in (con["a"], con["b"]):
        for e in f.edges():
            k = max(4, math.ceil(e.length / (h / 2)))
            edge += [frame[:2] @ np.array([*e.position_at(t)]) for t in np.linspace(0, 1, k + 1)]
    edge = np.unique(np.round([p for p in edge if ((p > lo - 1e-5) & (p < hi + 1e-5)).all()] or np.zeros((0, 2)), 5), axis=0)
    got = [c for c in meet(edge) if c] if len(edge) else []
    from scipy.spatial import cKDTree
    grid = np.array([(u, v) for u in us for v in vs])
    on_grid = meet(grid)
    beside = cKDTree(np.array([c[0] for c in got])).query(grid)[0] if got else np.full(len(grid), np.inf)
    got += [c for c, d in zip(on_grid, beside) if c and d > step / 4]
    if any(f.geom_type.name != "PLANE" for f in (con["a"], con["b"])):
        high = np.array([c[3] if c else np.nan for c in on_grid]).reshape(len(us), len(vs))
        gap = lambda u, v: next((c[3] for c in meet([np.array([u, v])]) if c), math.nan)  # noqa: E731
        crests = []
        for i in range(len(us)):
            for j in range(len(vs)):
                g = high[i, j]
                if 0 < i < len(us) - 1 and g <= high[i - 1, j] and g <= high[i + 1, j] and g < max(high[i - 1, j], high[i + 1, j]) - 1e-9:
                    crests.append((_lowest(lambda u, v=vs[j]: gap(u, v), us[i - 1], us[i], us[i + 1]), vs[j]))
                if 0 < j < len(vs) - 1 and g <= high[i, j - 1] and g <= high[i, j + 1] and g < max(high[i, j - 1], high[i, j + 1]) - 1e-9:
                    crests.append((us[i], _lowest(lambda v, u=us[i]: gap(u, v), vs[j - 1], vs[j], vs[j + 1])))
        found = [c for c in meet([np.array(c) for c in crests]) if c]
        if found:  # and the lowest of all: down each way in turn from the lowest crest
            u, v = min(found, key=lambda c: c[3])[0]
            for _ in range(4):
                u = _lowest(lambda c: gap(c, v), u - step / 2, u, u + step / 2)
                v = _lowest(lambda c: gap(u, c), v - step / 2, v, v + step / 2)
            found += [c for c in meet([np.array([u, v])]) if c]
            crests = np.array([c[0] for c in found])
            got = [c for c in got if np.linalg.norm(crests - c[0], axis=1).min() > step / 20] + found
    if not got:
        return none
    base = np.array([c[0] for c in got]) @ frame[:2]
    ta, tb, g, angle = (np.array([c[k] for c in got]) for k in (1, 2, 3, 4))
    turn = np.array([c[5] for c in got])
    return {"ax": ax, "a": base + ta[:, None] * ax, "b": base + tb[:, None] * ax, "gap": g, "angle": angle, "turn": turn,
            "area": max(float(np.prod(size / n)), h * h / 16)}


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


def contacts_of(contacts: list, solids: list, h: float, E: float, nn: int, shapes) -> dict:
    """The contacts as equations: B, how fast each contact point opens with the nodes' displacements (points, 3 nodes),
    the gap of each, its stiffness when closed (N/mm: a layer ten times as stiff as an element) and which contact it is
    of; for a round face on a flat one also what rolls_away() needs. shapes(face, points, ax) -> (nodes, weights) of the
    points in the mesh of the face's body, one row each. Contacts whose faces cannot press on each other are refused."""
    from scipy.sparse import csr_matrix
    rows, cols, vals, gaps, stiff, of = [], [], [], [], [], []
    rollers, places = [], []
    exact = {"turn": [], "ax": [], "at": [], "node_a": [], "node_b": []}
    n = 0
    for k, con in enumerate(contacts):
        c = contact_points(con, h)
        name = con.get("name") or f"contact {k + 1}"
        if not len(c["gap"]):
            raise ValueError(f"{name}: no part of the two faces lies over the other and looks at it, so they cannot press on each "
                             "other: pick the two faces that touch")
        if look_away(c, con, solids):
            raise ValueError(f"{name}: the two faces look away from each other, one on the far side of each body, so they cannot "
                             "press on each other: pick the two faces that touch")
        first = first_touch({**c, "of": np.zeros(len(c["gap"]), int)}, h)
        angle = c["angle"][first].min()
        if angle > ONE_WAY:
            raise ValueError(f"{name}: where the two faces first touch they are {angle:.0f} degrees off each other, an edge against a "
                             f"face, and contact here pushes along one direction only (up to {ONE_WAY:.0f} degrees): turn a part so "
                             "that the faces meet flat, or put the contact on faces that do")
        for face, points, sgn in ((con["b"], c["b"], 1.0), (con["a"], c["a"], -1.0)):
            nodes, w = shapes(face, points, c["ax"])
            places.append((k, int(nodes[0, 0]), points))
            row = np.repeat(n + np.arange(len(points)), nodes.shape[1])
            for d in range(3):
                rows.append(row)
                cols.append(3 * nodes.ravel() + d)
                vals.append(sgn * w.ravel() * c["ax"][d])
        flat = [con[f].geom_type.name == "PLANE" for f in "ab"]
        off = c["turn"] - (c["turn"] @ c["ax"])[:, None] * c["ax"]
        lean = np.linalg.norm(off, axis=1)
        if flat[0] != flat[1] and (lean > 0.01).any():
            which, up = ("b", 1.0) if flat[0] else ("a", -1.0)
            touch = c[which][first].mean(axis=0)
            far = np.abs(((c[which] - touch) * off).sum(axis=1))[lean > 0.01] / lean[lean > 0.01] ** 2
            rollers.append({"of": k, "touch": touch, "up": up * c["ax"], "radius": float(np.median(far)),
                            "node": next(node for j, node, p in reversed(places) if p is c[which])})
        many = len(c["gap"])
        exact["turn"].append(c["turn"])
        exact["ax"].append(np.tile(c["ax"], (many, 1)))
        exact["at"].append(c["a" if flat[1] else "b"])  # (on the round face, if there is one)
        for i, f in ((-2, "node_b"), (-1, "node_a")):
            exact[f].append(np.full(many, places[i][1]))
        n += many
        gaps.append(c["gap"])
        stiff.append(np.full(len(c["gap"]), 10 * E / h * c["area"]))
        of.append(np.full(len(c["gap"]), k))
    B = csr_matrix((np.concatenate(vals), (np.concatenate(rows), np.concatenate(cols))), shape=(n, 3 * nn))
    return {"B": B, **{key: np.concatenate(v) for key, v in exact.items()}, "rollers": rollers, "places": places,
            "gap": np.concatenate(gaps), "k": np.concatenate(stiff), "of": np.concatenate(of)}


def first_touch(con: dict, h: float) -> np.ndarray:
    """Which of the contact points touch first in their contact."""
    least = np.full(int(con["of"].max()) + 1, np.inf)
    np.minimum.at(least, con["of"], con["gap"])
    return con["gap"] <= least[con["of"]] + 1e-6 * h


def rolls_away(con: dict, coords: np.ndarray, body: np.ndarray, F: np.ndarray):
    """How fast each contact point opens with the bodies' rigid motions (as in _rigid), with the push of a round face on a
    flat one along the round face's own normal, where the load on that body acts higher above the plate than the middle
    of the curve; None if there is no such place. A shaft or a ball turns freely about that middle: on the axis of the
    contact alone its rim would seem to lift it, and stop it from rolling. A foot with a wide curve and a low load rocks
    until it stands under the load, and is left as it is."""
    use = np.zeros(len(con["gap"]), bool)
    load = np.linalg.norm(F.reshape(-1, 3), axis=1)
    for r in con["rollers"]:
        mine = np.nonzero(con["of"] == r["of"])[0]
        q = body[r["node"]]
        own = (body == q) & (load > 0)
        heights = [np.average((coords[own] - r["touch"]) @ r["up"], weights=load[own])] if own.any() else []
        heights += [float(((p - r["touch"]) @ r["up"]).max()) for k, node, p in con["places"]
                    if k != r["of"] and body[node] == q]
        down = -(F.reshape(-1, 3)[own] @ r["up"]) @ ((coords[own] - r["touch"]) @ r["up"] - r["radius"])  # (> 0: rolls on)
        if heights and (max(heights) > r["radius"] or down > 0):
            use[mine] = True
    if not use.any():
        return None
    way = np.where(use[:, None], con["turn"], con["ax"])
    size = float(np.abs(coords - coords.mean(axis=0)).max()) or 1.0
    x = (con["at"] - coords.mean(axis=0)) / size
    row = np.hstack([way, np.cross(x, way)])
    out = np.zeros((len(row), int(body.max()) + 1, 6))
    for side, sgn in (("a", -1.0), ("b", 1.0)):
        out[np.arange(len(row)), body[con["node_" + side]]] += sgn * row
    return out.reshape(len(row), -1)


CONTACT_STEPS = 200


def close_contact(K, F: np.ndarray, free: np.ndarray, con: dict, soft: float, factor) -> tuple:
    """The displacements with the contact points as springs that only push, by Newton's method: solve with the points
    that are closed now, then with those that are closed after it. Where that goes round in circles, go each way only as
    far as the energy falls: it is convex, so this settles. Weak springs (soft) keep a separated body from drifting on the
    way. factor: a matrix -> a solver. Returns (displacements, which points are closed, stiffness, steps)."""
    from scipy.sparse import diags
    B, gap, k = con["B"], con["gap"], con["k"]
    base = (K + soft * (B.T @ B)).tocsr()
    U = np.zeros(len(F))
    closed = np.zeros(len(gap), bool)  # (first whether the loads just part them, then from the points that touch)
    best, seen, plain = (0.5 * (k * np.minimum(gap, 0) ** 2).sum(), U), set(), True
    small = 1e-9 * np.linalg.norm(F.reshape(-1, 3), axis=1).sum()
    for it in range(1, CONTACT_STEPS + 1):
        C = B[closed]
        Kt = (base + C.T @ diags(k[closed]) @ C).tocsr()
        new = np.zeros(len(F))
        new[free] = factor(Kt[free][:, free].tocsc()).solve((F - C.T @ (k[closed] * gap[closed]))[free])
        sep = gap + B @ new
        wrong = (sep <= 0) != closed
        off, on = (np.bincount(con["of"], k * np.abs(sep) * w) for w in (wrong, closed & ~wrong))
        if (off <= 1e-6 * on + small).all():  # (each contact by the force it carries itself)
            return new, closed, Kt, it
        if plain:
            seen.add(closed.tobytes())
            energy = 0.5 * new @ (base @ new) - F @ new + 0.5 * (k * np.minimum(sep, 0) ** 2).sum()
            best = min(best, (energy, new), key=lambda c: c[0])
            closed, U = gap <= 1e-9 if it == 1 and (gap <= 1e-9).any() else sep <= 0, best[1]
            if closed.tobytes() in seen:
                plain, closed = False, gap + B @ U <= 1e-12
            continue
        d = new - U
        s0, ds = gap + B @ U, B @ d
        a0, a1 = d @ (base @ U - F), d @ (base @ d)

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
    from scipy.sparse import block_diag
    h = float(element_size) if element_size else (body.volume / target_elements) ** (1 / 3)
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
        that the body barely enters is too soft to be pushed on: the nearest one that is filled is carried on there."""
        from scipy.spatial import cKDTree
        q = body_of(face, solids)
        m, at = subs[q], lookup[q]
        x = (points - m["origin"]) / h
        filled = m["fr"] >= min(0.25, m["fr"].max())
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
                rho_scale=cat("rho_scale"), nu=cat("nu"), region=cat("region"), Kg=block_diag([m["Kg"] for m in subs]).tocsr(), origin=subs[0]["origin"],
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
    h = float(element_size) if element_size else (body.volume / target_elements) ** (1 / 3)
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
    Kall = np.empty((len(I), 24, 24))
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
        Kall[cut] += np.eye(24)[None] * (1e-8 * np.trace(Ke) / 24) * (fr[cut] < 0.05)[:, None, None]  # stabilise slivers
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
                edofs=edofs, fr=fr, scale=scale, rho_scale=rho_scale, nu=nus, region=region, Kg=Kg, origin=origin, n=n, nodes_near=nodes_near,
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
    F = np.zeros(3 * nn)
    adj = np.bincount(conn.ravel(), minlength=nn).astype(float)  # tributary weight: elements sharing the node
    for face, force in loads:
        nodes = nodes_near(face)
        if not nodes:
            raise ValueError("no mesh nodes found on a loaded face; reduce element_size")
        w = adj[nodes] / adj[nodes].sum()
        if m.get("parts"):  # whether a part tips depends on where its load is: at the middle of the face, not of its nodes
            from build123d import CenterOf
            off = coords[nodes] - w @ coords[nodes]
            miss = np.array([*face.center(CenterOf.MASS)]) - w @ coords[nodes]
            w = w * (1 + off @ (np.linalg.pinv(off.T @ (w[:, None] * off), rcond=1e-9) @ miss))
        for c, wc in zip(nodes, w):
            F[3 * c: 3 * c + 3] += np.asarray(force, float) * wc
    ties = []
    contacts = [c for c in connectors or [] if c.get("contact")]
    for con in connectors or []:  # spring / bolt connectors between faces of separate bodies
        if con.get("contact"):
            continue
        na, nb = nodes_near(con["a"]), nodes_near(con["b"])
        if not na or not nb:
            raise ValueError("no mesh nodes on a connector face; reduce element_size")
        ax = np.asarray(con.get("axis") if con.get("axis") is not None else [1.0, 0.0, 0.0], float)
        ax = ax / np.linalg.norm(ax)
        Pp = np.eye(3) - np.outer(ax, ax)
        cb = coords[nb]
        tied = []
        for i in na:  # pair with the nearest node of b measured across the axis (bolts: same radial position)
            dvec = cb - coords[i]
            tied.append((i, nb[int(np.argmin(np.linalg.norm(dvec @ Pp, axis=1) + 1e-6 * np.linalg.norm(dvec, axis=1)))]))

        def matrix(c, tied=tied, along=np.outer(ax, ax), across=Pp):
            return _tie_matrix(tied, (c["kn"] * along + c["kt"] * across) / len(tied), nn)
        Kg = Kg + matrix(con)
        if m.get("parts"):
            i, j = np.array(tied).T
            ties += unit_ties(con, ax, (0.5 * (coords[i] + coords[j]), i, j), matrix)
        if con.get("preload"):  # bolt pretension: equal and opposite clamping forces along the axis
            wa, wb = adj[na] / adj[na].sum(), adj[nb] / adj[nb].sum()
            sgn = np.sign(np.dot(coords[nb].mean(0) - coords[na].mean(0), ax)) or 1.0
            for c, wc in zip(na, wa):
                F[3 * c: 3 * c + 3] += ax * sgn * con["preload"] * wc
            for c, wc in zip(nb, wb):
                F[3 * c: 3 * c + 3] -= ax * sgn * con["preload"] * wc
    fdofs = np.array(sorted(3 * c + d for c in fixed for d in range(3)))
    free = np.setdiff1d(np.arange(3 * nn), fdofs)
    U = np.zeros(3 * nn)

    of = np.repeat(np.arange(len(m["parts"])), [p["nn"] for p in m["parts"]]) if m.get("parts") else pieces(conn, nn)
    at = np.full(nn, -1)
    at[conn] = m["region"][:, None]
    bodies = (coords, of, body_names(of, at, yields), fixed, ties)
    if contacts:
        con = contacts_of(contacts, list(body.solids()), h, E, nn, m["shapes"])
        return _solve_contact(m, Kg, F, free, fdofs, con, bodies, E, material, yields)
    loose, F = check_held(*bodies, None, F)
    free = settled(free, loose)
    Kff = Kg[free][:, free]
    if len(free) <= 90000:  # direct: symmetric minimum-degree ordering is ~10x faster than the default here
        from scipy.sparse.linalg import splu
        A = Kff.tocsc()
        A = (A + A.T) * 0.5  # exact symmetry (condensed cut cells carry round-off asymmetry)
        lu = splu(A.tocsc(), permc_spec="MMD_AT_PLUS_A", diag_pivot_thresh=0.0, options={"SymmetricMode": True})
        U[free] = lu.solve(F[free])
    else:  # large models: Jacobi-preconditioned CG keeps memory bounded
        from scipy.sparse import diags
        from scipy.sparse.linalg import cg
        sol, info = cg(Kff.tocsr(), F[free], M=diags(1 / Kff.diagonal()), rtol=1e-9, maxiter=50000)
        if info != 0:
            raise ValueError("the iterative solver did not converge; check fixtures (rigid-body motion?)")
        U[free] = sol
    if not np.all(np.isfinite(U)):
        raise ValueError("the model is not fully restrained (rigid-body motion): add fixtures")
    U = at_rest(U, loose, fdofs)
    reaction = (Kg @ U - F)[fdofs].reshape(-1, 3).sum(axis=0)
    sig, vm = stresses(m, U, E)
    disp = np.linalg.norm(U.reshape(-1, 3), axis=1)
    return {"element_size": h, "elements": int(mask.sum()), "nodes": int(nn), "dofs": int(len(free)),
            "mesh_volume": float(fr.sum() * h ** 3),
            "max_displacement": float(disp.max()), "max_von_mises": float(vm.max()),
            **strength(material, vm, m["region"], yields), "reaction": reaction.tolist(), "applied": F.reshape(-1, 3).sum(axis=0).tolist(),
            "_materials_at": material_stresses(vm, m["region"], yields),
            "_grid": {"origin": origin, "h": h, "n": n, "mask": mask, "elem_ijk": np.stack([I, J, K], 1),
                      "vm": vm, "U": U.reshape(-1, 3), "used": used, "sig": sig, "sys": m, "free": free,
                      "parts": m.get("parts")}}


def _tie_matrix(tied, k3, nn):
    """The stiffness of springs between node pairs (i, j); k3: the 3 x 3 stiffness of all, or of each."""
    rows, cols, vals = [], [], []
    k3 = np.broadcast_to(np.asarray(k3, float), (len(tied), 3, 3))
    for (i, j), kc in zip(tied, k3):
        if not kc.any():
            continue
        for r_, c_, sg in ((i, i, 1), (j, j, 1), (i, j, -1), (j, i, -1)):
            for d1 in range(3):
                for d2 in range(3):
                    rows.append(3 * r_ + d1)
                    cols.append(3 * c_ + d2)
                    vals.append(sg * kc[d1, d2])
    return coo_matrix((vals, (rows, cols)), shape=(3 * nn, 3 * nn)).tocsr()


def solve_contact(K, F: np.ndarray, free: np.ndarray, fdofs, con: dict, bodies: tuple, E: float, h: float, factor) -> tuple:
    """A study with contact, on either mesh: checked, solved (close_contact) and checked again with only the points that
    are closed in the end. bodies: the first arguments of check_held."""
    loose, F = check_held(*bodies, con["B"], F)
    rates = rolls_away(con, bodies[0], bodies[1], F)
    if rates is not None:
        check_held(*bodies, con["B"], F, rates=rates, miss=OFF_MIDDLE * h)
    F = balanced(*bodies, con["B"][first_touch(con, h)], F, OFF_MIDDLE * h)
    U, closed, Kt, steps = close_contact(K, F, settled(free, loose), con, 1e-6 * E * h / len(con["gap"]), factor)
    check_held(*bodies, con["B"][closed], F, tol=1e-3)
    return at_rest(U, loose, fdofs), closed, Kt, steps


def _solve_contact(m, Kg, F, free, fdofs, con: dict, bodies: tuple, E, material, yields: list | None = None) -> dict:
    """Frictionless no-penetration contact on the voxel mesh: contacts_of() con, bodies as check_held takes them."""
    from scipy.sparse.linalg import splu
    nn, h = m["nn"], m["h"]

    def factor(A):
        return splu(((A + A.T) * 0.5).tocsc(), permc_spec="MMD_AT_PLUS_A", diag_pivot_thresh=0.0, options={"SymmetricMode": True})
    U, active, Kt, steps = solve_contact(Kg, F, free, fdofs, con, bodies, E, h, factor)
    reaction = (Kt @ U - F)[fdofs].reshape(-1, 3).sum(axis=0)
    sig, vm = stresses(m, U, E)
    disp = np.linalg.norm(U.reshape(-1, 3), axis=1)
    return {"element_size": h, "elements": int(m["mask"].sum()), "nodes": int(nn), "dofs": int(len(free)),
            "mesh_volume": float(m["fr"].sum() * h ** 3), "max_displacement": float(disp.max()),
            "max_von_mises": float(vm.max()), **strength(material, vm, m["region"], yields), "reaction": reaction.tolist(), "contact_pairs_closed": int(active.sum()),
            "contact_iterations": steps, "_materials_at": material_stresses(vm, m["region"], yields),
            "_grid": {"origin": m["origin"], "h": h, "n": m["n"], "mask": m["mask"],
                      "elem_ijk": np.stack([m["I"], m["J"], m["K"]], 1), "vm": vm, "U": U.reshape(-1, 3),
                      "used": m["used"], "sig": sig, "sys": m, "free": free, "parts": m.get("parts")}}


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
    if not conductivity:
        raise ValueError("assign a library material (with thermal conductivity) first")
    k = conductivity / 1000.0  # W/(mm K)
    h = float(element_size) if element_size else (body.volume / target_elements) ** (1 / 3)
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
        ha = hc * 1e-6 * face.area * adj[sel] / adj[sel].sum()  # W/(m^2 K) -> W/(mm^2 K)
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
