"""User settings (Tools > Options), kept in `<home>/settings.json`.

Each setting has a default, a type and a one-line description; unknown keys in the file are ignored and
kept. Environment variables win over the file where one exists (OPENSWX_AUTOSAVE, OPENSWX_TOOLSETS, and
OPENSWX_SHOW_HOME for show_home), so a launch can still be configured from outside.
"""

from __future__ import annotations

import copy
import json
import logging
import os
import re
import threading
import time
from pathlib import Path

from openswx.system import safefile

# how the mouse moves the view (the web UI's viewport.js has the same table); Alt + left drag always rotates
MOUSE_PRESETS = {
    "solidworks": "rotate: middle drag; pan: Ctrl + middle drag or Ctrl + right drag; zoom: Shift + middle drag or wheel",
    "onshape": "rotate: right drag; pan: middle drag or Ctrl + right drag; zoom: wheel (no mouse gestures)",
    "fusion": "rotate: Shift + middle drag; pan: middle drag; zoom: wheel",
    "blender": "rotate: middle drag; pan: Shift + middle drag; zoom: Ctrl + middle drag or wheel",
}

SETTINGS = {
    "units": {"default": "mm", "choices": ["mm", "cm", "m", "in", "ft"], "doc": "Units of new documents (display; commands always take mm)"},
    "autosave_seconds": {"default": 60, "min": 0, "max": 3600, "doc": "Autosave for recovery every N seconds (0: off)"},
    "mcp_toolsets": {"default": "core", "doc": "MCP tools listed when an agent connects: core, all, or e.g. core,assembly"},
    "confirm_close": {"default": True, "doc": "Ask before closing the window with unsaved changes"},
    "general_tolerance": {"default": "m", "choices": ["f", "m", "c", "v"], "doc": "ISO 2768 class for untoleranced dimensions in inspection reports"},
    "update_repository": {"default": "DukeOfCheese/openswx", "doc": "GitHub repository (owner/name) whose releases Help > Check for Updates looks at"},
    "image_width": {"default": 1600, "min": 100, "max": 8000, "doc": "Width in pixels of exported pictures"},
    "image_height": {"default": 1200, "min": 100, "max": 8000, "doc": "Height in pixels of exported pictures"},
    # view colours (the graphics area's gradient and the model's default, highlight and selection colours)
    "view_background_top": {"default": "#cfdae8", "kind": "color", "doc": "Graphics area background: top colour (left at the default, the theme's own background is used)"},
    "view_background_bottom": {"default": "#ffffff", "kind": "color", "doc": "Graphics area background: bottom colour (left at the default, the theme's own background is used)"},
    "view_body_color": {"default": "#c4cad3", "kind": "color", "doc": "Colour of bodies with no appearance of their own"},
    "view_edge_color": {"default": "#101010", "kind": "color", "doc": "Colour of model edges"},
    "view_highlight_color": {"default": "#f08a00", "kind": "color", "doc": "Colour of what is under the pointer"},
    "view_selection_color": {"default": "#2f7be0", "kind": "color", "doc": "Colour of selected items"},
    # mouse
    "mouse_preset": {"default": "solidworks", "choices": list(MOUSE_PRESETS), "choice_docs": MOUSE_PRESETS,
                     "doc": "Mouse buttons for rotating, panning and zooming the view"},
    "mouse_zoom_reverse": {"default": False, "doc": "Reverse the wheel: rolling forward zooms in"},
    # keyboard: {action: "Ctrl+Shift+K", ...} overriding the defaults ("" turns a shortcut off); Tools > Customize Keyboard
    "shortcuts": {"default": {}, "doc": "Keyboard shortcuts that differ from the defaults (action -> keys)"},
    # start-up
    "show_home": {"default": True, "env": "OPENSWX_SHOW_HOME",
                  "doc": "Open on the Home page (new, open and recent files) when openswx starts without a file"},
    "new_part_location": {"default": "local", "choices": ["local", "cloud"],
                          "doc": "Where New Part creates a part when there is a choice (the last one picked)"},
    "local_roots": {"default": [], "doc": "Extra folders shown beside the documents folder in the file browser (a list of paths)"},
    "state_cache_mb": {"default": 1024, "min": 0, "max": 10_000_000, "label": "Space for parts of cloud assemblies (MB)",
                       "doc": "Space for parts kept for cloud assemblies (MB)"},
    "autosave_local": {"default": False, "doc": "Save local parts automatically"},
    # window
    "show_document_tabs": {"default": True, "doc": "Show the document tabs over the graphics area (View > Document Tabs)"},
    "taskbar_previews": {"default": True,
                         "doc": "Windows desktop app: one taskbar preview per open document (applies at the next start)"},
}

_COLOR = re.compile(r"#[0-9a-fA-F]{6}")
# a key combination: modifiers in this order, then one key (a letter, digit, F1-F12 or a named key)
_COMBO = re.compile(r"(Ctrl\+)?(Alt\+)?(Shift\+)?([A-Z0-9]|F([1-9]|1[0-2])|Space|Enter|Escape|Delete|Backspace|Tab|Home|End|"
                    r"PageUp|PageDown|Insert|ArrowUp|ArrowDown|ArrowLeft|ArrowRight|[-=\[\];',./`\\])")


# one read, or one read-change-write, of the file at a time: two changes at once would lose one of them, and on
# Windows a file being read cannot be replaced (nor one being replaced read). Held for the file access alone and
# nothing else is taken inside it, so it cannot deadlock with the command lock.
_MU = threading.RLock()
_LOG = logging.getLogger("openswx")
_state = {"unreadable": False}  # the last read failed for good: a query then tries once, without waiting again


class SettingsError(ValueError):
    pass


def path() -> Path:
    return Path(os.environ.get("OPENSWX_HOME") or Path.home() / ".openswx") / "settings.json"


def _read(tries: int) -> str | None:
    """The file's text (None: there is no file), tried again for a moment while another program has it open."""
    wait = safefile.WAIT
    for i in range(tries):
        try:
            text = path().read_text(encoding="utf-8-sig")  # (some editors start a file with a BOM)
        except FileNotFoundError:
            text = None
        except OSError:
            if i == tries - 1:
                _state["unreadable"] = True
                raise
            time.sleep(wait)
            wait *= 2
            continue
        _state["unreadable"] = False
        return text


def _file() -> dict:
    """What the file holds, to look a setting up: a file that cannot be read or is damaged counts as empty (the
    defaults)."""
    try:
        with _MU:
            text = _read(1 if _state["unreadable"] else safefile.TRIES)
        d = json.loads(text or "{}")
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _file_to_change() -> dict:
    """What the file holds, to write it back changed (called with _MU held). Unlike `_file` it never takes a file it
    could not read for an empty one, which would drop every other setting: that raises. A damaged file is set aside
    under another name, so what the user wrote in it is not lost either."""
    def read() -> str | None:
        try:
            return _read(safefile.TRIES)
        except UnicodeDecodeError:
            return "?"  # (not text at all: damaged, as below)
        except OSError as exc:
            raise SettingsError(f"the settings file cannot be read ({exc.strerror or type(exc).__name__}): nothing was "
                                "changed. Try again") from exc
    text = read()
    for _ in range(safefile.TRIES):
        if not (text or "").strip():
            return {}
        try:
            d = json.loads(text)
        except ValueError:
            d = None
        if isinstance(d, dict):
            return d
        seen, text = text, read()  # (another openswx, or an editor, may have put it right by now: then that one counts)
        if text == seen:
            break
    else:
        raise SettingsError("the settings file keeps changing: nothing was changed. Try again")
    p = path()
    aside = p.with_name(f"{p.name}.damaged-{time.time_ns()}")
    try:
        safefile._replace(p, aside)
    except OSError as exc:
        raise SettingsError(f"the settings file is damaged and cannot be set aside ({exc.strerror or type(exc).__name__}): "
                            "nothing was changed") from exc
    _LOG.warning("settings: %s was damaged; kept as %s", p.name, aside.name)
    return {}


def _write(d: dict) -> None:
    p = path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f"{p.name}.{os.getpid()}.tmp")  # (another openswx may be writing its own)
    try:
        tmp.write_text(json.dumps(d, indent=1), encoding="utf-8")
        safefile._replace(tmp, p)  # (tried again while another program has the file open)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _check(key: str, value):
    spec = SETTINGS.get(key)
    if spec is None:
        raise SettingsError(f"unknown setting {key!r}; expected one of {sorted(SETTINGS)}")
    default = spec["default"]
    if isinstance(default, list):  # local_roots: a list of folder paths
        if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() and "\0" not in v for v in value):
            raise SettingsError(f"{key} must be a list of folder paths")
        return [v.strip() for v in value]
    if isinstance(default, dict):  # shortcuts: action names to key combinations
        if not isinstance(value, dict):
            raise SettingsError(f"{key} must be an object of action: keys")
        for action, combo in value.items():
            if not isinstance(action, str) or not re.fullmatch(r"[a-z0-9_]+", action):
                raise SettingsError(f"{key}: {action!r} is not an action name")
            if not isinstance(combo, str) or (combo and not _COMBO.fullmatch(combo)):
                raise SettingsError(f"{key}: {combo!r} for {action} is not a key combination such as Ctrl+Shift+K")
        return dict(value)
    if spec.get("kind") == "color":
        if not isinstance(value, str) or not _COLOR.fullmatch(value):
            raise SettingsError(f"{key} must be a colour written as #rrggbb")
        return value.lower()
    if isinstance(default, bool):
        if not isinstance(value, bool):
            raise SettingsError(f"{key} must be true or false")
        return value
    if isinstance(default, (int, float)):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise SettingsError(f"{key} must be a number")
        if not spec.get("min", value) <= value <= spec.get("max", value):
            raise SettingsError(f"{key} must be between {spec['min']} and {spec['max']}")
        return type(default)(value)
    if not isinstance(value, str):
        raise SettingsError(f"{key} must be text")
    if "choices" in spec and value not in spec["choices"]:
        raise SettingsError(f"{key} must be one of {spec['choices']}")
    return value


def get(key: str):
    """A setting's value: the environment variable's (for a boolean setting that has one), else the file's if
    valid, else the default."""
    env = os.environ.get(SETTINGS[key].get("env") or "")
    if env is not None and env.strip() and isinstance(SETTINGS[key]["default"], bool):
        return env.strip().lower() not in ("0", "off", "false", "no")
    v = _file().get(key, SETTINGS[key]["default"])
    try:
        return _check(key, v)
    except SettingsError:
        return copy.deepcopy(SETTINGS[key]["default"])  # (a copy: a caller changing it never changes the default)


def all_settings() -> dict:
    return {k: get(k) for k in SETTINGS}


def update(values: dict) -> dict:
    """Check and save several settings; nothing is written if any is invalid."""
    checked = {k: _check(k, v) for k, v in values.items()}
    with _MU:
        _write({**_file_to_change(), **checked})
    return all_settings()


def reset() -> dict:
    with _MU:
        d = {k: v for k, v in _file_to_change().items() if k not in SETTINGS}
        if d:
            _write(d)
        else:
            path().unlink(missing_ok=True)
    return all_settings()
