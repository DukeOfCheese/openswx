"""The file tree's Cloud provider (openswx/files/cloud.py) against a fake openswx-collab server: organisations ›
projects › folders › documents, folders made, renamed, moved and deleted, documents renamed, moved and deleted,
the listing kept for offline, a document deleted on the server while this computer was offline, Recent by
document id, and an open cloud part following its rename."""

from __future__ import annotations

import contextlib
import itertools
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
from test_collab_doc import SERVER, FakeNet, block_part, settle, share, welcome  # noqa: E402
from test_collab_doc import _home  # noqa: E402, F401 (a fresh home for every test here too)

HOST = ids.host_of(SERVER)
WRITES = {"rename", "move", "delete", "mkdir", "create"}


class FakeServer:
    """Just enough of the REST interface (docs/protocol.md) in memory. `down` makes every request fail to
    connect; `requests` records (method, path, query)."""

    def __init__(self):
        self.down = False
        self.fail: dict[str, int] = {}  # (path -> the status every request to it gets)
        self.requests: list[tuple[str, str, str]] = []
        self._ids = (f"{n:032x}" for n in itertools.count(1))
        self.orgs = {"o1": {"id": "o1", "name": "Robotics", "role": "owner"},
                     "o2": {"id": "o2", "name": "Lab", "role": "member"}}
        self.projects = {"p1": {"id": "p1", "name": "Rover", "org_id": "o1", "role": "owner"},
                         "p2": {"id": "p2", "name": "Arm", "org_id": "o1", "role": "editor"},
                         "p3": {"id": "p3", "name": "Notes", "org_id": "o2", "role": "viewer"}}
        self.folders: dict[str, dict] = {}
        self.docs: dict[str, dict] = {}

    def folder(self, project, name, parent=None):
        fid = next(self._ids)
        self.folders[fid] = {"id": fid, "project_id": project, "parent_id": parent, "name": name, "created_at": 1.0}
        return fid

    def doc(self, project, name, folder=None, kind="part", doc_id=None):
        did = doc_id or next(self._ids)
        self.docs[did] = {"id": did, "project_id": project, "folder_id": folder, "name": name, "kind": kind,
                          "format_version": 1, "seq": 3, "created_by": "u1", "created_at": 1.0,
                          "updated_at": 1700000000.0, "online": [{"name": "Bob", "colour": "#00f"}],
                          "online_count": 1}
        return did

    def count(self, method, path):
        return sum(1 for m, p, _ in self.requests if m == method and p == path)

    def handler(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("refused", request=request)
        m, path, q = request.method, request.url.path, request.url.params
        self.requests.append((m, path, request.url.query.decode()))
        if path in self.fail:
            return httpx.Response(self.fail[path], json={"detail": "failed"})
        body = json.loads(request.content) if request.content else {}
        parts = path.strip("/").split("/")[1:]  # (without "api")
        no = httpx.Response(404, json={"detail": "not found"})
        if parts == ["orgs"] and m == "GET":
            return httpx.Response(200, json=list(self.orgs.values()))
        if len(parts) == 3 and parts[0] == "orgs" and parts[2] == "projects":
            return httpx.Response(200, json=[p for p in self.projects.values() if p["org_id"] == parts[1]])
        if len(parts) == 3 and parts[0] == "projects":
            pid = parts[1]
            if pid not in self.projects:
                return no
            role = self.projects[pid]["role"]
            if parts[2] == "folders" and m == "GET":
                return httpx.Response(200, json=sorted((f for f in self.folders.values() if f["project_id"] == pid),
                                                       key=lambda f: f["name"]))
            if parts[2] == "folders" and m == "POST":
                if role == "viewer":
                    return httpx.Response(403, json={"detail": "your role is too low"})
                parent = body.get("parent_id")
                if parent is not None and (parent not in self.folders or self.folders[parent]["project_id"] != pid):
                    return httpx.Response(422, json={"detail": "no such folder in this project"})
                fid = self.folder(pid, body["name"].strip(), parent)
                return httpx.Response(201, json=self.folders[fid])
            if parts[2] == "documents" and m == "GET":
                where = q.get("folder")
                out = [d for d in self.docs.values() if d["project_id"] == pid
                       and (where is None or d["folder_id"] == (None if where == "root" else where))]
                return httpx.Response(200, json=sorted(out, key=lambda d: d["name"]))
        if len(parts) == 2 and parts[0] == "folders":
            f = self.folders.get(parts[1])
            if f is None:
                return httpx.Response(404, json={"detail": "no such folder"})
            if m == "PATCH":
                if "name" in body:
                    f["name"] = body["name"].strip()
                if "parent_id" in body:
                    p = body["parent_id"]
                    walk = p
                    while walk is not None:
                        if walk == f["id"]:
                            return httpx.Response(422, json={"detail": "a folder cannot go inside itself"})
                        walk = self.folders[walk]["parent_id"]
                    f["parent_id"] = p
                return httpx.Response(200, json=f)
            if m == "DELETE":
                contents = q.get("contents", "move")
                gone = {f["id"]}
                changed = True
                while changed:
                    changed = False
                    for g in self.folders.values():
                        if g["parent_id"] in gone and g["id"] not in gone:
                            gone.add(g["id"])
                            changed = True
                for d in list(self.docs.values()):
                    if d["folder_id"] in gone:
                        if contents == "delete":
                            del self.docs[d["id"]]
                        else:
                            d["folder_id"] = f["parent_id"]
                for g in gone:
                    self.folders.pop(g)
                return httpx.Response(204)
        if len(parts) == 2 and parts[0] == "documents":
            d = self.docs.get(parts[1])
            if d is None:
                return httpx.Response(404, json={"detail": "no such document"})
            if m == "GET":
                return httpx.Response(200, json={**d, "role": self.projects[d["project_id"]]["role"]})
            if m == "PATCH":
                if "name" in body:
                    d["name"] = body["name"].strip()
                if "folder_id" in body:
                    d["folder_id"] = body["folder_id"]
                return httpx.Response(200, json={**d, "role": self.projects[d["project_id"]]["role"]})
            if m == "DELETE":
                del self.docs[d["id"]]
                return httpx.Response(204)
        return no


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
