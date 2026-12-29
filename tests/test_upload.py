"""/api/upload with the file itself as the body (application/octet-stream): it is written to disk as it arrives."""
import asyncio
import contextlib
import errno
import http.client
import json
import logging
import math
import os
import random
import socket
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import quote

import pytest
import uvicorn
from fastapi.testclient import TestClient

from openswx import session as S
from openswx.server import security
from openswx.server.web_server import _temp_path, create_app

BASE = "http://127.0.0.1:8765"
RAW = "application/octet-stream"
TOKEN = "upload-test-token-0123456789abcdefghijklmnopqrstuv"
NOT_WHOLE = "the file did not arrive whole; try again"


@pytest.fixture
def staging(tmp_path, monkeypatch):
    """The system temp folder of this test: what an upload leaves behind is all there is in it."""
    folder = tmp_path / "staging"
    folder.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(folder))
    return folder


@pytest.fixture
def web():
    with TestClient(create_app(mount_mcp=False, token=None), base_url=BASE) as c:
        yield c


def head(name="part.step", mode="stage", **more):
    return {"Content-Type": RAW, "X-Openswx-Filename": quote(name, safe=""), "X-Openswx-Mode": mode, **more}


def noise(size):
    return random.Random(size).randbytes(size)


def left(staging):
    return sorted(p.relative_to(staging).as_posix() for p in staging.rglob("*"))


def cylinder_file(tmp_path, name="Sent"):
    """A saved part: a cylinder of radius 5 and height 2 mm."""
    S.new_part(name)
    sk = S.create_sketch("Top")["sketch"]
    S.sketch_circle(sk, [0, 0], 5)
    S.extrude(sk, 2)
    file = tmp_path / f"{name}.oswprt"
    S.call("save_part", {"path": str(file)}, "ui")
    S.call("close_document", {})
    return file


def test_the_file_is_staged_byte_for_byte(staging, web):
    data = noise(5 * 1024 * 1024 + 7)
    r = web.post("/api/upload", content=data, headers=head("blob.step"))
    assert r.status_code == 200 and r.json()["ok"], r.text
    path = Path(r.json()["result"]["path"])
    assert path.name == "blob.step" and path.parent.parent == staging.resolve()
    assert path.read_bytes() == data
    assert not S.APP.documents


def test_open_and_import_work_and_are_the_users_action(tmp_path, staging, web, monkeypatch):
    file = cylinder_file(tmp_path)
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setenv("OPENSWX_WORKSPACE", str(ws))  # (limits agents only)
    r = web.post("/api/upload", content=file.read_bytes(), headers=head("Sent.oswprt", "open"))
    assert r.json()["ok"], r.text
    assert S.APP.log[-1]["command"] == "open_part" and S.APP.log[-1]["origin"] == "ui"
    assert S.get_mass_properties()["volume"] == pytest.approx(math.pi * 5**2 * 2, rel=1e-6)
    # import goes into the document the page names, though another is active by then
    step = tmp_path / "Sent.step"
    S.call("export_file", {"path": str(step), "format": "step"}, "ui")
    S.new_part("Target")
    target = S.open_id(S.APP.active_doc)
    S.new_part("Other")
    r = web.post("/api/upload", content=step.read_bytes(),
                 headers=head("Sent.step", "import", **{"X-Openswx-Document": target}))
    assert r.json()["ok"], r.text
    assert S.APP.log[-1]["command"] == "import_file" and S.APP.log[-1]["origin"] == "ui"
    assert S.call("get_mass_properties", document=target)["volume"] == pytest.approx(math.pi * 5**2 * 2, rel=1e-6)


@pytest.mark.parametrize("name, kept", [
    ("Träger v1.5.step", "Träger v1.5.step"),
    ("零件 (2).step", "零件 (2).step"),
    ("100%25 sure.step", "100_25 sure.step"),
    ("../../etc/passwd", "passwd"),
    ("..\\..\\Windows\\win.ini", "win.ini"),
    ("C:\\x\\y.step", "y.step"),
    ("...", "upload"),
    ("a\x00b\r\n.step", "a_b__.step"),
    ("CON", "_CON"),
    ("nul.step", "_nul.step"),
    ("Com1 .tar.step", "_Com1 .tar.step"),
    ("LPT¹.step", "_LPT¹.step"),
    ("console.step", "console.step"),
])
def test_names(staging, web, name, kept):
    r = web.post("/api/upload", content=b"abc", headers=head(name))
    assert r.status_code == 200, r.text
    path = Path(r.json()["result"]["path"])
    assert path.name == kept and path.parent.parent == staging.resolve() and path.read_bytes() == b"abc"


@pytest.mark.parametrize("name", ["x" * 400 + ".step", "零" * 250 + ".step", "a." + "b" * 300, "\U00020000" * 120 + ".sldprt"],
                         ids=["long", "cjk", "long-ending", "four-byte"])
def test_a_very_long_name_is_cut_and_keeps_its_ending(staging, web, name):
    r = web.post("/api/upload", content=b"abc", headers=head(name))
    assert r.status_code == 200, r.text
    got = Path(r.json()["result"]["path"]).name
    assert len(got) <= 180 and len(got.encode()) <= 200 and got[0] == name[0]
    if len(Path(name).suffix) <= 16:
        assert got.endswith(Path(name).suffix)
    assert _temp_path(name, "upload").name == got  # (the JSON form names it the same way)


@pytest.mark.parametrize("sent", ["%FF.step", "%C3.step", "%ED%A0%80.step", b"Tr\xe4ger.step"])
def test_a_name_that_cannot_be_decoded_is_refused(staging, web, sent):
    r = web.post("/api/upload", content=b"abc", headers={**head(), "X-Openswx-Filename": sent})
    assert r.status_code == 400 and r.json()["ok"] is False and "name" in r.json()["error"], r.text
    assert left(staging) == []


def test_an_unknown_mode_is_refused(staging, web):
    r = web.post("/api/upload", content=b"abc", headers=head(mode="run"))
    assert r.status_code == 400 and r.json()["ok"] is False
    assert left(staging) == []


@pytest.mark.parametrize("mode", ["open", "import"])
def test_an_empty_file_is_answered_as_in_the_json_form(staging, web, mode):
    S.new_part("Target")
    raw = web.post("/api/upload", content=b"", headers=head("e.step", mode))
    old = web.post("/api/upload", json={"filename": "e.step", "data": "", "mode": mode})
    assert raw.status_code == old.status_code
    where = [p.as_posix() for p in staging.resolve().glob("openswx_*")]
    said = [json.dumps(r.json()) for r in (raw, old)]
    for folder in where:
        said = [s.replace(folder.rsplit("/", 1)[1], "X") for s in said]
    assert said[0] == said[1]


@pytest.mark.parametrize("body", [[], "data", {}, {"data": 5}])
def test_a_json_body_without_the_file_is_still_refused(staging, web, body):
    r = web.post("/api/upload", json=body)
    assert r.status_code == 400 and r.json() == {"ok": False, "error": NOT_WHOLE}, r.text


def test_a_name_of_a_million_characters_is_cut_at_once(staging):
    start = time.perf_counter()
    got = _temp_path("x" * 1_000_000 + ".step", "upload").name
    assert time.perf_counter() - start < 5  # (a tenth of a second; one character at a time took over twenty)
    assert len(got) <= 180 and got.startswith("x") and got.endswith(".step")


# --- who may send it ----------------------------------------------------------------------------------------------

@pytest.mark.parametrize("path, ctype", [
    ("/api/command", RAW), ("/api/preview", RAW), ("/api/upload/", RAW), ("/api/upload/x", RAW), ("/api/uploads", RAW),
    ("/api/upload", None), ("/api/upload", ""), ("/api/upload", RAW + "; charset=utf-8"), ("/api/upload", "text/plain"),
    ("/api/upload", "multipart/form-data"), ("/api/upload", "application/x-www-form-urlencoded"),
])
def test_the_type_is_taken_on_the_upload_route_only(staging, web, path, ctype):
    headers = head()
    del headers["Content-Type"]
    if ctype is not None:
        headers["Content-Type"] = ctype
    r = web.post(path, content=b"abc", headers=headers, follow_redirects=False)
    assert r.status_code == 415, (path, ctype, r.text)
    assert left(staging) == []


def answered(app, headers, path="/api/upload"):
    """The status the server gives a POST without ever asking for its body."""
    sent = []
    if isinstance(headers, dict):
        headers = list({"Host": "127.0.0.1:8765", **headers}.items())

    async def receive():
        raise AssertionError("the body was read")

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "http_version": "1.1", "method": "POST", "scheme": "http", "path": path, "raw_path": path.encode(),
             "query_string": b"", "root_path": "", "client": ("127.0.0.1", 5), "server": ("127.0.0.1", 8765),
             "headers": [(k.lower().encode(), v.encode()) for k, v in headers]}
    asyncio.run(app(scope, receive, send))
    return sent[0]["status"]


def test_it_is_refused_before_a_byte_of_it_is_read(staging):
    view = "view-token-of-the-upload-tests-0123456789abcdef"
    app = create_app(mount_mcp=False, token=TOKEN, view_token=view)
    ok = head(**{"Authorization": f"Bearer {TOKEN}"})
    assert answered(app, head()) == 401
    assert answered(app, head(**{"Authorization": "Bearer wrong"})) == 401
    assert answered(app, {**ok, "Origin": "https://evil.example"}) == 403
    assert answered(app, {**ok, "Origin": "http://127.0.0.1:9999"}) == 403
    assert answered(app, {**ok, "Sec-Fetch-Site": "cross-site"}) == 403
    assert answered(app, {**ok, "Host": "evil.example"}) == 403
    assert answered(app, head(**{"Cookie": f"{security.VIEW_COOKIE}={view}"})) == 403
    assert answered(app, head(**{"X-Openswx-View": view})) == 403
    assert left(staging) == []


def test_a_preflight_is_not_granted(web):
    """Another site can send this type and these headers only if the server said it may: it never does."""
    for origin in ("https://evil.example", BASE):
        r = web.options("/api/upload", headers={"Origin": origin, "Access-Control-Request-Method": "POST",
                                                "Access-Control-Request-Headers": "content-type,x-openswx-filename"})
        assert not r.is_success
        assert not [h for h in r.headers if h.lower().startswith("access-control-")]


NO_AGENTS = "uploads are not available to agents while an agent workspace is set"


def forms(mode):
    """The same upload in both forms, as arguments of a POST."""
    return [{"content": b"abc", "headers": head("a.step", mode)},
            {"json": {"filename": "a.step", "data": "YWJj", "mode": mode}}]


def as_agent_or_user():
    """(a client that sends the token alone, as an agent does; the headers that make a request the user's)"""
    key = os.environ["OPENSWX_PAGE_KEY"]
    app = create_app(mount_mcp=False, token=TOKEN, page_key=key)
    agent = TestClient(app, base_url=BASE, headers={"Authorization": f"Bearer {TOKEN}"})
    return agent, {"Cookie": f"{security.PAGE_COOKIE}={key}"}


@pytest.mark.parametrize("mode", ["open", "import", "stage"])
def test_an_agent_does_not_upload_while_a_workspace_is_set(tmp_path, staging, monkeypatch, mode):
    monkeypatch.setenv("OPENSWX_WORKSPACE", str(tmp_path))
    agent, user = as_agent_or_user()
    steps = len(S.APP.log)
    for form in forms(mode):
        r = agent.post("/api/upload", **form)
        assert r.status_code == 403 and r.json() == {"ok": False, "error": NO_AGENTS}, r.text
    assert left(staging) == [] and len(S.APP.log) == steps and not S.APP.documents
    r = agent.post("/api/upload", content=b"abc", headers={**head("a.step"), **user})  # the user's own page
    assert r.status_code == 200 and Path(r.json()["result"]["path"]).read_bytes() == b"abc", r.text


def test_the_refusal_to_an_agent_does_not_wait_for_the_body(tmp_path, staging, monkeypatch):
    monkeypatch.setenv("OPENSWX_WORKSPACE", str(tmp_path))
    app = create_app(mount_mcp=False, token=TOKEN, page_key=os.environ["OPENSWX_PAGE_KEY"])
    bearer = {"Authorization": f"Bearer {TOKEN}"}
    assert answered(app, head(**bearer)) == 403
    assert answered(app, {"Content-Type": "application/json", **bearer}) == 403
    assert left(staging) == []


def test_without_a_workspace_an_agent_uploads(staging, monkeypatch):
    monkeypatch.delenv("OPENSWX_WORKSPACE", raising=False)
    agent, _ = as_agent_or_user()
    for form in forms("stage"):
        assert agent.post("/api/upload", **form).json()["ok"]


@pytest.mark.parametrize("name, values", [
    ("Content-Type", [RAW, "application/json"]), ("Content-Type", ["application/json", "application/json"]),
    ("Host", ["127.0.0.1:8765", "127.0.0.1:8765"]), ("Origin", [BASE, "https://evil.example"]),
    ("Authorization", [f"Bearer {TOKEN}", "Bearer other"]),
])
def test_a_repeated_header_is_refused(staging, name, values):
    app = create_app(mount_mcp=False, token=TOKEN)
    headers = head(**{"Authorization": f"Bearer {TOKEN}", "Host": "127.0.0.1:8765"})
    headers.pop(name, None)
    sent = [*headers.items(), *((name, v) for v in values)]
    assert answered(app, sent) == 400
    assert left(staging) == []


# --- when it does not arrive, or cannot be written ----------------------------------------------------------------

@contextlib.contextmanager
def serving():
    """A real server on this computer: (port)."""
    server = uvicorn.Server(uvicorn.Config(create_app(mount_mcp=False, token=None), host="127.0.0.1", port=0,
                                           log_level="warning", log_config=None))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        until(lambda: server.started)
        yield server.servers[0].sockets[0].getsockname()[1]
    finally:
        server.should_exit = True
        thread.join(20)
        assert not thread.is_alive()


def until(true, seconds=20):
    end = time.monotonic() + seconds
    while not true():
        assert time.monotonic() < end, "timed out"
        time.sleep(0.02)


def request(port, length, headers):
    s = socket.create_connection(("127.0.0.1", port), timeout=20)
    lines = ["POST /api/upload HTTP/1.1", f"Host: 127.0.0.1:{port}", f"Content-Length: {length}",
             *(f"{k}: {v}" for k, v in headers.items())]
    s.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("ascii"))
    return s


def answer(s):
    """(status, JSON) of the response, read as a browser does: the connection stays open."""
    r = http.client.HTTPResponse(s)
    r.begin()
    return r.status, json.loads(r.read())


def written(staging):
    return sum(p.stat().st_size for p in staging.rglob("*") if p.is_file())


@pytest.mark.parametrize("mode", ["open", "import", "stage"])
def test_a_cut_transfer_leaves_nothing(tmp_path, staging, mode, caplog):
    data = cylinder_file(tmp_path).read_bytes()
    data += b" " * (4 * 1024 * 1024 - len(data))  # (what arrives of it is a whole part file: it must not be opened)
    S.new_part("Target")
    steps = len(S.APP.log)
    with caplog.at_level(logging.ERROR), serving() as port:
        with request(port, len(data) + 1000, head("Sent.oswprt", mode)) as s:
            s.sendall(data)
            until(lambda: written(staging) > 0)
        until(lambda: not left(staging))
    assert len(S.APP.log) == steps and list(S.APP.documents) == ["Target"]
    assert not caplog.records, caplog.text


def test_a_real_server_takes_a_whole_one(staging):
    data = noise(3 * 1024 * 1024)
    with serving() as port, request(port, len(data), head("blob.step")) as s:
        for i in range(0, len(data), 100_000):
            s.sendall(data[i:i + 100_000])
        status, body = answer(s)
    assert status == 200 and Path(body["result"]["path"]).read_bytes() == data


class Failing:
    """A file whose second write finds the disk full; `before` then holds what was in it."""

    def __init__(self, fh, path, seen):
        self.fh, self.path, self.seen, self.writes = fh, path, seen, 0

    def write(self, data):
        self.writes += 1
        if self.writes == 2:
            self.fh.flush()
            self.seen.append(self.path.stat().st_size)
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
        return self.fh.write(data)

    def close(self):
        self.fh.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def patch_writes(monkeypatch, name, wrap):
    real = Path.open

    def opened(self, mode="r", *args, **kwargs):
        fh = real(self, mode, *args, **kwargs)
        return wrap(fh, self) if self.name == name and mode == "wb" else fh

    monkeypatch.setattr(Path, "open", opened)


def test_failed_json_upload_removes_the_partial_file(staging, web, monkeypatch):
    write = Path.write_bytes

    def short_write(path, data):
        write(path, data[:2])
        raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))

    monkeypatch.setattr(Path, "write_bytes", short_write)
    response = web.post("/api/upload", json={"mode": "stage", "filename": "full.step", "data": "YWJj"})
    assert response.status_code == 500 and response.json() == {"ok": False, "error": os.strerror(errno.ENOSPC)}
    assert left(staging) == [] and not S.APP.documents


def test_a_full_disk_halfway_leaves_nothing(staging, monkeypatch):
    seen = []
    patch_writes(monkeypatch, "full.step", lambda fh, path: Failing(fh, path, seen))
    data = noise(6 * 1024 * 1024)
    with serving() as port, request(port, len(data), head("full.step", "open")) as s:
        s.sendall(data)
        status, body = answer(s)
    assert status == 500 and body == {"ok": False, "error": os.strerror(errno.ENOSPC)}
    assert seen and 0 < seen[0] < len(data)  # (part of it was on disk when it failed)
    assert left(staging) == [] and not S.APP.documents


def test_fewer_bytes_than_announced_are_not_a_file(staging, web):
    r = web.post("/api/upload", content=b"abc", headers={**head(), "Content-Length": "10"})
    assert r.status_code == 400 and r.json() == {"ok": False, "error": NOT_WHOLE}, r.text
    assert left(staging) == []


@pytest.mark.parametrize("slow", [False, True], ids=["waiting for the client", "writing"])
def test_a_cancelled_upload_leaves_nothing(staging, monkeypatch, slow):
    writing = threading.Event()

    def wrap(fh, path):
        class Slow(Failing):
            def write(self, data):
                writing.set()
                time.sleep(0.5)
                return self.fh.write(data)
        return Slow(fh, path, [])

    if slow:
        patch_writes(monkeypatch, "c.step", wrap)
    app = create_app(mount_mcp=False, token=None)
    size = 2 * 1024 * 1024
    chunks = [{"type": "http.request", "body": bytes(size), "more_body": True}]

    async def run():
        async def receive():
            if chunks:
                return chunks.pop()
            await asyncio.Event().wait()

        async def send(message):
            pass

        headers = {"host": "127.0.0.1", "content-length": str(size + 1), **{k.lower(): v for k, v in head("c.step").items()}}
        scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "scheme": "http",
                 "path": "/api/upload", "raw_path": b"/api/upload", "query_string": b"", "root_path": "",
                 "client": ("127.0.0.1", 5), "server": ("127.0.0.1", 8765),
                 "headers": [(k.encode(), v.encode()) for k, v in headers.items()]}
        task = asyncio.create_task(app(scope, receive, send))
        end = time.monotonic() + 20
        while not (writing.is_set() if slow else written(staging) == size):
            assert time.monotonic() < end and not task.done(), "the file was not being written"
            await asyncio.sleep(0.01)
        assert left(staging)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())
    assert left(staging) == [] and not S.APP.documents
