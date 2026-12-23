"""Synthetic part material and display records."""
import struct
from collections import Counter

import pytest
from build123d import Box

from core_helpers import _sw_package
from openswx import session as S
from openswx.commands import support


def _text(value):
    return b"\xff\xfe\xff" + bytes([len(value)]) + value.encode("utf-16le")


def _visual(rgb, grade=""):
    return bytes.fromhex(rgb) + bytes(9) + _text("") + _text(grade)


def _face(z, style, x=0):
    # Two triangles across one 10 mm square, in metres.
    coords = [coord / 1000 for dx, y in ((-5, -5), (5, -5), (-5, 5), (5, 5)) for coord in (x + dx, y, z)]
    return (struct.pack("<11I", 2, 1, 4, 8, 2, 1, 4, 12, 100, 2, 4) + struct.pack("<12f", *coords)
            + struct.pack("<II", 1, 0xffffffff) + style)


def _open(tmp_path, monkeypatch, shape, streams):
    path = tmp_path / "Fixture.SLDPRT"
    path.write_bytes(_sw_package(streams))
    monkeypatch.setattr(support, "_read_foreign", lambda path, config: (shape, []))
    return S.call("open_part", {"path": str(path), "history": False})["model"]


def test_import_physical_material_and_shared_face_color(tmp_path, monkeypatch):
    display = (b"\xff\xff\x01\x00\x14\x00moVisualProperties_c" + _visual("204080", "Library|Alloy|12")
               + b"uoTempFaceTessData_c" + _face(5, b"\x34\x80" + _visual("ff0000"))
               + bytes(4) + b"\x38\x80" + _face(-5, b"\x3a\x00"))
    xml = b"""<materials><classification name="Metals">
        <material name="Library|Other"><physicalproperties><DENS value="7000"/></physicalproperties></material>
        <material name="Library|Alloy"><swatchcolor RGB="c0c0c0"/>
        <physicalproperties><DENS value="2500"/><EX value="71000000000"/></physicalproperties></material>
        </classification></materials>"""
    model = _open(tmp_path, monkeypatch, Box(10, 10, 10), {
        "Contents/DisplayLists": display, "swXmlContents/MATERIALTREE": xml,
        "docProps/custom.xml": b"<properties><FinishColor>WHITE</FinishColor></properties>"})
    assert model["material"]["name"] == "Alloy"
    assert model["material"]["elastic_modulus"] == 71000
    assert model["material"]["color"] == "#c0c0c0"
    assert S.call("get_mass_properties")["mass"] == pytest.approx(2.5)
    saved = S.call("save_part", {"path": str(tmp_path / "Fixture.oswprt")})["saved"]
    S.call("close_document")
    S.call("open_part", {"path": saved})
    mesh = S.call("get_mesh")
    assert Counter(f["color"] for f in mesh["faces"]) == {"#ff0000": 2, "#204080": 4}
    assert all(len(set(f["v"][2::3])) == 1 for f in mesh["faces"] if f["color"] == "#ff0000")


def test_density_uses_active_configuration_even_with_a_truncated_display(tmp_path, monkeypatch):
    def lightweight(density):
        return bytes(84) + struct.pack("<d", density) + b"\xff\xff\x01\x00\x0a\x00gcXhatch_c"

    streams = {"swXmlContents/Features": b'<part><swConfiguration swID="3" swMostRecentConfiguration="YES"/></part>',
               "Contents/DisplayLists": b"\xff\xff\x01\x00\x14\x00moVisualProperties_c\x01",
               "Contents/Config-0-LWDATA": lightweight(7000), "Contents/Config-3-LWDATA": lightweight(2400)}
    model = _open(tmp_path, monkeypatch, Box(10, 10, 10), streams)
    assert model["appearance"]["part"] is None
    assert S.call("get_mass_properties", {})["mass"] == pytest.approx(2.4)
