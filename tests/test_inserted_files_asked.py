"""The question before shapes are stored for others (openswx/system/insertask.py): a file that the user did not give on this
computer goes along only when they say so.

`received` makes a part as somebody else would send it: it names files here that the user of this computer never chose."""

# ruff: noqa: F811 (fixtures are imported, then asked for by name)

from __future__ import annotations

import json
from pathlib import Path

import pytest

pytest.importorskip("openswx_collab_core")
pytest.importorskip("httpx")
pytest.importorskip("msgpack")

from openswx import session as S  # noqa: E402
from openswx.collab import doc as D  # noqa: E402
from openswx.core import advanced, inserted  # noqa: E402
from openswx.files import local  # noqa: E402
from openswx.system import insertask, shares  # noqa: E402
from test_collab_doc import _home  # noqa: E402, F401
from test_files_asm_move import serve  # noqa: E402
from test_files_asm_plan import put_in  # noqa: E402
from test_files_transfer import docs, events, net, server, trash  # noqa: E402, F401
from test_inserted_shapes import (CUBE, HOST, KEY, asked, cube_file, go_cloud, host, insert, opened, other_client,  # noqa: E402, F401
                                  the, touched, vol)


@pytest.fixture(autouse=True)
def _nothing_asked_before(_home, monkeypatch):
    monkeypatch.setattr(shares, "_inserted", set())
    insertask.reset()
    yield
    insertask.reset()


def received(path: Path, *files: Path) -> Path:
    """A part with a block and `files` inserted, by somebody else; closed."""
    host()
    for i, f in enumerate(files):
        S.call("insert_part", {"path": str(f), "merge": False, "position": [0, 0, 50 * i]}, "agent")
    path.parent.mkdir(parents=True, exist_ok=True)
    S.save_part(str(path))
    S.APP.documents.clear()
    advanced._PART_CACHE.clear()
    advanced._LAST.clear()
    return path


def assembly(path: Path, **parts: Path) -> Path:
    data = {"format": "openswx-assembly", "version": 1, "name": path.stem, "mate_counter": 0, "mates": [], "components": [
        {"name": f"{n}-1", "part": json.loads(p.read_text(encoding="utf-8")), "link": None, "x": [0, 0, 0, 0, 0, 0],
         "fixed": True, "file": str(p)} for n, p in parts.items()]}
    path.write_text(json.dumps(data), encoding="utf-8")
    return put_in(path)  # (the parts themselves are not what these tests ask about)


def ui(name, /, **args):
    return S.call(name, args, "ui")


def agent(name, /, **args):
    with S.serving():
        return S.call(name, args, "agent")


def shapes(server) -> dict[str, list[bool]]:
    """{cloud part: whether each inserted part in it has a shape}."""
    return {server.docs[i]["name"]: [bool(f.get(KEY)) for f in c["features"] if f["type"] == "insert_part"]
            for i, c in server.contents.items() if server.kinds[i] == "part"}


ROUTES = ["share", "share assembly", "move", "move open", "copy", "copy open", "move folder", "move assembly", "copy assembly"]


def route(how: str, docs: Path, secret: Path):
    """The part Plate, which uses `secret`, on its way into the Cloud; what to call (again)."""
    folder = docs / "Box" if how == "move folder" else docs
    plate = received(folder / "Plate.oswprt", secret)
    key, name = "Plate.oswprt", "files_copy" if "copy" in how else "files_move"
    if "assembly" in how:
        asm, key = assembly(docs / "Rig.oswasm", Plate=plate), "Rig.oswasm"
    if how in ("share", "move open", "copy open"):
        ui("open_part", path=str(plate))
    if how == "share assembly":
        ui("open_part", path=str(asm))
    if "share" in how:
        return lambda who=ui, **kw: who("collab_enable", project="p1", **kw)
    key = "Box" if how == "move folder" else key
    more = {"confirm_assemblies": "move"} if how == "move assembly" else {}
    return lambda who=ui, **kw: who(name, root="local", key=key, to_root="cloud", to_key="project:p1", **more, **kw)


@pytest.fixture
def secret(tmp_path):
    return cube_file(tmp_path / "mine" / "Secret.oswprt")


# ---------------------------------------------------------------------------------- on the way into the Cloud


@pytest.mark.parametrize("answer", ["upload", "without", "refuse"])
@pytest.mark.parametrize("how", ROUTES)
def test_every_route_asks_before_anything_is_done(server, trash, docs, net, events, secret, opened, asked, how, answer):
    serve(server, net)
    go = route(how, docs, secret)
    files = sorted(p.name for p in docs.rglob("*.*"))
    opened.clear()
    asked.clear()
    q = go()
    assert q["needs"] == "inserted_files" and q["without"] is True
    assert [(f["path"], f["name"]) for f in q["files"]] == [(str(secret), "Secret.oswprt")]
    assert q["files"][0]["used"] == ["Insert Part1 in Plate"] and q["parts"] == ["Insert Part1 in Plate"]
    assert opened == [] and events == [] and server.contents == {} and server.blobs == {} and server.folders == {}
    assert sorted(p.name for p in docs.rglob("*.*")) == files
    ui("answer_inserted_files", id=q["id"], answer=answer)
    out = go()
    if answer == "refuse":
        assert out["needs"] == "inserted_files" and server.contents == {}
        return
    assert "needs" not in out and shapes(server) == {"Plate": [answer == "upload"]}
    said = out.get("warning", "")
    assert ("Insert Part1 has no shape in the cloud part: Secret.oswprt was left out. Use Update from File" in said) == (answer == "without")
    assert str(secret) not in said


def test_yes_is_remembered_and_without_is_not(server, trash, docs, net, secret):
    go = route("copy", docs, secret)
    ui("answer_inserted_files", id=go()["id"], answer="without")
    go()
    q = go()
    assert q["needs"] == "inserted_files"
    ui("answer_inserted_files", id=q["id"], answer="upload")
    go()
    insertask.reset()  # (as after a restart)
    assert "needs" not in go()


def test_a_file_the_user_inserted_or_one_that_is_not_there_is_not_asked_about(server, trash, docs, net, tmp_path, secret):
    host()
    insert(str(secret), merge=False)
    S.save_part(str(docs / "Mine.oswprt"))
    S.APP.documents.clear()
    gone = cube_file(tmp_path / "Gone.oswprt")
    received(docs / "Theirs.oswprt", gone)
    gone.unlink()
    for key in ("Mine.oswprt", "Theirs.oswprt"):
        assert "needs" not in ui("files_copy", root="local", key=key, to_root="cloud", to_key="project:p1")
    assert shapes(server) == {"Mine": [True], "Theirs": [False]}


@pytest.mark.parametrize("shown", [True, False])
@pytest.mark.parametrize("answer", ["upload", "without"])
def test_a_file_inside_an_inserted_file(server, trash, docs, net, tmp_path, secret, answer, shown):
    """The user gave Mid.oswprt, which somebody else made. Without the file in it, nothing of it goes."""
    mid = received(tmp_path / "Mid.oswprt", secret)
    host()
    insert(str(mid), merge=False)
    S.save_part(str(docs / "Plate.oswprt"))
    if not shown:
        S.APP.documents.clear()

    def go():
        return ui("files_copy", root="local", key="Plate.oswprt", to_root="cloud", to_key="project:p1")
    q = go()
    assert [(f["name"], f["used"]) for f in q["files"]] == [("Secret.oswprt", ["Insert Part1 in Mid.oswprt"])]
    assert q["parts"] == ["Insert Part1 in Plate"]
    ui("answer_inserted_files", id=q["id"], answer=answer)
    out = go()
    assert shapes(server) == {"Plate": [answer == "upload"]}
    if answer == "without":
        assert "Mid.oswprt uses Secret.oswprt, which was left out" in out["warning"]


@pytest.mark.parametrize("shown", [True, False])
def test_a_file_that_was_not_given_is_not_looked_through_unless_it_is_shown(server, trash, docs, net, tmp_path, secret, opened, shown):
    mid = received(tmp_path / "Mid.oswprt", secret)
    go = route("copy open" if shown else "copy", docs, mid)
    q = go()
    assert [f["name"] for f in q["files"]] == ["Mid.oswprt", "Secret.oswprt"][:1 + shown]
    ui("answer_inserted_files", id=q["id"], answer="upload")
    if not shown:
        q = go()
        assert [f["name"] for f in q["files"]] == ["Secret.oswprt"] and server.contents == {}
        ui("answer_inserted_files", id=q["id"], answer="upload")
    go()
    assert shapes(server) == {"Plate": [True]}


@pytest.mark.parametrize("answer", ["upload", "without"])
def test_an_answer_is_for_the_files_it_was_about(server, trash, docs, net, tmp_path, secret, answer):
    go = route("move", docs, secret)
    q = go()
    other = cube_file(tmp_path / "mine" / "Other.oswprt")
    plate = docs / "Plate.oswprt"
    d = json.loads(plate.read_text(encoding="utf-8"))
    d["features"][-1]["params"]["path"] = str(other)
    plate.write_text(json.dumps(d), encoding="utf-8")
    ui("answer_inserted_files", id=q["id"], answer=answer)
    q = go()
    assert [f["name"] for f in q["files"]] == ["Other.oswprt"] and server.contents == {}


def test_all_the_parts_of_an_assembly_are_one_question(server, trash, docs, net, tmp_path, secret):
    other = cube_file(tmp_path / "mine" / "Other.oswprt")
    parts = {"A": received(docs / "A.oswprt", secret), "B": received(docs / "B.oswprt", other, secret), "C": cube_file(docs / "C.oswprt")}
    assembly(docs / "Rig.oswasm", **parts)

    def go():
        return ui("files_move", root="local", key="Rig.oswasm", to_root="cloud", to_key="project:p1", confirm_assemblies="move")
    q = go()
    assert {f["name"]: f["used"] for f in q["files"]} == {
        "Secret.oswprt": ["Insert Part1 in A", "Insert Part2 in B"], "Other.oswprt": ["Insert Part1 in B"]}
    ui("answer_inserted_files", id=q["id"], answer="upload")
    go()
    assert shapes(server) == {"A": [True], "B": [True, True], "C": []}


def test_a_move_that_was_interrupted_asks_only_about_what_is_not_there_yet(server, trash, docs, net, tmp_path, secret):
    other = cube_file(tmp_path / "mine" / "Other.oswprt")
    assembly(docs / "Rig.oswasm", A=received(docs / "A.oswprt", secret), B=received(docs / "B.oswprt", other))

    def go():
        return ui("files_move", root="local", key="Rig.oswasm", to_root="cloud", to_key="project:p1", confirm_assemblies="move")
    ui("answer_inserted_files", id=go()["id"], answer="without")
    server.refuse["B"] = (500, "try later")
    assert go()["failed"] and shapes(server) == {"A": [False]}
    server.refuse.clear()
    q = go()
    assert [f["name"] for f in q["files"]] == ["Other.oswprt"]
    ui("answer_inserted_files", id=q["id"], answer="upload")
    assert not go()["failed"] and shapes(server) == {"A": [False], "B": [True]}


# ------------------------------------------------------------------------------------------- agents and scripts


@pytest.mark.parametrize("answer", ["upload", "without", "refuse"])
@pytest.mark.parametrize("how", ["share", "copy", "move assembly"])
def test_an_agent_waits_for_the_user(server, trash, docs, net, events, secret, how, answer):
    serve(server, net)
    go = route(how, docs, secret)
    q = go(agent)
    assert q["needs"] == "inserted_files" and q["waiting_for"] == "user" and "Secret.oswprt" in q["message"]
    assert str(secret) not in json.dumps(q) and "id" not in q
    assert go(agent)["needs"] == "inserted_files" and events == [] and server.contents == {}
    [r] = ui("inserted_file_requests")["requests"]  # (asked once)
    assert r["files"][0]["path"] == str(secret)
    for name, args in (("inserted_file_requests", {}), ("answer_inserted_files", {"id": r["id"], "answer": "upload"})):
        with pytest.raises(S.CommandError, match="is for the user"):
            agent(name, **args)
        assert not S.COMMANDS[name]["mcp"]
    assert ui("answer_inserted_files", id=r["id"], answer=answer) == {"requests": []}
    if answer == "refuse":
        with pytest.raises(S.CommandError, match="the user refused"):
            go(agent)
        assert server.contents == {}
        assert go()["needs"] == "inserted_files"  # (the user is still asked for themselves)
    else:
        go(agent)
        assert shapes(server) == {"Plate": [answer == "upload"]}


def test_an_agent_with_a_workspace(server, trash, docs, net, monkeypatch, secret):
    """A file outside the workspace is not read for it, so there is nothing to ask; one inside is asked about."""
    inside = cube_file(docs / "In.oswprt")
    received(docs / "Plate.oswprt", secret, inside)
    monkeypatch.setattr(shares, "_parts", set())
    monkeypatch.setenv("OPENSWX_WORKSPACE", str(docs))

    def go():
        return agent("files_copy", root="local", key="Plate.oswprt", to_root="cloud", to_key="project:p1")
    q = go()
    assert [f["name"] for f in q["files"]] == ["In.oswprt"] and "Secret" not in json.dumps(q)
    [r] = ui("inserted_file_requests")["requests"]
    ui("answer_inserted_files", id=r["id"], answer="upload")
    go()
    assert shapes(server) == {"Plate": [False, True]}


def test_the_users_question_is_no_agents_request(server, trash, docs, net, secret):
    go = route("copy", docs, secret)
    revision = insertask.REVISION[0]
    q = go()
    assert ui("inserted_file_requests") == {"requests": []} and insertask.REVISION[0] == revision
    for bad in ({"id": "nope", "answer": "upload"}, {"id": q["id"], "answer": "maybe"}):
        with pytest.raises(S.CommandError):
            ui("answer_inserted_files", **bad)


def test_a_batch_a_macro_and_a_script_say_so(server, trash, docs, net, tmp_path, secret):
    args = {"root": "local", "key": "Plate.oswprt", "to_root": "cloud", "to_key": "project:p1"}
    received(docs / "Plate.oswprt", secret)
    with pytest.raises(S.CommandError, match="not in a batch or a macro"):
        ui("batch", commands=[{"name": "files_copy", "args": args}])
    macro = tmp_path / "m.py"
    macro.write_text(f"S.files_copy(**{args!r})", encoding="utf-8")
    with pytest.raises(S.CommandError, match="not in a batch or a macro"):
        ui("run_macro", path=str(macro))
    with pytest.raises(S.CommandError, match="run_as_user"):
        S.files_copy(**args)
    assert server.contents == {} and insertask._open == {}


def test_two_inserts_of_an_agent_are_two_questions(server, net, tmp_path):
    mids = [received(tmp_path / f"Mid{i}.oswprt", cube_file(tmp_path / f"In{i}.oswprt")) for i in (1, 2)]
    host()
    go_cloud(net)
    for m in mids:
        assert agent("insert_part", path=str(m), merge=False)["needs"] == "inserted_files"
    assert [r["files"][0]["name"] for r in ui("inserted_file_requests")["requests"]] == ["In1.oswprt", "In2.oswprt"]


def test_agents_questions_are_limited(server, trash, docs, net, tmp_path):
    for i in range(insertask.MAX_REQUESTS + 1):
        received(docs / f"P{i}.oswprt", cube_file(tmp_path / f"F{i}.oswprt"))
    def go(i):
        return agent("files_copy", root="local", key=f"P{i}.oswprt", to_root="cloud", to_key="project:p1")
    for i in range(insertask.MAX_REQUESTS):
        go(i)
    with pytest.raises(S.CommandError, match="already have 5 questions"):
        go(insertask.MAX_REQUESTS)


# --------------------------------------------------------------------------- an answer is for the request it was given to


@pytest.mark.parametrize("whose", ["agent", "user"])
def test_without_is_for_the_one_who_was_asked(server, trash, docs, net, secret, whose):
    go = route("copy", docs, secret)
    first, other = (agent, ui) if whose == "agent" else (ui, agent)
    q = go(first)
    id_ = q.get("id") or ui("inserted_file_requests")["requests"][0]["id"]
    ui("answer_inserted_files", id=id_, answer="without")
    assert go(other)["needs"] == "inserted_files" and server.contents == {}
    assert "needs" not in go(first) and shapes(server) == {"Plate": [False]}


@pytest.mark.parametrize("fails", ["the server", "the file", "the target"])
def test_without_ends_with_the_next_attempt_also_when_that_fails(server, trash, docs, net, secret, fails):
    go = route("move", docs, secret)
    ui("answer_inserted_files", id=go()["id"], answer="without")
    plate, text = docs / "Plate.oswprt", (docs / "Plate.oswprt").read_text(encoding="utf-8")
    if fails == "the server":
        server.refuse["Plate"] = (500, "try later")
        assert go()["failed"]
    elif fails == "the file":
        plate.write_text("{", encoding="utf-8")
        assert go()["failed"]
        plate.write_text(text, encoding="utf-8")
    else:
        server.refuse["Plate"] = (403, "no")
        go()
    server.refuse.clear()
    assert go()["needs"] == "inserted_files" and server.contents == {}


def test_without_is_not_for_another_place(server, trash, docs, net, secret):
    go = route("copy", docs, secret)
    ui("answer_inserted_files", id=go()["id"], answer="without")
    moved = ui("files_move", root="local", key="Plate.oswprt", to_root="cloud", to_key="project:p1")
    assert moved["needs"] == "inserted_files"
    ui("open_part", path=str(docs / "Plate.oswprt"))
    assert ui("collab_enable", project="p1")["needs"] == "inserted_files" and server.contents == {}
    assert "needs" not in go()


def test_two_questions_for_one_request_add_up(server, trash, docs, net, tmp_path, secret):
    """A second file came up after the answer about the first one."""
    go = route("copy", docs, secret)
    ui("answer_inserted_files", id=go()["id"], answer="without")
    plate = docs / "Plate.oswprt"
    d = json.loads(plate.read_text(encoding="utf-8"))
    more = json.loads(json.dumps(d["features"][-1]))
    more.update(id="zz", name="Insert Part2")
    more["params"]["path"] = str(cube_file(tmp_path / "Other.oswprt"))
    d["features"].append(more)
    plate.write_text(json.dumps(d), encoding="utf-8")
    q = go()
    assert [f["name"] for f in q["files"]] == ["Other.oswprt"]
    ui("answer_inserted_files", id=q["id"], answer="upload")
    assert "needs" not in go() and shapes(server) == {"Plate": [False, True]}


def test_the_users_cancel_leaves_an_agents_refusal(server, trash, docs, net, secret):
    go = route("copy", docs, secret)
    go(agent)
    ui("answer_inserted_files", id=ui("inserted_file_requests")["requests"][0]["id"], answer="refuse")
    for answer in ("refuse", "without"):
        ui("answer_inserted_files", id=go()["id"], answer=answer)
        with pytest.raises(S.CommandError, match="the user refused"):
            go(agent)


# ----------------------------------------------------------------------------- a file is given for one inserted part


def copied(plate: Path, to: Path) -> Path:
    """The same content, as somebody else's part would have it."""
    to.write_text(plate.read_text(encoding="utf-8"), encoding="utf-8")
    return to


def asks(key: str) -> bool:
    out = ui("files_copy", root="local", key=key, to_root="cloud", to_key="project:p1")
    return out.get("needs") == "inserted_files"


@pytest.mark.parametrize("how", ["yes", "inserted"])
def test_what_was_given_for_one_part_is_not_given_for_another(server, trash, docs, net, secret, how):
    if how == "yes":
        go = route("copy", docs, secret)
        ui("answer_inserted_files", id=go()["id"], answer="upload")
        go()
    else:
        host()
        insert(str(secret), merge=False)
        S.save_part(str(docs / "Plate.oswprt"))
        S.APP.documents.clear()
    copied(docs / "Plate.oswprt", docs / "Theirs.oswprt")
    assert asks("Theirs.oswprt") and not asks("Plate.oswprt")


def test_a_copy_that_an_assembly_keeps_is_not_the_part_it_names(server, trash, docs, net, secret, tmp_path):
    host()
    insert(str(secret), merge=False)
    S.save_part(str(docs / "Plate.oswprt"))
    S.APP.documents.clear()
    assembly(docs / "Rig.oswasm", Plate=docs / "Plate.oswprt")
    (docs / "Plate.oswprt").rename(tmp_path / "gone.oswprt")
    copied(docs / "Rig.oswasm", docs / "Theirs.oswasm")
    assert asks("Theirs.oswasm")


def test_a_file_of_the_users_own_with_a_file_inside(server, trash, docs, net, tmp_path, secret):
    host()
    insert(str(secret), merge=False)
    S.save_part(str(tmp_path / "Mid.oswprt"))
    host()
    insert(str(tmp_path / "Mid.oswprt"), merge=False)
    S.save_part(str(docs / "Plate.oswprt"))
    S.APP.documents.clear()
    assert not asks("Plate.oswprt") and shapes(server) == {"Plate": [True]}


@pytest.mark.parametrize("restart", [False, True])
def test_what_the_user_gave_goes_with_the_part(server, trash, docs, net, secret, restart):
    """Save, Save As, a copy, rename and move inside openswx, undo."""
    doc = host()
    insert(str(secret), merge=False)
    ui("edit_feature", name="Boss-Extrude1", params={"depth": 9})
    ui("undo")
    ui("save_part", path=str(docs / "One.oswprt"))
    ui("save_part", path=str(docs / "Two.oswprt"))
    ui("files_rename", root="local", key="Two.oswprt", name="Three.oswprt")
    ui("files_mkdir", root="local", name="Box")
    ui("files_move", root="local", key="Three.oswprt", to_root="local", to_key="Box")
    ui("files_rename", root="local", key="Box", name="Crate")
    assert Path(doc.path) == (docs / "Crate" / "Three.oswprt").resolve()
    if restart:
        S.APP.documents.clear()
        shares._inserted.clear()
    assert not asks("One.oswprt") and not asks("Crate/Three.oswprt")


PLACES = ["saved over", "a copy saved over", "renamed", "moved", "its folder renamed", "its folder deleted", "deleted", "moved to the Cloud"]


@pytest.mark.parametrize("how", PLACES)
@pytest.mark.parametrize("restart", [False, True])
def test_another_part_in_the_place_of_the_users(server, trash, docs, net, tmp_path, monkeypatch, secret, restart, how):
    """What the user gave was for the part that was there. `Theirs` names the same file, in a feature with the same id."""
    monkeypatch.setenv("OPENSWX_TEST_TRASH", str(tmp_path / "bin"))
    monkeypatch.setattr("openswx.files.transfer.trash", local.trash)
    mine = docs / "Box" / "Mine.oswprt"
    mine.parent.mkdir()
    host()
    insert(str(secret), merge=False)
    ui("save_part", path=str(mine))
    S.APP.documents.clear()
    theirs = copied(mine, docs / "Theirs.oswprt")
    assert asks("Theirs.oswprt") and not asks("Box/Mine.oswprt")
    if how == "saved over":
        ui("open_part", path=str(theirs))
        ui("save_part", path=str(mine))
        S.APP.documents.clear()
    elif how == "a copy saved over":
        ui("open_part", path=str(theirs))
        S.APP.doc.save_copy(str(mine))
        S.APP.documents.clear()
    elif how == "renamed":
        ui("files_rename", root="local", key="Box/Mine.oswprt", name="Old.oswprt")
        assert not asks("Box/Old.oswprt")
    elif how == "moved":
        ui("files_move", root="local", key="Box/Mine.oswprt", to_root="local", to_key=None)
        assert not asks("Mine.oswprt")
    elif how == "its folder renamed":
        ui("files_rename", root="local", key="Box", name="Crate")
        assert not asks("Crate/Mine.oswprt")
    elif how == "its folder deleted":
        ui("files_delete", root="local", key="Box")
    elif how == "deleted":
        ui("files_delete", root="local", key="Box/Mine.oswprt")
    else:
        assert "needs" not in ui("files_move", root="local", key="Box/Mine.oswprt", to_root="cloud", to_key="project:p1")
    if restart:
        shares._inserted.clear()
    if "saved over" not in how:
        assert not mine.exists()
        mine.parent.mkdir(exist_ok=True)
        copied(theirs, mine)
    assert asks("Box/Mine.oswprt")


def test_the_design_library_forgets_too(server, net, tmp_path, monkeypatch, secret):
    from openswx.commands.more import library
    monkeypatch.setattr(library, "_library_dir", lambda: tmp_path)
    (tmp_path / "parts").mkdir()
    doc = host()
    insert(str(secret), merge=False)
    ui("save_library_feature", name="Mine", features=["Insert Part1"])
    added = Path(ui("add_part_to_design_library")["added"])
    fid = the(doc, "Insert Part1")["id"]
    for f in (tmp_path / "Mine.oswlib", added):
        assert shares.gave_inserted([shares.of_file(f)], fid, str(secret))
        ui("delete_library_item", path=str(f))
        assert not shares.gave_inserted([shares.of_file(f)], fid, str(secret))
        shares._inserted.clear()
        assert not shares.gave_inserted([shares.of_file(f)], fid, str(secret))


@pytest.mark.parametrize("folder", [False, True])
def test_a_link_that_is_renamed_or_deleted_changes_nothing(server, trash, docs, net, tmp_path, monkeypatch, secret, folder):
    monkeypatch.setenv("OPENSWX_TEST_TRASH", str(tmp_path / "bin"))
    real = docs / "Box" / "One.oswprt"
    real.parent.mkdir()
    host()
    insert(str(secret), merge=False)
    ui("save_part", path=str(real))
    S.APP.documents.clear()
    link = docs / ("Link" if folder else "Link.oswprt")
    try:
        link.symlink_to(real.parent if folder else real, target_is_directory=folder)
    except OSError:
        pytest.skip("this system does not let the tests make links")
    ui("files_rename", root="local", key=link.name, name="Other" + link.suffix)
    assert not asks("Box/One.oswprt")
    ui("files_delete", root="local", key="Other" + link.suffix)
    assert real.exists() and not asks("Box/One.oswprt")


def test_a_new_name_that_differs_only_in_case_is_the_same_part(server, trash, docs, net, secret):
    host()
    insert(str(secret), merge=False)
    ui("save_part", path=str(docs / "One.oswprt"))
    S.APP.documents.clear()
    ui("files_rename", root="local", key="One.oswprt", name="ONE.oswprt")
    assert not asks("ONE.oswprt")


def test_open_parts_that_were_never_saved(server, trash, docs, net, secret):
    """The user's own insert goes along with an assembly on screen; nothing about the open part is kept on disk."""
    host()
    insert(str(secret), merge=False)
    assert not shares.path().with_name("inserted_files.json").exists()
    name = S.APP.active
    S.new_assembly("Rig")
    S.insert_component(name)
    out = ui("collab_enable", project="p1")
    assert "needs" not in out and [True] in shapes(server).values()


def test_into_the_cloud_and_out_again(server, net, tmp_path, secret):
    doc = host()
    name = insert(str(secret), merge=False)["feature"]
    ui("collab_enable", project="p1")
    assert D.client_for(doc) is not None
    assert "needs" not in ui("update_inserted_part", name=name)
    ui("collab_disable")
    assert "needs" not in ui("update_inserted_part", name=name)
    ui("save_part", path=str(tmp_path / "Local.oswprt"))
    assert "needs" not in ui("update_inserted_part", name=name)


@pytest.mark.parametrize("into", ["local", "cloud"])
def test_a_library_feature_of_the_users_own(server, net, tmp_path, monkeypatch, secret, into):
    from openswx.commands.more import library
    monkeypatch.setattr(library, "_library_dir", lambda: tmp_path)
    host()
    insert(str(secret), merge=False)
    ui("save_library_feature", name="Mine", features=["Insert Part1"])
    doc = host()
    if into == "cloud":
        go_cloud(net)
    assert "needs" not in ui("insert_library_feature", name="Mine")
    if into == "local":
        assert "needs" not in ui("collab_enable", project="p1")
    assert inserted.holds(the(doc, "Insert Part1"))
    copied(tmp_path / "Mine.oswlib", tmp_path / "Theirs.oswlib")
    assert ui("insert_library_feature", name="Theirs")["needs"] == "inserted_files"


def test_the_question_names_the_project_and_shows_names_as_plain_text(server, trash, docs, net, secret):
    plate = received(docs / "Plate.oswprt", secret)
    d = json.loads(plate.read_text(encoding="utf-8"))
    d["features"][-1]["name"] = "\u202e" + "N" * 5000
    plate.write_text(json.dumps(d), encoding="utf-8")
    args = {"root": "local", "key": "Plate.oswprt", "to_root": "cloud", "to_key": "project:p1"}
    q = ui("files_copy", **args)
    assert q["project"] == server.projects["p1"]["name"] and q["project"] in q["message"]
    [used] = q["files"][0]["used"]
    assert "\u202e" not in used and len(used) < 200 and q["parts"] == [used]
    r = agent("files_copy", **args)
    assert r["project"] == q["project"] and len(r["message"]) < 1000


# --------------------------------------------------------------------------------------- into a cloud part


@pytest.mark.parametrize("how", ["insert_part", "mirror_part", "update_inserted_part", "edit_feature", "redefine_feature"])
def test_a_received_file_put_into_a_cloud_part(server, net, tmp_path, secret, how):
    mid = received(tmp_path / "Mid.oswprt", secret)
    doc = host()
    cube = cube_file(tmp_path / "Cube.oswprt")
    insert(str(cube), merge=False)
    _, c = go_cloud(net)
    args = {"insert_part": {"path": str(mid)}, "mirror_part": {"path": str(mid)}, "update_inserted_part": {"name": "Insert Part1", "path": str(mid)},
            "edit_feature": {"name": "Insert Part1", "params": {"path": str(mid)}},
            "redefine_feature": {"name": "Insert Part1", "command_name": "insert_part", "path_was": str(cube), "args": {"path": str(mid), "merge": False}}}[how]
    was, sent = json.dumps(doc.to_dict()), len(net.changes(c.doc_id))
    q = ui(how, **args)
    assert q["needs"] == "inserted_files" and q["without"] is False
    assert [(f["name"], f["used"]) for f in q["files"]] == [("Secret.oswprt", ["Insert Part1 in Mid.oswprt"])]
    assert json.dumps(doc.to_dict()) == was and len(net.changes(c.doc_id)) == sent and D.client_for(doc) is c
    with pytest.raises(S.CommandError, match="where it is offered"):
        ui("answer_inserted_files", id=q["id"], answer="without")
    ui("answer_inserted_files", id=q["id"], answer="upload")
    out = ui(how, **args)
    assert "needs" not in out and len(net.changes(c.doc_id)) == sent + 1
    name = doc.features[-1]["name"]
    assert inserted.holds(the(doc, name)) and the(doc, name)["params"]["path"] == str(mid)
    assert "needs" not in ui("update_inserted_part", name=name)


def test_a_local_part_that_follows_its_files_asks_nothing(tmp_path, secret):
    mid = received(tmp_path / "Mid.oswprt", secret)
    doc = host()
    assert "needs" not in insert(str(mid), merge=False) and doc.body.volume == vol(2 * HOST + CUBE)
    assert ui("update_inserted_part", name="Insert Part1")["changed"] is False


def test_a_library_feature_that_names_a_file(server, net, tmp_path, monkeypatch, secret):
    from openswx.commands.more import library
    monkeypatch.setattr(library, "_library_dir", lambda: tmp_path)
    (tmp_path / "Theirs.oswlib").write_text(json.dumps({"features": [
        {"name": "Insert Part1", "type": "insert_part", "params": {"path": str(secret), "merge": False}}]}), encoding="utf-8")
    doc = host()
    _, c = go_cloud(net)
    q = ui("insert_library_feature", name="Theirs")
    assert q["needs"] == "inserted_files" and [f["name"] for f in q["files"]] == ["Secret.oswprt"] and len(doc.features) == 2
    ui("answer_inserted_files", id=q["id"], answer="upload")
    ui("insert_library_feature", name="Theirs")
    assert doc.body.volume == vol(HOST + CUBE)


@pytest.mark.parametrize("how", ["insert", "move"])
def test_the_files_that_a_step_file_uses(server, trash, docs, net, tmp_path, monkeypatch, how):
    from test_step_files import _set
    main, *others = _set(tmp_path / "set", "Main", [10, 20], monkeypatch)
    doc = host()
    if how == "move":
        insert(str(main), merge=False)
        S.save_part(str(docs / "Plate.oswprt"))
        S.APP.documents.clear()

        def go():
            return ui("files_copy", root="local", key="Plate.oswprt", to_root="cloud", to_key="project:p1")
    else:
        go_cloud(net)

        def go():
            return insert(str(main), merge=False)
    q = go()
    assert q["needs"] == "inserted_files" and sorted(f["name"] for f in q["files"]) == sorted(p.name for p in others)
    ui("answer_inserted_files", id=q["id"], answer="upload")
    assert "needs" not in go()
    if how == "move":
        assert shapes(server) == {"Plate": [True]}
    else:
        assert inserted.holds(doc.features[-1])


def test_a_file_that_shows_only_when_it_is_read_is_asked_about(server, net, tmp_path, monkeypatch, secret):
    """Whatever makes a file read another one: the files that were read decide."""
    mid = received(tmp_path / "Mid.oswprt", secret)
    monkeypatch.setattr(inserted, "_names_in", lambda path: [])
    doc = host()
    go_cloud(net)
    q = insert(str(mid), merge=False)
    assert q["needs"] == "inserted_files" and [f["name"] for f in q["files"]] == ["Secret.oswprt"] and len(doc.features) == 2
    ui("answer_inserted_files", id=q["id"], answer="upload")
    assert "needs" not in insert(str(mid), merge=False)
    d, _ = other_client(doc.to_dict(as_shared=True))
    assert d.body.volume == vol(2 * HOST + CUBE)
