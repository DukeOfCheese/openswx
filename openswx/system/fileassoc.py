"""Windows file associations for openswx, per user (HKCU\\Software\\Classes - no administrator rights).

`openswx register-file-types` makes .oswprt / .oswasm / .oswdrw open in openswx (double-click) with its icon,
and adds openswx to "Open with" for neutral CAD files (STEP, IGES, Parasolid) through its own
Applications\\openswx.exe\\SupportedTypes, without writing under those types' keys. SOLIDWORKS files (.sldprt /
.sldasm / .slddrw) are added to "Open with" only when asked for (`--solidworks`): openswx never takes over a
type another program owns, and never touches SOLIDWORKS files unless the user opts in.
`openswx unregister-file-types` removes everything openswx added, for every type, and drops a "default
program" choice the user made for openswx in Windows' own "How do you want to open this file?" dialog, so
the type goes back to the program that owned it before. The installer (packaging/openswx.iss) does the same,
with SOLIDWORKS files behind an unticked checkbox.
"""

from __future__ import annotations

import sys

PROGIDS = {  # extension -> (ProgID, description); openswx's own formats open in it by default
    ".oswprt": ("openswx.Part", "openswx Part"),
    ".oswasm": ("openswx.Assembly", "openswx Assembly"),
    ".oswdrw": ("openswx.Drawing", "openswx Drawing"),
}
NEUTRAL = (".step", ".stp", ".igs", ".iges", ".x_t", ".x_b")  # offered in "Open with", not taken over
SOLIDWORKS = (".sldprt", ".sldasm", ".slddrw")  # offered in "Open with" only on request (opt-in)
OPEN_WITH = (*NEUTRAL, *SOLIDWORKS)  # every type openswx may be offered for (the macOS Info.plist uses this)
APP_KEY = r"Software\Classes\Applications\openswx.exe"
FILE_EXTS = r"Software\Microsoft\Windows\CurrentVersion\Explorer\FileExts"  # Explorer's per-user choices
OUR_PROGIDS = ("openswx.File", "Applications\\openswx.exe", *(p for p, _ in PROGIDS.values()))


def open_with(solidworks: bool = False) -> tuple[str, ...]:
    """The extensions offered in "Open with": the neutral CAD ones, any a plugin can open, and the SOLIDWORKS
    ones only when `solidworks` is true."""
    from openswx.exchange import formats
    base = (*NEUTRAL, *(SOLIDWORKS if solidworks else ()))
    extra = [e for f in formats.all_formats() if f.plugin and f.open for e in f.extensions]
    return (*base, *dict.fromkeys(e for e in extra if e not in OPEN_WITH and e not in PROGIDS))


def all_types() -> tuple[str, ...]:
    """Every extension registration may have touched (what unregister cleans up)."""
    return (*PROGIDS, *dict.fromkeys((*open_with(True), *OPEN_WITH)))


def _command(exe: str) -> str:
    return f'"{exe}" "%1"'


def planned_keys(exe: str, solidworks: bool = False) -> list[tuple[str, str | None, str]]:
    """The (key, value name, data) entries registration writes, under HKEY_CURRENT_USER. SOLIDWORKS
    extensions are included only when `solidworks` is true; no other program's default is ever changed."""
    out = []
    for ext, (progid, desc) in PROGIDS.items():
        out += [(rf"Software\Classes\{ext}", None, progid),
                (rf"Software\Classes\{progid}", None, desc),
                (rf"Software\Classes\{progid}\DefaultIcon", None, f'"{exe}",0'),
                (rf"Software\Classes\{progid}\shell\open\command", None, _command(exe))]
    out += [(APP_KEY, "FriendlyAppName", "openswx"),
            (rf"{APP_KEY}\shell\open\command", None, _command(exe))]
    for ext, (progid, _) in PROGIDS.items():
        out += [(rf"Software\Classes\{ext}\OpenWithProgids", progid, "")]
    # Other programs' types are offered through openswx's own Applications key only (SupportedTypes puts it in
    # "Open with"). Nothing is written under those extensions' keys: an OpenWithProgids entry makes Windows treat
    # openswx as a newly installed handler for the type, which can lead to it asking (or a click choosing)
    # to open the type with openswx from then on (issue #49).
    for ext in (*PROGIDS, *open_with(solidworks)):
        out += [(rf"{APP_KEY}\SupportedTypes", ext, "")]
    return out


def _winreg():
    if sys.platform == "darwin":
        raise OSError("on macOS the file types come with openswx.app (its Info.plist): macOS registers them when "
                      "the app is in /Applications")
    if sys.platform != "win32":
        raise OSError("file associations are only registered on Windows")
    import winreg
    return winreg


def _notify() -> None:
    """Tell Explorer the associations changed (SHChangeNotify SHCNE_ASSOCCHANGED)."""
    try:
        import ctypes
        ctypes.windll.shell32.SHChangeNotify(0x08000000, 0, None, None)
    except Exception:
        pass


def register(exe: str | None = None, reg=None, solidworks: bool = False) -> list[str]:
    """Write the associations for `exe` (default: this program). SOLIDWORKS files get openswx in "Open with"
    only when `solidworks` is true. Returns the keys written."""
    reg = reg or _winreg()
    exe = exe or sys.executable
    _clean_legacy(reg)
    if not solidworks:
        reset_user_choice(SOLIDWORKS, reg)
    keys = []
    for key, name, data in planned_keys(exe, solidworks):
        with reg.CreateKey(reg.HKEY_CURRENT_USER, key) as k:
            reg.SetValueEx(k, name or "", 0, reg.REG_SZ, data)
        keys.append(key)
    _notify()
    return sorted(set(keys))


def _subkeys(reg, path: str) -> list[str]:
    out = []
    try:
        with reg.OpenKey(reg.HKEY_CURRENT_USER, path, 0, reg.KEY_ALL_ACCESS) as k:
            i = 0
            while True:
                try:
                    out.append(reg.EnumKey(k, i))
                except OSError:
                    break
                i += 1
    except OSError:
        pass
    return out


def _is_empty(reg, path: str) -> bool:
    try:
        with reg.OpenKey(reg.HKEY_CURRENT_USER, path, 0, reg.KEY_ALL_ACCESS) as k:
            try:
                reg.EnumValue(k, 0)
                return False
            except OSError:
                pass
            try:
                reg.EnumKey(k, 0)
                return False
            except OSError:
                return True
    except OSError:
        return False


def _delete_tree(reg, root: str, removed: list[str]) -> None:
    for s in _subkeys(reg, root):
        _delete_tree(reg, rf"{root}\{s}", removed)
    try:
        reg.DeleteKey(reg.HKEY_CURRENT_USER, root)
        removed.append(root)
    except OSError:
        pass


def _delete_value(reg, path: str, name: str) -> bool:
    try:
        with reg.OpenKey(reg.HKEY_CURRENT_USER, path, 0, reg.KEY_ALL_ACCESS) as k:
            reg.DeleteValue(k, name)
        return True
    except OSError:
        return False


def _delete_if_empty(reg, path: str, removed: list[str]) -> None:
    if _is_empty(reg, path):
        try:
            reg.DeleteKey(reg.HKEY_CURRENT_USER, path)
            removed.append(path)
        except OSError:
            pass


def reset_user_choice(exts, reg=None) -> list[str]:
    """Drop Explorer's per-user default ("UserChoice") for each extension in `exts` when it points at openswx,
    so the type opens with the program registered for it before (SOLIDWORKS for .sldasm, say). Windows writes
    that choice when someone picks openswx in its "How do you want to open this file?" dialog; a choice for
    another program is left alone. Also removes openswx from Explorer's own Open with list for the type.
    Returns the extensions whose default was reset."""
    reg = reg or _winreg()
    reset = []
    for ext in exts:
        base = rf"{FILE_EXTS}\{ext}"
        try:
            with reg.OpenKey(reg.HKEY_CURRENT_USER, rf"{base}\UserChoice", 0, reg.KEY_READ) as k:
                progid = reg.QueryValueEx(k, "ProgId")[0]
        except OSError:
            progid = None
        if progid and progid.lower() in {p.lower() for p in OUR_PROGIDS}:
            try:
                reg.DeleteKey(reg.HKEY_CURRENT_USER, rf"{base}\UserChoice")
                reset.append(ext)
            except OSError:
                pass
        for p in OUR_PROGIDS:
            _delete_value(reg, rf"{base}\OpenWithProgids", p)
    if reset:
        _notify()
    return reset


def _clean_legacy(reg, removed: list[str] | None = None) -> None:
    """Remove what openswx 0.5.0 wrote under other programs' types: an "openswx.File" entry in their
    OpenWithProgids (and the keys, if that left them empty), and the openswx.File ProgID itself."""
    removed = [] if removed is None else removed
    _delete_tree(reg, r"Software\Classes\openswx.File", removed)
    for ext in all_types():
        if ext in PROGIDS:
            continue
        _delete_value(reg, rf"Software\Classes\{ext}\OpenWithProgids", "openswx.File")
        _delete_if_empty(reg, rf"Software\Classes\{ext}\OpenWithProgids", removed)
        _delete_if_empty(reg, rf"Software\Classes\{ext}", removed)


def unregister(reg=None) -> list[str]:
    """Remove everything register() can write, for openswx's own types, neutral CAD types and SOLIDWORKS
    types alike (other programs' entries for the same extensions are left alone), and reset an Explorer
    default that still points at openswx (see reset_user_choice)."""
    reg = reg or _winreg()
    removed: list[str] = []
    for progid, _ in PROGIDS.values():
        _delete_tree(reg, rf"Software\Classes\{progid}", removed)
    _delete_tree(reg, r"Software\Classes\openswx.File", removed)
    _delete_tree(reg, APP_KEY, removed)
    for ext, (progid, _) in PROGIDS.items():
        try:  # the extension's default, only if it is still ours
            with reg.OpenKey(reg.HKEY_CURRENT_USER, rf"Software\Classes\{ext}", 0, reg.KEY_ALL_ACCESS) as k:
                if reg.QueryValueEx(k, "")[0] == progid:
                    reg.DeleteValue(k, "")
                    removed.append(rf"Software\Classes\{ext}")
        except OSError:
            pass
    exts = all_types()
    for ext in exts:
        _delete_value(reg, rf"Software\Classes\{ext}\OpenWithProgids", PROGIDS.get(ext, ("openswx.File",))[0])
        _delete_if_empty(reg, rf"Software\Classes\{ext}\OpenWithProgids", removed)
        _delete_if_empty(reg, rf"Software\Classes\{ext}", removed)  # (a key registration created, now empty)
    removed += [rf"{FILE_EXTS}\{e}\UserChoice" for e in reset_user_choice(exts, reg)]
    _notify()
    return removed
