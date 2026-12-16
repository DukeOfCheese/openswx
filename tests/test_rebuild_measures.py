"""The SOLIDWORKS history rebuild measures each candidate body once: the shortcuts leave every score unchanged."""
import math
from collections import Counter

from build123d import Box, Location, Vector
from build123d.topology import shape_core

from core_helpers import *  # noqa: F401,F403
from openswx.exchange.sw_rebuild import _base
from openswx.exchange.sw_rebuild._base import _Oracle, _tagged_faces, _try_kinds


def test_score_is_unchanged_by_the_cheap_key_box():
    oracle = _Oracle(Box(10, 10, 10))
    # (a box shifted by half its width shares 5 * 10 * 10 = 500 mm3: 2 * 500 - 1000 = 0)
    assert oracle.score(Box(10, 10, 10).moved(Location((5, 0, 0)))) == pytest.approx(0, abs=1e-6)
    assert len(oracle.__dict__["_scores"]) == 1
    assert oracle.score(Box(10, 10, 10).moved(Location((5, 0, 0)))) == pytest.approx(0, abs=1e-6)
    assert len(oracle.__dict__["_scores"]) == 1  # the identical body was answered from the cache
    sampled = _Oracle(Box(10, 10, 10))
    sampled._bool = [3, 0, 0]  # booleans have failed: the sampled path
    assert abs(sampled.score(Box(10, 10, 10).moved(Location((5, 0, 0))))) <= 0.05 * 1000


def test_sampled_candidate_has_one_optimal_box(monkeypatch):
    counts = Counter()
    real = shape_core.Shape.bounding_box

    def counting(self, tolerance=None, optimal=True):
        if optimal:
            counts[id(self)] += 1
        return real(self, tolerance, optimal)
    monkeypatch.setattr(shape_core.Shape, "bounding_box", counting)
    oracle = _Oracle(Box(10, 10, 10))
    oracle._bool = [3, 0, 0]
    cand = Box(10, 10, 10).moved(Location((5, 0, 0)))
    oracle.score(cand)
    assert counts[id(cand)] == 1  # (_sampled and _triangles used to measure it twice)


def test_try_kinds_reuses_the_scored_volume(monkeypatch):
    def square():
        sk = S.create_sketch("Top")["sketch"]
        S.sketch_rectangle(sk, [0, 0], [10, 10])
        return sk, S.APP.documents[S.APP.active]
    S.new_part("Stored")  # the stored body: the square extruded 10
    sk, ref = square()
    ref.add_feature("extrude", {"sketch": sk, "depth": 10, "end_condition": "Blind", "merge": True})
    assert ref.body.volume == pytest.approx(10 * 10 * 10, rel=1e-6)  # w * h * d
    oracle = _Oracle(ref.body)
    S.new_part("Reuse")
    sk, doc = square()
    calls = []
    real = _base._body_volume
    monkeypatch.setattr(_base, "_body_volume", lambda b: calls.append(b) or real(b))
    saved = _base._TAGGED[0], _base._DEADLINE[0]
    _base._TAGGED[0], _base._DEADLINE[0] = None, math.inf
    variants = [{"sketch": sk, "depth": d, "end_condition": "Blind", "merge": True} for d in (5, 10, 20)]
    try:
        feat = _try_kinds(doc, oracle, ["extrude"], "Pick", variants)
    finally:
        _base._TAGGED[0], _base._DEADLINE[0] = saved
    assert feat["params"]["depth"] == 10
    assert len(calls) == 0  # the volumes score() measured were reused (solid oracle)


def test_tagged_faces_same_as_before(tmp_path):
    from openswx.exchange.sldprt import face_geometry, part_face_ids, read_sldprt
    from openswx.exchange.sw_tree import read_tree
    path = _sw_part(tmp_path, "fil_r5")
    entries = part_face_ids(path, None)
    oracle = _Oracle(read_sldprt(path, None)[0])
    cache: dict = {}
    for f in read_tree(path):
        fid = f["id"]
        new = _tagged_faces(path, None, fid, oracle, cache)
        ref = []
        for e in entries:
            if len(e["ids"]) < 2 or e["ids"][1] != fid:
                continue
            g = face_geometry(e)
            if not g or "center" not in g:
                continue
            ref.append(min(oracle.shape.faces(), key=lambda fc: (fc.center() - Vector(*g["center"])).length))
        assert [tuple(fc.center()) for fc in new] == [tuple(fc.center()) for fc in ref]
