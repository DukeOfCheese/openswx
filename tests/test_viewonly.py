"""View-only mode for local files (session.view_only, the gate in the command wrapper): a part of a newer format, or
a file this user cannot write, opens view-only instead of failing. Edits refuse with the reason (agents get the
same words the page's banner shows), looking at the part, measuring, section views, exports and Save a copy still
work, and Save never writes over the file. A normal file is untouched by all of it."""
import json
import os
import stat
from pathlib import Path

import pytest

from openswx import session as S
from openswx.exchange import migrate

NATIVE = Path(__file__).parent / "data" / "native"
NEWER = "Made with a newer openswx: update to edit."
READ_ONLY = "This file is read only on this computer: save a copy to edit it."


def _block(path: Path) -> Path:
    """A saved 40 x 20 x 6 block (volume 4800) at `path`."""
    S.new_part()
    sk = S.create_sketch("Top")["sketch"]
    S.sketch_rectangle(sk, [0, 0], [40, 20])
    S.extrude(sk, depth=6)
    S.save_part(str(path))
    S.close_document()
    return path


@pytest.fixture
def newer(tmp_path):
    p = _block(tmp_path / "newer.oswprt")
    d = json.loads(p.read_text())
    p.write_text(json.dumps({**d, "version": migrate.CURRENT["openswx-part"] + 1, "from_the_future": {"keep": 1}}))
    return p


@pytest.fixture
def locked(tmp_path):
    p = _block(tmp_path / "locked.oswprt")
    os.chmod(p, stat.S_IREAD)
    yield p
    os.chmod(p, stat.S_IREAD | stat.S_IWRITE)


def _edits_refused(message: str):
    for name, args in [("extrude", {"sketch": "Sketch1", "depth": 9}), ("edit_feature", {"name": "Boss-Extrude1",
                                                                                         "params": {"depth": 9}}),
                       ("delete_feature", {"name": "Boss-Extrude1"}), ("set_material", {"name": "Brass"}),
                       ("create_sketch", {"plane": "Front"}), ("undo", {}), ("redo", {}),
                       ("batch", {"commands": [{"name": "edit_feature", "args": {"name": "Boss-Extrude1",
                                                                                  "params": {"depth": 9}}}]})]:
        with pytest.raises(S.CommandError) as exc:
            S.call(name, args)
        assert message in str(exc.value), (name, str(exc.value))
    assert S.get_feature("Boss-Extrude1")["params"]["depth"] == 6


def _looking_works(tmp_path):
    assert abs(S.get_mass_properties()["volume"] - 4800) < 1e-6
    assert S.measure_items(["Face0"])
    assert abs(S.section_view("Top", 3.0)["area"] - 800) < 1e-6
    out = tmp_path / "out.step"
    S.export_file(str(out), "step")
    assert out.stat().st_size > 0
    S.rollback(to_feature="Sketch1")  # (what you look at, not the part)
    S.rollback()
    assert S.batch([{"name": "get_mass_properties", "args": {}}])["count"] == 1


def test_a_newer_format_file_opens_view_only(newer, tmp_path):
    before = newer.read_bytes()
    S.open_part(str(newer))
    m = S.get_model()
    assert m["view_only"] == {"reason": "newer_format", "message": NEWER}
    assert not m["dirty"]
    _edits_refused(NEWER)
    _looking_works(tmp_path)
    assert not S.get_model()["dirty"]  # (nothing to save: closing asks nothing)
    assert newer.read_bytes() == before


def test_save_is_refused_and_save_a_copy_keeps_the_newer_format(newer, tmp_path):
    before = newer.read_bytes()
    S.open_part(str(newer))
    with pytest.raises(S.CommandError, match="update to edit"):
        S.save_part()
    with pytest.raises(S.CommandError, match="update to edit"):
        S.save_part(str(newer))  # (Save As onto the file itself is a Save)
    copy = tmp_path / "copy.oswprt"
    assert S.save_part(str(copy)) == {"saved": str(copy), "copy": True}
    out = json.loads(copy.read_text())
    assert out["version"] == migrate.CURRENT["openswx-part"] + 1 and out["from_the_future"] == {"keep": 1}
    assert newer.read_bytes() == before
    m = S.get_model()
    assert m["path"] == str(newer) and m["view_only"]["reason"] == "newer_format"  # (a copy: the part stays this one)


def test_a_file_you_cannot_write_opens_view_only(locked, tmp_path):
    S.open_part(str(locked))
    assert S.get_model()["view_only"] == {"reason": "read_only_file", "message": READ_ONLY}
    _edits_refused(READ_ONLY)
    _looking_works(tmp_path)
    with pytest.raises(S.CommandError, match="read only on this computer"):
        S.save_part()
    copy = tmp_path / "mine.oswprt"
    S.save_part(str(copy))
    assert json.loads(copy.read_text())["version"] == migrate.CURRENT["openswx-part"]
    S.open_part(str(copy))  # (the copy is yours: it opens for editing)
    assert S.get_model()["view_only"] is None
    S.edit_feature("Boss-Extrude1", {"depth": 9})


def test_view_only_is_per_document(newer, tmp_path):
    S.open_part(str(newer))
    name = S.get_model()["name"]
    S.new_part()  # (another document: editable as ever)
    assert S.get_model()["view_only"] is None
    S.create_sketch("Top")
    S.activate_document(name)
    with pytest.raises(S.CommandError, match="update to edit"):
        S.create_sketch("Top")


def test_a_normal_file_is_untouched(tmp_path):
    p = _block(tmp_path / "plain.oswprt")
    S.open_part(str(p))
    assert S.get_model()["view_only"] is None
    S.edit_feature("Boss-Extrude1", {"depth": 9})
    assert S.get_model()["dirty"]
    S.save_part()
    assert json.loads(p.read_text())["features"][1]["params"]["depth"] == 9
    S.undo()
    assert S.get_feature("Boss-Extrude1")["params"]["depth"] == 6


def test_migrate_says_which_files_are_newer():
    cur = migrate.CURRENT["openswx-part"]
    assert migrate.newer({"format": "openswx-part", "version": cur + 2}, "openswx-part") == cur + 2
    assert migrate.newer({"format": "openswx-part", "version": cur}, "openswx-part") is None
    assert migrate.newer({"format": "openswx-part", "version": "x"}, "openswx-part") is None
    assert migrate.newer({"format": "other", "version": 99}, "openswx-part") is None
    with pytest.raises(migrate.FormatError, match="newer openswx"):
        migrate.migrate({"format": "openswx-part", "version": cur + 1}, "openswx-part")
    kept = migrate.migrate({"format": "openswx-part", "version": cur + 1, "x": 1}, "openswx-part", newer_ok=True)
    assert kept == {"format": "openswx-part", "version": cur + 1, "x": 1}


def test_a_newer_assembly_opens_view_only_and_copies(tmp_path):
    d = json.loads((NATIVE / "v1_pair.oswasm").read_text())
    for f in NATIVE.iterdir():
        (tmp_path / f.name).write_bytes(f.read_bytes())
    p = tmp_path / "pair.oswasm"
    p.write_text(json.dumps({**d, "version": migrate.CURRENT["openswx-assembly"] + 1}))
    S.open_part(str(p))
    assert S.get_model()["view_only"]["reason"] == "newer_format"
    with pytest.raises(S.CommandError, match="update to edit"):
        S.save_part()
    copy = tmp_path / "copy.oswasm"
    S.save_part(str(copy))
    assert copy.read_bytes() == p.read_bytes()  # (the original, as it is)


def test_save_a_copy_of_a_newer_file_is_the_original_not_this_version_s_reading(newer, tmp_path):
    """What this version would change on reading (a 0/1 `suppressed` made a boolean, defaults filled in) never goes
    out under the newer version's marker: the copy is the file, byte for byte."""
    d = json.loads(newer.read_text())
    d["features"][1]["suppressed"] = 0
    d.pop("folders", None)
    newer.write_text(json.dumps(d, indent=3))
    S.open_part(str(newer))
    copy = tmp_path / "copy.oswprt"
    S.save_part(str(copy))
    assert copy.read_bytes() == newer.read_bytes()


def test_edit_in_context_is_refused_in_a_view_only_assembly(tmp_path):
    d = json.loads((NATIVE / "v1_pair.oswasm").read_text())
    for f in NATIVE.iterdir():
        (tmp_path / f.name).write_bytes(f.read_bytes())
    p = tmp_path / "pair.oswasm"
    p.write_text(json.dumps({**d, "version": migrate.CURRENT["openswx-assembly"] + 1}))
    S.open_part(str(p))
    comp = S.get_model()["components"][0]["name"]
    with pytest.raises(S.CommandError, match="update to edit"):
        S.edit_in_context(comp)
    assert S.get_model()["view_only"]["reason"] == "newer_format"


def test_a_macro_s_edits_of_a_view_only_document_are_refused(newer, tmp_path):
    """run_macro is not an edit itself, but every command its macro calls passes the same gate as when called alone."""
    S.open_part(str(newer))
    edit = tmp_path / "edit.py"
    edit.write_text("S.edit_feature('Boss-Extrude1', {'depth': 9})\n", encoding="utf-8")
    with pytest.raises(S.CommandError, match="update to edit"):
        S.run_macro(str(edit))
    assert S.get_feature("Boss-Extrude1")["params"]["depth"] == 6
    S.APP.log = [{}] * 200  # (a full log, as after a long session: the count must not depend on it)
    look = tmp_path / "look.py"
    look.write_text("S.get_mass_properties()\nS.rollback(to_feature='Sketch1')\nS.rollback()\n", encoding="utf-8")
    assert S.run_macro(str(look))["commands"] >= 2  # (looking, and what view-only mode allows, still run)
    with pytest.raises(S.CommandError, match="update to edit"):  # (each call checked, however deep the macro is)
        S.call("batch", {"commands": [{"name": "run_macro", "args": {"path": str(edit)}}]}, "ui")
    S.new_part()  # (an editable document: the macro's edits go through)
    sketch = tmp_path / "sketch.py"
    sketch.write_text("S.create_sketch('Top')\n", encoding="utf-8")
    S.run_macro(str(sketch))
    assert S.get_model()["features"][-1]["type"] == "sketch"


def test_save_a_copy_of_a_newer_file_is_the_file_as_it_was_opened(newer, tmp_path):
    before = newer.read_bytes()
    S.open_part(str(newer))
    newer.write_text(json.dumps({**json.loads(before), "changed_meanwhile": True}))  # (another openswx saved it)
    copy = tmp_path / "copy.oswprt"
    S.save_part(str(copy))
    assert copy.read_bytes() == before


def _newer_parts_pair(tmp_path, assembly_newer: bool) -> Path:
    d = json.loads((NATIVE / "v1_pair.oswasm").read_text())
    for c in d["components"]:
        c["part"]["version"] = migrate.CURRENT["openswx-part"] + 1
    if assembly_newer:
        d["version"] = migrate.CURRENT["openswx-assembly"] + 1
    p = tmp_path / ("newer_pair.oswasm" if assembly_newer else "pair.oswasm")
    p.write_text(json.dumps(d))
    return p


@pytest.mark.parametrize("assembly_newer", [False, True])
def test_an_assembly_holding_parts_of_a_newer_format_opens_view_only(tmp_path, assembly_newer):
    """Its parts are read as they are (it used to fail to open), and nothing in it can be edited: not the assembly,
    and not a part through Edit Part in context. Save a copy still works."""
    p = _newer_parts_pair(tmp_path, assembly_newer)
    S.open_part(str(p))
    m = S.get_model()
    assert m["view_only"] == {"reason": "newer_format", "message": NEWER}
    assert len(m["components"]) == 2
    with pytest.raises(S.CommandError, match="update to edit"):
        S.edit_in_context(m["components"][0]["name"])
    with pytest.raises(S.CommandError, match="update to edit"):
        S.save_part()
    copy = tmp_path / "copy.oswasm"
    S.save_part(str(copy))
    out = json.loads(copy.read_text())
    assert all(c["part"]["version"] == migrate.CURRENT["openswx-part"] + 1 for c in out["components"])


def test_a_component_part_of_a_newer_format_is_view_only_when_edited_in_context():
    from openswx.core.assembly import Component
    d = json.loads((NATIVE / "v1_pair.oswasm").read_text())["components"][0]["part"]
    c = Component("Bracket-1", {**d, "version": migrate.CURRENT["openswx-part"] + 1}, None, [0.0] * 6, True)
    assert S.view_only(c.doc()) == {"reason": "newer_format", "message": NEWER}
    assert S.view_only(Component("Bracket-2", d, None, [0.0] * 6, True).doc()) is None


class _Client:
    """A cloud part's client, as far as view-only mode asks: syncing, and the welcome said a newer format."""
    closed = False

    def __init__(self, content=None):
        self.content = content

    def view_only(self):
        return {"reason": "newer_format", "message": NEWER}

    def original_content(self):
        if self.content is None:
            raise OSError("an imported body is not readable")
        return self.content


def test_newer_format_follows_the_cloud_part_s_view_only_reason_not_only_its_content():
    """A cloud part whose welcome says a newer format is treated as one by Save a copy and Share even when its content
    does not carry the newer version."""
    class Doc:
        newer_format = None
        _collab = _Client()
    assert S.newer_format(Doc())
    Doc._collab = None
    assert not S.newer_format(Doc())


def test_save_a_copy_tries_the_cloud_content_again_when_it_could_not_be_kept(tmp_path):
    from openswx.commands import document as cmd
    client = _Client()
    client.closed = True

    class Doc:
        name, kind, path, newer_format, newer_source, _collab = "Cloudy", "part", None, 3, None, client
    d = Doc()
    with pytest.raises(Exception, match="original content is not available"):
        cmd._save_original(d, tmp_path / "a.oswprt", cmd._newer_source(d))
    client.content = {"format": "openswx-part", "version": 3, "name": "Cloudy"}
    saved = cmd._save_original(d, tmp_path / "b.oswprt", cmd._newer_source(d))
    assert json.loads(Path(saved).read_text())["version"] == 3 and d.newer_source == client.content
