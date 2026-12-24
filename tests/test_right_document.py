"""A request acts on the document it was sent for: whichever document another client activates, renames or closes in
between. The overlap is forced at the critical point (as in test_overlap.py), never by sleeping and hoping."""

import json
import os
import shutil
import sys
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from openswx import session as S
from openswx.server.web_server import create_app
from openswx.system import jobs, recent, recovery

URL = "http://127.0.0.1:8765"


@pytest.fixture(autouse=True)
def nothing_open(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENSWX_HOME", str(tmp_path / "home"))
    recovery.clean_exit()
    for name in list(S.APP.documents):
        S.close_document(name)
    yield
    recovery.clean_exit()
    for name in list(S.APP.documents):
        S.close_document(name)


@pytest.fixture
def web():
    with TestClient(create_app(mount_mcp=False, token=None), base_url=URL) as c:
        yield c


def block(name, depth=5):
    S.call("new_part", {"name": name})
    sk = S.call("create_sketch", {"plane": "Top"})["sketch"]
    S.call("sketch_rectangle", {"sketch": sk, "corner1": [0, 0], "corner2": [40, 20]})
    S.call("extrude", {"sketch": sk, "depth": depth})
    return S.APP.documents[name]


def ident(name):
    """What the page knows the document by."""
    return next(d.get("open_id") for d in S.call("list_documents")["documents"] if d["name"] == name)


def tabs():
    return [d["name"] for d in S.call("list_documents")["documents"]]


def content(doc):
    return json.dumps(doc.to_dict(), sort_keys=True)


def elsewhere(fn):
    """Another client does `fn` now, on a thread of its own, start to finish."""
    out = []

    def run():
        try:
            out.append((True, fn()))
        except BaseException as exc:  # noqa: BLE001 - raised here
            out.append((False, exc))
    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(20)
    assert out, "deadlock"
    if not out[0][0]:
        raise out[0][1]
    return out[0][1]


# --- 1. the document a request is for --------------------------------------------------------------------------

def test_an_open_document_is_told_by_an_id_that_no_other_one_has(tmp_path):
    block("A"), block("B")
    a = ident("A")
    assert a and a != ident("B")
    S.call("activate_document", {"name": "A"})
    assert S.call("get_model")["open_id"] == a
    S.call("save_part", {"path": str(tmp_path / "Renamed.oswprt")})
    S.call("set_custom_property", {"name": "Rev", "value": "7"})
    S.call("undo")
    assert ident("Renamed") == a
    assert a not in (tmp_path / "Renamed.oswprt").read_text(encoding="utf-8")  # (not part of the document)
    S.call("close_document", {"name": "Renamed"})
    block("Renamed")
    assert ident("Renamed") != a


@pytest.mark.parametrize("name, args, done", [
    ("save_part", {}, lambda d: not d.dirty and '"Rev"' in Path(d.path).read_text(encoding="utf-8")),
    ("undo", {}, lambda d: "Rev" not in d.properties),
    ("delete_feature", {"name": "Boss-Extrude1"}, lambda d: [f["type"] for f in d.features] == []),
    ("extrude", {"sketch": "Sketch2", "depth": 3}, lambda d: d.features[-1]["type"] == "extrude"),
    ("sketch_circle", {"sketch": "Sketch2", "center": [5, 5], "radius": 2},
     lambda d: len(d.features[-1]["params"]["sketch"]["entities"]) == 5),
    ("redefine_feature", {"name": "Boss-Extrude1", "command_name": "extrude", "args": {"sketch": "Sketch1", "depth": 9}},
     lambda d: d.features[1]["params"]["depth"] == 9),
])
def test_the_page_changes_the_document_it_showed(web, tmp_path, name, args, done):
    """The user presses OK on A; an agent activated B, a part just like it, a moment before."""
    docs = {}
    for n in ("A", "B"):
        docs[n] = block(n)
        S.call("save_part", {"path": str(tmp_path / f"{n}.oswprt")})
        if name in ("extrude", "sketch_circle"):
            S.call("create_sketch", {"plane": "Top"})
            S.call("sketch_rectangle", {"sketch": "Sketch2", "corner1": [0, 0], "corner2": [10, 10]})
        if name in ("save_part", "undo"):
            S.call("set_custom_property", {"name": "Rev", "value": "7"})
    a, b = docs["A"], docs["B"]
    was, dirty = content(b), b.dirty
    assert S.APP.active == "B"
    r = web.post("/api/command", json={"name": name, "args": args, "document": ident("A")}).json()
    assert r["ok"], r
    assert content(b) == was and b.dirty == dirty
    assert done(a), a.features
    assert S.APP.active == "B"  # (the agent's document stays the active one)


def test_redo_and_save_as_go_to_the_document_they_are_for(web, tmp_path):
    a, b = block("A"), block("B")
    was = content(b)
    S.call("activate_document", {"name": "A"})
    S.call("set_custom_property", {"name": "Rev", "value": "7"})
    S.call("undo")
    S.call("activate_document", {"name": "B"})
    i = ident("A")
    assert web.post("/api/command", json={"name": "redo", "document": i}).json()["ok"]
    assert a.properties["Rev"] == "7"
    r = web.post("/api/command", json={"name": "save_part", "args": {"path": str(tmp_path / "New.oswprt")}, "document": i})
    assert r.json()["ok"], r.text
    assert tabs() == ["B", "New"] and S.APP.documents["New"] is a and S.APP.active == "B"
    assert content(b) == was and b.path is None


def test_a_preview_is_of_the_document_it_is_for(web):
    block("A", 5), block("B", 5)
    S.call("activate_document", {"name": "A"})
    S.call("create_sketch", {"plane": "Front"})
    S.call("sketch_circle", {"sketch": "Sketch2", "center": [0, 0], "radius": 2})
    S.call("activate_document", {"name": "B"})  # (which has no Sketch2)
    ask = {"name": "extrude", "args": {"sketch": "Sketch2", "depth": 3}}
    assert not web.post("/api/preview", json=ask).json()["ok"]
    assert web.post("/api/preview", json={**ask, "document": ident("A")}).json()["ok"]
    assert S.APP.active == "B"


@pytest.mark.parametrize("route", ["command", "preview"])
def test_a_closed_document_is_not_replaced_by_the_active_one(web, route):
    b = [block("A"), block("B")][1]
    i = ident("A")
    S.call("close_document", {"name": "A"})
    before = content(b), S.APP.version
    ask = {"name": "extrude", "args": {"sketch": "Sketch1", "depth": 3}, "document": i}
    r = web.post(f"/api/{route}", json=ask).json()
    assert not r["ok"] and "no longer open" in r["error"] and "nothing was changed" in r["error"]
    assert (content(b), tabs(), S.APP.active) == (before[0], ["B"], "B")
    S.call("close_document", {"name": "B"})
    r = web.post(f"/api/{route}", json=ask).json()
    assert not r["ok"] and tabs() == []  # (and no new part is made for it)


def test_what_is_not_about_a_document_still_runs_for_a_closed_one(web):
    block("A")
    i = ident("A")
    S.call("close_document", {"name": "A"})
    for name, args in [("list_documents", {}), ("recent_files", {}), ("new_part", {"name": "Next"})]:
        assert web.post("/api/command", json={"name": name, "args": args, "document": i}).json()["ok"], name
    assert tabs() == ["Next"] and S.APP.active == "Next"


def test_a_request_that_names_no_document_acts_on_the_active_one(web):
    a, b = block("A"), block("B")
    assert web.post("/api/command", json={"name": "undo"}).json()["ok"]
    S.call("undo")
    assert len(a.features) == 2 and not any(f["type"] == "extrude" for f in b.features)


def test_the_document_stays_the_same_while_other_commands_run(monkeypatch, tmp_path):
    """A long command lets go of the lock: meanwhile an agent activates another document, and renames this one."""
    seen = {}

    def slow():
        with S.unlocked():
            elsewhere(lambda: S.call("save_part", {"path": str(tmp_path / "Renamed.oswprt")}))
            elsewhere(lambda: S.call("activate_document", {"name": "B"}))
            seen["others"] = elsewhere(lambda: S.APP.active)
        seen["here"] = S.APP.active
        S.APP.active_doc.properties["Slow"] = "1"
        return {}
    a, b = block("A"), block("B")
    S.call("activate_document", {"name": "A"})
    monkeypatch.setitem(S.COMMANDS, "rebuild", dict(S.COMMANDS["rebuild"]))
    S.command(category="edit")(_named(slow, "rebuild"))
    S.call("rebuild", {}, document=ident("A"))
    assert seen == {"others": "B", "here": "Renamed"}
    assert a.properties.get("Slow") == "1" and "Slow" not in b.properties
    assert S.APP.active == "B"


def _named(fn, name):
    fn.__name__ = name
    return fn


def test_a_document_closed_during_a_long_command_gets_no_stand_in(monkeypatch):
    def slow():
        with S.unlocked():
            elsewhere(lambda: S.call("close_document", {"name": "A"}))
        S.APP.active_doc.properties["Slow"] = "1"
    block("A")
    b = block("B")
    S.call("activate_document", {"name": "A"})
    monkeypatch.setitem(S.COMMANDS, "rebuild", dict(S.COMMANDS["rebuild"]))
    S.command(category="edit")(_named(slow, "rebuild"))
    with pytest.raises(S.CommandError, match="no longer open"):
        S.call("rebuild", {}, document=ident("A"))
    assert "Slow" not in b.properties and tabs() == ["B"] and S.APP.active == "B"


def test_a_job_acts_on_the_document_it_was_started_for(monkeypatch, web):
    a, b = block("A"), block("B")
    held = []
    monkeypatch.setattr(jobs, "start", lambda name, fn, label=None: held.append(fn) or "job1")
    monkeypatch.setattr(jobs, "get", lambda i: {})
    monkeypatch.setattr(jobs, "public", lambda j: {"id": "job1"})
    ask = {"name": "start_job", "args": {"name": "set_custom_property", "args": {"name": "Rev", "value": "7"}}}
    S.call("activate_document", {"name": "A"})
    assert web.post("/api/command", json={**ask, "document": ident("A")}).json()["ok"]
    S.call("activate_document", {"name": "B"})  # (before the job's thread gets going)
    elsewhere(held[0])
    assert a.properties.get("Rev") == "7" and "Rev" not in b.properties


def test_a_command_that_opens_another_document_shows_it(tmp_path):
    a = block("A")
    S.call("new_assembly", {"name": "Asm"})
    S.call("insert_component", {"source": "A"})
    comp = S.APP.documents["Asm"].components[0].name
    r = S.call("open_component", {"component": comp}, document=ident("Asm"))
    assert r and S.APP.active == "A" and S.APP.active_doc is a


def test_the_downloads_are_of_the_document_they_are_for(web):
    block("A", 5), block("B", 7)
    r = web.get(f"/api/download?document={ident('A')}")
    assert r.status_code == 200 and json.loads(r.text)["name"] == "A" and 'filename="A.oswprt"' in r.headers["content-disposition"]
    i = ident("A")
    S.call("close_document", {"name": "A"})
    for route in ("download?format=step&", "download?", "image?", "drawing?", "drawing_export?"):
        r = web.get(f"/api/{route}document={i}")
        assert r.status_code == 400 and "no longer open" in r.text, route
    assert not getattr(S.APP.documents["B"], "drawing", None)


@pytest.mark.parametrize("fn, args, ext", [("save_as", (), "oswprt"), ("export", ("step",), "step"),
                                           ("save_drawing", (), "svg"), ("export_drawing", ("svg",), "svg")])
@pytest.mark.parametrize("says", [True, False])
def test_the_native_dialog_writes_the_document_it_was_opened_for(tmp_path, monkeypatch, fn, args, ext, says):
    """An agent activates another document while the user picks the file. (says: the page names the document.)"""
    from openswx.shell.desktop import DesktopApi
    a, b = block("A"), block("B")
    was = content(b)
    if not says:
        S.call("activate_document", {"name": "A"})
    asked = []

    def dialog(kind, name="", types=()):
        asked.append(name)
        S.call("activate_document", {"name": "B"})
        return str(tmp_path / f"picked.{ext}")
    api = DesktopApi()
    monkeypatch.setattr(api, "_dialog", dialog)
    r = getattr(api, fn)(*args, *([ident("A")] if says else []))
    assert r["ok"], r
    assert asked == [f"A.{ext}"] and (tmp_path / f"picked.{ext}").is_file()
    assert content(b) == was and b.path is None
    if fn == "save_as":
        assert S.APP.documents["picked"] is a and S.APP.active == "B"


def test_the_native_dialog_does_not_open_for_a_closed_document(monkeypatch):
    from openswx.shell.desktop import DesktopApi
    block("A"), block("B")
    i = ident("A")
    S.call("close_document", {"name": "A"})
    api = DesktopApi()
    monkeypatch.setattr(api, "_dialog", lambda *a, **k: pytest.fail("asked for a file"))
    with pytest.raises(S.CommandError, match="no longer open"):
        api.save_as(i)


# --- 3. the document shown after one is closed ------------------------------------------------------------------

def test_closing_shows_the_last_used_document():
    for n in "ABCD":
        S.call("new_part", {"name": n})
        S.call("set_custom_property", {"name": "n", "value": n})
    for n in "BDC":
        S.call("activate_document", {"name": n})
    assert S.call("close_document", {"name": "C"})["active"] == "D"
    assert S.call("close_document", {})["active"] == "B"
    assert S.call("close_document", {})["active"] == "A"
    assert S.call("close_document", {})["active"] is None


def test_closing_another_tab_switches_nothing():
    for n in "ABCD":
        S.call("new_part", {"name": n})
        S.call("set_custom_property", {"name": "n", "value": n})
    S.call("activate_document", {"name": "C"})
    for n in "ABD":
        assert S.call("close_document", {"name": n})["active"] == "C"


def test_the_tab_beside_it_is_shown_when_no_other_was_used():
    for n in "ABCD":
        S.call("new_part", {"name": n})
        S.call("set_custom_property", {"name": "n", "value": n})
    S.call("activate_document", {"name": "B"})
    S.APP._used = S.APP._used[-1:]  # (the others were opened without being shown)
    assert S.call("close_document", {})["active"] == "C"
    S.call("activate_document", {"name": "D"})
    S.APP._used = S.APP._used[-1:]
    assert S.call("close_document", {})["active"] == "C"


def test_a_file_that_does_not_open_leaves_the_shown_document(tmp_path):
    for n in "ABC":
        S.call("new_part", {"name": n})
        S.call("set_custom_property", {"name": "n", "value": n})
    S.call("activate_document", {"name": "B"})
    bad = tmp_path / "bad.step"
    bad.write_text("not a STEP file")
    with pytest.raises(S.CommandError):
        S.call("open_part", {"path": str(bad)})
    assert S.APP.active == "B" and tabs() == ["A", "B", "C"]


# --- 4. a file that is open already ----------------------------------------------------------------------------

def written(tmp_path, name="Bracket", kind="part"):
    """A file with an open document that has unsaved changes (the property Rev), and another document active."""
    if kind == "assembly":
        block("Piece")
        S.call("new_assembly", {"name": name})
        S.call("insert_component", {"source": "Piece"})
    else:
        block(name)
    ext = "oswasm" if kind == "assembly" else "oswprt"
    file = tmp_path / f"{name}.{ext}"
    S.call("save_part", {"path": str(file)})
    doc = S.APP.active_doc
    if kind == "assembly":
        S.call("insert_component", {"source": "Piece"})
    else:
        S.call("set_custom_property", {"name": "Rev", "value": "7"})
    assert doc.dirty
    block("Other")
    return file, doc


@pytest.mark.parametrize("kind", ["part", "assembly"])
def test_opening_an_open_file_shows_its_tab_and_keeps_the_changes(tmp_path, kind):
    file, doc = written(tmp_path, kind=kind)
    was, names = content(doc), tabs()
    r = S.call("open_part", {"path": str(file)})
    assert S.APP.active_doc is doc and tabs() == names
    assert content(doc) == was and doc.dirty and doc._undo
    assert r["already_open"] is True and "already open" in r["note"] and "unsaved changes" in r["note"]
    assert r["name"] == "Bracket"


def spellings(file: Path):
    yield "dots", file.parent / "x" / ".." / file.name
    yield "slashes", file.as_posix()
    if sys.platform == "win32":
        yield "case", str(file).upper()
        yield "backslashes", str(file).replace("/", "\\")
    hard = file.with_name("hard-link.oswprt")
    os.link(file, hard)
    yield "hard link", hard
    try:
        soft = file.with_name("link.oswprt")
        soft.symlink_to(file)
        yield "link", soft
        folder = file.parent.parent / "linked-folder"
        folder.symlink_to(file.parent, target_is_directory=True)
        yield "folder link", folder / file.name
    except OSError:
        pass  # (making symbolic links needs a right that Windows accounts often lack)


def test_the_open_file_is_known_however_its_path_is_written(tmp_path):
    (tmp_path / "d" / "x").mkdir(parents=True)
    file, doc = written(tmp_path / "d")
    was, names = content(doc), tabs()
    for how, path in spellings(file):
        S.call("activate_document", {"name": "Other"})
        r = S.call("open_part", {"path": str(path)})
        assert (S.APP.active_doc, content(doc), tabs()) == (doc, was, names), how
        assert r["already_open"], how


def test_recent_files_and_the_file_tree_open_the_tab_too(tmp_path):
    from openswx.system import settings
    file, doc = written(tmp_path)
    entry = next(e for e in recent.entries() if Path(e["path"] or "").stem == "Bracket")
    S.call("open_part", {"path": entry["path"]})
    assert S.APP.active_doc is doc and doc.properties["Rev"] == "7"
    S.call("activate_document", {"name": "Other"})
    settings.update({"local_roots": [str(tmp_path)]})
    root = next(r for r in S.call("files_roots")["roots"] if r["name"] == tmp_path.name)["root"]
    key = next(e for e in S.call("files_list", {"root": root})["entries"] if e["name"].startswith("Bracket"))["key"]
    r = S.call("files_open", {"root": root, "key": key})
    assert r["already_open"] and S.APP.active_doc is doc and doc.properties["Rev"] == "7"


def test_a_file_the_browser_sends_again_shows_its_tab(web, tmp_path):
    """The page cannot say where a picked file is: each Open sends a copy."""
    import base64
    block("Sent")
    S.call("save_part", {"path": str(tmp_path / "Sent.oswprt")})
    S.call("close_document", {})
    body = {"filename": "Sent.oswprt", "mode": "open",
            "data": base64.b64encode((tmp_path / "Sent.oswprt").read_bytes()).decode()}
    assert web.post("/api/upload", json=body).json()["ok"]
    doc = S.APP.active_doc
    S.call("set_custom_property", {"name": "Rev", "value": "7"})
    r = web.post("/api/upload", json=body).json()
    assert r["ok"] and r["result"]["already_open"] and S.APP.active_doc is doc and doc.properties["Rev"] == "7"


def test_an_open_file_without_changes_is_read_again_in_its_tab(tmp_path):
    """As before: what another program wrote meanwhile is shown. In the same tab, whatever name the file holds."""
    block("First")
    file = tmp_path / "Bracket.oswprt"
    S.call("save_part", {"path": str(file)})
    block("Other")
    d = json.loads(file.read_text(encoding="utf-8"))
    d["properties"] = {"Rev": "8"}
    file.write_text(json.dumps(d), encoding="utf-8")
    r = S.call("open_part", {"path": str(file)})
    assert tabs() == ["Bracket", "Other"] and S.APP.active == "Bracket" == r["name"]
    assert S.APP.active_doc.properties["Rev"] == "8" and "already_open" not in r


def ids():
    return {d["name"]: (d["open_id"], d.get("replaces")) for d in S.call("list_documents")["documents"]}


@pytest.mark.parametrize("kind", ["part", "assembly"])
def test_a_file_read_again_as_it_was_stays_the_same_document(tmp_path, kind):
    """What is open on it (a dialog, the drawing pane, a note being written) stays for it."""
    block("Bracket")
    file = str(tmp_path / "Bracket.oswprt")
    if kind == "assembly":
        S.call("new_assembly", {"name": "Rig"})
        S.call("insert_component", {"source": "Bracket"})
        file = str(tmp_path / "Rig.oswasm")
    S.call("drawing_new", {})
    S.call("save_part", {"path": file})
    name, was = S.APP.active, S.APP.active_doc
    before = ids()
    S.call("open_part", {"path": file})
    assert S.APP.active_doc is not was and ids()[name] == before[name]
    S.call("drawing_add_note", {"text": "Same", "x": 20, "y": 20}, document=before[name][0])
    assert "Same" in json.dumps(S.APP.active_doc.drawing)


def test_a_file_changed_meanwhile_is_another_document_that_says_which_it_replaced(tmp_path):
    """Its features may be other ones of the same names: a sketch or dialog of the one before must not go on."""
    file = tmp_path / "Bracket.oswprt"
    block("Bracket")
    S.call("save_part", {"path": str(file)})
    first = ids()["Bracket"][0]
    seen = [first]
    for rev in ("8", "9"):
        d = json.loads(file.read_text(encoding="utf-8"))
        file.write_text(json.dumps({**d, "properties": {"Rev": rev}}), encoding="utf-8")
        S.call("open_part", {"path": str(file)})
        now, replaces = ids()["Bracket"]
        assert now not in seen and replaces == seen
        seen.append(now)
    with pytest.raises(S.CommandError, match="no longer open"):
        S.call("set_custom_property", {"name": "Rev", "value": "1"}, document=first)
    S.call("close_document")
    S.call("open_part", {"path": str(file)})
    assert ids()["Bracket"][1] is None  # (closed, then opened: it took nothing's place)


def test_check_out_says_which_document_it_opened(tmp_path):
    block("Bracket")
    S.call("save_part", {"path": str(tmp_path / "Bracket.oswprt")})
    S.call("pdm_set_vault", {"path": str(tmp_path / "vault")})
    S.call("pdm_check_in", {})
    S.call("close_document")
    block("Other")
    other = ids()["Other"][0]
    r = S.call("pdm_check_out", {"name": "Bracket.oswprt"}, document=other)
    assert S.APP.active == "Bracket" and r["open_id"] == ids()["Bracket"][0]
    S.call("pdm_undo_check_out", {"name": "Bracket.oswprt"})
    S.call("activate_document", {"name": "Other"})  # (an agent, while the dialog is for Bracket)
    again = S.call("pdm_check_out", {"name": "Bracket.oswprt"}, document=r["open_id"])
    assert S.APP.active == "Bracket" and again["open_id"] == ids()["Bracket"][0]
    S.call("pdm_undo_check_out", {"name": "Bracket.oswprt"})
    assert "open_id" not in S.call("pdm_check_out", {"name": "Bracket.oswprt", "open": False})


def test_opening_a_drawing_again_keeps_its_changes(tmp_path):
    block("Bracket")
    S.call("save_part", {"path": str(tmp_path / "Bracket.oswprt")})
    S.call("drawing_new", {})
    S.call("save_drawing_document", {})
    doc = S.APP.active_doc
    S.call("drawing_add_note", {"text": "Not saved", "x": 20, "y": 20})
    was = json.dumps(doc.drawing)
    block("Other")
    r = S.call("open_part", {"path": str(tmp_path / "Bracket.oswdrw")})
    assert S.APP.active_doc is doc and json.dumps(doc.drawing) == was and r["already_open"] and r["open_drawing"]


def test_open_part_says_how_to_read_a_changed_file_again(tmp_path):
    """What its description promises an agent: the open document as it is, and closing it first to read the file."""
    says = " ".join(S.COMMANDS["open_part"]["doc"].split())
    for word in ("unsaved changes", "`already_open`", "`note`", "close_document"):
        assert word in says, word
    doc = block("Bracket")
    file = str(tmp_path / "Bracket.oswprt")
    S.call("save_part", {"path": file})
    S.call("set_custom_property", {"name": "Rev", "value": "7"})
    r = S.call("open_part", {"path": file})
    assert r["already_open"] is True and "unsaved changes" in r["note"]
    assert S.APP.active_doc is doc and doc.properties["Rev"] == "7"
    S.call("close_document")
    assert "already_open" not in S.call("open_part", {"path": file}) and "Rev" not in S.APP.active_doc.properties


# --- 5. undo and names ------------------------------------------------------------------------------------------

def test_undo_after_a_first_save_keeps_the_name(tmp_path):
    doc = block("Part1")
    S.call("save_part", {"path": str(tmp_path / "Bracket.oswprt")})
    for what, n in (("undo", 1), ("redo", 2), ("undo", 1), ("undo", 0)):
        assert S.call(what)["name"] == "Bracket" == doc.name
        assert sum(f["type"] in ("sketch", "extrude") for f in doc.features) == n or what == "undo"
        assert tabs() == ["Bracket"] == [S.APP.active] and doc.path == str(tmp_path / "Bracket.oswprt")
    S.call("save_part")
    assert [f.name for f in tmp_path.glob("*.oswprt")] == ["Bracket.oswprt"]


def test_undo_after_an_assembly_is_saved_keeps_its_name_and_its_parts_files(tmp_path):
    block("Piece")
    S.call("new_assembly", {"name": "Assem1"})
    S.call("insert_component", {"source": "Piece"})
    S.call("insert_component", {"source": "Piece"})
    asm = S.APP.active_doc
    S.call("save_part", {"path": str(tmp_path / "Frame.oswasm")})
    file = tmp_path / "Piece.oswprt"
    assert file.is_file()
    for what, n in (("undo", 1), ("redo", 2), ("undo", 1)):
        assert S.call(what)["name"] == "Frame" == asm.name and tabs() == ["Piece", "Frame"]
        assert len(asm.components) == n
        assert [(c.link, Path(c.file)) for c in asm.components] == [("Piece", file)] * n
    # the part is edited on its own and closed: the assembly still follows its file
    S.call("activate_document", {"name": "Piece"})
    S.call("edit_feature", {"name": "Boss-Extrude1", "params": {"depth": 11}})
    S.call("save_part")
    S.call("close_document")
    S.call("activate_document", {"name": "Frame"})
    assert asm.components[0].doc(S.APP.documents).body.volume == pytest.approx(40 * 20 * 11, rel=1e-6)


def test_undo_follows_a_part_renamed_by_the_assemblys_save(tmp_path):
    """A name that cannot be a file name: the assembly's save gives the part another one."""
    block("A/B")
    S.call("new_assembly", {"name": "Assem1"})
    S.call("insert_component", {"source": "A/B"})
    S.call("insert_component", {"source": "A/B"})
    asm = S.APP.active_doc
    S.call("save_part", {"path": str(tmp_path / "Frame.oswasm")})
    name = next(n for n in tabs() if n != "Frame")
    assert name != "A/B" and asm.components[0].link == name
    S.call("undo")
    c, = asm.components
    assert c.link == name and Path(c.file).is_file()


def test_undo_of_a_drawing_keeps_the_name(tmp_path):
    block("Part1")
    S.call("drawing_new", {})
    S.call("drawing_add_note", {"text": "One", "x": 20, "y": 20})
    S.call("save_part", {"path": str(tmp_path / "Bracket.oswprt")})
    S.call("save_drawing_document", {})
    doc = S.APP.active_doc
    S.call("undo")
    assert doc.name == "Bracket" and "One" not in json.dumps(doc.drawing)
    assert doc.drawing_path == str((tmp_path / "Bracket.oswdrw").resolve())
    S.call("redo")
    assert doc.name == "Bracket" and "One" in json.dumps(doc.drawing)


def two_drawings(folder, first="One", second="Two"):
    """A part with two drawing files, each with a note of its own; the second one is shown."""
    doc = block("Bracket")
    S.call("save_part", {"path": str(folder / "Bracket.oswprt")})
    for name in (first, second):
        S.call("drawing_new", {})
        S.call("drawing_add_note", {"text": f"Note {name}", "x": 20, "y": 20})
        S.call("save_drawing_document", {"path": str(folder / f"{name}.oswdrw")})
    S.call("close_document")
    S.call("open_part", {"path": str(folder / "Bracket.oswprt")})
    return doc


def notes(file):
    return [w for w in ("Note One", "Note Two", "Changed", "Third") if w in Path(file).read_text(encoding="utf-8")]


def test_undo_across_two_drawings_saves_each_in_its_own_file(tmp_path):
    two_drawings(tmp_path)
    one, two = tmp_path / "One.oswdrw", tmp_path / "Two.oswdrw"
    S.call("open_part", {"path": str(one)})
    S.call("drawing_add_note", {"text": "Changed", "x": 40, "y": 20})
    S.call("open_part", {"path": str(two)})
    doc = S.APP.active_doc
    S.call("undo")
    assert "Changed" in json.dumps(doc.drawing) and S.call("get_model")["drawing_document"] == str(one.resolve())
    S.call("save_drawing_document")
    assert notes(one) == ["Note One", "Changed"] and notes(two) == ["Note Two"]
    S.call("redo")
    assert "Note Two" in json.dumps(doc.drawing) and S.call("get_model")["drawing_document"] == str(two.resolve())
    S.call("drawing_add_note", {"text": "Third", "x": 60, "y": 20})
    S.call("save_drawing_document")
    assert notes(one) == ["Note One", "Changed"] and notes(two) == ["Note Two", "Third"]


def test_undo_past_a_drawing_opened_without_an_undo_step_of_its_own(tmp_path):
    """The part was saved in between, so opening the other drawing took no undo step: the one before is One's."""
    two_drawings(tmp_path)
    S.call("open_part", {"path": str(tmp_path / "One.oswdrw")})
    S.call("drawing_add_note", {"text": "Changed", "x": 40, "y": 20})
    S.call("save_part")
    S.call("open_part", {"path": str(tmp_path / "Two.oswdrw")})
    S.call("undo")
    S.call("save_drawing_document")
    assert notes(tmp_path / "Two.oswdrw") == ["Note Two"] and notes(tmp_path / "One.oswdrw") == ["Note One"]


@pytest.mark.parametrize("path", [None, "Bracket.oswdrw"])
def test_a_drawing_never_saved_does_not_take_the_place_of_the_one_opened(tmp_path, path):
    """The opened one has the very name a drawing without a file is saved under."""
    two_drawings(tmp_path, second="Bracket")
    taken = tmp_path / "Bracket.oswdrw"
    was = taken.read_bytes()
    S.call("drawing_new", {})
    S.call("drawing_add_note", {"text": "Third", "x": 40, "y": 20})
    S.call("open_part", {"path": str(taken)})
    S.call("undo")
    doc = S.APP.active_doc
    assert "Third" in json.dumps(doc.drawing) and "drawing_document" not in S.call("get_model")
    args = {} if path is None else {"path": str(tmp_path / path)}
    with pytest.raises(S.CommandError, match="Bracket.oswdrw is another drawing"):
        S.call("save_drawing_document", args)
    S.call("drawing_add_note", {"text": "Changed", "x": 60, "y": 20})  # (nothing to redo any more)
    with pytest.raises(S.CommandError, match="Bracket.oswdrw is another drawing"):
        S.call("save_drawing_document", args)
    assert taken.read_bytes() == was
    S.call("save_drawing_document", {"path": str(tmp_path / "Own.oswdrw")})
    assert notes(tmp_path / "Own.oswdrw") == ["Changed", "Third"]
    S.call("undo")
    S.call("save_drawing_document")
    assert "Changed" not in (tmp_path / "Own.oswdrw").read_text(encoding="utf-8") and taken.read_bytes() == was


def test_a_failed_batch_gives_the_drawing_its_file_back(tmp_path):
    two_drawings(tmp_path)
    S.call("open_part", {"path": str(tmp_path / "One.oswdrw")})
    S.call("drawing_add_note", {"text": "Changed", "x": 40, "y": 20})
    with pytest.raises(S.CommandError):
        S.call("batch", {"commands": [{"name": "open_part", "args": {"path": str(tmp_path / "Two.oswdrw")}},
                                      {"name": "extrude", "args": {"sketch": "None", "depth": 1}}]})
    S.call("save_drawing_document")
    assert notes(tmp_path / "Two.oswdrw") == ["Note Two"] and notes(tmp_path / "One.oswdrw") == ["Note One", "Changed"]


# --- 6. recovery copies ------------------------------------------------------------------------------------------

def crashed():
    """The session dies: its recovery folder stays, under a process id that is not running any more."""
    d = recovery.session_dir()
    dead = d.with_name("999999999-1")
    shutil.copytree(d, dead)
    recovery.clean_exit()
    for name in list(S.APP.documents):
        S.close_document(name)
    return S.call("list_recovered")["recovered"]


@pytest.mark.parametrize("names", [("A B", "A_B"), ("part", "PART"), ("\u00e9", "\u00e8"), ("x" * 90 + "1", "x" * 90 + "2"),
                                   ("A B", "A_B", "A_B-2")])
def test_every_document_has_its_own_recovery_copy(names):
    for i, n in enumerate(names):
        block(n, 3 + i)
    assert recovery.save_now(S.APP) == list(names)
    assert recovery.save_now(S.APP) == []
    found = crashed()
    assert sorted(e["name"] for e in found) == sorted(names)
    for e in found:
        S.call("recover_document", {"id": e["id"]})
        want = 40 * 20 * (3 + names.index(e["name"]))
        assert S.APP.active == e["name"] and S.APP.active_doc.body.volume == pytest.approx(want, rel=1e-6)


def test_saving_one_document_keeps_the_copy_of_another(tmp_path):
    for n in ("A", "A.B", "A B", "A_B"):
        block(n)
    recovery.save_now(S.APP)
    S.call("activate_document", {"name": "A"})
    S.call("save_part", {"path": str(tmp_path / "A.oswprt")})
    S.call("close_document", {"name": "A B"})
    recovery.save_now(S.APP)
    assert sorted(e["name"] for e in crashed()) == ["A.B", "A_B"]


def test_a_locked_old_copy_does_not_stop_the_new_ones(monkeypatch):
    """Windows: a virus scanner or a backup has the old copy open, so it cannot be deleted for now."""
    block("Old")
    recovery.save_now(S.APP)
    old = recovery.session_dir() / "Old.oswprt"
    S.call("close_document")
    block("New")
    unlink = Path.unlink

    def locked(self, *a, **k):
        if self.name == old.name:
            raise PermissionError(13, "in use", str(self))
        return unlink(self, *a, **k)

    with monkeypatch.context() as m:
        m.setattr(Path, "unlink", locked)
        assert recovery.save_now(S.APP) == ["New"]
        assert old.exists() and old.with_name("New.oswprt").is_file()
    recovery.save_now(S.APP)  # (free again: it goes with the next copies)
    assert not old.exists()
    assert [e["name"] for e in crashed()] == ["New"]


def test_copies_of_an_earlier_version_are_still_offered():
    doc = block("Old one")
    dead = recovery.root() / "999999999-1"
    dead.mkdir(parents=True)
    (dead / "Old_one.json").write_text(json.dumps({"name": "Old one", "kind": "part", "path": None, "saved": 1.0}))
    (dead / "Old_one.oswprt").write_text(json.dumps(doc.to_dict()))
    e, = S.call("list_recovered")["recovered"]
    S.call("close_document")
    S.call("recover_document", {"id": e["id"]})
    assert S.APP.active == "Old one" and S.APP.active_doc.body.volume == pytest.approx(40 * 20 * 5, rel=1e-6)
    assert not dead.exists()


# --- what is active after a command that was for another document --------------------------------------------------

def test_closing_the_active_document_from_another_ones_page_shows_that_one():
    for name in ("C", "A", "B"):
        S.call("new_part", {"name": name})
    S.call("close_document", {"name": "B"}, document=ident("A"))
    assert S.APP.active == "A" and set(S.APP.documents) == {"A", "C"}


def test_closing_without_a_name_closes_the_document_it_was_for():
    for name in ("A", "B", "C"):
        S.call("new_part", {"name": name})
    S.call("close_document", {}, document=ident("A"))
    assert S.APP.active == "C" and set(S.APP.documents) == {"B", "C"}
