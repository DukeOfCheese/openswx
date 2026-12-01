"""The file tree's Local provider (openswx/files): listing, changing, and staying inside the root."""

from __future__ import annotations

import os
import sys

import pytest

import openswx.files.local as local_mod
from openswx import files
from openswx.files import Entry, Provider
from openswx.files.local import Local
from openswx.system import settings


@pytest.fixture
def root(tmp_path):
    r = tmp_path / "root"
    r.mkdir()
    return r


@pytest.fixture
def loc(root):
    return Local(root, "local")


def touch(p, data=b"x"):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    return p


def test_list_folders_first_then_openswx_files_hiding_others(root, loc):
    (root / "b folder").mkdir()
    (root / "A folder").mkdir()
    (root / ".hidden").mkdir()
    touch(root / "z.oswprt", b"12345")
    touch(root / "a.oswasm")
    touch(root / "m.step")
    touch(root / "w.slddrw")
    touch(root / "notes.txt")
    touch(root / "photo.png")
    touch(root / ".dot.oswprt")
    es = loc.list(None)
    assert [e.name for e in es] == ["A folder", "b folder", "a.oswasm", "m.step", "w.slddrw", "z.oswprt"]
    by = {e.name: e for e in es}
    assert by["A folder"].kind == "folder" and by["A folder"].size is None
    assert by["z.oswprt"].kind == "part" and by["z.oswprt"].size == 5
    assert by["a.oswasm"].kind == "assembly" and by["m.step"].kind == "part"
    assert by["w.slddrw"].kind == "file"
    assert by["z.oswprt"].root == "local" and by["z.oswprt"].key == "z.oswprt" and by["z.oswprt"].path == ("z.oswprt",)
    assert {"open", "rename", "move", "delete"} <= by["z.oswprt"].can
    assert isinstance(loc, Provider) and isinstance(es[0], Entry)


def test_list_accepts_every_extension_open_part_accepts(root, loc):
    from openswx.exchange import formats

    for ext in formats.extensions(open=True):
        touch(root / f"f{ext}")
    shown = {os.path.splitext(e.name)[1] for e in loc.list("")}
    assert shown == set(formats.extensions(open=True))


def test_list_a_subfolder_has_nested_keys(root, loc):
    touch(root / "sub" / "deep" / "p.oswprt")
    deep = loc.list("sub")
    assert [(e.name, e.key, e.path) for e in deep] == [("deep", "sub/deep", ("sub", "deep"))]
    p = loc.list("sub/deep")[0]
    assert p.key == "sub/deep/p.oswprt" and p.path == ("sub", "deep", "p.oswprt")
    assert loc.stat("sub/deep/p.oswprt") == p


def test_mkdir_and_clash_suffix(root, loc):
    e = loc.mkdir(None, "New")
    assert (root / "New").is_dir() and e.key == "New" and e.kind == "folder"
    e2 = loc.mkdir("", "New")
    assert e2.key == "New (2)" and (root / "New (2)").is_dir()
    assert loc.mkdir("New", "inner").key == "New/inner"
    for bad in ("", "..", "a/b", "a\\b"):
        with pytest.raises(ValueError):
            loc.mkdir(None, bad)


def test_rename_and_clash_suffix(root, loc):
    touch(root / "a.oswprt")
    touch(root / "b.oswprt")
    e = loc.rename("a.oswprt", "c.oswprt")
    assert e.key == "c.oswprt" and not (root / "a.oswprt").exists()
    e = loc.rename("c.oswprt", "b.oswprt")  # taken
    assert e.key == "b (2).oswprt" and (root / "b.oswprt").exists() and (root / "b (2).oswprt").exists()
    with pytest.raises(ValueError):
        loc.rename("b.oswprt", "../x.oswprt")
    with pytest.raises(ValueError):
        loc.rename("", "x")  # the root itself


def test_move_into_subfolder_and_clash(root, loc):
    touch(root / "p.oswprt", b"1")
    touch(root / "sub" / "p.oswprt", b"2")
    e = loc.move("p.oswprt", "sub")
    assert e.key == "sub/p (2).oswprt"
    assert (root / "sub" / "p.oswprt").read_bytes() == b"2" and (root / "sub" / "p (2).oswprt").read_bytes() == b"1"
    assert not (root / "p.oswprt").exists()
    back = loc.move("sub/p (2).oswprt", None)
    assert back.key == "p (2).oswprt" or back.key == "p.oswprt"


def test_move_refuses_into_itself_or_a_descendant(root, loc):
    (root / "a" / "b" / "c").mkdir(parents=True)
    with pytest.raises(ValueError):
        loc.move("a", "a")
    with pytest.raises(ValueError):
        loc.move("a", "a/b/c")
    assert (root / "a" / "b" / "c").is_dir()


def test_delete_goes_to_the_trash_never_unlinks(root, loc, monkeypatch):
    p = touch(root / "gone.oswprt")
    sent = []
    monkeypatch.setattr(local_mod.send2trash, "send2trash", lambda path: sent.append(path))

    def boom(*a, **k):
        raise AssertionError("a local file must never be deleted outright")

    monkeypatch.setattr(os, "unlink", boom)
    monkeypatch.setattr(os, "remove", boom)
    monkeypatch.setattr(os, "rmdir", boom)
    loc.delete("gone.oswprt")
    assert sent == [str(p.resolve())]
    with pytest.raises(ValueError):
        loc.delete("")  # never the root
    with pytest.raises(FileNotFoundError):
        loc.delete("missing.oswprt")


@pytest.mark.parametrize("key", ["..", "../x", "a/../../x", "/etc/passwd", "C:/Windows", "C:\\Windows", "a\0b"])
def test_keys_escaping_the_root_are_refused(root, loc, key):
    (root / "a").mkdir()
    for call in (lambda: loc.list(key), lambda: loc.stat(key), lambda: loc.mkdir(key, "x"),
                 lambda: loc.rename(key, "x"), lambda: loc.move("a", key), lambda: loc.delete(key)):
        with pytest.raises(ValueError):
            call()


def test_symlink_out_of_the_root_is_refused_and_not_listed(tmp_path, root, loc):
    outside = tmp_path / "outside"
    touch(outside / "secret.oswprt")
    try:
        os.symlink(outside, root / "link", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not permitted here")
    with pytest.raises(ValueError):
        loc.list("link")
    with pytest.raises(ValueError):
        loc.stat("link/secret.oswprt")
    with pytest.raises(ValueError):
        loc.delete("link/secret.oswprt")
    assert "link" not in [e.name for e in loc.list(None)]
    assert (outside / "secret.oswprt").exists()


def test_symlink_inside_the_root_is_followed(root, loc):
    touch(root / "real" / "p.oswprt")
    try:
        os.symlink(root / "real", root / "alias", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not permitted here")
    assert [e.key for e in loc.list("alias")] == ["alias/p.oswprt"]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions")
@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root reads anything")
def test_unreadable_folder_lists_empty_with_a_flag(root, loc):
    d = root / "locked"
    d.mkdir()
    touch(d / "p.oswprt")
    d.chmod(0)
    try:
        es = loc.list("locked")
        assert list(es) == [] and es.unreadable is True
    finally:
        d.chmod(0o700)


def test_listing_a_missing_folder_is_flagged_not_a_crash(root, loc):
    es = loc.list("nope")
    assert list(es) == [] and es.unreadable is True
    assert loc.list(None).unreadable is False


def test_roots_documents_folder_is_created_and_extra_roots_follow(tmp_path, monkeypatch):
    docs = tmp_path / "docs" / "openswx"
    extra = tmp_path / "extra"
    extra.mkdir()
    monkeypatch.setenv("OPENSWX_DOCUMENTS", str(docs))
    monkeypatch.setenv("OPENSWX_HOME", str(tmp_path / "home"))
    assert not docs.exists()
    rs = [r for r in files.roots() if r.id != "cloud"]  # (the Cloud root, last: test_files_cloud.py)
    assert docs.is_dir() and [r.id for r in rs] == ["local"] and rs[0].root == docs
    settings.update({"local_roots": [str(extra), str(tmp_path / "missing"), str(docs)]})
    rs = [r for r in files.roots() if r.id != "cloud"]
    assert [r.id for r in rs] == ["local", "local:1"] and rs[1].root == extra  # a missing one and a repeat are skipped
    assert all(isinstance(r, Provider) for r in rs)


def test_local_roots_setting_is_validated(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENSWX_HOME", str(tmp_path))
    for bad in ("x", [1], [""], {"a": 1}):
        with pytest.raises(settings.SettingsError):
            settings.update({"local_roots": bad})
    assert settings.get("local_roots") == []


def _link(root, name, target):
    try:
        os.symlink(target, root / name, target_is_directory=target.is_dir())
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not permitted here")


def test_delete_of_an_in_root_link_trashes_the_link_not_the_target(root, loc, monkeypatch):
    touch(root / "real" / "p.oswprt")
    _link(root, "alias", root / "real")
    sent = []
    monkeypatch.setattr(local_mod.send2trash, "send2trash", lambda path: sent.append(path))
    loc.delete("alias")
    assert sent == [str(loc._real / "alias")]  # the link, not <root>/real
    assert (root / "real" / "p.oswprt").exists()


def test_rename_and_move_of_an_in_root_link_act_on_the_link(root, loc):
    touch(root / "real" / "p.oswprt")
    (root / "dest").mkdir()
    _link(root, "alias", root / "real")
    e = loc.rename("alias", "alias2")
    assert e.key == "alias2" and (root / "real" / "p.oswprt").exists() and (root / "real").is_dir()
    assert os.path.islink(root / "alias2") and not os.path.lexists(root / "alias")
    e = loc.move("alias2", "dest")
    assert e.key == "dest/alias2" and os.path.islink(root / "dest" / "alias2")
    assert (root / "real").is_dir() and not (root / "real").is_symlink()
    assert os.path.realpath(root / "dest" / "alias2") == os.path.realpath(root / "real")


def test_a_link_pointing_out_can_be_trashed_as_a_link_never_followed(tmp_path, root, loc, monkeypatch):
    outside = tmp_path / "outside"
    touch(outside / "secret.oswprt")
    _link(root, "out", outside)
    sent = []
    monkeypatch.setattr(local_mod.send2trash, "send2trash", lambda path: sent.append(path))
    loc.delete("out")
    assert sent == [str(loc._real / "out")] and (outside / "secret.oswprt").exists()
    loc.rename("out", "out2")
    assert os.path.islink(root / "out2") and (outside / "secret.oswprt").exists()


def test_keys_are_the_path_the_caller_used_through_a_link(root, loc):
    touch(root / "real" / "p.oswprt")
    _link(root, "alias", root / "real")
    assert [e.key for e in loc.list("alias")] == ["alias/p.oswprt"]
    assert loc.stat("alias/p.oswprt").key == "alias/p.oswprt"
    assert loc.stat("alias").key == "alias"
    assert loc.mkdir("alias", "n").key == "alias/n"
    assert loc.rename("alias/p.oswprt", "q.oswprt").key == "alias/q.oswprt"
    touch(root / "x.oswprt")
    assert loc.move("x.oswprt", "alias").key == "alias/x.oswprt"
    assert loc.rename("alias/x.oswprt", "alias/x.oswprt".split("/")[-1]).key == "alias/x.oswprt"


def test_case_only_rename_keeps_the_name_asked_for(root, loc):
    touch(root / "Foo.oswprt")
    e = loc.rename("Foo.oswprt", "foo.oswprt")
    assert e.key == "foo.oswprt"
    assert "foo.oswprt" in os.listdir(root) and "Foo.oswprt" not in os.listdir(root)
    assert "foo (2).oswprt" not in os.listdir(root)
    assert loc.rename("foo.oswprt", "  FOO.oswprt ").key == "FOO.oswprt"


def test_the_test_trash_folder_takes_what_would_go_to_the_recycle_bin(tmp_path, monkeypatch):
    """OPENSWX_TEST_TRASH (tests only, for openswx run as a separate process): trash() moves into that folder and
    never calls send2trash; a name taken there gets " (2)"."""
    monkeypatch.setattr(local_mod.send2trash, "send2trash", lambda p: pytest.fail(f"would trash {p}"))
    bin_ = tmp_path / "bin"
    monkeypatch.setenv(local_mod.TEST_TRASH_ENV, str(bin_))
    for _ in range(2):
        f = tmp_path / "Gear.oswprt"
        f.write_text("x", encoding="utf-8")
        local_mod.trash(f)
        assert not f.exists()
    (tmp_path / "Sub").mkdir()
    local_mod.trash(tmp_path / "Sub")
    assert sorted(p.name for p in bin_.iterdir()) == ["Gear (2).oswprt", "Gear.oswprt", "Sub"]
    with pytest.raises(FileNotFoundError):
        local_mod.trash(tmp_path / "Missing.oswprt")
