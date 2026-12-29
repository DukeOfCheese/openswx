"""An inserted part in a cloud part, live: the Rust collaboration server and two openswx processes (Ada and Bob). Bob has
another file at the path that Ada inserted, and then none. Skipped without the server program (tests/collab_server.py)."""

# ruff: noqa: F811 (the fixture is imported, then asked for by name)

import pytest

pytest.importorskip("websockets")
pytest.importorskip("openswx_collab_core")
pytest.importorskip("httpx")

from collab_server import SERVER_BIN, SKIP_REASON, agree, status, wait_for  # noqa: E402
from test_collab_live import world  # noqa: E402, F401 (a server and two peers, signed in)

pytestmark = pytest.mark.skipif(SERVER_BIN is None, reason=SKIP_REASON)


def cube(peer, path, side):
    peer.call("new_part", name="Cube")
    sk = peer.call("create_sketch", plane="Front")["sketch"]
    peer.call("sketch_rectangle", sketch=sk, corner1=[0, 0], corner2=[side, side])
    peer.call("extrude", sketch=sk, depth=side)
    peer.call("save_part", path=str(path))
    peer.call("close_document", name=peer.call("list_documents")["active"])


def volume(world):
    return agree(world)[0]["volume"]  # (both have the same document, faces and volume, and the server's copy is the same)


def test_both_have_the_shape_that_ada_inserted(world, tmp_path):
    a, b = world["a"], world["b"]
    f = tmp_path / "Cube.oswprt"
    cube(a, f, 10)
    a.call("new_part", name="Host")
    on = a.call("collab_enable", project="Rover")
    world["state"]["doc"] = on["document_id"]
    wait_for(lambda: status(a)["state"] == "online", what="Ada online")
    name = a.call("insert_part", path=str(f), position=[0, 0, 5])["feature"]
    cube(b, f, 20)  # (another part where Ada's was)
    b.call("collab_open", document_id=on["document_id"])
    assert volume(world) == pytest.approx(10 ** 3, rel=1e-6)
    b.call("edit_feature", name=name, params={"position": [0, 0, 9]})
    assert volume(world) == pytest.approx(10 ** 3, rel=1e-6)
    assert b.call("update_inserted_part", name=name)["needs"] == "part_file"
    b.call("update_inserted_part", name=name, path=str(f))
    assert volume(world) == pytest.approx(20 ** 3, rel=1e-6)
    f.unlink()
    a.call("rebuild")
    a.call("edit_feature", name=name, params={"position": [0, 0, 1]})
    assert volume(world) == pytest.approx(20 ** 3, rel=1e-6)


def offline(world, *peers):
    world["server"].stop()
    for p in peers:
        wait_for(lambda p=p: p.ask(offline=15)["state"] != "online", what="offline")


@pytest.mark.parametrize("first", ["a", "b"])
@pytest.mark.parametrize("away", [False, True])
def test_two_updates_at_once_leave_one_shape_with_its_own_file(world, tmp_path, first, away):
    """Ada reads her changed file again while Bob gives another one, online and with both offline."""
    a, b = world["a"], world["b"]
    mine, other = tmp_path / "Mine.oswprt", tmp_path / "Other.oswprt"
    cube(a, mine, 10)
    a.call("new_part", name=f"Both {first} {away}")
    on = a.call("collab_enable", project="Rover")
    world["state"]["doc"] = on["document_id"]
    wait_for(lambda: status(a)["state"] == "online", what="Ada online")
    name = a.call("insert_part", path=str(mine))["feature"]
    b.call("collab_open", document_id=on["document_id"])
    assert volume(world) == pytest.approx(10 ** 3, rel=1e-6)
    host = a.call("list_documents")["active"]
    cube(b, other, 20)
    b.call("activate_document", name=host)
    cube(a, mine, 12)
    a.call("activate_document", name=host)
    if away:
        offline(world, a, b)
    todo = {"a": (a, {"name": name}), "b": (b, {"name": name, "path": str(other)})}
    order = [todo[first], todo["b" if first == "a" else "a"]]
    try:
        for peer, args in order:
            peer.send(call="update_inserted_part", args=args)
        for peer, _ in order:
            assert "error" not in peer.read()
    finally:
        if away:
            world["server"].start()
    for p in (a, b):
        wait_for(lambda p=p: status(p)["state"] == "online" and not status(p)["pending"], what="online again")
    v = volume(world)
    shown = [p.call("get_feature", name=name) for p in (a, b)]
    assert shown[0]["params"] == shown[1]["params"] and shown[0]["state"] == shown[1]["state"]
    said = shown[0]["state"].get("warning") or ""
    if v == pytest.approx(12 ** 3, rel=1e-6):
        assert shown[0]["params"]["path"] == str(mine) or ("Mine.oswprt" in said and "Other.oswprt" in said)
    else:
        assert v == pytest.approx(20 ** 3, rel=1e-6) and shown[0]["params"]["path"] == str(other) and not said
