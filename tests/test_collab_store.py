"""The local store of a cloud part: records, snapshots, torn tails, paths, listings."""

import pytest

from openswx.collab import ids, store
from openswx.collab.store import DocStore


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENSWX_HOME", str(tmp_path))
    return tmp_path


def test_append_then_load_round_trip(home):
    s = DocStore("collab.example.com", "d1")
    assert s.load() is None
    s.snapshot(b"snap")
    s.append(b"one")
    s.append(b"two")
    assert DocStore("collab.example.com", "d1").load() == (b"snap", [b"one", b"two"])


def test_a_torn_last_record_is_dropped_and_cut_off(home):
    s = DocStore("h", "d1")
    s.snapshot(b"snap")
    s.append(b"one")
    s.append(b"two")
    q = s.dir / "queue.bin"
    q.write_bytes(q.read_bytes()[:-2])  # a crash mid-append
    assert s.load() == (b"snap", [b"one"])
    s.append(b"three")  # does not follow garbage
    assert s.load() == (b"snap", [b"one", b"three"])
    q.write_bytes(q.read_bytes() + b"\x00\x00")  # a torn length
    assert s.load() == (b"snap", [b"one", b"three"])


def test_snapshot_truncates_the_queue(home):
    s = DocStore("h", "d1")
    s.snapshot(b"a")
    s.append(b"one")
    s.snapshot(b"b")
    assert (s.dir / "queue.bin").stat().st_size == 0
    assert s.load() == (b"b", [])


def test_queue_is_kept_when_the_snapshot_cannot_be_written(home, monkeypatch):
    s = DocStore("h", "d1")
    s.snapshot(b"a")
    s.append(b"one")

    def boom(*a):
        raise OSError("disk")

    monkeypatch.setattr(store.os, "replace", boom)
    with pytest.raises(OSError):
        s.snapshot(b"b")
    monkeypatch.undo()
    assert s.load() == (b"a", [b"one"])


def test_meta_and_remove(home):
    s = DocStore("h", "d1")
    assert s.read_meta() is None
    s.write_meta(name="Part", role="editor")
    s.write_meta(project_id="p1")
    m = s.read_meta()
    assert m["name"] == "Part" and m["project_id"] == "p1" and m["format"] == store.FORMAT
    with pytest.raises(ValueError):
        s.write_meta(evil=1)
    s.remove()
    assert not s.dir.exists() and s.load() is None


@pytest.mark.parametrize("host,doc", [
    ("h", ".."), ("h", "../x"), ("h", "a/b"), ("h", "a\\b"), ("h", "C:x"), ("h", ""), ("h", ".hidden"),
    ("h", "con"), ("h", "x.json"), ("..", "d"), ("", "d"), ("a/../..", "d")])
def test_unsafe_names_are_refused_or_contained(home, host, doc):
    try:
        s = DocStore(host, doc)
    except ValueError:
        return
    base = ids.folder() / "docs"
    assert s.dir.parent.parent == base  # (escaped, not refused: still exactly two levels inside)


def test_paths_stay_inside_the_home_folder(home):
    s = DocStore("https://Collab.Example.com:8443/x", "d-1_a.b")
    assert s.dir == ids.folder() / "docs" / "collab.example.com_8443" / "d-1_a.b"
    s.snapshot(b"x")
    assert s.dir.is_dir() and home in s.dir.parents


def test_listings(home):
    assert store.cached_listing("h") == {}
    store.save_listing("h", "projects", "o1", [{"id": "p1"}])
    store.save_listing("h", "projects", "o2", [])
    store.save_listing("h", "organisations", "", [{"id": "o1"}])
    got = store.cached_listing("h")
    assert got["projects"] == {"o1": [{"id": "p1"}], "o2": []} and got["organisations"][""] == [{"id": "o1"}]
    assert store.cached_listing("other") == {}
    DocStore("h", "d1").snapshot(b"x")  # a part's folder beside listings.json
    assert store.cached_listing("h") == got


def test_review_focus_a_change_survives_a_kill(home):
    from openswx_collab_core import Engine
    doc = {"items": [{"id": "a", "v": 1}]}
    eng = Engine("u1.client01", doc, 0)
    s = DocStore("h", "d1")
    s.snapshot(eng.save())
    after = {"items": [{"id": "a", "v": 2}]}
    frame, record = eng.local_change(after, [], "u1.client01.1", "edit", False, 1000)
    s.append(record)
    del eng, s  # killed
    snap, tail = DocStore("h", "d1").load()
    back = Engine.load(snap, tail)
    assert back.pending_count == 1 and back.live() == after
    assert len(back.resends()) == 1
    # a crash between the snapshot write and the queue truncation: the covered record is skipped
    s2 = DocStore("h", "d1")
    s2.snapshot(back.save())
    s2.append(record)
    snap, tail = s2.load()
    assert Engine.load(snap, tail).pending_count == 1
