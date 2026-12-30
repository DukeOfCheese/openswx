"""One cloud document asked for by several at once (agents, the page, an assembly): one connection and one tab for it,
whatever the others do meanwhile. And a job cancelled too late says that its change was made. One side is held still at
the critical moment (`Held`), never timed. The server and the network are the fakes of the offline collaboration tests
(collab_fakes.py): Base is at seq 3, Bracket at seq 5 with "Rev A" at seq 2, and the assembly Rig uses both."""
import contextlib
import json
import threading

import pytest

pytest.importorskip("openswx_collab_core")
httpx = pytest.importorskip("httpx")
pytest.importorskip("msgpack")

from openswx import session as S  # noqa: E402
from openswx.collab import auth, ids, states, store  # noqa: E402
from openswx.collab import commands_collab as cc  # noqa: E402
from openswx.collab import doc as D  # noqa: E402
from openswx.system import jobs  # noqa: E402
from collab_fakes import HOST, SERVER, settle  # noqa: E402
from test_collab_asm_commands import ASM, BASE, BRACKET, assembly_of, ref_of, world  # noqa: E402, F401
from test_collab_doc import _home, block_part  # noqa: E402, F401
from test_overlap import Meanwhile, before  # noqa: E402


class Held:
    """Called at the critical moment, it stands still there (the first `times` calls) until `go()`."""

    def __init__(self, times=1):
        self.times, self.there, self.open = times, threading.Event(), threading.Event()

    def __call__(self):
        if self.times > 0:
            self.times -= 1
            self.there.set()
            assert self.open.wait(30), "never let go"

    def reached(self):
        assert self.there.wait(20), "the critical moment never came"

    def go(self):
        self.open.set()


def opening(document_id):
    return Meanwhile(lambda: S.call("collab_open", {"document_id": document_id}))


def tabs_of(document_id):
    c = D.CLIENTS[document_id]
    return [n for n, d in S.APP.documents.items() if d is c.doc]


def names():
    return [f["name"] for f in S.APP.active_doc.features]


@pytest.fixture
def cloud(world, monkeypatch):  # noqa: F811
    """`world`, with the attached clients noted, a sign-in that can end, and places to hold still at."""
    world.attached, world.token = [], ["tok"]
    world.silent = set()  # (documents whose first connection gets no welcome until `world.answer`)
    answers = world.net.on_attach

    def on_attach(client):
        world.attached.append(client)
        if client.doc_id in world.silent:
            world.silent.discard(client.doc_id)
            waiting.set()
            return
        answers(client)
    waiting = threading.Event()
    world.waits = lambda: waiting.wait(20) or pytest.fail("nothing waited for a welcome")
    world.answer = lambda client: answers(client)
    world.net.on_attach = on_attach
    monkeypatch.setattr(auth, "token", lambda: world.token[0])

    def forget():
        tok, world.token[0] = world.token[0], None
        return tok, SERVER
    monkeypatch.setattr(auth, "forget", forget)
    monkeypatch.setattr(auth, "logout", lambda url, tok: None)
    yield world
    assert not getattr(cc, "_OPENING", None), "an opening was never given back"


def hold_request(monkeypatch, cloud, method, path, held):
    """Hold still just before the server answers `method path`."""
    real = cloud.fake.handler

    def handler(request):
        if request.method == method and request.url.path == path:
            held()
        return real(request)
    mock = httpx.MockTransport(handler)
    monkeypatch.setattr(auth, "shared", lambda u=None, tok=None: contextlib.nullcontext(
        httpx.Client(base_url=u or SERVER, transport=mock)))


def one_connection(cloud, document_id):
    """The document is open once: one tab, one client, and that client's connection is up."""
    c = D.CLIENTS[document_id]
    settle(c)  # (opened from disk, it is shown before the applier has read the welcome)
    assert not c.closed and cloud.net.clients[document_id] is c and c.status()["online"]
    assert len(tabs_of(document_id)) == 1 and len(S.APP.documents) == len({id(d) for d in S.APP.documents.values()})
    assert [d for d in S.APP.documents.values() if getattr(d, "_collab", None) is None] == []
    return c


# --- the same document at once ----------------------------------------------------------------------------------

def test_open_while_the_same_one_waits_for_the_server(cloud, monkeypatch):
    held = Held()
    hold_request(monkeypatch, cloud, "GET", f"/api/documents/{BASE}", held)
    first, second = opening(BASE), opening(BASE)
    first(), held.reached(), second()
    held.go()
    a, b = first.end(), second.end()
    assert a["document_id"] == b["document_id"] == BASE and a["document"] == b["document"] == "Base"
    assert len(cloud.attached) == 1 and cloud.fake.count("GET", f"/api/documents/{BASE}") == 1
    one_connection(cloud, BASE)


def test_open_while_the_same_one_waits_for_its_welcome(cloud):
    """The second one used to close the first one's connection."""
    cloud.silent.add(BASE)
    first, others = opening(BASE), [opening(BASE) for _ in range(3)]
    first(), cloud.waits()
    [o() for o in others]
    assert S.call("list_documents")["documents"] == []  # (other commands run meanwhile, and no half document shows)
    cloud.answer(cloud.attached[0])
    got = [o.end() for o in (first, *others)]
    assert {r["document"] for r in got} == {"Base"} and len(cloud.attached) == 1
    one_connection(cloud, BASE)


def test_a_page_opening_from_home_while_an_agent_opens_it(cloud):
    cloud.silent.add(BASE)
    agent = opening(BASE)
    agent(), cloud.waits()
    page = Meanwhile(lambda: S.call("files_open", {"root": "cloud", "key": f"doc:{BASE}"}, "ui"))
    page()
    cloud.answer(cloud.attached[0])
    assert agent.end()["document"] == page.end()["document"] == "Base"
    assert page.result["opened"] == BASE and len(cloud.attached) == 1
    one_connection(cloud, BASE)


def test_open_while_the_same_one_is_closing(cloud, monkeypatch):
    """Its tab was closed and its client is letting the store go: the open waits for that without the command lock, and
    gets a new client with the offline queue."""
    S.collab_open(BASE)
    old, held = D.CLIENTS[BASE], Held()
    real = old.store.close
    monkeypatch.setattr(old.store, "close", lambda: (held(), real())[1])
    S.close_document(S.APP.active)
    closing = Meanwhile(old.close)
    closing(), held.reached()
    again = opening(BASE)
    again()
    free = S.APP.lock.acquire(timeout=5)
    assert free, "the command lock was held while the other one closed"
    S.APP.lock.release()
    held.go()
    closing.end()
    assert again.end()["document"] == "Base"
    c = one_connection(cloud, BASE)
    assert c is not old and c.store is not None


def test_open_while_it_reconnects(cloud):
    S.collab_open(BASE)
    c = D.CLIENTS[BASE]
    cloud.net.drop(BASE)
    both = [opening(BASE), opening(BASE)]
    [o() for o in both]
    assert [o.end()["document"] for o in both] == ["Base", "Base"]
    assert cloud.attached == [c] and D.CLIENTS[BASE] is c and not c.closed and len(tabs_of(BASE)) == 1
    cloud.answer(c)
    settle(c)
    one_connection(cloud, BASE)


def test_the_first_one_fails(cloud, monkeypatch):
    held = Held()
    hold_request(monkeypatch, cloud, "GET", f"/api/documents/{BASE}", held)
    first, others = opening(BASE), [opening(BASE), opening(BASE)]
    first(), held.reached()
    [o() for o in others]
    cloud.fake.fail[f"/api/documents/{BASE}"] = 500
    held.go()
    for o in (first, *others):
        with pytest.raises(S.CommandError, match="opening the cloud document"):
            o.end()
    assert S.APP.documents == {} and D.CLIENTS == {} and not cloud.attached
    assert cloud.fake.count("GET", f"/api/documents/{BASE}") == 1  # (they asked for the same: one answer for all)
    cloud.fake.fail.clear()
    S.collab_open(BASE)
    one_connection(cloud, BASE)


def test_two_different_documents_open_side_by_side(cloud):
    cloud.silent.add(BASE)
    base = opening(BASE)
    base(), cloud.waits()
    assert S.call("collab_open", {"document_id": BRACKET})["document"] == "Bracket"  # (Base still waits)
    assert D.CLIENTS[BASE].doc is None
    cloud.answer(D.CLIENTS[BASE])
    base.end()
    one_connection(cloud, BASE), one_connection(cloud, BRACKET)


def test_a_batch_that_opens_what_is_being_opened_says_so(cloud):
    """A batch keeps the command lock, which the other one needs to finish: waiting would stop both."""
    cloud.silent.add(BASE)
    first = opening(BASE)
    first(), cloud.waits()
    batch = Meanwhile(lambda: S.call("batch", {"commands": [{"name": "collab_open", "args": {"document_id": BASE}}]}))
    batch()
    batch.thread.join(20)
    if batch.thread.is_alive():  # (it waits with the lock held: let it go, or the whole run stands still)
        for o in list(cc._OPENING.values()):
            o.end()
        batch.thread.join(20)
        pytest.fail("the batch waited, keeping the command lock")
    with pytest.raises(S.CommandError, match="being opened just now"):
        batch.end()
    cloud.answer(cloud.attached[0])
    first.end()
    one_connection(cloud, BASE)


def test_who_signs_in_again_does_not_get_the_old_sign_in_s_refusal(cloud):
    """The second one asked signed in anew: that the first one's sign-in ended is no answer to it."""
    cloud.silent.add(BASE)
    first, second = opening(BASE), opening(BASE)
    first(), cloud.waits()
    cloud.token[0] = "tok2"
    second()
    cloud.answer(cloud.attached[0])
    with pytest.raises(S.CommandError, match="signed out"):
        first.end()
    assert second.end()["document"] == "Base"
    one_connection(cloud, BASE)


def test_a_document_still_opening_has_nothing_to_act_on_or_to_read(cloud):
    """Its client is there, with an empty stand-in for the document: neither a lock nor a state is taken from it."""
    cloud.silent.add(BASE)
    part = opening(BASE)
    part(), cloud.waits()
    with pytest.raises(S.CommandError, match="no cloud document .* is open"):
        S.call("collab_lock", {"features": ["structure"], "document": BASE})
    assert states.from_open_client(HOST, BASE) is None
    cloud.answer(cloud.attached[0])
    part.end()
    seq, content = states.from_open_client(HOST, BASE)
    assert seq == 3 and [f["name"] for f in content["features"]] == ["Sketch1", "Boss-Extrude1"]


def test_a_document_closed_as_it_opens_shows_no_tab(cloud, monkeypatch):
    """A move opens documents with the command lock let go, so one can be closed (deleted on the server) between its
    welcome and its tab."""
    real = D.DocClient.open.__func__

    def closed(cls, *args, **kw):
        doc = real(cls, *args, **kw)
        D.CLIENTS[BASE].close()
        return doc
    monkeypatch.setattr(D.DocClient, "open", classmethod(closed))
    with pytest.raises(S.DocumentError, match="closed while it opened"):
        cc.open_cloud_document(BASE)
    assert S.APP.documents == {} and D.CLIENTS == {}


# --- cancelled jobs ---------------------------------------------------------------------------------------------

def test_the_first_one_s_job_is_cancelled(cloud):
    """Its open ends, leaving nothing; the other one, which nobody cancelled, opens the document."""
    cloud.silent.add(BASE)
    jid = S.call("start_job", {"name": "collab_open", "args": {"document_id": BASE}})["id"]
    cloud.waits()
    second = opening(BASE)
    second()
    assert S.call("cancel_job", {"id": jid})["cancel_requested"]
    jobs.wait(jid, 20)
    assert S.job_status(jid)["state"] == "cancelled"
    assert second.end()["document"] == "Base"
    assert len(cloud.attached) == 2 and cloud.attached[0].closed
    one_connection(cloud, BASE)


def test_a_waiting_one_s_job_is_cancelled(cloud):
    cloud.silent.add(BASE)
    first = opening(BASE)
    first(), cloud.waits()
    jid = S.call("start_job", {"name": "collab_open", "args": {"document_id": BASE}})["id"]
    S.call("cancel_job", {"id": jid})
    jobs.wait(jid, 20)
    assert S.job_status(jid)["state"] == "cancelled"
    cloud.answer(cloud.attached[0])
    first.end()
    assert len(cloud.attached) == 1
    one_connection(cloud, BASE)


def test_an_assembly_s_job_is_cancelled_while_its_parts_are_fetched(cloud, monkeypatch):
    held = Held()
    hold_request(monkeypatch, cloud, "GET", f"/api/documents/{BRACKET}/content", held)
    jid = S.call("start_job", {"name": "collab_open", "args": {"document_id": ASM}})["id"]
    held.reached()
    S.call("cancel_job", {"id": jid})
    held.go()
    jobs.wait(jid, 20)
    assert S.job_status(jid)["state"] == "cancelled" and D.CLIENTS == {} and S.APP.documents == {}
    S.collab_open(ASM)
    assert all(x.placeholder is None for x in S.APP.asm.components)


def test_a_new_cloud_part_whose_job_is_cancelled_is_opened_all_the_same(cloud):
    """It is made on the server by then: the job says that it was."""
    held = Held()
    real = cloud.net.on_attach
    cloud.net.on_attach = lambda client: (held(), real(client))
    jid = S.call("start_job", {"name": "collab_new_part", "args": {"project": "Rover", "name": "Pin"}})["id"]
    held.reached()
    S.call("cancel_job", {"id": jid})
    held.go()
    jobs.wait(jid, 20)
    st = S.job_status(jid)
    assert st["state"] == "done" and st["cancel_too_late"] is True and "kept" in st["message"]
    assert st["result"]["document_id"] in cloud.fake.docs
    one_connection(cloud, st["result"]["document_id"])


def handed_over(cloud, monkeypatch, method="POST", path="/api/projects/p1/documents"):
    """Someone opens each document the moment the server has made it, and gets no welcome yet: [its opening]."""
    real, seen = cloud.fake.handler, []

    def handler(request):
        r = real(request)
        if request.method == method and request.url.path == path:
            did = r.json()["id"]
            cloud.silent.add(did)
            seen.append(opening(did))
            seen[0](), cloud.waits()
        return r
    mock = httpx.MockTransport(handler)
    monkeypatch.setattr(auth, "shared", lambda u=None, tok=None: contextlib.nullcontext(
        httpx.Client(base_url=u or SERVER, transport=mock)))
    return seen


def cancelled_while_it_waits(monkeypatch, name, args):
    """Run `name` as a job, cancelled once it waits for someone else's open; the job, ended."""
    waits, real = threading.Event(), cc._not_cancelled
    monkeypatch.setattr(cc, "_not_cancelled", lambda: (waits.set(), real())[1])
    jid = S.call("start_job", {"name": name, "args": args}, "ui")["id"]
    assert waits.wait(20), "it did not wait"
    assert S.call("cancel_job", {"id": jid})["cancel_requested"]
    jobs.wait(jid, 20)
    return S.job_status(jid)


def test_a_share_that_waits_for_someone_s_open_can_be_cancelled(cloud, monkeypatch):
    """The cloud document is made: the job says so, and that the part shared stayed local."""
    local = block_part()
    seen = handed_over(cloud, monkeypatch)
    st = cancelled_while_it_waits(monkeypatch, "collab_enable", {"project": "Rover", "name": "Block"})
    assert st["state"] == "done" and st["cancel_too_late"] is True
    assert st["result"]["opened_meanwhile"] and st["result"]["document_id"] in cloud.fake.docs
    assert D.client_for(local) is None and any(d is local for d in S.APP.documents.values())
    cloud.answer(cloud.attached[0])
    assert seen[0].end()["document_id"] == st["result"]["document_id"] and len(cloud.attached) == 1


def test_a_new_part_that_waits_for_someone_s_open_can_be_cancelled(cloud, monkeypatch):
    seen = handed_over(cloud, monkeypatch)
    st = cancelled_while_it_waits(monkeypatch, "collab_new_part", {"project": "Rover", "name": "Pin"})
    assert st["state"] == "error" and st["cancel_too_late"] is True and "it is in the Cloud" in st["error"]
    cloud.answer(cloud.attached[0])
    one_connection(cloud, seen[0].end()["document_id"])


# --- assemblies and versions ------------------------------------------------------------------------------------

def test_an_assembly_opens_while_one_of_its_parts_is_opened_by_hand(cloud):
    cloud.silent.add(BASE)
    part = opening(BASE)
    part(), cloud.waits()
    S.call("collab_open", {"document_id": ASM})
    assert {x.name: x.placeholder for x in S.APP.asm.components} == {"Base-1": None, "Bracket-1": None,
                                                                    "Bracket-2": None}
    cloud.answer(D.CLIENTS[BASE])
    part.end()
    one_connection(cloud, BASE), one_connection(cloud, ASM)


def test_a_component_is_edited_in_context_while_its_part_is_opened_by_hand(cloud):
    S.collab_open(ASM)
    cloud.silent.add(BASE)
    by_hand = opening(BASE)
    by_hand(), cloud.waits()
    in_context = Meanwhile(lambda: S.call("edit_in_context", {"component": "Base-1"}))

    def activate_assembly():
        S.APP.active = tabs_of(ASM)[0]
    activate_assembly()
    in_context()
    cloud.answer(D.CLIENTS[BASE])
    by_hand.end()
    assert in_context.end()["document_id"] == BASE
    assert [c.doc_id for c in cloud.attached] == [ASM, BASE]
    one_connection(cloud, BASE)
    S.return_to_assembly()


def test_a_tab_opened_by_hand_is_not_closed_by_an_edit_in_context_that_fails(cloud):
    """The component turns out to be an assembly: only a tab the edit opened itself goes again."""
    S.collab_open(ASM)
    D.CLIENTS[ASM].resolved.kinds[BRACKET] = None  # (not known before it opens)
    cloud.fake.docs[BRACKET]["kind"] = "assembly"
    cloud.fake.states[(BRACKET, 5)] = assembly_of((BASE, 3))
    cloud.silent.add(BRACKET)
    by_hand = opening(BRACKET)
    by_hand(), cloud.waits()
    in_context = Meanwhile(lambda: S.call("edit_in_context", {"component": "Bracket-1"}))
    in_context()
    cloud.answer(D.CLIENTS[BRACKET])
    by_hand.end()
    with pytest.raises(S.CommandError, match="is not a part"):
        in_context.end()
    one_connection(cloud, BRACKET)


def test_a_component_inserted_while_its_part_opens_is_not_pinned_to_nothing(cloud):
    """A part still waiting for its welcome has no state yet: the latest is the server's, seq 3."""
    S.collab_open(ASM)
    asm = S.APP.asm
    cloud.silent.add(BASE)
    part = opening(BASE)
    part(), cloud.waits()
    got = S.call("insert_component", {"document_id": BASE})
    assert got["seq"] == 3 and ref_of(asm, got["component"]) == {"document": BASE, "seq": 3}
    cloud.answer(D.CLIENTS[BASE])
    part.end()
    one_connection(cloud, BASE)


def test_a_version_is_read_while_the_live_part_opens(cloud):
    cloud.silent.add(BRACKET)
    live = opening(BRACKET)
    live(), cloud.waits()
    assert S.call("collab_fetch_state", {"document_id": BRACKET, "version": "Rev A"})["seq"] == 2
    cloud.answer(D.CLIENTS[BRACKET])
    live.end()
    assert one_connection(cloud, BRACKET).seq == 5


def test_what_is_kept_of_a_part_is_looked_up_while_it_opens(cloud, monkeypatch):
    """The short look into its store used to make the open think another window had it: no offline queue."""
    S.collab_open(BASE)
    S.close_document(S.APP.active)
    D.CLIENTS[BASE].close()
    held = Held()
    before(monkeypatch, store.DocStore, "read_meta", held)
    look = Meanwhile(lambda: cc._stored_meta(SERVER, BASE))
    look(), held.reached()
    again = opening(BASE)
    again()
    held.go()
    assert look.end()["name"] == "Base"
    again.end()
    assert one_connection(cloud, BASE).status()["offline_store"]


def kept_here(cloud):
    """Base opened before: its store is on this computer, and no tab or client has it."""
    S.collab_open(BASE)
    S.close_document(S.APP.active)
    D.CLIENTS[BASE].close()


def opened_beside(cloud, monkeypatch, owner, moment, fn):
    """`fn`, which takes Base's store for itself, held still just before `owner.moment` while Base is opened: what fn
    returned, with Base open and its changes kept on disk."""
    held = Held()
    before(monkeypatch, owner, moment, held)
    other = Meanwhile(fn)
    other(), held.reached()
    again = opening(BASE)
    again()
    held.go()
    out = other.end()
    again.end()
    assert one_connection(cloud, BASE).status()["offline_store"], "it opened without its store"
    return out


def test_a_part_opens_while_it_is_copied_out_offline(cloud, monkeypatch):
    from openswx.files import transfer
    from openswx.files.cloud import Cloud
    kept_here(cloud)
    got = opened_beside(cloud, monkeypatch, store.DocStore, "load",
                        lambda: transfer._stored_content(Cloud(SERVER, {"id": "u1"}), BASE))
    assert [f["name"] for f in got["features"]] == ["Sketch1", "Boss-Extrude1"]


def test_a_part_opens_while_its_store_is_removed(cloud, monkeypatch):
    """The server said it was gone (no access); given back meanwhile, it opens with a store of its own."""
    kept_here(cloud)
    got = opened_beside(cloud, monkeypatch, store.DocStore, "remove", lambda: store.forget_document(HOST, BASE))
    assert got.outcome == store.REMOVED
    assert (ids.folder() / "docs" / HOST / BASE / "snapshot.bin").exists()


def test_a_part_opens_while_what_is_kept_of_it_is_edited(cloud, monkeypatch):
    kept_here(cloud)
    assert opened_beside(cloud, monkeypatch, store.DocStore, "read_meta",
                         lambda: store.DocStore.edit_meta_of(HOST, BASE, lambda meta: {"watch": ["ab" * 16]}))
    assert "ab" * 16 in D.CLIENTS[BASE].watch


# --- signing out ------------------------------------------------------------------------------------------------

def test_sign_out_while_two_open_it(cloud):
    """Both hear of it, nothing is left open, and what is kept here is not an empty document."""
    cloud.silent.add(BASE)
    first, second = opening(BASE), opening(BASE)
    first(), cloud.waits(), second()
    assert S.call("collab_sign_out")["stopped"] == ["Base"]
    for o in (first, second):
        with pytest.raises(S.CommandError, match="signed out|sign_in"):
            o.end()
    assert D.CLIENTS == {} and S.APP.documents == {}
    assert not (ids.folder() / "docs" / HOST / BASE / "snapshot.bin").exists()
    cloud.token[0] = "tok2"
    S.collab_open(BASE)
    assert names() == ["Sketch1", "Boss-Extrude1"]
    one_connection(cloud, BASE)


def test_sign_out_while_the_open_gives_up(cloud, monkeypatch):
    """The sign-out closes the client at the moment its open ends: they take turns at its store. (A move opens
    documents with the command lock let go; a command that opens one waits for the sign-out's lock first.)"""
    cloud.silent.add(BASE)
    first, held = Meanwhile(lambda: cc.open_cloud_document(BASE)), Held()
    first(), cloud.waits()
    c = D.CLIENTS[BASE]
    before(monkeypatch, c.store, "close", held)
    out = Meanwhile(lambda: S.call("collab_sign_out"))
    waits = threading.Event()
    before(monkeypatch, c, "wait_closed", waits.set)
    out(), held.reached()  # (closing it; the open has seen that and wants to clean up)
    while first.thread.is_alive() and not waits.wait(0.05):
        pass
    assert waits.is_set() and c.store is not None, "the open let the store go beside the close"
    held.go()
    assert out.end()["signed_out"]
    with pytest.raises(S.DocumentError, match="signed out"):
        first.end()
    assert D.CLIENTS == {} and c.store is None


def test_sign_out_while_an_assembly_s_parts_are_fetched(cloud, monkeypatch):
    held = Held()
    hold_request(monkeypatch, cloud, "GET", f"/api/documents/{BRACKET}/content", held)
    rig = opening(ASM)
    rig(), held.reached()
    assert S.call("collab_sign_out")["signed_out"]
    held.go()
    with pytest.raises(S.CommandError, match="signed out"):
        rig.end()
    assert D.CLIENTS == {} and S.APP.documents == {}


# --- sharing ----------------------------------------------------------------------------------------------------

def test_a_part_opened_from_the_cloud_while_it_is_being_shared(cloud, monkeypatch):
    """The server lists the new document before the share has its answer. Whoever opened it keeps the connection; the
    part shared stays local, and the answer says so."""
    local = block_part()
    real, seen = cloud.fake.handler, []

    def handler(request):
        r = real(request)
        if request.method == "POST" and request.url.path == "/api/projects/p1/documents":
            did = r.json()["id"]
            seen.append(opening(did))
            seen[0]()  # (it opens while the answer is on its way)
            seen[0].thread.join(20)  # (a slow computer may need more than WAIT)
            assert not seen[0].thread.is_alive(), "the share held off the open"
        return r
    mock = httpx.MockTransport(handler)
    monkeypatch.setattr(auth, "shared", lambda u=None, tok=None: contextlib.nullcontext(
        httpx.Client(base_url=u or SERVER, transport=mock)))
    out = S.call("collab_enable", {"project": "Rover", "name": "Block"}, "ui")
    seen[0].end()
    did = out["document_id"]
    assert out["opened_meanwhile"] and "stays a local part" in out["message"]
    assert len(cloud.attached) == 1 and not cloud.attached[0].closed and cloud.net.clients[did] is cloud.attached[0]
    assert D.client_for(local) is None and any(d is local for d in S.APP.documents.values())


def test_a_part_opened_from_the_cloud_as_its_share_switches_over(cloud, monkeypatch):
    local, opened = block_part(), []
    real = D.DocClient.open.__func__

    def switch(cls, server, doc_id, meta, **kw):
        if kw.get("content") is not None:
            opened.append(opening(doc_id))
            opened[0]()
        return real(cls, server, doc_id, meta, **kw)
    monkeypatch.setattr(D.DocClient, "open", classmethod(switch))
    cloud.net.on_attach = cloud.attached.append
    out = S.call("collab_enable", {"project": "Rover"}, "ui")
    assert opened[0].end()["document_id"] == out["document_id"]
    assert len(cloud.attached) == 1 and D.CLIENTS[out["document_id"]].doc is local


# --- a cancel that comes too late --------------------------------------------------------------------------------

def finished_after_a_cancel(monkeypatch, name, args, owner, moment):
    """Run `name` as a job, cancelled just before `owner.moment`."""
    held = Held()
    before(monkeypatch, owner, moment, held)
    jid = S.call("start_job", {"name": name, "args": args})["id"]
    held.reached()
    assert S.cancel_job(jid)["cancel_requested"]
    held.go()
    jobs.wait(jid, 20)
    return S.job_status(jid)


def test_a_cancelled_job_whose_change_was_made_says_so(monkeypatch):
    doc = block_part()
    st = finished_after_a_cancel(monkeypatch, "set_custom_property", {"name": "Rev", "value": "7"}, S, "_journal")
    assert doc.properties["Rev"] == "7"
    assert st["state"] == "done" and st["cancel_too_late"] is True and st["result"] is not None
    assert "kept" in st["message"]


def test_a_cancelled_job_that_wrote_its_file_says_so(monkeypatch, tmp_path):
    block_part()
    import build123d
    out = tmp_path / "Block.step"
    st = finished_after_a_cancel(monkeypatch, "export_file", {"path": str(out)}, build123d, "export_step")
    assert out.is_file() and st["state"] == "done" and st["cancel_too_late"] is True


def test_a_cancelled_job_that_fails_says_why(monkeypatch):
    block_part()
    st = finished_after_a_cancel(monkeypatch, "extrude", {"sketch": "Nope", "depth": 1}, S.PartDocument, "add_feature")
    assert st["state"] == "error" and st["cancel_too_late"] is True and "Nope" in st["error"]


def test_a_cancelled_calculation_is_cancelled(monkeypatch):
    from openswx.manufacturing import printing
    block_part()
    st = finished_after_a_cancel(monkeypatch, "print_orientation", {}, printing, "orientations")
    assert st["state"] == "cancelled" and "result" not in st and "cancel_too_late" not in st


def test_a_cancelled_study_whose_result_others_use_says_so(monkeypatch, tmp_path):
    """The next cam_gcode writes the cancelled job's toolpaths (3 mm, not 6): it was done."""
    from openswx.commands import mfg
    block_part()
    S.cam_generate(tool_diameter=6.0)
    first = S.cam_gcode()["gcode"]
    st = finished_after_a_cancel(monkeypatch, "cam_generate", {"tool_diameter": 3.0}, mfg, "_cam_summary")
    assert S.cam_gcode()["gcode"] != first
    assert st["state"] == "done" and st["cancel_too_late"] is True and st["result"]["tools"][0]["diameter"] == 3.0


def left_behind():
    """All that a command could leave for a later one: the open documents and what the application keeps, by value."""
    def value(v):
        if isinstance(v, dict):
            return {str(k): value(x) for k, x in v.items()}
        if isinstance(v, (list, tuple)):
            return [value(x) for x in v]
        if hasattr(v, "tobytes"):
            return v.tobytes()
        return v if v is None or isinstance(v, (str, int, float, bool)) else id(v)
    app = {k: value(v) for k, v in vars(S.APP).items() if k not in ("lock", "running", "log", "logged", "version")}
    return app, {n: (d.revision, d.dirty, len(d._undo), json.dumps(d.to_dict(), default=str))
                 for n, d in S.APP.documents.items()}


# what jobs._LEAVES_NOTHING names, each with arguments it can run with on `studied` ("Pair": an assembly)
NOTHING = {
    "harmonic_run": {"f_min": 10, "f_max": 100, "points": 3, "modes": 1, "element_size": 5, "mesh": "voxel"},
    "step_response_run": {"duration": 0.01, "points": 5, "modes": 1, "element_size": 5, "mesh": "voxel"},
    "plastics_gate_advisor": {"candidates": 1}, "print_orientation": {}, "thickness_analysis": {},
    "undercut_analysis": {}, "body_interference": {}, "clearance_verification": {}, "check_interference": {}}
IN_ASSEMBLY = {"clearance_verification", "check_interference"}
# and commands that read the part only, but keep their result (run in this order)
KEEPING = {
    "cam_generate": {}, "cam_finish_3d": {"tool_diameter": 6.0}, "plastics_fill": {"gates": [[0, 0, 10]]},
    "simulation_run": {"element_size": 5, "mesh": "voxel"}, "fatigue_run": {},
    "simulation_convergence": {"element_sizes": [6, 5]}, "frequency_run": {"modes": 1, "element_size": 5, "mesh": "voxel"},
    "flow_simulation": {"cells_across": 6}}


@pytest.fixture
def studied():
    """A block with a material, a fixture and a load, and an assembly of two of it."""
    block_part()
    S.set_material("AISI 1020")
    faces = [f["id"] for f in S.get_topology()["faces"]]
    S.simulation_add_fixture(faces[0])
    S.simulation_add_force(faces[1], force=[0, 0, -10])
    part = S.APP.active
    S.new_assembly("Pair")
    S.insert_component(part)
    S.insert_component(part)
    S.activate_document(part)


def test_a_calculation_whose_late_result_is_dropped_leaves_nothing(studied):
    """`mutates=False` is no proof of that: each one is run, and what is there afterwards compared."""
    assert set(NOTHING) == jobs._LEAVES_NOTHING
    part = S.APP.active
    for name, args in NOTHING.items():
        S.activate_document("Pair" if name in IN_ASSEMBLY else part)
        was = left_behind()
        S.call(name, args)
        assert left_behind() == was, f"{name} left something behind: take it out of jobs._LEAVES_NOTHING"


def test_the_comparison_sees_a_result_that_is_kept(studied):
    for name, args in KEEPING.items():
        was = left_behind()
        S.call(name, args)
        assert left_behind() != was, name
        assert name not in jobs._LEAVES_NOTHING


def test_a_job_nobody_cancelled_is_only_done():
    block_part()
    jid = S.call("start_job", {"name": "set_custom_property", "args": {"name": "Rev", "value": "7"}})["id"]
    jobs.wait(jid, 20)
    st = S.job_status(jid)
    assert st["state"] == "done" and "cancel_too_late" not in st and st["message"] is None
    assert not S.cancel_job(jid)["cancel_requested"]
