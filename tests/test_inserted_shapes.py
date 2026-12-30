"""The shape of an inserted part (Insert Part, Mirror Part) stored in a cloud part (openswx/core/inserted.py).

Volumes are compared with the products of the blocks' sides. `asked` lists every path that Python opens or asks the disk
about, so a test sees that a file was not looked at."""

# ruff: noqa: F811 (fixtures are imported, then asked for by name)

from __future__ import annotations

import builtins
import copy
import io
import json
import os
import threading
from pathlib import Path

import pytest

pytest.importorskip("openswx_collab_core")
pytest.importorskip("httpx")
pytest.importorskip("msgpack")

from openswx import session as S  # noqa: E402
from openswx.collab import doc as D  # noqa: E402
from openswx.core import inserted  # noqa: E402
from openswx.core.document import PartDocument  # noqa: E402
from openswx.system import shares  # noqa: E402
from collab_fakes import SERVER, FakeNet, accepted, remote, settle, welcome, wire  # noqa: E402
from test_collab_doc import META, _home  # noqa: E402, F401 (a fresh home and documents folder for every test)
from test_files_asm_plan import put_in  # noqa: E402
from test_files_transfer import assembly_using, docs, events, move, net, server, trash  # noqa: E402, F401

KEY = "stored_shape"
CUBE = 10.0 ** 3
HOST = 40 * 30 * 5.0  # the block that the others are inserted into, away from them


def vol(v):
    return pytest.approx(v, rel=1e-6)


def cube_file(path: Path, side: float = 10.0) -> Path:
    """A cube with a corner at the origin saved to `path`, closed again."""
    active = S.APP.active
    S.new_part(path.stem)
    sk = S.create_sketch("Front")["sketch"]
    S.sketch_rectangle(sk, [0, 0], [side, side])
    S.extrude(sk, side)
    path.parent.mkdir(parents=True, exist_ok=True)
    S.save_part(str(path))
    S.close_document(S.APP.active)
    if active in S.APP.documents:
        S.APP.active = active
    return path


def host() -> PartDocument:
    S.new_part("Host")
    sk = S.create_sketch("Front")["sketch"]
    S.sketch_rectangle(sk, [100, 100], [140, 130])
    S.extrude(sk, 5)
    return S.APP.doc


def insert(path: str, **args) -> dict:
    """Insert Part, as the user."""
    return S.call("insert_part", {"path": path, **args}, "ui")


def let(go):
    """`go()`, an agent's request, once the user has said yes to what it takes into the Cloud. (When it also asks about files that
    the user did not choose, that answer is returned.)"""
    out = go()
    if out.get("needs") != "inserted_files" or out["files"]:
        return out
    assert out["goes"]
    [q] = S.call("inserted_file_requests", {}, "ui")["requests"]
    S.call("answer_inserted_files", {"id": q["id"], "answer": "upload"}, "ui")
    return go()


def go_cloud(net):
    """The open part made a cloud part as collab_enable does, against the fake server of test_files_transfer."""
    out = S.call("collab_enable", {"project": "p1"}, "ui")
    c = D.client_for(S.APP.doc)
    net.connect(c.doc_id, welcome(0, changes=[]))
    settle(c)
    return out, c


def other_client(content: dict, doc_id: str = "other"):
    """What another computer shows of `content` (blobs in)."""
    n = FakeNet()
    n.on_attach = lambda c: threading.Timer(0.05, lambda: n.connect(doc_id, welcome(3, content=wire(content)))).start()
    doc = D.DocClient.open(SERVER, doc_id, META, network=n, timeout=5)
    S.APP.documents["Other"] = doc
    S.APP.active = "Other"
    return doc, n


def whole(c) -> dict:
    """The cloud part of client `c` with its blobs in, as another client gets it."""
    return c.blobs.internalize(c._content(), strict=True)


def legacy(path, **params) -> dict:
    """A cloud part as openswx 0.8.0 made it: an inserted part with only the path of its file."""
    return {**PartDocument("Old").to_dict(), "features": [
        {"id": "a1", "name": "Insert Part1", "type": "insert_part", "suppressed": False,
         "params": {"path": str(path), "position": None, "rotation": None, "op": "join", "merge": False, **params}}]}


def the(doc, name="Insert Part1") -> dict:
    return doc.find(name)


def error(doc, name="Insert Part1") -> str:
    return (doc.state.get(name) or {}).get("error") or ""


@pytest.fixture
def asked(monkeypatch):
    """Every path that is opened, or whose existence or date is asked for, from Python."""
    seen: list[str] = []

    def through(owner, name):
        real = getattr(owner, name)

        def call(*a, **kw):
            if a and isinstance(a[0], (str, os.PathLike)):
                seen.append(os.fspath(a[0]).replace("\\", "/"))
            return real(*a, **kw)
        monkeypatch.setattr(owner, name, call)
    for name in ("exists", "is_file", "is_dir", "resolve", "read_text", "read_bytes", "stat", "open"):
        through(Path, name)
    for name in ("exists", "isfile", "isdir", "getmtime", "getsize", "realpath"):
        through(os.path, name)
    for name in ("stat", "lstat", "access", "scandir", "listdir"):
        through(os, name)
    through(io, "open")
    through(builtins, "open")
    return seen


def touched(asked, path) -> list[str]:
    return [a for a in asked if a.lower().endswith("/" + Path(path).name.lower())]


# ------------------------------------------------------------------------------------------ a local part


def test_a_local_part_keeps_the_path_only_and_follows_its_file(tmp_path):
    f = cube_file(tmp_path / "Cube.oswprt")
    host()
    name = insert(str(f), merge=False)["feature"]
    assert KEY not in the(S.APP.doc, name) and S.APP.doc.body.volume == vol(HOST + CUBE)
    S.save_part(str(tmp_path / "Host.oswprt"))
    S.close_document(S.APP.active)
    cube_file(f, 20)
    S.open_part(str(tmp_path / "Host.oswprt"))
    assert S.APP.doc.body.volume == vol(HOST + 20 ** 3)
    assert KEY not in json.loads((tmp_path / "Host.oswprt").read_text(encoding="utf-8"))["features"][-1]


def test_update_from_file_reads_the_file_of_a_local_part_again(tmp_path):
    f = cube_file(tmp_path / "Cube.oswprt")
    host()
    name = insert(str(f), merge=False)["feature"]
    assert S.call("update_inserted_part", {"name": name}, "ui")["changed"] is False
    cube_file(f, 20)
    assert S.call("update_inserted_part", {"name": name}, "ui")["changed"] is True
    assert S.APP.doc.body.volume == vol(HOST + 20 ** 3) and KEY not in the(S.APP.doc, name)
    f.unlink()
    with pytest.raises(S.CommandError):
        S.call("update_inserted_part", {"name": name}, "ui")
    assert S.APP.doc.body.volume == vol(HOST + 20 ** 3)


def test_update_from_file_is_for_inserted_parts(tmp_path):
    host()
    with pytest.raises(S.CommandError, match="not an inserted part"):
        S.call("update_inserted_part", {"name": "Boss-Extrude1"}, "ui")


# ------------------------------------------------------------------------------------------ a cloud part


@pytest.mark.parametrize("there", ["no file", "another file"])
def test_the_others_get_the_shape_whatever_is_at_the_path_on_their_computer(server, net, tmp_path, asked, there):
    f = cube_file(tmp_path / "Cube.oswprt")
    host()
    _, c = go_cloud(net)
    insert(str(f), position=[0, 0, 50], merge=False)
    assert S.APP.doc.body.volume == vol(HOST + CUBE)
    sent = whole(c)
    f.unlink()
    if there == "another file":
        cube_file(f, 20)
    asked.clear()
    doc, _ = other_client(sent)
    assert doc.body.volume == vol(HOST + CUBE) and not error(doc)
    assert doc.body.bounding_box().max.Z == pytest.approx(60, abs=1e-6)
    S.call("rebuild", {}, "ui")
    S.call("edit_feature", {"name": "Insert Part1", "params": {"position": [0, 0, 70]}}, "ui")
    assert doc.body.volume == vol(HOST + CUBE) and doc.body.bounding_box().max.Z == pytest.approx(80, abs=1e-6)
    assert touched(asked, f) == []


def test_the_body_travels_as_a_blob_and_an_edit_does_not_send_it_again(server, net, tmp_path):
    S.new_part("Plate")  # (enough faces for a long string)
    sk = S.create_sketch("Front")["sketch"]
    S.sketch_rectangle(sk, [0, 0], [100, 100])
    for i in range(9):
        for j in range(9):
            S.sketch_circle(sk, [10 + 10 * i, 10 + 10 * j], 3)
    S.extrude(sk, 10)
    S.save_part(str(tmp_path / "Plate.oswprt"))
    S.close_document(S.APP.active)
    host()
    _, c = go_cloud(net)
    insert(str(tmp_path / "Plate.oswprt"), merge=False)
    [ops] = [m["ops"] for m in net.changes(c.doc_id)]
    assert "$blob" in json.dumps(ops) and len(json.dumps(ops)) < 5000
    S.call("edit_feature", {"name": "Insert Part1", "params": {"position": [1, 2, 3]}}, "ui")
    assert KEY not in json.dumps(net.changes(c.doc_id)[-1]["ops"])


def test_mirror_part_stores_the_shape_as_read_and_position_and_plane_stay_editable(server, net, tmp_path):
    f = cube_file(tmp_path / "Cube.oswprt")
    host()
    _, c = go_cloud(net)
    name = S.call("mirror_part", {"path": str(f), "plane": "Front"}, "ui")["feature"]
    f.unlink()
    doc, _ = other_client(whole(c))
    box = [s for s in doc.body.solids() if s.volume == vol(CUBE)][0].bounding_box()
    assert (box.min.Z, box.max.Z) == (pytest.approx(-10, abs=1e-6), pytest.approx(0, abs=1e-6))
    S.call("redefine_feature", {"name": name, "command_name": "mirror_part",
                                "args": {"path": str(f), "plane": "Right", "position": [0, 0, 7]}}, "ui")
    box = [s for s in doc.body.solids() if s.volume == vol(CUBE)][0].bounding_box()
    assert (box.min.X, box.min.Z) == (pytest.approx(-10, abs=1e-6), pytest.approx(7, abs=1e-6))
    assert the(doc, name)["params"]["mirror"] == "Right" and inserted.holds(the(doc, name))


def test_a_changed_file_comes_in_by_update_from_file_only_and_undo_takes_it_back(server, net, tmp_path):
    f = cube_file(tmp_path / "Cube.oswprt")
    host()
    _, c = go_cloud(net)
    name = insert(str(f), position=[0, 0, 50], merge=False)["feature"]
    sent = len(net.changes(c.doc_id))
    out = S.call("update_inserted_part", {"name": name}, "ui")
    assert out["changed"] is False and len(net.changes(c.doc_id)) == sent  # (the same shape: nothing is sent)
    cube_file(f, 20)
    S.call("rebuild", {}, "ui")
    assert S.APP.doc.body.volume == vol(HOST + CUBE)
    assert S.call("update_inserted_part", {"name": name}, "ui")["changed"] is True
    assert S.APP.doc.body.volume == vol(HOST + 20 ** 3) and len(net.changes(c.doc_id)) == sent + 1
    assert the(S.APP.doc, name)["params"]["position"] == [0, 0, 50]
    assert S.APP.doc.body.bounding_box().max.Z == pytest.approx(70, abs=1e-6)
    S.call("undo", {}, "ui")
    assert S.APP.doc.body.volume == vol(HOST + CUBE) and inserted.holds(the(S.APP.doc, name))
    S.call("redo", {}, "ui")
    assert S.APP.doc.body.volume == vol(HOST + 20 ** 3)


def test_a_file_that_cannot_be_read_changes_nothing(server, net, tmp_path):
    f = cube_file(tmp_path / "Cube.oswprt")
    host()
    _, c = go_cloud(net)
    name = insert(str(f), merge=False)["feature"]
    sent, was = len(net.changes(c.doc_id)), copy.deepcopy(the(S.APP.doc, name))
    f.write_text("no part", encoding="utf-8")
    for cmd, args in (("update_inserted_part", {"name": name}),
                      ("update_inserted_part", {"name": name, "path": str(tmp_path / "none.oswprt")}),
                      ("edit_feature", {"name": name, "params": {"path": str(tmp_path / "none.oswprt")}}),
                      ("insert_part", {"path": str(tmp_path / "none.oswprt")})):
        with pytest.raises(S.CommandError):
            S.call(cmd, args, "ui")
    assert the(S.APP.doc, name) == was and len(net.changes(c.doc_id)) == sent
    assert S.APP.doc.body.volume == vol(HOST + CUBE)


@pytest.mark.parametrize("how", ["edit_feature", "redefine_feature"])
def test_another_file_given_in_an_edit_is_stored(server, net, tmp_path, how):
    f, g = cube_file(tmp_path / "Cube.oswprt"), cube_file(tmp_path / "Big.oswprt", 20)
    host()
    _, c = go_cloud(net)
    name = insert(str(f), merge=False)["feature"]
    if how == "edit_feature":
        S.call(how, {"name": name, "params": {"path": str(g)}}, "ui")
    else:
        S.call(how, {"name": name, "command_name": "insert_part", "path_was": str(f),
                     "args": {"path": str(g), "merge": False}}, "ui")
    sent = whole(c)
    f.unlink()
    g.unlink()
    doc, _ = other_client(sent)
    assert doc.body.volume == vol(HOST + 20 ** 3) and not doc.state[name].get("warning")


def test_the_stored_shape_is_not_in_what_is_shown(server, net, tmp_path):
    f = cube_file(tmp_path / "Cube.oswprt")
    host()
    go_cloud(net)
    name = insert(str(f), merge=False)["feature"]
    brep = the(S.APP.doc, name)[KEY][0]["brep"]
    shown = S.call("get_feature", {"name": name}, "ui")
    assert shown["stored"] is True and shown["stored_size"] == len(brep)
    for cmd in ("get_model", "get_activity"):
        assert brep[:200] not in json.dumps(S.call(cmd, {}, "ui"), default=str)
    assert brep[:200] not in json.dumps(shown, default=str)
    assert brep[:200] not in json.dumps(S.APP.doc.journal, default=str)


# --------------------------------------------------------------------------- a path that somebody else gave


def test_the_path_from_another_person_is_asked_for_and_never_opened(server, net, tmp_path, asked):
    f = cube_file(tmp_path / "Cube.oswprt")
    host()
    _, c = go_cloud(net)
    name = insert(str(f), merge=False)["feature"]
    sent = whole(c)
    theirs = cube_file(tmp_path / "b" / "Theirs.oswprt", 20)  # (there on this computer as well)
    the_other = copy.deepcopy(sent)
    the_other["features"][-1]["params"]["path"] = the_other["features"][-1][KEY][0]["path"] = str(theirs)
    doc, n = other_client(the_other)
    asked.clear()
    r = S.call("update_inserted_part", {"name": name}, "ui")
    assert r["needs"] == "part_file" and r["file"] == "Theirs.oswprt" and "Theirs.oswprt" in r["message"]
    assert touched(asked, theirs) == [] and n.changes("other") == [] and doc.body.volume == vol(HOST + CUBE)
    with pytest.raises(S.CommandError, match="Choose the file"):
        S.call("batch", {"commands": [{"name": "update_inserted_part", "args": {"name": name}}]}, "ui")
    assert touched(asked, theirs) == []
    r = S.call("update_inserted_part", {"name": name, "path": str(theirs)}, "ui")
    assert r["changed"] is True and doc.body.volume == vol(HOST + 20 ** 3)
    cube_file(theirs, 30)
    assert S.call("update_inserted_part", {"name": name}, "ui")["changed"] is True  # (given here by now)
    assert doc.body.volume == vol(HOST + 30 ** 3)


def test_a_path_changed_by_somebody_else_is_not_read(server, net, tmp_path, asked):
    f, g = cube_file(tmp_path / "Cube.oswprt"), cube_file(tmp_path / "Big.oswprt", 20)
    host()
    _, c = go_cloud(net)
    name = insert(str(f), merge=False)["feature"]
    doc = S.APP.doc
    c.on_frame(accepted(net.changes(c.doc_id)[-1]["change_id"], 1))
    settle(c)
    asked.clear()
    c.on_frame(remote(2, [{"op": "set", "path": ["features", the(doc, name)["id"], "params", "path"], "value": str(g)}]))
    settle(c)
    assert the(doc, name)["params"]["path"] == str(g)
    assert doc.body.volume == vol(HOST + CUBE) and "Update from File" in doc.state[name]["warning"]
    assert S.call("update_inserted_part", {"name": name}, "ui")["needs"] == "part_file"
    assert touched(asked, g) == []


def test_a_cloud_part_of_an_older_openswx_says_what_to_do_and_one_update_puts_it_right(net, tmp_path, asked):
    f = cube_file(tmp_path / "Cube.oswprt")
    asked.clear()
    doc, n = other_client(legacy(f, position=[0, 0, 5]))
    assert "use Update from File on a computer that has Cube.oswprt" in error(doc) and doc.body is None
    S.call("rebuild", {}, "ui")
    assert touched(asked, f) == [] and n.changes("other") == []  # (nothing is written by opening it)
    assert S.call("update_inserted_part", {"name": "Insert Part1"}, "ui")["needs"] == "part_file"
    assert touched(asked, f) == []
    S.call("update_inserted_part", {"name": "Insert Part1", "path": str(f)}, "ui")
    assert not error(doc) and doc.body.volume == vol(CUBE)
    assert doc.body.bounding_box().min.Z == pytest.approx(5, abs=1e-6) and len(n.changes("other")) == 1
    S.call("undo", {}, "ui")
    assert KEY not in the(doc) and "Update from File" in error(doc)


def test_leaving_the_cloud_does_not_open_a_path_that_somebody_else_gave(net, tmp_path, asked):
    f = cube_file(tmp_path / "Cube.oswprt")
    asked.clear()
    doc, _ = other_client(legacy(f))
    S.save_part(str(tmp_path / "Kept.oswprt"))
    S.close_document(S.APP.active)
    S.APP.documents.clear()
    S.open_part(str(tmp_path / "Kept.oswprt"))
    assert "Update from File" in error(S.APP.doc) and touched(asked, f) == []
    doc, _ = other_client(legacy(f), "other2")
    D.client_for(doc).close()
    doc.rebuild()
    assert "Update from File" in error(doc) and touched(asked, f) == []


# --------------------------------------------------------------------------------- into and out of the Cloud


def test_a_local_part_that_is_shared_stores_the_shapes(server, net, tmp_path):
    f = cube_file(tmp_path / "Cube.oswprt")
    doc = host()
    name = insert(str(f), merge=False)["feature"]
    out, c = go_cloud(net)
    assert "warning" not in out and inserted.holds(the(doc, name)) and net.changes(c.doc_id) == []
    [made] = server.contents.values()
    assert [KEY in x for x in made["features"]] == [False, False, True]
    f.unlink()
    S.call("rebuild", {}, "ui")
    assert doc.body.volume == vol(HOST + CUBE)


def test_the_file_given_before_the_sharing_is_updated_without_asking(server, net, tmp_path):
    f = cube_file(tmp_path / "Cube.oswprt")
    host()
    name = insert(str(f), merge=False)["feature"]
    go_cloud(net)
    cube_file(f, 20)
    assert S.call("update_inserted_part", {"name": name}, "ui")["changed"] is True


def test_a_file_that_is_gone_does_not_keep_the_part_out_of_the_cloud(server, net, tmp_path):
    f, g = cube_file(tmp_path / "Cube.oswprt"), cube_file(tmp_path / "Big.oswprt", 20)
    doc = host()
    gone, there = insert(str(f), merge=False)["feature"], insert(str(g), merge=False)["feature"]
    f.unlink()
    out, _ = go_cloud(net)
    assert gone in out["warning"] and "Update from File" in out["warning"] and there not in out["warning"]
    assert KEY not in the(doc, gone) and inserted.holds(the(doc, there)) and "Update from File" in error(doc, gone)


def test_a_part_file_moved_into_the_cloud_stores_the_shapes(server, trash, docs, net, tmp_path):
    f = cube_file(tmp_path / "Cube.oswprt")
    host()
    insert(str(f), merge=False)
    S.save_part(str(docs / "Host.oswprt"))
    S.close_document(S.APP.active)
    out = move("Host.oswprt")
    assert out["ok"] == 1 and "warning" not in out
    [made] = server.contents.values()
    f.unlink()
    doc, _ = other_client(made)
    assert doc.body.volume == vol(HOST + CUBE)


def test_a_moved_part_file_says_which_shape_is_missing(server, trash, docs, net, tmp_path):
    f = cube_file(tmp_path / "Cube.oswprt")
    host()
    insert(str(f), merge=False)
    S.save_part(str(docs / "Host.oswprt"))
    S.close_document(S.APP.active)
    f.unlink()
    out = move("Host.oswprt")
    assert out["ok"] == 1 and "Host: Insert Part1" in out["warning"]


def test_an_assembly_takes_the_shapes_of_its_parts_along(server, trash, docs, net, tmp_path):
    f = cube_file(tmp_path / "Cube.oswprt")
    host()
    insert(str(f), merge=False)
    S.save_part(str(docs / "Host.oswprt"))
    S.close_document(S.APP.active)
    put_in(assembly_using(docs / "Kit.oswasm", docs / "Host.oswprt"))
    asked = move("Kit.oswasm")
    out = move("Kit.oswasm", confirm_assemblies="move") if asked.get("needs") else asked
    assert out["failed"] == 0, out
    [made] = [v for k, v in server.contents.items() if server.kinds[k] == "part"]
    assert isinstance(made["features"][-1][KEY][0]["brep"], (str, dict))
    f.unlink()
    doc, _ = other_client(made)
    assert doc.body.volume == vol(HOST + CUBE)


def test_a_cloud_part_saved_as_a_file_keeps_the_shape_and_says_so(server, net, tmp_path):
    f = cube_file(tmp_path / "Cube.oswprt")
    host()
    go_cloud(net)
    name = insert(str(f), merge=False)["feature"]
    S.save_part(str(tmp_path / "Saved.oswprt"))
    S.APP.documents.clear()
    cube_file(f, 20)
    S.open_part(str(tmp_path / "Saved.oswprt"))
    doc = S.APP.doc
    assert D.client_for(doc) is None and doc.body.volume == vol(HOST + CUBE)
    assert next(x for x in S.call("get_model", {}, "ui")["features"] if x["name"] == name)["stored"] is True
    S.call("update_inserted_part", {"name": name, "path": str(f)}, "ui")
    assert doc.body.volume == vol(HOST + 20 ** 3) and inserted.holds(the(doc, name))


def test_a_part_in_a_cloud_assembly_does_not_follow_the_paths_in_it(tmp_path):
    part = legacy(tmp_path / "Cube.oswprt")
    out = inserted.detached({"components": [{"name": "Old-1", "part": part}]})
    assert out["components"][0]["part"]["features"][0][KEY] is None and KEY not in part["features"][0]
    assert inserted.detached(out) is out


# -------------------------------------------------------------------------------------- damaged, and agents


@pytest.mark.parametrize("stored", [
    7, [], "text", {}, [7], [{}], [{}, {}], [None], [{"brep": None}], [{"brep": 5}], [{"brep": ""}], [{"brep": "no base64 !"}],
    [{"brep": "QUJDRA=="}], [{"brep": {"$blob": "0" * 64, "len": 3}}], [{"brep": "é"}], [{"brep": "QUJD", "warning": 4, "path": 9}]])
def test_a_damaged_shape_is_an_error_of_the_feature(tmp_path, asked, stored):
    f = cube_file(tmp_path / "Cube.oswprt")
    asked.clear()
    d = legacy(f)
    d["features"][0][KEY] = stored
    doc = PartDocument("Old")
    doc.load_dict(d)
    assert "Update from File" in error(doc) and touched(asked, f) == []
    json.dumps([doc.summary(), doc.feature_detail("Insert Part1")], default=str)


@pytest.mark.parametrize("path", [None, 7, ["a"], {"b": 1}])
def test_a_path_that_is_no_text_does_not_stop_the_part(net, path):
    d = legacy("x.oswprt")
    d["features"][0]["params"]["path"] = path
    doc, _ = other_client(d)
    assert "Update from File" in error(doc)
    assert S.call("update_inserted_part", {"name": "Insert Part1"}, "ui")["needs"] == "part_file"
    D.client_for(doc).close()
    assert D.client_for(doc) is None and doc.features[0][KEY] is None


def test_undo_after_leaving_the_cloud_keeps_the_shape(server, net, tmp_path, asked):
    f = cube_file(tmp_path / "Cube.oswprt")
    doc = host()
    insert(str(f), merge=False)
    S.call("edit_feature", {"name": "Boss-Extrude1", "params": {"depth": 6}}, "ui")
    _, c = go_cloud(net)
    c.close()
    asked.clear()
    S.call("undo", {}, "ui")
    assert doc.body.volume == vol(HOST + CUBE) and touched(asked, f) == []


def test_a_shape_cut_short_is_an_error_of_the_feature(tmp_path):
    f = cube_file(tmp_path / "Cube.oswprt")
    d = legacy(f)
    [good] = inserted.read(str(f))
    d["features"][0][KEY] = [{**good, "brep": good["brep"][:len(good["brep"]) // 8 * 4]}]
    doc = PartDocument("Old")
    doc.load_dict(d)
    assert "Update from File" in error(doc)


def test_an_agent_stays_in_its_workspace(server, net, tmp_path, monkeypatch, asked):
    ws = tmp_path / "ws"
    ws.mkdir()
    inside, outside = cube_file(ws / "In.oswprt"), cube_file(tmp_path / "out" / "Out.oswprt", 20)
    monkeypatch.setenv("OPENSWX_WORKSPACE", str(ws))
    host()
    go_cloud(net)
    name = S.call("insert_part", {"path": str(outside), "merge": False}, "ui")["feature"]
    asked.clear()
    with pytest.raises(S.CommandError, match="outside the agent workspace"):
        S.call("update_inserted_part", {"name": name}, "agent")  # (the user gave it, for the user)
    with pytest.raises(S.CommandError, match="outside the agent workspace"):
        S.call("update_inserted_part", {"name": name, "path": str(outside)}, "agent")
    assert S.APP.doc.body.volume == vol(HOST + 20 ** 3)
    r = let(lambda: S.call("update_inserted_part", {"name": name, "path": str(inside)}, "agent"))
    assert r["changed"] is True and S.APP.doc.body.volume == vol(HOST + CUBE)


def test_what_the_user_gave_is_kept_as_hashes_for_one_feature_and_path(tmp_path, monkeypatch):
    shares.note_inserted(["doc1"], "f1", "C:/parts/Secret.oswprt")
    assert not shares.gave_inserted(["doc1"], "f1", "C:/parts/Secret.oswprt")  # (not the user: nothing is noted)
    monkeypatch.setattr(S._TL, "origin", "ui", raising=False)
    shares.note_inserted(["doc1"], "f1", "C:/parts/Secret.oswprt")
    shares._inserted.clear()  # (as after a restart)
    assert shares.gave_inserted(["doc1"], "f1", "C:/parts/Secret.oswprt")
    for other in ((["doc2"], "f1", "C:/parts/Secret.oswprt"), (["doc1"], "f2", "C:/parts/Secret.oswprt"), (["doc1"], "f1", "C:/parts/B.oswprt")):
        assert not shares.gave_inserted(*other)
    assert "Secret" not in shares.path().with_name("inserted_files.json").read_text(encoding="utf-8")


def test_compare_shows_a_changed_shape_without_its_text(tmp_path):
    f = cube_file(tmp_path / "Cube.oswprt")
    for n, side in (("A", 10), ("B", 20)):
        cube_file(f, side)
        d = legacy(f)
        d["features"][0][KEY] = inserted.read(str(f))
        (tmp_path / f"{n}.oswprt").write_text(json.dumps({**d, "name": n}), encoding="utf-8")
        S.open_part(str(tmp_path / f"{n}.oswprt"))
    out = json.dumps(S.call("compare_documents", {"a": "A", "b": "B"}, "ui"))
    assert "stored " in out and inserted.read(str(f))[0]["brep"][:100] not in out



def test_a_library_feature_takes_the_shape_along(server, net, tmp_path, monkeypatch):
    f = cube_file(tmp_path / "Cube.oswprt")
    host()
    go_cloud(net)
    name = insert(str(f), merge=False)["feature"]
    S.call("save_library_feature", {"name": "Cube on file", "features": [name]}, "ui")
    S.APP.documents.clear()
    f.unlink()
    doc = host()
    S.call("insert_library_feature", {"name": "Cube on file"}, "ui")
    assert doc.body.volume == vol(HOST + CUBE) and inserted.holds(doc.features[-1])


def test_edit_feature_of_a_part_without_a_shape_says_what_to_do(net, tmp_path, asked):
    f = cube_file(tmp_path / "Cube.oswprt")
    asked.clear()
    doc, _ = other_client(legacy(f))
    with pytest.raises(S.CommandError, match="Insert Part1: the shape is not stored in this part: use Update from File"):
        S.call("redefine_feature", {"name": "Insert Part1", "command_name": "insert_part",
                                    "args": {"path": str(f), "position": [1, 0, 0]}}, "ui")
    assert touched(asked, f) == [] and the(doc)["params"]["position"] is None


# ------------------------------------------------------------ the parts inside a file, and which file is read


def nested(tmp_path) -> tuple[Path, Path]:
    """Mid.oswprt, which is Cube.oswprt inserted, and Cube.oswprt."""
    cube = cube_file(tmp_path / "Cube.oswprt")
    active = S.APP.active
    S.new_part("Mid")
    insert(str(cube))
    S.save_part(str(tmp_path / "Mid.oswprt"))
    S.close_document(S.APP.active)
    if active in S.APP.documents:
        S.APP.active = active
    return tmp_path / "Mid.oswprt", cube


@pytest.mark.parametrize("cloud", [True, False])
def test_update_from_file_reads_the_parts_inside_the_file_too(server, net, tmp_path, cloud):
    mid, cube = nested(tmp_path)
    host()
    if cloud:
        go_cloud(net)
    name = insert(str(mid), merge=False)["feature"]
    cube_file(cube, 20)
    assert S.call("update_inserted_part", {"name": name}, "ui")["changed"] is True
    assert S.APP.doc.body.volume == vol(HOST + 20 ** 3)


def test_a_rebuild_of_a_local_part_picks_up_a_changed_file_also_inside_the_file(tmp_path):
    mid, cube = nested(tmp_path)
    host()
    insert(str(mid), merge=False)
    cube_file(cube, 20)
    S.call("rebuild", {}, "ui")
    assert S.APP.doc.body.volume == vol(HOST + 20 ** 3)
    S.call("undo", {}, "ui")
    S.call("redo", {}, "ui")
    assert S.APP.doc.body.volume == vol(HOST + 20 ** 3)


def test_a_file_that_is_gone_keeps_the_open_local_part_as_it_is(tmp_path):
    f = cube_file(tmp_path / "Cube.oswprt")
    host()
    insert(str(f), merge=False)
    f.unlink()
    S.call("rebuild", {}, "ui")
    assert S.APP.doc.body.volume == vol(HOST + CUBE)


def test_a_part_missing_inside_the_file_is_said_when_the_shape_is_stored(server, net, tmp_path):
    cube = cube_file(tmp_path / "Cube.oswprt")
    host()
    insert(str(cube), merge=False)
    S.save_part(str(tmp_path / "Mid.oswprt"))
    S.APP.documents.clear()
    host()
    go_cloud(net)
    name = insert(str(tmp_path / "Mid.oswprt"), merge=False)["feature"]
    cube.unlink()
    out = S.call("update_inserted_part", {"name": name}, "ui")
    assert "Insert Part1" in out["warning"] and "Cube.oswprt" in out["warning"]


@pytest.mark.parametrize("deep", [False, True])
def test_the_stored_warning_names_files_without_their_folders(server, net, tmp_path, deep):
    from openswx.core import advanced
    folder = tmp_path / "some one's folder"
    cube = cube_file(folder / "Cube.oswprt")
    paths = [folder / "Mid.oswprt", *([folder / "Top.oswprt"] if deep else [])]
    for p in paths:
        S.new_part(p.stem)
        insert(str(cube if p.stem == "Mid" else paths[0]))
        cube_file(folder / "Block.oswprt", 5)
        insert(str(folder / "Block.oswprt"), merge=False)
        S.save_part(str(p))
        S.APP.documents.clear()
    cube.unlink()
    advanced._PART_CACHE.clear()
    advanced._LAST.clear()
    host()
    local = insert(str(paths[-1]), merge=False)
    assert "Cube.oswprt" in local["warning"]
    assert S.call("update_inserted_part", {"name": local["feature"]}, "ui")["changed"] is False
    host()
    _, c = go_cloud(net)
    name = insert(str(paths[-1]), merge=False)["feature"]
    [stored] = the(S.APP.doc, name)[KEY]
    assert "part file not found: Cube.oswprt" in stored["warning"] and "Insert Part1 in Mid.oswprt" in stored["warning"]
    assert not any(x in stored["warning"] for x in ("folder", tmp_path.name, "/", "\\"))


@pytest.mark.parametrize("text, names", [
    ("part file not found: C:/Users/x y/a b.oswprt.", "part file not found: a b.oswprt."),
    ("[Errno 2] No such file: 'C:\\\\Users\\\\x\\\\a.step'", "[Errno 2] No such file: 'a.step'"),
    ("part file not loaded: \\\\nas\\parts\\a.oswprt: it is there", "part file not loaded: a.oswprt: it is there"),
    ("not found: /home/some one/a.oswprt.", "not found: a.oswprt."),
    ("Insert Part1 in Mid.oswprt: 5 mm/s and 1/2.", "Insert Part1 in Mid.oswprt: 5 mm/s and 1/2."),
])
def test_names_only(text, names):
    assert inserted.names_only(text) == names


@pytest.fixture
def opened(monkeypatch):
    """The names of the part files that are read, in order."""
    seen, real = [], PartDocument.open.__func__

    def spy(cls, path, *a, **kw):
        seen.append(Path(path).name)
        return real(cls, path, *a, **kw)
    monkeypatch.setattr(PartDocument, "open", classmethod(spy))
    return seen


def test_a_big_file_is_read_once_for_all_the_parts_that_are_moved(tmp_path, opened, monkeypatch):
    monkeypatch.setattr(S._TL, "origin", "ui", raising=False)
    from openswx.core import advanced
    big = cube_file(tmp_path / "Big.oswprt")
    advanced._PART_CACHE.clear()
    advanced._LAST.clear()
    shares.note_inserted([shares.of_file("Any.oswprt")], "a1", str(big))
    said: list[str] = []
    opened.clear()
    for _ in range(3):
        out = inserted.with_shapes(legacy(big), said, [shares.of_file("Any.oswprt")])
        assert inserted.holds(out["features"][0])
    assert opened == ["Big.oswprt"] and said == []


def test_an_update_reads_its_own_files_again_and_no_others(tmp_path, opened):
    mid, cube = nested(tmp_path)
    other = cube_file(tmp_path / "Other.oswprt")
    host()
    insert(str(other), merge=False)
    name = insert(str(mid), merge=False)["feature"]
    opened.clear()
    S.call("update_inserted_part", {"name": name}, "ui")
    assert sorted(opened) == ["Cube.oswprt", "Mid.oswprt"]


def test_displaying_a_local_part_is_no_change_of_its_file(tmp_path):
    from build123d import Box, Cylinder, Pos, export_step, fillet
    b = Box(100, 60, 20) + Pos(0, 20, 20) * Cylinder(6, 40)
    for x in range(-3, 4):
        b = b - Pos(12 * x, 0, 0) * Cylinder(4, 30)
    export_step(fillet(b.edges().filter_by(lambda e: e.length > 15).group_by()[0], 1), str(tmp_path / "f.step"))
    host()
    name = insert(str(tmp_path / "f.step"), merge=False)["feature"]
    for _ in range(2):
        S.APP.doc.mesh()
        assert S.call("update_inserted_part", {"name": name}, "ui")["changed"] is False


def test_an_update_is_sent_as_one_value(server, net, tmp_path):
    f, g = cube_file(tmp_path / "Cube.oswprt"), cube_file(tmp_path / "Big.oswprt", 20)
    host()
    _, c = go_cloud(net)
    name = insert(str(f), merge=False)["feature"]
    fid = the(S.APP.doc, name)["id"]
    S.call("update_inserted_part", {"name": name, "path": str(g)}, "ui")
    paths = [o["path"] for o in net.changes(c.doc_id)[-1]["ops"]]
    assert sorted(paths) == [["features", fid, "params", "path"], ["features", fid, KEY]]


def test_a_shape_of_another_file_than_the_feature_names_is_said(net, tmp_path):
    f, g = cube_file(tmp_path / "Cube.oswprt"), cube_file(tmp_path / "Big.oswprt", 20)
    d = legacy(f)
    d["features"][0][KEY] = inserted.read(str(g))
    doc, _ = other_client(d)
    said = doc.state["Insert Part1"]["warning"]
    assert doc.body.volume == vol(20 ** 3) and "Big.oswprt" in said and "Cube.oswprt" in said and "Update from File" in said


@pytest.fixture
def given(monkeypatch):
    """The paths that count as given by the user."""
    seen, real = [], shares.given

    def spy(p):
        seen.append(p)
        return real(p)
    monkeypatch.setattr(shares, "given", spy)
    return seen


def changed_meanwhile(tmp_path):
    """A cloud part whose inserted part named First.oswprt when it was shown, and names Second.oswprt by now, both
    written by somebody else; the first is on this computer too."""
    first = cube_file(tmp_path / "e" / "First.oswprt", 20)
    d = legacy(first)
    d["features"][0][KEY] = inserted.read(str(cube_file(tmp_path / "Cube.oswprt")))
    d["features"][0][KEY][0]["path"] = str(first)
    doc, n = other_client(d)
    c = D.client_for(doc)
    c.on_frame(remote(4, [{"op": "set", "path": ["features", "a1", "params", "path"], "value": "C:/x/Second.oswprt"}]))
    settle(c)
    return first, doc, n


EDIT = {"name": "Insert Part1", "command_name": "insert_part"}


@pytest.mark.parametrize("how", ["panel", "no path_was", "edit_feature", "agent"])
def test_a_file_that_the_feature_had_before_is_only_read_when_it_is_given_again(net, tmp_path, asked, given, how):
    first, doc, n = changed_meanwhile(tmp_path)
    asked.clear()
    said = {"panel": "the file of Insert Part1 was changed by someone else meanwhile: open Edit Feature again"}
    with pytest.raises(S.CommandError, match=said.get(how, "update_inserted_part with path")):
        redefine_or_edit(how, first)
    assert touched(asked, first) == [] and given == [] and n.changes("other") == []
    assert not shares.gave_inserted([shares.of_cloud("other")], "a1", str(first)) and the(doc)["params"]["position"] is None
    let(lambda: S.call("update_inserted_part", {"name": "Insert Part1", "path": str(first)}, "agent" if how == "agent" else "ui"))
    assert doc.body.volume == vol(20 ** 3) and doc.features[0]["params"]["path"] == str(first)


def redefine_or_edit(how, path):
    if how in ("panel", "no path_was"):
        S.call("redefine_feature", {**EDIT, "args": {"path": str(path), "position": [1, 0, 0], "merge": False},
                                    **({"path_was": str(path)} if how == "panel" else {})}, "ui")
    else:
        S.call("edit_feature", {"name": "Insert Part1", "params": {"path": str(path)}}, "agent" if how == "agent" else "ui")


@pytest.mark.parametrize("how", ["panel", "no path_was", "edit_feature", "agent"])
def test_the_same_holds_for_a_new_feature_under_the_name_and_after_many_changes(net, tmp_path, asked, given, how):
    first, doc, n = changed_meanwhile(tmp_path)
    c = D.client_for(doc)
    for i in range(60):
        c.on_frame(remote(5 + i, [{"op": "set", "path": ["features", "a1", "params", "path"], "value": f"C:/x/{i}.oswprt"}]))
    new = {**copy.deepcopy(doc.features[0]), "id": "b2"}
    new["params"]["path"] = "C:/x/Third.oswprt"
    c.on_frame(remote(65, [{"op": "remove", "list": ["features"], "id": "a1"}]))
    c.on_frame(remote(66, [{"op": "insert", "list": ["features"], "item": wire(new), "pos": "zzzz"}]))
    settle(c)
    assert [f["id"] for f in doc.features] == ["b2"]
    asked.clear()
    with pytest.raises(S.CommandError, match="Edit Feature again|update_inserted_part with path"):
        redefine_or_edit(how, first)
    assert touched(asked, first) == [] and given == [] and n.changes("other") == []


@pytest.mark.parametrize("command", ["insert_part", "mirror_part"])
@pytest.mark.parametrize("path_was", [True, False])
@pytest.mark.parametrize("change", ["type", "another feature"])
def test_only_an_inserted_part_is_redefined_with_a_file(net, tmp_path, asked, given, change, path_was, command):
    first, doc, n = changed_meanwhile(tmp_path)
    c = D.client_for(doc)
    if change == "type":
        c.on_frame(remote(5, [{"op": "set", "path": ["features", "a1", "type"], "value": "cosmetic_thread"}]))
    else:
        c.on_frame(remote(5, [{"op": "remove", "list": ["features"], "id": "a1"}]))
        c.on_frame(remote(6, [{"op": "insert", "list": ["features"], "pos": "zzzz", "item": {
            "id": "b2", "name": "Insert Part1", "type": "cosmetic_thread", "suppressed": False, "params": {}}}]))
    settle(c)
    assert the(doc)["type"] == "cosmetic_thread"
    was = copy.deepcopy(the(doc))
    asked.clear()
    with pytest.raises(S.CommandError, match="Insert Part1 is not an inserted part any more: open Edit Feature again"):
        S.call("redefine_feature", {"name": "Insert Part1", "command_name": command, "args": {"path": str(first)},
                                    **({"path_was": str(first)} if path_was else {})}, "ui")
    assert touched(asked, first) == [] and given == [] and n.changes("other") == [] and the(doc) == was
    assert not any(shares.gave_inserted([shares.of_cloud("other")], i, str(first)) for i in ("a1", "b2"))


@pytest.mark.parametrize("who", ["agent", "ui"])
def test_going_back_to_a_file_given_in_this_session_is_no_change_by_someone_else(server, net, tmp_path, who):
    f, g = cube_file(tmp_path / "Cube.oswprt"), cube_file(tmp_path / "Big.oswprt", 20)
    doc = host()
    _, c = go_cloud(net)
    name = let(lambda: S.call("insert_part", {"path": str(f), "merge": False}, who))["feature"]
    c.on_frame(accepted(net.changes(c.doc_id)[-1]["change_id"], 1))
    c.on_frame(remote(2, [{"op": "set", "path": ["features", the(doc, name)["id"], "params", "position"], "value": [0, 0, 33]}]))
    settle(c)
    for path, side in ((g, 20), (f, 10)):
        let(lambda path=path: S.call("edit_feature", {"name": name, "params": {"path": str(path)}}, who))
        assert doc.body.volume == vol(HOST + side ** 3)


def test_a_local_part_is_redefined_with_another_file_as_a_recorded_script_does(tmp_path):
    f, g = cube_file(tmp_path / "Cube.oswprt"), cube_file(tmp_path / "Big.oswprt", 20)
    doc = host()
    insert(str(f), merge=False)
    S.call("redefine_feature", {**EDIT, "args": {"path": str(g), "merge": False}}, "ui")
    assert doc.body.volume == vol(HOST + 20 ** 3)


def test_the_same_holds_in_a_part_that_left_the_cloud(net, tmp_path, asked, given):
    first, doc, _ = changed_meanwhile(tmp_path)
    S.call("collab_disable", {}, "ui")
    assert doc.follows_files
    asked.clear()
    with pytest.raises(S.CommandError, match="update_inserted_part with path"):
        redefine_or_edit("no path_was", first)
    assert touched(asked, first) == [] and given == []


def test_a_file_picked_in_the_panel_is_read(net, tmp_path, given):
    first, doc, _ = changed_meanwhile(tmp_path)
    mine = cube_file(tmp_path / "Mine.oswprt", 30)
    S.call("redefine_feature", {"name": "Insert Part1", "command_name": "insert_part", "path_was": str(first),
                                "args": {"path": str(mine), "merge": False}}, "ui")
    assert given == [str(mine)] and doc.body.volume == vol(30 ** 3) and shares.gave_inserted([shares.of_cloud("other")], "a1", str(mine))
    S.call("redefine_feature", {"name": "Insert Part1", "command_name": "insert_part", "path_was": str(mine),
                                "args": {"path": str(first), "merge": False}}, "ui")  # (picked now, in a new panel)
    assert doc.body.volume == vol(20 ** 3)


def fails_after(*commands):
    with pytest.raises(S.CommandError, match="nothing was changed"):
        S.call("batch", {"commands": [*commands, {"name": "delete_feature", "args": {"name": "nope"}}]}, "ui")


def test_a_batch_put_back_after_leaving_the_cloud_does_not_follow_the_paths(net, tmp_path, asked):
    f = cube_file(tmp_path / "Cube.oswprt")
    asked.clear()
    doc, _ = other_client(legacy(f))
    S.call("set_material", {"name": "Steel", "density_kg_m3": 7800}, "ui")
    fails_after({"name": "collab_disable", "args": {}})
    assert D.client_for(doc) is None and doc.follows_files and doc.features[0][KEY] is None
    for cmd in ("rebuild", "undo", "redo", "rebuild"):
        if cmd == "rebuild" or getattr(doc, f"_{cmd}"):
            S.call(cmd, {}, "ui")
        assert "Update from File" in error(doc)
    assert touched(asked, f) == []


def test_a_batch_put_back_after_going_to_the_cloud_keeps_the_shapes(server, net, tmp_path):
    f = cube_file(tmp_path / "Cube.oswprt")
    doc = host()
    name = insert(str(f), merge=False)["feature"]
    fails_after({"name": "collab_enable", "args": {"project": "p1"}})
    assert doc.body.volume == vol(HOST + CUBE)
    assert (D.client_for(doc) is None) == (KEY not in the(doc, name))


def test_signing_out_in_a_batch_that_fails(net, tmp_path, asked):
    f = cube_file(tmp_path / "Cube.oswprt")
    asked.clear()
    doc, _ = other_client(legacy(f))
    fails_after({"name": "collab_sign_out", "args": {}})
    S.call("rebuild", {}, "ui")
    assert touched(asked, f) == [] and doc.body is None


def test_a_design_study_sends_nothing_of_its_own(net, tmp_path):
    f = cube_file(tmp_path / "Cube.oswprt")
    doc, n = other_client(legacy(f))
    sk = S.create_sketch("Front")["sketch"]
    S.sketch_rectangle(sk, [0, 0], [10, 10])
    S.call("extrude", {"sketch": sk, "depth": 5}, "ui")
    sent = len(n.changes("other"))
    S.call("design_study", {"variables": {"D1@Boss-Extrude1": [5, 6]}, "measures": ["volume"]}, "ui")
    assert len(n.changes("other")) == sent and KEY not in the(doc) and doc.body.volume == vol(500)


def test_edit_feature_keeps_the_rotation_of_a_mirrored_part(tmp_path):
    f = cube_file(tmp_path / "Cube.oswprt")
    host()
    name = S.call("mirror_part", {"path": str(f), "plane": "Front"}, "ui")["feature"]
    S.call("edit_feature", {"name": name, "params": {"rotation": [0, 0, 180]}}, "ui")
    edit = {"name": name, "command_name": "mirror_part"}
    S.call("redefine_feature", {**edit, "args": {"path": str(f), "plane": "Front", "position": [0, 0, 7]}}, "ui")
    p = the(S.APP.doc, name)["params"]
    assert p["rotation"] == [0, 0, 180] and p["position"] == [0, 0, 7]
    S.call("redefine_feature", {**edit, "args": {"path": str(f), "plane": "Front", "rotation_deg": [0, 0, 90]}}, "ui")
    assert the(S.APP.doc, name)["params"]["rotation"] == [0, 0, 90]


def test_somebody_elses_update_before_mine_arrives_never_mixes_the_two(server, net, tmp_path):
    f, g = cube_file(tmp_path / "Cube.oswprt"), cube_file(tmp_path / "Big.oswprt", 20)
    doc = host()
    _, c = go_cloud(net)
    name = insert(str(f), merge=False)["feature"]
    c.on_frame(accepted(net.changes(c.doc_id)[-1]["change_id"], 1))
    settle(c)
    fid = the(doc, name)["id"]
    cube_file(f, 12)
    S.call("update_inserted_part", {"name": name}, "ui")  # (mine, of the same file: waiting)
    theirs = inserted.read(str(g))
    c.on_frame(remote(2, [{"op": "set", "path": ["features", fid, KEY], "value": theirs},
                          {"op": "set", "path": ["features", fid, "params", "path"], "value": str(g)}]))
    settle(c)
    c.on_frame(accepted(net.changes(c.doc_id)[-1]["change_id"], 3))
    settle(c)
    assert doc.body.volume == vol(HOST + 12 ** 3) and the(doc, name)["params"]["path"] == str(g)
    assert "This is the shape of Cube.oswprt, not of Big.oswprt" in doc.state[name]["warning"]
    other, _ = other_client(whole(c))
    assert other.body.volume == vol(HOST + 12 ** 3) and other.state[name]["warning"] == doc.state[name]["warning"]


def test_giving_the_right_file_after_a_mix_up_ends_the_warning_also_when_the_shape_is_the_same(net, tmp_path):
    f, g = cube_file(tmp_path / "Cube.oswprt"), cube_file(tmp_path / "Same.oswprt")
    d = legacy(g)
    d["features"][0][KEY] = inserted.read(str(f))
    doc, _ = other_client(d)
    assert "This is the shape of Cube.oswprt" in doc.state["Insert Part1"]["warning"]
    assert S.call("update_inserted_part", {"name": "Insert Part1", "path": str(g)}, "ui")["changed"] is True
    assert not doc.state["Insert Part1"].get("warning") and doc.body.volume == vol(CUBE)
