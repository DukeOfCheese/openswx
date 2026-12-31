"""Asking the user before a file goes into a document that others get.

Where the shape of an inserted part is stored (a part on its way into the Cloud, Insert Part in a cloud part) or a component's file
from outside the assembly's own folder, or outside the Local folders, goes along (an assembly on its way into the Cloud), a file that
the user did not give on this computer (`shares.gave`) is asked about first: `check` ends the command with the
question (`session.Asks`), before anything was done. The user answers it in the openswx window (`answer`), whoever made
the request, and the command is run again.

When an agent asks for something of this computer to go into the Cloud, the user is asked first, whatever they chose before:
`check` is told what goes (`going`) and puts it into the same question.

- "upload" is remembered for each file, the inserted part that names it and the part it goes into (`shares.whose`), or the
  assembly that has it, so it is not asked about again.
- "without" is for the next time the same request is made (`begin`): the files are left out then, whatever comes of it.
- "refuse" is what an agent hears when it asks for the same again: the same files, as they were, in the same way to the same place.
- For what an agent wants to take into the Cloud, "upload" and "without" also allow that request once: the same command, to the same
  place, with nothing more that goes or leaves this computer than was listed, and all of it as it was then (`stamp`). "refuse" is for the
  same files, unchanged, going in the same way (a copy, a move) to the same place, whichever command asks: another folder, or the folder
  they are in, is a new question.
- While such a request of an agent runs (`takes`, also when it asks), no agent changes or writes anything, or signs in or out (`refused`): what was
  looked at for the question is what is sent, also where the request lets others work meanwhile. The user is never held up.
- An answer is for one server and account, which the question names. The request sends to that one only (`token_for`), also when the user signs in to another one meanwhile.
- What an agent renamed or moved in the Cloud since openswx started (`touched`) is said when it wants to delete it.

An agent's command that changes who can get at something in the Cloud, or deletes something there, is asked about in the same way, each
time (`access`): the question says who gets or loses what, or what goes, and where, as the server has it, and a yes is for exactly that.

An answer is for what the question listed. What a file is used for is in `core/inserted.py` (`taken`) and
`files/asmmove.py` (`files_to_ask`). What the user was shown and agreed to in another way is not asked about (`tell`, `told`)."""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
import threading
import time
import unicodedata
import uuid

from openswx.system import shareask, shares
from openswx.system.agentfiles import INTO

NEEDS = "inserted_files"
ANSWERS = ("upload", "without", "refuse")
MAX_REQUESTS = 5  # agents' requests waiting for the user, and questions of the user's own that are kept
MAX_LISTED = 2000  # files in one question (what is left is asked next)
MAX_FOR_AGENTS = 200  # of these, named to an agent
MAX_WITHOUT = 50  # requests that may go on without files and were not made again yet
PLACES = ("root", "key", "to_root", "to_key", "project", "path", "name", "image")  # arguments that say what a request is about

_MU = threading.RLock()
_open: dict[str, dict] = {}  # id -> the question
_without: dict[tuple, frozenset] = {}  # request -> keys of the files that it goes on without
_refused: set[str] = set()  # keys that an agent does not get
_allowed: dict[tuple, dict] = {}  # request of an agent -> what the user lets go into the Cloud (`going`)
_no: list[dict] = []  # what the user does not want there (the lists as asked about, see `_same_list`)
_answered: dict[tuple, str] = {}  # request -> the last question about it that the user answered
_into_cloud: set[int] = set()  # the threads that run an agent's request that takes something into the Cloud (command lock)
_writing: dict[int, str] = {}  # those that run a command of an agent that changes or writes something, and its name (command lock)
_before: dict[tuple, dict] = {}  # (server, key of something in the Cloud) -> what it was called, or where it was, before an agent changed that (`touched`)
_told: dict[tuple, dict] = {}  # request -> what its answer showed (`tell`)
_now = threading.local()  # .request: the request being run; .out: the keys of the files it goes on without; .allowed: from _allowed;
#                           .along: {inserted file that goes along: how it is} (`along`); .passed: whether it goes on because of .allowed;
#                           .server, .who: the address of the server and the id of the account that it is for, once that is looked at (`going`)
REVISION = [0]  # goes up whenever the list of requests changes


def begin(command: str, agent: bool, document: str | None, args) -> None:
    """A request starts: `command`, for an agent or the user, with `document` (its open_id) active. What the user said to
    leave out of it is left out of this one, and forgotten."""
    named = any(args.get(k) is not None for k in ("root", "key"))  # (it says itself what it is for)
    _now.request = (command, agent, None if named else document, tuple(
        str(args.get(k)) for k in PLACES if (command, k) != ("collab_enable", "name")))  # (there it is only a title)
    with _MU:
        _now.out = _without.pop(_now.request, frozenset())
        _now.allowed = _allowed.pop(_now.request, None)
        _now.answered = _answered.get(_now.request)
    _now.along, _now.passed, _now.server = {}, False, None


def done(undone: bool = False) -> None:
    """The request is over. undone: it failed, and the open document is as it was: a yes to a file for that document still counts."""
    _into_cloud.discard(threading.get_ident())
    _writing.pop(threading.get_ident(), None)
    allowed = getattr(_now, "allowed", None)
    with _MU:
        if undone and allowed is not None and allowed["kind"] == "add" and not _newer():
            _allowed[_now.request] = allowed
    _now.request, _now.out, _now.allowed, _now.along, _now.passed, _now.server = None, frozenset(), None, {}, False, None


def _newer() -> bool:
    """Whether the user answered a question about the request being run since it began: then that counts (called with _MU held)."""
    return _answered.get(_now.request) != getattr(_now, "answered", None)


# what brings the content of a file into a document (undo and redo: that an earlier command had read)
_BRINGS = frozenset({*INTO, "insert_part", "mirror_part", "update_inserted_part", "undo", "redo"})


# what changes which server or account is signed in to (not commands that change something, by their own word)
ACCOUNT = frozenset({"collab_sign_in", "collab_sign_out"})


def takes(command: str, args) -> bool:
    """Whether `command` takes something of this computer into the Cloud."""
    return command == "collab_enable" or (command in ("files_copy", "files_move") and args.get("to_root") == "cloud" and args.get("root") != "cloud")


def refused(command: str, args, doc) -> str | None:
    """Why the agent's `command`, which changes or writes something or is of ACCOUNT, has to wait (None: it does not; command lock held). doc: the
    document it is for. This is where agents are kept from what is on its way into the Cloud, whoever sent it."""
    me = threading.get_ident()
    if _into_cloud - {me}:
        return f"{command}: a request to the Cloud is running: try again in a moment"
    if command in _BRINGS:
        from openswx.collab import commands_collab
        if commands_collab.being_shared(doc):
            return f"{command}: {doc.name} is being shared: try again in a moment"
    if takes(command, args) and (other := next((n for t, n in _writing.items() if t != me), None)):
        return f"{command}: {other} of an agent is still running: try again in a moment"
    return None


def enter(command: str, args) -> None:
    """The agent's `command`, which changes or writes something or is of ACCOUNT, runs now, until `done` (command lock held)."""
    _writing[threading.get_ident()] = command
    if takes(command, args):
        _into_cloud.add(threading.get_ident())


def out() -> frozenset:
    """The keys of the files that the request being run goes on without."""
    return getattr(_now, "out", None) or frozenset()


def again() -> None:
    """The request being run ends with something else to answer: what it goes on without, and what the user allowed, still count when
    it is made again."""
    request, allowed = getattr(_now, "request", None), getattr(_now, "allowed", None)
    with _MU:
        if request is None or _newer():
            return
        if out():
            _without[request] = out()
        if allowed is not None:
            _allowed[request] = allowed


def stamp(path, doc=None, on_screen: bool = True) -> tuple[str | None, str | None]:
    """What tells whether something is still as it was (`_same`): (what it holds, where it is open; the time and size of its file).
    doc: it, open; else with on_screen the open document whose file is `path`. A document with changes that its file does not have is
    not known by its file."""
    from openswx import session as S
    from openswx.core import sources
    holds = None
    with S.APP.lock:
        if doc is None and on_screen and path:
            doc = sources.open_from(S.APP.documents, str(path), None)
        if doc is not None:
            holds = hashlib.sha256(sources.content_of(doc).encode("utf-8", "surrogatepass")).hexdigest()
            if sources.edited(doc):
                return holds, None
    try:
        st = os.stat(path)
        return holds, f"{st.st_mtime_ns} {st.st_size}"
    except (OSError, TypeError, ValueError):
        return holds, None if holds else "none"


def _same(key: str, a: tuple, b: tuple) -> bool:
    """Whether what goes of the file `key` is the same with the stamps `a` and `b`. Of an open part goes what it holds; of an assembly
    without unsaved changes its file. So that decides where both know it, and the other where only that is known to both: opening or
    closing a file changes nothing."""
    for i in (1, 0) if key.endswith(".oswasm") else (0, 1):
        if a[i] is not None and b[i] is not None:
            return a[i] == b[i]
    return False


def _within(a: dict, b: dict) -> bool:
    """Whether all of the list `a` is in `b`, as it is there."""
    return all(k in b and _same(k, b[k], how) for k, how in a.items())


def _same_list(a: dict | None, b: dict | None) -> bool:
    """Whether `a` and `b` (`going`) are about the same files as they are, going there in the same way."""
    if a is None or b is None:
        return a is b
    return all(a[k] == b[k] for k in ("kind", "at", "who", "target", "along")) and len(a["ids"]) == len(b["ids"]) and _within(a["ids"], b["ids"])


def _is_no(no: dict, goes: dict) -> bool:
    """Whether the user's no to `no` is one to `goes`."""
    if goes.get("no") is not None:
        return (no["at"], no["who"], no.get("no")) == (goes["at"], goes["who"], goes["no"])
    return _same_list(no, goes)


def _same_question(a: dict | None, b: dict | None) -> bool:
    """Whether `a` and `b` also read the same."""
    return _same_list(a, b) and (a is None or {**a, "ids": None} == {**b, "ids": None})


def _key(path) -> str:
    return os.path.normcase(str(path))


def elsewhere(url: str | None = None) -> None:
    """DocumentError when the request being run is for another server than `url`, or another server or account than the one signed in to now."""
    at = getattr(_now, "server", None)
    if at is not None and (sign_in()[:2] != (at, _now.who) or (url is not None and url.rstrip("/") != at)):
        from openswx.core.document import DocumentError
        raise DocumentError(f"openswx was signed in to another server or with another account while this ran, so nothing more was sent (it was for {_address(at)}): do it again")


def token_for(url: str) -> str | None:
    """The session token to send something to the server `url` with (auth.token_for). DocumentError when the request being run is for
    another server, or the user signed in to another one since it was looked at."""
    from openswx.collab import auth
    elsewhere(url)
    token = auth.token_for(url)
    elsewhere(url)  # (the token is of the sign-in that was looked at)
    return token


def _address(server: str) -> str:
    """The address of a server as plain text to show: the host that is really asked (no name before an @, other letters than a to z as
    they are looked up), and of a long one its end, which says whose it is."""
    import httpx
    try:
        u = httpx.URL(server)
        host = u.netloc.decode("ascii")
    except (httpx.InvalidURL, UnicodeError):
        return shareask.shown(server)
    host = host if len(host) <= shareask.MAX_NAME else "..." + host[3 - shareask.MAX_NAME:]
    return f"{u.scheme}://{shareask.shown(host)}" + (shareask.shown(u.path) if u.path != "/" else "")


def going(kind: str, name: str, files, *, target: str, into: str | None = None, folder: bool = False, leaving=(),
          org: str | None = None, library: bool = False, notes=(), server: str | None = None, user: dict | None = None) -> dict | None:
    """What an agent's request would take into the Cloud, for `check`; None for the user's own. kind: "copy", "move" or "share" (into a
    project), or "add" (to the open cloud document called `into`); name: of what was asked for, a folder or not; files: (path or
    None, name) of each document or file that goes, with its content's `stamp` as a third where that is not what `path` has; target:
    the key of the place, in the organisation called `org`, a library or not, with the `notes` that tell it from others (`place_in`), on `server` (its address; None: the one signed in to), which is then the only one that
    the request may send to; user: the account that an open document is connected with (else the one signed in); leaving: the files that go to
    the recycle bin."""
    from openswx import session as S
    if not S.by_agent():
        return None
    from openswx.collab import auth
    now, signed_in, _ = auth.signed_in()
    at, user = (server or now or "").rstrip("/"), user or signed_in or {}
    if kind != "add":  # (an open document has its own connection)
        elsewhere(at)
        _now.server, _now.who = at, str(user.get("id") or "")
    rows, ids, met = [], {}, {}
    for path, label, *how in files:
        label = shareask.shown(label)
        met[label] = met.get(label, 0) + 1
        ids[_key(path) if path else f"copy {met[label]} {label}"] = how[0] if how else stamp(path, on_screen=kind != "add")
        rows.append({"path": _shown_path(path) if path else "", "name": label})
    if not rows and not leaving and not folder:
        return None
    return {"kind": kind, "name": shareask.shown(name), "into": shareask.shown(into) if into else None, "folder": folder, "count": len(rows),
            "org": shareask.shown(str(org)) if org else None, "server": _address(at), "at": at, "files": rows[:MAX_LISTED], "leaving": [_shown_path(p) for p in leaving],
            "library": library, **_as(user, notes), "target": str(target), "ids": ids, "leaves": frozenset(map(_key, leaving)), "along": {}}


def _reads(name) -> str:
    """How a name reads: two that differ only in case, spaces or the form of their letters look the same in a question."""
    return " ".join(unicodedata.normalize("NFKC", unicodedata.normalize("NFKC", shareask.shown(str(name or ""))).casefold()).split())


def _some(rows: list[str]) -> str:
    return "; ".join(rows[:3]) + (f"; and {len(rows) - 3} more" if len(rows) > 3 else "")


def _projects_called(orgs: list, name, org_id: str | None, but: str | None = None) -> list[str]:
    """The projects that read as `name`, without the one with the id `but`: their ids, and where they are when not in `org_id`."""
    return [f"id {shareask.shown(str(p.get('id')))}" + (f", in the organisation with the id {shareask.shown(str(o.get('id')))}" if o.get("id") != org_id else "")
            for o in orgs for p in o.get("projects") or [] if isinstance(p, dict) and p.get("id") != but and _reads(p.get("name")) == _reads(name)]


def namesakes(orgs: list, org_id: str, project_id: str | None = None, fresh: bool = True, *, members: int | None = None, copy: str | None = None) -> list[str]:
    """What tells an organisation and a project of it from others that the user can see (`orgs`, with their projects) and that read the
    same, as notes for a question: by their ids, not by names. fresh: False when
    the server should have said now what `orgs` are, and did not; members: how many the organisation has, when known; copy: the name that a copy of the project gets."""
    mine = next((o for o in orgs if o.get("id") == org_id), None)
    if mine is None:
        return []

    def said(o, n=None):
        role = f", your role is {o['role']}" if o.get("role") in ("owner", "admin", "member") else ""
        return f"id {shareask.shown(str(o.get('id')))}{role}" + (f", {n} member{'s' if n != 1 else ''}" if n else "")
    out = []
    if others := [said(o) for o in orgs if o.get("id") != org_id and _reads(o.get("name")) == _reads(mine.get("name"))]:
        many = len(others) > 1
        out.append(f"{'Other organisations of yours have' if many else 'Another organisation of yours has'} the same name. "
                   f"This one: {said(mine, members)}. The other{'s' if many else ''}: {_some(others)}.")
    project = next((p for p in mine.get("projects") or [] if isinstance(p, dict) and p.get("id") == project_id), None)
    if project is not None and (others := _projects_called(orgs, project.get("name"), org_id, project_id)):
        many = len(others) > 1
        out.append(f"{'Other projects you can see have' if many else 'Another project you can see has'} the same name. "
                   f"This one: id {shareask.shown(str(project_id))}. The other{'s' if many else ''}: {_some(others)}.")
    if copy is not None and (others := _projects_called(orgs, copy, org_id)):
        out.append(f"You can already see {'projects' if len(others) > 1 else 'a project'} with the name of the copy: {_some(others)}.")
    if not fresh or any(o.get("unavailable") for o in orgs):
        out.append("Not every organisation could be checked for the same name.")
    return out


def place_in(orgs: list, project_id: str | None, fresh: bool = True) -> dict:
    """What a question says of the project files go into, for `going`: {org, library, notes}; {} when it is not in `orgs`."""
    for o in orgs:
        for p in o.get("projects") or []:
            if isinstance(p, dict) and p.get("id") == project_id:
                return {"org": o.get("name"), "library": p.get("kind") == "library", "notes": namesakes(orgs, o.get("id"), project_id, fresh)}
    return {}


def _shown_path(path) -> str:
    """`path` to show, each name of it as plain text."""
    return "".join(x if x in "/\\" else shareask.shown(x) for x in re.split(r"([/\\])", str(path)) if x)


def along(path: str, how) -> None:
    """The request being run looked at `path`, a file inserted in a part that may go into the Cloud: how it is now (None: not there).
    DocumentError when the request was allowed with the file as it was before."""
    seen, key = getattr(_now, "along", None), _key(path)
    if seen is None:
        return
    seen[key] = repr(how)
    was = _now.allowed["along"].get(key) if getattr(_now, "passed", False) else None
    if was is not None and was != seen[key]:
        _changed(path)


def _changed(path):
    from openswx.core.document import DocumentError
    raise DocumentError(f"{shareask.shown(os.path.basename(str(path)))} changed after it was allowed, so it was not sent: do it again to send it as it is now")


def still(path, doc=None) -> None:
    """DocumentError when `path` (open as `doc`), which is read now to go into the Cloud, is not as it was when the user allowed that.
    Others may work while a request waits for the server."""
    if getattr(_now, "passed", False) and _now.allowed["kind"] != "add":
        was = _now.allowed["ids"].get(_key(path))
        if was is not None and not _same(_key(path), was, stamp(path, doc)):
            _changed(path)


def saved(path, doc) -> None:
    """The request being run saved `doc`, which was as the user allowed it (`still`): what it holds now counts as that."""
    if getattr(_now, "passed", False) and _key(path) in (ids := _now.allowed["ids"]):
        _now.allowed = {**_now.allowed, "ids": {**ids, _key(path): stamp(path, doc)}}


def sign_in() -> tuple[str, str, str | None]:
    """Who is signed in where: (the server's address, the account's id, its token)."""
    from openswx.collab import auth
    server, user, token = auth.signed_in()
    return (server or "").rstrip("/"), str((user or {}).get("id") or ""), token


def whole(text: str) -> str:
    """`text` as shareask.shown shows it, all of it: of an address the end counts too."""
    n = shareask.MAX_NAME
    return "".join(shareask.shown(text[i:i + n]) for i in range(0, len(text), n))


def letters(address: str, what: str) -> list[str]:
    """A note when an email address has letters that can look like others."""
    return [] if address.isascii() else [f"{what} has letters other than a to z."]


def _as(user: dict, notes) -> dict:
    """What a question says of the account `user` that it is done as, with its `notes`: {account, who (its id), notes}."""
    id_, email = str(user.get("id") or ""), str(user.get("email") or "")
    if email:
        said = f"Signed in as {whole(email)}"
    else:
        said = f"Signed in as {shareask.shown(str(user.get('name') or 'an account without a name'))} (id {shareask.shown(id_)}, no email address)" if id_ else "Not signed in"
    return {"account": said, "who": id_, "notes": [*notes, *letters(email, "The address of the account you are signed in with")]}


def access(command: str, who: tuple, *, title: str, name: str, facts: list[tuple[str, str]], notes: list[str], same: tuple, now: tuple = (),
           always_no: bool = False) -> None:
    """Before an agent's `command` changes who can get at something in the Cloud, or deletes something there: go on when the user allowed exactly that, else end the
    command with the question. Nothing for the user's own request. who: `sign_in`, from before anything was looked up. title and name:
    what it does, and to whom or what; facts: (label, text) of all that is sent, by the names the server has for it, as they are shown;
    notes: what follows from it. same: what is sent, which with the server and the account is what the request is known by; now: what else the
    question is about (names, the role someone has): when that has changed, it is asked again. always_no: a no counts also then."""
    from openswx import session as S
    from openswx.core.document import DocumentError
    from openswx.system import jobs
    if not S.by_agent():
        return
    from openswx.collab import auth
    server, user, token = auth.signed_in()
    if ((server or "").rstrip("/"), str((user or {}).get("id") or ""), token) != who:
        raise DocumentError("the sign-in to the collaboration server changed while this ran, so nothing was done: do it again")
    goes = {"kind": "access", "name": name, "into": None, "folder": False, "count": 0, "org": None, "library": False, "server": _address(who[0]), "at": who[0],
            "files": [], "leaving": [], "target": repr((command, same, now)), "no": repr((command, same)) if always_no else None, "ids": {}, "leaves": frozenset(), "along": {},
            "title": title, "facts": [{"label": a, "text": b} for a, b in [*facts, ("Server", _address(who[0]))]], **_as(user or {}, notes)}
    if _nobody_looks() or jobs.running():
        raise S.CommandError(f"Nothing was done: {_goes_said(goes, None)}. Run this command on its own, not in a batch, a macro or a job: the user is asked then")
    with _MU:  # (known by what it sends, not by how that was written)
        _now.request = (command, True, None, (*who[:2], *same))
        allowed = _allowed.pop(_now.request, None)
        _now.allowed = allowed if allowed is not None and allowed["target"] == goes["target"] else None
        _now.answered = _answered.get(_now.request)
    _now.server, _now.who = who[:2]
    check([], without=False, goes=goes)


def unsent(exc: BaseException | None) -> BaseException | None:
    """The error under `exc` that says that there was no connection to send a request on (None: there is none)."""
    import httpx
    while exc is not None and not isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)):
        exc = exc.__cause__
    return exc


@contextlib.contextmanager
def sending():
    """Around the one request that does what the user allowed, as the account that it was allowed for: when it did not get out, their yes still counts."""
    elsewhere()
    try:
        yield
    except Exception as exc:
        if unsent(exc) is not None:
            again()
        raise


def _place(goes: dict) -> tuple:
    return goes["kind"], goes["at"], goes["who"], goes["target"], goes["folder"], goes["library"]


def _is_allowed(goes: dict) -> bool:
    """Whether the user let the request being run take that along, as it is now, and no more. (An inserted file that was not looked at
    before can only be named by one that was, and is as it was.)"""
    a = getattr(_now, "allowed", None)
    return a is not None and _place(a) == _place(goes) \
        and _within(goes["ids"], a["ids"]) and goes["leaves"] <= a["leaves"] and all(a["along"].get(k, how) == how for k, how in goes["along"].items())


def _together(before: dict | None, goes: dict) -> dict:
    """What is allowed once the user says yes to `goes`, after they said yes to `before` for the same request and that was not done yet."""
    if before is None or _place(before) != _place(goes):
        return goes
    return {**goes, "ids": {**before["ids"], **goes["ids"]}, "leaves": goes["leaves"] | before["leaves"],
            "along": {**before["along"], **goes["along"]}}


def _goes_said(goes: dict, project: str | None) -> str:
    """What would happen, as an agent is told."""
    if goes["kind"] == "access":
        return ". ".join([f"this would {goes['title']} ({'; '.join(f'{f['label']}: {f['text']}' for f in goes['facts'])})", *(n.rstrip(".") for n in goes["notes"]), goes["account"],
                          "The user has to allow that first"])
    what = f"the folder {goes['name']}" if goes["folder"] else goes["name"]
    more = goes["count"] - (0 if goes["folder"] else 1)
    what += f" ({more} file{'s' if more != 1 else ''})" if goes["folder"] else f" and {more} more" if more > 0 else ""
    lib = goes["library"]
    where = (f"the {'library' if lib else 'project'} {project}" + (f" of {goes['org']}" if goes["org"] else "") if project else "a library" if lib else "the Cloud") \
        + (", which every member of the organisation can open," if lib else "")
    if goes["into"]:
        where = f"the cloud document {goes['into']}" + (f" in {where}" if lib else "")
    gone = f", and {len(goes['leaving'])} local file{'s' if len(goes['leaving']) != 1 else ''} to the recycle bin" if goes["leaving"] else ""
    return f"{what} would go into {where} at {goes['server']}, for everyone who can open it there{gone}. {''.join(f'{n} ' for n in goes['notes'])}{goes['account']}. The user has to allow that first"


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


def check(uses: list[dict], *, without: bool, project: str | None = None, goes: dict | None = None) -> None:
    """Go on when each of the files `uses` (core/inserted.py: `taken`; asmmove.files_to_ask) has an answer, and the user allowed what an
    agent wants to take into the Cloud (`goes`, from `going`); otherwise end the command with the question, which is about both.
    without: whether the command can do its work without the files `uses`. project: the name of the one they go into."""
    from openswx import session as S
    request, left = getattr(_now, "request", None), out()
    if goes is not None:
        goes = {**goes, "along": dict(getattr(_now, "along", None) or {})}
    project = shareask.shown(project) if isinstance(project, str) else None
    with _MU:
        uses = [u for u in uses if not (without and u["key"] in left)][:MAX_LISTED]
        if not uses and (goes is None or _is_allowed(goes)):
            _now.passed = getattr(_now, "passed", False) or goes is not None  # (a later look at the files alone changes nothing about what goes)
            return
        files, without = _listed(uses), without and bool(uses)
        names = _words([f["name"] for f in files])
        agent = S.by_agent()
        if goes is not None and any(_is_no(no, goes) for no in _no):
            raise S.CommandError(f"the user refused: they do not want {f'an agent to {goes['title']}: {goes['name']}' if goes['kind'] == 'access' else f'{goes['name']} in the Cloud'}. "
                                 f"Do not ask for it again")
        shapes = all(f["kind"] == "inserted" for f in files)  # (else component files, which go as documents)
        if agent and any(u["key"] in _refused for u in uses):
            raise S.CommandError(f"the user refused: they do not want {f'the shape of {names} stored in this part' if shapes else f'{names} in the Cloud'}. "
                                 f"Do not ask for it again")
        where = f"the project {project}" if project else "the part" if shapes else "the Cloud"
        said = (f"Nothing was done: {f'the shape of {names} would be stored in' if shapes else f'{names} would go into'} {where} "
                f"for everyone who {'opens the part' if shapes else 'can open it there'}, and the user has not chosen {'this file' if len(files) == 1 else 'these files'} on this computer")
        if goes is not None:
            said = f"Nothing was done: {_goes_said(goes, project)}" + (f". They have not chosen {names} on this computer" if files else "")
        if _nobody_looks():
            raise S.CommandError(f"{said}. Run this command on its own, not in a batch or a macro: the user is asked then")
        if agent and not S.served():
            raise S.CommandError(f"{said}. {S.A_SCRIPT}")
        keys = tuple(sorted(u["key"] for u in uses))
        same = [q for q in _open.values() if q["request"] == request and q["agent"] == agent]
        asked = next((q for q in same if (q["keys"], q["without"], q["project"], q["out"], q["files"]) == (keys, without, project, left, files)
                      and _same_question(q["goes"], goes)), None)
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
                     "request": request, "out": left, "project": project, "goes": goes,
                     "parts": list(dict.fromkeys(u["part"] for u in uses if u.get("kind") != "component")), "asked_at": time.time()}
            _open[asked["id"]] = asked
            REVISION[0] += agent
    if agent:
        again()  # (nothing was done: what the user said before this question still counts, also when the agent asks again before the answer)
        raise S.Asks(f"{said}. {shareask._where('do this in their own openswx window')}", {
            "needs": NEEDS, "waiting_for": "user", "project": project, "files": [
                {k: v for k, v in f.items() if k != "path"} for f in files[:MAX_FOR_AGENTS]],
            **({"goes": {**_public(goes), "files": [f["name"] for f in goes["files"][:MAX_FOR_AGENTS]],
                         "leaving": [os.path.basename(p) for p in goes["leaving"][:MAX_FOR_AGENTS]]}} if goes else {}),
            **({"more": len(files) - MAX_FOR_AGENTS} if len(files) > MAX_FOR_AGENTS else {})})
    raise S.Asks(f"{said}.", {**_shown(asked), "needs": NEEDS})


def _public(goes: dict) -> dict:
    return {k: v for k, v in goes.items() if k not in ("at", "who", "no", "target", "ids", "leaves", "along")}


def _shown(q: dict) -> dict:
    return {**{k: q[k] for k in ("id", "parts", "without", "project")}, "files": [{**f, "path": _shown_path(f["path"])} for f in q["files"]], **({"goes": _public(q["goes"])} if q["goes"] else {})}


def requests() -> list[dict]:
    """The agents' requests that wait for the user, the oldest first: [{id, files: [{path, name, used, kind, copy, leaves}], parts, without,
    project}]. used: where each file is used; kind: "inserted" or "component"; copy: for a component, whether the assembly keeps a copy
    of the file ("other": another one, "same", "none", "some": not for all the components); leaves: whether a component's file goes to the recycle bin; parts: the inserted parts that
    would have no shape without them; project: the name of the one they go into, when it is known; goes: what the agent wants to take into
    the Cloud, when it is about that: {kind, name, into, org, library, notes, server, account, folder, count, files: [{path, name}], leaving: [path]} (see `going`); or, when it wants to change who can
    get at something there or to delete something, {kind: "access", title, name, server, account, facts: [{label, text}], notes: [text], ...} (see `access`)."""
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
            _answered.pop(q["request"], None)
            _answered[q["request"]] = id
            while len(_answered) > MAX_WITHOUT:
                del _answered[next(iter(_answered))]
            before = _allowed.pop(q["request"], None)
            if choice == "refuse":
                _without.pop(q["request"], None)
            if (goes := q["goes"]) is not None:
                if choice == "refuse":
                    _no.append(goes)
                else:
                    _allowed[q["request"]] = _together(before, goes)
                    while len(_allowed) > MAX_WITHOUT:
                        del _allowed[next(iter(_allowed))]
        if choice == "upload":
            shares.keep_inserted(q["keys"])
        elif q["agent"] and choice == "refuse" and q["goes"] is None:  # (else the list as a whole: `_no`)
            _refused.update(q["keys"])
        left = q["out"] | (set(q["keys"]) if choice == "without" else set())
        if choice != "refuse" and left:  # (with what the request was to leave out already)
            _without.pop(q["request"], None)
            _without[q["request"]] = frozenset(left)
            while len(_without) > MAX_WITHOUT:
                del _without[next(iter(_without))]
        del _open[id]
        REVISION[0] += 1


def touched(server: str, key: str, **was) -> None:
    """An agent renamed or moved `key` in the Cloud, or may have: what it was before, name=, or folder= (the id of the folder, its name)."""
    with _MU:
        before = _before.setdefault((server, key), {})
        for k, v in was.items():
            before.setdefault(k, v)


def was_touched(server: str, top: tuple, inside: list[tuple]) -> list[str]:
    """Notes on what an agent renamed or moved of `top` and of what is `inside` it, each (key, name, id of the folder it is in)."""
    out = []
    with _MU:
        for rows, one in (([top], True), (inside, False)):
            had = [(name, up, _before.get((server, key), {})) for key, name, up in rows]
            named = [("this" if one else shareask.shown(n), f"from {shareask.shown(b['name'])}") for n, _, b in had if b.get("name", n) != n]
            moved = [("this" if one else shareask.shown(n), f"from the folder {shareask.shown(b['folder'][1])}" if b["folder"][1] else "from the top of the project")
                     for n, up, b in had if "folder" in b and b["folder"][0] != up]
            for did, some in (("renamed", named), ("moved", moved)):
                out += [f"An agent {did} {len(some)} things in it."] if len(some) > 3 else [f"An agent {did} {what} {was}." for what, was in some]
    return out


def into_document(command: str, args, doc) -> None:
    """Before an agent's `command` puts the content of a file of this computer into the open document `doc`: when that is a cloud
    document, the user is asked, and `args` then has the path that was asked about. (Insert Part asks where it reads its file,
    core/inserted.py.)"""
    from openswx import session as S
    from openswx.system.agentfiles import INTO
    client = getattr(doc, "_collab", None)
    if command not in INTO or getattr(client, "closed", True):
        return
    file = args.get(INTO[command])
    if command == "add_decal" and isinstance(file, str) and file.startswith("data:"):
        return  # (the picture itself)
    if command == "insert_library_feature":
        from openswx.commands.more.library import feature_file
        path = feature_file(file)
    else:
        path = os.path.abspath(file) if isinstance(file, (str, os.PathLike)) and str(file) else ""
    if not os.path.isfile(path):
        raise S.CommandError(f"{command}: no file {shareask.shown(os.path.basename(path) or str(file))}")
    args[INTO[command]] = path = str(path)
    check([], without=False, project=client.meta.get("project_name"), goes=adding(doc, _with_others(path)))


def _with_others(path: str) -> list[str]:
    """The file `path` and those that are read with it (the files of a STEP file, of the inserted parts in a library feature)."""
    from openswx.core import inserted
    files = [path]
    for f in files:  # (it grows)
        files += [x for _, _, inner in inserted._names_in(f) if (x := shares.ordinary(inner)) not in files]
    return files


def adding(doc, files) -> dict | None:
    """`going`, for the content of `files` that is to be stored in the open cloud document `doc`."""
    from openswx.files.cloud import cached_orgs
    client = doc._collab
    from openswx.collab import auth
    user, mine = auth.user() or {}, str(client.you.get("user_id") or (client.want or "").partition(".")[0])
    if user.get("id") != mine or (auth.server() or "").rstrip("/") != client.server.rstrip("/"):  # (it was opened as someone else)
        user = {"id": mine, "name": client.you.get("name")}
    place = place_in(cached_orgs(client.server), client.meta.get("project_id")) or {"notes": ["openswx does not know who can open this project."]}
    return going("add", os.path.basename(files[0]), [(os.path.abspath(f), os.path.basename(f)) for f in files],
                 target=f"doc:{client.doc_id}", into=doc.name, server=client.server, user=user, **place)


def reset() -> None:
    """As when openswx starts."""
    with _MU:
        _open.clear()
        _without.clear()
        _refused.clear()
        _allowed.clear()
        _no.clear()
        _told.clear()
        _before.clear()
        _answered.clear()
        REVISION[0] += 1
