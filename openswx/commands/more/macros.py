"""Macro recording and replay."""
from __future__ import annotations

from pathlib import Path

from openswx.core.document import DocumentError
from openswx.session import APP, command, confine
from openswx.system import safefile

from .common import openswx_home


@command(mutates=False, category="tools")
def macro_start() -> dict:
    """Tools > Macro > Record: record the model-changing commands run from now on (UI or API)."""
    APP.macro = []
    return {"recording": True}


@command(mutates=False, category="tools")
def macro_status() -> dict:
    """Whether a macro is recording, and how many commands it holds."""
    return {"recording": APP.macro is not None, "commands": len(APP.macro or [])}


@command(mutates=False, category="tools")
def macro_stop(path: str | None = None) -> dict:
    """Tools > Macro > Stop: end recording and save the macro as a Python script (.py) replaying the commands
    through the openswx API (default name in the macros folder; an agent with a workspace has to give a path in it)."""
    import datetime
    from openswx.manufacturing.ecosystem import macro_source
    from openswx.system.scriptfile import may_replace
    if APP.macro is None:
        raise DocumentError("no macro is recording")
    p = Path(path) if path else openswx_home() / "macros" / f"macro-{datetime.datetime.now():%Y%m%d-%H%M%S}.py"
    if p.suffix != ".py":
        p = safefile.with_ext(p, ".py")
    confine("macro_stop", p, "macro (give path)")
    may_replace(p)  # (before the recording ends: it can be saved under another name)
    entries, APP.macro = APP.macro, None
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(macro_source(entries), encoding="utf-8")
    return {"path": str(p.resolve()), "commands": len(entries)}


@command(mutates=False, category="tools", mcp=False)
def run_macro(path: str) -> dict:
    """Tools > Macro > Run: execute a macro (.py, Python using the openswx API as `S`). Macros run with your
    permissions: run only ones you trust. Each command the macro calls is checked as if called alone: an edit of a
    view-only document is refused (and stops the macro) with the reason."""
    import runpy
    from openswx import session
    p = Path(path)
    if not p.is_file() or p.suffix != ".py":
        raise DocumentError(f"no macro file {path!r}")
    before = APP.logged
    outer = getattr(session._TL, "macro_depth", None)
    session._TL.macro_depth = session._TL.depth  # (the macro's own calls: view-only mode's gate, see command())
    try:
        runpy.run_path(str(p), init_globals={"S": session}, run_name="__main__")
    except session.CommandError as exc:
        raise DocumentError(f"the macro stopped: {exc}") from exc
    finally:
        session._TL.macro_depth = outer
    return {"path": str(p.resolve()), "commands": APP.logged - before}


__all__ = ["macro_start", "macro_stop", "macro_status", "run_macro"
]
