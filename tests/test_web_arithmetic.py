"""What is typed into a dimension's box (js/lib/arithmetic.js), against values worked out by hand and by Python."""

import json
import random
import shutil
import subprocess
from pathlib import Path

import pytest

MODULE = Path(__file__).resolve().parent.parent / "openswx" / "web" / "js" / "lib" / "arithmetic.js"

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")

ASK = """import { typedValue } from "./arithmetic.mjs"; let s = ""; for await (const c of process.stdin) s += c;
process.stdout.write(JSON.stringify(JSON.parse(s).map((a) => typedValue(...a))));"""


@pytest.fixture
def typed(tmp_path):
    """The values of what is typed, each (text, is an angle, mm in one of the document's units) or a text alone."""
    shutil.copyfile(MODULE, tmp_path / "arithmetic.mjs")
    (tmp_path / "ask.mjs").write_text(ASK, encoding="utf-8")

    def ask(*texts):
        r = subprocess.run(["node", "ask.mjs"], cwd=tmp_path, input=json.dumps([[t] if isinstance(t, str) else t for t in texts]),
                           capture_output=True, text=True, encoding="utf-8", timeout=60)
        assert r.returncode == 0, r.stderr
        return json.loads(r.stdout)
    return ask


def test_arithmetic(typed):
    want = {"80": 80, " 12.5 ": 12.5, ".5": 0.5, "5.": 5, "05": 5, "0": 0, "-3": -3, "+3": 3, "- -3": 3, "2 - -3": 5, "2*-3": -6,
            "1+2*3": 7, "(1+2)*3": 9, "10-4-3": 3, "80/4/2": 10, "7/2": 3.5, "2**3": 8, "2**3**2": 512, "2*3**2": 18,
            "2**-1": 0.5, "(-2)**2": 4, "-(2**2)": -4, "((((4))))": 4, "\t1 +\t1": 2, "25.4*2": 50.8, "(10+2)/(5-1)": 3}
    assert dict(zip(want, typed(*want), strict=True)) == {k: pytest.approx(v, rel=1e-15) for k, v in want.items()}


def test_what_is_no_value_is_refused(typed):
    wrong = ["", " ", "abc", "80+", "*2", "2 3", "1..2", "1.2.3", ".", "()", "(1", "1)", "(1)(2)", "2(3)", "1,5", "1e", "e3", "1e+", "1 e3", "1e999", "1e3.5", "0x10", "2^3", "5%2",
             "1/0", "0/0", "1/(2/0)", "9**9**9", "(-8)**(1/3)", "-2**2", "2* *3", "2***3", "5--3", "++5", "5//2", "5/**/", "1);(2", "1)+(2", "x=1", "alert(1)",
             "this", "[1]", "`1`", "1;2", "mm", "in", "°", "5 miles", "1in+1mm", "constructor", "1" * 400, "1" * 400 + "*1",
             "(" * 5000 + "1" + ")" * 5000, "-+" * 200 + "1", "2**" * 200 + "1", "(" * 200000, "1" + " " * 100000 + "x"]
    assert {t[:30]: v for t, v in zip(wrong, typed(*wrong), strict=True) if v is not None} == {}
    assert typed("(" * 30 + "7" + ")" * 30, "+".join(["1"] * 200)) == [7, 200]  # (more than anyone types is still read)


def test_units(typed):
    """In the document's units (1: millimetres, 25.4: inches), whatever the unit typed; an angle is in degrees."""
    inch = 25.4
    cases = {("80", False, 1): 80, ("80mm", False, 1): 80, ("8 cm", False, 1): 80, ("0.08m", False, 1): 80, ("2in", False, 1): 50.8,
             ('2"', False, 1): 50.8, ("1ft", False, 1): 304.8, ("(1+1)/4 in", False, 1): 12.7, ("3", False, inch): 3, ("3in", False, inch): 3,
             ("50.8mm", False, inch): 2, ("1 ft", False, inch): 12, ("90/2", True, inch): 45, ("30°", True, inch): 30, ("30 deg", True, 1): 30}
    assert dict(zip(cases, typed(*map(list, cases)), strict=True)) == {k: pytest.approx(v, rel=1e-14) for k, v in cases.items()}


def test_exponents(typed):
    want = {"1e3": 1000, "1e-3": 0.001, "2.5E+2": 250, ".5e1": 5, "5.e1": 50, "1e2*2": 200, "-1e1": -10, "1e-3m": 1}
    assert dict(zip(want, typed(*want), strict=True)) == {k: pytest.approx(v, rel=1e-15) for k, v in want.items()}


def test_a_unit_of_the_wrong_kind_is_refused(typed):
    """A length in an angle box, an angle in a length box, and any unit where a plain number is asked for (None)."""
    wrong = [("30deg", False, 25.4), ("30°", False, 1), ("30mm", True, 1), ('2"', True, 1), ("1in", True, 25.4),
             ("0.3deg", None, 1), ("2mm", None, 25.4)]
    assert typed(*map(list, wrong)) == [None] * len(wrong)
    assert typed(["0.3+0.1", None, 25.4]) == [pytest.approx(0.4)]


def test_against_python(typed):
    """The same sums as Python makes, which has the same rules for these signs."""
    pick = random.Random(797)

    def make(depth):
        if depth == 0 or pick.random() < 0.2:
            return pick.choice(["3", "0.25", "12.", ".5", "7", "100"])
        a, b = make(depth - 1), make(depth - 1)
        return pick.choice([f"{a} + {b}", f"{a} - {b}", f"({a})*({b})", f"({a})/({b})", f"({a} - {b})*2", f"-({a})", f"(({a})/100)**2", f"{a}*{b}"])
    texts, want = [], []
    while len(texts) < 1500:
        t = make(4)
        try:
            want.append(eval(t, {"__builtins__": {}}))  # noqa: S307 - our own digits and signs, made above
        except ZeroDivisionError:
            want.append(None)
        texts.append(t)
    for t, got, w in zip(texts, typed(*texts), want, strict=True):
        assert got == (None if w is None else pytest.approx(w, rel=1e-12, abs=1e-12)), t
