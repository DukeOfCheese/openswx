"""The programs of the system that openswx starts: Windows' own are started by their full path (openswx/system/browser.py)."""
import ast
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import openswx
from openswx import session  # noqa: F401 (before the commands)
from openswx.collab import auth
from openswx.commands import files
from openswx.system import browser

WINDOWS = sys.platform == "win32"
PROGRAMS = {"icacls.exe": "System32", "explorer.exe": "."}  # -> the folder of Windows that each is in


@pytest.fixture
def windows(monkeypatch, tmp_path):
    """The folder of Windows (elsewhere a stand-in). The current folder has text files with the names of the programs."""
    here = tmp_path / "here"
    here.mkdir()
    for name in PROGRAMS:
        for n in (name, name.removesuffix(".exe"), name.replace(".exe", ".bat")):
            (here / n).write_text("not a program", encoding="utf-8")
    monkeypatch.chdir(here)
    if WINDOWS:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows NT\CurrentVersion") as k:
            return Path(winreg.QueryValueEx(k, "SystemRoot")[0])
    root = tmp_path / "Windows"
    for name, folder in PROGRAMS.items():
        (root / folder).mkdir(parents=True, exist_ok=True)
        (root / folder / name).write_text("", encoding="utf-8")
    monkeypatch.setattr(browser, "_windows_folder", lambda system: str(root / "System32" if system else root))
    return root


def reveal(monkeypatch, path):
    with monkeypatch.context() as m:
        m.setattr(sys, "platform", "win32")
        return files._reveal_command(path)


@pytest.mark.parametrize("name", PROGRAMS)
def test_a_program_of_windows_has_its_full_path(windows, monkeypatch, name):
    for var in ("SystemRoot", "windir", "PATH"):  # (not used)
        monkeypatch.setenv(var, os.getcwd())
    got = Path(browser.windows_program(name))
    assert got.is_absolute() and got.is_file() and os.path.samefile(got, windows / PROGRAMS[name] / name)


def test_the_access_list_is_set_with_the_program_of_windows(windows, monkeypatch, tmp_path):
    started = []
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: started.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", ""))
    monkeypatch.setenv("USERNAME", "ada")
    auth._owner_only(tmp_path / "token")
    assert len(started) == 2
    for cmd in started:
        assert Path(cmd[0]).is_absolute() and os.path.samefile(cmd[0], windows / "System32" / "icacls.exe") and cmd[1] == str(tmp_path / "token")


@pytest.mark.parametrize("name", ["Gear.oswprt", "Gear, 2 x.oswprt", "a b, c/Gear,1.oswprt"])
def test_explorer_is_started_with_its_full_path_and_the_quoted_file(windows, monkeypatch, tmp_path, name):
    started = []
    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kw: started.append(cmd))
    path = tmp_path / "My parts, old" / name
    files._launch(reveal(monkeypatch, path))
    [cmd] = started
    assert cmd == f'"{browser.windows_program("explorer.exe")}" /select,"{path}"'
    first = cmd[1:cmd.index('"', 1)]
    assert Path(first).is_absolute() and os.path.samefile(first, windows / "explorer.exe")


def test_a_program_that_is_not_there_is_not_started(windows, monkeypatch, tmp_path, caplog):
    started = []
    monkeypatch.setattr(browser, "_windows_folder", lambda system: str(tmp_path / "gone"))
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: started.append(a))
    for name in PROGRAMS:
        with pytest.raises(OSError):
            browser.windows_program(name)
    with pytest.raises(OSError):
        reveal(monkeypatch, tmp_path / "Gear.oswprt")
    auth._owner_only(tmp_path / "token")
    assert started == [] and "could not restrict access" in caplog.text


@pytest.mark.parametrize("fails", [False, True])
def test_windows_opens_a_web_address_itself(monkeypatch, fails):
    started = []

    def startfile(url):
        started.append(url)
        if fails:
            raise OSError("no browser")
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(os, "startfile", startfile, raising=False)
    monkeypatch.setattr(browser.webbrowser, "open", lambda *a: pytest.fail("webbrowser was used"))
    assert browser.open_url("https://github.com/") is not fails and started == ["https://github.com/"]


@pytest.mark.skipif(not WINDOWS, reason="only on Windows")
def test_packages_look_for_programs_in_the_folders_of_path_only(monkeypatch, tmp_path):
    (tmp_path / "abrowser.exe").write_text("not a program", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("NoDefaultCurrentDirectoryInExePath", raising=False)
    assert shutil.which("abrowser")
    monkeypatch.setenv("NoDefaultCurrentDirectoryInExePath", "")  # (put back afterwards)
    browser.full_paths_only()
    assert shutil.which("abrowser") is None


STARTS = {"run", "Popen", "call", "check_call", "check_output", "getoutput", "getstatusoutput", "system", "popen", "startfile", "which",
          "create_subprocess_exec", "create_subprocess_shell", "ShellExecuteW", "CreateProcess", "WinExec"}
MODULES = {"subprocess", "os", "shutil", "asyncio", "shell32", "kernel32"}


def starts(tree):
    """(what is called, its first argument as it is written) of every call that starts a program or looks for one."""
    named = {a.asname or a.name for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module in MODULES for a in n.names if a.name in STARTS}
    for n in ast.walk(tree):
        if isinstance(n, ast.Call):
            f = n.func
            if ast.unparse(f) == "asyncio.run":
                continue
            if (isinstance(f, ast.Attribute) and (f.attr in STARTS and ast.unparse(f.value).split(".")[-1] in MODULES or
                                                  ast.unparse(f.value) == "os" and f.attr.startswith(("exec", "spawn", "posix_spawn")))) \
                    or (isinstance(f, ast.Name) and f.id in named):
                yield ast.unparse(f), ast.unparse(n.args[0]) if n.args else ""


def test_every_place_that_starts_a_program_is_known():
    """A new place belongs in this list once it starts Windows' own programs with `windows_program`, and any other by its full path."""
    root = Path(openswx.__file__).parent
    got = {(p.relative_to(root).as_posix(), *s) for p in root.rglob("*.py") for s in starts(ast.parse(p.read_text(encoding="utf-8")))}
    assert got == {
        ("collab/auth.py", "subprocess.run", "[icacls, str(p), *args]"),
        ("commands/files.py", "subprocess.Popen", "cmd"),  # (_reveal_command)
        ("system/browser.py", "os.startfile", "url"),  # (a web address: `web_address`)
        ("system/browser.py", "shutil.which", "'xdg-open'"),  # (Linux only)
        ("system/browser.py", "subprocess.Popen", "['xdg-open', url]")}
