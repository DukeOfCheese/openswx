"""An inserted file that is out of reach (openswx/core/advanced.py, still_holds): what had its shape keeps one, the version
read last, whatever is edited; with the file in reach the part follows it. Each row for both choices for a slow drive."""

# ruff: noqa: F811 (fixtures are imported, then asked for by name)

from __future__ import annotations

import os
import shutil

import pytest

pytest.importorskip("openswx_collab_core")
pytest.importorskip("httpx")
pytest.importorskip("msgpack")

from openswx import session as S  # noqa: E402
from openswx.core import advanced  # noqa: E402
from openswx.core.document import PartDocument  # noqa: E402
from openswx.core.inserted import KEY  # noqa: E402
from openswx.system import shares, slowdrives  # noqa: E402
from test_collab_doc import _home  # noqa: E402, F401
from test_files_transfer import docs, events, net, server, trash  # noqa: E402, F401
from test_inserted_shapes import CUBE, cube_file, error, host, insert, nested, vol  # noqa: E402
from test_step_files import _set  # noqa: E402

NEW = 20 ** 3  # the volume of the newer version, a 20 mm cube
AREA = 1200  # of the host's sketch: its volume is that times the depth


@pytest.fixture(params=["always", "rebuild"])
def choose(request, monkeypatch):
    """Call it once the files are inserted: from then on their drive has the user's choice."""
    monkeypatch.setattr(advanced, "_LAST", {})
    slowdrives.reset()

    def made(path):
        d = slowdrives.drive_of(str(path))
        slowdrives._drives[d] = {"drive": d, "seconds": 5.0, "check": request.param}
        return request.param
    yield made
    slowdrives.reset()


def ui(name, /, **args):
    return S.call(name, args, "ui")


def before(depth):
    """An edit of the feature before the inserted part, which is made again then."""
    ui("edit_feature", name="Boss-Extrude1", params={"depth": depth})


def after(depth):
    """An edit of a small block after the inserted part, whose step is kept then."""
    ui("edit_feature", name="Boss-Extrude2", params={"depth": depth})


def part(path) -> PartDocument:
    """A host with the file inserted, and a block after it."""
    doc = host()
    insert(str(path), merge=False)
    sk = S.create_sketch("Front")["sketch"]
    S.sketch_rectangle(sk, [-20, -20], [-10, -10])
    S.extrude(sk, 1)
    return doc


def of_file(doc) -> float:
    """The volume that the inserted part gives now; the other features' volumes are taken away. An error is none."""
    said = error(doc)
    assert not said, said
    depth = {f["name"]: f["params"].get("depth") for f in doc.features}
    return doc.body.volume - AREA * depth["Boss-Extrude1"] - 100 * depth["Boss-Extrude2"]


EDITS = {
    "edit before": lambda: before(8),
    "edit after": lambda: after(3),
    "undo": lambda: ui("undo"),
    "undo all": lambda: [ui("undo") for _ in range(3)],
    "undo and redo": lambda: [ui("undo"), ui("undo"), ui("redo"), ui("redo")],
    "value back": lambda: [before(5), after(1)],
    "rebuild": lambda: ui("rebuild"),
    "rebuild, edit before": lambda: [ui("rebuild"), before(8)],
}


@pytest.mark.parametrize("edit", EDITS)
@pytest.mark.parametrize("state", ["unchanged", "newer", "newer, read", "put back, read"])
def test_the_file_is_gone(tmp_path, choose, edit, state):
    b, old = cube_file(tmp_path / "B.oswprt"), tmp_path / "old"
    shutil.copy2(b, old)
    doc = part(b)
    choose(b)
    before(6)
    after(2)
    if state != "unchanged":
        cube_file(b, 20)
    if state in ("newer, read", "put back, read"):
        ui("rebuild")
    if state == "put back, read":
        shutil.copy2(old, b)
        ui("rebuild")
    before(7)  # (made again: read as it is now)
    b.unlink()
    EDITS[edit]()
    assert of_file(doc) == vol(CUBE if state in ("unchanged", "put back, read") else NEW)


@pytest.mark.parametrize("edit", EDITS)
@pytest.mark.parametrize("state", ["newer", "put back"])
def test_the_file_is_in_reach(tmp_path, choose, edit, state):
    """An edit that makes the inserted part again and Rebuild read the file as it is. Another edit does when every file is
    checked; else it goes by the version read last."""
    b, old = cube_file(tmp_path / "B.oswprt"), tmp_path / "old"
    shutil.copy2(b, old)
    doc = part(b)
    every = choose(b) == "always"
    before(6)
    after(2)
    cube_file(b, 20)
    if state == "put back":
        ui("rebuild")
        before(7)
        shutil.copy2(old, b)
    else:
        after(4)
    EDITS[edit]()
    was, now = (NEW, CUBE) if state == "put back" else (CUBE, NEW)
    again = {"edit before", "rebuild", "rebuild, edit before"}
    if state == "put back":  # (the steps from before the newer version are made again)
        again |= {"undo all", "value back"}
    assert of_file(doc) == vol(now if every or edit in again else was)


def test_the_file_comes_back(tmp_path, choose):
    b = cube_file(tmp_path / "B.oswprt")
    doc = part(b)
    every = choose(b) == "always"
    b.unlink()
    before(6)
    assert of_file(doc) == vol(CUBE)
    cube_file(b, 20)
    after(2)
    assert of_file(doc) == vol(NEW if every else CUBE)
    ui("rebuild")
    assert of_file(doc) == vol(NEW)


@pytest.mark.parametrize("edit", [before, after])
def test_two_open_parts(tmp_path, choose, edit):
    b = cube_file(tmp_path / "B.oswprt")
    first, name = part(b), S.APP.active
    edit(2)
    second = part(b)
    choose(b)
    cube_file(b, 20)
    ui("rebuild")
    b.unlink()
    ui("activate_document", name=name)
    edit(3)
    assert of_file(first) == vol(NEW)
    ui("undo")
    assert of_file(first) == vol(NEW)
    ui("rebuild")
    assert of_file(first) == vol(NEW) and of_file(second) == vol(NEW)


@pytest.mark.parametrize("edit", [before, after])
@pytest.mark.parametrize("gone", ["inner", "outer", "both"])
@pytest.mark.parametrize("newer", [True, False])
def test_a_file_in_the_file(tmp_path, choose, gone, newer, edit):
    """Mid.oswprt inserts Cube.oswprt; another part reads the newer Cube.oswprt before it is gone."""
    mid, cube = nested(tmp_path)
    doc, name = part(mid), S.APP.active
    part(cube)
    choose(cube)
    if newer:
        cube_file(cube, 20)
        ui("rebuild")
    for f in {"inner": [cube], "outer": [mid], "both": [cube, mid]}[gone]:
        f.unlink()
    ui("activate_document", name=name)
    for do in (lambda: edit(2), lambda: edit(3), lambda: ui("undo"), lambda: ui("rebuild")):
        do()
        # (what Mid.oswprt gives cannot be made again without it)
        assert of_file(doc) == vol(NEW if newer and gone == "inner" else CUBE)
        assert not doc.state["Insert Part1"].get("warning")


def test_a_step_file_with_a_file_that_is_gone(tmp_path, choose, monkeypatch):
    main, first, second = _set(tmp_path / "work", "main", [2, 3], monkeypatch)
    doc = part(main)
    choose(main)
    part(second)  # (that one is read on its own too)
    ui("activate_document", name=next(k for k, v in S.APP.documents.items() if v is doc))
    second.unlink()
    for do in (lambda: before(2), lambda: after(3), lambda: ui("undo"), lambda: ui("rebuild")):
        do()
        assert of_file(doc) == vol(27)  # (the smaller cube is inside the other one)
        assert not doc.state["Insert Part1"].get("warning")


def test_the_drive_goes_away_while_the_file_is_read(tmp_path, choose, monkeypatch):
    b = cube_file(tmp_path / "B.oswprt")
    doc = part(b)
    choose(b)
    cube_file(b, 20)

    def away(cls, path, *a, **kw):
        b.unlink()
        raise OSError("the network name is no longer available")
    monkeypatch.setattr(PartDocument, "open", classmethod(away))
    before(6)
    assert of_file(doc) == vol(CUBE)


def test_a_damaged_file_says_so_until_it_is_gone(tmp_path, choose):
    b = cube_file(tmp_path / "B.oswprt")
    doc = part(b)
    choose(b)
    b.write_text("{", encoding="utf-8")
    before(6)
    assert error(doc)
    b.unlink()
    ui("rebuild")
    assert of_file(doc) == vol(CUBE)


def test_a_file_that_is_gone_is_not_inserted_or_read_again(tmp_path, choose):
    b = cube_file(tmp_path / "B.oswprt")
    doc = part(b)
    choose(b)
    b.unlink()
    with pytest.raises(S.CommandError, match="not found"):
        ui("update_inserted_part", name="Insert Part1")
    assert of_file(doc) == vol(CUBE)
    with pytest.raises(S.CommandError, match="not found"):
        ui("insert_part", path=str(b), merge=False)
    assert len(doc.features) == 5


def test_what_was_read_last_is_only_given_to_who_may_read_it(tmp_path, choose, monkeypatch):
    mid, cube = nested(tmp_path)
    doc = part(mid)
    choose(mid)
    mid.unlink()
    allowed = shares.may_insert
    monkeypatch.setattr(shares, "may_insert", lambda p: allowed(p) and "Cube" not in str(p))
    before(6)
    assert "not found" in error(doc)
    monkeypatch.setattr(shares, "may_insert", allowed)
    ui("rebuild")
    assert of_file(doc) == vol(CUBE)


def test_a_smaller_reading_does_not_replace_the_whole_one(tmp_path, choose, monkeypatch):
    """Mid.oswprt is read once without the file in it, for a request that may not read that one."""
    mid, cube = nested(tmp_path)
    doc = part(mid)
    choose(mid)
    allowed = shares.may_insert
    monkeypatch.setattr(shares, "may_insert", lambda p: allowed(p) and "Cube" not in str(p))
    before(6)
    monkeypatch.setattr(shares, "may_insert", allowed)
    mid.unlink()
    before(7)
    assert of_file(doc) == vol(CUBE)


@pytest.mark.parametrize("edit", [before, after, lambda depth: ui("rebuild")])
def test_a_kept_reading_does_not_bring_back_an_older_file(tmp_path, choose, monkeypatch, edit):
    """main.stp uses second.stp; its reading from before second.stp changed is used again when that one is gone."""
    main, _, second = _set(tmp_path / "work", "main", [2, 3], monkeypatch)
    larger = _set(tmp_path / "larger", "main", 5, monkeypatch)[1]
    outer, name = part(main), S.APP.active
    inner, other = part(second), S.APP.active
    choose(main)
    shutil.copyfile(larger, second)
    ui("rebuild")
    assert of_file(inner) == vol(125)
    second.unlink()
    ui("activate_document", name=name)
    edit(2)
    assert of_file(outer) == vol(27)  # (what the set gave last: it cannot be read without the file)
    ui("activate_document", name=other)
    for do in (after, before):
        do(2)
        assert of_file(inner) == vol(125)


def test_a_file_that_changes_while_it_is_read_is_read_again(tmp_path, choose, monkeypatch):
    """Another thread reads the newer version before the first one is done."""
    b = cube_file(tmp_path / "B.oswprt")
    real, done = advanced._was_read, []

    def meanwhile(path, *args):
        real(path, *args)
        if not done:
            done.append(path)
            cube_file(b, 20)
            advanced._load_part(str(b))
    monkeypatch.setattr(advanced, "_was_read", meanwhile)
    doc = part(b)
    ui("rebuild")
    assert done and of_file(doc) == vol(NEW)


@pytest.mark.parametrize("choice", ["Mid.oswprt is read again", "Mid.oswprt is gone"])
def test_an_agent_hears_the_same_of_a_file_outside_its_folder(tmp_path, choose, monkeypatch, choice):
    """Whether or not that file was there when the user read the part that names it."""
    monkeypatch.setattr(shares, "_parts", set())
    said = []
    for there in (True, False):
        ws = tmp_path / str(there) / "ws"
        inside, outside = cube_file(ws / "Cube.oswprt"), cube_file(tmp_path / str(there) / "Other.oswprt")
        S.new_part("Mid")
        insert(str(inside))
        insert(str(outside), merge=False)
        S.save_part(str(ws / "Mid.oswprt"))
        S.APP.documents.clear()
        if not there:
            outside.unlink()
            advanced._PART_CACHE.clear()
            advanced._LAST.clear()
        doc = part(ws / "Mid.oswprt")
        if choice.endswith("gone"):
            (ws / "Mid.oswprt").unlink()
        shares._parts.clear()
        monkeypatch.setenv("OPENSWX_WORKSPACE", str(ws))
        with S.serving():
            S.call("edit_feature", {"name": "Boss-Extrude1", "params": {"depth": 6}}, "agent")
        monkeypatch.delenv("OPENSWX_WORKSPACE")
        state = doc.state["Insert Part1"]
        said.append([doc.body.volume, *(str(state.get(k)).replace(str(ws.parent), "") for k in ("status", "error", "warning"))])
    assert said[0] == said[1]


@pytest.mark.parametrize("edit", [before, after])
@pytest.mark.parametrize("inside", [True, False])
def test_a_damaged_step_file_is_not_the_version_read_last(tmp_path, choose, monkeypatch, inside, edit):
    main, _, second = _set(tmp_path / "work", "main", [2, 3], monkeypatch)
    doc = part(main if inside else second)
    choose(main)
    second.write_text("{", encoding="utf-8")
    ui("rebuild")
    assert error(doc)
    second.unlink()
    edit(2)
    if edit is after:
        ui("rebuild")
    assert of_file(doc) == vol(27)


@pytest.mark.parametrize("edit", [before, after])
def test_a_step_set_that_was_read_again_and_is_gone(tmp_path, choose, monkeypatch, edit):
    main, _, second = _set(tmp_path / "work", "main", [2, 3], monkeypatch)
    larger = _set(tmp_path / "larger", "main", 5, monkeypatch)[1]
    doc = part(main)
    choose(main)
    shutil.copyfile(larger, second)
    ui("rebuild")
    main.unlink()
    second.unlink()
    for do in (lambda: edit(2), lambda: ui("undo"), lambda: ui("rebuild")):
        do()
        assert of_file(doc) == vol(125)


# ------------------------------------------------------------------------- an older version is put back with its old date


def on(doc):
    ui("activate_document", name=next(k for k, v in S.APP.documents.items() if v is doc))


@pytest.mark.parametrize("edit", [before, after])
@pytest.mark.parametrize("found", ["undo", "rebuild"])
def test_a_version_that_is_put_back_is_the_one_found_last(tmp_path, choose, edit, found):
    b = cube_file(tmp_path / "B.oswprt")
    shutil.copy2(b, tmp_path / "old")
    doc = part(b)
    always = choose(b) == "always"
    before(6)
    cube_file(b, 20)
    ui("rebuild")
    assert of_file(doc) == vol(NEW)
    shutil.copy2(tmp_path / "old", b)
    ui(found)
    if found == "undo" and not always:
        ui("rebuild")
    assert of_file(doc) == vol(CUBE)
    b.unlink()
    for depth in (3, 4):
        edit(depth)
        assert of_file(doc) == vol(CUBE)
    ui("rebuild")
    assert of_file(doc) == vol(CUBE) and not doc.state["Insert Part1"].get("warning")


@pytest.mark.parametrize("edit", [before, after])
def test_a_version_that_is_put_back_with_two_parts(tmp_path, choose, edit):
    """The second part has read the newer version; the first one finds the older one again and does not read it."""
    b = cube_file(tmp_path / "B.oswprt")
    shutil.copy2(b, tmp_path / "old")
    p, q = part(b), part(b)
    choose(b)
    cube_file(b, 20)
    ui("rebuild")
    assert of_file(q) == vol(NEW)
    shutil.copy2(tmp_path / "old", b)
    on(p)
    ui("rebuild")
    b.unlink()
    for doc in (p, q):
        on(doc)
        edit(3)
        assert of_file(doc) == vol(CUBE)


@pytest.mark.parametrize("gone", ["inner", "outer", "both"])
@pytest.mark.parametrize("edit", [before, after])
@pytest.mark.parametrize("finds", ["the outer", "each its own"])
def test_an_inner_version_that_is_put_back(tmp_path, choose, gone, edit, finds):
    """Mid.oswprt has B.oswprt: the reading of Mid with the older B counts again, not the one with the newer."""
    b = cube_file(tmp_path / "B.oswprt")
    shutil.copy2(b, tmp_path / "old")
    mid = tmp_path / "Mid.oswprt"
    S.new_part("Mid")
    insert(str(b))
    S.save_part(str(mid))
    S.APP.documents.clear()
    p, q, own = part(mid), part(mid), part(b)
    choose(b)
    for doc in (p, q, own):
        on(doc)
        ui("rebuild")
    cube_file(b, 20)
    on(q)
    ui("rebuild")
    assert of_file(q) == vol(NEW)
    shutil.copy2(tmp_path / "old", b)
    for doc in (own, p) if finds == "each its own" else (p,):
        on(doc)
        ui("rebuild")
        assert of_file(doc) == vol(CUBE)
    for f in {"inner": [b], "outer": [mid], "both": [b, mid]}[gone]:
        f.unlink()
    for doc in (p, q):
        on(doc)
        edit(3)
        assert of_file(doc) == vol(CUBE)


@pytest.mark.parametrize("gone", ["inner", "main", "both"])
@pytest.mark.parametrize("edit", [before, after])
def test_a_file_of_a_step_set_that_is_put_back(tmp_path, choose, monkeypatch, gone, edit):
    main, _, second = _set(tmp_path / "work", "main", [2, 3], monkeypatch)
    newer = _set(tmp_path / "new", "main", [2, 4], monkeypatch)[2]
    shutil.copy2(second, tmp_path / "old")
    p, q = part(main), part(main)
    choose(main)
    on(p)
    ui("rebuild")
    shutil.copyfile(newer, second)
    on(q)
    ui("rebuild")
    assert of_file(q) == vol(64)
    shutil.copy2(tmp_path / "old", second)
    on(p)
    ui("rebuild")
    assert of_file(p) == vol(27)
    for f in {"inner": [second], "main": [main], "both": [main, second]}[gone]:
        f.unlink()
    for doc in (p, q):
        on(doc)
        edit(3)
        assert of_file(doc) == vol(27)
        assert not doc.state["Insert Part1"].get("warning")


@pytest.mark.parametrize("edit", [before, after])
def test_a_damaged_version_that_is_put_back(tmp_path, choose, edit):
    """It has no shape: while it is there the part says so, and once it is gone the last one that had a shape counts."""
    b = cube_file(tmp_path / "B.oswprt")
    good = tmp_path / "good"
    shutil.copy2(b, good)
    p, q = part(b), part(b)
    choose(b)
    b.write_text("{", encoding="utf-8")
    os.utime(b, ns=(10 ** 18, 10 ** 18))
    shutil.copy2(b, tmp_path / "bad")
    ui("rebuild")
    assert error(q)
    cube_file(b, 20)
    on(p)
    ui("rebuild")
    assert of_file(p) == vol(NEW)
    shutil.copy2(tmp_path / "bad", b)
    on(q)
    ui("rebuild")
    assert error(q)
    b.unlink()
    edit(3)
    ui("rebuild")  # (with files looked at only then, it is not known to be gone before)
    assert of_file(q) == vol(NEW)  # (the damaged one gave nothing to go back to)


def test_a_version_that_is_put_back_is_only_given_to_who_may_read_it(tmp_path, choose, monkeypatch):
    b = cube_file(tmp_path / "out" / "B.oswprt")
    shutil.copy2(b, tmp_path / "old")
    doc = part(b)
    choose(b)
    cube_file(b, 20)
    ui("rebuild")
    shutil.copy2(tmp_path / "old", b)
    ui("rebuild")
    (tmp_path / "ws").mkdir()
    b.unlink()
    monkeypatch.setenv("OPENSWX_WORKSPACE", str(tmp_path / "ws"))
    S.call("edit_feature", {"name": "Boss-Extrude1", "params": {"depth": 3}}, "agent")
    assert "outside" in error(doc)
    before(4)
    assert of_file(doc) == vol(CUBE)


@pytest.mark.parametrize("edit", [before, after])
@pytest.mark.parametrize("then", ["gone", "damaged"])
def test_the_file_between_is_gone_when_the_inner_one_is_put_back(tmp_path, choose, edit, then):
    """Mid.oswprt is gone and B.oswprt is there in the older version, which Mid was read with: that shape, also in a part that
    has to be made again, and also once B is gone too."""
    b = cube_file(tmp_path / "B.oswprt")
    shutil.copy2(b, tmp_path / "old")
    mid = tmp_path / "Mid.oswprt"
    S.new_part("Mid")
    insert(str(b))
    S.save_part(str(mid))
    S.APP.documents.clear()
    p, q = part(mid), part(mid)
    choose(b)
    for doc in (p, q):
        on(doc)
        ui("rebuild")
    cube_file(b, 20)
    on(q)
    ui("rebuild")
    assert of_file(q) == vol(NEW)
    mid.unlink()
    shutil.copy2(tmp_path / "old", b)
    ui("rebuild")
    assert of_file(q) == vol(CUBE)
    if then == "damaged":  # (it gives nothing, so what was shown stays)
        b.write_text("{", encoding="utf-8")
        ui("rebuild")
        assert of_file(q) == vol(CUBE)
    b.unlink()
    for doc in (p, q):
        on(doc)
        edit(3)
        assert of_file(doc) == vol(CUBE)
        ui("rebuild")
        assert of_file(doc) == vol(CUBE)


def test_a_kept_step_tells_what_the_file_between_gave(tmp_path, choose):
    """P still has its step with the older B.oswprt. That one is back while Mid.oswprt is gone, and then B changes again: it
    was never read with Mid, so what P showed stays."""
    b = cube_file(tmp_path / "B.oswprt")
    shutil.copy2(b, tmp_path / "old")
    mid = tmp_path / "Mid.oswprt"
    S.new_part("Mid")
    insert(str(b))
    S.save_part(str(mid))
    S.APP.documents.clear()
    p, q = part(mid), part(mid)
    choose(b)
    for doc in (p, q):
        on(doc)
        ui("rebuild")
    cube_file(b, 20)
    on(q)
    ui("rebuild")
    assert of_file(q) == vol(NEW)
    mid.unlink()
    shutil.copy2(tmp_path / "old", b)
    on(p)
    ui("rebuild")
    assert of_file(p) == vol(CUBE)
    cube_file(b, 30)
    before(3)
    assert of_file(p) == vol(CUBE)
    ui("rebuild")
    assert of_file(p) == vol(CUBE)


# ----------------------------------------------------------------- the file between was also read without the one in it

BLOCK = 100  # the volume of what Mid.oswprt has of its own


def mid_with_a_block(path, inner):
    S.new_part("Mid")
    insert(str(inner))
    sk = S.create_sketch("Front")["sketch"]
    S.sketch_rectangle(sk, [50, 50], [60, 60])
    S.extrude(sk, 1)
    S.save_part(str(path))
    S.APP.documents.clear()
    return path


def damaged(path, n=0):
    path.write_text("{" + " " * n, encoding="utf-8")


@pytest.mark.parametrize("edit", [before, after])
@pytest.mark.parametrize("then", ["damaged", "gone", "another", "gone after another"])
@pytest.mark.parametrize("why", ["damaged", "an agent"])
def test_a_reading_without_the_inner_part_does_not_replace_the_full_one(tmp_path, choose, monkeypatch, why, then, edit):
    """Q is made again while Mid.oswprt gives only its own block; then Mid is gone. P keeps the shape of both."""
    (tmp_path / "ws").mkdir()
    b = cube_file(tmp_path / "out" / "B.oswprt")
    mid = mid_with_a_block(tmp_path / "ws" / "Mid.oswprt", b)
    p, q = part(mid), part(mid)
    choose(b)
    on(p)
    ui("rebuild")
    assert of_file(p) == vol(CUBE + BLOCK)
    on(q)
    if why == "damaged":
        damaged(b)
        ui("rebuild")
    else:
        with monkeypatch.context() as m:
            m.setenv("OPENSWX_WORKSPACE", str(tmp_path / "ws"))
            S.call("edit_feature", {"name": "Boss-Extrude1", "params": {"depth": 3}}, "agent")
    assert of_file(q) == vol(BLOCK)
    if then == "damaged":
        damaged(b)
    elif then != "gone":
        cube_file(b, 20)  # (never read with Mid)
    else:
        b.unlink()
    mid.unlink()
    if then == "gone after another":
        on(p)
        ui("rebuild")
        b.unlink()
    for doc in (p, q):
        on(doc)
        edit(4)
        ui("rebuild")
        assert of_file(doc) == vol(CUBE + BLOCK) and not doc.state["Insert Part1"].get("warning")
    if why == "an agent":  # (it still gets nothing of B, also not from what was read before)
        monkeypatch.setenv("OPENSWX_WORKSPACE", str(tmp_path / "ws"))
        S.call("edit_feature", {"name": "Boss-Extrude1", "params": {"depth": 2}}, "agent")
        assert error(q)


def test_going_to_the_cloud_without_the_file_changes_nothing_for_another_part(tmp_path, choose, server, net, trash):
    """The part that goes says that it has no shape in the Cloud, as for any file that is gone, and never stores just the block."""
    b = cube_file(tmp_path / "B.oswprt")
    mid = mid_with_a_block(tmp_path / "Mid.oswprt", b)
    p, q = part(mid), part(mid)
    choose(b)
    damaged(b)
    on(q)
    ui("rebuild")
    assert of_file(q) == vol(BLOCK)
    mid.unlink()
    out = ui("collab_enable", project="p1")
    assert "Insert Part1 has no shape in the cloud part: part file not found" in out["warning"]
    [f] = [f for c in server.contents.values() for f in c["features"] if f["type"] == "insert_part"]
    assert f.get(KEY) is None
    on(p)
    before(3)
    ui("rebuild")
    assert of_file(p) == vol(CUBE + BLOCK)


@pytest.mark.parametrize("then", ["damaged", "another", "another, read by the inner part"])
@pytest.mark.parametrize("step", [True, False])
def test_the_inner_version_found_last_counts_after_one_that_was_never_read(tmp_path, choose, monkeypatch, step, then):
    """Mid was read with 3 and 4, and 3 last. Mid goes, and 4 is found by a part of its own: from then on it is 4."""
    if step:
        main, _, b = _set(tmp_path / "work", "main", [2, 3], monkeypatch)
        four = _set(tmp_path / "four", "main", [2, 4], monkeypatch)[2]
    else:
        b, four = cube_file(tmp_path / "B.oswprt", 3), cube_file(tmp_path / "four" / "B.oswprt", 4)
        S.new_part("Mid")
        insert(str(b))
        main = tmp_path / "Mid.oswprt"
        S.save_part(str(main))
        S.APP.documents.clear()
    shutil.copy2(b, tmp_path / "old")
    p, q, own = part(main), part(main), part(b)
    choose(b)

    def found(doc, volume):
        on(doc)
        ui("rebuild")
        assert of_file(doc) == vol(volume)
    found(p, 27)
    os.utime(four, ns=(10 ** 18, 10 ** 18))
    shutil.copy2(four, b)
    found(q, 64)
    shutil.copy2(tmp_path / "old", b)
    found(p, 27)
    main.unlink()
    shutil.copy2(four, b)
    found(own, 64)
    if then == "damaged":
        damaged(b)
    else:
        shutil.copyfile(cube_file(tmp_path / "six.oswprt", 6) if not step else _set(tmp_path / "six", "main", [2, 6], monkeypatch)[2], b)
        if then != "another":
            found(own, 216)
    found(p, 64)
    b.unlink()
    on(p)
    before(3)
    assert of_file(p) == vol(64)
    for doc in (p, q):
        found(doc, 64)


@pytest.mark.parametrize("damage", [True, False])
def test_the_older_version_of_the_outer_file_is_not_given_to_the_one_between(tmp_path, choose, monkeypatch, damage):
    """Top was read with 3 only, and goes; the STEP set in it was read with 4 since, and keeps that once the 4 is gone."""
    main, _, b = _set(tmp_path / "work", "main", [2, 3], monkeypatch)
    four = _set(tmp_path / "four", "main", [2, 4], monkeypatch)[2]
    S.new_part("Top")
    insert(str(main))
    top = tmp_path / "Top.oswprt"
    S.save_part(str(top))
    S.APP.documents.clear()
    outer, between = part(top), part(main)
    choose(b)

    def shows(doc, volume):
        on(doc)
        ui("rebuild")
        assert of_file(doc) == vol(volume)
    shows(outer, 27)
    top.unlink()
    shutil.copyfile(four, b)
    shows(between, 64)
    if damage:
        damaged(b)
        shows(outer, 27)
    b.unlink()
    for doc, volume in ((outer, 27), (between, 64), (outer, 27)):
        shows(doc, volume)


def versions(path, sides):
    """Saves the cube `path` with each of these sides in turn, every version with a date of its own."""
    for n, side in enumerate(sides):
        cube_file(path, side)
        os.utime(path, ns=(10 ** 18 + n * 10 ** 9,) * 2)
        yield side


@pytest.mark.parametrize("edit", [before, after])
@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("n", [8, 12, advanced.FOUND + 6])
def test_the_first_version_put_back_after_many(tmp_path, choose, n, nested, edit):
    """Only Q reads each of the n newer versions; P finds the first one again, and keeps it once everything is gone."""
    b = cube_file(tmp_path / "B.oswprt", 3)
    shutil.copy2(b, tmp_path / "old")
    src = mid_with_a_block(tmp_path / "Mid.oswprt", b) if nested else b
    own = BLOCK if nested else 0
    p, q = part(src), part(src)
    choose(b)
    on(q)
    for side in versions(b, [4 + i / 8 for i in range(n)]):
        ui("rebuild")
        assert of_file(q) == vol(side ** 3 + own)
    shutil.copy2(tmp_path / "old", b)
    on(p)
    ui("rebuild")
    assert of_file(p) == vol(27 + own)
    for f in {src, b}:
        f.unlink()
    for doc in (p, q):
        on(doc)
        edit(3)
        assert of_file(doc) == vol(27 + own) and not doc.state["Insert Part1"].get("warning")
        ui("rebuild")
        assert of_file(doc) == vol(27 + own)


def test_the_version_found_last_counts_after_many_that_were_never_read(tmp_path, choose):
    """Mid was read with 3 and 4 and is gone; a part of its own finds B with 4, and then in many versions unknown to Mid."""
    b, four = cube_file(tmp_path / "B.oswprt", 3), cube_file(tmp_path / "four.oswprt", 4)
    shutil.copy2(b, tmp_path / "old")
    mid = mid_with_a_block(tmp_path / "Mid.oswprt", b)
    p, q, own = part(mid), part(mid), part(b)
    choose(b)

    def shows(doc, volume):
        on(doc)
        ui("rebuild")
        assert of_file(doc) == vol(volume)
    shows(p, 27 + BLOCK)
    shutil.copy2(four, b)
    shows(q, 64 + BLOCK)
    shutil.copy2(tmp_path / "old", b)
    shows(p, 27 + BLOCK)
    mid.unlink()
    shutil.copy2(four, b)
    shows(own, 64)
    for side in versions(b, [5 + i / 8 for i in range(advanced.FOUND + 6)]):
        shows(own, side ** 3)
    assert len(advanced._last(str(b)).found) <= advanced.FOUND + 2  # (those that Mid was read with stay)
    b.unlink()
    for doc in (q, p):
        shows(doc, 64 + BLOCK)


@pytest.mark.parametrize("nested", [False, True])
def test_a_rebuild_asks_as_many_dates_after_many_versions(tmp_path, choose, monkeypatch, nested):
    from openswx.exchange import step
    b = cube_file(tmp_path / "B.oswprt", 3)
    doc = part(mid_with_a_block(tmp_path / "Mid.oswprt", b) if nested else b)
    choose(b)
    asked, real, counts = [], step.stamp, []
    monkeypatch.setattr(step, "stamp", lambda f: asked.append(f) or real(f))
    for _ in versions(b, [4 + i / 8 for i in range(20)]):
        asked.clear()
        ui("rebuild")
        counts.append(len(asked))
    assert counts[0] == counts[-1] > 0
    for f in {b, tmp_path / "Mid.oswprt"} if nested else {b}:
        f.unlink()
    asked.clear()
    before(3)
    ui("rebuild")
    assert of_file(doc) == vol((4 + 19 / 8) ** 3 + (BLOCK if nested else 0))
    assert 0 < len(asked) <= 3 * counts[0]


def test_each_inner_file_is_looked_at_once(tmp_path, choose, monkeypatch):
    b = cube_file(tmp_path / "B.oswprt", 3)
    mid = mid_with_a_block(tmp_path / "Mid.oswprt", b)
    doc = part(mid)
    choose(b)
    for n in (4, 5, 6):
        cube_file(b, n)
        on(doc)
        ui("rebuild")
    readings, looked, real = [got for _, got in advanced._last(str(mid)).read], [], advanced._as_it_is
    assert len(readings) >= 3
    monkeypatch.setattr(advanced, "_as_it_is", lambda f: looked.append(f) or real(f))
    advanced._as_found(readings)
    assert len(looked) == 1
