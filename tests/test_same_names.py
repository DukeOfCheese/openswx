"""Documents with one name: an assembly named like a part (or a subassembly) in it, and two parts from different
folders. Every open document keeps its tab, an assembly never shows itself as its own component, and files keep the
names they were given. Volumes are checked against the boxes the parts are made of."""
import json
from pathlib import Path

import pytest

from openswx import session as S


def _box(name, depth=5.0):
    """A 20 x 10 x depth box as a new part."""
    S.call("new_part", {"name": name})
    S.call("create_sketch", {"plane": "Front"})
    S.call("sketch_rectangle", {"sketch": "Sketch1", "corner1": [0, 0], "corner2": [20, 10]})
    S.call("extrude", {"sketch": "Sketch1", "depth": depth})
    return S.APP.active_doc


def _deepen(depth):
    f = next(f["name"] for f in S.APP.doc.features if f["type"] == "extrude")
    S.call("edit_feature", {"name": f, "params": {"depth": depth}})


def _assembly(name, *sources):
    S.call("new_assembly", {"name": name})
    for i, s in enumerate(sources):
        S.call("insert_component", {"source": s, "position": [50 * i, 0, 0]})
    return S.APP.asm


def _save(path):
    return S.call("save_part", {"path": str(path)})["saved"]


def _open(path):
    S.call("open_part", {"path": str(path)})
    return S.APP.active_doc


def _close_all():
    for name in list(S.APP.documents):
        S.call("close_document", {"name": name})


def _volume(doc=None):
    if doc is not None:
        S.call("activate_document", {"name": _tab(doc)})
    return S.call("get_model", {})["volume_mm3"]


def _tabs_agree():
    """The page finds the active document's tab by the name in its summary."""
    for n, d in S.APP.documents.items():
        assert d.summary()["name"] == n
    assert S.APP.active in S.APP.documents


def _tab(doc):
    return next(n for n, d in S.APP.documents.items() if d is doc)


def _files(folder):
    return sorted(p.name for p in Path(folder).iterdir())


def test_save_an_assembly_under_the_name_of_its_open_part(tmp_path):
    part = _box("Bracket")
    asm = _assembly("Asm", "Bracket")
    _save(tmp_path / "Bracket.oswasm")
    assert _files(tmp_path) == ["Bracket.oswasm", "Bracket.oswprt"]
    assert S.APP.documents["Bracket"] is part and S.APP.active_doc is asm and len(S.APP.documents) == 2
    _tabs_agree()
    assert _volume() == pytest.approx(20 * 10 * 5)
    S.call("activate_document", {"name": "Bracket"})
    _deepen(8)
    assert _volume(asm) == pytest.approx(20 * 10 * 8)  # (still follows its part)
    name = asm.name
    S.call("save_part", {})
    assert asm.name == name and _files(tmp_path) == ["Bracket.oswasm", "Bracket.oswprt"]
    _tabs_agree()
    _close_all()
    assert _volume(_open(tmp_path / "Bracket.oswasm")) == pytest.approx(20 * 10 * 8)
    assert S.APP.active == "Bracket"


def test_insert_a_part_file_into_a_new_assembly_of_its_name(tmp_path):
    _box("Bracket")
    _save(tmp_path / "Bracket.oswprt")
    _close_all()
    asm = _assembly("Bracket", str(tmp_path / "Bracket.oswprt"))
    part = _open(tmp_path / "Bracket.oswprt")
    assert any(d is asm for d in S.APP.documents.values()) and part is not asm
    _tabs_agree()
    assert _volume(asm) == pytest.approx(20 * 10 * 5)
    _save(tmp_path / "Bracket.oswasm")
    assert _files(tmp_path) == ["Bracket.oswasm", "Bracket.oswprt"]


def test_a_new_assembly_takes_no_open_documents_place():
    part = _box("Bracket")
    asm = _assembly("Bracket", "Bracket")
    assert S.APP.documents["Bracket"] is part and S.APP.active_doc is asm
    _tabs_agree()
    assert _volume() == pytest.approx(20 * 10 * 5)
    S.APP._doc_counter = 6
    seven = _box("Assem8")
    S.APP._doc_counter = 7
    S.call("new_assembly", {})
    assert S.APP.documents["Assem8"] is seven


def test_unsaved_edits_in_the_part_survive(tmp_path):
    part = _box("Bracket")
    _save(tmp_path / "Bracket.oswprt")
    asm = _assembly("Asm", "Bracket")
    _save(tmp_path / "Bracket.oswasm")
    S.call("activate_document", {"name": "Bracket"})
    _deepen(9)
    assert part.dirty
    S.call("close_document", {"name": next(n for n, d in S.APP.documents.items() if d is asm)})
    _open(tmp_path / "Bracket.oswasm")
    assert S.APP.documents["Bracket"] is part and part.dirty
    assert _volume(part) == pytest.approx(20 * 10 * 9)
    other = _open(tmp_path / "Bracket.oswprt")  # (its file again: its tab, not the file without the edits)
    assert other is part and part.dirty and len(S.APP.documents) == 2


@pytest.mark.parametrize("order", [("oswprt", "oswasm"), ("oswasm", "oswprt")])
def test_both_reopen_in_either_order(tmp_path, order):
    _box("Bracket")
    _assembly("Asm", "Bracket")
    _save(tmp_path / "Bracket.oswasm")
    _close_all()
    docs = {ext: _open(tmp_path / f"Bracket.{ext}") for ext in order}
    _tabs_agree()
    S.call("activate_document", {"name": _tab(docs["oswprt"])})
    _deepen(7)
    assert _volume(docs["oswasm"]) == pytest.approx(20 * 10 * 7)
    S.call("save_part", {})
    assert _files(tmp_path) == ["Bracket.oswasm", "Bracket.oswprt"]
    _tabs_agree()
    _close_all()
    assert _volume(_open(tmp_path / "Bracket.oswprt")) == pytest.approx(20 * 10 * 7)
    assert S.APP.active == "Bracket"  # (the number was the tab's, not the file's)


def test_open_part_and_edit_in_context_from_the_assembly_of_that_name(tmp_path):
    _box("Bracket")
    _assembly("Asm", "Bracket")
    _save(tmp_path / "Bracket.oswasm")
    _close_all()
    asm = _open(tmp_path / "Bracket.oswasm")
    S.call("open_component", {"component": "Bracket-1"})
    assert S.APP.doc.path and Path(S.APP.doc.path).samefile(tmp_path / "Bracket.oswprt")
    _deepen(6)
    assert _volume(asm) == pytest.approx(20 * 10 * 6)
    _close_all()
    asm = _open(tmp_path / "Bracket.oswasm")
    S.call("edit_in_context", {"component": "Bracket-1"})
    assert S.APP.active_doc is not asm and any(d is asm for d in S.APP.documents.values())
    _deepen(4)
    S.call("return_to_assembly", {})
    assert S.APP.active_doc is asm and _volume() == pytest.approx(20 * 10 * 4)
    S.call("save_part", {})  # (the edit goes into the part's own file, not one with another name)
    assert _files(tmp_path) == ["Bracket.oswasm", "Bracket.oswprt"]
    _close_all()
    assert _volume(_open(tmp_path / "Bracket.oswprt")) == pytest.approx(20 * 10 * 4)


def test_a_nested_subassembly_named_like_the_top(tmp_path):
    (tmp_path / "sub").mkdir()
    _box("Plate")
    _assembly("Frame", "Plate")
    _save(tmp_path / "sub" / "Frame.oswasm")
    _assembly("Mid", "Frame")
    _save(tmp_path / "Mid.oswasm")
    _assembly("Top", "Mid")
    _save(tmp_path / "Frame.oswasm")  # (Frame holds Mid, which holds another Frame)
    assert len(S.APP.documents) == 4
    _tabs_agree()
    assert _volume() == pytest.approx(20 * 10 * 5)
    _close_all()
    assert _volume(_open(tmp_path / "Frame.oswasm")) == pytest.approx(20 * 10 * 5)
    sub = _open(tmp_path / "sub" / "Frame.oswasm")
    assert _volume(sub) == pytest.approx(20 * 10 * 5) and len(S.APP.documents) == 2
    assert _volume(next(d for d in S.APP.documents.values() if d is not sub)) == pytest.approx(20 * 10 * 5)


def test_an_assembly_never_goes_into_itself(tmp_path):
    _box("Plate")
    a = _assembly("A", "Plate")
    _save(tmp_path / "A.oswasm")
    _assembly("B", "A")
    _assembly("C", "B")
    S.call("activate_document", {"name": "A"})
    for source in ("A", "B", "C", str(tmp_path / "A.oswasm")):
        with pytest.raises(S.CommandError, match="cannot contain itself"):
            S.call("insert_component", {"source": source})
    for source in ("A", "B", "C"):
        with pytest.raises(S.CommandError, match="cannot contain itself"):
            S.call("replace_component", {"name": "Plate-1", "source": source})
    assert len(a.components) == 1 and _volume(a) == pytest.approx(20 * 10 * 5)


@pytest.mark.parametrize("links", [{"A": "A"}, {"A": "B", "B": "A"}])
def test_a_loop_of_links_shows_the_stored_copies(tmp_path, links):
    """Links that lead back to their own assembly, however they came about: nothing recurses."""
    _box("Plate")
    _assembly("Sub", "Plate")
    docs = {n: _assembly(n, "Sub") for n in links}
    for n, to in links.items():
        docs[n].components[0].link = to
    S.call("close_document", {"name": "Sub"})
    for n, d in docs.items():
        assert _volume(d) == pytest.approx(20 * 10 * 5)
        assert S.call("get_mass_properties", {})["volume"] == pytest.approx(20 * 10 * 5)
        S.call("get_mesh", {})
        S.call("pack_and_go", {"folder": str(tmp_path / f"packed-{n}")})
        packed = json.loads((tmp_path / f"packed-{n}" / f"{n}.oswasm").read_text(encoding="utf-8"))
        assert packed["components"][0].get("file") is None
    S.call("activate_document", {"name": "A"})
    _save(tmp_path / "A.oswasm")
    _close_all()
    assert _volume(_open(tmp_path / "A.oswasm")) == pytest.approx(20 * 10 * 5)


def test_a_file_saved_with_a_link_to_its_own_name_opens(tmp_path):
    _box("Plate")
    _assembly("Sub", "Plate")
    _assembly("Top", "Sub")
    _save(tmp_path / "Top.oswasm")
    data = json.loads((tmp_path / "Top.oswasm").read_text(encoding="utf-8"))
    data["name"] = data["components"][0]["link"] = "Bracket"
    data["components"][0].pop("file")
    (tmp_path / "Bracket.oswasm").write_text(json.dumps(data), encoding="utf-8")
    _close_all()
    _open(tmp_path / "Bracket.oswasm")
    assert S.APP.active == "Bracket" and _volume() == pytest.approx(20 * 10 * 5)


def test_two_parts_with_one_name(tmp_path):
    for folder, depth in (("one", 5), ("two", 8)):
        (tmp_path / folder).mkdir()
        _box("Plate", depth)
        _save(tmp_path / folder / "Plate.oswprt")
        _assembly(f"Asm {folder}", "Plate")
        _save(tmp_path / folder / f"Asm {folder}.oswasm")
        _close_all()
    one = _open(tmp_path / "one" / "Plate.oswprt")
    _deepen(6)  # (not saved)
    asm = _open(tmp_path / "two" / "Asm two.oswasm")
    assert _volume(asm) == pytest.approx(20 * 10 * 8)  # (its own Plate, not the open one of that name)
    two = _open(tmp_path / "two" / "Plate.oswprt")
    assert sorted(S.APP.documents) == ["Asm two", "Plate", "Plate (2)"]
    _tabs_agree()
    assert _volume(one) == pytest.approx(20 * 10 * 6) and one.dirty
    S.call("activate_document", {"name": _tab(two)})
    _deepen(9)
    assert _volume(asm) == pytest.approx(20 * 10 * 9)
    S.call("save_part", {})  # (saves the part it follows to the part's own file)
    _tabs_agree()
    _close_all()
    assert _volume(_open(tmp_path / "one" / "Plate.oswprt")) == pytest.approx(20 * 10 * 5)
    _close_all()
    assert _volume(_open(tmp_path / "two" / "Plate.oswprt")) == pytest.approx(20 * 10 * 9)


def test_save_as_the_name_of_another_open_part(tmp_path):
    (tmp_path / "other").mkdir()
    first = _box("Plate")
    _save(tmp_path / "Plate.oswprt")
    second = _box("Cover", 8)
    _save(tmp_path / "other" / "Plate.oswprt")
    assert S.APP.documents["Plate"] is first and S.APP.active_doc is second
    _tabs_agree()
    with pytest.raises(S.CommandError, match="open in another tab"):  # (first's own file: first would lose it)
        _save(tmp_path / "Plate.oswprt")
    _close_all()
    assert _volume(_open(tmp_path / "Plate.oswprt")) == pytest.approx(20 * 10 * 5)


def test_saving_an_assembly_with_two_parts_of_one_name(tmp_path):
    """A part in a second tab of one name is saved to its own file, and its tab keeps its name."""
    for folder, depth in (("one", 5), ("two", 8)):
        (tmp_path / folder).mkdir()
        _box("Plate", depth)
        _save(tmp_path / folder / "Plate.oswprt")
        _close_all()
    _open(tmp_path / "one" / "Plate.oswprt")
    _deepen(6)
    _open(tmp_path / "two" / "Plate.oswprt")
    _deepen(9)
    _assembly("Asm", "Plate (2)", "Plate")
    _save(tmp_path / "Asm.oswasm")
    _tabs_agree()
    assert not any(d.dirty for d in S.APP.documents.values())
    _close_all()
    assert _volume(_open(tmp_path / "Asm.oswasm")) == pytest.approx(20 * 10 * (6 + 9))
    assert _volume(_open(tmp_path / "one" / "Plate.oswprt")) == pytest.approx(20 * 10 * 6)


def test_a_second_defeature_keeps_the_first():
    part = _box("Plate")
    S.call("defeature", {})
    first = S.APP.active_doc
    S.call("activate_document", {"name": part.name})
    S.call("defeature", {})
    assert any(d is first for d in S.APP.documents.values()) and S.APP.active_doc is not first
    _tabs_agree()


def test_a_file_renamed_under_a_numbered_tab_renames_the_tab(tmp_path):
    from openswx.commands.files import _follow_local, _open_under
    _box("Bracket")
    asm = _assembly("Asm", "Bracket")
    old, new = Path(_save(tmp_path / "Bracket.oswasm")).resolve(), (tmp_path / "Frame.oswasm").resolve()
    assert len(S.APP.documents) == 2 and _tab(asm) == "Bracket (2)"
    found = _open_under(old)
    old.rename(new)
    _follow_local(found, old, new)
    assert asm.name == "Frame" and S.APP.documents["Frame"] is asm and Path(asm.path) == new
    _tabs_agree()


# ---------------------------------------------------------------- saving over a component's file

def _two(tmp_path, same="Plate"):
    """one/Plate.oswprt (5 deep) and two/Plate.oswprt (8 deep), closed."""
    out = []
    for folder, depth in (("one", 5), ("two", 8)):
        (tmp_path / folder).mkdir()
        _box(same, depth)
        out.append(Path(_save(tmp_path / folder / f"{same}.oswprt")))
        _close_all()
    return out


def _refuses(path, names):
    with pytest.raises(S.CommandError, match=names):
        _save(path)


@pytest.mark.parametrize("deep", [False, True])
def test_an_assembly_is_not_saved_over_a_subassembly_it_is_about_to_write(tmp_path, deep):
    _box("Plate")
    _assembly("Frame", "Plate")
    top = _assembly("Mid", "Frame") if deep else None
    top = _assembly("Asm", "Mid" if deep else "Frame")
    for name in ("Frame.oswasm", "frame.OSWASM", "x/../Frame"):
        _refuses(tmp_path / name, "Frame.*component of this assembly")
    assert _files(tmp_path) == [] and top.path is None
    _save(tmp_path / "Asm.oswasm")
    assert {"Asm.oswasm", "Frame.oswasm", "Plate.oswprt"} <= set(_files(tmp_path))


@pytest.mark.parametrize("deep", [False, True])
def test_an_assembly_is_not_saved_over_a_closed_subassembly_in_it(tmp_path, deep):
    _box("Plate")
    _assembly("Frame", "Plate")
    _save(tmp_path / "Frame.oswasm")
    source = tmp_path / "Frame.oswasm"
    if deep:
        _assembly("Mid", "Frame")
        source = _save(tmp_path / "Mid.oswasm")
    _close_all()
    before = (tmp_path / "Frame.oswasm").read_bytes()
    _assembly("Asm", str(source))
    for name in ("Frame.oswasm", "FRAME.oswasm", "x/../Frame.oswasm"):
        _refuses(tmp_path / name, "component of this assembly")
    assert (tmp_path / "Frame.oswasm").read_bytes() == before


def test_two_new_subassemblies_of_one_name_are_not_saved_over_each_other(tmp_path):
    _box("Plate")
    _assembly("Frame", "Plate")
    first = S.APP.active
    _assembly("Frame", "Plate")
    second = S.APP.active
    _assembly("Asm", first, second)
    _refuses(tmp_path / "Asm.oswasm", "both be saved as Frame.oswasm")
    assert _files(tmp_path) == []


# ---------------------------------------------------------------- the number is only the tab's

def test_the_tabs_number_is_written_nowhere(tmp_path):
    _box("Bracket")
    _save(tmp_path / "Bracket.oswprt")
    asm = _assembly("Bracket", "Bracket")
    _assembly("Top", _tab(asm))
    _save(tmp_path / "Top.oswasm")
    assert _files(tmp_path) == ["Bracket.oswasm", "Bracket.oswprt", "Top.oswasm"]
    assert S.APP.asm.components[0].name == "Bracket-1"
    for f in tmp_path.iterdir():
        assert "(2)" not in f.read_text(encoding="utf-8"), f.name


def test_the_number_is_in_no_autosaved_or_recovered_file(tmp_path):
    from openswx.system import autosave, recovery
    one, two = _two(tmp_path)
    _open(one)
    part = _open(two)
    _deepen(9)
    assert b"(2)" not in autosave._dump(part)
    _assembly("Asm", _tab(part))
    recovery.save_now(S.APP)
    for f in recovery.session_dir().glob("*.osw*"):
        assert "(2)" not in f.read_text(encoding="utf-8"), f.name
    names = [json.loads(f.read_text(encoding="utf-8"))["name"] for f in recovery.session_dir().glob("*.json")]
    assert "Plate" in names and "Plate (2)" not in names


def test_a_part_really_called_with_a_number_keeps_its_name(tmp_path):
    _box("Plate (2)", 7)
    _assembly("Asm", "Plate (2)")
    _save(tmp_path / "Asm.oswasm")
    assert "Plate (2).oswprt" in _files(tmp_path)
    _close_all()
    asm = _open(tmp_path / "Asm.oswasm")
    assert asm.components[0].link == "Plate (2)"
    part = _open(tmp_path / "Plate (2).oswprt")
    assert part.name == "Plate (2)" and S.APP.active == "Plate (2)"
    _deepen(9)
    assert _volume(asm) == pytest.approx(20 * 10 * 9)
    assert S.call("assembly_bom", {})["bom"][0]["part_number"] == "Plate (2)"


def test_stored_links_are_followed_in_a_later_session(tmp_path):
    """Sub is saved while its Plate is in a numbered tab; a top holding Sub (closed) shows an edited Plate."""
    _box("Plate")
    _assembly("Sub", "Plate")
    _save(tmp_path / "Sub.oswasm")
    _assembly("Top", "Sub")
    _save(tmp_path / "Top.oswasm")
    _close_all()
    (tmp_path / "other").mkdir()
    _box("Plate", 1)
    _save(tmp_path / "other" / "Plate.oswprt")
    plate = _open(tmp_path / "Plate.oswprt")
    sub = _open(tmp_path / "Sub.oswasm")
    S.call("activate_document", {"name": _tab(plate)})
    _deepen(6)
    assert _volume(sub) == pytest.approx(20 * 10 * 6)
    S.call("save_part", {})
    assert json.loads((tmp_path / "Sub.oswasm").read_text(encoding="utf-8"))["components"][0]["link"] == "Plate"
    _close_all()
    _open(tmp_path / "Plate.oswprt")
    _deepen(9)
    top = _open(tmp_path / "Top.oswasm")
    assert _volume(top) == pytest.approx(20 * 10 * 9)
    _close_all()
    top = _open(tmp_path / "Top.oswasm")  # (and with the part opened after it)
    assert _volume(top) == pytest.approx(20 * 10 * 6)
    _open(tmp_path / "Plate.oswprt")
    _deepen(4)
    assert _volume(top) == pytest.approx(20 * 10 * 4)


def test_a_part_deep_in_an_assembly_of_its_name_is_followed(tmp_path):
    _box("Plate")
    _assembly("Sub", "Plate")
    _assembly("Asm", "Sub")
    _save(tmp_path / "Plate.oswasm")
    _close_all()
    top = _open(tmp_path / "Plate.oswasm")
    assert _volume(top) == pytest.approx(20 * 10 * 5)
    _open(tmp_path / "Plate.oswprt")
    _deepen(9)
    assert _volume(top) == pytest.approx(20 * 10 * 9)


def test_bom_names_and_pack_and_go_of_two_parts_of_one_name(tmp_path):
    one, two = _two(tmp_path)
    _open(one)
    _open(two)
    asm = _assembly("Asm", *list(S.APP.documents))
    assert [c.name for c in asm.components] == ["Plate-1", "Plate-2"]
    for _ in range(2):  # (with the parts open, then closed)
        rows = S.call("assembly_bom", {})["bom"]
        assert [(r["part_number"], r["qty"]) for r in rows] == [("Plate", 1), ("Plate", 1)]
        assert len({r["part"] for r in rows}) == 2
        _save(tmp_path / "Asm.oswasm")
        _close_all()
        asm = _open(tmp_path / "Asm.oswasm")
    _open(one)
    _open(two)
    S.call("activate_document", {"name": "Asm"})
    S.call("pack_and_go", {"folder": str(tmp_path / "packed")})
    names = [p.name for p in (tmp_path / "packed").rglob("*.osw*")]
    assert sorted(names) == ["Asm.oswasm", "Plate.oswprt", "Plate.oswprt"]
    _close_all()
    for p in (one, two):
        p.unlink()
    assert _volume(_open(tmp_path / "packed" / "Asm.oswasm")) == pytest.approx(20 * 10 * (5 + 8))


def test_pack_and_go_of_an_assembly_named_like_its_part_uses_the_plain_names(tmp_path):
    _box("Bracket")
    _assembly("Asm", "Bracket")
    _save(tmp_path / "Bracket.oswasm")
    S.call("pack_and_go", {"folder": str(tmp_path / "packed")})
    assert _files(tmp_path / "packed") == ["Bracket.oswasm", "Bracket.oswprt"]


def test_suggested_file_names_and_titles_have_no_number(tmp_path):
    from openswx.drawing.drawing_more import title_fields
    from openswx.shell.desktop import DesktopApi
    _box("Bracket")
    asm = _assembly("Bracket", "Bracket")
    assert S.APP.active == "Bracket (2)"
    offered = []
    api = DesktopApi.__new__(DesktopApi)
    api._dialog = lambda kind, name, types: offered.append(name)
    api.save_as()
    api.export("step")
    assert offered == ["Bracket.oswasm", "Bracket.step"]
    assert asm.summary()["title"] == "Bracket"  # (what the page suggests)
    assert "(2)" not in json.dumps(title_fields(asm, {}, None, "1:1", "third"))


# ---------------------------------------------------------------- another document of the same name

@pytest.mark.parametrize("other_first", [False, True])
def test_an_unrelated_open_part_is_not_followed(tmp_path, other_first):
    one, two = _two(tmp_path)
    _assembly("Asm", str(two))
    asm_file = _save(tmp_path / "Asm.oswasm")
    _close_all()
    data = json.loads(Path(asm_file).read_text(encoding="utf-8"))
    data["components"][0]["link"] = "Plate"  # (as when it was inserted from its tab)
    Path(asm_file).write_text(json.dumps(data), encoding="utf-8")
    if other_first:
        other, asm = _open(one), _open(asm_file)
    else:
        asm, other = _open(asm_file), _open(one)
    S.call("activate_document", {"name": _tab(other)})
    _deepen(3)
    assert _volume(asm) == pytest.approx(20 * 10 * 8)
    S.call("move_component", {"name": "Plate-1", "position": [1, 0, 0]})
    _save(asm_file)
    assert json.loads(Path(asm_file).read_text(encoding="utf-8"))["components"][0]["file"] == "two/Plate.oswprt"
    assert other.dirty
    _close_all()
    assert _volume(_open(asm_file)) == pytest.approx(20 * 10 * 8)


@pytest.mark.parametrize("saved", [True, False])
def test_a_new_part_of_a_components_name_is_not_followed(tmp_path, saved):
    _box("Plate", 8)
    asm = _assembly("Asm", "Plate")
    if saved:
        _save(tmp_path / "Asm.oswasm")
    S.call("close_document", {"name": "Plate"})
    _box("Plate", 2)
    assert _volume(asm) == pytest.approx(20 * 10 * 8)
    _save(tmp_path / "Asm.oswasm")
    _close_all()
    assert _volume(_open(tmp_path / "Asm.oswasm")) == pytest.approx(20 * 10 * 8)


def test_a_moved_part_is_still_followed_by_its_name(tmp_path):
    (tmp_path / "new").mkdir()
    _box("Plate")
    _assembly("Asm", "Plate")
    _save(tmp_path / "Asm.oswasm")
    _close_all()
    (tmp_path / "Plate.oswprt").rename(tmp_path / "new" / "Plate.oswprt")
    asm = _open(tmp_path / "Asm.oswasm")
    _open(tmp_path / "new" / "Plate.oswprt")
    _deepen(9)
    assert _volume(asm) == pytest.approx(20 * 10 * 9)
    S.call("save_part", {})
    _close_all()
    assert _volume(_open(tmp_path / "Asm.oswasm")) == pytest.approx(20 * 10 * 9)


def test_a_part_saved_as_in_another_folder_is_still_followed(tmp_path):
    (tmp_path / "new").mkdir()
    part = _box("Plate")
    asm = _assembly("Asm", "Plate")
    _save(tmp_path / "Asm.oswasm")
    S.call("activate_document", {"name": _tab(part)})
    _save(tmp_path / "new" / "Plate.oswprt")
    _deepen(9)
    assert _volume(asm) == pytest.approx(20 * 10 * 9)
    S.call("save_part", {})
    _close_all()
    assert _volume(_open(tmp_path / "Asm.oswasm")) == pytest.approx(20 * 10 * 9)


def test_a_project_folder_moved_in_the_file_browser_is_still_followed(tmp_path):
    from openswx.commands.files import _follow_local, _open_under
    old, new = (tmp_path / "old").resolve(), (tmp_path / "new").resolve()
    old.mkdir()
    part = _box("Plate")
    asm = _assembly("Asm", "Plate")
    _save(old / "Asm.oswasm")
    found = _open_under(old)
    old.rename(new)
    _follow_local(found, old, new)
    S.call("activate_document", {"name": _tab(part)})
    _deepen(9)
    assert _volume(asm) == pytest.approx(20 * 10 * 9)
    S.call("save_part", {})
    _close_all()
    assert _volume(_open(new / "Asm.oswasm")) == pytest.approx(20 * 10 * 9)


@pytest.mark.parametrize("is_open", [False, True])
def test_an_assembly_holding_another_of_the_name_can_be_inserted(tmp_path, is_open):
    _box("Plate")
    _assembly("Assem1", "Plate")
    _save(tmp_path / "Assem1.oswasm")
    _assembly("Mid", "Assem1")
    _save(tmp_path / "Mid.oswasm")
    _assembly("Frame", "Mid")
    _save(tmp_path / "Frame.oswasm")
    _close_all()
    if is_open:
        _open(tmp_path / "Frame.oswasm")
    S.call("new_assembly", {"name": "Assem1"})
    S.call("insert_component", {"source": "Frame" if is_open else str(tmp_path / "Frame.oswasm")})
    assert _volume() == pytest.approx(20 * 10 * 5)


@pytest.mark.parametrize("inner_open", [False, True])
def test_an_assembly_that_holds_this_one_by_its_file_is_refused(tmp_path, inner_open):
    _box("Plate")
    _assembly("A", "Plate")
    _save(tmp_path / "A.oswasm")
    _assembly("B", "A")
    _save(tmp_path / "B.oswasm")
    _assembly("C", "B")
    _save(tmp_path / "C.oswasm")
    _close_all()
    if inner_open:
        _open(tmp_path / "B.oswasm")
    _open(tmp_path / "A.oswasm")
    for f in ("B.oswasm", "C.oswasm"):
        with pytest.raises(S.CommandError, match="cannot contain itself"):
            S.call("insert_component", {"source": str(tmp_path / f)})


def test_a_copy_is_not_saved_over_a_file_open_in_another_tab(tmp_path):
    import os
    import stat
    _box("A", 5)
    a = Path(_save(tmp_path / "A.oswprt"))
    _box("B", 7)
    b = Path(_save(tmp_path / "B.oswprt"))
    _close_all()
    os.chmod(a, stat.S_IREAD)
    try:
        _open(b)
        doc = _open(a)
        if doc.view_only is None:
            pytest.skip("this user can write read-only files")
        before = b.read_bytes()
        _refuses(b, "open in another tab")
        assert b.read_bytes() == before
        assert _save(tmp_path / "A copy.oswprt")
    finally:
        os.chmod(a, stat.S_IREAD | stat.S_IWRITE)


def test_a_view_only_assembly_is_not_copied_over_its_component(tmp_path):
    _box("Plate")
    _assembly("Frame", "Plate")
    _save(tmp_path / "Frame.oswasm")
    asm = _assembly("Asm", "Frame")
    _save(tmp_path / "Asm.oswasm")
    S.call("close_document", {"name": "Frame"})
    S.call("activate_document", {"name": "Asm"})
    asm.view_only = {"reason": "read_only_file", "message": "read only"}
    _refuses(tmp_path / "Frame.oswasm", "component of this assembly")


def test_a_part_closed_before_the_assembly_is_saved_is_followed_when_opened_again(tmp_path):
    (tmp_path / "other").mkdir()
    _box("Plate")
    plate = _save(tmp_path / "Plate.oswprt")
    asm = _assembly("Asm", "Plate")
    S.call("close_document", {"name": "Plate"})
    _box("Plate", 2)
    _save(tmp_path / "other" / "Plate.oswprt")
    assert _volume(asm) == pytest.approx(20 * 10 * 5)
    _open(plate)
    _deepen(9)
    assert _volume(asm) == pytest.approx(20 * 10 * 9)


def test_a_local_copy_of_a_cloud_part_is_not_saved_over_an_open_file(tmp_path):
    from types import SimpleNamespace
    _box("B", 7)
    b = Path(_save(tmp_path / "B.oswprt"))
    before = b.read_bytes()
    _box("A", 5)._collab = SimpleNamespace(closed=False)  # (all save_part asks of a cloud document here)
    with pytest.raises(S.CommandError, match="open in another tab"):
        S.call("save_part", {"path": str(b)})
    assert b.read_bytes() == before


# ---------------------------------------------------------------- documents with names of their own, as before

def _bom(asm=None):
    if asm is not None:
        S.call("activate_document", {"name": _tab(asm)})
    return [(r["part"], r["part_number"], r["qty"]) for r in S.call("assembly_bom", {})["bom"]]


def test_the_bom_keeps_the_name_of_a_part_closed_without_saving(tmp_path):
    _box("Plate", 5)
    asm = _assembly("Asm", "Plate", "Plate")
    _box("Cover", 2)
    S.call("activate_document", {"name": "Asm"})
    S.call("replace_component", {"name": "Plate-1", "source": "Cover"})
    want = [("Cover", "Cover", 1), ("Plate", "Plate", 1)]
    assert _bom(asm) == want
    S.call("close_document", {"name": "Cover"})
    assert _bom(asm) == want
    _box("Cover", 9)  # (another part of that name, saved or not, is not the one that was closed)
    assert _bom(asm) == want and _volume(asm) == pytest.approx(20 * 10 * (2 + 5))
    _save(tmp_path / "Asm.oswasm")
    _close_all()
    _box("Cover", 9)
    asm = _open(tmp_path / "Asm.oswasm")
    assert _bom(asm) == want and _volume(asm) == pytest.approx(20 * 10 * (2 + 5))


def test_renamed_instances_of_a_closed_part_stay_in_one_bom_row():
    _box("P")
    asm = _assembly("Asm", "P", "P")
    asm.component("P-1").name = "Left-1"
    asm.component("P-2").name = "Right-1"
    S.call("close_document", {"name": "P"})
    assert _bom(asm) == [("P", "P", 2)]


def test_new_documents_go_to_the_folder_of_the_assembly_that_holds_them(tmp_path):
    for f in ("s", "t"):
        (tmp_path / f).mkdir()
    _box("P")
    _save(tmp_path / "P.oswprt")
    sub = _assembly("Sub", "P")
    _save(tmp_path / "s" / "Sub.oswasm")
    _assembly("Frame", "P")
    S.call("activate_document", {"name": "Sub"})
    S.call("insert_component", {"source": "Frame"})
    _assembly("Top", "Sub")
    _save(tmp_path / "t" / "Frame.oswasm")  # (the new Frame goes beside Sub)
    assert _files(tmp_path / "s") == ["Frame.oswasm", "Sub.oswasm"] and _files(tmp_path / "t") == ["Frame.oswasm"]
    assert sub.components[1].file and _volume() == pytest.approx(20 * 10 * 10)


def test_new_documents_of_one_name_in_two_folders_are_both_saved(tmp_path):
    for f in ("s", "t"):
        (tmp_path / f).mkdir()
    _box("P")
    _save(tmp_path / "P.oswprt")
    sub = _assembly("Sub", "P")
    _save(tmp_path / "s" / "Sub.oswasm")
    _assembly("Bolt", "P")
    first = S.APP.active
    S.call("activate_document", {"name": _tab(sub)})
    S.call("insert_component", {"source": first})
    _assembly("Bolt", "P", "P")
    _assembly("Top", "Sub", S.APP.active)
    _save(tmp_path / "t" / "Top.oswasm")
    assert _files(tmp_path / "s") == ["Bolt.oswasm", "Sub.oswasm"]
    assert _files(tmp_path / "t") == ["Bolt.oswasm", "Top.oswasm"]
    _close_all()
    assert _volume(_open(tmp_path / "t" / "Top.oswasm")) == pytest.approx(20 * 10 * 5 * 4)


@pytest.mark.parametrize("saved", [True, False])
def test_every_instance_shows_an_edit_in_context_of_a_part_without_its_file(tmp_path, saved):
    _box("P")
    asm = _assembly("Asm", "P", "P")
    if saved:
        _save(tmp_path / "Asm.oswasm")
        _close_all()
        (tmp_path / "P.oswprt").unlink()
        asm = _open(tmp_path / "Asm.oswasm")
    else:
        S.call("close_document", {"name": "P"})
    S.call("activate_document", {"name": "Asm"})
    S.call("edit_in_context", {"component": "P-1"})
    _deepen(7)
    S.call("return_to_assembly", {})
    assert _volume(asm) == pytest.approx(20 * 10 * 14) and _bom(asm) == [("P", "P", 2)]
    _save(tmp_path / "Asm.oswasm")
    _close_all()
    assert _volume(_open(tmp_path / "Asm.oswasm")) == pytest.approx(20 * 10 * 14)


def test_a_cloud_rename_reaches_the_tab_and_the_model(tmp_path):
    import threading
    from types import SimpleNamespace

    from openswx.files import cloud
    provider = next(c for c in vars(cloud).values() if isinstance(c, type) and hasattr(c, "_tab_fits"))
    part = _open(_saved_box(tmp_path, "P"))
    _box("Q")
    client = SimpleNamespace(closed=False, server="h", meta={"name": "P"}, doc=part, mu=threading.RLock(),
                             _write_meta=lambda: None)
    me = provider.__new__(provider)
    me.host, me._project, me._base = "h", lambda i: ({}, {}), lambda a, b: []
    old, cloud._clients = cloud._clients, lambda: {"i" * 32: client}
    try:
        me._follow({"id": "i" * 32, "name": "Q", "project_id": None, "folder_id": None}, {})
    finally:
        cloud._clients = old
    assert _tab(part) == "Q (2)" and part.summary()["name"] == "Q (2)" and part.name == "Q"


def _saved_box(tmp_path, name, depth=5.0):
    _box(name, depth)
    path = _save(tmp_path / f"{name}.oswprt")
    _close_all()
    return path


def test_a_shared_part_in_a_numbered_tab_is_known_by_its_tab():
    from types import SimpleNamespace

    from openswx.collab.doc import DocClient
    from openswx.core.document import PartDocument
    _box("P")
    part = PartDocument("P")
    S.APP.add_document(part)
    assert DocClient.tab_name(SimpleNamespace(doc=part)) == "P (2)"  # (what the page looks its tab up by)
    assert DocClient.part_name(SimpleNamespace(doc=part, meta={})) == "P"


@pytest.mark.parametrize("which", [0, 1])
@pytest.mark.parametrize("order", [1, -1])
def test_a_recovered_assembly_never_takes_the_other_part_of_the_name(tmp_path, monkeypatch, which, order):
    from openswx.core.document import PartDocument
    from openswx.system import recovery
    monkeypatch.setitem(recovery._state, "dir", tmp_path / "now")
    monkeypatch.setitem(recovery._state, "written", {})
    monkeypatch.setattr(recovery, "root", lambda: tmp_path)
    (tmp_path / "now").mkdir()
    data = _box("P", 3).to_dict()
    other = PartDocument("P")
    other.load_dict(data)
    S.APP.add_document(other)
    _deepen(8)
    asm = _assembly("Asm", list(S.APP.documents)[which])
    want = _volume(asm)
    assert want == pytest.approx(20 * 10 * (3, 8)[which])
    recovery.save_now(S.APP)
    (tmp_path / "now").rename(tmp_path / "99999999-1")
    (tmp_path / "99999999-1" / "alive").unlink()
    recovery._state["dir"] = None
    monkeypatch.setitem(recovery._state, "dir", tmp_path / "none")
    _close_all()
    for e in sorted(recovery.recovered(), key=lambda e: e["id"])[::order]:
        S.call("recover_document", {"id": e["id"]})
    asm = next(d for d in S.APP.documents.values() if getattr(d, "kind", "part") == "assembly")
    assert _volume(asm) == want


def test_opening_a_parts_file_keeps_its_bom_row(tmp_path):
    asm = _assembly("Asm", _saved_box(tmp_path, "P"))
    asm.components[0].name = "Base-1"
    assert _bom(asm) == [("Base", "Base", 1)]
    _open(tmp_path / "P.oswprt")
    assert _bom(asm) == [("Base", "Base", 1)]
    S.call("edit_in_context", {"component": "Base-1"})
    _deepen(6)
    S.call("return_to_assembly", {})
    assert _bom(asm) == [("Base", "Base", 1)] and _volume(asm) == pytest.approx(20 * 10 * 6)


def test_the_disk_is_not_asked_about_each_component_again(tmp_path, monkeypatch):
    import os
    n = 40
    _box("P")
    data = json.loads(Path(_save(tmp_path / "P.oswprt")).read_text(encoding="utf-8"))
    names = [f"P{i}" for i in range(n)]
    for name in names:
        (tmp_path / f"{name}.oswprt").write_text(json.dumps({**data, "name": name}), encoding="utf-8")
    _close_all()
    asm = _assembly("Asm", *[str(tmp_path / f"{x}.oswprt") for x in names])
    for c, name in zip(asm.components, names):
        c.link = name
    calls = []
    real_exists, real_path = os.path.exists, os.path.realpath
    monkeypatch.setattr(os.path, "exists", lambda p: calls.append(p) or real_exists(p))
    monkeypatch.setattr(os.path, "realpath", lambda p, **k: calls.append(p) or real_path(p, **k))
    _open(tmp_path / "P7.oswprt")
    assert len(calls) < n  # (a few for the file itself, none for each component)
    _close_all()
    asm = _assembly("Asm", str(tmp_path / "P.oswprt"))
    (tmp_path / "z").mkdir()
    (tmp_path / "P.oswprt").rename(tmp_path / "z" / "P.oswprt")
    asm.components[0].link = "P"
    _open(tmp_path / "z" / "P.oswprt")
    _volume(asm)
    calls.clear()
    for _ in range(3):
        asm.summary()
        asm.mesh()
    assert not calls


def test_edit_in_context_after_save_as_leaves_the_other_part_alone(tmp_path):
    """A part saved as Cover is another part from then on; the component still shows Part1, and edits a part of its
    own, not the file of Cover."""
    _box("P")
    asm = _assembly("Asm", "P")
    S.call("close_document", {"name": "P"})
    S.call("edit_in_context", {"component": "P-1"})
    cover = _save(tmp_path / "Cover.oswprt")
    S.call("activate_document", {"name": "Asm"})
    S.call("edit_in_context", {"component": "P-1"})
    _deepen(9)
    S.call("return_to_assembly", {})
    assert _volume(asm) == pytest.approx(20 * 10 * 9) and S.APP.documents["Cover"].body.volume == pytest.approx(20 * 10 * 5)
    _save(tmp_path / "Asm.oswasm")
    assert _files(tmp_path) == ["Asm.oswasm", "Cover.oswprt", "P.oswprt"]
    _close_all()
    assert _volume(_open(cover)) == pytest.approx(20 * 10 * 5)


def test_an_edit_in_context_reaches_every_assembly_that_showed_the_closed_part():
    _box("P")
    one, two = _assembly("One", "P"), _assembly("Two", "P")
    S.call("close_document", {"name": "P"})
    S.call("activate_document", {"name": "One"})
    S.call("edit_in_context", {"component": "P-1"})
    _deepen(9)
    assert _volume(one) == _volume(two) == pytest.approx(20 * 10 * 9)


def test_a_recovered_assembly_does_not_take_a_part_of_the_new_session(tmp_path, monkeypatch):
    from openswx.system import recovery
    _box("P", 3)
    data = _assembly("Asm", "P").file_dict()
    _close_all()
    (tmp_path / "Asm.oswasm").write_text(json.dumps(data), encoding="utf-8")
    monkeypatch.setattr(recovery, "recovered", lambda: [
        {"id": "x/Asm", "name": "Asm", "kind": "assembly", "path": None, "saved": 0.0, "file": str(tmp_path / "Asm.oswasm")}])
    monkeypatch.setattr(recovery, "discard", lambda rid=None: 1)
    _box("P", 9)
    S.call("recover_document", {"id": "x/Asm"})
    assert _volume() == pytest.approx(20 * 10 * 3)


# ------------------------------------------------- patterns, saving, undo and Save As after a part was closed

def _tab_of_file(path):
    return next(n for n, d in S.APP.documents.items() if d.path and Path(d.path) == Path(path).resolve())


def _do(doc, command, **args):
    S.call("activate_document", {"name": _tab(doc)})
    return S.call(command, args)


@pytest.mark.parametrize("saved", [True, False])
@pytest.mark.parametrize("copies", ["pattern", "mirror"])
def test_copies_of_a_closed_part_do_not_take_another_of_its_name(tmp_path, copies, saved):
    _box("Plate", 3)
    if saved:
        _save(tmp_path / "Plate.oswprt")
    asm = _assembly("Asm", "Plate")
    S.call("close_document", {"name": "Plate"})
    if copies == "pattern":
        _do(asm, "component_pattern", components=["Plate-1"], kind="linear", count=3, spacing=50.0)
    else:
        _do(asm, "mirror_components", components=["Plate-1"], plane="Right")
    n = 3 if copies == "pattern" else 2
    assert len(asm.components) == n
    _box("Plate", 7)
    assert _volume(asm) == pytest.approx(20 * 10 * 3 * n)
    assert _bom(asm) == [("Plate", "Plate", n)]


@pytest.mark.parametrize("opened", ["a", "ab", "ba"])
def test_a_part_closed_before_saving_keeps_its_file_in_the_assembly(tmp_path, opened):
    one, two = _two(tmp_path)  # (5 and 8 deep)
    _open(one)
    _open(two)
    asm = _assembly("Asm", *list(S.APP.documents))
    S.call("close_document", {"name": _tab_of_file(two)})
    S.call("activate_document", {"name": _tab(asm)})
    asm_file = _save(tmp_path / "Asm.oswasm")
    comps = json.loads(Path(asm_file).read_text(encoding="utf-8"))["components"]
    assert [(c["link"], c["file"], "closed" in c) for c in comps] == [
        ("Plate", "one/Plate.oswprt", False), ("Plate", "two/Plate.oswprt", False)]
    _close_all()
    asm = _open(asm_file)
    for which in opened:
        _open({"a": one, "b": two}[which])
        assert _volume(asm) == pytest.approx(20 * 10 * (5 + 8))
    if "b" in opened:
        S.call("activate_document", {"name": _tab_of_file(two)})
        _deepen(9)
        assert _volume(asm) == pytest.approx(20 * 10 * (5 + 9))
    _do(asm, "save_part")
    _close_all()
    _open(asm_file)
    comps = json.loads(Path(asm_file).read_text(encoding="utf-8"))["components"]
    assert [c["file"] for c in comps] == ["one/Plate.oswprt", "two/Plate.oswprt"]


def test_a_part_closed_in_a_subassembly_keeps_its_file(tmp_path):
    one, two = _two(tmp_path)
    _open(two)
    sub = _assembly("Sub", "Plate")
    S.call("close_document", {"name": "Plate"})
    _assembly("Top", _tab(sub))
    _save(tmp_path / "Top.oswasm")
    (tmp_path / "Sub.oswasm").unlink(missing_ok=True)  # (the copy in Top is then what is shown)
    _close_all()
    top = _open(tmp_path / "Top.oswasm")
    _open(one)
    assert _volume(top) == pytest.approx(20 * 10 * 8)
    _open(two)
    _deepen(9)
    assert _volume(top) == pytest.approx(20 * 10 * 9)


@pytest.mark.parametrize("saved", [True, False])
def test_undo_after_a_part_was_closed_does_not_take_another_of_its_name(tmp_path, saved):
    _box("Plate", 3)
    if saved:
        plate = _save(tmp_path / "Plate.oswprt")
    asm = _assembly("Asm", "Plate")
    _box("Pin", 1)
    _do(asm, "insert_component", source="Pin")
    S.call("close_document", {"name": "Plate"})
    _do(asm, "undo")
    other = _box("Plate", 5)
    assert _volume(asm) == pytest.approx(20 * 10 * 3)
    _do(asm, "redo")
    assert _volume(asm) == pytest.approx(20 * 10 * (3 + 1))
    _do(asm, "undo")
    assert _volume(asm) == pytest.approx(20 * 10 * 3)
    if saved:  # the component's own file is followed again
        S.call("close_document", {"name": _tab(other)})
        _open(plate)
        _deepen(7)
        assert _volume(asm) == pytest.approx(20 * 10 * 7)
        _do(asm, "redo")
        assert _volume(asm) == pytest.approx(20 * 10 * (7 + 1))


def test_several_undos_and_redos_around_closing_and_opening_again(tmp_path):
    one, two = _two(tmp_path)  # (5 and 8 deep)
    _open(one)
    _open(two)
    asm = _assembly("Asm", *list(S.APP.documents))
    _box("Pin", 1)
    _box("Peg", 2)
    _do(asm, "insert_component", source="Pin")
    S.call("close_document", {"name": _tab_of_file(two)})   # its tab was "Plate (2)"
    _do(asm, "insert_component", source="Peg")
    S.call("close_document", {"name": _tab_of_file(one)})
    _open(two)                                              # now "Plate"
    other = _box("Plate", 11)                               # now "Plate (2)"
    want = [5 + 8, 5 + 8 + 1, 5 + 8 + 1 + 2]
    for step in (1, 0, 1, 2, 1, 0):
        before = len(asm.components) - 2
        _do(asm, "undo" if step < before else "redo")
        assert _volume(asm) == pytest.approx(20 * 10 * want[step])
        assert [r[1:] for r in _bom(asm)][:2] == [("Plate", 1), ("Plate", 1)]
    S.call("activate_document", {"name": _tab_of_file(two)})
    _deepen(9)
    assert _volume(asm) == pytest.approx(20 * 10 * (5 + 9))
    S.call("close_document", {"name": _tab_of_file(two)})   # (as in its file: 8)
    _do(asm, "redo")
    assert _volume(asm) == pytest.approx(20 * 10 * (5 + 8 + 1))
    S.call("close_document", {"name": _tab(other)})
    _open(two)
    _deepen(9)
    _open(one)
    _deepen(6)
    _do(asm, "undo")
    assert _volume(asm) == pytest.approx(20 * 10 * (6 + 9))


def test_undo_finds_a_never_saved_part_edited_in_context_after_it_was_closed():
    _box("Plate", 3)
    asm = _assembly("Asm", "Plate")
    _box("Pin", 1)
    _do(asm, "insert_component", source="Pin")
    S.call("close_document", {"name": "Plate"})
    _box("Plate", 5)
    _do(asm, "edit_in_context", component="Plate-1")
    _deepen(4)
    S.call("return_to_assembly", {})
    assert _volume(asm) == pytest.approx(20 * 10 * (4 + 1))
    _do(asm, "undo")
    assert _volume(asm) == pytest.approx(20 * 10 * 4)


@pytest.mark.parametrize("other", [True, False])
def test_save_as_after_closing_and_opening_again_is_followed(tmp_path, other):
    one, two = _two(tmp_path)
    (tmp_path / "three").mkdir()
    if other:
        _open(one)
    _open(two)
    asm = _assembly("Asm", *list(S.APP.documents))
    S.call("close_document", {"name": _tab_of_file(two)})
    part = _open(two)
    _save(tmp_path / "three" / "Plate.oswprt")
    S.call("activate_document", {"name": _tab(part)})
    _deepen(9)
    want = 20 * 10 * (9 + (5 if other else 0))
    assert _volume(asm) == pytest.approx(want)  # (and the assembly is active)
    asm_file = _save(tmp_path / "Asm.oswasm")
    _close_all()
    assert _volume(_open(asm_file)) == pytest.approx(20 * 10 * (9 + (5 if other else 0)))


@pytest.mark.parametrize("ext", ["oswprt", "step"])
def test_a_component_replaced_from_a_file_goes_by_the_files_name(tmp_path, ext):
    plate = _saved_box(tmp_path, "Plate")
    _saved_box(tmp_path, "Cover")
    cover = _open(tmp_path / "Cover.oswprt")
    if ext == "step":
        S.call("export_file", {"path": str(tmp_path / "Cover.step")})
    S.call("close_document", {"name": _tab(cover)})
    asm = _assembly("Asm", plate, plate)
    _do(asm, "replace_component", name="Plate-1", source=str(tmp_path / f"Cover.{ext}"))
    want = [("Cover", "Cover", 1), ("Plate", "Plate", 1)]
    assert _bom(asm) == want
    before = _volume(asm)
    _box("Cover", 30)  # (another part of that name)
    assert _bom(asm) == want and _volume(asm) == pytest.approx(before)
    asm.component("Plate-1").name = "Lid-1"  # (renamed: its row stays when its file is opened)
    asm.component("Plate-2").name = "Base-1"
    want = [("Cover", "Cover", 1), ("Base", "Base", 1)]
    assert _bom(asm) == want
    _open(tmp_path / "Cover.oswprt")
    _open(plate)
    assert _bom(asm) == want
    _do(asm, "undo")
    assert _bom(asm) == [("Plate", "Plate", 2)]


def test_saving_one_assembly_keeps_the_part_in_the_others(tmp_path):
    _box("Plate", 3)
    one, two = _assembly("One", "Plate"), _assembly("Two", "Plate")
    S.call("close_document", {"name": "Plate"})
    _do(one, "edit_in_context", component="Plate-1")
    part = S.APP.active_doc
    _deepen(4)
    S.call("return_to_assembly", {})
    assert _volume(two) == pytest.approx(20 * 10 * 4)
    _do(one, "save_part", path=str(tmp_path / "One.oswasm"))  # (the part gets its file)
    assert _volume(two) == pytest.approx(20 * 10 * 4)
    S.call("activate_document", {"name": _tab(part)})
    _deepen(6)
    assert _volume(one) == pytest.approx(20 * 10 * 6) and _volume(two) == pytest.approx(20 * 10 * 6)


def test_save_as_of_a_part_first_saved_under_another_name_is_followed(tmp_path):
    for folder in ("one", "two"):
        (tmp_path / folder).mkdir()
    _box("Part1", 5)  # (its file holds that name, and is called Plate)
    one = _save(tmp_path / "one" / "Plate.oswprt")
    asm = _assembly("Asm", "Plate")
    S.call("close_document", {"name": "Plate"})
    part = _open(one)
    _save(tmp_path / "two" / "Plate.oswprt")
    S.call("activate_document", {"name": _tab(part)})
    _deepen(9)
    assert _volume(asm) == pytest.approx(20 * 10 * 9)


@pytest.mark.parametrize("keep", [True, False])
def test_a_closed_part_looks_the_same_after_saving_and_opening_the_assembly(tmp_path, keep):
    _box("Plate", 5)
    _save(tmp_path / "Plate.oswprt")
    asm = _assembly("Asm", "Plate")
    S.call("activate_document", {"name": "Plate"})
    _deepen(8)
    if keep:
        _save(tmp_path / "Plate.oswprt")
    S.call("close_document", {"name": "Plate"})
    want = pytest.approx(20 * 10 * (8 if keep else 5))  # (as it is in its file)
    assert _volume(asm) == want
    asm_file = _save(tmp_path / "Asm.oswasm")
    _close_all()
    assert _volume(_open(asm_file)) == want
