"""collab_copy_project: a copy of a project as a new one (POST /api/projects/{id}/copy). The tests that run
everywhere use the fake REST server (tests/collab_fakes.py); the live ones need an openswx-collab server program
(skipped without one)."""

from __future__ import annotations

import pytest

pytest.importorskip("openswx_collab_core")
pytest.importorskip("httpx")
pytest.importorskip("msgpack")

from openswx import session as S  # noqa: E402
from test_collab_asm_commands import BASE, BRACKET, FAILS, _more_documents, open_rig, world  # noqa: E402, F401
from test_collab_doc import _home  # noqa: E402, F401
from test_collab_libraries import live, live_world, server, with_library  # noqa: E402, F401


def test_a_copy_is_a_new_project_with_a_default_name(server):  # noqa: F811
    with_library(server)
    got = S.collab_copy_project(project="Arm")
    assert got["name"] == "Arm (copy)" and got["kind"] == "project" and got["role"] == "owner"
    assert got["pins_to_source"] == 0 and got["pins_dropped"] == 0 and got["from"] == "p2" and got["org_visible"] is True and got["id"]
    assert server.copies == [("p2", {"name": "Arm (copy)", "kind": "project"})]


def test_a_copy_can_be_named_and_made_a_library(server):  # noqa: F811
    with_library(server)
    got = S.collab_copy_project(project="Arm", name="Arm work", library=True)
    assert got["name"] == "Arm work" and got["kind"] == "library"
    assert server.copies[-1][1] == {"name": "Arm work", "kind": "library"}


def test_a_long_name_still_gets_a_valid_default(server):  # noqa: F811
    with_library(server)
    server.projects["p2"]["name"] = "x" * 200
    S.collab_copy_project(project="p2")
    assert len(server.copies[-1][1]["name"]) <= 200


@pytest.mark.parametrize("status", [402, 404, 422, 429])
def test_refusals_raise_with_the_servers_words(server, status):  # noqa: F811
    with_library(server)
    server.project_copy = (status, {"detail": "no way"})
    with pytest.raises(FAILS, match="copying the project: no way"):
        S.collab_copy_project(project="Arm")


@pytest.mark.parametrize("answer", [[], "x", {"name": "no id"}, {"id": "p7", "name": "flat"}, {"project": {"id": 7}}, {"project": "x"}])
def test_a_hostile_answer_raises(server, answer):  # noqa: F811
    with_library(server)
    server.project_copy = (201, answer)
    with pytest.raises(FAILS, match="not a project"):
        S.collab_copy_project(project="Arm")


def test_counts_are_plain_numbers(server):  # noqa: F811
    with_library(server)
    server.project_copy = (201, {"project": {"id": "p7", "name": "c", "org_id": "o1", "role": "owner", "kind": "project"},
                                 "from": "p2", "documents": "3", "folders": True, "pins_to_source": -1})
    got = S.collab_copy_project(project="Arm")
    assert (got["documents"], got["folders"], got["pins_to_source"]) == (0, 0, 0) and got["id"] == "p7"


def test_pins_dropped_is_returned(server):  # noqa: F811
    with_library(server)
    server.pins_dropped = 3
    assert S.collab_copy_project(project="Arm")["pins_dropped"] == 3


def test_an_older_server_without_pins_dropped_says_zero(server):  # noqa: F811
    with_library(server)
    server.project_copy = (201, {"project": {"id": "p7", "name": "c", "org_id": "o1", "role": "owner", "kind": "project"},
                                 "from": "p2", "documents": 2, "folders": 1, "pins_to_source": 1})
    got = S.collab_copy_project(project="Arm")
    assert got["pins_dropped"] == 0 and got["pins_to_source"] == 1


@pytest.mark.parametrize("bad", [-1, True, "2", 1.5, None, [2]])
def test_a_bad_pins_dropped_is_zero(server, bad):  # noqa: F811
    with_library(server)
    server.project_copy = (201, {"project": {"id": "p7", "name": "c", "org_id": "o1", "role": "owner", "kind": "project"},
                                 "from": "p2", "pins_dropped": bad})
    assert S.collab_copy_project(project="Arm")["pins_dropped"] == 0


@pytest.mark.parametrize("body", [[], "no route", 7])
def test_a_404_with_a_json_body_that_is_not_an_object_is_still_not_a_missing_route(server, body):  # noqa: F811
    with_library(server)
    server.project_copy = (404, body)
    with pytest.raises(FAILS, match="copying the project"):
        S.collab_copy_project(project="Arm")


def test_a_missing_project_with_a_plain_404_is_not_an_old_server(server):  # noqa: F811
    with_library(server)
    server.project_copy = (404, {"error": "no such project"})  # (a JSON body: the route exists)
    with pytest.raises(FAILS, match="copying the project"):
        S.collab_copy_project(project="Arm")


def test_a_server_without_the_copy_route_says_so_on_a_bare_404(server):  # noqa: F811
    with_library(server)
    server.project_copy = (404, b"")  # (an empty body: the router has no such route)
    with pytest.raises(FAILS, match="does not know copies"):
        S.collab_copy_project(project="Arm")


def test_a_server_without_the_copy_route_says_so(server):  # noqa: F811
    with_library(server)
    server.project_copy = (405, "Method Not Allowed")  # (a string body: no JSON object, no detail)
    with pytest.raises(FAILS, match="does not know copies"):
        S.collab_copy_project(project="Arm")


def test_an_unknown_project_raises(server):  # noqa: F811
    with pytest.raises(FAILS, match="no project"):
        S.collab_copy_project(project="Nothing")


def test_offline_raises(server):  # noqa: F811
    with_library(server)
    server.down = True
    with pytest.raises(FAILS):
        S.collab_copy_project(project="Arm")
    assert server.copies == []


@live
def test_live_copy_a_used_library(live_world):  # noqa: F811
    a, org = live_world["a"], live_world["org"]
    lib = a.call("collab_create_project", name="Fasteners", org=org, library=True)
    got = a.call("collab_set_library", project=lib["id"], library=False)
    assert got["converted"] is True  # (not used yet: converts)
    a.call("collab_set_library", project=lib["id"], library=True)
    made = a.call("collab_copy_project", project=lib["id"], name="Fasteners work")
    assert made["kind"] == "project" and made["role"] == "owner" and made["org_id"] == org
    assert made["documents"] == 0 and made["pins_to_source"] == 0
    assert a.fails("collab_copy_project", project="0123456789abcdef0123456789abcdef")
