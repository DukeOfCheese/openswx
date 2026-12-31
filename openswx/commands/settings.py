"""Settings commands (same registry as session.py, which re-exports them)."""
from __future__ import annotations

from typing import Literal

from openswx.system import settings
from openswx.core.document import DocumentError
from openswx.session import command

__all__ = ["get_settings", "set_settings", "list_plugins", "check_for_updates", "network_share_requests",
           "answer_network_share_request", "allowed_network_shares", "slow_drives", "answer_slow_drive",
           "inserted_file_requests", "answer_inserted_files"]


@command(mutates=False, category="tools", mcp=False)
def get_settings() -> dict:
    """Tools > Options: the user's settings with, for each, its description, default and allowed values."""
    return {"settings": settings.all_settings(), "file": str(settings.path()),
            "about": {k: {kk: vv for kk, vv in v.items()} for k, v in settings.SETTINGS.items()}}


@command(mutates=False, category="tools", mcp=False)
def set_settings(values: dict | None = None, reset: bool = False) -> dict:
    """Tools > Options: change settings ({"units": "in", "autosave_seconds": 120, ...}); reset=True puts
    every setting back to its default. Saved for this user; nothing is saved if a value is not valid."""
    try:
        if reset:
            settings.reset()
        return {"settings": settings.update(values) if values else settings.all_settings()}
    except settings.SettingsError as exc:
        raise DocumentError(str(exc)) from exc


@command(mutates=False, category="tools")
def list_plugins() -> dict:
    """Installed openswx plugins (packages with an `openswx.plugins` entry point): the commands each added,
    or why it failed to load."""
    from openswx.system import plugins
    return {"plugins": plugins.load_all()}


@command(mutates=False, category="tools", mcp=False)
def check_for_updates() -> dict:
    """Help > Check for Updates: ask the release feed (the GitHub repository in the update_repository setting)
    whether a newer version exists. Only a version number and a link come back; nothing is downloaded. Not
    run automatically."""
    from openswx.system import updates
    return updates.check()


def _users_own(name: str) -> None:
    """Refuse a request that is not the user's own click: an agent's, or one from a macro or a batch."""
    from openswx import session as S
    if S.by_agent() or getattr(S._TL, "macro_depth", None) is not None or getattr(S._TL, "in_batch", False):
        raise DocumentError(f"{name} is for the user, in the openswx window")


@command(mutates=False, category="tools", mcp=False)
def network_share_requests() -> dict:
    """Files that wait for the user to say which network shares they may use, the oldest first: {"requests": [{id,
    asked_by ("agent", or "user" for the file openswx was started with), path, file (its name), shares: [{share, files,
    examples}], asked_at (seconds since 1970)}]}. An agent's is answered with answer_network_share_request; the user's
    own by open_part on its path with network_shares (or refused, which drops it)."""
    from openswx.system import shareask
    _users_own("network_share_requests")
    return {"requests": shareask.requests()}


@command(mutates=False, category="tools", mcp=False)
def answer_network_share_request(id: str, network_shares: dict | None = None, refuse: bool = False) -> dict:
    """The user's answer to a request of network_share_requests: network_shares gives "once", "always" or "skip" for
    each of its shares, or refuse=True turns the whole request down. Nothing is opened: the agent makes its request
    again. The answer is for that file as it was when it was asked about. Returns the requests still open."""
    from openswx.system import shareask
    _users_own("answer_network_share_request")
    shareask.answer(id, network_shares, refuse)
    return {"requests": shareask.requests()}


@command(mutates=False, category="tools", mcp=False)
def allowed_network_shares(forget: list[str] | None = None) -> dict:
    """The network shares documents may use without asking: {"shares": [{share, always (allowed for good, for every
    kind of file), used (the user has opened or saved files there: openswx documents may use it)}]}. forget: shares
    to take back first; documents that name files there ask again."""
    from openswx.system import shareask, shares
    _users_own("allowed_network_shares")
    if forget:
        known = {s["share"] for s in shares.listed()}  # (also names no question would show, and older entries)
        names = {x if x in known else shares.share_of(x) for x in forget}
        if not all(x in known or shares.can_ask(x) for x in names):
            raise DocumentError("forget: give shares as they are listed")
        shares.forget(names)
        for x in names:
            shareask.forget(x)
    return {"shares": shares.listed()}


@command(mutates=False, category="tools", mcp=False)
def slow_drives() -> dict:
    """The drives and network shares where looking at the files of inserted parts took long during an edit: {"drives":
    [{drive, seconds, check}]}. check: "always" (at every edit), "rebuild" (only on Rebuild), or null while the user has
    not chosen, which is as "always"."""
    from openswx.system import slowdrives
    _users_own("slow_drives")
    return {"drives": slowdrives.listed()}


@command(mutates=False, category="tools", mcp=False)
def answer_slow_drive(drive: str, check: Literal["always", "rebuild"]) -> dict:
    """The user's choice for a drive of slow_drives, until openswx closes: check "always" looks at the inserted files there
    at every edit, "rebuild" only on Rebuild: until then a part uses the version that openswx read last, for any open part. Files
    that have to be read are always looked at. Returns the drives."""
    from openswx.system import slowdrives
    _users_own("answer_slow_drive")
    slowdrives.answer(drive, check)
    return {"drives": slowdrives.listed()}


@command(mutates=False, category="tools", mcp=False)
def inserted_file_requests() -> dict:
    """What agents wait for the user to answer about the files of inserted parts and components, the oldest first: {"requests": [{id,
    files: [{path, name, used: where each is used, kind: "inserted" or "component", copy: for a component, what the assembly
    keeps of it ("other", "same", "none", "some" of its uses)}], parts: the inserted parts that would have no shape without them,
    without: whether that can be chosen, project: the name of the one they go into, or null, goes: when an agent wants to take something
    of this computer into the Cloud, {kind: "copy", "move", "share" or "add" (to the open cloud document `into`), name, into, folder,
    count, files: [{path, name}], leaving: the files that go to the recycle bin}; or to change who can get at something there or delete something, {kind: "access", title, name, server,
    facts: [{label, text}], notes}}]}. Answered with answer_inserted_files."""
    from openswx.system import insertask
    _users_own("inserted_file_requests")
    return {"requests": insertask.requests()}


@command(mutates=False, category="tools", mcp=False)
def answer_inserted_files(id: str, answer: Literal["upload", "without", "refuse"]) -> dict:
    """The user's answer when a command returned {needs: "inserted_files", id, ...} or an agent's request is listed in
    inserted_file_requests: "upload" lets the files listed go along (of an inserted part: its shape), now and later; "without" leaves them out this
    time (a component is then made from the copy in its assembly); for an agent's request with `goes`, "upload" and "without" also allow it once (one of kind "access" has only "upload" and "refuse");
    "refuse" drops the question, and an agent that asks again is told so. Nothing else is done: the command is run again. Returns the
    agents' requests still open."""
    from openswx.system import insertask
    _users_own("answer_inserted_files")
    insertask.answer(id, answer)
    return {"requests": insertask.requests()}
