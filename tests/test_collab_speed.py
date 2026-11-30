"""What collaboration costs on a large part. Marked `collab_speed` and deselected by default (pyproject.toml's
addopts); run it with `pytest -m collab_speed tests/test_collab_speed.py -s` to see the numbers.

A part of about 5 MB (an imported body of 1,250 boxes, generated: the repository has no large-part fixture, and a
BREP of boxes is what a large STEP import stores) with a sketch and an extrude after it. Ada's openswx runs the
same 50 commands with the part local and with it in the cloud (the Rust openswx-collab server), and the test prints
the added cost per command (each command timed inside the peer process: no pipe in the numbers). Then Bob opens it,
and a remote change to one feature must rebuild, on his side, only that feature and those after it (the imported
body is not rebuilt), counted by the peer around every feature builder.

Same requirements as test_collab_live.py (the Rust server program; tests/collab_server.py).
"""

import statistics
import time

import pytest

pytest.importorskip("websockets")
pytest.importorskip("openswx_collab_core")
httpx = pytest.importorskip("httpx")

from collab_server import SERVER_BIN, SKIP_REASON, Peer, Server  # noqa: E402

PW = "correct horse"
BOXES = 1250  # (about 4.2 KB of part file each)

pytestmark = [pytest.mark.collab_speed, pytest.mark.skipif(SERVER_BIN is None, reason=SKIP_REASON)]


@pytest.fixture(scope="module")
def world(tmp_path_factory):
    server = Server()
    server.start()
    peers = []
    try:
        http = httpx.Client(base_url=server.url, timeout=60)
        ada = http.post("/api/auth/register", json={"email": "ada@example.com", "password": PW, "name": "Ada"})
        ada.raise_for_status()
        h = {"Authorization": f"Bearer {ada.json()['token']}"}
        org = http.post("/api/orgs", json={"name": "Robotics"}, headers=h).json()["id"]
        peers = [Peer("ada", "1"), Peer("bob", "4242")]
        a, b = peers
        a.call("collab_sign_in", server=server.url, email="ada@example.com", password=PW)
        project = a.call("collab_create_project", name="Rover")
        inv = http.post(f"/api/orgs/{org}/invites", headers=h, json={
            "email": "bob@example.com", "projects": [{"project_id": project["id"], "role": "editor"}]}).json()["token"]
        http.post("/api/auth/register", json={"email": "bob@example.com", "password": PW, "name": "Bob",
                                              "invite": inv}).raise_for_status()
        b.call("collab_sign_in", server=server.url, email="bob@example.com", password=PW)
        yield {"server": server, "a": a, "b": b, "tmp": tmp_path_factory.mktemp("speed"), "state": {}}
    finally:
        for p in peers:
            p.close()
        server.remove()


def timed(peer, command: str, **args) -> float:
    out = peer.ask(call=command, args=args)
    assert "error" not in out, f"{peer.label} {command}: {out['error']}"
    return out["seconds"]


def fifty(peer, plane: str, tag: str) -> list[float]:
    """50 commands of a sketching session in a new sketch: circles, lines and global variables."""
    times = []
    out = peer.ask(call="create_sketch", args={"plane": plane})
    times.append(out["seconds"])
    sk = out["result"]["sketch"]
    for i in range(49):
        x, y = -150 - (i % 7) * 12, -60 + (i // 7) * 12
        if i % 3 == 0:
            times.append(timed(peer, "sketch_circle", sketch=sk, center=[x, y], radius=4))
        elif i % 3 == 1:
            times.append(timed(peer, "sketch_line", sketch=sk, start=[x - 5, y + 5], end=[x + 5, y + 5]))
        else:
            times.append(timed(peer, "set_global_variable", name=f"{tag}{i}", expression=i))
    return times


def caught_up(peer, seq: int, timeout: float = 300) -> float:
    """Wait until the peer's part shows `seq` with nothing of its own waiting (collab_status, a cheap command that
    runs after the applier has shown what arrived); the seconds waited."""
    t0 = time.perf_counter()
    while time.perf_counter() - t0 < timeout:
        s = peer.call("collab_status")["documents"][0]
        if s["up_to_date"] and (s["seq"] or 0) >= seq:
            return time.perf_counter() - t0
        time.sleep(0.01)
    raise AssertionError(f"{peer.label} not at seq {seq} after {timeout} s")


def seq_of(peer) -> int:
    return peer.call("collab_status")["documents"][0]["seq"]


def ms(xs: list[float]) -> str:
    return f"mean {statistics.mean(xs) * 1000:.1f} ms, median {statistics.median(xs) * 1000:.1f} ms"


def test_fifty_commands_with_and_without_collaboration(world):
    from build123d import Box, Compound, Pos, export_brep
    a, st = world["a"], world["state"]
    brep = world["tmp"] / "boxes.brep"
    export_brep(Compound([Pos((i % 40) * 3, (i // 40) * 4, 0) * Box(1, 2, 3) for i in range(BOXES)]), str(brep))
    a.call("new_part", name="Big")
    a.call("import_file", path=str(brep))
    sk = a.call("create_sketch", plane="Top")["sketch"]
    a.call("sketch_rectangle", sketch=sk, corner1=[-100, -20], corner2=[-60, 20])
    st["ext"] = a.call("extrude", sketch=sk, depth=10)["feature"]
    saved = a.call("save_part", path=str(world["tmp"] / "big"))["saved"]
    size = (world["tmp"] / "big.oswprt").stat().st_size
    assert saved.endswith("big.oswprt") and size >= 5_000_000, size

    local = fifty(a, "Top", "l")
    t0 = time.perf_counter()
    on = a.call("collab_enable", project="Rover")
    enable = time.perf_counter() - t0
    st["doc"] = on["document_id"]
    caught_up(a, 0)
    shared = time.perf_counter() - t0
    cloud = fifty(a, "Top", "c")
    drain = caught_up(a, 50)
    d = a.ask(settle=None, timeout=300)["digest"]
    assert d["pending"] == 0 and d["seq"] >= 50
    added = statistics.mean(cloud) - statistics.mean(local)
    print(f"\npart file {size / 1e6:.2f} MB; collab_enable returned in {enable:.2f} s, and the part was on the "
          f"server (imported body uploaded, welcomed) {shared:.2f} s after it started")
    print(f"50 commands without collaboration: {ms(local)}")
    print(f"50 commands with collaboration:    {ms(cloud)}")
    print(f"added cost per command: {added * 1000:+.1f} ms (median "
          f"{(statistics.median(cloud) - statistics.median(local)) * 1000:+.1f} ms); the last change accepted "
          f"{drain:.2f} s after the 50th command returned")
    st["added_ms"] = added * 1000


def test_a_remote_change_to_one_feature_rebuilds_from_that_feature_only(world):
    a, b, st = world["a"], world["b"], world["state"]
    t0 = time.perf_counter()
    b.call("collab_open", document_id=st["doc"])
    opened = time.perf_counter() - t0
    seq = a.ask(settle=None)["digest"]["seq"]
    db = b.ask(settle=seq, timeout=300)["digest"]
    names = [n for _, n in db["features"]]
    assert names[0].startswith("Imported") and st["ext"] in names
    b.ask(builds=True)  # (from here on)

    # a sketch at the end: only it
    last = names[-1]
    t0 = time.perf_counter()
    seq = seq_of(a) + 1
    a.call("sketch_circle", sketch=last, center=[-250, 0], radius=3)
    caught_up(b, seq)
    one = time.perf_counter() - t0
    built = b.ask(builds=True)["builds"]
    assert built == {last: 1}, built

    # the extrude in the middle: it and what follows it, never the imported body or the sketch before it
    t0 = time.perf_counter()
    seq = seq_of(a) + 1
    a.call("edit_feature", name=st["ext"], params={"depth": 12})
    caught_up(b, seq)
    mid = time.perf_counter() - t0
    db = b.ask(settle=seq, timeout=300)["digest"]
    built = b.ask(builds=True)["builds"]
    after = names[names.index(st["ext"]):]
    assert built == dict.fromkeys(after, 1), built
    da = a.ask(digest=True)["digest"]
    assert da["doc"] == db["doc"] and db["volume"] == pytest.approx(da["volume"], rel=1e-9)
    print(f"\nBob opened the 5 MB part in {opened:.1f} s; of {len(names)} features a remote sketch change rebuilt "
          f"1 ({one:.2f} s from Ada's command to Bob's part), a remote extrude change {len(after)} "
          f"({', '.join(after)}; {mid:.1f} s)")


LINES = 2000  # (the feature-heavy part: one sketch of this many lines, 4,000 points)


def dense_commands(peer, sk: str, tag: str) -> list[float]:
    """20 commands that each change the dense sketch (every one diffs, records and sends that whole feature)."""
    times = []
    for i in range(20):
        x, y = -50 - (i % 5) * 10, -50 - (i // 5) * 10
        if i % 2:
            times.append(timed(peer, "sketch_circle", sketch=sk, center=[x, y], radius=3))
        else:
            times.append(timed(peer, "sketch_line", sketch=sk, start=[x - 3, y], end=[x + 3, y + 2]))
    return times


def doc_caught_up(peer, doc_id: str, seq: int, timeout: float = 300) -> float:
    t0 = time.perf_counter()
    while time.perf_counter() - t0 < timeout:
        s = next(d for d in peer.call("collab_status")["documents"] if d["document_id"] == doc_id)
        if s["up_to_date"] and (s["seq"] or 0) >= seq:
            return time.perf_counter() - t0
        time.sleep(0.01)
    raise AssertionError(f"{peer.label} not at seq {seq} after {timeout} s")


def test_a_sketch_of_two_thousand_lines_with_and_without_collaboration(world):
    a = world["a"]
    a.call("new_part", name="Dense")
    sk = a.call("create_sketch", plane="Front")["sketch"]
    seeds = [a.call("sketch_line", sketch=sk, start=[i * 3, 0], end=[i * 3 + 2, 1])["result"]["entity"] for i in range(10)]
    a.call("sketch_linear_pattern", sketch=sk, entities=seeds, spacing=30, count=LINES // 100, angle=0,
           spacing2=5, count2=10, angle2=90)
    ents = a.call("get_feature", name=sk)["sketch"]["entities"]
    assert len(ents) >= LINES, len(ents)
    local = dense_commands(a, sk, "l")
    on = a.call("collab_enable", project="Rover")
    doc = on["document_id"]
    doc_caught_up(a, doc, 0)
    cloud = dense_commands(a, sk, "c")
    drain = doc_caught_up(a, doc, 20)
    added = statistics.mean(cloud) - statistics.mean(local)
    print(f"\none sketch of {len(ents)} entities; 20 commands on it without collaboration: {ms(local)}")
    print(f"20 commands on it with collaboration:    {ms(cloud)}")
    print(f"added cost per command: {added * 1000:+.1f} ms (median "
          f"{(statistics.median(cloud) - statistics.median(local)) * 1000:+.1f} ms); the last change accepted "
          f"{drain:.2f} s after the 20th command returned")
