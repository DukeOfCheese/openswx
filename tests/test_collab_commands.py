"""Tests: the collab_* commands and the page's feed on protocol 2, without a server: undo / redo state, lock
targets, reverting a change from history, history entries, the Cloud tab's lists kept for offline, a server
too old for this openswx, and the event stream's collaboration fields (only what changed)."""

import json
import time

import pytest

pytest.importorskip("openswx_collab_core")
msgpack = pytest.importorskip("msgpack")
httpx = pytest.importorskip("httpx")

from openswx import session as S  # noqa: E402
from openswx.collab import auth, store  # noqa: E402
from openswx.collab import commands_collab as CC  # noqa: E402
from openswx.core.document import DocumentError  # noqa: E402
from openswx.server.web_server import collab_changes  # noqa: E402
from test_collab_doc import OTHER, FakeNet, block_part, feature, rejected, settle, share  # noqa: E402
from test_collab_doc import _home  # noqa: E402, F401 (its fresh home and sign-in for every test here too)


@pytest.fixture
def net():
    return FakeNet()


# ------------------------------------------------------------------------------------ the document client


def test_undo_and_redo_state_follows_this_users_changes(net):
    doc = block_part()
    c = share(net, doc)
    st = c.status()
    assert not st["can_undo"] and not st["can_redo"]
    S.edit_feature("Boss-Extrude1", {"depth": 25})
    assert c.status()["can_undo"] and not c.status()["can_redo"]
    S.undo()
    assert not c.status()["can_undo"] and c.status()["can_redo"]
    S.redo()
    assert c.status()["can_undo"] and not c.status()["can_redo"]
    S.edit_feature("Boss-Extrude1", {"depth": 30})
    last = net.changes("doc1")[-1]["change_id"]
    c.on_frame(rejected(last, "stale"))  # (the server refused it: rolled back, nothing of it to undo)
    settle(c)
    assert feature(doc, "Boss-Extrude1")["params"]["depth"] == 25
    st = c.status()
    assert st["can_undo"] and not st["can_redo"]  # (the redo of the undo is still there to take back)


def test_lock_targets_name_what_a_person_sees(net):
    doc = block_part()
    c = share(net, doc)
    fid = feature(doc, "Boss-Extrude1")["id"]
    lock = {"client_id": OTHER, "user_id": "u2", "name": "Ada", "detached": False}
    c.on_frame(msgpack.packb({"t": "lock.changed", "locks": [{**lock, "path": ["features", fid]},
                                                             {**lock, "path": ["features"]}], "released": []}))
    settle(c)
    locks = c.status()["locks"]
    assert locks[f"features/{fid}"]["target"] == "Boss-Extrude1" and not locks[f"features/{fid}"]["mine"]
    assert locks["features"]["target"] == "structure"


def test_reverting_a_change_from_history_applies_the_servers_answer(net):
    doc = block_part()
    c = share(net, doc)
    fid = feature(doc, "Boss-Extrude1")["id"]
    asked = []

    def answer(m):
        if m["t"] != "change.revert":
            return None
        asked.append(m)
        if m["seq"] == 99:
            return msgpack.packb({"t": "change.revert.result", "request_id": m["request_id"], "ok": False,
                                  "ops": [], "code": "already_reverted", "message": "that change was taken back already"})
        return msgpack.packb({"t": "change.revert.result", "request_id": m["request_id"], "ok": True, "seq": 1,
                              "ops": [{"op": "set", "path": ["features", fid, "params", "depth"], "value": 7}]})
    net.answer = answer
    out = S.call("collab_revert", {"seq": 3})
    assert asked[0]["seq"] == 3 and out["reverted"] == 3
    deadline = time.time() + 10
    while feature(doc, "Boss-Extrude1")["params"]["depth"] != 7 and time.time() < deadline:
        time.sleep(0.02)
    assert feature(doc, "Boss-Extrude1")["params"]["depth"] == 7 and c.seq == 1
    with pytest.raises(S.CommandError, match="cannot revert change 99: that change was taken back already"):
        S.call("collab_revert", {"seq": 99})
    with pytest.raises(S.CommandError, match="seq is a change number"):
        S.call("collab_revert", {"seq": 0})


def test_reverting_needs_the_server(net):
    doc = block_part()
    share(net, doc)
    net.drop("doc1")
    with pytest.raises(S.CommandError, match="needs the collaboration server"):
        S.call("collab_revert", {"seq": 1})


# ----------------------------------------------------------------------------------------- REST answers


def test_history_entries_carry_the_author_and_leave_the_operations_out():
    e = CC._entry({"seq": 4, "author": "u1", "author_name": "Ada", "client_id": "u1.abcdefgh", "change_id": "c",
                   "time": 1.5, "ops": [{"op": "set"}], "command": "edit_feature", "reverts": None,
                   "reverted_by": 6, "broke": None})
    assert e["author"] == {"id": "u1", "name": "Ada"} and "ops" not in e and e["reverted_by"] == 6
    assert not e["by_server"]
    assert CC._entry({"seq": 5, "author": "u1", "author_name": "Ada", "client_id": None})["by_server"]


def test_a_server_on_an_older_protocol_is_said_to_be_too_old(monkeypatch):
    answers = {"protocol": 1}

    def handler(request):
        return httpx.Response(200, json={"name": "openswx-collab", "version": "0.1.9", "oauth": [], **answers})
    real = auth.http
    monkeypatch.setattr(auth, "http", lambda url, tok=None, transport=None: real(url, tok, httpx.MockTransport(handler)))
    info = S.call("collab_server_info", {"server": "http://old.test"})
    assert info["too_old"] and "protocol 1" in info["message"] and "needs protocol 2" in info["message"]
    answers["protocol"] = 2
    assert "too_old" not in S.call("collab_server_info", {"server": "http://new.test"})


# ------------------------------------------------------------------------------ the Cloud tab, offline


@pytest.fixture
def signed_in(monkeypatch, tmp_path):
    monkeypatch.setenv("OPENSWX_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(auth, "server", lambda: "http://collab.test:8787")
    who = {"id": "u1"}
    monkeypatch.setattr(auth, "user", lambda: dict(who))
    return who


def _unreachable():
    try:
        raise httpx.ConnectError("refused")
    except httpx.ConnectError as exc:
        err = DocumentError("cannot reach the collaboration server: refused")
        err.__cause__ = exc
        return err


def test_listings_are_kept_and_served_offline_for_the_same_account(signed_in):
    data = [{"id": "o1", "name": "Robotics", "projects": [{"id": "p1", "name": "Rover"}]}]
    got, extra = CC._listing("orgs", "", lambda: data)
    assert got == data and extra == {}

    def down():
        raise _unreachable()
    got, extra = CC._listing("orgs", "", down)
    assert got == data and extra["offline"] is True and extra["saved_at"] > 0
    assert CC._cached_project("rover")["id"] == "p1" and CC._cached_project("p1")["org_name"] == "Robotics"
    signed_in["id"] = "u2"  # (another account on this computer: nothing of the first one's)
    with pytest.raises(DocumentError, match="cannot reach"):
        CC._listing("orgs", "", down)
    assert CC._cached_project("rover") is None


def test_a_refusal_is_not_answered_from_what_was_kept(signed_in):
    CC._listing("orgs", "", lambda: [])

    def refused():
        raise DocumentError("listing organisations: the server asks you to sign in again")
    with pytest.raises(DocumentError, match="sign in again"):
        CC._listing("orgs", "", refused)


def test_documents_kept_here_are_marked(signed_in, tmp_path):
    host = CC._host()
    st = store.DocStore(host, "d1")
    st.snapshot(b"x")
    st.close()
    docs = [{"id": "d1"}, {"id": "d2"}]
    CC._kept_here(docs)
    assert [d["kept"] for d in docs] == [True, False]


# -------------------------------------------------------------------------------------- the event stream


def test_the_event_stream_sends_only_what_changed():
    sent: dict = {}
    st = {"revision": 3, "documents": [{"document_id": "d1", "state": "online", "pending": 0, "peers": []}]}
    first = collab_changes(sent, st, reset=True)
    assert first == {"documents": {"d1": {"document_id": "d1", "state": "online", "pending": 0, "peers": []}},
                     "gone": [], "reset": True}
    assert collab_changes(sent, st) == {"documents": {}, "gone": []}  # (nothing changed: nothing sent)
    st["documents"][0] = {"document_id": "d1", "state": "offline", "pending": 2, "peers": []}
    assert collab_changes(sent, st) == {"documents": {"d1": {"state": "offline", "pending": 2}}, "gone": []}
    st["documents"][0] = {"document_id": "d1", "state": "offline", "peers": []}  # (a field went: null)
    st["documents"].append({"document_id": "d2", "state": "connecting"})
    assert collab_changes(sent, st) == {"documents": {"d1": {"pending": None},
                                                      "d2": {"document_id": "d2", "state": "connecting"}}, "gone": []}
    st["documents"] = st["documents"][1:]
    assert collab_changes(sent, st) == {"documents": {}, "gone": ["d1"]}
    json.dumps(first)  # (as it goes on the stream)


def test_a_server_that_does_not_answer_holds_up_no_other_command():
    """collab_server_info, sign-in and the account's sign-in methods talk to the server without the command
    lock: a hanging server never freezes the rest of openswx."""
    import socket
    import threading
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(8)
    url = f"http://127.0.0.1:{srv.getsockname()[1]}"
    held, conns = [], []

    def accept():
        try:
            c = srv.accept()
        except OSError:
            return
        held.append(c)
        conns.append(c[0])
    threading.Thread(target=accept, daemon=True).start()
    calls = [("collab_server_info", {"server": url}),
             ("collab_sign_in", {"server": url, "email": "a@example.com", "password": "pw"})]
    done = []
    try:
        for name, args in calls:
            t = threading.Thread(target=lambda n=name, a=args: done.append(_try(n, a)), daemon=True)
            t.start()
            deadline = time.time() + 5
            while not held and time.time() < deadline:
                time.sleep(0.02)
            time.sleep(0.2)  # (the command is now waiting on the server)
            t0 = time.time()
            S.call("new_part", {"name": "Meanwhile"})  # (another command: runs at once)
            assert time.time() - t0 < 3 and t.is_alive()
            held.clear()
            threading.Thread(target=accept, daemon=True).start()
    finally:
        srv.close()
        for c in conns:  # (the waiting commands end now, with a plain error)
            c.close()


def _try(name, args):
    try:
        return S.call(name, args)
    except Exception as exc:  # noqa: BLE001 - the hanging server is closed at the end
        return exc


# ------------------------------------------------------------------- sign-in state: changed in one locked block


def _seen():
    """The sign-in state as a command sees it (under the command lock)."""
    from openswx.collab import ids
    with S.APP.lock:
        who = ids._signed_in()
        return auth.token(), auth.server(), (auth.user() or {}).get("id"), who[0] if who else None


def test_a_command_racing_a_sign_in_sees_the_old_state_or_the_new_never_a_mix(monkeypatch, tmp_path):
    import threading
    from openswx.collab import ids
    monkeypatch.setenv("OPENSWX_HOME", str(tmp_path / "h"))
    ids._forget()
    auth._save_token("old-token")
    auth._save_config({"server": "http://old.test", "user": {"id": "u1old", "name": "Ada"}})
    ids.set_user("u1old", "http://old.test")
    old = ("old-token", "http://old.test", "u1old", "u1old")
    during_post = []

    def handler(request):
        t = threading.Thread(target=lambda: during_post.append(_seen()))  # (the POST waits without the lock)
        t.start()
        t.join(5)
        return httpx.Response(200, json={"token": "new-token", "user": {"id": "u2new", "name": "Bob"}})
    real_http = auth.http
    monkeypatch.setattr(auth, "http", lambda url, tok=None, transport=None: real_http(url, tok, httpx.MockTransport(handler)))
    seen = []
    real_save = auth._save_token

    def save_token(tok):  # (a command arrives in the middle of saving the new sign-in)
        t = threading.Thread(target=lambda: seen.append(_seen()))
        t.start()
        t.join(0.3)
        real_save(tok)
        probes.append(t)
    probes = []
    monkeypatch.setattr(auth, "_save_token", save_token)
    S.call("collab_sign_in", {"server": "http://new.test", "email": "bob@example.com", "password": "pw"})
    for t in probes:
        t.join(5)
    assert during_post == [old]
    assert seen == [("new-token", "http://new.test", "u2new", "u2new")]  # (it waited for the whole of it)
    ids._forget()


def test_signing_out_while_a_part_opens_leaves_nothing_open(monkeypatch, tmp_path):
    import contextlib
    import threading
    from openswx.collab import doc as D
    from openswx.collab import ids
    monkeypatch.setenv("OPENSWX_HOME", str(tmp_path / "h"))
    ids._forget()
    url = "http://collab.test:8787"
    auth._save_token("tok")
    auth._save_config({"server": url, "user": {"id": "u1", "name": "Ada"}})
    outs = []

    def handler(request):
        if request.url.path.startswith("/api/documents/"):
            t = threading.Thread(target=lambda: outs.append(S.call("collab_sign_out")))  # (signs out meanwhile)
            t.start()
            t.join(10)
            return httpx.Response(200, json={"id": "a" * 32, "name": "Part", "kind": "part", "project_id": "p1"})
        return httpx.Response(204)
    mock = httpx.MockTransport(handler)
    monkeypatch.setattr(auth, "shared", lambda u=None, tok=None: contextlib.nullcontext(
        httpx.Client(base_url=u or url, transport=mock)))
    real_http = auth.http
    monkeypatch.setattr(auth, "http", lambda u, tok=None, transport=None: real_http(u, tok, mock))
    with pytest.raises(S.CommandError, match="signed out of the collaboration server meanwhile"):
        S.call("collab_open", {"document_id": "a" * 32})
    assert outs and outs[0]["signed_out"] is True
    assert not D.CLIENTS and auth.token() is None
    ids._forget()


def test_signing_out_while_a_part_waits_for_its_welcome(monkeypatch, tmp_path):
    """A part being opened is registered before its welcome comes (it has no document yet): signing out then
    works, stops it, and the opening fails."""
    import contextlib
    import threading
    from openswx.collab import doc as D
    from openswx.collab import ids
    monkeypatch.setenv("OPENSWX_HOME", str(tmp_path / "h"))
    ids._forget()
    url = "http://collab.test:8787"
    auth._save_token("tok")
    auth._save_config({"server": url, "user": {"id": "u1", "name": "Ada"}})

    def handler(request):
        if request.url.path.startswith("/api/documents/"):
            return httpx.Response(200, json={"id": "b" * 32, "name": "Wheel", "kind": "part", "project_id": "p1"})
        return httpx.Response(204)
    mock = httpx.MockTransport(handler)
    monkeypatch.setattr(auth, "shared", lambda u=None, tok=None: contextlib.nullcontext(
        httpx.Client(base_url=u or url, transport=mock)))
    real_http = auth.http
    monkeypatch.setattr(auth, "http", lambda u, tok=None, transport=None: real_http(u, tok, mock))
    silent = FakeNet()  # (connects, never welcomes)
    monkeypatch.setattr(D, "NETWORK", [silent])
    opened = []
    t = threading.Thread(target=lambda: opened.append(_try("collab_open", {"document_id": "b" * 32})))
    t.start()
    deadline = time.time() + 10
    while "b" * 32 not in D.CLIENTS and time.time() < deadline:
        time.sleep(0.02)
    assert D.CLIENTS["b" * 32].doc is None  # (waiting for the welcome)
    out = S.call("collab_sign_out")
    assert out["signed_out"] is True and out["stopped"] == ["Wheel"]
    t.join(10)
    assert not t.is_alive() and isinstance(opened[0], Exception) and "stopped" in str(opened[0])
    assert not D.CLIENTS and auth.token() is None
    ids._forget()


# ------------------------------------------------------------------------------------ sharing a part


def test_collab_enable_lets_go_of_the_lock_while_it_uploads_and_sends_edits_made_meanwhile(net, monkeypatch):
    """The part's content is taken under the command lock, uploaded without it, and the open part is switched
    over with the lock taken again: an edit made while the server was slow is the first change sent."""
    import contextlib
    import threading

    from openswx.collab import doc as D
    from test_collab_doc import SERVER, welcome
    inside, release = threading.Event(), threading.Event()
    created = {}

    def server(request):
        path = request.url.path
        if path == "/api/orgs":
            return httpx.Response(200, json=[{"id": "o1", "name": "Org"}])
        if path == "/api/orgs/o1/projects":
            return httpx.Response(200, json=[{"id": "p1", "name": "Rover"}])
        if path == "/api/projects/p1/documents" and request.method == "POST":
            inside.set()
            assert release.wait(10)
            created.update(json.loads(request.content))
            return httpx.Response(201, json={"id": "doc7", "name": created["name"], "project_id": "p1", "seq": 0})
        return httpx.Response(404)
    http = httpx.Client(base_url=SERVER, transport=httpx.MockTransport(server))
    monkeypatch.setattr(auth, "server", lambda: SERVER)
    monkeypatch.setattr(auth, "token", lambda: "tok")
    monkeypatch.setattr(auth, "shared", lambda *a, **k: contextlib.nullcontext(http))
    D.set_network(net)
    try:
        doc = block_part()
        out, err = [], []

        def run():
            try:
                out.append(S.call("collab_enable", {"project": "Rover"}, "ui"))
            except Exception as exc:  # noqa: BLE001
                err.append(exc)
        t = threading.Thread(target=run)
        t.start()
        assert inside.wait(10), "collab_enable never created the document"
        free = S.APP.lock.acquire(timeout=2)
        if free:
            try:
                S.edit_feature("Boss-Extrude1", {"depth": 42})  # (while the server is still answering)
            finally:
                S.APP.lock.release()
        release.set()
        t.join(20)
        assert free, "collab_enable held the command lock during the upload"
        assert not err, err
        assert out[0]["document_id"] == "doc7"
        sent_depth = next(f for f in created["content"]["features"] if f["name"] == "Boss-Extrude1")["params"]["depth"]
        assert sent_depth == 10  # (the content as it was when the share began)
        c = D.client_for(doc)
        assert c is not None and c.status()["pending"] == 1 and feature(doc, "Boss-Extrude1")["params"]["depth"] == 42
        net.connect("doc7", welcome(0, changes=[]))
        settle(c)
        [first] = net.changes("doc7")
        fid = feature(doc, "Boss-Extrude1")["id"]
        assert {"op": "set", "path": ["features", fid, "params", "depth"], "value": 42} in first["ops"]
    finally:
        D.set_network(None)
