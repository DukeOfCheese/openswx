"""Writing the user's files so that a failure never costs them the file that was there, and saying why it failed.

`write_text` / `write_bytes` write beside the file and then put the new one in its place, so a full disk or a crash
halfway leaves the old file whole. `with_ext` adds an extension without eating a name like "Bracket v1.5"."""

from __future__ import annotations

import contextlib
import errno
import os
import shutil
import time
from pathlib import Path

TRIES = 5  # (replacing a file an antivirus or indexer has open fails for a moment on Windows)
WAIT = 0.05  # seconds before the first retry; doubled each time

# Endings that say what kind of file it is, so asking for another kind replaces them. Any other "ending" ("v1.5",
# "M3x0.5 bolt") is part of the name.
_KINDS = frozenset("""oswprt oswasm oswdrw sldprt sldasm slddrw prtdot asmdot drwdot step stp iges igs stl 3mf gltf glb
brep brp x_t x_b xt obj ply off wrl fcstd dxf dwg svg pdf png jpg jpeg gif csv html htm json txt py nc gcode zip md
ipt iam prt asm catpart catproduct 3dm sat""".split())


def with_ext(path, ext: str) -> Path:
    """`path` ending in `ext` (".oswprt"): kept as it is when it does already, a known file ending replaced,
    otherwise added."""
    p = Path(path)
    if p.suffix.lower() == ext.lower():
        return p
    if p.suffix[1:].lower() in _KINDS:
        return p.with_suffix(ext)
    return p.with_name(p.name + ext)


def check_writable(path) -> None:
    """Raise OSError, before anything is written, when the folder is missing or the file there cannot be replaced."""
    p = Path(path)
    if not p.parent.is_dir():
        raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), str(p))
    if p.is_dir():
        raise IsADirectoryError(errno.EISDIR, os.strerror(errno.EISDIR), str(p))
    if p.exists():
        with open(p, "r+b"):  # (read-only, or open in a program that does not share it: PermissionError here)
            pass


def _replace(tmp: Path, p: Path) -> None:
    wait = WAIT
    for i in range(TRIES):
        try:
            os.replace(tmp, p)
            return
        except PermissionError:
            if i == TRIES - 1:
                raise
            time.sleep(wait)
            wait *= 2


def write_bytes(path, data: bytes) -> None:
    check_writable(path)
    p = Path(os.path.realpath(path))  # (through a link: the file it points to is written, the link stays)
    tmp = p.with_name(f".{p.name}.{os.getpid()}.tmp")
    try:
        fh = open(tmp, "wb")
    except PermissionError:
        if not p.exists():
            raise
        p.write_bytes(data)  # (a folder that takes no new files, though this one may be changed)
        return
    try:
        with fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        if p.exists():
            shutil.copymode(p, tmp)
        _replace(tmp, p)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


def write_text(path, text: str, encoding: str = "utf-8") -> None:
    write_bytes(path, text.replace("\n", os.linesep).encode(encoding))


def why(exc: OSError) -> str:
    """An OSError in words a person can act on."""
    path = exc.filename if isinstance(exc.filename, (str, os.PathLike)) else None
    if path is None:
        return exc.strerror or str(exc) or type(exc).__name__
    p = Path(path)
    if isinstance(exc, FileNotFoundError):
        if not p.parent.is_dir():
            return f"the folder '{p.parent}' does not exist"
        return f"no such file: '{p}'"
    if isinstance(exc, IsADirectoryError) or (isinstance(exc, PermissionError) and p.is_dir()):
        return f"'{p}' is a folder, not a file"
    if isinstance(exc, PermissionError):
        if p.exists():
            return f"cannot use '{p}': it is read-only, or open in another program"
        return f"no permission to write in '{p.parent}': choose another folder"
    return f"{exc.strerror or type(exc).__name__}: '{p}'"
