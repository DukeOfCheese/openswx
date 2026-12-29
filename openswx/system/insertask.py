"""Asking the user before the shape of a file goes into a document that others get.

Where the shape of an inserted part is stored (a part on its way into the Cloud, Insert Part in a cloud part), a file that
the user did not give on this computer (`shares.gave_inserted`) is asked about first: `check` ends the command with the
question (`session.Asks`), before anything was done. The user answers it in the openswx window (`answer`), whoever made
the request, and the command is run again.

- "upload" is remembered for each file, the inserted part that names it and the part it goes into (`shares.whose`), so it
  is not asked about again.
- "without" is for the next time the same request is made (`begin`): the files are left out then, whatever comes of it.
- "refuse" is what an agent hears when it asks for the same again.

An answer is for what the question listed. What a file is used for is in `core/inserted.py` (`taken`)."""

from __future__ import annotations

import threading
import time
import uuid

from openswx.system import shareask, shares

NEEDS = "inserted_files"
ANSWERS = ("upload", "without", "refuse")
MAX_REQUESTS = 5  # agents' requests waiting for the user, and questions of the user's own that are kept
MAX_LISTED = 200  # files in one question (what is left is asked next)
MAX_WITHOUT = 50  # requests that may go on without files and were not made again yet
PLACES = ("root", "key", "to_root", "to_key", "project", "path", "name")  # arguments that say what a request is about

_MU = threading.RLock()
_open: dict[str, dict] = {}  # id -> the question
_without: dict[tuple, frozenset] = {}  # request -> keys of the files that it goes on without
_refused: set[str] = set()  # keys that an agent does not get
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


def _listed(uses: list[dict]) -> list[dict]:
    files: dict[str, dict] = {}
    for u in uses:
        f = files.setdefault(u["path"], {"path": u["path"], "name": u["name"], "used": []})
        if u["used"] not in f["used"]:
            f["used"].append(u["used"])
    return list(files.values())


def _words(names: list[str]) -> str:
    return ", ".join(names[:3]) + (f" and {len(names) - 3} more" if len(names) > 3 else "")


def check(uses: list[dict], *, without: bool, project: str | None = None) -> None:
    """Go on when each of the files `uses` (core/inserted.py: `taken`) has an answer; otherwise end the command with the
    question. without: whether the command can do its work without them. project: the name of the one they go into."""
    from openswx import session as S
    request, out = getattr(_now, "request", None), getattr(_now, "out", frozenset())
    project = shareask.shown(project) if isinstance(project, str) else None
    with _MU:
        uses = [u for u in uses if not (without and u["key"] in out)][:MAX_LISTED]
        if not uses:
            return
        files = _listed(uses)
        names = _words([f["name"] for f in files])
        agent = S.by_agent()
        if agent and any(u["key"] in _refused for u in uses):
            raise S.CommandError(f"the user refused: they do not want the shape of {names} stored in this part. Do not ask for it "
                                 f"again")
        said = (f"Nothing was done: the shape of {names} would be stored in {f'the project {project}' if project else 'the part'} "
                f"for everyone who opens the part, and the user has not chosen {'this file' if len(files) == 1 else 'these files'} on this computer")
        if getattr(S._TL, "in_batch", False) or getattr(S._TL, "macro_depth", None) is not None:
            raise S.CommandError(f"{said}. Run this command on its own, not in a batch or a macro: the user is asked then")
        if agent and not S.served():
            raise S.CommandError(f"{said}. {S.A_SCRIPT}")
        keys = tuple(sorted(u["key"] for u in uses))
        same = [q for q in _open.values() if q["request"] == request and q["agent"] == agent]
        asked = next((q for q in same if (q["keys"], q["without"], q["project"], q["out"]) == (keys, without, project, out)), None)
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
                     "request": request, "out": out, "project": project,
                     "parts": list(dict.fromkeys(u["part"] for u in uses)), "asked_at": time.time()}
            _open[asked["id"]] = asked
            REVISION[0] += agent
    if agent:
        raise S.Asks(f"{said}. {shareask._where('do this in their own openswx window')}", {
            "needs": NEEDS, "waiting_for": "user", "project": project, "files": [{"name": f["name"], "used": f["used"]} for f in files]})
    raise S.Asks(f"{said}.", {**_shown(asked), "needs": NEEDS})


def _shown(q: dict) -> dict:
    return {k: q[k] for k in ("id", "files", "parts", "without", "project")}


def requests() -> list[dict]:
    """The agents' requests that wait for the user, the oldest first: [{id, files: [{path, name, used}], parts, without,
    project}]. used: where each file is used; parts: the inserted parts that would have no shape without them; project: the
    name of the one they go into, when it is known."""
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
        out = q["out"] | (set(q["keys"]) if choice == "without" else set())
        if choice != "refuse" and out:  # (with what the request was to leave out already)
            _without.pop(q["request"], None)
            _without[q["request"]] = frozenset(out)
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
        REVISION[0] += 1
