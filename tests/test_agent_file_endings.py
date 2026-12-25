"""An agent's file has an ending of the format that is written, whatever name it asks for. Files are written to a
temporary folder only."""

import inspect
import os
import re
import time
from pathlib import Path

import pytest

from core_helpers import *  # noqa: F401,F403
from core_helpers import S

from openswx.system import agentfiles


def agent(name, /, **args):
    return S.call(name, args, "agent")


def ui(name, /, **args):
    return S.call(name, args, "ui")


def files(folder: Path) -> set:
    return {p.name for p in folder.rglob("*") if p.is_file()}


def block(name="Block") -> None:
    S.new_part(name)
    sk = S.create_sketch("Top")["sketch"]
    S.sketch_rectangle(sk, [0, 0], [10, 10])
    S.extrude(sk, 10)


# command -> (an ending of its format, other arguments)
ONE_FILE = {
    "save_part": (".oswprt", {}), "save_drawing_document": (".oswdrw", {}), "export_file": (".step", {"format": "step"}),
    "create_drawing": (".svg", {}), "export_drawing": (".pdf", {"format": "pdf"}), "export_bom": (".csv", {}),
    "motion_export": (".gif", {"mate": "Distance1", "start": 0, "end": 1}), "export_sketch_dxf": (".dxf", {"sketch": "Sketch1"}),
    "export_flat_pattern_dxf": (".dxf", {}), "export_edrawing": (".html", {}), "macro_stop": (".py", {}),
    "cam_gcode": (".nc", {}), "inspection_report": (".html", {}), "electrical_formboard": (".svg", {}),
    "composer_export": (".html", {}), "save_diagnostic_report": (".zip", {}), "export_script": (".py", {}),
    "simulation_report": (".html", {}), "add_part_to_design_library": (".oswprt", {}), "pdm_check_in": (".oswprt", {})}
WRONG = ["x.bat", "x.CMD", "x.lnk", "x{}.bat", "x{}.", "x{} ", "x{}:stream{}", "x.bat:stream{}", "x.bat::$DATA", "CON{}",
         "com1.a{}", "nul", "x\n{}", "x?{}", ".."]


@pytest.mark.parametrize("command", sorted(ONE_FILE))
def test_a_name_with_another_ending_is_refused(tmp_path, command):
    """Before the command itself looks at anything: the documents it needs are not there."""
    ending, more = ONE_FILE[command]
    block()
    for name in [w.format(ending, ending) if "{}" in w else w for w in WRONG]:
        for path in (f"{tmp_path}{os.sep}{name}", f"{tmp_path}{os.sep}sub{os.sep}..{os.sep}{name}"):
            if name == "nul" and command != "export_file":
                path += ending
            with pytest.raises(S.CommandError, match=re.escape(ending) + "|not a usable") as err:
                agent(command, path=path, **more)
            assert command in str(err.value)
            with pytest.raises(S.CommandError, match=re.escape(ending) + "|not a usable"):
                agent("batch", commands=[{"name": command, "args": {"path": path, **more}}])
    assert files(tmp_path) == set()


def test_every_command_that_names_a_file_says_what_it_does_with_it():
    """A new command with a file argument has to be listed as one that writes, or as one that only reads."""
    named = {n for n, m in S.COMMANDS.items() if m["mcp"] and not n.startswith("files_") and (n in S.FILE_ARGS or any(
        re.search(r"^path$|_path$|(^|_)file$|folder$|_dir$", p) for p in inspect.signature(m["fn"]).parameters))}
    listed = set(agentfiles.WRITES) | set(agentfiles.FOLDERS) | agentfiles.READS
    assert named - listed == set() and listed <= set(S.COMMANDS)
    assert set(ONE_FILE) == {n for n, w in agentfiles.WRITES.items() if w[0] == "path"}


def test_the_right_ending_is_written_and_added_where_it_was_before(tmp_path):
    block()
    agent("export_file", path=str(tmp_path / "a.STP"), format="step")
    agent("export_file", path=str(tmp_path / "b.stl"))
    agent("export_file", path=str(tmp_path / "b.brp"), format="brep")
    agent("export_drawing", path=str(tmp_path / "c"))
    agent("create_drawing", path=str(tmp_path / "d"))
    agent("export_script", path=str(tmp_path / "e"))
    agent("inspection_report", path=str(tmp_path / "f"), format="csv")
    agent("save_part", path=str(tmp_path / "Block v1.5"))
    assert files(tmp_path) == {"a.STP", "b.stl", "b.brp", "c.pdf", "d.svg", "e.py", "f.csv", "Block v1.5.oswprt"}


def test_the_ending_has_to_match_the_format(tmp_path):
    block()
    for path, fmt in (("m.stl", "step"), ("m", "step"), ("m.x_b", "x_t")):
        with pytest.raises(S.CommandError, match=r"\.step|\.x_t"):
            agent("export_file", path=str(tmp_path / path), format=fmt)
    with pytest.raises(S.CommandError, match=r"\.csv"):
        agent("inspection_report", path=str(tmp_path / "r.html"), format="csv")
    for who in (agent, ui):  # (it wrote an SVG under any ending)
        with pytest.raises(S.CommandError, match="pdf, dxf, dwg, svg"):
            who("export_drawing", path=str(tmp_path / "d.bat"), format="bat")
        with pytest.raises(S.CommandError, match="html, csv"):
            who("inspection_report", path=str(tmp_path / "d"), format="bat")
    assert files(tmp_path) == set()


@pytest.mark.parametrize("ending", [".nc", ".ngc", ".gcode", ".tap", ".cnc", ".txt", ".NC"])
def test_the_customary_endings_of_g_code(tmp_path, ending):
    block()
    with pytest.raises(S.CommandError, match="generate the toolpaths first"):  # (the name is let through)
        agent("cam_gcode", path=str(tmp_path / f"p{ending}"))


def test_the_user_is_not_limited(tmp_path):
    block()
    ui("export_file", path=str(tmp_path / "m.prt1"), format="step")
    ui("export_script", path=str(tmp_path / "conftest.py"))
    assert files(tmp_path) == {"m.prt1", "conftest.py"}


def test_a_job_and_a_workspace_do_not_change_it(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENSWX_WORKSPACE", str(tmp_path))
    block()
    for name in ("m.bat", "m.step.bat", "m.step.", "m.bat:x.step"):
        with pytest.raises(S.CommandError, match=r"\.step|not a usable"):
            agent("export_file", path=name, format="step")
        job = agent("start_job", name="export_file", args={"path": name, "format": "step"})["id"]
        for _ in range(200):
            st = agent("job_status", id=job)
            if st["state"] != "running":
                break
            time.sleep(0.02)
        assert st["state"] == "error"
    agent("export_file", path="m.step", format="step")
    assert files(tmp_path) == {"m.step"}


def test_a_link_does_not_lead_to_another_ending(tmp_path):
    block()
    target = tmp_path / "run.bat"
    target.write_text("rem", encoding="utf-8")
    try:
        (tmp_path / "m.step").symlink_to(target)
    except OSError:
        pytest.skip("links need a permission here")
    with pytest.raises(S.CommandError, match=r"\.step"):
        agent("export_file", path=str(tmp_path / "m.step"), format="step")
    assert target.read_text(encoding="utf-8") == "rem"


@pytest.mark.parametrize("name", ["sitecustomize.py", "usercustomize.py", "conftest.py", "json.py", "JSON.py", "openswx.py",
                                  "numpy.py", "__init__.py"])
def test_a_script_does_not_take_a_name_python_loads(tmp_path, name):
    block()
    with pytest.raises(S.CommandError, match="another name"):
        agent("export_script", path=str(tmp_path / name))
    assert files(tmp_path) == set()


def test_a_script_does_not_go_where_python_loads_files(tmp_path):
    import openswx
    block()
    for folder in (tmp_path / "Lib" / "site-packages", tmp_path / ".ipython" / "profile_default" / "startup",
                   Path(openswx.__file__).parent / "plugins"):
        with pytest.raises(S.CommandError, match="another folder"):
            agent("export_script", path=str(folder / "gear.py"))
        assert not folder.exists()
    assert agent("export_script", path=str(tmp_path / "scripts" / "gear.py"))["path"].endswith("gear.py")


def test_nothing_goes_into_the_startup_folder(tmp_path):
    startup = tmp_path / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
    block()
    for name, args in (("export_edrawing", {"path": str(startup / "m.html")}), ("export_file", {"path": str(startup / "m.step")}),
                       ("export_handoff_pack", {"folder": str(startup)}), ("pack_and_go", {"folder": str(startup)}),
                       ("build_files", {"folder": str(startup / "x")}), ("pdm_get_version", {"name": "a.step", "dest_dir": str(startup)})):
        with pytest.raises(S.CommandError, match="another folder"):
            agent(name, **args)
    assert files(tmp_path) == set()


def test_an_agent_does_not_change_the_ending_of_a_file_it_renames(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENSWX_DOCUMENTS", str(tmp_path))
    for f in ("a.oswprt", "b.txt", "bare"):
        (tmp_path / f).write_text("{}", encoding="utf-8")
    (tmp_path / "Folder").mkdir()
    for key, name in (("a.oswprt", "a.bat"), ("a.oswprt", "a"), ("a.oswprt", "a.oswprt.bat"), ("a.oswprt", "a.OSWPRT"),
                      ("a.oswprt", "a.bat "), ("b.txt", "b.py"), ("bare", "bare.bat"), ("a.oswprt", "a.oswprt.")):
        with pytest.raises(S.CommandError):
            agent("files_rename", root="local", key=key, name=name)
    assert files(tmp_path) == {"a.oswprt", "b.txt", "bare"}
    assert agent("files_rename", root="local", key="a.oswprt", name="c v1.5.oswprt")["name"] == "c v1.5.oswprt"
    assert agent("files_rename", root="local", key="Folder", name="Rev 1.2")["name"] == "Rev 1.2"
    assert ui("files_rename", root="local", key="b.txt", name="b.md")["name"] == "b.md"


def test_the_vault_takes_and_gives_documents_only(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENSWX_HOME", str(tmp_path / "home"))
    ui("pdm_set_vault", path=str(tmp_path / "vault"))
    for f in ("run.bat", "s.py", "part.step"):
        (tmp_path / f).write_text("x", encoding="utf-8")
        ui("pdm_check_in", path=str(tmp_path / f))
    out = tmp_path / "out"
    for name in ("run.bat", "s.py"):
        with pytest.raises(S.CommandError, match="ending"):
            agent("pdm_get_version", name=name, dest_dir=str(out))
        with pytest.raises(S.CommandError, match="ending"):
            agent("pdm_check_out", name=name, dest_dir=str(out), open=False)
    agent("pdm_get_version", name="part.step", dest_dir=str(out))
    assert files(out) == {"part.step"}


def test_pack_and_go_takes_no_other_kind_of_file_along(tmp_path):
    """The assembly came from elsewhere: a component names a file that is not a document."""
    import json
    block()
    agent("save_part", path=str(tmp_path / "Block.oswprt"))
    part = json.loads((tmp_path / "Block.oswprt").read_text(encoding="utf-8"))
    (tmp_path / "run.bat").write_text("rem", encoding="utf-8")
    asm = tmp_path / "kit.oswasm"
    asm.write_text(json.dumps({"format": "openswx-assembly", "version": 1, "name": "kit", "mates": [], "components": [
        {"name": "Block-1", "part": part, "x": [0.0] * 6, "fixed": True, "file": "run.bat"}]}), encoding="utf-8")
    S.APP.documents.clear()
    agent("open_part", path=str(asm))
    S.APP.asm.components[0].file = str(tmp_path / "run.bat")
    agent("pack_and_go", folder=str(tmp_path / "packed"), zip_file=str(tmp_path / "all"))
    assert files(tmp_path / "packed") == {"kit.oswasm"} and (tmp_path / "all.zip").is_file()
    with pytest.raises(S.CommandError, match=r"\.zip"):
        agent("pack_and_go", folder=str(tmp_path / "packed"), zip_file=str(tmp_path / "all.bat"))


def test_a_name_from_the_document_makes_an_ordinary_file(tmp_path):
    """Files named after the document or a sheet: a device's name or a stream is not used as it is."""
    block("CON")
    agent("export_handoff_pack", folder=str(tmp_path / "pack"), zip_file=False)
    assert "_CON.step" in files(tmp_path / "pack")
    agent("drawing_new")
    agent("drawing_add_sheet", name="x.bat:y")
    agent("export_drawing", path=str(tmp_path / "d.svg"))
    assert {f for f in files(tmp_path) if f.startswith("d")} == {"d.svg", "d-x.bat_y.svg"}
    for name in ("a:b", "CON", "x."):
        with pytest.raises(S.CommandError, match="not a usable"):
            agent("save_library_feature", name=name, features=["Sketch1"])
