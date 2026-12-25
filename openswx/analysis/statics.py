"""Whether the parts of a study stand still, by statics, and whether its result balances the loads.

Before a study is solved every body is taken as a rigid one and one question is asked of all of them together: are there
pushes at the contact points (along the contact, never a pull, no friction), forces in the connectors (only the ways
they have stiffness) and reactions at the fixed nodes that balance the loads on every body? It is a linear program, for
scipy's HiGHS. If there are none, the loads tip, roll or slide a part away and the study is refused.

Loads are typed with a few digits, so they may vary a little, by the limits below. A limit is always a part of the
load on the body itself: what other bodies carry, or what squeezes this one from both sides, does not widen it. The
study is then solved with the loads that balance and are nearest to the typed ones.

After the solution the forces on each body are added up again: see Study.check_result().

A body's motion is six numbers: how fast its middle goes along x, y, z and how fast it turns about them, over its own
length (half the diagonal of its box). What works on these is a force and a moment over that length, so a small body on
a large one is judged as it would be alone. Units: mm, N.
"""

from __future__ import annotations

import math
from decimal import Decimal

import numpy as np
from scipy.sparse import csr_matrix
from scipy.sparse.csgraph import connected_components

SIDEWAYS = 1e-5  # how far the load on a body may be off, as a part of it: 0.005 N on each of the axes at 1000 N, typed with
# two decimals, is within that
DECIMALS = 1e-3  # the same for a component typed with few decimals: 1 N along a tilted normal, typed with three, is off by half of that
OFF_LINE = 5e-5  # of an element: how far the load on a body may be beside the line it was typed on
OFF_MIDDLE = 0.01  # of an element: the same for a body that touches with a round face. It stands on a point or a line, and
# a mesh places its load no better
PLACE = 1e-9  # mm: how well the place where two parts touch is known
BESIDE = 2e-5  # of the radius: how far beside it the solver may have the point on a curved face (only for adding up the result)
UNSAID = 1e-3  # of an element: how far of OFF_MIDDLE needs no warning, see Study.only_just(). A mesh may place a centred load so
FAINT = 1e-7  # a part of a unit force or moment that is round-off of the geometry
MOST = 1e3  # times all loads: a force that has to be larger than that to balance them is not there
BALANCED = 1e-7  # of the load on a body: what the statics may leave over, as much as FAINT leaves out
ROUND_OFF = 1e-6  # of the forces on a body: what the solution itself may leave over


def typed_error(value: float, size: float) -> float:
    """How far a component may be off because it was typed with a few decimals: half of the last one, and at most DECIMALS
    of the load's size. That is less than the component itself, so one side load that was typed is never taken for a typing
    error. What is left of two that nearly cancel (100.5 N against 100.4) can be: Study.only_just() then says so. A zero, a
    whole number and a computed number with all its digits are taken as they are."""
    places = -Decimal(repr(float(value))).normalize().as_tuple().exponent
    return max(min(0.5 * 10.0 ** -places, DECIMALS * size) if places > 0 else 0.0, 1e-12 * size)


def outline(points: np.ndarray) -> np.ndarray:
    """Which of the points (n, 2) are corners of the smallest convex outline round all of them (two when they lie on a
    line). A push anywhere inside is a mix of pushes at the corners."""
    size = float(np.ptp(points, axis=0).max()) if len(points) else 0.0
    if size == 0.0:
        return np.arange(min(1, len(points)))
    points = np.round((points - points.min(axis=0)) / size, 9)  # (or round-off puts points on one line in the wrong order)
    order = np.lexsort(points.T[::-1])

    def half(row):
        out = []
        for k in row:
            while len(out) > 1:
                (ax, ay), (bx, by) = points[out[-1]] - points[out[-2]], points[k] - points[out[-1]]
                if ax * by - ay * bx > 1e-12:
                    break
                out.pop()
            out.append(k)
        return out
    return np.unique(half(order) + half(order[::-1]))


class Study:
    """The bodies of a static study with what holds and loads them.

    body: the body of each node, numbered as names. fixed: the fixed nodes. springs: fea.connector_rows() of each
    connector; the solver's stiffness is made of the ones kept in self.springs, see midway(). F: the nodal loads, preloads
    included. typed: the loads as typed, [(body, point, force)]. contact: fea.contacts_of(), or None. h: the element size."""

    def __init__(self, coords, body, names, fixed, springs, F, typed, h, contact=None):
        self.coords, self.body, self.names, self.F, self.h = coords, body, names, F, h
        self.fixed, self.contact, self.warning = np.asarray(sorted(fixed), int), contact, None
        self.n = n = len(names)
        lo, hi = np.full((n, 3), np.inf), np.full((n, 3), -np.inf)
        np.minimum.at(lo, body, coords)
        np.maximum.at(hi, body, coords)
        self.middle, self.length = 0.5 * (lo + hi), 0.5 * np.linalg.norm(hi - lo, axis=1)
        self.flat = self.motions(coords, body)
        self.load, self.gross = np.zeros((n, 3)), np.zeros(n)
        for q, _p, f in typed:
            self.load[q] += f
            self.gross[q] += np.linalg.norm(f)
        self.typed = [t for t in typed if np.linalg.norm(t[2]) > 0]
        rows = 3 * self.fixed[:, None] + np.arange(3)
        self.support = np.zeros((0, 6 * n))
        self.held = np.zeros(n, bool)
        for q in np.unique(body[self.fixed]):
            mine = self.flat[rows[body[self.fixed] == q].ravel()].toarray()
            ways = self.independent(mine)
            self.held[q] = len(ways) == 6
            self.support = np.vstack([self.support, ways])
        self.springs = [self.midway(s) for s in springs]
        self.net = np.linalg.norm(self.load, axis=1)
        joined = [c["bodies"] for c in contact["pairs"]] if contact else []
        joined += [self.body[[s["a"][0], s["b"][0]]] for s in springs if len(s["at"])]
        joined = np.array([p for p in joined if not self.held[p].any()], int).reshape(-1, 2)
        self.group = connected_components(csr_matrix((np.ones(len(joined)), joined.T), shape=(n, n)), directed=False)[1]
        self.shift, self.beside = np.full(n, OFF_LINE * h + PLACE), np.zeros(n)
        for c in contact["pairs"] if contact else []:
            if c["round"]:
                self.shift[c["bodies"]] = OFF_MIDDLE * h
                self.beside[c["bodies"]] = np.maximum(self.beside[c["bodies"]], BESIDE * min(map(abs, c["radius"])))

    def motions(self, points: np.ndarray, body: np.ndarray) -> csr_matrix:
        """The bodies' motions as displacements of points on them: (3 points, 6 bodies)."""
        x = (points - self.middle[body]) / self.length[body][:, None]
        k, one = np.arange(len(points)), np.ones(len(points))
        X, Y, Z = x.T
        rows, cols, vals = [], [], []
        for d, c, v in ((0, 0, one), (1, 1, one), (2, 2, one), (1, 3, -Z), (2, 3, Y), (2, 4, -X), (0, 4, Z), (0, 5, -Y), (1, 5, X)):
            rows.append(3 * k + d)
            cols.append(6 * body + c)
            vals.append(v)
        return csr_matrix((np.concatenate(vals), (np.concatenate(rows), np.concatenate(cols))), shape=(3 * len(points), 6 * self.n))

    @staticmethod
    def independent(rows: np.ndarray) -> np.ndarray:
        """The independent ones among the forces (rows) that a support or a connector can give, without what is only round-off."""
        if not len(rows):
            return rows
        _u, s, v = np.linalg.svd(rows / math.sqrt(len(rows)), full_matrices=False)
        return v[s > 10 * FAINT]

    def midway(self, s: dict) -> dict:
        """The springs of a connector, stretched by what the two bodies do at the point halfway instead of at their own nodes. A
        spring that is pulled across by ends some way apart has a couple left over. On a body that is fixed the fixture takes
        it, but between two loose ones the ground did, and held them up. How far each body turns there is the mean turn of the
        nodes on its face (at most a hundred of them)."""
        if not len(s["at"]) or self.held[self.body[[s["a"][0], s["b"][0]]]].any():
            return s
        arm, C = np.cross(0.5 * s["apart"], s["way"]), s["C"]
        for end in "ab":
            nodes = np.unique(s[end])
            nodes = nodes[np.unique(np.linspace(0, len(nodes) - 1, 100).astype(int))]
            r = self.coords[nodes] - self.coords[nodes].mean(axis=0)
            each = np.cross(r[:, None, :], np.eye(3)[None])  # (what a node that moves along x, y, z does for the turn)
            turn = np.linalg.pinv((r ** 2).sum() * np.eye(3) - r.T @ r, rcond=1e-6) @ each.reshape(-1, 3).T
            cols = (3 * nodes[:, None] + np.arange(3)).ravel()
            C = C - csr_matrix(arm @ turn) @ csr_matrix((np.ones(len(cols)), (np.arange(len(cols)), cols)), shape=(len(cols), C.shape[1]))
        return {**s, "C": C.tocsr()}

    def joints(self) -> list:
        """What force and moment each connector can put on the bodies it joins, in rows (6 bodies). Its springs run between
        two nodes some way apart. The force acts along one line all the same, here through the point halfway: a connector
        turns with its bodies, and does not keep two of them from tipping over together."""
        out = []
        for s in self.springs:
            m = len(s["at"])
            if m:
                ends = [self.motions(s["at"], self.body[s[e]]) for e in "ab"]
                pick = csr_matrix((s["way"].ravel(), (np.repeat(np.arange(m), 3), np.arange(3 * m))), shape=(m, 3 * m))
                out.append(self.independent((pick @ (ends[1] - ends[0])).toarray()))
        return out

    def reach(self, c: dict) -> float:
        """How far from the point it touches a contact on a curved face can push, as a part of the distance to where the faces
        lie over each other. A round foot rocks until it stands under its load. When it touches at a distance u it has turned
        by u / R, and a load at the height z has moved by z u / R the same way: as if the push had only gone (1 - z / R) u.
        A load higher than the middle of the curve is never caught up with, and rolls it away. Nor does a part that lies on
        a round one stand anywhere but on its top: it slides off."""
        if not c["round"]:
            return 1.0
        sides = [(q, way * c["ax"], c["radius"][k], c["radius"][1 - k], c["faces"][k])
                 for k, (q, way) in enumerate(zip(c["bodies"], (-1.0, 1.0))) if not self.held[q]]
        if len(sides) == 2:  # both could rock: the one that its load presses on the other
            sides = [s for s in sides if -self.load[s[0]] @ s[1] > 1e-9 * self.gross[s[0]]]
            if not sides:
                return 0.0
        least = 1.0
        for q, up, own, other, face in sides:
            if 0 < other < math.inf:
                return 0.0
            if not 0 < own < math.inf:
                continue
            down = np.array([-f @ up for b, _p, f in self.typed if b == q])
            high = np.array([(p - c["touch"]) @ up for b, p, _f in self.typed if b == q])
            top = [float(down @ high / down.sum()) if down.sum() > 1e-9 * self.gross[q] else math.inf] if len(down) else []
            for d in self.contact["pairs"]:  # what else presses on it from above (a push on the same curve goes through its middle)
                for k, way in ((0, -1.0), (1, 1.0)):
                    if d is not c and d["bodies"][k] == q and not d["faces"][k].is_same(face) and way * d["ax"] @ up < -1e-3:
                        top.append(float(((self.contact["at"][d["rows"]] - c["touch"]) @ up).max()))
            least = min(least, max(0.0, 1.0 - max(top) / own) if top else 1.0)
        return least

    def pushes(self) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """What force and moment a unit push at each place of each contact puts on the bodies, in rows (6 bodies), each five
        times; the same with the place as it is and as far off as it may be to four sides; and the same where the solver has
        the point, which is a little beside where a curved face really touches."""
        out, off, there = [], [], []
        for c in self.contact["pairs"] if self.contact else []:
            rows = c["rows"]
            G, at = (self.contact["B"][rows] @ self.flat).toarray(), self.contact["at"][rows]
            own = G
            part, first = self.reach(c), c["first"]
            if part < 1.0:
                size = np.linalg.norm(c["lean"], axis=1)[:, None]
                away = np.where(size > 1e-9, c["lean"] / np.maximum(size, 1e-9), 0.0)
                step = (np.where(first, 0.0, part) - 1.0)[:, None] * ((at - c["touch"]) * away).sum(axis=1)[:, None] * away
                keep = first | (part > 0)
                own = self.moved(G, step * ~first[:, None])[keep]
                G, at = self.moved(G, step)[keep], (at + step)[keep]
            e1 = np.cross(c["ax"], np.eye(3)[int(np.argmin(np.abs(c["ax"])))])
            e1 /= np.linalg.norm(e1)
            across = np.stack([e1, np.cross(c["ax"], e1)])
            corners = outline(at @ across.T)
            G, own = G[corners], own[corners]
            for e in (np.zeros(3), *across, *-across):
                out.append(G)
                there.append(own)
                off.append(self.moved(G, np.tile(PLACE * e, (len(G), 1))))
        none = [np.zeros((0, 6 * self.n))]
        return np.vstack(out or none), np.vstack(off or none), np.vstack(there or none)

    def moved(self, G: np.ndarray, step: np.ndarray) -> np.ndarray:
        """The forces G (rows) when the point each acts at is moved."""
        G = G.reshape(len(G), self.n, 6).copy()
        G[:, :, 3:] += np.cross(step[:, None, :], G[:, :, :3]) / self.length[None, :, None]
        return G.reshape(len(G), -1)

    def leeway(self, unsaid: bool = False) -> np.ndarray:
        """What the typed loads may be off by at most, in rows (6 bodies), each of them either way. A connector's preload is
        not one of them, and has none. unsaid: only what needs no warning. Of the typed decimals that is what they do to the
        direction of a load, which on a tilted face is always off a little; how large it is was meant as typed."""
        out = []

        def add(q, point, force, moment=0.0):
            row = np.zeros(6 * self.n)
            row[6 * q:6 * q + 3] = force
            row[6 * q + 3:6 * q + 6] = (np.cross(point - self.middle[q], force) + moment) / self.length[q]
            out.append(row)
        for q, p, f in self.typed:
            size = np.linalg.norm(f)
            for k, e in enumerate(np.eye(3)):
                add(q, p, (e - f[k] * f / size ** 2 if unsaid else e) * typed_error(f[k], size))
        for q in np.nonzero(self.net > 1e-9 * self.gross)[0]:
            mine = [(p, np.linalg.norm(f)) for b, p, f in self.typed if b == q]
            at = sum(p * w for p, w in mine) / sum(w for _p, w in mine)
            for e in np.eye(3):
                add(q, at, SIDEWAYS * self.net[q] * e)
            e1 = np.cross(self.load[q], np.eye(3)[int(np.argmin(np.abs(self.load[q])))])
            e1 /= np.linalg.norm(e1)
            e2 = np.cross(self.load[q], e1) / self.net[q]
            for turn in np.pi / 4 * np.arange(4):  # (together they reach as far to all sides, within 8%)
                e = (math.cos(turn) * e1 + math.sin(turn) * e2) / (1 + math.sqrt(2))
                add(q, at, np.zeros(3), np.cross((min(self.shift[q], UNSAID * self.h) if unsaid else self.shift[q]) * e, self.load[q]))
        return np.array(out).reshape(-1, 6 * self.n)

    def balance(self) -> np.ndarray:
        """The loads that balance and are nearest to the typed ones, as nodal loads. Raises ValueError, naming a part and what
        it does, when there are none within the limits.

        It is asked twice when there are connectors: with forces that act along one line, as they do, and with those that the
        solver has, see joints() and midway(). A part that stands by the first alone would lean on and on in the solution."""
        F = self.nearest(self.joints(), warn=True)
        if self.springs:  # (only whether: these can hold next to nothing some ways, and what they come to is less exact)
            self.nearest([self.independent((s["C"] @ self.flat).toarray()) for s in self.springs])
        return F

    def nearest(self, joints: list, warn: bool = False) -> np.ndarray:
        """balance() with these forces in the connectors, in rows (6 bodies).

        First the least that has to be left over is found, which always has an answer, and nothing may be. Then, with that,
        the loads nearest to the typed ones: the least sum of what each is off, as a part of its limit."""
        rows = np.repeat(~self.held, 6)  # (what is fixed takes any load)
        if not rows.any():
            return self.F
        wrench = self.flat.T @ self.F
        (exact, push, there), slack = self.pushes(), self.leeway()
        free = np.vstack([self.support, *joints])
        unit = np.where(self.net > 1e-9 * self.gross, self.net, self.gross)
        for q in np.nonzero(unit == 0)[0]:  # (without a load of its own: the least on what it is joined to)
            near = unit[(self.group == self.group[q]) & (unit > 0)]
            unit[q] = -near.min() if len(near) else -1.0
        unit = np.repeat(np.abs(unit), 6)[rows]

        def scaled(A, faint):
            """Each as large as the load on the body that feels it most, for the tolerances of the linear program."""
            A = np.where(np.abs(A) < faint, 0.0, A)[:, rows] / unit
            most = np.abs(A).max(axis=1)
            most[most == 0] = 1.0  # (between two fixed bodies)
            return A / most[:, None], most
        (P, p1), (Q, q1), (S, s1) = scaled(push, FAINT), scaled(free, FAINT), scaled(slack, 0.0)
        b, many, nq, ns, eye = -wrench[rows] / unit, len(P), len(Q), len(S), np.eye(rows.sum())
        off = np.abs(push - exact).max(axis=1) > 0
        loads = np.linalg.norm(self.F.reshape(-1, 3), axis=1).sum()
        most = np.concatenate([np.where(off, 1.0, MOST) * loads * p1, MOST * loads * q1, s1, s1])  # (a push beside its place: not
        least = np.concatenate([np.zeros(many), -MOST * loads * q1, np.zeros(2 * ns)])  # more than all loads, or it would excuse any)
        A = np.vstack([P, Q, S, -S]).T
        x, left = self.program(np.zeros(len(most)), A, b, least, most, eye)
        if x is None:
            raise ValueError("whether the parts are held could not be worked out, so there is no result to give: hold them with a "
                             "fixture or a connector as well")
        if np.abs(left).sum() > BALANCED:
            self.refuse(P, Q, b - (x[many + nq:many + nq + ns] - x[many + nq + ns:]) @ S, unit, rows)
        if warn:
            small, s2 = scaled(self.leeway(unsaid=True), 0.0)
            most2, least2 = np.concatenate([most[:many + nq], s2, s2]), np.concatenate([least[:many + nq], np.zeros(2 * len(small))])
            _x, left = self.program(np.zeros(len(most2)), np.vstack([P, Q, small, -small]).T, b, least2, most2, eye)
            if left is not None and np.abs(left).sum() > BALANCED:
                _x, left = self.program(np.zeros(many + nq), np.vstack([P, Q]).T, b, least[:many + nq], most[:many + nq], eye)
                if left is not None:
                    self.only_just(left * unit, rows)
        # (a push beside its place only when the others do not balance the loads)
        nearest, left = self.program(np.concatenate([1e-3 * off, np.zeros(nq), 1 / s1, 1 / s1]) * s1.min(initial=1.0), A, A @ x, least, most, None)
        x = nearest if nearest is not None and np.abs(left).sum() <= BALANCED else x
        # the loads that these pushes and forces balance to the last digit, with the pushes where the solver has them
        forces = x[:many] / p1 @ there + x[many:many + nq] / q1 @ free
        return self.F + self.spread(np.where(np.repeat(~self.held, 6), -forces - wrench, 0.0))

    def only_just(self, left: np.ndarray, rows: np.ndarray):
        """Set the warning: these parts balance only because the loads may be off a little, by the force or moment left over."""
        over = np.zeros(6 * self.n)
        over[rows] = left
        said = []
        for q, each in enumerate(over.reshape(-1, 6)):
            force, moment = np.linalg.norm(each[:3]), np.linalg.norm(each[3:])
            if max(force, moment) > 0.01 * np.abs(over).max():
                said.append(f"{self.names[q]} (" + (f"{force:.2g} N" if force > moment else f"{moment * self.length[q]:.2g} N mm") + ")")
        self.warning = (f"Only just held: {', '.join(said)}. That much of the loads is left over: no contact, connector or fixture takes it. "
                        "It is small enough to be rounding, so the study was solved without it. If you meant it, the part would "
                        "move: add a fixture or a connector.")

    @staticmethod
    def program(cost, A, b, least, most, eye):
        """The x between least and most with A x = b that costs least: (x, what is left over of b). With eye, the unit matrix,
        A x may miss b, and what costs is by how much. Returns (None, None) without an answer."""
        from scipy.optimize import linprog
        n, best, miss = len(cost), None, None
        if eye is not None:
            A, cost = np.hstack([A, eye, -eye]), np.concatenate([cost, np.ones(2 * len(b))])
            least, most = (np.concatenate([v, np.full(2 * len(b), e)]) for v, e in ((least, 0.0), (most, np.inf)))
        for presolve, tol in ((True, 1e-10), (False, 1e-10), (True, 1e-8), (False, 1e-8)):  # (now and then HiGHS cannot tell with
            got = linprog(cost, A_eq=A, b_eq=b, bounds=np.column_stack([least, most]), method="highs",  # the one, and can with another)
                          options={"primal_feasibility_tolerance": tol, "dual_feasibility_tolerance": tol, "presolve": presolve})
            if got.x is None:
                continue
            x = np.clip(got.x, least, most)[:n]
            left = b - A[:, :n] @ x
            if best is None or np.abs(left).sum() < np.abs(miss).sum():
                best, miss = x, left
            if np.abs(miss).sum() <= BALANCED:
                break
        return best, miss

    def refuse(self, P, Q, b, unit, rows):
        """Say which part the loads b move and how: the motion that is left when everything that can push or hold has taken
        what it can of them (least squares)."""
        from scipy.optimize import nnls
        A = np.vstack([P, Q, -Q]).T
        motion, nearly = np.zeros(6 * self.n), False
        try:
            left = b - A @ nnls(A, b, maxiter=max(300, 30 * A.shape[1]))[0] if A.shape[1] else b
            motion[rows], nearly = -left / unit, np.abs(left).max() < 0.01
        except RuntimeError:
            pass  # (it did not finish: the study is refused all the same, without the way it moves)
        if not motion.any():
            raise ValueError("a component is not held: no pushes in the contacts and forces in the connectors balance the loads on "
                             "it (contact is frictionless and only pushes): add a fixture or a connector")
        each = motion.reshape(-1, 6)
        q = int(np.argmax(np.linalg.norm(each, axis=1)))
        slide, turn = each[q, :3], each[q, 3:]
        how = ("turn or tip over" if np.linalg.norm(turn) > 0.3 * np.linalg.norm(slide) else
               "slide along [" + ", ".join(f"{c + 0.0:.2g}" for c in np.round(slide / np.linalg.norm(slide), 6)) + "]")
        raise ValueError(f"{self.names[q]} is not held: the loads make it {how}, and no fixture, connector or closed contact stops "
                         "that (contact is frictionless and only pushes): add a fixture or a connector"
                         + (", or, if its load is meant to go straight into a tilted face, give it as a magnitude" if nearly else ""))

    def spread(self, wrench: np.ndarray) -> np.ndarray:
        """Nodal loads with that force and moment on each body (6 bodies), put where the body is loaded and by how much."""
        out = np.zeros_like(self.F)
        for q in np.nonzero(np.abs(wrench.reshape(-1, 6)).max(axis=1))[0]:
            nodes = np.nonzero(self.body == q)[0]
            J = self.flat[(3 * nodes[:, None] + np.arange(3)).ravel()][:, 6 * q:6 * q + 6].toarray()
            load = np.linalg.norm(self.F.reshape(-1, 3)[nodes], axis=1)
            want = wrench[6 * q:6 * q + 6]
            for w in (load, np.ones(len(nodes))):  # (over all of the body when its load is on a line, and the moment about it)
                w = np.repeat(w / (w.sum() or 1.0), 3)[:, None]
                M = J.T @ (w * J)
                z = np.linalg.lstsq(M, want, rcond=1e-9)[0]
                if np.linalg.norm(M @ z - want) <= 1e-6 * np.linalg.norm(want):
                    break
            out.reshape(-1, 3)[nodes] += (w * (J @ z)[:, None]).reshape(-1, 3)
        return out

    def loose(self) -> np.ndarray:
        """The motions that nothing in the model resists, not even both ways, as columns of (3 nodes, motions): without friction
        a block pressed on a plate may lie anywhere on it. Nothing pushes those ways once the loads balance, but the solver
        has to choose, see fea.settled()."""
        parts = [self.support, *(self.independent((s["C"] @ self.flat).toarray()) for s in self.springs)]
        if self.contact:
            parts += [(self.contact["B"][c["rows"]] @ self.flat).toarray() for c in self.contact["pairs"]]
        Q = sum(p.T @ p / max(1, len(p)) for p in parts)
        w, v = np.linalg.eigh(Q)
        return self.flat @ v[:, w < 1e-9 * w[-1]]

    def check_result(self, U: np.ndarray, left: np.ndarray, push: np.ndarray) -> np.ndarray:
        """Add up the forces of a solution on every body. left: the internal forces minus all others at each node; it is the
        reaction at the fixed ones and nothing elsewhere, unless something that is not in the study held the model up.
        push: the nodal forces of the contacts and the connectors. Raises ValueError unless the loads as typed, the pushes and
        the reactions balance within the limits, and when a node moves (U) by more than the size of its body from where the
        body goes: a face that hangs on cells the part barely enters. Returns the reaction."""
        reaction = np.zeros((len(self.body), 3))
        reaction[self.fixed] = left.reshape(-1, 3)[self.fixed]
        stray = left.reshape(-1, 3) - reaction
        over = (self.flat.T @ (self.F + push + reaction.ravel())).reshape(-1, 6)
        force = np.linalg.norm(over[:, :3], axis=1)
        moment = np.linalg.norm(over[:, 3:], axis=1) * self.length
        size = np.zeros(self.n)  # all that works on the body, for the round-off
        for f in (self.F, push, reaction):
            size += np.bincount(self.body, np.linalg.norm(f.reshape(-1, 3), axis=1), self.n)
        noise = ROUND_OFF * (size + 0.01 * size.max())
        at_most, turn = noise.copy(), noise * self.length + self.beside * size
        for row in self.leeway().reshape(-1, self.n, 6):
            at_most += np.linalg.norm(row[:, :3], axis=1)
            turn += np.linalg.norm(row[:, 3:], axis=1) * self.length
        at_most[self.held] += at_most[~self.held].sum()  # (a fixture takes what the others are off by)
        turn[self.held] += turn[~self.held].sum()
        held_up = np.zeros(self.n)
        np.maximum.at(held_up, self.body, np.linalg.norm(stray, axis=1))
        bad = np.nonzero(~((force <= at_most) & (moment <= turn) & (held_up <= at_most)))[0]
        if len(bad):
            q = int(bad[0])
            raise ValueError(f"the forces on {self.names[q]} do not balance in the solution ({force[q]:.3g} N and {moment[q]:.3g} N mm "
                             f"are left over, and {held_up[q]:.3g} N on a node that nothing holds), so there is no result to give: try a "
                             "smaller element_size, or hold the part with a fixture or another connector")
        for q in range(self.n):
            mine = U.reshape(-1, 3)[self.body == q]
            if np.linalg.norm(mine - np.median(mine, axis=0), axis=1).max() > 2 * self.length[q]:
                raise ValueError(f"{self.names[q]} is stretched by more than its own size in the solution, so there is no result to give: "
                                 "the load is far too large for it, or is on a face in cells of the mesh that the part barely enters "
                                 "(then try another element_size)")
        return reaction.sum(axis=0)
