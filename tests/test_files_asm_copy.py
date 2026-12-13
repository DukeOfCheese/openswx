"""Copying a cloud assembly out to Local (openswx/files/asmcopy.py, files_copy): a new folder named after the
assembly with one file per document state (instances share it, a second state gets " (2)"), every component with
its `file` and its embedded copy and no `ref`, imported bodies put back from blobs; offline or inside a batch,
what the state cache has; a state that cannot be had is a placeholder component, listed. The copy opens as a
working local assembly. Against the fake server of test_files_transfer.py with states (`content?seq=`).

The cloud assembly: Robot pins Wrist (an assembly with one Arm, Arm's seq 1), three instances of Base (seq 3) and
Arm again at seq 2."""

# ruff: noqa: F811 (fixtures are imported, then asked for by name)

from __future__ import annotations

import contextlib
import copy
import functools
import json
from pathlib import Path

import pytest

pytest.importorskip("openswx_collab_core")
httpx = pytest.importorskip("httpx")
pytest.importorskip("msgpack")

from openswx import session as S  # noqa: E402
from openswx.collab import asmdoc as A  # noqa: E402
from openswx.collab import asmform, auth, store  # noqa: E402
from openswx.collab import blobs as B  # noqa: E402
from openswx.collab import doc as D  # noqa: E402
from openswx.collab import resolve as R  # noqa: E402
from openswx.collab import states as ST  # noqa: E402
from openswx.core.assembly import FORMAT as ASM_FORMAT  # noqa: E402
from openswx.core.document import PartDocument  # noqa: E402
from openswx.files import asmcopy  # noqa: E402
from collab_fakes import HOST, SERVER, FakeNet, FakeServer, settle, welcome, wire  # noqa: E402
from test_collab_doc import _home  # noqa: E402, F401 (a fresh home and documents folder for every test)
from test_files_transfer import Server, call, docs, events, state_of  # noqa: E402, F401

ROBOT, WRIST, BASE, ARM = "a1" * 16, "b2" * 16, "c3" * 16, "d4" * 16
NOT_HERE = "not available: Not on this computer"
NO_ACCESS = "not available: This part is not available to you"


# ------------------------------------------------------------------------------------------------- the states


def _box(name: str, size: float) -> dict:
    S.new_part(name)
    sk = S.create_sketch("Front")["sketch"]
    S.sketch_rectangle(sk, [0, 0], [size, size])
    S.extrude(sk, depth=size)
    out = D.plain(S.APP.doc.to_dict())
    S.close_document(S.APP.active)
    out.pop("name", None)  # (a per-user key: the server's states have none)
    return out


@functools.cache
def _parts() -> dict:
    return {(BASE, 3): _box("Base", 10), (ARM, 1): _box("Arm", 3), (ARM, 2): _box("Arm", 4)}


def component(i: int, name: str, doc, seq, x: float = 0.0) -> dict:
    return {"id": f"u2.zyxwvuts99.{i}", "name": name, "ref": {"document": doc, "seq": seq},
            "x": [0.0, 0.0, 0.0, x, 0.0, 0.0], "fixed": i == 1}


def assembly(name: str, comps: list[dict]) -> dict:
    return {"format": ASM_FORMAT, "version": 1, "mates": [], "features": [], "components": comps}


def robot_content() -> dict:
    return assembly("Robot", [component(1, "Wrist-1", WRIST, 2), component(2, "Base-1", BASE, 3, 20),
                              component(3, "Base-2", BASE, 3, 40), component(4, "Base-3", BASE, 3, 60),
                              component(5, "Arm-1", ARM, 2, 80)])


def wrist_content() -> dict:
    return assembly("Wrist", [component(1, "Arm-1", ARM, 1)])


def states() -> dict:
    return {**copy.deepcopy(_parts()), (WRIST, 2): wrist_content(), (ROBOT, 3): robot_content()}


class AsmServer(Server):
    """test_files_transfer's server, with document states: `content?seq=` answers from `states`."""

    def handler(self, request):
        path = request.url.path
        if request.method == "GET" and path.endswith("/content") and "seq" in request.url.params:
            return FakeServer.handler(self, request)
        return super().handler(request)


def _route(fake, monkeypatch, before=None):
    """Every request (REST and blob downloads) goes through before(request), then to the fake server."""
    def handler(request):
        if before is not None:
            before(request)
        return fake.handler(request)
    mock = httpx.MockTransport(handler)
    monkeypatch.setattr(auth, "shared", lambda u=None, tok=None: contextlib.nullcontext(
        httpx.Client(base_url=u or SERVER, transport=mock)))
    fetch = lambda server, cache: R.http_fetch(server, cache, transport=mock)  # noqa: E731
    monkeypatch.setattr(asmcopy, "fetch_for", fetch)
    monkeypatch.setattr(A, "fetch_for", fetch)


@pytest.fixture
def server(monkeypatch, events):
    fake = AsmServer(events)
    monkeypatch.setattr(auth, "server", lambda: SERVER)
    monkeypatch.setattr(auth, "token", lambda: "tok")
    monkeypatch.setattr(auth, "user", lambda: {"id": "u1", "name": "Ada"})
    _route(fake, monkeypatch)
    for did, name, kind, seq in ((ROBOT, "Robot", "assembly", 3), (WRIST, "Wrist", "assembly", 2),
                                 (BASE, "Base", "part", 3), (ARM, "Arm", "part", 2)):
        fake.doc("p1", name, kind=kind, doc_id=did)
        fake.docs[did]["seq"] = seq
    fake.states.update(states())
    fake.contents[ROBOT] = robot_content()
    R._ONCE.clear()
    R._PROJECTS.clear()
    A._TRIMMED.clear()
    yield fake
    for c in list(D.CLIENTS.values()):
        c.close()


def copy_robot(**kw) -> dict:
    return call("files_copy", root="cloud", key=f"doc:{ROBOT}", to_root="local", **kw)


def load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def comps(data: dict) -> dict[str, dict]:
    return {c["name"]: c for c in data["components"]}


def files_in(folder: Path) -> set[str]:
    return {p.name for p in folder.iterdir()}


def cache_states(*keys) -> None:
    cache = ST.cache_for(HOST)
    for k in keys:
        cache.put(*k, states()[k], {})


def keep_store(doc_id: str, content: dict, seq: int, **meta) -> None:
    """A store on this computer for doc_id at `seq` (as opening it here once leaves behind)."""
    from openswx_collab_core import Engine
    st = store.DocStore(HOST, doc_id)
    st.snapshot(Engine("u1.testclient", D.plain(content), seq).save())
    st.write_meta(**meta)
    st.close()


def contents_fetched(fake) -> list[str]:
    return [p for m, p, _ in fake.requests if m == "GET" and p.endswith("/content")]


# ------------------------------------------------------------------------------------------------- friendly


def test_copy_out_writes_one_file_per_document_state(server, docs):
    out = copy_robot()
    folder = docs / "Robot"
    assert files_in(folder) == {"Robot.oswasm", "Wrist.oswasm", "Base.oswprt", "Arm.oswprt", "Arm (2).oswprt"}
    assert out["ok"] == 5 and out["failed"] == 0 and out["skipped"] == 0
    robot = comps(load(folder / "Robot.oswasm"))
    assert [robot[f"Base-{i}"]["file"] for i in (1, 2, 3)] == ["Base.oswprt"] * 3  # (instances share the file)
    assert robot["Wrist-1"]["file"] == "Wrist.oswasm"
    arm_files = {robot["Arm-1"]["file"], comps(load(folder / "Wrist.oswasm"))["Arm-1"]["file"]}
    assert arm_files == {"Arm.oswprt", "Arm (2).oswprt"}
    assert load(folder / robot["Arm-1"]["file"])["features"] == _parts()[(ARM, 2)]["features"]
    assert {i["doc_id"] for i in out["items"]} == {ROBOT, WRIST, BASE, ARM}
    assert all(Path(i["path"]).parent == folder for i in out["items"])
    assert server.contents[ROBOT] == robot_content()  # (the cloud assembly is not changed)


def _volume(state: dict) -> float:
    d = PartDocument("v")
    d.load_dict(state)
    return d.body.volume


def test_the_copy_opens_as_a_working_local_assembly(server, docs):
    copy_robot()
    folder = docs / "Robot"
    data = load(folder / "Robot.oswasm")
    for c in data["components"] + comps(data)["Wrist-1"]["part"]["components"]:
        assert "ref" not in c and c["file"] and isinstance(c["part"], dict)
        assert not any(k.startswith("~") for k in c)
    expected = 3 * _volume(_parts()[(BASE, 3)]) + _volume(_parts()[(ARM, 1)]) + _volume(_parts()[(ARM, 2)])
    res = S.open_part(str(folder / "Robot.oswasm"))
    assert not res.get("missing_files")
    assert S.get_mass_properties()["volume"] == pytest.approx(expected, rel=1e-6)
    assert all(c.ref is None for c in S.APP.asm.components)


def test_imported_bodies_are_restored_from_blobs(server, docs):
    body = "B" * (B.BLOB_MIN + 10)
    sha = B.sha_of(body.encode())
    server.blobs[sha] = body.encode()
    bolt = "e5" * 16
    server.doc("p1", "Bolt", doc_id=bolt)
    server.states[(bolt, 1)] = {"features": [{"id": "f1", "name": "Imported1", "type": "imported",
                                              "params": {"brep": {"$blob": sha, "len": len(body)}},
                                              "suppressed": False}]}
    server.contents[ROBOT] = server.states[(ROBOT, 3)] = assembly("Robot", [component(1, "Bolt-1", bolt, 1)])
    out = copy_robot()
    assert out["ok"] == 2
    folder = docs / "Robot"
    assert load(folder / "Bolt.oswprt")["features"][0]["params"]["brep"] == body
    assert comps(load(folder / "Robot.oswasm"))["Bolt-1"]["part"]["features"][0]["params"]["brep"] == body


def test_offline_the_copy_comes_from_the_cache(server, docs):
    call("files_list", root="cloud", key="project:p1")  # (listed while online: names for offline)
    keep_store(ROBOT, robot_content(), 3, name="Robot", project_id="p1", kind="assembly")
    cache_states((WRIST, 2), (BASE, 3), (ARM, 1))  # (Arm's seq 2 was never fetched here)
    server.down = True
    out = copy_robot()
    folder = docs / "Robot"
    assert files_in(folder) == {"Robot.oswasm", "Wrist.oswasm", "Base.oswprt", "Arm.oswprt"}
    assert out["ok"] == 4 and out["skipped"] == 1
    skipped = [i for i in out["items"] if i["state"] == "skipped"]
    assert [(i["name"], i["reason"], i["doc_id"]) for i in skipped] == [("Arm", NOT_HERE, ARM)]
    arm = comps(load(folder / "Robot.oswasm"))["Arm-1"]
    assert "file" not in arm and "ref" not in arm and arm["part"] == asmform.placeholder_part()
    assert comps(load(folder / "Wrist.oswasm"))["Arm-1"]["file"] == "Arm.oswprt"


def test_a_state_that_404s_is_listed_and_left_missing(server, docs):
    del server.states[(ARM, 2)]
    out = copy_robot()
    folder = docs / "Robot"
    assert files_in(folder) == {"Robot.oswasm", "Wrist.oswasm", "Base.oswprt", "Arm.oswprt"}
    assert state_of(out, "Arm")["state"] in ("ok", "skipped")
    assert [(i["name"], i["reason"]) for i in out["items"] if i["state"] == "skipped"] == [("Arm", NO_ACCESS)]
    arm = comps(load(folder / "Robot.oswasm"))["Arm-1"]
    assert "file" not in arm and arm["part"] == asmform.placeholder_part()


def test_copying_an_open_assembly_uses_what_is_on_screen(server, docs):
    net = FakeNet()
    shown = robot_content()
    net.on_attach = lambda client: net.connect(client.doc_id, welcome(3, content=wire(shown)))
    doc = D.DocClient.open(SERVER, ROBOT, {"name": "Robot", "kind": "assembly", "project_id": "p1",
                                           "role": "editor"}, network=net, timeout=5)
    S.APP.documents[doc.name] = doc
    S.APP.active = doc.name
    settle(D.client_for(doc))
    later = robot_content()
    later["components"] = later["components"][:2]  # (a change made elsewhere, not shown here yet)
    server.contents[ROBOT] = server.states[(ROBOT, 3)] = later
    before = len(contents_fetched(server))
    out = copy_robot()
    assert out["ok"] == 5
    assert set(comps(load(docs / "Robot" / "Robot.oswasm"))) == {"Wrist-1", "Base-1", "Base-2", "Base-3", "Arm-1"}
    assert f"/api/documents/{ROBOT}/content" not in contents_fetched(server)[before:]


def test_a_cloud_folder_with_an_assembly_copies_it_too(server, docs):
    machines = server.folder("p1", "Machines")
    server.docs[ROBOT]["folder_id"] = machines
    spare = server.doc("p1", "Spare", machines)
    server.contents[spare] = {"features": []}
    out = call("files_copy", root="cloud", key=f"folder:{machines}", to_root="local")
    assert (docs / "Machines" / "Spare.oswprt").exists()
    assert files_in(docs / "Machines" / "Robot") == {"Robot.oswasm", "Wrist.oswasm", "Base.oswprt", "Arm.oswprt",
                                                     "Arm (2).oswprt"}
    assert out["ok"] == 6 and out["failed"] == 0


def test_nothing_is_fetched_under_the_command_lock(server, docs, monkeypatch):
    held = []
    _route(server, monkeypatch, lambda request: held.append((request.url.path, S.lock_held())))
    out = copy_robot()  # (a command: it holds the command lock and lets go of it to wait for the server)
    assert out["ok"] == 5
    assert any("/blobs/" in p or p.endswith("/content") for p, _ in held)
    assert held and not any(h for _, h in held)


def test_inside_a_batch_only_the_cache_is_used(server, docs, monkeypatch):
    call("files_list", root="cloud", key="project:p1")
    keep_store(ROBOT, robot_content(), 3, name="Robot", project_id="p1", kind="assembly")
    cache_states((WRIST, 2), (BASE, 3), (ARM, 1))
    held = []
    _route(server, monkeypatch, lambda request: held.append((request.url.path, S.lock_held())))
    out = S.batch([{"name": "files_copy", "args": {"root": "cloud", "key": f"doc:{ROBOT}", "to_root": "local"}}])
    got = out["results"][0]
    assert files_in(docs / "Robot") == {"Robot.oswasm", "Wrist.oswasm", "Base.oswprt", "Arm.oswprt"}
    assert [(i["name"], i["reason"]) for i in got["items"] if i["state"] == "skipped"] == [("Arm", NOT_HERE)]
    assert not [p for p, _ in held if p.endswith("/content") or "/blobs/" in p]  # (no state, no content fetched)
    # (nor a document's name: only files_copy's own look at the entry it was given, before the copy, asks for one)
    assert not [p for p, _ in held if any(d in p for d in (WRIST, BASE, ARM))]


def test_name_clashes_and_unsafe_names(server, docs):
    """Review Focus 5: a folder that already holds the assembly's name, and document names Windows forbids."""
    (docs / "Robot").mkdir()
    (docs / "Robot" / "keep.txt").write_text("mine", encoding="utf-8")
    server.docs[BASE]["name"] = "a/b"
    server.docs[ARM]["name"] = "con"
    server.docs[WRIST]["name"] = "C:"
    other = "f6" * 16  # (another document of Base's name, in another case)
    server.doc("p1", "A/B", doc_id=other)
    server.states[(other, 1)] = _parts()[(BASE, 3)]
    robot = robot_content()
    robot["components"].append(component(6, "Other-1", other, 1, 100))
    server.contents[ROBOT] = server.states[(ROBOT, 3)] = robot
    out = copy_robot()
    assert (docs / "Robot" / "keep.txt").read_text(encoding="utf-8") == "mine"  # (left alone)
    folder = docs / "Robot (2)"
    names = files_in(folder)
    assert names == {"Robot.oswasm", "C_.oswasm", "a_b.oswprt", "A_B (2).oswprt", "_con.oswprt", "_con (2).oswprt"}
    assert out["ok"] == 6
    written = {Path(i["path"]).name for i in out["items"] if i["state"] == "ok"}
    assert written == names
    data = load(folder / "Robot.oswasm")
    used = {c["file"] for c in data["components"]} | {c["file"] for c in comps(data)["Wrist-1"]["part"]["components"]}
    assert used <= names and len(used) == 5  # (every component's file is a file written)
    assert comps(data)["Other-1"]["file"] == "A_B (2).oswprt" and comps(data)["Base-1"]["file"] == "a_b.oswprt"


# ------------------------------------------------------------------------------------------------- hostile


def test_hostile_cloud_content(server, docs):
    evil, odd = "07" * 16, "08" * 16
    server.doc("p1", "x" * 5000, doc_id=evil)
    server.states[(evil, 1)] = _parts()[(BASE, 3)]
    server.doc("p1", "../../odd", doc_id=odd)
    server.states[(odd, 1)] = {"format": "something-else", "version": 1, "features": []}
    weird = "09" * 16
    server.doc("p1", "Weird", doc_id=weird)
    server.states[(weird, 1)] = {"format": ASM_FORMAT, "version": 1, "components": 5}
    robot = robot_content()
    robot["components"] += [
        {"id": "u2.zyxwvuts99.10", "name": "Up-1", "ref": {"document": "../x", "seq": 1}, "x": [0.0] * 6},
        {"id": "u2.zyxwvuts99.11", "name": "Neg-1", "ref": {"document": BASE, "seq": -1}, "x": [0.0] * 6},
        {"id": "u2.zyxwvuts99.12", "name": "Long-1", "ref": {"document": evil, "seq": 1}, "x": [0.0] * 6},
        {"id": "u2.zyxwvuts99.13", "name": "Odd-1", "ref": {"document": odd, "seq": 1}, "x": [0.0] * 6},
        {"id": "u2.zyxwvuts99.14", "name": "Weird-1", "ref": {"document": weird, "seq": 1}, "x": [0.0] * 6},
        {"id": "u2.zyxwvuts99.15", "name": "NoRef-1", "x": [0.0] * 6, "file": "../../../etc/passwd",
         "~placeholder": "no_access"},
        "not a component", 7, None]
    server.contents[ROBOT] = server.states[(ROBOT, 3)] = robot
    before = set(docs.parent.rglob("*"))
    out = copy_robot()
    folder = docs / "Robot"
    home = docs.parent / "home"  # (openswx's own files: the state cache, the stores)
    made = {p for p in set(docs.parent.rglob("*")) - before if p != home and home not in p.parents}
    assert made and all(p == folder or folder in p.parents for p in made)  # (nothing outside the new folder)
    for p in folder.iterdir():
        assert len(p.name) <= 140 and not set(p.name) & set('<>:"/\\|?*')
    data = load(folder / "Robot.oswasm")
    c = {x["name"]: x for x in data["components"] if isinstance(x, dict)}
    for name in ("Up-1", "Neg-1", "Odd-1", "Weird-1", "NoRef-1"):
        assert "file" not in c[name] and "ref" not in c[name] and c[name]["part"] == asmform.placeholder_part()
    assert c["Long-1"]["file"] in {p.name for p in folder.iterdir()}
    assert len(c["Long-1"]["file"]) <= 140
    skipped = {i["doc_id"]: i["reason"] for i in out["items"] if i["state"] == "skipped"}
    assert set(skipped) == {odd, weird} and set(skipped.values()) == {NO_ACCESS}
    assert out["failed"] == 0


@pytest.mark.parametrize("top", [
    {"format": ASM_FORMAT, "components": {"a": 1}},
    {"format": ASM_FORMAT, "components": 5},
    {"format": "nonsense", "components": [{"name": 3, "ref": {"document": ROBOT, "seq": 3}}]},
    {"components": [{"name": "Self-1", "ref": {"document": ROBOT, "seq": 3}, "x": [0.0] * 6}]},
])
def test_hostile_top_content_never_raises(server, docs, top):
    server.contents[ROBOT] = server.states[(ROBOT, 3)] = top
    out = copy_robot()
    assert out["failed"] + out["ok"] + out["skipped"] >= 1
    folder = docs / "Robot"
    assert all(folder in p.parents for p in folder.rglob("*"))
