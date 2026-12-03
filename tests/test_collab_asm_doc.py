"""Tests: the cloud assembly client (openswx/collab/asmdoc.py) with a fake network and a fake state fetch.

The assembly: Base-1 (fixed) and Bracket-1 with their Front planes coincident (Coincident1), and Bracket-2, a second
instance of the bracket's state, with its Right plane coincident to Bracket-1's (Coincident2): two part states. It
opens from the welcome; its components' states come from the fake fetch on the client's cache. The engine is the real
one (openswx-collab-core); frames are applied by `settle` (what the applier thread does).
"""
import contextlib
import copy
import functools
import time

import pytest

pytest.importorskip("openswx_collab_core")
pytest.importorskip("msgpack")

from openswx import session as S  # noqa: E402
from openswx.collab import asmdoc as A  # noqa: E402
from openswx.collab import backup  # noqa: E402
from openswx.collab import doc as D  # noqa: E402
from openswx.collab import resolve as R  # noqa: E402
from openswx.collab import states as ST  # noqa: E402
from openswx.core.assembly import AssemblyDocument, plane_ref  # noqa: E402
from openswx.core.document import DocumentError, PartDocument  # noqa: E402
from openswx.system import settings  # noqa: E402
from collab_fakes import HOST, SERVER, FakeNet, accepted, rejected, remote, settle, welcome, wire  # noqa: E402
from test_collab_doc import _home  # noqa: E402, F401 (a fresh home and sign-in for every test here too)

ASM = "a" * 32
BASE, BRACKET = "b" * 32, "c" * 32
META = {"name": "Rig", "kind": "assembly", "project_id": "p1", "role": "editor"}
PER_USER = {"rollback", "active_config", "display_state", "journal", "name", "next_id", "counters",
            "large_assembly_mode", "mate_counter", "active_alternate_position"}


# --------------------------------------------------------------------------------------------- the assembly


def _box(name, size):
    S.new_part(name)
    sk = S.create_sketch("Front")["sketch"]
    S.sketch_rectangle(sk, [0, 0], [size, size])
    S.extrude(sk, depth=size)
    return D.plain(S.APP.doc.to_dict())


@functools.cache
def _built():
    base, bracket = _box("Base", 10), _box("Bracket", 5)
    S.new_assembly("Rig")
    S.insert_component("Base")
    S.insert_component("Bracket", position=[20, 0, 0])
    S.insert_component("Bracket", position=[20, 30, 0])
    asm = S.APP.asm
    asm.add_mate("coincident", {"component": "Base-1", "plane": plane_ref("Front")},
                 {"component": "Bracket-1", "plane": plane_ref("Front")}, aligned=True)
    asm.add_mate("coincident", {"component": "Bracket-1", "plane": plane_ref("Right")},
                 {"component": "Bracket-2", "plane": plane_ref("Right")}, aligned=True)
    asm.component("Base-1").ref = {"document": BASE, "seq": 3}
    for n in ("Bracket-1", "Bracket-2"):
        asm.component(n).ref = {"document": BRACKET, "seq": 5}
    content = D.plain(asm.to_dict(cloud=True))
    content.pop("journal", None)
    S.APP.documents.clear()
    return content, {(BASE, 3): base, (BRACKET, 5): bracket}


def content():
    return copy.deepcopy(_built()[0])


def part_states():
    return copy.deepcopy(_built()[1])


def cid(doc, name):
    return doc.component(name).id


class Fetch:
    """The server's states: counts each fetch and whether the command lock was held then."""

    def __init__(self, states):
        self.states = states
        self.calls: list = []
        self.locked: list = []
        self.loading: list = []  # (the opening client's status()["loading"] at each fetch)
        self.down = False

    def __call__(self, doc, seq):
        self.locked.append(S.lock_held())
        opening = D.CLIENTS.get(ASM)
        self.loading.append(opening.status()["loading"] if opening is not None else None)
        self.calls.append((doc, seq))
        if self.down:
            raise ST.Offline("no network")
        got = self.states.get((doc, seq))
        if got is None:
            raise ST.Gone(doc)
        return copy.deepcopy(got), {}


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    R._ONCE.clear()
    A._TRIMMED.clear()
    yield


@pytest.fixture
def net():
    return FakeNet()


@pytest.fixture
def fetch(monkeypatch):
    f = Fetch(part_states())
    monkeypatch.setattr(A, "fetch_for", lambda server, cache: f)
    return f


@contextlib.contextmanager
def a_command():
    """As inside a command: the command lock held at depth 1 (session.unlocked lets it go)."""
    with S.APP.lock:
        S._TL.depth = 1
        try:
            yield
        finally:
            S._TL.depth = 0


def open_asm(net, cont=None, seq=4, doc_id=ASM, meta=META):
    cont = content() if cont is None else cont
    net.on_attach = lambda client: net.connect(client.doc_id, welcome(seq, content=wire(cont)))
    doc = D.DocClient.open(SERVER, doc_id, meta, network=net, timeout=5)
    S.APP.documents[doc.name] = doc
    S.APP.active = doc.name
    c = D.client_for(doc)
    settle(c)
    return doc, c


def auto_accept(net, start=5):
    seqs = iter(range(start, 10_000))
    net.answer = lambda m: accepted(m["change_id"], next(seqs)) if m["t"] == "change" else None


def paths(frame):
    return [tuple(op.get("path") or op.get("list")) for op in frame["ops"]]


# --------------------------------------------------------------------------------------------------- opening


def test_opening_resolves_the_tree_without_the_command_lock(net, fetch):
    with a_command():
        doc, c = open_asm(net)
    assert isinstance(c, A.AsmClient) and isinstance(doc, AssemblyDocument)
    assert sorted(set(fetch.calls)) == [(BASE, 3), (BRACKET, 5)] and not any(fetch.locked)
    assert fetch.loading and all(x is not None and x["total"] >= 2 for x in fetch.loading)
    assert [x.name for x in doc.components] == ["Base-1", "Bracket-1", "Bracket-2"]
    assert all(x.placeholder is None and x.doc().body is not None for x in doc.components)
    assert doc.summary()["bodies"] == 3 and doc.status["failing"] == []
    st = c.status()
    assert st["loading"] is None and st["kind"] == "assembly" and st["online"]
    assert c.tree == [[BASE, 3], [BRACKET, 5]] == c.store.read_meta()["tree"]
    assert c.store.read_meta()["kind"] == "assembly"


def test_a_state_that_cannot_be_had_is_a_placeholder(net, fetch):
    del fetch.states[(BRACKET, 5)]  # (404: not available to you)
    doc, c = open_asm(net)
    assert doc.component("Base-1").placeholder is None
    assert doc.component("Bracket-1").placeholder == doc.component("Bracket-2").placeholder == "no_access"
    assert "Coincident1" in doc.status["failing"]
    assert [cd["ref"] for cd in c._content()["components"]] == [cd["ref"] for cd in content()["components"]]


def test_the_tree_is_kept_while_open_and_after(net, fetch):
    doc, c = open_asm(net)
    assert {(BASE, 3), (BRACKET, 5)} <= ST.kept_states(HOST)
    c.store.write_meta(tree=None)  # (the open client's own tree is enough)
    assert {(BASE, 3), (BRACKET, 5)} <= ST.kept_states(HOST)
    c.store.write_meta(tree=c.tree)
    got = ST.from_store(HOST, ASM)  # (the open client's engine)
    assert got is not None and got[0] == 4
    assert [x["name"] for x in got[1]["components"]] == ["Base-1", "Bracket-1", "Bracket-2"]
    c.close()
    assert {(BASE, 3), (BRACKET, 5)} <= ST.kept_states(HOST)  # (now from the store's meta)


def test_the_first_assembly_client_trims_the_cache(net, fetch):
    cache = ST.StateCache(HOST)
    other = "d" * 32
    cache.put(other, 1, PartDocument("Old").to_dict(), {})
    settings.update({"state_cache_mb": 0})
    open_asm(net)
    assert not cache.has(other, 1)
    assert cache.has(BASE, 3) and cache.has(BRACKET, 5)  # (what this assembly uses)


def test_a_resolve_that_adds_much_trims_the_cache(net, fetch, monkeypatch):
    A._TRIMMED.add(HOST)  # (the start-up trim is done)
    cache = ST.StateCache(HOST)
    other = "d" * 32
    cache.put(other, 1, PartDocument("Old").to_dict(), {})
    settings.update({"state_cache_mb": 0})
    monkeypatch.setattr(R, "TRIM_AFTER", 0)
    open_asm(net)
    assert not cache.has(other, 1) and cache.has(BASE, 3) and cache.has(BRACKET, 5)


def test_a_hostile_chain_of_shared_subassemblies_is_bounded(net, fetch):
    width, chain = 10, [f"{n:032x}" for n in range(1, 17)]
    leaf = "e" * 32
    fetch.states[(leaf, 1)] = PartDocument("Leaf").to_dict()
    for i, d in enumerate(chain):  # (each level holds `width` components of the next: 10**15 expanded)
        below = (chain[i + 1], 1) if i + 1 < len(chain) else (leaf, 1)
        fetch.states[(d, 1)] = {"format": "openswx-assembly", "version": 1, "name": f"S{i}", "mates": [],
                                "components": [{"id": f"s{i}.{k}", "name": f"C{i}-{k}", "x": [0.0] * 6,
                                                "fixed": False, "ref": {"document": below[0], "seq": below[1]}}
                                               for k in range(width)]}
    top = content()
    top["mates"] = []
    top["components"] = [{"id": f"t.{k}", "name": f"T-{k}", "x": [0.0] * 6, "fixed": False,
                          "ref": {"document": chain[0], "seq": 1}} for k in range(width)]
    t0 = time.monotonic()
    doc, c = open_asm(net, top)
    assert time.monotonic() - t0 < 60

    def shown(part, memo):  # (components below, placeholders not counted)
        if id(part) in memo:
            return memo[id(part)]
        n = sum(1 + shown(x.get("part"), memo) for x in (part or {}).get("components") or []
                if isinstance(x, dict) and "~placeholder" not in x)
        memo[id(part)] = n
        return n

    memo: dict = {}
    total = sum(1 + shown(x.part, memo) for x in doc.components if x.placeholder is None)
    assert 0 < total <= A.MAX_EXPANDED
    assert any(x.placeholder == "no_access" for x in doc.components)
    assert A.bound_expansion({"components": []}) == {"components": []}


def test_the_expansion_bound_keeps_what_fits_in_order():
    leaf = PartDocument("Leaf").to_dict()
    sub = {"format": "openswx-assembly", "components": [{"name": "L-1", "part": leaf}, {"name": "L-2", "part": leaf}]}
    top = {"components": [{"name": f"S-{k}", "part": sub} for k in range(3)]}  # (9 in all)
    assert A.bound_expansion(top, 9) is top
    out = A.bound_expansion(top, 5)
    first, second, third = out["components"]
    assert first is top["components"][0]  # (3: fits whole)
    assert [x.get("~placeholder") for x in second["part"]["components"]] == [None, "no_access"]  # (2 more)
    assert third["~placeholder"] == "no_access"
    assert sub["components"][1].get("~placeholder") is None  # (the shared state is not changed)


# ------------------------------------------------------------------------------------------------ local changes


def test_a_local_move_sends_one_change_with_what_the_solve_moved(net, fetch):
    doc, c = open_asm(net)
    b1, b2 = cid(doc, "Bracket-1"), cid(doc, "Bracket-2")
    S.move_component("Bracket-1", position=[35, 0, 0])
    sent = net.changes(ASM)
    assert len(sent) == 1 and sent[0]["command"] == "move_component"
    assert sorted(paths(sent[0])) == sorted([("components", b1, "x"), ("components", b2, "x")])
    assert doc.component("Bracket-2").x[3] == pytest.approx(35)
    assert c.status()["pending"] == 1 and not doc.dirty


def test_adding_a_mate_reads_the_components_it_names(net, fetch):
    doc, c = open_asm(net)
    base, b1 = cid(doc, "Base-1"), cid(doc, "Bracket-1")
    S.add_mate("parallel", "Base-1/Top Plane", "Bracket-1/Top Plane")
    sent = net.changes(ASM)[-1]
    new = doc.mates[-1]["id"]
    assert [(op["op"], op["list"], op["item"]["id"]) for op in sent["ops"]] == [("insert", ["mates"], new)]
    assert sent["reads"] == [["components", base], ["components", b1]]


def test_a_remote_change_is_shown_as_given_and_sends_nothing_back(net, fetch):
    doc, c = open_asm(net)
    b1 = cid(doc, "Bracket-1")
    off = [0.0, 0.0, 0.0, 20.0, 0.0, 5.0]  # (off the Front plane: Coincident1 fails)
    c.on_frame(remote(5, [{"op": "set", "path": ["components", b1, "x"], "value": off}]))
    settle(c)
    assert doc.component("Bracket-1").x.tolist() == off
    mates = {m["name"]: m for m in doc.summary()["mates"]}
    assert mates["Coincident1"]["error"] and not mates["Coincident2"]["error"]
    S.call("large_assembly_mode", {"on": True})  # (a command that edits nothing shared)
    S.activate_display_state(None)
    assert net.changes(ASM) == [] and c.status()["pending"] == 0
    assert doc.component("Bracket-1").x.tolist() == off


def test_a_remote_change_keeps_my_view(net, fetch):
    doc, c = open_asm(net)
    auto_accept(net)
    S.add_configuration("Alt")
    S.save_display_state("Few", ["Bracket-2"])
    S.set_exploded(True)
    S.call("large_assembly_mode", {"on": True})
    settle(c)
    assert c.status()["pending"] == 0
    seq = c.seq
    b1, b2 = cid(doc, "Bracket-1"), cid(doc, "Bracket-2")
    moved = [0.0, 0.0, 0.0, 20.0, 40.0, 0.0]  # (Bracket-2 along Y: its mate still holds)
    c.on_frame(remote(seq + 1, [{"op": "set", "path": ["components", b2, "x"], "value": moved}]))
    settle(c)
    assert doc.component("Bracket-2").x.tolist() == moved
    assert doc.active_config == "Alt" and doc.display_state == "Few"
    assert doc.explode["active"] is True and doc.large_assembly_mode is True
    n = len(net.changes(ASM))
    S.move_component("Bracket-1", position=[20, 10, 0])  # (in its plane, along Y: Bracket-2 need not follow)
    sent = net.changes(ASM)[n:]
    assert len(sent) == 1
    assert paths(sent[0]) == [("components", b1, "x")]
    assert not any(p[0] in PER_USER or p[:2] == ("explode", "active") for p in paths(sent[0]))


def test_many_instances_rebuild_each_state_once(net, fetch, monkeypatch):
    docs = [f"{n:032x}" for n in range(100, 160)]
    for k, d in enumerate(docs):
        fetch.states[(d, 1)] = PartDocument(f"P{k}").to_dict()
    many = content()
    many["mates"] = []
    many["components"] = [{"id": f"m.{i}", "name": f"P{i % 60}-{i // 60 + 1}", "x": [0.0, 0.0, 0.0, 10.0 * i, 0.0, 0.0],
                           "fixed": i == 0, "ref": {"document": docs[i % 60], "seq": 1}} for i in range(300)]
    calls = []
    real = PartDocument.load_dict
    monkeypatch.setattr(PartDocument, "load_dict", lambda self, *a, **k: (calls.append(self.name), real(self, *a, **k))[1])
    doc, c = open_asm(net, many)
    doc.summary()  # (every component's document)
    assert len(calls) == 60
    c.on_frame(remote(5, [{"op": "set", "path": ["components", "m.7", "x"], "value": [0.0, 0.0, 0.0, 1.0, 2.0, 3.0]}]))
    settle(c)
    doc.summary()
    assert doc.component("P7-1").x.tolist() == [0.0, 0.0, 0.0, 1.0, 2.0, 3.0]
    assert len(calls) == 60


def test_a_refusal_rolls_back_without_fetching(net, fetch):
    doc, c = open_asm(net)
    before = doc.component("Bracket-1").x.tolist()
    fetched = len(fetch.calls)
    S.move_component("Bracket-1", position=[35, 0, 0])
    change = net.changes(ASM)[-1]
    c.on_frame(rejected(change["change_id"], "invalid", message="no"))
    settle(c)
    assert doc.component("Bracket-1").x.tolist() == before
    assert c.status()["pending"] == 0 and len(fetch.calls) == fetched
    assert all(x.placeholder is None for x in doc.components)


def test_reopening_offline_uses_the_store_and_the_cache(net, fetch):
    doc, c = open_asm(net)
    c.close()
    S.APP.documents.clear()
    fetch.down = True
    fetched = len(fetch.calls)
    offline = FakeNet()  # (never connects)
    again = D.DocClient.open(SERVER, ASM, META, network=offline, timeout=5)
    S.APP.documents[again.name] = again
    S.APP.active = again.name
    c2 = D.client_for(again)
    assert len(fetch.calls) == fetched  # (all in the cache: nothing asked)
    assert [x.name for x in again.components] == ["Base-1", "Bracket-1", "Bracket-2"]
    assert all(x.placeholder is None and x.doc().body is not None for x in again.components)
    S.move_component("Bracket-1", position=[35, 0, 0])
    assert c2.status()["pending"] == 1 and offline.changes(ASM) == []


def test_component_names_are_lock_targets(net, fetch):
    doc, c = open_asm(net)
    b1 = cid(doc, "Bracket-1")
    assert c.feature_target("Bracket-1") == ["components", b1]
    assert c.lock_target(f"components/{b1}") == "Bracket-1"
    assert c.feature_target("structure") == ["components"] and c.lock_target("components") == "structure"
    m = doc.mates[0]
    assert c.feature_target("Coincident1") == ["mates", m["id"]] and c.lock_target(["mates", m["id"]]) == "Coincident1"
    with pytest.raises(DocumentError):
        c.feature_target("Nothing-9")


def test_backups_skip_assemblies(net, fetch):
    doc, c = open_asm(net)
    assert c.backup_snapshot() is None and backup.save(c) is None
    assert backup.save_all() == []


def test_showing_an_alternate_position_sends_nothing(net, fetch):
    doc, c = open_asm(net)
    auto_accept(net)
    S.call("save_alternate_position", {"name": "Open"})
    n = len(net.changes(ASM))
    assert n == 1
    S.call("show_alternate_position", {"name": "Open"})
    S.set_exploded(True)
    assert len(net.changes(ASM)) == n
    assert doc.active_alternate_position == "Open" and doc.explode["active"] is True


def test_a_taken_component_name_is_given_the_next_free_one_with_its_references(net, fetch):
    doc, c = open_asm(net)
    with c.mu:
        live = c.engine.live()
    before = copy.deepcopy(live)
    theirs = copy.deepcopy(live["components"][2])  # (someone else's Bracket-3, confirmed first)
    theirs.update(id="u2.other.1", name="Bracket-3")
    live["components"].append(theirs)
    mine = {**copy.deepcopy(before["components"][2]), "id": "u1.mine.1", "name": "Bracket-3"}
    before["components"].append(mine)
    before["mates"].append({**copy.deepcopy(before["mates"][1]), "id": "u1.mine.2", "name": "Coincident3",
                            "b": {"component": "Bracket-3", "plane": plane_ref("Top")}})
    out = c._renamed(before, "components", "Bracket-3", live)
    assert [x["name"] for x in out["components"]] == ["Base-1", "Bracket-1", "Bracket-2", "Bracket-4"]
    assert out["mates"][-1]["b"]["component"] == "Bracket-4"  # (our mate follows our component)
    assert c._renamed(before, "features", "Nothing", live) is None
    assert c._written_vs(out, live) == {("components", "u1.mine.1"), ("mates", "u1.mine.2")}
