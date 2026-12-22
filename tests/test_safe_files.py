"""Saving and exporting when something goes wrong: a full disk, a read-only or locked file, a missing folder, a name
with a dot in it. The file that was there stays whole, and the caller hears about it."""

import json
import os
import stat

import pytest

from openswx import session as S
from openswx.system import safefile


def _part(name="P"):
    S.call("new_part", {"name": name})
    S.call("create_sketch", {"plane": "Front"})
    S.call("sketch_rectangle", {"sketch": "Sketch1", "corner1": [0, 0], "corner2": [60, 40]})
    S.call("extrude", {"sketch": "Sketch1", "depth": 20})


def _assembly():
    _part()
    S.call("new_assembly", {"name": "A"})
    S.call("insert_component", {"source": "P"})


@pytest.mark.parametrize("make, name", [(_part, "x.oswprt"), (_assembly, "x.oswasm")])
def test_a_save_that_fails_halfway_leaves_the_old_file_whole(tmp_path, monkeypatch, make, name):
    make()
    path = tmp_path / name
    S.call("save_part", {"path": str(path)})
    before = path.read_bytes()

    def disk_full(fd):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(os, "fsync", disk_full)
    with pytest.raises(S.CommandError, match="No space left on device"):
        S.call("save_part", {})
    assert path.read_bytes() == before
    assert json.loads(before)["format"].startswith("openswx")
    assert not [p for p in tmp_path.iterdir() if p.suffix == ".tmp"]  # nothing left lying about


def test_a_dot_in_the_name_is_part_of_the_name(tmp_path):
    _part()
    first = S.call("save_part", {"path": str(tmp_path / "Bracket v1.5")})["saved"]
    second = S.call("save_part", {"path": str(tmp_path / "Bracket v1.6")})["saved"]
    assert [os.path.basename(p) for p in (first, second)] == ["Bracket v1.5.oswprt", "Bracket v1.6.oswprt"]
    assert os.path.exists(first) and os.path.exists(second)


@pytest.mark.parametrize("name, ext, want", [
    ("Plate", ".oswprt", "Plate.oswprt"), ("Plate.OSWPRT", ".oswprt", "Plate.OSWPRT"),
    ("Plate.sldprt", ".oswprt", "Plate.oswprt"), ("Plate.step", ".oswprt", "Plate.oswprt"),
    ("v1.5", ".pdf", "v1.5.pdf"), ("M3x0.5 bolt", ".oswasm", "M3x0.5 bolt.oswasm"),
    ("Plate.oswasm", ".oswprt", "Plate.oswprt")])
def test_with_ext(name, ext, want):
    assert safefile.with_ext(name, ext).name == want


@pytest.fixture
def read_only(tmp_path):
    made = []

    def make(name):
        p = tmp_path / name
        p.write_bytes(b"old")
        os.chmod(p, stat.S_IREAD)
        made.append(p)
        return p
    yield make
    for p in made:
        os.chmod(p, stat.S_IREAD | stat.S_IWRITE)


needs_permissions = pytest.mark.skipif(getattr(os, "geteuid", lambda: 1)() == 0, reason="root may write any file")
EXPORTS = ["stl", "step", "brep", "glb", "gltf", "3mf", "iges", "x_t"]


@needs_permissions
@pytest.mark.parametrize("ext", EXPORTS)
def test_an_export_that_cannot_be_written_says_so(tmp_path, read_only, ext):
    _part()
    path = read_only(f"part.{ext}")
    with pytest.raises(S.CommandError, match=rf"part\.{ext}.*(read-only|another program)"):
        S.call("export_file", {"path": str(path)})
    assert path.read_bytes() == b"old"


@pytest.mark.parametrize("ext", EXPORTS)
def test_an_export_into_a_missing_folder_says_so(tmp_path, ext):
    _part()
    with pytest.raises(S.CommandError, match="folder .*nowhere.* does not exist"):
        S.call("export_file", {"path": str(tmp_path / "nowhere" / f"part.{ext}")})


@needs_permissions
def test_saving_over_a_read_only_file_says_so_and_keeps_it(read_only):
    _part()
    path = read_only("part.oswprt")
    with pytest.raises(S.CommandError, match=r"part\.oswprt.*(read-only|another program)"):
        S.call("save_part", {"path": str(path)})
    assert path.read_bytes() == b"old" and S.APP.active_doc.path is None


@pytest.mark.skipif(os.name == "nt", reason="symlinks need a privilege on Windows")
def test_saving_through_a_link_keeps_the_link(tmp_path):
    _part()
    real, link = tmp_path / "real.oswprt", tmp_path / "link.oswprt"
    real.write_text("{}")
    link.symlink_to(real)
    S.call("save_part", {"path": str(link)})
    assert link.is_symlink() and json.loads(real.read_text())["format"] == "openswx-part"
