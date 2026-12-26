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
