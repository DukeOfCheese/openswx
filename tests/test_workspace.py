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
