"""Starting other programs of this computer (the browser, the file manager) from openswx.

The packed Linux app runs with LD_LIBRARY_PATH set to its own folder (PyInstaller's loader does that), and a
program it starts inherits it: a browser that then loads openswx's copies of the system libraries can fail to
start. So those programs get the environment the user started openswx with.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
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


def open_url(url: str) -> bool:
    """Open `url` in the user's browser. False when no browser could be started."""
    env = child_env()
    if env is not None and shutil.which("xdg-open"):
        try:
            subprocess.Popen(["xdg-open", url], env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
            return True
        except OSError:
            pass
    return webbrowser.open(url)
