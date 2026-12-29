"""Shared constants, state, body scoring and datum helpers for the SOLIDWORKS history rebuild."""
from __future__ import annotations

import copy
import itertools
import math
import time

from openswx.core.document import DocumentError, PartDocument

STD_PLANES = {"Front Plane", "Top Plane", "Right Plane", "Front", "Top", "Right"}
# features that add no geometry to the body
SKIP = {"moRefPlane_c", "moRefAxis_c", "moRefPoint_c", "moCoordSys_c", "moSensor_c", "moOriginProfileFeature_c",
        "moMateReferenceFeature_c", "moSketchBlockDef_c", "moAttribute_c", "moAttributeDef_c", "moScalerParameter_c",
        "moStringParameter_c", "moIntegerParameter_c", "moNoteData_c", "moDetailCabinet_c", "moLockFeature_c",
        "moDesignTableFeature_c", "mo3DProfileFeature_c", "moSheetMetal_c", "moWeldmentFeature_c", "moFlatPattern_c",
        "moTemplateFlatPattern_c", "moUiBend_c", "moCutListFolder_c"}
# (flat patterns and their per-bend "Flatten-<bend>" entries, moUiBend_c: a part saved flattened is caught by the
# final comparison with the stored folded body)
# features that change faces but not the solid (split lines): left out and reported
# base bodies that are not editable in SOLIDWORKS either: imported, or derived / mirrored from another part
FIXED_BASE = {"moBaseBody_c", "moStock_c", "moMirrorStock_c"}
NEUTRAL = {"moPLine_c", "moCosmeticThread_c", "moConnectionPoint_c", "moRoutePoint_c",  # (no geometry)
           "moSketchBitmap_c", "moWeldSymbol_c", "moCosmeticWeldBeadSymbol_c", "moPlaneSection_c",
           "moSMEnvTableFeat_c", "moTemplateSheetMetal_c"}
TOL = 1e-3  # mm, point on the stored body's boundary
MATCH = 1e-3  # relative volume / area agreement for accepting the rebuild


class RebuildError(Exception):
    pass


_PROGRESS = [None]  # (in a rebuild_isolated child) the pipe that reports the feature being tried
_AVOID = [set()]  # features whose trials crashed the kernel: taken from the stored body instead
_TRUST = [False]  # retrying with every built feature kept: a decoded profile that builds is not replaced
_REVOLVE_AXES: list = [None]  # standard axes a revolve without a decoded sketch may turn about
_DEADLINE = [math.inf]  # time.monotonic() when the current rebuild stops trying: later features are imported
_LUMP = [math.inf]  # time.monotonic() when the rest of the part comes in as one imported feature
_TAGGED: list = [None]  # stored faces the feature being rebuilt made (FACE_ID), when they can be compared
_MOVED_LATER: list = [False]  # a later feature scales / moves the body: the stored extents are not this feature's
_LATER_SCALE: list = [1.0]  # the product of later uniform scale factors (stored extents / this = this feature's)


def _log(msg: str) -> None:
    """Why a feature fell back to imported geometry (OPENSWX_REBUILD_LOG=1 prints it)."""
    import os
    if os.environ.get("OPENSWX_REBUILD_LOG"):
        print("[sw_rebuild]", msg, flush=True)


_BASE_TRIALS = [False]  # the base feature is being tried: its trials are not cut short (see rebuild_part)


def _check_time() -> None:
    import time
    if time.monotonic() > _DEADLINE[0] and not _BASE_TRIALS[0]:
        raise RebuildError("the history needs more trials than the time budget allows")

def _tessellate(shape, tol: float, angular: float):
    """(vertices (n, 3), triangles (m, 3)) arrays of the shape's triangulation: what build123d's
    Shape.tessellate gives (the same mesher call and winding), without a Vector object per vertex, which
    took about half the time of scoring a candidate by sampling."""
    import numpy as np
    from nanocct.BRep import BRep_Tool
    from nanocct.BRepMesh import BRepMesh_IncrementalMesh
    from nanocct.BRepTools import BRepTools
    from nanocct.TopAbs import TopAbs_REVERSED
    from nanocct.TopLoc import TopLoc_Location
    from build123d.topology.shape_core import _topods_entities, downcast
    if not BRepTools.Triangulation_s(shape.wrapped, tol):
        BRepMesh_IncrementalMesh(shape.wrapped, tol, True, angular, True)
    verts, tris, offset = [], [], 0
    for f in _topods_entities(shape.wrapped, "Face"):  # (each face once, as Shape.faces() lists them)
        face = downcast(f)
        loc = TopLoc_Location()
        poly = BRep_Tool.Triangulation_s(face, loc)
        if poly is None:  # (a face the mesher left out: the mesh would have a hole, as Shape.tessellate fails)
            raise ValueError("a face has no triangulation")
        trsf, n = loc.Transformation(), poly.NbNodes()
        for i in range(1, n + 1):
            p = poly.Node(i).Transformed(trsf)
            verts.append((p.X(), p.Y(), p.Z()))
        t = np.array([(tr.Value(1), tr.Value(2), tr.Value(3)) for tr in poly.Triangles()], dtype=np.int64)
        if len(t):
            if face.Orientation() == TopAbs_REVERSED:
                t = t[:, [0, 2, 1]]
            tris.append(t + offset - 1)
        offset += n
    return np.array(verts, dtype=float).reshape(-1, 3), (np.concatenate(tris) if tris else np.zeros((0, 3), np.int64))


def _mesh_volume(shape, tol: float | None = None) -> float:
    """Volume from a fine triangulation (divergence theorem): OCC's surface integrals are unreliable on some
    freeform faces, a mesh is not. Default tolerance: 0.005 mm, coarser for large parts (5e-4 of the size)."""
    import numpy as np
    if all(f.geom_type.name in ("PLANE", "CYLINDER", "CONE", "SPHERE", "TORUS") for f in shape.faces()):
        return shape.volume  # exact for analytic faces (and meshing a large part is slow)
    try:
        if tol is None:
            bb = shape.bounding_box()
            tol = max(5e-4 * (bb.max - bb.min).length, 0.005)
        v, t = _tessellate(shape, tol, 0.05)
    except Exception:  # a face the mesher cannot triangulate
        return shape.volume
    if not len(t):
        return shape.volume
    return float(abs(np.einsum("ij,ij->i", v[t[:, 0]], np.cross(v[t[:, 1]], v[t[:, 2]])).sum()) / 6.0)


def _triangles(shape, tol: float | None = None, bb=None):
    """The shape's surface as an (n, 3, 3) array of triangles (by default 0.1 % of its size), or None.
    `bb`: the shape's bounding box, when the caller measured it in the same (not yet meshed) state."""
    try:
        if tol is None:
            bb = bb if bb is not None else shape.bounding_box()
            tol = max(1e-3 * (bb.max - bb.min).length, 1e-3)
        tri = _stl_triangles(shape, tol, 0.2)
    except Exception:
        tri = None
    if tri is None:  # (the writer failed: read the triangulation face by face)
        try:
            v, t = _tessellate(shape, tol, 0.2)
        except Exception:
            return None
        return v[t] if len(t) else None
    return tri if len(tri) else None


def _stl_triangles(shape, tol: float, angular: float):
    """The same triangulation as _tessellate, as an (n, 3, 3) array, written out by OCC in one call (binary
    STL) instead of read node by node from Python, ten times faster on freeform parts. The STL format keeps
    single-precision coordinates: about 1e-7 of the part's size, far below the mesh's own deviation from
    the faces (`tol`), so points are classified the same. Raises ValueError for a face with no triangulation
    (the writer would leave a hole); None if the writer fails."""
    import os
    import tempfile
    import numpy as np
    from nanocct.BRep import BRep_Tool
    from nanocct.BRepMesh import BRepMesh_IncrementalMesh
    from nanocct.BRepTools import BRepTools
    from nanocct.StlAPI import StlAPI_Writer
    from nanocct.TopLoc import TopLoc_Location
    from build123d.topology.shape_core import _topods_entities, downcast
    if not BRepTools.Triangulation_s(shape.wrapped, tol):
        BRepMesh_IncrementalMesh(shape.wrapped, tol, True, angular, True)
    for f in _topods_entities(shape.wrapped, "Face"):
        if BRep_Tool.Triangulation_s(downcast(f), TopLoc_Location()) is None:
            raise ValueError("a face has no triangulation")
    w = StlAPI_Writer()
    w.SetASCIIMode(False)
    fd, path = tempfile.mkstemp(suffix=".stl", prefix="openswx-")
    os.close(fd)
    try:
        if not w.Write(shape.wrapped, path):
            return None
        raw = np.fromfile(path, dtype=np.uint8)
    finally:
        try:
            os.remove(path)
        except OSError:
            pass
    if len(raw) < 84:
        return None
    n = int(raw[80:84].view(np.uint32)[0])
    if len(raw) < 84 + 50 * n:
        return None
    # (each 50-byte record: normal, three vertices, attribute)
    return raw[84:84 + 50 * n].reshape(n, 50)[:, 12:48].copy().view(np.float32).reshape(n, 3, 3).astype(float)


def _mesh_grid(tri):
    """What _inside_mesh prepares from the triangles alone (kept with a mesh that is tested again and again,
    such as the stored body's): the ray direction's cross-plane, each triangle's terms of the ray test, and
    the triangles binned on a grid over that plane, sorted by cell. None for a mesh with no usable triangle."""
    import numpy as np
    d = np.array([0.5773, 0.5779, 0.5767])
    d /= np.linalg.norm(d)
    v0, e1, e2 = tri[:, 0], tri[:, 1] - tri[:, 0], tri[:, 2] - tri[:, 0]
    pv = np.cross(d, e2)
    det = np.einsum("ij,ij->i", e1, pv)
    ok = np.abs(det) > 1e-14
    tri, v0, e1, e2, pv, inv = tri[ok], v0[ok], e1[ok], e2[ok], pv[ok], 1.0 / det[ok]
    if not len(tri):
        return None
    # the plane across the ray: axes a, b; each triangle's extent there
    a = np.cross(d, [1.0, 0.0, 0.0])
    a /= np.linalg.norm(a)
    b = np.cross(d, a)
    ta, tb = tri @ a, tri @ b  # (n, 3)
    lo_a, hi_a, lo_b, hi_b = ta.min(1), ta.max(1), tb.min(1), tb.max(1)
    g = max(1, min(64, int(np.sqrt(len(tri) / 8))))
    # (the grid covers the triangles: a point beyond it falls in an edge cell and is still tested exactly)
    a0, a1, b0, b1 = lo_a.min(), hi_a.max(), lo_b.min(), hi_b.max()
    sa, sb = max(a1 - a0, 1e-12) / g, max(b1 - b0, 1e-12) / g

    def cell(x, x0, s_):
        return np.clip(((x - x0) / s_).astype(int), 0, g - 1)
    ia0, ia1, ib0, ib1 = cell(lo_a, a0, sa), cell(hi_a, a0, sa), cell(lo_b, b0, sb), cell(hi_b, b0, sb)
    # every (cell, triangle) pair, built with array operations and sorted by cell
    na, nb = ia1 - ia0 + 1, ib1 - ib0 + 1
    cnt = na * nb
    owner = np.repeat(np.arange(len(tri)), cnt)
    local = np.arange(int(cnt.sum())) - np.repeat(np.cumsum(cnt) - cnt, cnt)
    keys = (ia0[owner] + local // nb[owner]) * g + ib0[owner] + local % nb[owner]
    order = np.argsort(keys, kind="stable")
    return dict(d=d, v0=v0, e1=e1, e2=e2, pv=pv, inv=inv, a=a, b=b, g=g, cell=cell, a0=a0, b0=b0, sa=sa, sb=sb,
                a1=a1, b1=b1, keys=keys[order], owner=owner[order])


def _inside_mesh(tri, pts, grid=None):
    """Points inside a closed triangle mesh (ray parity along a skew direction), vectorised. Triangles are
    binned on a grid across the ray direction, so each point is tested only against those its ray can meet.
    `grid`: _mesh_grid(tri), when the caller keeps it."""
    import numpy as np
    out = np.zeros(len(pts), bool)
    grid = grid if grid is not None else _mesh_grid(tri)
    if grid is None:
        return out
    d, v0, e1, e2, pv, inv = (grid[k] for k in ("d", "v0", "e1", "e2", "pv", "inv"))
    keys, owner, cell, g = grid["keys"], grid["owner"], grid["cell"], grid["g"]
    pa, pb = pts @ grid["a"], pts @ grid["b"]
    # (a ray that passes beside every triangle's extent meets none of them: that point is outside)
    eps = 1e-9 * (grid["a1"] - grid["a0"] + grid["b1"] - grid["b0"] + 1.0)
    near = np.flatnonzero((pa >= grid["a0"] - eps) & (pa <= grid["a1"] + eps)
                          & (pb >= grid["b0"] - eps) & (pb <= grid["b1"] + eps))
    pkey = np.full(len(pts), -1)
    pkey[near] = cell(pa[near], grid["a0"], grid["sa"]) * g + cell(pb[near], grid["b0"], grid["sb"])
    porder = near[np.argsort(pkey[near], kind="stable")]
    ukeys, starts = np.unique(pkey[porder], return_index=True)
    ends = np.append(starts[1:], len(porder))
    for c, s0, s1 in zip(ukeys, starts, ends):
        lo, hi = np.searchsorted(keys, c, "left"), np.searchsorted(keys, c, "right")
        if lo == hi:
            continue
        cand = owner[lo:hi]
        idx = porder[s0:s1]
        V0, E1, E2, PV, INV = v0[cand], e1[cand], e2[cand], pv[cand], inv[cand]
        idx = np.array(idx)
        for k in range(0, len(idx), 64):
            p = pts[idx[k:k + 64]][:, None, :]
            tv = p - V0[None]
            u = np.einsum("mij,ij->mi", tv, PV) * INV
            qv = np.cross(tv, E1[None])
            w = np.einsum("j,mij->mi", d, qv) * INV
            t = np.einsum("ij,mij->mi", E2, qv) * INV
            hit = (u >= 0) & (w >= 0) & (u + w <= 1) & (t > 0)
            out[idx[k:k + 64]] = hit.sum(axis=1) % 2 == 1
    return out

class _Oracle:
    """The stored body: score candidate bodies against it."""

    def __init__(self, shape):
        from build123d import Compound
        self.shape = shape
        self.skin = Compound(shape.faces())
        self.volume = _mesh_volume(shape) if shape.solids() else 0.0
        self.freeform = any(f.geom_type.name not in ("PLANE", "CYLINDER", "CONE", "SPHERE", "TORUS")
                            for f in shape.faces())
        self.area = sum(f.area for f in shape.faces())

    def score_doc(self, doc: PartDocument) -> float:
        """score() of the part's solid body, or for a surface-only stored body, how close the surface bodies are."""
        return self.score_ctx(doc.ctx)

    def score_ctx(self, ctx) -> float:
        if self.shape.solids():
            return self.score(ctx.body)
        from build123d import Compound
        sheets = list(ctx.surfaces.values())
        if not sheets:
            return -math.inf
        # (ranked by how far the built surfaces lie from the stored ones first: while only some of them are built,
        # the stored ones still missing are far from every candidate, which would make all placements tie)
        near, far = self.deviation(Compound(sheets), parts=True)
        return -(near + 1e-3 * far)

    def score(self, body) -> float:
        """2 * (volume shared with the stored body) - volume: highest for the body that matches."""
        if body is None:
            return -math.inf
        vol = body.volume
        self._last = (body, vol)  # (_try_kinds reads the volume of the body just scored from here)
        if not math.isfinite(vol) or vol > 1e15 or (vol < 1e-9 and self.volume > 0):
            return -math.inf  # degenerate geometry
        # (candidates often build the same body again, e.g. other planes or ways round that give one result:
        # the shared volume is reused for a body with the same volume, area, extent and centroid)
        try:
            bb, c = body.bounding_box(optimal=False), body.center()  # (the key only tells bodies apart)
            key = tuple(round(v, 6) for v in (vol, sum(f.area for f in body.faces()), bb.min.X, bb.min.Y, bb.min.Z,
                                              bb.max.X, bb.max.Y, bb.max.Z, c.X, c.Y, c.Z))
        except Exception:
            key = None
        cache = self.__dict__.setdefault("_scores", {})
        if key is not None and key in cache:
            return cache[key]
        s = 2 * self._common(body, vol) - vol
        if key is not None:
            cache[key] = s
        return s

    def _common(self, body, vol: float) -> float:
        from nanocct.BRepAlgoAPI import BRepAlgoAPI_Common
        from nanocct.NCollection import NCollection_List__TopoDS_Shape
        from build123d import Shape

        def one(x):
            out = NCollection_List__TopoDS_Shape()
            out.Append(x.wrapped)
            return out
        analytic = ("PLANE", "CYLINDER", "CONE", "SPHERE", "TORUS")
        freeform = any(f.geom_type.name not in analytic for f in body.faces()) or self.freeform
        # booleans against some stored bodies fail every time (seconds each, then sampled anyway): after a few
        # failures with no success, go straight to sampling
        fails = self.__dict__.setdefault("_bool", [0, 0, 0])  # [failures, successes, slow ones (> 0.5 s)]
        try:  # a fuzzy boolean copes with the faces the two bodies share (it can hang on freeform faces)
            if freeform or (fails[0] >= 3 and fails[1] == 0) or fails[2] >= 2:
                raise RuntimeError  # ... or they are slow on this geometry: rank by sampling (the match is checked apart)
            cap = min(vol, self.volume)
            t0 = time.monotonic()
            for fuzzy in (0.0, 1e-5):  # plain first (faster); fuzzy copes with faces the two bodies share
                op = BRepAlgoAPI_Common()
                op.SetArguments(one(body))
                op.SetTools(one(self.shape))
                op.SetNonDestructive(True)  # (both are used again: a boolean widens their tolerances otherwise)
                if fuzzy:
                    op.SetFuzzyValue(fuzzy)
                op.Build()
                common = Shape.cast(op.Shape()).volume if op.IsDone() else -1.0
                if -1e-9 <= common <= cap * 1.02 + 1e-9:  # a possible value (small ones are checked below)
                    break
            if time.monotonic() - t0 > 0.5:
                fails[2] += 1
            if common >= -1e-9:
                if -1e-9 <= common <= cap * 1.02 + 1e-9 and common >= 0.5 * cap:  # (OCC volumes of freeform
                    fails[1] += 1  # faces are off by ~1%; a failed boolean can return an operand or nothing)
                    return min(common, cap)
                if -1e-9 <= common <= cap * 1.02 + 1e-9:  # small: confirm by sampling (booleans fail silently)
                    sampled = self._sampled(body, vol)
                    ok = abs(sampled - common) <= 0.1 * cap
                    fails[1 if ok else 0] += 1
                    return min(common, cap) if ok else sampled
            fails[0] += 1
        except Exception:
            if not freeform:
                fails[0] += 1
        return self._sampled(body, vol)

    def _sampled(self, body, vol: float) -> float:
        """Common volume estimated from points sampled in the body (inside both triangle meshes)."""
        import numpy as np
        bb = body.bounding_box()
        span = [bb.max.X - bb.min.X, bb.max.Y - bb.min.Y, bb.max.Z - bb.min.Z]
        if not all(math.isfinite(v) and 0 <= v < 1e7 for v in span):
            return 0.0  # degenerate candidate geometry (unbounded): shares nothing
        rng = np.random.default_rng(0)
        n = 4000 if self.__dict__.get("_bool", [0, 0, 0])[2] >= 2 else 1200  # the ranking itself: more points
        pts = rng.uniform([bb.min.X, bb.min.Y, bb.min.Z], [bb.max.X, bb.max.Y, bb.max.Z], (n, 3))
        mine = _triangles(body, bb=bb)
        if mine is None or self._tris() is None:
            return 0.0
        ins = pts[_inside_mesh(mine, pts)]
        if not len(ins):
            return 0.0
        return vol * float(_inside_mesh(self._tris(), ins, self._grid()).mean())

    def _tris(self):
        if not hasattr(self, "_mesh"):
            self._mesh = _triangles(self.shape)
        return self._mesh

    def _grid(self):
        if not hasattr(self, "_mesh_grid"):
            self._mesh_grid = _mesh_grid(self._tris()) if self._tris() is not None else None
        return self._mesh_grid

    def on_boundary(self, pnt) -> bool:
        from build123d import Vertex
        if not self.area:  # (no stored body)
            return False
        return self.skin.distance_to(Vertex(pnt.X, pnt.Y, pnt.Z)) < TOL

    def deviation(self, body, parts: bool = False, tick=lambda: None):
        """Largest distance between sample points (vertices, points along edges) of either body and the other
        body's boundary. Face centres are not used: a face's centroid can lie in a hole or outside a concave face.
        parts=True returns (body's points to the stored boundary, stored points to the body's) instead.
        tick() is called before each measurement: it may raise to stop."""
        from build123d import Compound, Vertex

        def samples(shape):
            return [e.position_at(t) for e in shape.edges() for t in (0.0, 0.25, 0.5, 0.75)]
        def far(shape, points):
            most = 0.0
            for p in points:
                tick()
                d = shape.distance_to(Vertex(p.X, p.Y, p.Z))
                most = max(most, d if d == d else math.inf)  # (not a number: nothing is known of that point)
            return most
        d1, d2 = far(self.skin, samples(body)), far(Compound(body.faces()), samples(self.shape))
        return (d1, d2) if parts else max(d1, d2)

def _try(doc: PartDocument, oracle: _Oracle, ftype: str, name: str, variants: list[dict]) -> dict:
    """Add the feature with each parameter variant and keep the one whose body agrees best with the stored body."""
    return _try_kinds(doc, oracle, [ftype], name, variants)

def _volume(doc: PartDocument) -> float:
    try:
        return doc.body.volume if doc.body is not None else 0.0
    except Exception:
        return 0.0


def _exact(oracle: "_Oracle", body, s0: float, v0: float, s: float, v: float, faces_ok=None) -> bool:
    """Did adding a feature change the body only where it agrees with the stored body? A matching boss adds
    material the stored body has and a matching cut removes material it lacks: the score gains |change|.
    `faces_ok`: a function giving _faces_on_body(body, tagged faces), when the caller shares its answer."""
    if not math.isfinite(s0):  # no body yet: an empty part scores 0
        s0 = 0.0
    dv = abs(v - v0)
    if not (oracle.shape.solids() and dv > 1e-9 and s - s0 >= dv * (1 - 1e-3) - 1e-6):
        return False
    # consistent with the stored body; complete too (a shorter boss is consistent) only if the faces SOLIDWORKS
    # tagged with this feature are all there
    return bool(_TAGGED[0]) and body is not None and (faces_ok or (lambda: _faces_on_body(body, _TAGGED[0])))()


def _tagged_ok(oracle: "_Oracle", body, s0: float, v0: float, s: float, v: float, faces_ok=None) -> bool:
    """Does a candidate have the faces SOLIDWORKS tagged with the feature (ranked before its score)? A cut must
    also remove only material the stored body lacks: a cut that goes too deep keeps its tagged walls (they
    run on past them). An addition need not be all there (later cuts carve it)."""
    if not (_TAGGED[0] and body is not None and body.solids()):
        return False
    if v < v0 - 1e-9:
        s0 = s0 if math.isfinite(s0) else 0.0
        if s - s0 < (v0 - v) * (1 - 1e-3) - 1e-6:
            return False
    return (faces_ok or (lambda: _faces_on_body(body, _TAGGED[0])))()


def _drop(doc: PartDocument, names) -> None:
    """Remove features (those of `names` the document has) and rebuild once: one at a time, those still to go would
    be built again."""
    gone = [f for f in doc.features if f["name"] in set(names)]
    for f in gone[:-1]:
        doc.features.remove(f)
    if gone:
        doc.delete_feature(gone[-1]["name"], with_children=False)


def _trial(doc: PartDocument, ftype: str, params: dict, name: str):
    """The build state after adding one feature to the end of the part, without touching the document."""
    from openswx.core.features import build
    ctx = copy.copy(doc.ctx)
    for fld in ("surfaces", "planes", "panels", "anchors", "sketches", "tools", "info", "axes", "points", "csys", "curves"):
        setattr(ctx, fld, dict(getattr(ctx, fld)))
    if ctx.sheet is not None:
        ctx.sheet = dict(ctx.sheet)
    build(ctx, ftype, copy.deepcopy(params), name)
    return ctx


def _body_volume(body) -> float:
    try:
        return body.volume if body is not None else 0.0
    except Exception:
        return 0.0


def _try_kinds(doc: PartDocument, oracle: _Oracle, ftypes: list[str], name: str, variants: list[dict]) -> dict:
    # ranked by (has the faces SOLIDWORKS tagged with this feature, agreement with the stored body): later
    # features can add material where a wrong, larger candidate overlaps the stored body more than the right one
    best, best_score = None, (False, -math.inf)
    s0, v0 = oracle.score_doc(doc), _volume(doc)
    for ftype, params in itertools.product(ftypes, variants):
        _check_time()
        try:  # on a copy of the part's build state: no full regeneration per candidate
            ctx = _trial(doc, ftype, params, name)
        except Exception:
            continue
        memo: list = []  # (both checks ask whether the tagged faces are on this body: answered once)

        def faces_ok(body=ctx.body, memo=memo):
            if not memo:
                memo.append(bool(_TAGGED[0]) and body is not None and _faces_on_body(body, _TAGGED[0]))
            return memo[0]
        if best_score[0] and not faces_ok():  # (a candidate with the tagged faces is in hand: one without them
            continue  # ranks below it whatever its score, so it is not scored)
        s = oracle.score_ctx(ctx)
        last = getattr(oracle, "_last", (None,))
        v = last[1] if last[0] is ctx.body and ctx.body is not None else _body_volume(ctx.body)
        exact = _exact(oracle, ctx.body, s0, v0, s, v, faces_ok)
        tagged = exact or _tagged_ok(oracle, ctx.body, s0, v0, s, v, faces_ok)
        if (tagged, s) > (best_score[0], best_score[1] + 1e-6):
            best, best_score = (ftype, params), (tagged, s)
        if exact:  # no need to look further
            break
    if best is None:
        raise RebuildError(f"{name}: no variant builds")
    return doc.add_feature(best[0], best[1], name=name)

def _faces_on_body(body, faces, tol: float = 1e-3, share: float = 0.98) -> bool:
    """Do the given stored faces lie on the body's boundary (nearly all points along each face's edges)?
    (A later feature can extend a face beyond this one, a coplanar boss keeping the earlier tag; a lower
    `share` lets such features pass, but over the sample parts it lets more wrong ones through.) Points beyond
    the body's bounding box are left out: a later mirror or pattern merges its copy into the same face (a pipe
    run mirrored to full length); each face still needs points within the box."""
    from build123d import Compound, Vertex
    skin = Compound(body.faces())
    bb = body.bounding_box()

    def near(p):
        return (bb.min.X - tol <= p.X <= bb.max.X + tol and bb.min.Y - tol <= p.Y <= bb.max.Y + tol
                and bb.min.Z - tol <= p.Z <= bb.max.Z + tol)
    for fc in faces:
        pts = [e.position_at(t) for e in fc.edges() for t in (0.0, 0.5)]
        if not pts:
            continue
        pts = [p for p in pts if near(p)]
        if not pts:
            return False
        allowed, off = len(pts) - share * len(pts), 0  # (points that may be off it; stop once more are)
        for p in pts:
            if skin.distance_to(Vertex(p.X, p.Y, p.Z)) > tol:
                off += 1
                if off > allowed + 1e-9:
                    return False
    return True

def _tagged_faces(path: str, config, fid: int, oracle: "_Oracle", cache: dict, anywhere: bool = False) -> list:
    """Faces of the stored body that SOLIDWORKS tagged (FACE_ID_2001) as made by feature `fid` (`anywhere`:
    also faces a later feature changed, whose records name `fid` further down)."""
    from build123d import Vector
    from openswx.exchange.sldprt import face_geometry, part_face_ids
    if "entries" not in cache:
        try:
            cache["entries"] = part_face_ids(path, config)
        except Exception:
            cache["entries"] = []
    centres = oracle.__dict__.get("_centres")
    if centres is None:
        centres = oracle.__dict__["_centres"] = [(fc, fc.center()) for fc in oracle.shape.faces()]
    out = []
    for e in cache["entries"]:
        if len(e["ids"]) < 2 or (e["ids"][1] != fid if not anywhere else fid not in e["ids"][1:]):
            continue  # the creating feature (later records name the faces it came from)
        g = face_geometry(e)
        if not g or "center" not in g:
            continue
        c = g["center"]
        best = min(centres, key=lambda fc: (fc[1] - Vector(*c)).length)[0]
        out.append(best)
    return out

def _boxes_meet(a, b, tol: float) -> bool:
    return all(getattr(a.min, k) <= getattr(b.max, k) + tol and getattr(b.min, k) <= getattr(a.max, k) + tol for k in "XYZ")


def _differences(stored, cur) -> tuple[list, list]:
    """(solids the stored body has and `cur` lacks, solids `cur` has and the stored body lacks), worked out on
    copies: a boolean changes the shapes it is given (features/_lend.py)."""
    from openswx.core.features import _valid, own_copy
    return tuple(_valid(own_copy(a) - own_copy(b)).solids() for a, b in ((stored, cur), (cur, stored)))


def _missing(doc: PartDocument, oracle: "_Oracle") -> tuple[list, list]:
    """_differences of the stored body and the part so far, kept for the next question about the same body."""
    was = oracle.__dict__.get("_missing")
    if was is None or was[0] is not doc.body:
        was = oracle.__dict__["_missing"] = (doc.body, _differences(oracle.shape, doc.body))
    return was[1]


def _add_stored(doc: PartDocument, oracle: "_Oracle", params: dict, name: str) -> bool:
    """Add an import that carries the stored body as its result; False when it cannot be added."""
    try:
        doc.add_feature("import", params, name=name)
    except DocumentError:
        return False
    a, b = _body_key(doc.body)[1:], _body_key(oracle.shape)[1:]  # (faces, edges, extents)
    if a[:2] == b[:2] and all(abs(x - y) <= 1e-4 for x, y in zip(a[2:], b[2:])):
        oracle.__dict__["_carried"] = doc.body
    return True


def _is_stored(doc: PartDocument, oracle: "_Oracle") -> bool:
    """Whether the part's body is the stored body itself, brought in as the result of its last import."""
    return doc.body is not None and oracle.__dict__.get("_carried") is doc.body


def _size(doc: PartDocument, oracle: "_Oracle") -> tuple[float, float]:
    """Volume and area of the part's body. The stored body itself is not measured a second time: written and read
    again, some damaged ones give another volume, and large ones take a minute."""
    if _is_stored(doc, oracle):
        return oracle.volume, oracle.area
    return _mesh_volume(doc.body), sum(f.area for f in doc.body.faces())


def _deviation(doc: PartDocument, oracle: "_Oracle") -> float:
    return 0.0 if _is_stored(doc, oracle) else oracle.deviation(doc.body)


def _import_delta(doc: PartDocument, oracle: "_Oracle", path: str, config, name: str, fid: int, cache: dict,
                  whole: bool = False) -> str | None:
    """Add a feature that is not decoded as its contribution read off the stored body: the material the stored
    body has and the part lacks (or the reverse, for cuts) next to the faces tagged with the feature's id.
    "imported", "present" (nothing to add: an earlier recovered profile already holds it) or None."""
    from build123d import Vertex
    from openswx.core.features import encode_shape
    tagged = _tagged_faces(path, config, fid, oracle, cache)
    if not tagged and not whole:  # (an imported base body: all of the material the part lacks so far)
        return None
    cur = doc.body
    pieces = {"add": oracle.shape.solids() if cur is None else [], "cut": []}
    if cur is not None:
        try:
            pieces["add"], pieces["cut"] = _missing(doc, oracle)
        except Exception:
            return None

    boxes = [(fc, fc.bounding_box(optimal=False)) for fc in tagged]

    def touches(sol):
        # (a face whose box is clear of the piece's is too: measuring the distance of every pair took minutes on a
        # part with many rounds. The quick box can stop short of a tilted round face, hence the margin)
        box = sol.bounding_box(optimal=False)
        return any(sol.distance_to(Vertex(*fc.center())) < 1e-3 or sol.distance_to(fc) < 1e-3
                   for fc, b in boxes if _boxes_meet(box, b, 1e-3 + 0.01 * (b.diagonal + box.diagonal)))
    from build123d import Compound
    real = {op: [s for s in pieces[op] if s.volume > 1e-9] for op in pieces}
    kept = {op: [s for s in real[op] if whole or touches(s)] for op in real}
    if cur is not None and any(kept.values()) and all(len(kept[op]) == len(real[op]) for op in real):
        # every difference is this feature's: the result is the stored body itself. It goes with the feature
        # (used while the body before it is unchanged), sparing a boolean that can take the kernel minutes
        # on pieces sharing many faces with the body
        tools = {op: (v[0] if len(v) == 1 else Compound(v)) for op, v in kept.items() if v}
        first = "add" if "add" in tools else "cut"
        params = {"brep": encode_shape(tools[first]), "op": first, "source": "stored body",
                  "result": encode_shape(oracle.shape), "base": _body_key(cur)}
        if first == "add" and "cut" in tools:
            params["cut_brep"] = encode_shape(tools["cut"])
        return "imported" if _add_stored(doc, oracle, params, name) else None
    done = False
    for op in ("add", "cut"):
        keep = [s for s in pieces[op] if s.volume > 1e-9 and (whole or touches(s))]
        if not keep:
            continue
        from build123d import Compound
        shape = keep[0] if len(keep) == 1 else Compound(keep)
        nm = name if not done else f"{name} (cut)"
        try:
            doc.add_feature("import", {"brep": encode_shape(shape), "op": op, "source": "stored body"}, name=nm)
        except DocumentError:
            return "imported" if done else None
        done = True
    return "imported" if done else "present"

def _body_key(body) -> list[float]:
    from openswx.core.features import body_key
    return body_key(body)

def _lump(doc: PartDocument, oracle: "_Oracle", name: str) -> str | None:
    """The rest of the part at once: the material the part still lacks (and has too much of) as an imported
    feature named `name`, carrying the stored body as its result (so no fuse is needed now, and edits to the
    features before it still count)."""
    from build123d import Compound
    from openswx.core.features import encode_shape
    cur = doc.body
    try:
        add, cut = (oracle.shape.solids(), []) if cur is None else _missing(doc, oracle)
        pieces = {"add": add, "cut": cut}
    except Exception:
        pieces = {"add": [], "cut": []}
    tools = {op: [x for x in v if x.volume > 1e-9] for op, v in pieces.items()}
    tools = {op: (v[0] if len(v) == 1 else Compound(v)) for op, v in tools.items() if v}
    if not tools:
        return "present" if cur is not None else None
    first = "add" if "add" in tools else "cut"
    params = {"brep": encode_shape(tools[first]), "op": first, "source": "stored body", "result": encode_shape(oracle.shape)}
    if cur is not None:
        params["base"] = _body_key(cur)
    if first == "add" and "cut" in tools:
        params["cut_brep"] = encode_shape(tools["cut"])
    return "imported" if _add_stored(doc, oracle, params, name) else None

def _plane(R, t) -> dict:
    """openswx plane spec of a sketch frame (model = R * sketch + t; columns: sketch x, y, normal)."""
    return {"origin": [float(v) for v in t], "normal": [float(v) for v in R[:, 2]], "x_dir": [float(v) for v in R[:, 0]]}
