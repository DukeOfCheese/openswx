"""The file tree's Cloud provider (openswx/files/cloud.py) against a fake openswx-collab server: organisations ›
projects › folders › documents, folders made, renamed, moved and deleted, documents renamed, moved and deleted,
the listing kept for offline, a document deleted on the server while this computer was offline, Recent by
document id, and an open cloud part following its rename."""

from __future__ import annotations

import contextlib
import json

import pytest

pytest.importorskip("openswx_collab_core")
httpx = pytest.importorskip("httpx")
pytest.importorskip("msgpack")

from openswx import files, session as S  # noqa: E402
from openswx.collab import auth, ids, issues, store  # noqa: E402
from openswx.files import Entry, Provider  # noqa: E402
from openswx.files import cloud as cloud_mod  # noqa: E402
from openswx.files.cloud import Cloud, OfflineError, SignedOut  # noqa: E402
from openswx.system import recent  # noqa: E402
from collab_fakes import SERVER, FakeNet, FakeServer, settle, welcome  # noqa: E402
from test_collab_doc import block_part, share  # noqa: E402
from test_collab_doc import _home  # noqa: E402, F401 (a fresh home for every test here too)

HOST = ids.host_of(SERVER)
WRITES = {"rename", "move", "delete", "mkdir", "create"}


@pytest.fixture
def server(monkeypatch, tmp_path):
    fake = FakeServer()
    mock = httpx.MockTransport(fake.handler)
    monkeypatch.setattr(auth, "server", lambda: SERVER)
    monkeypatch.setattr(auth, "token", lambda: "tok")
    monkeypatch.setattr(auth, "user", lambda: {"id": "u1", "name": "Ada"})
    monkeypatch.setattr(auth, "shared", lambda u=None, tok=None: contextlib.nullcontext(
        httpx.Client(base_url=u or SERVER, transport=mock)))
    return fake


@pytest.fixture
def cloud(server):
    return Cloud(SERVER, {"id": "u1", "name": "Ada"})


def names(entries):
    return [e.name for e in entries]


def kept_store(doc_id):
    """A store with a snapshot for doc_id (nothing unsent), as opening the part here once leaves behind."""
    from openswx_collab_core import Engine
    st = store.DocStore(HOST, doc_id)
    st.snapshot(Engine("u1.testclient", {"features": []}, 3).save())
    st.write_meta(name="Kept")
    st.close()
    return ids.folder() / "docs" / HOST / doc_id


# ------------------------------------------------------------------------------------------------ the roots


def test_cloud_joins_the_roots_after_the_local_ones_when_signed_in(server):
    rs = files.roots()
    assert [r.id for r in rs][-1] == "cloud" and rs[0].id == "local"
    c = rs[-1]
    assert isinstance(c, Provider) and isinstance(c, Cloud)
    root = c.stat(None)
    assert root.kind == "folder" and root.key == "" and root.sync["signed_in"] is True
    assert root.sync["server"] == SERVER and root.can == frozenset({"open"})


def test_signed_out_the_cloud_root_asks_for_a_sign_in(server, monkeypatch):
    monkeypatch.setattr(auth, "token", lambda: None)
    c = files.roots()[-1]
    assert c.id == "cloud"
    root = c.stat(None)
    assert root.sync == {"signed_in": False} and root.can == frozenset()
    listing = c.list(None)
    assert list(listing) == [] and listing.parent.sync == {"signed_in": False}
    with pytest.raises(SignedOut):
        c.mkdir("project:p1", "X")
    assert server.requests == []  # (nothing asked of the server)


# ---------------------------------------------------------------------------------------------- listing


def test_listing_goes_organisation_project_folder_document(server, cloud):
    top = server.folder("p1", "Chassis")
    sub = server.folder("p1", "Wheels", top)
    server.folder("p2", "Elsewhere")
    w = server.doc("p1", "Wheel", sub)
    server.doc("p1", "Rover", kind="assembly")
    server.doc("p1", "Axle", top)

    orgs = cloud.list(None)
    assert names(orgs) == ["Lab", "Robotics"] and orgs[1].key == "org:o1" and orgs[1].role == "owner"
    assert all(e.kind == "folder" and e.root == "cloud" and e.path == (e.name,) for e in orgs)

    projects = cloud.list("org:o1")
    assert names(projects) == ["Arm", "Rover"] and projects[1].key == "project:p1"
    assert projects[1].path == ("Robotics", "Rover") and projects[1].role == "owner"

    in_project = cloud.list("project:p1")
    assert names(in_project) == ["Chassis", "Rover"]  # (folders first, then the documents at the top)
    assert [e.kind for e in in_project] == ["folder", "assembly"]
    assert in_project[0].key == f"folder:{top}" and in_project[1].key.startswith("doc:")
    assert ("GET", "/api/projects/p1/documents", "folder=root") in server.requests

    in_folder = cloud.list(f"folder:{top}")
    assert names(in_folder) == ["Wheels", "Axle"]
    deep = cloud.list(f"folder:{sub}")
    wheel = deep[0]
    assert wheel.key == f"doc:{w}" and wheel.doc_id == w and wheel.kind == "part"
    assert wheel.path == ("Robotics", "Rover", "Chassis", "Wheels", "Wheel")
    assert wheel.online == ("Bob",) and wheel.modified == 1700000000.0 and wheel.role == "owner"


def test_organisations_and_projects_are_not_changed_from_here_and_viewers_get_no_write_abilities(server, cloud):
    f = server.folder("p3", "Inbox")
    server.doc("p3", "Note", f)
    server.doc("p2", "Gear")
    for e in [*cloud.list(None), *cloud.list("org:o1"), *cloud.list("org:o2")]:
        assert not e.can & {"rename", "move", "delete"}, e
    assert {"mkdir", "create"} <= next(e for e in cloud.list("org:o1") if e.name == "Rover").can
    viewer = [cloud.stat("project:p3"), *cloud.list("project:p3"), *cloud.list(f"folder:{f}")]
    assert all(not e.can & WRITES for e in viewer) and all("open" in e.can for e in viewer)
    gear = cloud.list("project:p2")[0]  # (an editor: renames and moves, but only an owner deletes)
    assert {"open", "rename", "move"} <= gear.can and "delete" not in gear.can


def test_keys_are_checked(cloud):
    for bad in ("nope", "doc:", "doc:../x", "org:a/b", "folder:a b"):
        with pytest.raises(ValueError):
            cloud.list(bad)


# ---------------------------------------------------------------------------------------------- changes


def test_mkdir_rename_and_move_folders(server, cloud):
    a = cloud.mkdir("project:p1", "  Chassis ")
    assert a.kind == "folder" and a.name == "Chassis" and a.path == ("Robotics", "Rover", "Chassis")
    fid = a.key.split(":", 1)[1]
    assert server.folders[fid]["parent_id"] is None and server.folders[fid]["project_id"] == "p1"
    b = cloud.mkdir(a.key, "Wheels")
    assert server.folders[b.key.split(":", 1)[1]]["parent_id"] == fid
    assert cloud.rename(b.key, "Tyres").name == "Tyres"
    moved = cloud.move(b.key, "project:p1")
    assert server.folders[b.key.split(":", 1)[1]]["parent_id"] is None and moved.path == ("Robotics", "Rover", "Tyres")
    with pytest.raises(ValueError, match="into itself"):
        cloud.move(a.key, a.key)
    with pytest.raises(ValueError):
        cloud.mkdir(None, "X")  # (folders are made inside a project)
    with pytest.raises(ValueError):
        cloud.mkdir("project:p1", "  ")
    with pytest.raises(ValueError):
        cloud.rename("project:p1", "New name")  # (not from here)
    with pytest.raises(ValueError):
        cloud.move(b.key, "project:p2")  # (a move stays in its project)


def test_rename_move_and_delete_documents(server, cloud):
    f = server.folder("p1", "Chassis")
    w = server.doc("p1", "Wheel")
    e = cloud.rename(f"doc:{w}", "Front wheel")
    assert e.name == "Front wheel" and server.docs[w]["name"] == "Front wheel" and e.key == f"doc:{w}"
    e = cloud.move(f"doc:{w}", f"folder:{f}")
    assert server.docs[w]["folder_id"] == f and e.path == ("Robotics", "Rover", "Chassis", "Front wheel")
    e = cloud.move(f"doc:{w}", "project:p1")
    assert server.docs[w]["folder_id"] is None and e.path == ("Robotics", "Rover", "Front wheel")
    cloud.delete(f"doc:{w}")
    assert w not in server.docs and ("DELETE", f"/api/documents/{w}", "") in server.requests
    with pytest.raises(FileNotFoundError):
        cloud.stat(f"doc:{w}")


def test_deleting_a_folder_deletes_its_contents(server, cloud):
    f = server.folder("p1", "Chassis")
    sub = server.folder("p1", "Wheels", f)
    w = server.doc("p1", "Wheel", sub)
    cloud.list(f"folder:{sub}")
    cloud.delete(f"folder:{f}")
    assert ("DELETE", f"/api/folders/{f}", "contents=delete") in server.requests
    assert not server.folders and w not in server.docs
    assert names(cloud.list("project:p1")) == []


# ------------------------------------------------------------------------------------------------ offline


def test_offline_the_saved_listing_is_served_and_changes_are_refused(server, cloud):
    f = server.folder("p1", "Chassis")
    w = server.doc("p1", "Wheel", f)
    online = names(cloud.list(f"folder:{f}"))
    assert cloud.list(f"folder:{f}").parent.sync is None
    cloud.list(None)
    cloud.list("org:o1")
    cloud.list("project:p1")
    server.down = True
    listing = cloud.list(f"folder:{f}")
    assert names(listing) == online
    assert listing.parent.sync["offline"] is True and listing.parent.sync["saved_at"] > 0
    assert listing.parent.key == f"folder:{f}" and listing.parent.name == "Chassis"
    assert all(not e.can & WRITES for e in listing) and "open" in listing[0].can
    assert names(cloud.list(None)) == ["Lab", "Robotics"] and cloud.list("project:p1").parent.sync["offline"]
    for op, args in (("mkdir", ("project:p1", "New")), ("rename", (f"doc:{w}", "X")),
                     ("move", (f"doc:{w}", "project:p1")), ("delete", (f"doc:{w}",)), ("delete", (f"folder:{f}",))):
        with pytest.raises(OfflineError):
            getattr(cloud, op)(*args)
    assert server.docs[w]["name"] == "Wheel"
    with pytest.raises(OfflineError):
        cloud.list("project:p2")  # (never listed here)


def test_the_saved_listing_is_only_for_the_account_that_saw_it(server, cloud, monkeypatch):
    cloud.list(None)
    monkeypatch.setattr(auth, "user", lambda: {"id": "u2", "name": "Bob"})
    server.down = True
    with pytest.raises(OfflineError):
        Cloud(SERVER, {"id": "u2", "name": "Bob"}).list(None)


def test_a_document_deleted_while_offline_leaves_the_list_and_its_store_once_online(server, cloud):
    """Review Focus 5: offline with a stale listing, a part deleted on the server meanwhile still opens from its
    store; online again it goes from the list, its store and Recent, and nothing loops."""
    w = server.doc("p1", "Wheel")
    keep = server.doc("p1", "Hub")
    cloud.list("project:p1")
    folder = kept_store(w)
    recent.add(doc_id=w, kind="part", name="Wheel", server=SERVER)
    server.down = True
    del server.docs[w]  # (someone deletes it while this computer is offline)
    assert names(cloud.list("project:p1")) == ["Hub", "Wheel"]  # (the stale listing)
    assert (folder / "snapshot.bin").exists()  # (it still opens offline from its store)
    server.down = False
    assert names(cloud.list("project:p1")) == ["Hub"]
    assert not folder.exists() and w not in store.kept_documents(HOST)
    assert w not in json.dumps(store.cached_listing(HOST))
    assert [e.get("doc_id") for e in recent.entries()] == []
    looked = server.count("GET", f"/api/documents/{w}")
    assert looked == 1
    cloud.list("project:p1")
    assert server.count("GET", f"/api/documents/{w}") == looked  # (no loop: it is not asked about again)
    assert keep in json.dumps(store.cached_listing(HOST))


def test_a_404_for_a_document_removes_its_store_and_cached_row(server, cloud):
    w = server.doc("p1", "Wheel")
    cloud.list("project:p1")
    folder = kept_store(w)
    del server.docs[w]
    with pytest.raises(FileNotFoundError):
        cloud.stat(f"doc:{w}")
    assert not folder.exists() and w not in json.dumps(store.cached_listing(HOST))


def test_a_moved_document_is_not_taken_for_a_deleted_one(server, cloud):
    f = server.folder("p1", "Chassis")
    w = server.doc("p1", "Wheel")
    cloud.list("project:p1")
    folder = kept_store(w)
    server.docs[w]["folder_id"] = f  # (moved by someone else)
    assert names(cloud.list("project:p1")) == ["Chassis"]
    assert folder.exists()


# ------------------------------------------------------------------------------------------------- Recent


def test_recent_keeps_a_cloud_entry_across_a_rename_and_a_move(server, cloud, tmp_path):
    f = server.folder("p1", "Chassis")
    w = server.doc("p1", "Wheel")
    local = tmp_path / "plate.oswprt"
    local.write_bytes(b"x")
    recent.add(local)
    recent.add(doc_id=w, kind="part", name="Wheel", server=SERVER)
    cloud.rename(f"doc:{w}", "Front wheel")
    cloud.move(f"doc:{w}", f"folder:{f}")
    got = recent.entries()
    assert [e.get("doc_id") for e in got] == [w, None]
    assert got[0]["name"] == "Front wheel" and got[0]["folder"].endswith("Chassis") and got[0]["cloud"] is True
    assert got[0]["path"] is None and got[1]["path"] == str(local.resolve())
    recent.add(doc_id=w, kind="part", name="Front wheel", server=SERVER)  # (opened again: once, on top)
    assert [e.get("doc_id") for e in recent.entries()] == [w, None]
    assert [e.get("doc_id") for e in recent.remove(doc_id=w)] == [None]


def test_recent_files_and_clearing_take_a_document_id(server, tmp_path):
    w = server.doc("p1", "Wheel")
    recent.add(doc_id=w, kind="part", name="Wheel", server=SERVER)
    got = S.call("recent_files", {})["recent"]
    assert got[0]["doc_id"] == w and got[0]["name"] == "Wheel"
    assert S.call("clear_recent_files", {"doc_id": w})["recent"] == []


# ----------------------------------------------------------------------------- an open part follows along


def test_an_open_cloud_part_follows_its_rename_and_move(server, cloud):
    """Review Focus 2 (here; with a real server in test_collab_cloud_home.py): renamed or moved, it stays open,
    and its tab, status and store follow."""
    net = FakeNet()
    doc = block_part()
    c = share(net, doc)
    server.doc("p1", "Block", doc_id="doc1")
    f = server.folder("p1", "Chassis")
    cloud.rename("doc:doc1", "Big block")
    assert S.APP.active == "Big block" and S.APP.documents["Big block"] is doc and doc.name == "Big block"
    st = c.status()
    assert st["document"] == "Big block" and st["cloud_name"] == "Big block" and not c.closed
    assert c.store.read_meta()["name"] == "Big block"
    cloud.move("doc:doc1", f"folder:{f}")
    assert S.APP.active == "Big block" and not c.closed
    server.docs["doc1"]["name"] = "Renamed elsewhere"  # (someone else renames it: seen at the next listing)
    cloud.list(f"folder:{f}")
    assert S.APP.active == "Renamed elsewhere" and c.status()["cloud_name"] == "Renamed elsewhere"


def test_the_provider_shape(cloud, server):
    w = server.doc("p1", "Wheel")
    e = cloud.stat(f"doc:{w}")
    assert isinstance(e, Entry) and e.root == "cloud" and e.doc_id == w and e.path[-1] == "Wheel"
    assert cloud_mod.key_of("doc", w) == f"doc:{w}"


# ------------------------------------------------------------- unsent edits are never lost to a 404


def closed_with_edits(server, edits: bool = True):
    """doc1, opened here as a cloud part, edited (the change waits for an answer that never comes) and closed:
    its store keeps the snapshot and, with edits, the queued change."""
    from openswx.collab import copies
    doc = block_part()
    c = share(FakeNet(), doc)
    server.doc("p1", "Block", doc_id="doc1")
    if edits:
        S.edit_feature("Boss-Extrude1", {"depth": 25})
        assert c.status()["pending"] == 1
    c.close()
    from openswx_collab_core import Engine
    with store.DocStore(HOST, "doc1") as st:
        assert Engine.load(*st.load()).has_pending is edits  # (the edit waits in the store)
    S.APP.documents.clear()
    S.APP.active = None
    return ids.folder() / "docs" / HOST / "doc1", copies.folder()


def copied_depth(sync_copies):
    made = sorted(sync_copies.glob("*.oswprt")) if sync_copies.exists() else []
    assert len(made) == 1, made
    d = json.loads(made[0].read_text(encoding="utf-8"))
    return next(f for f in d["features"] if f["name"] == "Boss-Extrude1")["params"]["depth"]


def test_a_404_on_a_stat_keeps_unsent_edits_as_a_copy_before_the_store_goes(server, cloud):
    folder, sync_copies = closed_with_edits(server)
    del server.docs["doc1"]  # (deleted, or Bob lost access: the same 404)
    with pytest.raises(FileNotFoundError, match="never sent were kept"):
        cloud.stat("doc:doc1")
    assert not folder.exists()
    assert copied_depth(sync_copies) == 25  # (the user's version: the edit on top of the snapshot)
    kept = [i for i in issues.stored(HOST) if i["kind"] == "kept_copy"]  # (a Sync issue, kept on disk)
    assert [(i["doc_id"], i["copy"]) for i in kept] == [("doc1", str(next(sync_copies.glob("*.oswprt"))))]


def test_a_document_dropped_from_a_listing_keeps_unsent_edits_as_a_copy(server, cloud):
    folder, sync_copies = closed_with_edits(server)
    cloud.list("project:p1")
    del server.docs["doc1"]
    assert names(cloud.list("project:p1")) == []
    assert not folder.exists() and copied_depth(sync_copies) == 25


def test_a_store_with_nothing_unsent_is_removed_without_a_copy(server, cloud):
    folder, sync_copies = closed_with_edits(server, edits=False)
    assert folder.exists()
    del server.docs["doc1"]
    with pytest.raises(FileNotFoundError) as err:
        cloud.stat("doc:doc1")
    assert "kept" not in str(err.value) and not folder.exists()
    assert not sync_copies.exists() or not list(sync_copies.glob("*.oswprt"))
    assert issues.stored(HOST) == []


def test_deleting_a_folder_keeps_unsent_edits_of_its_saved_documents(server, cloud):
    folder, sync_copies = closed_with_edits(server)
    f = server.folder("p1", "Chassis")
    server.docs["doc1"]["folder_id"] = f
    cloud.list(f"folder:{f}")
    cloud.delete(f"folder:{f}")
    assert "doc1" not in server.docs and not folder.exists() and copied_depth(sync_copies) == 25


def test_a_store_that_cannot_be_read_is_left_as_it_is_and_stays_listed(server, cloud):
    """Unsent work that cannot be copied is never deleted, and the part does not vanish from the app: its saved
    row and Recent entry stay, it is listed as gone (open only), and listing again neither raises nor loops."""
    folder, sync_copies = closed_with_edits(server)
    recent.add(doc_id="doc1", kind="part", name="Block", server=SERVER)
    cloud.list("project:p1")
    (folder / "snapshot.bin").write_bytes(b"not an engine state")
    del server.docs["doc1"]
    with pytest.raises(FileNotFoundError, match="gone from the server.*could not be copied yet"):
        cloud.stat("doc:doc1")
    assert (folder / "queue.bin").exists() and (folder / "snapshot.bin").exists()
    assert "doc1" in json.dumps(store.cached_listing(HOST)["contents"])
    assert [e.get("doc_id") for e in recent.entries()] == ["doc1"]
    assert issues.stored(HOST) == [] and not (sync_copies.exists() and list(sync_copies.glob("*.oswprt")))
    for n in (1, 2):  # (each listing asks about it once, keeps showing it, and never raises)
        listed = cloud.list("project:p1")
        assert [(e.doc_id, e.sync, e.can) for e in listed] == [("doc1", {"gone": True}, frozenset({"open"}))]
        assert server.count("GET", "/api/documents/doc1") == 1 + n
    assert "doc1" in json.dumps(store.cached_listing(HOST)["contents"]) and folder.exists()
    assert [e.get("doc_id") for e in recent.entries()] == ["doc1"]


def test_a_part_open_here_keeps_its_store_row_and_recent_entry(server, cloud):
    net = FakeNet()
    share(net, block_part())
    server.doc("p1", "Block", doc_id="doc1")
    recent.add(doc_id="doc1", kind="part", name="Block", server=SERVER)
    cloud.list("project:p1")
    del server.docs["doc1"]
    with pytest.raises(FileNotFoundError, match="open here"):
        cloud.stat("doc:doc1")
    assert "doc1" in json.dumps(store.cached_listing(HOST)["contents"])
    assert [e.get("doc_id") for e in recent.entries()] == ["doc1"]


# ------------------------------------------------------------------------------------------- sync state


def test_each_document_carries_its_sync_state_by_id(server, cloud):
    closed_with_edits(server)  # (doc1 "Block": closed, one change waiting in its store)
    fresh = server.doc("p1", "Wheel")  # (never opened here)
    twin = server.doc("p1", "Block")  # (the same name as doc1, never opened here: its own state)
    viewed = server.doc("p3", "Notes")
    kept_store(viewed)
    listed = {e.doc_id: e.sync for e in cloud.list("project:p1")}
    assert listed["doc1"] == {"state": "1 waiting", "pending": 1, "issues": 0, "here": True, "open": False}
    assert listed[fresh]["state"] == listed[twin]["state"] == "Not on this computer"
    assert cloud.stat("doc:doc1").sync["state"] == "1 waiting"
    assert [e.sync["state"] for e in cloud.list("project:p3")] == ["View only"]
    server.down = True
    listed = {e.doc_id: e.sync for e in cloud.list("project:p1")}
    assert listed["doc1"]["state"] == "Offline, 1 waiting" and listed["doc1"]["offline"] is True
    assert listed["doc1"]["saved_at"] > 0 and listed[fresh]["state"] == "Not on this computer"


def test_an_open_document_s_sync_state_is_its_client_s(server, cloud):
    net = FakeNet()
    share(net, block_part())
    server.doc("p1", "Block", doc_id="doc1")
    net.drop("doc1")
    S.edit_feature("Boss-Extrude1", {"depth": 25})
    (row,) = cloud.list("project:p1")
    assert row.sync == {"state": "Offline, 1 waiting", "pending": 1, "issues": 0, "here": True, "open": True}


def test_folders_and_the_root_carry_no_sync_state(server, cloud):
    server.folder("p1", "Chassis")
    (row,) = cloud.list("project:p1")
    assert row.kind == "folder" and row.sync is None


# ------------------------------------------------------------------------------------------ minor follow-ups


def test_an_open_part_s_tab_follows_even_when_its_store_already_has_the_name(server, cloud):
    """The tab is compared, not only the store's name: a rename seen while the tab could not be renamed is
    finished at the next listing."""
    doc = block_part()
    c = share(FakeNet(), doc)
    server.doc("p1", "Big block", doc_id="doc1")
    c.meta["name"] = "Big block"  # (the name taken already, the tab not renamed yet)
    cloud.list("project:p1")
    assert S.APP.active == "Big block" and S.APP.documents["Big block"] is doc


def test_renaming_the_tab_waits_for_the_command_lock_only_so_long(server, cloud, monkeypatch):
    import threading
    doc = block_part()
    share(FakeNet(), doc)
    server.doc("p1", "Big block", doc_id="doc1")
    held, done = threading.Event(), threading.Event()

    def busy():  # (a long command elsewhere)
        with S.APP.lock:
            held.set()
            done.wait(10)
    t = threading.Thread(target=busy)
    t.start()
    held.wait(10)
    monkeypatch.setattr(cloud_mod, "LOCK_WAIT", 0.05)
    try:
        cloud.list("project:p1")  # (returns: the tab keeps its name for now)
        assert "Big block" not in S.APP.documents and doc in S.APP.documents.values()
    finally:
        done.set()
        t.join()
    cloud.list("project:p1")
    assert S.APP.active == "Big block" and S.APP.documents["Big block"] is doc


def test_recent_follows_and_forgets_only_the_part_on_this_server(server, cloud):
    w = server.doc("p1", "Wheel")
    recent.add(doc_id=w, kind="part", name="Theirs", server="https://elsewhere.example")
    cloud.rename(f"doc:{w}", "Front wheel")
    assert [e["name"] for e in recent.entries()] == ["Theirs"]
    cloud.delete(f"doc:{w}")
    assert [e["name"] for e in recent.entries()] == ["Theirs"]
    assert recent.remove(doc_id=w, server=SERVER) and recent.remove(doc_id=w) == []


def test_a_document_that_left_a_listing_and_cannot_be_looked_up_is_logged_and_kept(server, cloud, caplog):
    kept_store("doc9")
    server.doc("p1", "Kept", doc_id="doc9")
    cloud.list("project:p1")
    server.docs["doc9"]["project_id"] = "p2"
    server.fail["/api/documents/doc9"] = 500
    with caplog.at_level("WARNING", logger="openswx.files.cloud"):
        assert names(cloud.list("project:p1")) == []
    assert "answered 500" in caplog.text and (ids.folder() / "docs" / HOST / "doc9").exists()


def test_a_gone_row_stays_gone_offline(server, cloud):
    folder, _ = closed_with_edits(server)
    cloud.list("project:p1")
    (folder / "snapshot.bin").write_bytes(b"not an engine state")
    del server.docs["doc1"]
    cloud.list("project:p1")
    server.down = True
    (row,) = cloud.list("project:p1")
    assert row.doc_id == "doc1" and row.sync == {"gone": True} and row.can == frozenset({"open"})


def test_a_part_open_here_in_a_deleted_folder_is_listed_in_the_place_above(server, cloud):
    share(FakeNet(), block_part())
    f = server.folder("p1", "Chassis")
    server.doc("p1", "Block", folder=f, doc_id="doc1")
    cloud.list("project:p1")
    cloud.list(f"folder:{f}")
    cloud.delete(f"folder:{f}")
    for down in (False, True):
        server.down = down
        listed = cloud.list("project:p1")
        assert [(e.doc_id, e.sync) for e in listed] == [("doc1", {"gone": True})]


@pytest.mark.parametrize("parent_listed", ["now", "never"])
def test_a_part_that_had_to_stay_is_listed_above_when_that_place_was_never_listed_here(server, cloud, monkeypatch,
                                                                                       parent_listed):
    """The folder was reached without listing the project here (a link, Recent): the place above is listed when the
    folder is deleted, or, if that fails, saved with only the part that had to stay; it is reachable in Home."""
    share(FakeNet(), block_part())
    f = server.folder("p1", "Chassis")
    server.doc("p1", "Block", folder=f, doc_id="doc1")
    server.doc("p1", "Other", doc_id="doc2")
    cloud.list(f"folder:{f}")
    real, blocked = cloud._contents, [parent_listed == "never"]

    def contents(kind, ident):
        if blocked[0]:
            raise OSError("offline")
        return real(kind, ident)
    monkeypatch.setattr(cloud, "_contents", contents)
    cloud.delete(f"folder:{f}")
    blocked[0] = False
    server.down = True
    listed = {e.doc_id: e.sync for e in cloud.list("project:p1")}
    assert listed["doc1"] == {"gone": True}
    assert ("doc2" in listed) == (parent_listed == "now")  # (only what the server said is listed offline)
    server.down = False
    listed = {e.doc_id: e.sync for e in cloud.list("project:p1")}
    assert listed["doc1"] == {"gone": True} and "doc2" in listed


def test_a_listing_that_cannot_be_saved_after_the_store_went_still_reports_the_copy(server, cloud, monkeypatch):
    folder, sync_copies = closed_with_edits(server)
    cloud.list("project:p1")
    del server.docs["doc1"]

    def refused(host, d):
        raise PermissionError(13, "denied")
    monkeypatch.setattr(store, "_write_listings", refused)
    with pytest.raises(FileNotFoundError, match="never sent were kept"):
        cloud.stat("doc:doc1")
    assert not folder.exists() and copied_depth(sync_copies) == 25
    assert [i["kind"] for i in issues.stored(HOST)] == ["kept_copy"]


def test_a_folder_s_project_comes_from_the_listings_saved_here(server, cloud):
    f = server.folder("p2", "Arm parts")
    cloud.stat(f"folder:{f}")  # (never seen: the projects are looked through)
    server.requests.clear()
    again = Cloud(SERVER, {"id": "u1", "name": "Ada"})  # (another command: nothing in memory)
    assert again.stat(f"folder:{f}").name == "Arm parts"
    assert [p for _, p, _ in server.requests] == ["/api/projects/p2/folders"]


def test_a_viewer_s_waiting_changes_are_a_sync_issue_open_or_closed(server, cloud):
    net = FakeNet()
    c = share(net, block_part())
    server.doc("p3", "Block", doc_id="doc1")  # (Notes: the user is a viewer there now)
    net.drop("doc1")
    S.edit_feature("Boss-Extrude1", {"depth": 25})
    net.connect("doc1", welcome(1, changes=[], read_only=True))
    settle(c)
    (row,) = cloud.list("project:p3")
    assert row.sync["state"] == "Sync issue" and row.sync["open"] is True
    c.close()
    S.APP.documents.clear()
    S.APP.active = None
    (row,) = cloud.list("project:p3")
    assert row.sync["state"] == "Sync issue" and row.sync["open"] is False
    assert [i["id"] for i in issues.listing(SERVER)] == ["held-doc1"]


# ------------------------------------------------------------------------------------- cloud assemblies


def _delete_says(server, cloud, body, doc=None):
    w = doc or server.doc("p1", "Wheel")
    server.delete_409 = body
    with pytest.raises(Exception) as e:
        cloud.delete(f"doc:{w}")
    server.delete_409 = None
    assert w in server.docs
    return str(e.value)


def test_deleting_a_used_part_shows_who_uses_it(server, cloud):
    one = {"message": "assemblies use this part", "assemblies": [{"id": "a1", "name": "Rover"}],
           "in_projects_you_cannot_open": False}
    assert _delete_says(server, cloud, one).endswith("assemblies use this part. Used in: Rover")
    two = {"message": "in use", "assemblies": [{"id": "a1", "name": "Rover"}, {"id": "a2", "name": "Arm"}],
           "in_projects_you_cannot_open": True}
    assert _delete_says(server, cloud, two).endswith("in use. Used in: Rover, Arm and others in projects you cannot open")
    hidden = {"message": "in use", "assemblies": [], "in_projects_you_cannot_open": True}
    assert _delete_says(server, cloud, hidden).endswith("in use. Used in assemblies in projects you cannot open")
    # (the same inside FastAPI's `detail`)
    assert _delete_says(server, cloud, {"detail": one}).endswith("assemblies use this part. Used in: Rover")


def test_a_used_part_s_409_body_is_hostile_input(server, cloud):
    for body in (b"not json", [1, 2], "text", {"message": 5, "assemblies": "x"}, {"detail": [1]}):
        said = _delete_says(server, cloud, body)
        assert "Used in" not in said and "409" in said
    many = {"message": "in use", "assemblies": [{"id": f"a{i}", "name": "N" * 10000} for i in range(30)]
            + [{"name": 5}, "x", None]}
    said = _delete_says(server, cloud, many)
    assert said.count("N" * 200) == 20 and "N" * 201 not in said and said.endswith("and 10 more")
    assert len(said) < 5000
    bad_list = _delete_says(server, cloud, {"message": "in use", "assemblies": "nope",
                                            "in_projects_you_cannot_open": "yes"})
    assert "Used in" not in bad_list and "in use" in bad_list
    long_msg = _delete_says(server, cloud, {"message": "M" * 10000, "assemblies": [{"name": "Rover"}]})
    assert len(long_msg) < 1000 and long_msg.endswith("Used in: Rover")


def test_assemblies_are_listed_as_assemblies_with_a_sync_state(server, cloud):
    asm = server.doc("p1", "Rover asm", kind="assembly")
    listed = {e.doc_id: e for e in cloud.list("project:p1")}
    e = listed[asm]
    assert e.kind == "assembly" and e.sync["state"] == "Not on this computer" and e.sync["here"] is False
    assert cloud.stat(f"doc:{asm}").kind == "assembly"


def test_rename_move_delete_a_cloud_assembly(server, cloud):  # (opening one: tests/test_files_cloud_assembly_live.py)
    f = server.folder("p1", "Chassis")
    asm = server.doc("p1", "Rover asm", kind="assembly")
    e = cloud.rename(f"doc:{asm}", "Rover 2")
    assert e.kind == "assembly" and e.name == "Rover 2"
    e = cloud.move(f"doc:{asm}", f"folder:{f}")
    assert e.kind == "assembly" and e.path[-2:] == ("Chassis", "Rover 2")
    cloud.delete(f"doc:{asm}")
    assert asm not in server.docs
    with pytest.raises(FileNotFoundError):
        cloud.stat(f"doc:{asm}")


def test_recent_keeps_a_cloud_assembly_by_id_across_a_rename(server, cloud):  # (reopening it: the live test file)
    asm = server.doc("p1", "Rover asm", kind="assembly")
    recent.add(doc_id=asm, kind="assembly", name="Rover asm", server=SERVER)
    got = [e for e in recent.entries() if e.get("doc_id") == asm]
    assert got and got[0]["kind"] == "assembly" and got[0]["cloud"] is True
    cloud.rename(f"doc:{asm}", "Rover 2")
    recent.follow(asm, name="Rover 2", server=SERVER)
    assert [e["name"] for e in recent.entries() if e.get("doc_id") == asm] == ["Rover 2"]


def _assembly_store(doc, pairs):
    """A closed assembly's store: a snapshot, nothing waiting, and `tree` as given."""
    kept_store(doc)
    with store.DocStore(HOST, doc) as st:
        st.write_meta(kind="assembly", tree=pairs)


def _put_state(doc, seq):
    from openswx.collab import states
    states.cache_for(HOST).put(doc, seq, {"features": []}, {})


def test_a_closed_assembly_with_missing_states_is_partly_here(server, cloud):
    from openswx.collab import syncstate
    asm = server.doc("p1", "Rover asm", kind="assembly")
    part, other = "a" * 32, "b" * 32
    _assembly_store(asm, [[part, 3], [other, 0]])
    _put_state(part, 3)
    got = syncstate.file_state(SERVER, asm, kind="assembly")
    assert got["state"] == "Partly on this computer" and got["here"] is True
    _put_state(other, 0)
    assert syncstate.file_state(SERVER, asm, kind="assembly")["state"] == "Up to date"
    # (a part's `tree` means nothing, and the listing carries the state)
    assert syncstate.file_state(SERVER, asm)["state"] == "Up to date"
    _assembly_store(asm, [[part, 3], [other, 9]])
    assert {e.doc_id: e.sync["state"] for e in cloud.list("project:p1")}[asm] == "Partly on this computer"


def test_an_assembly_s_tree_meta_is_hostile_input(server):
    from openswx.collab import syncstate
    asm = "c" * 32
    for tree in ("x", 5, {"a": 1}, [None, 1, "x", [1], ["a" * 32], ["../x", 1], ["a" * 32, -1], ["a" * 32, True],
                                    ["a" * 32, 1.5], [["a" * 32, 1, 2]]]):
        _assembly_store(asm, tree)
        assert syncstate.file_state(SERVER, asm, kind="assembly")["state"] == "Up to date"
    pairs = [[f"{i:032x}", 1] for i in range(syncstate.MAX_TREE + 50)]
    _assembly_store(asm, pairs)
    assert syncstate.file_state(SERVER, asm, kind="assembly")["state"] == "Partly on this computer"
    for d, q in pairs[:syncstate.MAX_TREE]:  # (all of the first MAX_TREE kept: the rest is not looked at)
        _put_state(d, q)
    assert syncstate.file_state(SERVER, asm, kind="assembly")["state"] == "Up to date"
    assert syncstate.file_state(SERVER, "../x", kind="assembly")["state"] == "Not on this computer"
    assert syncstate.file_state(SERVER, None, kind="assembly")["state"] == "Not on this computer"


def test_deleting_a_folder_reads_and_writes_the_saved_listings_a_few_times_however_many_folders(server, cloud, monkeypatch):
    top = server.folder("p1", "Chassis")
    subs = [server.folder("p1", f"S{n}", top) for n in range(12)]
    docs = [server.doc("p1", f"D{n}", folder=f) for n, f in enumerate(subs)]
    server.doc("p1", "Loose", doc_id="loose")
    for key in ("project:p1", f"folder:{top}", *(f"folder:{f}" for f in subs)):
        cloud.list(key)
    count = {"read": 0, "write": 0}

    def counted(name, how):
        real = getattr(store, name)

        def run(*a):
            count[how] += 1
            return real(*a)
        monkeypatch.setattr(store, name, run)
    counted("cached_listing", "read")
    counted("_write_listings", "write")
    cloud.delete(f"folder:{top}")
    assert count["write"] <= 2 and count["read"] <= 5, count  # (once more for the list of folders it asked for)
    kept = store.cached_listing(HOST)["contents"]
    assert list(kept) == ["project:p1"] and not any(d in json.dumps(kept["project:p1"]["data"]["documents"]) for d in docs)
    assert "loose" in json.dumps(kept)


def test_the_saved_documents_of_a_project_lose_those_of_a_deleted_folder(server, cloud, monkeypatch):
    """Also the ones in folders that were never listed here."""
    top = server.folder("p1", "Chassis")
    inner = server.folder("p1", "Inner", top)
    beside = server.folder("p1", "Beside")
    gone = [server.doc("p1", "A", folder=top), server.doc("p1", "B", folder=inner)]
    stay = [server.doc("p1", "C", folder=beside), server.doc("p1", "D")]
    kept_here = server.doc("p1", "E", folder=inner)
    cloud.project_documents("p1")
    cloud.stat(f"folder:{top}")
    monkeypatch.setattr(store, "kept_documents", lambda host: {kept_here})  # (it has a store here: it can still be opened)
    count = []
    real = store._write_listings
    monkeypatch.setattr(store, "_write_listings", lambda *a: (count.append(a), real(*a))[1])
    cloud.delete(f"folder:{top}")
    rows = {d["id"] for d in store.cached_listing(HOST)["documents"]["p1"]["data"]}
    assert not rows & set(gone) and {*stay, kept_here} <= rows and len(count) <= 2
