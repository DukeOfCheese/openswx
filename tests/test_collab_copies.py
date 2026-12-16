"""File names made from names a server sent: never a Windows device name, never empty, never too long."""
from __future__ import annotations

import re

import pytest

from openswx.collab import copies
from openswx.files import asmcopy
from openswx.files import transfer

_DEVICE = re.compile(r"(con|prn|aux|nul|com[0-9¹²³]|lpt[0-9¹²³])", re.IGNORECASE)


@pytest.mark.parametrize("name", ["con", "CON", "nul.txt", "com1", "COM¹", "lpt9.oswprt", "Aux .x", "prn", "com0"])
def test_device_names_get_an_underscore(name):
    out = copies._safe(name)
    assert out.startswith("_")
    assert out.split(".")[0].rstrip(" ")[1:].upper() == name.split(".")[0].rstrip(" ").upper()


@pytest.mark.parametrize("name", ["Console", "com10", "contact", "LPT", "Bracket"])
def test_ordinary_names_are_kept(name):
    assert copies._safe(name) == name


@pytest.mark.parametrize("name", [None, "", "...", "a/b", "C:", "\x00x", "x" * 10_000, "con" + " " * 200])
def test_hostile_names(name):
    out = copies._safe(name)
    assert out and len(out) <= 120
    assert not re.search(r'[<>:"/\\|?*\x00-\x1f]', out)
    assert not out.endswith((".", " "))
    assert not _DEVICE.fullmatch(out.split(".")[0].rstrip(" "))


def test_written_files_and_folders_are_safe(tmp_path):
    assert transfer._write_part(tmp_path, "con", {"features": []}).name == "_con.oswprt"
    assert transfer._new_folder(tmp_path, "NUL").name == "_NUL"


def test_asmcopy_stem_agrees():
    assert asmcopy._stem("con") == "_con"
    assert asmcopy._stem(5) == "Part"
    assert len(asmcopy._stem("y" * 500)) <= asmcopy.MAX_STEM
