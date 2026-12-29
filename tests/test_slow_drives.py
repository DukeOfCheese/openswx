"""Inserted files on a drive or share that answers slowly (openswx/system/slowdrives.py): every file is asked for, however
long it takes, until the user chooses to have them checked only on Rebuild.

The clock and the drives are made up: `takes` is how many seconds each drive takes to answer for one file."""

# ruff: noqa: F811 (fixtures are imported, then asked for by name)

from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("openswx_collab_core")
pytest.importorskip("httpx")
pytest.importorskip("msgpack")

from openswx import session as S  # noqa: E402
from openswx.core import advanced  # noqa: E402
from openswx.system import slowdrives  # noqa: E402
from test_collab_doc import _home  # noqa: E402, F401
from test_files_transfer import docs, events, move, net, server, trash  # noqa: E402, F401
from test_inserted_shapes import CUBE, HOST, KEY, cube_file, error, go_cloud, host, insert, other_client, vol  # noqa: E402


class SlowDisk:
    """The drives as `stamp` (exchange/step.py) finds them, by a clock of their own. takes: {drive: seconds a file}."""

    def __init__(self, monkeypatch):
        from openswx.exchange import step
        self.now, self.takes, self.asked, real = 0.0, {}, [], step.stamp

        def stamp(path):
            self.asked.append(Path(path).name)
            self.now += self.takes.get(slowdrives.drive_of(path), 0.0)
            return real(path)
        monkeypatch.setattr(step, "stamp", stamp)
        monkeypatch.setattr(slowdrives, "monotonic", lambda: self.now)


@pytest.fixture
def disk(monkeypatch, tmp_path):
    """The folders A, B, ... of tmp_path count as drives of their own; anything else is the drive "disk"."""
    slowdrives.reset()

    def drive_of(path):
        parts = Path(path).parts
        return next((p for p in parts if p in ("Z:", "Y:")), "disk") if parts else "disk"
    monkeypatch.setattr(slowdrives, "drive_of", lambda path: drive_of(str(path).replace("driveZ", "Z:").replace("driveY", "Y:")))
    yield SlowDisk(monkeypatch)
    slowdrives.reset()


def two(tmp_path, other="driveZ"):
    """Host with A.oswprt and B.oswprt inserted, on one drive or on two."""
    a, b = cube_file(tmp_path / "driveZ" / "A.oswprt"), cube_file(tmp_path / other / "B.oswprt")
    doc = host()
    insert(str(a), merge=False)
    insert(str(b), merge=False, position=[0, 0, 50])
    return a, b, doc


def edit(doc, depth):
    """An ordinary edit after both of them; which files it asked the drives for."""
    if "Boss-Extrude2" not in [f["name"] for f in doc.features]:
        sk = S.create_sketch("Front")["sketch"]
        S.sketch_rectangle(sk, [-20, -20], [-10, -10])
        S.extrude(sk, 1)
    return depth and S.call("edit_feature", {"name": "Boss-Extrude2", "params": {"depth": depth}}, "ui")


def looked(disk, doc, depth):
    disk.asked.clear()
    edit(doc, depth)
    return sorted(set(disk.asked))


# ------------------------------------------------------------------------------------- right, however slow


def test_the_second_file_on_a_slow_drive_is_looked_at_too(tmp_path, disk):
    a, b, doc = two(tmp_path)
    disk.takes = {"Z:": 5.0}
    cube_file(b, 20)
    S.call("rebuild", {}, "ui")
    assert doc.body.volume == vol(HOST + CUBE + 20 ** 3)
    cube_file(b, 12)
    edit(doc, 2)
    assert doc.body.volume == vol(HOST + CUBE + 12 ** 3 + 200)


@pytest.mark.parametrize("answer", [None, "rebuild"])
def test_only_the_file_that_is_missing_is_said_to_be(tmp_path, disk, answer):
    a, b, doc = two(tmp_path)
    S.save_part(str(tmp_path / "Host.oswprt"))
    if answer:
        disk.takes = {"Z:": 5.0}
        edit(doc, 2)
        slowdrives.answer("Z:", answer)
    S.APP.documents.clear()
    a.unlink()
    advanced._PART_CACHE.clear()
    advanced._LAST.clear()
    disk.takes = {"Z:": 5.0}
    S.call("open_part", {"path": str(tmp_path / "Host.oswprt")}, "ui")
    for _ in range(2):
        assert "not found" in error(S.APP.doc, "Insert Part1") and not error(S.APP.doc, "Insert Part2")
        assert S.APP.doc.body.volume == vol(HOST + CUBE)
        S.call("rebuild", {}, "ui")


@pytest.mark.parametrize("answer", [None, "rebuild"])
@pytest.mark.parametrize("shown", [True, False])
def test_a_move_stores_every_shape_that_is_there(server, trash, docs, net, tmp_path, disk, shown, answer):
    a, b, doc = two(tmp_path)
    S.save_part(str(docs / "Host.oswprt"))
    disk.takes = {"Z:": 5.0}
    if answer:
        edit(doc, 2)
        slowdrives.answer("Z:", answer)
        S.call("undo", {}, "ui")
    if not shown:
        S.APP.documents.clear()
    a.unlink()
    advanced._PART_CACHE.clear()
    advanced._LAST.clear()
    out = move("Host.oswprt")
    [made] = server.contents.values()
    assert [bool(f.get(KEY)) for f in made["features"] if f["type"] == "insert_part"] == [False, True]
    assert "Insert Part1" in out["warning"] and "Insert Part2" not in out["warning"]


@pytest.mark.parametrize("answer", [None, "rebuild"])
def test_a_move_stores_the_files_as_they_are_now(server, trash, docs, net, tmp_path, disk, answer):
    a, b, doc = two(tmp_path)
    disk.takes = {"Z:": 5.0}
    edit(doc, 2)
    if answer:
        slowdrives.answer("Z:", answer)
    S.save_part(str(docs / "Host.oswprt"))
    cube_file(a, 20)
    move("Host.oswprt")
    [made] = server.contents.values()
    d, _ = other_client(made)
    assert d.body.volume == vol(HOST + 20 ** 3 + CUBE + 200)


# ------------------------------------------------------------------------------------------ the question


def test_a_normal_drive_asks_nothing(tmp_path, disk):
    _, _, doc = two(tmp_path)
    disk.takes = {"Z:": 0.2}
    edit(doc, 2)
    edit(doc, 3)
    S.call("rebuild", {}, "ui")
    assert slowdrives.listed() == []


def test_a_slow_drive_is_asked_about_once(tmp_path, disk):
    a, b, doc = two(tmp_path)
    edit(doc, 0)
    disk.takes = {"Z:": 0.7}  # (no file takes a second, the two of them do)
    assert looked(disk, doc, 2) == ["A.oswprt", "B.oswprt"]
    assert slowdrives.listed() == [{"drive": "Z:", "seconds": 1.4, "check": None}]
    assert looked(disk, doc, 3) == ["A.oswprt", "B.oswprt"]  # (until it is answered: as before)
    S.call("answer_slow_drive", {"drive": "Z:", "check": "always"}, "ui")
    revision = slowdrives.REVISION[0]
    assert looked(disk, doc, 4) == ["A.oswprt", "B.oswprt"]
    assert slowdrives.listed()[0]["check"] == "always" and slowdrives.REVISION[0] == revision


def test_only_on_rebuild_and_back(tmp_path, disk):
    a, b, doc = two(tmp_path)
    disk.takes = {"Z:": 5.0}
    edit(doc, 2)
    S.call("answer_slow_drive", {"drive": "Z:", "check": "rebuild"}, "ui")
    cube_file(a, 20)
    assert looked(disk, doc, 3) == [] and doc.body.volume == vol(HOST + 2 * CUBE + 300)
    disk.asked.clear()
    S.call("rebuild", {}, "ui")
    assert set(disk.asked) == {"A.oswprt", "B.oswprt"} and doc.body.volume == vol(HOST + 20 ** 3 + CUBE + 300)
    cube_file(b, 20)
    assert looked(disk, doc, 4) == [] and doc.body.volume == vol(HOST + 20 ** 3 + CUBE + 400)
    S.call("answer_slow_drive", {"drive": "Z:", "check": "always"}, "ui")
    assert looked(disk, doc, 5) == ["A.oswprt", "B.oswprt"] and doc.body.volume == vol(HOST + 2 * 20 ** 3 + 500)


def test_an_edit_that_builds_the_inserted_part_again_reads_the_file(tmp_path, disk):
    a, b, doc = two(tmp_path)
    disk.takes = {"Z:": 5.0}
    edit(doc, 2)
    slowdrives.answer("Z:", "rebuild")
    cube_file(a, 20)
    S.call("edit_feature", {"name": "Boss-Extrude1", "params": {"depth": 6}}, "ui")
    assert doc.body.volume == vol(40 * 30 * 6 + 20 ** 3 + CUBE + 200)


def test_update_from_file_and_a_file_given_now_ask_for_every_file(tmp_path, disk):
    a, b, doc = two(tmp_path)
    disk.takes = {"Z:": 5.0}
    edit(doc, 2)
    slowdrives.answer("Z:", "rebuild")
    cube_file(b, 20)
    disk.asked.clear()
    S.call("update_inserted_part", {"name": "Insert Part1"}, "ui")
    assert "B.oswprt" in disk.asked and doc.body.volume == vol(HOST + CUBE + 20 ** 3 + 200)
    cube_file(b, 12)
    insert(str(a), merge=False, position=[0, 0, 200])
    assert doc.body.volume == vol(HOST + 2 * CUBE + 12 ** 3 + 200)


def test_two_drives_are_two_questions(tmp_path, disk):
    a, b, doc = two(tmp_path, "driveY")
    disk.takes = {"Z:": 5.0, "Y:": 3.0}
    edit(doc, 2)
    assert [(d["drive"], d["seconds"]) for d in slowdrives.listed()] == [("Z:", 5.0), ("Y:", 3.0)]
    S.call("answer_slow_drive", {"drive": "Z:", "check": "rebuild"}, "ui")
    assert looked(disk, doc, 3) == ["B.oswprt"]
    assert [d["check"] for d in slowdrives.listed()] == ["rebuild", None]


def test_the_answer_is_the_users_and_for_a_drive_that_was_asked_about(tmp_path, disk):
    _, _, doc = two(tmp_path)
    disk.takes = {"Z:": 5.0}
    edit(doc, 2)
    for name, args in (("answer_slow_drive", {"drive": "Z:", "check": "rebuild"}), ("slow_drives", {})):
        with pytest.raises(S.CommandError, match="is for the user"):
            S.call(name, args, "agent")
        assert not S.COMMANDS[name]["mcp"]
    for args in ({"drive": "Q:", "check": "rebuild"}, {"drive": "Z:", "check": "never"}):
        with pytest.raises(S.CommandError):
            S.call("answer_slow_drive", args, "ui")
    assert S.call("slow_drives", {}, "ui") == {"drives": [{"drive": "Z:", "seconds": 10.0, "check": None}]}


def test_a_cloud_part_with_its_shapes_asks_no_drive(server, net, tmp_path, disk):
    _, _, doc = two(tmp_path)
    go_cloud(net)
    disk.takes = {"Z:": 5.0}
    assert looked(disk, doc, 2) == [] and slowdrives.listed() == []


@pytest.mark.parametrize("path, drive", [
    ("C:\\Parts\\a.oswprt", "C:"), ("z:/parts/a.oswprt", "Z:"), ("\\\\NAS\\Parts\\x\\a.oswprt", "\\\\nas\\parts"),
    ("/mnt/nas/x/a.oswprt", "/mnt/nas"), ("/a.oswprt", "/")])
def test_drive_of(path, drive):
    assert slowdrives.drive_of(path) == drive


def test_a_share_that_is_not_allowed_is_not_asked(tmp_path, disk):
    from openswx.core.advanced import still_holds
    disk.takes = {"disk": 5.0}
    assert still_holds([("//host.invalid/share/a.oswprt", (1, 1))], []) is False
    assert disk.asked == [] and slowdrives.listed() == []


# ------------------------------------------------------------------------- never back to an older version of a file


def volume(doc) -> float:
    return S.call("get_mass_properties", {}, "ui")["volume"]


@pytest.mark.parametrize("answer", ["always", "rebuild"])
def test_what_a_rebuild_read_stays_through_undo_redo_and_values_set_back(tmp_path, disk, answer):
    a, b, doc = two(tmp_path)
    edit(doc, 2)
    disk.takes = {"Z:": 5.0}
    edit(doc, 3)
    S.call("answer_slow_drive", {"drive": "Z:", "check": answer}, "ui")
    cube_file(b, 20)
    edit(doc, 4)
    assert volume(doc) == vol(HOST + CUBE + (CUBE if answer == "rebuild" else 20 ** 3) + 400)
    S.call("rebuild", {}, "ui")
    for name, args, depth in (("get_model", {}, 4), ("undo", {}, 3), ("undo", {}, 2), ("redo", {}, 3), ("redo", {}, 4),
                              ("edit_feature", {"name": "Boss-Extrude2", "params": {"depth": 3}}, 3)):
        S.call(name, args, "ui")
        assert volume(doc) == vol(HOST + CUBE + 20 ** 3 + 100 * depth), name
    from build123d import import_step
    S.call("export_file", {"path": str(tmp_path / "out.step")}, "ui")
    assert import_step(str(tmp_path / "out.step")).volume == pytest.approx(HOST + CUBE + 20 ** 3 + 300, rel=1e-6)


def test_after_the_newer_file_the_drive_is_left_alone_again(tmp_path, disk):
    a, b, doc = two(tmp_path)
    edit(doc, 2)
    slowdrives._drives["Z:"] = {"drive": "Z:", "seconds": 5.0, "check": "rebuild"}
    cube_file(b, 20)
    S.call("rebuild", {}, "ui")
    S.call("undo", {}, "ui")
    disk.asked.clear()
    edit(doc, 5)
    edit(doc, 6)
    assert disk.asked == [] and doc.body.volume == vol(HOST + CUBE + 20 ** 3 + 600)


def test_a_missing_file_is_not_looked_for_at_every_edit(tmp_path, disk):
    a, b, doc = two(tmp_path)
    edit(doc, 2)
    slowdrives._drives["Z:"] = {"drive": "Z:", "seconds": 5.0, "check": "rebuild"}
    b.unlink()
    S.call("rebuild", {}, "ui")
    advanced._PART_CACHE.clear()  # (as when nothing of it was read since openswx was started)
    advanced._LAST.clear()
    S.call("edit_feature", {"name": "Boss-Extrude1", "params": {"depth": 6}}, "ui")  # (before it: it has to be read)
    assert "not found" in error(doc, "Insert Part2")
    disk.asked.clear()
    edit(doc, 5)
    edit(doc, 6)
    assert disk.asked == [] and "not found" in error(doc, "Insert Part2")
    cube_file(b, 20)
    S.call("rebuild", {}, "ui")
    assert not error(doc, "Insert Part2")


def test_an_older_version_does_not_come_back_for_a_file_that_is_gone(tmp_path):
    a, b, doc = two(tmp_path)
    edit(doc, 2)
    cube_file(b, 20)
    edit(doc, 3)
    assert doc.body.volume == vol(HOST + CUBE + 20 ** 3 + 300)
    b.unlink()
    edit(doc, 4)
    assert doc.body.volume == vol(HOST + CUBE + 20 ** 3 + 400)
    for depth in (3, 2):  # (2 was made with the older one)
        S.call("undo", {}, "ui")
        assert volume(doc) == vol(HOST + CUBE + 20 ** 3 + 100 * depth)


@pytest.mark.parametrize("open_part", [True, False])
@pytest.mark.parametrize("inside", [True, False])
def test_a_rebuild_of_an_assembly_reaches_the_inserted_files(tmp_path, disk, inside, open_part):
    a, b, doc = two(tmp_path)
    S.save_part(str(tmp_path / "Host.oswprt"))
    if not open_part:
        S.APP.documents.clear()
    S.new_assembly("Rig")
    S.insert_component(str(tmp_path / "Host.oswprt"))
    if inside:
        S.save_part(str(tmp_path / "Rig.oswasm"))
        S.new_assembly("Top")
        S.insert_component(str(tmp_path / "Rig.oswasm"))
    asm = S.APP.active_doc
    assert volume(asm) == vol(HOST + 2 * CUBE)
    slowdrives._drives["Z:"] = {"drive": "Z:", "seconds": 5.0, "check": "rebuild"}
    cube_file(b, 20)
    out = S.call("rebuild", {}, "ui")
    assert out["rebuild"]["errors"] == {} and S.APP.active_doc is asm
    assert volume(asm) == vol(HOST + CUBE + 20 ** 3)
    if open_part:
        assert not doc.dirty
    b.unlink()
    S.call("rebuild", {}, "ui")  # (a file that is gone changes nothing, as in a part)
    assert volume(asm) == vol(HOST + CUBE + 20 ** 3)


@pytest.mark.parametrize("kind", ["plain part", "part", "assembly", "assembly in an assembly"])
def test_rebuild_does_not_mark_what_is_saved_as_changed(tmp_path, kind):
    """Again and again, also when an inserted file has changed: what would be saved is the same."""
    a, b, doc = two(tmp_path)
    S.save_part(str(tmp_path / "Host.oswprt"))
    if kind == "plain part":
        doc = host()
        S.save_part(str(tmp_path / "Plain.oswprt"))
    elif kind != "part":
        S.new_assembly("Rig")
        for at in (0, 50):
            S.insert_component(str(tmp_path / "Host.oswprt"), [at, 0, 0])
        S.save_part(str(tmp_path / "Rig.oswasm"))
        if kind != "assembly":
            S.new_assembly("Top")
            S.insert_component(str(tmp_path / "Rig.oswasm"))
            S.save_part(str(tmp_path / "Top.oswasm"))
    d = S.APP.active_doc
    assert not d.dirty
    for i in range(4):
        if i == 2:
            cube_file(b, 20)
        S.call("rebuild", {}, "ui")
        assert not d.dirty and not doc.dirty, i
    S.call("set_material", {"name": "Brass"}, "ui") if kind.endswith("part") else S.call(
        "move_component", {"name": d.components[0].name, "position": [1, 2, 3]}, "ui")
    assert d.dirty
    S.call("rebuild", {}, "ui")
    assert d.dirty
