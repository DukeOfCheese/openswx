"""The files_* commands (openswx/commands/files.py): the file tree for the page and for MCP agents, over a Local
root and a fake Cloud. No command holds the command lock while the server answers."""

from __future__ import annotations

import contextlib
import threading

import pytest

pytest.importorskip("openswx_collab_core")
pytest.importorskip("httpx")
pytest.importorskip("msgpack")

import httpx  # noqa: E402
from openswx import session as S  # noqa: E402
from openswx.collab import auth  # noqa: E402
from test_collab_doc import SERVER, _home  # noqa: E402, F401
import test_files_cloud  # noqa: E402


def call(_n, /, **args):
    return S.call(_n, args)


def fails(_n, /, **args):
    with pytest.raises(S.CommandError) as e:
        S.call(_n, args)
    return str(e.value)


def touch(p, data=b"x"):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    return p


@pytest.fixture
def fake_server(monkeypatch, tmp_path):
    """The fake collaboration server of test_files_cloud.py, signed in."""
    return test_files_cloud.server.__wrapped__(monkeypatch, tmp_path)


@pytest.fixture
def docs(tmp_path):
    return tmp_path / "docs"  # (the documents folder of the _home fixture: the "local" root)


def test_roots_are_plain_dicts_local_first_then_cloud(fake_server, docs):
    got = call("files_roots")["roots"]
    assert [r["root"] for r in got] == ["local", "cloud"]
    assert got[0]["kind"] == "folder" and got[1]["sync"]["signed_in"] is True
    assert isinstance(got[1]["can"], list) and got[1]["can"] == ["open"]
    assert isinstance(got[0]["path"], list)


def test_local_list_mkdir_rename_move_delete(docs):
    touch(docs / "a.oswprt", b"123")
    got = call("files_list", root="local")
    assert [e["name"] for e in got["entries"]] == ["a.oswprt"] and got["unreadable"] is False
    assert got["entries"][0]["can"] == sorted(got["entries"][0]["can"]) and got["entries"][0]["size"] == 3
    made = call("files_mkdir", root="local", name="Chassis")
    assert made["name"] == "Chassis" and made["kind"] == "folder" and (docs / "Chassis").is_dir()
    inner = call("files_mkdir", root="local", parent=made["key"], name="Inner")
    assert inner["path"] == ["Chassis", "Inner"]
    renamed = call("files_rename", root="local", key="a.oswprt", name="b.oswprt")
    assert renamed["key"] == "b.oswprt" and (docs / "b.oswprt").exists()
    moved = call("files_move", root="local", key="b.oswprt", to_root="local", to_key="Chassis")
    assert moved["key"] == "Chassis/b.oswprt" and (docs / "Chassis" / "b.oswprt").exists()
    assert call("files_list", root="local", key="Chassis")["parent"] is None  # (Local lists have no parent row)
    assert call("files_delete", root="local", key="Chassis/b.oswprt") == {"deleted": "Chassis/b.oswprt"}
    assert not (docs / "Chassis" / "b.oswprt").exists()


def test_errors_are_readable(docs, fake_server):
    assert "no file root 'nope'" in fails("files_list", root="nope")
    assert "outside the root" in fails("files_list", root="local", key="../x")
    assert fails("files_rename", root="local", key="missing.oswprt", name="x.oswprt")
    assert fails("files_delete", root="local", key="missing.oswprt")
    assert "not a usable name" in fails("files_mkdir", root="local", name="a/b")
    assert "between roots" in fails("files_move", root="local", key="x", to_root="cloud", to_key="project:p1")
    assert fails("files_list", root="cloud", key="folder:" + "f" * 32)
    assert fails("files_open", root="local", key="missing.oswprt")


def test_open_a_local_file_goes_through_open_part(docs):
    call("files_roots")  # (makes the documents folder)
    call("new_part", name="Src")
    call("save_part", path=str(docs / "Gear.oswprt"))
    call("close_document", name="Src")
    out = call("files_open", root="local", key="Gear.oswprt")
    assert out["opened"] == "Gear.oswprt" and "Gear" in call("list_documents")["documents"][0]["name"]
    call("files_mkdir", root="local", name="Dir")
    assert "not a document" in fails("files_open", root="local", key="Dir")


def test_cloud_operations_and_open_goes_through_collab_open(fake_server, monkeypatch):
    server = fake_server
    f = server.folder("p1", "Chassis")
    d = server.doc("p1", "Wheel", f)
    got = call("files_list", root="cloud", key="project:p1")
    assert [e["name"] for e in got["entries"]] == ["Chassis"]
    made = call("files_mkdir", root="cloud", parent="project:p1", name="Wheels")
    assert made["key"].startswith("folder:")
    r = call("files_rename", root="cloud", key=f"doc:{d}", name="Front wheel")
    assert r["name"] == "Front wheel" and r["doc_id"] == d
    m = call("files_move", root="cloud", key=f"doc:{d}", to_root="cloud", to_key="project:p1")
    assert m["path"][-2:] == ["Rover", "Front wheel"]
    seen = []
    monkeypatch.setitem(S.COMMANDS["collab_open"], "fn", lambda document_id: seen.append(document_id) or {"ok": 1})
    assert call("files_open", root="cloud", key=f"doc:{d}")["opened"] == d and seen == [d]
    assert "not a document" in fails("files_open", root="cloud", key="project:p1")
    call("files_delete", root="cloud", key=f"doc:{d}")
    assert d not in server.docs and "not found" in fails("files_rename", root="cloud", key=f"doc:{d}", name="x")


def test_no_command_holds_the_lock_while_the_server_is_slow(fake_server, docs, monkeypatch):
    server = fake_server
    f = server.folder("p1", "Chassis")
    d = server.doc("p1", "Wheel", f)
    calls = [("files_list", dict(root="cloud", key="project:p1")),
             ("files_mkdir", dict(root="cloud", parent="project:p1", name="New")),
             ("files_rename", dict(root="cloud", key=f"doc:{d}", name="Renamed")),
             ("files_move", dict(root="cloud", key=f"doc:{d}", to_root="cloud", to_key="project:p1")),
             ("files_delete", dict(root="cloud", key=f"doc:{d}"))]
    inside, release = threading.Event(), threading.Event()
    original = server.handler

    def slow(request):
        inside.set()
        assert release.wait(10)
        return original(request)
    mock = httpx.MockTransport(slow)
    monkeypatch.setattr(auth, "shared", lambda u=None, tok=None: contextlib.nullcontext(
        httpx.Client(base_url=u or SERVER, transport=mock)))
    for name, args in calls:
        inside.clear()
        release.clear()
        out, err = [], []

        def run():
            try:
                out.append(S.call(name, args))
            except Exception as exc:  # noqa: BLE001
                err.append(exc)
        t = threading.Thread(target=run)
        t.start()
        assert inside.wait(10), f"{name} never reached the server"
        free = S.APP.lock.acquire(timeout=2)  # (from this thread, while the server is answering)
        if free:
            S.APP.lock.release()
        release.set()
        t.join(10)
        assert free, f"{name} held the command lock while the server was slow"
        assert not err, err
