"""Tests: the commands for cloud assemblies (openswx/collab/commands_collab.py, openswx/commands/assembly.py) against
the fake REST server (`FakeServer`) and the fake network: a new assembly in a project or a folder, opening one
online and offline, inserting and replacing components from the Cloud (pinned to the latest state, a seq or a named
version), fetching a state ahead of a batch, the list of what can be inserted, another document's history, and the
refusals (a local file in a cloud assembly and the reverse, an assembly shared on its own, hostile arguments).

The assembly is test_collab_asm_doc's Rig in Rover: Base-1 pinned to Base (Rover) at seq 3, Bracket-1 and Bracket-2
to Bracket (Arm, folder Mounts) at seq 5. Bracket's seq 2 is named "Rev A" and is a larger box.
"""
import contextlib
import copy
import functools
from dataclasses import dataclass

import pytest

pytest.importorskip("openswx_collab_core")
httpx = pytest.importorskip("httpx")
pytest.importorskip("msgpack")

from openswx import session as S  # noqa: E402
from openswx.collab import asmdoc as A  # noqa: E402
from openswx.collab import auth, store  # noqa: E402
from openswx.collab import commands_collab as cc  # noqa: E402
from openswx.collab import doc as D  # noqa: E402
from openswx.collab import resolve as R  # noqa: E402
from openswx.collab import states as ST  # noqa: E402
from openswx.core.assembly import FORMAT as ASM_FORMAT  # noqa: E402
from openswx.core.assembly import AssemblyDocument  # noqa: E402
from openswx.core.document import DocumentError  # noqa: E402
from openswx.system import recent  # noqa: E402
from collab_fakes import HOST, SERVER, FakeNet, FakeServer, welcome, wire  # noqa: E402
from test_collab_asm_doc import ASM, BASE, BRACKET, _box, content, part_states  # noqa: E402
from test_collab_doc import _home  # noqa: E402, F401 (a fresh home and sign-in for every test here too)

OUTER = "e" * 32  # an assembly of Rover that uses the Rig
SPARE = "f" * 32  # an assembly of Rover that does not
UNSEEN = "8" * 32  # an assembly of Rover whose latest state is not on this computer
LAB = "9" * 32  # a part of the other organisation
REV_A = "7" * 32  # the id of Bracket's version "Rev A"
FAILS = (DocumentError, S.CommandError)
NOT_HERE = "this part is not on this computer yet: collab_fetch_state first"


@functools.cache
def _rev_a() -> dict:
    got = _box("Bracket", 7)
    S.APP.documents.clear()
    S.APP.active = None
    return got


def rev_a() -> dict:
    return copy.deepcopy(_rev_a())


def assembly_of(*refs) -> dict:
    """A cloud assembly's content with one component per (document, seq)."""
    return {"format": ASM_FORMAT, "version": 1, "name": "Other", "mates": [], "features": [],
            "components": [{"id": f"u2.zyxwvuts99.{i + 1}", "name": f"C-{i + 1}", "ref": {"document": d, "seq": s},
                            "x": [0.0] * 6, "fixed": i == 0} for i, (d, s) in enumerate(refs)]}


@dataclass
class World:
    fake: FakeServer
    net: FakeNet
    mounts: str


@pytest.fixture
def world(monkeypatch):
    rig, states, bigger = content(), part_states(), rev_a()  # (built before anything is open)
    fake = FakeServer()
    fake.doc("p1", "Rig", kind="assembly", doc_id=ASM)
    fake.docs[ASM]["seq"] = 4
    fake.doc("p1", "Base", doc_id=BASE)  # (seq 3)
    mounts = fake.folder("p2", "Mounts")
    fake.doc("p2", "Bracket", folder=mounts, doc_id=BRACKET)
    fake.docs[BRACKET]["seq"] = 5
    fake.states.update({(ASM, 4): rig, (BRACKET, 2): bigger, **states})
    fake.versions[BRACKET] = [{"id": REV_A, "name": "Rev A", "seq": 2}]
    mock = httpx.MockTransport(fake.handler)
    monkeypatch.setattr(auth, "server", lambda: SERVER)
    monkeypatch.setattr(auth, "token", lambda: "tok")
    monkeypatch.setattr(auth, "user", lambda: {"id": "u1", "name": "Me"})
    monkeypatch.setattr(auth, "shared", lambda u=None, tok=None: contextlib.nullcontext(
        httpx.Client(base_url=u or SERVER, transport=mock)))
    net = FakeNet()

    def on_attach(client):
        if fake.down:
            return
        seq = fake.docs[client.doc_id]["seq"]
        net.connect(client.doc_id, welcome(seq, content=wire(fake.states[(client.doc_id, seq)])))
    net.on_attach = on_attach
    R._ONCE.clear()
    A._TRIMMED.clear()
    cc._PINS.clear()
    D.set_network(net)
    try:
        yield World(fake, net, mounts)
    finally:
        D.set_network(None)


def open_rig(world):
    out = S.collab_open(document_id=ASM)
    return out, S.APP.asm, D.CLIENTS[ASM]


def fetched(world, doc=None):
    """The state fetches the server was asked for ([(document, query)])."""
    return [(p.split("/")[3], q) for m, p, q in world.fake.requests
            if m == "GET" and p.endswith("/content") and (doc is None or p.split("/")[3] == doc)]


def sent_refs(world) -> list:
    """(component name, ref) of every component the changes sent insert."""
    return [(op["item"].get("name"), op["item"].get("ref")) for f in world.net.changes(ASM) for op in f["ops"]
            if op["op"] == "insert" and op.get("list") == ["components"] and isinstance(op.get("item"), dict)]


def ref_of(asm, name):
    return asm.component(name).ref


def keep_store(doc_id, cont, seq, **meta):
    """A store on this computer for doc_id at `seq` (as opening it here once leaves behind)."""
    from openswx_collab_core import Engine
    st = store.DocStore(HOST, doc_id)
    st.snapshot(Engine("u1.testclient", D.plain(cont), seq).save())
    st.write_meta(**meta)
    st.close()


# ------------------------------------------------------------------------------------------- new and open


def test_new_assembly_in_a_project_and_in_a_folder(world):
    out = S.collab_new_assembly(project="Rover", name="Frame")
    body = world.fake.posted[-1]
    assert body["kind"] == "assembly" and body["name"] == "Frame" and "folder_id" not in body
    assert body["content"]["format"] == ASM_FORMAT and body["content"]["components"] == []
    assert out["project"] == "Rover" and out["name"] == "Frame"
    assert world.fake.docs[out["document_id"]]["kind"] == "assembly"
    doc = S.APP.documents[S.APP.active]
    assert isinstance(doc, AssemblyDocument) and isinstance(D.client_for(doc), A.AsmClient)
    assert recent.entries()[0]["kind"] == "assembly"

    rigs = world.fake.folder("p1", "Rigs")
    out = S.collab_new_assembly(project="p1", name="Frame 2", folder=rigs)
    assert world.fake.posted[-1]["folder_id"] == rigs and world.fake.docs[out["document_id"]]["folder_id"] == rigs
    made = len(world.fake.posted)
    with pytest.raises(FAILS, match="not a valid folder id"):
        S.collab_new_assembly(project="Rover", folder="../x")
    assert len(world.fake.posted) == made


def test_open_an_assembly_from_its_id(world):
    out, asm, c = open_rig(world)
    assert out["document_id"] == ASM and isinstance(c, A.AsmClient) and isinstance(asm, AssemblyDocument)
    assert [x.name for x in asm.components] == ["Base-1", "Bracket-1", "Bracket-2"]
    assert all(x.placeholder is None for x in asm.components)
    assert recent.entries()[0]["kind"] == "assembly" and recent.entries()[0]["doc_id"] == ASM
    again = S.collab_open(document_id=ASM)  # (already open: made active)
    assert again["document_id"] == ASM and S.APP.asm is asm


def test_open_offline_from_the_store(world):
    _, _, c = open_rig(world)
    c.close()
    S.APP.documents.clear()
    S.APP.active = None
    world.fake.down = True
    out = S.collab_open(document_id=ASM)
    asm = S.APP.asm
    assert out["document_id"] == ASM and isinstance(D.CLIENTS[ASM], A.AsmClient)
    assert [x.name for x in asm.components] == ["Base-1", "Bracket-1", "Bracket-2"]
    assert all(x.placeholder is None and x.doc().body is not None for x in asm.components)  # (from the state cache)


# ------------------------------------------------------------------------------------------- insert


def test_insert_a_cloud_part_pinned_to_its_latest_state(world):
    _, asm, _ = open_rig(world)
    out = S.insert_component(document_id=BRACKET, position=[0, 60, 0])
    assert out["component"] == "Bracket-3" and out["seq"] == 5
    assert ref_of(asm, "Bracket-3") == {"document": BRACKET, "seq": 5}  # (the server's row: seq 5)
    assert asm.component("Bracket-3").doc().body is not None
    assert ("Bracket-3", {"document": BRACKET, "seq": 5}) in sent_refs(world)

    out = S.insert_component(document_id=BRACKET, seq=2)
    assert ref_of(asm, out["component"]) == {"document": BRACKET, "seq": 2}
    out = S.insert_component(document_id=BRACKET, version="Rev A")
    assert out["component"] == "Bracket-5"
    assert ref_of(asm, "Bracket-5") == {"document": BRACKET, "seq": 2, "version": "Rev A"}
    assert ("Bracket-5", {"document": BRACKET, "seq": 2, "version": "Rev A"}) in sent_refs(world)
    assert fetched(world, BRACKET).count((BRACKET, "seq=2")) == 1  # (once: then from the cache)
    with pytest.raises(FAILS, match="no version named 'Rev Z'"):
        S.insert_component(document_id=BRACKET, version="Rev Z")
    with pytest.raises(FAILS, match="cannot contain itself"):
        S.insert_component(document_id=ASM)


def test_insert_of_an_open_cloud_part_by_name_pins_its_confirmed_state(world):
    _, asm, _ = open_rig(world)
    world.net.on_attach = lambda client: world.net.connect(client.doc_id, welcome(3, content=wire(part_states()[(
        BASE, 3)])))
    S.collab_open(document_id=BASE)
    base = S.APP.active
    S.activate_document(name="Rig")
    out = S.insert_component(base)
    assert ref_of(asm, out["component"]) == {"document": BASE, "seq": 3}


def test_insert_is_refused_for_a_local_file_in_a_cloud_assembly_and_the_reverse(world, tmp_path):
    S.new_part("Plate")
    path = tmp_path / "plate.oswprt"
    S.save_part(str(path))
    _, asm, _ = open_rig(world)
    before = len(world.fake.requests)
    for source in ("Plate", str(path)):
        with pytest.raises(FAILS, match="a local file cannot go into a cloud assembly: move it to the Cloud first"):
            S.insert_component(source)
        with pytest.raises(FAILS, match="a local file cannot go into a cloud assembly"):
            S.replace_component("Bracket-1", source)
    assert len(asm.components) == 3 and world.fake.requests[before:] == []

    S.new_assembly("Local")
    with pytest.raises(FAILS, match="cloud parts go into cloud assemblies"):
        S.insert_component(document_id=BRACKET)
    with pytest.raises(FAILS, match="cloud parts go into cloud assemblies"):
        S.replace_component("Plate-1", document_id=BRACKET)
    assert world.fake.requests[before:] == []


def test_insert_inside_a_batch_needs_the_state_cached(world):
    _, asm, _ = open_rig(world)
    one = [{"name": "insert_component", "args": {"document_id": BRACKET, "seq": 2}}]
    with pytest.raises(FAILS, match=NOT_HERE):
        S.batch(one)  # (a command inside a command cannot let go of the lock to fetch)
    assert fetched(world, BRACKET) == [(BRACKET, "seq=5")] and len(asm.components) == 3
    got = S.collab_fetch_state(document_id=BRACKET, seq=2)
    assert got == {"document_id": BRACKET, "seq": 2, "version": None, "kind": "part", "name": "Bracket"}
    out = S.batch(one)
    assert ref_of(asm, out["results"][0]["component"]) == {"document": BRACKET, "seq": 2}

    latest = [{"name": "insert_component", "args": {"document_id": BASE}}]  # (its latest seq needs the server)
    with pytest.raises(FAILS, match=NOT_HERE):
        S.batch(latest)
    assert S.collab_fetch_state(document_id=BASE)["seq"] == 3
    out = S.batch(latest)
    assert ref_of(asm, out["results"][0]["component"]) == {"document": BASE, "seq": 3}
    assert fetched(world, BRACKET).count((BRACKET, "seq=2")) == 1


def test_fetch_state_and_insert_offline_come_from_the_store(world):
    keep_store(BASE, part_states()[(BASE, 3)], 7, name="Base", project_id="p1")
    world.fake.down = True
    got = S.collab_fetch_state(document_id=BASE)
    assert got == {"document_id": BASE, "seq": 7, "version": None, "kind": "part", "name": "Base"}
    assert ST.StateCache(HOST).get(BASE, 7) is not None
    with pytest.raises(FAILS, match="not on this computer"):
        S.collab_fetch_state(document_id=BRACKET)

    world.fake.down = False
    _, asm, _ = open_rig(world)
    world.fake.down = True
    out = S.insert_component(document_id=BASE)
    assert ref_of(asm, out["component"]) == {"document": BASE, "seq": 7}


def test_replace_with_a_cloud_part_all_instances(world):
    _, asm, _ = open_rig(world)
    out = S.replace_component("Bracket-1", document_id=BRACKET, seq=2, all_instances=True)
    assert out["replaced"] == ["Bracket-1", "Bracket-2"]
    assert ref_of(asm, "Bracket-1") == ref_of(asm, "Bracket-2") == {"document": BRACKET, "seq": 2}
    assert ref_of(asm, "Base-1") == {"document": BASE, "seq": 3}
    one, two = asm.component("Bracket-1"), asm.component("Bracket-2")
    assert one.doc() is two.doc() and abs(one.doc().body.volume - 343) < 1e-6  # (the 7 mm box, once)
    [change] = world.net.changes(ASM)  # (one change re-pins both)
    assert {(op["path"][1], op["value"]) for op in change["ops"] if op["path"][2:] == ["ref", "seq"]} == {
        (one.id, 2), (two.id, 2)}
    out = S.replace_component("Base-1", document_id=BRACKET, version="Rev A")
    assert out["replaced"] == ["Base-1"] and ref_of(asm, "Base-1")["version"] == "Rev A"


def test_enable_on_an_assembly_says_where_to_go(world):
    S.new_assembly("Local")
    msg = "an assembly goes to the Cloud with its parts: use files_move or files_copy"
    with pytest.raises(FAILS) as got:
        S.collab_enable(project="Rover")
    assert str(got.value) == msg
    with pytest.raises(DocumentError) as got:
        cc.share_part(S.APP.asm, {"id": "p1", "name": "Rover"})
    assert str(got.value) == msg
    assert world.fake.posted == []


# ----------------------------------------------------------------------------------------- insertable


def _more_documents(world):
    fake = world.fake
    fake.doc("p1", "Outer", kind="assembly", doc_id=OUTER)
    fake.doc("p1", "Spare", kind="assembly", doc_id=SPARE)
    fake.doc("p1", "Unseen", kind="assembly", doc_id=UNSEEN)
    fake.doc("p3", "Lab part", doc_id=LAB)
    for d in (OUTER, SPARE, UNSEEN):
        fake.docs[d]["seq"] = 2
    cache = ST.StateCache(HOST)
    cache.put(OUTER, 2, assembly_of((BASE, 3), (ASM, 4)), {})  # (its latest state uses the Rig)
    cache.put(SPARE, 2, assembly_of((BASE, 3)), {})


def test_insertable_leaves_out_the_assembly_and_those_that_use_it(world):
    _more_documents(world)
    open_rig(world)
    got = S.collab_insertable()
    assert got["offline"] is False
    by_id = {d["id"]: d for d in got["documents"]}
    assert set(by_id) == {BASE, BRACKET, SPARE, UNSEEN}  # (not the Rig, not Outer, not the other organisation's)
    assert by_id[BRACKET] == {"id": BRACKET, "name": "Bracket", "kind": "part", "project_id": "p2", "project": "Arm",
                              "path": "Arm › Mounts", "seq": 5, "kept": False}
    assert by_id[SPARE]["kind"] == "assembly" and by_id[BASE]["path"] == "Rover"
    S.new_assembly("Local")
    with pytest.raises(FAILS, match="not a cloud assembly"):
        S.collab_insertable()


def test_insertable_offline_lists_only_kept_documents(world):
    _more_documents(world)
    keep_store(BASE, part_states()[(BASE, 3)], 3, name="Base", project_id="p1")
    keep_store(LAB, part_states()[(BASE, 3)], 1, name="Lab part", project_id="p3")
    open_rig(world)
    S.collab_insertable()  # (online once: the organisations are known here)
    world.fake.down = True
    got = S.collab_insertable()
    assert got["offline"] is True
    assert got["documents"] == [{"id": BASE, "name": "Base", "kind": "part", "project_id": "p1", "project": "Rover",
                                 "path": "Rover", "seq": 3, "kept": True}]


# -------------------------------------------------------------------------------------------- history


def test_history_of_another_document_with_after_and_before(world):
    world.fake.history[BRACKET] = [{"seq": n, "author": "u2", "author_name": "Ada", "time": 1.0, "command": "Edit"}
                                   for n in range(1, 7)]
    got = S.collab_history(document_id=BRACKET, after=1, before=5)
    assert [h["seq"] for h in got["history"]] == [4, 3, 2] and got["document_id"] == BRACKET
    assert [v["name"] for v in got["versions"]] == ["Rev A"]
    for kw in ({"document_id": "../x"}, {"document_id": BRACKET, "after": -1}, {"document_id": BRACKET, "before": True}):
        with pytest.raises(FAILS):
            S.collab_history(**kw)


# -------------------------------------------------------------------------------------------- hostile


@pytest.mark.parametrize("kw", [{"document_id": "../x"}, {"document_id": BRACKET, "seq": -1},
                                {"document_id": BRACKET, "seq": True}, {"document_id": BRACKET, "version": "v" * 201},
                                {"document_id": BRACKET, "seq": 2, "version": "Rev A"}, {"seq": 2}])
def test_hostile_pins_are_refused_before_anything_is_fetched(world, kw):
    _, asm, _ = open_rig(world)
    before, sent = len(world.fake.requests), len(world.net.changes(ASM))
    with pytest.raises(FAILS):
        S.insert_component(**kw)
    with pytest.raises(FAILS):
        S.replace_component("Bracket-1", **kw)
    if "document_id" in kw:
        with pytest.raises(FAILS):
            S.collab_fetch_state(**kw)
    assert world.fake.requests[before:] == [] and len(world.net.changes(ASM)) == sent
    assert [x.name for x in asm.components] == ["Base-1", "Bracket-1", "Bracket-2"]
    assert ref_of(asm, "Bracket-1") == {"document": BRACKET, "seq": 5}
