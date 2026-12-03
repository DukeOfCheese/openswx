"""The state cache and resolving a pinned tree: ids never become paths, shared blobs, trimming, one fetch per state,
eight in flight, the server's limits, off the command lock."""
import json
import shutil
import threading
import time

import pytest

from openswx import session as S
from openswx.collab import blobs as B
from openswx.collab import resolve as R
from openswx.collab import states as ST
from openswx.core.document import PartDocument

HOST = "collab.test"


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENSWX_HOME", str(tmp_path))
    R._ONCE.clear()
    return tmp_path


def did(n: int) -> str:
    return f"{n:032x}"


def part(name="P"):
    return PartDocument(name).to_dict()


def asm(*refs):
    return {"format": "openswx-assembly", "version": 1, "name": "A", "mates": [],
            "components": [{"id": f"c{i}", "name": f"C{i}", "x": [0] * 6, "fixed": False,
                            "ref": {"document": d, "seq": s}} for i, (d, s) in enumerate(refs)]}


class Fake:
    """A server: states by (doc, seq); counts and concurrency."""

    def __init__(self, states, delay=0.0):
        self.states, self.delay = states, delay
        self.calls, self.now, self.peak, self.mu = [], 0, 0, threading.Lock()

    def __call__(self, doc, seq):
        with self.mu:
            self.calls.append((doc, seq))
            self.now += 1
            self.peak = max(self.peak, self.now)
        try:
            if self.delay:
                time.sleep(self.delay)
            got = self.states.get((doc, seq))
            if got is None:
                raise ST.Gone(doc)
            if isinstance(got, Exception):
                raise got
            return got, {}
        finally:
            with self.mu:
                self.now -= 1


def blob_of(text):
    data = text.encode()
    return B.sha_of(data), data


def test_a_state_round_trips_with_its_blobs():
    big = "x" * 20000
    sha, data = blob_of(big)
    content = {"name": "P", "brep": {"$blob": sha, "len": len(big)}}
    c = ST.StateCache(HOST)
    c.put(did(1), 3, content, {sha: data})
    c.put(did(2), 4, content, {sha: data})
    again = ST.StateCache(HOST)
    assert again.get(did(1), 3) == {"name": "P", "brep": big}
    assert again.has(did(2), 4) and not again.has(did(2), 5)
    assert [q.name for q in (c.root / "blobs").iterdir()] == [sha]  # (once, for both states)
    assert c.size() > len(data)


def test_bad_ids_never_become_paths():
    c = ST.StateCache(HOST)
    for doc, seq in (("../x", 1), ("a" * 33, 1), (did(1), -1), (did(1), True), (did(1), 2 ** 53), ("A" * 32, 1)):
        with pytest.raises(ValueError):
            c.put(doc, seq, {}, {})
        assert c.get(doc, seq) is None and not c.has(doc, seq)
    with pytest.raises(ValueError):
        c.put(did(1), 1, {}, {"../../evil": b"x"})
    sha, data = blob_of("abc")
    with pytest.raises(ValueError):
        c.put(did(1), 1, {}, {sha: b"not those bytes"})
    assert c.drop("../x") == 0
    assert not (c.root.parent / "x").exists() and not (c.root.parent.parent / "x").exists()


def test_an_unreadable_state_is_dropped():
    c = ST.StateCache(HOST)
    c.put(did(1), 1, part(), {})
    p = c.root / did(1) / "1.json"
    p.write_bytes(b"\x00garbage")
    assert c.get(did(1), 1) is None and not p.exists()
    c.put(did(1), 2, part(), {})
    (c.root / did(1) / "2.json").write_text(json.dumps({"brep": {"$blob": "f" * 64}}))  # (a blob that is not here)
    assert c.get(did(1), 2) is None and not (c.root / did(1) / "2.json").exists()


def test_trim_keeps_what_assemblies_here_use():
    c = ST.StateCache(HOST)
    for i in range(1, 6):
        c.put(did(i), 1, {"name": "p" * 1000}, {})
    c.get(did(1), 1)  # (the oldest is now the newest)
    keep = {(did(2), 1)}
    one = c._load()[f"{did(2)}/1"]["bytes"]
    gone = c.trim(2 * one, keep)
    assert gone == 3 and c.size() <= 2 * one
    assert c.has(did(2), 1) and c.has(did(1), 1)  # (kept, and most recently used)
    assert not c.has(did(3), 1)
    assert c.trim(0, keep) == 1 and c.has(did(2), 1)  # (never what `keep` holds)
    assert ST.StateCache(HOST).has(did(2), 1)


def test_trim_removes_blobs_nothing_uses():
    big = "y" * 20000
    sha, data = blob_of(big)
    c = ST.StateCache(HOST)
    c.put(did(1), 1, {"b": {"$blob": sha, "len": len(big)}}, {sha: data})
    c.trim(0, set())
    assert not list((c.root / "blobs").iterdir()) and c.size() == 0


def test_kept_states_reads_the_stores():
    from openswx.collab import store
    with store.DocStore(HOST, did(9)) as s:
        s.write_meta(kind="assembly", tree=[[did(1), 2], ["bad", 1], [did(3), -1]])
    with store.DocStore(HOST, did(8)) as s:
        s.write_meta(name="a part")
    assert ST.kept_states(HOST) == {(did(1), 2)}


def test_resolve_fetches_each_state_once():
    states = {(did(i), 1): asm((did(9), 1)) for i in (1, 2, 3)}
    states[(did(9), 1)] = part()
    fake = Fake(states)
    c = ST.StateCache(HOST)
    got = R.resolve([(did(1), 1), (did(2), 1), (did(3), 1)], c, fake)
    assert sorted(fake.calls).count((did(9), 1)) == 1 and len(fake.calls) == 4
    assert set(got.states) == set(states) and not got.missing
    assert got.kinds[did(1)] == "assembly" and got.kinds[did(9)] == "part"
    assert got.contains == {did(1), did(2), did(3), did(9)}
    R.resolve([(did(1), 1)], c, fake)
    R.resolve([(did(1), 1)], ST.StateCache(HOST), fake)
    assert len(fake.calls) == 4


def test_concurrent_resolves_share_one_fetch():
    fake = Fake({(did(1), 1): part()}, delay=0.2)
    c = ST.StateCache(HOST)
    ts = [threading.Thread(target=R.resolve, args=([(did(1), 1)], c, fake)) for _ in range(4)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(fake.calls) == 1


def test_resolve_has_at_most_eight_fetches_in_flight():
    states = {(did(i), 1): part() for i in range(1, 41)}
    fake = Fake(states, delay=0.03)
    got = R.resolve(list(states), ST.StateCache(HOST), fake)
    assert len(got.states) == 40 and fake.peak == 8


def test_a_404_drops_the_cached_document_unless_it_is_deleted_but_pinned():
    c = ST.StateCache(HOST)
    c.put(did(1), 1, part(), {})
    c.put(did(1), 2, part(), {})
    c.put(did(2), 1, part(), {})
    gone = Fake({})
    got = R.resolve([(did(1), 3)], c, gone)  # (not cached: asked, 404)
    assert got.missing == {(did(1), 3): "no_access"}
    assert not c.has(did(1), 1) and not c.has(did(1), 2) and c.has(did(2), 1)
    c.put(did(2), 2, part(), {})
    got = R.resolve([(did(2), 3)], c, gone, keep_deleted=frozenset({did(2)}))
    assert got.missing == {(did(2), 3): "no_access"} and c.has(did(2), 1) and c.has(did(2), 2)
    got = R.resolve([(did(2), 2)], c, gone, keep_deleted=frozenset({did(2)}))  # (pinned, deleted: from the cache)
    assert (did(2), 2) in got.states and not got.missing


def test_offline_states_are_not_on_this_computer():
    fake = Fake({(did(1), 1): ST.Offline("down"), (did(2), 1): part()})
    c = ST.StateCache(HOST)
    got = R.resolve([(did(1), 1), (did(2), 1)], c, fake)
    assert got.missing == {(did(1), 1): "not_here"} and (did(2), 1) in got.states
    assert not c.has(did(1), 1)
    fake.states[(did(1), 1)] = part()  # (a failure is tried again next time)
    assert (did(1), 1) in R.resolve([(did(1), 1)], c, fake).states


def test_resolve_stops_at_the_limits():
    # the top assembly is level 1 and 16 assembly levels are allowed: a chain of 20 below it gives 15 assembly states
    # (levels 2-16); the 16th holds a subassembly that would be level 17: asked (to know it is one), then refused
    chain = {(did(i), 1): asm((did(i + 1), 1)) for i in range(1, 20)}
    chain[(did(20), 1)] = part()
    fake = Fake(chain)
    got = R.resolve([(did(1), 1)], ST.StateCache(HOST), fake)
    assert set(got.states) == {(did(i), 1) for i in range(1, 16)}
    assert got.missing == {(did(16), 1): "no_access"} and len(fake.calls) == 16
    # plain parts inside the 16th assembly are fetched
    tail = {(did(i), 1): asm((did(i + 1), 1)) for i in range(1, 15)}
    tail[(did(15), 1)] = asm((did(100), 1))
    tail[(did(100), 1)] = part()
    got = R.resolve([(did(1), 1)], ST.StateCache("tail.test"), Fake(tail))
    assert (did(100), 1) in got.states and not got.missing
    # one assembly pinning 5,000 subassembly states: 4,096 fetched
    many = {(did(i), 1): asm() for i in range(1, 5001)}
    fake = Fake(many)
    got = R.resolve(list(many), ST.StateCache("many.test"), fake)
    assert len(fake.calls) == 4096 and len(got.states) == 4096
    assert len(got.missing) == 904 and set(got.missing.values()) == {"no_access"}


def test_resolving_under_the_command_lock_is_refused():
    with S.APP.lock:
        assert S.lock_held()
        with pytest.raises(RuntimeError):
            R.resolve([(did(1), 1)], ST.StateCache(HOST), Fake({}))
    assert not S.lock_held()


def test_the_cache_folder_removed_while_in_use():
    c = ST.StateCache(HOST)
    c.put(did(1), 1, part(), {})
    shutil.rmtree(c.root)
    assert c.get(did(1), 1) is None and not c.has(did(1), 1)
    c.put(did(1), 1, part(), {})
    assert c.get(did(1), 1) is not None
    shutil.rmtree(c.root)
    assert c.size() >= 0 and c.trim(0, set()) >= 0 and c.drop(did(1)) >= 0


def test_a_hostile_answer_is_not_trusted():
    bad = lambda doc, seq: ([1, 2], {})  # noqa: E731
    got = R.resolve([(did(1), 1), ("../x", 1), (did(2), -1)], ST.StateCache(HOST), bad)
    assert got.missing == {(did(1), 1): "not_here"} and not got.states
    sha, _ = blob_of("abc")
    wrong = lambda doc, seq: ({"b": {"$blob": sha}}, {sha: b"other"})  # noqa: E731
    assert R.resolve([(did(1), 1)], ST.StateCache(HOST), wrong).missing == {(did(1), 1): "not_here"}


def test_the_setting_exists():
    from openswx.system import settings
    assert settings.get("state_cache_mb") == 1024
    assert settings.SETTINGS["state_cache_mb"]["label"] == "Space for parts of cloud assemblies (MB)"


def test_from_store_reads_a_kept_document():
    pytest.importorskip("openswx_collab_core")
    from openswx_collab_core import Engine

    from openswx.collab import store
    big = "z" * 20000
    sha, data = blob_of(big)
    with store.DocStore(HOST, did(7)) as s:
        eng = Engine("user1234.client123", {"name": "P", "brep": {"$blob": sha, "len": len(big)}}, 5)
        s.snapshot(eng.save())
        B.Blobs(s.blob_folder).put(sha, data)
    seq, content = ST.from_store(HOST, did(7))
    assert seq == 5 and content == {"name": "P", "brep": big}
    assert ST.from_store(HOST, did(6)) is None and ST.from_store(HOST, "../x") is None
