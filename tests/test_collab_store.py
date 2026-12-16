"""The local store of a cloud part: records, snapshots, torn tails, damage, locks, paths, listings."""

import struct
import subprocess
import sys
import textwrap
import zlib

import pytest

from openswx.collab import ids, store
from openswx.collab.store import DocStore, NoSnapshot, StoreCorrupt, StoreInUse


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENSWX_HOME", str(tmp_path))
    return tmp_path


@pytest.fixture
def opened():
    """Open stores, closed at the end (a part's store is one-at-a-time)."""
    made = []

    def make(host="h", doc="d1"):
        s = DocStore(host, doc)
        made.append(s)
        return s

    yield make
    for s in made:
        s.close()


def frame(payload: bytes, crc: int | None = None) -> bytes:
    return struct.pack(">II", len(payload), zlib.crc32(payload) if crc is None else crc) + payload


def test_append_then_load_round_trip(home, opened):
    s = opened("collab.example.com")
    assert s.load() is None
    s.snapshot(b"snap")
    s.append(b"one")
    s.append(b"two")
    s.close()
    assert opened("collab.example.com").load() == (b"snap", [b"one", b"two"])


def test_append_needs_a_snapshot_first(home, opened):
    s = opened()
    with pytest.raises(NoSnapshot):
        s.append(b"one")
    assert s.load() is None


def test_a_torn_last_record_is_dropped_and_cut_off(home, opened):
    s = opened()
    s.snapshot(b"snap")
    s.append(b"one")
    s.append(b"two")
    q = s.dir / "queue.bin"
    q.write_bytes(q.read_bytes()[:-2])  # a crash mid-append
    assert s.load() == (b"snap", [b"one"])
    s.append(b"three")  # does not follow garbage
    assert s.load() == (b"snap", [b"one", b"three"])
    q.write_bytes(q.read_bytes() + b"\x00\x00")  # a torn header
    assert s.load() == (b"snap", [b"one", b"three"])


def test_a_bad_crc_at_the_tail_is_cut_silently(home, opened):
    s = opened()
    s.snapshot(b"snap")
    s.append(b"one")
    q = s.dir / "queue.bin"
    q.write_bytes(q.read_bytes() + frame(b"two", crc=1))
    assert s.load() == (b"snap", [b"one"])
    assert [p.name for p in s.dir.iterdir() if "corrupt" in p.name] == []


@pytest.mark.parametrize("bad", [
    pytest.param(struct.pack(">II", 0xFFFFFFF0, 0) + b"x" * 20, id="huge length"),
    pytest.param(struct.pack(">II", 0, 0) + b"x" * 20, id="zero length"),
    pytest.param(frame(b"two", crc=1), id="crc failure"),
])
def test_damage_in_the_middle_is_kept_and_reported(home, opened, bad):
    s = opened()
    s.snapshot(b"snap")
    s.append(b"one")
    q = s.dir / "queue.bin"
    q.write_bytes(q.read_bytes() + bad + frame(b"three"))
    whole = q.read_bytes()
    with pytest.raises(StoreCorrupt) as e:
        s.load()
    assert e.value.snapshot == b"snap" and e.value.records == [b"one"]
    assert e.value.copy.read_bytes() == whole and e.value.copy.name.startswith("queue.bin.corrupt-")
    assert e.value.dropped == len(whole) - len(frame(b"one"))
    assert s.load() == (b"snap", [b"one"])  # cut: loads cleanly now


def test_a_bad_length_at_the_tail_is_cut_silently(home, opened):
    s = opened()
    s.snapshot(b"snap")
    s.append(b"one")
    q = s.dir / "queue.bin"
    q.write_bytes(q.read_bytes() + struct.pack(">II", 0, 0))
    assert s.load() == (b"snap", [b"one"])


def test_a_failed_append_does_not_poison_later_ones(home, opened, monkeypatch):
    s = opened()
    s.snapshot(b"snap")
    s.append(b"one")

    def short_write(fh, data):  # ENOSPC halfway
        fh.write(data[: len(data) // 2])
        fh.flush()
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as m:
        m.setattr(store, "_write", short_write)
        with pytest.raises(OSError):
            s.append(b"two")
    s.append(b"three")
    assert s.load() == (b"snap", [b"one", b"three"])


def test_a_failed_fsync_in_append_is_cut_off_and_raised(home, opened, monkeypatch):
    s = opened()
    s.snapshot(b"snap")
    s.append(b"one")
    real = store.os.fsync
    calls = []

    def flaky(fd):
        calls.append(fd)
        if len(calls) == 1:
            raise OSError(5, "I/O error")
        real(fd)

    with monkeypatch.context() as m:
        m.setattr(store.os, "fsync", flaky)
        with pytest.raises(OSError):
            s.append(b"two")
    s.append(b"three")
    assert s.load() == (b"snap", [b"one", b"three"])


def test_append_and_snapshot_fsync(home, opened, monkeypatch):
    s = opened()
    real = store.os.fsync
    calls = []
    monkeypatch.setattr(store.os, "fsync", lambda fd: (calls.append(fd), real(fd))[1])
    s.snapshot(b"snap")
    after_snapshot = len(calls)
    assert after_snapshot >= 1  # the snapshot file (and, on POSIX, its folder)
    s.append(b"one")
    assert len(calls) > after_snapshot  # the record
    n = len(calls)
    s.snapshot(b"snap2")  # the new snapshot, then the emptied queue
    assert len(calls) >= n + 2


def test_snapshot_truncates_the_queue(home, opened):
    s = opened()
    s.snapshot(b"a")
    s.append(b"one")
    s.snapshot(b"b")
    assert (s.dir / "queue.bin").stat().st_size == 0
    assert s.load() == (b"b", [])


def test_queue_is_kept_when_the_snapshot_cannot_be_written(home, opened, monkeypatch):
    s = opened()
    s.snapshot(b"a")
    s.append(b"one")

    def boom(*a):
        raise OSError("disk")

    with monkeypatch.context() as m:
        m.setattr(store.os, "replace", boom)
        with pytest.raises(OSError):
            s.snapshot(b"b")
    assert s.load() == (b"a", [b"one"])


def test_meta(home, opened):
    s = opened()
    assert s.read_meta() is None
    s.write_meta(name="Part", role="editor")
    s.write_meta(project_id="p1")
    m = s.read_meta()
    assert m["name"] == "Part" and m["project_id"] == "p1" and m["format"] == store.FORMAT
    with pytest.raises(ValueError):
        s.write_meta(evil=1)


def test_remove_goes_through_a_tombstone_and_reports_failure(home, opened, monkeypatch):
    s = opened()
    s.snapshot(b"x")
    seen = []

    def fail(p, *a, **k):
        seen.append(p)
        raise OSError("in use")

    with monkeypatch.context() as m:
        m.setattr(store.shutil, "rmtree", fail)
        with pytest.raises(OSError):
            s.remove()
    assert not s.dir.exists() and s.load() is None  # gone at once, though the delete failed
    assert seen and seen[0].name.startswith(".d1.removing-") and seen[0].exists()
    s.close()
    opened()  # the next open of a store for the host cleans the leftover
    assert not seen[0].exists()


def test_remove(home, opened):
    s = opened()
    s.snapshot(b"x")
    s.remove()
    assert not s.dir.exists() and s.load() is None
    s.remove()  # (nothing there: not an error)


def test_a_second_store_for_a_part_in_this_process_is_refused(home, opened):
    a = opened()
    with pytest.raises(StoreInUse):
        DocStore("h", "d1")
    opened("h", "d2")  # another part: fine
    a.close()
    opened()  # released by close()


def test_a_second_process_is_refused_and_an_ended_one_lets_go(home):
    code = textwrap.dedent("""
        import sys
        from openswx.collab.store import DocStore
        s = DocStore("h", "d1")
        print("held", flush=True)
        sys.stdin.readline()
    """)
    p = subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert p.stdout.readline().strip() == "held"
        with pytest.raises(StoreInUse):
            DocStore("h", "d1")
    finally:
        p.stdin.close()  # (it ends without closing the store: the OS lets the lock go)
        p.wait(timeout=30)
    DocStore("h", "d1").close()


@pytest.mark.parametrize("host,doc", [
    ("h", ".."), ("h", "../x"), ("h", "a/b"), ("h", "a\\b"), ("h", "C:x"), ("h", ""), ("h", ".hidden"),
    ("h", "con"), ("h", "x.json"), ("..", "d"), ("", "d"), ("a/../..", "d")])
def test_unsafe_names_are_refused(home, host, doc):
    with pytest.raises(ValueError):
        DocStore(host, doc)


def test_paths_stay_inside_the_home_folder(home, opened):
    s = opened("https://Collab.Example.com:8443/x", "d-1_a.b")
    assert s.dir == ids.folder() / "docs" / "collab.example.com_8443" / "d-1_a.b"
    s.snapshot(b"x")
    assert s.dir.is_dir() and home in s.dir.parents


def test_listings(home, opened):
    assert store.cached_listing("h") == {}
    store.save_listing("h", "projects", "o1", [{"id": "p1"}])
    store.save_listing("h", "projects", "o2", [])
    store.save_listing("h", "organisations", "", [{"id": "o1"}])
    got = store.cached_listing("h")
    assert got["projects"] == {"o1": [{"id": "p1"}], "o2": []} and got["organisations"][""] == [{"id": "o1"}]
    assert store.cached_listing("other") == {}
    opened().snapshot(b"x")  # a part's folder beside listings.json
    assert store.cached_listing("h") == got


def test_a_change_survives_a_kill_and_reload(home, opened):
    from openswx_collab_core import Engine
    doc = {"items": [{"id": "a", "v": 1}]}
    eng = Engine("u1.client01", doc, 0)
    s = opened()
    s.snapshot(eng.save())
    after = {"items": [{"id": "a", "v": 2}]}
    _frame, record = eng.local_change(after, [], "u1.client01.1", "edit", False, 1000)
    s.append(record)
    del eng
    s.close()  # killed: the objects are gone, the OS let the lock go
    s = opened()
    snap, tail = s.load()
    back = Engine.load(snap, tail)
    assert back.pending_count == 1 and back.live() == after
    assert len(back.resends()) == 1
    # a crash between the snapshot write and the queue truncation: the covered record is skipped
    s.snapshot(back.save())
    s.append(record)
    snap, tail = s.load()
    assert Engine.load(snap, tail).pending_count == 1


def test_a_snapshot_tries_again_when_the_rename_is_refused_for_a_moment(home, opened, monkeypatch):
    s = opened()
    real = store.os.replace
    refused = []

    def busy(a, b):
        if len(refused) < 2:  # (an antivirus scanning the old snapshot: twice, then it lets go)
            refused.append(1)
            raise PermissionError(32, "in use by another process")
        return real(a, b)
    monkeypatch.setattr(store, "REPLACE_WAIT", 0.001)
    monkeypatch.setattr(store.os, "replace", busy)
    s.snapshot(b"state")
    assert refused == [1, 1] and s.load() == (b"state", [])


def test_a_snapshot_rename_refused_for_good_is_raised(home, opened, monkeypatch):
    s = opened()
    s.snapshot(b"old")

    def busy(a, b):
        raise PermissionError(32, "in use by another process")
    monkeypatch.setattr(store, "REPLACE_WAIT", 0.001)
    monkeypatch.setattr(store.os, "replace", busy)
    with pytest.raises(PermissionError):
        s.snapshot(b"new")
    monkeypatch.undo()
    assert s.load() == (b"old", [])


def _engine_state(n: int = 0) -> bytes:
    from openswx_collab_core import Engine
    return Engine("u1.testclient", {"features": [], "n": n}, 3).save()


def test_peeks_are_bounded_and_go_with_their_store(home, opened, monkeypatch):
    monkeypatch.setattr(store, "_PEEKS", {})
    monkeypatch.setattr(store, "PEEKS_MAX", 2)
    for doc in ("a", "b", "c"):
        s = opened(doc=doc)
        s.snapshot(_engine_state())
        s.close()
        assert store.peek("h", doc).pending == 0
    assert len(store._PEEKS) == 2 and not any(k.endswith("a") for k in store._PEEKS)  # (the oldest went)
    assert store.forget_document("h", "c").outcome == store.REMOVED
    assert len(store._PEEKS) == 1


def test_a_snapshot_replaced_while_it_is_peeked_at_goes_through(home, opened):
    """Windows: os.replace over a snapshot another thread is reading fails for a moment (a sharing violation);
    the store's retry takes it, and a peek meanwhile reads the old state or the new, never an error."""
    import threading
    s = opened()
    s.snapshot(_engine_state())
    stop, seen = threading.Event(), []

    def peeking():
        while not stop.is_set():
            store._PEEKS.clear()  # (read the files every time)
            seen.append(store.peek("h", "d1"))
    t = threading.Thread(target=peeking)
    t.start()
    try:
        for n in range(40):
            s.snapshot(_engine_state(n))
    finally:
        stop.set()
        t.join()
    bad = [p for p in seen if p is None or p.error is not None]
    assert seen and not bad, (len(seen), bad[:3])


@pytest.mark.parametrize("platform", ["win32", "linux"])
def test_a_store_that_cannot_be_read_is_read_once_until_it_changes(home, opened, monkeypatch, platform):
    """peek runs once per row of a listing with the command lock held: a sharing violation is waited out only
    on Windows, and a store that stays unreadable is remembered, so later peeks neither read nor wait."""
    from pathlib import Path
    monkeypatch.setattr(store, "_PEEKS", {})
    monkeypatch.setattr(store.sys, "platform", platform)
    slept = []
    monkeypatch.setattr(store.time, "sleep", slept.append)
    s = opened()
    s.snapshot(_engine_state())
    s.close()
    reads = []
    real = Path.read_bytes

    def refused(self):
        if self.name == "snapshot.bin":
            reads.append(self)
            raise PermissionError(13, "denied")
        return real(self)
    monkeypatch.setattr(Path, "read_bytes", refused)
    first = store.peek("h", "d1")
    assert first.error is not None
    tries = store.REPLACE_TRIES if platform == "win32" else 1
    assert len(reads) == tries and len(slept) == tries - 1
    for _ in range(3):
        assert store.peek("h", "d1") == first
    assert len(reads) == tries and len(slept) == tries - 1  # (remembered: no read, no wait)
    [(key, (sig, got, again))] = store._PEEKS.items()
    assert again is not None
    store._PEEKS[key] = (sig, got, 0.0)  # (UNREADABLE_AGAIN later: a permission put right changes no file time)
    store.peek("h", "d1")
    assert len(reads) == 2 * tries
    monkeypatch.setattr(Path, "read_bytes", real)
    s = opened()
    s.snapshot(_engine_state(1))  # (the files changed: read again)
    s.close()
    assert store.peek("h", "d1").error is None


def test_edit_meta_of(home, opened):
    s = opened("h", "d1")
    s.write_meta(name="A", watch=["w1"])
    s.close()
    assert DocStore.edit_meta_of("h", "d1", lambda m: {"name": m["name"] + "B", "watch": None}) is True
    assert DocStore.read_meta_of("h", "d1")["name"] == "AB" and "watch" not in DocStore.read_meta_of("h", "d1")
    held = opened("h", "d1")  # (in use: not edited, `edit` not called)
    called = []
    assert DocStore.edit_meta_of("h", "d1", lambda m: called.append(m) or {"name": "X"}) is False
    assert called == [] and held.read_meta()["name"] == "AB"
    held.close()
    assert DocStore.edit_meta_of("h", "nothing", lambda m: {"name": "X"}) is False  # (no store folder)
    assert not list((ids.folder() / "docs" / "h").glob(".nothing*"))  # (and no lock file left)
    assert DocStore.edit_meta_of("h", "../evil", lambda m: {"name": "X"}) is False  # (not a usable id)
    (ids.folder() / "docs" / "h" / "d1" / "meta.json").write_text("[]", encoding="utf-8")
    assert DocStore.edit_meta_of("h", "d1", lambda m: {"name": "X"}) is False  # (meta not a dict)
    s = opened("h", "d2")
    s.write_meta(name="A")
    s.close()
    with pytest.raises(ValueError):  # (an unknown field is a bug of the caller: not swallowed)
        DocStore.edit_meta_of("h", "d2", lambda m: {"bogus": 1})
    assert DocStore.read_meta_of("h", "d2")["name"] == "A"
    assert opened("h", "d2")  # (the lock was let go)


def test_edit_meta_of_survives_a_meta_it_cannot_read(home, opened):
    s = opened("h", "d1")
    s.write_meta(name="A")
    s.close()
    meta = ids.folder() / "docs" / "h" / "d1" / "meta.json"
    meta.unlink()
    meta.mkdir()  # (a folder where the file should be)
    assert DocStore.edit_meta_of("h", "d1", lambda m: {"name": "X"}) is False
    meta.rmdir()
    meta.write_text("[" * 100_000, encoding="utf-8")  # (nested without end)
    assert DocStore.edit_meta_of("h", "d1", lambda m: {"name": "X"}) is False
    assert opened("h", "d1")  # (the lock was let go)
