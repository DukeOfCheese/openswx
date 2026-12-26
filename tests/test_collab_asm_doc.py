"""Tests: the cloud assembly client (openswx/collab/asmdoc.py) with a fake network and a fake state fetch.

The assembly: Base-1 (fixed) and Bracket-1 with their Front planes coincident (Coincident1), and Bracket-2, a second
instance of the bracket's state, with its Right plane coincident to Bracket-1's (Coincident2): two part states. It
opens from the welcome; its components' states come from the fake fetch on the client's cache. The engine is the real
one (openswx-collab-core); frames are applied by `settle` (what the applier thread does).
"""
import contextlib
import copy
import functools
import threading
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
    yield f
    for c in list(D.CLIENTS.values()):  # (before the fake fetch goes: a thread of a client never outlives its test)
        c.close()


@contextlib.contextmanager
def a_command():
    """As inside a command: the command lock held at depth 1 (session.unlocked lets it go)."""
    with S.APP.lock:
        S._TL.depth = 1
        try:
            yield
        finally:
            S._TL.depth = 0


def open_asm(net, cont=None, seq=4, doc_id=ASM, meta=META, read_only=False):
    cont = content() if cont is None else cont
    net.on_attach = lambda client: net.connect(client.doc_id, welcome(seq, content=wire(cont), read_only=read_only))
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
    assert doc.component("Bracket-2").x[3] == pytest.approx(35, abs=0.05)  # (the solve followed; its last digits vary by platform)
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


# ----------------------------------------------------------------------------------------------- name clashes


def taken(change_id, name, list_name=None):
    """The server's `name_taken` refusal (with its `list`, as protocol 2 names it, unless None)."""
    import msgpack
    m = {"t": "change.rejected", "change_id": change_id, "code": "name_taken", "message": f"the name {name} is taken",
         "conflicts": []}
    if list_name is not None:
        m["list"] = list_name
    return msgpack.packb(m)


def two_parts():
    """The assembly with Base-1 and Bracket-1 only (Coincident1 between them)."""
    cont = content()
    cont["components"] = cont["components"][:2]
    cont["mates"] = cont["mates"][:1]
    return cont


def insert(list_name, item, seq, pos="zzzz"):
    return remote(seq, [{"op": "insert", "list": [list_name], "item": wire(item), "pos": pos}])


def stored_issues():
    from openswx.collab import issues
    return [r for r in issues.stored(HOST) if r["doc_id"] == ASM]


def test_name_taken_on_components_renames_and_rewrites_my_references(net, fetch):
    doc, c = open_asm(net, two_parts())
    S.component_pattern(["Bracket-1"], "linear", 2, spacing=40, direction=[0, 1, 0])  # (my Bracket-2)
    mine = doc.component("Bracket-2")
    S.add_mate("parallel", "Base-1/Top Plane", "Bracket-2/Top Plane")  # (my mate naming it)
    first = net.changes(ASM)[0]["change_id"]
    sent = len(net.changes(ASM))
    with c.mu:
        live = c.engine.live()
    theirs = {**copy.deepcopy(live["components"][1]), "id": "u2.carol.1", "name": "Bracket-2",
              "x": [0.0, 0.0, 0.0, 20.0, 80.0, 0.0]}
    their_mate = {**copy.deepcopy(live["mates"][0]), "id": "u2.carol.2", "name": "Coincident7",
                  "a": {"component": "Base-1", "plane": plane_ref("Front")},
                  "b": {"component": "Bracket-2", "plane": plane_ref("Front")}}
    c.on_frame(remote(5, [{"op": "insert", "list": ["components"], "item": wire(theirs), "pos": "zzzz"},
                          {"op": "insert", "list": ["mates"], "item": wire(their_mate), "pos": "zzzz"}]))
    c.on_frame(taken(first, "Bracket-2", "components"))
    settle(c)
    names = {x.id: x.name for x in doc.components}
    assert names["u2.carol.1"] == "Bracket-2" and names[mine.id] == "Bracket-3"
    mates = {m["id"]: m for m in doc.mates}
    assert mates["u2.carol.2"]["b"]["component"] == "Bracket-2"  # (theirs is not rewritten)
    ours = [m for m in doc.mates if m["type"] == "parallel"]
    assert [m["b"]["component"] for m in ours] == ["Bracket-3"]
    assert doc.component("Bracket-3").derived["feature"] == "LocalLPattern1"
    again = net.changes(ASM)[sent:]
    assert len(again) == 1 and again[0]["change_id"] != first
    inserted = [op["item"]["name"] for op in again[0]["ops"]
                if op.get("op") == "insert" and op["list"] == ["components"]]
    assert inserted == ["Bracket-3"]
    assert all(n["kind"] != "refused" for n in c.status()["notices"]) and stored_issues() == []
    assert c.status()["pending"] == 1


def test_name_taken_on_mates_renames_and_rewrites_mate_values(net, fetch):
    doc, c = open_asm(net)
    auto_accept(net)
    S.add_configuration("Alt")
    S.activate_configuration("Alt")
    settle(c)
    net.answer = None
    S.add_mate("distance", "Base-1/Right Plane", "Bracket-1/Right Plane", value=20)
    assert doc.mates[-1]["name"] == "Distance1"
    mine = doc.mates[-1]["id"]
    S.edit_mate("Distance1", value=25)  # (Alt's own value)
    assert doc.configurations["Alt"]["mate_values"] == {"Distance1": 25}
    added = net.changes(ASM)[-2]["change_id"]
    sent = len(net.changes(ASM))
    seq = c.seq
    theirs = {**copy.deepcopy(doc.mates[0]), "id": "u2.carol.3", "name": "Distance1", "type": "distance",
              "value": 0.0, "aligned": False}
    theirs.pop("_base", None)
    c.on_frame(insert("mates", theirs, seq + 1))
    c.on_frame(taken(added, "Distance1", "mates"))
    settle(c)
    names = {m["id"]: m["name"] for m in doc.mates}
    assert names["u2.carol.3"] == "Distance1" and names[mine] == "Distance2"
    assert doc.configurations["Alt"]["mate_values"] == {"Distance2": 25}
    assert len(net.changes(ASM)[sent:]) == 1 and stored_issues() == []


def test_name_taken_on_assembly_features(net, fetch):
    doc, c = open_asm(net)
    S.component_pattern(["Bracket-2"], "linear", 2, spacing=40, direction=[0, 1, 0])
    mine = next(f for f in doc.features if f["name"] == "LocalLPattern1")
    change = net.changes(ASM)[-1]["change_id"]
    sent = len(net.changes(ASM))
    theirs = {**copy.deepcopy(mine), "id": "u2.carol.4", "seeds": ["Bracket-1"]}
    c.on_frame(insert("features", theirs, 5))
    c.on_frame(taken(change, "LocalLPattern1", "features"))
    settle(c)
    names = {f["id"]: f["name"] for f in doc.features}
    assert names["u2.carol.4"] == "LocalLPattern1" and names[mine["id"]] == "LocalLPattern2"
    assert [x.derived["feature"] for x in doc.components if x.derived] == ["LocalLPattern2"]  # (my instance follows)
    assert len(net.changes(ASM)[sent:]) == 1 and stored_issues() == []


def test_a_name_taken_event_without_list_is_a_feature_clash(net, fetch):
    """Hostile: a refusal naming no list is a feature clash (the engine's fallback); one naming a list openswx does
    not have ("parts") is a refusal with its message: rolled back, a Sync issue, nothing sent again."""
    doc, c = open_asm(net)
    S.component_pattern(["Bracket-2"], "linear", 2, spacing=40, direction=[0, 1, 0])
    mine = next(f for f in doc.features if f["name"] == "LocalLPattern1")
    sent = len(net.changes(ASM))
    c.on_frame(taken(net.changes(ASM)[-1]["change_id"], "LocalLPattern1"))  # (no list; nothing clashes here)
    settle(c)
    assert {f["id"]: f["name"] for f in doc.features}[mine["id"]] == "LocalLPattern2"
    assert len(net.changes(ASM)[sent:]) == 1 and stored_issues() == []

    S.move_component("Bracket-1", position=[35, 0, 0])
    moved = net.changes(ASM)[-1]["change_id"]
    sent = len(net.changes(ASM))
    c.on_frame(taken(moved, "Bracket-1", "parts"))
    settle(c)
    assert doc.component("Bracket-1").x[3] == pytest.approx(20)  # (rolled back)
    assert net.changes(ASM)[sent:] == []
    [it] = stored_issues()
    assert it["kind"] == "refused" and "Bracket-1 is taken" in it["why"]
    assert c.status()["notices"][-1]["kind"] == "refused"


def test_a_refused_undo_that_restores_someone_elses_component_is_a_sync_issue(net, fetch):
    """The Known case, option (b): we remove Bob's Bracket-2 and undo that; Carol has since added a Bracket-2, so the
    undo is refused name_taken. Remade as a plain change it would carry Bob's id, which only an undo may bring back:
    it is not remade; it is rolled back and a Sync issue names the component."""
    cont = content()
    cont["components"][2]["id"] = bob = "u3.bob1234567.1"  # (Bob's: not an id this client made)
    doc, c = open_asm(net, cont)
    assert not bob.startswith(c.engine.client_id + ".")
    auto_accept(net)
    S.delete_component("Bracket-2")
    settle(c)
    net.answer = None
    S.undo()
    assert cid(doc, "Bracket-2") == bob
    undo = net.changes(ASM)[-1]
    assert undo.get("undo_of")
    sent = len(net.changes(ASM))
    carol = {**copy.deepcopy(next(x for x in cont["components"] if x["id"] == bob)), "id": "u2.carol.5",
             "x": [0.0, 0.0, 0.0, 60.0, 0.0, 0.0]}
    c.on_frame(insert("components", carol, c.seq + 1))
    c.on_frame(taken(undo["change_id"], "Bracket-2", "components"))
    settle(c)
    assert net.changes(ASM)[sent:] == []  # (no plain remake)
    assert c.status()["pending"] == 0
    assert [(x.id, x.name) for x in doc.components] == [(cid(doc, "Base-1"), "Base-1"),
                                                        (cid(doc, "Bracket-1"), "Bracket-1"),
                                                        ("u2.carol.5", "Bracket-2")]
    [it] = stored_issues()
    assert it["kind"] == "refused" and it["why"] == (
        "Your undo could not be applied because the name Bracket-2 is now taken by another component; it would have "
        "brought back the component Bracket-2, so nothing was brought back")
    note = c.status()["notices"][-1]
    assert note["kind"] == "refused" and note["issue"] == it["id"] and note["text"] == it["why"]
    from openswx.collab import issues
    assert issues._actions(it) == ["open", "dismiss"]  # (no Apply again: it would send Bob's id as a plain change)


def bobs(cont):
    """`cont` with Bracket-2 and Coincident2 made by Bob (ids this client did not make)."""
    cont["components"][2]["id"] = "u3.bob1234567.1"
    cont["mates"][1]["id"] = "u3.bob1234567.2"
    return cont


def test_a_refused_undo_on_a_mate_it_brings_back_is_a_sync_issue_too(net, fetch):
    """Removing Bob's Bracket-2 takes my Parallel1 (naming it) with it; the undo brings both back, and Carol has since
    added a Parallel1: the refusal is on the mate (mine), but a remake would still bring back Bob's component."""
    cont = bobs(content())
    doc, c = open_asm(net, cont)
    auto_accept(net)
    S.add_mate("parallel", "Base-1/Top Plane", "Bracket-2/Top Plane")
    mine = doc.mates[-1]
    assert mine["name"] == "Parallel1" and mine["id"].startswith(c.engine.client_id + ".")
    S.delete_component("Bracket-2")
    settle(c)
    assert "Parallel1" not in [m["name"] for m in doc.mates]
    net.answer = None
    S.undo()
    assert "Parallel1" in [m["name"] for m in doc.mates] and cid(doc, "Bracket-2") == "u3.bob1234567.1"
    undo = net.changes(ASM)[-1]
    sent = len(net.changes(ASM))
    carol = {**copy.deepcopy(mine), "id": "u2.carol.6", "b": {"component": "Bracket-1", "plane": plane_ref("Top")}}
    c.on_frame(insert("mates", carol, c.seq + 1))
    c.on_frame(taken(undo["change_id"], "Parallel1", "mates"))
    settle(c)
    assert net.changes(ASM)[sent:] == [] and c.status()["pending"] == 0  # (no plain remake)
    assert [x.name for x in doc.components] == ["Base-1", "Bracket-1"]
    assert [(m["id"], m["name"]) for m in doc.mates if m["name"] == "Parallel1"] == [("u2.carol.6", "Parallel1")]
    [it] = stored_issues()
    assert it["why"] == ("Your undo could not be applied because the name Parallel1 is now taken by another mate; it "
                         "would have brought back the component Bracket-2, so nothing was brought back")


def test_a_change_rolled_back_with_a_refused_undo_is_not_remade_either(net, fetch):
    """My mate naming the component the undo brought back depends on the undo: both are rolled back, neither is made
    again as a plain change."""
    doc, c = open_asm(net, bobs(content()))
    auto_accept(net)
    S.delete_component("Bracket-2")
    settle(c)
    net.answer = None
    S.undo()
    undo = net.changes(ASM)[-1]
    S.add_mate("parallel", "Base-1/Top Plane", "Bracket-2/Top Plane")  # (reads Bob's Bracket-2: depends on the undo)
    assert undo["change_id"] in net.changes(ASM)[-1].get("depends", [])
    sent = len(net.changes(ASM))
    carol = {**copy.deepcopy(next(x for x in bobs(content())["components"] if x["name"] == "Bracket-2")),
             "id": "u2.carol.7"}
    c.on_frame(insert("components", carol, c.seq + 1))
    c.on_frame(taken(undo["change_id"], "Bracket-2", "components"))
    settle(c)
    assert net.changes(ASM)[sent:] == [] and c.status()["pending"] == 0
    assert "Parallel1" not in [m["name"] for m in doc.mates]
    assert [x.id for x in doc.components if x.name == "Bracket-2"] == ["u2.carol.7"]
    [it] = stored_issues()
    assert "the component Bracket-2" in it["why"]


def test_an_undo_rolled_back_after_the_refused_change_is_found_too(net, fetch):
    """The undo need not be the refused change: one rolled back with it (in any place) that brought back another
    client's item is enough; with no undo among them, a missing foreign item is not looked for."""
    doc, c = open_asm(net, bobs(content()))
    with c.mu:
        before = c.engine.live()
    live = copy.deepcopy(before)
    live["components"] = live["components"][:2]  # (Bob's Bracket-2 is not there after the rollback)
    rolled = [{"change_id": "x1", "command": "add_mate", "offline": False, "at_ms": 1},
              {"change_id": "x2", "command": "undo", "offline": False, "at_ms": 2}]
    ev = {"kind": "name_taken", "list": "mates", "name": "Parallel1", "rolled_back": rolled, "before": before}
    where, item = c._restored_foreign(ev, "mates", live)
    assert where == "components" and item["id"] == "u3.bob1234567.1"
    assert c._restored_foreign({**ev, "rolled_back": rolled[:1]}, "mates", live) is None
    assert c._restored_foreign({**ev, "rolled_back": [{**rolled[1], "command": "redo"}]}, "mates", live) is not None
    assert c._restored_foreign(ev, "mates", before) is None  # (all of them still there)


# ------------------------------------------------------------------------------------------------- Apply again


def refuse_move(net, c, doc):
    """Ada moved Bracket-1 first; our move is refused stale and undone."""
    b1 = cid(doc, "Bracket-1")
    S.move_component("Bracket-1", position=[20, 10, 0])
    change = net.changes(ASM)[-1]["change_id"]
    c.on_frame(remote(5, [{"op": "set", "path": ["components", b1, "x"], "value": [0.0, 0.0, 0.0, 20.0, 5.0, 0.0]}]))
    c.on_frame(rejected(change, "stale", [{"path": ["components", b1, "x"], "seq": 5, "by": "u2.zyxwvuts99",
                                           "kind": "written"}]))
    settle(c)
    return b1


def test_apply_again_after_the_component_was_removed_says_so(net, fetch):
    doc, c = open_asm(net)
    b1 = refuse_move(net, c, doc)
    [it] = stored_issues()
    c.on_frame(remote(6, [{"op": "remove", "list": ["components"], "id": b1}]))
    settle(c)
    from openswx.collab import issues
    base, yours = issues.versions(HOST, it["id"])
    names = [x.name for x in doc.components]
    sent = len(net.changes(ASM))
    with pytest.raises(DocumentError, match="cannot be applied again: what it changed is no longer in Rig"):
        c.apply_again(base, yours)
    assert [x.name for x in doc.components] == names and net.changes(ASM)[sent:] == []
    assert c.status()["pending"] == 0


def test_apply_again_makes_the_move_again_as_one_change(net, fetch):
    doc, c = open_asm(net)
    b1 = refuse_move(net, c, doc)
    [it] = stored_issues()
    from openswx.collab import issues
    base, yours = issues.versions(HOST, it["id"])
    sent = len(net.changes(ASM))
    out = c.apply_again(base, yours)
    assert out["applied"] and out["changed"] and out["pending"] == 1
    assert doc.component("Bracket-1").x[4] == pytest.approx(10)
    [change] = net.changes(ASM)[sent:]
    assert change["command"] == "apply again" and ("components", b1, "x") in paths(change)
    assert all(x.placeholder is None for x in doc.components)


# --------------------------------------------------------------------------------------- view only, sync state


def test_view_only_for_a_newer_part_inside_a_subassembly(net, fetch):
    """Review Focus 3: a part state of a newer format two levels down makes the assembly view only."""
    from openswx.exchange import migrate
    sub, leaf = "e" * 32, "f" * 32
    newer = part_states()[(BASE, 3)]
    newer["version"] = migrate.CURRENT["openswx-part"] + 1
    fetch.states[(leaf, 1)] = newer
    fetch.states[(sub, 1)] = {"format": "openswx-assembly", "version": 1, "name": "Sub", "mates": [],
                              "components": [{"id": "s.1", "name": "Leaf-1", "x": [0.0] * 6, "fixed": True,
                                              "ref": {"document": leaf, "seq": 1}}]}
    cont = content()
    cont["components"].append({"id": "t.sub", "name": "Sub-1", "x": [0.0, 0.0, 0.0, 0.0, 50.0, 0.0], "fixed": False,
                               "ref": {"document": sub, "seq": 1}})
    doc, c = open_asm(net, cont)
    vo = c.view_only()
    assert vo == {"reason": "newer_parts", "message": S.VIEW_ONLY_WORDS["newer_parts"]}
    assert S.VIEW_ONLY_WORDS["newer_parts"] == "Contains a part made with a newer openswx: update to edit"
    with pytest.raises(S.CommandError, match="Contains a part made with a newer openswx: update to edit"):
        S.move_component("Bracket-1", position=[35, 0, 0])
    assert net.changes(ASM) == [] and c.status()["sync_state"] == "View only"


def test_viewer_banner_says_assembly(net, fetch):
    doc, c = open_asm(net, meta={**META, "role": "viewer"}, read_only=True)
    assert S.VIEW_ONLY_WORDS["viewer_assembly"] == "You can view this assembly. Ask a project owner for edit access."
    assert c.view_only() == {"reason": "viewer", "message": S.VIEW_ONLY_WORDS["viewer_assembly"]}
    S.call("show_alternate_position", {"name": None})  # (this user's own view: allowed)
    S.set_exploded(True)
    with pytest.raises(S.CommandError, match="view only"):
        S.set_exploded(False, clear=True)  # (deletes the explode steps: an edit)
    with pytest.raises(S.CommandError, match="You can view this assembly"):
        S.move_component("Bracket-1", position=[35, 0, 0])
    assert net.changes(ASM) == []


def test_partly_on_this_computer(net, fetch):
    """Review Focus 5: a state shown is not on this computer (offline when it was needed): Partly on this computer;
    once it is fetched, Up to date."""
    from openswx.collab import syncstate
    fetch.down = True
    doc, c = open_asm(net)
    assert doc.component("Bracket-1").placeholder == "not_here"
    assert syncstate.PARTLY == "Partly on this computer"
    assert c.sync_status()["sync_state"] == "Partly on this computer" == c.status()["sync_state"]
    fetch.down = False
    c._ready()
    c._reload()
    assert all(x.placeholder is None for x in doc.components)
    assert c.sync_status()["sync_state"] == "Up to date"


def test_the_sync_state_order_puts_partly_after_not_here():
    from openswx.collab import syncstate as SS
    assert SS.word(partly=True) == SS.PARTLY
    assert SS.word(partly=True, view_only=True) == SS.PARTLY
    assert SS.word(partly=True, here=False) == SS.NOT_HERE
    assert SS.word(partly=True, issues=1) == SS.SYNC_ISSUE
    assert SS.word(partly=True, pending=2) == SS.PARTLY
    assert SS.word() == SS.UP_TO_DATE


# --------------------------------------------------------------------------------------- carried from Task 5


def test_a_refused_assembly_change_is_a_sync_issue(net, fetch):
    doc, c = open_asm(net)
    refuse_move(net, c, doc)
    [it] = stored_issues()
    assert it["kind"] == "refused" and it["why"] == "Ada changed Bracket-1 first; your change was undone"
    assert c.status()["sync_state"] == "Sync issue"


def test_client_class_refuses_an_unknown_kind():
    assert D.client_class("assembly") is A.AsmClient and D.client_class("part") is D.DocClient
    for bad in ("drawing", "", None, "Assembly"):
        with pytest.raises(DocumentError, match="cannot open a cloud document of kind"):
            D.client_class(bad)


def test_messages_shown_for_an_assembly_say_assembly(net, fetch):
    """The words that name the kind of document (DocClient.NOUN) say "assembly": view only, refusals, notices and
    Sync issues."""
    doc, c = open_asm(net)
    # refusals
    with pytest.raises(DocumentError, match="nothing of yours to undo in this cloud assembly"):
        c.undo_redo("undo")
    with pytest.raises(DocumentError, match="nothing to redo in this cloud assembly"):
        c.undo_redo("redo")
    c.diverged = True
    with pytest.raises(DocumentError, match="the cloud assembly Rig was out of date; it was brought up to date"):
        c._local("move_component")
    with S.APP.lock:  # (as a command would: the applier closes an open assembly it finds gone from the documents)
        del S.APP.documents[doc.name]
        try:
            with pytest.raises(DocumentError, match="this cloud assembly is not open here"):
                c.apply_again({}, {"x": 1})
        finally:
            S.APP.documents[doc.name] = doc
    # notices
    c._upgrade_refused({"code": "invalid", "message": "no"})
    assert c.status()["notices"][-1]["text"] == ("The server refused to update this assembly to the assembly format of "
                                                 "this openswx (no); it stays view only")
    # Sync issues: what was refused is named as a component
    refuse_move(net, c, doc)
    assert stored_issues()[-1]["why"] == "Ada changed Bracket-1 first; your change was undone"
    # view only
    c.read_only, c.read_only_reason = True, None
    assert c.view_only()["message"] == "View only: the collaboration server lets you only look at this assembly."
    with pytest.raises(DocumentError, match="this cloud assembly is read-only for you"):
        c.revert(3)
    c.role = "viewer"
    assert c.view_only()["message"] == "You can view this assembly. Ask a project owner for edit access."
    with pytest.raises(S.CommandError, match="Rig is view only: You can view this assembly"):
        S.move_component("Bracket-1", position=[35, 0, 0])
    c._gone()
    assert c.status()["notices"][-1]["text"].startswith("This cloud assembly was deleted or you no longer have access")


def test_apply_again_on_a_view_only_assembly_is_refused(net, fetch):
    doc, c = open_asm(net)
    refuse_move(net, c, doc)
    [it] = stored_issues()
    from openswx.collab import issues
    base, yours = issues.versions(HOST, it["id"])
    net.drop(ASM)
    net.connect(ASM, welcome(c.seq, changes=[], read_only=True))
    settle(c)
    with pytest.raises(DocumentError, match="view only"):
        c.apply_again(base, yours)
    assert doc.component("Bracket-1").x[4] == pytest.approx(5) and c.status()["pending"] == 0


def test_every_component_on_a_state_that_cannot_be_read_is_a_placeholder_at_once(net, fetch):
    """Bracket-1 and Bracket-2 share one state, and its content is garbage: both are "no_access" placeholders as
    soon as the assembly is shown (no document asked for first); the other component is shown; nothing is sent."""
    fetch.states[(BRACKET, 5)] = {"format": "openswx-part", "version": 1, "name": "J", "features": [{"type": 5}],
                                  "configurations": "x"}
    doc, c = open_asm(net)
    by = {x.name: x for x in doc.components}
    assert by["Bracket-1"].placeholder == by["Bracket-2"].placeholder == "no_access"
    assert by["Base-1"].placeholder is None and by["Base-1"].doc().body is not None
    doc.summary()
    assert net.changes(ASM) == []
    assert [x["ref"] for x in c._content()["components"]] == [x["ref"] for x in content()["components"]]


def test_the_state_cache_removed_under_an_open_assembly(net, fetch):
    """Review Focus 5: the state cache folder deleted while the assembly is open: nothing fails (what is shown stays,
    a remote change is shown from memory). Opened again offline: its parts are "Not on this computer" placeholders
    and the assembly is "Partly on this computer". Opened again online: the states come back."""
    import shutil
    doc, c = open_asm(net)
    shutil.rmtree(ST.StateCache(HOST).root)
    b1 = cid(doc, "Bracket-1")
    c.on_frame(remote(5, [{"op": "set", "path": ["components", b1, "x"], "value": [0.0, 0.0, 0.0, 20.0, 5.0, 0.0]}]))
    settle(c)
    assert doc.component("Bracket-1").x[4] == pytest.approx(5)
    assert all(x.placeholder is None for x in doc.components) and c.sync_status()["sync_state"] == "Up to date"
    c.close()
    S.APP.documents.clear()

    fetch.down = True
    offline = FakeNet()  # (never connects: opened from the store)
    again = D.DocClient.open(SERVER, ASM, META, network=offline, timeout=5)
    S.APP.documents[again.name] = again
    c2 = D.client_for(again)
    assert [x.placeholder for x in again.components] == ["not_here"] * 3
    assert c2.sync_status()["sync_state"] == "Partly on this computer"
    c2.close()
    S.APP.documents.clear()

    fetch.down = False
    doc3, c3 = open_asm(net, seq=5)
    assert all(x.placeholder is None and x.doc().body is not None for x in doc3.components)
    assert c3.sync_status()["sync_state"] == "Up to date"


def test_opening_inside_a_command_that_keeps_the_lock_uses_the_cache_only(net, fetch, monkeypatch):
    """Inside a command nested in another (session.unlocked cannot let go of the lock), states come from the cache
    only: nothing is fetched, the rest are placeholders; a refill (a remote change) fetches nothing either. The
    welcome of that open (the store had the document: it came after the open) starts the thread that fetches what
    was not here, off the lock: it is held at its first fetch until the command is over, then shows Base-1."""
    doc, c = open_asm(net)
    c.close()
    S.APP.documents.clear()
    ST.StateCache(HOST).drop(BASE)
    fetched = len(fetch.calls)
    gate = threading.Event()
    looked: list = []  # (each resolve's thread and whether it held the command lock, recorded before any wait)

    def held(server, cache):
        me = threading.current_thread()
        looked.append((me.name, S.lock_held()))
        if me.name == "openswx-collab-states":  # (only the refetch thread waits; a resolve elsewhere is seen at once)
            assert gate.wait(10)
        return fetch
    monkeypatch.setattr(A, "fetch_for", held)
    with S.APP.lock:
        S._TL.depth = 2
        try:
            doc, c = open_asm(net)
            assert doc.component("Bracket-1").placeholder is None and doc.component("Base-1").placeholder == "not_here"
            b1 = cid(doc, "Bracket-1")
            c.on_frame(remote(5, [{"op": "set", "path": ["components", b1, "x"],
                                   "value": [0.0, 0.0, 0.0, 20.0, 5.0, 0.0]}]))
            settle(c)
            assert doc.component("Bracket-1").x[4] == pytest.approx(5)
            assert doc.component("Base-1").placeholder == "not_here"
            assert len(fetch.calls) == fetched
            assert all(name == "openswx-collab-states" and not locked for name, locked in looked), looked
        finally:
            S._TL.depth = 0
            gate.set()  # (the command is over: the held fetch goes on)
    t = c._refetch_thread
    assert t is not None
    t.join(10)
    assert not t.is_alive()
    assert fetch.calls[fetched:] == [(BASE, 3)] and not any(fetch.locked[fetched:])
    settle(c)
    assert doc.component("Base-1").placeholder is None


def test_a_hostile_remote_frame_and_answer_write_nothing_back(net, fetch):
    """A remote change with a bad `x` and a bad `ref`, and a state fetched as garbage: no exception, the components
    concerned are unplaced or placeholders, and the next local command writes none of it back."""
    junk, junk2 = "9" * 32, "8" * 32
    fetch.states[(junk, 1)] = {"features": "nonsense", "bodies": [1, {"x": None}], "format": 7}
    fetch.states[(junk2, 1)] = {"format": "openswx-part", "version": 1, "name": "J", "features": [{"type": 5}],
                                "configurations": "x"}
    doc, c = open_asm(net)
    b1, b2 = cid(doc, "Bracket-1"), cid(doc, "Bracket-2")
    base = cid(doc, "Base-1")
    c.on_frame(remote(5, [{"op": "set", "path": ["components", b1, "x"], "value": ["a", 1, None]},
                          {"op": "set", "path": ["components", b2, "ref"], "value": {"document": "../x", "seq": -1}}]))
    settle(c)
    assert doc.component("Bracket-1").unplaced and doc.component("Bracket-2").placeholder == "no_access"
    c._resolve([(junk, 1), (junk2, 1)])  # (what fetching a new pin does)
    c.on_frame(remote(6, [{"op": "set", "path": ["components", base, "ref"], "value": {"document": junk, "seq": 1}}]))
    settle(c)
    doc.summary()
    assert doc.component("Base-1").placeholder == "no_access"
    c.on_frame(remote(7, [{"op": "set", "path": ["components", base, "ref"], "value": {"document": junk2, "seq": 1}}]))
    settle(c)
    doc.summary()
    assert doc.component("Base-1").placeholder == "no_access"
    S.save_display_state("Few", ["Bracket-2"])  # (a local command)
    theirs = {("components", b1, "x"), ("components", b2, "ref"), ("components", base, "ref")}
    for change in net.changes(ASM):
        assert not theirs & set(paths(change))
    with c.mu:
        live = c.engine.live()
    by_id = {x["id"]: x for x in live["components"]}
    assert by_id[b1]["x"] == ["a", 1, None] and by_id[b2]["ref"] == {"document": "../x", "seq": -1}


# ------------------------------------------------------------------------- states pinned by a frame (the network's prefetch)

NEW = "7" * 32


def repin_frame(seq, comp, doc, state=1):
    return remote(seq, [{"op": "set", "path": ["components", comp, "ref"], "value": {"document": doc, "seq": state}}])


def arrive(c, frame):
    """What the network thread does with a frame, then the applier."""
    from openswx_collab_core import decode_server
    c.prefetch_states(decode_server(frame))
    c.on_frame(frame)
    settle(c)


def test_a_remote_repin_fetches_the_new_state_before_it_is_shown(net, fetch):
    fetch.states[(NEW, 1)] = _box_state("Taller", 8)
    doc, c = open_asm(net)
    b1 = cid(doc, "Bracket-1")
    asked = len(fetch.calls)
    arrive(c, repin_frame(5, b1, NEW))
    assert fetch.calls[asked:] == [(NEW, 1)] and not any(fetch.locked)
    assert doc.component("Bracket-1").placeholder is None and doc.component("Bracket-1").part["name"] == "Taller"
    assert net.changes(ASM) == []


def test_a_remote_repin_by_field_fetches_the_new_state_before_it_is_shown(net, fetch):
    """An update or a replace re-pins by field (`ref/seq`, and `ref/document` when the document changes, as
    collab_update and replace_component send them): the state is fetched as for a whole `ref`, the document taken
    from the same change or else from the component as it is."""
    fetch.states[(BRACKET, 9)] = _box_state("Taller", 8)
    fetch.states[(NEW, 2)] = _box_state("Wider", 9)
    doc, c = open_asm(net)
    b1, b2 = cid(doc, "Bracket-1"), cid(doc, "Bracket-2")
    asked = len(fetch.calls)
    arrive(c, remote(5, [{"op": "set", "path": ["components", b1, "ref", "seq"], "value": 9},
                         {"op": "set", "path": ["components", b2, "ref", "document"], "value": NEW},
                         {"op": "set", "path": ["components", b2, "ref", "seq"], "value": 2}]))
    assert sorted(set(fetch.calls[asked:])) == sorted([(BRACKET, 9), (NEW, 2)]) and not any(fetch.locked)
    assert doc.component("Bracket-1").placeholder is None and doc.component("Bracket-1").part["name"] == "Taller"
    assert doc.component("Bracket-2").placeholder is None and doc.component("Bracket-2").part["name"] == "Wider"
    assert c.not_here == set() and net.changes(ASM) == []


def _box_state(name, size):
    S.new_part(name)
    sk = S.create_sketch("Front")["sketch"]
    S.sketch_rectangle(sk, [0, 0], [size, size])
    S.extrude(sk, depth=size)
    out = D.plain(S.APP.doc.to_dict())
    S.APP.documents.clear()
    return out


def test_a_remote_repin_to_a_state_that_404s_is_a_placeholder(net, fetch, monkeypatch):
    doc, c = open_asm(net)
    auto_accept(net)
    b1 = cid(doc, "Bracket-1")
    arrive(c, repin_frame(5, b1, NEW))  # (nothing at NEW: 404)
    got = doc.component("Bracket-1")
    assert got.placeholder == "no_access" and got.part["name"] == "Not available"
    assert A.asmform.WHY["no_access"] == "This part is not available to you"
    assert doc.component("Bracket-2").placeholder is None
    assert "Coincident1" in doc.status["failing"] and {m["name"] for m in doc.summary()["mates"]} >= {
        "Coincident1", "Coincident2"}
    assert c.not_here == set()
    n = len(net.changes(ASM))
    S.move_component("Bracket-1", position=[20, 10, 0])
    with monkeypatch.context() as m:  # (no rename command yet: a throwaway one, gone however the test ends)
        m.setattr(S, "COMMANDS", dict(S.COMMANDS))
        rename = S.command()(lambda old, new: setattr(S.APP.asm.component(old), "name", new))
    rename("Bracket-1", "Arm")
    S.delete_component("Arm")
    sent = net.changes(ASM)[n:]
    assert len(sent) == 3 and ("components", b1, "x") in paths(sent[0])
    assert ("components", b1, "name") in paths(sent[1]) and sent[2]["ops"][0]["op"] == "remove"


def test_a_frame_with_thousands_of_refs_fetches_at_most_4096(net, fetch):
    doc, c = open_asm(net)
    b1 = cid(doc, "Bracket-1")
    ops = [{"op": "set", "path": ["components", b1, "ref"], "value": {"document": f"{n:032x}", "seq": 1}}
           for n in range(0x1000, 0x1000 + 6000)]
    asked = len(fetch.calls)
    from openswx_collab_core import decode_server
    c.prefetch_states(decode_server(remote(5, ops)))
    assert len(fetch.calls) - asked == A.asmform.MAX_STATES
    assert len(c.gone) <= A.asmform.MAX_STATES


def test_bad_refs_in_a_frame_are_not_fetched(net, fetch):
    doc, c = open_asm(net)
    b1 = cid(doc, "Bracket-1")
    bad = [{"document": "../etc", "seq": 1}, {"document": NEW, "seq": -1}, {"document": NEW, "seq": "1"},
           {"document": 5, "seq": 1}, {"document": NEW}, "x", None, {"document": NEW, "seq": 2 ** 63}]
    asked = len(fetch.calls)
    msg = {"t": "change", "ops": [{"op": "set", "path": ["components", b1, "ref"], "value": v} for v in bad]}
    c.prefetch_states(msg)  # (the wire already refuses most of these: this is the second line)
    c.prefetch_states({"t": "welcome", "content": {"ref": {"document": NEW, "seq": True}, "x": [{"ref": "../"}]}})
    assert fetch.calls[asked:] == [] and c.gone == {}


def test_a_reconnect_fetches_the_states_that_were_not_here_without_reopening(net, fetch):
    """Opened with a state offline ("Partly on this computer"); the connection comes back (a welcome with nothing
    new in it): the state is fetched off the lock and shown, with no reopen."""
    fetch.down = True
    doc, c = open_asm(net)
    assert doc.component("Bracket-1").placeholder == "not_here" and c.sync_status()["sync_state"] == (
        "Partly on this computer")
    fetch.down = False
    net.drop(ASM)
    asked = len(fetch.calls)
    net.connect(ASM, welcome(4))
    settle(c)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and not all(x.placeholder is None for x in doc.components):
        time.sleep(0.02)
        settle(c)
    assert all(x.placeholder is None and x.doc().body is not None for x in doc.components)
    assert c.sync_status()["sync_state"] == "Up to date" and not any(fetch.locked)
    assert sorted(set(fetch.calls[asked:])) == [(BASE, 3), (BRACKET, 5)]
    assert net.changes(ASM) == [] and c.status()["pending"] == 0


def test_only_real_404s_are_remembered_not_the_cut_offs(net, fetch, monkeypatch):
    """`resolve` reports "no_access" for a state past the count limit without asking the server: that depends on the
    tree it was met in, so it is not kept for the process (only what the server answered 404 for is)."""
    a, b, cut, gone = "1" * 32, "2" * 32, "3" * 32, "4" * 32
    fetch.states[(a, 1)] = fetch.states[(b, 1)] = PartDocument("P").to_dict()
    doc, c = open_asm(net)
    monkeypatch.setattr(A.asmform, "MAX_STATES", 2)
    monkeypatch.setattr(A.asmform, "refs_in", lambda msg: [(a, 1), (b, 1), (cut, 1)])
    asked = len(fetch.calls)
    c.prefetch_states({})
    assert (cut, 1) not in [k for k in fetch.calls[asked:]] and c.gone == {}
    monkeypatch.setattr(A.asmform, "refs_in", lambda msg: [(gone, 1)])
    c.prefetch_states({})  # (a real 404)
    assert c.gone == {(gone, 1): "no_access"}


def test_a_welcome_during_a_refetch_runs_it_once_more(net, fetch):
    doc, c = open_asm(net)
    c.not_here = {(BASE, 3)}
    calls, gate = [], threading.Event()

    def slow(refs, adopt=True):
        calls.append(adopt)
        gate.wait(5)

    c._resolve = slow
    c._after_receive({"events": [{"kind": "welcome"}], "apply": [], "other": None, "send": []})
    deadline = time.monotonic() + 5
    while not calls and time.monotonic() < deadline:
        time.sleep(0.01)
    c._after_receive({"events": [{"kind": "welcome"}], "apply": [], "other": None, "send": []})
    assert c._refetch_again and calls == [False]
    gate.set()
    deadline = time.monotonic() + 5
    while (c._refetching or len(calls) < 2) and time.monotonic() < deadline:
        time.sleep(0.01)
    assert calls == [False, False] and not c._refetching and not c.loading


def test_close_stops_the_refetch_thread_and_it_touches_nothing_after(net, fetch):
    doc, c = open_asm(net)
    c.not_here = {(BASE, 3)}
    gate, entered = threading.Event(), threading.Event()

    def slow(refs, adopt=True):
        entered.set()
        gate.wait(5)
        return R.Resolved(states={(BASE, 3): {}})

    c._resolve = slow
    c._after_receive({"events": [{"kind": "welcome"}], "apply": [], "other": None, "send": []})
    assert entered.wait(5)
    t = c._refetch_thread
    threading.Timer(0.2, gate.set).start()  # (the fetch finishes after the close began)
    c.close()
    assert not t.is_alive() and c._fresh is None and not c._reload_due and not c._refetching


# --------------------------------------------------------------- frames through the real network (welcome, catch-up)


def _through_network(client, frame, conns=None):
    """What the real network does with a frame before the client has it (`Network._incoming`), on an open socket;
    then the frame to the client. `conns` gets the connection (a test stops its retries with `conn.stopped`)."""
    import asyncio
    from openswx.collab import net as N
    conn = N._Conn(client)
    conn.live, conn.ws = True, object()
    if conns is not None:
        conns.append(conn)
    network = N.Network(first_delay=0.05, max_delay=0.1)
    got = asyncio.run(network._incoming(conn, frame))
    if got is not None:
        client.on_frame(got)


def open_via_network(net, cont, timeout, conns):
    """Open with the welcome delivered through the real network's `_incoming`, on another thread (the socket's)."""
    def deliver(client):
        client.hello("tok3n", "openswx-test")
        net.up.add(client.doc_id)
        frame = welcome(4, content=wire(cont))
        threading.Thread(target=_through_network, args=(client, frame, conns), daemon=True).start()

    net.on_attach = deliver
    doc = D.DocClient.open(SERVER, ASM, META, network=net, timeout=timeout)
    S.APP.documents[doc.name] = doc
    S.APP.active = doc.name
    c = D.client_for(doc)
    settle(c)
    return doc, c


def _wrapper(doc, seq, name):
    """An assembly state with one component, `name`, pinned to (doc, seq)."""
    c = content()
    comp = {**c["components"][0], "name": name, "ref": {"document": doc, "seq": seq}}
    return {**c, "name": name, "components": [comp], "mates": []}


def test_a_cold_open_of_a_deep_tree_is_not_held_by_the_welcome_timeout_and_shows_progress(net, fetch, monkeypatch):
    """The welcome goes to the client at once; the tree (four levels, each fetch slow) is resolved by the open, off
    the lock, with `loading` set at every fetch, however long it takes past the welcome's timeout."""
    d1, d2, d3 = "1" * 32, "2" * 32, "3" * 32
    fetch.states.update({(d1, 1): content(), (d2, 1): _wrapper(d1, 1, "Rig-1"), (d3, 1): _wrapper(d2, 1, "Mid-1")})
    real = fetch.__call__
    fetch_slow = lambda doc, seq: (time.sleep(0.4), real(doc, seq))[1]  # noqa: E731
    monkeypatch.setattr(A, "fetch_for", lambda server, cache: fetch_slow)
    conns: list = []
    try:
        doc, c = open_via_network(net, _wrapper(d3, 1, "Top-1"), timeout=1.0, conns=conns)
    finally:
        for conn in conns:
            conn.stopped = True
    assert len(fetch.calls) == 5 and not any(fetch.locked)
    assert all(x is not None and x["total"] >= 1 for x in fetch.loading)
    assert doc.component("Top-1").placeholder is None and doc.summary()["bodies"] == 3
    assert c.status()["loading"] is None


def test_a_state_the_server_answers_5xx_for_opens_as_a_placeholder(net, monkeypatch):
    """The real HTTP fetch: Bracket's state answers 503 (Base's is fine). The assembly opens; Bracket-1 and Bracket-2
    are "not_here" placeholders, never an open that fails."""
    import httpx
    states = part_states()

    def handler(request):
        doc = request.url.path.split("/")[3]
        seq = int(request.url.params["seq"])
        if doc == BRACKET:
            return httpx.Response(503)
        return httpx.Response(200, json={"content": states[(doc, seq)], "seq": seq})

    client = httpx.Client(base_url="http://collab.test", transport=httpx.MockTransport(handler))
    monkeypatch.setattr(A, "fetch_for", lambda server, cache: R.http_fetch(server, cache, client=client))
    conns: list = []
    try:
        doc, c = open_via_network(net, content(), timeout=2.0, conns=conns)
    finally:
        for conn in conns:
            conn.stopped = True
        for x in list(D.CLIENTS.values()):
            x.close()
    assert doc.component("Base-1").placeholder is None
    assert doc.component("Bracket-1").placeholder == doc.component("Bracket-2").placeholder == "not_here"


def test_a_reconnect_reads_no_cached_state_on_the_network_thread(net, fetch, monkeypatch):
    """A reconnect's welcome is not looked into; a change re-pinning to a state already here asks the cache whether
    it has it (`has`), never reads it."""
    doc, c = open_asm(net)
    reads: list = []
    real = ST.StateCache.get
    monkeypatch.setattr(ST.StateCache, "get", lambda self, d, s: reads.append((d, s)) or real(self, d, s))
    net.drop(ASM)
    asked = len(fetch.calls)
    c.hello("tok3n", "openswx-test")
    net.up.add(ASM)
    _through_network(c, welcome(4, content=wire(content())))
    assert reads == [] and fetch.calls[asked:] == []
    settle(c)
    reads.clear()
    _through_network(c, repin_frame(5, cid(doc, "Bracket-1"), BASE, 3))
    assert reads == [] and fetch.calls[asked:] == []
    settle(c)
    assert doc.component("Bracket-1").state_key == (BASE, 3)


def test_a_revert_result_s_new_pins_are_fetched_on_the_network_thread(net, fetch):
    """The reverting client gets no `change` for its own revert: it applies `change.revert.result`'s ops itself, so
    the states they pin are fetched before that answer reaches it, as for a change."""
    import msgpack
    fetch.states[(NEW, 1)] = _box_state("Older", 6)
    doc, c = open_asm(net)
    asked = len(fetch.calls)
    frame = msgpack.packb({"t": "change.revert.result", "request_id": "r1", "ok": True, "seq": 5,
                           "ops": [{"op": "set", "path": ["components", cid(doc, "Bracket-1"), "ref"],
                                    "value": {"document": NEW, "seq": 1}}]})
    _through_network(c, frame)
    assert fetch.calls[asked:] == [(NEW, 1)] and not any(fetch.locked)
    assert c.cache.has(NEW, 1)


def test_remembered_pins_of_frames_already_shown_are_dropped(net, fetch):
    doc, c = open_asm(net)
    from openswx_collab_core import decode_server
    b1 = cid(doc, "Bracket-1")
    c.prefetch_states(decode_server(remote(5, [{"op": "set", "path": ["components", b1, "ref", "seq"], "value": 9}])))
    assert b1 in c._net_pins
    c.on_frame(remote(5, [{"op": "set", "path": ["components", b1, "ref", "seq"], "value": 9}]))
    settle(c)
    b2 = cid(doc, "Bracket-2")
    c.prefetch_states(decode_server(remote(6, [{"op": "set", "path": ["components", b2, "ref", "seq"], "value": 9}])))
    assert b1 not in c._net_pins and b2 in c._net_pins  # (the cap counts only frames not shown yet)


def test_a_component_inserted_by_a_frame_not_shown_yet_then_repinned_by_field_fetches_the_right_state(net, fetch):
    fetch.states[(NEW, 1)] = _box_state("Wider", 9)
    fetch.states[(NEW, 2)] = _box_state("Widest", 10)
    doc, c = open_asm(net)
    from openswx_collab_core import decode_server
    item = {"id": "u2.zyxwvuts99.40", "name": "Wide-1", "x": [0.0, 0.0, 0.0, 0.0, 90.0, 0.0], "fixed": False,
            "ref": {"document": NEW, "seq": 1}}
    first = remote(5, [{"op": "insert", "list": ["components"], "pos": "zzzV", "item": item}])
    second = remote(6, [{"op": "set", "path": ["components", item["id"], "ref", "seq"], "value": 2}])
    asked = len(fetch.calls)
    c.prefetch_states(decode_server(first))
    c.prefetch_states(decode_server(second))  # (the first is not shown yet)
    assert fetch.calls[asked:] == [(NEW, 1), (NEW, 2)]


def test_a_repin_by_field_behind_a_replace_not_shown_yet_fetches_the_replaced_document(net, fetch):
    """A replace (`ref/document` + `ref/seq`) and an update right after it (`ref/seq` alone) both pass the network
    before the applier has shown the first: the second is fetched for the replaced document, never the old one."""
    fetch.states[(NEW, 2)] = _box_state("Wider", 9)
    fetch.states[(NEW, 3)] = _box_state("Widest", 10)
    doc, c = open_asm(net)
    b1 = cid(doc, "Bracket-1")
    from openswx_collab_core import decode_server
    first = remote(5, [{"op": "set", "path": ["components", b1, "ref", "document"], "value": NEW},
                       {"op": "set", "path": ["components", b1, "ref", "seq"], "value": 2}])
    second = remote(6, [{"op": "set", "path": ["components", b1, "ref", "seq"], "value": 3}])
    asked = len(fetch.calls)
    c.prefetch_states(decode_server(first))
    c.prefetch_states(decode_server(second))  # (the first is not applied yet)
    assert fetch.calls[asked:] == [(NEW, 2), (NEW, 3)]
    c.on_frame(first)
    c.on_frame(second)
    settle(c)
    assert doc.component("Bracket-1").state_key == (NEW, 3) and doc.component("Bracket-1").placeholder is None
    c.on_frame(repin_frame(7, b1, BRACKET, 5))  # (shown without passing the prefetch)
    settle(c)
    third = remote(8, [{"op": "set", "path": ["components", b1, "ref", "seq"], "value": 9}])
    asked = len(fetch.calls)
    c.prefetch_states(decode_server(third))  # (the remembered pin is shown by now: the component's own is used)
    assert fetch.calls[asked:] == [(BRACKET, 9)]


# ----------------------------------------------------------------------- what peers write, kept and never used


def _component_ops(change, comp_id):
    return [op for op in change["ops"] if (op.get("path") or op.get("list") or [None, None])[:2] == ["components", comp_id]]


def test_a_peer_s_link_and_envelope_false_are_kept_and_the_link_is_never_followed(net, fetch):
    """The reviewer's probe: a peer writes `link`, `file`, `part`, `envelope: false`, `speedpak: false` and
    `derived: null` on Bracket-1. A local command elsewhere sends none of them back (no unset), and the link never
    makes the component show (or solve against) a local open document of that name."""
    nope = _box_state("Nope", 40)  # (before the open: _box_state empties APP.documents, and an open assembly that
    # leaves them is closed by the applier, which may pump at any time)
    doc, c = open_asm(net)
    auto_accept(net, start=6)
    b1 = cid(doc, "Bracket-1")
    volume = doc.summary()["volume_mm3"]
    peer = {"link": "Nope", "file": "C:/peer/bracket.oswprt", "part": {"name": "Theirs"}, "envelope": False,
            "speedpak": False, "derived": None}
    local = PartDocument("Nope")  # (a local open part of that name: another body altogether)
    local.load_dict(nope)
    S.APP.documents["Nope"] = local
    S.APP.active = doc.name
    c.on_frame(remote(5, [{"op": "set", "path": ["components", b1, k], "value": v} for k, v in peer.items()]))
    settle(c)
    got = doc.component("Bracket-1")
    assert got.link is None and got.file is None and got.part["name"] == "Bracket"
    assert S.APP.active_doc is doc and doc.live_docs.get("Nope") is local and got.doc(doc.live_docs) is not local
    assert doc.summary()["volume_mm3"] == pytest.approx(volume)
    n = len(net.changes(ASM))
    S.save_display_state("Few", ["Bracket-2"])  # (an unrelated local command)
    S.move_component("Bracket-2", position=[20, 31, 0])  # (one that solves)
    for change in net.changes(ASM)[n:]:
        assert _component_ops(change, b1) == []
    with c.mu:
        live = {x["id"]: x for x in c.engine.live()["components"]}[b1]
    assert {k: live.get(k, "absent") for k in peer} == peer
    assert doc.summary()["volume_mm3"] == pytest.approx(volume)


def test_a_local_change_to_a_kept_field_writes_its_own_value(net, fetch):
    doc, c = open_asm(net)
    auto_accept(net, start=6)
    b1 = cid(doc, "Bracket-1")
    c.on_frame(remote(5, [{"op": "set", "path": ["components", b1, "fixed"], "value": 0}]))
    settle(c)
    n = len(net.changes(ASM))
    S.fix_component("Bracket-1", fixed=True)
    assert ("components", b1, "fixed") in {p for ch in net.changes(ASM)[n:] for p in paths(ch)}


def _mate_id(doc, name):
    return next(m["id"] for m in doc._all_mates() if m["name"] == name)


HOSTILE = {
    "component name not text": lambda d: [{"op": "set", "path": ["components", cid(d, "Bracket-1"), "name"],
                                           "value": 5}],
    "mate without a name": lambda d: [{"op": "unset", "path": ["mates", _mate_id(d, "Coincident2"), "name"]}],
    "unknown mate type": lambda d: [{"op": "set", "path": ["mates", _mate_id(d, "Coincident2"), "type"],
                                     "value": "teleport"}],
    "derived not a map": lambda d: [{"op": "set", "path": ["components", cid(d, "Bracket-1"), "derived"],
                                     "value": 7}],
    "configurations not a map": lambda d: [{"op": "set", "path": ["configurations"], "value": [1, "two"]}],
}


@pytest.mark.parametrize("shape", sorted(HOSTILE))
def test_a_shape_the_server_accepts_keeps_the_assembly_editable(net, fetch, shape):
    """A peer writes a shape openswx cannot use: the assembly is not Out of date, `summary()` works, a local edit on
    another component goes and writes none of it back, the value stays as given, and reopening works."""
    doc, c = open_asm(net)
    auto_accept(net, start=6)
    b1 = cid(doc, "Bracket-1")
    ops = HOSTILE[shape](doc)
    target = tuple(ops[0]["path"][:2])
    c.on_frame(remote(5, ops))
    settle(c)
    with c.mu:
        given = copy.deepcopy(c.engine.live())
    assert c.status()["sync_state"] != "Out of date" and not c.diverged
    s = doc.summary()
    if shape.startswith("mate") or shape.startswith("unknown mate"):
        bad = [m for m in s["mates"] if m.get("malformed")]
        assert len(bad) == 1 and bad[0]["error"] and bad[0]["name"] in doc.status["failing"]
        names = {m["name"] for m in s["mates"]}
        added = S.add_mate("coincident", "Base-1/Top Plane", "Bracket-2/Top Plane")["mate"]  # (never refused for it)
        assert added not in names and added.startswith("Coincident")
        settle(c)
    if shape == "component name not text":
        assert doc.component(b1).id == b1 and {m["name"] for m in s["components"]} == {"Base-1", b1, "Bracket-2"}
    n = len(net.changes(ASM))
    S.move_component("Bracket-2", position=[20, 31, 0])
    settle(c)
    sent = net.changes(ASM)[n:]
    assert sent and c.status()["pending"] == 0
    for change in sent:
        for p in paths(change):
            assert p[:len(target)] != target or (target[0] == "components" and p[2:3] == ("x",)), p
    with c.mu:
        live = c.engine.live()
    assert _at(live, target) == _at(given, target)
    c.close()
    S.APP.documents.clear()
    again = D.DocClient.open(SERVER, ASM, META, network=FakeNet(), timeout=5)
    S.APP.documents[again.name] = again
    S.APP.active = again.name
    assert again.summary()["kind"] == "assembly" and D.client_for(again).status()["sync_state"] != "Out of date"
    S.move_component("Bracket-2", position=[20, 32, 0])
    assert D.client_for(again).status()["pending"] == 1


def _at(d, path):
    """The item at ("components" | "mates", id) or the top-level key."""
    if len(path) == 1:
        return d.get(path[0])
    return next((x for x in d[path[0]] if isinstance(x, dict) and x.get("id") == path[1]), None)


def test_one_state_cache_per_host_so_no_save_drops_what_another_wrote(net, fetch):
    """The assembly's cache and the one a command takes when no cloud assembly is active are one object: a read's
    last-used time, then another's save, keeps both on disk."""
    import json
    from openswx.collab import commands_collab as cc
    doc, c = open_asm(net)
    S.APP.active = None
    other = cc._cache_for(SERVER)
    assert other is c.cache is ST.cache_for(HOST)
    time.sleep(0.01)
    assert c.cache.get(BASE, 3) is not None  # (a read: its last-used time, written with the next save)
    used = c.cache._load()[f"{BASE}/3"]["used"]
    other.put(NEW, 1, PartDocument("New").to_dict(), {})
    on_disk = json.loads((c.cache.root / "index.json").read_text(encoding="utf-8"))
    assert on_disk[f"{BASE}/3"]["used"] == used and f"{NEW}/1" in on_disk


def test_a_local_delete_never_moves_a_malformed_mate_or_its_neighbours(net, fetch):
    """Mates [Coincident1, Coincident2 (malformed), Parallel1]: deleting Coincident1 sends only its removal."""
    doc, c = open_asm(net)
    auto_accept(net, start=5)
    S.add_mate("parallel", "Base-1/Top Plane", "Bracket-1/Top Plane")
    settle(c)
    c.on_frame(remote(6, [{"op": "set", "path": ["mates", _mate_id(doc, "Coincident2"), "type"], "value": "teleport"}]))
    settle(c)
    auto_accept(net, start=7)
    n = len(net.changes(ASM))
    S.delete_mate("Coincident1")
    settle(c)
    sent = net.changes(ASM)[n:]
    assert [op["op"] for ch in sent for op in ch["ops"]] == ["remove"]
    with c.mu:
        names = [m.get("name") for m in c.engine.live()["mates"]]
    assert names == ["Coincident2", "Parallel1"]


def test_many_malformed_mates_go_back_in_linear_time():
    """A peer decides how many malformed mates there are: they are written back in their order, between the usable ones,
    and four times as many take about four times as long (16 times would be quadratic)."""
    good = [{"id": f"g{i}", "name": f"Coincident{i}", "type": "coincident", "a": {"component": "A"},
             "b": {"component": "B"}} for i in range(3)]

    def written(n):
        """(the mates, the assembly with them, what it writes, the shortest time of seven)."""
        junk = [{"id": f"m{i}", "type": "teleport"} for i in range(n)]
        mates, times = [good[0], *junk[:n // 2], good[1], *junk[n // 2:], good[2]], []
        asm = AssemblyDocument("Many")
        asm.load_dict({"format": "openswx-assembly", "version": 1, "name": "Many", "components": [], "mates": mates},
                      solve=False, cloud=True)
        for _ in range(7):
            t0 = time.perf_counter()
            got = asm.to_dict(cloud=True)["mates"]
            times.append(time.perf_counter() - t0)
        return mates, asm, got, min(times)

    few, (mates, asm, got, many) = written(20_000)[3], written(80_000)  # (long enough that a busy machine does not decide)
    assert many < 11 * few
    assert [m["id"] for m in got] == [m["id"] for m in mates]
    asm.mates = [m for m in asm.mates if m["id"] != "g1"]  # (a usable one goes: the rest keep their order)
    assert [m["id"] for m in asm.to_dict(cloud=True)["mates"]] == [m["id"] for m in mates if m["id"] != "g1"]


def test_a_malformed_mate_between_two_mates_of_one_id_is_written_once():
    """Two usable mates with the same id (a hand-edited file): the malformed mate after the first is written once,
    after that first one, and a second save and open keeps the list as it is."""
    def mate(name):
        return {"id": "dup", "name": name, "type": "coincident", "a": {"component": "A"}, "b": {"component": "B"}}
    mates = [mate("Coincident1"), {"id": "b1", "type": "teleport"}, mate("Coincident2")]
    asm = AssemblyDocument("Dup")
    asm.load_dict({"format": "openswx-assembly", "version": 1, "name": "Dup", "components": [], "mates": mates},
                  solve=False, cloud=True)
    got = asm.to_dict(cloud=True)
    assert [m["id"] for m in got["mates"]] == ["dup", "b1", "dup"]
    again = AssemblyDocument("Dup")
    again.load_dict(got, solve=False, cloud=True)
    assert again.to_dict(cloud=True)["mates"] == got["mates"]


# ------------------------------------------------------------------- a state that cannot be fetched (bounded tries)


class Flaky:
    """Wraps the fake fetch: `fails[(doc, seq)]` failures to give first (-1: every time), or `junk` answers."""

    def __init__(self, inner):
        self.inner = inner
        self.fails: dict = {}
        self.junk: set = set()

    def __call__(self, doc, seq):
        left = self.fails.get((doc, seq), 0)
        if left:
            self.inner.calls.append((doc, seq))
            self.inner.locked.append(S.lock_held())
            if left > 0:
                self.fails[(doc, seq)] = left - 1
            raise ST.Offline("HTTP 503")
        if (doc, seq) in self.junk:
            self.inner.calls.append((doc, seq))
            return "not a document", {}
        return self.inner(doc, seq)


@pytest.fixture
def flaky(fetch, monkeypatch):
    f = Flaky(fetch)
    monkeypatch.setattr(A, "fetch_for", lambda server, cache: f)
    return f


def test_a_state_answering_5xx_every_time_holds_the_frames_only_a_bounded_number_of_tries(net, fetch, flaky):
    """The state a re-pin needs answers 503 every time: the frame is tried A.STATE_TRIES times (5), then shown with a
    "not_here" placeholder, and the frames after it are not held by it (no more tries this socket). The next welcome
    fetches it again."""
    fetch.states[(NEW, 1)] = _box_state("Taller", 8)
    flaky.fails[(NEW, 1)] = -1
    doc, c = open_asm(net)
    b1, b2 = cid(doc, "Bracket-1"), cid(doc, "Bracket-2")
    asked = len(fetch.calls)
    _through_network(c, repin_frame(5, b1, NEW))
    _through_network(c, repin_frame(6, b2, NEW))
    _through_network(c, remote(7, [{"op": "set", "path": ["components", b1, "name"], "value": "Arm"}]))
    settle(c)
    assert A.STATE_TRIES == 5 and fetch.calls[asked:] == [(NEW, 1)] * 5 and not any(fetch.locked)
    with c.mu:
        assert c.engine.seq == 7
    arm = doc.component("Arm")  # (the frame after the held ones is shown: the rename)
    assert arm.placeholder == "not_here" and A.asmform.WHY["not_here"] == "Not on this computer"
    assert doc.component("Bracket-2").placeholder == "not_here" and (NEW, 1) in c.not_here
    assert net.changes(ASM) == []
    flaky.fails.clear()  # (the server is well again; the connection comes back)
    net.drop(ASM)
    net.connect(ASM, welcome(7))
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and doc.component("Arm").placeholder is not None:
        time.sleep(0.02)
        settle(c)
    assert doc.component("Arm").placeholder is None and doc.component("Arm").part["name"] == "Taller"
    assert doc.component("Bracket-2").placeholder is None and net.changes(ASM) == []


def test_the_tries_of_a_state_start_again_on_a_new_socket(net, fetch, flaky):
    from openswx.collab.blobs import TransferError
    from openswx_collab_core import decode_server
    flaky.fails[(NEW, 1)] = -1
    doc, c = open_asm(net)
    msg = decode_server(repin_frame(5, cid(doc, "Bracket-1"), NEW))
    for _ in range(A.STATE_TRIES - 1):
        with pytest.raises(TransferError) as exc:
            c.prefetch_states(msg)
        assert not exc.value.final
    c.prefetch_states(msg)  # (the last try: the frame goes on)
    asked = len(fetch.calls)
    c.prefetch_states(msg)  # (no more tries on this socket)
    assert fetch.calls[asked:] == []
    c.hello("tok3n", "openswx-test")  # (a new socket)
    with pytest.raises(TransferError):
        c.prefetch_states(msg)
    assert fetch.calls[asked:] == [(NEW, 1)]


def test_an_answer_that_can_never_be_used_lets_the_frame_through_at_once(net, fetch, flaky):
    flaky.junk.add((NEW, 1))
    doc, c = open_asm(net)
    b1 = cid(doc, "Bracket-1")
    asked = len(fetch.calls)
    _through_network(c, repin_frame(5, b1, NEW))
    settle(c)
    assert fetch.calls[asked:] == [(NEW, 1)]
    assert doc.component("Bracket-1").placeholder == "not_here" and (NEW, 1) in c.not_here
    asked = len(fetch.calls)
    _through_network(c, repin_frame(6, cid(doc, "Bracket-2"), NEW))  # (not asked again on this socket)
    settle(c)
    assert fetch.calls[asked:] == [] and doc.component("Bracket-2").placeholder == "not_here"


@pytest.mark.parametrize("bad", ["nested", "unreadable"])
def test_other_answers_that_can_never_be_used_are_final_too(net, fetch, monkeypatch, bad):
    """Nested too deeply (RecursionError) or refused by the cache (ValueError): final at once, never retried."""
    fetch.states[(NEW, 1)] = _box_state("Taller", 8)
    doc, c = open_asm(net)
    err = RecursionError if bad == "nested" else ValueError
    calls: list = []

    def put(self, d, s, cont, blobs):
        calls.append((d, s))
        raise err("hostile")

    monkeypatch.setattr(ST.StateCache, "put", put)
    from openswx_collab_core import decode_server
    first = repin_frame(5, cid(doc, "Bracket-1"), NEW)
    c.prefetch_states(decode_server(first))  # (no TransferError)
    c.on_frame(first)
    settle(c)
    assert calls == [(NEW, 1)]
    assert doc.component("Bracket-1").placeholder == "not_here" and (NEW, 1) in c.not_here
    second = repin_frame(6, cid(doc, "Bracket-2"), NEW)
    c.prefetch_states(decode_server(second))  # (not asked again on this socket)
    c.on_frame(second)
    settle(c)
    assert calls == [(NEW, 1)] and doc.component("Bracket-2").placeholder == "not_here"


def test_a_state_tried_and_kept_is_forgotten_and_a_full_table_gives_up(net, fetch, flaky, monkeypatch):
    """A state fetched after a failure leaves the count of tries; with no room left to count a failing state, it
    counts as given up (the frame goes on with a placeholder): never tried again without bound."""
    from openswx.collab.blobs import TransferError
    from openswx_collab_core import decode_server
    fetch.states[(NEW, 1)] = _box_state("Taller", 8)
    flaky.fails[(NEW, 1)] = 1
    doc, c = open_asm(net)
    msg = decode_server(repin_frame(5, cid(doc, "Bracket-1"), NEW))
    with pytest.raises(TransferError):
        c.prefetch_states(msg)
    assert c._state_tries == {(NEW, 1): 1}
    c.prefetch_states(msg)
    assert c._state_tries == {}  # (in the cache now: forgotten)
    monkeypatch.setattr(A.asmform, "MAX_STATES", 1)
    other = "8" * 32
    c._state_tries = {("9" * 32, 1): 1}  # (the table is full)
    flaky.fails[(other, 1)] = -1
    c.prefetch_states(decode_server(repin_frame(6, cid(doc, "Bracket-2"), other)))  # (no TransferError)
    assert c._state_tries == {("9" * 32, 1): 1}


def test_a_single_5xx_then_success_is_retried_and_shows_no_placeholder(net, fetch, flaky):
    fetch.states[(NEW, 1)] = _box_state("Taller", 8)
    flaky.fails[(NEW, 1)] = 1
    doc, c = open_asm(net)
    asked = len(fetch.calls)
    _through_network(c, repin_frame(5, cid(doc, "Bracket-1"), NEW))
    settle(c)
    assert fetch.calls[asked:] == [(NEW, 1), (NEW, 1)]
    assert doc.component("Bracket-1").placeholder is None and doc.component("Bracket-1").part["name"] == "Taller"
    assert c.not_here == set()


# ------------------------------------------------------------------------------- duplicate component names (hostile)


def _dup_content(case):
    """Two components under one name: "text" (Bracket-2 named Bracket-1 by a peer), or "shown" (Base-1's name is not
    text, so it is shown under its id, and Bracket-2's text name is that id)."""
    cont = content()
    comps = cont["components"]
    if case == "text":
        comps[2]["name"] = "Bracket-1"
        return cont, "Bracket-1"
    comps[0]["name"] = 7
    comps[2]["name"] = comps[0]["id"]
    return cont, comps[0]["id"]


@pytest.mark.parametrize("case", ["text", "shown"])
def test_duplicate_component_names_open_unsolved_and_are_written_back_unchanged(net, fetch, case):
    cont, dup = _dup_content(case)
    given = {c["id"]: c["x"] for c in cont["components"]}
    doc, c = open_asm(net, cont=cont)
    assert not c.diverged and c.sync_status()["sync_state"] != "Out of date"
    assert [list(x.x) for x in doc.components] == [given[x.id] for x in doc.components]  # (each its own pose)
    s = doc.summary()  # (never raises)
    assert [x["name"] for x in s["components"]].count(dup) == 2 and all(type(x["fixed"]) is bool for x in s["components"])
    failing = set(doc.status["failing"])
    for m in doc.mates:
        if dup in (m["a"]["component"], m["b"]["component"]):
            assert m["name"] in failing  # (an ambiguous name is never guessed)
    with pytest.raises(DocumentError, match="more than one component"):
        doc.component(dup)
    with pytest.raises(Exception, match="more than one component"):
        S.move_component(dup, position=[1, 2, 3])
    assert net.changes(ASM) == []
    auto_accept(net)
    other = next(x for x in doc.components if x.name != dup)
    S.move_component(other.name, position=[5, 6, 7])  # (a local edit on another component)
    sent = net.changes(ASM)
    assert len(sent) == 1 and all(p[-1] != "name" for p in paths(sent[0]))
    assert [list(x.x) for x in doc.components if x.name == dup] == [given[x.id] for x in doc.components
                                                                     if x.name == dup]
    with c.mu:
        live = c.engine.live()
    assert [x.get("name") for x in live["components"]] == [x["name"] for x in cont["components"]]
    again = AssemblyDocument("Again")  # (reopened from what is written: the names as they came)
    again.load_dict(doc.to_dict(cloud=True), solve=False, cloud=True)
    assert [x["name"] for x in again.to_dict(cloud=True)["components"]] == [x["name"] for x in cont["components"]]
    again.summary()


def test_an_instance_whose_seed_name_is_duplicated_keeps_its_own_pin_and_pose():
    """A pattern instance names its seed by name; when two components have that name, the instance is not placed
    from either, and its pin is written as it came (never taken from one of them)."""
    a = {"id": "s1", "name": "Seed", "ref": {"document": BASE, "seq": 3}, "x": [0, 0, 0, 0, 0, 0], "fixed": True}
    b = {"id": "s2", "name": "Seed", "ref": {"document": BRACKET, "seq": 5}, "x": [0, 0, 0, 9, 0, 0], "fixed": True}
    inst = {"id": "i1", "name": "Seed-2", "ref": {"document": BASE, "seq": 3}, "x": [0, 0, 0, 1, 2, 3], "fixed": False,
            "derived": {"feature": "Pattern1", "seed": "Seed", "index": 1}}
    d = {"format": "openswx-assembly", "version": 1, "name": "P", "components": [a, b, inst], "mates": [],
         "features": [{"id": "f1", "name": "Pattern1", "type": "linear", "seeds": ["Seed"], "count": 2,
                       "spacing": 10, "direction": [1, 0, 0]}]}
    asm = AssemblyDocument("P")
    asm.load_dict(copy.deepcopy(d), solve=False, cloud=True)
    asm.solve()
    got = asm.to_dict(cloud=True)["components"]
    assert got[2]["ref"] == inst["ref"] and got[2]["x"] == inst["x"]


# --------------------------------------------------------------------------------------- a peer's fixed (hostile)


@pytest.mark.parametrize("bad", ["yes", 1, [], None, {"a": 1}])
def test_a_non_bool_fixed_from_a_peer_is_not_fixed_and_goes_back_unchanged(net, fetch, bad):
    cont = content()
    cont["components"][1]["fixed"] = bad
    doc, c = open_asm(net, cont=cont)
    comp = doc.components[1]
    assert comp.fixed is False
    s = doc.summary()
    assert all(type(x["fixed"]) is bool for x in s["components"]) and s["components"][1]["fixed"] is False
    assert doc.to_dict(cloud=True)["components"][1]["fixed"] == bad
    auto_accept(net)
    S.move_component(doc.components[2].name, position=[5, 6, 7])  # (another component: fixed goes back as it came)
    assert doc.to_dict(cloud=True)["components"][1]["fixed"] == bad
    assert all(p != ("components", comp.id, "fixed") for ch in net.changes(ASM) for p in paths(ch))
    S.fix_component(comp.name)  # (a local change writes a bool)
    assert doc.to_dict(cloud=True)["components"][1]["fixed"] is True
    S.fix_component(comp.name, False)  # (and undoing it locally writes False, never the peer's value again)
    assert doc.to_dict(cloud=True)["components"][1]["fixed"] is False
    last = net.changes(ASM)[-1]
    assert [op["value"] for op in last["ops"] if tuple(op.get("path", ())) == ("components", comp.id, "fixed")] == [
        False]
    assert net.changes(ASM)[-1]["ops"] and any(p == ("components", comp.id, "fixed") for p in paths(net.changes(ASM)[-1]))


def test_component_lookup_by_name_stays_fast_on_a_large_assembly(monkeypatch):
    """`component(name)` is called per mate entity and per seed: on 20,000 components, 20,000 lookups take well under
    a second (one name index, built once while nothing changes), and a rename or a new component is seen at once."""
    from openswx.core.assembly import Component
    asm = AssemblyDocument("Big")
    asm.components = [Component(f"P-{i}", {}, None, [0.0] * 6, False) for i in range(20_000)]
    builds: list = []
    real = AssemblyDocument._build_names
    monkeypatch.setattr(AssemblyDocument, "_build_names", lambda self: builds.append(1) or real(self))
    t0 = time.perf_counter()
    for i in range(20_000):
        assert asm.component(f"P-{i}").name == f"P-{i}"
    assert time.perf_counter() - t0 < 1.0 and len(builds) == 1
    asm.components[5].name = "P-6"  # (a rename makes a duplicate: refused at once)
    with pytest.raises(DocumentError, match="more than one component"):
        asm.component("P-6")
    asm.components[5].name = "Renamed"
    assert asm.component("Renamed") is asm.components[5]
    asm.components.append(Component("New-1", {}, None, [0.0] * 6, False))
    assert asm.component("New-1") is asm.components[-1]
    asm.components = [c for c in asm.components if c.name != "New-1"]
    with pytest.raises(DocumentError, match="no component"):
        asm.component("New-1")
