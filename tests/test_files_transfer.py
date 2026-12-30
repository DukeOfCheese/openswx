"""Moving parts from Local into the Cloud and copying them out (openswx/files/transfer.py, files_move across roots,
files_copy), against the fake collaboration server of test_files_cloud.py with document creation, content and
blobs added. The local file of a part goes to the trash only once the server has the document; a move cut short
(the answer lost, or openswx closed before the trash) loses no file, is listed as failed, and a retry makes no
second cloud document."""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import threading
import time
from pathlib import Path

import pytest

pytest.importorskip("openswx_collab_core")
httpx = pytest.importorskip("httpx")
pytest.importorskip("msgpack")

from openswx import session as S  # noqa: E402
from openswx.collab import auth, blobs as B  # noqa: E402
from openswx.collab import doc as D  # noqa: E402
from openswx.core import assembly  # noqa: E402
from openswx.core.document import DocumentError  # noqa: E402
from openswx.files import transfer  # noqa: E402
from test_collab_doc import SERVER, FakeNet  # noqa: E402
from test_collab_doc import _home  # noqa: E402, F401 (a fresh home and documents folder for every test)
from test_files_cloud import FakeServer  # noqa: E402

STRIPPED = ("rollback", "active_config", "display_state", "journal", "name")


class Server(FakeServer):
    """FakeServer with documents created (folder_id, content kept as state 0), their content, and blobs.
    `lose_answer`: the next document creation is made, then the connection drops before the answer.
    `events` records "create" (a document made) in order, beside the test's "trash". `kinds` is the kind each
    document was made with. `refuse` answers a creation by document name with that status and detail instead of
    making it. `down_after`: after that many creations, every request fails to connect."""

    def __init__(self, events):
        super().__init__()
        self.events = events
        self.contents: dict[str, dict] = {}
        self.blobs: dict[str, bytes] = {}
        self.lose_answer = False
        self.kinds: dict[str, str] = {}
        self.refuse: dict[str, tuple[int, str]] = {}
        self.down_after: int | None = None

    def handler(self, request):
        if self.down or (self.down_after is not None and len(self.kinds) >= self.down_after):
            raise httpx.ConnectError("refused", request=request)
        m, path = request.method, request.url.path
        parts = path.strip("/").split("/")[1:]
        if len(parts) == 3 and parts[0] == "projects" and parts[2] == "documents" and m == "POST":
            self.requests.append((m, path, ""))
            pid = parts[1]
            if self.projects.get(pid, {}).get("role") not in ("owner", "editor"):
                return httpx.Response(403, json={"detail": "your role is too low"})
            body = json.loads(request.content)
            fid = body.get("folder_id")
            if fid is not None and (fid not in self.folders or self.folders[fid]["project_id"] != pid):
                return httpx.Response(422, json={"detail": "no such folder in this project"})
            if body["name"] in self.refuse:
                status, detail = self.refuse[body["name"]]
                return httpx.Response(status, json={"detail": detail})
            kind = body.get("kind", "part")
            did = self.doc(pid, body["name"], fid, kind)
            self.kinds[did] = kind
            self.docs[did].update(seq=0, created_at=time.time(), online=[], online_count=0)
            self.contents[did] = {k: v for k, v in body["content"].items() if k not in STRIPPED}
            self.events.append(("create", body["name"]))
            if self.lose_answer:
                self.lose_answer = False
                raise httpx.ReadError("connection reset", request=request)
            return httpx.Response(201, json={**self.docs[did], "role": self.projects[pid]["role"]})
        if len(parts) == 3 and parts[0] == "documents" and parts[2] == "content" and m == "GET":
            self.requests.append((m, path, request.url.query.decode()))
            if parts[1] not in self.docs:
                return httpx.Response(404, json={"detail": "no such document"})
            return httpx.Response(200, json={"document": parts[1], "seq": self.docs[parts[1]]["seq"],
                                             "content": self.contents.get(parts[1], {"features": []})})
        if len(parts) == 4 and parts[0] == "projects" and parts[2] == "blobs" and parts[3] == "missing":
            return httpx.Response(200, json=[s for s in json.loads(request.content) if s not in self.blobs])
        if len(parts) == 4 and parts[0] == "projects" and parts[2] == "blobs":
            if m == "PUT":
                self.blobs[parts[3]] = request.content
                return httpx.Response(204)
            if m == "GET":
                self.requests.append((m, path, ""))
                if parts[3] not in self.blobs:
                    return httpx.Response(404, json={"detail": "no such blob"})
                return httpx.Response(200, content=self.blobs[parts[3]])
        return super().handler(request)

    def created(self):
        return [d for d in self.docs.values() if d["id"] in self.contents]


@pytest.fixture
def events():
    return []


@pytest.fixture
def server(monkeypatch, events):
    fake = Server(events)
    mock = httpx.MockTransport(fake.handler)
    monkeypatch.setattr(auth, "server", lambda: SERVER)
    monkeypatch.setattr(auth, "token", lambda: "tok")
    monkeypatch.setattr(auth, "user", lambda: {"id": "u1", "name": "Ada"})
    monkeypatch.setattr(auth, "shared", lambda u=None, tok=None: contextlib.nullcontext(
        httpx.Client(base_url=u or SERVER, transport=mock)))
    return fake


@pytest.fixture
def trash(monkeypatch, tmp_path, events):
    """send2trash, recorded: the item is moved into tmp/trash (so a test sees that nothing was lost)."""
    bin_ = tmp_path / "trash"
    bin_.mkdir()

    def to_trash(p):
        p = Path(p)
        events.append(("trash", p.name))
        shutil.move(str(p), str(bin_ / p.name))
    monkeypatch.setattr(transfer, "trash", to_trash)
    return bin_


@pytest.fixture
def docs(tmp_path):
    d = tmp_path / "docs"
    d.mkdir(exist_ok=True)
    return d


@pytest.fixture
def net():
    n = FakeNet()
    D.set_network(n)
    yield n
    D.set_network(None)


def call(_n, /, **args):
    return S.call(_n, args, "ui")


def allowed(_n, /, **args):
    """An agent's request to take something into the Cloud, once the user has said yes to it in the window."""
    asked = S.call(_n, args, "agent")
    assert asked["needs"] == "inserted_files", asked
    [q] = S.call("inserted_file_requests", {}, "ui")["requests"]
    S.call("answer_inserted_files", {"id": q["id"], "answer": "upload"}, "ui")
    return S.call(_n, args, "agent")


def saved_part(path: Path, name: str | None = None, depth: float = 10.0) -> Path:
    """A real part (a sketched block) saved at path and closed."""
    S.new_part(name=name or path.stem)
    sk = S.create_sketch("Top")["sketch"]
    S.sketch_rectangle(sk, [0, 0], [40, 20])
    S.extrude(sk, depth=depth)
    path.parent.mkdir(parents=True, exist_ok=True)
    S.save_part(str(path))
    S.close_document(S.APP.active)
    return path


def assembly_using(path: Path, part: Path) -> Path:
    data = {"format": "openswx-assembly", "version": 1, "name": path.stem, "mate_counter": 0,
            "components": [{"name": "Gear-1", "part": {"features": []}, "link": None, "x": [0, 0, 0, 0, 0, 0],
                            "fixed": True, "file": str(part)}], "mates": []}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def move(key, to_key="project:p1", **kw):
    return call("files_move", root="local", key=key, to_root="cloud", to_key=to_key, **kw)


def state_of(result, name):
    return next(i for i in result["items"] if i["name"] == name)


# ------------------------------------------------------------------------------------------- moving in


def test_moving_a_part_in_creates_it_in_the_folder_then_trashes_the_local_file(server, trash, docs, events):
    f = server.folder("p1", "Chassis")
    saved_part(docs / "Gear.oswprt")
    out = move("Gear.oswprt", f"folder:{f}")
    assert out["ok"] == 1 and out["failed"] == 0
    [made] = server.created()
    assert made["name"] == "Gear" and made["folder_id"] == f and made["project_id"] == "p1"
    assert state_of(out, "Gear.oswprt")["doc_id"] == made["id"]
    assert [e for e in server.contents[made["id"]]["features"] if e["type"] == "extrude"]
    assert events == [("create", "Gear"), ("trash", "Gear.oswprt")]  # (the trash only after the create returned)
    assert not (docs / "Gear.oswprt").exists() and (trash / "Gear.oswprt").exists()
    assert transfer.failed(SERVER) == []


def test_an_open_part_moved_in_stays_open_and_becomes_the_cloud_part(server, trash, docs, net):
    saved_part(docs / "Gear.oswprt")
    call("open_part", path=str(docs / "Gear.oswprt"))
    doc = S.APP.active_doc
    S.edit_feature("Boss-Extrude1", {"depth": 33})  # (not saved: the cloud part has it)
    out = move("Gear.oswprt")
    [made] = server.created()
    assert out["ok"] == 1
    c = D.client_for(doc)
    assert c is not None and c.document_id == made["id"] and S.APP.active_doc is doc
    assert not doc.path and not doc.dirty
    ext = next(x for x in server.contents[made["id"]]["features"] if x["type"] == "extrude")
    assert ext["params"]["depth"] == 33
    assert (trash / "Gear.oswprt").exists()


def test_moving_a_folder_tree_makes_folders_first_and_skips_what_is_not_a_part_or_assembly(server, trash, docs):
    saved_part(docs / "Robot" / "Arm.oswprt")
    saved_part(docs / "Robot" / "Wrist" / "Hand.oswprt")
    assembly_using(docs / "Robot" / "Robot.oswasm", docs / "Robot" / "Arm.oswprt")
    (docs / "Robot" / "notes.txt").write_text("hello")
    out = move("Robot", confirm_assemblies="move")
    posts = [p for m, p, _ in server.requests if m == "POST"]
    first_doc = next(i for i, p in enumerate(posts) if p.endswith("/documents"))
    assert all(p.endswith("/folders") for p in posts[:first_doc]) and len(posts[:first_doc]) == 2
    robot = next(f for f in server.folders.values() if f["name"] == "Robot")
    wrist = next(f for f in server.folders.values() if f["name"] == "Wrist")
    assert robot["parent_id"] is None and wrist["parent_id"] == robot["id"]
    by_name = {d["name"]: d for d in server.created()}
    assert by_name["Arm"]["folder_id"] == robot["id"] and by_name["Hand"]["folder_id"] == wrist["id"]
    assert by_name["Robot"]["folder_id"] == robot["id"] and len(server.created()) == 3  # (the assembly goes too)
    assert out["ok"] == 3 and out["skipped"] == 1
    assert state_of(out, "Robot")["state"] == "ok" and state_of(out, "notes.txt")["state"] == "skipped"
    assert not (docs / "Robot" / "Robot.oswasm").exists() and (docs / "Robot" / "notes.txt").exists()
    assert not (docs / "Robot" / "Arm.oswprt").exists() and not (docs / "Robot" / "Wrist" / "Hand.oswprt").exists()
    assert not (docs / "Robot" / "Wrist").exists()  # (emptied: to the trash; Robot keeps what was skipped)


def test_moving_into_a_viewer_project_or_offline_moves_nothing(server, trash, docs):
    saved_part(docs / "Gear.oswprt")
    with pytest.raises(S.CommandError):
        move("Gear.oswprt", "project:p3")
    server.down = True
    with pytest.raises(S.CommandError):
        move("Gear.oswprt", "project:p1")
    assert (docs / "Gear.oswprt").exists() and server.created() == []


# --------------------------------------------------------------------------------- Review Focus 1


def test_an_answer_lost_after_the_upload_keeps_the_file_lists_the_failure_and_a_retry_makes_no_second_part(
        server, trash, docs, events):
    saved_part(docs / "Gear.oswprt")
    server.lose_answer = True
    out = move("Gear.oswprt")
    assert out["failed"] == 1 and len(server.created()) == 1  # (the server made it; the answer never came)
    assert (docs / "Gear.oswprt").exists() and not (trash / "Gear.oswprt").exists()
    [fail] = transfer.failed(SERVER)
    assert fail["source"].endswith("Gear.oswprt") and fail["error"] and fail["kind"] == "move"
    out = move("Gear.oswprt")
    assert out["ok"] == 1 and len(server.created()) == 1  # (found as the part already moved: not made again)
    assert state_of(out, "Gear.oswprt")["doc_id"] == server.created()[0]["id"]
    assert (trash / "Gear.oswprt").exists() and transfer.failed(SERVER) == []
    assert [e for e in events if e[0] == "create"] == [("create", "Gear")]


class Killed(BaseException):
    """openswx stopping dead (not an error the move could catch)."""


def test_closed_between_the_answer_and_the_trash_a_retry_trashes_without_a_second_part(
        server, trash, docs, monkeypatch):
    saved_part(docs / "Gear.oswprt")

    def die(p):
        raise Killed()
    monkeypatch.setattr(transfer, "trash", die)
    with pytest.raises(Killed):
        transfer.move_in([transfer.local_entry("local", "Gear.oswprt")], "project:p1")
    assert (docs / "Gear.oswprt").exists() and len(server.created()) == 1
    transfer._reset()  # (openswx starts again: only what is on disk is known)
    [fail] = transfer.failed(SERVER)
    assert fail["doc_id"] == server.created()[0]["id"] and "interrupted" in fail["error"]
    monkeypatch.setattr(transfer, "trash", lambda p: shutil.move(str(p), str(trash / Path(p).name)))
    out = move("Gear.oswprt")
    assert out["ok"] == 1 and len(server.created()) == 1
    assert server.count("POST", "/api/projects/p1/documents") == 1
    assert (trash / "Gear.oswprt").exists() and transfer.failed(SERVER) == []


def test_a_file_changed_after_it_reached_the_cloud_is_kept_not_trashed(server, trash, docs, monkeypatch):
    saved_part(docs / "Gear.oswprt")
    monkeypatch.setattr(transfer, "trash", lambda p: (_ for _ in ()).throw(Killed()))
    with pytest.raises(Killed):
        transfer.move_in([transfer.local_entry("local", "Gear.oswprt")], "project:p1")
    transfer._reset()
    saved_part(docs / "Gear.oswprt", depth=20)  # (edited and saved again before the retry)
    monkeypatch.setattr(transfer, "trash", lambda p: pytest.fail("a changed file was trashed"))
    out = move("Gear.oswprt")
    assert out["failed"] == 1 and "changed" in state_of(out, "Gear.oswprt")["reason"]
    assert (docs / "Gear.oswprt").exists() and len(server.created()) == 1


def test_a_retry_after_the_cloud_part_was_deleted_moves_it_again(server, trash, docs, monkeypatch):
    saved_part(docs / "Gear.oswprt")
    monkeypatch.setattr(transfer, "trash", lambda p: (_ for _ in ()).throw(Killed()))
    with pytest.raises(Killed):
        transfer.move_in([transfer.local_entry("local", "Gear.oswprt")], "project:p1")
    transfer._reset()
    first = server.created()[0]["id"]
    del server.docs[first]
    monkeypatch.setattr(transfer, "trash", lambda p: shutil.move(str(p), str(trash / Path(p).name)))
    out = move("Gear.oswprt")
    assert out["ok"] == 1 and state_of(out, "Gear.oswprt")["doc_id"] != first
    assert (trash / "Gear.oswprt").exists()


# ----------------------------------------------------------------------------------- the assembly check


def test_assemblies_using_a_part_are_found_in_the_local_roots(docs, tmp_path):
    gear = saved_part(docs / "Gear.oswprt")
    asm = assembly_using(docs / "Sub" / "Box.oswasm", gear)
    rel = docs / "Sub" / "Rel.oswasm"
    rel.write_text(json.dumps({"components": [{"name": "a", "file": "../Gear.oswprt", "part": {}}]}), "utf-8")
    (docs / "Bad.oswasm").write_text("{not json", encoding="utf-8")
    assembly_using(docs / "Other.oswasm", docs / "Elsewhere.oswprt")
    assert assembly.referenced_files(asm) == [gear.resolve()]
    assert sorted(transfer.assemblies_using([gear])) == sorted([asm.resolve(), rel.resolve()])
    assert transfer.assemblies_using([docs / "Nobody.oswprt"]) == []


def test_a_part_used_by_an_assembly_asks_first_then_copies_or_moves(server, trash, docs):
    gear = saved_part(docs / "Gear.oswprt")
    asm = assembly_using(docs / "Box.oswasm", gear)
    out = move("Gear.oswprt")
    assert out["needs"] == "confirm_assemblies" and out["assemblies"] == [str(asm.resolve())]
    assert server.created() == [] and gear.exists()
    out = move("Gear.oswprt", confirm_assemblies="copy")
    assert out["ok"] == 1 and len(server.created()) == 1 and gear.exists()  # (copied: the assembly keeps working)
    saved_part(docs / "Pin.oswprt")
    assembly_using(docs / "Pins.oswasm", docs / "Pin.oswprt")
    out = move("Pin.oswprt", confirm_assemblies="move")
    assert out["ok"] == 1 and not (docs / "Pin.oswprt").exists() and (trash / "Pin.oswprt").exists()


def test_files_copy_from_local_to_cloud_keeps_the_file(server, trash, docs):
    saved_part(docs / "Gear.oswprt")
    out = call("files_copy", root="local", key="Gear.oswprt", to_root="cloud", to_key="project:p1")
    assert out["ok"] == 1 and len(server.created()) == 1 and (docs / "Gear.oswprt").exists()


# ----------------------------------------------------------------------------------------- copying out


def _cloud_part(server, name, folder=None, body_text=None):
    """A part made on the server (as another computer would), with an imported body as a blob."""
    did = server.doc("p1", name, folder)
    feats = [{"id": "f1", "name": "Imported1", "type": "imported", "params": {}, "suppressed": False}]
    if body_text is not None:
        sha = B.sha_of(body_text.encode())
        server.blobs[sha] = body_text.encode()
        feats[0]["params"]["brep"] = {"$blob": sha, "len": len(body_text)}
    server.contents[did] = {"features": feats}
    return did


def test_copying_a_part_out_writes_an_oswprt_with_its_blobs_restored(server, docs):
    body = "B" * (B.BLOB_MIN + 10)
    did = _cloud_part(server, "Wheel", body_text=body)
    out = call("files_copy", root="cloud", key=f"doc:{did}", to_root="local")
    assert out["ok"] == 1
    data = json.loads((docs / "Wheel.oswprt").read_text(encoding="utf-8"))
    assert data["features"][0]["params"]["brep"] == body and data["name"] == "Wheel"
    assert did in server.docs  # (a copy: the cloud part stays)
    out = call("files_copy", root="cloud", key=f"doc:{did}", to_root="local")
    assert state_of(out, "Wheel")["path"].endswith("Wheel (2).oswprt") and (docs / "Wheel (2).oswprt").exists()
    call("open_part", path=str(docs / "Wheel (2).oswprt"))  # (a file open_part reads)


def test_moving_from_the_cloud_to_local_copies(server, docs):
    did = _cloud_part(server, "Wheel")
    out = call("files_move", root="cloud", key=f"doc:{did}", to_root="local")
    assert out["ok"] == 1 and out["copied"] is True and did in server.docs and (docs / "Wheel.oswprt").exists()


def test_copying_a_cloud_folder_keeps_its_structure(server, docs):
    top = server.folder("p1", "Chassis")
    sub = server.folder("p1", "Wheels", top)
    _cloud_part(server, "Axle", top)
    _cloud_part(server, "Wheel", sub)
    rover = server.doc("p1", "Rover", top, kind="assembly")
    server.contents[rover] = {"format": assembly.FORMAT, "version": 1, "components": [], "mates": [], "features": []}
    out = call("files_copy", root="cloud", key=f"folder:{top}", to_root="local")
    assert (docs / "Chassis" / "Axle.oswprt").exists() and (docs / "Chassis" / "Wheels" / "Wheel.oswprt").exists()
    assert out["ok"] == 3 and state_of(out, "Rover")["state"] == "ok"  # (an assembly: test_files_asm_copy.py)
    assert (docs / "Chassis" / "Rover" / "Rover.oswasm").exists()


def test_copying_out_offline_uses_what_is_kept_on_this_computer(server, docs):
    from openswx_collab_core import Engine

    from openswx.collab import ids, store
    body = "C" * (B.BLOB_MIN + 5)
    did = _cloud_part(server, "Wheel", body_text=body)
    call("files_list", root="cloud", key="project:p1")  # (listed while online: the listing is saved)
    st = store.DocStore(ids.host_of(SERVER), did)  # (opened here once: its store and blobs are kept)
    st.snapshot(Engine("u1.testclient", server.contents[did], 3).save())
    st.write_meta(name="Wheel", project_id="p1")
    kept = B.Blobs(st.blob_folder)
    kept.put(B.sha_of(body.encode()), body.encode())
    kept.close()
    st.close()
    server.down = True
    out = call("files_copy", root="cloud", key=f"doc:{did}", to_root="local")
    assert out["ok"] == 1
    data = json.loads((docs / "Wheel.oswprt").read_text(encoding="utf-8"))
    assert data["features"][0]["params"]["brep"] == body


def test_copying_out_offline_a_part_never_opened_here_fails_readably(server, docs):
    did = _cloud_part(server, "Wheel")
    call("files_list", root="cloud", key="project:p1")  # (listed while online: the listing is saved)
    server.down = True
    out = call("files_copy", root="cloud", key=f"doc:{did}", to_root="local")
    assert out["failed"] == 1 and "not on this computer" in state_of(out, "Wheel")["reason"]
    assert not (docs / "Wheel.oswprt").exists()


# ------------------------------------------------------------------------------------- in the background


def test_a_move_reports_progress_and_runs_as_a_job(server, trash, docs):
    from openswx.system import jobs
    saved_part(docs / "A.oswprt")
    saved_part(docs / "B.oswprt")
    seen = []
    transfer.move_in([transfer.local_entry("local", "A.oswprt"), transfer.local_entry("local", "B.oswprt")],
                     "project:p1", on_progress=lambda f, m: seen.append((f, m)))
    assert seen[-1][0] == 1.0 and len(seen) >= 2 and all(0 <= f <= 1 for f, _ in seen)
    saved_part(docs / "C.oswprt")
    job = call("start_job", name="files_move",
               args={"root": "local", "key": "C.oswprt", "to_root": "cloud", "to_key": "project:p1"})
    done = jobs.wait(job["id"], 30)
    assert done["state"] == "done" and done["result"]["ok"] == 1


def test_the_lock_is_free_while_a_part_uploads(server, trash, docs, monkeypatch):
    saved_part(docs / "Gear.oswprt")
    inside, release = threading.Event(), threading.Event()
    original = server.handler

    def slow(request):
        if request.method == "POST" and request.url.path.endswith("/documents"):
            inside.set()
            assert release.wait(10)
        return original(request)
    mock = httpx.MockTransport(slow)
    monkeypatch.setattr(auth, "shared", lambda u=None, tok=None: contextlib.nullcontext(
        httpx.Client(base_url=u or SERVER, transport=mock)))
    out, err = [], []

    def run():
        try:
            out.append(move("Gear.oswprt"))
        except Exception as exc:  # noqa: BLE001
            err.append(exc)
    t = threading.Thread(target=run)
    t.start()
    assert inside.wait(10)
    free = S.APP.lock.acquire(timeout=2)
    if free:
        S.APP.lock.release()
    release.set()
    t.join(20)
    assert free and not err and out[0]["ok"] == 1


# ------------------------------------------------------------------------- changes while the part uploads


def during_create(server, monkeypatch, action, **move_args):
    """files_move with `action()` run (from this thread, the lock free) while the server makes the document."""
    inside, release = threading.Event(), threading.Event()
    original = server.handler

    def slow(request):
        if request.method == "POST" and request.url.path.endswith("/documents") and not inside.is_set():
            inside.set()
            assert release.wait(20)
        return original(request)
    mock = httpx.MockTransport(slow)
    monkeypatch.setattr(auth, "shared", lambda u=None, tok=None: contextlib.nullcontext(
        httpx.Client(base_url=u or SERVER, transport=mock)))
    out, err = [], []

    def run():
        try:
            out.append(move(**move_args))
        except Exception as exc:  # noqa: BLE001
            err.append(exc)
    t = threading.Thread(target=run)
    t.start()
    assert inside.wait(10)
    try:
        action()
    finally:
        release.set()
        t.join(30)
    assert not err, err
    return out[0]


def test_a_closed_file_opened_edited_and_saved_during_the_upload_is_kept(server, trash, docs, monkeypatch):
    gear = saved_part(docs / "Gear.oswprt")

    def edit():
        call("open_part", path=str(gear))
        S.edit_feature("Boss-Extrude1", {"depth": 77})
        S.save_part()
    out = during_create(server, monkeypatch, edit, key="Gear.oswprt")
    assert out["failed"] == 1 and "changed while it was being moved" in state_of(out, "Gear.oswprt")["reason"]
    assert gear.exists() and not (trash / "Gear.oswprt").exists() and len(server.created()) == 1
    assert "77" in gear.read_text(encoding="utf-8") and S.APP.active_doc.path  # (still the local part, saved)
    [fail] = transfer.failed(SERVER)
    assert "changed while" in fail["error"]


def test_a_closed_file_rewritten_during_the_upload_is_kept(server, trash, docs, monkeypatch):
    gear = saved_part(docs / "Gear.oswprt")
    out = during_create(server, monkeypatch, lambda: saved_part(gear, depth=21), key="Gear.oswprt")
    assert out["failed"] == 1 and gear.exists() and not (trash / "Gear.oswprt").exists()


def test_an_open_part_closed_with_save_during_the_upload_is_kept(server, trash, docs, monkeypatch, net):
    gear = saved_part(docs / "Gear.oswprt")
    call("open_part", path=str(gear))

    def close_with_save():
        S.edit_feature("Boss-Extrude1", {"depth": 55})
        S.save_part()
        S.close_document(S.APP.active)
    out = during_create(server, monkeypatch, close_with_save, key="Gear.oswprt")
    assert out["failed"] == 1 and gear.exists() and "55" in gear.read_text(encoding="utf-8")
    assert not (trash / "Gear.oswprt").exists() and len(server.created()) == 1


def test_an_open_part_closed_without_saving_during_the_upload_still_moves(server, trash, docs, monkeypatch, net):
    gear = saved_part(docs / "Gear.oswprt")
    call("open_part", path=str(gear))
    S.edit_feature("Boss-Extrude1", {"depth": 66})  # (unsaved: the cloud part has it, the file does not)
    out = during_create(server, monkeypatch, lambda: S.close_document(S.APP.active), key="Gear.oswprt")
    assert out["ok"] == 1 and (trash / "Gear.oswprt").exists()
    [made] = server.created()
    ext = next(x for x in server.contents[made["id"]]["features"] if x["type"] == "extrude")
    assert ext["params"]["depth"] == 66


# ---------------------------------------------------------------------- a retry into another folder


def test_a_retry_into_another_folder_puts_the_part_there_not_twice(server, trash, docs):
    a = server.folder("p1", "A")
    b = server.folder("p1", "B")
    saved_part(docs / "Gear.oswprt")
    server.lose_answer = True
    assert move("Gear.oswprt", f"folder:{a}")["failed"] == 1
    out = move("Gear.oswprt", f"folder:{b}")
    [made] = server.created()
    assert out["ok"] == 1 and made["folder_id"] == b and state_of(out, "Gear.oswprt")["doc_id"] == made["id"]
    assert (trash / "Gear.oswprt").exists() and transfer.failed(SERVER) == []


def test_a_retry_into_another_project_says_where_the_part_is(server, trash, docs):
    saved_part(docs / "Gear.oswprt")
    server.lose_answer = True
    assert move("Gear.oswprt", "project:p1")["failed"] == 1
    out = move("Gear.oswprt", "project:p2")
    assert out["failed"] == 1 and "another project" in state_of(out, "Gear.oswprt")["reason"]
    assert (docs / "Gear.oswprt").exists() and len(server.created()) == 1


# ---------------------------------------------------------------------- an assembly check cut short


def test_an_assembly_check_cut_short_asks_first(server, trash, docs, monkeypatch):
    gear = saved_part(docs / "Gear.oswprt")
    for i in range(5):
        (docs / f"Other{i}.oswasm").write_text(json.dumps({"components": []}), encoding="utf-8")
    monkeypatch.setattr(transfer, "MAX_ASSEMBLIES", 2)
    users, complete = transfer.assembly_check([gear])
    assert users == [] and complete is False
    out = move("Gear.oswprt")
    assert out["needs"] == "confirm_assemblies" and out["complete"] is False and "too many" in out["message"]
    assert server.created() == [] and gear.exists()
    monkeypatch.setattr(transfer, "MAX_ASSEMBLIES", 5000)
    monkeypatch.setattr(transfer, "MAX_SCAN", 3)
    assert transfer.assembly_check([gear])[1] is False
    monkeypatch.setattr(transfer, "MAX_SCAN", 200_000)
    monkeypatch.setattr(transfer, "MAX_ASSEMBLY_BYTES", 5)
    assert transfer.assembly_check([gear])[1] is False  # (an assembly too large to read: not looked at)
    time.sleep(transfer.WRITTEN_SLACK + 0.3)
    out = move("Gear.oswprt", confirm_assemblies="move")
    assert out["ok"] == 1, out


# ------------------------------------------------------------------------------- a part of a newer format


NEWER_REFUSAL = "made with a newer openswx"


def newer_part(path: Path) -> Path:
    """A saved part rewritten as a newer openswx would save it (a higher version, a field this one does not know)."""
    from openswx.exchange import migrate
    saved_part(path)
    d = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps({**d, "version": migrate.CURRENT["openswx-part"] + 1, "from_the_future": {"k": 1}}),
                    encoding="utf-8")
    return path


def test_an_open_part_of_a_newer_format_is_not_moved_into_the_cloud(server, trash, docs, net):
    p = newer_part(docs / "Gear.oswprt")
    before = p.read_bytes()
    call("open_part", path=str(p))
    doc = S.APP.active_doc
    assert getattr(doc, "newer_format", None)
    out = move("Gear.oswprt")
    assert out["ok"] == 0 and out["failed"] == 1
    assert NEWER_REFUSAL in state_of(out, "Gear.oswprt")["reason"].lower()
    assert server.created() == [] and p.read_bytes() == before and not (trash / "Gear.oswprt").exists()
    assert D.client_for(doc) is None and doc.path  # (still the local file, view only)


def test_an_open_part_of_a_newer_format_is_not_copied_into_the_cloud(server, trash, docs, net):
    p = newer_part(docs / "Gear.oswprt")
    call("open_part", path=str(p))
    out = call("files_copy", root="local", key="Gear.oswprt", to_root="cloud", to_key="project:p1")
    assert out["failed"] == 1 and NEWER_REFUSAL in state_of(out, "Gear.oswprt")["reason"].lower()
    assert server.created() == []


def test_collab_enable_refuses_a_part_of_a_newer_format(server, trash, docs, net):
    p = newer_part(docs / "Gear.oswprt")
    call("open_part", path=str(p))
    with pytest.raises(S.CommandError) as exc:
        call("collab_enable", project="p1")
    assert NEWER_REFUSAL in str(exc.value).lower()
    assert server.created() == [] and D.client_for(S.APP.active_doc) is None


def test_copying_out_an_open_cloud_part_of_a_newer_format_writes_the_server_s_content(server, docs, monkeypatch):
    """Not this version's reading of it (defaults filled in, values coerced, labelled with the newer version)."""
    did = _cloud_part(server, "Wheel")
    original = {"format": "openswx-part", "version": 99, "features": [], "from_the_future": {"k": 1}}

    class Doc:
        newer_format = 99

        def to_dict(self):
            return {"format": "openswx-part", "version": 99, "features": [], "rewritten": True}

    class Client:
        closed = False
        doc = Doc()
        server = SERVER
        meta = {"name": "Wheel"}
        host = "elsewhere.test"  # (the sync state of the listing does not ask it)

        def close(self):
            pass

        def _shown_here(self):
            return True

        def original_content(self):
            return dict(original)
    monkeypatch.setitem(D.CLIENTS, did, Client())
    out = call("files_copy", root="cloud", key=f"doc:{did}", to_root="local")
    assert out["ok"] == 1
    data = json.loads((docs / "Wheel.oswprt").read_text(encoding="utf-8"))
    assert data["from_the_future"] == {"k": 1} and "rewritten" not in data and data["version"] == 99


def test_the_lock_is_free_while_the_assembly_check_reads_the_disk(server, trash, docs, monkeypatch):
    """The check walks the Local roots and reads every assembly there: other commands run meanwhile."""
    saved_part(docs / "Gear.oswprt")
    inside, release = threading.Event(), threading.Event()
    original = transfer.assembly_check

    def slow(paths):
        inside.set()
        assert release.wait(10)
        return original(paths)
    monkeypatch.setattr(transfer, "assembly_check", slow)
    out, err = [], []

    def run():
        try:
            out.append(move("Gear.oswprt"))
        except Exception as exc:  # noqa: BLE001
            err.append(exc)
    t = threading.Thread(target=run)
    t.start()
    assert inside.wait(10), "the move never reached the assembly check"
    free = S.APP.lock.acquire(timeout=2)
    if free:
        S.APP.lock.release()
    release.set()
    t.join(20)
    assert free, "files_move held the command lock during the assembly check"
    assert not err and out[0]["ok"] == 1


# ------------------------------------------------------------------- assemblies that start using a part mid-move


def test_saving_an_assembly_records_it():
    from openswx.core import assembly as asm

    def check(tmp):
        a = asm.AssemblyDocument("E")
        a.save_copy(str(tmp / "E.oswasm"))
        assert asm.SAVED[-1][1] == (tmp / "E.oswasm").resolve()
        a.save(str(tmp / "F.oswasm"))
        assert asm.SAVED[-1][1] == (tmp / "F.oswasm").resolve()
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        check(Path(d))


def test_an_assembly_saved_during_the_assembly_check_keeps_its_part(server, trash, docs, monkeypatch):
    """The check reads the disk with the lock free: an assembly the app saves meanwhile is looked at again, with
    the lock held, before the part's file goes to the trash."""
    from openswx.core import assembly as asm
    gear = saved_part(docs / "Gear.oswprt")
    original = transfer.assembly_check

    def check_then_save(paths):
        found = original(paths)
        box = assembly_using(docs / "Box.oswasm", gear)  # (as the app writes one, during the check)
        asm._note_saved(box)
        return found
    monkeypatch.setattr(transfer, "assembly_check", check_then_save)
    out = move("Gear.oswprt")
    item = state_of(out, "Gear.oswprt")
    assert item["state"] == "failed" and "Box.oswasm" in item["reason"]
    assert gear.exists() and len(server.created()) == 1  # (in the Cloud, and the local file kept)


def test_an_assembly_saved_before_the_check_or_accepted_does_not_keep_the_part(server, trash, docs):
    from openswx.core import assembly as asm
    gear = saved_part(docs / "Gear.oswprt")
    box = assembly_using(docs / "Box.oswasm", gear)
    asm._note_saved(box)  # (saved before the move: the check finds it and the person chose to move anyway)
    out = move("Gear.oswprt", confirm_assemblies="move")
    assert out["ok"] == 1 and not gear.exists()


def test_an_assembly_saved_by_another_process_during_the_upload_keeps_its_part(server, trash, docs, monkeypatch):
    """Written straight to the disk (not through openswx, so not in assembly.SAVED) while the part is sent."""
    gear = saved_part(docs / "Gear.oswprt")
    out = during_create(server, monkeypatch, lambda: assembly_using(docs / "Other.oswasm", gear),
                        key="Gear.oswprt")
    item = state_of(out, "Gear.oswprt")
    assert item["state"] == "failed" and "Other.oswasm" in item["reason"]
    assert gear.exists() and not (trash / "Gear.oswprt").exists() and len(server.created()) == 1


def test_written_since_lists_only_new_assemblies_this_process_did_not_save(server, docs):
    from openswx.core import assembly as asm
    gear = saved_part(docs / "Gear.oswprt")
    before = assembly_using(docs / "Before.oswasm", gear)
    asm._note_saved(before)  # (saved by this process before the move began: another process may rewrite it)
    time.sleep(0.05)
    since = time.time()
    asm.SAVED.append((time.time(), (docs / "Mine.oswasm").resolve()))
    new = assembly_using(docs / "New.oswasm", gear)
    mine = assembly_using(docs / "Mine.oswasm", gear)
    paths, complete = transfer.written_since(since)
    assert complete and paths == sorted([new.resolve(), before.resolve()])
    unknown = []
    assert transfer.used_since(gear, since, accepted=[mine, before], written=[new.resolve()],
                               unknown=unknown) == new.resolve() and unknown == []
    assert transfer.used_since(gear, since, accepted=[mine, new], written=[new.resolve()]) is None


def test_an_assembly_this_process_saved_before_and_another_rewrote_during_the_move_keeps_its_part(
        server, trash, docs, monkeypatch):
    from openswx.core import assembly as asm
    gear = saved_part(docs / "Gear.oswprt")
    other = saved_part(docs / "Other.oswprt")
    box = assembly_using(docs / "Box.oswasm", other)
    asm._note_saved(box)  # (saved here before the move)
    out = during_create(server, monkeypatch, lambda: assembly_using(box, gear), key="Gear.oswprt",
                        confirm_assemblies="move")
    item = state_of(out, "Gear.oswprt")
    assert item["state"] == "failed" and "Box.oswasm" in item["reason"] and gear.exists()


def unreadable(monkeypatch, locked: list) -> None:
    """The folders in `locked` (a list that may grow) cannot be listed: the walk reports each and skips it."""
    real = os.walk

    def walk(top, *a, onerror=None, **k):
        for dirpath, dirnames, filenames in real(top, *a, onerror=onerror, **k):
            shut = {os.path.normcase(str(Path(p).resolve())) for p in locked}
            for d in list(dirnames):
                p = os.path.join(dirpath, d)
                if onerror is not None and os.path.normcase(str(Path(p).resolve())) in shut:
                    dirnames.remove(d)
                    onerror(PermissionError(13, "Access is denied", p))
            yield dirpath, dirnames, filenames
    monkeypatch.setattr(os, "walk", walk)


def test_a_folder_that_cannot_be_read_is_named_and_a_confirmed_move_goes(server, trash, docs, monkeypatch):
    gear = saved_part(docs / "Gear.oswprt")
    (docs / "Locked").mkdir()
    unreadable(monkeypatch, [docs / "Locked"])
    out = move("Gear.oswprt")
    assert out["needs"] == "confirm_assemblies" and out["complete"] is False
    assert "Locked" in out["message"] and "too many" not in out["message"]
    time.sleep(transfer.WRITTEN_SLACK + 0.3)
    out = move("Gear.oswprt", confirm_assemblies="move")  # (the same folder is still unreadable: chosen anyway)
    assert out["ok"] == 1, out
    assert not gear.exists()


def test_a_confirmed_move_past_the_assembly_bound_goes(server, trash, docs, monkeypatch):
    gear = saved_part(docs / "Gear.oswprt")
    for i in range(5):
        (docs / f"Other{i}.oswasm").write_text(json.dumps({"components": []}), encoding="utf-8")
    monkeypatch.setattr(transfer, "MAX_ASSEMBLIES", 2)
    out = move("Gear.oswprt")
    assert out["needs"] == "confirm_assemblies" and "too many assemblies" in out["message"]
    out = move("Gear.oswprt", confirm_assemblies="move")
    assert out["ok"] == 1, out
    assert not gear.exists()


def test_a_folder_that_becomes_unreadable_during_a_confirmed_move_keeps_the_part(server, trash, docs, monkeypatch):
    gear = saved_part(docs / "Gear.oswprt")
    (docs / "Locked").mkdir()
    (docs / "Later").mkdir()
    locked = [docs / "Locked"]
    unreadable(monkeypatch, locked)
    out = during_create(server, monkeypatch, lambda: locked.append(docs / "Later"), key="Gear.oswprt",
                        confirm_assemblies="move")
    item = state_of(out, "Gear.oswprt")
    assert item["state"] == "failed" and "Later" in item["reason"] and gear.exists()
    assert "Locked" not in item["reason"]  # (the one chosen anyway is not the reason)


def test_a_recent_unreadable_assembly_keeps_the_part_of_a_confirmed_incomplete_move(server, trash, docs, monkeypatch):
    gear = saved_part(docs / "Gear.oswprt")
    (docs / "Locked").mkdir()
    unreadable(monkeypatch, [docs / "Locked"])
    monkeypatch.setattr(transfer, "RETRY_AFTER", 0.0)
    out = during_create(server, monkeypatch, lambda: (docs / "Half.oswasm").write_text('{"compon', encoding="utf-8"),
                        key="Gear.oswprt", confirm_assemblies="move")
    item = state_of(out, "Gear.oswprt")
    assert item["state"] == "failed" and gear.exists()
    assert "Half.oswasm" in item["reason"] and "could not be read" in item["reason"], item["reason"]


def test_hostile_newer_assembly_files_written_during_the_upload_keep_the_part_and_raise_nothing(
        server, trash, docs, tmp_path, monkeypatch):
    gear = saved_part(docs / "Gear.oswprt")
    other = docs / "Other"
    outside = tmp_path / "outside" / "Out.oswasm"
    outside.parent.mkdir()
    outside.write_text("{}", encoding="utf-8")

    def write():
        other.mkdir()
        (other / "Bad.oswasm").write_text("{not json", encoding="utf-8")
        (other / "Empty.oswasm").write_bytes(b"")
        (other / "Not.oswasm").write_text("[1, 2]", encoding="utf-8")
        (other / "Away.oswasm").write_text(json.dumps({"components": [{"file": "../../x"}]}), encoding="utf-8")
        try:
            (other / "Link.oswasm").symlink_to(outside)
        except OSError:
            pass  # (no links on this system: the rest still runs)
    monkeypatch.setattr(transfer, "RETRY_AFTER", 0.0)
    out = during_create(server, monkeypatch, write, key="Gear.oswprt", confirm_assemblies="move")
    item = state_of(out, "Gear.oswprt")
    assert item["state"] == "failed" and "could not be read" in item["reason"] and gear.exists()


def test_hostile_newer_assembly_files_that_are_all_readable_do_not_keep_the_part(server, trash, docs, tmp_path):
    gear = saved_part(docs / "Gear.oswprt")
    other = docs / "Other"
    other.mkdir()
    (other / "Not.oswasm").write_text(json.dumps({"components": [5, None, {"file": 7}, {"file": ""}]}),
                                      encoding="utf-8")
    (other / "Away.oswasm").write_text(json.dumps({"components": [{"file": "../../x"}]}), encoding="utf-8")
    out = move("Gear.oswprt")
    assert out.get("ok") == 1, out
    assert not gear.exists()


def test_a_new_oversize_assembly_keeps_the_part(server, trash, docs, monkeypatch):
    gear = saved_part(docs / "Gear.oswprt")
    monkeypatch.setattr(transfer, "MAX_ASSEMBLY_BYTES", 2000)
    out = during_create(server, monkeypatch, lambda: (docs / "Big.oswasm").write_bytes(b" " * 3000),
                        key="Gear.oswprt", confirm_assemblies="move")
    item = state_of(out, "Gear.oswprt")
    assert item["state"] == "failed" and gear.exists()
    assert "Big.oswasm" in item["reason"] and "too big to check" in item["reason"]


def test_a_new_assembly_past_the_scan_bound_keeps_the_part(server, trash, docs, monkeypatch):
    gear = saved_part(docs / "Gear.oswprt")
    monkeypatch.setattr(transfer, "MAX_SCAN", 20)

    def write():
        for i in range(30):
            assembly_using(docs / "many" / f"A{i}.oswasm", docs / "Elsewhere.oswprt")
    out = during_create(server, monkeypatch, write, key="Gear.oswprt", confirm_assemblies="move")
    item = state_of(out, "Gear.oswprt")
    assert item["state"] == "failed" and gear.exists()
    assert "cut short" in item["reason"] and "too many files and folders" in item["reason"]


def test_a_new_half_written_assembly_keeps_the_part(server, trash, docs, monkeypatch):
    gear = saved_part(docs / "Gear.oswprt")
    monkeypatch.setattr(transfer, "RETRY_AFTER", 0.0)
    whole = json.dumps({"components": [{"file": str(gear)}]})
    out = during_create(server, monkeypatch, lambda: (docs / "Half.oswasm").write_text(whole[:20], encoding="utf-8"),
                        key="Gear.oswprt", confirm_assemblies="move")
    item = state_of(out, "Gear.oswprt")
    assert item["state"] == "failed" and gear.exists()
    assert "Half.oswasm" in item["reason"] and "could not be read" in item["reason"]


def test_a_half_written_assembly_finished_within_the_retry_is_read(server, docs, monkeypatch):
    gear = saved_part(docs / "Gear.oswprt")
    half = docs / "Half.oswasm"
    whole = json.dumps({"components": [{"file": str(gear)}]})
    half.write_text(whole[:20], encoding="utf-8")
    monkeypatch.setattr(transfer.time, "sleep", lambda s: half.write_text(whole, encoding="utf-8"))
    paths, complete = transfer.written_since(time.time() - 60)
    assert complete and paths == [half.resolve()]


def test_written_since_stops_at_the_scan_bound(server, docs, monkeypatch):
    gear = saved_part(docs / "Gear.oswprt")
    for f in range(50):
        assembly_using(docs / "many" / f"A{f}.oswasm", gear)
    since = time.time() - 60
    paths, complete = transfer.written_since(since)
    assert len(paths) == 50 and complete
    monkeypatch.setattr(transfer, "MAX_SCAN", 10)
    assert transfer.written_since(since) == ([], False)  # (the folder's 50 entries are past the bound: none read)


def test_written_since_sees_a_file_whose_mtime_is_old_but_that_was_just_copied_in(server, docs):
    gear = saved_part(docs / "Gear.oswprt")
    f = assembly_using(docs / "Copied.oswasm", gear)
    os.utime(f, (time.time() - 3600, time.time() - 3600))  # (a copy that kept its mtime: ctime is now)
    assert transfer.written_since(time.time() - 60) == ([f.resolve()], True)


def test_the_walk_does_not_follow_a_link_to_a_folder(server, docs, tmp_path):
    gear = saved_part(docs / "Gear.oswprt")
    elsewhere = tmp_path / "elsewhere"
    assembly_using(elsewhere / "Box.oswasm", gear)
    try:
        (docs / "Link").symlink_to(elsewhere, target_is_directory=True)
    except OSError:
        pytest.skip("this system does not let the tests make links")
    assert transfer.written_since(time.time() - 60) == ([], True)


class _Reparse:
    """What os.lstat gives for a folder that is a reparse point: OneDrive's Files On-Demand (a cloud tag) or a mount
    point (a junction)."""

    def __init__(self, real, tag):
        self.st_mode, self.st_file_attributes, self.st_reparse_tag = real.st_mode, 0x400, tag

    def __getattr__(self, name):
        raise AttributeError(name)


@pytest.mark.parametrize("tag,walked", [(0x9000601A, True),  # (IO_REPARSE_TAG_CLOUD_6: a OneDrive folder)
                                        (0xA0000003, False),  # (IO_REPARSE_TAG_MOUNT_POINT: a junction)
                                        (0xA000000C, False)])  # (IO_REPARSE_TAG_SYMLINK: a name surrogate)
def test_a_cloud_synced_folder_is_walked_and_a_junction_is_not(server, docs, monkeypatch, tag, walked):
    gear = saved_part(docs / "Gear.oswprt")
    box = assembly_using(docs / "OneDrive" / "Box.oswasm", gear)
    real_lstat, folder = os.lstat, os.path.normcase(str(docs / "OneDrive"))

    def lstat(p, *a, **k):
        st = real_lstat(p, *a, **k)
        return _Reparse(st, tag) if os.path.normcase(os.fspath(p)) == folder else st
    monkeypatch.setattr(os, "lstat", lstat)
    monkeypatch.delattr(os.path, "isjunction", raising=False)  # (Python 3.11)
    assert transfer.written_since(time.time() - 60) == (([box.resolve()] if walked else []), True)


def test_a_file_named_like_an_assembly_that_is_no_regular_file_is_never_read(server, docs, monkeypatch):
    import stat as st_
    gear = saved_part(docs / "Gear.oswprt")
    box = assembly_using(docs / "Box.oswasm", gear)
    pipe = docs / "Pipe.oswasm"
    if hasattr(os, "mkfifo"):
        os.mkfifo(pipe)  # (reading it would wait for a writer for ever)
    else:  # (Windows: a file that says it is a FIFO)
        pipe.write_bytes(b"")
        real = Path.stat

        def fake_stat(self, *a, **k):
            got = real(self, *a, **k)
            if self.name != "Pipe.oswasm":
                return got
            return os.stat_result((st_.S_IFIFO | 0o644,) + tuple(got)[1:])
        monkeypatch.setattr(Path, "stat", fake_stat)
    read = []
    real_read = transfer.Path.read_text

    def recording(self, *a, **k):
        read.append(self.name)
        return real_read(self, *a, **k)
    monkeypatch.setattr(transfer.Path, "read_text", recording)
    assert transfer.written_since(time.time() - 60) == ([box.resolve()], True)
    assert "Pipe.oswasm" not in read


def test_an_open_assembly_outside_the_local_roots_keeps_its_part(server, trash, docs, tmp_path):
    gear = saved_part(docs / "Gear.oswprt")
    elsewhere = assembly_using(tmp_path / "elsewhere" / "Box.oswasm", gear)  # (the check does not look there)
    call("open_part", path=str(elsewhere))
    for name in [n for n, d in S.APP.documents.items() if getattr(d, "kind", "part") != "assembly"]:
        S.close_document(name)  # (only the assembly stays open: an open part is refused for its own reason)
    out = move("Gear.oswprt")
    item = state_of(out, "Gear.oswprt")
    assert item["state"] == "failed" and "Box" in item["reason"] and gear.exists()


# ------------------------------------------------------------------------- an agent's move and the workspace


def test_an_agent_s_folder_move_leaves_out_a_link_to_a_file_outside_the_workspace(server, trash, docs,
                                                                                   monkeypatch):
    ws = docs / "ws"
    saved_part(ws / "Robot" / "Arm.oswprt")
    secret = saved_part(docs / "out" / "Secret.oswprt")
    try:
        (ws / "Robot" / "Secret.oswprt").symlink_to(secret)
    except OSError:
        pytest.skip("this system does not let the tests make links")
    monkeypatch.setenv("OPENSWX_WORKSPACE", str(ws))
    out = allowed("files_move", root="local", key="ws/Robot", to_root="cloud", to_key="project:p1")
    assert state_of(out, "Arm.oswprt")["state"] == "ok"
    item = state_of(out, "Secret.oswprt")
    assert item["state"] == "skipped" and "agent workspace" in item["reason"]
    assert {d["name"] for d in server.created()} == {"Arm"} and secret.exists()
    # the user's own move is not limited by the agent workspace
    saved_part(ws / "Two" / "Arm2.oswprt")
    (ws / "Two" / "Secret.oswprt").symlink_to(secret)
    out = S.call("files_move", {"root": "local", "key": "ws/Two", "to_root": "cloud", "to_key": "project:p1",
                                "confirm_assemblies": "move"}, "ui")
    assert state_of(out, "Secret.oswprt")["state"] == "ok"


# ------------------------------------------------------------------------------------- deferred minors (Task 4)


def _rec(i, **kw):
    return {"id": f"{i:032x}", "kind": "move", "source": f"/x/{i}.oswprt", "user": "u1", "state": "done", **kw}


def test_a_damaged_transfers_file_is_set_aside_not_written_over(server):
    p = transfer._records_file(SERVER)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text('{"transfers": [{"id": "a", "state": "started"', encoding="utf-8")  # (cut short)
    transfer._put(SERVER, _rec(1))
    [aside] = list(p.parent.glob("transfers.json.corrupt-*"))
    assert aside.read_text(encoding="utf-8").startswith('{"transfers": [{"id": "a"')
    assert [r["id"] for r in transfer.records(SERVER)] == [_rec(1)["id"]]


def test_a_transfers_file_that_cannot_be_read_now_is_not_written_over(server, monkeypatch):
    transfer._put(SERVER, _rec(1))
    p = transfer._records_file(SERVER)
    before = p.read_bytes()
    real = Path.read_bytes

    def busy(self):
        if self == p:
            raise PermissionError("in use")
        return real(self)
    monkeypatch.setattr(Path, "read_bytes", busy)
    with pytest.raises(PermissionError):
        transfer._put(SERVER, _rec(2))
    monkeypatch.setattr(Path, "read_bytes", real)
    assert p.read_bytes() == before


def test_the_records_wait_for_another_process_s_lock_and_take_over_a_stale_one(server, monkeypatch):
    import os
    transfer._put(SERVER, _rec(1))
    p = transfer._records_file(SERVER)
    lock = p.with_name(p.name + ".lock")
    lock.write_text("12345")  # (another openswx writing now)
    monkeypatch.setattr(transfer, "LOCK_WAIT", 0.2)
    with pytest.raises(OSError, match="in use by another openswx"):
        transfer._put(SERVER, _rec(2))
    assert len(transfer.records(SERVER)) == 1
    old = time.time() - transfer.LOCK_STALE - 5  # (left by a process that died)
    os.utime(lock, (old, old))
    transfer._put(SERVER, _rec(2))
    assert len(transfer.records(SERVER)) == 2 and not lock.exists()


def test_a_lock_being_deleted_is_busy_and_one_that_cannot_be_removed_is_not_a_failure(server, monkeypatch):
    """Windows: making the lock file can fail with PermissionError while one just removed is still being deleted
    (or an antivirus has it open): the write waits, as for a held lock. Removing the lock after the write can fail
    the same way: the records were written, so the write does not fail."""
    import os
    transfer._put(SERVER, _rec(1))
    p = transfer._records_file(SERVER)
    lock = p.with_name(p.name + ".lock")
    monkeypatch.setattr(transfer, "_LOCK_BUSY", (FileExistsError, PermissionError))
    real_open, refused = os.open, []

    def deleting(path, *a, **k):
        if Path(path) == lock and len(refused) < 3:
            refused.append(path)
            raise PermissionError(13, "delete pending")
        return real_open(path, *a, **k)
    monkeypatch.setattr(transfer.os, "open", deleting)
    real_unlink = Path.unlink

    def held(self, *a, **k):
        if self == lock:
            raise PermissionError(13, "in use")
        return real_unlink(self, *a, **k)
    monkeypatch.setattr(Path, "unlink", held)
    transfer._put(SERVER, _rec(2))
    monkeypatch.setattr(Path, "unlink", real_unlink)
    monkeypatch.setattr(transfer.os, "open", real_open)
    assert len(refused) == 3 and len(transfer.records(SERVER)) == 2


def test_a_lock_file_that_cannot_be_made_at_all_ends_in_an_error_at_the_deadline(server, monkeypatch):
    """Windows: PermissionError with no lock file there (a folder that does not let files be made) is waited out
    to LOCK_WAIT, sleeping between tries, then raised; it never spins on with the records' lock held."""
    import os
    transfer._put(SERVER, _rec(1))
    p = transfer._records_file(SERVER)
    lock = p.with_name(p.name + ".lock")
    monkeypatch.setattr(transfer, "_LOCK_BUSY", (FileExistsError, PermissionError))
    monkeypatch.setattr(transfer, "LOCK_WAIT", 0.3)
    real_open, tries = os.open, []

    def refused(path, *a, **k):
        if Path(path) == lock:
            tries.append(path)
            raise PermissionError(13, "access denied")
        return real_open(path, *a, **k)
    monkeypatch.setattr(transfer.os, "open", refused)
    t0 = time.monotonic()
    with pytest.raises(OSError, match="could not be made"):
        transfer._put(SERVER, _rec(2))
    assert time.monotonic() - t0 < 3 and len(tries) < 100
    monkeypatch.setattr(transfer.os, "open", real_open)
    assert len(transfer.records(SERVER)) == 1


def test_a_lock_taken_over_meanwhile_is_neither_taken_again_nor_removed_by_its_old_holder(server, monkeypatch):
    """Two processes that both saw a stale lock: the second's rename finds the first's fresh lock (made meanwhile)
    and puts it back; and a holder whose lock was taken over leaves the new holder's lock in place."""
    import os
    transfer._put(SERVER, _rec(1))
    p = transfer._records_file(SERVER)
    lock = p.with_name(p.name + ".lock")
    lock.write_bytes(b"1 fresh")  # (the first taker's, just made)
    real_time = time.time
    looks = iter([real_time() + transfer.LOCK_STALE + 5])  # (the second taker looked before the first made it)
    monkeypatch.setattr(transfer.time, "time", lambda: next(looks, None) or real_time())
    assert transfer._take_stale(lock) is False
    monkeypatch.setattr(transfer.time, "time", real_time)
    assert lock.read_bytes() == b"1 fresh" and not list(p.parent.glob("*.stale-*"))
    lock.unlink()
    with transfer._file_lock(p):
        lock.write_bytes(b"2 other")  # (taken over as stale meanwhile)
    assert lock.read_bytes() == b"2 other"
    old = real_time() - transfer.LOCK_STALE - 5
    os.utime(lock, (old, old))
    assert transfer._take_stale(lock) is True and not lock.exists() and not list(p.parent.glob("*.stale-*"))


def test_folder_records_are_not_pushed_out_by_finished_moves(server, monkeypatch):
    monkeypatch.setattr(transfer, "KEEP_DONE", 2)
    monkeypatch.setattr(transfer, "KEEP_FOLDERS", 3)
    folder = _rec(100, kind="folder", folder_id="f1", target="project:p1")
    transfer._put(SERVER, folder)
    for i in range(5):
        transfer._put(SERVER, _rec(i))
    ids = [r["id"] for r in transfer.records(SERVER)]
    assert folder["id"] in ids and len(ids) == 3  # (the folder record and the 2 newest moves)
    for i in range(3):
        transfer._put(SERVER, _rec(200 + i, kind="folder", folder_id=f"f{i}", target="project:p1"))
    ids = [r["id"] for r in transfer.records(SERVER)]
    assert folder["id"] not in ids and len(ids) == 5  # (the oldest folder record went beyond 3)


def test_a_retry_starts_its_record_afresh(server, trash, docs, monkeypatch):
    saved_part(docs / "Gear.oswprt")
    server.lose_answer = True
    assert move("Gear.oswprt")["failed"] == 1
    [first] = transfer.failed(SERVER)
    assert first.get("features_sha") and first.get("failed_at")
    for did in [d["id"] for d in server.created()]:
        del server.docs[did]  # (nothing of the first attempt is found: the move starts again on its record)
    monkeypatch.setattr(transfer, "_file_content", lambda p, said: (_ for _ in ()).throw(DocumentError("unreadable")))
    assert move("Gear.oswprt")["failed"] == 1
    [again] = transfer.failed(SERVER)
    assert again["id"] == first["id"] and "features_sha" not in again and again["failed_at"] > first["failed_at"]


def test_copying_out_never_writes_over_a_file_that_took_the_name_meanwhile(server, docs, monkeypatch):
    import os
    did = _cloud_part(server, "Wheel")
    (docs / "Wheel.oswprt.tmp").write_text("someone else's")  # (left by an older openswx, or another copy)
    real, there = os.fsync, set(docs.iterdir())

    def meanwhile(fd):  # (the part's temporary file is written: the name is taken now)
        real(fd)
        if any(p.name.endswith(".tmp") for p in set(docs.iterdir()) - there) and not (docs / "Wheel.oswprt").exists():
            (docs / "Wheel.oswprt").write_text("theirs")
    monkeypatch.setattr(os, "fsync", meanwhile)
    out = call("files_copy", root="cloud", key=f"doc:{did}", to_root="local")
    assert out["ok"] == 1 and state_of(out, "Wheel")["path"].endswith("Wheel (2).oswprt")
    assert (docs / "Wheel.oswprt").read_text() == "theirs"
    assert (docs / "Wheel.oswprt.tmp").read_text() == "someone else's"
    assert not list(docs.glob(".*.tmp"))


def test_a_cancel_stops_between_files_and_keeps_what_was_done(server, trash, docs):
    from openswx.system.jobs import Cancelled
    saved_part(docs / "A.oswprt")
    saved_part(docs / "B.oswprt")
    calls = []

    def progress(f, m):
        calls.append(m)
        if len(calls) == 2:
            raise Cancelled("cancelled")
    got = transfer.move_in([transfer.local_entry("local", "A.oswprt"), transfer.local_entry("local", "B.oswprt")],
                           "project:p1", on_progress=progress).to_dict()
    assert got["cancelled"] is True and got["ok"] == 1 and got["skipped"] == 1
    assert state_of(got, "B.oswprt")["reason"] == transfer.CANCELLED
    assert not (docs / "A.oswprt").exists() and (docs / "B.oswprt").exists()


def test_a_cancelled_move_keeps_empty_folders_it_did_not_get_to_or_that_were_empty(server, trash, docs):
    from openswx.system.jobs import Cancelled
    saved_part(docs / "Box" / "Full" / "A.oswprt")
    (docs / "Box" / "Empty").mkdir()
    (docs / "Later").mkdir()

    def cancel_at(word):
        def progress(f, m):
            if word in m:
                raise Cancelled("cancelled")
        return progress
    entries = [transfer.local_entry("local", "Box"), transfer.local_entry("local", "Later")]
    got = transfer.move_in(entries, "project:p1", on_progress=cancel_at("Later")).to_dict()
    assert got["cancelled"] is True
    assert (docs / "Later").is_dir()  # (never made in the Cloud: it stays)
    assert (docs / "Box" / "Empty").is_dir()  # (made, but empty to begin with: a cancel leaves it)
    assert (docs / "Box" / "Full" / "A.oswprt").exists()
    got = transfer.move_in(entries, "project:p1").to_dict()  # (moved again, to the end: all of it goes)
    assert got["ok"] == 1 and not (docs / "Box").exists() and not (docs / "Later").exists()


def test_a_subfolder_that_cannot_be_read_does_not_stop_the_move_and_is_kept(server, trash, docs, monkeypatch):
    saved_part(docs / "Box" / "A.oswprt")
    locked = docs / "Box" / "Locked"
    locked.mkdir()
    real = Path.iterdir

    def iterdir(self):
        if self == locked.resolve() or self == locked:
            raise PermissionError(13, "denied")
        return real(self)
    monkeypatch.setattr(Path, "iterdir", iterdir)
    got = transfer.move_in([transfer.local_entry("local", "Box")], "project:p1").to_dict()
    monkeypatch.setattr(Path, "iterdir", real)
    assert got["ok"] == 1 and locked.is_dir() and not (docs / "Box" / "A.oswprt").exists()


def test_a_cancel_after_the_last_file_still_gives_the_result(server, trash, docs, monkeypatch):
    from openswx.system import jobs
    saved_part(docs / "Gear.oswprt")
    inside, release = threading.Event(), threading.Event()
    original = server.handler

    def slow(request):
        if request.method == "POST" and request.url.path.endswith("/documents"):
            inside.set()
            assert release.wait(20)
        return original(request)
    mock = httpx.MockTransport(slow)
    monkeypatch.setattr(auth, "shared", lambda u=None, tok=None: contextlib.nullcontext(
        httpx.Client(base_url=u or SERVER, transport=mock)))
    job = call("start_job", name="files_move",
               args={"root": "local", "key": "Gear.oswprt", "to_root": "cloud", "to_key": "project:p1"})
    assert inside.wait(10)
    jobs.cancel(job["id"])  # (the only file is being sent: it is moved all the same)
    release.set()
    done = jobs.wait(job["id"], 30)
    assert done["state"] == "done" and done["result"]["ok"] == 1 and done["result"]["cancelled"] is True
    assert (trash / "Gear.oswprt").exists()


def test_an_open_part_whose_file_is_rewritten_during_the_upload_keeps_the_file(server, trash, docs, monkeypatch,
                                                                                 net):
    gear = saved_part(docs / "Gear.oswprt")
    call("open_part", path=str(gear))
    doc = S.APP.active_doc
    out = during_create(server, monkeypatch, lambda: gear.write_bytes(gear.read_bytes() + b"\n"), key="Gear.oswprt")
    assert out["failed"] == 1 and "the open part is the cloud part" in state_of(out, "Gear.oswprt")["reason"]
    assert gear.exists() and not (trash / "Gear.oswprt").exists()
    assert D.client_for(doc) is not None and not doc.path  # (the open part became the cloud part all the same)
