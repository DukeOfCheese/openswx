"""The files build_files and export_file hand over are checked: a STEP file holds the solid, or is not written."""
import math

import pytest

from openswx import session as S

R, H, T = 20.0, 30.0, 3.0  # mm: radius of the B-spline cylinder, its height, the offset
VOLUME = math.pi * (R + T) ** 2 * H
CLOSE = 1e-3  # (relative: how well the kernel integrates an offset B-spline)


def volume(shape):
    return sum(s.volume for s in shape.solids())


def can():
    """A closed cylinder of radius R + T whose wall is an offset of a B-spline circle that has a knot as often as its
    degree, trimmed as in a reducer imported from SOLIDWORKS."""
    from build123d import Face, Shape, Shell, Solid, Wire
    from nanocct.BRepBuilderAPI import BRepBuilderAPI_MakeFace, BRepBuilderAPI_Sewing
    from nanocct.Convert import Convert_ParameterisationType
    from nanocct.Geom import (Geom_Circle, Geom_OffsetSurface, Geom_RectangularTrimmedSurface,
                              Geom_SurfaceOfLinearExtrusion)
    from nanocct.GeomConvert import GeomConvert
    from nanocct.gp import gp_Ax2, gp_Dir, gp_Pnt
    up = gp_Dir(0, 0, 1)
    circle = GeomConvert.CurveToBSplineCurve_s(Geom_Circle(gp_Ax2(gp_Pnt(0, 0, 0), up), R),
                                               Convert_ParameterisationType.Convert_QuasiAngular)  # (integrates exactly)
    u0, u1 = circle.FirstParameter(), circle.LastParameter()
    basis = GeomConvert.SurfaceToBSplineSurface_s(Geom_RectangularTrimmedSurface(
        Geom_SurfaceOfLinearExtrusion(circle, up), u0, u1, 0, H))
    assert basis.IsUPeriodic()
    a = u0 + 0.75 * (u1 - u0)
    b = a + (u1 - u0)
    wall = Geom_OffsetSurface(Geom_RectangularTrimmedSurface(basis, a, b, 0, H), T)
    side = Shape.cast(BRepBuilderAPI_MakeFace(Geom_RectangularTrimmedSurface(wall, a, b, 0, H), 1e-6).Face())
    caps = [Face(Wire([e])) for e in side.edges() if e.bounding_box().size.Z < 1e-6]
    sew = BRepBuilderAPI_Sewing()
    for f in (side, *caps):
        sew.Add(f.wrapped)
    sew.Perform()
    return Solid(Shell(Shape.cast(sew.SewedShape()).wrapped))


def give(body):
    """The active part with `body` as its body."""
    from build123d import export_brep
    S.new_part("Reducer")
    import tempfile
    from pathlib import Path
    with tempfile.TemporaryDirectory() as d:
        export_brep(body, str(Path(d) / "a.brep"))
        S.import_file(str(Path(d) / "a.brep"))
    assert volume(S.APP.active_doc.body) == pytest.approx(volume(body), rel=1e-6)


def test_a_wall_offset_from_a_b_spline_stays_a_solid(tmp_path):
    from build123d import import_step
    body = can()
    assert volume(body) == pytest.approx(VOLUME, rel=CLOSE)
    give(body)
    built = S.build_files(str(tmp_path / "out"))
    assert built["failed"] == [] and "Reducer.step" in built["files"]
    assert volume(import_step(str(tmp_path / "out" / "Reducer.step"))) == pytest.approx(VOLUME, rel=CLOSE)
    S.export_file(str(tmp_path / "one.step"))
    assert volume(import_step(str(tmp_path / "one.step"))) == pytest.approx(VOLUME, rel=CLOSE)
    assert volume(S.APP.active_doc.body) == pytest.approx(VOLUME, rel=CLOSE)  # (the model is left as it was)


def test_a_file_that_loses_a_face_is_not_written(tmp_path, monkeypatch):
    from openswx.exchange import file_check
    monkeypatch.setattr(file_check, "readable", lambda shape: shape)  # (the fault as it was)
    give(can())
    (tmp_path / "one.step").write_text("an earlier file", encoding="utf-8")
    with pytest.raises(Exception, match="without its solid"):
        S.export_file(str(tmp_path / "one.step"))
    assert (tmp_path / "one.step").read_text(encoding="utf-8") == "an earlier file"
    built = S.build_files(str(tmp_path / "out"))
    assert [f["file"] for f in built["failed"]] == ["Reducer.step"]
    assert "without its solid" in built["failed"][0]["reason"] and "Reducer.step" not in built["files"]
    assert not (tmp_path / "out" / "Reducer.step").exists()
    assert sorted(p.name for p in tmp_path.iterdir()) == ["one.step", "out"]  # (no scratch folder is left)


def test_of_a_large_file_the_faces_that_can_go_wrong_are_read_back(tmp_path, monkeypatch):
    from openswx.exchange import file_check
    monkeypatch.setattr(file_check, "readable", lambda shape: shape)
    monkeypatch.setattr(file_check, "READ_BACK_LIMIT", 0)
    give(can())
    with pytest.raises(Exception, match="faces are lost"):
        S.export_file(str(tmp_path / "one.step"))


def test_a_volume_that_reads_back_different_is_warned_of(tmp_path, monkeypatch):
    from build123d import Solid

    from openswx.exchange import file_check
    S.new_part("Block")
    sk = S.create_sketch("Front")["sketch"]
    S.sketch_rectangle(sk, [0, 0], [10, 20])
    S.extrude(sk, 5)
    real = file_check._read
    monkeypatch.setattr(file_check, "_read", lambda path: Solid.make_box(10, 20, 6) if real(path) else None)
    said = S.export_file(str(tmp_path / "block.step"))["warning"]
    assert "1200 mm3" in said and "1000 mm3" in said
    built = S.build_files(str(tmp_path / "out"))
    assert any(w.startswith("Block.step: its volume reads back") for w in built["warnings"])


def test_a_3mf_mesh_that_is_not_closed_is_a_failure_in_plain_words(tmp_path, monkeypatch):
    from build123d import Mesher
    S.new_part("Block")
    sk = S.create_sketch("Front")["sketch"]
    S.sketch_rectangle(sk, [0, 0], [10, 20])
    S.extrude(sk, 5)
    real = Mesher._mesh_shape

    def one_short(shape, linear, angular):
        points, triangles, skipped = real(shape, linear, angular)
        return points, triangles[1:], skipped
    monkeypatch.setattr(Mesher, "_mesh_shape", staticmethod(one_short))
    with pytest.raises(Exception, match="not closed"):
        S.export_file(str(tmp_path / "block.3mf"))
    assert not (tmp_path / "block.3mf").exists()
    built = S.build_files(str(tmp_path / "out"))
    assert [f["file"] for f in built["failed"]] == ["Block.3mf"] and "not closed" in built["failed"][0]["reason"]
    assert "Block.step" in built["files"]


def test_a_surface_part_is_named_as_one(tmp_path):
    from build123d import import_step
    S.new_part("Sheet")
    from build123d import Face, export_brep
    from openswx.commands.support import _import_file
    export_brep(Face.make_rect(10, 20), str(tmp_path / "face.brep"))
    _import_file(S.APP.doc, str(tmp_path / "face.brep"), surfaces=True)  # (as a component of an assembly is read)
    said = S.export_file(str(tmp_path / "sheet.step"))["warning"]
    assert "surfaces and no solid" in said
    built = S.build_files(str(tmp_path / "out"))
    assert built["failed"] == [] and "Sheet.step" in built["files"] and "Sheet.3mf" not in built["files"]
    assert any(w.startswith("Sheet: ") and "surfaces only" in w for w in built["warnings"])
    assert import_step(str(tmp_path / "out" / "Sheet.step")).area == pytest.approx(200, rel=1e-6)


def test_a_part_with_surface_features_only_is_named_as_one(tmp_path):
    S.new_part("Sheet")
    sk = S.create_sketch("Front")["sketch"]
    S.sketch_rectangle(sk, [0, 0], [10, 20])
    S.planar_surface(sk)
    built = S.build_files(str(tmp_path / "out"))
    assert built["failed"] == [] and built["files"] == ["parts.csv", "BUILD.md"]
    assert any("surfaces only" in w for w in built["warnings"])


def block(name="Block"):
    S.new_part(name)
    sk = S.create_sketch("Front")["sketch"]
    S.sketch_rectangle(sk, [0, 0], [10, 20])
    S.extrude(sk, 5)


def refuse_new_files(monkeypatch, folder):
    """`folder` takes nothing new, though a file in it may be changed (a folder with such rights on Windows)."""
    import errno
    import os
    import tempfile
    real = os.mkdir

    def mkdir(path, *args, **kwargs):
        if os.path.dirname(os.path.abspath(path)) == str(folder):
            raise PermissionError(errno.EACCES, "Access is denied", str(path))
        return real(path, *args, **kwargs)
    monkeypatch.setattr(os, "mkdir", mkdir)
    monkeypatch.setattr(tempfile, "TMP_MAX", 20)  # (tempfile tries again on Windows, 2147483647 times as shipped)


@pytest.mark.parametrize("name", ["a.step", "a.3mf"])
def test_a_folder_that_takes_no_new_files(tmp_path, monkeypatch, name):
    block()
    folder = tmp_path.resolve() / "ro"
    folder.mkdir()
    (folder / name).write_text("an earlier file", encoding="utf-8")
    refuse_new_files(monkeypatch, folder)
    with pytest.raises(Exception, match="no permission to write in"):
        S.export_file(str(folder / f"new{name[1:]}"))
    S.export_file(str(folder / name))  # (the file there may be changed)
    assert (folder / name).read_bytes()[:2] in (b"IS", b"PK")
    assert [p.name for p in folder.iterdir()] == [name]


@pytest.mark.parametrize("name", ["a.step", "a.3mf"])
def test_a_file_held_by_another_program_is_named(tmp_path, monkeypatch, name):
    import errno
    import os

    from openswx.system import safefile
    block()
    (tmp_path / name).write_text("an earlier file", encoding="utf-8")

    def held(source, target):
        raise PermissionError(errno.EACCES, "Access is denied", str(source), None, str(target))
    monkeypatch.setattr(os, "replace", held)
    monkeypatch.setattr(safefile, "WAIT", 0)
    with pytest.raises(Exception, match="open in another program") as said:
        S.export_file(str(tmp_path / name))
    assert str(tmp_path / name) in str(said.value) and ".openswx-" not in str(said.value)
    assert (tmp_path / name).read_text(encoding="utf-8") == "an earlier file"
    assert [p.name for p in tmp_path.iterdir()] == [name]


def test_a_3mf_that_fails_halfway_leaves_the_old_one(tmp_path, monkeypatch):
    from pathlib import Path

    from build123d import Mesher
    block()
    (tmp_path / "a.3mf").write_text("an earlier file", encoding="utf-8")

    def half(self, path):
        Path(path).write_bytes(b"PK half")
        raise OSError("disk full")
    monkeypatch.setattr(Mesher, "write", half)
    with pytest.raises(Exception, match="disk full"):
        S.export_file(str(tmp_path / "a.3mf"))
    assert (tmp_path / "a.3mf").read_text(encoding="utf-8") == "an earlier file"
    assert [p.name for p in tmp_path.iterdir()] == ["a.3mf"]


def test_a_3mf_with_a_solid_left_out_is_not_written(tmp_path, monkeypatch):
    from build123d import Compound, Mesher, Solid

    from openswx.exchange import file_check
    two = Compound([Solid.make_box(10, 10, 10), Solid.make_box(1, 1, 1).translate((20, 0, 0))])
    file_check.write_3mf(two, tmp_path / "two.3mf")
    real = Mesher._mesh_shape

    def one_empty(shape, linear, angular):
        points, triangles, skipped = real(shape, linear, angular)
        return ([], [], skipped) if shape.volume < 2 else (points, triangles, skipped)
    monkeypatch.setattr(Mesher, "_mesh_shape", staticmethod(one_empty))
    with pytest.warns(UserWarning, match="Degenerate"), pytest.raises(Exception, match="1 of its 2 solids"):
        file_check.write_3mf(two, tmp_path / "again.3mf")
    assert not (tmp_path / "again.3mf").exists()


def test_an_inside_out_solid_whose_file_is_right_is_not_warned_of(tmp_path):
    from build123d import Shape, Solid, import_step

    from openswx.exchange import file_check
    turned = Shape.cast(Solid.make_box(10, 20, 5).wrapped.Reversed())
    assert turned.volume == pytest.approx(-1000)
    assert file_check.write_step(turned, tmp_path / "box.step") is None
    assert abs(volume(import_step(str(tmp_path / "box.step")))) == pytest.approx(1000, rel=1e-6)


def test_a_failed_file_is_listed_in_the_build_papers(tmp_path, monkeypatch):
    import csv

    from openswx.exchange import file_check
    block()
    out = tmp_path / "out"
    S.build_files(str(out))
    monkeypatch.setattr(file_check, "_read", lambda path: None)
    built = S.build_files(str(out))
    assert [f["file"] for f in built["failed"]] == ["Block.step"]
    assert "from an earlier run" in built["failed"][0]["reason"]
    paper = (out / "BUILD.md").read_text(encoding="utf-8").split("## Check first")[1]
    assert "Block.step: the STEP file was not written: it cannot be read back" in paper and "from an earlier run" in paper
    with open(out / "parts.csv", newline="", encoding="utf-8-sig") as f:
        files = next(csv.DictReader(f))["Files"]
    assert files.startswith("Block.3mf") and "not written: Block.step" in files and "earlier run" in files
    (out / "Block.step").unlink()
    again = S.build_files(str(out))
    assert "earlier run" not in again["failed"][0]["reason"] + (out / "BUILD.md").read_text(encoding="utf-8")


def test_convert_says_the_warning_of_the_export(tmp_path, monkeypatch, capsys):
    from build123d import Solid

    from openswx.__main__ import main
    from openswx.exchange import file_check
    block()
    S.save_part(str(tmp_path / "block.oswprt"))
    real = file_check._read
    monkeypatch.setattr(file_check, "_read", lambda path: Solid.make_box(10, 20, 6) if real(path) else None)
    out = tmp_path / "block.step"
    assert main(["convert", str(tmp_path / "block.oswprt"), str(out)]) == 0
    cap = capsys.readouterr()
    assert cap.out.strip().splitlines() == [str(out.resolve())]
    assert cap.err.startswith("openswx: warning: its volume reads back")


def test_a_download_carries_the_warning_of_the_export(monkeypatch):
    from urllib.parse import unquote

    from build123d import Solid
    from fastapi.testclient import TestClient

    from openswx.exchange import file_check
    from openswx.server.web_server import create_app
    block()
    with TestClient(create_app(mount_mcp=False, token=None), base_url="http://127.0.0.1:8765") as c:
        assert "x-openswx-warning" not in c.get("/api/download?format=step").headers
        real = file_check._read
        monkeypatch.setattr(file_check, "_read", lambda path: Solid.make_box(10, 20, 6) if real(path) else None)
        said = c.get("/api/download?format=step").headers["x-openswx-warning"]
    assert unquote(said).startswith("its volume reads back as 1200 mm3")


@pytest.mark.parametrize("wall", [0.25, 1.5])
def test_a_tube_whose_file_is_right_is_not_warned_of(tmp_path, wall):
    """The kernel's own volume of such a tube, whose bore is an offset, is off by a tenth and more. The same tube made of
    cylinders and a quarter torus stands for the file."""
    from build123d import Axis, Face, Location, Plane, Solid, Vector, Wire, import_step
    from nanocct.Geom import Geom_OffsetSurface
    from test_volume_integrals import _outward, bent, solid_of

    from openswx.exchange import file_check
    outer = bent(5.0, 60.0, 30.0)
    model = solid_of(outer, Geom_OffsetSurface(outer, -wall * _outward(outer)))
    path = tmp_path / "tube.step"
    leg, end = (Face(Wire.make_circle(5, at), [Wire.make_circle(5 - wall, at)]) for at in
                (Plane.XY, Plane((30, 0, 90), z_dir=(1, 0, 0))))
    turn = Solid.revolve(Location((0, 0, 60)) * leg, 90, Axis((30, 0, 60), (0, 1, 0)))
    legs = [Solid.extrude(leg, Vector(0, 0, 60)), Solid.extrude(end, Vector(60, 0, 0))]
    assert file_check.write_step(turn.fuse(*legs).solid(), path) is None
    back = import_step(str(path))
    want = math.pi * (25 - (5 - wall) ** 2) * (120 + 15 * math.pi)  # (Pappus)
    assert abs(volume(model) - volume(back)) > 0.01 * volume(model)  # (so it was warned of)
    assert file_check._volume(model.solids()) == pytest.approx(want, rel=1e-6)
    assert file_check._volume(back.solids()) == pytest.approx(want, rel=1e-6)
    assert file_check._compare(model, back) == (None, None)


def test_a_volume_that_is_not_known_is_not_compared(monkeypatch):
    from build123d import Solid
    from test_volume_integrals import _without_a_side

    from openswx.exchange import file_check
    box = Solid.make_box(10, 20, 5)
    gap = _without_a_side(box, 0)
    assert file_check._compare(gap, gap) == (None, None)
    # (the file's alone: the model's faces fit together, so something went wrong on the way)
    lost = Solid.make_box(10, 20, 5)
    monkeypatch.setattr(file_check, "_volume", lambda solids: 1000.0 if solids[0].is_same(box) else None)
    problem, said = file_check._compare(box, lost)
    assert problem is None and "cannot be worked out" in said and "1000 mm3" in said
