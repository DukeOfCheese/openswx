"""Which names an agent may give the files it writes.

What a system does with a file goes by its ending and its folder, so an agent chooses neither freely: the ending is
one of the format that is written, and folders whose files start by themselves are left alone. The commands and their
endings are listed here; the session looks at an agent's arguments before the command runs (`check`). The user's own
requests are not limited.
"""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Callable
from pathlib import Path

DEVICE = re.compile(r"(con|prn|aux|nul|conin\$|conout\$|com[0-9¹²³]|lpt[0-9¹²³])", re.IGNORECASE)
_BAD = re.compile(r'[\x00-\x1f<>:"|?*]')
GCODE = (".nc", ".ngc", ".gcode", ".gco", ".tap", ".cnc", ".txt", ".mpf", ".eia", ".ncc", ".fnc")
HTML = (".html", ".htm")
DRAWINGS = (".pdf", ".dxf", ".dwg", ".svg")
LIBRARY_PARTS = (".oswprt", ".step", ".stp", ".x_t", ".x_b", ".sldprt")

NEVER, BARE, ALWAYS = 0, 1, 2  # the command adds its ending: not at all; to a name with none; to any other name


def _native(args) -> tuple:
    from openswx.session import APP
    return (".oswasm",) if getattr(APP.documents.get(APP.active), "kind", "part") == "assembly" else (".oswprt",)


def _export(args) -> tuple:
    from openswx.exchange import formats
    key = str(args.get("format") or Path(str(args.get("path"))).suffix).lower().lstrip(".")
    spec = formats.by_id("x_t" if key == "xt" else key) if key else None
    if spec is not None and spec.export:
        return (*spec.extensions, ".brp") if ".brep" in spec.extensions else spec.extensions  # (.brp: FreeCAD's name for it)
    return () if args.get("format") else tuple(formats.extensions(export=True))  # (): the command says what is wrong


def _drawing(args) -> tuple:
    fmt = args.get("format")
    return DRAWINGS if not fmt else (f".{fmt}".lower(),) if f".{fmt}".lower() in DRAWINGS else ()


def _inspection(args) -> tuple:
    fmt = args.get("format") or "html"
    return (f".{fmt}",) if fmt in ("html", "csv") else ()


def documents(args=None) -> tuple:
    """Endings of the files a vault holds: models, drawings, and the papers that go with them."""
    from openswx.exchange import formats
    return (*formats.extensions(), *DRAWINGS, ".oswlib", ".csv", ".txt", ".md", ".html", ".htm", ".png", ".jpg", ".jpeg",
            ".gif", ".zip", *GCODE)


# Commands that write a file under a name they are given: {command: (argument, its endings, when the command adds one)}.
WRITES: dict[str, tuple[str, tuple | Callable, int]] = {
    "save_part": ("path", _native, ALWAYS), "save_drawing_document": ("path", (".oswdrw",), NEVER),
    "export_file": ("path", _export, NEVER), "create_drawing": ("path", (".svg",), ALWAYS),
    "export_drawing": ("path", _drawing, BARE), "export_bom": ("path", (".csv",), NEVER),
    "motion_export": ("path", (".gif", ".avi"), ALWAYS), "export_sketch_dxf": ("path", (".dxf", ".dwg"), ALWAYS),
    "export_flat_pattern_dxf": ("path", (".dxf",), ALWAYS), "export_edrawing": ("path", HTML, ALWAYS),
    "composer_export": ("path", HTML, ALWAYS), "simulation_report": ("path", HTML, ALWAYS),
    "inspection_report": ("path", _inspection, ALWAYS), "electrical_formboard": ("path", (".svg",), ALWAYS),
    "cam_gcode": ("path", GCODE, BARE), "save_diagnostic_report": ("path", (".zip",), ALWAYS),
    "export_script": ("path", (".py",), ALWAYS), "macro_stop": ("path", (".py",), ALWAYS),
    "pack_and_go": ("zip_file", (".zip",), ALWAYS),
    # (these copy a file under the name it has)
    "add_part_to_design_library": ("path", LIBRARY_PARTS, NEVER), "pdm_check_in": ("path", documents, NEVER),
    "pdm_check_out": ("name", documents, NEVER), "pdm_get_version": ("name", documents, NEVER),
}
# Commands that write files of fixed kinds into a folder they are given.
FOLDERS = {"pack_and_go": "folder", "build_files": "folder", "export_handoff_pack": "folder", "pdm_check_out": "dest_dir",
           "pdm_get_version": "dest_dir", "pdm_set_vault": "path"}
# Commands that save under a plain name, with their own ending, in a folder of openswx.
NAMES = {"save_library_feature": "name", "drawing_save_sheet_format": "name"}
# Commands whose file or path argument is only read, or names a sketch, a curve or a cloud folder.
READS = frozenset({"add_decal", "add_reference_photo", "compare_documents", "electrical_import_wires", "import_dxf", "import_file",
                   "import_sw_configurations", "insert_component", "insert_part", "mirror_part", "open_part", "replace_component",
                   "sketch_from_image", "update_inserted_part", "delete_library_item", "curve_pattern", "cut_sweep", "sweep", "swept_surface",
                   "collab_new_assembly"})

# Commands that store what is in a file in the open document, and the argument that names it (Insert Part: core/inserted.py).
INTO = {"import_file": "path", "import_dxf": "path", "import_sw_configurations": "path", "sketch_from_image": "path",
        "add_reference_photo": "path", "add_decal": "image", "electrical_import_wires": "path", "insert_library_feature": "name"}

_COPIED = ("add_part_to_design_library", "pdm_check_in", "pdm_check_out", "pdm_get_version")  # (their file is read)


def writes(command: str, args) -> bool:
    """Whether `command` with the arguments `args` writes a file. (Make Drawing without a path only gives the picture.)"""
    if command == "create_drawing" and not args.get("path"):
        return False
    return command in WRITES or command in FOLDERS or command in NAMES


def access(command: str, arg: str | None) -> str:
    """What `command` does with the file or folder in its argument `arg`: "read", "write", or both when not known."""
    from openswx.session import COMMANDS
    if command == "pdm_set_vault":  # (the vault is used both ways from then on)
        return "read and write"
    if FOLDERS.get(command) == arg or (command in WRITES and WRITES[command][0] == arg and command not in _COPIED):
        return "write"
    return "read and write" if COMMANDS.get(command, {}).get("plugin") else "read"


_SCRIPT_NAMES = {"sitecustomize", "usercustomize", "conftest", "setup", "noxfile", "tasks", "fabfile", "openswx", "__init__",
                 "__main__"}


def usable(name: str) -> bool:
    """Whether a file's name means the same to every system: no stream (a:b), no dot or space at its end that Windows
    leaves out, no name of a device (CON, also as CON.txt)."""
    return bool(name) and not _BAD.search(name) and name == name.rstrip(". ") and \
        not DEVICE.fullmatch(name.split(".")[0].rstrip(" "))


def _parts(path: str) -> list[str]:
    """The names in a path, either slash, without the drive and the long-path prefix."""
    from openswx.system import shares
    s = shares.ordinary(path).replace("\\", "/")
    s = s[2:] if re.match(r"[A-Za-z]:", s) else s
    return [p for p in s.split("/") if p]


def _ending(name: str) -> str:
    return Path(name).suffix


def _refuse(command: str, text: str) -> None:
    from openswx.session import CommandError
    raise CommandError(f"{command}: {text}")


def _check_name(command: str, name: str, endings: tuple, adds: int) -> None:
    allowed = ", ".join(dict.fromkeys(endings))
    if not usable(name):
        _refuse(command, f"{name!r} is not a usable file name; the file's ending is one of: {allowed}")
    ending = _ending(name)
    if ending.lower() in endings:
        return
    if not ending and adds != NEVER:
        return
    if adds == ALWAYS and not re.fullmatch(r"\.[A-Za-z_][\w-]+", ending):  # ("Plate v1.5", "Rev.B": a part of the name)
        return
    _refuse(command, f"{name!r} does not have the ending of the file that is written: use {allowed}")


def _check_folders(command: str, folders: list[str]) -> None:
    if os.name != "nt":  # (elsewhere these are ordinary names)
        return
    for part in folders:
        if part not in (".", "..") and not usable(part):
            _refuse(command, f"{part!r} is not a usable folder name")


def _real(path) -> Path:
    try:
        return Path(os.path.realpath(path))
    except (OSError, ValueError):
        return Path(os.path.abspath(path))


def _starts_by_itself(folder: Path) -> bool:
    return "/start menu/programs/startup/" in f"{folder.as_posix().lower()}/"


def _loaded_by_python(folder: Path) -> bool:
    parts = {p.lower() for p in folder.parts}
    if parts & {"site-packages", "dist-packages", "startup", "autostart"}:
        return True
    own = {_real(p) for p in (sys.prefix, sys.base_prefix, Path(__file__).parents[1])}
    return any(folder == p or p in folder.parents for p in own)


def _taken_by_python(stem: str) -> bool:
    """Whether `import` finds a file of this name before the module that is meant, or a tool runs it by its name."""
    from importlib.metadata import packages_distributions
    low = stem.lower()  # (Windows and macOS do not tell the cases apart)
    return low in _SCRIPT_NAMES or low in {n.lower() for n in (*sys.stdlib_module_names, *packages_distributions())}


def check_names(command: str, args) -> None:
    """Refuse (CommandError) a name an agent may not give to what `command` writes. Only the text is looked at."""
    from openswx.system import shares
    if command in WRITES:
        arg, endings, adds = WRITES[command]
        value = args.get(arg)
        if isinstance(value, str) and value:
            if arg != "name" and shares.share_of(value) == shares.DEVICE:
                _refuse(command, f"{value!r} is a device path, which is not a usable file name")
            endings = tuple(endings(args) if callable(endings) else endings)
            parts = _parts(value) or [value]
            if endings:
                _check_name(command, parts[-1], endings, adds)
            _check_folders(command, parts[:-1])
    if command in NAMES and isinstance(args.get(NAMES[command]), str) and not usable(args[NAMES[command]]):
        _refuse(command, f"{args[NAMES[command]]!r} is not a usable name")
    if command in FOLDERS and isinstance(args.get(FOLDERS[command]), str):
        value = args[FOLDERS[command]]
        if shares.share_of(value) == shares.DEVICE:
            _refuse(command, f"{value!r} is a device path, which is not a usable folder")
        _check_folders(command, _parts(value))


def check_places(command: str, args) -> None:
    """Refuse (CommandError) a place where what `command` writes would run later without being asked for, and a link
    to a file of another kind. This looks at the disk."""
    if command in WRITES and WRITES[command][0] != "name" and command not in ("pdm_check_in", "add_part_to_design_library"):
        arg, endings, adds = WRITES[command]
        value = args.get(arg)
        if isinstance(value, str) and value:
            real = _real(value)
            if os.path.islink(value):
                _check_name(command, real.name, tuple(endings(args) if callable(endings) else endings), NEVER)
            if _starts_by_itself(real.parent):
                _refuse(command, f"files in {str(real.parent)!r} are opened when the computer starts: choose another folder")
            if endings == (".py",):
                if _loaded_by_python(real.parent):
                    _refuse(command, f"Python loads the files in {str(real.parent)!r} by itself: choose another folder")
                stem = real.stem if real.suffix.lower() == ".py" else real.name
                if _taken_by_python(stem):
                    _refuse(command, f"Python loads a file named {stem}.py by itself: choose another name")
    if command in FOLDERS and isinstance(args.get(FOLDERS[command]), str) and args[FOLDERS[command]]:
        real = _real(args[FOLDERS[command]])
        if _starts_by_itself(real):
            _refuse(command, f"files in {str(real)!r} are opened when the computer starts: choose another folder")


def also_written(command: str, args) -> list[Path]:
    """The files that `command` may write besides the one its argument names (its paths are whole by now): that name with the
    ending the command adds, a file that goes with it, and the .zip of a folder. (A command that writes into a folder looks at each
    name itself, `session.confine`.)"""
    from openswx.system import safefile
    out: list[Path] = []
    if command in WRITES and WRITES[command][0] != "name" and command not in ("pdm_check_in", "add_part_to_design_library"):
        arg, endings, _ = WRITES[command]
        value = args.get(arg)
        if isinstance(value, str) and Path(value).name:
            for ending in (*(endings(args) if callable(endings) else endings), *((".bin",) if command == "export_file" else ())):
                p = safefile.with_ext(value, ending)
                out += [p] if ending != ".bin" else [Path(value).with_suffix(ending)]
    folder = args.get(FOLDERS.get(command, ""))
    if isinstance(folder, str) and folder:
        if command == "export_handoff_pack" and args.get("zip_file", True):
            out.append(Path(folder).parent / f"{Path(folder).name}.zip")
    return out


def renamed(old: str, new: str) -> None:
    """Refuse (DocumentError) an agent's new name `new` for the file `old` when its ending is not the same."""
    from openswx.core.document import DocumentError
    new = str(new or "").strip()
    if _ending(old) != _ending(new):
        raise DocumentError(f"{new!r}: an agent may not change a file's ending; keep {_ending(old)!r} at the end of the name"
                            if _ending(old) else f"{new!r}: an agent may not give an ending to a file that has none")
