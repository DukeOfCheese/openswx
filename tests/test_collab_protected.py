"""The per-user paths of a collaborative document come from the wheel, and the helpers around them."""
import copy

import pytest

pytest.importorskip("openswx_collab_core")

from openswx.collab import protected as P  # noqa: E402


def test_paths_come_from_the_wheel():
    for path in (("mate_counter",), ("large_assembly_mode",), ("active_alternate_position",),
                 ("explode", "active"), ("rollback",)):
        assert path in P.PATHS


def test_strip_removes_nested_paths_only():
    d = {"explode": {"steps": [1], "active": True}, "mate_counter": 3, "x": 1}
    before = copy.deepcopy(d)
    assert P.strip(d) == {"explode": {"steps": [1]}, "x": 1}
    assert d == before


def test_same_ignores_per_user_paths():
    a = {"explode": {"steps": [1], "active": True}, "rollback": 2, "x": 1}
    b = {"explode": {"steps": [1]}, "active_config": "Big", "x": 1}
    assert P.same(a, b)
    assert not P.same(a, {**b, "x": 2})
    assert not P.same(a, {**b, "explode": {"steps": [2]}})


def test_carry_keeps_this_users_view():
    got = P.carry({"explode": {"steps": []}},
                  {"explode": {"steps": [9], "active": True}, "active_config": "Big"})
    assert got == {"explode": {"steps": [], "active": True}, "active_config": "Big"}


def test_carry_leaves_a_shared_value_of_another_shape_alone():
    assert P.carry({"explode": 5}, {"explode": {"active": True}}) == {"explode": 5}


def test_view_reads_attributes_without_serialising():
    class Doc:
        rollback, active_config, journal = 2, None, ["x"]
        explode = {"steps": [1], "active": True}

    assert P.view(Doc()) == {"rollback": 2, "explode": {"active": True}}  # (the journal is the server's)
