"""The sync state of a cloud part, in the words the browser, the status bar and agents show, keyed by document id.

The states (exact words):

    Up to date             online, nothing of yours waiting
    N waiting              online, N changes of yours not yet answered by the server
    Offline, N waiting     the server cannot be reached (or the listing is the one saved here); N may be 0
    Not on this computer   never opened here: it opens only while online
    View only              you can look, not change (the role is viewer, or the server says read only)
    Sync issue             something needs you (`issue_count`): a held queue, a move that failed, a kept copy
    Out of date            an open part that could not be shown as the engine has it and could not reload

The first that applies wins, in this order: Out of date, Sync issue, Not on this computer, View only, then
the waiting ones, then Up to date.

An open part's state is its client's (`DocClient.status()["sync_state"]`). A part that is not open is read from
its store (`store.peek`: no lock taken, nothing opened or rebuilt), so a listing never waits for, or gets in
the way of, a window that has the part open.
"""

from __future__ import annotations

import sys
import threading

from openswx.collab import ids, store

UP_TO_DATE = "Up to date"
NOT_HERE = "Not on this computer"
VIEW_ONLY = "View only"
SYNC_ISSUE = "Sync issue"
OUT_OF_DATE = "Out of date"


def waiting(n: int) -> str:
    return f"{n} waiting"


def offline_waiting(n: int) -> str:
    return f"Offline, {n} waiting"


def word(*, out_of_date: bool = False, issues: int = 0, here: bool = True, view_only: bool = False,
         online: bool = True, pending: int = 0) -> str:
    """The state's words from what is known of the part (see the module's docstring for the order)."""
    if out_of_date:
        return OUT_OF_DATE
    if issues:
        return SYNC_ISSUE
    if not here:
        return NOT_HERE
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


_FAILED: dict[str, tuple[tuple, list[dict]]] = {}  # (transfers file -> (its size, time and running ids, failed()))
_FAILED_MU = threading.Lock()


def _failed_moves(server: str) -> list[dict]:
    """transfer.failed(server), read again only when transfers.json or the transfers running here change (an
    open part's status asks for it often)."""
    from openswx.files import transfer
    p = transfer._records_file(server)
    if p is None:
        return []
    try:
        st = p.stat()
    except OSError:
        return []
    with transfer._MU:
        running = frozenset(transfer._ACTIVE)
    sig = (st.st_mtime_ns, st.st_size, running)
    with _FAILED_MU:
        hit = _FAILED.get(str(p))
    if hit is not None and hit[0] == sig:
        return hit[1]
    got = transfer.failed(server)
    with _FAILED_MU:
        _FAILED[str(p)] = (sig, got)
    return got


def _held(peeked: store.Peek) -> bool:
    """A closed part's queue made by another account: held, never sent, until given up (collab_discard_held)."""
    if not peeked.pending or not peeked.client_id:
        return False
    who = ids._signed_in()
    return who is not None and peeked.client_id.partition(".")[0] != who[0]


def _issues(server: str, doc_id: str, client=None, peeked: store.Peek | None = None) -> int:
    n = 0
    if client is not None:
        with client.mu:
            pending = client.engine.pending_count if client.engine is not None else 0
            if client.foreign or client.held_reason is not None or (client.read_only and pending):
                n += 1  # (a held queue: given up with collab_discard_held)
            n += sum(1 for x in client.notices if x.get("copy"))  # (kept copies in Sync copies)
    elif peeked is not None and (peeked.error or _held(peeked)):
        n += 1
    try:
        n += sum(1 for r in _failed_moves(server) if r.get("doc_id") == doc_id)
    except (OSError, ValueError):
        pass
    cloud = sys.modules.get("openswx.files.cloud")
    if cloud is not None:
        with cloud._KEPT_MU:
            n += sum(1 for k in cloud.KEPT if k.get("doc_id") == doc_id)
    return n


def issue_count(server: str, doc_id: str, client=None) -> int:
    """How many Sync issues the part doc_id on `server` has: every state's "Sync issue" comes from here only.

    Until the Sync issues store exists (Task 6: openswx/collab/issues.py, which this function is to read
    instead), they are derived from what there is: a held queue (an open part held by the server or read only
    with changes waiting, or a queue made by another account; for a closed part, its store's queue of another
    account's, or a store that cannot be read), a move into the Cloud that failed after making this document
    (transfer.failed), and kept copies in Sync copies (an open part's notices that kept one, and cloud.KEPT for
    a document the server said is gone). `client`: the open part's DocClient, when the caller has it."""
    c = client if client is not None else _client(server, doc_id)
    if c is not None:
        return _issues(server, doc_id, client=c)
    try:
        peeked = store.peek(ids.host_of(server), doc_id)
    except (ValueError, OSError):
        peeked = None
    return _issues(server, doc_id, peeked=peeked)


def file_state(server: str, doc_id, role: str | None = None, online: bool = True) -> dict:
    """The sync state of the cloud part doc_id on `server`: {"state" (the words), "pending" (changes of yours
    waiting), "issues" (issue_count), "here" (kept on this computer: it opens offline), "open" (open here)}.
    An open part's comes from its client; another's from its store, never opening it. `role`: the user's role
    on it ("viewer" is View only); `online`: whether the server can be reached now (else the waiting count is
    "Offline, N waiting"). Never raises: an id that cannot be a document's is "Not on this computer"."""
    c = _client(server, doc_id)
    if c is not None:
        st = c.sync_status()
        return {"state": st["sync_state"], "pending": st["pending"], "issues": st["sync_issues"], "here": True,
                "open": True}
    try:
        peeked = store.peek(ids.host_of(server), doc_id)
    except (ValueError, TypeError, OSError):
        return {"state": NOT_HERE, "pending": 0, "issues": 0, "here": False, "open": False}
    issues = _issues(server, doc_id, peeked=peeked)
    pending = peeked.pending if peeked is not None else 0
    state = word(issues=issues, here=peeked is not None, view_only=role == "viewer", online=online, pending=pending)
    return {"state": state, "pending": pending, "issues": issues, "here": peeked is not None, "open": False}
