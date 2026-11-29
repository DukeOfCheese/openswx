"""The meshes the SOLIDWORKS history rebuild scores candidates with: the bulk (STL) reader against the
face-by-face one, and the inside test with a kept grid against a fresh one and against analytic shapes."""
import numpy as np
from build123d import Box, Cylinder, Pos, Sphere

from openswx.exchange.sw_rebuild._base import _inside_mesh, _mesh_grid, _stl_triangles, _tessellate, _triangles


def _shapes():
    return [Box(10, 20, 30) - Pos(5, 0, 0) * Sphere(8), Cylinder(5, 40), Sphere(12) - Box(6, 6, 30)]


def test_stl_triangles_match_the_face_by_face_mesh():
    for s in _shapes():
        bb = s.bounding_box()
        tol = max(1e-3 * (bb.max - bb.min).length, 1e-3)
        v, t = _tessellate(s, tol, 0.2)
        a, b = v[t], _stl_triangles(s, tol, 0.2)
        assert b.shape == a.shape
        # the same triangles (in any order), to the STL format's single precision
        key = lambda m: np.array(sorted(map(tuple, np.round(m.reshape(-1, 9), 3))))  # noqa: E731
        assert np.allclose(key(a), key(b), atol=2e-3)


def test_inside_mesh_with_a_kept_grid():
    rng = np.random.default_rng(0)
    for s in _shapes():
        tri = _triangles(s)
        grid = _mesh_grid(tri)
        bb = s.bounding_box()
        lo, hi = np.array([bb.min.X, bb.min.Y, bb.min.Z]), np.array([bb.max.X, bb.max.Y, bb.max.Z])
        pts = rng.uniform(lo - 0.5 * (hi - lo), hi + 0.5 * (hi - lo), (3000, 3))  # (many beyond the body)
        assert (_inside_mesh(tri, pts, grid) == _inside_mesh(tri, pts)).all()


def test_inside_mesh_against_a_sphere():
    tri = _triangles(Sphere(10))
    rng = np.random.default_rng(1)
    pts = rng.uniform(-15, 15, (4000, 3))
    r = np.linalg.norm(pts, axis=1)
    clear = np.abs(r - 10) > 0.1  # (away from the surface the mesh approximates)
    assert (_inside_mesh(tri, pts, _mesh_grid(tri))[clear] == (r < 10)[clear]).all()
