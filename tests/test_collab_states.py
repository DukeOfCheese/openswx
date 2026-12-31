"""The state cache and resolving a pinned tree: ids never become paths, shared blobs, trimming, one fetch per state,
eight in flight, the server's limits, off the command lock."""
import contextlib
import json
import shutil
import threading
import time

import pytest

from openswx import session as S
from openswx.collab import blobs as B
from openswx.collab import commands_collab
from openswx.collab import resolve as R
from openswx.collab import states as ST
from openswx.core.document import DocumentError, PartDocument

HOST = "collab.test"


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENSWX_HOME", str(tmp_path))
    R._ONCE.clear()
    R._PROJECTS.clear()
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
    assert got.unusable == set()  # (a network failure: worth another try)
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
        with pytest.raises(RuntimeError, match="^network call under the command lock$"):
            R.resolve([(did(1), 1)], ST.StateCache(HOST), Fake({}))
        with pytest.raises(RuntimeError, match="^network call under the command lock$"):
            R.http_fetch("http://s.test")(did(1), 1)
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
    assert got.missing == {(did(1), 1): "not_here", ("../x", 1): "no_access", (did(2), -1): "no_access"}
    assert not got.states and got.unusable == {(did(1), 1)}  # (an answer that can never be used)
    sha, _ = blob_of("abc")
    wrong = lambda doc, seq: ({"b": {"$blob": sha}}, {sha: b"other"})  # noqa: E731
    got = R.resolve([(did(1), 1)], ST.StateCache(HOST), wrong)
    assert got.missing == {(did(1), 1): "not_here"} and got.unusable == {(did(1), 1)}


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


def test_the_eight_fetch_limit_is_per_server_across_resolves():
    a = {(did(i), 1): part() for i in range(1, 25)}
    b = {(did(i), 1): part() for i in range(101, 125)}
    fake = Fake({**a, **b}, delay=0.05)
    out = []
    ts = [threading.Thread(target=lambda r=r: out.append(R.resolve(r, ST.StateCache(HOST), fake)))
          for r in (list(a), list(b))]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(fake.calls) == 48 and fake.peak == 8 and all(len(o.states) == 24 for o in out)


def test_a_deeply_nested_answer_marks_only_its_state_not_here():
    deep = cur = {}
    for _ in range(50000):
        cur["a"] = {}
        cur = cur["a"]
    fake = Fake({(did(1), 1): deep, (did(2), 1): part()})
    got = R.resolve([(did(1), 1), (did(2), 1)], ST.StateCache(HOST), fake)
    assert got.missing == {(did(1), 1): "not_here"} and (did(2), 1) in got.states
    assert got.unusable == {(did(1), 1)}


def test_two_instances_and_a_damaged_index_lose_nothing():
    a, b = ST.StateCache(HOST), ST.StateCache(HOST)
    a.put(did(1), 1, {"name": "p" * 100}, {})
    b.put(did(2), 1, {"name": "q" * 100}, {})
    fresh = ST.StateCache(HOST)
    assert fresh.size() >= 200 and a.size() == fresh.size() == b.size()
    (fresh.root / "index.json").write_text("{damaged", encoding="utf-8")
    again = ST.StateCache(HOST)
    assert again.size() == fresh.size()
    assert again.trim(0, set()) == 2 and not again.has(did(1), 1) and not again.has(did(2), 1)
    # an index with damaged entries does not crash it
    again.put(did(3), 1, part(), {})
    (again.root / "index.json").write_text(json.dumps({f"{did(3)}/²": {}, f"{did(3)}/1": 5, "x": 1}), encoding="utf-8")
    assert ST.StateCache(HOST).has(did(3), 1) and ST.StateCache(HOST).size() > 0


def test_invalid_roots_are_no_access_and_progress_counts_distinct_states():
    seen = []
    states = {(did(1), 1): asm((did(3), 1), (did(3), 1)), (did(2), 1): asm((did(3), 1)), (did(3), 1): part()}
    got = R.resolve([(did(1), 1), (did(2), 1), ("../x", 1)], ST.StateCache(HOST), Fake(states),
                    on_progress=lambda d, t: seen.append((d, t)))
    assert got.missing == {("../x", 1): "no_access"} and "../x" not in got.contains
    assert seen[0] == (3, 4) and seen[-1] == (4, 4)


# ---- http_fetch against a fake server ----

httpx = pytest.importorskip("httpx")


def serve(handler, base="http://s.test"):
    return httpx.Client(transport=httpx.MockTransport(handler), base_url=base)


def answer(doc, seq, content, project="p1"):
    return {"document": {"id": doc, "project_id": project, "kind": "part"}, "seq": seq, "content": content}


def test_http_fetch_friendly_and_blobs():
    big = "w" * 20000
    sha, data = blob_of(big)
    content = {"name": "P", "brep": {"$blob": sha, "len": len(big)}}
    seen = []

    def handler(req):
        seen.append(req.url.path)
        if req.url.path == f"/api/documents/{did(1)}/content":
            assert req.url.params["seq"] == "3"
            return httpx.Response(200, json=answer(did(1), 3, content))
        if req.url.path == f"/api/projects/p1/blobs/{sha}":
            return httpx.Response(200, content=data)
        return httpx.Response(404)

    fetch = R.http_fetch("http://s.test", client=serve(handler), transport=httpx.MockTransport(handler))
    got, blobs = fetch(did(1), 3)
    assert got == content and blobs == {sha: data}
    cache = ST.StateCache(HOST)
    cache.blobs.put(sha, data)  # (a blob the cache has is not downloaded again)
    seen.clear()
    fetch = R.http_fetch("http://s.test", cache, client=serve(handler), transport=httpx.MockTransport(handler))
    assert fetch(did(1), 3)[1] == {} and seen == [f"/api/documents/{did(1)}/content"]
    resolved = R.resolve([(did(1), 3)], cache, fetch)
    assert resolved.states[(did(1), 3)] == {"name": "P", "brep": big}


@pytest.mark.parametrize("response,error", [
    (httpx.Response(404), ST.Gone),
    (httpx.Response(500), ST.Offline),
    (httpx.Response(503), ST.Offline),
    (httpx.Response(401), ST.Offline),
    (httpx.Response(200, content=b"not json"), ST.Offline),
    (httpx.Response(200, json=answer(did(1), 9, {})), ST.Unusable),  # (the wrong seq)
    (httpx.Response(200, json=answer(did(1), 1, [1])), ST.Unusable),  # (content that is no object)
    (httpx.Response(200, json=[1]), ST.Unusable),
    (httpx.Response(200, content=b"[" * 100000), ST.Offline),  # (nested too deeply)
])
def test_http_fetch_hostile_answers(response, error):
    fetch = R.http_fetch("http://s.test", client=serve(lambda req: response))
    with pytest.raises(error):
        fetch(did(1), 1)
    got = R.resolve([(did(1), 1)], ST.StateCache(HOST), fetch)  # (a safe failure, never a crash)
    assert list(got.missing.values()) == ["no_access" if error is ST.Gone else "not_here"]
    assert got.unusable == ({(did(1), 1)} if error is ST.Unusable else set())  # (only those are not tried again)


def test_http_fetch_network_error_project_and_blob_failures():
    def down(req):
        raise httpx.ConnectError("down")

    with pytest.raises(ST.Offline):
        R.http_fetch("http://s.test", client=serve(down))(did(1), 1)
    sha, data = blob_of("abc")
    content = {"b": {"$blob": sha, "len": 3}}

    def handler(project, blob):
        def h(req):
            if req.url.path.endswith("/content"):
                return httpx.Response(200, json=answer(did(1), 1, content, project=project))
            if req.url.path == f"/api/documents/{did(1)}":
                return httpx.Response(200, json={"project_id": ""})
            return blob
        return h

    for project, blob in ((None, httpx.Response(200, content=data)), ("", httpx.Response(200, content=data)),
                          ("p1", httpx.Response(404)), ("p1", httpx.Response(500)),
                          ("p1", httpx.Response(200, content=b"other")), ("p1", httpx.Response(200, content=b"x" * 100))):
        R._PROJECTS.clear()
        h = handler(project, blob)
        fetch = R.http_fetch("http://s.test", client=serve(h), transport=httpx.MockTransport(h))
        with pytest.raises(ST.Offline):
            fetch(did(1), 1)
    for bad in ("../x", "a" * 33):
        with pytest.raises(ST.Gone):
            R.http_fetch("http://s.test", client=serve(down))(bad, 1)


# ------------------------------------------------------------------------ the index answers "is it here?"

_SERVER = "http://collab.test:8787"
_ASM = "a" * 32


def test_known_follows_put_and_drop():
    c = ST.StateCache(HOST)
    d = did(7)
    assert c.known(d, 1) is False
    c.put(d, 1, part(), {})
    assert c.known(d, 1) is True
    c.drop(d)
    assert c.known(d, 1) is False
    for bad in (("../x", 1), ("a" * 32, -1), (5, 1)):
        assert c.known(*bad) is False


def _store_meta(tree):
    from openswx.collab import ids
    folder = ids.folder() / "docs" / ids.host_of(_SERVER) / _ASM
    folder.mkdir(parents=True)
    (folder / "meta.json").write_text(json.dumps({"kind": "assembly", "tree": tree}), encoding="utf-8")


def test_missing_states_reads_the_index_not_the_disk(monkeypatch):
    from pathlib import Path

    from openswx.collab import ids, syncstate
    pairs = [[did(i), 1] for i in range(1, 5001)]
    cache = ST.cache_for(ids.host_of(_SERVER))
    for d, s in pairs[:3]:
        cache.put(d, s, part(), {})  # (the real writer, for a few)
    index = json.loads((cache.root / "index.json").read_text(encoding="utf-8"))
    for d, s in pairs[3:]:  # (the rest laid down directly: 5,000 saves of a growing index would take minutes)
        (cache.root / d).mkdir()
        (cache.root / d / f"{s}.json").write_text("{}", encoding="utf-8")
        index[f"{d}/{s}"] = {"bytes": 2, "used": 1.0, "blobs": []}
    (cache.root / "index.json").write_text(json.dumps(index), encoding="utf-8")
    cache._index = None
    cache._load()
    assert all(cache.known(d, s) for d, s in pairs)
    _store_meta(pairs)
    calls = []
    real = Path.is_file
    monkeypatch.setattr(Path, "is_file", lambda self: calls.append(self) or real(self))
    assert syncstate._missing_states(_SERVER, _ASM) is False
    assert calls == []
    cache.drop(pairs[2500][0])
    assert syncstate._missing_states(_SERVER, _ASM) is True


@pytest.mark.parametrize("tree", ["x", [[1]], [["a" * 32, "5"]], [["../..", 1]], [None] * 10**6, {"a": 1}])
def test_missing_states_hostile_tree(tree, monkeypatch):
    from openswx.collab import ids, syncstate
    _store_meta(tree)
    seen = []
    cache = ST.cache_for(ids.host_of(_SERVER))
    monkeypatch.setattr(cache, "known", lambda d, s: seen.append((d, s)) or True)
    assert syncstate._missing_states(_SERVER, _ASM) is False
    assert len(seen) <= syncstate.MAX_TREE


# ---- a token goes to its own server ----

ONE, TWO = "http://one.test", "http://two.test"


def sign_in(url, token):
    from openswx.collab import auth
    auth._remember(url, {"token": token, "user": {"id": "u1", "name": "Ada"}})


@pytest.mark.parametrize("to, token, works", [(TWO, "second", False), (ONE, "renewed", True)])
def test_a_sign_in_between_the_content_and_its_blobs(monkeypatch, to, token, works):
    from openswx.collab import auth
    sha, data = blob_of("w" * 20000)
    content = {"name": "P", "brep": {"$blob": sha, "len": 20000}}
    seen = []

    def handler(req):
        seen.append((req.url.host, req.headers.get("authorization")))
        if req.url.path.endswith("/content"):
            sign_in(to, token)
            return httpx.Response(200, json=answer(did(1), 3, content))
        return httpx.Response(200, content=data)
    monkeypatch.setattr(auth, "shared", lambda url=None, tok=None: contextlib.nullcontext(
        auth.http(url, tok, httpx.MockTransport(handler))))
    sign_in(ONE, "first")
    fetch = R.http_fetch(ONE, transport=httpx.MockTransport(handler))
    if works:
        assert fetch(did(1), 3) == (content, {sha: data})
        assert seen == [("one.test", "Bearer first"), ("one.test", "Bearer renewed")]
        return
    with pytest.raises(ST.Offline, match="signed in to"):
        fetch(did(1), 3)
    assert seen == [("one.test", "Bearer first")]
    with pytest.raises(ST.Offline, match="signed in to"):
        fetch(did(1), 3)  # (nor the content itself)
    assert len(seen) == 1


def test_every_client_for_an_address_has_that_servers_token():
    from openswx.collab import auth, net, updates
    sign_in(TWO, "second")
    for client in (auth.shared, auth.http):
        with client(TWO) as c:
            assert c.headers["authorization"] == "Bearer second"
        with client() as c:
            assert (str(c.base_url), c.headers["authorization"]) == (TWO, "Bearer second")
        with pytest.raises(auth.AuthError, match="signed in to"):
            client(ONE)
        with client(ONE, "") as c:
            assert "authorization" not in c.headers
    assert net.default_token(ONE) is None and net.default_token(TWO) == "second"
    other = type("Client", (), {"server": ONE})()
    assert updates._json(other, "/api/x") is None
    with pytest.raises(ST.Offline, match="not signed in"):
        updates.http_get(other)(did(1))
    with pytest.raises(DocumentError, match="signed in to"), commands_collab._server(ONE):
        pass


def test_the_server_and_its_token_are_read_as_one(monkeypatch):
    """Someone reads them while a sign-in has written the token and not yet the server."""
    from openswx.collab import auth
    sign_in(ONE, "first")
    got, reading, save = [], threading.Event(), auth._save_config

    def read():
        reading.set()
        got.append(auth.signed_in())

    def slow(d):
        t = threading.Thread(target=read)
        t.start()
        assert reading.wait(10)
        threads.append(t)
        save(d)
    threads = []
    monkeypatch.setattr(auth, "_save_config", slow)
    sign_in(TWO, "second")
    threads[0].join(10)
    assert [(server, token) for server, _, token in got] == [(TWO, "second")]
