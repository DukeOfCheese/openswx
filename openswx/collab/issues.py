"""Sync issues: everything about a cloud part that needs the user, in one list (the browser's Sync issues entry,
the status bar's "Sync issue", collab_issues).

Kinds of issue:

    refused      a change of yours the server refused (or judged too old), undone here (doc.py's rollback). Every
                 rollback is one, online or offline, so Apply again is always possible; a kept copy in Sync
                 copies is still made only under copies.py's rule (offline, or older than 30 s)
    held         changes queued on this computer and not sent: made under another account, while the part is
                 read only for you, or held because the server refused an imported body (or a store that cannot
                 be read). Given up with collab_discard_held
    kept_copy    a copy of your edits in Sync copies, kept when the part was deleted or taken from you while
                 changes of yours waited, or when held changes were given up
    move_failed  a move of a local part into the Cloud that did not finish (files/transfer.py)

Where they live:

* `refused` and `kept_copy` are kept on disk, one record per issue, beside the server's stores:
  `~/.openswx/collab/docs/<host>/issues/<id>.json` ({id, kind, doc_id, part, when, why, who, copy, user}). Each
  belongs to the account signed in when it was made (`user`): only that account sees, counts and acts on it. A
  `refused` record also has `<id>.docs.json`: the document as it was right after the refusal (the base: the
  engine's `live()`) and as you had it (yours: the event's `before`), both in the engine's form (blob references,
  their bytes in the part's store), written before the record so that a record never lacks them.
* `held` is read from what holds the changes (the open part's client, else its store, `store.peek`): id
  `held-<document id>`. It goes when the changes are sent or given up. A closed part's queue counts as held for
  the same reasons as an open one's (a viewer's: the role saved when it was last open here), so the part's state
  is the same open or closed.
* `refused` and `kept_copy` stay (and so does the part's "Sync issue") until the user acts on them:
  Dismiss (a refused one, Apply again too); each holds something of yours the server does not have. Only age
  takes them otherwise: one older than MAX_AGE (90 days) goes when an issue is next recorded, and the oldest go
  beyond MAX_STORED (500) per server, whoever's they are (a kept copy's file stays in Sync copies). A record
  without an account (from before records had one) is nobody's: never shown, it goes only that way.
* `move_failed` is read from the transfer records (`transfer.failed`, transfers.json): id `move-<transfer id>`.
  Dismissing one marks its record dropped.

Every write is atomic (a temporary file, then replaced, with the store's retry on Windows) and bumps
`doc.REVISION`, so screens showing a sync state follow. Issues of a document go when it is deleted or access to
it is lost (`forget`, from store.forget_document and an open part's "gone"); copy files stay. Only the signed-in
account's go then: the server's answer says nothing of another account on this computer (it may still have the
part), so that account's issues of it stay until it dismisses them or they age out; Apply again on one whose
part is gone says that its imported bodies, or the part, are no longer there.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
import threading
import time
import uuid
from pathlib import Path

from openswx.collab import ids, store

log = logging.getLogger("openswx.collab")

REFUSED, HELD, KEPT_COPY, MOVE_FAILED = "refused", "held", "kept_copy", "move_failed"
KINDS = (REFUSED, HELD, KEPT_COPY, MOVE_FAILED)
STORED = (REFUSED, KEPT_COPY)
MAX_STORED = 500  # records kept per server, at most (the oldest go first)
PRUNE_STEP = 50  # records removed below MAX_STORED at once when it is passed, so the next adds read nothing
MAX_AGE = 90 * 86400.0  # seconds: a stored issue older than this goes (dismissed or not)
ORPHAN_AGE = 3600.0  # seconds: saved versions without their record go once older than this
WHY_MAX = 1000  # characters of an issue's text
_STORED_ID = re.compile(r"[0-9a-f]{32}")
_MOVE_ID = re.compile(r"move-([0-9a-f]{32})")
_HELD_ID = re.compile(r"held-(.+)")

_MU = threading.RLock()
_GEN = [0]  # (goes up with every write here: the caches below are read again)
_CACHE: dict[str, tuple[tuple, list[dict]]] = {}  # (issues folder -> (signature, its records))
_MOVES: dict[str, tuple[tuple, list[dict]]] = {}  # (transfers file -> (signature with the account, failed moves))


class IssueError(ValueError):
    """An id that is no issue's, or an action the issue does not allow."""


def _bump() -> None:
    """The issues changed: whatever shows a sync state is due again (doc.REVISION; doc.py is loaded only once a
    cloud part opens)."""
    with _MU:
        _GEN[0] += 1
    mod = sys.modules.get("openswx.collab.doc")
    if mod is not None:
        mod.changed()


def folder(host: str) -> Path:
    return store._server_folder(host) / "issues"


def _host(server: str) -> str:
    return store._safe_host(server)


# ------------------------------------------------------------------------------------------- stored issues


def add(host: str, kind: str, doc_id: str, part: str, why: str, *, who=(), copy=None, base: dict | None = None,
        yours: dict | None = None, apply: bool = True) -> dict:
    """Record an issue of `kind` ("refused" or "kept_copy") for the cloud part doc_id on `host` and return it.
    For "refused", base and yours (engine documents) are written first; when the record then cannot be written,
    they are removed again. apply=False: a refused change that cannot be applied again (Open still shows yours). Raises OSError when it cannot be written (the caller logs it: an issue never stops
    what made it). With no account signed in nothing is written (no one could see the issue) and the record
    returned has id None.

    It runs where the issue arises: a refusal's under the command lock, with the rollback (doc.py `_refused`),
    like the kept copy written there. That is two small files and the pruning (`_prune`), which looks at the
    names and times of the files and reads only those that may go."""
    if kind not in STORED:
        raise ValueError(f"not a kind of issue kept on disk: {kind!r}")
    store._safe_doc_id(doc_id)
    d = folder(host)
    rec = {"id": uuid.uuid4().hex, "kind": kind, "doc_id": doc_id, "part": str(part or "Part")[:200],
           "when": time.time(), "why": str(why or "")[:WHY_MAX], "who": [str(w)[:200] for w in who][:20],
           "copy": str(copy) if copy else None, "user": _me()}
    if not apply:
        rec["no_apply"] = True
    if rec["user"] is None:
        log.info("no account signed in: the Sync issue of %s is not kept", doc_id)
        return {**rec, "id": None}
    with _MU:
        d.mkdir(parents=True, exist_ok=True)
        if kind == REFUSED:
            rec["versions"] = True
            store._write_atomic(d / f"{rec['id']}.docs.json",
                                json.dumps({"base": base, "yours": yours}, separators=(",", ":")).encode("utf-8"))
        try:
            store._write_atomic(d / f"{rec['id']}.json", json.dumps(rec, indent=1).encode("utf-8"))
        except BaseException:
            _unlink(d, rec["id"])  # (no versions left behind without their record)
            raise
        _prune(d)
    _bump()
    return rec


def _prune(d: Path) -> None:
    """Old issues go (_MU held): any older than MAX_AGE, then the oldest beyond MAX_STORED; and versions left without
    their record (a crash between the two writes) once older than ORPHAN_AGE. Only the records that may go are
    read: those whose file is older than MAX_AGE (a record's file is never older than its `when`), or every
    record when there are more than MAX_STORED; then it goes down to PRUNE_STEP below MAX_STORED, so the records
    are read once per PRUNE_STEP adds at the cap, not on every add."""
    now = time.time()
    try:
        entries = list(os.scandir(d))
    except (FileNotFoundError, NotADirectoryError):
        return
    recs, docs = {}, {}
    for e in entries:
        if e.name.endswith(".docs.json"):
            docs[e.name[:-len(".docs.json")]] = e
        elif e.name.endswith(".json"):
            recs[e.name[:-len(".json")]] = e

    def age(e) -> float:
        try:
            return now - e.stat().st_mtime
        except OSError:
            return 0.0

    for i, e in docs.items():
        if i not in recs and age(e) > ORPHAN_AGE:
            _unlink(d, i)
    many = len(recs) > MAX_STORED
    look = [e for e in recs.values() if many or age(e) > MAX_AGE]
    got = []
    for e in look:
        try:
            r = json.loads(Path(e.path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if _valid(r) and e.name == f"{r['id']}.json":
            got.append(r)
    got.sort(key=lambda r: r["when"])
    old = [r for r in got if now - r["when"] > MAX_AGE]
    keep = [r for r in got if now - r["when"] <= MAX_AGE]
    for r in old + (keep[:max(0, len(keep) - max(1, MAX_STORED - PRUNE_STEP))] if many else []):
        _unlink(d, r["id"])


def _unlink(d: Path, issue_id: str) -> None:
    for name in (f"{issue_id}.json", f"{issue_id}.docs.json"):  # (the record first: never one without its docs)
        try:
            (d / name).unlink()
        except FileNotFoundError:
            pass


def _valid(r) -> bool:
    return (isinstance(r, dict) and isinstance(r.get("id"), str) and _STORED_ID.fullmatch(r["id"]) is not None
            and r.get("kind") in STORED and isinstance(r.get("doc_id"), str)
            and isinstance(r.get("when"), (int, float)) and not isinstance(r.get("when"), bool))


def _read_all(d: Path) -> list[dict]:
    out = []
    try:
        names = [p for p in d.iterdir() if p.name.endswith(".json") and not p.name.endswith(".docs.json")]
    except (FileNotFoundError, NotADirectoryError):
        return []
    for p in names:
        try:
            r = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if _valid(r) and p.name == f"{r['id']}.json":
            out.append(r)
    return out


def stored(host: str) -> list[dict]:
    """The issues kept on disk for `host`, oldest first (read again only when the folder changed)."""
    d = folder(host)
    try:
        mtime = d.stat().st_mtime_ns
    except OSError:
        return []
    with _MU:
        sig = (mtime, _GEN[0])
        hit = _CACHE.get(str(d))
        if hit is not None and hit[0] == sig:
            return hit[1]
        got = sorted(_read_all(d), key=lambda r: r["when"])
        _CACHE[str(d)] = (sig, got)
        return got


def _me() -> str | None:
    """The signed-in account's user id (None signed out)."""
    who = ids._signed_in()
    return who[0] if who else None


def mine(host: str) -> list[dict]:
    """The stored issues of the signed-in account (another account's on this computer are not yours to see or act
    on; a record without an account is nobody's)."""
    me = _me()
    return [r for r in stored(host) if me is not None and r.get("user") == me]


def get(host: str, issue_id: str) -> dict | None:
    """The signed-in account's stored issue with this id."""
    if not isinstance(issue_id, str) or not _STORED_ID.fullmatch(issue_id):
        return None
    return next((r for r in mine(host) if r["id"] == issue_id), None)


def versions(host: str, issue_id: str) -> tuple[dict, dict]:
    """(base, yours) of a refused issue. IssueError when there are none (or they cannot be read)."""
    if not _STORED_ID.fullmatch(issue_id or ""):
        raise IssueError(f"no Sync issue {issue_id!r}")
    try:
        d = json.loads((folder(host) / f"{issue_id}.docs.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise IssueError("the versions saved with this issue cannot be read") from exc
    if not isinstance(d, dict) or not isinstance(d.get("base"), dict) or not isinstance(d.get("yours"), dict):
        raise IssueError("the versions saved with this issue cannot be read")
    return d["base"], d["yours"]


_HASH = re.compile(r"[0-9a-f]{64}")


def blob_refs(host: str, doc_id: str) -> set[str]:
    """Every blob hash the saved versions of the stored issues of doc_id (any account's) may refer to: their bytes
    are in the part's store and must stay there (doc.py `_collect_blobs`). Any 64 hex digits count, so it errs on
    keeping. OSError when they cannot all be read."""
    d = folder(host)
    out: set[str] = set()
    with _MU:
        others = {r["id"] for r in _read_all(d) if r["doc_id"] != doc_id}
        try:
            docs = [p for p in d.iterdir() if p.name.endswith(".docs.json")]
        except (FileNotFoundError, NotADirectoryError):
            return out
        for p in docs:
            if p.name[:-len(".docs.json")] in others:
                continue  # (another part's; one whose record is not written yet counts: it is written first)
            try:
                out.update(_HASH.findall(p.read_text(encoding="utf-8")))
            except FileNotFoundError:
                continue
    return out


def remove(host: str, issue_id: str) -> bool:
    """Take a stored issue out (its copy file stays). False when there was none."""
    if not isinstance(issue_id, str) or not _STORED_ID.fullmatch(issue_id):
        return False
    d = folder(host)
    with _MU:
        there = (d / f"{issue_id}.json").exists()
        _unlink(d, issue_id)
    if there:
        _bump()
    return there


def forget(host: str, doc_id: str) -> int:
    """The document is deleted, or no longer yours: the signed-in account's stored issues of it go (copy files
    stay; another account's are its own business). How many went."""
    try:
        d = folder(host)
    except ValueError:
        return 0
    n = 0
    with _MU:
        me = _me()
        for r in _read_all(d):
            if r["doc_id"] == doc_id and me is not None and r.get("user") == me:
                _unlink(d, r["id"])
                n += 1
    if n:
        _bump()
    return n


def set_copy(host: str, issue_id: str, path) -> None:
    """A copy of the issue's edits was made now (Open on a refused change that had none)."""
    rec = get(host, issue_id)
    if rec is None:
        return
    rec = {k: v for k, v in rec.items()}
    rec["copy"] = str(path)
    with _MU:
        store._write_atomic(folder(host) / f"{issue_id}.json", json.dumps(rec, indent=1).encode("utf-8"))
    _bump()


# ------------------------------------------------------------------------------------------ derived issues


def _client(server: str, doc_id):
    mod = sys.modules.get("openswx.collab.doc")
    c = getattr(mod, "CLIENTS", {}).get(doc_id) if mod is not None and isinstance(doc_id, str) else None
    if c is None or c.closed:
        return None
    try:
        return c if c.host == ids.host_of(server) else None
    except ValueError:
        return None


def _held_client(c) -> str | None:
    """Why an open part's changes are held (None: they are not). Call with c.mu held."""
    pending = c.engine.pending_count if c.engine is not None else 0
    if c.foreign:
        return f"{pending} change{'s' if pending != 1 else ''} saved on this computer by another account, not sent"
    if c.held_reason is not None:
        return f"the server refused an imported body ({c.held_reason}): {pending} change" \
               f"{'s' if pending != 1 else ''} not sent"
    if c.read_only and pending:
        return f"you can only look at this part now: {pending} change{'s' if pending != 1 else ''} not sent"
    return None


def _held_peek(peeked: store.Peek | None) -> str | None:
    if peeked is None:
        return None
    if peeked.error:
        return peeked.error
    if not peeked.pending or not peeked.client_id:
        return None
    if peeked.held:  # (kept across restarts: store.py meta.json)
        n = peeked.pending
        return f"the server refused an imported body ({peeked.held}): {n} change{'s' if n != 1 else ''} not sent"
    who = ids._signed_in()
    if who is not None and peeked.client_id.partition(".")[0] != who[0]:
        n = peeked.pending
        return f"{n} change{'s' if n != 1 else ''} saved on this computer by another account, not sent"
    if peeked.role == "viewer":  # (as an open part's read only queue: the role it had when last open here)
        n = peeked.pending
        return f"you can only look at this part now: {n} change{'s' if n != 1 else ''} not sent"
    return None


_UNSET = object()


def _held_why(server: str, doc_id: str, client=None, peeked=_UNSET) -> str | None:
    c = client if client is not None else _client(server, doc_id)
    if c is not None:
        with c.mu:
            return _held_client(c)
    if peeked is _UNSET:
        try:
            peeked = store.peek(ids.host_of(server), doc_id)
        except (ValueError, OSError):
            peeked = None
    return _held_peek(peeked)


def _part_name(host: str, doc_id: str, client=None) -> str:
    if client is not None:
        return client.part_name()
    try:
        meta = json.loads((store._server_folder(host) / store._safe_doc_id(doc_id) / "meta.json")
                          .read_text(encoding="utf-8"))
        return str(meta.get("name") or "Part")
    except (OSError, ValueError, AttributeError):
        return "Part"


def failed_moves(server: str) -> list[dict]:
    """transfer.failed(server), read again only when transfers.json, the transfers running here or the
    signed-in account change (an open part's status asks for it often)."""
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
    sig = (st.st_mtime_ns, st.st_size, running, transfer._me())
    with _MU:
        hit = _MOVES.get(str(p))
    if hit is not None and hit[0] == sig:
        return hit[1]
    got = transfer.failed(server)
    with _MU:
        _MOVES[str(p)] = (sig, got)
    return got


def _move_issue(r: dict) -> dict:
    """A failed move or copy (`copied`) as an issue. An assembly move's (`asm-move`) also says which of its documents are in the Cloud
    (`created`: those with a `map` entry) and which are not (`not_created`), by name, in the order they are made;
    `part` is the first assembly asked for, `source` its file."""
    out = {"id": f"move-{r['id']}", "kind": MOVE_FAILED, "doc_id": r.get("doc_id"), "part": r.get("name") or "",
           "when": r.get("failed_at") or r.get("time") or r.get("started") or 0, "why": r.get("error") or "",
           "who": [], "copy": None, "source": r.get("source"), "target": r.get("target"),
           "copied": r.get("kind") == "copy" or (r.get("kind") == "asm-move" and r.get("keep_local") is True)}
    if r.get("kind") == "asm-move":
        made = r.get("map") if isinstance(r.get("map"), dict) else {}
        plan = r.get("plan") if isinstance(r.get("plan"), list) else []
        rows = [p for p in plan if isinstance(p, dict) and isinstance(p.get("key"), str)
                and isinstance(p.get("name"), str)]  # (a damaged entry is passed over)
        out["created"] = [p["name"] for p in rows if p["key"] in made]
        out["not_created"] = [p["name"] for p in rows if p["key"] not in made]
    return out


def _held_issue(host: str, doc_id: str, why: str, client=None) -> dict:
    return {"id": f"held-{doc_id}", "kind": HELD, "doc_id": doc_id, "part": _part_name(host, doc_id, client),
            "when": None, "why": why, "who": [], "copy": None}


# ----------------------------------------------------------------------------------------------- the list


def _actions(issue: dict) -> list[str]:
    kind = issue["kind"]
    can = []
    if issue.get("copy") or issue.get("doc_id") or (kind == MOVE_FAILED and issue.get("source")):
        can.append("open")
    if kind == REFUSED and issue.get("versions") and not issue.get("no_apply"):
        can.append("apply")
    can.append("dismiss")
    return can


def _shown(issue: dict) -> dict:
    out = {k: v for k, v in issue.items() if k != "versions"}
    if out.get("copy"):
        out["copy_exists"] = Path(out["copy"]).exists()
    out["actions"] = _actions(issue)
    return out


def listing(server: str) -> list[dict]:
    """Every Sync issue for `server` (newest first): kept ones, held queues (open parts and stores on this
    computer), failed moves. Each: {id, kind, doc_id, part, when, why, who, copy, actions: of "open", "apply",
    "dismiss"}."""
    host = _host(server)
    out = list(mine(host))
    seen = set()
    mod = sys.modules.get("openswx.collab.doc")
    for c in list(getattr(mod, "CLIENTS", {}).values()) if mod is not None else []:
        if c.closed or c.host != host:
            continue
        seen.add(c.doc_id)
        why = _held_why(server, c.doc_id, client=c)
        if why:
            out.append(_held_issue(host, c.doc_id, why, client=c))
    for doc_id in sorted(store.kept_documents(host) - seen):
        try:
            why = _held_why(server, doc_id, peeked=store.peek(host, doc_id))
        except (ValueError, OSError):
            continue
        if why:
            out.append(_held_issue(host, doc_id, why))
    try:
        out += [_move_issue(r) for r in failed_moves(server)]
    except (OSError, ValueError):
        pass
    out.sort(key=lambda r: -(r.get("when") or time.time()))  # (held queues, which are now, first)
    return [_shown(r) for r in out]


def find(server: str, issue_id) -> dict | None:
    """The issue with this id, as `listing` gives it (with "versions" for a refused one that has them)."""
    if not isinstance(issue_id, str) or len(issue_id) > 200:
        return None
    host = _host(server)
    if _STORED_ID.fullmatch(issue_id):
        rec = get(host, issue_id)
        return {**_shown(rec), "versions": bool(rec.get("versions"))} if rec else None
    m = _HELD_ID.fullmatch(issue_id)
    if m:
        try:
            doc_id = store._safe_doc_id(m.group(1))
        except ValueError:
            return None
        c = _client(server, doc_id)
        why = _held_why(server, doc_id, client=c)
        return _shown(_held_issue(host, doc_id, why, client=c)) if why else None
    m = _MOVE_ID.fullmatch(issue_id)
    if m:
        r = next((r for r in failed_moves(server) if r["id"] == m.group(1)), None)
        return _shown(_move_issue(r)) if r else None
    return None


def count(server: str, doc_id: str, client=None, peeked=_UNSET) -> int:
    """How many Sync issues the part doc_id on `server` has (every "Sync issue" state comes from here).
    `client`: the open part's DocClient, when the caller has it; `peeked`: its store.peek, when the caller read it."""
    try:
        host = _host(server)
    except ValueError:
        return 0
    n = sum(1 for r in mine(host) if r["doc_id"] == doc_id)
    if _held_why(server, doc_id, client=client, peeked=peeked):
        n += 1
    try:
        n += sum(1 for r in failed_moves(server) if r.get("doc_id") == doc_id)
    except (OSError, ValueError):
        pass
    return n


def in_copies(path) -> bool:
    """Is `path` a file in Sync copies (the only place Dismiss deletes a copy from)?"""
    from openswx.collab import copies
    try:
        p, top = Path(path).resolve(), copies.folder().resolve()
    except (OSError, TypeError, ValueError):
        return False
    return p.parent == top and p.suffix.lower() == ".oswprt" and p.is_file()

