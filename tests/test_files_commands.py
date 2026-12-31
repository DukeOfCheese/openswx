"""The files_* commands (openswx/commands/files.py): the file tree for the page and for MCP agents, over a Local
root and a fake Cloud. No command holds the command lock while the server answers."""

from __future__ import annotations

import contextlib
import sys
import threading
from pathlib import Path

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
    assert fails("files_move", root="local", key="x", to_root="cloud", to_key="project:p1")  # (no such file)
    assert "inside one root" in fails("files_copy", root="local", key="x", to_root="local")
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
    from openswx.collab import commands_collab as cc
    monkeypatch.setattr(cc, "open_cloud_document", lambda document_id: seen.append(document_id) or {"ok": 1})
    assert call("files_open", root="cloud", key=f"doc:{d}")["opened"] == d and seen == [d]
    assert "not a document" in fails("files_open", root="cloud", key="project:p1")
    S.call("files_delete", {"root": "cloud", "key": f"doc:{d}"}, "ui")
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
                out.append(S.call(name, args, "ui"))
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


def test_opening_a_cloud_part_does_not_hold_the_lock_while_the_server_is_slow(fake_server, monkeypatch):
    """files_open -> the real open path (GET of the document, then the welcome): the lock is free meanwhile."""
    d = fake_server.doc("p1", "Wheel")
    inside, release = threading.Event(), threading.Event()
    original = fake_server.handler
    gets = []

    def slow(request):
        if request.method == "GET" and request.url.path == f"/api/documents/{d}":
            gets.append(1)
        if len(gets) == 2 and not inside.is_set():  # (the first is files_open looking the entry up; the second is the open's own)
            inside.set()
            assert release.wait(10)
        return original(request)
    mock = httpx.MockTransport(slow)
    monkeypatch.setattr(auth, "shared", lambda u=None, tok=None: contextlib.nullcontext(
        httpx.Client(base_url=u or SERVER, transport=mock)))
    from openswx.collab import doc as client_doc
    reached = []

    def stop(*a, **k):
        reached.append(1)
        raise S.DocumentError("stop here")
    monkeypatch.setattr(client_doc.DocClient, "open", stop)
    err = []

    def run():
        try:
            S.call("files_open", {"root": "cloud", "key": f"doc:{d}"})
        except Exception as exc:  # noqa: BLE001
            err.append(exc)
    t = threading.Thread(target=run)
    t.start()
    assert inside.wait(10), "files_open never asked the server for the document"
    free = S.APP.lock.acquire(timeout=2)
    if free:
        S.APP.lock.release()
    release.set()
    t.join(10)
    assert free, "files_open held the command lock while the server was slow"
    assert reached and "stop here" in str(err[0])


def _open_saved(docs, name="Gear"):
    call("files_roots")
    call("new_part", name=name)
    call("save_part", path=str(docs / f"{name}.oswprt"))
    return S.APP.documents[S.APP.active]


def test_renaming_or_moving_an_open_file_updates_the_open_document(docs):
    from pathlib import Path

    from openswx.system import recent
    doc = _open_saved(docs)
    recent.add(docs / "Gear.oswprt")
    call("files_rename", root="local", key="Gear.oswprt", name="Cog.oswprt")
    assert Path(doc.path) == docs / "Cog.oswprt" and doc.name == "Cog" and S.APP.active == "Cog"
    assert [e["name"] for e in recent.entries() if e.get("path")] == ["Cog.oswprt"]
    call("files_mkdir", root="local", name="Sub")
    call("files_move", root="local", key="Cog.oswprt", to_root="local", to_key="Sub")
    assert Path(doc.path) == docs / "Sub" / "Cog.oswprt"
    call("save_part")
    assert (docs / "Sub" / "Cog.oswprt").exists() and not (docs / "Cog.oswprt").exists()


def test_a_folder_holding_an_open_file_renames_and_moves_with_it(docs):
    from pathlib import Path
    call("files_roots")
    (docs / "A").mkdir()
    (docs / "B").mkdir()
    call("new_part", name="Part9")
    call("save_part", path=str(docs / "A" / "Part9.oswprt"))
    doc = S.APP.documents["Part9"]
    call("files_rename", root="local", key="A", name="A2")
    assert Path(doc.path) == docs / "A2" / "Part9.oswprt" and doc.name == "Part9"
    call("files_move", root="local", key="A2", to_root="local", to_key="B")
    assert Path(doc.path) == docs / "B" / "A2" / "Part9.oswprt"
    call("save_part")
    assert (docs / "B" / "A2" / "Part9.oswprt").exists()


def test_deleting_an_open_file_or_its_folder_is_refused(docs):
    call("files_roots")
    (docs / "A").mkdir()
    call("new_part", name="Part9")
    call("save_part", path=str(docs / "A" / "Part9.oswprt"))
    assert "Part9.oswprt is open in openswx; close it first" in fails("files_delete", root="local", key="A/Part9.oswprt")
    assert "open in openswx" in fails("files_delete", root="local", key="A")
    assert (docs / "A" / "Part9.oswprt").exists()
    call("close_document", name="Part9")
    call("files_delete", root="local", key="A")
    assert not (docs / "A").exists()


def test_files_reveal_shows_a_local_entry_in_the_file_manager(docs, fake_server, monkeypatch):
    from openswx.commands import files as fc
    touch(docs / "Sub" / "Gear.oswprt")
    started = []
    monkeypatch.setattr(fc, "_launch", started.append)
    got = call("files_reveal", root="local", key="Sub/Gear.oswprt")
    assert Path(got["revealed"]) == (docs / "Sub" / "Gear.oswprt").resolve()
    (cmd,) = started
    target = str((docs / "Sub" / "Gear.oswprt").resolve())
    if sys.platform == "win32":
        from openswx.system.browser import windows_program
        assert cmd == f'"{windows_program("explorer.exe")}" /select,"{target}"'
    elif sys.platform == "darwin":
        assert cmd == ["open", "-R", target]
    else:
        assert cmd == ["xdg-open", str((docs / "Sub").resolve())]
    call("files_reveal", root="local")  # (the root folder itself)
    assert len(started) == 2
    # never a place outside a Local root, a missing file, or the Cloud
    assert "outside the root" in fails("files_reveal", root="local", key="../elsewhere")
    fails("files_reveal", root="local", key="Sub/Missing.oswprt")
    assert "Local" in fails("files_reveal", root="cloud", key="doc:d1")
    assert len(started) == 2
    monkeypatch.setattr(fc.sys, "platform", "darwin")
    assert fc._reveal_command(docs / "Sub") == ["open", "-R", str(docs / "Sub")]
    monkeypatch.setattr(fc.sys, "platform", "linux")
    assert fc._reveal_command(docs / "Sub" / "Gear.oswprt") == ["xdg-open", str(docs / "Sub")]


def test_file_operations_are_not_part_of_the_open_part(docs):
    """Browsing and arranging files is not an edit of the part on screen: nothing goes into its journal (the
    script export_script writes and the .oswprt keeps) and it does not become unsaved."""
    touch(docs / "a.oswprt", b"123")
    call("new_part", name="Open")
    doc = S.APP.active_doc
    doc.dirty = False
    before = list(doc.journal or [])
    call("files_list", root="local")
    made = call("files_mkdir", root="local", name="Dir")
    call("files_rename", root="local", key="a.oswprt", name="b.oswprt")
    call("files_move", root="local", key="b.oswprt", to_root="local", to_key=made["key"])
    call("files_delete", root="local", key="Dir/b.oswprt")
    assert S.APP.active_doc is doc
    assert (doc.journal or []) == before and doc.dirty is False
    assert not any(str(e.get("command", "")).startswith("files_") for e in doc.journal or [])
    script = call("export_script")
    assert "files_" not in str(script)


def test_opening_a_file_from_the_tree_does_not_enter_its_journal(docs):
    call("files_roots")
    call("new_part", name="Src")
    call("save_part", path=str(docs / "Gear.oswprt"))
    call("close_document", name="Src")
    call("files_open", root="local", key="Gear.oswprt")
    assert not any(str(e.get("command", "")).startswith("files_") for e in S.APP.active_doc.journal or [])


def test_opening_a_cloud_part_does_not_hold_the_lock_while_waiting_for_the_welcome(fake_server, monkeypatch):
    """files_open -> DocClient.open, no store yet: it waits for the server's welcome (the real wait) with the
    command lock let go."""
    import test_collab_doc
    from openswx.collab import doc as client_doc
    d = fake_server.doc("p1", "Wheel")
    net = test_collab_doc.FakeNet()
    attached = threading.Event()
    net.on_attach = lambda c: attached.set()  # (connected, never welcomed: the open waits)
    monkeypatch.setattr(client_doc, "network", lambda: net)
    err = []

    def run():
        try:
            S.call("files_open", {"root": "cloud", "key": f"doc:{d}"})
        except Exception as exc:  # noqa: BLE001
            err.append(exc)
    t = threading.Thread(target=run)
    t.start()
    assert attached.wait(10), "files_open never connected the part"
    free = S.APP.lock.acquire(timeout=2)
    if free:
        S.APP.lock.release()
    net.clients[d].closed = True  # (ends the wait: as if signed out meanwhile)
    t.join(10)
    assert free, "files_open held the command lock while waiting for the welcome"
    assert err and "stopped" in str(err[0])


def test_moving_a_link_to_an_open_file_leaves_the_open_document_alone(docs, tmp_path, monkeypatch):
    """Renaming, moving or deleting a link changes the link only: a document open through what it points to keeps
    its path (a relative link moved elsewhere points somewhere else, and must not drag the document there)."""
    import os

    from openswx.files import local
    monkeypatch.setenv(local.TEST_TRASH_ENV, str(tmp_path / "bin"))
    call("files_roots")
    (docs / "real").mkdir()
    (docs / "Sub").mkdir()
    call("new_part", name="Gear")
    call("save_part", path=str(docs / "real" / "Gear.oswprt"))
    doc = S.APP.documents["Gear"]
    try:
        os.symlink("real", docs / "alias", target_is_directory=True)  # (relative)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not permitted here")
    call("files_move", root="local", key="alias", to_root="local", to_key="Sub")
    assert Path(doc.path) == docs / "real" / "Gear.oswprt"
    call("files_rename", root="local", key="Sub/alias", name="alias2")
    assert Path(doc.path) == docs / "real" / "Gear.oswprt" and doc.name == "Gear"
    call("files_delete", root="local", key="Sub/alias2")  # (not refused: only the link goes)
    assert (docs / "real" / "Gear.oswprt").exists() and not os.path.lexists(docs / "Sub" / "alias2")


def test_a_renamed_file_keeps_its_place_in_recent(docs):
    from openswx.system import recent
    _open_saved(docs)
    touch(docs / "Other.oswprt")
    recent.add(docs / "Gear.oswprt")
    recent.add(docs / "Other.oswprt")  # (the newer)
    call("files_rename", root="local", key="Gear.oswprt", name="Cog.oswprt")
    assert [e["name"] for e in recent.entries() if e.get("path")] == ["Other.oswprt", "Cog.oswprt"]


def test_files_open_refuses_an_entry_off_this_disk_that_is_no_cloud_document(monkeypatch):
    from openswx.commands import files as F
    from openswx.files import Entry

    class Elsewhere:
        id = "elsewhere"

        def stat(self, key):
            return Entry("elsewhere", key, "Thing", "part", ("Thing",), None, None, can=frozenset({"open"}))
    monkeypatch.setattr(F, "_root", lambda root_id: Elsewhere())
    assert "Thing cannot be opened" in fails("files_open", root="elsewhere", key="x")


def test_files_open_looks_again_just_before_reading(docs, tmp_path, monkeypatch):
    """A file swapped for a link pointing out of the root after files_open looked it up is not read."""
    import os

    from openswx.files.local import Local
    call("files_roots")
    touch(docs / "p.oswprt")
    outside = touch(tmp_path / "outside" / "q.oswprt")
    real_stat = Local.stat

    def stat_then_swap(self, key):
        e = real_stat(self, key)
        os.remove(docs / "p.oswprt")
        try:
            os.symlink(outside, docs / "p.oswprt")
        except (OSError, NotImplementedError):
            pytest.skip("symlinks not permitted here")
        return e
    monkeypatch.setattr(Local, "stat", stat_then_swap)
    before = dict(S.APP.documents)
    assert "outside the root" in fails("files_open", root="local", key="p.oswprt")
    assert S.APP.documents == before
