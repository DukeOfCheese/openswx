"""An agent's request that takes something of this computer into the Cloud asks the user first (openswx/system/insertask.py): one
question, that says what goes, where to and which files leave, and whose yes is for that request once."""

# ruff: noqa: F811 (fixtures are imported, then asked for by name)

from __future__ import annotations

import contextlib
import json
import threading
import time
from pathlib import Path

import pytest

pytest.importorskip("openswx_collab_core")
httpx = pytest.importorskip("httpx")
pytest.importorskip("msgpack")

from openswx import session as S  # noqa: E402
from openswx.collab import auth, commands_collab  # noqa: E402
from openswx.commands import files as commands_files  # noqa: E402
from openswx.files import asmmove, transfer  # noqa: E402
from openswx.files import cloud as files_cloud  # noqa: E402
from openswx.system import agentfiles, insertask  # noqa: E402
from test_collab_doc import _home  # noqa: E402, F401
from test_component_files_asked import COPY, SECRET, depths, rig  # noqa: E402
from test_files_asm_move import serve  # noqa: E402
from test_files_transfer import SERVER, Server, docs, events, net, server, trash  # noqa: E402, F401
from test_inserted_files_asked import _nothing_asked_before, agent, received, shapes, ui  # noqa: E402, F401
from test_inserted_shapes import asked, cube_file, go_cloud, host  # noqa: E402, F401
from test_overlap import Meanwhile, before  # noqa: E402
from test_step_files import _set  # noqa: E402


@pytest.fixture(autouse=True)
def _answers(server, net):
    serve(server, net)


def across(name, key, to="project:p1", **kw):
    return lambda who=agent, **more: who(name, root="local", key=key, to_root="cloud", to_key=to, **{**kw, **more})


def waiting() -> dict:
    [q] = ui("inserted_file_requests")["requests"]
    return q


def answer(choice="upload"):
    ui("answer_inserted_files", id=waiting()["id"], answer=choice)


ROUTES = {  # how it is called -> (what is asked: kind, name, whether a folder, files that go, files that leave)
    "copy part": ("copy", "Nut.oswprt", False, ["Nut.oswprt"], []),
    "move part": ("move", "Nut.oswprt", False, ["Nut.oswprt"], ["Nut.oswprt"]),
    "copy folder": ("copy", "Box", True, ["A.oswprt", "B.oswprt"], []),
    "move folder": ("move", "Box", True, ["A.oswprt", "B.oswprt"], ["A.oswprt", "B.oswprt"]),
    "copy assembly": ("copy", "Rig.oswasm", False, ["Nut.oswprt", "Rig.oswasm"], []),
    "move assembly": ("move", "Rig.oswasm", False, ["Nut.oswprt", "Rig.oswasm"], ["Nut.oswprt", "Rig.oswasm"]),
    "keep assembly": ("copy", "Rig.oswasm", False, ["Nut.oswprt", "Rig.oswasm"], []),
    "share part": ("share", "Nut", False, ["Nut"], []),
    "share assembly": ("share", "Rig.oswasm", False, ["Nut.oswprt", "Rig.oswasm"], []),
}


def route(how: str, docs):
    """What to call for `how`, with its files made."""
    what = how.split()[1]
    if what == "folder":
        for n, side in (("A", 2), ("B", 3)):
            cube_file(docs / "Box" / f"{n}.oswprt", side)
        return across(f"files_{how.split()[0]}", "Box")
    nut = cube_file(docs / "Job" / "Nut.oswprt", 4)
    file = rig(docs / "Job" / "Rig.oswasm", nut) if what == "assembly" else nut
    if how.startswith("share"):
        ui("open_part", path=str(file))
        return lambda who=agent, **kw: who("collab_enable", project="p1", **kw)
    if what == "assembly" and "copy" not in how:
        return across("files_move", "Job/Rig.oswasm", confirm_assemblies="move" if "move" in how else "copy")
    return across(f"files_{how.split()[0]}", f"Job/{file.name}")


@pytest.fixture(params=[False, True], ids=["", "workspace"])
def ws(request, docs, monkeypatch):
    if request.param:
        monkeypatch.setenv("OPENSWX_WORKSPACE", str(docs))


@pytest.mark.parametrize("how", ROUTES)
def test_every_route_asks_first(server, trash, docs, events, ws, how):
    go = route(how, docs)
    on_disk = {p: p.read_bytes() for p in docs.rglob("*.osw*")}
    kind, name, folder, files, leaving = ROUTES[how]
    told = go()
    assert told["needs"] == "inserted_files" and told["waiting_for"] == "user" and told["files"] == []
    assert told["goes"] == {"kind": kind, "name": name, "into": None, "org": "Robotics", "server": SERVER, "folder": folder, "count": len(files), "library": False, "notes": [], "account": "Signed in as Ada (id u1, no email address)",
                            "files": told["goes"]["files"], "leaving": told["goes"]["leaving"]}
    assert (sorted(told["goes"]["files"]), sorted(told["goes"]["leaving"])) == (files, leaving)
    assert str(docs) not in json.dumps(told).replace("\\\\", "\\")
    assert "Nothing was done" in told["message"]
    q = waiting()
    assert (sorted(f["name"] for f in q["goes"]["files"]), q["without"], q["project"]) == (files, False, told["project"])
    assert q["goes"]["name"] == name and all(str(docs) in p for p in q["goes"]["leaving"]) and len(q["goes"]["leaving"]) == len(leaving)
    assert go()["needs"] == "inserted_files" and waiting()["id"] == q["id"]  # (asked again: the same question)
    assert server.contents == {} and server.folders == {} and server.blobs == {} and events == []
    assert {p: p.read_bytes() for p in docs.rglob("*.osw*")} == on_disk
    answer()
    out = go()
    assert "needs" not in out and server.contents and ui("inserted_file_requests")["requests"] == []
    assert sorted(p.name for p in on_disk if not p.exists()) == leaving


@pytest.mark.parametrize("how", ROUTES)
def test_no_is_told_to_the_agent(server, trash, docs, events, how):
    go = route(how, docs)
    go()
    with pytest.raises(S.CommandError, match="answer is"):
        answer("without")  # (there is nothing to go without)
    answer("refuse")
    for _ in range(2):
        with pytest.raises(S.CommandError, match="the user refused.*Do not ask"):
            go()
    assert server.contents == {} and events == [] and ui("inserted_file_requests")["requests"] == []


@pytest.mark.parametrize("how", ROUTES)
def test_the_user_is_not_asked(server, trash, docs, how):
    assert "needs" not in route(how, docs)(ui) and server.contents


def test_a_yes_is_for_one_time(server, trash, docs):
    go = route("copy part", docs)
    go()
    answer()
    go()
    assert len(server.contents) == 1
    assert go()["needs"] == "inserted_files" and len(server.contents) == 1


def test_a_yes_is_for_that_request(server, trash, docs):
    go = route("copy part", docs)
    move = across("files_move", "Job/Nut.oswprt")
    folder = across("files_copy", "Job/Nut.oswprt", to="folder:f1")
    go()
    answer()
    server.folders["f1"] = {"id": "f1", "name": "Sub", "parent_id": None, "project_id": "p1"}
    for other in (move, folder):
        assert other()["needs"] == "inserted_files" and server.contents == {}
    assert "needs" not in go()


def test_a_move_that_became_a_copy_is_asked_again(server, trash, docs):
    """The arguments that say so are not what a request is known by: the question's own words are."""
    route("move assembly", docs)
    go = across("files_move", "Job/Rig.oswasm")
    go(confirm_assemblies="copy")
    answer()
    assert go(confirm_assemblies="move")["goes"]["kind"] == "move"
    assert server.contents == {} and (docs / "Job" / "Rig.oswasm").exists()


def test_when_more_would_go_it_is_asked_again(server, trash, docs):
    go = route("move folder", docs)
    go()
    answer()
    cube_file(docs / "Box" / "C.oswprt", 5)
    assert sorted(go()["goes"]["files"]) == ["A.oswprt", "B.oswprt", "C.oswprt"] and server.contents == {}
    answer()
    (docs / "Box" / "A.oswprt").unlink()  # (less is no matter)
    assert "needs" not in go() and sorted(depths(server)) == ["B", "C"]


def test_the_list_of_a_move_is_no_answer(server, trash, docs):
    """files_move shows an agent what goes and lets it confirm: that is the agent's word, not the user's."""
    route("move assembly", docs)
    go = across("files_move", "Job/Rig.oswasm")
    assert go()["needs"] == "confirm_assemblies" and ui("inserted_file_requests")["requests"] == []
    assert go(confirm_assemblies="move")["needs"] == "inserted_files" and server.contents == {}
    answer()
    assert "needs" not in go(confirm_assemblies="move") and len(server.contents) == 2


@pytest.mark.parametrize("choice", ["upload", "without", "refuse"])
@pytest.mark.parametrize("how", ["share", "copy", "move"])
def test_files_that_were_not_chosen_are_in_the_same_question(server, trash, docs, tmp_path, how, choice):
    secret = cube_file(tmp_path / "mine" / "Secret.oswprt", SECRET)
    asm = rig(docs / "Rig.oswasm", secret)
    if how == "share":
        ui("open_part", path=str(asm))
        go = lambda: agent("collab_enable", project="p1")  # noqa: E731
    else:
        go = across(f"files_{how}", "Rig.oswasm", **({"confirm_assemblies": "move"} if how == "move" else {}))
    told, q = go(), waiting()
    assert [f["name"] for f in told["files"]] == ["Secret.oswprt"] and q["without"] is True
    assert sorted(f["name"] for f in q["goes"]["files"]) == ["Rig.oswasm", "Secret.oswprt"]
    assert "Secret.oswprt" in told["message"] and server.contents == {}
    answer(choice)
    if choice == "refuse":
        with pytest.raises(S.CommandError, match="the user refused"):
            go()
        assert server.contents == {}
        return
    assert "needs" not in go()  # (one question)
    assert list(depths(server).values()) == [SECRET if choice == "upload" else COPY] and secret.exists()


@pytest.mark.parametrize("asks_too_early", [False, True])
def test_a_question_that_comes_up_after_an_answer(server, trash, docs, tmp_path, asks_too_early):
    """Without the file of a component its copy goes, which has a part inserted itself: that is one more question, not the first again."""
    secret = received(tmp_path / "mine" / "Secret.oswprt", cube_file(tmp_path / "mine" / "In.oswprt"))
    other = received(docs / "Old" / "Secret.oswprt", cube_file(tmp_path / "mine" / "Deep.oswprt"))
    asm = rig(docs / "Rig.oswasm", secret)
    d = json.loads(asm.read_text(encoding="utf-8"))
    d["components"][0]["part"] = json.loads(other.read_text(encoding="utf-8"))
    asm.write_text(json.dumps(d), encoding="utf-8")
    go = across("files_copy", "Rig.oswasm")
    assert sorted(f["name"] for f in go()["files"]) == ["In.oswprt", "Secret.oswprt"]
    answer("without")
    for _ in range(2 if asks_too_early else 1):
        assert [f["name"] for f in go()["files"]] == ["Deep.oswprt"]
    answer("without")
    assert "needs" not in go() and len(server.contents) == 2


def test_an_inserted_file_is_in_the_same_question(server, trash, docs, tmp_path):
    received(docs / "Plate.oswprt", cube_file(tmp_path / "mine" / "Secret.oswprt"))
    go = across("files_copy", "Plate.oswprt")
    told = go()
    assert [f["name"] for f in told["files"]] == ["Secret.oswprt"] and told["goes"]["files"] == ["Plate.oswprt"]
    answer("without")
    assert "needs" not in go() and shapes(server) == {"Plate": [False]}


@pytest.mark.parametrize("how", ROUTES)
def test_not_in_a_batch_and_not_from_a_script(server, trash, docs, how):
    calls = []
    route(how, docs)(lambda name, **args: calls.append({"name": name, "args": args}))
    with pytest.raises(S.CommandError, match="Run this command on its own, not in a batch"):
        agent("batch", commands=calls)
    with pytest.raises(S.CommandError, match="run_as_user"):
        S.call(calls[0]["name"], calls[0]["args"], "agent", served=False)
    assert server.contents == {} and ui("inserted_file_requests")["requests"] == []


def test_in_a_job(server, trash, docs):
    from openswx.system import jobs
    route("copy part", docs)
    args = {"root": "local", "key": "Job/Nut.oswprt", "to_root": "cloud", "to_key": "project:p1"}

    def go():
        return jobs.wait(agent("start_job", name="files_copy", args=args)["id"], 60)
    first = go()
    assert first["result"]["needs"] == "inserted_files" and server.contents == {}
    answer()
    assert go()["state"] == "done" and len(server.contents) == 1


def test_what_is_in_the_cloud_or_made_there_asks_nothing(server, trash, docs):
    ui("open_part", path=str(cube_file(docs / "Nut.oswprt", 4)))
    ui("collab_enable", project="p1")
    [doc_id] = server.contents
    S.APP.documents.clear()
    assert "needs" not in agent("files_copy", root="cloud", key=f"doc:{doc_id}", to_root="local")
    assert "needs" not in agent("collab_new_part", project="p1", name="Fresh")


def test_an_agent_with_a_workspace_hears_names_only(server, trash, docs, tmp_path, monkeypatch):
    ui("open_part", path=str(cube_file(tmp_path / "private" / "Mine.oswprt", 4)))
    monkeypatch.setenv("OPENSWX_WORKSPACE", str(docs))
    told = agent("collab_enable", project="p1")
    assert told["goes"]["files"] == ["Mine"] and "private" not in json.dumps(told)
    assert "private" in waiting()["goes"]["files"][0]["path"]


# --------------------------------------------------------------------------------- files of this computer into a cloud part


@pytest.fixture
def cloud(server, net):
    """An open cloud part with a block, and how many changes it sent."""
    host()
    return go_cloud(net)


def picture(path):
    from PIL import Image
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (8, 8), "white").save(path)
    return str(path)


def given(name, tmp_path) -> dict:
    if name in ("insert_part", "mirror_part"):
        return {"path": str(cube_file(tmp_path / "mine" / "Secret.oswprt"))}
    if name == "import_file":
        ui("export_file", path=str(tmp_path / "Secret.step"))
        return {"path": str(tmp_path / "Secret.step")}
    if name == "import_dxf":
        ui("export_sketch_dxf", sketch="Sketch1", path=str(tmp_path / "Secret.dxf"))
        return {"path": str(tmp_path / "Secret.dxf")}
    if name == "add_decal":
        return {"face": "Face1", "image": picture(tmp_path / "Secret.png")}
    return {"path": picture(tmp_path / "Secret.png")}


@pytest.mark.parametrize("choice", ["upload", "refuse"])
@pytest.mark.parametrize("name", ["insert_part", "import_file", "import_dxf", "add_decal", "add_reference_photo"])
def test_a_file_into_a_cloud_part(cloud, tmp_path, name, choice):
    args, doc = given(name, tmp_path), S.APP.doc
    was = json.dumps(doc.to_dict())
    told = agent(name, **args)
    assert told["needs"] == "inserted_files" and told["goes"]["kind"] == "add" and told["goes"]["into"] == doc.name
    assert told["goes"]["files"][0].startswith("Secret.") and str(tmp_path) not in json.dumps(told).replace("\\\\", "\\")
    assert json.dumps(doc.to_dict()) == was
    with pytest.raises(S.CommandError, match="on its own, not in a batch"):
        agent("batch", commands=[{"name": name, "args": args}])
    assert waiting()["goes"]["into"] == doc.name
    answer(choice)
    if choice == "refuse":
        with pytest.raises(S.CommandError, match="the user refused"):
            agent(name, **args)
        assert json.dumps(doc.to_dict()) == was
        return
    assert "needs" not in agent(name, **args) and json.dumps(doc.to_dict()) != was
    assert agent(name, **args)["needs"] == "inserted_files"  # (once)


def test_no_to_one_picture_is_not_no_to_another(cloud, tmp_path):
    first, second = ({"face": "Face1", "image": picture(tmp_path / f"{n}.png")} for n in "ab")
    agent("add_decal", **first)
    answer("refuse")
    with pytest.raises(S.CommandError, match="the user refused"):
        agent("add_decal", **first)
    assert agent("add_decal", **second)["goes"]["files"] == ["b.png"]


def test_a_file_that_an_agent_uploads(cloud, tmp_path):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from openswx.server import web_server
    ui("export_file", path=str(tmp_path / "Secret.step"))
    token = "asked-token-0123456789abcdefghijklmnopqrstuvwx"
    app = web_server.create_app(mount_mcp=False, token=token, page_key="asked-page-0123456789abcdefghijklmnopqrstuvwxy")
    web = TestClient(app, base_url="http://127.0.0.1:8765", headers={"Authorization": f"Bearer {token}"})
    was = len(S.APP.doc.features)
    r = web.post("/api/upload", content=(tmp_path / "Secret.step").read_bytes(), headers={
        "Content-Type": "application/octet-stream", "X-Openswx-Filename": "Secret.step", "X-Openswx-Mode": "import"}).json()["result"]
    assert r["goes"]["files"] == ["Secret.step"] and "import_file with this path" in r["message"] and len(S.APP.doc.features) == was
    answer()
    done = web.post("/api/command", json={"name": "import_file", "args": {"path": r["path"]}}).json()
    assert done["ok"] and "needs" not in done["result"] and len(S.APP.doc.features) == was + 1


@pytest.mark.parametrize("name", ["import_file", "import_dxf", "add_decal", "add_reference_photo"])
def test_a_file_into_a_local_part_or_by_the_user_asks_nothing(cloud, tmp_path, name):
    args = given(name, tmp_path)
    assert "needs" not in ui(name, **args)
    S.APP.documents.clear()
    host()
    assert "needs" not in agent(name, **args)


# ------------------------------------------------------------------------- the file that is asked about is the one that is read


EVERY = ["import_file", "import_dxf", "import_sw_configurations", "sketch_from_image", "add_reference_photo", "add_decal",
         "electrical_import_wires", "insert_library_feature"]
OTHERWISE = ["/", "\\", "//", "/.", " ", ".", ". "]


def any_given(name, tmp_path) -> tuple[dict, str]:
    """The arguments of `name` for a file called Secret, and the one of them that names it."""
    if name in ("import_file", "import_dxf", "add_decal", "add_reference_photo"):
        args = given(name, tmp_path)
    elif name == "sketch_from_image":
        args = {"path": picture(tmp_path / "Secret.png"), "sketch": "Sketch1", "width": 10}
    elif name == "electrical_import_wires":
        (tmp_path / "Secret.csv").write_text("Wire,From,To\nW1,A,B\n", encoding="utf-8")
        args = {"path": str(tmp_path / "Secret.csv")}
    elif name == "import_sw_configurations":
        (tmp_path / "Secret.sldprt").write_bytes(b"no such part")
        args = {"path": str(tmp_path / "Secret.sldprt")}
    else:
        args = {"name": str(tmp_path / "Secret.oswlib")}
        (tmp_path / "Secret.oswlib").write_text(json.dumps({"name": "Secret", "features": []}), encoding="utf-8")
    return args, agentfiles.INTO[name]


def test_every_command_that_stores_a_file_is_tried_here():
    assert sorted(EVERY) == sorted(agentfiles.INTO)


@pytest.mark.parametrize("how", ["alone", "batch"])
@pytest.mark.parametrize("name", EVERY)
def test_a_file_named_in_another_way_is_asked_about_too(cloud, tmp_path, monkeypatch, name, how):
    from openswx.exchange import sldprt
    read = []
    monkeypatch.setattr(sldprt, "configurations", lambda p: read.append(p) or [])
    args, key = any_given(name, tmp_path)
    doc, was = S.APP.doc, json.dumps(S.APP.doc.to_dict())
    for more in ("", *OTHERWISE):
        call = {**args, key: args[key] + more}
        if how == "batch":
            with pytest.raises(S.CommandError, match="Run this command on its own|no file|not a usable name"):
                agent("batch", commands=[{"name": name, "args": call}])
        else:
            try:
                told = agent(name, **call)
            except S.CommandError as exc:
                assert "no file" in str(exc) or "not a usable name" in str(exc), (more, exc)
            else:
                assert told["needs"] == "inserted_files" and told["goes"]["files"] == [f"Secret{Path(args[key]).suffix}"], more
                insertask.reset()
        assert json.dumps(doc.to_dict()) == was and read == []


@pytest.mark.parametrize("name", EVERY)
def test_what_is_no_file_is_refused(cloud, tmp_path, name):
    args, key = any_given(name, tmp_path)
    for bad in (str(tmp_path / "none.oswlib"), str(tmp_path)):
        with pytest.raises(S.CommandError, match="no file|not a usable name"):
            agent(name, **{**args, key: bad})
    assert ui("inserted_file_requests")["requests"] == []


# ------------------------------------------------------------------------------------------------- a yes is for that content


def grown(path, side):
    """The part file `path` with another cube in it."""
    path.write_bytes(cube_file(path.parent.parent / "grown" / path.name, side).read_bytes())


@pytest.mark.parametrize("how", ["share", "copy", "move"])
def test_what_came_into_an_open_part_after_the_yes_is_asked_about(server, trash, docs, tmp_path, how):
    bracket, secret = cube_file(docs / "Job" / "Bracket.oswprt", 4), cube_file(tmp_path / "mine" / "Secret.oswprt", SECRET)
    ui("open_part", path=str(secret))
    ui("export_file", path=str(tmp_path / "Secret.step"))
    ui("open_part", path=str(bracket))
    go = (lambda: agent("collab_enable", project="p1")) if how == "share" else across(f"files_{how}", "Job/Bracket.oswprt")
    go()
    answer()
    agent("import_file", path=str(tmp_path / "Secret.step"))  # (a local part: nothing to ask)
    assert go()["needs"] == "inserted_files" and server.contents == {}
    answer()
    assert "needs" not in go() and len(server.contents) == 1


@pytest.mark.parametrize("how", ["copy part", "move part", "move folder", "copy assembly", "move assembly", "share assembly"])
def test_a_file_that_changed_after_the_yes_is_asked_about(server, trash, docs, how):
    go = route(how, docs)
    file = docs / ("Box/A.oswprt" if "folder" in how else "Job/Nut.oswprt")
    go()
    answer()
    grown(file, SECRET)
    assert go()["needs"] == "inserted_files" and server.contents == {}
    answer()
    assert "needs" not in go() and SECRET in depths(server).values()


@pytest.mark.parametrize("how", ["share", "copy"])
def test_an_inserted_file_that_changed_after_the_yes(server, trash, docs, tmp_path, how):
    nut = cube_file(tmp_path / "mine" / "Nut.oswprt")
    host()
    ui("insert_part", path=str(nut), merge=False)
    ui("save_part", path=str(docs / "Plate.oswprt"))
    go = (lambda: agent("collab_enable", project="p1")) if how == "share" else across("files_copy", "Plate.oswprt")
    for change in (lambda: grown(nut, SECRET), nut.unlink):
        assert go()["files"] == []  # (the user chose it)
        answer()
        change()
        assert go()["needs"] == "inserted_files" and server.contents == {}
    answer()
    assert "needs" not in go()


def test_saving_what_was_allowed_is_no_change(server, trash, docs):
    route("share part", docs)
    ui("set_material", name="Brass")
    go = across("files_copy", "Job/Nut.oswprt")
    go()
    answer()
    ui("save_part")
    assert "needs" not in go() and len(server.contents) == 1


# --------------------------------------------------------------------------------------------------- while it is on its way


@pytest.mark.parametrize("who", [agent, ui])
def test_an_agent_puts_nothing_into_a_part_that_is_being_shared(server, trash, docs, tmp_path, monkeypatch, who):
    ui("open_part", path=str(cube_file(docs / "Nut.oswprt", 4)))
    pic = picture(tmp_path / "Secret.png")
    agent("add_decal", face="Face1", image=pic)
    agent("undo")
    met = []

    def meanwhile():
        for name, args in (("add_decal", {"face": "Face1", "image": pic}), ("redo", {}),
                           ("insert_part", {"path": str(docs / "Nut.oswprt")}), ("batch", {"commands": [{"name": "add_decal", "args": {"face": "Face1", "image": pic}}]})):
            try:
                met.append(Meanwhile(lambda name=name, args=args: agent(name, **args)))
                with S.unlocked():  # (as while the server is waited for)
                    met[-1]()
                    met[-1].end()
            except S.CommandError as exc:
                met[-1] = str(exc)
    before(monkeypatch, commands_collab, "create_document", meanwhile)
    if who is agent:
        agent("collab_enable", project="p1")
        answer()
    assert "needs" not in who("collab_enable", project="p1")
    assert len(met) == 4 and all("try again in a moment" in m for m in met), met
    assert "decals" not in json.dumps(list(server.contents.values()))


def while_it_runs(monkeypatch, where, name, run) -> list:
    """`run`, once, by someone else just before `name` of the module `where` is called. What came of it is added to the list."""
    met, done = [], []

    def go():
        try:
            met.append(run())
        except S.CommandError as exc:
            met.append(str(exc))

    def meanwhile():
        if not done:
            done.append(1)
            with S.unlocked():  # (as while the disk is read or the server is waited for)
                t = threading.Thread(target=go)
                t.start()
                t.join(60)
                assert not t.is_alive()
    before(monkeypatch, where, name, meanwhile)
    return met


BUSY = "a request to the Cloud is running: try again in a moment"
LAST = {"part": (transfer, "_move_part"), "folder": (transfer, "_move_part"), "assembly": (asmmove, "_send_one")}


@pytest.mark.parametrize("who", ["agent", "ui"])
@pytest.mark.parametrize("how", ["copy part", "move part", "copy folder", "move folder", "copy assembly", "share assembly"])
def test_what_changes_between_the_yes_and_the_upload_is_not_sent(server, trash, docs, tmp_path, monkeypatch, how, who):
    go = route(how, docs)
    file = docs / ("Box/A.oswprt" if "folder" in how else "Job/Nut.oswprt")
    ui("open_part", path=str(file))
    if how == "share assembly":
        ui("open_part", path=str(docs / "Job" / "Rig.oswasm"))
    doc = next(d for d in S.APP.documents.values() if d.path == str(file))
    pic = picture(tmp_path / "Secret.png")
    go()
    answer()
    met = while_it_runs(monkeypatch, *LAST[how.split()[1]], lambda: S.call("add_decal", {"face": "Face1", "image": pic}, who, S.open_id(doc)))
    out = go()
    assert len(met) == 1 and "decals" not in json.dumps(list(server.contents.values()))
    if who == "agent":
        assert BUSY in met[0] and "changed after" not in json.dumps(out) and server.contents
    else:  # (the user is never held up)
        assert isinstance(met[0], dict) and "changed after it was allowed" in json.dumps(out) and file.exists()


@pytest.mark.parametrize("name", ["tops_as_shown", "_move_assemblies"])
@pytest.mark.parametrize("state", ["saved", "unsaved", "never saved"])
@pytest.mark.parametrize("how", ["copy assembly", "move assembly"])
def test_a_component_just_before_the_assembly_is_read(server, trash, docs, tmp_path, monkeypatch, how, state, name):
    go = route(how, docs)
    ui("open_part", path=str(docs / "Job" / "Nut.oswprt"))
    nut, pic = S.APP.doc, picture(tmp_path / "Secret.png")
    if state == "unsaved":
        ui("set_material", name="Brass")
    if state == "never saved":
        host()
        nut = S.APP.doc
    ui("open_part", path=str(docs / "Job" / "Rig.oswasm"))
    if state == "never saved":
        ui("insert_component", source=nut.name)
    go()
    answer()
    met = while_it_runs(monkeypatch, transfer, name, lambda: S.call("add_decal", {"face": "Face1", "image": pic}, "agent", S.open_id(nut)))
    out = go()
    assert met and BUSY in met[0] and "needs" not in out
    assert len(server.contents) == (3 if state == "never saved" else 2) and "decals" not in json.dumps(list(server.contents.values()))


@pytest.mark.parametrize("how", ["copy assembly", "share assembly"])
def test_a_change_that_is_taken_back_while_the_request_runs(server, trash, docs, tmp_path, monkeypatch, how):
    go = route(how, docs)
    ui("open_part", path=str(docs / "Job" / "Nut.oswprt"))
    nut, pic = S.open_id(S.APP.doc), picture(tmp_path / "Secret.png")
    ui("open_part", path=str(docs / "Job" / "Rig.oswasm"))
    go()
    answer()
    S.call("add_decal", {"face": "Face1", "image": pic}, "agent", nut)
    met = while_it_runs(monkeypatch, asmmove, "plan_move", lambda: S.call("undo", {}, "agent", nut))
    assert go()["needs"] == "inserted_files" and BUSY in met[0] and server.contents == {}


@pytest.mark.parametrize("command, args", [("undo", {}), ("redo", {}), ("save_part", {"path": "SAVE"}), ("export_file", {"path": "EXPORT"}),
                                           ("batch", {"commands": [{"name": "set_material", "args": {"name": "Brass"}}]}), ("set_material", {"name": "Brass"}),
                                           ("files_copy", {"root": "local", "key": "Box/A.oswprt", "to_root": "cloud", "to_key": "project:p1"}),
                                           ("start_job", {"name": "set_material", "args": {"name": "Brass"}})])
def test_other_requests_of_agents_wait(server, trash, docs, monkeypatch, command, args):
    from openswx.system import jobs
    go = route("copy folder", docs)
    ui("open_part", path=str(docs / "Box" / "A.oswprt"))
    was = {p: p.read_bytes() for p in docs.rglob("*.osw*")}
    args = {k: {"SAVE": str(docs / "Box" / "B.oswprt"), "EXPORT": str(docs / "x.step")}.get(v, v) if isinstance(v, str) else v for k, v in args.items()}

    def run():
        got = S.call(command, args, "agent")
        assert command == "start_job"
        job = jobs.wait(got["id"], 60)
        return job["error"]
    go()
    answer()
    met = while_it_runs(monkeypatch, transfer, "_move_part", run)
    assert "needs" not in go() and BUSY in met[0]
    assert {p: p.read_bytes() for p in docs.rglob("*.osw*")} == was and not S.APP.doc.dirty


def test_reading_and_the_user_go_on(server, trash, docs, monkeypatch):
    go = route("copy folder", docs)
    ui("open_part", path=str(docs / "Box" / "A.oswprt"))
    go()
    answer()
    met = while_it_runs(monkeypatch, transfer, "_move_part", lambda: [agent("get_model"), agent("list_documents"), ui("set_material", name="Brass")])
    assert "needs" not in go() and len(met[0]) == 3 and S.APP.doc.dirty


def test_a_command_that_waited_for_the_lock_is_looked_at_again(server, trash, docs, monkeypatch):
    go = route("copy folder", docs)
    ui("open_part", path=str(docs / "Box" / "A.oswprt"))
    go()
    answer()
    met, threads = [], []

    def late():
        try:
            met.append(agent("set_material", name="Brass"))
        except S.CommandError as exc:
            met.append(str(exc))

    def queue():
        # the request has the lock; the command comes to wait for it, and gets it when it is let go
        threads.append(threading.Thread(target=late))
        threads[0].start()
        time.sleep(0.3)
        assert met == []
    # (the request reads the disk with the lock let go: it goes on when the command has had its turn)
    before(monkeypatch, transfer, "assemblies_in", lambda: threads[0].join(30))
    real = commands_files._go_across

    def begins(*a, **k):
        queue()
        return real(*a, **k)
    monkeypatch.setattr(commands_files, "_go_across", begins)
    go()
    assert BUSY in met[0]


def test_a_request_does_not_begin_while_a_command_of_an_agent_is_half_done(server, trash, docs):
    go = route("copy folder", docs)
    go()
    answer()
    began, end = threading.Event(), threading.Event()

    @S.command(category="edit")
    def half() -> dict:
        """Lets go of the lock."""
        with S.unlocked():
            began.set()
            end.wait(30)
        return {}
    t = threading.Thread(target=lambda: agent("half"))
    try:
        t.start()
        assert began.wait(10)
        with pytest.raises(S.CommandError, match="try again in a moment"):
            go()
    finally:
        end.set()
        t.join(30)
        del S.COMMANDS["half"]
    assert "needs" not in go() and server.contents  # (the yes still counts)


@pytest.mark.parametrize("how", ["error", "crash", "cancel", "hook"])
def test_a_request_always_ends(server, trash, docs, monkeypatch, how):
    from openswx.core.document import DocumentError
    from openswx.system import jobs
    go = route("copy folder", docs)
    go()
    answer()
    with monkeypatch.context() as m:
        if how == "hook":
            m.setattr(S, "_hooks_after", lambda *a: (_ for _ in ()).throw(RuntimeError("no")))
            m.setattr(S, "COMMAND_HOOKS", S.COMMAND_HOOKS or [type("Hook", (), {"before": lambda *a: None, "after": lambda *a: None})()])
        exc = {"error": DocumentError("no"), "cancel": jobs.Cancelled()}.get(how, RuntimeError("no"))
        m.setattr(transfer, "move_in", lambda *a, **k: (_ for _ in ()).throw(exc))
        with pytest.raises((S.CommandError, RuntimeError)):
            go()
    late = []
    t = threading.Thread(target=lambda: late.append(agent("new_part", name="After")), daemon=True)
    t.start()
    t.join(10)
    assert late


# ------------------------------------------------------------------------------------------- opening and closing is no change


def see(file):
    ui("open_part", path=str(file))


def shut(file):
    d = next(d for d in S.APP.documents.values() if d.path == str(file))
    ui("close_document", name=S.APP.name_of(d))


LOOKED_AT = {"part": "Job/Nut.oswprt", "folder": "Box/A.oswprt", "assembly": "Job/Nut.oswprt"}


@pytest.mark.parametrize("which", ["part of it", "itself"])
@pytest.mark.parametrize("first", ["open", "closed"])
@pytest.mark.parametrize("how", ["copy part", "move part", "copy folder", "move folder", "copy assembly", "move assembly"])
def test_looking_at_a_file_is_no_change(server, trash, docs, how, first, which):
    go = route(how, docs)
    file = docs / ("Job/Rig.oswasm" if which == "itself" and "assembly" in how else LOOKED_AT[how.split()[1]])
    if first == "open":
        see(file)
    go()
    q = waiting()["id"]
    (shut if first == "open" else see)(file)
    assert go()["needs"] == "inserted_files" and waiting()["id"] == q  # (the same question)
    answer()
    (see if first == "open" else shut)(file)
    (shut if first == "open" else see)(file)
    assert "needs" not in go() and server.contents


@pytest.mark.parametrize("first", ["open", "closed"])
@pytest.mark.parametrize("how", ["copy part", "move part", "copy folder", "move folder", "copy assembly", "move assembly"])
def test_looking_at_a_file_during_the_upload(server, trash, docs, monkeypatch, how, first):
    go = route(how, docs)
    file = docs / LOOKED_AT[how.split()[1]]
    if first == "open":
        see(file)
    go()
    answer()
    met = while_it_runs(monkeypatch, *LAST[how.split()[1]], lambda: (shut if first == "open" else see)(file))
    out = go()
    assert len(met) == 1 and "changed after" not in json.dumps(out) and '"failed": 0' in json.dumps(out) and server.contents


def test_a_no_holds_when_the_file_is_opened(server, trash, docs):
    go = route("copy part", docs)
    go()
    answer("refuse")
    see(docs / "Job" / "Nut.oswprt")
    with pytest.raises(S.CommandError, match="the user refused"):
        go()
    ui("set_material", name="Brass")
    assert go()["needs"] == "inserted_files"


@pytest.mark.parametrize("how", ["copy part", "copy folder", "copy assembly", "share part"])
def test_an_edit_and_its_save_are(server, trash, docs, how):
    go = route(how, docs)
    file = docs / LOOKED_AT[how.split()[1]]
    see(file)
    go()
    answer()
    ui("set_material", name="Brass")
    assert go()["needs"] == "inserted_files" and server.contents == {}
    answer()
    ui("save_part")  # (what was allowed)
    if how != "share part":
        shut(file)
        see(file)
    ui("set_material", name="Copper")
    ui("save_part")
    assert go()["needs"] == "inserted_files" and server.contents == {}


@pytest.mark.parametrize("asm", [False, True])
def test_a_file_that_is_replaced_under_an_open_document(server, trash, docs, asm):
    """What is sent of an open part is what it holds; of an assembly without unsaved changes, its file."""
    go = route("copy assembly" if asm else "copy part", docs)
    file = docs / "Job" / ("Rig.oswasm" if asm else "Nut.oswprt")
    see(file)
    go()
    answer()
    if asm:
        data = json.loads(file.read_text(encoding="utf-8"))
        file.write_text(json.dumps({**data, "properties": {"k": "Secret"}}), encoding="utf-8")
        assert go()["needs"] == "inserted_files" and server.contents == {}
    else:
        grown(file, SECRET)
        go()
        assert SECRET not in depths(server).values()


# ------------------------------------------------------------------------------------------- files that were not chosen


@pytest.mark.parametrize("how", ["copy assembly", "move assembly", "copy folder", "move folder"])
def test_a_yes_without_a_file_is_still_for_that_content(server, trash, docs, tmp_path, monkeypatch, how):
    """The later look at the files that nobody chose has an answer of its own; what goes stays as it was allowed."""
    go = route(how.replace("folder", "assembly"), docs)
    if "folder" in how:
        go = across(f"files_{how.split()[0]}", "Job", **({"confirm_assemblies": "move"} if "move" in how else {}))
    nut = docs / "Job" / "Nut.oswprt"
    received(nut, cube_file(tmp_path / "mine" / "Theirs.oswprt"))
    assert go()["files"]
    answer("without")
    other = cube_file(tmp_path / "grown" / "Nut.oswprt", SECRET).read_bytes()
    met = while_it_runs(monkeypatch, asmmove, "_send_one", lambda: nut.write_bytes(other) and "done")
    out = go()
    assert met == ["done"] and "changed after it was allowed" in json.dumps(out) and SECRET not in depths(server).values()


def test_two_documents_without_a_file_are_two(cloud):
    a, b = ("holds 1", None), ("holds 2", None)
    token = S._TL.__dict__.get("origin")
    S._TL.origin = "agent"
    try:
        one, two = (insertask.going("copy", "X", [(None, n, s)], target="p") for n, s in (("A", a), ("B", b)))
        both = insertask._together(one, two)
        insertask._now.allowed = both
        assert insertask._is_allowed({**one, "along": {}}) and insertask._is_allowed({**two, "along": {}})
    finally:
        insertask._now.allowed = None
        S._TL.origin = token or "agent"


@pytest.mark.parametrize("say", ["upload", "refuse"])
def test_a_newer_answer_counts_when_the_command_fails(cloud, tmp_path, monkeypatch, say):
    pic = picture(tmp_path / "Secret.png")
    call = {"face": "Nowhere", "image": pic}
    agent("add_decal", **call)
    answer()
    real = insertask.into_document

    def and_then(*a):
        real(*a)
        with monkeypatch.context() as m:
            m.setattr(insertask, "into_document", real)
            if say == "upload":
                Path(pic).write_bytes(Path(pic).read_bytes() + b"more")
            asked = Meanwhile(lambda: agent("add_decal", **call))
            with S.unlocked():
                asked()
                asked.end()
                answer(say)
    with monkeypatch.context() as m:
        m.setattr(insertask, "into_document", and_then)
        with pytest.raises(S.CommandError):
            agent("add_decal", **call)
    if say == "refuse":
        with pytest.raises(S.CommandError, match="the user refused"):
            agent("add_decal", **call)
    else:
        with pytest.raises(S.CommandError, match="Nowhere"):
            agent("add_decal", **call)
        assert ui("inserted_file_requests")["requests"] == []


# ---------------------------------------------------------------------------------------------------- what the question shows


def test_the_other_files_of_a_step_file_are_listed(cloud, tmp_path, monkeypatch):
    main, *others = _set(tmp_path / "set", "Kit", 10, monkeypatch)
    told = agent("import_file", path=str(main))
    assert sorted(told["goes"]["files"]) == sorted(p.name for p in (main, *others)) and others


def test_a_library_feature_is_known_by_its_file(cloud, tmp_path):
    ui("save_library_feature", name="Boss", features=["Boss-Extrude1"])
    told = agent("insert_library_feature", name="Boss", plane="Top")
    assert told["goes"]["files"] == ["Boss.oswlib"]
    answer()
    assert "needs" not in agent("insert_library_feature", name="Boss", plane="Top")


def test_a_library_feature_with_an_inserted_file_is_one_question(cloud, tmp_path):
    nut = cube_file(tmp_path / "mine" / "Nut.oswprt")
    host()
    ui("insert_part", path=str(nut), merge=False)
    ui("save_library_feature", name="WithNut", features=[S.APP.doc.features[-1]["name"]])
    ui("activate_document", name=cloud[0]["name"])
    assert agent("insert_library_feature", name="WithNut")["goes"]["files"] == ["WithNut.oswlib", "Nut.oswprt"]
    answer()
    assert "needs" not in agent("insert_library_feature", name="WithNut")


@pytest.mark.parametrize("how", ["copy part", "share part", "share assembly", "copy assembly"])
def test_the_organisation_is_named(server, trash, docs, how):
    go = route(how, docs)
    assert "the project Rover of Robotics" in go()["message"] and waiting()["goes"]["org"] == "Robotics"


FOR_ALL = "the library Rover of Robotics, which every member of the organisation can open"


@pytest.mark.parametrize("how", ROUTES)
def test_a_library_is_said_to_be_one(server, trash, docs, how):
    go = route(how, docs)
    told = go()
    assert "library" not in told["message"]
    answer()
    server.projects["p1"]["kind"] = "library"  # (since the question: the yes was for a project)
    told = go()
    assert told["needs"] == "inserted_files" and FOR_ALL in told["message"] and waiting()["goes"]["library"] is True and server.contents == {}
    answer()
    assert "needs" not in go() and server.contents


UNCHECKED = "Not every organisation could be checked for the same name."
FAILS = pytest.mark.parametrize("why", [500, 503, 403, 404, httpx.ConnectError("refused")], ids=str)


@FAILS
@pytest.mark.parametrize("saved", [False, True])
@pytest.mark.parametrize("how", ["copy part", "move folder", "share part", "share assembly"])
def test_an_organisation_that_cannot_be_listed(server, trash, docs, how, saved, why):
    go = route(how, docs)
    if saved:
        ui("files_list", root="cloud")
    server.orgs = {"o0": {"id": "o0", "name": "Away", "role": "member"}, **server.orgs}
    server.projects["p1"]["kind"] = "library"
    server.fail["/api/orgs/o0/projects"] = why
    told = go()
    assert told["goes"]["notes"] == [UNCHECKED] and UNCHECKED in told["message"] and told["goes"]["library"] is True
    answer()
    assert "needs" not in go() and server.contents


def test_a_yes_holds_when_another_organisation_stops_answering(server, trash, docs):
    go = route("copy part", docs)
    assert go()["goes"]["notes"] == []
    answer()
    server.fail["/api/orgs/o2/projects"] = 500
    assert "needs" not in go() and server.contents


@pytest.mark.parametrize("how", ["copy part", "share part"])
def test_the_organisation_of_the_project_has_to_answer(server, trash, docs, how):
    go = route(how, docs)
    ui("files_list", root="cloud")
    server.fail["/api/orgs/o1/projects"] = 500
    with pytest.raises(S.CommandError, match="failed"):
        go()
    assert server.contents == {} and ui("inserted_file_requests")["requests"] == []


def test_the_cloud_list_says_what_failed_as_before(server, docs):
    server.fail["/api/orgs/o2/projects"] = 500
    with pytest.raises(S.CommandError, match="failed"):
        ui("files_list", root="cloud")


def test_a_document_of_a_project_that_was_never_listed(cloud, tmp_path):
    told = agent("add_decal", face="Face1", image=picture(tmp_path / "a.png"))
    assert told["goes"]["notes"] == ["openswx does not know who can open this project."] and told["goes"]["notes"][0] in told["message"]


@pytest.mark.parametrize("failed", [False, True])
def test_a_document_of_a_project_from_the_saved_listing(cloud, server, tmp_path, failed):
    """Its question is from the saved listing: it says so only when an organisation could not be listed then."""
    ui("files_list", root="cloud")
    if failed:
        from openswx.collab import commands_collab as cc
        saved = files_cloud.cached_orgs(SERVER)
        saved[-1]["unavailable"] = True
        cc._save_listing("orgs", "", saved)
    server.requests.clear()
    assert agent("add_decal", face="Face1", image=picture(tmp_path / "a.png"))["goes"]["notes"] == ([UNCHECKED] if failed else [])
    assert server.requests == []


def test_a_document_in_a_library(cloud, server, tmp_path):
    server.projects["p1"].update(name="Rover", kind="library")
    path = picture(tmp_path / "a.png")
    assert "library" not in agent("add_decal", face="Face1", image=path)["message"]
    answer()
    ui("files_list", root="cloud")  # (what this computer knows of it is from the last look at the Cloud)
    told = agent("add_decal", face="Face1", image=path)
    assert told["needs"] == "inserted_files" and "which every member of the organisation can open" in told["message"] and told["goes"]["library"] is True


@pytest.mark.parametrize("how", ["copy part", "copy assembly", "share part", "share assembly"])
def test_a_place_with_the_name_of_another(server, trash, docs, how):
    server.projects["p7"] = {"id": "p7", "name": " \uff32OVER", "org_id": "o2", "role": "viewer"}
    server.orgs["o2"]["name"] = "robotics"
    told = route(how, docs)()
    for notes in (told["goes"]["notes"], waiting()["goes"]["notes"]):
        assert notes == ["Another organisation of yours has the same name. This one: id o1, your role is owner. The other: id o2, your role is member.",
                         "Another project you can see has the same name. This one: id p1. The other: id p7, in the organisation with the id o2."]
    assert all(n.rstrip(".") in told["message"] for n in told["goes"]["notes"])


@pytest.mark.parametrize("key", ["a\u202eb/a\u202eb.oswprt", "a\u202eb"])
def test_every_name_is_shown_as_plain_text(server, trash, docs, key):
    cube_file(docs / "a\u202eb" / "a\u202eb.oswprt", 4)
    go = across("files_move", key)
    go()
    q = waiting()
    assert "\u202e" not in json.dumps(q, ensure_ascii=False)
    assert Path(q["goes"]["leaving"][0]).parts[-2:] == ("a?b", "a?b.oswprt")
    answer()
    assert "needs" not in go()


# --------------------------------------------------------------------------------------------- when a yes comes back, and a no


def test_a_yes_for_a_file_comes_back_when_nothing_was_stored(cloud, tmp_path):
    pic = picture(tmp_path / "Secret.png")
    agent("add_decal", face="Face1", image=pic)
    answer()
    for _ in range(2):
        with pytest.raises(S.CommandError):
            agent("add_decal", face="Nowhere", image=pic)
    assert "needs" not in agent("add_decal", face="Face1", image=pic)
    assert agent("add_decal", face="Face1", image=pic)["needs"] == "inserted_files"


def test_a_yes_for_a_copy_does_not_come_back(server, trash, docs, monkeypatch):
    from openswx.core.document import DocumentError
    go = route("copy part", docs)
    go()
    answer()
    with monkeypatch.context() as m:
        m.setattr(transfer, "move_in", lambda *a, **k: (_ for _ in ()).throw(DocumentError("no")))
        with pytest.raises(S.CommandError, match="no"):
            go()
    assert go()["needs"] == "inserted_files"


def test_a_no_is_for_the_files_whatever_else_is_said(cloud, tmp_path):
    first, second = picture(tmp_path / "a.png"), picture(tmp_path / "b.png")
    agent("add_reference_photo", path=first, name="One")
    answer("refuse")
    for more in ({"name": "Two"}, {"width": 5}, {}):
        with pytest.raises(S.CommandError, match="the user refused"):
            agent("add_reference_photo", path=first, **more)
    assert agent("add_reference_photo", path=second)["needs"] == "inserted_files"
    (tmp_path / "a.png").write_bytes((tmp_path / "a.png").read_bytes() + b"more")
    assert agent("add_reference_photo", path=first)["needs"] == "inserted_files"


@pytest.mark.parametrize("how", ["copy folder", "share part"])
def test_a_no_ends_when_the_list_or_the_content_changes(server, trash, docs, how):
    go = route(how, docs)
    go()
    answer("refuse")
    with pytest.raises(S.CommandError, match="the user refused"):
        go(**({"name": "Another"} if "share" in how else {}))
    if "share" in how:
        ui("set_material", name="Brass")
    else:
        cube_file(docs / "Box" / "C.oswprt", 5)
    assert go()["needs"] == "inserted_files" and server.contents == {}


# --------------------------------------------------------------------------------------------- which server it goes to

OTHER = "https://other.example"


class Servers:
    """Two servers with a project of the same id. `now`: the one signed in to; `sent`: (address, token, method, path) of each request."""

    def __init__(self, first, second):
        self.by, self.now, self.token, self.sent = {SERVER: first, OTHER: second}, SERVER, "tok", []

    def sign_in(self, url, email=None, password=None):
        self.now, self.token = url, f"token {len(self.sent)} of {url}"
        return {"server": url, "user": {"id": "u1", "name": "Ada"}}

    def client(self, url=None, tok=None):
        url, tok = url or self.now, tok or self.token

        def handle(request):
            self.sent.append((url, tok, request.method, request.url.path))
            return self.by[url].handler(request)
        return contextlib.nullcontext(httpx.Client(base_url=url, transport=httpx.MockTransport(handle)))


@pytest.fixture
def two(server, net, monkeypatch):
    both = Servers(server, Server([]))

    def on_attach(client):  # (each cloud document is answered by its own server)
        serve(both.by[client.server], net)
        net.on_attach(client)
        net.on_attach = on_attach
    net.on_attach = on_attach
    monkeypatch.setattr(auth, "server", lambda: both.now)
    monkeypatch.setattr(auth, "token", lambda: both.token)
    monkeypatch.setattr(auth, "shared", both.client)
    monkeypatch.setattr(auth, "sign_in_password", both.sign_in)
    return both


def sign_in(url, who=agent):
    return who("collab_sign_in", server=url, email="a@b.example", password="pw")


@pytest.mark.parametrize("how", ROUTES)
def test_a_yes_is_for_that_server(two, trash, docs, how):
    go = route(how, docs)
    first = go()
    assert first["goes"]["server"] == SERVER and SERVER in first["message"]
    answer()
    sign_in(OTHER)
    told = go()
    assert told["needs"] == "inserted_files" and told["goes"]["server"] == OTHER and OTHER in told["message"]
    assert {**told["goes"], "server": SERVER} == first["goes"]  # (the names of the organisation and the project are the same)
    assert waiting()["goes"]["server"] == OTHER
    assert two.by[OTHER].contents == two.by[SERVER].contents == {}
    answer()
    assert "needs" not in go() and two.by[OTHER].contents and two.by[SERVER].contents == {}


def test_a_no_is_for_that_server(two, trash, docs):
    go = route("copy part", docs)
    go()
    answer("refuse")
    sign_in(OTHER)
    assert go()["needs"] == "inserted_files"
    sign_in(SERVER)
    with pytest.raises(S.CommandError, match="the user refused"):
        go()


@pytest.mark.parametrize("how", ROUTES)
def test_signed_in_again_to_the_same_server(two, trash, docs, how):
    go = route(how, docs)
    go()
    answer()
    sign_in(SERVER)
    assert "needs" not in go() and two.by[SERVER].contents


def test_the_server_is_the_one_of_the_cloud_document(cloud, monkeypatch, tmp_path):
    monkeypatch.setattr(auth, "server", lambda: OTHER)
    told = agent("add_decal", face="Face1", image=picture(tmp_path / "a.png"))
    assert told["goes"]["server"] == S.APP.doc._collab.server != OTHER


@pytest.mark.parametrize("saved, reads", [("https://collab.example@other.example/x", "https://other.example/x"),
                                         ("http://other.example:8000", "http://other.example:8000"),
                                         ("https://ex\u0430mple.com", "https://xn--exmple-4nf.com"),
                                         ("https://other.example/a\u202eb", "https://other.example/a?b"),
                                         ("https://" + "collab." * 20 + "other.example", None)])
def test_how_a_server_reads(monkeypatch, saved, reads):
    got = insertask._address(saved)
    assert got == reads if reads else got.endswith(".other.example") and got.startswith("https://...") and len(got) <= 100


@pytest.mark.parametrize("how", ["copy part", "move part", "copy folder", "copy assembly", "share part", "share assembly"])
def test_the_user_signs_in_elsewhere_during_the_upload(two, trash, docs, events, monkeypatch, how):
    go = route(how, docs)
    on_disk = {p: p.read_bytes() for p in docs.rglob("*.osw*")}
    go()
    answer()
    where, name = LAST["part"] if how == "copy part" else (commands_collab, "create_document")
    met = while_it_runs(monkeypatch, where, name, lambda: sign_in(OTHER, ui))
    try:
        said = json.dumps(go())
    except S.CommandError as exc:
        said = str(exc)
    assert met == [{"server": OTHER, "user": {"id": "u1", "name": "Ada"}}]
    assert "signed in to another server" in said and "do it again" in said
    assert two.by[OTHER].contents == {} and [x for x in two.sent if x[0] == OTHER and x[2] != "GET"] == []
    assert all(url in tok or tok == "tok" and url == SERVER for url, tok, *_ in two.sent)  # (no token of one goes to the other)
    assert {p: p.read_bytes() for p in docs.rglob("*.osw*")} == on_disk
    assert go()["goes"]["server"] == OTHER


@pytest.mark.parametrize("command, args", [("collab_sign_in", {"server": OTHER, "email": "a@b.example", "password": "pw"}), ("collab_sign_out", {}),
                                           ("collab_link_provider", {"provider": "github"}), ("collab_unlink_provider", {"provider": "github"})])
def test_an_agent_does_not_change_the_sign_in_during_a_request(two, trash, docs, monkeypatch, command, args):
    said = BUSY if command in ("collab_sign_in", "collab_sign_out") else "only the user adds or removes"
    go = route("copy folder", docs)
    go()
    answer()
    met = while_it_runs(monkeypatch, transfer, "_move_part", lambda: agent(command, **args))
    assert "needs" not in go() and said in met[0]
    assert (two.now, two.token) == (SERVER, "tok") and len(two.by[SERVER].contents) == 2


def test_a_request_does_not_begin_while_an_agent_signs_in(two, trash, docs, monkeypatch):
    go = route("copy folder", docs)
    go()
    answer()
    met = []

    def slow(url, email, password):
        try:
            met.append(S.call("files_copy", {"root": "local", "key": "Box", "to_root": "cloud", "to_key": "project:p1"}, "agent"))
        except S.CommandError as exc:
            met.append(str(exc))
        return two.sign_in(url)

    def elsewhere(*a):  # (as another connection)
        out = []
        t = threading.Thread(target=lambda: out.append(slow(*a)))
        t.start()
        t.join(60)
        return out[0]
    monkeypatch.setattr(auth, "sign_in_password", elsewhere)
    sign_in(SERVER)
    assert "collab_sign_in of an agent is still running" in met[0] and two.by[SERVER].contents == {}
    assert "needs" not in go()


# ------------------------------------------------------------------------------------------- the page's own routes


@pytest.mark.parametrize("path", ["download?format=step", "drawing?sheet=A4", "drawing_export?format=pdf"])
def test_the_page_goes_on_during_a_request_of_an_agent(server, trash, docs, monkeypatch, path):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from openswx.server import security, web_server
    token, key = "asked-token-0123456789abcdefghijklmnopqrstuvwx", "asked-page-0123456789abcdefghijklmnopqrstuvwxy"
    view = "asked-view-0123456789abcdefghijklmnopqrstuvwxy"
    app = web_server.create_app(mount_mcp=False, token=token, page_key=key, view_token=view)

    def get(cookie=None):
        viewer = cookie is not None and security.VIEW_COOKIE in cookie
        web = TestClient(app, base_url="http://127.0.0.1:8765", headers={} if viewer else {"Authorization": f"Bearer {token}"}, cookies=cookie)
        r = web.get(f"/api/{path}")
        return r.status_code, r.text if r.status_code != 200 else ""
    page = {security.PAGE_COOKIE: key}
    go = route("copy folder", docs)
    ui("open_part", path=str(docs / "Box" / "A.oswprt"))
    go()
    answer()
    met = while_it_runs(monkeypatch, transfer, "_move_part", lambda: [get(page), get(), get({security.VIEW_COOKIE: view})])
    assert "needs" not in go()
    mine, agents, viewers = met[0]
    assert mine == (200, "")
    if "drawing?" in path:  # (it writes nothing)
        assert agents == viewers == (200, "")
    else:
        assert agents[0] == 400 and BUSY in agents[1] and viewers[0] == 403
    assert get() == (200, "")
    monkeypatch.setenv("OPENSWX_WORKSPACE", str(docs))
    assert get(page) == (200, "")
    if "drawing?" not in path:  # (its file is made outside the workspace)
        assert get()[0] == 400


def test_the_page_is_the_user_on_every_route(server, docs, monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from openswx.server import security, web_server
    token, key = "asked-token-0123456789abcdefghijklmnopqrstuvwx", "asked-page-0123456789abcdefghijklmnopqrstuvwxy"
    app = web_server.create_app(mount_mcp=False, token=token, page_key=key)
    ui("open_part", path=str(cube_file(docs / "Nut.oswprt", 4)))
    seen = []
    begin = insertask.begin
    monkeypatch.setattr(insertask, "begin", lambda command, agent, *a: (seen.append((command, agent)), begin(command, agent, *a))[1])
    for cookies, is_agent in (({security.PAGE_COOKIE: key}, False), (None, True)):
        web = TestClient(app, base_url="http://127.0.0.1:8765", headers={"Authorization": f"Bearer {token}"}, cookies=cookies)
        for path in ("state", "mesh", "mesh.bin", "image?width=80&height=60", "download?format=step", "drawing", "drawing_export?format=svg"):
            seen.clear()
            assert web.get(f"/api/{path}").status_code == 200, path
            assert seen and {who for _, who in seen} == {is_agent}, (path, seen)


# --------------------------------------------------------------------------------------- the account that it goes up as


def as_user(monkeypatch, id_, name, email=None):
    monkeypatch.setattr(auth, "user", lambda: {"id": id_, "name": name, **({"email": email} if email else {})})


@pytest.mark.parametrize("choice", ["upload", "refuse"])
def test_an_answer_is_for_one_account(server, trash, docs, monkeypatch, choice):
    as_user(monkeypatch, "u1", "Ada", "ada@example.com")
    go = route("copy part", docs)
    told = go()
    assert told["goes"]["account"] == waiting()["goes"]["account"] == "Signed in as ada@example.com" and "Signed in as ada@example.com" in told["message"]
    answer(choice)
    as_user(monkeypatch, "u9", "Ada", "\u0430da@example.com")
    told = go()
    assert told["goes"]["account"] == "Signed in as \u0430da@example.com" and server.contents == {}
    assert told["goes"]["notes"] == ["The address of the account you are signed in with has letters other than a to z."]


def test_the_user_signs_in_with_another_account_during_the_upload(server, trash, docs, monkeypatch):
    go = route("copy folder", docs)
    go()
    answer()
    while_it_runs(monkeypatch, commands_collab, "create_document", lambda: as_user(monkeypatch, "u9", "Eve"))
    assert "signed in to another server or with another account while this ran" in json.dumps(go()) and server.contents == {}


def test_the_account_of_an_open_cloud_document_is_its_own(cloud, monkeypatch, tmp_path):
    from collab_fakes import me
    mine = me().split(".")[0]
    pic = {"face": "Face1", "image": picture(tmp_path / "a.png")}
    as_user(monkeypatch, mine, "Ada", "ada@example.com")
    assert agent("add_decal", **pic)["goes"]["account"] == "Signed in as ada@example.com"
    as_user(monkeypatch, "u9", "Eve", "eve@example.com")
    assert agent("add_decal", **pic)["goes"]["account"] == f"Signed in as Me (id {mine}, no email address)"
    answer()
    assert "needs" not in agent("add_decal", **pic)


# ----------------------------------------------------------------------------------------------- what the user reads


@pytest.mark.parametrize("name", ["insert_part", "mirror_part"])
def test_a_file_that_is_not_there_is_not_asked_about(cloud, tmp_path, name):
    with pytest.raises(S.CommandError, match="no file Gone.oswprt"):
        agent(name, path=str(tmp_path / "Gone.oswprt"))
    assert ui("inserted_file_requests")["requests"] == []


@pytest.mark.parametrize("how", ["copy part", "move part", "copy assembly", "move assembly"])
def test_a_file_that_changed_is_a_sync_issue_in_words_for_the_user(server, trash, docs, monkeypatch, how):
    go = route(how, docs)
    nut = docs / "Job" / "Nut.oswprt"
    go()
    answer()
    other = cube_file(docs.parent / "grown" / "Nut.oswprt", SECRET).read_bytes()
    while_it_runs(monkeypatch, *LAST[how.split()[1]], lambda: nut.write_bytes(other) and None)
    go()
    [it] = ui("collab_issues")["issues"]
    assert it["copied"] == how.startswith("copy") and "Nut.oswprt changed after it was allowed, so it was not sent: do it again to send it as it is now" in it["why"]
