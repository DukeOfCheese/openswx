"""The hand-off pack holds only what its run wrote, scripts hear export warnings, part names in any script export, and
side folders a killed program left are removed."""
import json
import math
import os
import struct
import time
import warnings
import zipfile

import pytest

from openswx import session as S

NAME = "\u6e1b\u901f\u6a5f"  # a part name outside Latin-1 (CJK)
DAY = 86400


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


# ------------------------------------------------------------------------------------------------ side folders

def left_over(folder, files=("Block.step", "check.step"), age=2 * DAY, hexes="0123456789ab"):
    side = folder / f".openswx-{hexes}"
    side.mkdir()
    for name in files:
        (side / name).write_text("half written", encoding="utf-8")
    then = time.time() - age
    os.utime(side, (then, then))
    return side


@pytest.mark.parametrize("name", ["new.step", "new.stl"])
def test_an_old_side_folder_is_removed_by_the_next_write(tmp_path, name):
    cube("Block")
    old = left_over(tmp_path)
    S.export_file(str(tmp_path / name))
    assert not old.exists() and (tmp_path / name).is_file()


def test_other_folders_are_left_alone(tmp_path):
    cube("Block")
    kept = [left_over(tmp_path, age=DAY / 2, hexes="a" * 12),             # not old enough
            left_over(tmp_path, files=("notes.txt",), hexes="b" * 12),    # a file we do not name
            left_over(tmp_path, hexes="c" * 13),                          # not our pattern
            left_over(tmp_path, hexes="project")]
    nested = left_over(tmp_path, files=(), hexes="d" * 12)
    (nested / "more.step").mkdir()
    then = time.time() - 2 * DAY
    os.utime(nested, (then, then))
    S.export_file(str(tmp_path / "new.step"))
    assert all(p.is_dir() for p in [*kept, nested])
    assert (kept[1] / "notes.txt").is_file()


def test_a_linked_side_folder_is_not_followed(tmp_path):
    cube("Block")
    theirs = tmp_path / "theirs"
    theirs.mkdir()
    (theirs / "drawing.step").write_text("keep", encoding="utf-8")
    then = time.time() - 2 * DAY
    os.utime(theirs, (then, then))
    link = tmp_path / "out" / ".openswx-0123456789ab"
    link.parent.mkdir()
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(theirs), str(link))
    else:
        link.symlink_to(theirs, target_is_directory=True)
    S.export_file(str(tmp_path / "out" / "new.step"))
    assert (theirs / "drawing.step").read_text(encoding="utf-8") == "keep" and link.exists()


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
