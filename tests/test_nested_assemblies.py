"""Assemblies inside assemblies: a limit with a message that says so."""
import json

import pytest

from openswx import session as S
from openswx.core.assembly import MAX_NESTED


def _nested(part: dict, n: int) -> str:
    """The text of an assembly file with n assemblies in each other, the innermost holding `part`."""
    text = json.dumps(part)
    for i in range(n):
        text = ('{"format": "openswx-assembly", "version": 1, "name": "a%d", "mates": [], "components": [{"name": "C-1", "x": '
                '[0, 0, 0, 0, 0, 0], "fixed": true, "part": %s}]}' % (i, text))
    return text


@pytest.fixture
def part():
    S.new_part("P")
    S.create_sketch("Top")
    S.sketch_rectangle("Sketch1", [0, 0], [2, 2])
    S.extrude("Sketch1", 2)
    return S.APP.doc.to_dict()


def test_as_deep_as_allowed_opens(tmp_path, part):
    f = tmp_path / "deep.oswasm"
    f.write_text(_nested(part, MAX_NESTED), encoding="utf-8")
    S.call("open_part", {"path": str(f)}, "ui")
    assert S.call("get_mass_properties", {}, "ui")["volume"] == pytest.approx(8)


@pytest.mark.parametrize("n", [MAX_NESTED + 2, 3000, 100000])
@pytest.mark.parametrize("command", ["open_part", "insert_component"])
def test_deeper_is_refused_with_the_reason(tmp_path, part, n, command):
    f = tmp_path / "deep.oswasm"
    head = '{"format": "openswx-assembly", "name": "a", "components": [{"name": "C-1", "part": '
    f.write_text(head * n + json.dumps(part) + "}]}" * n, encoding="utf-8")
    S.new_assembly("A")
    with pytest.raises(S.CommandError, match=f"more than {MAX_NESTED} deep"):
        S.call(command, {"path" if command == "open_part" else "source": str(f)}, "ui")
    assert "deep" not in S.APP.documents
