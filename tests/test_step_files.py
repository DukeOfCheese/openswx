"""STEP files that leave parts to other STEP files: only those in the main file's folder are read. Local files only."""

import os
from pathlib import Path

import pytest

from core_helpers import *  # noqa: F401,F403
from core_helpers import S
from test_stored_paths import HOST, _saved_block, share  # noqa: F401

from build123d import Box, export_step  # noqa: E402

from openswx.exchange import limits, step  # noqa: E402

COMMANDS = ["open_part", "import_file", "insert_part", "insert_component", "replace_component"]


def _set(folder: Path, name: str, side, monkeypatch, uses: int = 1) -> tuple[Path, ...]:
    """The kernel's own way to write an assembly in more files: (the main file, the file of each part, a cube). side:
    its size, or a list with one for each part; uses: how often each is placed."""
    import nanocct.TCollection as TC
    import nanocct.TDocStd as TD
    import nanocct.TopLoc as TL
    import nanocct.XCAFDoc as X
    from nanocct.gp import gp_Trsf, gp_Vec
    from nanocct.STEPCAFControl import STEPCAFControl_Writer
    from nanocct.STEPControl import STEPControl_StepModelType as Mode
    folder.mkdir(exist_ok=True)
    doc = TD.TDocStd_Document(TC.TCollection_ExtendedString("XmlOcaf"))
    tool = X.XCAFDoc_DocumentTool.ShapeTool_s(doc.Main())
    asm = tool.NewShape()
    for a in side if isinstance(side, list) else [side]:
        part = tool.AddShape(Box(a, a, a).wrapped, False)
        for i in range(uses):
            move = gp_Trsf()
            move.SetTranslation(gp_Vec(1000 * i, 0, 0))
            tool.AddComponent(asm, part, TL.TopLoc_Location(move))
    tool.UpdateAssemblies()
    before = set(os.listdir(folder))
    with monkeypatch.context() as m:
        m.chdir(folder)
        w = STEPCAFControl_Writer()
        w.Transfer(doc, Mode.STEPControl_AsIs, name + "_")
        w.Write(name + ".stp")
    others = set(os.listdir(folder)) - before - {name + ".stp"}
    return folder / (name + ".stp"), *(folder / x for x in sorted(others, key=lambda x: (len(x), x)))


def _renamed(main: Path, old: str, new: str) -> None:
    text = main.read_text(encoding="utf-8")
    assert old in text
    main.write_text(text.replace(old, new.replace("\\", "\\\\")), encoding="utf-8")


def _run(command: str, path: Path, who: str, tmp_path: Path) -> float:
    """The volume that `command` makes of the file."""
    if command == "open_part":
        S.call("open_part", {"path": str(path)}, who)
        return S.APP.active_doc.body.volume
    if command in ("import_file", "insert_part"):
        S.call("new_part", {"name": "P"}, who)
        S.call(command, {"path": str(path)}, who)
        return S.APP.active_doc.body.volume
    S.call("new_assembly", {"name": "A"}, who)
    args = {"source": str(path)}
    if command == "replace_component":
        small = tmp_path / "work" / "small.step"
        export_step(Box(1, 1, 1), str(small))
        args["name"] = S.call("insert_component", {"source": str(small)}, who)["component"]
    S.call(command, args, who)
    return S.APP.asm.components[0].doc(S.APP.documents).body.volume


@pytest.fixture
def transferred(monkeypatch):
    """The files of which the kernel made shapes: none may be made of a file that is refused."""
    from nanocct.STEPCAFControl import STEPCAFControl_Reader
    made = []
    real = STEPCAFControl_Reader.Transfer

    def transfer(self, *a):
        made.append(1)
        return real(self, *a)
    monkeypatch.setattr(STEPCAFControl_Reader, "Transfer", transfer)
    return made


@pytest.fixture(params=["ui", "agent", "agent in a workspace"])
def who(request, tmp_path, monkeypatch):
    if request.param.endswith("workspace"):
        monkeypatch.setenv("OPENSWX_WORKSPACE", str(tmp_path / "work"))
    return request.param.split()[0]


@pytest.mark.parametrize("command", COMMANDS)
@pytest.mark.parametrize("where", ["absolute", "above", "share", "nested"])
def test_a_file_elsewhere_is_not_read(tmp_path, share, monkeypatch, transferred, who, command, where):  # noqa: F811
    main, part = _set(tmp_path / "work", "main", 20, monkeypatch)
    far = tmp_path / "far.stp"
    old = part.name
    part.rename(far)
    written = {"absolute": far.as_posix(), "above": "../far.stp", "share": HOST + "/far.stp", "nested": far.as_posix()}[where]
    if where == "nested":
        inner = main.rename(main.with_name("inner.stp"))
        _renamed(inner, old, written)
        main, part = _set(tmp_path / "work", "main", 9, monkeypatch)
        part.unlink()
        _renamed(main, part.name, "inner.stp")
    else:
        _renamed(main, old, written)
    export_step(Box(1, 1, 1), str(share.folder / "far.stp"))
    share.touched.clear()
    transferred.clear()
    small = 1 if command == "replace_component" else 0
    with pytest.raises(S.CommandError, match=r"main\.stp.*far\.stp.*not in its folder.*beside main\.stp"):
        _run(command, main, who, tmp_path)
    assert len(transferred) == small and share.touched == []


@pytest.mark.parametrize("command", COMMANDS)
def test_a_set_in_one_folder_and_an_ordinary_file_are_read(tmp_path, monkeypatch, who, command):
    main, _ = _set(tmp_path / "work", "main", 20, monkeypatch)
    assert _run(command, main, who, tmp_path) == pytest.approx(20 ** 3, rel=1e-6)
    S.APP.documents.clear()
    plain = tmp_path / "work" / "plain.step"
    export_step(Box(5, 6, 7), str(plain))
    assert _run(command, plain, who, tmp_path) == pytest.approx(210, rel=1e-6)


def test_a_set_in_folders_below_and_one_used_twice(tmp_path, monkeypatch):
    inner, leaf = _set(tmp_path / "sub", "inner", 4, monkeypatch)
    main, part = _set(tmp_path, "main", 9, monkeypatch)
    part.unlink()
    _renamed(main, part.name, "sub/inner.stp")
    got = step.read_step(main)
    assert got.shape.volume == pytest.approx(64, rel=1e-6) and got.warning is None and got.files == sorted([str(inner), str(leaf)])


@pytest.mark.parametrize("name", ["C:far.stp", "/far.stp", "\\far.stp", "\\\\nowhere.invalid\\parts\\far.stp", "a/../../far.stp", "..\\far.stp",
                                  "far.stp:x", "file:///far.stp", "//?/C:/far.stp", ".. /far.stp", "NUL", "./far.stp"])
def test_names_that_are_not_plain(tmp_path, share, monkeypatch, name):  # noqa: F811
    main, part = _set(tmp_path / "work", "main", 3, monkeypatch)
    _renamed(main, part.name, name)
    with pytest.raises(ValueError, match="not in its folder"):
        step.read_step(main)
    assert share.touched == []


def test_a_cycle_and_too_many(tmp_path, monkeypatch):
    main, part = _set(tmp_path, "main", 3, monkeypatch)
    keep = main.read_text(encoding="utf-8")
    inner, leaf = _set(tmp_path, "inner", 3, monkeypatch)
    _renamed(main, part.name, "inner.stp")
    _renamed(inner, leaf.name, "main.stp")
    with pytest.raises(ValueError, match="contains itself"):
        step.read_step(main)
    main.write_text(keep, encoding="utf-8")
    monkeypatch.setattr(step, "MAX_FILES", 0)
    with pytest.raises(ValueError, match="more than 0 other files"):
        step.read_step(main)
    monkeypatch.setattr(step, "MAX_FILES", 1)
    monkeypatch.setattr(limits, "MAX_TOTAL", main.stat().st_size + 10)
    with pytest.raises(ValueError, match="over the limit"):
        step.read_step(main)


def test_a_link_out_of_the_folder_is_not_followed(tmp_path, monkeypatch):
    main, part = _set(tmp_path / "work", "main", 3, monkeypatch)
    far = part.rename(tmp_path / "far.stp")
    try:
        part.symlink_to(far)
    except OSError:
        pytest.skip("links need a permission here")
    with pytest.raises(ValueError, match="link to another place"):
        step.read_step(main)


def test_a_file_that_changes_meanwhile_is_not_read(tmp_path, monkeypatch):
    """What was looked through is what is read: the part's file names another once it was copied."""
    inner, leaf = _set(tmp_path / "work", "inner", 4, monkeypatch)
    main, part = _set(tmp_path / "work", "main", 9, monkeypatch)
    part.unlink()
    _renamed(main, part.name, "inner.stp")
    far = tmp_path / "far.stp"
    export_step(Box(50, 50, 50), str(far))
    real = step._import

    def later(path, ready):
        if path != main:
            _renamed(inner, leaf.name, far.as_posix())
        return real(path, ready)
    monkeypatch.setattr(step, "_import", later)
    assert step.read_step(main).shape.volume == pytest.approx(64, rel=1e-6)


def test_a_damaged_file_says_so(tmp_path):
    for text in ("", "not STEP", "ISO-10303-21;\nHEADER;"):
        (tmp_path / "x.step").write_text(text, encoding="utf-8")
        with pytest.raises(S.CommandError):
            S.call("open_part", {"path": str(tmp_path / "x.step")}, "ui")


def test_a_part_kept_for_the_user_is_not_the_agents(tmp_path, monkeypatch):
    """The parts of a set count as files that were read for it."""
    main, part = _set(tmp_path / "work", "main", 20, monkeypatch)
    from openswx.core.advanced import _load_part
    from openswx.exchange.step import stamp
    assert list(_load_part(str(main))[1]) == [(str(part), stamp(part))]


# ------------------------------------------------------------------------------------------- files that are not there


@pytest.mark.parametrize("command", COMMANDS)
def test_the_rest_opens_without_a_missing_file(tmp_path, monkeypatch, who, command):
    main, first, second = _set(tmp_path / "work", "main", [2, 3], monkeypatch)
    export_step(Box(50, 50, 50), str(tmp_path / first.name))
    monkeypatch.chdir(tmp_path)  # (the current folder has a file of that name: it is not taken)
    first.unlink()
    seen = {}
    real = S.COMMANDS[command]["fn"]
    monkeypatch.setitem(S.COMMANDS[command], "fn", lambda *a, **k: seen.setdefault("r", real(*a, **k)))
    assert _run(command, main, who, tmp_path) == pytest.approx(27, rel=1e-6)
    text = seen["r"]["warning"]
    assert first.name in text and second.name not in text and "beside main.stp" in text


@pytest.mark.parametrize("command", COMMANDS)
def test_with_every_file_missing_nothing_opens(tmp_path, monkeypatch, who, command):
    main, first, second = _set(tmp_path / "work", "main", [2, 3], monkeypatch)
    first.unlink()
    second.unlink()
    with pytest.raises(S.CommandError) as e:
        _run(command, main, who, tmp_path)
    assert first.name in str(e.value) and second.name in str(e.value) and "not found" in str(e.value)


def test_a_missing_file_of_a_file_of_the_set(tmp_path, monkeypatch):
    inner, leaf, _ = _set(tmp_path / "sub", "inner", [4, 5], monkeypatch)
    main, part, _ = _set(tmp_path, "main", [9, 1], monkeypatch)
    part.unlink()
    leaf.unlink()
    _renamed(main, part.name, "sub/inner.stp")
    got = step.read_step(main)
    assert got.shape.volume == pytest.approx(125 + 1, rel=1e-6) and got.missing == ["sub/" + leaf.name]


def test_an_uploaded_file_is_told_that_its_parts_were_not(tmp_path, monkeypatch):
    import tempfile
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    main, first, second = _set(tmp_path / "openswx_x1", "main", [2, 3], monkeypatch)
    first.unlink()
    text = S.call("open_part", {"path": str(main)}, "ui")["warning"]
    assert "not uploaded" in text and "beside" not in text
    second.unlink()
    with pytest.raises(S.CommandError, match="not uploaded") as e:
        S.call("open_part", {"path": str(main)}, "ui")
    assert "beside" not in str(e.value)


@pytest.mark.parametrize("who", ["ui", "agent"])
@pytest.mark.parametrize("case", ["missing", "all missing", "damaged", "changed"])
def test_a_rebuild_reads_a_file_of_the_set_that_came_or_changed(tmp_path, monkeypatch, who, case):
    main, first, second = _set(tmp_path / "work", "main", [2, 3], monkeypatch)
    whole = {f: f.read_bytes() for f in (first, second)}
    if case == "damaged":
        first.write_text("not STEP", encoding="utf-8")
    elif case == "changed":
        export_step(Box(4, 4, 4), str(first))
    else:
        for f in (first, second)[:1 if case == "missing" else 2]:
            f.unlink()
    S.call("new_part", {"name": "P"}, who)
    if case in ("missing", "changed"):
        S.call("insert_part", {"path": str(main)}, who)
        assert S.APP.doc.body.volume == pytest.approx(27 + (64 if case == "changed" else 0), rel=1e-6)
    else:
        S.APP.doc.features.append({"id": "x", "name": "In", "type": "insert_part", "suppressed": False,
                                   "params": {"path": str(main), "op": "add", "merge": False}})
        S.call("rebuild", {}, who)
        assert "error" in S.APP.doc.state["In"]
    calls = []
    real = step.read_step
    monkeypatch.setattr(step, "read_step", lambda p: (calls.append(p), real(p))[1])
    S.call("rebuild", {}, who)
    assert not calls  # (nothing has changed: what was kept is used)
    for f, content in whole.items():
        f.write_bytes(content)
    S.call("rebuild", {}, who)
    assert S.APP.doc.body.volume == pytest.approx(35, rel=1e-6) and "warning" not in next(iter(S.APP.doc.state.values()))


def _chain(folder: Path, n: int, monkeypatch, uses: int = 2) -> Path:
    """n files, each placing the next one `uses` times, and a 1 mm cube at the end."""
    below = None
    for i in range(n):
        main, part = _set(folder, f"level{i}", 1, monkeypatch, uses)
        if below is not None:
            part.unlink()
            _renamed(main, part.name, below.name)
        below = main
    return below


def test_uses_are_counted_through_the_files(tmp_path, monkeypatch):
    main = _chain(tmp_path, 4, monkeypatch)
    uses = 2 + 4 + 8 + 16
    monkeypatch.setattr(step, "MAX_USES", uses)
    assert step.read_step(main).shape.volume == pytest.approx(16, rel=1e-6)
    monkeypatch.setattr(step, "MAX_USES", uses - 1)
    with pytest.raises(ValueError, match=f"more than {uses - 1} times"):
        step.read_step(main)


def test_too_many_uses_are_refused_before_anything_is_made(tmp_path, monkeypatch, transferred):
    main = _chain(tmp_path, 40, monkeypatch)
    transferred.clear()
    with pytest.raises(ValueError, match="uses its files more than"):
        step.read_step(main)
    assert transferred == []
    monkeypatch.setattr(step, "MAX_DEEP", 5)
    with pytest.raises(ValueError, match="more than 5 files in a row"):
        step.read_step(main)


def test_links_are_followed_one_at_a_time(tmp_path, monkeypatch):
    """A link inside the folder that leads out by another link is refused before the place outside is looked at."""
    work = tmp_path / "work"
    main, part = _set(work, "main", 3, monkeypatch)
    out = tmp_path / "out"
    out.mkdir()
    keep = part.rename(work / "kept.stp")
    try:
        (work / "a.stp").symlink_to(keep)
        part.symlink_to("a.stp")
    except OSError:
        pytest.skip("links need a permission here")
    assert step.read_step(main).shape.volume == pytest.approx(27, rel=1e-6)
    looked = []
    for name in ("stat", "lstat"):
        real = getattr(os, name)
        monkeypatch.setattr(os, name, lambda p, *a, real=real, **k: (looked.append(str(p)), real(p, *a, **k))[1])
    for target in (out / "far.stp", Path("../out/far.stp")):
        (work / "a.stp").unlink()
        (work / "a.stp").symlink_to(target)
        looked.clear()
        with pytest.raises(ValueError, match="link to another place"):
            step.read_step(main)
        assert not [p for p in looked if "far.stp" in p]
