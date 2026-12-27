"""Volume, area, centre of mass and inertia of a shape: the one place the program works them out.

The kernel (BRepGProp) spreads one set of at most 61 Gauss points over a whole face, or over a whole edge of it. That is
exact on planes, cylinders and the like, but not where the surface or a boundary curve is made of pieces: a B-spline whose
speed jumps from one span to the next, or an offset of one (the bore of an imported tube). There it can be out by three
quarters of the volume, and asking it for a tolerance makes some of these worse. A solid with such a face is integrated
here instead, piece by piece between the knots, with the points added where they are needed.

The boundary of a closed solid has two properties that cost nothing extra to check: its area vectors add up to nothing, and
the volume is the same seen along every direction. A solid that fails either has a gap, or a face that covers the wrong area.
How much volume that can cost says whether the volume is known (`_by_pieces`): a thin sheet with a hair's gap along its edge
is fine, a box without a side is not. (Gaps that lie the same way round in every direction, such as the same
hole in all six sides of a box, pass both.)"""
from __future__ import annotations

import hashlib
import math
import threading

import numpy as np
from build123d import Shape
from nanocct import TopoDS
from nanocct.BRep import BRep_Tool
from nanocct.BRepGProp import BRepGProp
from nanocct.BRepTools import BRepTools
from nanocct.Geom import (Geom_BezierSurface, Geom_BSplineSurface, Geom_ElementarySurface, Geom_OffsetSurface, Geom_Plane,
                          Geom_RectangularTrimmedSurface, Geom_SurfaceOfLinearExtrusion, Geom_SurfaceOfRevolution)
from nanocct.Geom2d import Geom2d_BSplineCurve, Geom2d_Line, Geom2d_TrimmedCurve
from nanocct.GProp import GProp_GProps
from nanocct.gp import gp_Pnt, gp_Pnt2d, gp_Vec, gp_Vec2d
from nanocct.TopAbs import TopAbs_EDGE, TopAbs_FACE, TopAbs_FORWARD, TopAbs_REVERSED, TopAbs_SHELL, TopAbs_SOLID, TopAbs_VERTEX
from nanocct.TopExp import TopExp_Explorer
from nanocct.TopLoc import TopLoc_Location

SMOOTH = 1e-7  # of the same: how small the fourth and fifth waves along a piece must be to take its six points as enough
MANY = 200  # pieces of a boundary: from here on the smooth ones are taken as they are
TOLERANCE = 1e-8  # of a face's own area (times its distance, for the volume): when a piece is fine enough
EXACT, KNOWN = 0.001, 0.01  # how far the volumes seen along X, Y and Z may lie apart, as a part of the volume, before
#                             that is said, and before the volume counts as not known
ORDERS = (4, 6, 9, 13, 19, 28)  # Gauss points across one span of the surface: the first that agrees with the next
ALONG = 6  # Gauss points along one piece of the boundary
DEEPEST = 12  # times a piece of the boundary is halved
BUDGET = 3_000_000  # surface points for one face, or three times those of the first go
CHUNK = 256  # spans worked out in one go: more of them no longer fit in the processor's cache
_PAIRS = ((0, 0), (1, 1), (2, 2), (0, 1), (0, 2), (1, 2))
_MIXED = ((0, 1), (0, 2), (1, 0), (1, 2), (2, 0), (2, 1))
TERMS = 22  # integrals over a face: see _pieced


class Integrals:
    """The integrals over a shape, in mm: `volume`, `area`, `first` (volume times centre) and `second` (the integrals of
    x x, y y, z z, x y, x z, y z as a matrix), both about the origin. `apart`: how far the volume may be out, mm3."""

    __slots__ = ("volume", "area", "first", "second", "apart")

    def __init__(self, volume=0.0, area=0.0, first=None, second=None, apart=0.0):
        self.volume, self.area, self.apart = volume, area, apart
        self.first = np.zeros(3) if first is None else first
        self.second = np.zeros((3, 3)) if second is None else second

    def __add__(self, other: Integrals) -> Integrals:
        return Integrals(self.volume + other.volume, self.area + other.area, self.first + other.first,
                         self.second + other.second, self.apart + other.apart)

    def times(self, density: float) -> Integrals:
        """The same with every volume integral times `density`: the mass and its moments."""
        return Integrals(self.volume * density, self.area, self.first * density, self.second * density, self.apart * density)

    def placed(self, location: TopLoc_Location) -> Integrals:
        """Of the shape put at `location`."""
        if location.IsIdentity():
            return self
        m, t = _matrix(location)
        k = abs(float(np.linalg.det(m)))  # (1 but for a scaled copy)
        first, second = m @ self.first, m @ self.second @ m.T
        cross = np.outer(first, t)
        return Integrals(self.volume * k, self.area * k ** (2 / 3), k * (first + self.volume * t),
                         k * (second + cross + cross.T + self.volume * np.outer(t, t)), self.apart * k)

    @property
    def centre(self) -> np.ndarray:
        return self.first / self.volume if self.volume else np.zeros(3)

    @property
    def inertia(self) -> np.ndarray:
        """The inertia tensor about the centre."""
        s = self.second - self.volume * np.outer(self.centre, self.centre)
        return np.trace(s) * np.eye(3) - s

    @property
    def known(self) -> bool:
        """Whether the volume, and all that follows from it, can be told."""
        return self.apart <= KNOWN * abs(self.volume)

    @property
    def warning(self) -> str | None:
        """What to tell the user about the volume, or None when it is right."""
        if not self.known:
            return ("The volume, mass and centre of mass are not known: some faces of the body do not fit together, so it is "
                    "not closed.")
        if self.apart > EXACT * abs(self.volume):
            return (f"The volume and mass can be out by about {100 * self.apart / abs(self.volume):.1f}%: some faces of the body "
                    f"do not quite meet.")
        return None

    @property
    def shown(self) -> dict:
        """{"volume": mm3, or None when it is not known, "warning": when there is one}."""
        return {"volume": round(self.volume, 6) if self.known else None, **({"warning": self.warning} if self.warning else {})}


def of(shape: Shape, kept: dict | None = None) -> Integrals:
    """The integrals of a shape: volume, centre and inertia of its solids, area of all its faces. `kept`: a dictionary that
    is handed in again for the next shape, so that solids used many times are worked out once."""
    total = Integrals()
    for s in _explore(shape.wrapped, TopAbs_SOLID):
        total = total + of_solid(s, kept)
    for f in _explore(shape.wrapped, TopAbs_FACE, TopAbs_SOLID):  # (sheets have an area and no volume)
        total.area += face_area(f)
    return total


def summary(mass_properties: dict) -> dict:
    """The volume as a model's summary has it: {"volume_mm3": number, or None when it is not known, "volume_warning"}."""
    v, warning = mass_properties["volume"], mass_properties.get("warning")
    return {"volume_mm3": None if v is None else round(v, 6), **({"volume_warning": warning} if warning else {})}


def volume(shape: Shape) -> float:
    """The volume of a shape's solids, mm3 (less than nothing for one turned inside out)."""
    return sum((of_solid(s).volume for s in _explore(shape.wrapped, TopAbs_SOLID)), 0.0)


def known_volume(shape: Shape) -> float | None:
    """The volume to show for a shape, mm3, or None when it is not known."""
    got = of(shape)
    return got.volume if got.known else None


def with_unknown(warning: str | None, names: list[str]) -> str | None:
    """The warning of a total, and the components in it whose own volume is not known: the total only holds an estimate."""
    if not names:
        return warning
    listed = ", ".join(names[:3]) + (f" and {len(names) - 3} more" if len(names) > 3 else "")
    said = (f"The volume and mass of {listed} are not known, because some of the faces do not fit together: the total holds "
            f"an estimate for {'it' if len(names) == 1 else 'them'}.")
    return f"{warning} {said}" if warning else said


def area(shape: Shape) -> float:
    """The area of a shape's faces, mm2."""
    return sum((face_area(f) for f in _explore(shape.wrapped, TopAbs_FACE)), 0.0)


class _Kept:
    """The last `most` things worked out piece by piece, by key. For several threads."""

    def __init__(self, most: int):
        self.most, self.items, self.lock = most, {}, threading.Lock()

    def get(self, key):
        with self.lock:
            return self.items.get(key)

    def put(self, key, value) -> None:
        with self.lock:
            self.items.pop(key, None)
            while len(self.items) >= self.most:
                self.items.pop(next(iter(self.items)))
            self.items[key] = value

    def clear(self) -> None:
        with self.lock:
            self.items.clear()


_KEPT = _Kept(64)  # hash -> (solid where it was made, its integrals)
_FACES = _Kept(256)  # `_same_face` -> what `_pieced` said: an edit elsewhere on the part leaves a dense face as it was


def of_solid(solid, kept: dict | None = None) -> Integrals:
    """The integrals of one TopoDS solid."""
    home = solid.Located(TopLoc_Location())
    key, out = hash(home), None
    hit = next((h for h in (_KEPT.get(key), (kept or {}).get(key)) if h is not None and h[0].IsSame(home)), None)
    if hit is not None:
        was, out = hit
        if was.Orientation() != home.Orientation():  # (kept from the same solid turned inside out)
            out = Integrals(-out.volume, out.area, -out.first, -out.second, out.apart)
    if out is None:
        plain = _all_plain(home)
        if plain and kept is None:
            return _by_kernel(solid)
        out = _by_kernel(home) if plain else _by_pieces(home)
        if kept is not None:
            kept[key] = home, out
        if not plain:
            _KEPT.put(key, (home, out))
    return out.placed(solid.Location())


def _by_kernel(solid) -> Integrals:
    v, a = GProp_GProps(), GProp_GProps()
    BRepGProp.VolumeProperties_s(solid, v)
    BRepGProp.SurfaceProperties_s(solid, a)
    c, m = v.CentreOfMass(), v.MatrixOfInertia()
    centre = np.array([c.X(), c.Y(), c.Z()])
    inertia = np.array([[m.Value(i, j) for j in (1, 2, 3)] for i in (1, 2, 3)])
    second = np.trace(inertia) / 2 * np.eye(3) - inertia + v.Mass() * np.outer(centre, centre)
    return Integrals(v.Mass(), a.Mass(), v.Mass() * centre, second)


def _by_pieces(solid) -> Integrals:
    ref = _middle(_corner_box(solid))
    total, seen, unfinished = _about(solid, ref)
    size, away = _size(solid, total[0], ref)
    apart = max(_spread(seen), float(np.linalg.norm(total[1:4])) * size / 6)
    # What a gap costs depends on the point the integrals are taken about: the volume on how far that is, the moments on the
    # square of it. That box goes round the poles, so its middle can lie far off the body.
    if apart * (1 + (away / size) ** 2 if size else 1) > EXACT / 10 * abs(np.trace(seen)) / 3:
        at = _points_on(solid)
        ref = (at.min(axis=0) + at.max(axis=0)) / 2
        total, seen, unfinished = _about(solid, ref)  # (all of it again: moved there, the moments would need more terms)
        # the volume between the middle and a hole with that area vector, as far out as the body goes that way
        apart = max(_spread(seen), float(np.ptp(at @ total[1:4])) / 6)
    v, first = float(np.trace(seen)) / 3, total[7:10]
    second = np.empty((3, 3))
    for k, (i, j) in enumerate(_PAIRS):
        second[i, j] = second[j, i] = total[10 + k]
    cross = np.outer(first, ref)
    return Integrals(v, float(total[0]), first + v * ref, second + cross + cross.T + v * np.outer(ref, ref),
                     apart + unfinished * size)


def _about(solid, ref) -> tuple[np.ndarray, np.ndarray, float]:
    """The sum of `_face` over a solid, and the sum of place times area vector as a matrix (the volume times the unit matrix
    for a closed solid); all about `ref`. And the area that is still in doubt."""
    total, unfinished = np.zeros(TERMS), 0.0
    for f in _explore(solid, TopAbs_FACE):
        got, left = _face(TopoDS.Face(f), ref)
        total += got
        unfinished += left
    seen = np.diag(total[4:7])
    for k, (i, j) in enumerate(_MIXED):
        seen[i, j] = total[16 + k]
    return total, seen, unfinished


def _spread(seen) -> float:
    """How far apart the volumes are that a solid has seen along different directions. Each gap adds (its place) times (its
    area vector) to the matrix. That changes one eigenvalue, by the volume the gap costs, however the body is turned; the
    volumes along X, Y and Z also change with how far to the side the gap lies."""
    e = np.linalg.eigvals(seen)
    return float(np.abs(e[:, None] - e).max())


def _points_on(shape) -> np.ndarray:
    """Some points of every face: along its edges, and inside where it is curved."""
    out, p = [], gp_Pnt()
    for f in _explore(shape, TopAbs_FACE):
        face, location = TopoDS.Face(f), TopLoc_Location()
        surface = BRep_Tool.Surface_s(face, location)
        a, b, c, d = surface.Bounds()
        uv = [(q.X(), q.Y()) for curve, lo, hi, _ in _boundary(face) for q in map(curve.Value, np.linspace(lo, hi, 5).tolist())]
        if not uv or not isinstance(_bare(surface), Geom_Plane):
            u0, u1, v0, v1 = BRepTools.UVBounds_s(face)
            uv += [(u, v) for u in np.linspace(u0, u1, 5).tolist() for v in np.linspace(v0, v1, 5).tolist()]
        m, t = _matrix(location)
        at = []
        for u, v in uv:
            surface.D0(u if surface.IsUPeriodic() else min(max(u, a), b), v if surface.IsVPeriodic() else min(max(v, c), d), p)
            at.append((p.X(), p.Y(), p.Z()))
        out.append(np.array(at) @ m.T + t)
    return np.concatenate(out)


def face_area(face) -> float:
    """The area of one TopoDS face, mm2."""
    face = TopoDS.Face(face)
    if _plain(face):
        a = GProp_GProps()
        BRepGProp.SurfaceProperties_s(face, a)
        return a.Mass()
    return float(_face(face, _middle(_corner_box(face)))[0][0])


def _corner_box(shape) -> np.ndarray:
    from nanocct.Bnd import Bnd_Box
    from nanocct.BRepBndLib import BRepBndLib
    box = Bnd_Box()
    BRepBndLib.Add_s(shape, box, False)
    if box.IsVoid():
        return np.zeros((2, 3))
    lo, hi = box.CornerMin(), box.CornerMax()
    return np.array([[lo.X(), lo.Y(), lo.Z()], [hi.X(), hi.Y(), hi.Z()]])


def _size(shape, area, ref) -> tuple[float, float]:
    """About how far a body reaches, and how far its middle is from `ref`. (Not from its box: that goes around the poles, and can be a thousand times too big.)"""
    at = [BRep_Tool.Pnt_s(TopoDS.Vertex(v)) for v in _explore(shape, TopAbs_VERTEX)]
    points = np.array([(p.X(), p.Y(), p.Z()) for p in at]) if at else np.zeros((1, 3))
    middle = (points.min(axis=0) + points.max(axis=0)) / 2
    size = float(np.linalg.norm(np.ptp(points, axis=0))) + math.sqrt(abs(area))  # (a ball has its vertices at the poles)
    return size, float(np.linalg.norm(middle - ref))


def _middle(box) -> np.ndarray:
    """A point near the middle of a box, the same one after most edits (see _FACES)."""
    size = float(np.linalg.norm(np.ptp(box, axis=0)))
    step = 2.0 ** math.floor(math.log2(size / 8)) if size > 0 else 1.0
    return np.round(box.mean(axis=0) / step) * step


def _explore(shape, kind, *avoid):
    ex = TopExp_Explorer(shape, kind, *avoid)
    while ex.More():
        yield ex.Current()
        ex.Next()


def _matrix(location) -> tuple[np.ndarray, np.ndarray]:
    t = location.Transformation()
    m = np.array([[t.Value(i, j) for j in (1, 2, 3, 4)] for i in (1, 2, 3)])
    return m[:, :3], m[:, 3]


# which faces the kernel gets right

def quick(shape: Shape) -> bool:
    """Whether the integrals of a shape are the kernel's, and so take no time."""
    return _all_plain(shape.wrapped)


def _all_plain(shape) -> bool:
    return (all(map(_plain, _explore(shape, TopAbs_FACE)))
            and all(BRep_Tool.IsClosed_s(s) for s in _explore(shape, TopAbs_SHELL)))


def _plain(face) -> bool:
    """Whether the surface and its boundary each run in one piece, so one set of points is enough."""
    face = TopoDS.Face(face)
    s = _bare(BRep_Tool.Surface_s(face, TopLoc_Location()))
    if not (isinstance(s, Geom_ElementarySurface) or isinstance(s, Geom_BezierSurface)
            or isinstance(s, Geom_BSplineSurface) and s.NbUKnots() == 2 == s.NbVKnots()
            or isinstance(s, (Geom_SurfaceOfLinearExtrusion, Geom_SurfaceOfRevolution)) and len(_knots(s.BasisCurve())[0]) <= 2):
        return False
    return all(len(_knots(c)[0]) <= 2 for c, *_ in _boundary(face))


def _bare(surface):
    while isinstance(surface, Geom_RectangularTrimmedSurface):
        surface = surface.BasisSurface()
    return surface


def _knots(curve) -> tuple[np.ndarray, float | None]:
    """(knots, period) of a 2D or 3D curve; no knots when it is all one piece."""
    while hasattr(curve, "BasisCurve"):  # (trimmed and offset curves)
        curve = curve.BasisCurve()
    if not hasattr(curve, "Multiplicities"):
        return np.zeros(0), None
    return np.array(curve.Knots(), float), curve.Period() if curve.IsPeriodic() else None


def _surface_knots(surface) -> tuple[tuple, tuple]:
    """(knots, period) along u and along v."""
    none = (np.zeros(0), None)
    while isinstance(surface, (Geom_RectangularTrimmedSurface, Geom_OffsetSurface)):
        surface = surface.BasisSurface()
    if isinstance(surface, Geom_BSplineSurface):
        return ((np.array(surface.UKnots(), float), surface.UPeriod() if surface.IsUPeriodic() else None),
                (np.array(surface.VKnots(), float), surface.VPeriod() if surface.IsVPeriodic() else None))
    if isinstance(surface, Geom_SurfaceOfLinearExtrusion):
        return _knots(surface.BasisCurve()), none
    if isinstance(surface, Geom_SurfaceOfRevolution):
        return none, _knots(surface.BasisCurve())
    return none, none


def _between(knots, period, lo, hi) -> np.ndarray:
    """The knots inside (lo, hi), also those of the turns before and after."""
    if period and len(knots):
        turns = np.arange(math.floor((lo - knots[-1]) / period), math.ceil((hi - knots[0]) / period) + 1)
        knots = np.unique((knots + period * turns[:, None]).ravel())
    room = 1e-9 * (hi - lo)
    return knots[(knots > lo + room) & (knots < hi - room)]


def _boundary(face) -> list[tuple]:
    """[(curve in the surface's u and v, from, to, +1 or -1)] of each edge, for the face seen from the surface's own side."""
    f = TopoDS.TopoDS_Face(face)
    f.Orientation(TopAbs_FORWARD)
    out = []
    for e in _explore(f, TopAbs_EDGE):
        if e.Orientation() in (TopAbs_FORWARD, TopAbs_REVERSED):  # (not one lying inside the face)
            curve, a, b = BRep_Tool.CurveOnSurface_s(TopoDS.Edge(e), f)
            if curve is not None:
                out.append((curve, a, b, 1 if e.Orientation() == TopAbs_FORWARD else -1))
    return out


# a face, piece by piece

_GAUSS: dict = {}


def _gauss(n: int):
    if n not in _GAUSS:
        _GAUSS[n] = np.polynomial.legendre.leggauss(n)
    return _GAUSS[n]


def _flat(face, ref) -> np.ndarray | None:
    """`_face` of a flat face with straight edges, exactly: triangles from its first corner to each edge."""
    location = TopLoc_Location()
    surface = _bare(BRep_Tool.Surface_s(face, location))
    if not isinstance(surface, Geom_Plane):
        return None
    ends = []
    for curve, a, b, sign in _boundary(face):
        while isinstance(curve, Geom2d_TrimmedCurve):
            curve = curve.BasisCurve()
        if not isinstance(curve, Geom2d_Line):
            return None
        p, q = curve.Value(a), curve.Value(b)
        ends.append((p.X(), p.Y(), q.X(), q.Y()) if sign > 0 else (q.X(), q.Y(), p.X(), p.Y()))
    if not ends:
        return None
    m, t = _matrix(location)
    at = surface.Position()
    o, x, y = (np.array([p.X(), p.Y(), p.Z()]) for p in (at.Location(), at.XDirection(), at.YDirection()))
    axes = np.array([x, y]) @ m.T
    n = np.cross(*axes) * (1 if np.linalg.det(m) > 0 else -1)
    ends = np.array(ends)
    a, b = ends[:, :2] - ends[0, :2], ends[:, 2:] - ends[0, :2]
    areas = (a[:, 0] * b[:, 1] - a[:, 1] * b[:, 0]) / 2
    corner = m @ o + t - ref + ends[0, :2] @ axes
    corners = np.stack([np.broadcast_to(corner, (len(a), 3)), corner + a @ axes, corner + b @ axes], axis=1)
    middle = corners.sum(axis=1)
    out, flux = np.empty(TERMS), corner @ n
    out[0], out[1:4] = areas.sum() * np.linalg.norm(n), areas.sum() * n
    first = areas @ middle / 3
    second = (np.einsum("t,tki,tkj->ij", areas, corners, corners) + np.einsum("t,ti,tj->ij", areas, middle, middle)) / 12
    out[4:7], out[7:10] = first * n, first * flux / 4
    out[10:16] = [second[i, j] * flux / 5 for i, j in _PAIRS]
    out[16:] = [first[i] * n[j] for i, j in _MIXED]
    if face.Orientation() == TopAbs_REVERSED:
        out[1:] = -out[1:]
    return out


def _face(face, ref) -> tuple[np.ndarray, float]:
    """`_pieced`, by a shorter way where there is one."""
    flat = _flat(face, ref)
    if flat is not None:
        return flat, 0.0
    key = _same_face(face, ref)
    hit = _FACES.get(key) if key else None
    if hit is None:
        hit = _pieced(face, ref)
        if key:
            _FACES.put(key, hit)
    return hit


def _same_face(face, ref) -> bytes | None:
    """What a dense spline face is made of, as a digest: a boolean makes a new face of one it leaves alone. None for the
    others, which take no time."""
    location = TopLoc_Location()
    surface, offset = _bare(BRep_Tool.Surface_s(face, location)), 0.0
    if isinstance(surface, Geom_OffsetSurface):
        surface, offset = _bare(surface.BasisSurface()), surface.Offset()
    if not isinstance(surface, Geom_BSplineSurface) or surface.NbUKnots() * surface.NbVKnots() < 1000:
        return None
    edges = []
    for curve, a, b, sign in _boundary(face):
        while isinstance(curve, Geom2d_TrimmedCurve):
            curve = curve.BasisCurve()
        if isinstance(curve, Geom2d_BSplineCurve):
            poles = [curve.Pole(i) for i in range(1, curve.NbPoles() + 1)]
            made = [curve.Degree(), curve.IsPeriodic(), *curve.Knots(), *curve.Multiplicities(), *(p.X() for p in poles),
                    *(p.Y() for p in poles), *(curve.Weight(i) for i in range(1, len(poles) + 1))]
        elif isinstance(curve, Geom2d_Line):
            made = [c for p in (curve.Value(a), curve.Value(b)) for c in (p.X(), p.Y())]
        else:
            return None
        edges.append(np.array([len(made), a, b, sign, *made], float).tobytes())
    h = hashlib.sha256(b"".join(sorted(edges)))
    for part in (*_matrix(location), ref, [offset, face.Orientation() == TopAbs_REVERSED, *surface.Bounds(), surface.UDegree(),
                 surface.VDegree(), surface.IsUPeriodic(), surface.IsVPeriodic()], surface.UKnots(), surface.VKnots(),
                 surface.UMultiplicities(), surface.VMultiplicities(), surface.Poles(),
                 surface.WeightsArray() if surface.IsURational() or surface.IsVRational() else []):
        h.update(np.array(part, float).tobytes() + b"|")
    return h.digest()


def _pieced(face, ref) -> tuple[np.ndarray, float]:
    """A face's share, about `ref`: [area, area vector (3), volume seen along x, y, z (3), first moments (3), second
    moments (6), place times area vector for two different axes (6, `_MIXED`)], and the area that was still in doubt when the
    points ran out.

    By Green's theorem: the integral over the face is that along its boundary of G dv, where G(u, v) is the integral of the
    surface from u0 to u. Across, the points lie between the surface's knots; along, a piece of the boundary, which holds no
    knot, is halved until its halves add up to it."""
    location = TopLoc_Location()
    surface = BRep_Tool.Surface_s(face, location)
    edges = _boundary(face)
    u0, u1, v0, v1 = ends = BRepTools.UVBounds_s(face)
    if not edges:  # a whole closed surface, stored without edges
        from nanocct.gp import gp_Dir2d
        edges = [(Geom2d_Line(gp_Pnt2d(u1, 0.0), gp_Dir2d(0.0, 1.0)), v0, v1, 1)]
    lines = [_between(knots, period, *ends[2 * i:2 * i + 2]) for i, (knots, period) in enumerate(_surface_knots(surface))]
    turned = len(lines[1]) < len(lines[0])  # (across the way that has the fewer spans: v and u change places)
    m, t = _matrix(location)
    sampler = _Sampler(surface, m, t - ref, np.concatenate([[ends[2 * turned]], lines[turned]]), turned)
    pieces = [(k, a, b) for k, e in enumerate(edges) for a, b in _pieces(e, lines, (u1 - u0, v1 - v0), turned)]
    out, left = np.zeros(TERMS), 0.0
    if pieces:
        whole, waves = sampler.along(edges, pieces, start=True)
        budget = max(BUDGET, 3 * sampler.used)
        size = max(float(np.abs(whole[:, 0]).sum()), 1e-300)
        scale = size * _powers(max(sampler.reach, 1e-300))
        if len(pieces) > MANY:  # (a dense face: most pieces need no halves, if every eighth of them shows that)
            smooth = np.nonzero((waves / scale).max(axis=1) <= SMOOTH)[0]
            tried = smooth[::8].tolist()
            got = sampler.along(edges, [half for i in tried for half in _halves(*pieces[i])])[0] if tried else np.zeros((0, TERMS))
            if (np.abs(got[::2] + got[1::2] - whole[tried]) / scale <= TOLERANCE).all():
                out += whole[smooth].sum(axis=0)
                rest = np.setdiff1d(np.arange(len(pieces)), smooth).tolist()
                pieces, whole, waves = [pieces[i] for i in rest], whole[rest], waves[rest]
        for depth in range(DEEPEST + 1 if pieces else 0):
            if sampler.used > budget:
                left = float((waves / scale).max(axis=1).sum()) * size
                out += whole.sum(axis=0)
                break
            halves = [half for piece in pieces for half in _halves(*piece)]
            got, waves = sampler.along(edges, halves)
            both = got[::2] + got[1::2]
            off = (np.abs(both - whole) / scale).max(axis=1)
            rough = off > TOLERANCE
            if depth == DEEPEST:
                left = float(off[rough].sum()) * size
                rough[:] = False
            out += both[~rough].sum(axis=0)
            if not rough.any():
                break
            again = np.repeat(rough, 2)
            pieces, whole, waves = [h for h, r in zip(halves, again) if r], got[again], waves[again]
    if turned:  # (the boundary then runs the other way round, and so does the normal: only the area sees one of the two)
        out[0] = -out[0]
    if face.Orientation() == TopAbs_REVERSED:
        out[1:] = -out[1:]
    return out, left


def _halves(edge, a, b) -> list[tuple]:
    return [(edge, a, (a + b) / 2), (edge, (a + b) / 2, b)]


def _powers(reach: float) -> np.ndarray:
    return np.array([1.0] * 4 + [reach] * 3 + [reach ** 2] * 3 + [reach ** 3] * 6 + [reach] * 6)


def _pieces(edge, lines, sizes, turned) -> list[tuple[float, float]]:
    """An edge cut at its knots and where it crosses the surface's; none for one that runs straight across. The knots of a
    finely fitted curve that one polynomial goes through all the same are left out (see `_needed`)."""
    curve, a, b, _ = edge
    knots, period = _knots(curve)
    cuts = np.concatenate([[a], _between(knots, period, a, b), [b]])
    ts = np.unique((cuts[:-1, None] + np.diff(cuts)[:, None] * np.linspace(0, 1, max(6, 200 // len(cuts)))).ravel())
    p = gp_Pnt2d()

    def at(t):
        curve.D0(t, p)
        return p.X(), p.Y()
    uv = _along_spline(curve, ts) if len(cuts) > 40 else None
    if uv is None:
        uv = np.array([at(t) for t in ts.tolist()])
    if np.ptp(uv[:, 0 if turned else 1]) <= 1e-12 * max(sizes[0 if turned else 1], 1e-300):
        return []
    if len(cuts) > 40:
        cuts = cuts[_needed(cuts, ts, uv / np.maximum(sizes, 1e-300))]
    found = []
    for axis, at_knots in enumerate(lines):
        side = uv[:, axis, None] - at_knots
        side[np.abs(side) < 1e-12 * sizes[axis]] = 0.0  # (along the knot, not across it)
        for i, k in zip(*np.nonzero(side[:-1] * side[1:] < 0)):
            lo, hi, below = ts[i], ts[i + 1], side[i, k] < 0
            for _ in range(48):
                mid = (lo + hi) / 2
                if (at(mid)[axis] < at_knots[k]) == below:
                    lo = mid
                else:
                    hi = mid
            found.append((lo + hi) / 2)
        on = np.pad(side == 0, ((1, 1), (0, 0)), constant_values=True)  # (a point that lies on a knot shows no change of side)
        found += ts[(on[1:-1] & ~(on[:-2] & on[2:])).any(axis=1)].tolist()
    cuts = np.unique(np.concatenate([cuts, found]))
    cuts = cuts[np.concatenate([[True], np.diff(cuts) > 1e-12 * (b - a)])]
    return list(zip(cuts[:-1].tolist(), cuts[1:].tolist()))


def _along_spline(curve, ts) -> np.ndarray | None:
    """[u, v] of a 2D spline at each of `ts`, all at once (de Boor's way); None for another curve or a periodic one."""
    while isinstance(curve, Geom2d_TrimmedCurve):
        curve = curve.BasisCurve()
    if not isinstance(curve, Geom2d_BSplineCurve) or curve.IsPeriodic():
        return None
    n, degree = curve.NbPoles(), curve.Degree()
    poles = np.array([(p.X(), p.Y(), 1.0) for p in map(curve.Pole, range(1, n + 1))])
    if curve.IsRational():
        poles *= np.array([curve.Weight(i) for i in range(1, n + 1)])[:, None]
    knots = np.repeat(np.array(curve.Knots(), float), np.array(curve.Multiplicities()))
    span = np.clip(np.searchsorted(knots, ts, side="right") - 1, degree, n - 1)
    d = [poles[span - degree + k] for k in range(degree + 1)]
    for level in range(1, degree + 1):
        for k in range(degree, level - 1, -1):
            lo, hi = knots[span - degree + k], knots[span + 1 + k - level]
            a = ((ts - lo) / (hi - lo))[:, None]
            d[k] = (1 - a) * d[k - 1] + a * d[k]
    return d[degree][:, :2] / d[degree][:, 2:]


def _needed(cuts, ts, uv) -> list[int]:
    """Which of the cuts to keep: neighbouring spans become one piece where the points taken in every one of them lie on
    one polynomial of the degree that ALONG points can follow."""
    at, keep, groups = np.searchsorted(ts, cuts), [0], [(0, len(cuts) - 1)]
    while groups:
        i, j = groups.pop()
        if j - i > 1:
            some = slice(at[i], at[j] + 1)
            x = (2 * ts[some] - cuts[i] - cuts[j]) / (cuts[j] - cuts[i])
            powers = np.polynomial.legendre.legvander(x, ALONG - 1)
            fit = np.linalg.lstsq(powers, uv[some], rcond=None)[0]
            if np.abs(powers @ fit - uv[some]).max() > TOLERANCE / 10:
                groups += [((i + j) // 2, j), (i, (i + j) // 2)]
                continue
        keep.append(j)
    return keep


class _Sampler:
    """The surface's integrands, and their integrals across u from the first of `breaks`. `turned`: u is the surface's v,
    and v its u."""

    def __init__(self, surface, m, shift, breaks, turned):
        self.surface, self.m, self.shift, self.breaks, self.turned = surface, m, shift, breaks, turned
        self.used, self.reach, self.order = 0, 0.0, None
        self.spline = _Spline.of(surface, turned)
        a, b, c, d = surface.Bounds()
        self.limits = [(-np.inf, np.inf) if turns else ends
                       for turns, ends in ((surface.IsUPeriodic(), (a, b)), (surface.IsVPeriodic(), (c, d)))]

    def along(self, edges, pieces, start=False) -> tuple[np.ndarray, np.ndarray]:
        """The integral of G dv along each piece, and the size of G's fourth and fifth Legendre waves in it (the points are
        exact far beyond them)."""
        x, w = _gauss(ALONG)
        p, d = gp_Pnt2d(), gp_Vec2d()
        nodes = []
        for k, a, b in pieces:
            curve, sign, half = edges[k][0], edges[k][3], (b - a) / 2
            for xi, wi in zip(x.tolist(), w.tolist()):
                curve.D1(a + half * (1 + xi), p, d)
                nodes.append((p.Y(), p.X(), sign * half * wi * d.X()) if self.turned else (p.X(), p.Y(), sign * half * wi * d.Y()))
        nodes = np.array(nodes)
        for axis, (lo, hi) in enumerate(self.limits[::-1] if self.turned else self.limits):  # (a boundary past the end of a spline, where it runs wild)
            np.clip(nodes[:, axis], lo, hi, out=nodes[:, axis])
        if start:
            self._choose(nodes)
        got = self._across(nodes[:, 0], nodes[:, 1], nodes[:, 2], self.order).reshape(len(pieces), ALONG, TERMS)
        waves = [np.abs(np.einsum("pkc,k->pc", got, np.polynomial.legendre.Legendre.basis(k)(x))) for k in (4, 5)]
        return got.sum(axis=1), np.maximum(*waves)

    def _choose(self, nodes):
        """How many points a span needs, from eight nodes spread over the half that reaches furthest."""
        order = np.argsort(-np.abs(nodes[:, 0] - self.breaks[0]), kind="stable")
        far = nodes[order[np.linspace(0, len(nodes) // 2, 8).astype(int)]]
        before = None
        for lower, order in zip((None, *ORDERS), ORDERS):
            got = self._across(far[:, 0], far[:, 1], np.ones(len(far)), order)
            scale = max(float(np.abs(got[:, 0]).max()), 1e-300) * _powers(max(self.reach, 1e-300))
            if before is not None and (np.abs(got - before) / scale).max() < TOLERANCE:
                self.order = lower
                return
            before = got
        self.order = ORDERS[-1]

    def _across(self, u, v, weight, order) -> np.ndarray:
        """The integral of the integrands from the first break to each u, at v, times `weight`."""
        full = np.maximum(np.searchsorted(self.breaks, u, side="right") - 1, 0)  # spans that lie before u as a whole
        if self.spline is None or full.max(initial=0) < 4:
            return self._spans(u, v, weight, order, self.breaks)
        # the points in whole spans are the same for every v, so the spline's poles are summed along v once for each line
        x, w = _gauss(order)
        lo, half = self.breaks[:-1], np.diff(self.breaks) / 2
        us = lo[:, None] + half[:, None] * (1 + x)
        out = np.zeros((len(u), TERMS))
        lines = np.argsort(-full, kind="stable")
        lines = lines[full[lines] > 0]
        while len(lines):
            spans = int(full[lines[0]])
            part, lines = np.split(lines, [max(1, CHUNK // spans)])
            rows = self.spline.lines(us[:spans], v[part])
            if rows is None:
                return self._spans(u, v, weight, order, self.breaks)
            self.used += len(rows)
            got = self._integrands(rows).reshape(len(part), spans, order, TERMS)
            got = np.einsum("lsoc,o->lsc", got, w) * half[:spans, None]
            got[np.arange(spans) >= full[part][:, None]] = 0.0
            out[part] = got.sum(axis=1) * weight[part][:, None]
        for k in np.unique(full):  # (and the rest, up to u)
            at = np.nonzero(full == k)[0]
            out[at] += self._spans(u[at], v[at], weight[at], order, self.breaks[k:k + 1])
        return out

    def _spans(self, u, v, weight, order, breaks) -> np.ndarray:
        x, w = _gauss(order)
        lo = np.broadcast_to(breaks, (len(u), len(breaks)))
        hi = np.concatenate([lo[:, 1:], np.full((len(u), 1), np.inf)], axis=1)
        hi = np.minimum(hi, u[:, None])
        hi[:, 1:] = np.maximum(hi[:, 1:], lo[:, 1:])  # (the first span may run backwards: a boundary just before u0)
        half = (hi - lo) / 2
        row, col = np.nonzero(half)
        out = np.zeros((len(u), TERMS))
        if not len(row):
            return out
        half = half[row, col][:, None]
        us = lo[row, col][:, None] + half * (1 + x)
        vs, half = v[row], half * weight[row][:, None]
        for i in range(0, len(row), CHUNK):
            part = slice(i, i + CHUNK)
            got = self._points(us[part], vs[part]).reshape(-1, order, TERMS)
            np.add.at(out, row[part], np.einsum("rok,o->rk", got, w) * half[part])
        return out

    def _points(self, us, vs) -> np.ndarray:
        """The integrands at the points us[i, :], vs[i], one after the other. Each row of `us` lies in one span."""
        self.used += us.size
        rows = self.spline.d1(us, vs) if self.spline is not None else None
        if rows is None:
            p, a, b, d1 = gp_Pnt(), gp_Vec(), gp_Vec(), self.surface.D1
            rows = []
            for u, v in zip(us.ravel().tolist(), np.repeat(vs, us.shape[1]).tolist()):
                if self.turned:
                    d1(v, u, p, b, a)
                else:
                    d1(u, v, p, a, b)
                rows.append((p.X(), p.Y(), p.Z(), a.X(), a.Y(), a.Z(), b.X(), b.Y(), b.Z()))
            rows = np.array(rows)
        return self._integrands(rows)

    def _integrands(self, rows) -> np.ndarray:
        at = rows[:, :3] @ self.m.T + self.shift
        n = np.cross(rows[:, 3:6] @ self.m.T, rows[:, 6:] @ self.m.T)
        if np.linalg.det(self.m) < 0:
            n = -n
        self.reach = max(self.reach, float(np.sqrt((at * at).sum(axis=1).max())))
        out = np.empty((len(rows), TERMS))
        out[:, 0] = np.sqrt((n * n).sum(axis=1))
        out[:, 1:4] = n
        out[:, 4:7] = at * n
        flux = out[:, 4:7].sum(axis=1)
        out[:, 7:10] = at * (flux / 4)[:, None]
        for k, (i, j) in enumerate(_PAIRS):
            out[:, 10 + k] = at[:, i] * at[:, j] * flux / 5
        for k, (i, j) in enumerate(_MIXED):
            out[:, 16 + k] = at[:, i] * n[:, j]
        return out


class _Spline:
    """A B-spline surface, or an offset of one, worked out for many points at once: asking the kernel for them one by one
    takes ten times as long."""

    def __init__(self, surface, offset: float, turned: bool):
        self.offset, self.along = -offset if turned else offset, []
        rational = surface.IsURational() or surface.IsVRational()
        surface = surface.Copy()
        for axis in "UV":
            first, *_, last = np.array(getattr(surface, f"{axis}Knots")(), float)
            period = None
            if getattr(surface, f"Is{axis}Periodic")():
                period = last - first
                getattr(surface, f"Set{axis}NotPeriodic")()
            knots = np.repeat(np.array(getattr(surface, f"{axis}Knots")(), float), np.array(getattr(surface, f"{axis}Multiplicities")()))
            self.along.append((knots, getattr(surface, f"{axis}Degree")(), first, last, period))
        poles = np.array(surface.Poles(), float)
        w = np.array(surface.WeightsArray(), float) if rational else np.ones(poles.shape[:2])
        self.poles = np.concatenate([poles * w[..., None], w[..., None]], axis=2)
        if turned:
            self.poles = self.poles.transpose(1, 0, 2)
            self.along.reverse()

    @classmethod
    def of(cls, surface, turned: bool = False) -> _Spline | None:
        surface, offset = _bare(surface), 0.0
        if isinstance(surface, Geom_OffsetSurface):
            surface, offset = _bare(surface.BasisSurface()), surface.Offset()
        return cls(surface, offset, turned) if isinstance(surface, Geom_BSplineSurface) else None

    def _basis(self, axis: int, x, most: int):
        """(first pole, [the functions that are not nothing at x, their derivatives, ... up to `most`]) for the rows of x."""
        knots, degree, first, last, period = self.along[axis]
        middle = x.mean(axis=1)
        if period:
            turn = period * np.floor((middle - first) / period)
            x, middle = x - turn[:, None], middle - turn
        n = len(knots) - degree - 1  # poles
        span = np.clip(np.searchsorted(knots, middle, side="right") - 1, degree, n - 1)
        while (flat := knots[span] == knots[span + 1]).any():  # (at the very end: the last span that has a length)
            span = span - flat
        x = x[:, :, None]
        got = [np.ones((*x.shape[:2], 1))]
        for d in range(1, degree + 1):
            at = span[:, None] + np.arange(1, d + 1)
            lo, hi = knots[at - d][:, None], knots[at][:, None]
            share = [g / (hi - lo) for g in got]
            got = [np.zeros((*x.shape[:2], d + 1)) for _ in range(min(most, d) + 1)]
            got[0][..., :-1] += (hi - x) * share[0]
            got[0][..., 1:] += (x - lo) * share[0]
            for k in range(1, len(got)):
                got[k][..., :-1] -= d * share[k - 1]
                got[k][..., 1:] += d * share[k - 1]
        while len(got) <= most:
            got.append(np.zeros_like(got[0]))
        return span - degree, got

    def d1(self, us, vs) -> np.ndarray | None:
        """[x, y, z, du (3), dv (3)] at each point; None where an offset has no normal to follow."""
        most = 2 if self.offset else 1
        iu, bu = self._basis(0, us, most)
        iv, bv = self._basis(1, vs[:, None], most)
        poles = self.poles[(iu[:, None] + np.arange(bu[0].shape[2]))[:, :, None], (iv[:, None] + np.arange(bv[0].shape[2]))[:, None]]
        rows = [np.einsum("rpqc,rq->rpc", poles, b[:, 0]) for b in bv]
        return self._points(lambda a, b: (bu[a] @ rows[b]).reshape(-1, 4))

    def lines(self, us, vs) -> np.ndarray | None:
        """`d1` at every point of `us` (each row in one span) for each of `vs`: by v, then by row."""
        most = 2 if self.offset else 1
        iu, bu = self._basis(0, us, most)
        iv, bv = self._basis(1, vs[:, None], most)
        first, last = iu.min(), iu.max() + bu[0].shape[2]
        poles = self.poles[first:last][:, iv[:, None] + np.arange(bv[0].shape[2])]
        rows = [np.einsum("plqc,lq->lpc", poles, b[:, 0])[:, (iu - first)[:, None] + np.arange(bu[0].shape[2])] for b in bv]
        return self._points(lambda a, b: (bu[a] @ rows[b]).reshape(-1, 4))

    def _points(self, at) -> np.ndarray | None:
        """From the sums over the poles, `at(derivatives along u, along v)`."""
        h, hu, hv = at(0, 0), at(1, 0), at(0, 1)
        w = h[:, 3:]
        s = h[:, :3] / w
        su, sv = (hu[:, :3] - hu[:, 3:] * s) / w, (hv[:, :3] - hv[:, 3:] * s) / w
        if self.offset:
            huu, huv, hvv = at(2, 0), at(1, 1), at(0, 2)
            suu = (huu[:, :3] - 2 * hu[:, 3:] * su - huu[:, 3:] * s) / w
            svv = (hvv[:, :3] - 2 * hv[:, 3:] * sv - hvv[:, 3:] * s) / w
            suv = (huv[:, :3] - hu[:, 3:] * sv - hv[:, 3:] * su - huv[:, 3:] * s) / w
            n = np.cross(su, sv)
            size = np.sqrt((n * n).sum(axis=1))[:, None]
            if (size <= 1e-12 * np.abs(su).max() * np.abs(sv).max()).any():
                return None
            n /= size
            nu = (np.cross(suu, sv) + np.cross(su, suv)) / size
            nv = (np.cross(suv, sv) + np.cross(su, svv)) / size
            s = s + self.offset * n
            su = su + self.offset * (nu - n * (n * nu).sum(axis=1)[:, None])
            sv = sv + self.offset * (nv - n * (n * nv).sum(axis=1)[:, None])
        return np.concatenate([s, su, sv], axis=1)
