"""Input that made the geometry kernel crash (taking the application and unsaved work with it) or never finish."""

import subprocess
import sys

import pytest

from openswx import session as S


@pytest.fixture
def box(monkeypatch):
    monkeypatch.setenv("OPENSWX_ISOLATE", "on")  # (as in the application; the tests run with it off)
    S.call("new_part", {"name": "Box"})
    S.call("create_sketch", {"plane": "Front"})
    S.call("sketch_rectangle", {"sketch": "Sketch1", "corner1": [0, 0], "corner2": [60, 40]})
    S.call("extrude", {"sketch": "Sketch1", "depth": 20})


def x_face():
    body = S.APP.doc.body
    return next(f"Face{i}" for i, f in enumerate(body.faces()) if abs(f.normal_at().X) > 0.9)


def test_moving_a_face_past_the_other_side_is_an_error(box):
    with pytest.raises(S.CommandError, match="cannot be moved that far"):
        S.call("move_face", {"faces": [x_face()], "distance": -61})
    assert S.APP.doc.body.volume == pytest.approx(48000)
    S.call("move_face", {"faces": [x_face()], "distance": -59})  # and up to there it works
    assert S.APP.doc.body.volume == pytest.approx(1 * 40 * 20)


def test_a_move_that_passes_an_edge_but_is_possible_still_works(box):
    """A 30 mm step on the box: its side moves in 35 mm in the child process, which gives the exact body."""
    S.call("create_sketch", {"plane": "Front"})
    S.call("sketch_rectangle", {"sketch": "Sketch2", "corner1": [100, 0], "corner2": [130, 30]})
    S.call("extrude", {"sketch": "Sketch2", "depth": 10})
    from openswx.core.features import mold
    s = max(S.APP.doc.body.solids(), key=lambda s: s.volume)
    f = next(f for f in s.faces() if abs(f.normal_at().X) > 0.9)
    assert mold._isolated_offset(s, [f], -35.0).volume == pytest.approx(25 * 40 * 20)


@pytest.mark.parametrize("hole, dist", [(False, -10), (False, -12), (True, 5), (True, 6)])
def test_a_cylinder_cannot_be_moved_past_its_axis(hole, dist):
    from build123d import Box, Cylinder

    from openswx.core.features import mold
    s = (Box(60, 40, 20) - Cylinder(5, 20) if hole else Cylinder(10, 30)).solids()[0]
    f = next(f for f in s.faces() if f.geom_type.name == "CYLINDER")
    with pytest.raises(mold.FeatureError, match="radius"):
        mold._offset_faces(s, [f], dist)


@pytest.mark.parametrize("args, words", [
    ({"stock_top": 1e7}, "passes"), ({"stepdown": 1e-6}, "passes"), ({"stepdown": -1}, "stepdown"),
    ({"stepover": -1}, "stepover"), ({"flutes": 0}, "flute"), ({"tolerance": 1e-5}, "tolerance")])
def test_toolpaths_that_would_never_finish_are_refused(box, args, words):
    with pytest.raises(S.CommandError, match=words):
        S.call("cam_generate", args)


def test_a_crash_in_the_child_is_an_isolation_error():
    from openswx.system import isolated
    with pytest.raises(isolated.IsolationError, match="crashed while testing"):
        isolated.compute(isolated._test_crash, "", None, doing="testing")


def test_the_crash_is_real():
    """What the child process is for: the kernel itself still crashes. If this fails, a newer kernel may not need it."""
    code = ("from build123d import Box\nfrom openswx.core.features import mold\ns = Box(60, 40, 20).solids()[0]\n"
            "mold._offset_here(s, [s.faces()[0]], -61.0)")
    if subprocess.run([sys.executable, "-c", code], capture_output=True).returncode in (0, 1):
        pytest.skip("this kernel build answers with an error instead of crashing")
