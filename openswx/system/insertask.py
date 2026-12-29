"""Asking the user before a file goes into a document that others get.

Where the shape of an inserted part is stored (a part on its way into the Cloud, Insert Part in a cloud part) or a component's file
from outside the assembly's own folder, or outside the Local folders, goes along (an assembly on its way into the Cloud), a file that
the user did not give on this computer (`shares.gave`) is asked about first: `check` ends the command with the
question (`session.Asks`), before anything was done. The user answers it in the openswx window (`answer`), whoever made
the request, and the command is run again.

- "upload" is remembered for each file, the inserted part that names it and the part it goes into (`shares.whose`), or the
  assembly that has it, so it is not asked about again.
- "without" is for the next time the same request is made (`begin`): the files are left out then, whatever comes of it.
- "refuse" is what an agent hears when it asks for the same again.

An answer is for what the question listed. What a file is used for is in `core/inserted.py` (`taken`) and
`files/asmmove.py` (`files_to_ask`). What the user was shown and agreed to in another way is not asked about (`tell`, `told`)."""

from __future__ import annotations

import threading
import time
import uuid

from openswx.system import shareask, shares

NEEDS = "inserted_files"
ANSWERS = ("upload", "without", "refuse")
MAX_REQUESTS = 5  # agents' requests waiting for the user, and questions of the user's own that are kept
MAX_LISTED = 2000  # files in one question (what is left is asked next)
MAX_FOR_AGENTS = 200  # of these, named to an agent
MAX_WITHOUT = 50  # requests that may go on without files and were not made again yet
PLACES = ("root", "key", "to_root", "to_key", "project", "path", "name")  # arguments that say what a request is about

_MU = threading.RLock()
_open: dict[str, dict] = {}  # id -> the question
_without: dict[tuple, frozenset] = {}  # request -> keys of the files that it goes on without
_refused: set[str] = set()  # keys that an agent does not get
_told: dict[tuple, dict] = {}  # request -> what its answer showed (`tell`)
_now = threading.local()  # .request: the request being run; .out: the keys of the files it goes on without
REVISION = [0]  # goes up whenever the list of requests changes


def begin(command: str, agent: bool, document: str | None, args) -> None:
    """A request starts: `command`, for an agent or the user, with `document` (its open_id) active. What the user said to
    leave out of it is left out of this one, and forgotten."""
    named = any(args.get(k) is not None for k in ("root", "key"))  # (it says itself what it is for)
    _now.request = (command, agent, None if named else document, tuple(
        str(args.get(k)) for k in PLACES if (command, k) != ("collab_enable", "name")))  # (there it is only a title)
    with _MU:
        _now.out = _without.pop(_now.request, frozenset())


def done() -> None:
    """The request is over."""
    _now.request, _now.out = None, frozenset()


def out() -> frozenset:
    """The keys of the files that the request being run goes on without."""
    return getattr(_now, "out", None) or frozenset()


def again() -> None:
    """The request being run ends with something else to answer: what it goes on without still counts when it is made again."""
    request = getattr(_now, "request", None)
    if request is not None and out():
        with _MU:
            _without[request] = out()


def _nobody_looks() -> bool:
    """Whether the command is one of a batch or a macro: nobody sees its answer before the next one runs."""
    from openswx import session as S
    return bool(getattr(S._TL, "in_batch", False)) or getattr(S._TL, "macro_depth", None) is not None


def tell(keys, files, users) -> None:
    """The answer to the request being run is a list of what goes: the component files with these `keys`, all the `files` of the move,
    and the assemblies (`users`) that stay and use what leaves."""
    request = getattr(_now, "request", None)
    if request is None or _nobody_looks():
        return
    with _MU:
        _told.pop(request, None)
        _told[request] = {"keys": frozenset(keys), "files": frozenset(files), "users": frozenset(users)}
        while len(_told) > MAX_WITHOUT:
            del _told[next(iter(_told))]


def told() -> dict | None:
    """What was shown for the request being run (`tell`), or None. For an agent `keys` is empty: it does not answer for the user."""
    from openswx import session as S
    with _MU:
        shown = None if _nobody_looks() else _told.get(getattr(_now, "request", None))
    return {**shown, "keys": frozenset()} if shown is not None and S.by_agent() else shown


def _both(a: str, b: str) -> str:
    """What the assembly keeps of a file with two uses, from what it keeps for each: "other", "same", "none" or "some"."""
    return a if a == b else "some" if {a, b} & {"none", "some"} else "other"


def _listed(uses: list[dict]) -> list[dict]:
    files: dict[tuple, dict] = {}
    for u in uses:
        kind = u.get("kind", "inserted")
        f = files.setdefault((kind, u["path"]), {"path": u["path"], "name": u["name"], "used": [], "kind": kind})
        if u["used"] not in f["used"]:
            f["used"].append(u["used"])
        if kind == "component":
            f["copy"] = _both(f.get("copy", u["copy"]), u["copy"])
            f["leaves"] = f.get("leaves", False) or u.get("leaves", False)
    return list(files.values())


def _words(names: list[str]) -> str:
    return ", ".join(names[:3]) + (f" and {len(names) - 3} more" if len(names) > 3 else "")


def check(uses: list[dict], *, without: bool, project: str | None = None) -> None:
    """Go on when each of the files `uses` (core/inserted.py: `taken`; asmmove.files_to_ask) has an answer; otherwise end the
    command with the question. without: whether the command can do its work without them. project: the name of the one they go into."""
    from openswx import session as S
    request, left = getattr(_now, "request", None), out()
    project = shareask.shown(project) if isinstance(project, str) else None
    with _MU:
        uses = [u for u in uses if not (without and u["key"] in left)][:MAX_LISTED]
        if not uses:
            return
        files = _listed(uses)
        names = _words([f["name"] for f in files])
        agent = S.by_agent()
        shapes = all(f["kind"] == "inserted" for f in files)  # (else component files, which go as documents)
        if agent and any(u["key"] in _refused for u in uses):
            raise S.CommandError(f"the user refused: they do not want {f'the shape of {names} stored in this part' if shapes else f'{names} in the Cloud'}. "
                                 f"Do not ask for it again")
        where = f"the project {project}" if project else "the part" if shapes else "the Cloud"
        said = (f"Nothing was done: {f'the shape of {names} would be stored in' if shapes else f'{names} would go into'} {where} "
                f"for everyone who {'opens the part' if shapes else 'can open it there'}, and the user has not chosen {'this file' if len(files) == 1 else 'these files'} on this computer")
        if _nobody_looks():
            raise S.CommandError(f"{said}. Run this command on its own, not in a batch or a macro: the user is asked then")
        if agent and not S.served():
            raise S.CommandError(f"{said}. {S.A_SCRIPT}")
        keys = tuple(sorted(u["key"] for u in uses))
        same = [q for q in _open.values() if q["request"] == request and q["agent"] == agent]
        asked = next((q for q in same if (q["keys"], q["without"], q["project"], q["out"], q["files"]) == (keys, without, project, left, files)), None)
        if asked is None:
            for q in same:  # (what this request asked before is out of date)
                del _open[q["id"]]
            mine = [q for q in _open.values() if q["agent"] == agent]
            if agent and len(mine) >= MAX_REQUESTS:
                raise S.CommandError(f"{said}. They already have {len(mine)} questions like this to answer in openswx. Ask them "
                                     f"to answer those, then call this again")
            for q in mine[:len(mine) - MAX_REQUESTS + 1] if not agent else ():
                del _open[q["id"]]
            asked = {"id": uuid.uuid4().hex, "keys": keys, "agent": agent, "without": without, "files": files,
                     "request": request, "out": left, "project": project,
                     "parts": list(dict.fromkeys(u["part"] for u in uses if u.get("kind") != "component")), "asked_at": time.time()}
            _open[asked["id"]] = asked
            REVISION[0] += agent
    if agent:
        raise S.Asks(f"{said}. {shareask._where('do this in their own openswx window')}", {
            "needs": NEEDS, "waiting_for": "user", "project": project, "files": [
                {k: v for k, v in f.items() if k != "path"} for f in files[:MAX_FOR_AGENTS]],
            **({"more": len(files) - MAX_FOR_AGENTS} if len(files) > MAX_FOR_AGENTS else {})})
    raise S.Asks(f"{said}.", {**_shown(asked), "needs": NEEDS})


def _shown(q: dict) -> dict:
    return {k: q[k] for k in ("id", "files", "parts", "without", "project")}


def requests() -> list[dict]:
    """The agents' requests that wait for the user, the oldest first: [{id, files: [{path, name, used, kind, copy, leaves}], parts, without,
    project}]. used: where each file is used; kind: "inserted" or "component"; copy: for a component, whether the assembly keeps a copy
    of the file ("other": another one, "same", "none", "some": not for all the components); leaves: whether a component's file goes to the recycle bin; parts: the inserted parts that
    would have no shape without them; project: the name of the one they go into, when it is known."""
    with _MU:
        return [_shown(q) for q in sorted(_open.values(), key=lambda q: q["asked_at"]) if q["agent"]]


def answer(id: str, choice: str) -> None:
    """The user's answer to a question. ValueError when it is gone, or cannot be answered so."""
    with _MU:
        q = _open.get(id)
        if q is None:
            raise ValueError("this question is not open any more: do it again")
        if choice not in ANSWERS or (choice == "without" and not q["without"]):
            raise ValueError('the answer is "upload", "without" (where it is offered) or "refuse"')
        if q["agent"]:
            _refused.difference_update(q["keys"])
        if choice == "upload":
            shares.keep_inserted(q["keys"])
        elif q["agent"] and choice == "refuse":
            _refused.update(q["keys"])
        left = q["out"] | (set(q["keys"]) if choice == "without" else set())
        if choice != "refuse" and left:  # (with what the request was to leave out already)
            _without.pop(q["request"], None)
            _without[q["request"]] = frozenset(left)
            while len(_without) > MAX_WITHOUT:
                del _without[next(iter(_without))]
        del _open[id]
        REVISION[0] += 1


def reset() -> None:
    """As when openswx starts."""
    with _MU:
        _open.clear()
        _without.clear()
        _refused.clear()
        _told.clear()
        REVISION[0] += 1
