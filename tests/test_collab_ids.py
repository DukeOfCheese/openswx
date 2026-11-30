"""Protocol-form ids (<user id>.<client id>.<counter>) and the installation id behind them."""

import re
import subprocess
import sys
import textwrap

import pytest

from openswx.collab import ids


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENSWX_HOME", str(tmp_path))
    ids._forget()
    yield tmp_path
    ids._forget()


def test_ids_have_the_protocol_form(home):
    inst = ids.installation("collab.example.com")
    assert re.fullmatch(r"[A-Za-z0-9]{16}", inst.client_id)
    a, b = inst.next("u1"), inst.next("u1")
    assert re.fullmatch(r"u1\.[A-Za-z0-9]{16}\.\d+", a)
    assert a != b
    assert ids.installation("collab.example.com") is inst  # one per server and process


def test_the_installation_id_is_kept_across_runs(home):
    first = ids.installation("collab.example.com").client_id
    ids._forget()  # (as a new run: the lock is let go)
    assert ids.installation("collab.example.com").client_id == first
    assert ids.installation("other.example.com").client_id != first


def test_the_counter_never_goes_back_across_restarts_or_crashes(home):
    inst = ids.installation("h")
    taken = [int(inst.next("u1").rsplit(".", 1)[1]) for _ in range(3)]
    ids._forget()  # a crash: the object is dropped without saving anything
    again = ids.installation("h")
    assert again.client_id == inst.client_id
    n = int(again.next("u1").rsplit(".", 1)[1])
    assert n > max(taken)


def test_a_block_is_reserved_before_any_id_of_it_is_used(home):
    inst = ids.installation("h")
    for _ in range(1001):
        n = int(inst.next("u1").rsplit(".", 1)[1])
    counter = home / "collab" / f"h.{inst.client_id}.counter"
    assert int(counter.read_text()) > n


def test_a_second_process_gets_a_fresh_id(home):
    holder = textwrap.dedent("""
        import sys, time
        from openswx.collab import ids
        inst = ids.installation("shared.example.com")
        print(inst.client_id, flush=True)
        sys.stdin.readline()
    """)
    p = subprocess.Popen([sys.executable, "-c", holder], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        theirs = p.stdout.readline().strip()
        assert re.fullmatch(r"[A-Za-z0-9]{16}", theirs)
        mine = ids.installation("shared.example.com")
        assert mine.client_id != theirs
        assert re.fullmatch(r"u1\.[A-Za-z0-9]{16}\.\d+", mine.next("u1"))
    finally:
        p.stdin.close()
        p.wait(timeout=30)
    ids._forget()
    assert ids.installation("shared.example.com").client_id == theirs  # the lock is free again: the kept id


def test_bad_user_ids_are_refused(home):
    inst = ids.installation("h")
    for bad in ("", "a.b", "a b", "x" * 65):
        with pytest.raises(ValueError):
            inst.next(bad)


def test_the_source_is_local_until_signed_in(home):
    new = ids.source()
    assert re.fullmatch(r"local\.[A-Za-z0-9]{16}\.\d+", new())
    ids.set_user("u7", "https://collab.example.com")
    assert re.fullmatch(r"u7\.[A-Za-z0-9]{16}\.\d+", new())
    assert new().split(".")[1] == ids.installation("collab.example.com").client_id
    ids.set_user(None, None)
    assert new().startswith("local.")


def test_a_new_feature_and_sketch_entity_get_new_ids_with_labels(home):
    from openswx.core.document import PartDocument
    from openswx.core.sketch import Sketch

    doc = PartDocument()
    f = doc.add_feature("sketch", {"plane": "Front", "sketch": {}}, rebuild=False)
    assert len(f["id"].split(".")) == 3 and f["id"].startswith("local.")

    sk = Sketch()
    l1 = sk.add_line([0, 0], [10, 0])
    assert re.fullmatch(r"local\.[A-Za-z0-9]{16}\.\d+", l1)
    assert sk.entities[l1]["label"] == "Line1"
    l2 = sk.add_line([10, 0], [10, 10])
    assert sk.entities[l2]["label"] == "Line4"  # (one sequence for points, entities and relations: Line1 P2 P3 Line4)
    d = sk.add_dimension("length", [l1], 12.0)
    assert d["label"] == "D1"
    assert re.fullmatch(r"local\.[A-Za-z0-9]{16}\.\d+", d["id"])
    p = sk.entities[l1]["p1"]
    assert sk.label(p) == "P2"


def test_labels_count_on_from_existing_items(home):
    from openswx.core.sketch import Sketch

    old = Sketch({"points": {"P1": [0, 0], "P2": [5, 0]},
                  "entities": {"Line3": {"type": "line", "p1": "P1", "p2": "P2", "construction": False}},
                  "dimensions": [{"id": "D2", "type": "length", "refs": ["Line3"], "value": 5.0, "driven": False}],
                  "counter": 3})
    assert old.label("Line3") == "Line3" and old.label("D2") == "D2"  # an item without a label: its id
    new = old.add_line([5, 0], [5, 5])
    assert old.entities[new]["label"] == "Line4"
    assert old.add_dimension("length", [new], 5.0)["label"] == "D3"
    assert old.resolve("Line4") == new and old.resolve(new) == new and old.resolve("Line3") == "Line3"


def test_a_corrupt_counter_gives_a_fresh_client_id(home):
    first = ids.installation("h")
    taken = int(first.next("u1").rsplit(".", 1)[1])
    ids._forget()
    (home / "collab" / f"h.{first.client_id}.counter").write_text("garbage")
    again = ids.installation("h")
    assert again.client_id != first.client_id  # (never counted again from 1 under the old id)
    assert taken >= 1 and again.next("u1").startswith(f"u1.{again.client_id}.")
    ids._forget()
    assert ids.installation("h").client_id == again.client_id  # the new id is the one kept


def test_a_missing_counter_for_an_existing_id_gives_a_fresh_client_id(home):
    first = ids.installation("h")
    first.next("u1")
    ids._forget()
    (home / "collab" / f"h.{first.client_id}.counter").unlink()
    assert ids.installation("h").client_id != first.client_id


def test_other_read_errors_are_raised_not_taken_for_new(home, monkeypatch):
    first = ids.installation("h").client_id
    ids._forget()
    real = type(home).read_text

    def busy(self, *a, **k):
        if self.name == "h.json":
            raise PermissionError("in use")
        return real(self, *a, **k)
    with monkeypatch.context() as m:
        m.setattr(type(home), "read_text", busy)
        with pytest.raises(PermissionError):
            ids.installation("h")
    ids._forget()
    assert ids.installation("h").client_id == first


def test_a_leftover_tmp_counter_is_read_when_it_is_higher(home):
    inst = ids.installation("h")
    inst.next("u1")
    ids._forget()
    counter = home / "collab" / f"h.{inst.client_id}.counter"
    high = int(counter.read_text())
    (counter.parent / (counter.name + ".tmp")).write_text(str(high + 5000))  # (a rename that never happened)
    again = ids.installation("h")
    assert again.client_id == inst.client_id
    assert int(again.next("u1").rsplit(".", 1)[1]) >= high + 5000
    assert ids.counter_value(counter) >= high + 5000
    (counter.parent / (counter.name + ".tmp")).write_text("12")  # (lower, or cut short: the counter wins)
    assert ids.counter_value(counter) >= high + 5000


def test_label_sequences_match_the_old_numbering(home):
    from openswx.core.sketch import Sketch

    sk = Sketch()
    line = sk.add_line([0, 0], [10, 0])  # Line1, P2, P3
    rel = sk.add_relation("horizontal", [line])
    assert sk.label(rel) == "R4"  # (relations share the sequence)
    assert sk.add_dimension("length", [line], 10.0)["label"] == "D1"  # (dimensions count on their own)
    c = sk.add_circle([20, 0], 3)
    assert sk.entities[c]["label"] == "Circle5" and sk.label(sk.entities[c]["c"]) == "P6"
    assert sk.add_dimension("radius", [c], 3.0)["label"] == "D2"

    legacy = Sketch({"points": {"P1": [0, 0]}, "counter": 9})  # (the old counter: read, never bumped)
    new = legacy.add_point([1, 1])
    assert legacy.entities[new]["label"] == "Point10" and legacy.to_dict()["counter"] == 9


def test_the_viewport_gets_sketch_labels(home):
    from openswx import session as S

    S.new_part()
    sk = S.create_sketch("Front")["sketch"]
    S.sketch_line(sk, [0, 0], [10, 0])
    S.sketch_point(sk, [5, 5])
    (ov,) = [o for o in S.APP.doc.sketch_overlays() if o["name"] == sk]
    assert {e["label"] for e in ov["entities"]} == {"Line1", "Point4"}
    assert all(len(e["id"].split(".")) == 3 for e in ov["entities"])


def test_labelling_stays_linear_for_a_large_import(home):
    """A DXF import adds every entity through add_line & co.: 3,000 lines must not cost a scan each."""
    import time
    from openswx.core.sketch import Sketch

    sk = Sketch()
    t0 = time.perf_counter()
    made = [sk.add_line([i, 0], [i, 1]) for i in range(3000)]
    took = time.perf_counter() - t0
    assert took < 2.0, f"3,000 lines took {took:.2f} s"
    assert sk.entities[made[0]]["label"] == "Line1"  # (Line1 P2 P3, Line4 P5 P6, ...)
    assert sk.entities[made[999]]["label"] == "Line2998"
    assert sk.entities[made[-1]]["label"] == "Line8998" and sk.label(sk.entities[made[-1]]["p2"]) == "P9000"


def test_a_home_that_cannot_be_written_still_makes_local_ids(tmp_path, monkeypatch):
    from openswx import session as S
    (tmp_path / "afile").write_text("not a folder")
    monkeypatch.setenv("OPENSWX_HOME", str(tmp_path / "afile" / "home"))  # (no folder can be made there)
    ids._forget()
    ids.set_user(None, None)
    try:
        inst = ids.installation(ids.LOCAL)
        assert inst.ephemeral and re.fullmatch(r"[A-Za-z0-9]{16}", inst.client_id)
        S.new_part()
        S.create_sketch("Front")
        S.sketch_circle("Sketch1", [0, 0], 5)
        f = S.APP.doc.features[-1]
        assert re.fullmatch(rf"local\.{inst.client_id}\.\d+", f["id"])
        inst.keep()  # (nothing to keep it in: a no-op)
        with pytest.raises(OSError):  # (a server's ids must never repeat: no fallback)
            ids.installation("collab.example.com")
    finally:
        ids._forget()


def test_a_fresh_id_leaves_no_counter_file_unless_kept(home):
    held = ids._lock(home / "collab" / "h.lock") if (home / "collab").mkdir(parents=True) is None else None
    try:
        inst = ids.installation("h")
        assert inst.fresh
        for _ in range(1500):  # (past a block: still in memory)
            last = int(inst.next("u1").rsplit(".", 1)[1])
        assert not list((home / "collab").glob(f"h.{inst.client_id}.*"))
        inst.keep()
        assert int((home / "collab" / f"h.{inst.client_id}.counter").read_text()) > last
        assert (home / "collab" / f"h.{inst.client_id}.json").is_file()
        n = int(inst.next("u1").rsplit(".", 1)[1])
        assert n == last + 1
        ids._forget()
        again = ids.kept("h", inst.client_id)
        assert int(again.next("u1").rsplit(".", 1)[1]) > n  # (never repeats what the run handed out)
    finally:
        held.close()
