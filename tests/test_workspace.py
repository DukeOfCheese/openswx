"""The agent workspace (OPENSWX_WORKSPACE / --workspace): agents may only name files inside it."""
import pytest

from openswx import session as S


def test_agent_workspace_confines_file_commands(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setenv("OPENSWX_WORKSPACE", str(ws))
    S.new_part("WsPart")
    sk = S.create_sketch("Top")["sketch"]
    S.sketch_circle(sk, [0, 0], 5)
    S.extrude(sk, 2)
    for name, args in (("save_part", {"path": str(tmp_path / "out.oswprt")}),
                       ("export_file", {"path": str(ws / ".." / "x.step")}),
                       ("open_part", {"path": str(tmp_path / "nope.oswprt")}),
                       ("macro_stop", {"path": str(tmp_path / "m.py")})):
        with pytest.raises(S.CommandError, match="outside the agent workspace"):
            S.call(name, args)  # (origin: agent)
    assert not (tmp_path / "out.oswprt").exists()
    saved = S.call("save_part", {"path": "inside.oswprt"})["saved"]  # relative: taken from the workspace
    assert (ws / "inside.oswprt").exists() and str(ws) in saved
    S.new_assembly("WsAsm")
    assert S.call("insert_component", {"source": "inside"})["component"]  # an open document's name is not a file
    S.call("activate_document", {"name": "inside"})
    S.call("export_file", {"path": str(tmp_path / "user.step")}, "ui")  # the user's own actions are not limited
    assert (tmp_path / "user.step").exists()


def test_no_workspace_means_no_limit(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENSWX_WORKSPACE", raising=False)
    S.new_part("Free")
    sk = S.create_sketch("Top")["sketch"]
    S.sketch_circle(sk, [0, 0], 5)
    S.extrude(sk, 2)
    S.call("save_part", {"path": str(tmp_path / "anywhere.oswprt")})
    assert (tmp_path / "anywhere.oswprt").exists()


# ------------------------------------------------------------------------- the file tree (files_* commands)


@pytest.fixture
def tree(tmp_path, monkeypatch):
    """The documents folder (the "local" root) holding the workspace ws/ and a folder out/ beside it."""
    docs = tmp_path / "docs"
    monkeypatch.setenv("OPENSWX_DOCUMENTS", str(docs))
    ws, out = docs / "ws", docs / "out"
    ws.mkdir(parents=True)
    out.mkdir()
    (ws / "in.oswprt").write_text("{}")
    (out / "a.oswprt").write_text("{}")
    monkeypatch.setenv("OPENSWX_WORKSPACE", str(ws))
    from openswx.commands import files
    launched = []
    monkeypatch.setattr(files, "_launch", launched.append)  # (files_reveal never starts a file manager here)
    return docs, ws, out, launched


OUTSIDE = "outside the agent workspace"


@pytest.mark.parametrize("name,args", [
    ("files_list", {"root": "local"}),  # (the root holds the workspace: it is not inside it)
    ("files_list", {"root": "local", "key": "out"}),
    ("files_list", {"root": "local", "key": "ws/../out"}),
    ("files_mkdir", {"root": "local", "name": "New"}),
    ("files_mkdir", {"root": "local", "parent": "out", "name": "New"}),
    ("files_rename", {"root": "local", "key": "out/a.oswprt", "name": "b.oswprt"}),
    ("files_rename", {"root": "local", "key": "ws", "name": "elsewhere"}),  # (the workspace itself)
    ("files_move", {"root": "local", "key": "out/a.oswprt", "to_root": "local", "to_key": "ws"}),
    ("files_move", {"root": "local", "key": "ws/in.oswprt", "to_root": "local", "to_key": "out"}),
    ("files_move", {"root": "local", "key": "ws", "to_root": "local", "to_key": "out"}),
    ("files_copy", {"root": "local", "key": "out/a.oswprt", "to_root": "cloud", "to_key": "project:p1"}),
    ("files_copy", {"root": "cloud", "key": "doc:" + "a" * 32, "to_root": "local", "to_key": "out"}),
    ("files_copy", {"root": "cloud", "key": "doc:" + "a" * 32, "to_root": "local"}),
    ("files_delete", {"root": "local", "key": "out/a.oswprt"}),
    ("files_delete", {"root": "local", "key": "ws"}),
    ("files_open", {"root": "local", "key": "out/a.oswprt"}),
    ("files_reveal", {"root": "local", "key": "out"}),
    ("files_reveal", {"root": "local"}),
])
def test_an_agent_s_file_tree_commands_stay_in_the_workspace(tree, name, args):
    docs, ws, out, launched = tree
    before = sorted(str(p.relative_to(docs)) for p in docs.rglob("*"))
    with pytest.raises(S.CommandError, match=OUTSIDE):
        S.call(name, dict(args))  # (origin: agent)
    with pytest.raises(S.CommandError, match=OUTSIDE):  # (and inside a batch, each as if called itself)
        S.call("batch", {"commands": [{"name": name, "args": dict(args)}]})
    assert sorted(str(p.relative_to(docs)) for p in docs.rglob("*")) == before and launched == []
    assert S.APP.active is None or "a" not in S.APP.active


def test_inside_the_workspace_the_file_tree_works_and_the_user_is_not_limited(tree):
    docs, ws, out, launched = tree
    assert [e["name"] for e in S.call("files_list", {"root": "local", "key": "ws"})["entries"]] == ["in.oswprt"]
    made = S.call("files_mkdir", {"root": "local", "parent": "ws", "name": "Sub"})
    S.call("files_rename", {"root": "local", "key": "ws/in.oswprt", "name": "two.oswprt"})
    S.call("files_move", {"root": "local", "key": "ws/two.oswprt", "to_root": "local", "to_key": made["key"]})
    assert (ws / "Sub" / "two.oswprt").exists()
    S.call("files_reveal", {"root": "local", "key": "ws/Sub"})
    assert len(launched) == 1
    # the user's own actions in the UI are not limited
    assert {e["name"] for e in S.call("files_list", {"root": "local"}, "ui")["entries"]} == {"out", "ws"}
    S.call("files_rename", {"root": "local", "key": "out/a.oswprt", "name": "b.oswprt"}, "ui")
    assert (out / "b.oswprt").exists()


def test_a_link_in_the_workspace_does_not_lead_out_of_it(tree):
    docs, ws, out, launched = tree
    try:
        (ws / "link").symlink_to(out, target_is_directory=True)
    except OSError:
        pytest.skip("this system does not let the tests make links")
    for name, args in (("files_list", {"root": "local", "key": "ws/link"}),
                       ("files_delete", {"root": "local", "key": "ws/link/a.oswprt"}),
                       ("files_open", {"root": "local", "key": "ws/link/a.oswprt"})):
        with pytest.raises(S.CommandError, match=OUTSIDE):
            S.call(name, args)
    assert (out / "a.oswprt").exists()


def test_a_batch_of_an_agent_stays_in_the_workspace(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setenv("OPENSWX_WORKSPACE", str(ws))
    S.new_part("B")
    with pytest.raises(S.CommandError, match=OUTSIDE):
        S.call("batch", {"commands": [{"name": "save_part", "args": {"path": str(tmp_path / "out.oswprt")}}]})
    assert not (tmp_path / "out.oswprt").exists()
    S.call("batch", {"commands": [{"name": "save_part", "args": {"path": "in.oswprt"}}]})
    assert (ws / "in.oswprt").exists()


def test_every_file_tree_command_has_a_workspace_check(tree):
    files = sorted(n for n in S.COMMANDS if n.startswith("files_"))
    assert files and all(n in S.WORKSPACE_CHECKS for n in files), [n for n in files if n not in S.WORKSPACE_CHECKS]
    assert S.call("files_roots", {})["roots"]  # (it names no place: allowed)


def test_a_file_tree_command_without_a_check_is_refused_to_an_agent(tree, monkeypatch):
    monkeypatch.delitem(S.WORKSPACE_CHECKS, "files_list")
    with pytest.raises(S.CommandError, match="not available to agents"):
        S.call("files_list", {"root": "local", "key": "ws"})
    assert S.call("files_list", {"root": "local", "key": "ws"}, "ui")["entries"]  # (the user is not limited)


# ------------------------------------------------------------------- files that a document in the workspace names


@pytest.fixture
def places(tmp_path, monkeypatch):
    """The workspace ws/ and a folder out/ beside it."""
    ws, out = tmp_path / "ws", tmp_path / "out"
    ws.mkdir()
    out.mkdir()
    monkeypatch.setenv("OPENSWX_WORKSPACE", str(ws))
    return ws, out


def _as(origin, name, args):
    """Run a command as the user ("ui") or an agent, at once or as a job."""
    who, _, how = origin.partition(" ")
    if how != "job":
        return S.call(name, args, who)
    from openswx.system import jobs
    job = jobs.wait(S.call("start_job", {"name": name, "args": args}, who)["id"], 60)
    if job["state"] != "done":
        raise S.CommandError(job["error"])
    return job["result"]


def _block(path, side):
    S.new_part(path.stem)
    sk = S.create_sketch("Top")["sketch"]
    S.sketch_rectangle(sk, [0, 0], [side, side])
    S.extrude(sk, side)
    S.call("save_part", {"path": str(path)}, "ui")
    S.APP.documents.clear()


WHO = ["agent", "agent job", "ui", "ui job"]


@pytest.mark.parametrize("who", WHO)
def test_a_solidworks_assembly_an_agent_opens_uses_parts_in_the_workspace_only(places, who):
    from test_open_feedback import _good_part
    from test_stored_paths import _tree
    ws, out = places
    path = _tree(ws, _good_part(out))
    if who.startswith("ui"):  # the user's own opens are not limited, in a job too
        assert [c["name"] for c in _as(who, "open_part", {"path": path})["model"]["components"]] == ["cyl-1"]
        return
    with pytest.raises(S.CommandError, match="outside the agent workspace"):
        _as(who, "open_part", {"path": path})
    (ws / "lib").mkdir()
    _good_part(ws / "lib")  # found by its name below the assembly
    assert [c["name"] for c in _as(who, "open_part", {"path": path})["model"]["components"]] == ["cyl-1"]


def test_a_link_in_the_workspace_does_not_bring_in_a_part_from_outside(places):
    from test_open_feedback import _good_part
    from test_stored_paths import _tree
    ws, out = places
    _good_part(out)
    try:
        (ws / "cyl.SLDPRT").symlink_to(out / "cyl.SLDPRT")
    except OSError:
        pytest.skip("this user cannot make links")
    path = _tree(ws, str(ws / "cyl.SLDPRT"))
    with pytest.raises(S.CommandError, match="outside the agent workspace"):
        S.call("open_part", {"path": path})
    assert S.call("open_part", {"path": path}, "ui")["model"]["components"]


@pytest.mark.parametrize("who", WHO)
def test_an_assembly_an_agent_opens_uses_part_files_in_the_workspace_only(places, who):
    ws, out = places
    _kit(ws, out)
    r = _as(who, "open_part", {"path": str(ws / "kit.oswasm")})
    volume = S.APP.asm.components[0].doc(S.APP.documents).body.volume
    if who.startswith("ui"):
        assert "missing_files" not in r and volume == pytest.approx(20 ** 3)
        return
    assert r["missing_files"] == ["Block-1"] and "outside the agent workspace" in r["warning"]
    assert volume == pytest.approx(10 ** 3)  # the copy the assembly keeps
    S.call("pack_and_go", {"folder": str(ws / "packed")})
    assert not (ws / "packed" / "Block.oswprt").exists()


def test_a_drawing_an_agent_opens_uses_a_model_in_the_workspace_only(places):
    import json
    from openswx.exchange.sw_drawing import find_model
    ws, out = places
    _block(out / "Block.oswprt", 10)
    (ws / "d.oswdrw").write_text(json.dumps({"format": "openswx-drawing", "version": 1, "model": "../out/Block.oswprt",
                                             "drawing": {}}), encoding="utf-8")
    with pytest.raises(S.CommandError, match="outside the agent workspace"):
        S.call("open_part", {"path": str(ws / "d.oswdrw")})
    assert not S.APP.documents
    assert S.call("open_part", {"path": str(ws / "d.oswdrw")}, "ui")["open_drawing"]
    model = str(out / "Block.oswprt")
    assert find_model(str(ws / "d.SLDDRW"), [model], ws.resolve()) is None
    assert str(find_model(str(ws / "d.SLDDRW"), [model])) == model


# ---------------------------------------------------------------------------- Insert Part: the file it names


def _inserted(ws, who="ui"):
    """A part in the workspace with a 3 mm block inserted from the file in.oswprt beside it; the feature's name."""
    _block(ws / "in.oswprt", 3)
    _block(ws / "host.oswprt", 1)
    S.call("open_part", {"path": str(ws / "host.oswprt")}, "ui")
    return S.call("insert_part", {"path": str(ws / "in.oswprt"), "merge": False}, who)["feature"]


@pytest.mark.parametrize("how", ["alone", "job", "batch"])
def test_an_agent_points_an_inserted_part_at_files_in_the_workspace_only(places, how):
    ws, out = places
    _block(out / "Other.oswprt", 20)
    _block(ws / "five.oswprt", 5)
    name = _inserted(ws)

    def edit(path, who="agent"):
        args = {"name": name, "params": {"path": path}}
        if how == "batch":
            return S.call("batch", {"commands": [{"name": "edit_feature", "args": args}]}, who)
        return _as(who + (" job" if how == "job" else ""), "edit_feature", args)
    for path in (str(out / "Other.oswprt"), "../out/Other.oswprt"):
        with pytest.raises(S.CommandError, match="outside the agent workspace"):
            edit(path)
        assert S.APP.doc.body.volume == pytest.approx(1 + 3 ** 3)
    edit("five.oswprt")  # (relative: taken from the workspace)
    assert S.APP.doc.body.volume == pytest.approx(1 + 5 ** 3)
    edit(str(out / "Other.oswprt"), "ui")  # the user is not limited
    assert S.APP.doc.body.volume == pytest.approx(1 + 20 ** 3)


def test_a_preview_does_not_change_which_file_an_inserted_part_reads(places):
    ws, out = places
    _block(ws / "five.oswprt", 5)
    name = _inserted(ws)
    r = S.preview("edit_feature", {"name": name, "params": {"path": str(ws / "five.oswprt")}})
    assert not r["ok"] and "never reads files" in r["error"]
    path = S.APP.doc.find(name)["params"]["path"]
    assert S.preview("edit_feature", {"name": name, "params": {"path": path, "position": [5, 0, 0]}})["ok"]


def test_the_other_commands_that_take_a_file_or_folder(places, tmp_path, monkeypatch):
    """A decal's picture, a library feature given by its file and the folder a vault file is copied to."""
    from PIL import Image
    ws, out = places
    monkeypatch.setenv("OPENSWX_HOME", str(tmp_path / "home"))
    for folder in (ws, out):
        Image.new("RGB", (4, 4)).save(folder / "p.png")
        _block(folder / "Cube.oswprt", 2)
    S.new_part("Lib")
    sk = S.create_sketch("Top")["sketch"]
    S.sketch_circle(sk, [0, 0], 5)
    boss = S.extrude(sk, 2)["feature"]
    lib = S.save_library_feature("Boss5", [boss])["saved"]
    for folder in (ws, out):
        (folder / "Boss5.oswlib").write_bytes(open(lib, "rb").read())
    S.call("pdm_set_vault", {"path": str(tmp_path / "vault")}, "ui")
    S.call("pdm_check_in", {"path": str(ws / "Cube.oswprt")}, "ui")

    def calls(folder):
        return [("add_decal", {"face": "Face0", "image": str(folder / "p.png")}),
                ("insert_library_feature", {"name": str(folder / "Boss5.oswlib"), "offset": [20, 0]}),
                ("pdm_get_version", {"name": "Cube.oswprt", "dest_dir": str(folder / "got")}),
                ("pdm_check_out", {"name": "Cube.oswprt", "dest_dir": str(folder / "got"), "open": False})]
    for name, args in calls(out):
        with pytest.raises(S.CommandError, match="outside the agent workspace"):
            S.call(name, args)
    assert not (out / "got").exists()
    for name, args in calls(ws):
        S.call(name, args)
    assert (ws / "got" / "Cube.oswprt").exists()
    S.call("insert_library_feature", {"name": lib, "offset": [40, 0]})  # (list_design_library gives this path)
    S.call("insert_library_feature", {"name": "Boss5", "offset": [60, 0]})
    S.call("add_decal", {"face": "Face0", "image": "data:image/png;base64,AAAA"})
    S.call("add_decal", {"face": "Face0", "image": str(out / "p.png")}, "ui")


def test_a_name_is_not_a_path(tmp_path, monkeypatch):
    """What is saved under a name, or named after the document, stays in its folder."""
    monkeypatch.setenv("OPENSWX_HOME", str(tmp_path / "home"))
    S.new_part("Lib")
    sk = S.create_sketch("Top")["sketch"]
    S.sketch_circle(sk, [0, 0], 5)
    boss = S.extrude(sk, 2)["feature"]
    for name in ("../up", "..\\up", str(tmp_path / "up"), "", ".."):
        with pytest.raises(S.CommandError, match="name"):
            S.save_library_feature(name, [boss])
    S.APP.doc.name = "../../up"  # (a document's name comes from its file)
    S.add_part_to_design_library()
    r = S.export_handoff_pack(str(tmp_path / "a" / "pack"), zip_file=False)
    assert r["files"] and not [p for p in tmp_path.rglob("up*")]
    S.create_drawing()
    S.drawing_set_sheet_format("Minimal")
    with pytest.raises(S.CommandError, match="name"):
        S.drawing_save_sheet_format("../up")


def test_a_packed_copy_stays_in_its_folder(tmp_path):
    _block(tmp_path / "Cube.oswprt", 2)
    S.open_part(str(tmp_path / "Cube.oswprt"))
    r = S.pack_and_go(str(tmp_path / "pack"), prefix="../up-")
    assert [p.parent.name for p in map(type(tmp_path), r["files"])] == ["pack"] and not list(tmp_path.glob("up*"))


def _with_insert(ws, file, name="host"):
    """A part file in the workspace: a 1 mm cube and, named in its content, the inserted part `file`."""
    import json
    _block(ws / f"{name}.oswprt", 1)
    p = ws / f"{name}.oswprt"
    d = json.loads(p.read_text(encoding="utf-8"))
    d["features"].append({"id": "x1", "name": "Insert Part1", "type": "insert_part", "suppressed": False,
                          "params": {"path": str(file), "op": "add", "merge": False}})
    p.write_text(json.dumps(d), encoding="utf-8")
    return p


def _errors():
    return [v["error"] for v in S.APP.doc.state.values() if "error" in v]


@pytest.fixture
def no_parts(monkeypatch):
    from openswx.core import advanced
    from openswx.system import shares
    monkeypatch.setattr(shares, "_parts", set(), raising=False)
    monkeypatch.setattr(advanced, "_PART_CACHE", {})


@pytest.mark.parametrize("who", WHO)
def test_a_part_an_agent_opens_inserts_files_in_the_workspace_only(places, no_parts, who):
    from openswx.core.advanced import _load_part_body
    ws, out = places
    _block(out / "Other.oswprt", 20)
    _block(ws / "in.oswprt", 3)
    _load_part_body(str(ws / "in.oswprt"))
    host = _with_insert(ws, out / "Other.oswprt")
    _as(who, "open_part", {"path": str(host)})
    if who.startswith("ui"):
        assert not _errors() and S.APP.doc.body.volume == pytest.approx(1 + 20 ** 3)
        S.call("edit_feature", {"name": "Boss-Extrude1", "params": {"depth": 2}})  # the user's part: an agent may edit it
        assert not _errors() and S.APP.doc.body.volume == pytest.approx(2 + 20 ** 3)
        return
    assert "outside the agent workspace" in _errors()[0] and S.APP.doc.body.volume == pytest.approx(1)
    S.call("rebuild", {}, "ui")  # (the user's own rebuild reads it: the refusal is not kept)
    assert not _errors() and S.APP.doc.body.volume == pytest.approx(1 + 20 ** 3)


def test_an_agent_is_told_the_same_whether_a_file_outside_the_workspace_exists_or_not(places, no_parts):
    from openswx.core import advanced
    from openswx.exchange.step import stamp
    ws, out = places
    _block(out / "a.oswprt", 20)
    seen = []
    for there in (True, False):
        if not there:
            (out / "a.oswprt").unlink()
        S.call("open_part", {"path": str(_with_insert(ws, out / "a.oswprt"))})
        seen += _errors()
        S.APP.documents.clear()
    assert len(seen) == 2 and seen[0] == seen[1]
    # and a body already read for the user is not handed out either
    _block(out / "a.oswprt", 20)
    f = out / "a.oswprt"
    advanced._PART_CACHE[(str(f), stamp(f))] = (object(), (), (), None)
    S.call("open_part", {"path": str(_with_insert(ws, f))})
    assert "outside the agent workspace" in _errors()[0]


def test_an_agent_edits_a_part_with_files_the_user_inserted(places, no_parts):
    ws, out = places
    _block(out / "Other.oswprt", 20)
    _block(ws / "host.oswprt", 1)
    S.call("open_part", {"path": str(ws / "host.oswprt")}, "ui")
    name = S.call("insert_part", {"path": str(out / "Other.oswprt"), "merge": False}, "ui")["feature"]
    S.call("edit_feature", {"name": name, "params": {"position": [50, 0, 0]}})
    S.call("edit_feature", {"name": "Boss-Extrude1", "params": {"depth": 2}})
    assert not _errors() and S.APP.doc.body.volume == pytest.approx(2 + 20 ** 3)
    # suppressed while the user opened it: never built, and still the user's
    from openswx.system import shares
    S.call("suppress_feature", {"name": name}, "ui")
    S.call("save_part", {"path": str(ws / "host.oswprt")}, "ui")
    S.APP.documents.clear()
    shares._parts.clear()
    S.call("open_part", {"path": str(ws / "host.oswprt")}, "ui")
    S.call("suppress_feature", {"name": name, "suppressed": False})
    assert not _errors() and S.APP.doc.body.volume == pytest.approx(2 + 20 ** 3)


@pytest.mark.parametrize("own_file", [True, False])
@pytest.mark.parametrize("who", ["ui", "agent"])
def test_an_inserted_part_inside_an_assembly(places, no_parts, who, own_file):
    """Whose open it was counts, not who has the component's part built first."""
    import json
    ws, out = places
    _block(out / "Other.oswprt", 20)
    host = _with_insert(ws, out / "Other.oswprt")
    part = json.loads(host.read_text(encoding="utf-8"))
    comp = {"name": "host-1", "part": {} if own_file else part, "x": [0.0] * 6, "fixed": True}
    (ws / "kit.oswasm").write_text(json.dumps({"format": "openswx-assembly", "version": 1, "name": "kit", "mates": [],
                                               "components": [{**comp, "file": "host.oswprt"} if own_file else comp]}), encoding="utf-8")
    S.call("open_part", {"path": str(ws / "kit.oswasm")}, who)
    S.APP.asm.components[0]._doc = None  # (built again, by the agent's request)
    S.call("edit_in_context", {"component": "host-1"})
    assert S.APP.doc.body.volume == pytest.approx(1 + (20 ** 3 if who == "ui" else 0))


def test_a_part_inserted_through_another_part(places, no_parts):
    """in.oswprt is in the workspace and inserts a file that is not; what an agent got of it is not kept for the user."""
    ws, out = places
    _block(out / "Other.oswprt", 20)
    inner = _with_insert(ws, out / "Other.oswprt", "inner")
    host = _with_insert(ws, inner)
    S.call("open_part", {"path": str(host)})
    assert S.APP.doc.body.volume == pytest.approx(1 + 1)
    S.APP.documents.clear()
    S.call("open_part", {"path": str(host)}, "ui")
    assert S.APP.doc.body.volume == pytest.approx(1 + 1 + 20 ** 3)


def test_a_link_put_in_place_of_an_inserted_part(places, no_parts):
    ws, out = places
    _block(out / "Other.oswprt", 20)
    _block(ws / "in.oswprt", 3)
    S.call("open_part", {"path": str(_with_insert(ws, ws / "in.oswprt"))}, "ui")
    (ws / "in.oswprt").unlink()
    try:
        (ws / "in.oswprt").symlink_to(out / "Other.oswprt")
    except OSError:
        pytest.skip("this user cannot make links")
    S.call("edit_feature", {"name": "Boss-Extrude1", "params": {"depth": 2}})
    assert "outside the agent workspace" in _errors()[0]


def _seen_by_an_agent(how=""):
    """The volume an agent gets once it rebuilds the active part (from the steps kept, or all of it), and the errors."""
    for name, args in (("rebuild", {}), ("edit_feature", {"name": "Boss-Extrude1", "params": {"depth": 3}}),
                       ("edit_feature", {"name": "Boss-Extrude1", "params": {"depth": 1}})):
        _as("agent" + how, name, args)
    return S.APP.doc.body.volume, _errors()


def _user_does(what):
    """The user's own actions on a part that is open: none of them opens a file or names one."""
    if what == "preview":
        S._TL.origin = "ui"
        try:
            assert S.preview("edit_feature", {"name": "Boss-Extrude1", "params": {"depth": 2}})["ok"]
        finally:
            S._TL.origin = "agent"
    elif what == "undo":
        S.call("edit_feature", {"name": "Boss-Extrude1", "params": {"depth": 2}}, "agent")
        S.call("undo", {}, "ui")
    elif what == "edit":
        S.call("edit_feature", {"name": "Boss-Extrude1", "params": {"depth": 2}}, "ui")
    elif what == "move the inserted part":
        path = S.APP.doc.find("Insert Part1")["params"]["path"]
        S.call("edit_feature", {"name": "Insert Part1", "params": {"path": path, "position": [90, 0, 0]}}, "ui")
    else:
        S.call(what, {}, "ui")


@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("what", ["preview", "rebuild", "undo", "edit", "get_model", "move the inserted part"])
def test_only_what_the_user_opens_or_puts_in_is_shared_with_the_agent(places, no_parts, what, nested):
    """A document the user opened is shared with the agent, with the parts it uses, and so is a part the user puts in.
    A document the agent opened is built without them when the agent rebuilds it, also after the user's work on it."""
    ws, out = places
    _block(out / "Other.oswprt", 20)
    named = _with_insert(ws, out / "Other.oswprt", "inner") if nested else out / "Other.oswprt"
    S.call("open_part", {"path": str(_with_insert(ws, named))}, "agent")
    _user_does(what)
    volume, errors = _seen_by_an_agent()
    assert volume == pytest.approx(1 + nested) and (nested or "outside the agent workspace" in errors[0])
    S.call("rebuild", {}, "ui")  # and the user still sees all of it: nothing of the agent's was kept
    assert S.APP.doc.body.volume == pytest.approx(1 + nested + 20 ** 3)


@pytest.fixture
def built(monkeypatch):
    """The names of the features that are built, in order (one taken from what is kept is not)."""
    from openswx.core import document
    names = []
    real = dict(document.BUILDERS)
    for kind, build in real.items():
        monkeypatch.setitem(document.BUILDERS, kind, lambda ctx, p, name, build=build: (names.append(name), build(ctx, p, name))[1])
    return names


@pytest.mark.parametrize("case", ["missing", "a file of its own is missing", "a feature of it fails", "outside the workspace"])
@pytest.mark.parametrize("who", ["ui", "agent"])
def test_what_an_inserted_part_lacks_does_not_slow_down_edits(places, no_parts, built, who, case):
    """Only the edited feature is built again; and the whole of it once the file is there."""
    import json
    ws, out = places
    file = ws / "in.oswprt"
    _block(file, 3)
    host = _with_insert(ws, file)
    S.call("open_part", {"path": str(host)}, "ui")
    S.call("create_sketch", {"plane": "Top"}, "ui")
    S.call("sketch_rectangle", {"sketch": "Sketch2", "corner1": [30, 0], "corner2": [31, 1]}, "ui")
    last = S.call("extrude", {"sketch": "Sketch2", "depth": 1, "merge": False}, "ui")["feature"]
    S.call("save_part", {}, "ui")
    S.APP.documents.clear()
    whole = file.read_text(encoding="utf-8")
    if case == "missing":
        file.unlink()
    elif case == "a feature of it fails":
        d = json.loads(whole)
        d["features"].append({**json.loads(json.dumps(d["features"][-1])), "name": "Bad", "params": {**d["features"][-1]["params"], "sketch": "none"}})
        file.write_text(json.dumps(d), encoding="utf-8")
    else:
        far = (ws if case.startswith("a file") else out) / "far.oswprt"
        _block(far, 5)
        _with_insert(ws, far, "in")
        if case.startswith("a file"):
            far.rename(ws / "later.oswprt")
    S.APP.documents.clear()
    S.call("open_part", {"path": str(host)}, who)
    S.call("edit_feature", {"name": last, "params": {"depth": 2}}, who)
    built.clear()
    S.call("edit_feature", {"name": last, "params": {"depth": 3}}, who)
    assert built == [last]
    if case in ("missing", "a feature of it fails"):
        file.write_text(whole, encoding="utf-8")
        S.call("rebuild", {}, who)
        if case == "missing":
            assert not _errors() and S.APP.doc.body.volume == pytest.approx(1 + 27 + 3)
    elif case.startswith("a file"):
        (ws / "later.oswprt").rename(far)
        S.call("rebuild", {}, who)
        assert S.APP.doc.body.volume == pytest.approx(1 + 1 + 125 + 3)


@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("how", ["", " job"])
def test_a_part_the_user_opened_keeps_rebuilding_for_an_agent(places, no_parts, how, nested):
    from openswx.core import advanced
    ws, out = places
    _block(out / "Other.oswprt", 20)
    inner = _with_insert(ws, out / "Other.oswprt", "inner")
    host = _with_insert(ws, inner if nested else out / "Other.oswprt")
    S.call("open_part", {"path": str(host)}, "ui")
    whole = pytest.approx(1 + nested + 20 ** 3)
    assert _seen_by_an_agent(how) == (whole, [])
    S.APP.doc.__dict__.pop("_rb_cache")  # (and with nothing kept)
    advanced._PART_CACHE.clear()
    advanced._LAST.clear()
    assert _seen_by_an_agent(how) == (whole, [])


@pytest.mark.parametrize("how", ["recover_document", "insert_component", "replace_component", "refresh", "insert_part"])
def test_what_the_user_opens_or_puts_in_is_the_users_for_an_agent_too(places, no_parts, monkeypatch, tmp_path, how):
    """The file a part names, and one that this file names in turn, however the user brought the part in."""
    import json
    from openswx.core.advanced import _load_part_body
    from openswx.system import recovery
    ws, out = places
    _block(out / "Other.oswprt", 20)
    inner = _with_insert(out, out / "Other.oswprt", "inner")
    host = _with_insert(ws, inner)
    if how == "recover_document":
        monkeypatch.setattr(recovery, "recovered", lambda: [{"id": "r1", "name": "host", "kind": "part", "path": None, "file": str(host)}])
        monkeypatch.setattr(recovery, "discard", lambda *a: [])
        S.call("recover_document", {"id": "r1"}, "ui")
    elif how == "insert_part":
        S.new_part("P")
        S.call("insert_part", {"path": str(host)}, "ui")
    elif how == "refresh":
        (ws / "kit.oswasm").write_text(json.dumps({"format": "openswx-assembly", "version": 1, "name": "kit", "mates": [], "components": [
            {"name": "host-1", "part": {}, "x": [0.0] * 6, "fixed": True, "file": "host.oswprt"}]}), encoding="utf-8")
        S.call("open_part", {"path": str(ws / "kit.oswasm")}, "ui")
    else:
        _block(ws / "small.oswprt", 1)
        S.new_assembly("A")
        name = S.call("insert_component", {"source": str(ws / "small.oswprt" if how == "replace_component" else host)}, "ui")["component"]
        if how == "replace_component":
            S.call("replace_component", {"name": name, "source": str(host)}, "ui")
    S._TL.origin = "agent"
    for f, volume in ((inner, 1 + 20 ** 3), (out / "Other.oswprt", 20 ** 3)):
        assert _load_part_body(str(f)).volume == pytest.approx(volume)


def _kit(ws, out):
    """ws/kit.oswasm, whose component's file out/Block.oswprt is a 20 mm cube and the copy it keeps a 10 mm one."""
    import json
    _block(out / "Block.oswprt", 10)
    copy = json.loads((out / "Block.oswprt").read_text(encoding="utf-8"))
    _block(out / "Block.oswprt", 20)
    (ws / "kit.oswasm").write_text(json.dumps({"format": "openswx-assembly", "version": 1, "name": "kit", "mates": [], "components": [
        {"name": "Block-1", "part": copy, "x": [0.0] * 6, "fixed": True, "file": "../out/Block.oswprt"}]}), encoding="utf-8")
    return str(ws / "kit.oswasm")


def _shown():
    return S.APP.asm.components[0].doc(S.APP.documents).body.volume


def test_an_agent_opening_the_users_assembly_again_keeps_the_part_files_the_user_loaded(places, no_parts):
    ws, out = places
    path = _kit(ws, out)
    S.call("open_part", {"path": path}, "ui")
    assert _shown() == pytest.approx(20 ** 3)
    r = S.call("open_part", {"path": path}, "agent")
    assert "missing_files" not in r and _shown() == pytest.approx(20 ** 3)
    S.APP.documents.clear()  # (closed: an agent opens it as the user left it)
    assert "missing_files" not in S.call("open_part", {"path": path}, "agent")


@pytest.mark.parametrize("before", [None, "agent"])
def test_an_agent_opening_an_assembly_the_user_did_not_open_gets_its_stored_copies(places, no_parts, before):
    ws, out = places
    path = _kit(ws, out)
    if before:  # (what the user does with it then opens nothing)
        S.call("open_part", {"path": path}, before)
        S.call("get_model", {}, "ui")
        S.call("move_component", {"name": "Block-1", "position": [1, 0, 0]}, "ui")
        S.call("undo", {}, "ui")
        S.APP.asm.dirty = False
    r = S.call("open_part", {"path": path}, "agent")
    assert "outside the agent workspace" in r["warning"] and _shown() == pytest.approx(10 ** 3)


def test_a_part_the_user_put_in_from_its_file_stays_the_users(places, no_parts):
    ws, out = places
    _block(out / "Block.oswprt", 20)
    S.new_assembly("A")
    S.call("insert_component", {"source": str(out / "Block.oswprt")}, "ui")
    S.call("save_part", {"path": str(ws / "A.oswasm")}, "ui")
    S.call("open_part", {"path": str(ws / "A.oswasm")}, "agent")
    assert _shown() == pytest.approx(20 ** 3) and not S.APP.asm.not_loaded
