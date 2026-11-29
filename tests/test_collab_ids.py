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
    assert sk.entities[l2]["label"] == "Line2"
    d = sk.add_dimension("length", [l1], 12.0)
    assert d["label"] == "D1"
    assert re.fullmatch(r"local\.[A-Za-z0-9]{16}\.\d+", d["id"])
    p = sk.entities[l1]["p1"]
    assert sk.label(p) == "P1"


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
