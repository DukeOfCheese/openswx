"""Moving and copying local assemblies into the Cloud through the commands (files_move, files_copy, collab_enable):
the move asks first with what will go, names the other assemblies that use what leaves and the unsaved documents
(saved on confirm), asks about files changed since an earlier copy, moves a folder's assemblies together with each
part once, copies without trashing, and collab_enable copies an open assembly as it is on screen and opens it as the
cloud assembly. An agent's move stays in its workspace. Against the fake server of test_files_transfer.py."""

# ruff: noqa: F811 (fixtures are imported, then asked for by name)

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

pytest.importorskip("openswx_collab_core")
pytest.importorskip("httpx")
pytest.importorskip("msgpack")

from openswx import session as S  # noqa: E402
from openswx.collab import asmdoc as A  # noqa: E402
from openswx.collab import doc as D  # noqa: E402
from openswx.core.document import DocumentError  # noqa: E402
from openswx.files import asmplan as P  # noqa: E402
from openswx.files import transfer  # noqa: E402
from test_collab_doc import _home  # noqa: E402, F401 (a fresh home and documents folder for every test)
from test_files_asm_move import EDITED, at_robot, by_name, hook, made, refs, robot, serve  # noqa: E402
from test_files_asm_plan import asm_file, comp, load, part_dict, part_file, put_in  # noqa: E402
from test_files_transfer import allowed, assembly_using, call, move, saved_part, state_of  # noqa: E402
from test_files_transfer import docs, events, net, server, trash  # noqa: E402, F401 (the fake collaboration server)

FAILS = (DocumentError, S.CommandError)


def trashed(events) -> list[str]:
    return [n for e, n in events if e == "trash"]


def rows(out: dict) -> dict[str, dict]:
    return {m["name"]: m for m in out["moving"]}


def names(paths) -> list[str]:
    return sorted(Path(p).name for p in paths)


def copy(key: str, to_key: str = "project:p1", **kw) -> dict:
    return call("files_copy", root="local", key=key, to_root="cloud", to_key=to_key, **kw)


def depth(content: dict) -> float:
    return next(f for f in content["features"] if f["type"] == "extrude")["params"]["depth"]


def rig(folder: Path) -> Path:
    """Robot.oswasm in `folder` made of real parts: the subassembly Wrist (Wrist/Wrist.oswasm, with Wrist/Arm.oswprt),
    Base.oswprt and an imported part Bolt."""
    base = saved_part(folder / "Base.oswprt")
    arm = saved_part(folder / "Wrist" / "Arm.oswprt", depth=5.0)
    wrist = asm_file(folder / "Wrist" / "Wrist.oswasm", [comp("arm", "Arm.oswprt", load(arm))])
    return put_in(asm_file(folder / "Robot.oswasm", [comp("wrist", "Wrist/Wrist.oswasm", load(wrist)),
                                                      comp("base", "Base.oswprt", load(base)),
                                                      comp("bolt", copy=part_dict("Bolt", 3.0))]))


# ------------------------------------------------------------------------------------------------- files_move


def test_moving_an_assembly_asks_first_with_what_will_go(server, trash, docs, events):
    robot(docs)
    out = move("Robot.oswasm")
    assert out["needs"] == "confirm_assemblies" and out["moved"] is False
    got = rows(out)
    assert sorted(got) == ["Arm", "Base", "Bolt", "Robot", "Wrist"]
    assert got["Bolt"] == {"name": "Bolt", "kind": "part", "source": "", "how": "from_copy",
                           "detail": f"made from the copy in Robot.oswasm: {P.WHY_IMPORTED}", "folder": "",
                           "leaves": False}
    assert (got["Arm"]["how"], got["Arm"]["folder"], got["Arm"]["leaves"]) == ("new", "Wrist", True)
    assert (got["Wrist"]["kind"], got["Wrist"]["folder"]) == ("assembly", "Wrist")
    assert (got["Robot"]["folder"], got["Base"]["folder"], got["Robot"]["detail"]) == ("", "", "")
    assert names(out["parts"]) == names(out["leaving"]) == ["Arm.oswprt", "Base.oswprt", "Robot.oswasm",
                                                            "Wrist.oswasm"]
    assert out["changed"] == [] and out["unsaved"] == [] and out["assemblies"] == [] and out["complete"] is True
    assert server.created() == [] and events == []  # (nothing made, nothing trashed)


def test_other_assemblies_using_its_parts_are_named(server, trash, docs, events):
    for how in ("copy", "move"):
        folder = docs / how
        top = robot(folder)
        other = assembly_using(folder / "Other.oswasm", folder / "Base.oswprt")
        out = move(f"{how}/Robot.oswasm")
        assert out["needs"] == "confirm_assemblies"
        assert out["assemblies"] == [str(other.resolve())]  # (not Robot or Wrist: they move with it)
        before = len(server.created())
        out = move(f"{how}/Robot.oswasm", confirm_assemblies=how)
        assert out["failed"] == 0 and out["ok"] == 5
        assert len(server.created()) == before + (5 if how == "copy" else 4)  # (the same imported Bolt: reused)
        files = [top, folder / "Base.oswprt", folder / "Wrist" / "Arm.oswprt", folder / "Wrist" / "Wrist.oswasm"]
        if how == "copy":
            assert all(f.exists() for f in files) and trashed(events) == []
        else:
            assert not any(f.exists() for f in files) and other.exists()
            assert sorted(trashed(events)) == ["Arm.oswprt", "Base.oswprt", "Robot.oswasm", "Wrist.oswasm"]


def test_an_assembly_move_confirmed_with_a_folder_unread_trashes_its_files(server, trash, docs, events, monkeypatch):
    from test_files_transfer import unreadable
    rig(docs)
    (docs / "Locked").mkdir()
    unreadable(monkeypatch, [docs / "Locked"])
    out = move("Robot.oswasm")
    assert out["complete"] is False and "Locked" in out["message"] and "too many" not in out["message"]
    out = move("Robot.oswasm", confirm_assemblies="move")  # (moved anyway: the same folder no longer keeps a file)
    assert out["failed"] == 0, out
    assert sorted(trashed(events)) == ["Arm.oswprt", "Base.oswprt", "Robot.oswasm", "Wrist.oswasm"]


def test_unsaved_changes_are_listed_and_saved_on_confirm(server, trash, docs, events, net):
    rig(docs)
    arm = docs / "Wrist" / "Arm.oswprt"
    S.open_part(str(arm))
    doc = S.APP.active_doc
    S.edit_feature("Boss-Extrude1", {"depth": 33})
    assert doc.dirty
    out = move("Robot.oswasm")
    assert out["unsaved"] == ["Arm"] and server.created() == []
    out = move("Robot.oswasm", confirm_assemblies="move")
    assert out["failed"] == 0, out
    cloud_arm = by_name(server)["Arm"]["id"]
    assert depth(server.contents[cloud_arm]) == 33  # (the cloud Arm has the edit)
    assert depth(json.loads((trash / "Arm.oswprt").read_text(encoding="utf-8"))) == 33  # (and so does the file)
    assert not arm.exists() and not doc.dirty
    assert D.client_for(doc) is not None and D.client_for(doc).document_id == cloud_arm  # (it became the cloud part)


def test_changed_copies_must_be_answered(server, trash, docs, events):
    top = robot(docs)
    assert copy("Robot.oswasm")["ok"] == 5
    first = by_name(server)["Robot"]["id"]
    data = load(top)
    data["mates"] = [{"id": "m9", "name": "Lock1", "type": "lock", "a": {"component": "base", "entity": "Face1"},
                      "b": {"component": "bolt", "entity": "Face1"}}]
    top.write_text(json.dumps(data), encoding="utf-8")  # (changed since it was copied)
    out = move("Robot.oswasm")
    [changed] = out["changed"]
    assert changed == {"path": str(top.resolve()), "name": "Robot", "kind": "assembly", "doc_id": first}
    assert rows(out)["Robot"]["how"] == "reused"
    out = move("Robot.oswasm", confirm_assemblies="move")
    assert out == {"needs": "changed_files", "moved": False, "changed": [changed]}
    assert len(server.created()) == 5 and trashed(events) == []
    out = move("Robot.oswasm", confirm_assemblies="move", changed_files={changed["path"]: "upload"})
    assert out["failed"] == 0 and made(events).count("Robot") == 2 and len(server.created()) == 6
    # (Wrist and Base are the copied ones, unchanged: reused and trashed; Arm, used only by the reused Wrist, stays)
    assert sorted(trashed(events)) == ["Base.oswprt", "Robot.oswasm", "Wrist.oswasm"]
    assert (docs / "Wrist" / "Arm.oswprt").exists()
    new = [d for d in server.created() if d["name"] == "Robot" and d["id"] != first]
    assert len(new) == 1 and server.contents[new[0]["id"]]["mates"][0]["name"] == "Lock1"


def test_a_file_that_saving_on_confirm_changes_is_asked_about(server, trash, docs, events):
    rig(docs)
    assert copy("Robot.oswasm")["ok"] == 5
    base = docs / "Base.oswprt"
    top = put_in(asm_file(docs / "Cart.oswasm", [comp("base", "Base.oswprt", load(base))]))  # (new; its Base copied before)
    S.open_part(str(base))
    doc = S.APP.active_doc
    S.edit_feature("Boss-Extrude1", {"depth": 33})  # (not saved: the file is still the copied one)
    out = move("Cart.oswasm")
    assert out["unsaved"] == ["Base"] and out["changed"] == [] and rows(out)["Base"]["how"] == "reused"
    out = move("Cart.oswasm", confirm_assemblies="move")  # (saving Base makes it changed since it was copied)
    assert out["needs"] == "changed_files" and out["moved"] is False, out
    [changed] = out["changed"]
    assert changed["path"] == str(base.resolve()) and changed["name"] == "Base"
    assert not doc.dirty and depth(load(base)) == 33  # (saved)
    assert len(server.created()) == 5 and trashed(events) == []  # (nothing made, nothing trashed)
    out = move("Cart.oswasm", confirm_assemblies="move", changed_files={changed["path"]: "upload"})
    assert out["failed"] == 0, out
    assert depth(server.contents[[d for d in server.created() if d["name"] == "Base"][-1]["id"]]) == 33
    assert not top.exists()


def test_moving_a_folder_moves_its_assemblies_with_each_part_once(server, trash, docs, events):
    base = part_file(docs / "Rigs" / "Parts" / "Base.oswprt")
    asm_file(docs / "Rigs" / "A.oswasm", [comp("base", "Parts/Base.oswprt", load(base))])
    asm_file(docs / "Rigs" / "B.oswasm", [comp("base", "Parts/Base.oswprt", load(base)),
                                          comp("bolt", copy=part_dict("Bolt", 3.0))])
    part_file(docs / "Rigs" / "Loose.oswprt", 4.0)
    out = move("Rigs")
    assert out["needs"] == "confirm_assemblies" and sorted(rows(out)) == ["A", "B", "Base", "Bolt", "Loose"]
    assert rows(out)["Base"]["folder"] == "Rigs/Parts" and rows(out)["A"]["folder"] == "Rigs"
    assert names(out["parts"]) == ["A.oswasm", "B.oswasm", "Base.oswprt", "Loose.oswprt"]
    out = move("Rigs", confirm_assemblies="move")
    assert out["failed"] == 0 and out["ok"] == 5
    assert sorted(made(events)) == ["A", "B", "Base", "Bolt", "Loose"]  # (Base once)
    d = by_name(server)
    assert refs(server, "A") == [{"document": d["Base"]["id"], "seq": 0}] == refs(server, "B")[:1]
    folders = {f["name"]: f for f in server.folders.values()}
    assert sorted(folders) == ["Parts", "Rigs"]  # (each folder made once, the layout kept)
    assert folders["Rigs"]["parent_id"] is None and folders["Parts"]["parent_id"] == folders["Rigs"]["id"]
    assert d["Base"]["folder_id"] == folders["Parts"]["id"]
    assert d["A"]["folder_id"] == d["B"]["folder_id"] == d["Loose"]["folder_id"] == folders["Rigs"]["id"]
    assert state_of(out, "Loose.oswprt")["state"] == "ok"  # (moved one by one, as a part is)
    assert not (docs / "Rigs").exists()  # (emptied: to the trash)


def test_files_copy_of_an_assembly_keeps_every_file(server, trash, docs, events):
    top = robot(docs)
    S.open_part(str(top))
    local = S.APP.active_doc
    files = [top, docs / "Base.oswprt", docs / "Wrist" / "Arm.oswprt", docs / "Wrist" / "Wrist.oswasm"]
    before = [f.read_bytes() for f in files]
    out = copy("Robot.oswasm")
    assert out["ok"] == 5 and out["failed"] == 0 and "needs" not in out
    assert sorted(made(events)) == ["Arm", "Base", "Bolt", "Robot", "Wrist"]
    assert trashed(events) == [] and [f.read_bytes() for f in files] == before
    assert S.APP.active_doc is local and local.path and D.client_for(local) is None  # (it stays the local one)


def test_a_solidworks_assembly_in_a_moved_folder_is_skipped(server, trash, docs):
    saved_part(docs / "Kit" / "Pin.oswprt")
    (docs / "Kit" / "Old.sldasm").write_bytes(b"not read")
    out = move("Kit", confirm_assemblies="move")
    item = state_of(out, "Old.sldasm")
    assert item["state"] == "skipped" and item["reason"] == transfer.SLDASM_SKIPPED
    assert state_of(out, "Pin.oswprt")["state"] == "ok" and (docs / "Kit" / "Old.sldasm").exists()


def gear(name: str = "Gear", depth: float = 12.5):
    """An open part never saved (a sketched block), made the active document."""
    S.new_part(name=name)
    sk = S.create_sketch("Top")["sketch"]
    S.sketch_rectangle(sk, [0, 0], [10, 10])
    S.extrude(sk, depth=depth)
    return S.APP.active_doc


def test_an_assembly_following_a_changed_part_is_listed_and_saved_on_confirm(server, trash, docs, events):
    top = robot(docs)
    part = gear()
    S.open_part(str(top))
    local = S.APP.active_doc
    S.insert_component(source="Gear")  # (never saved: saving the assembly writes it beside it)
    S.save_part(str(top))
    put_in(top, docs / "Gear.oswprt")
    assert (docs / "Gear.oswprt").exists() and not local.dirty
    S.activate_document("Gear")
    S.edit_feature("Boss-Extrude1", {"depth": 20})
    assert part.dirty and not local.dirty
    out = move("Robot.oswasm")
    assert sorted(out["unsaved"]) == ["Gear", "Robot"]  # (Robot for what it follows)
    out = move("Robot.oswasm", confirm_assemblies="copy")
    assert out["failed"] == 0 and not part.dirty
    assert depth(server.contents[by_name(server)["Gear"]["id"]]) == 20
    assert depth(load(docs / "Gear.oswprt")) == 20


def test_files_copy_of_an_open_assembly_sends_what_is_on_screen(server, trash, docs, events):
    top = robot(docs)
    gear()
    S.open_part(str(top))
    local = S.APP.active_doc
    S.insert_component(source="Gear")  # (not saved)
    before = top.read_bytes()
    out = copy("Robot.oswasm")
    assert out["failed"] == 0 and "Gear" in made(events)
    assert {"document": by_name(server)["Gear"]["id"], "seq": 0} in refs(server, "Robot")
    assert top.read_bytes() == before and local.dirty and not (docs / "Gear.oswprt").exists()  # (nothing saved)


# ------------------------------------------------------------------------------------------------- collab_enable


def test_collab_enable_on_an_assembly_copies_and_opens_it_as_the_cloud_assembly(server, trash, docs, events, net):
    serve(server, net)
    top = robot(docs)
    S.new_part(name="Gear")  # (never saved: it goes as it is on screen)
    sk = S.create_sketch("Top")["sketch"]
    S.sketch_rectangle(sk, [0, 0], [10, 10])
    S.extrude(sk, depth=12.5)
    S.open_part(str(top))
    local = S.APP.active_doc
    S.insert_component(source="Gear")
    assert local.dirty  # (not saved: the cloud assembly has it anyway)
    before = top.read_bytes()
    order = list(S.APP.documents)
    out = call("collab_enable", project="p1")
    d = by_name(server)
    assert out["document_id"] == d["Robot"]["id"] and out["name"] == "Robot" and out["project"] == "Rover"
    assert out["shared"] is True and all(i["state"] == "ok" for i in out["items"])
    assert sorted(made(events)) == ["Arm", "Base", "Bolt", "Gear", "Robot", "Wrist"]
    assert depth(server.contents[d["Gear"]["id"]]) == 12.5  # (the unsaved part, as on screen)
    assert {"document": d["Gear"]["id"], "seq": 0} in refs(server, "Robot")
    assert trashed(events) == [] and top.read_bytes() == before  # (nothing trashed, the file untouched)
    c = D.client_for(S.APP.active_doc)
    assert isinstance(c, A.AsmClient) and c.document_id == d["Robot"]["id"]
    assert list(S.APP.documents) == order and S.APP.active == "Robot"  # (in the local tab's place)
    assert not any(x is local for x in S.APP.documents.values())
    assert D.client_for(S.APP.documents["Gear"]) is None  # (its open parts stay local)


def test_collab_enable_keeps_an_assembly_edited_while_it_was_sent(server, trash, docs, events, net, monkeypatch):
    serve(server, net)
    top = robot(docs)
    S.open_part(str(top))
    local = S.APP.active_doc

    def edit():
        local.mate_counter += 1  # (changed while the move runs: not in what was sent)
    at_robot(server, monkeypatch, edit)
    out = call("collab_enable", project="p1")
    robot_id = by_name(server)["Robot"]["id"]
    item = next(i for i in out["items"] if i["name"] == "Robot")
    assert (item["state"], item["reason"], item["doc_id"]) == ("failed", EDITED, robot_id)
    assert S.APP.active_doc is local and D.client_for(local) is None  # (its tab and its edit stay)
    assert any(D.client_for(d) is not None and D.client_for(d).document_id == robot_id
               for d in S.APP.documents.values())  # (the cloud assembly is made and open beside it)
    assert trashed(events) == [] and top.exists()


def test_collab_enable_on_an_assembly_with_unsaved_changes_is_never_taken_for_an_earlier_copy(server, trash, docs,
                                                                                                events, net):
    serve(server, net)
    top = robot(docs)
    assert copy("Robot.oswasm")["ok"] == 5  # (an earlier copy of the file as it is on disk)
    first = by_name(server)["Robot"]["id"]
    gear()
    S.open_part(str(top))
    local = S.APP.active_doc
    S.insert_component(source="Gear")  # (not saved: the file still has the copied bytes)
    assert local.dirty
    out = call("collab_enable", project="p1")
    new = [d["id"] for d in server.created() if d["name"] == "Robot" and d["id"] != first]
    assert len(new) == 1 and out["document_id"] == new[0] and out["shared"] is True
    gear_id = by_name(server)["Gear"]["id"]
    assert {"document": gear_id, "seq": 0} in [c["ref"] for c in server.contents[new[0]]["components"]]
    c = D.client_for(S.APP.active_doc)
    assert c is not None and c.document_id == new[0]  # (replaced by the assembly holding the edit, not the first)
    assert not any(x is local for x in S.APP.documents.values())


def test_running_collab_enable_again_after_an_edit_kept_the_tab_sends_the_edit(server, trash, docs, events, net,
                                                                              monkeypatch):
    serve(server, net)
    top = robot(docs)
    S.open_part(str(top))
    local = S.APP.active_doc
    once = []

    def edit():
        if not once:
            once.append(1)
            local.mate_counter += 1  # (changed while the first move runs: not in what was sent)
    at_robot(server, monkeypatch, edit)
    out = call("collab_enable", project="p1")
    first = by_name(server)["Robot"]["id"]
    assert S.APP.active_doc is local and D.client_for(local) is None  # (kept: EDITED)
    count = len(server.created())
    out = call("collab_enable", project="p1")
    new = [d["id"] for d in server.created() if d["name"] == "Robot" and d["id"] != first]
    assert len(new) == 1 and out["document_id"] == new[0] and out["shared"] is True
    assert len(server.created()) == count + 1  # (only the edited assembly made again; its parts adopted)
    assert server.contents[new[0]]["mate_counter"] == 1  # (the edit is in the Cloud)
    assert all(i["state"] == "ok" for i in out["items"])
    c = D.client_for(S.APP.active_doc)
    assert c is not None and c.document_id == new[0]  # (the tab is the cloud assembly holding the edit)
    assert not any(x is local for x in S.APP.documents.values())
    assert trashed(events) == [] and top.exists()


def test_running_collab_enable_again_after_the_cloud_assembly_did_not_open_makes_nothing_twice(server, trash, docs,
                                                                                               events, net,
                                                                                               monkeypatch):
    from openswx.collab import commands_collab as cc
    serve(server, net)
    robot(docs)
    S.open_part(str(docs / "Robot.oswasm"))
    local = S.APP.active_doc
    real = cc.open_cloud_document
    calls = []

    def flaky(document_id):
        calls.append(document_id)
        if len(calls) == 1:
            raise DocumentError("cannot reach collab.test")
        return real(document_id)
    monkeypatch.setattr(cc, "open_cloud_document", flaky)
    call("collab_enable", project="p1")
    assert S.APP.active_doc is local and len(server.created()) == 5  # (kept: not opened)
    out = call("collab_enable", project="p1")
    robot_id = by_name(server)["Robot"]["id"]
    assert len(server.created()) == 5 and out["document_id"] == robot_id and out["shared"] is True  # (adopted)
    assert D.client_for(S.APP.active_doc).document_id == robot_id
    assert not any(x is local for x in S.APP.documents.values())


def test_collab_enable_on_a_never_saved_assembly_replaces_only_that_one(server, trash, docs, events, net, monkeypatch):
    from openswx.core.assembly import AssemblyDocument
    serve(server, net)
    gear()
    S.new_assembly("First")
    first = S.APP.active_doc
    S.insert_component(source="Gear")
    second = AssemblyDocument("Second")  # (another never-saved assembly, opened and edited while the move runs)
    second.dirty = True

    def switch():
        S.APP.documents["Second"] = second
        S.APP.active = "Second"

    def before(request):
        body = json.loads(request.content) if request.method == "POST" and request.url.path.endswith("/documents")             else None
        if body is not None and body["name"] == "First":
            switch()
    hook(server, monkeypatch, before)
    out = call("collab_enable", project="p1")
    first_id = by_name(server)["First"]["id"]
    assert out["shared"] is True and out["document_id"] == first_id
    assert S.APP.documents.get("Second") is second and S.APP.active == "Second"  # (not closed: never sent)
    assert not any(d is first for d in S.APP.documents.values())
    assert D.client_for(S.APP.documents["First"]).document_id == first_id


def test_collab_enable_asks_about_changed_files(server, trash, docs, events, net):
    serve(server, net)
    top = robot(docs)
    assert copy("Robot.oswasm")["ok"] == 5
    part_file(docs / "Base.oswprt", 20.0)  # (changed since it was copied)
    data = load(top)
    data["components"] = [c for c in data["components"] if c["name"] != "bolt"]
    top.write_text(json.dumps(data), encoding="utf-8")
    S.open_part(str(top))
    out = call("collab_enable", project="p1")
    assert out["needs"] == "changed_files" and out["shared"] is False
    paths = names(c["path"] for c in out["changed"])
    assert paths == ["Base.oswprt"]  # (not Robot: it goes as it is on screen, never taken for its file's copy)
    assert len(server.created()) == 5
    answers = {c["path"]: "upload" for c in out["changed"]}
    out = call("collab_enable", project="p1", changed_files=answers)
    assert out["shared"] is True and made(events).count("Base") == 2 and made(events).count("Robot") == 2


# ------------------------------------------------------------------------------------------------- an agent


def test_an_agent_s_assembly_move_stays_in_the_workspace(server, trash, docs, events, monkeypatch):
    ws = docs / "ws"
    secrets = [part_file(docs / "out" / "Secret.oswprt", 10.0), part_file(docs / "out" / "Secret2.oswprt", 10.0)]
    for folder, secret in ((ws / "Rig", secrets[0]), (ws / "Two", secrets[1])):
        arm = part_file(folder / "Arm.oswprt")
        asm_file(folder / "Rig.oswasm", [comp("arm", "Arm.oswprt", load(arm)),
                                         comp("secret", str(secret), part_dict(secret.stem, 7.0))])
    linked = True
    try:
        (ws / "Rig" / "Link.oswprt").symlink_to(saved_part(docs / "out" / "Linked.oswprt"))
    except OSError:
        linked = False  # (this system does not let the tests make links)
    read: list[str] = []
    for mod, fn in ((P, "_read"), (transfer, "_sha_file"), (transfer, "_file_content")):
        real = getattr(mod, fn)

        def spy(path, *a, _real=real, **k):
            read.append(os.path.normcase(str(Path(path).resolve())))
            return _real(path, *a, **k)
        monkeypatch.setattr(mod, fn, spy)
    monkeypatch.setenv("OPENSWX_WORKSPACE", str(ws))
    rig_move = {"root": "local", "key": "ws/Rig", "to_root": "cloud", "to_key": "project:p1"}
    out = S.call("files_move", rig_move, "agent")
    assert rows(out)["Secret"]["how"] == "from_copy" and P.WHY_WORKSPACE in rows(out)["Secret"]["detail"]
    out = allowed("files_move", **rig_move, confirm_assemblies="move")
    assert depth(server.contents[by_name(server)["Secret"]["id"]]) == 7.0  # (made from the copy)
    assert secrets[0].exists() and "Secret.oswprt" not in trashed(events)
    assert os.path.normcase(str(secrets[0].resolve())) not in read  # (never read)
    assert sorted(trashed(events)) == ["Arm.oswprt", "Rig.oswasm"]
    if linked:
        item = state_of(out, "Link.oswprt")
        assert item["state"] == "skipped" and "agent workspace" in item["reason"]
        assert "Linked" not in made(events)
    # the user's own move of the same is not limited by the agent workspace
    put_in(ws / "Two" / "Rig.oswasm", secrets[1])
    out = S.call("files_move", {"root": "local", "key": "ws/Two", "to_root": "cloud", "to_key": "project:p1",
                                "confirm_assemblies": "move"}, "ui")
    assert out["failed"] == 0
    assert depth(server.contents[by_name(server)["Secret2"]["id"]]) == 10.0 and not secrets[1].exists()


def test_an_agent_s_collab_enable_on_an_assembly_reads_nothing_outside_the_workspace(server, trash, docs, events,
                                                                                    net, monkeypatch):
    serve(server, net)
    ws = docs / "ws"
    secret = saved_part(docs / "out" / "Secret.oswprt", depth=7.0)
    arm = saved_part(ws / "Arm.oswprt", depth=5.0)
    S.open_part(str(secret))  # (the user opened a part saved outside the workspace, unchanged)
    S.open_part(str(arm))
    S.new_assembly("Rig")
    S.insert_component(source="Secret")  # (the assembly follows the open part outside the workspace)
    S.insert_component(source="Arm")
    S.save_part(str(ws / "Rig.oswasm"))
    part_file(secret, 99.0)  # (the file outside changed on disk: were it read, the cloud part would be 99 deep)
    read: list[str] = []
    for mod, fn in ((P, "_read"), (transfer, "_sha_file"), (transfer, "_file_content"), (transfer, "_open_part")):
        real = getattr(mod, fn)

        def spy(path, *a, _real=real, **k):
            read.append(os.path.normcase(str(Path(path).resolve())))
            return _real(path, *a, **k)
        monkeypatch.setattr(mod, fn, spy)
    monkeypatch.setenv("OPENSWX_WORKSPACE", str(ws))
    out = allowed("collab_enable", project="p1")
    assert out["shared"] is True, out
    d = by_name(server)
    assert depth(server.contents[d["Secret"]["id"]]) == 7.0  # (made from the copy the assembly keeps)
    assert os.path.normcase(str(secret.resolve())) not in read  # (never read)
    assert depth(server.contents[d["Arm"]["id"]]) == 5.0  # (a file inside the workspace is read as usual)
    assert trashed(events) == [] and secret.exists()


@pytest.mark.parametrize("args", [{"name": "a\0b"}, {"name": "x" * 201}, {"name": ""}, {"name": "   "},
                                  {"changed_files": ["Robot.oswasm"]}, {"changed_files": {"x": "both"}},
                                  {"changed_files": {"a\0b": "cloud"}}],
                         ids=["zero", "201", "empty", "blank", "files-list", "files-both", "files-zero"])
def test_hostile_arguments_of_collab_enable_on_an_assembly_are_refused(server, trash, docs, events, net, args):
    serve(server, net)
    top = robot(docs)
    S.open_part(str(top))
    local = S.APP.active_doc
    with pytest.raises(FAILS) as got:
        S.call("collab_enable", {"project": "p1", **args}, "agent")
    want = "name: " if "name" in args else "changed_files: "
    assert want in str(got.value)
    assert server.created() == [] and events == [] and S.APP.active_doc is local and D.client_for(local) is None


# ------------------------------------------------------------------------------------------------- hostile


@pytest.mark.parametrize("bad", [["Robot.oswasm"], {f"p{i}": "cloud" for i in range(5000)}, {"a\0b": "cloud"},
                                 {"x": "both"}, {"": "cloud"}, {"x" * 4097: "cloud"}],
                         ids=["list", "5000", "zero", "both", "empty", "long"])
def test_hostile_changed_files_are_refused(server, trash, docs, events, bad):
    top = robot(docs)
    for run in (lambda: move("Robot.oswasm", confirm_assemblies="move", changed_files=bad),
                lambda: move("Robot.oswasm", changed_files=bad),
                lambda: copy("Robot.oswasm", changed_files=bad)):
        with pytest.raises(FAILS) as got:
            run()
        assert str(got.value).startswith("changed_files: ")
    if bad == {"x": "both"}:
        assert str(got.value) == "changed_files: each value is 'cloud' or 'upload'"
    S.open_part(str(top))
    with pytest.raises(FAILS):
        S.call("collab_enable", {"project": "p1", "changed_files": bad}, "agent")
    assert server.created() == [] and events == []


def test_a_hostile_confirmation_is_refused(server, trash, docs, events):
    robot(docs)
    with pytest.raises(FAILS) as got:
        move("Robot.oswasm", confirm_assemblies="yes")
    assert "confirm_assemblies is 'copy' or 'move'" in str(got.value)
    assert server.created() == [] and events == []


def test_the_tops_of_a_folder_are_the_assemblies_no_other_uses(docs):
    base = part_file(docs / "Base.oswprt")
    sub = asm_file(docs / "Sub.oswasm", [comp("base", "Base.oswprt", load(base))])
    one = asm_file(docs / "One.oswasm", [comp("sub", "Sub.oswasm", load(sub))])
    two = asm_file(docs / "Two.oswasm", [comp("sub", "Sub.oswasm", load(sub))])
    loop_a = docs / "LoopA.oswasm"
    asm_file(loop_a, [comp("b", "LoopB.oswasm", part_dict("x"))])
    loop_b = asm_file(docs / "LoopB.oswasm", [comp("a", "LoopA.oswasm", part_dict("y"))])
    (docs / "Bad.oswasm").write_text("not json", encoding="utf-8")
    paths = [p.resolve() for p in (sub, one, two, loop_a, loop_b, docs / "Bad.oswasm")]
    tops = transfer.assembly_tops(paths)
    assert names(tops) == ["Bad.oswasm", "LoopA.oswasm", "One.oswasm", "Two.oswasm"]  # (a loop: one of it)
