"""Which component files of an assembly on its way into the Cloud the user is asked about: those that are not in the folder of
the assembly that is moved or copied, or below it, and that the user did not put in it (asmplan._Gather.asked_about).

The parts are cubes, so the depth of an extrusion says whether the file or the copy in the assembly went up."""

# ruff: noqa: F811 (fixtures are imported, then asked for by name)

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest

pytest.importorskip("openswx_collab_core")
pytest.importorskip("httpx")
pytest.importorskip("msgpack")

from openswx.core.document import PartDocument  # noqa: E402
from openswx.files import asmmove  # noqa: E402
from openswx.files.local import TEST_TRASH_ENV  # noqa: E402
from openswx.system import insertask, shares  # noqa: E402
from test_collab_doc import _home  # noqa: E402, F401
from test_component_files_asked import (COPY, _answers, agent, answer_it, close_all, copy_of, depths, loaded, mv, names,  # noqa: E402, F401
                                        part_of, rig, ui, written)
from test_files_transfer import docs, events, net, server, trash  # noqa: E402, F401
from test_inserted_files_asked import _nothing_asked_before, received  # noqa: E402, F401
from test_inserted_shapes import cube_file, let  # noqa: E402, F401

NUT = 3.5  # mm: the side of the file; the copy in the assembly has COPY

HOW = ["copy", "share", "move"]


def goes(how: str, asm: Path, docs: Path, who=ui):
    """A call that puts `asm` in the Cloud; a move is confirmed without a list."""
    key = asm.relative_to(docs).as_posix() if asm.is_relative_to(docs) else None
    if how == "share":
        ui("open_part", path=str(asm))
        return lambda: who("collab_enable", project="p1")
    return (lambda: mv(who, key=key)) if how == "move" else (lambda: copy_of(key, who))


def restarted() -> None:
    close_all()
    insertask.reset()
    shares._inserted.clear()


def link_to(link: Path, folder: Path) -> None:
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(folder), str(link))
    else:
        link.symlink_to(folder, target_is_directory=True)


@pytest.mark.parametrize("who", [ui, agent])
@pytest.mark.parametrize("answer", ["upload", "without"])
@pytest.mark.parametrize("how", HOW)
def test_a_file_elsewhere_in_the_documents_folder_is_asked_about(server, trash, docs, events, how, answer, who):
    nut = cube_file(docs / "Private" / "Nut.oswprt", NUT)
    go = goes(how, rig(docs / "Jobs" / "Rig.oswasm", nut), docs, who)
    q = go()
    assert q["needs"] == "inserted_files" and names(q) == ["Nut.oswprt"] and server.contents == {} and events == []
    [f] = q["files"]
    assert f["leaves"] is (how == "move") and f["used"] == ["Bolt-1 in Rig"]
    assert (f["path"] == str(nut)) if who is ui else ("path" not in f and str(nut.parent) not in json.dumps(q))
    answer_it(q, answer)
    out = go()
    assert "needs" not in out and not out.get("failed")
    assert list(depths(server).values()) == [NUT if answer == "upload" else COPY]
    assert nut.exists() is not (how == "move" and answer == "upload")


@pytest.mark.parametrize("who", [ui, agent])
@pytest.mark.parametrize("how", HOW)
def test_files_in_the_assemblys_folder_and_below_are_not_asked_about(server, trash, docs, how, who):
    files = [cube_file(docs / "Jobs" / "Nut.oswprt", NUT), cube_file(docs / "Jobs" / "Parts" / "Deep" / "Pin.oswprt", 4.5)]
    out = let(goes(how, rig(docs / "Jobs" / "Rig.oswasm", *files), docs, who))
    assert "needs" not in out and sorted(depths(server).values()) == [NUT, 4.5]


@pytest.mark.parametrize("how", HOW)
def test_the_documents_folder_is_not_an_assemblys_own(server, trash, docs, how):
    files = [cube_file(docs / "Nut.oswprt", NUT), cube_file(docs / "Parts" / "Pin.oswprt", 4.5)]
    assert names(goes(how, rig(docs / "Rig.oswasm", *files), docs)()) == ["Nut.oswprt", "Pin.oswprt"] and server.contents == {}


@pytest.mark.parametrize("who", [ui, agent])
def test_an_assembly_outside_the_documents_folder_has_no_folder_either(server, trash, docs, tmp_path, who):
    files = [cube_file(tmp_path / "Far" / "Nut.oswprt", NUT), cube_file(tmp_path / "Far" / "Parts" / "Pin.oswprt", 4.5)]
    q = goes("share", rig(tmp_path / "Far" / "Rig.oswasm", *files), docs, who)()
    assert names(q) == ["Nut.oswprt", "Pin.oswprt"] and server.contents == {}


def test_nor_is_a_folder_that_has_the_documents_folder_in_it(server, trash, docs, tmp_path):
    nut = cube_file(docs / "Nut.oswprt", NUT)
    assert names(goes("share", rig(tmp_path / "Rig.oswasm", nut), docs)()) == ["Nut.oswprt"]


def test_an_assembly_that_was_never_saved_has_no_folder(server, trash, docs):
    nut = cube_file(docs / "Jobs" / "Nut.oswprt", NUT)
    ui("new_assembly", name="Rig")
    agent("insert_component", source=str(nut))
    assert names(ui("collab_enable", project="p1")) == ["Nut.oswprt"]


@pytest.mark.parametrize("answer", ["upload", "without"])
@pytest.mark.parametrize("how", HOW)
def test_for_a_subassembly_the_folder_of_the_assembly_that_goes_counts(server, trash, docs, how, answer):
    """Sub's own folder has Nut in it. That does not matter: Rig is what goes."""
    sub = rig(docs / "Lib" / "Sub.oswasm", cube_file(docs / "Lib" / "Nut.oswprt", NUT))
    top = written(docs / "Jobs" / "Rig.oswasm", [part_of("Sub-1", sub, loaded(sub))])
    go = goes(how, top, docs)
    q = go()
    assert sorted(names(q)) == ["Nut.oswprt", "Sub.oswasm"]
    answer_it(q, answer)
    out = go()
    assert "needs" not in out and list(depths(server).values()) == [NUT if answer == "upload" else COPY]


def test_a_subassembly_beside_the_assembly_can_use_a_file_from_elsewhere(server, trash, docs):
    sub = rig(docs / "Jobs" / "Sub.oswasm", cube_file(docs / "Private" / "Nut.oswprt", NUT))
    top = written(docs / "Jobs" / "Rig.oswasm", [part_of("Sub-1", sub, loaded(sub))])
    q = goes("copy", top, docs)()
    assert names(q) == ["Nut.oswprt"] and q["files"][0]["used"] == ["Bolt-1 in Sub"]


# --------------------------------------------------------------------------------------------------- whole folders


def box(docs) -> tuple[Path, Path]:
    nut = cube_file(docs / "Box" / "Parts" / "Nut.oswprt", NUT)
    asm = rig(docs / "Box" / "Jobs" / "Rig.oswasm", nut)
    shutil.rmtree(docs / "Box" / "kept")  # (what `rig` made the copy from)
    return asm, nut


@pytest.mark.parametrize("how", ["copy", "move"])
def test_a_folder_the_user_chose_goes_with_all_that_is_in_it(server, trash, docs, how):
    _, nut = box(docs)
    out = copy_of("Box") if how == "copy" else mv(key="Box")
    assert "needs" not in out and list(depths(server).values()) == [NUT] and nut.exists() is (how == "copy")


def test_a_file_outside_the_folder_the_user_chose_is_asked_about(server, trash, docs):
    asm, nut = box(docs)
    rig(asm, nut, cube_file(docs / "Private" / "Pin.oswprt", 4.5))
    assert names(copy_of("Box")) == ["Pin.oswprt"]


@pytest.mark.parametrize("how", ["copy", "move"])
def test_a_folder_an_agent_names_is_not_the_users_choice(server, trash, docs, how):
    """Left out, the file does not go as a part of the folder either."""
    _, nut = box(docs)

    def go():
        return copy_of("Box", agent) if how == "copy" else mv(agent, key="Box")
    q = go()
    assert names(q) == ["Nut.oswprt"] and server.contents == {}
    answer_it(q)
    out = go()
    assert "needs" not in out and list(depths(server).values()) == [COPY] and nut.exists()
    [row] = [i for i in out["items"] if i["state"] == "skipped"]
    assert (row["name"], row["reason"]) == ("Nut.oswprt", "it was left out, so it stays here")


def loose_box(docs) -> tuple[Path, Path, Path]:
    """`box`, with a part that Rig does not use."""
    asm, nut = box(docs)
    return asm, nut, cube_file(docs / "Box" / "Spare" / "Loose.oswprt", 4.5)


@pytest.mark.parametrize("who", [ui, agent])
def test_the_list_of_a_folder_names_the_parts_that_no_assembly_uses(server, trash, docs, who):
    asm, nut, loose = loose_box(docs)
    shown = mv(who, None, "Box")
    rows = {m["name"]: m for m in shown["moving"]}
    assert sorted(rows) == ["Loose", "Nut", "Rig"]
    assert rows["Loose"] == {"name": "Loose", "kind": "part", "source": str(loose), "how": "new", "detail": "",
                             "folder": "Box/Spare", "leaves": True}
    assert sorted(shown["leaving"]) == sorted(map(str, (asm, nut, loose)))
    if who is ui:
        out = mv(key="Box")
        assert "needs" not in out and depths(server)["Loose"] == 4.5 and not loose.exists()
        [made] = [d for d in server.docs.values() if d["name"] == "Loose"]
        assert server.folders[made["folder_id"]]["name"] == "Spare"


def test_the_list_of_a_folder_leaves_out_what_a_link_leads_to_elsewhere(server, trash, docs, tmp_path, monkeypatch):
    """Such a part does not go, and an agent kept in a folder learns nothing of it."""
    _, _, loose = loose_box(docs / "Work")
    far, near = cube_file(tmp_path / "Far" / "Secret.oswprt", 5.5), cube_file(docs / "Private" / "Hidden.oswprt", 6.5)
    try:
        (loose.parent / "L1.oswprt").symlink_to(far)
        (loose.parent / "L2.oswprt").symlink_to(near)
    except OSError:
        pytest.skip("this system does not let the tests make links")
    assert "Secret" not in json.dumps(mv(confirm=None, key="Work/Box"))
    monkeypatch.setenv("OPENSWX_WORKSPACE", str(docs / "Work"))
    text = json.dumps(mv(agent, None, "Work/Box"))
    assert "Loose" in text and not any(x in text for x in ("Secret", "Hidden", "Far", "Private"))


def file_link(link: Path, file: Path) -> Path:
    try:
        link.symlink_to(file)
    except OSError:
        pytest.skip("this system does not let the tests make links")
    return link


@pytest.mark.parametrize("who", [ui, agent])
@pytest.mark.parametrize("assembly", [True, False])
def test_the_list_says_that_only_the_link_to_a_part_goes(server, trash, docs, who, assembly):
    """In a moved folder: a part that no assembly uses, or one that Rig uses."""
    hidden = cube_file(docs / "Private" / "Hidden.oswprt", 6.5)
    (docs / "Box").mkdir()
    link = file_link(docs / "Box" / "L.oswprt", hidden)
    asm = rig(docs / "Box" / "Rig.oswasm", link if assembly else cube_file(docs / "Box" / "Nut.oswprt", NUT))
    shown = mv(who, None, "Box")
    [row] = [m for m in shown["moving"] if m["source"] == str(link)]
    assert (row["detail"], row["leaves"], row["link"]) == (f"a link to {hidden}; that file stays", True, str(hidden))
    assert not any("link" in m for m in shown["moving"] if m is not row)
    for k in ("leaving", "parts"):
        assert str(link) in shown[k] and str(hidden) not in shown[k] and str(asm) in shown[k]
    if who is ui:
        out = mv(key="Box")
        assert "needs" not in out and 6.5 in depths(server).values() and hidden.exists() and not os.path.lexists(link)


def test_the_list_says_that_only_the_link_to_an_assembly_goes(server, trash, docs):
    nut = cube_file(docs / "Private" / "Nut.oswprt", NUT)
    asm = rig(docs / "Private" / "Rig.oswasm", nut)
    (docs / "Box").mkdir()
    link = file_link(docs / "Box" / "L.oswasm", asm)
    shown = mv(confirm=None, key="Box")
    row = next(m for m in shown["moving"] if m["kind"] == "assembly")
    assert (row["source"], row["link"], row["leaves"]) == (str(link), str(asm), True)
    assert sorted(shown["leaving"]) == sorted([str(link), str(nut)])
    mv(key="Box")
    assert asm.exists() and not nut.exists() and not os.path.lexists(link)


def test_an_agents_list_names_the_file_of_a_link_elsewhere_without_its_folder(tmp_path):
    from openswx.commands.files import in_workspace
    ws, far = tmp_path / "Work", tmp_path / "Private" / "Hidden.oswprt"
    row = {"source": str(ws / "L.oswprt"), "link": str(far), "detail": f"a link to {far}; that file stays"}
    [out] = in_workspace({"moving": [dict(row)]}, ws)["moving"]
    assert out == {"source": str(ws / "L.oswprt"), "link": "Hidden.oswprt", "detail": "a link to Hidden.oswprt; that file stays"}
    assert in_workspace({"moving": [dict(row)]}, tmp_path)["moving"] == [row]


def test_a_part_that_is_in_the_folder_itself_and_by_a_link_is_listed_as_itself(server, trash, docs):
    pin = cube_file(docs / "Box" / "Pin.oswprt", 4.5)
    file_link(docs / "Box" / "A.oswprt", pin)
    rig(docs / "Box" / "Rig.oswasm", cube_file(docs / "Box" / "Nut.oswprt", NUT))
    shown = mv(confirm=None, key="Box")
    [row] = [m for m in shown["moving"] if m["name"] == "Pin"]
    assert (row["source"], "link" in row) == (str(pin), False)


def test_a_question_does_not_say_that_a_file_goes_when_only_its_link_does(server, trash, docs):
    hidden = cube_file(docs / "Private" / "Hidden.oswprt", 6.5)
    (docs / "Jobs").mkdir()
    rig(docs / "Jobs" / "Rig.oswasm", file_link(docs / "Jobs" / "L.oswprt", hidden))
    [f] = mv(key="Jobs/Rig.oswasm")["files"]
    assert (f["path"], f["leaves"]) == (str(hidden), False)


def test_an_agent_learns_nothing_of_where_a_link_out_of_its_folder_leads(server, trash, docs, monkeypatch):
    far = cube_file(docs / "Private" / "Hidden.oswprt", 6.5)
    (docs / "Work" / "Box").mkdir(parents=True)
    link = file_link(docs / "Work" / "Box" / "L.oswprt", far)
    pin = cube_file(docs / "Work" / "Box" / "Pin.oswprt", 4.5)
    rig(docs / "Work" / "Uses.oswasm", pin, link)
    monkeypatch.setenv("OPENSWX_WORKSPACE", str(docs / "Work"))
    shown = mv(agent, None, "Work/Box")  # (a folder without an assembly: asked for the one that uses its parts)
    assert shown["parts"] == [str(pin)] and "Hidden" not in json.dumps(shown) and "Private" not in json.dumps(shown)


@pytest.mark.parametrize("assembly", [True, False])
def test_a_file_in_a_linked_folder_goes_itself_and_the_list_says_so(server, trash, docs, assembly):
    if os.name != "nt":
        pytest.skip("only junctions of Windows are walked")
    nut = cube_file(docs / "Private" / "Nut.oswprt", NUT)
    (docs / "Box").mkdir()
    link_to(docs / "Box" / "J", nut.parent)
    pin = cube_file(docs / "Box" / "Pin.oswprt", 4.5)
    rig(docs / "Box" / "Rig.oswasm", docs / "Box" / "J" / "Nut.oswprt" if assembly else pin)
    [row] = [m for m in mv(confirm=None, key="Box")["moving"] if m["name"] == "Nut"]
    assert (row["source"], row["detail"], row["leaves"]) == (str(nut), "", True) and "link" not in row
    mv(key="Box")
    assert not nut.exists() and NUT in depths(server).values()


# --------------------------------------------------------------------------------------------------- the list of a move


def test_the_list_a_user_confirms_is_the_answer(server, trash, docs):
    nut = cube_file(docs / "Private" / "Nut.oswprt", NUT)
    rig(docs / "Jobs" / "Rig.oswasm", nut)
    shown = mv(confirm=None, key="Jobs/Rig.oswasm")
    [row] = [m for m in shown["moving"] if m["name"] == "Nut"]
    assert (row["source"], row["leaves"]) == (str(nut), True)
    out = mv(key="Jobs/Rig.oswasm")
    assert "needs" not in out and list(depths(server).values()) == [NUT] and not nut.exists()


def test_the_list_an_agent_confirms_is_not(server, trash, docs):
    nut = cube_file(docs / "Private" / "Nut.oswprt", NUT)
    rig(docs / "Jobs" / "Rig.oswasm", nut)
    assert mv(agent, None, "Jobs/Rig.oswasm")["needs"] == "confirm_assemblies"
    mv(confirm=None, key="Jobs/Rig.oswasm")  # (what the user was shown does not answer for the agent's request either)
    q = mv(agent, key="Jobs/Rig.oswasm")
    assert names(q) == ["Nut.oswprt"] and q["waiting_for"] == "user" and server.contents == {} and nut.exists()
    with pytest.raises(Exception, match="(?i)user"):
        agent("answer_inserted_files", id=ui("inserted_file_requests")["requests"][0]["id"], answer="upload")
    assert server.contents == {}


def test_a_move_confirmed_as_a_copy_says_that_the_file_stays(server, trash, docs):
    rig(docs / "Jobs" / "Rig.oswasm", cube_file(docs / "Private" / "Nut.oswprt", NUT))
    assert [f["leaves"] for f in mv(confirm="copy", key="Jobs/Rig.oswasm")["files"]] == [False]


@pytest.mark.parametrize("how", ["list", "confirmed", "copy", "share"])
def test_an_agent_kept_in_a_folder_learns_no_path_outside_it(server, trash, docs, monkeypatch, how):
    nut = cube_file(docs / "Private" / "Nut.oswprt", NUT)
    pin = cube_file(docs / "Jobs" / "Pin.oswprt", 4.5)
    top = rig(docs / "Jobs" / "Rig.oswasm", nut, pin)
    rig(docs / "Elsewhere" / "Uses.oswasm", pin)
    if how == "share":
        ui("open_part", path=str(top))
    monkeypatch.setenv("OPENSWX_WORKSPACE", str(docs / "Jobs"))
    out = (agent("collab_enable", project="p1") if how == "share" else copy_of("Jobs/Rig.oswasm", agent) if how == "copy"
           else mv(agent, None if how == "list" else "copy", "Jobs/Rig.oswasm"))
    text = json.dumps(out)
    assert "Private" not in text and "Elsewhere" not in text
    if how == "list":
        assert out["assemblies"] == ["Uses.oswasm"] and str(top) in out["parts"]
    elif "needs" not in out:
        assert COPY in depths(server).values() and NUT not in depths(server).values()


# ------------------------------------------------------------------------------------------------- what is remembered


@pytest.mark.parametrize("then", ["", "rename the part", "move the part", "move both"])
def test_a_file_the_user_put_in_is_not_asked_about(server, trash, docs, then):
    nut = cube_file(docs / "Box" / "Parts" / "Nut.oswprt", NUT)
    ui("new_assembly", name="Rig")
    ui("insert_component", source=str(nut))
    ui("save_part", path=str(docs / "Box" / "Jobs" / "Rig.oswasm"))
    key = "Box/Jobs/Rig.oswasm"
    ui("files_mkdir", root="local", name="Deep")
    if then == "rename the part":
        ui("files_rename", root="local", key="Box/Parts/Nut.oswprt", name="Bolt.oswprt")
    elif then == "move the part":
        ui("files_move", root="local", key="Box/Parts/Nut.oswprt", to_root="local", to_key="Deep")
    elif then == "move both":
        ui("files_move", root="local", key="Box", to_root="local", to_key="Deep")
        key = "Deep/Box/Jobs/Rig.oswasm"
    if then in ("rename the part", "move the part"):
        ui("save_part")  # (the open assembly follows its part)
    restarted()
    assert "needs" not in copy_of(key) and list(depths(server).values()) == [NUT]


def test_another_file_in_the_place_of_one_that_was_moved_is_asked_about(server, trash, docs):
    nut = cube_file(docs / "Parts" / "Nut.oswprt", NUT)
    ui("new_assembly", name="Rig")
    ui("insert_component", source=str(nut))
    ui("save_part", path=str(docs / "Jobs" / "Rig.oswasm"))
    close_all()
    ui("files_mkdir", root="local", name="Deep")
    ui("files_move", root="local", key="Parts/Nut.oswprt", to_root="local", to_key="Deep")
    cube_file(nut, 9.5)
    restarted()
    assert names(copy_of("Jobs/Rig.oswasm")) == ["Nut.oswprt"]


@pytest.mark.parametrize("how", ["deleted", "folder deleted", "renamed onto", "moved onto", "folder renamed onto"])
def test_the_answer_is_not_for_a_file_that_openswx_puts_in_its_place(server, trash, docs, tmp_path, monkeypatch, how):
    monkeypatch.setenv(TEST_TRASH_ENV, str(tmp_path / "bin"))
    nut, other = cube_file(docs / "Private" / "Nut.oswprt", NUT), cube_file(docs / "Other" / "Nut.oswprt", 9.5)
    ui("new_assembly", name="Rig")
    ui("insert_component", source=str(nut))
    ui("save_part", path=str(docs / "Jobs" / "Rig.oswasm"))
    restarted()
    if how == "deleted":
        ui("files_delete", root="local", key="Private/Nut.oswprt")
        shutil.copy2(other, nut)
    elif how == "folder deleted":
        ui("files_delete", root="local", key="Private")
        cube_file(nut, 9.5)
    else:
        nut.unlink()  # (not by openswx)
    if how == "renamed onto":
        shutil.copy2(other, nut.with_name("Else.oswprt"))
        ui("files_rename", root="local", key="Private/Else.oswprt", name="Nut.oswprt")
    elif how == "moved onto":
        ui("files_move", root="local", key="Other/Nut.oswprt", to_root="local", to_key="Private")
    elif how == "folder renamed onto":
        nut.parent.rmdir()
        ui("files_rename", root="local", key="Other", name="Private")
    restarted()
    assert nut.exists() and names(copy_of("Jobs/Rig.oswasm")) == ["Nut.oswprt"] and server.contents == {}


@pytest.mark.parametrize("act", ["rename", "move", "delete", "rename the folder it is in", "delete the folder it is in"])
def test_an_answer_stays_when_only_a_link_to_the_folder_goes(server, trash, docs, tmp_path, monkeypatch, act):
    monkeypatch.setenv(TEST_TRASH_ENV, str(tmp_path / "bin"))
    nut, pin = cube_file(docs / "Private" / "Nut.oswprt", NUT), cube_file(tmp_path / "mine" / "Pin.oswprt", 4.5)
    received(docs / "Private" / "Plate.oswprt", pin)
    ui("new_assembly", name="Rig")
    ui("insert_component", source=str(nut))
    ui("save_part", path=str(docs / "Jobs" / "Rig.oswasm"))
    plate = [shares.inserted_key(shares.of_file(docs / "Private" / "Plate.oswprt"), "f", str(pin))]
    shares.keep_inserted(plate)
    close_all()
    (docs / "Box").mkdir()
    (docs / "Deep").mkdir()
    inside = act.endswith("it is in")
    link_to(docs / "Box" / "L" if inside else docs / "L", nut.parent)
    key = "Box" if inside else "L"
    if act.startswith("rename"):
        ui("files_rename", root="local", key=key, name="New")
    elif act == "move":
        ui("files_move", root="local", key=key, to_root="local", to_key="Deep")
    else:
        ui("files_delete", root="local", key=key)
    assert nut.exists() and not os.path.lexists(docs / key)
    restarted()
    assert "needs" not in copy_of("Jobs/Rig.oswasm") and list(depths(server).values()) == [NUT] and shares.gave(plate)


def test_deleting_another_file_forgets_nothing(server, trash, docs, tmp_path, monkeypatch):
    monkeypatch.setenv(TEST_TRASH_ENV, str(tmp_path / "bin"))
    nut = cube_file(docs / "Private" / "Nut.oswprt", NUT)
    cube_file(docs / "Private" / "Pin.oswprt", 4.5)
    ui("new_assembly", name="Rig")
    ui("insert_component", source=str(nut))
    ui("save_part", path=str(docs / "Jobs" / "Rig.oswasm"))
    ui("files_delete", root="local", key="Private/Pin.oswprt")
    restarted()
    assert "needs" not in copy_of("Jobs/Rig.oswasm")


def test_an_assembly_without_records_asks_once(server, trash, docs):
    asm = rig(docs / "Jobs" / "Rig.oswasm", cube_file(docs / "Private" / "Nut.oswprt", NUT))
    q = copy_of("Jobs/Rig.oswasm")
    answer_it(q, "upload")
    assert "needs" not in copy_of("Jobs/Rig.oswasm")
    restarted()
    server.docs.clear()
    server.contents.clear()
    d = loaded(asm)
    d["components"][0]["x"][3] += 1.0
    asm.write_text(json.dumps(d), encoding="utf-8")
    assert "needs" not in copy_of("Jobs/Rig.oswasm") and list(depths(server).values()) == [NUT]


# ------------------------------------------------------------------------------------------- what the result says


@pytest.mark.parametrize("copy", [COPY, None])
@pytest.mark.parametrize("why", ["renamed", "damaged"])
@pytest.mark.parametrize("how", HOW)
def test_a_component_whose_file_cannot_be_used_is_named(server, trash, docs, how, why, copy):
    nut, pin = cube_file(docs / "Jobs" / "Nut.oswprt", NUT), cube_file(docs / "Jobs" / "Pin.oswprt", 4.5)
    asm = rig(docs / "Jobs" / "Rig.oswasm", nut, nut, pin, copy=copy)
    if why == "renamed":
        ui("files_rename", root="local", key="Jobs/Nut.oswprt", name="Bolt.oswprt")
    else:
        nut.write_text("not a part", encoding="utf-8")
    out = goes(how, asm, docs)()
    assert "needs" not in out and not out.get("failed") and "Pin-1" not in out["warning"]
    if copy:
        assert "Bolt-1 and Nut-1 in Rig were made from the copies in the assembly, not from their files." in out["warning"]
    else:
        assert all(f"{c} in Rig has no shape in the Cloud: Nut.oswprt " in out["warning"] for c in ("Bolt-1", "Nut-1"))
    assert str(nut.parent) not in out["warning"]


FILE_LACKS = "The assembly file on this computer, {}, does not have the shape that {} showed either."


@pytest.mark.parametrize("copy", ["older", "none", "same", "saved"])
def test_going_without_says_when_the_assembly_file_lacks_the_shape_too(server, trash, docs, copy):
    nut = cube_file(docs / "Private" / "Nut.oswprt", NUT)
    asm = rig(docs / "Jobs" / "Rig.oswasm", nut, copy={"older": COPY, "none": None, "same": NUT, "saved": COPY}[copy])
    go = goes("share", asm, docs)
    if copy == "saved":
        ui("save_part")  # (it writes what it shows)
    before = asm.read_bytes()
    answer_it(go())
    out = go()
    assert out["shared"] and asm.read_bytes() == before
    assert (FILE_LACKS.format("Rig.oswasm", "Bolt-1") in out["warning"]) == (copy in ("older", "none"))
    assert ("on this computer" in out["warning"]) == (copy in ("older", "none"))


def test_shapes_are_the_same_when_only_what_they_are_made_of_differs():
    from build123d import Box, Cylinder, Pos
    from openswx.files.asmmove import _same_shape

    def plate(x):
        return Box(10, 10, 2) - Pos(x, 0, 0) * Cylinder(1, 2)
    assert _same_shape(plate(2), plate(2)) and not _same_shape(plate(2), plate(-2))  # (same size, area and volume)
    assert not _same_shape(plate(2), plate(2.01)) and not _same_shape(plate(2), Box(10, 10, 2))


@pytest.mark.parametrize("same", [True, False])
@pytest.mark.parametrize("nested", [True, False])
def test_the_copies_of_one_file_are_compared_once(server, trash, docs, monkeypatch, nested, same):
    """However many components have it: the work is counted for one and for eight of them."""
    def lately(n: int) -> int:
        close_all()
        folder = docs / f"Jobs{n}"
        nut = cube_file(docs / "Private" / f"Nut{n}.oswprt", NUT)
        old = loaded(cube_file(docs / "Old" / f"Nut{n}.oswprt", NUT if same else COPY))
        comps = [part_of(f"Bolt-{i + 1}", nut, json.loads(json.dumps(old)), i + 1) for i in range(n)]
        asm = written(folder / ("Sub.oswasm" if nested else "Rig.oswasm"), comps)
        if nested:
            ui("open_part", path=str(asm))
            asm = written(folder / "Rig.oswasm", [part_of("Sub-1", asm, loaded(asm))])
        go = goes("share", asm, docs)
        answer_it(go())
        rebuilt = []
        with monkeypatch.context() as m:
            real, check = PartDocument.load_dict, asmmove.not_in_files

            def counted(*a):
                m.setattr(PartDocument, "load_dict", lambda *b: rebuilt.append(1) or real(*b))
                try:
                    return check(*a)
                finally:
                    m.setattr(PartDocument, "load_dict", real)
            m.setattr(asmmove, "not_in_files", counted)
            out = go()
        assert ("on this computer" in out["warning"]) is not same
        return len(rebuilt)
    assert lately(1) == lately(8) == 1


@pytest.mark.parametrize("copy", ["same shape", "another shape"])
@pytest.mark.parametrize("why", ["outside the workspace", "outside the workspace, and gone", "in a file of the workspace", "gone", "readable"])
def test_a_copy_that_cannot_be_built_here_is_not_called_different(server, trash, docs, why, copy, monkeypatch):
    """The copy in the assembly has a part inserted whose file cannot be read now: nothing can be said of its shape."""
    from openswx.core import advanced
    ws = docs / "Work"
    near, far = cube_file(ws / "Near.oswprt", 6.0), cube_file(docs / "Else" / "Far.oswprt", 6.0 if copy == "same shape" else 8.0)
    nut, user = received(ws / "Private" / "Nut.oswprt", near), why in ("gone", "readable")
    within = received(ws / "Mid.oswprt", near, far) if why == "in a file of the workspace" else far
    old = loaded(received(docs / "Old" / "Nut.oswprt", within))
    asm = written(ws / "Jobs" / "Rig.oswasm", [part_of("Bolt-1", nut, old)])
    shares._parts.clear()  # (as on a computer where nobody opened them)
    go = goes("share", asm, docs, ui if user else agent)
    if not user:
        monkeypatch.setenv("OPENSWX_WORKSPACE", str(ws))
    if "gone" in why:
        far.unlink()
        advanced._PART_CACHE.clear()
        advanced._LAST.clear()
    said = [go()]
    while "needs" in said[-1] and len(said) < 4:  # (the part, then what is inserted in its copy)
        answer_it(said[-1], "upload" if len(said) > 1 else "without")
        said.append(go())
    out = said[-1]
    assert out["shared"] and ("on this computer" in out["warning"]) == (why == "readable" and copy == "another shape")
    assert user or "not found" not in json.dumps(said)  # (nothing tells an agent whether there is such a file)


def test_uploading_says_nothing_of_the_assembly_file(server, trash, docs):
    go = goes("share", rig(docs / "Jobs" / "Rig.oswasm", cube_file(docs / "Private" / "Nut.oswprt", NUT)), docs)
    answer_it(go(), "upload")
    assert "on this computer" not in go().get("warning", "")


@pytest.mark.parametrize("copy", [COPY, NUT])
@pytest.mark.parametrize("beside", [True, False])
@pytest.mark.parametrize("opened", [True, False])
def test_going_without_a_file_of_a_subassembly(server, trash, docs, beside, copy, opened):
    """Sub beside the assembly: only its part is left out, and Sub.oswasm is the file that has the copy. Else Sub is left out.
    An assembly shows a subassembly that is not open as its file has it, so that lacks nothing then."""
    sub = rig(docs / ("Jobs" if beside else "Lib") / "Sub.oswasm", cube_file(docs / "Private" / "Nut.oswprt", NUT), copy=copy)
    top = written(docs / "Jobs" / "Rig.oswasm", [part_of("Sub-1", sub, loaded(sub))])
    if opened:
        ui("open_part", path=str(sub))
    go = goes("share", top, docs)
    answer_it(go())
    out = go()
    assert out["shared"]
    said = FILE_LACKS.format("Sub.oswasm", "Bolt-1") if beside else FILE_LACKS.format("Rig.oswasm", "Sub-1")
    assert (said in out["warning"]) == (copy == COPY and opened) == ("on this computer" in out["warning"])


def test_going_without_a_part_with_unsaved_changes(server, trash, docs):
    nut = cube_file(docs / "Private" / "Nut.oswprt", NUT)
    asm = rig(docs / "Jobs" / "Rig.oswasm", nut, copy=NUT)
    ui("open_part", path=str(nut))
    ui("edit_feature", name="Boss-Extrude1", params={"depth": 12})
    go = goes("share", asm, docs)
    answer_it(go())
    assert FILE_LACKS.format("Rig.oswasm", "Bolt-1") in go()["warning"]


# ------------------------------------------------------------------------------------------------------------- paths


@pytest.mark.parametrize("spelling", ["..", "relative", "link", "link out and back"])
def test_the_place_of_a_file_is_where_it_really_is(server, trash, docs, spelling):
    nut, jobs = cube_file(docs / "Private" / "Nut.oswprt", NUT), docs / "Jobs"
    jobs.mkdir()
    link_to(jobs / "Link", nut.parent)
    own = cube_file(jobs / "Own.oswprt", 4.5)
    link_to(nut.parent / "Back", jobs)
    file = {"..": f"{jobs}{os.sep}..{os.sep}Private{os.sep}Nut.oswprt", "relative": "../Private/Nut.oswprt",
            "link": str(jobs / "Link" / "Nut.oswprt"), "link out and back": str(nut.parent / "Back" / own.name)}[spelling]
    asm = rig(jobs / "Rig.oswasm", nut)
    d = loaded(asm)
    d["components"][0]["file"] = file
    asm.write_text(json.dumps(d), encoding="utf-8")
    out = copy_of("Jobs/Rig.oswasm")
    if spelling == "link out and back":
        assert "needs" not in out and list(depths(server).values()) == [4.5]
    else:
        assert names(out) == ["Nut.oswprt"] and out["files"][0]["path"] == str(nut)


def test_a_folder_whose_name_starts_the_same_is_another_one(server, trash, docs):
    rig(docs / "Jobs" / "Rig.oswasm", cube_file(docs / "Jobs2" / "Nut.oswprt", NUT))
    assert names(copy_of("Jobs/Rig.oswasm")) == ["Nut.oswprt"]


@pytest.mark.skipif(os.name != "nt", reason="names without case, and short names, are of Windows")
@pytest.mark.parametrize("spelling", ["case", "short"])
def test_other_spellings_of_the_own_folder(server, trash, docs, spelling):
    nut = cube_file(docs / "Jobs of this year" / "Nut.oswprt", NUT)
    file = str(nut).upper()
    if spelling == "short":
        import ctypes
        buf = ctypes.create_unicode_buffer(1024)
        assert ctypes.windll.kernel32.GetShortPathNameW(str(nut), buf, 1024)
        file = buf.value
        if "~" not in Path(file).parent.name:
            pytest.skip("this drive makes no short names")
    asm = rig(nut.parent / "Rig.oswasm", nut)
    d = loaded(asm)
    d["components"][0]["file"] = file
    asm.write_text(json.dumps(d), encoding="utf-8")
    assert "needs" not in copy_of("Jobs of this year/Rig.oswasm") and list(depths(server).values()) == [NUT]
