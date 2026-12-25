"""Commands that are not offered to agents (mcp=False) are not available to them inside batch or start_job either."""
import asyncio
import json
import time

import pytest

from openswx import session as S
from openswx.system import jobs


@pytest.fixture
def macro(tmp_path):
    """A macro that leaves a file behind when it is run: (its path, that file)."""
    ran = tmp_path / "ran.txt"
    path = tmp_path / "m.py"
    path.write_text(f"open({str(ran)!r}, 'w').close()\n", encoding="utf-8")
    return str(path), ran


def _finish(job):
    until = time.monotonic() + 30
    while jobs.get(job["id"])["state"] == "running" and time.monotonic() < until:
        time.sleep(0.02)
    return jobs.get(job["id"])


def _run(path):
    return {"name": "run_macro", "args": {"path": path}}


@pytest.mark.parametrize("origin", ["agent", None, "somewhere else"])
@pytest.mark.parametrize("limited", [False, True])
def test_batch_and_start_job_follow_the_same_permissions(macro, tmp_path, monkeypatch, origin, limited):
    path, ran = macro
    if limited:
        monkeypatch.setenv("OPENSWX_WORKSPACE", str(tmp_path))
    else:
        monkeypatch.delenv("OPENSWX_WORKSPACE", raising=False)
    S.new_part("Untouched")
    first = {"name": "new_part", "args": {"name": "Made"}}
    for name, args in (("batch", {"commands": [first, _run(path)]}),
                       ("batch", {"commands": [first, _run(path)], "atomic": False}),
                       ("batch", {"commands": [first, {"name": "start_job", "args": _run(path)}]}),
                       ("batch", {"commands": [{"name": "batch", "args": {"commands": [_run(path)]}}]}),
                       ("start_job", _run(path)),
                       ("start_job", {"name": "batch", "args": {"commands": [_run(path)]}}),
                       ("start_job", {"name": "start_job", "args": _run(path)})):
        with pytest.raises(S.CommandError):
            S.call(name, args, origin)
        assert "Made" not in S.APP.documents  # (refused before the first command ran)
    time.sleep(0.3)  # (a job would have started by now)
    assert not ran.exists()


def test_the_refusal_says_what_to_do_instead(macro):
    with pytest.raises(S.CommandError, match="ask the user to do this in the openswx window"):
        S.call("batch", {"commands": [_run(macro[0])]}, "agent")


@pytest.mark.parametrize("stop", ["export_script", "macro_stop"])
def test_an_agents_script_replaces_only_scripts_of_openswx(tmp_path, stop):
    theirs, ours = tmp_path / "bracket.py", tmp_path / "made.py"
    theirs.write_text("print('mine')\n", encoding="utf-8")
    S.new_part("P")
    if stop == "macro_stop":
        S.call("macro_start", {}, "ui")
    try:
        for name in ("bracket.py", "bracket"):
            with pytest.raises(S.CommandError, match="is there already"):
                S.call(stop, {"path": str(tmp_path / name)}, "agent")
        assert theirs.read_text(encoding="utf-8") == "print('mine')\n"
        S.call(stop, {"path": str(ours)}, "agent")  # (a recording goes on after the refusal)
    finally:
        S.APP.macro = None
    S.call("export_script", {"path": str(ours)}, "agent")
    S.call("export_script", {"path": str(theirs)}, "ui")  # (the user's own export asks nobody)
    assert "S.new_part('P')" in ours.read_text(encoding="utf-8") and "S.new_part('P')" in theirs.read_text(encoding="utf-8")


def test_the_refusal_says_which_command(macro):
    with pytest.raises(S.CommandError, match="command 2: run_macro is not available to agents"):
        S.call("batch", {"commands": [{"name": "get_model"}, _run(macro[0])]}, "agent")
    with pytest.raises(S.CommandError, match="set_settings is not available to agents"):
        S.call("start_job", {"name": "set_settings", "args": {}}, "agent")


def test_the_agents_tools_refuse_it_too(macro):
    pytest.importorskip("mcp")
    from openswx.server import mcp_server
    path, ran = macro
    server = mcp_server.build_mcp("all")

    async def ask(name, args):
        return await server.call_tool(name, args)
    for name, args in (("batch", {"commands": [_run(path)]}), ("start_job", _run(path)), ("run_macro", {"path": path})):
        try:
            result = asyncio.run(ask(name, args))
        except Exception as exc:  # noqa: BLE001 - the server's own error type, or an error result: refused either way
            assert "not available to agents" in str(exc) or "nknown tool" in str(exc)
        else:
            assert getattr(result, "is_error", getattr(result, "isError", False))
    time.sleep(0.3)
    assert not ran.exists()


def test_the_user_can_still_batch_and_start_them(macro):
    path, ran = macro
    assert S.call("batch", {"commands": [_run(path)]}, "ui")["count"] == 1
    assert ran.exists()
    ran.unlink()
    assert _finish(S.call("start_job", _run(path), "ui"))["state"] == "done"
    assert ran.exists()


def test_a_macro_run_by_the_user_can_batch_them(macro, tmp_path):
    path, ran = macro
    outer = tmp_path / "outer.py"
    outer.write_text(f"S.batch([{_run(path)!r}])\n", encoding="utf-8")
    S.call("run_macro", {"path": str(outer)}, "ui")
    assert ran.exists()


def test_a_script_of_the_users_own_can_batch_them(macro):
    from openswx.api import Part
    path, ran = macro
    assert Part("Scripted").run("batch", commands=[_run(path)])["count"] == 1
    assert ran.exists()


def test_an_agent_can_batch_what_it_is_offered():
    S.call("batch", {"commands": [{"name": "new_part", "args": {"name": "Offered"}},
                                  {"name": "create_sketch", "args": {"plane": "Top"}}]}, "agent")
    assert json.dumps(S.APP.active_doc.to_dict()).count('"Top"') >= 1
