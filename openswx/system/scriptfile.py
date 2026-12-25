"""Commands written as Python: the scripts export_script and a recorded macro are made of.

What a document says about how it was built can come from someone else's file, so nothing of it goes into a script as
it stands: a line is a call of a command openswx has, with names for its arguments and plain values, never other code.
"""

from __future__ import annotations

import keyword

FROM_THE_FILE = ("run_macro", "start_job")  # (they run what they are given: never in a script made from a document)


WRITTEN = ('"""An openswx part as a script (export_script).', '"""An openswx assembly as a script (export_script).',
           '"""openswx macro, recorded ')  # how the scripts openswx writes begin


def may_replace(p) -> None:
    """DocumentError when an agent's request would write a script over a file `p` that is not one openswx wrote."""
    from openswx import session as S
    if not S.by_agent() or not p.exists():
        return
    try:
        with open(p, encoding="utf-8") as fh:
            ours = fh.read(200).startswith(WRITTEN)
    except (OSError, UnicodeError):
        ours = False
    if not ours:
        raise S.DocumentError(f"{p.name} is there already, and is not a script openswx wrote: give another name")


def call_line(name, args) -> str:
    """`S.name(argument=value, ...)`; ValueError unless `name` is a command, and each argument has a usable name."""
    from openswx import session as S
    if not isinstance(name, str) or name not in S.COMMANDS:
        raise ValueError(f"{name!r} is not a command of this openswx")
    if not isinstance(args, dict):
        raise ValueError(f"{name} has no list of arguments")
    for k in args:
        if not isinstance(k, str) or not k.isidentifier() or keyword.iskeyword(k):
            raise ValueError(f"{k!r} is not the name of an argument")
    return f"S.{name}({', '.join(f'{k}={v!r}' for k, v in args.items())})"


def journal_lines(journal) -> list[str]:
    """The lines that replay a document's recorded history; ValueError naming the step that is not a command such a
    history holds. In a batch the steps that change no model (queries, saving) are left out, and so is the new
    document it began with: the script has made that one already."""
    lines = []
    for i, entry in enumerate(journal, 1):
        try:
            if not isinstance(entry, dict):
                raise ValueError("it is not a command")
            name, args = entry.get("command"), entry.get("args")
            if name == "batch" and isinstance(args, dict):
                args = {**args, "commands": _batch(args.get("commands"), first=i == 1)}
                if not args["commands"]:
                    continue
            else:
                _check(name)
            lines.append(call_line(name, args))
        except ValueError as exc:
            raise ValueError(f"step {i} of its recorded history cannot be in a script: {exc}") from exc
    return lines


def _check(name) -> None:
    """ValueError unless the history of a document made here can hold the command `name`."""
    from openswx import session as S
    known = isinstance(name, str) and name in S.COMMANDS
    if known and (name in FROM_THE_FILE or not S.COMMANDS[name]["mutates"] or not S.in_journal(name)):
        raise ValueError(f"{name} is not a step that builds a model")
    if not known:
        raise ValueError(f"{name!r} is not a command of this openswx")


def _batch(commands, first: bool) -> list[dict]:
    from openswx import session as S
    if not isinstance(commands, list):
        raise ValueError("a batch without a list of commands")
    kept = []
    for n, c in enumerate(commands):
        name = c.get("name") if isinstance(c, dict) else None
        if isinstance(name, str) and name in S.COMMANDS and name not in FROM_THE_FILE and (
                not S.COMMANDS[name]["mutates"] or name in ("save_part", "save_drawing_document")
                or (first and n == 0 and name in ("new_part", "new_assembly"))):
            continue
        if name == "batch":
            raise ValueError("a batch inside a batch")
        _check(name)
        args = c.get("args") or {}
        call_line(name, args)  # (its names, checked as for a step of its own)
        kept.append({"name": name, "args": args})
    return kept
