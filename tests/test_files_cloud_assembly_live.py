"""A cloud assembly opened through the drive, against the real openswx-collab server and an openswx process: made in
a folder, listed as an assembly, opened by files_open, and reopened from Recent by its id (collab_open, which is what
Home's Recent row calls). Each check shows an assembly with its component, so a part would fail it. Skipped without
the server program (tests/collab_server.py says where it is looked for)."""

import pytest

pytest.importorskip("websockets")
pytest.importorskip("openswx_collab_core")
httpx = pytest.importorskip("httpx")

from collab_server import SERVER_BIN, SKIP_REASON, Peer, Proxy, Server  # noqa: E402

PW = "correct horse"
pytestmark = pytest.mark.skipif(SERVER_BIN is None, reason=SKIP_REASON)


@pytest.fixture(scope="module")
def world():
    server = Server()
    server.start()
    proxy = Proxy(server.port)
    peer = None
    try:
        http = httpx.Client(base_url=server.url, timeout=30)
        r = http.post("/api/auth/register", json={"email": "ada@example.com", "password": PW, "name": "Ada"})
        r.raise_for_status()
        h = {"Authorization": f"Bearer {r.json()['token']}"}
        http.post("/api/orgs", json={"name": "Robotics"}, headers=h).raise_for_status()
        peer = Peer("ada", "1")
        peer.call("collab_sign_in", server=proxy.url, email="ada@example.com", password=PW)
        project = peer.call("collab_create_project", name="Rover")["id"]
        folder = http.post(f"/api/projects/{project}/folders", headers=h, json={"name": "Frames"})
        folder.raise_for_status()
        yield {"peer": peer, "http": http, "h": h, "project": project, "folder": folder.json()["id"]}
    finally:
        if peer is not None:
            peer.close()
        proxy.close()
        server.remove()


def components(peer) -> list[str]:
    return [c["name"] for c in peer.call("get_model")["components"]]


def test_a_new_assembly_in_a_folder_opens_lists_and_reopens_from_the_drive_and_recent(world):
    p = world["peer"]
    base = p.call("collab_new_part", project="Rover", name="Base")["document_id"]
    sk = p.call("create_sketch", plane="Top")["sketch"]
    p.call("sketch_rectangle", sketch=sk, corner1=[-10, -10], corner2=[10, 10])
    p.call("extrude", sketch=sk, depth=5)
    made = p.call("collab_new_assembly", project="Rover", name="Frame", folder=world["folder"])
    asm = made["document_id"]
    assert p.call("insert_component", document_id=base)["component"] == "Base-1"
    row = world["http"].get(f"/api/documents/{asm}", headers=world["h"]).json()
    assert row["kind"] == "assembly" and row["folder_id"] == world["folder"]
    # (listed in its folder as an assembly)
    listed = p.call("files_list", root="cloud", key=f"folder:{world['folder']}")["entries"]
    assert [(e["name"], e["kind"], e["doc_id"]) for e in listed] == [("Frame", "assembly", asm)]
    # (opened by the drive: closed first, then files_open)
    p.call("close_document", name="Frame")
    opened = p.call("files_open", root="cloud", key=f"doc:{asm}")
    assert opened["opened"] == asm
    assert components(p) == ["Base-1"]
    # (in Recent as an assembly, and reopened the way Home's row does: collab_open by id)
    entry = next(e for e in p.call("recent_files")["recent"] if e.get("doc_id") == asm)
    assert entry["kind"] == "assembly" and entry["cloud"] is True
    p.call("close_document", name="Frame")
    p.call("collab_open", document_id=entry["doc_id"])
    assert components(p) == ["Base-1"]
    # (a part opened here is not an assembly: it has no components, so these checks would fail for one)
    p.call("collab_open", document_id=base)
    with pytest.raises(Exception):
        components(p)
