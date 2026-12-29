"""Asking the user before a file that names parts on a network share has them read.

Looking at a path on a share makes the computer connect to that server and sign in (see `shares`). So the commands that
open a file look through it first (`opening(...).about(path)`): the shares it names that are neither its own nor allowed
are listed, without contacting any of them, and nothing is opened until the user has said what to do with each.

- The user's own request returns the question, and is made again with the answer (`network_shares`).
- An agent that names a path on such a share itself waits for the user in the same way (`about_paths`).
- An agent's request returns at once too, and leaves a request that the openswx page shows (`requests`). Only the user
  answers it (`answer`); the agent then makes its request again. The answer is for that file as it was then.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from openswx.system import shares

MAX_SHARES = 20  # in one question (what is left is asked next)
MAX_EXAMPLES = 3
MAX_NAME = 80  # characters of a file name in a question
MAX_PATHS = 10  # that an agent names, in one question (what is left is asked next)
MAX_PATH = 1000  # characters of each: the user sees all of it
MAX_REQUESTS = 5  # agents' requests waiting for the user
ANSWERS = ("once", "always", "skip")
NEEDS = "network_shares"

_LOG = logging.getLogger("openswx")
_now = threading.local()  # .ask: the _Ask of the command running on this thread
_MU = threading.RLock()
_open: dict[str, dict] = {}  # file -> the request about it that waits for the user
_approved: dict[tuple, dict] = {}  # (file, its content's hash) -> {share: "once" | "skip"} answered to a request
# What the user refused holds until they allow it, also when the share comes into use meanwhile (`_stands`). Each is kept
# with whether the share was always allowed at that time: when it is allowed for good later, the refusal ends.
_refused: dict[tuple, dict] = {}  # (file, its content's hash) -> {share of the refused request: that}
_paths_ok: set[tuple] = set()  # (access, path as text) that an agent named and the user allowed once
_paths_no: dict[tuple, bool] = {}  # ("read" or "write", path as `_same` writes it) -> that
_once: dict[tuple, set] = {}  # (file, its content's hash) -> the shares the user allowed when opening it (while it is open)
_windows = [0]  # pages the user has open that show requests
REVISION = [0]  # goes up whenever the list of requests changes


# ------------------------------------------------------------------------------------------ what a file names


class _Scan:
    """The shares on which a file names others, nested files included. No share is looked at unless it is allowed."""

    def __init__(self, top: Path, answers: dict, keep: bool, left_out=()):
        self.top, self.answers, self.keep = top, answers, keep  # (keep: the user's: "always" is remembered as it is met)
        self.left_out = left_out  # shares to ask about although they may be used
        self.refused: str | None = None  # what the user refused of it, when an agent asks
        self.asked: dict[str, dict[str, str]] = {}  # share -> {file: its name to show}
        self.seen: set[str] = set()
        self.trees: dict[str, dict] = {}  # what `assembly_tree` said of a .sldasm, for the open that follows

    def met(self, stored, owner, known: bool = True) -> bool:
        """Whether the path `stored` may be looked at, by an answer too; if not, its share is one to ask about."""
        share = shares.share_of(stored)
        if not self.keep and share is not None and _path_refused("read", str(stored)):
            self.refused = f"the user refused to let an agent read {shown(_last(str(stored)))} on {share}"
            return False
        if share not in self.left_out and shares.may_read(stored, owner, known=known):
            return True
        if not shares.can_ask(share):
            return False
        answer = self.answers.get(share)
        if answer in ("once", "always"):
            if answer == "always" and self.keep:
                shares.allow_always(share)
                _allowed_again(share)
            elif self.keep:
                shares.answered(share)
            shares.allow_now(share)
            return True
        if answer != "skip":
            name = str(stored).replace("\\", "/")
            self.asked.setdefault(share, {})[name.lower()] = shown(name.rsplit("/", 1)[-1])
        return False

    def file(self, p: Path) -> None:
        """Look through the file `p`, which may be looked at. One that cannot be read says so when it is opened."""
        try:
            key = os.path.normcase(os.path.abspath(p))
            if key in self.seen or not p.is_file():
                return
            self.seen.add(key)
            if not self.keep and (why := _file_refused(p)):
                self.refused = why
                return
            read = {".oswprt": self._native, ".oswasm": self._native, ".oswdrw": self._drawing, ".sldasm": self._sldasm,
                    ".slddrw": self._slddrw}.get(p.suffix.lower())
            if read is not None:
                read(p)
        except Exception:  # noqa: BLE001 - whatever is wrong with the file: the open that follows reports it
            _LOG.debug("not looked through: %s", p, exc_info=True)

    def _native(self, p: Path) -> None:
        raw = p.read_bytes()
        if p.suffix.lower() == ".oswasm" or b"insert_part" in raw:
            self.document(json.loads(raw.decode("utf-8")), p.parent)

    def document(self, content, folder: Path, components: bool = True) -> None:
        """Look through a part's or an assembly's dictionary; the files it names are taken from `folder`. components:
        whether the components' own files are read; if not, their copies in the assembly are all that counts."""
        from openswx.core.assembly import component_file
        todo = [content]
        while todo and self.refused is None:
            d = todo.pop()
            if not isinstance(d, dict):
                continue
            for f in d.get("features") if isinstance(d.get("features"), list) else ():
                path = f["params"].get("path") if isinstance(f, dict) and f.get("type") == "insert_part" and \
                    isinstance(f.get("params"), dict) and "stored_shape" not in f else None  # (stored: no file is read)
                if isinstance(path, str) and path and self.met(path, self.top):
                    self.file(Path(shares.ordinary(path)))
            for c in d.get("components") if isinstance(d.get("components"), list) else ():
                file = component_file(c, folder) if components else None
                if file is not None and self.met(file, folder):
                    self.file(file)
                if isinstance(c, dict):
                    todo.append(c.get("part"))  # (shown when the file is not there)

    def _drawing(self, p: Path) -> None:
        ref = Path(shares.ordinary(json.loads(p.read_text(encoding="utf-8"))["model"]))
        if self.met(ref, p.parent):
            self.file(ref if ref.is_absolute() else p.parent / ref)

    def _sldasm(self, p: Path) -> None:
        from openswx.exchange.sldprt import assembly_tree
        while True:
            tree = assembly_tree(str(p))
            more = [c["named"] for c in [*tree["components"], *(s for s in tree["subassemblies"] if s["cuts"])]
                    if not c["suppressed"] and not c["path"] and c["not_looked_at"]]
            if not any([self.met(stored, p, known=False) for stored in more]):  # (each of them, to ask about all)
                break  # (else: allowed now, and what is there can name others)
        self.trees[os.path.normcase(os.path.abspath(p))] = tree

    def _slddrw(self, p: Path) -> None:
        from openswx.exchange.sw_drawing import find_model, read_drawing
        for stored in read_drawing(str(p))["models"]:
            model = find_model(str(p), [stored])
            if model is None and not shares.may_read(shares.ordinary(stored), p, known=False) and \
                    self.met(shares.ordinary(stored), p, known=False):
                model = find_model(str(p), [stored])
            if model is not None:
                self.file(model)
                return


def shown(name: str) -> str:
    """A file's name from a document as plain text to show: one line, nothing that changes how it reads, not long."""
    s = "".join(ch if ch.isprintable() else "?" for ch in name)
    return s if len(s) <= MAX_NAME else s[:MAX_NAME - 3] + "..."


def _listed(asked: dict) -> list[dict]:
    return [{"share": share, "files": len(names), "examples": list(names.values())[:MAX_EXAMPLES]}
            for share, names in list(asked.items())[:MAX_SHARES]]


def checked(network_shares) -> dict:
    """The user's answer {share: "once" | "always" | "skip"}, its shares as `shares.share_of` writes them."""
    if network_shares is None:
        return {}
    if not isinstance(network_shares, dict) or len(network_shares) > 200:
        raise ValueError('network_shares must be an object of share: "once", "always" or "skip"')
    out = {}
    for name, answer in network_shares.items():
        share = shares.share_of(name)
        if share is None or not shares.can_ask(share):
            raise ValueError(f"{shown(str(name))!r} is not a network share")
        if answer not in ANSWERS:
            raise ValueError('the answer for a network share is "once", "always" or "skip"')
        out[share] = answer
    return out


# ------------------------------------------------------------------------------------ around a command that opens


@contextmanager
def opening(network_shares=None):
    """Around a command that opens a file: `with opening(network_shares) as ask:`, then `ask.about(path)` before
    anything changes. What is allowed for this open holds inside, and for the documents made there."""
    outer = getattr(_now, "ask", None)
    if outer is not None:  # (opened by a command that looked through the file already)
        yield outer
        return
    with shares.allowing(()):  # (what is allowed inside ends with it)
        _now.ask = _Ask(checked(network_shares))
        try:
            yield _now.ask
        finally:
            _now.ask = None


def left_out(share: str) -> bool:
    """Whether the user, asked by the command running on this thread, chose to open the file without those on `share`."""
    ask = getattr(_now, "ask", None)
    return ask is not None and ask.answers.get(share) == "skip"


def tree_of(path) -> dict | None:
    """The component tree of the .sldasm `path`, when the command running on this thread has read it already."""
    ask = getattr(_now, "ask", None)
    return None if ask is None else ask.trees.pop(os.path.normcase(os.path.abspath(path)), None)


class _Ask:
    def __init__(self, answers: dict):
        self.answers, self.done, self.trees = answers, False, {}

    def about(self, path, was=None, look=None, title: str | None = None) -> dict | None:
        """The question to return instead of opening the file `path`, or None: go on. `was`: the document open from
        that file, if any; what the user allowed for it still holds while the file is as it was. look(scan): what to
        look through instead of the file; `title`: how to call it."""
        from openswx import session as S
        if self.done:
            return None
        self.done = True
        path = Path(path)
        look = look or (lambda scan: scan.file(path))
        agent = S.by_agent()
        if agent and shares.share_of(path) is not None:  # (its own share, for this document only: nothing is remembered)
            shares.allow_now(*shares.shares_of(path))
        if was is not None:
            for share in _once.get(identity(path), ()) if _once else ():
                shares.allow_now(share)
        if getattr(S._TL, "preview", False) or (agent and S.agent_workspace() is not None):
            return None  # (a workspace: no answer would let an agent read a file outside it)
        inner = getattr(S._TL, "macro_depth", None) is not None or getattr(S._TL, "in_batch", False)
        given = {} if agent else getattr(S._TL, "answers", {})  # (what a script of the user's said at its start)
        if not agent:
            if inner and self.answers:
                raise S.DocumentError("network shares are answered for when the user opens the file, not in a macro or a batch")
            if inner and not given:  # (a macro or a batch goes on whatever is returned: it opens the file without them)
                return None
            self.answers = {**given, **self.answers}
            scan = _Scan(path, self.answers, keep=True)
            look(scan)
            self.trees = scan.trees
            _drop(path)  # (the user deals with this file now)
            if scan.asked and not inner:
                return {"needs": NEEDS, "shares": _listed(scan.asked), "path": str(path)}
            allowed = {s for s, a in self.answers.items() if a == "once"} & shares.allowed_now()
            if allowed:
                with _MU:
                    _once.setdefault(identity(path), set()).update(allowed)
            return None
        who = identity(path)  # (before it is looked through: a file that changes meanwhile is not the one asked about)
        why = _file_refused(path, who)
        scan = _Scan(path, {}, keep=False)
        if why is None:
            look(scan)
        answers = dict(_approved.get(who, {}))
        in_use = {s for s, a in answers.items() if a == "skip" and shares.may_read(s + "\\x")}
        if in_use and why is None:  # (the file would now be opened with what the user wanted left out: ask again)
            again = _Scan(path, {}, keep=False, left_out=in_use)
            look(again)
            if again.asked:
                scan, answers = again, {}
        if why or scan.refused:
            raise S.DocumentError(f"{why or scan.refused}, so {shown(title or path.name)} was not opened. {_FINAL}")
        if scan.asked:
            if answers:
                scan = _Scan(path, answers, keep=False)
                look(scan)
                if scan.refused:
                    raise S.DocumentError(f"{scan.refused}, so {shown(title or path.name)} was not opened. {_FINAL}")
            if scan.asked:
                out = _request(path, who, scan.asked, title or path.name)
                if inner:
                    raise S.DocumentError(out["message"])
                return out
        self.trees = scan.trees
        return None


# ------------------------------------------------------------------------------------------- agents' requests


def file_key(path) -> str:
    try:
        return os.path.normcase(Path(path).resolve())
    except (OSError, RuntimeError, ValueError):
        return os.path.normcase(os.path.abspath(path))


def identity(path) -> tuple[str, str]:
    """A file as it is now: (its path, the hash of its content)."""
    h = hashlib.sha256()
    try:
        with open(path, "rb") as fh:
            while piece := fh.read(1 << 20):
                h.update(piece)
    except OSError:
        return file_key(path), ""
    return file_key(path), h.hexdigest()


_FINAL = "Do not ask for it again and do not work around it"


def _stands(kept: dict, key, share: str) -> bool:
    """Whether the refusal kept[key] about a path or a file on `share` still counts: until the user allows the share for
    good after it. (An answer that allows the path or the file itself takes the refusal away.)"""
    if key not in kept:
        return False
    if not shares.always(share):
        kept[key] = False
    elif not kept[key]:
        del kept[key]
        return False
    return True


def _allowed_again(share: str) -> None:
    """The user has just allowed `share` for good: what they refused about it before ends."""
    with _MU:
        for kept in _refused.values():
            kept.pop(share, None)
        for key in [k for k in _paths_no if shares.share_of(k[1]) == share]:
            del _paths_no[key]


def _file_refused(path, who: tuple | None = None) -> str | None:
    """What the user refused about the file `path` as it is now, or None."""
    with _MU:
        if not any(_refused.values()):
            return None
        kept = _refused.get(who or identity(path), {})
        on = [s for s in list(kept) if _stands(kept, s, s)]
    return f"the user refused to let {shown(Path(path).name)} use files on {_names(on)}" if on else None


def _path_refused(access: str, text: str) -> bool:
    share, path = shares.share_of(text), _same(text)
    with _MU:
        return any(_stands(_paths_no, (use, path), share) for use in access.split(" and "))


def _names(asked) -> str:
    names = list(asked)
    return ", ".join(names[:3]) + (f" and {len(names) - 3} more" if len(names) > 3 else "")


def _request(path: Path, who: tuple, asked: dict, title: str) -> dict:
    """An agent's open needs `asked`: the result that says so, with the user asked unless they have been already."""
    from openswx import session as S
    title = shown(title)
    if not S.served():
        raise S.DocumentError(f"{title} was not opened: it uses files on {_names(asked)}, which have not been allowed. "
                              f"{S.A_SCRIPT}")
    with _MU:
        listed = _listed(asked)
        old = _open.get(who[0])
        if old is None or old["who"] != who or [s["share"] for s in old["shares"]] != [s["share"] for s in listed]:
            if old is None and len(_open) >= MAX_REQUESTS:
                raise S.DocumentError(f"{title} was not opened: it uses files on {_names(asked)}, and the user already has "
                                      f"{len(_open)} questions about network shares to answer in openswx. Ask them to "
                                      f"answer those, then call this again")
            _open[who[0]] = {"id": uuid.uuid4().hex, "who": who, "asked_by": "agent", "path": str(path), "file": title,
                             "shares": listed, "asked_at": time.time()}
            REVISION[0] += 1
    return {"needs": NEEDS, "waiting_for": "user", "shares": listed,
            "message": f"{title} was not opened: it uses files on {_names(asked)}, which the user has not allowed. "
                       f"{_where('open this file in their own openswx window and choose Always allow')}"}


def _where(otherwise: str) -> str:
    asked = ("The user has been asked in the openswx window" if _windows[0] else
             f"This openswx has no window open, so the user has not seen the question: tell them. They can {otherwise}, "
             f"which counts here too")
    return f"{asked}. Only the user can answer: do not work around it. Once they have, call the same command again."


# ------------------------------------------------------------------------------ paths an agent names itself

# Arguments that are words for people to read, or values a document keeps: never a path that is looked at.
WORDS = frozenset({"text", "note", "notes", "description", "reply", "message", "comment", "label", "title", "expression", "value"})


def _named(command: str, arguments, local: bool = False) -> list[tuple[str, str]]:
    """[(access, text)] of the arguments of `command` that are written as a network or device path. Only the text is
    looked at, wherever in the arguments it stands, so that a command nobody thought of is not left out. local: of all
    other texts instead, which can be files on this computer."""
    from openswx import session as S
    from openswx.system import agentfiles
    found, todo = [], [(command, None, dict(arguments))]
    if command == "save_part" and not local:  # (writes the open document's own file, and an assembly those of the parts changed)
        doc = S.APP.documents.get(S.APP.active)
        parts = [x for x in list(S.APP.documents.values()) if x is not doc and getattr(x, "dirty", False)]
        for x in ([] if arguments.get("path") else [doc]) + (parts if getattr(doc, "kind", "part") == "assembly" else []):
            own = getattr(x, "path", None)
            if own and shares.share_of(own) is not None:
                found.append(("write", str(own)))
    vault = False
    while todo:
        cmd, arg, v = todo.pop(0)
        if arg is None and not vault and not local and cmd != "pdm_set_vault" and S.COMMANDS.get(cmd, {}).get("category") == "pdm":
            from openswx.commands.more.pdm import vault_folder
            vault, folder = True, vault_folder()  # (set before openswx was started, maybe)
            if shares.share_of(folder) is not None:
                found.append((agentfiles.access("pdm_set_vault", "path"), folder))
        if isinstance(v, dict):
            inner = (v.get("args") or {}) if isinstance(v.get("name"), str) and v["name"] in S.COMMANDS else None
            if cmd in ("batch", "start_job") and isinstance(inner, dict):  # (each command it would run, as if alone)
                todo.append((v["name"], None, inner))
            else:
                todo += [(cmd, k if arg is None else arg, x) for k, x in v.items() if k not in WORDS]
        elif isinstance(v, (list, tuple)):
            todo += [(cmd, arg, x) for x in v]
        elif isinstance(v, (str, os.PathLike)) and (shares.share_of(v) is None) == local:
            v = os.fspath(v)
            if not (arg in ("source", "a", "b") and v in S.APP.documents):  # (an open document's name)
                found.append((agentfiles.access(cmd, arg), v))
    return found


def about_paths(command: str, arguments) -> dict | None:
    """The answer to give an agent instead of running `command`, when it names a path on a network share that the user
    has neither used nor allowed: the user is asked first. None: go on."""
    from openswx import session as S
    need: dict[tuple, str] = {}
    if not S.by_agent() or S.workspace() is not None:  # (a workspace: what is outside it is refused, not asked about)
        return None
    if command == "allowed_network_shares":  # (names shares, and is the user's)
        return None
    if command in ("batch", "start_job") and S.not_for_agents(command, arguments):
        return None  # (the command says that it is refused)
    refused = None
    for access, text in _named(command, arguments):
        share = shares.share_of(text)
        if not shares.can_ask(share) or len(text) > MAX_PATH:
            raise S.CommandError(f"{command}: {shown(text)!r} is not a path openswx follows for an agent: its form, its "
                                 f"length or its server's name is not an ordinary one. Ask the user to do this in the openswx window")
        if _path_refused(access, text):
            refused = f"the user refused to let an agent {access} {shown(_last(text))} on {share}"
        if not shares.may_read(text):
            need.setdefault((access, _norm(text)), text)
    if any(_refused.values()):  # (the files on this computer that it would read)
        for access, text in _named(command, arguments, local=True):
            if "read" in access and 0 < len(text) <= MAX_PATH and text.isprintable():
                refused = refused or _file_refused(text)
    if refused:
        raise S.CommandError(f"{refused}, so {command} was not run. {_FINAL}")
    left = dict([(k, t) for k, t in need.items() if k not in _paths_ok][:MAX_PATHS])
    if not left:
        return None
    names = list(dict.fromkeys(shown(_last(t)) for t in left.values()))
    title, how = names[0] + (f" and {len(names) - 1} more" if len(names) > 1 else ""), sorted({a for a, _ in left})
    access = how[0] if len(how) == 1 else "read and write"
    asked: dict[str, dict] = {}
    for text in left.values():
        asked.setdefault(shares.share_of(text), {})[_norm(text)] = shown(_last(text))
    said = f"{command} was not run: it would {access} {title} on {_names(asked)}, which the user has not allowed"
    if not S.served():
        raise S.CommandError(said)  # (the command wrapper adds what a script can do)
    who = ("a path", tuple(sorted(left)))
    with _MU:
        if repr(who) not in _open:
            if len(_open) >= MAX_REQUESTS:
                raise S.CommandError(f"{said}, and they already have {len(_open)} questions about network shares to answer in "
                                     f"openswx. Ask them to answer those, then call this again")
            paths = [{"access": a, "path": "".join(ch if ch.isprintable() else "?" for ch in t)} for (a, _), t in left.items()]
            _open[repr(who)] = {"id": uuid.uuid4().hex, "who": who, "asked_by": "agent", "access": access,
                                "path": paths[0]["path"], "paths": paths, "file": title,
                                "shares": _listed(asked), "asked_at": time.time()}
            REVISION[0] += 1
    return {"needs": NEEDS, "waiting_for": "user", "shares": _listed(asked), "message":
            f"{said}. {_where('open a file from that share in their own openswx window')}"}


def _norm(text: str) -> str:
    return text.replace("\\", "/").rstrip("/").lower()


def _last(text: str) -> str:
    return text.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]


def _same(text: str) -> str:
    """One way to write the many that name the same file on a share: for what is refused, never for what is allowed."""
    share, out = shares.share_of(text), []
    for part in shares.ordinary(text).replace("\\", "/").lstrip("/").split("/")[1:]:
        part = part.partition(":")[0].strip() if out else part  # (name::$DATA is the file itself)
        if part == "..":
            del out[max(1, len(out) - 1):]
        elif part.rstrip(". "):
            out.append(part.rstrip(". "))
    return "/".join([share, *out[1:]]).lower()


def _answer_paths(who: tuple, answers: dict, refuse: bool) -> None:
    for access, text in who[1]:
        share = shares.share_of(text)
        if refuse or answers[share] == "skip":
            _paths_ok.discard((access, text))
            _paths_no.update({(use, _same(text)): shares.always(share) for use in access.split(" and ")})
        else:
            _paths_ok.add((access, text))
            for use in access.split(" and "):
                _paths_no.pop((use, _same(text)), None)


def at_start(path, needs: dict) -> None:
    """The file openswx was started with needs an answer, and there is no page yet: the page finds the question among
    the requests, and opens the file with the answer."""
    with _MU:
        _open[file_key(path)] = {"id": uuid.uuid4().hex, "who": None, "asked_by": "user", "path": str(path),
                                 "file": shown(Path(path).name), "shares": needs["shares"], "asked_at": time.time()}
        REVISION[0] += 1


def requests() -> list[dict]:
    """The requests that wait for the user, the oldest first."""
    with _MU:
        return [{k: v for k, v in r.items() if k != "who"} for r in sorted(_open.values(), key=lambda r: r["asked_at"])]


def answer(id: str, network_shares=None, refuse: bool = False) -> None:
    """The user's answer to an agent's request. ValueError when it is gone, or a share of it is not answered."""
    answers = checked(network_shares)
    with _MU:
        key = next((k for k, r in _open.items() if r["id"] == id), None)
        if key is None:
            raise ValueError("this request is not open any more: it was answered, or the file has changed since")
        r = _open[key]
        named = {s["share"] for s in r["shares"]}
        path = r["who"] is not None and r["who"][0] == "a path"
        if refuse:
            if path:
                _answer_paths(r["who"], {}, True)
            elif r["who"] is not None:
                _refused.setdefault(r["who"], {}).update({s: shares.always(s) for s in named})
                _approved.pop(r["who"], None)
        elif r["who"] is None:
            raise ValueError("open the file with the answer: this question is not an agent's")
        else:
            if set(answers) != named:
                raise ValueError("give an answer for each share of the request, and for no other")
            used = [s for s, a in answers.items() if a == "skip" and not path and shares.may_read(s + "\\x")]
            if used:
                raise ValueError(f"{_names(used)} is in use by now, so the file cannot be opened without what is there: load "
                                 f"it once, always allow the share, or refuse")
            for share, a in answers.items():
                if a == "always":
                    shares.allow_always(share)
                    _allowed_again(share)
                elif a == "once":
                    shares.answered(share)
            if path:
                _answer_paths(r["who"], answers, False)
            else:
                _refused.pop(r["who"], None)
                _approved.setdefault(r["who"], {}).update({s: "once" if a == "always" else a for s, a in answers.items()})
        del _open[key]
        REVISION[0] += 1


def _drop(path) -> None:
    if not _open:
        return
    with _MU:
        if _open.pop(file_key(path), None) is not None:
            REVISION[0] += 1


def forget(share: str) -> None:
    """What was answered for `share` in this session does not count any more."""
    with _MU:
        for kept in _approved.values():
            kept.pop(share, None)
        for kept in _once.values():
            kept.discard(share)
        for pair in [p for p in _paths_ok if shares.share_of(p[1]) == share]:
            _paths_ok.discard(pair)


def window(change: int) -> None:
    """A page that shows the user the requests was opened (1) or closed (-1)."""
    with _MU:
        _windows[0] += change
