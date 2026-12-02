"""Native file versions (openswx/exchange/migrate.py): old files keep opening, newer ones are refused, unknown keys survive."""
import json
import math
from pathlib import Path

import pytest

from openswx.exchange import migrate
from openswx import session as S

NATIVE = Path(__file__).parent / "data" / "native"
# every file ever released must keep opening to the same model: name -> volume (mm3)
GOLDEN = {"v1_bracket.oswprt": 40 * 20 * 6 - math.pi * 9 * 6, "v1_pair.oswasm": 2 * (40 * 20 * 6 - math.pi * 9 * 6)}


def test_every_golden_file_is_listed():
    assert {p.name for p in NATIVE.iterdir()} == set(GOLDEN)


@pytest.mark.parametrize("name", sorted(GOLDEN))
def test_golden_files_open_to_the_same_model(name):
    S.open_part(str(NATIVE / name))
    assert abs(S.get_model()["volume_mm3"] - GOLDEN[name]) < 1e-4


def test_newer_files_open_view_only_and_foreign_files_are_refused(tmp_path):
    d = json.loads((NATIVE / "v1_bracket.oswprt").read_text())
    newer = tmp_path / "newer.oswprt"
    newer.write_text(json.dumps({**d, "version": 999}))
    S.open_part(str(newer))  # (view only: tests/test_viewonly.py)
    assert S.get_model()["view_only"]["reason"] == "newer_format"
    with pytest.raises(S.CommandError, match="newer openswx"):
        S.save_part()
    assert json.loads(newer.read_text())["version"] == 999  # never rewritten
    wrong = tmp_path / "wrong.oswprt"
    wrong.write_text(json.dumps({**d, "format": "something-else"}))
    with pytest.raises(S.CommandError, match="not an openswx part"):
        S.open_part(str(wrong))


def test_unknown_keys_survive_a_round_trip(tmp_path):
    d = json.loads((NATIVE / "v1_bracket.oswprt").read_text())
    f = tmp_path / "extra.oswprt"
    f.write_text(json.dumps({**d, "from_the_future": {"keep": [1, 2, 3]}}))
    S.open_part(str(f))
    S.set_global_variable("h", 6)
    S.save_part(str(tmp_path / "extra2.oswprt"))
    out = json.loads((tmp_path / "extra2.oswprt").read_text())
    assert out["from_the_future"] == {"keep": [1, 2, 3]} and out["variables"]["h"]


def test_steps_run_in_order(monkeypatch):
    monkeypatch.setitem(migrate.CURRENT, "openswx-part", 3)
    monkeypatch.setitem(migrate.STEPS, ("openswx-part", 1), lambda d: {**d, "trail": ["1>2"]})
    monkeypatch.setitem(migrate.STEPS, ("openswx-part", 2), lambda d: {**d, "trail": d["trail"] + ["2>3"]})
    out = migrate.migrate({"format": "openswx-part", "version": 1}, "openswx-part")
    assert out["version"] == 3 and out["trail"] == ["1>2", "2>3"]
    monkeypatch.delitem(migrate.STEPS, ("openswx-part", 2))
    with pytest.raises(migrate.FormatError, match="no way to read"):
        migrate.migrate({"format": "openswx-part", "version": 1}, "openswx-part")


# what the version 1 code built from v1_bracket.oswprt (openswx at 9622514): volume (mm3) and face count
V1_BRACKET_BUILT = (40 * 20 * 6 - math.pi * 9 * 6, 7)


def test_a_version_1_part_migrates_and_rebuilds_the_same(tmp_path):
    raw = json.loads((NATIVE / "v1_bracket.oswprt").read_text())
    assert raw["version"] == 1
    S.open_part(str(NATIVE / "v1_bracket.oswprt"))
    built = (S.get_model()["volume_mm3"], len(S.get_topology()["faces"]))
    assert built[0] == pytest.approx(V1_BRACKET_BUILT[0], abs=1e-4) and built[1] == V1_BRACKET_BUILT[1]
    d = S.APP.doc.to_dict()
    assert d["version"] == 2
    sk = d["features"][0]["params"]["sketch"]
    assert sk["points"]["P2"] == {"xy": [40.0, 0.0], "label": "P2"}  # (old ids are their own labels)
    assert sk["entities"]["Line5"]["label"] == "Line5" and sk["relations"][0]["label"] == "R9"
    assert "status" not in sk and "labels" not in sk and sk["~solved"]["status"]["state"] == "under_defined"
    assert d["features"][2]["params"]["sketch"]["entities"]["Circle1"]["r"] == 3.0
    out = tmp_path / "v2.oswprt"
    S.save_part(str(out))
    S.open_part(str(out))
    again = (S.get_model()["volume_mm3"], len(S.get_topology()["faces"]))
    assert again[0] == pytest.approx(built[0], abs=1e-9) and again[1] == built[1]


def test_the_step_to_version_2_splits_sketches():
    sketch = {"points": {"P1": [0.0, 0.0], "a.b.1": [12.0, 0.0], "C3": [5.0, 5.0]},
              "labels": {"a.b.1": "P2"},
              "entities": {"Line1": {"type": "line", "p1": "P1", "p2": "a.b.1", "construction": False},
                           "a.b.2": {"label": "Circle4", "type": "circle", "c": "C3", "r": 2.5, "construction": False}},
              "relations": [{"id": "R5", "type": "horizontal", "refs": ["Line1"]}],
              "dimensions": [{"id": "D1", "type": "length", "refs": ["Line1"], "driven": False, "value": 12.0},
                             {"id": "D2", "type": "radius", "refs": ["a.b.2"], "driven": True, "value": 2.5}],
              "counter": 5, "status": {"state": "under_defined", "dof": 3}}
    d = {"format": "openswx-part", "version": 1, "features": [
        {"id": "f1", "name": "Sketch1", "type": "sketch", "params": {"plane": "Front", "sketch": sketch}},
        {"id": "f2", "name": "Sketch2", "type": "sketch", "params": {"plane": "Front"}},
        {"id": "f3", "name": "Boss-Extrude1", "type": "extrude", "params": {"sketch": "Sketch1", "depth": 5}}]}
    out = migrate.migrate(d, "openswx-part")
    assert out["version"] == 2 == migrate.CURRENT["openswx-part"]
    s = out["features"][0]["params"]["sketch"]
    assert s["points"] == {"P1": {"xy": [0.0, 0.0], "label": "P1"}, "a.b.1": {"xy": [12.0, 0.0], "label": "P2"},
                           "C3": {"xy": [5.0, 5.0], "label": "C3"}}
    assert s["entities"]["Line1"]["label"] == "Line1" and s["entities"]["a.b.2"]["label"] == "Circle4"
    assert s["relations"][0]["label"] == "R5" and [x["label"] for x in s["dimensions"]] == ["D1", "D2"]
    assert "labels" not in s and "status" not in s and s["counter"] == 5
    assert s["~solved"] == {"points": {"P1": [0.0, 0.0], "a.b.1": [12.0, 0.0], "C3": [5.0, 5.0]},
                            "r": {"a.b.2": 2.5}, "values": {"D1": 12.0, "D2": 2.5},
                            "status": {"state": "under_defined", "dof": 3}}
    assert out["features"][1]["params"] == {"plane": "Front"} and out["features"][2] == d["features"][2]
