"""Build it: the parts, the printing advice, the order of assembly and the files (build_guide, build_files)."""
import csv

import pytest

from openswx import session as S


def box(name, x, y, z):
    S.new_part(name)
    sk = S.create_sketch("Front")["sketch"]  # (extrudes along +Z)
    S.sketch_rectangle(sk, [0, 0], [x, y])
    S.extrude(sk, z)
    return name


def face(comp, normal):
    return next(f["id"] for f in S.get_topology()["faces"] if f["id"].startswith(comp + "/") and
                sum(a * b for a, b in zip(f["normal"], normal)) > 0.99)


def stack():
    """Base (fixed) - Post on it - Cap on the post, inserted out of order, and two bought screws mated to the base."""
    for args in (("Base", 60, 40, 5), ("Cap", 30, 30, 4), ("Post", 10, 10, 50)):
        box(*args)
    S.new_assembly("Stand")
    S.insert_component("Base", [0, 0, 0])
    S.insert_component("Cap", [0, 0, 90])
    S.insert_component("Post", [0, 0, 20])
    S.insert_fastener("socket_cap_screw", "M5", 16, [50, 10, 20])
    S.insert_fastener("socket_cap_screw", "M5", 16, [50, 30, 20])
    names = [c["name"] for c in S.get_model()["components"]]
    screws = [n for n in names if n.split("-")[0] not in ("Base", "Cap", "Post")]
    up, down = (0, 0, 1), (0, 0, -1)  # (every face before the first mate: solving one may turn a free part)
    pairs = [(face("Cap-1", down), face("Post-1", up)), (face("Post-1", down), face("Base-1", up)),
             *((face(s, down), face("Base-1", up)) for s in screws)]
    for a, b in pairs:
        S.add_mate("coincident", a, b)
    return screws


def test_the_order_follows_the_mates_and_screws_go_last():
    screws = stack()
    g = S.build_guide()
    assert g["steps_from"] == "mates" and g["warnings"] == []
    assert [s["add"] for s in g["steps"]] == [["Base-1"], ["Post-1"], ["Cap-1"], screws]
    assert g["steps"][0]["text"] == "Start with Base-1."
    assert g["steps"][1]["text"] == "Add Post-1 to Base-1 (coincident)."
    assert g["steps"][3]["text"].startswith("Fit 2 × ")
    rows = {p["part"]: p for p in g["parts"]}
    assert rows["Base"]["how"] == "make" and rows["Base"]["size"] == pytest.approx([60, 40, 5])
    bought = next(p for p in g["parts"] if p["how"] == "buy")
    assert bought["quantity"] == 2 and "M5x16" in bought["description"] and "print" not in bought


def test_an_exploded_view_sets_the_order():
    screws = stack()
    S.explode_step(["Cap-1"], [0, 0, 1], 50)  # taken off first ...
    S.explode_step([*screws, "Post-1"], [0, 0, 1], 30)
    g = S.build_guide()
    assert g["steps_from"] == "exploded view"
    assert [sorted(s["add"]) for s in g["steps"]] == [["Base-1"], sorted([*screws, "Post-1"]), ["Cap-1"]]  # ... goes on last


def test_a_part_without_mates_is_pointed_out():
    box("A", 10, 10, 10)
    box("B", 5, 5, 5)
    S.new_assembly("Loose")
    S.insert_component("A", [0, 0, 0])
    S.insert_component("B", [30, 0, 0])
    g = S.build_guide()
    assert [s["add"] for s in g["steps"]] == [["A-1"], ["B-1"]] and "A-1, B-1" in g["warnings"][0]


def test_print_advice_and_a_part_too_big_for_the_printer():
    box("Slab", 60, 40, 5)
    p, = S.build_guide()["parts"]
    assert p["print"]["up"] in ("+Z", "-Z") and p["print"]["height"] == pytest.approx(5)
    assert p["print"]["fits_bed"] and not p["print"]["needs_supports"] and S.build_guide()["steps"] == []
    small = S.build_guide(bed=[30, 30, 30])
    assert small["parts"][0]["print"]["fits_bed"] is False and "does not fit" in small["warnings"][0]
    with pytest.raises(S.CommandError, match="three lengths"):
        S.build_guide(bed=[30, 0, 30])


@pytest.mark.parametrize("up", ["+X", "-X", "+Y", "-Y", "+Z", "-Z"])
def test_a_part_is_turned_with_the_chosen_way_up(up):
    from openswx.manufacturing.printing import UPS, on_bed
    box("Wedge", 10, 20, 40)
    body = S.APP.doc.body
    d = dict(UPS)[up]
    top = max(body.faces(), key=lambda f: sum(a * b for a, b in zip(f.center(), d)))
    turned = on_bed(body, up)
    b = turned.bounding_box()
    assert b.min.Z == pytest.approx(0, abs=1e-6) and b.max.Z == pytest.approx([10, 20, 40][[abs(v) for v in d].index(1)])
    assert (b.min.X + b.max.X, b.min.Y + b.max.Y) == pytest.approx((0, 0), abs=1e-6)
    now = max(turned.faces(), key=lambda f: f.center().Z)
    assert now.area == pytest.approx(top.area) and turned.volume == pytest.approx(body.volume)


def test_the_way_up_is_not_upside_down():
    """A cone-like step: wide at the bottom (+Z). Turned -Z up it must stand on its small end."""
    from openswx.manufacturing.printing import on_bed
    box("Step", 40, 40, 5)
    top = next(f for f in S.get_topology()["faces"] if f["normal"][2] > 0.99)
    sk = S.create_sketch(top["name"])["sketch"]
    S.sketch_rectangle(sk, [10, 10], [20, 20])
    S.extrude(sk, 15)
    for up, area in (("+Z", 1600), ("-Z", 100)):
        foot = [f for f in on_bed(S.APP.doc.body, up).faces() if abs(f.center().Z) < 1e-6]
        assert sum(f.area for f in foot) == pytest.approx(area)


def test_files(tmp_path):
    stack()
    r = S.build_files(str(tmp_path / "out"))
    assert r["failed"] == [] and set(r["files"]) == {f"{n}.{e}" for n in ("Base", "Cap", "Post") for e in ("3mf", "step")} | {"parts.csv", "BUILD.md"}
    rows = list(csv.DictReader(open(tmp_path / "out" / "parts.csv", encoding="utf-8-sig")))
    assert {x["Part"]: x["Quantity"] for x in rows}["Base"] == "1" and len(rows) == 4
    text = (tmp_path / "out" / "BUILD.md").read_text(encoding="utf-8")
    assert "2. Add Post-1 to Base-1" in text and "Post.3mf" in text
    # the files hold the parts: the post lies on its side, 10 mm tall, the volume unchanged
    S.open_part(str(tmp_path / "out" / "Post.3mf"))
    mp = S.get_mass_properties()
    assert mp["volume"] == pytest.approx(5000, rel=1e-6)
    zs = [f["point"][2] for f in S.get_topology()["faces"]]
    assert min(zs) == pytest.approx(0, abs=1e-6) and max(zs) == pytest.approx(10, abs=1e-6)


def test_agents_write_only_in_their_workspace(tmp_path, monkeypatch):
    box("P", 5, 5, 5)
    monkeypatch.setenv("OPENSWX_WORKSPACE", str(tmp_path / "ws"))
    with pytest.raises(S.CommandError, match="outside the agent workspace"):
        S.build_files(str(tmp_path / "elsewhere"))
    assert not (tmp_path / "elsewhere").exists()
