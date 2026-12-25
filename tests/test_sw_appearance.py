"""The material and the colours saved in a SOLIDWORKS part, from records made here."""

import struct
from collections import Counter

import pytest
from build123d import Align, Box, Cylinder, Pos

from core_helpers import S, _sw_package
from openswx.commands import support
from openswx.exchange import limits, sw_appearance

HEAD = b"\xff\xff\x01\x00\x14\x00moVisualProperties_c"
RED, BLUE = "ff0000", "204080"


def _text(value: str) -> bytes:
    return b"\xff\xfe\xff" + bytes([len(value)]) + value.encode("utf-16le")


def _visual(rgb: str, grade: str = "") -> bytes:
    return bytes.fromhex(rgb) + bytes(9) + _text("") + _text(grade)


def _tessellated(points: list, link: bytes) -> bytes:
    """One strip through `points` (mm) and the face's link to its display properties."""
    n = len(points)
    return (struct.pack("<11I", n - 2, 1, 4, 8, 2, 1, n, 12, 100, 2, n)
            + struct.pack(f"<{3 * n}f", *(c / 1000 for p in points for c in p)) + struct.pack("<II", 1, 0xffffffff) + link)


def _square(side: float, z: float, link: bytes) -> bytes:
    h = side / 2
    return _tessellated([(-h, -h, z), (h, -h, z), (-h, h, z), (h, h, z)], link)


def _new(rgb: str) -> bytes:
    return b"\x34\x80" + _visual(rgb)


def _display(*faces: bytes, base: bytes = _visual(BLUE)) -> bytes:
    """The part's colour, then its faces: 4 bytes and the class word before every one after the first."""
    return HEAD + base + b"uoTempFaceTessData_c" + (bytes(4) + b"\x38\x80").join(faces)


def _lightweight(density: float) -> bytes:
    return bytes(84) + struct.pack("<d", density) + b"\xff\xff\x01\x00\x0a\x00gcXhatch_c"


ONE = {"swXmlContents/Features": b'<part><swConfiguration swID="0" swMostRecentConfiguration="YES"/></part>'}


def _open(tmp_path, monkeypatch, shape, streams: dict) -> dict:
    path = tmp_path / "Fixture.SLDPRT"
    path.write_bytes(_sw_package(streams))
    monkeypatch.setattr(support, "_read_foreign", lambda path, config: (shape, []))
    return S.call("open_part", {"path": str(path), "history": False})["model"]


def _coloured() -> list:
    """(colour, centre rounded to 0.01 mm) of each face with a colour of its own."""
    faces = S.APP.doc.body.faces()
    return [(x["color"], tuple(round(v, 2) for v in faces[x["index"]].center())) for x in S.APP.doc.appearance["faces"]]


XML = b"""<materials><classification name="Metals">
    <material name="Library|Other"><physicalproperties><DENS value="7000"/></physicalproperties></material>
    <material name="Library|Alloy"><swatchcolor RGB="c0c0c0"/>
    <physicalproperties><DENS value="2500"/><EX value="71000000000"/></physicalproperties></material>
    </classification></materials>"""


def test_the_material_and_a_colour_two_faces_share(tmp_path, monkeypatch):
    """The second face names the first one's colour by its number: the class word 0x38 and the first face are objects 0x38
    and 0x39, so the colour is 0x3a."""
    display = _display(_square(10, 5, _new(RED)), _square(10, -5, b"\x3a\x00"), base=_visual(BLUE, "Library|Alloy|12"))
    model = _open(tmp_path, monkeypatch, Box(10, 10, 10), {
        "Contents/DisplayLists": display, "swXmlContents/MATERIALTREE": XML,
        "docProps/custom.xml": b"<properties><FinishColor>WHITE</FinishColor></properties>"})
    assert (model["material"]["name"], model["material"]["elastic_modulus"], model["material"]["color"]) == ("Alloy", 71000, "#c0c0c0")
    assert S.call("get_mass_properties", {})["mass"] == pytest.approx(2.5)  # g: 1 cm3 at 2500 kg/m3
    saved = S.call("save_part", {"path": str(tmp_path / "Fixture.oswprt")})["saved"]
    S.call("close_document", {})
    S.call("open_part", {"path": saved})
    mesh = S.call("get_mesh", {})
    assert Counter(f["color"] for f in mesh["faces"]) == {"#ff0000": 2, "#204080": 4}
    assert all(len(set(f["v"][2::3])) == 1 for f in mesh["faces"] if f["color"] == "#ff0000")  # (the two across Z)


def test_the_density_is_the_active_configurations(tmp_path, monkeypatch):
    streams = {"swXmlContents/Features": b'<part><swConfiguration swID="3" swMostRecentConfiguration="YES"/></part>',
               "Contents/DisplayLists": HEAD + b"\x01",  # (cut short)
               "Contents/Config-0-LWDATA": _lightweight(7000), "Contents/Config-3-LWDATA": _lightweight(2400)}
    model = _open(tmp_path, monkeypatch, Box(10, 10, 10), streams)
    assert model["appearance"]["part"] is None
    assert S.call("get_mass_properties", {})["mass"] == pytest.approx(2.4)


@pytest.mark.parametrize("stored", [1.0, 1000.0, 0.0, -5.0, float("nan"), float("inf")])
def test_a_density_that_stands_for_no_material_is_left(tmp_path, monkeypatch, stored):
    """1 and 1000 kg/m3 are stored by parts without a material: 1 cm3 stays at openswx's own 1 g."""
    model = _open(tmp_path, monkeypatch, Box(10, 10, 10), {**ONE, "Contents/Config-0-LWDATA": _lightweight(stored)})
    assert model["material"]["name"] is None and S.call("get_mass_properties", {})["mass"] == pytest.approx(1.0)


def test_a_material_that_is_named_counts_when_no_density_is_stored(tmp_path, monkeypatch):
    display = _display(_square(10, 5, bytes(2)), base=_visual(BLUE, "Library|Alloy|12"))
    _open(tmp_path, monkeypatch, Box(10, 10, 10), {**ONE, "Contents/DisplayLists": display, "swXmlContents/MATERIALTREE": XML,
                                                   "Contents/Config-0-LWDATA": _lightweight(1.0)})
    assert S.call("get_mass_properties", {})["mass"] == pytest.approx(2.5)


def test_another_configurations_colours_are_not_shown():
    from openswx.core.document import PartDocument
    streams = {"swXmlContents/Features": b'<part><swConfiguration swID="3" swMostRecentConfiguration="YES"/></part>',
               "Contents/DisplayLists": _display(_square(10, 5, _new(RED))),
               "Contents/Config-0-LWDATA": _lightweight(7000), "Contents/Config-3-LWDATA": _lightweight(2400)}
    for config, color, density in ((None, "#204080", 2400), (3, "#204080", 2400), (0, None, 7000)):
        doc = PartDocument("p")
        sw_appearance.apply_appearance(doc, streams, config)
        assert (doc.appearance["part"], doc.material["density"]) == (color, density)


def test_a_material_tree_over_the_limit_is_not_read(monkeypatch):
    assert set(sw_appearance._materials(b"\x86" + XML)) == {"other", "alloy"} and sw_appearance._materials(b"<a") == {}
    monkeypatch.setattr(limits, "MAX_XML", len(XML) - 1)
    assert sw_appearance._materials(XML) == {}


@pytest.mark.parametrize("thick", [1.0, 2.0, 2.7])
def test_a_thin_plate_is_coloured_on_the_right_side(tmp_path, monkeypatch, thick):
    """A 100 x 100 mm plate, red on top. When a cut left only two strips of the top, the bottom, `thick` mm away and as
    large, does not get the colour; nor does the floor of a pocket."""
    streams = {"Contents/DisplayLists": _display(_square(100, thick / 2, _new(RED)))}
    whole = Box(100, 100, thick)
    _open(tmp_path, monkeypatch, whole, streams)
    assert _coloured() == [("#ff0000", (0, 0, thick / 2))]
    for body in (whole - Pos(0, 0, thick / 2) * Box(100, 60, thick), whole - Pos(0, 0, thick / 2) * Box(100, 100, 0.8)):
        _open(tmp_path, monkeypatch, body, streams)
        assert _coloured() == []


def test_a_thin_tube_is_coloured_on_the_right_side(tmp_path, monkeypatch):
    """A tube 100 mm across with a wall of 1 mm, red outside. The saved points are chords of 5 degrees; the outside turned
    down by 2 mm leaves a body 1 mm inside of them that does not get the colour."""
    import math
    ring = [(50 * math.cos(math.radians(a)), 50 * math.sin(math.radians(a))) for a in range(0, 361, 5)]
    streams = {"Contents/DisplayLists": _display(_tessellated([(x, y, z) for x, y in ring for z in (0, 100)], _new(RED)))}

    def tube(outside: float):
        low = (Align.CENTER, Align.CENTER, Align.MIN)
        return Cylinder(outside, 100, align=low) - Cylinder(outside - 1, 100, align=low)
    _open(tmp_path, monkeypatch, tube(50), streams)
    [item] = S.APP.doc.appearance["faces"]
    assert item["color"] == "#ff0000" and S.APP.doc.body.faces()[item["index"]].area == pytest.approx(2 * math.pi * 50 * 100)
    _open(tmp_path, monkeypatch, tube(49), streams)
    assert _coloured() == []


def test_a_damaged_display_list_is_read_once():
    """Headers that overlap, each claiming the rest of the stream, do not have it read over and over."""
    n = 2000
    head = struct.pack("<11I", n, 1, 4, 8, 2, 1, n + 2, 12, 100, 2, n + 2)
    data = bytes(8) + head * n + bytes(12 * (n + 2))
    assert len(list(sw_appearance._tessellations(data))) <= len(data) // (12 * n)
    for cut in range(0, 400, 7):  # (cut short anywhere: nothing is read past the end)
        whole = _display(_square(10, 5, _new(RED)), _square(10, -5, b"\x3a\x00"))
        list(sw_appearance._face_styles(whole[:cut]))


def test_many_records_of_one_face_colour_it_once(tmp_path, monkeypatch):
    """A face that has its colour is not compared again; and all comparisons together have a limit."""
    looks = []
    real = sw_appearance._is_on
    monkeypatch.setattr(sw_appearance, "_is_on", lambda *a: looks.append(1) or real(*a))
    _open(tmp_path, monkeypatch, Box(10, 10, 10), {"Contents/DisplayLists": _display(*[_square(10, 5, _new(RED))] * 5000)})
    assert _coloured() == [("#ff0000", (0, 0, 5))] and len(looks) == 1
    looks.clear()
    off = _tessellated([(-5, -5, 5), (5, -5, 5), (-5, 5, 5), (5, 5, 5), (0, 0, 4.9)], _new(RED))  # (one point is not on the face)
    _open(tmp_path, monkeypatch, Box(10, 10, 10), {"Contents/DisplayLists": _display(*[off] * 5000)})
    assert _coloured() == [] and len(looks) == 4 * 6 + 1000
    monkeypatch.setattr(sw_appearance, "MAX_SAVED", 3)
    assert len(list(sw_appearance._face_styles(_display(*[_square(10, 5, _new(RED))] * 5)))) == 3


def test_an_edit_keeps_the_colour_on_its_face(tmp_path, monkeypatch):
    """The place in the list of faces is only a hint: when another face is there, the face itself is looked for."""
    _open(tmp_path, monkeypatch, Box(10, 10, 10), {"Contents/DisplayLists": _display(_square(10, 5, _new(RED)))})
    [item] = S.APP.doc.appearance["faces"]
    for hint in (item["index"], (item["index"] + 1) % 6, 99, -1, True, "x", None):
        item["index"] = hint
        colors = S.APP.doc.face_colors()
        assert [round(f.center().Z, 6) for f, c in zip(S.APP.doc.body.faces(), colors) if c == "#ff0000"] == [5]
