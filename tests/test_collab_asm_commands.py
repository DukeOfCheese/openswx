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
import threading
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
from collab_fakes import HOST, SERVER, FakeNet, FakeServer, accepted, welcome, wire  # noqa: E402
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


def test_open_again_right_after_its_tab_closed_opens_it_again(world):
    _, asm, c = open_rig(world)
    S.collab_open(document_id=BASE)  # (another tab, which becomes active when the assembly's tab closes)
    with S.APP.lock:  # (closed, and opened again before the applier has closed its client)
        S.close_document.__wrapped__(name=asm.name)
    assert not c.closed and not c._shown_here()
    S.collab_open(document_id=ASM)
    assert getattr(S.APP.active_doc, "kind", "part") == "assembly" and S.APP.asm is not asm
    assert [x.name for x in S.APP.asm.components] == ["Base-1", "Bracket-1", "Bracket-2"]
    assert c.closed and D.CLIENTS[ASM] is not c and D.CLIENTS[ASM].store is not None  # (the old store was let go)


def test_opening_again_while_the_old_client_closes_keeps_the_new_socket(world):
    olds = []
    for _ in range(20):
        S.collab_open(document_id=BASE)
        old = D.CLIENTS[BASE]
        with S.APP.lock:  # (its tab closed, and opened again before the applier has closed its client)
            S.close_document.__wrapped__(name=S.APP.active)
        real_close = old.close
        old.close = lambda: None  # (open leaves it alive: its close comes late, after the new client attached)
        S.collab_open(document_id=BASE)
        new = D.CLIENTS[BASE]
        assert new is not old and world.net.clients[BASE] is new
        del old.close
        real_close()  # (the late close of the replaced client, on another thread's schedule)
        assert old.closed and world.net.clients[BASE] is new and BASE in world.net.up
        olds.append(old)
        with S.APP.lock:
            S.close_document.__wrapped__(name=S.APP.active)
        new.pump(wait=1)
        assert new.closed
        olds.append(new)
    assert all(c.closed for c in olds) and BASE not in D.CLIENTS


def test_a_part_whose_tab_closed_before_its_first_pump_is_closed(world):
    open_rig(world)
    S.collab_open(document_id=BASE)
    with S.APP.lock:
        S.close_document.__wrapped__(name=S.APP.active)
    c = D.CLIENTS[BASE]
    c.pump(wait=1)
    assert c.closed and BASE not in D.CLIENTS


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


def test_placing_a_cloud_component_previews_it_from_the_state_cache(world):
    """While a cloud component follows the pointer, its preview comes from the state cache (no network: a preview
    never lets go of the lock); the open assembly is untouched and nothing is sent."""
    out, asm, c = open_rig(world)
    fetches = len(fetched(world))
    sent = len(world.net.changes(ASM))
    got = S.preview("insert_component", {"document_id": BRACKET, "seq": 5, "position": [0, 60, 0]})
    assert got["ok"], got
    assert any(str(f["id"]).startswith("Bracket-3/") for f in got["faces"])
    assert len(fetched(world)) == fetches and len(world.net.changes(ASM)) == sent
    assert [x.name for x in asm.components] == ["Base-1", "Bracket-1", "Bracket-2"] and S.APP.asm is asm
    assert D.client_for(asm) is c and c.status()["pending"] == 0
    assert S._PreviewCloud(c).view_only() is None  # (the copy is never view only of itself)
    missing = S.preview("insert_component", {"document_id": "1" * 32, "seq": 1, "position": [0, 60, 0]})
    assert not missing["ok"] and "not on this computer" in missing["error"]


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
        with pytest.raises(FAILS, match="a local part cannot go into a cloud assembly: move it to the Cloud first"):
            S.insert_component(source)
        with pytest.raises(FAILS, match="a local part cannot go into a cloud assembly"):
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


def edited_base(world):
    """Base open here with an edit the server has not answered, and the Rig active: (the assembly, Base's client)."""
    S.collab_open(document_id=BASE)
    S.create_sketch(plane="Front")
    c = D.CLIENTS[BASE]
    assert c.engine.has_pending and c.seq == 3
    _, asm, _ = open_rig(world)
    return asm, c


def accept_base(world, c, seq=4):
    """The server accepts Base's waiting change as `seq`."""
    change = world.net.changes(BASE)[-1]
    world.fake.docs[BASE]["seq"] = seq
    world.fake.states[(BASE, seq)] = world.fake.states[(BASE, 3)]
    c.on_frame(accepted(change["change_id"], seq))


@pytest.mark.parametrize("replace", [False, True])
def test_the_latest_state_waits_for_edits_on_their_way(world, replace):
    """An edit made just before is in what goes in: the server's answer is waited for, with the command lock free."""
    asm, c = edited_base(world)
    took_lock = []

    def answer():
        with S.APP.lock:  # (free while the insert waits)
            took_lock.append(True)
        accept_base(world, c)
    t = threading.Timer(0.3, answer)
    t.start()
    if replace:
        out = S.replace_component("Base-1", document_id=BASE)
        name = "Base-1"
    else:
        out = S.insert_component(document_id=BASE)
        name = out["component"]
    t.join()
    assert took_lock and out["seq"] == 4
    assert ref_of(asm, name) == {"document": BASE, "seq": 4}


def test_unsent_edits_that_cannot_be_sent_refuse_the_latest_state(world, monkeypatch):
    """Never an older state without a word: offline, unanswered, held or in a batch, the insert says so and changes
    nothing; the state the server has goes in when it is asked for by its seq."""
    asm, c = edited_base(world)
    names = [x.name for x in asm.components]
    monkeypatch.setattr(cc, "UNSENT_WAIT", 0.2)
    monkeypatch.setattr(cc, "UNSENT_OFFLINE_WAIT", 0.1)
    with pytest.raises(FAILS, match="Base has 1 change the server does not have yet .*seq=3"):
        S.insert_component(document_id=BASE)
    with pytest.raises(FAILS, match="inside a batch"):
        S.batch([{"name": "insert_component", "args": {"document_id": BASE}}])
    world.net.drop(BASE)
    with pytest.raises(FAILS, match="offline"):
        S.collab_fetch_state(document_id=BASE)
    assert [x.name for x in asm.components] == names
    out = S.insert_component(document_id=BASE, seq=3)
    assert ref_of(asm, out["component"]) == {"document": BASE, "seq": 3}


def test_unsent_edits_of_a_closed_part_refuse_the_latest_state(world):
    asm, c = edited_base(world)
    world.net.drop(BASE)
    S.close_document(next(n for n, d in S.APP.documents.items() if d is c.doc))
    c.close()  # (now, as the applier does a moment later)
    assert store.peek(HOST, BASE).pending == 1
    with pytest.raises(FAILS, match="it is closed: open it"):
        S.insert_component(document_id=BASE)


def test_a_part_closed_while_its_edits_are_waited_for_refuses_the_latest_state(world):
    """Closing the part ends the wait, but its edits are still not on the server."""
    asm, c = edited_base(world)
    names = [x.name for x in asm.components]
    t = threading.Timer(0.3, c.close)
    t.start()
    with pytest.raises(FAILS, match="it is closed: open it"):
        S.insert_component(document_id=BASE)
    t.join()
    assert [x.name for x in asm.components] == names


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


def test_an_assembly_is_not_shared_on_its_own(world):
    """collab_enable takes an open local assembly with its parts (tests/test_files_asm_commands.py); share_part, a
    part's way into the Cloud, still refuses one, saying where to go."""
    S.new_assembly("Local")
    with pytest.raises(DocumentError) as got:
        cc.share_part(S.APP.asm, {"id": "p1", "name": "Rover"})
    assert str(got.value) == cc.ASSEMBLY_ON_ITS_OWN and "collab_enable" in str(got.value)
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
                              "path": "Arm › Mounts", "seq": 5, "kept": False, "library": False}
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
                                 "path": "Rover", "seq": 3, "kept": True, "library": False}]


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
                                {"document_id": BRACKET, "version": ""}, {"document_id": BRACKET, "version": "Rev\0A"},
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


# ------------------------------------------------------------------------------- pins, the lock, refusals


def test_an_explicit_seq_never_becomes_the_latest_pin(world):
    _, asm, _ = open_rig(world)
    assert S.collab_fetch_state(document_id=BRACKET)["seq"] == 5  # (the latest)
    assert S.collab_fetch_state(document_id=BRACKET, seq=2)["seq"] == 2
    out = S.batch([{"name": "insert_component", "args": {"document_id": BRACKET}}])
    assert ref_of(asm, out["results"][0]["component"]) == {"document": BRACKET, "seq": 5}  # (latest, not 2)


def test_a_version_pin_is_kept_apart_from_the_latest(world):
    _, asm, _ = open_rig(world)
    assert S.collab_fetch_state(document_id=BRACKET, version="Rev A")["seq"] == 2
    with pytest.raises(FAILS, match=NOT_HERE):  # (the latest was never fetched: a version is not it)
        S.batch([{"name": "insert_component", "args": {"document_id": BRACKET}}])
    out = S.batch([{"name": "insert_component", "args": {"document_id": BRACKET, "version": "Rev A"}}])
    assert ref_of(asm, out["results"][0]["component"]) == {"document": BRACKET, "seq": 2, "version": "Rev A"}


def test_an_open_document_s_newer_confirmed_seq_is_its_latest(world):
    _, asm, _ = open_rig(world)
    assert S.collab_fetch_state(document_id=BASE)["seq"] == 3  # (the latest pin: 3)
    world.fake.docs[BASE]["seq"] = 6
    world.fake.states[(BASE, 6)] = part_states()[(BASE, 3)]
    S.collab_open(document_id=BASE)  # (open here at seq 6)
    S.activate_document(name="Rig")
    S.collab_fetch_state(document_id=BASE, seq=6)  # (on this computer, so the batch can use it)
    out = S.batch([{"name": "insert_component", "args": {"document_id": BASE}}])
    assert ref_of(asm, out["results"][0]["component"]) == {"document": BASE, "seq": 6}


def test_pins_are_forgotten_at_sign_out_and_bounded(world, monkeypatch):
    open_rig(world)
    S.collab_fetch_state(document_id=BRACKET)
    assert cc._PINS
    for i in range(cc.MAX_PINS + 50):
        cc._pin("h", f"{i:032x}", None, i)
    assert len(cc._PINS) == cc.MAX_PINS and ("h", f"{cc.MAX_PINS + 49:032x}", None) in cc._PINS
    assert ("h", f"{0:032x}", None) not in cc._PINS  # (the oldest went first)
    monkeypatch.setattr(auth, "forget", lambda: ("tok", SERVER))
    monkeypatch.setattr(auth, "logout", lambda url, tok: None)
    S.collab_sign_out()
    assert cc._PINS == {}


def test_the_remembered_pins_and_names_have_a_lock_of_their_own():
    """They are written with the command lock let go (a fetch online): a writer waits for whoever holds their lock."""
    import threading
    done = threading.Event()
    with cc._MEMO_MU:
        t = threading.Thread(target=lambda: (cc._remember_name("h", "1" * 32, "Bolt"), cc._pin("h", "1" * 32, None, 3),
                                             done.set()), daemon=True)
        t.start()
        assert not done.wait(0.2)
    assert done.wait(5) and cc._NAMES[("h", "1" * 32)] == "Bolt" and cc._PINS[("h", "1" * 32, None)] == 3


def test_insertable_inside_a_batch_answers_from_this_computer(world):
    _more_documents(world)
    keep_store(BASE, part_states()[(BASE, 3)], 3, name="Base", project_id="p1")
    open_rig(world)
    S.collab_insertable()  # (online once: the organisations are known here)
    before = len(world.fake.requests)
    got = S.batch([{"name": "collab_insertable", "args": {}}])["results"][0]
    assert world.fake.requests[before:] == []  # (nothing asked of the server under the command lock)
    assert got["offline"] is False and got["here_only"] is True and "inside another command" in got["note"]
    assert [d["id"] for d in got["documents"]] == [BASE]


def test_insertable_goes_on_when_one_project_cannot_be_listed(world):
    _more_documents(world)
    open_rig(world)
    world.fake.fail["/api/projects/p2/documents"] = 403
    got = S.collab_insertable()
    assert {d["id"] for d in got["documents"]} == {BASE, SPARE, UNSEEN}
    assert [f["project"] for f in got["failed"]] == ["Arm"] and got["failed"][0]["error"]


def test_history_inside_a_batch_is_refused_without_asking_the_server(world):
    before = len(world.fake.requests)
    with pytest.raises(FAILS, match="cannot run inside a batch"):
        S.batch([{"name": "collab_history", "args": {"document_id": BRACKET}}])
    assert world.fake.requests[before:] == []


def test_fetching_under_the_command_lock_raises(world):
    with S.APP.lock:
        with pytest.raises(RuntimeError, match="network call under the command lock"):
            cc._fetch_online(SERVER, ST.StateCache(HOST), BRACKET, None, None)
    assert world.fake.requests == []


def _during_fetch(monkeypatch, doc, seq, action):
    """Run `action()` once, while the command lock is let go, when the state (doc, seq) is fetched."""
    real = A.fetch_for
    done = []

    def fetch_for(server, cache):
        inner = real(server, cache)

        def fetch(d, s):
            if (d, s) == (doc, seq) and not done:
                done.append(True)
                action()
            return inner(d, s)
        return fetch
    monkeypatch.setattr(A, "fetch_for", fetch_for)


def test_a_remote_change_and_another_command_during_the_fetch_stay_out_of_the_insert(world, monkeypatch):
    from collab_fakes import remote, settle
    _, asm, c = open_rig(world)
    bid = asm.component("Bracket-2").id
    seen = {}

    def meanwhile():
        other = threading.Thread(target=lambda: S.move_component("Base-1", position=[1, 0, 0]))
        other.start()  # (another command runs while the insert waits for the server)
        other.join(30)
        c.on_frame(remote(5, [{"op": "set", "path": ["components", bid, "fixed"], "value": True}]))
        seen["left"] = c.pump(wait=5)  # (the insert is in flight: the remote change waits)
        seen["fixed"] = asm.component("Bracket-2").fixed
    _during_fetch(monkeypatch, BRACKET, 2, meanwhile)
    out = S.insert_component(document_id=BRACKET, seq=2)
    assert seen == {"left": True, "fixed": False}
    commands = [f["command"] for f in world.net.changes(ASM)]
    assert commands == ["move_component", "insert_component"]
    insert = world.net.changes(ASM)[-1]
    assert [op["item"]["name"] for op in insert["ops"] if op["op"] == "insert"] == [out["component"]]
    assert all("fixed" not in (op.get("path") or []) for op in insert["ops"])  # (the remote change is not in it)
    settle(c)
    assert asm.component("Bracket-2").fixed is True and asm.component(out["component"]).ref["seq"] == 2


def test_insert_and_replace_refuse_a_state_that_uses_this_assembly(world):
    world.fake.doc("p1", "Outer", kind="assembly", doc_id=OUTER)
    world.fake.docs[OUTER]["seq"] = 2
    world.fake.states[(OUTER, 2)] = assembly_of((BASE, 3), (ASM, 4))
    _, asm, _ = open_rig(world)
    with pytest.raises(FAILS, match="uses this assembly"):
        S.insert_component(document_id=OUTER)
    with pytest.raises(FAILS, match="uses this assembly"):
        S.replace_component("Bracket-1", document_id=OUTER)
    assert [x.name for x in asm.components] == ["Base-1", "Bracket-1", "Bracket-2"]
    assert world.net.changes(ASM) == []


def test_insert_and_replace_into_an_assembly_closed_meanwhile_change_nothing(world, monkeypatch):
    _, asm, _ = open_rig(world)
    name = S.APP.active

    def close():
        with S.APP.lock:
            S.APP.documents.pop(name, None)
    _during_fetch(monkeypatch, BRACKET, 2, close)
    with pytest.raises(FAILS, match="closed meanwhile"):
        S.insert_component(document_id=BRACKET, seq=2)
    assert len(asm.components) == 3
    S.APP.documents[name] = asm
    S.APP.active = name
    world.fake.states[(BASE, 9)] = part_states()[(BASE, 3)]
    _during_fetch(monkeypatch, BASE, 9, close)
    with pytest.raises(FAILS, match="closed meanwhile"):
        S.replace_component("Bracket-1", document_id=BASE, seq=9)
    assert ref_of(asm, "Bracket-1") == {"document": BRACKET, "seq": 5}


def test_offline_a_newer_kept_state_wins_over_an_older_latest_pin(world):
    _, asm, _ = open_rig(world)
    assert S.collab_fetch_state(document_id=BASE)["seq"] == 3  # (the latest pin: 3)
    assert S.collab_fetch_state(document_id=BRACKET)["seq"] == 5  # (the latest pin: 5)
    keep_store(BASE, part_states()[(BASE, 3)], 7, name="Base", project_id="p1")  # (confirmed here since: 7)
    keep_store(BRACKET, part_states()[(BRACKET, 5)], 1, name="Bracket", project_id="p2")  # (an older store)
    world.fake.down = True
    assert S.collab_fetch_state(document_id=BASE)["seq"] == 7
    assert S.collab_fetch_state(document_id=BRACKET)["seq"] == 5
    out = S.insert_component(document_id=BASE)
    assert ref_of(asm, out["component"]) == {"document": BASE, "seq": 7}


class _Minting:
    def __init__(self, fail_enter=False, fail_exit=False):
        self.fail_enter, self.fail_exit = fail_enter, fail_exit

    def __enter__(self):
        if self.fail_enter:
            raise RuntimeError("minting failed")

    def __exit__(self, *exc):
        if self.fail_exit:
            raise RuntimeError("minting failed at the end")


@pytest.mark.parametrize("where", ["enter", "exit"])
def test_the_busy_count_never_sticks_when_the_hook_fails(world, monkeypatch, where):
    from collab_fakes import remote, settle
    _, asm, c = open_rig(world)
    bid = asm.component("Bracket-2").id
    monkeypatch.setattr(c, "mint", object())  # (the active part still uses a kept client id: before mints)
    monkeypatch.setattr(D.ids, "minting", lambda *a: _Minting(where == "enter", where == "exit"))
    with pytest.raises(Exception, match="minting failed"):
        S.move_component("Base-1", position=[1, 0, 0])
    assert c.busy == 0
    monkeypatch.setattr(c, "mint", None)
    c.on_frame(remote(5, [{"op": "set", "path": ["components", bid, "fixed"], "value": True}]))
    assert c.pump(wait=5) is False  # (nothing in flight: applied at once)
    settle(c)
    assert asm.component("Bracket-2").fixed is True


def test_a_component_is_named_after_its_document_when_the_state_has_no_name(world):
    """The server keeps a document's name on its row, not in its content (`name` is a per-user key): the component is
    named after the document, online, from an open part, inside a batch and offline."""
    for key in list(world.fake.states):
        world.fake.states[key].pop("name", None)
    _, asm, _ = open_rig(world)
    assert S.insert_component(document_id=BRACKET)["component"] == "Bracket-3"  # (from the document's row)
    assert S.insert_component(document_id=BRACKET, seq=2)["component"] == "Bracket-4"  # (an explicit seq)
    S.collab_fetch_state(document_id=BASE, seq=3)
    out = S.batch([{"name": "insert_component", "args": {"document_id": BASE, "seq": 3}}])
    assert out["results"][0]["component"] == "Base-2"  # (inside a batch: the name fetched before)
    world.net.on_attach = lambda client: world.net.connect(client.doc_id, welcome(3, content=wire(
        world.fake.states[(BASE, 3)])))
    S.collab_open(document_id=BASE)
    S.activate_document(name="Rig")
    assert S.insert_component(document_id=BASE)["component"] == "Base-3"  # (the open part's name)
    world.fake.down = True
    assert S.insert_component(document_id=BRACKET, seq=5)["component"] == "Bracket-5"  # (offline)
    assert [x.name for x in asm.components][-5:] == ["Bracket-3", "Bracket-4", "Base-2", "Base-3", "Bracket-5"]


# ------------------------------------------------------------------------- edit in context on a non-part


def _tabs():
    return list(S.APP.documents), S.APP.active


def test_edit_in_context_on_a_component_pinned_to_an_assembly_opens_nothing(world):
    _, asm, ac = open_rig(world)
    ac.resolved.kinds[BRACKET] = "assembly"  # (the server's kind; the state reads as a part)
    before = _tabs()
    with pytest.raises(FAILS, match="is not a part: open it with collab_open"):
        S.edit_in_context(component="Bracket-1")
    assert _tabs() == before and BRACKET not in D.CLIENTS


def test_a_non_part_open_before_stays_open(world):
    _, asm, ac = open_rig(world)
    S.collab_open(document_id=BRACKET)
    S.APP.active = next(n for n, d in S.APP.documents.items() if d is asm)
    ac.resolved.kinds[BRACKET] = "assembly"
    before = _tabs()
    with pytest.raises(FAILS, match="is not a part"):
        S.edit_in_context(component="Bracket-1")
    assert _tabs() == before and len(before[0]) == 2


@pytest.mark.parametrize("kind", [5, None, "PART", "", ["part"]])
def test_an_unknown_kind_is_checked_after_opening_and_a_new_tab_is_closed(world, kind):
    _, asm, ac = open_rig(world)
    ac.resolved.kinds[BRACKET] = kind
    world.fake.docs[BRACKET]["kind"] = "assembly"  # (what the opened document really is)
    world.fake.states[(BRACKET, 5)] = assembly_of((BASE, 3))
    before = _tabs()
    with pytest.raises(FAILS):
        S.edit_in_context(component="Bracket-1")
    assert _tabs()[0] == before[0] and S.APP.context is None
