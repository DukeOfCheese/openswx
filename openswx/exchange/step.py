"""Reading STEP files, the one place that does.

A STEP file can leave a part's shape to another STEP file. Files in its own folder or below are read as one set: the
names are taken from the kernel once a file is loaded, the files are copied to a folder of our own and looked through in
the same way, and the set is read from there. So it is read as it was checked, also when a file changes meanwhile. The
rest opens without a file that is not there, and the caller hears which are missing.
"""

from __future__ import annotations

import os
import re
import tempfile
import types
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from openswx.exchange import limits

MAX_FILES = 1000  # that one STEP file may name, with those they name


MAX_USES = 100_000  # of other files, counted each time one is used by one that is used itself
MAX_DEEP = 100  # files that name each other in a row


class StepFilesError(ValueError):
    """A STEP file names another file that is not read. `seen`: the files that decided it, as StepSet.seen."""
    seen: dict = {}


@dataclass
class StepSet:
    """What `read_step` read."""
    shape: object
    files: list[str] = field(default_factory=list)  # the other files, links followed
    missing: list[str] = field(default_factory=list)  # the names of those that are not there
    seen: dict = field(default_factory=dict)  # {each of both, as named: its `stamp` before it was read}
    warning: str | None = None  # what to tell the user


def stamp(path) -> tuple | None:
    """What changes when the file `path` does; None when there is none."""
    try:
        st = Path(path).stat()
    except (OSError, ValueError):
        return None
    return st.st_mtime_ns, st.st_size


class _NamesOthers(Exception):
    def __init__(self, names: list):
        super().__init__(names)
        self.names = names


def _names(reader) -> list[tuple[str, bool]]:
    """[(name as it is written, whether it is a STEP file)] of the files that the file loaded in `reader` refers to."""
    from nanocct.STEPConstruct import STEPConstruct_ExternRefs
    refs = STEPConstruct_ExternRefs(reader.Reader().WS())
    refs.LoadExternRefs()
    out = {}
    for i in range(1, refs.NbExternRefs() + 1):
        try:
            name = refs.FileName(i)
        except UnicodeDecodeError as exc:
            raise StepFilesError("the STEP file names another file in letters that cannot be read") from exc
        if name:
            kind = refs.Format(i)
            kind = kind.ToCString().strip().upper() if kind is not None else ""
            out[name] = out.get(name, False) or kind in ("", "STEP AP203", "STEP AP214")  # (no other is opened)
    return list(out.items())


def _uses(reader) -> Counter:
    """How often the file loaded in `reader` uses each file it names: a part or an assembly placed twice counts twice,
    with all that is in it. (No more than MAX_USES + 1.)"""
    from nanocct.STEPConstruct import STEPConstruct_ExternRefs
    from nanocct.StepRepr import StepRepr_NextAssemblyUsageOccurrence
    refs = STEPConstruct_ExternRefs(reader.Reader().WS())
    refs.LoadExternRefs()
    model, above = refs.Model(), {}  # (product -> the products it is placed in, once for each place)
    for i in range(1, model.NbEntities() + 1):
        e = model.Entity(i)
        if isinstance(e, StepRepr_NextAssemblyUsageOccurrence) and e.RelatedProductDefinition() is not None \
                and e.RelatingProductDefinition() is not None:
            above.setdefault(model.Number(e.RelatedProductDefinition()), []).append(model.Number(e.RelatingProductDefinition()))
    times: dict[int, int] = {}
    out: Counter = Counter()
    for i in range(1, refs.NbExternRefs() + 1):
        product = refs.ProdDef(i)
        todo = [model.Number(product)] if product is not None else []
        while todo:  # (without recursion: how deep it goes is up to the file)
            n = todo[-1]
            ups = above.get(n, ())
            left = [u for u in ups if u not in times]
            if n in times or not left:
                times.setdefault(n, min(sum(times[u] for u in ups) or 1, MAX_USES + 1))
                todo.pop()
            elif any(u in todo for u in left):
                raise StepFilesError("the STEP file has an assembly that contains itself")
            else:
                todo.append(left[0])
        out[refs.FileName(i)] += times[model.Number(product)] if product is not None else 1
    return out


def _reader(ready):
    """A reader class for build123d's import that gives `ready` the names a file refers to before it goes on."""
    from nanocct.IFSelect import IFSelect_RetDone
    from nanocct.STEPCAFControl import STEPCAFControl_Reader

    class Checked(STEPCAFControl_Reader):
        loaded = False

        def ReadFile(self, *args):
            status = super().ReadFile(*args)
            self.loaded = status == IFSelect_RetDone
            return status

        def Transfer(self, *args):
            if not self.loaded:  # (not a STEP file: nothing to make)
                return False
            ready(_names(self))
            return super().Transfer(*args)
    return Checked


def _import(path: Path, ready):
    """build123d's import_step with the reader above in place of its own, for this call only."""
    from build123d.importers import import_step
    if "STEPCAFControl_Reader" not in import_step.__globals__ or "STEPCAFControl_Reader" not in import_step.__code__.co_names:
        raise RuntimeError("this version of build123d reads STEP files in a way openswx does not know")
    mine = types.FunctionType(import_step.__code__, {**import_step.__globals__, "STEPCAFControl_Reader": _reader(ready)},
                              import_step.__name__, import_step.__defaults__, import_step.__closure__)
    return mine(str(path))


def _advice(main: Path) -> str:
    from openswx.system.recent import _uploaded
    if _uploaded(main):  # (its folder is one of ours: nothing can be put there)
        return ("The page uploads one file, so the parts' files were not uploaded: export the assembly as one file, or open "
                "it from its folder in the openswx app")
    return f"Put the parts' files beside {main.name}, or have the assembly exported as one file"


def _shown(name: str) -> str:
    from openswx.system.shareask import shown
    return shown(name if len(name) <= 80 else "..." + name[-77:])  # (the end: the file's own name)


def _refuse(main: Path, name: str, why: str) -> None:
    raise StepFilesError(f"{main.name} was not read: it uses the file {_shown(name)}, {why}. {_advice(main)}")


def _without(main: Path, missing: list) -> str:
    names = ", ".join(map(_shown, missing[:5])) + (f" and {len(missing) - 5} more" if len(missing) > 5 else "")
    return f"files that {main.name} uses were not found: {names}. {_advice(main)}"


def _plain(name: str) -> list[str] | None:
    """The folders and the file of a name that stays below its folder; None for any other (looked at as text only)."""
    from openswx.system.agentfiles import usable
    parts = re.split(r"[\\/]", name)
    return parts if all(map(usable, parts)) else None


def _link(p: Path) -> str | None:
    """Where the link `p` leads, as it is written; None when it is none. What it leads to is not looked at."""
    if os.path.islink(p) or getattr(os.path, "isjunction", lambda _: False)(p):
        from openswx.system.shares import ordinary
        return ordinary(os.readlink(p))
    return None


def _find(main: Path, folder: Path, top: Path, name: str, parts: list[str]) -> Path | None:
    """The file `name` below `folder`, links followed; None when there is none. Refuses one that is outside `top`, before
    it is looked at: a link is only followed when the place written in it is inside."""
    p, todo, links = folder.resolve(), list(parts), 0
    while todo:
        part = todo.pop(0)
        if part in ("", "."):
            continue
        if part == "..":
            p = p.parent
        else:
            to = _link(p / part)
            if to is None:
                p = p / part
            else:
                links += 1
                there = Path(to)
                if there.anchor:
                    base = next((b for b in (top, Path(os.path.abspath(main.parent))) if there.is_relative_to(b)), None)
                    if base is None:
                        _refuse(main, name, "which is a link to another place")
                    p, there = top, there.relative_to(base)
                todo = [*there.parts, *todo]
        if links > 40 or not p.is_relative_to(top):
            _refuse(main, name, "which is a link to another place")
    if not p.is_file():
        return None
    real = p.resolve()
    if not real.is_relative_to(top):
        _refuse(main, name, "which is a link to another place")
    from openswx.session import agent_workspace
    from openswx.system import shares
    if not shares.inside(real, agent_workspace()):
        _refuse(main, name, "which is outside the agent workspace")
    return real


def _copy(source: Path, to: Path, budget: limits.Budget) -> None:
    to.parent.mkdir(parents=True, exist_ok=True)
    with open(source, "rb") as fh, open(to, "wb") as out:
        if not os.path.samestat(os.fstat(fh.fileno()), os.stat(source)) or source.resolve() != source:
            raise StepFilesError(f"{source.name} changed while it was read: try again")
        while piece := fh.read(limits.PIECE):
            budget.take(len(piece))
            out.write(piece)


def read_step(path) -> StepSet:
    """The shape in the STEP file `path`, with the other files of its set. ValueError when it names a file that is not
    in its folder or below it, or outside an agent's workspace, before that file is looked at, and when it has nothing
    but parts whose files are missing."""
    main = Path(path)
    if not main.exists():
        raise FileNotFoundError(str(path))

    def alone(names):
        for name, _ in names:
            if _plain(name) is None:
                _refuse(main, name, "which is not in its folder")
        if names:
            raise _NamesOthers(names)
    try:
        return StepSet(_import(main, alone))
    except _NamesOthers:
        pass
    with tempfile.TemporaryDirectory(prefix="openswx_step_", ignore_cleanup_errors=True) as tmp:
        its = _Set(Path(os.path.abspath(main)), Path(tmp).resolve())
        try:
            return its.read()
        except StepFilesError as exc:
            exc.seen = its.seen
            raise


class _Set:
    """The files that `main` is made of, copied to the folder `here`."""

    def __init__(self, main: Path, here: Path):
        self.main, self.here, self.top = main, here, main.parent.resolve()
        self.budget = limits.Budget()
        self.files: set[Path] = set()
        self.missing: dict[str, None] = {}
        self.seen: dict[str, tuple | None] = {}
        self.uses: dict[Path, int] = {}  # copy -> the files used by it, those they use counted in

    def read(self) -> StepSet:
        copy = self.here / self.main.name
        _copy(self.main.resolve(), copy, self.budget)
        self.follow(self.main, copy, (self.main.resolve(),))

        def checked(names):
            for name, step in names:
                parts = _plain(name)
                if parts is None or (step and not self.here.joinpath(*parts).exists()):
                    raise StepFilesError(f"{self.main.name} changed while it was read: try again")
        shape, missing = _import(copy, checked), list(self.missing)
        if missing and not shape.solids():
            raise StepFilesError(f"{self.main.name} was not read: {_without(self.main, missing)}")
        warning = f"{self.main.name} was opened without some of its parts: {_without(self.main, missing)}." if missing else None
        return StepSet(shape, sorted(map(str, self.files)), missing, self.seen, warning)

    def follow(self, source: Path, copy: Path, above: tuple) -> None:
        """Copy the files that `copy`, the copy of `source`, names, and those they name in turn. `above`: the files this
        one is used by, itself included. The kernel looks for a name in the folder of the file that has it."""
        from nanocct.IFSelect import IFSelect_RetDone
        from nanocct.STEPCAFControl import STEPCAFControl_Reader
        main = self.main
        if len(above) > MAX_DEEP:
            raise StepFilesError(f"{main.name} was not read: more than {MAX_DEEP} files in a row use each other")
        reader = STEPCAFControl_Reader()
        if reader.ReadFile(str(copy)) != IFSelect_RetDone:
            raise StepFilesError(f"{main.name} was not read: {source.name}, which it uses, is not a STEP file openswx can read")
        names = _names(reader)
        times, total = _uses(reader) if names else {}, 0
        for name, step in names:
            parts = _plain(name)
            if parts is None:
                _refuse(main, name, "which is not in its folder")
            if not step:  # (a document, say: the kernel does not open it)
                continue
            named, to = source.parent.joinpath(*parts), copy.parent.joinpath(*parts)
            real = _find(main, source.parent, self.top, name, parts)
            self.seen.setdefault(str(named), stamp(real) if real is not None else None)
            if real is None:
                self.missing[os.path.relpath(named, main.parent).replace("\\", "/")] = None
                if not to.exists():  # (an empty file: the kernel finds this one, and looks nowhere else)
                    to.parent.mkdir(parents=True, exist_ok=True)
                    to.touch()
            elif real in above:
                raise StepFilesError(f"{main.name} was not read: {real.name} contains itself")
            elif not to.exists():
                if len(self.files) >= MAX_FILES:
                    raise StepFilesError(f"{main.name} was not read: it uses more than {MAX_FILES} other files")
                self.files.add(real)
                _copy(real, to, self.budget)
                self.follow(named, to, (*above, real))
            total += times[name] * (1 + self.uses.get(to, 0))
            if total > MAX_USES:
                raise StepFilesError(f"{main.name} was not read: it uses its files more than {MAX_USES} times")
        self.uses[copy] = total
