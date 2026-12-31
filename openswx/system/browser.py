"""Starting other programs of this computer (the browser, the file manager) from openswx.

The packed Linux app runs with LD_LIBRARY_PATH set to its own folder (PyInstaller's loader does that), and a
program it starts inherits it: a browser that then loads openswx's copies of the system libraries can fail to
start. So those programs get the environment the user started openswx with.

Windows' own programs are started by their full path (`windows_program`).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import urllib.parse
import webbrowser


def child_env() -> dict[str, str] | None:
    """The environment for a program that is not part of openswx, or None to inherit this one's as it is."""
    if not (getattr(sys, "frozen", False) and sys.platform.startswith("linux")):
        return None
    env = dict(os.environ)
    before = env.pop("LD_LIBRARY_PATH_ORIG", None)  # (kept there by PyInstaller's loader when the user had one)
    env.pop("LD_LIBRARY_PATH", None)
    if before:
        env["LD_LIBRARY_PATH"] = before
    return env


def _windows_folder(system: bool) -> str:
    """The folder of Windows, or its system folder, from Windows itself."""
    import ctypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    ask = kernel.GetSystemDirectoryW if system else kernel.GetSystemWindowsDirectoryW
    ask.argtypes, ask.restype = [ctypes.c_wchar_p, ctypes.c_uint], ctypes.c_uint
    text = ctypes.create_unicode_buffer(32768)  # (no path is longer)
    if not 0 < ask(text, len(text)) < len(text):
        raise OSError(ctypes.get_last_error(), "Windows does not say where its folder is")
    return text.value


def windows_program(name: str) -> str:
    """The full path of a program that is part of Windows: explorer.exe, or one of the system folder. OSError when it is not
    there."""
    path = os.path.join(_windows_folder(system=name != "explorer.exe"), name)
    if not os.path.isabs(path) or not os.path.isfile(path):
        raise FileNotFoundError(f"{name} is not in the folder of Windows")
    return path


def full_paths_only() -> None:
    """On Windows, packages that openswx uses look for programs in the folders of PATH only."""
    if sys.platform == "win32":
        os.environ["NoDefaultCurrentDirectoryInExePath"] = "1"


def plain(text: str) -> bool:
    """Whether `text` has only characters that an address can have: no backslash, quote, space, line break or control character."""
    return all(c.isprintable() and c not in ' \\"' for c in text)


def web_address(url) -> bool:
    """Whether `url` is the address of something on the web: text with http or https and a host."""
    if not isinstance(url, str) or not plain(url):
        return False
    try:
        p = urllib.parse.urlsplit(url)
        p.port  # noqa: B018 - (ValueError when it is not a number)
    except ValueError:
        return False
    return p.scheme in ("http", "https") and bool(p.hostname)


def open_url(url: str) -> bool:
    """Open `url` in the user's browser. False when no browser could be started; ValueError when it is not a web address."""
    if not web_address(url):
        raise ValueError("only web addresses (http:// or https://) are opened in the browser")
    if sys.platform == "win32":  # (Windows opens it in the default browser)
        try:
            os.startfile(url)
            return True
        except OSError:
            return False
    env = child_env()
    if env is not None and shutil.which("xdg-open"):
        try:
            subprocess.Popen(["xdg-open", url], env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
            return True
        except OSError:
            pass
    return webbrowser.open(url)
