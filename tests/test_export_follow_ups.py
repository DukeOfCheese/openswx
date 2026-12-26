"""The hand-off pack holds only what its run wrote, scripts hear export warnings, part names in any script export."""
import collections
import json
import math
import struct
import warnings
import zipfile
from xml.etree import ElementTree

import pytest

from openswx import session as S

NAME = "\u6e1b\u901f\u6a5f"  # a part name outside Latin-1 (CJK)


def cube(name, side=10.0):
    S.new_part(name)
    sk = S.create_sketch("Front")["sketch"]
    S.sketch_rectangle(sk, [0, 0], [side, side])
    S.extrude(sk, side)


def sheet(tmp_path, name):
    """A part with a surface and no solid."""
    from build123d import Face, export_brep
    from openswx.commands.support import _import_file
    S.new_part(name)
    export_brep(Face.make_rect(10, 20), str(tmp_path / "face.brep"))
    _import_file(S.APP.doc, str(tmp_path / "face.brep"), surfaces=True)


def stl_volume(path):
    """Triangle count and signed volume of a binary STL: positive when every triangle faces outwards."""
    data = path.read_bytes()
    n = struct.unpack_from("<I", data, 80)[0]
    assert len(data) == 84 + 50 * n
    total = 0.0
    for i in range(n):
        v = struct.unpack_from("<9f", data, 84 + 50 * i + 12)
        a, b, c = v[0:3], v[3:6], v[6:9]
        total += (a[0] * (b[1] * c[2] - b[2] * c[1]) + a[1] * (b[2] * c[0] - b[0] * c[2])
                  + a[2] * (b[0] * c[1] - b[1] * c[0])) / 6
    return n, total


# ------------------------------------------------------------------------------------------------ hand-off pack

def test_the_zip_holds_only_what_this_run_wrote(tmp_path):
    sheet(tmp_path, "Sheet")
    out = tmp_path / "pack"
    out.mkdir()
    (out / "Sheet.x_t").write_text("from an earlier run", encoding="utf-8")  # x_t takes solids: this run fails
    (out / "notes.txt").write_text("someone else's", encoding="utf-8")
    r = S.export_handoff_pack(str(out), formats=["x_t", "step"])
    assert any(s["what"] == "model (x_t)" for s in r["not_included"])
    written = {f["file"] for f in r["files"]}
    with zipfile.ZipFile(r["zip"]) as z:
        assert sorted(z.namelist()) == sorted(written | {"manifest.json"})
    assert "Sheet.x_t" not in written and (out / "Sheet.x_t").read_text(encoding="utf-8") == "from an earlier run"


def test_the_pack_passes_the_export_warnings_on(tmp_path, monkeypatch):
    sheet(tmp_path, "Sheet")
    r = S.export_handoff_pack(str(tmp_path / "pack"), formats=["step"])
    manifest = json.loads((tmp_path / "pack" / "manifest.json").read_text(encoding="utf-8"))
    for said in (r, manifest):
        step = next(f for f in said["files"] if f["file"] == "Sheet.step")
        assert "surfaces and no solid" in step["warning"]
    from openswx.exchange import file_check
    real = file_check.write_step
    monkeypatch.setattr(file_check, "write_step", lambda body, path: real(body, path) and None or "its volume differs")
    cube("Block")
    r = S.export_handoff_pack(str(tmp_path / "pack2"), formats=["step", "stl"])
    by_name = {f["file"]: f for f in r["files"]}
    assert by_name["Block.step"]["warning"] == "its volume differs" and "warning" not in by_name["Block.stl"]


# ------------------------------------------------------------------------------------------------ the library

def test_a_script_hears_the_export_warning(tmp_path):
    from openswx.api import Part
    sheet(tmp_path, "Sheet")
    part = Part.__new__(Part)
    part.name = "Sheet"
    with pytest.warns(UserWarning, match="surfaces and no solid"):
        assert part.export(tmp_path / "sheet.step") == str(tmp_path / "sheet.step")
    cube("Block")
    part.name = "Block"
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        part.export(tmp_path / "block.step")


# ------------------------------------------------------------------------------------------------ part names

def test_x_t_of_a_part_named_in_cjk(tmp_path):
    cube(NAME)
    path = tmp_path / NAME / f"{NAME}.x_t"
    path.parent.mkdir()
    S.export_file(str(path))
    text = path.read_bytes().decode("ascii")  # (the name inside is a plain ASCII stand-in)
    assert "FILE=___.x_t;" in text and "KEY=___;" in text
    cube("Other", 1.0)
    S.new_part("Back")
    S.import_file(str(path))
    assert S.get_mass_properties()["volume"] == pytest.approx(1000.0, rel=1e-6)


@pytest.mark.parametrize("folder", ["plain", NAME])
def test_stl_of_a_part_named_in_cjk(tmp_path, folder):
    cube(NAME)
    path = tmp_path / folder / f"{NAME}.stl"
    path.parent.mkdir()
    S.export_file(str(path))
    n, v = stl_volume(path)
    assert n == 12 and v == pytest.approx(1000.0, rel=1e-6)
    assert [p.name for p in path.parent.iterdir()] == [path.name]


def test_stl_triangles_face_outwards_on_curved_and_placed_faces(tmp_path):
    cube("Pin")
    S.new_part("Tube")
    sk = S.create_sketch("Front")["sketch"]
    S.sketch_circle(sk, [0, 0], 10.0)
    S.sketch_circle(sk, [0, 0], 4.0)  # (the bore: its wall is a reversed face)
    S.extrude(sk, 5.0)
    S.new_assembly("Both")
    S.insert_component("Tube", [0, 0, 0])
    S.insert_component("Tube", [40, 0, 0])
    S.export_file(str(tmp_path / "both.stl"))
    _, v = stl_volume(tmp_path / "both.stl")
    assert v == pytest.approx(2 * math.pi * (10 ** 2 - 4 ** 2) * 5, rel=5e-3)  # (flat triangles on a curve)


# ------------------------------------------------------------------------------------------------ split bodies

def stl_triangles(path):
    """(corners, normal) of every triangle of a binary STL, coordinates rounded to 0.0001 mm."""
    data = path.read_bytes()
    out = []
    for i in range(struct.unpack_from("<I", data, 80)[0]):
        v = struct.unpack_from("<12f", data, 84 + 50 * i)
        out.append(([tuple(round(x, 4) for x in v[k:k + 3]) for k in (3, 6, 9)], v[:3]))
    return out


def open_edges(triangles):
    """How many edges are not matched by the same edge run the other way."""
    runs = collections.Counter((c[k], c[(k + 1) % 3]) for c, _ in triangles for k in range(3))
    return sum(max(0, n - runs[(b, a)]) for (a, b), n in runs.items())


def body_on(triangles, axis, at, side):
    """The triangles of the body on one side (-1 or 1) of the cut at coordinate `at` of `axis`: those there, and
    of the cut face the copy that faces away from that body."""
    def of(t):
        d = sum(c[axis] for c in t[0]) / 3 - at
        return d * side > 0 if abs(d) > 1e-3 else t[1][axis] * side < 0
    return [t for t in triangles if of(t)]


def split_box(name="Split"):
    cube(name)
    S.reference_plane("Front", offset=4)
    S.split_body(tool="Plane1")


def check_split_box(path):
    triangles = stl_triangles(path)
    assert len(triangles) == 24 and open_edges(triangles) == 0
    for side in (-1, 1):
        body = body_on(triangles, 2, 4.0, side)
        assert len(body) == 12 and open_edges(body) == 0
    assert stl_volume(path)[1] == pytest.approx(1000.0, rel=1e-6)


def test_stl_of_a_split_part_has_the_cut_face_on_both_bodies(tmp_path):
    split_box()
    S.export_file(str(tmp_path / "sp.stl"))
    check_split_box(tmp_path / "sp.stl")


def test_stl_of_a_cylinder_split_through_its_axis(tmp_path):
    S.new_part("Rod")
    sk = S.create_sketch("Front")["sketch"]
    S.sketch_circle(sk, [0, 0], 10.0)
    S.extrude(sk, 5.0)
    S.split_body(tool="Right")
    S.export_file(str(tmp_path / "rod.stl"))
    triangles = stl_triangles(tmp_path / "rod.stl")
    assert open_edges(triangles) == 0
    for side in (-1, 1):
        body = body_on(triangles, 0, 0.0, side)
        assert body and open_edges(body) == 0
    assert stl_volume(tmp_path / "rod.stl")[1] == pytest.approx(math.pi * 10 ** 2 * 5, rel=5e-3)


def test_stl_of_an_assembly_with_a_split_part(tmp_path):
    split_box()
    S.new_assembly("Both")
    S.insert_component("Split", [0, 0, 0])
    S.insert_component("Split", [40, 0, 0])
    S.export_file(str(tmp_path / "both.stl"))
    triangles = stl_triangles(tmp_path / "both.stl")
    assert len(triangles) == 48 and open_edges(triangles) == 0
    assert stl_volume(tmp_path / "both.stl")[1] == pytest.approx(2000.0, rel=1e-6)


def test_the_pack_stl_of_a_split_part(tmp_path):
    split_box()
    S.export_handoff_pack(str(tmp_path / "pack"), formats=["stl"])
    check_split_box(tmp_path / "pack" / "Split.stl")


def test_3mf_of_a_split_part_has_the_cut_face_on_both_bodies(tmp_path):
    split_box()
    S.export_file(str(tmp_path / "sp.3mf"))
    with zipfile.ZipFile(tmp_path / "sp.3mf") as z:
        model = ElementTree.fromstring(z.read(next(n for n in z.namelist() if n.endswith(".model"))))
    total = 0.0
    meshes = [e for e in model.iter() if e.tag.endswith("}mesh")]
    assert len(meshes) == 2
    for mesh in meshes:
        v = [tuple(float(e.get(k)) for k in "xyz") for e in mesh.iter() if e.tag.endswith("}vertex")]
        triangles = [([v[int(e.get(k))] for k in ("v1", "v2", "v3")], None)
                     for e in mesh.iter() if e.tag.endswith("}triangle")]
        assert len(triangles) == 12 and open_edges(triangles) == 0
        for (a, b, c), _ in triangles:
            total += (a[0] * (b[1] * c[2] - b[2] * c[1]) + a[1] * (b[2] * c[0] - b[0] * c[2])
                      + a[2] * (b[0] * c[1] - b[1] * c[0])) / 6
    assert total == pytest.approx(1000.0, rel=1e-6)


# ------------------------------------------------------------------------------------------------ companion files

def check_pack(result, out, wanted):
    named = [f["file"] for f in result["files"]]
    assert set(wanted) <= set(named) and len(named) == len(set(named))
    with zipfile.ZipFile(result["zip"]) as z:
        assert sorted(z.namelist()) == sorted([*named, "manifest.json"])
    assert all((out / n).is_file() for n in named)
    assert not [p.name for p in out.iterdir() if p.name.startswith(".")]


def test_the_pack_holds_the_bin_file_a_gltf_writes(tmp_path):
    cube("Pk")
    out = tmp_path / "pack"
    out.mkdir()
    (out / "Old.bin").write_text("an earlier run", encoding="utf-8")
    (out / "Pk.bin").write_text("an earlier run", encoding="utf-8")
    r = S.export_handoff_pack(str(out), formats=["gltf", "glb"])
    check_pack(r, out, ["Pk.gltf", "Pk.bin", "Pk.glb"])
    assert "Old.bin" not in [f["file"] for f in r["files"]]
    said = json.loads((out / "Pk.gltf").read_text(encoding="utf-8"))
    buffer = said["buffers"][0]
    assert buffer["uri"] == "Pk.bin" and (out / "Pk.bin").stat().st_size == buffer["byteLength"]


def test_the_pack_holds_every_file_a_plugin_format_writes(tmp_path, monkeypatch):
    from openswx.exchange import formats

    def writer(body, path):
        from pathlib import Path
        Path(path).write_text("main", encoding="utf-8")
        Path(path).with_suffix(".mtl").write_text("companion", encoding="utf-8")
        (Path(path).parent / "textures").mkdir()
        (Path(path).parent / "textures" / "a.tex").write_text("texture", encoding="utf-8")

    spec = formats.FileFormat("demo", "Demo", (".demo",), export=True, writer=writer, plugin="test")
    real = formats.by_id
    monkeypatch.setattr(formats, "by_id", lambda i: spec if i == "demo" else real(i))
    cube("Pk")
    out = tmp_path / "pack"
    r = S.export_handoff_pack(str(out), formats=["demo"])
    check_pack(r, out, ["Pk.demo", "Pk.mtl", "textures/a.tex"])


# ------------------------------------------------------------------------------------------------ download

def test_the_browser_gets_a_part_named_in_cjk(tmp_path):
    from fastapi.testclient import TestClient
    from openswx.server.web_server import create_app
    cube(NAME)
    client = TestClient(create_app(token=None, mount_mcp=False), base_url="http://127.0.0.1:8765")
    from urllib.parse import quote
    for fmt in ("x_t", "stl", "oswprt"):
        r = client.get(f"/api/download?format={fmt}")
        assert r.status_code == 200, f"{fmt}: {r.text[:200]}"
        assert quote(f"{NAME}.{fmt}") in r.headers["content-disposition"]
