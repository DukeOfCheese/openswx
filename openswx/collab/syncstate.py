"""The sync state of a cloud part, in the words the browser, the status bar and agents show, keyed by document id.

The states (exact words):

    Up to date             online, nothing of yours waiting
    N waiting              online, N changes of yours not yet answered by the server
    Offline, N waiting     the server cannot be reached (or the listing is the one saved here); N may be 0
    Not on this computer   never opened here: it opens only while online
    Partly on this computer  an open assembly shows a part it could not fetch (it was offline then)
    View only              you can look, not change (the role is viewer, or the server says read only)
    Sync issue             something needs you (`issue_count`: an entry in the Sync issues list, issues.py)
    Out of date            an open part that could not be shown as the engine has it and could not reload

The first that applies wins, in this order: Out of date, Sync issue, Not on this computer, Partly on this
computer, View only, then the waiting ones, then Up to date.
A viewer's part with changes of yours waiting is a Sync issue, open or closed: those changes are held
(issues.py), so View only is a part with nothing of yours waiting.

An open part's state is its client's (`DocClient.status()["sync_state"]`). A part that is not open is read from
its store (`store.peek`: no lock taken, nothing opened or rebuilt), so a listing never waits for, or gets in
the way of, a window that has the part open.
"""

from __future__ import annotations

import sys

from openswx.collab import ids, store

UP_TO_DATE = "Up to date"
NOT_HERE = "Not on this computer"
PARTLY = "Partly on this computer"
VIEW_ONLY = "View only"
SYNC_ISSUE = "Sync issue"
OUT_OF_DATE = "Out of date"


def waiting(n: int) -> str:
    return f"{n} waiting"


def offline_waiting(n: int) -> str:
    return f"Offline, {n} waiting"


def word(*, out_of_date: bool = False, issues: int = 0, here: bool = True, view_only: bool = False,
         online: bool = True, pending: int = 0, partly: bool = False) -> str:
    """The state's words from what is known of the part (see the module's docstring for the order). partly: an
    open assembly shows a state that is not on this computer."""
    if out_of_date:
        return OUT_OF_DATE
    if issues:
        return SYNC_ISSUE
    if not here:
        return NOT_HERE
    if partly:
        return PARTLY
    if view_only:
        return VIEW_ONLY
    if not online:
        return offline_waiting(pending)
    if pending:
        return waiting(pending)
    return UP_TO_DATE


def _client(server: str, doc_id):
    """The open, syncing client of doc_id on `server`, or None (doc.py is not even loaded until a part opens)."""
    mod = sys.modules.get("openswx.collab.doc")
    c = getattr(mod, "CLIENTS", {}).get(doc_id) if mod is not None and isinstance(doc_id, str) else None
    if c is None or c.closed:
        return None
    try:
        return c if c.host == ids.host_of(server) else None
    except ValueError:
        return None


def issue_count(server: str, doc_id: str, client=None) -> int:
    """How many Sync issues the part doc_id on `server` has: every state's "Sync issue" comes from here only,
    and here from the Sync issues list (collab/issues.py: refused changes and kept copies kept on disk, held
    queues, failed moves). `client`: the open part's DocClient, when the caller has it."""
    from openswx.collab import issues
    return issues.count(server, doc_id, client=client if client is not None else _client(server, doc_id))


MAX_TREE = 5000  # (states of an assembly's `tree` looked for in the cache: a listing's row never costs more)


def _missing_states(server: str, doc_id) -> bool:
    """Whether the closed assembly doc_id keeps a `tree` (store meta, hostile input) with a valid state that the
    state cache's index lacks (the index, not the disk: a label may be stale until the next open). Never raises."""
    try:
        meta = store.DocStore.read_meta_of(ids.host_of(server), doc_id)
        tree = meta.get("tree") if meta else None
        if not isinstance(tree, list):
            return False
        from openswx.collab import asmform, states
        cache = states.cache_for(ids.host_of(server))
        for pair in tree[:MAX_TREE]:
            if isinstance(pair, (list, tuple)) and len(pair) == 2:
                ref = asmform.valid_ref({"document": pair[0], "seq": pair[1]})
                if ref is not None and not cache.known(*ref):
                    return True
    except Exception:  # (a listing's row: whatever the store or cache holds, it is not worth failing for)
        return False
    return False


def file_state(server: str, doc_id, role: str | None = None, online: bool = True, kind: str = "part") -> dict:
    """The sync state of the cloud part doc_id on `server`: {"state" (the words), "pending" (changes of yours
    waiting), "issues" (issue_count), "here" (kept on this computer: it opens offline), "open" (open here)}.
    An open part's comes from its client; another's from its store, never opening it. `role`: the user's role
    on it ("viewer" is View only); `online`: whether the server can be reached now (else the waiting count is
    "Offline, N waiting"). kind: "assembly" for a closed assembly with a state in its store's `tree` that is not
    in the state cache ("Partly on this computer"). Never raises: an id that cannot be a document's is "Not on this computer"."""
    c = _client(server, doc_id)
    if c is not None:
        st = c.sync_status()
        return {"state": st["sync_state"], "pending": st["pending"], "issues": st["sync_issues"], "here": True,
                "open": True}
    try:
        peeked = store.peek(ids.host_of(server), doc_id)
    except (ValueError, TypeError, OSError):
        return {"state": NOT_HERE, "pending": 0, "issues": 0, "here": False, "open": False}
    from openswx.collab import issues as I
    issues = I.count(server, doc_id, peeked=peeked)
    pending = peeked.pending if peeked is not None else 0
    state = word(issues=issues, here=peeked is not None, view_only=role == "viewer", online=online, pending=pending,
                 partly=kind == "assembly" and peeked is not None and _missing_states(server, doc_id))
    return {"state": state, "pending": pending, "issues": issues, "here": peeked is not None, "open": False}
