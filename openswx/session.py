"""Application session and the command registry shared by the web UI, the MCP server and tests.

Every command is a plain typed function. Mutating commands run under a lock and bump the
application version so connected UIs refresh live (SSE).
"""
from __future__ import annotations

import contextlib
import functools
import hashlib
import inspect
import json
import math
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Literal

from openswx.system import agentfiles, applog, insertask, jobs, shares
from openswx.core import sources
from openswx.core.document import DocumentError, PartDocument
from openswx.core.features import FeatureError
from openswx.core.sketch import SketchError

SheetSize = Literal["A4", "A3", "A2", "A1", "A0", "A4 portrait", "ANSI A", "ANSI B", "ANSI C", "ANSI D", "ANSI E"]

Vec2 = list[float]
AnnotationUnit = Literal["mm", "cm", "m", "in", "ft"]  # what the number on a drawing annotation is in
Vec3 = list[float]

_TL = threading.local()  # .origin = "ui" for web requests; MCP/tests default to "agent"
NOT_OPEN = "the document this was for is no longer open, so nothing was changed"


def open_id(doc) -> str | None:
    """What identifies `doc` for as long as it is open here: its own from the first time it is asked for, the same
    after a rename, a save or an undo, never another document's (one opened later under the same name has another).
    Not part of the document: nothing of it is saved."""
    return None if doc is None else doc.__dict__.setdefault("_open_id", uuid.uuid4().hex)


def takes_place(doc, was, same: bool = False) -> None:
    """`doc` is now open in the tab of `was`. With `same` (it holds just what `was` held) it stays that document: it
    keeps its open_id, and what is open on it goes on. Else it is another one, that says which ones it `replaced`:
    what only shows the tab (the page's drawing pane) can follow it there; anything else meant for `was` is refused."""
    gone = replaced(was)
    if same:
        doc.__dict__["_open_id"] = open_id(was)
    else:
        gone = [*gone, open_id(was)]
    doc.__dict__["_replaced"] = gone


def replaced(doc) -> list[str]:
    """The open_ids of the documents that were open in the tab of `doc` before it (see takes_place)."""
    return list(doc.__dict__.get("_replaced", ()))


class _Target:
    """The document a request named, while its command runs (see on_document): `key` is what this thread sees as the
    active document meanwhile, None once there is none. `shown` is the document that is active for everyone else."""

    def __init__(self, doc, key, shown):
        self.doc, self.key, self.shown = doc, key, shown


class Application:
    def __init__(self):
        self.lock = threading.RLock()
        self.documents: dict[str, PartDocument] = sources.OpenDocs()
        self._active: str | None = None
        self._used: list[str] = []  # (open_id of the documents that were active, the last one last: see next_active)
        self.version = 0
        self.log: list[dict] = []
        self.logged = 0  # (entries ever added to the log, which keeps only the last 200)
        self.capture_requests: dict[str, dict] = {}
        self._doc_counter = 0
        self.sim_result = None  # (document revision, fea result) of the last simulation_run
        self.thermal_result = None
        self.modal_result = None
        self.buckling_result = None
        self.context: dict | None = None  # editing a part in an assembly's context: names for display, plus "local": the two documents and the component id
        self.macro: list[dict] | None = None  # commands recorded since macro_start (None: not recording)
        self.running: dict[int, tuple] = {}  # thread id -> (command, start time) of the commands in progress

    @property
    def busy(self):
        """(command, start time) of the longest-running command, or None."""
        r = list(self.running.values())
        return min(r, key=lambda e: e[1]) if r else None

    @property
    def active(self) -> str | None:
        """The name of the active document. In a thread that runs a command for a document it named (on_document),
        that document: the commands act on it as on the active one, and no other thread sees a difference."""
        target = getattr(_TL, "target", None)
        return self._active if target is None else target.key

    @active.setter
    def active(self, name: str | None) -> None:
        target = getattr(_TL, "target", None)
        if target is not None:
            target.key = name
            return
        self._active = name
        doc = self.documents.get(name)
        if doc is not None:
            is_open = {open_id(d) for d in self.documents.values()} - {open_id(doc)}
            self._used = [i for i in self._used if i in is_open] + [open_id(doc)]

    def name_of(self, doc) -> str | None:
        """The name `doc` is open under now, or None when it is not open."""
        return None if doc is None else next((n for n, d in self.documents.items() if d is doc), None)

    def find(self, wanted: str) -> Any:
        """The open document whose open_id is `wanted`, or None."""
        return next((d for d in list(self.documents.values()) if d.__dict__.get("_open_id") == wanted), None)

    def next_active(self, at: int = 0) -> str | None:
        """The document to show when the active one has closed: the last one used before it, else the one now beside
        its place `at` in the tabs (None: nothing is open)."""
        names = {open_id(d): n for n, d in self.documents.items()}
        used = next((names[i] for i in reversed(self._used) if i in names), None)
        return used or next(iter(list(self.documents)[max(0, min(at, len(self.documents) - 1)):]), None)

    def discard(self, name: str | None) -> None:
        """Take a document out of the open ones without asking (it was closed, or never came to be). When it was the
        active one, the next one to show is (next_active); otherwise the active one stays."""
        if name not in self.documents:
            return
        at = list(self.documents).index(name)
        del self.documents[name]
        if self.active == name:
            self.active = self.next_active(at)

    @contextlib.contextmanager
    def on_document(self, wanted: str | None):
        """Run the block for the open document whose open_id is `wanted`, whichever is active (None: the active one,
        as ever). Call with `lock` held. The active document stays what it is for everyone else; it only changes
        when the command itself goes to another one (opens the part of a component, say). When the document is
        not open any more, there is no active document in the block: a command that needs one is refused."""
        if wanted is None or getattr(_TL, "target", None) is not None:
            yield
            return
        doc = self.find(wanted)
        target = _TL.target = _Target(doc, self.name_of(doc), self.documents.get(self._active))
        try:
            yield
        finally:
            _TL.target = None
            if self._active not in self.documents:  # (the active one was renamed or closed meanwhile)
                self.active = self.name_of(target.shown) or target.key or self.next_active()
            elif self.documents.get(target.key) is not doc and (doc is None or self.name_of(doc) is not None):
                self.active = target.key  # (the command went to another document)

    def is_throwaway(self, doc) -> bool:
        """The part `active_doc` made on demand, still untouched: no features, no unsaved changes, no file."""
        return (getattr(doc, "_auto", False) and getattr(doc, "kind", "part") == "part" and not doc.features
                and not doc.dirty and not doc.path)

    def drop_throwaway(self) -> None:
        """Close the active document if it is still the untouched part made on demand, so opening or creating
        a document (from the Home page, say) leaves no stray empty Part1 behind."""
        d = self.documents.get(self.active) if self.active else None
        if d is not None and self.is_throwaway(d):
            self.discard(self.active)

    def free_name(self, name: str, doc=None, taken=()) -> str:
        """`name`, or `name (2)`, `name (3)`, ... while another open document than `doc` has it, or it is in `taken`."""
        free, n = name, 1
        while free in taken or self.documents.get(free, doc) is not doc:
            n += 1
            free = f"{name} ({n})"
        return free

    def new_name(self, name: str | None, kind: str) -> str:
        """The name of a new document: the one asked for, or `kind` with the next number when there is none or an open
        document has it."""
        self._doc_counter += 1
        name = name or f"{kind}{self._doc_counter}"
        while name in self.documents:
            self._doc_counter += 1
            name = f"{kind}{self._doc_counter}"
        return name

    def new_document(self, name: str | None = None) -> PartDocument:
        self.drop_throwaway()
        name = self.new_name(name, "Part")
        doc = PartDocument(name)
        doc.dirty = False
        self.documents[name] = doc
        self.active = name
        return doc

    @property
    def active_doc(self):
        if self.active is None or self.active not in self.documents:
            if getattr(_TL, "target", None) is not None:
                raise DocumentError(NOT_OPEN)  # (never a new part, or another document, in its place)
            self.new_document()._auto = True  # (made on demand: dropped by the next new or opened document while untouched)
        d = self.documents[self.active]
        if getattr(d, "kind", "part") == "assembly":
            d.live_docs = self.documents
        return d

    @property
    def doc(self) -> PartDocument:
        d = self.active_doc
        if getattr(d, "kind", "part") != "part":
            raise DocumentError(f"{d.name} is an assembly; activate a part document (activate_document) for part commands")
        return d

    @property
    def asm(self):
        d = self.active_doc
        if getattr(d, "kind", "part") != "assembly":
            raise DocumentError("the active document is not an assembly; use new_assembly or activate_document")
        return d

    def bump(self, command: str, args: dict, ok: bool, message: str = "", origin: str = "agent") -> None:
        self.version += 1
        self.log.append({"t": time.time(), "command": command, "args": _short(args), "ok": ok,
                         "message": message, "origin": origin})
        self.log = self.log[-200:]
        self.logged += 1


APP = Application()
_LOG = applog.setup()


def home_at_start() -> bool:
    """Whether a window that opens now starts on the Home page: show_home is on and nothing but the untouched
    part made on demand is open (or nothing at all yet: the window's first request makes that part). Decided
    when the page is served, so Home is the first thing it paints; a file opened at launch makes this False."""
    from openswx.system import settings
    if not settings.get("show_home"):
        return False
    if not APP.documents:
        return True
    return len(APP.documents) == 1 and APP.is_throwaway(APP.documents.get(APP.active))
COMMANDS: dict[str, dict] = {}
ERRORS = (DocumentError, FeatureError, SketchError, ValueError, KeyError, OSError)


class CommandError(RuntimeError):
    pass


class Asks(CommandError):
    """A command ends with a question for the user, before it did anything: `result` is its answer meanwhile (`needs`)."""

    def __init__(self, message: str, result: dict):
        super().__init__(message)
        self.result = {**result, "message": message}


def by_agent() -> bool:
    """Whether the request being run is an agent's: any that is not known to be the user's own ("ui")."""
    return getattr(_TL, "origin", None) != "ui"


def served() -> bool:
    """Whether the request being run came to openswx from its page, an agent's connection or another program, which gets
    its result back. Not so for a Python script that calls the commands itself."""
    return bool(getattr(_TL, "served", False))


@contextlib.contextmanager
def serving(on: bool = True):
    """Around a command that is run for someone who gets its result (see `served`). on=False: for a script's job."""
    before = served()
    _TL.served = on
    try:
        yield
    finally:
        _TL.served = before


A_SCRIPT = ("If this is a script of your own, call S.run_as_user() at its start (from openswx import session as S): see "
            "docs/scripts.md")


def run_as_user(network_shares: dict | None = None) -> None:
    """For a Python script of your own: from here on, what this thread runs is your own request, not an agent's, so the
    limits for agents do not apply. network_shares: what to do with the files that documents use on network shares you
    have not allowed yet, {r"\\\\server\\share": "once", "always" or "skip"}, as the openswx window would ask you.

    This is no command: nothing sent to openswx can call it, and export_script and a recorded macro, which hold
    commands only, cannot contain it."""
    from openswx.system import shareask
    if served() or getattr(_TL, "depth", 0):
        if by_agent() or network_shares:
            raise CommandError("run_as_user is for a script that you start yourself with Python" if by_agent() else
                               "network shares are answered for when the user opens the file, not in a macro")
        return  # (a macro the user runs is the user's already)
    answers = shareask.checked(network_shares)
    _TL.origin, _TL.answers = "ui", answers


def _said(name: str, result):
    """`result`, unless it is a question about network shares and there is nobody to give it to: a script then hears
    that nothing was opened, instead of going on with the document it had."""
    if served() or not isinstance(result, dict) or result.get("needs") != "network_shares" or name == "pdm_check_out":
        return result  # (pdm_check_out: the file is checked out, and the result says both)
    names = ", ".join(s["share"] for s in result["shares"])
    raise CommandError(f"{name}: {result.get('path')} was not opened: it uses files on {names}, which you have not allowed. "
                       f"Say what to do with each share, e.g. S.run_as_user(network_shares={{r\"{result['shares'][0]['share']}\": "
                       f"\"once\"}}) at the start of the script (\"once\", \"always\" or \"skip\"): see docs/scripts.md")


ONLY_THE_USER = "only the user can answer which network shares a file may use: call it without network_shares"


ACCEPTS = "the user accepts invitations, in their own openswx window: give them the link or the code"
SIGN_IN_METHODS = "only the user adds or removes Google and GitHub sign-in, in their own openswx window: Home, Cloud, Sign-in Methods"


def not_for_agents(name, args=None) -> str | None:
    """Why an agent's batch or start_job may not run command `name` (None: it may, or the request is the user's):
    a command that is not offered to agents (mcp=False), itself or anywhere in the batch or job it would run."""
    if not by_agent() or name not in COMMANDS:
        return None
    if name == "collab_accept_invite":
        return ACCEPTS
    if name in ("collab_link_provider", "collab_unlink_provider"):
        return SIGN_IN_METHODS
    if not COMMANDS[name].get("mcp"):
        return f"{name} is not available to agents: ask the user to do this in the openswx window"
    args = args if isinstance(args, dict) else {}
    if args.get("network_shares") is not None:
        return ONLY_THE_USER
    inner = args.get("commands") if name == "batch" else [args] if name == "start_job" else None
    for c in inner if isinstance(inner, list) else ():
        why = not_for_agents(c.get("name"), c.get("args")) if isinstance(c, dict) else None
        if why is not None:
            return why
    return None


# Command hooks: optional add-ons (live collaboration) that watch the outermost mutating commands. A hook is an
# object with
#     before(name, arguments) -> token    (called with the command lock held, before the command runs; may
#                                          raise to refuse the command)
#     after(token, ok)                    (after it: ok=False when it failed, and then it must not raise)
# and optionally redirect(name, document) -> result or None, which commands such as undo ask first (a hook
# may do them differently for some documents). With no hooks registered nothing here runs.
COMMAND_HOOKS: list = []


def add_command_hook(hook) -> None:
    if hook not in COMMAND_HOOKS:
        COMMAND_HOOKS.append(hook)


def remove_command_hook(hook) -> None:
    if hook in COMMAND_HOOKS:
        COMMAND_HOOKS.remove(hook)


def redirected(name: str, doc) -> Any:
    """What a hook does instead of command `name` on `doc`, or None: run the command as usual."""
    for h in list(COMMAND_HOOKS):
        fn = getattr(h, "redirect", None)
        out = fn(name, doc) if fn is not None else None
        if out is not None:
            return out
    return None


def _hooks_after(tokens: list, ok: bool) -> None:
    for h, tok in reversed(tokens):
        if ok:
            h.after(tok, True)
        else:
            try:
                h.after(tok, False)
            except Exception:  # noqa: BLE001 - the command's own error is the one to report
                _LOG.exception("command hook failed after a failed command")


# View-only mode: a document you may look at but not change. Why, in the words the page's banner shows (and agents
# get when an edit is refused): the cloud part's reasons come from its client (collab/doc.py: DocClient.view_only),
# a local file's from open_part (a newer format, or a file this user cannot write).
VIEW_ONLY_WORDS = {
    "viewer": "You can view this part. Ask a project owner for edit access.",
    "viewer_assembly": "You can view this assembly. Ask a project owner for edit access.",
    "newer_parts": "Contains a part made with a newer openswx: update to edit",
    "newer_format": "Made with a newer openswx: update to edit.",
    "held": "Changes held from another account: Sync issues",
    "read_only_file": "This file is read only on this computer: save a copy to edit it.",
}
# what an agent can do about it (after the banner's words, in a refused command's error)
_VIEW_ONLY_HINTS = {
    "newer_format": " (save_part with a path saves a copy)",
    "read_only_file": " (save_part with a path saves a copy)",
    "held": " (collab_issues lists them; collab_discard_held gives them up and keeps a copy)",
}
# Mutating commands a view-only document still allows: other documents and files, what you look at (the rollback
# bar, the active configuration, display state and alternate position and whether the view is exploded are each
# person's own, never sent (set_exploded refuses clear=True itself); not edit_in_context, whose
# edits would land in the view-only assembly), Save a copy (save_part
# refuses a Save itself), copying out to the libraries, and the collaboration commands (that is how a hold ends).
# batch checks each of its commands. Every other mutating command on a view-only active document is refused before
# it runs, with the reason.
VIEW_ONLY_ALLOWED = frozenset({
    "new_part", "new_assembly", "open_part", "open_component", "save_part", "activate_document", "close_document", "recover_document",
    "discard_recovered", "save_custom_material", "delete_custom_material", "rollback", "activate_configuration",
    "activate_display_state", "show_alternate_position", "set_exploded", "return_to_assembly",
    "save_library_feature",
    "add_part_to_design_library", "delete_library_item", "batch",
})
VIEW_ONLY_REFUSED = frozenset({"collab_restore"})  # (a collab_ command that changes the part: refused like an edit)


def view_only(doc) -> dict | None:
    """Why `doc` is view only ({"reason", "message"}), or None: it can be edited. A cloud part's client says (role,
    the server's read_only, a newer format, held changes); a local document carries what open_part found. The one
    flag the page, the command gate and autosave read."""
    if doc is None:
        return None
    c = getattr(doc, "_collab", None)
    if c is not None and getattr(c, "closed", True) is False:
        return c.view_only()
    vo = getattr(doc, "view_only", None)
    if vo is None and getattr(doc, "newer_format", None):  # (a component's part shown by Edit Part in context)
        return {"reason": "newer_format", "message": VIEW_ONLY_WORDS["newer_format"]}
    return vo


def newer_format(doc) -> bool:
    """Whether `doc` is view only for a newer format: its content's own version says so, or (a cloud part) the
    welcome's format_version does. Save a copy and putting a part in the Cloud then use its original content, never
    this version's reading of it."""
    if getattr(doc, "newer_format", None):
        return True
    vo = view_only(doc)
    return vo is not None and vo.get("reason") == "newer_format"


def view_only_refusal(name: str) -> str | None:
    """Why command `name` may not run on the active document now (None: it may): a mutating command, not one view-only
    mode allows, on a view-only document. Call with APP.lock held."""
    meta = COMMANDS.get(name)
    if meta is None or not meta["mutates"] or name in VIEW_ONLY_ALLOWED:
        return None
    if name.startswith(("collab_", "files_")) and name not in VIEW_ONLY_REFUSED:
        return None
    doc = APP.documents.get(APP.active) if APP.active else None
    vo = view_only(doc)
    if vo is None:
        return None
    return f"{doc.name} is view only: {vo['message']}{_VIEW_ONLY_HINTS.get(vo['reason'], '')}"


def _reason(name: str, exc: BaseException) -> str:
    """What went wrong in command `name`, in words for the person or agent who called it."""
    if isinstance(exc, OSError):
        from openswx.system import safefile
        return safefile.why(exc)
    if isinstance(exc, KeyError) and exc.args and " " not in str(exc.args[0]):  # (a bare key says nothing alone)
        return f"{name}: {exc.args[0]!r} is missing or unknown"
    if isinstance(exc, ERRORS):
        return str(exc)
    return f"{name} failed inside openswx ({type(exc).__name__}: {exc}). Details are in the log"


class _Before:
    """The active document's undo history as it was before a mutating command, to put back if the command fails: a
    failed command must not change the document, use up Redo or leave an Undo step that undoes nothing. The commands
    restore what they know they changed; this catches the rest, from the undo snapshot the command itself took."""

    # these keep what was done before the failure, or put it back themselves
    OWN = frozenset({"batch", "run_macro", "undo", "redo"})

    def __init__(self, name: str):
        doc = APP.documents.get(APP.active) if name not in self.OWN else None
        if doc is not None and getattr(getattr(doc, "_collab", None), "closed", True) is False:
            doc = None  # (a cloud document: its client puts it back, see collab/doc.py: _after_command)
        self.doc, self.let_go = doc, getattr(_TL, "let_go", 0)
        if doc is not None:
            self.undo, self.redo, self.dirty = list(doc._undo), list(doc._redo), doc.dirty
            self.counters = dict(doc.counters) if hasattr(doc, "counters") else None

    def restore(self) -> None:
        doc = self.doc
        if doc is None or not any(d is doc for d in APP.documents.values()):
            return
        if getattr(_TL, "let_go", 0) != self.let_go:
            return  # (it let other commands run meanwhile: what is new may be theirs)
        from openswx.system import snapshots
        known = {id(s) for s in self.undo}
        taken = next((s for s in doc._undo if id(s) not in known), None)  # (the document just before the command)
        if taken is not None:
            if json.dumps(snapshots.unpack(doc.snapshot()), default=str) != json.dumps(snapshots.unpack(taken), default=str):
                doc.restore(taken)
        if self.counters is not None:
            doc.counters = self.counters
        doc._undo[:], doc._redo[:] = self.undo, self.redo
        if not self.dirty:  # (changed without an undo step after all: then it does have unsaved changes)
            doc.dirty = False
            _mark_dirty(doc)


def command(mutates: bool = True, category: str = "general", mcp: bool = True, lock: bool = True):
    """Register a command. lock=False: it runs without the command lock, for queries that read nothing of the
    documents (job_status, cancel_job), so they answer while another command holds the lock."""
    def deco(fn):
        if not lock:
            assert not mutates, "a command that changes documents must take the lock"

            @functools.wraps(fn)
            def free(*args, **kwargs):
                try:
                    if by_agent() and getattr(_TL, "depth", 0) == 0:
                        waiting = check_agent_files(fn.__name__, inspect.signature(fn).bind(*args, **kwargs).arguments)
                        if waiting is not None:
                            return waiting
                    return fn(*args, **kwargs)
                except CommandError:
                    raise
                except Exception as exc:
                    if not isinstance(exc, ERRORS):
                        _LOG.exception("%s crashed", fn.__name__)
                    raise CommandError(_reason(fn.__name__, exc)) from exc
            COMMANDS[fn.__name__] = {"fn": free, "mutates": False, "category": category, "mcp": mcp,
                                     "doc": inspect.getdoc(fn) or ""}
            return free

        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            bound = inspect.signature(fn).bind(*args, **kwargs)
            origin = getattr(_TL, "origin", "agent")
            depth = getattr(_TL, "depth", 0)  # (commands called by commands are not the agent's own requests)
            if by_agent() and bound.arguments.get("network_shares") is not None:
                raise CommandError(f"{fn.__name__}: {ONLY_THE_USER}")
            if by_agent() and depth == 0:
                try:
                    waiting = check_agent_files(fn.__name__, bound.arguments)
                except CommandError as exc:
                    raise exc if served() else CommandError(f"{exc}. {A_SCRIPT}") from None
                if waiting is not None:  # (the user is asked first: nothing was done)
                    return waiting
            if not APP.lock.acquire(timeout=30):  # never hang a client forever behind a stuck command
                busy = getattr(APP, "busy", None)
                raise CommandError(f"openswx is busy with {busy[0] if busy else 'another command'}; try again")
            outer = None if depth == 0 else True  # (a command called by a command is not the outermost)
            watch = None  # a document without unsaved changes: did this command change it? (see _mark_dirty)
            far = None  # the user's parts outside an agent's workspace, before this command of the agent
            users = None  # for a command of the user: how often this thread has let go of the lock
            before = None
            ran = undone = False  # it returned; it failed, and what it changed is put back
            hooked = None  # [(hook, token)] while the hooks wait for this command's outcome
            t0 = time.perf_counter()
            try:  # (all that can fail with the lock held is in here)
                writes = by_agent() and not getattr(_TL, "preview", False) and (
                    mutates or agentfiles.writes(fn.__name__, bound.arguments) or fn.__name__ in insertask.ACCOUNT)
                if writes and (wait := insertask.refused(fn.__name__, bound.arguments, APP.documents.get(APP.active))):
                    raise CommandError(wait)  # (looked at with the lock held: a command may have waited for it behind such a request)
                if outer is None:
                    APP.running[threading.get_ident()] = (fn.__name__, time.time())
                    insertask.begin(fn.__name__, by_agent(), open_id(APP.documents.get(APP.active)), bound.arguments)
                if mutates and outer is None and not getattr(_TL, "preview", False) and \
                        fn.__name__ not in ("recover_document", "discard_recovered", "activate_document", "open_component", "edit_in_context") and \
                        not fn.__name__.startswith("files_"):  # recovery, tab switches and file browsing never edit the current doc
                    watch = APP.documents.get(APP.active)
                    if watch is not None and getattr(getattr(watch, "_collab", None), "closed", True) is False:
                        watch = None  # (a cloud document: the server keeps it, it is never "unsaved")
                    if watch is not None and not watch.dirty and getattr(watch, "_clean", None) is None:
                        watch._clean = _fingerprint(watch)
                if outer is None and not getattr(_TL, "preview", False):
                    from openswx.system import autosave
                    if agent_workspace() is not None:
                        far = autosave.out_of_reach(APP, watch)
                    elif not by_agent():
                        autosave.user_begins()
                        users = getattr(_TL, "let_go", 0)
                t0 = time.perf_counter()
                before = _Before(fn.__name__) if mutates and not getattr(_TL, "preview", False) else None
                _TL.depth = depth + 1
                if writes and outer is None:
                    insertask.enter(fn.__name__, bound.arguments)
                gated = outer is None or depth == getattr(_TL, "macro_depth", None)  # (a macro's own calls too)
                if mutates and gated and not getattr(_TL, "preview", False):
                    refusal = view_only_refusal(fn.__name__)  # (before anything runs: nothing to undo or send)
                    if refusal is not None:
                        raise DocumentError(refusal)
                if mutates and by_agent() and not getattr(_TL, "preview", False):
                    insertask.into_document(fn.__name__, bound.arguments, APP.documents.get(APP.active))
                if COMMAND_HOOKS and mutates and outer is None and not getattr(_TL, "preview", False):
                    hooked = []
                    for h in list(COMMAND_HOOKS):
                        hooked.append((h, h.before(fn.__name__, bound.arguments)))
                result = fn(*bound.args, **bound.kwargs)  # (as bound: the workspace check may have resolved paths)
                ran = True
                if watch is not None:  # (before the hooks: a hook may say the change is kept elsewhere)
                    _mark_dirty(watch)
                    if getattr(watch, "view_only", None) is not None:  # (a view-only file: never saved, never asks)
                        watch.dirty, watch._clean = False, None
                if hooked is not None:
                    done, hooked = hooked, None
                    _hooks_after(done, True)
                before = None  # (it went through)
                asks = isinstance(result, dict) and result.get("needs") in ("network_shares", "part_file")  # (a question: nothing was done)
                if mutates and not asks and not getattr(_TL, "preview", False):
                    # still under the lock: once it is let go another client may switch documents, and this command
                    # would be written into the journal of the wrong one
                    warning = result.get("warning") if isinstance(result, dict) else None  # (in the log: a fallback)
                    APP.bump(fn.__name__, dict(bound.arguments), True, warning if isinstance(warning, str) else "",
                             origin)
                    if depth == 0:
                        _record(fn.__name__, bound.arguments)
                if outer is None and not getattr(_TL, "preview", False) and (mutates or time.perf_counter() - t0 > 1.0):
                    _LOG.info("%s (%s) %.3f s", fn.__name__, origin, time.perf_counter() - t0)
                    _LOG.debug("%s args %s", fn.__name__, _short(dict(bound.arguments)))
            except ERRORS as exc:
                if mutates and not getattr(_TL, "preview", False):
                    APP.bump(fn.__name__, dict(bound.arguments), False, _reason(fn.__name__, exc), origin)
                if outer is None and not getattr(_TL, "preview", False):
                    _LOG.warning("%s (%s) failed after %.3f s: %s", fn.__name__, origin, time.perf_counter() - t0, exc,
                                 exc_info=True)
                raise CommandError(_reason(fn.__name__, exc)) from exc
            except Asks as exc:
                if depth:
                    raise
                return exc.result  # (what the command began is put back below)
            except CommandError:
                raise
            except jobs.Cancelled as exc:
                raise CommandError("cancelled") from exc
            except Exception as exc:  # a defect, not a user error: the traceback is what a bug report needs
                _LOG.exception("%s (%s) crashed after %.3f s", fn.__name__, origin, time.perf_counter() - t0)
                if mutates and not getattr(_TL, "preview", False):
                    APP.bump(fn.__name__, dict(bound.arguments), False, _reason(fn.__name__, exc), origin)
                raise CommandError(_reason(fn.__name__, exc)) from exc  # (never a raw error: the page and agents
                # read CommandError only, and a batch puts the documents back on it)
            finally:
                try:
                    if before is not None:
                        try:
                            before.restore()
                            undone = not ran
                        except Exception:  # noqa: BLE001 - the command's own error is the one to report
                            _LOG.exception("could not put the document back after %s failed", fn.__name__)
                    if hooked:  # (the command failed: hooks hear so, and nothing of it goes anywhere)
                        _hooks_after(hooked, False)
                    if far:
                        autosave.hold_changed(far)
                    if users is not None and users == getattr(_TL, "let_go", 0):
                        autosave.user_done()
                finally:  # (whatever happened: others wait for this)
                    _TL.depth = depth
                    if outer is None:
                        insertask.done(undone)
                        APP.running.pop(threading.get_ident(), None)
                    APP.lock.release()
            if mutates and outer is None and not getattr(_TL, "preview", False):
                from openswx.system import recovery
                recovery.start(APP)  # (autosave thread: started by the first change, see recovery.py)
                autosave.schedule_changed(APP)  # (local autosave, off by default)
            return _said(fn.__name__, result) if depth == 0 else result
        COMMANDS[fn.__name__] = {"fn": wrapper, "mutates": mutates, "category": category, "mcp": mcp,
                                 "doc": inspect.getdoc(fn) or ""}
        return wrapper
    return deco


# Arguments that name files or folders, per command (everything else called `path` is a sketch or curve name).
FILE_ARGS = {
    "open_part": ("path",), "save_part": ("path",), "save_drawing_document": ("path",), "import_file": ("path",),
    "export_file": ("path",), "create_drawing": ("path",), "export_drawing": ("path",), "insert_component": ("source",),
    "replace_component": ("source",), "motion_export": ("path",), "export_bom": ("path",), "import_dxf": ("path",),
    "export_sketch_dxf": ("path",), "export_flat_pattern_dxf": ("path",), "insert_part": ("path",),
    "mirror_part": ("path",), "update_inserted_part": ("path",), "add_part_to_design_library": ("path",), "pack_and_go": ("folder", "zip_file"),
    "pdm_set_vault": ("path",), "pdm_check_in": ("path",), "pdm_check_out": ("dest_dir",),
    "pdm_get_version": ("dest_dir",), "add_decal": ("image",), "export_edrawing": ("path",), "macro_stop": ("path",),
    "run_macro": ("path",), "cam_gcode": ("path",), "inspection_report": ("path",), "electrical_import_wires": ("path",),
    "electrical_formboard": ("path",), "composer_export": ("path",), "save_diagnostic_report": ("path",),
    "export_script": ("path",), "simulation_report": ("path",), "sketch_from_image": ("path",), "add_reference_photo": ("path",), "import_sw_configurations": ("path",), "export_handoff_pack": ("folder",), "build_files": ("folder",), "compare_documents": ("a", "b"),
}


# Commands that name files otherwise than by a path argument, with how to check them against the workspace:
# {name: check(name, workspace, arguments)}, raising CommandError (the files_* commands register theirs).
WORKSPACE_CHECKS: dict[str, Any] = {}


def workspace() -> Path | None:
    """The folder agents are confined to (OPENSWX_WORKSPACE / --workspace), or None: no limit."""
    w = os.environ.get("OPENSWX_WORKSPACE", "").strip()
    return Path(w).resolve() if w else None


def _in_workspace(p, ws: Path) -> Path | None:
    """The file `p` (a relative path is taken from the workspace `ws`), links followed, when it is in the workspace;
    None when it is not. A device path, or one on another network share than the workspace, is never looked at."""
    whole = Path(p) if Path(p).is_absolute() else ws / p
    if shares.share_of(p) == shares.DEVICE or shares.share_of(whole) not in (None, shares.share_of(ws)):
        return None
    target = whole.resolve()
    return target if target == ws or ws in target.parents else None


def _check_workspace(name: str, arguments) -> None:
    """With a workspace set, a command from an agent may only name files inside it. The user's own actions in
    the UI are not limited."""
    ws = workspace()
    if ws is None:
        return
    check = WORKSPACE_CHECKS.get(name)
    if check is not None:  # (a command naming files otherwise than by path: the file tree's root and key)
        check(name, ws, arguments)
        return
    if name.startswith("files_"):  # (a file-tree command that registered no check: refused, not let through)
        raise CommandError(f"{name}: not available to agents while an agent workspace is set (it has no check of "
                           f"which files it touches)")
    for arg in FILE_ARGS.get(name, ()):
        v = arguments.get(arg)
        if not isinstance(v, str) or not v:
            continue
        if arg in ("source", "a", "b") and v in APP.documents:  # (an open document's name, not a file)
            continue
        if arg == "image" and v.startswith("data:"):  # (the picture itself, not a file)
            continue
        target = _in_workspace(v, ws)
        if target is None:
            raise CommandError(f"{name}: {v!r} is outside the agent workspace {str(ws)!r}; agents may only read and "
                               f"write files there (relative paths are taken from it)")
        arguments[arg] = str(target)
    for p in agentfiles.also_written(name, arguments):
        if _in_workspace(p, ws) is None:
            raise CommandError(f"{name}: {p.name!r}, which it writes too, is outside the agent workspace {str(ws)!r}; use another name or folder")


def agent_workspace() -> Path | None:
    """The workspace the request being run is confined to: workspace() for an agent's request, None for the
    user's own (or with no workspace set)."""
    ws = workspace()
    return ws if ws is not None and by_agent() else None


def check_agent_files(name: str, arguments) -> dict | None:
    """Before a command an agent asked for runs: the files it names are in the workspace, if one is set, and those it
    writes have an ending of their format (see agentfiles). Without a workspace the user is asked before a path on a
    network share they have not used or allowed is looked at: then what to return instead of running the command."""
    from openswx.system import shareask
    _check_workspace(name, arguments)
    agentfiles.check_names(name, arguments)
    waiting = shareask.about_paths(name, arguments)
    if waiting is not None:
        return waiting
    agentfiles.check_places(name, arguments)
    return None


def in_reach(path) -> bool:
    """Whether the request being run may open or change the local file `path`: an agent's with a workspace only when it is in
    there, links followed."""
    ws = agent_workspace()
    if ws is None:
        return True
    try:
        return _in_workspace(Path(path).absolute(), ws) is not None  # (relative: as the command would open it)
    except (OSError, RuntimeError, TypeError, ValueError):
        return False


def only_the_user(name: str, what: str) -> None:
    """Inside a command, before it replaces or deletes something of the user's that openswx keeps in a folder of its own:
    refuse it to an agent with a workspace."""
    if agent_workspace() is not None:
        raise CommandError(f"{name}: {what}; ask the user to do it in the openswx window")


def confine(name: str, path, what: str = "file") -> None:
    """Inside a command, for a local file it is about to open or change that no argument names (a Sync issue's
    copy, say): with a workspace set and the request an agent's, refuse it when it is outside the workspace."""
    if not in_reach(path):
        raise CommandError(f"{name}: the {what} {str(path)!r} is outside the agent workspace {str(workspace())!r}; agents "
                           f"may only read and write files there")


# Commands that are about files and the session, not about what the document is: never part of its script.
NO_JOURNAL = {"new_part", "new_assembly", "open_part", "open_component", "edit_in_context", "return_to_assembly", "save_part", "save_drawing_document", "activate_document",
              "close_document", "export_file", "export_bom", "export_drawing", "export_sketch_dxf",
              "export_flat_pattern_dxf", "export_edrawing", "pack_and_go", "motion_export", "undo", "redo",
              "recover_document", "discard_recovered", "save_custom_material", "delete_custom_material",
              "inspection_report", "composer_export", "electrical_formboard", "export_script", "export_handoff_pack",
              "standard_part", "simulation_report"}
# (the vault, macros, collaboration and the file tree: about files and the session, never the document itself)
NO_JOURNAL_PREFIXES = ("pdm_", "macro_", "collab_", "files_")


def in_journal(name: str) -> bool:
    """Whether a command that changes something is a step of how the document was built."""
    return name not in NO_JOURNAL and not name.startswith(NO_JOURNAL_PREFIXES) and name != "run_macro"


def _record(name: str, arguments) -> None:
    """Write a command that went through into the macro being recorded and the document's journal. Never raises: the
    document is changed already, so a step that cannot be written down is logged, not reported as a failed command."""
    try:
        if APP.macro is not None and not name.startswith("macro_"):
            arguments = {k: v for k, v in arguments.items() if k != "network_shares"}  # (an answer for this time)
            APP.macro.append({"command": name, "args": json.loads(json.dumps(dict(arguments), default=str))})
    except Exception:  # noqa: BLE001
        _LOG.exception("%s is not in the macro being recorded", name)
    try:
        _journal(name, arguments)
    except Exception:  # noqa: BLE001
        _LOG.exception("%s could not be written into the document's journal", name)
        doc = APP.documents.get(APP.active)
        if getattr(doc, "journal", None) is not None:
            doc.journal = None  # (as in _journal: with a step missing the script would be incomplete)


def _journal(name: str, arguments) -> None:
    """Record a command in the active document's journal (the script that rebuilds it; see export_script).
    Undo and redo need no entry: the journal is part of the state they put back."""
    if name == "open_part":  # a foreign file opened as a new document: its script starts with the import
        doc = APP.documents.get(APP.active)
        if doc is not None and getattr(doc, "journal", None) == [] and getattr(doc, "features", None):
            doc.journal = [{"command": "import_file", "args": {"path": str(arguments.get("path"))}}]
        return
    if not in_journal(name):
        return
    doc = APP.documents.get(APP.active)
    if doc is None or getattr(doc, "journal", None) is None:
        return
    try:
        arguments = {k: v for k, v in arguments.items() if k != "network_shares"}
        doc.journal.append({"command": name, "args": json.loads(json.dumps(dict(arguments), default=str))})
    except (TypeError, ValueError):
        doc.journal = None  # (an argument that cannot be written down: the script would be incomplete)


def _fingerprint(doc) -> str | None:
    """What tells whether the document changed. Not from its journal, which gets a line for a command that changed nothing
    (Rebuild), too."""
    try:
        content = {k: v for k, v in doc.to_dict().items() if k != "journal"}
        return hashlib.sha256(json.dumps(content, default=str).encode("utf-8")).hexdigest()
    except Exception:  # noqa: BLE001 - a document that cannot be written out is reported when it is saved
        return None


def _mark_dirty(doc) -> None:
    """Commands that set a property (material, units, appearance, ...) do not all flag the document as changed:
    a document that was clean before a mutating command is compared with what it was then. Costs one
    serialisation per command, and only while the document has no unsaved changes."""
    if doc.dirty:
        doc._clean = None
    elif getattr(doc, "_clean", None) is not None and _fingerprint(doc) != doc._clean:
        doc.dirty, doc._clean = True, None


def lock_held() -> bool:
    """Whether this thread holds the command lock (`APP.lock`): work that waits for the network must not run then."""
    return APP.lock._is_owned()  # noqa: SLF001 - RLock has no public test for its owner


def can_unlock() -> bool:
    """Whether `unlocked()` would let go of the command lock here (the outermost command, not a preview), asked
    without letting go of it."""
    return lock_held() and not getattr(_TL, "preview", False) and getattr(_TL, "depth", 0) == 1


@contextlib.contextmanager
def unlocked():
    """Let other commands run during a long computation. Use inside a command, around work on data it has
    already read (the body, the study): the command lock is released for the block and taken back after it,
    so the user can keep rotating, measuring - even editing - while a solver runs. Results must be stored
    after the block, against the revision read before it."""
    if getattr(_TL, "preview", False) or getattr(_TL, "depth", 0) != 1:
        yield  # (inside another command, or a preview on a throw-away copy: keep the lock)
        return
    if not lock_held():
        yield  # (let go of already, by an outer `unlocked`: nothing more to let go)
        return
    _TL.let_go = getattr(_TL, "let_go", 0) + 1  # (others may change the document now: see _Before)
    target = getattr(_TL, "target", None)
    acting = APP.documents.get(target.key) if target is not None else None
    state = APP.lock._release_save()
    try:
        yield
    finally:
        APP.lock._acquire_restore(state)
        if target is not None:  # (others may have renamed or closed documents, or gone to another one)
            target.key, target.shown = APP.name_of(acting), APP.documents.get(APP._active)


def _brief(v) -> str:
    s = json.dumps(v, default=str)
    return s if len(s) <= 60 else s[:57] + "..."


def _is_number(v) -> bool:
    try:
        return math.isfinite(float(v))
    except (TypeError, ValueError):
        return False


def _shape_problem(annotation: str, v) -> str | None:
    """What `v` must be instead, when a point, a list of points or a number is annotated and `v` cannot be one
    (None: it can, or nothing is known). A point may have more coordinates than are used."""
    kind = annotation.replace("'", "").removesuffix(" | None")
    if v is None:
        return None
    many = kind.startswith("list[")
    size = next((k for t, k in (("Vec2", 2), ("Vec3", 3)) if t in kind), None)
    if size is not None:
        # (a name or a description of a point is the command's own business: only coordinates are checked)
        point = lambda p: isinstance(p, (str, dict)) or (  # noqa: E731
            isinstance(p, (list, tuple)) and len(p) >= size and all(_is_number(x) for x in p[:size]))
        what = "[x, y]" if size == 2 else "[x, y, z]"
        if many:
            return None if isinstance(v, (list, tuple)) and all(point(p) for p in v) else f"a list of points {what}"
        return None if point(v) else f"a point {what}"
    if kind in ("list[float]", "list[int]") and not (isinstance(v, (list, tuple)) and all(_is_number(x) for x in v)):
        return "a list of numbers"
    if kind in ("float", "int") and isinstance(v, (list, tuple, dict)):
        return "a number"
    return None


def argument_problem(name: str, args: dict) -> str | None:
    """What is wrong with `args` for command `name` (unknown or missing arguments), in words; None if they
    fit its signature. Checked before the call so a caller never sees the interpreter's own error text."""
    import inspect
    if not isinstance(args, dict):
        return f"bad arguments for {name}: arguments must be an object of name: value"
    fn = COMMANDS[name]["fn"]
    sig = inspect.signature(getattr(fn, "__wrapped__", fn))
    params = sig.parameters
    if any(p.kind == p.VAR_KEYWORD for p in params.values()):
        return None
    unknown = sorted(k for k in args if k not in params)
    missing = [p.name for p in params.values() if p.default is p.empty and p.kind in (p.POSITIONAL_OR_KEYWORD, p.KEYWORD_ONLY)
               and p.name not in args]
    if not unknown and not missing:
        for k, v in args.items():
            wrong = _shape_problem(str(params[k].annotation), v)
            if wrong:
                return f"bad arguments for {name}: {k} must be {wrong}, not {_brief(v)}"
        return None
    parts = []
    if unknown:
        parts.append(f"unknown argument{'s' if len(unknown) > 1 else ''} {', '.join(unknown)}")
    if missing:
        parts.append(f"missing {', '.join(missing)}")
    return f"bad arguments for {name}: {'; '.join(parts)} (it takes {', '.join(params) or 'no arguments'})"


# Commands that name the document they are about (or need none): the one a request was sent for does not matter.
NAMES_ITS_OWN = frozenset({"new_part", "new_assembly", "open_part", "activate_document", "recover_document",
                           "discard_recovered", "list_documents", "collab_open", "job_status", "cancel_job",
                           "pdm_check_out"})


def for_document() -> str | None:
    """The open_id of the document this thread's request named (None: it named none), to hand on to a job."""
    target = getattr(_TL, "target", None)
    return None if target is None else open_id(target.doc) or ""


def call(name: str, args: dict | None = None, origin: str | None = None, document: str | None = None,
         served: bool = True) -> Any:
    """Run a command. document: the open_id of the document it is for (list_documents, get_model), which it then acts
    on whichever is active; when that one is no longer open the command is refused. None: the active document. served: see `serving`."""
    if document is not None and name not in NAMES_ITS_OWN and not name.startswith("files_"):
        if not APP.lock.acquire(timeout=30):
            busy = APP.busy
            raise CommandError(f"openswx is busy with {busy[0] if busy else 'another command'}; try again")
        try:
            with APP.on_document(document):
                return call(name, args, origin, served=served)
        finally:
            APP.lock.release()
    if name not in COMMANDS:
        raise CommandError(f"unknown command {name!r}")
    problem = argument_problem(name, args or {})
    if problem:
        raise CommandError(problem)
    prev = getattr(_TL, "origin", None)
    if not origin:
        return COMMANDS[name]["fn"](**(args or {}))
    _TL.origin = origin
    try:
        with serving(served):
            return COMMANDS[name]["fn"](**(args or {}))
    finally:
        if origin:
            _TL.origin = prev if prev is not None else "agent"


# What a preview may run: commands that make or change a model feature, nothing else. A preview runs whatever it
# is given on a copy of the document, and what it is given can come from someone else (a collaborator's draft):
# no command that reads or writes files, runs code, or opens, saves or closes documents.
FEATURE_CATEGORIES = ("features", "surfaces", "sheet_metal", "weldments", "mold", "bodies")
PREVIEW_EXTRA = ("edit_feature", "redefine_feature", "add_mate", "redefine_mate", "insert_component", "edit_sketch_plane",
                 "sketch_offset", "sketch_mirror", "sketch_linear_pattern", "sketch_circular_pattern",
                 "sketch_convert_entities", "sketch_transform")  # (the other panels the UI previews)


def feature_command(name: str) -> bool:
    """Does `name` make or change a model feature (and nothing else: no files)? What redefine_feature may run."""
    meta = COMMANDS.get(name)
    return (meta is not None and meta["mutates"] and meta["category"] in FEATURE_CATEGORIES and name not in FILE_ARGS
            and not name.startswith("collab_"))


def preview_refusal(name: str, args) -> str | None:
    """Why `name` with `args` may not run as a preview (None: it may)."""
    if not isinstance(name, str) or not isinstance(args, dict):
        return "a preview needs a command name and its arguments"
    if not (feature_command(name) or (name in PREVIEW_EXTRA and name in COMMANDS)):
        return f"{name!r} cannot be previewed (only commands that make or change a feature can)"
    cloud_doc = isinstance(args.get("document_id"), str) and args.get("source") is None  # (from the state cache)
    if name == "insert_component" and args.get("source") not in APP.documents and not cloud_doc:
        return "a component preview takes an open document or a cloud document, not a file"
    if name == "redefine_feature" and not feature_command(str(args.get("command_name"))):
        return f"{args.get('command_name')!r} cannot be previewed (only commands that make or change a feature can)"
    return None


def preview(name: str, args: dict | None = None, wait: bool = True, document: str | None = None) -> dict:
    """Run a command that makes or changes a feature (see preview_refusal) on a throw-away copy of the active
    document and return its mesh. wait=False: give up at once ({"ok": False, "busy": True}) when another command
    is running, instead of waiting for it. document: as in `call`."""
    args = {} if args is None else args
    why = preview_refusal(name, args)
    if why:
        return {"ok": False, "error": why, "refused": True}
    if not APP.lock.acquire(blocking=wait, timeout=30 if wait else -1):
        return {"ok": False, "busy": True, "error": "openswx is busy with another command"}
    try:
        with APP.on_document(document):
            return _preview_locked(name, args)
    except DocumentError as exc:
        return {"ok": False, "error": str(exc)}
    finally:
        APP.lock.release()


class _PreviewCloud:
    """What the preview copy of a cloud assembly keeps of its collaboration client: enough for a cloud component to
    be inserted into the copy from the state cache (its document, server and cache; the lock is never let go in a
    preview, so nothing is fetched), and nothing that syncs (the copy is not a cloud document to the collaboration
    commands: `collab.doc.client_for` gives None for it)."""

    closed = False

    def __init__(self, client):
        self.doc_id, self.server, self.cache = client.doc_id, client.server, client.cache

    def view_only(self) -> None:
        return None  # (the preview copy: the real assembly's view-only gate ran before the preview)


def _preview_locked(name: str, args: dict) -> dict:
    with APP.lock:
        real = APP.active_doc  # (makes a part when the last one was closed meanwhile: so before its name is read)
        key = APP.active
        clone = type(real)(real.name)
        clone.shares_once = real.shares_once
        docs = None
        if getattr(real, "kind", "part") == "assembly":
            clone.live_docs = APP.documents
            if getattr(real, "cloud", False):  # (states never change: their documents are shared, not made again)
                clone._collab = _PreviewCloud(real._collab)
                docs = {c.state_key: c._doc for c in real._all_components()
                        if c.state_key is not None and not c.placeholder and c._doc is not None}
        if "_rb_cache" in real.__dict__:  # (the rebuild picks up at the feature being previewed, not from scratch;
            clone.__dict__["_rb_cache"] = real.__dict__["_rb_cache"]  # entries are keyed by content, copied on read)
        if getattr(real, "kind", "part") == "assembly":
            clone.load_dict(real.to_dict(), docs=docs, from_=real.snapshot().sources)
        else:
            clone.load_dict(real.to_dict())
        APP.documents[key] = clone
        _TL.preview = True
        try:
            call(name, args)
            mesh = clone.mesh()
            mesh["ok"] = True
            return mesh
        except CommandError as exc:
            return {"ok": False, "error": str(exc)}
        finally:
            _TL.preview = False
            APP.documents[key] = real


_SECRET_ARGS = {"password", "token", "invite", "code"}  # (never written to a log: passwords, invites, login codes)


def _short(args: dict) -> dict:
    out = {}
    for k, v in args.items():
        if k in _SECRET_ARGS and v is not None:
            out[k] = "***"
            continue
        s = repr(v)
        out[k] = v if len(s) < 200 else s[:200] + "..."
    return out


# Helpers moved to commands.support; old callers still reach them here (module __getattr__ below).
_MOVED_TO_SUPPORT = frozenset({
    "_face",
    "_edge",
    "_is_edge_sel",
    "_is_face_sel",
    "_plane_spec",
    "_axis_spec",
    "_dim_id",
    "_sw_properties",
    "_open_sldasm_native",
    "_import_sldasm_mates",
    "_recreate_drawing",
    "_origins_at",
    "_import_dimensions",
    "_read_iges",
    "MESH_FACE_LIMIT",
    "_read_mesh",
    "_read_foreign",
    "_import_file",
    "_eval_body",
    "_direction",
    "_sim_doc",
    "_sim_face",
    "_study_edit",
    "_resolve_study",
    "_thermal",
    "_context_meshes",
    "_measure_item",
    "_drawing_state",
    "_drawing_edit",
    "_next_ann",
    "_views_edit",
    "_beside",
    "_PICK_MM",
    "_line_dimension",
    "_hole_callout",
    "_new_balloon",
    "_asm_ref",
    "_BOLT_LENGTHS",
    "_sk",
    "_add_projected",
    "_up_to",
    "_ext_params",
    "_feat",
    "_point_spec",
})


def __getattr__(name: str):
    """A helper that moved to commands.support, looked up there on first use (also for `from` imports)."""
    if name in _MOVED_TO_SUPPORT:
        from openswx.commands import support
        return getattr(support, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


# more commands (flex, mold tools, library features, ...) register with the same registry
from openswx.commands import *  # noqa: E402,F401,F403
from openswx.collab.commands_collab import *  # noqa: E402,F401,F403  (live collaboration: needs the collab extra to run)

from openswx.system import plugins as _plugins  # noqa: E402

_plugins.load_all()  # (installed packages that add commands: see plugins.py)
