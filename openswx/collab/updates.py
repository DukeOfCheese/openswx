"""The update check of cloud assemblies: which pinned parts and subassemblies have moved on, the markers and the
banner, the review's data and the update itself.

* **Checking** (`check`): `GET /api/documents/{id}/references` (direct components only), never under the command
  lock. It runs on open and after every reconnect (a welcome), at once on `reference.update`, and every
  `CHECK_EVERY` seconds while the assembly is open: one thread (`CHECKER`) for every open assembly. The rows are
  rebuilt from known fields (`valid_rows`: anything else is dropped) and kept with the client (`references`) and in
  its store's meta, so offline (after a restart too) shows the last check "as of" its time. A failed check keeps the
  last one. Documents the server says are deleted but that this user could open are kept in the state cache while
  pinned (`AsmClient.deleted`, resolve's `keep_deleted`) and shown marked.
* **Showing** (`newer`, `marks`, `banner`): a component whose document has `newer_edits` or `update_available` (and
  that this user can open) is marked, "version" for a named version newer than its pin, else "edits"; the banner
  counts documents, not components. A row only counts while the component is still pinned where the row says.
* **Review** (`review`): each target state (the latest; the latest named version where it is newer than the pin and
  not the latest itself) is fetched with the lock let go, a scratch copy of the assembly is filled with it and
  solved, and the mates naming one of that document's components that fail are listed. One history call per
  document gives the authors and the time of the last change; a subassembly's own `/references` gives how many of
  its parts have newer changes (one call per subassembly with an update, made only here).
* **Updating** (`update`): the target states are fetched first with the lock let go; then, under the lock, one
  change re-pins each chosen component and every instance at the same pin of that document, solved, failing mates
  left failing. It goes through the engine like any edit, so undo takes it back (offline too: the earlier states
  are in the cache).
"""

from __future__ import annotations

import contextlib
import logging
import threading
import time
from typing import Callable
from urllib.parse import quote

from openswx import session as S
from openswx.collab import asmform
from openswx.collab import doc as D
from openswx.collab import resolve as R
from openswx.collab import states as ST
from openswx.core.document import DocumentError

log = logging.getLogger("openswx.collab")

CHECK_EVERY = 300.0  # seconds between two checks of an open assembly
CLOSE_WAIT = 2.0  # how long a closing assembly waits for a check of it that is running
MIN_GAP = 2.0  # seconds between two checks of one assembly asked for by `reference.update` (later ones coalesce)
META_ROWS = 10_000  # rows kept in the store's meta (only those the banner, the markers and keep_deleted use)
MAX_ROWS = 100_000  # rows kept from one answer (the server's limit of components per assembly)
NAME_MAX = 200
KINDS = ("part", "assembly")
CANNOT = "latest uses this assembly: cannot update"
OFFLINE_UPDATE = "updating needs the collaboration server"

Get = Callable[[str], list]


# ------------------------------------------------------------------------------------------------ the rows


def _int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= 2 ** 53 - 1


def _text(v, limit: int = NAME_MAX) -> bool:
    return isinstance(v, str) and len(v) <= limit and "\0" not in v


def _doc_id(v) -> bool:
    return isinstance(v, str) and asmform.valid_ref({"document": v, "seq": 0}) is not None


def _row(r, components: set[str]) -> dict | None:
    """One row of `/references` rebuilt from the fields it may have (the plan's shape), or None when any of them is
    missing or of the wrong type, or the component is not in the assembly."""
    if not isinstance(r, dict) or not isinstance(r.get("component"), str) or r["component"] not in components:
        return None
    d, pinned = r.get("document"), r.get("pinned")
    if not isinstance(d, dict) or not _doc_id(d.get("id")) or not isinstance(pinned, dict) or not _int(
            pinned.get("seq")):
        return None
    if d.get("accessible") is False:  # (one this user cannot open: nothing more is told, nothing more is kept)
        return {"component": r["component"], "document": {"id": d["id"], "accessible": False},
                "pinned": {"seq": pinned["seq"]}}
    if d.get("accessible") is not True or d.get("kind") not in KINDS or not _text(d.get("name")) or not _text(
            d.get("project_id")) or not isinstance(d.get("deleted"), bool):
        return None
    versions = pinned.get("versions")
    if not isinstance(versions, list) or len(versions) > 1000 or not all(_text(v) and v for v in versions):
        return None
    lv = r.get("latest_version")
    if lv is not None and not (isinstance(lv, dict) and _text(lv.get("id")) and _text(lv.get("name")) and lv.get(
            "name") and _int(lv.get("seq"))):
        return None
    if not _int(r.get("head_seq")) or not _int(r.get("changes_since_pinned")):
        return None
    if not isinstance(r.get("update_available"), bool) or not isinstance(r.get("newer_edits"), bool):
        return None
    return {"component": r["component"],
            "document": {"id": d["id"], "name": d["name"], "project_id": d["project_id"], "kind": d["kind"],
                         "accessible": True, "deleted": d["deleted"]},
            "pinned": {"seq": pinned["seq"], "versions": list(versions)},
            "head_seq": r["head_seq"],
            "latest_version": None if lv is None else {"id": lv["id"], "name": lv["name"], "seq": lv["seq"]},
            "update_available": r["update_available"], "newer_edits": r["newer_edits"],
            "changes_since_pinned": r["changes_since_pinned"]}


def valid_rows(rows, components: set[str]) -> list[dict]:
    """The rows of an answer that have the plan's shape and name a component of the assembly (ids in `components`);
    the rest are dropped."""
    if not isinstance(rows, list):
        return []
    out = []
    for r in rows[:MAX_ROWS]:
        got = _row(r, components)
        if got is not None:
            out.append(got)
    return out


def _component_ids(client) -> set[str]:
    with client.mu:
        live = client.engine.live()
    comps = live.get("components") if isinstance(live, dict) else None
    return {c["id"] for c in comps if isinstance(c, dict) and isinstance(c.get("id"), str)} if isinstance(
        comps, list) else set()


def kept_form(got: dict) -> dict:
    """What the store's meta keeps of a check: only the rows the banner, the markers and keep_deleted use (a
    document this user can open that moved on, or that is deleted), at most META_ROWS of them; the rest (rows with
    nothing new, rows of documents this user cannot open) are left out, as they show nothing."""
    rows = [r for r in got.get("rows") or [] if r["document"].get("accessible") and (
        r["document"].get("deleted") or r.get("newer_edits") or r.get("update_available"))]
    return {"time": got["time"], "rows": rows[:META_ROWS]}


def load_kept(client) -> None:
    """The last check kept in the store's meta (offline, after a restart), unless a check came first."""
    if client.references is not None or client.store is None:
        return
    try:
        kept = (client.store.read_meta() or {}).get("references")
    except (OSError, ValueError):
        return
    if not isinstance(kept, dict) or not isinstance(kept.get("time"), (int, float)) or isinstance(kept["time"], bool):
        return
    client.references = {"time": float(kept["time"]), "rows": valid_rows(kept.get("rows"), _component_ids(client))}
    _deleted(client)


# ------------------------------------------------------------------------------------------------ checking


def http_get(client) -> Get:
    """`GET /api/documents/{id}/references` on the client's server with the saved sign-in: the answer's JSON.
    states.Offline when it cannot be had (not signed in to that server, no network, an error answer)."""
    def get(doc_id: str) -> list:
        if S.lock_held():
            raise RuntimeError(R.LOCK_MESSAGE)
        from openswx.collab import auth
        try:
            tok = auth.token_for(client.server)
        except auth.AuthError:
            tok = None
        if not tok:
            raise ST.Offline("not signed in to this assembly's server")
        with auth.shared(client.server, tok) as c:
            try:
                r = R._get(c, f"/api/documents/{quote(doc_id, safe='')}/references")
            except ST.Gone as exc:
                raise ST.Offline("the server does not show this assembly's references") from exc
            try:
                return r.json()
            except (ValueError, RecursionError) as exc:
                raise ST.Offline("the server's answer is not JSON") from exc
    return get


def get_for(client) -> Get:
    """How the checker asks the server (tests put a fake here)."""
    return http_get(client)


def check(client, get: Get | None = None) -> None:
    """Ask the server what the assembly's components are pinned to and whether those documents moved on (never
    under the command lock: RuntimeError). Offline, or an answer that cannot be used, keeps the last check."""
    if S.lock_held():
        raise RuntimeError(R.LOCK_MESSAGE)
    if client.closed:
        return
    get = get or get_for(client)
    try:
        answer = get(client.doc_id)
    except (ST.Offline, ST.Gone):
        return
    except Exception:  # noqa: BLE001 - the last check stays
        log.exception("could not check the parts of %s for newer changes", client.doc_id)
        return
    if client.closed:
        return
    try:
        rows = valid_rows(answer, _component_ids(client))
    except (RuntimeError, RecursionError):  # (EngineStopped is a RuntimeError)
        log.exception("could not read the components of %s", client.doc_id)
        return
    got = {"time": time.time(), "rows": rows}
    with client.mu:
        if client.closed:
            return
        client.references = got
        if client.store is not None:
            try:
                client.store.write_meta(references=kept_form(got))
            except OSError:
                log.exception("could not keep the update check of %s", client.doc_id)
    _deleted(client)
    D.changed()


def _deleted(client) -> None:
    """Documents deleted but that this user could open stay in the state cache while pinned and are shown marked:
    when that set changed, the assembly is shown again (by the applier, from memory and the cache)."""
    with client.mu:
        rows = (client.references or {}).get("rows") or []
        now = {r["document"]["id"] for r in rows if r["document"].get("accessible") and r["document"].get("deleted")}
        if now == client.deleted or client.closed:
            return
        client.deleted = now
        client._reload_due = True
    D.APPLIER.poke()


class _Checker:
    """One thread for every open cloud assembly: a check when poked, and every CHECK_EVERY seconds. It ends when no
    assembly is left to check; a closing assembly waits (a little) for a check of it that is running."""

    def __init__(self):
        self._mu = threading.Lock()
        self._idle = threading.Condition(self._mu)
        self._wake = threading.Event()
        self._clients: dict[int, object] = {}  # (id -> client: the open assemblies)
        self._due: dict[int, tuple] = {}  # (poked, not yet checked: id -> (client, not before: monotonic time))
        self._last: dict[int, float] = {}
        self._running = None
        self._thread: threading.Thread | None = None

    def _start(self) -> None:
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(target=self._run, name="openswx-collab-updates", daemon=True)
            self._thread.start()

    def add(self, client) -> None:
        """Check `client` every CHECK_EVERY seconds from now on."""
        with self._mu:
            if client.closed:
                return
            self._clients[id(client)] = client
            self._last.setdefault(id(client), time.monotonic())
            self._start()

    def poke(self, client, throttle: bool = False) -> None:
        """Check `client` now (on the checker's thread; a check already waiting is not doubled). throttle: not
        sooner than MIN_GAP seconds after its last check (pokes meanwhile make one check at the end of the gap)."""
        with self._mu:
            if client.closed:
                return
            self._clients[id(client)] = client
            at = self._last.get(id(client), 0.0) + MIN_GAP if throttle else 0.0
            old = self._due.get(id(client))
            self._due[id(client)] = (client, at if old is None else min(old[1], at))
            self._start()
        self._wake.set()

    def remove(self, client, wait: float = CLOSE_WAIT) -> None:
        """`client` closed: never checked again; a check of it that is running is waited for, at most `wait` s."""
        end = time.monotonic() + wait
        with self._mu:
            for d in (self._clients, self._due, self._last):
                d.pop(id(client), None)
            while self._running is client and time.monotonic() < end:
                self._idle.wait(max(0.0, end - time.monotonic()))
        self._wake.set()

    def settle(self, timeout: float = 10.0) -> bool:
        """Wait until no check is waiting or running (tests). False when it did not come to rest in time."""
        end = time.monotonic() + timeout
        with self._mu:
            while (self._due or self._running is not None) and time.monotonic() < end:
                self._idle.wait(min(0.05, max(0.0, end - time.monotonic())))
            return not self._due and self._running is None

    def _next(self):
        """(the client to check now or None, how long to sleep otherwise); (None, None) when the thread ends."""
        now = time.monotonic()
        wait = None
        for k, (c, at) in list(self._due.items()):
            if c.closed:
                del self._due[k]
            elif at <= now:
                del self._due[k]
                return c, 0.0
            else:
                wait = at - now if wait is None else min(wait, at - now)
        for k, c in list(self._clients.items()):
            if c.closed:
                for d in (self._clients, self._last):
                    d.pop(k, None)
        if not self._clients:
            self._thread = None
            self._idle.notify_all()
            return None, None
        every = CHECK_EVERY
        due = min(self._last.get(k, now) + every for k in self._clients)
        if due <= now:
            k = min(self._clients, key=lambda k: self._last.get(k, now))
            return self._clients[k], 0.0
        return None, min(due - now, 60.0, *([wait] if wait is not None else []))

    def _run(self) -> None:
        while True:
            with self._mu:
                client, sleep = self._next()
                if client is None and sleep is None:
                    return
                self._running = client
            if client is None:
                self._wake.wait(sleep)
                self._wake.clear()
                continue
            try:
                check(client)
            except Exception:  # noqa: BLE001 - the next check tries again
                log.exception("the update check of %s failed", client.doc_id)
            finally:
                with self._mu:
                    self._running = None
                    if id(client) in self._clients:
                        self._last[id(client)] = time.monotonic()
                    self._idle.notify_all()


CHECKER = _Checker()


def poke(client, throttle: bool = False) -> None:
    CHECKER.poke(client, throttle)


# ------------------------------------------------------------------------------------------------ showing


def _components(client) -> dict[str, tuple[str, tuple | None, bool]]:
    """Component id -> (name, (document, seq) it is pinned to, derived) of the open assembly."""
    doc = client.doc
    if doc is None:
        return {}
    return {c.id: (c.name, c.state_key, bool(c.derived)) for c in doc._all_components()}


def _live_rows(client) -> list[tuple[dict, str]]:
    """(row, component name) of each row about a document this user can open that has moved on, whose component
    is still pinned where the row says (a row a local update has made stale does not count)."""
    rows = (client.references or {}).get("rows") or []
    comps = _components(client)
    out = []
    for r in rows:
        d = r["document"]
        if not d.get("accessible") or d.get("deleted") or not (r.get("newer_edits") or r.get("update_available")):
            continue
        got = comps.get(r["component"])
        if got is None or got[1] != (d["id"], r["pinned"]["seq"]):
            continue
        out.append((r, got[0]))
    return out


def newer(client) -> list[dict]:
    """One entry per document (this user can open) with newer edits or a newer named version than a component's
    pin: {document, name, kind, components: [names], pinned: {seq, versions} (the oldest pin), head_seq,
    latest_version, update: "version" | "edits", changes}."""
    by_doc: dict[str, dict] = {}
    for r, name in _live_rows(client):
        d = r["document"]
        e = by_doc.get(d["id"])
        if e is None or r["pinned"]["seq"] < e["pinned"]["seq"]:
            names = e["components"] if e is not None else []
            update = "version" if r["update_available"] or (e is not None and e["update"] == "version") else "edits"
            e = by_doc[d["id"]] = {"document": d["id"], "name": d["name"], "kind": d["kind"], "components": names,
                                   "pinned": dict(r["pinned"]), "head_seq": r["head_seq"],
                                   "latest_version": r["latest_version"], "update": update,
                                   "changes": r["changes_since_pinned"]}
        elif r["update_available"]:
            e["update"] = "version"
        e["components"].append(name)
    return list(by_doc.values())


def marks(client) -> dict[str, str]:
    """Component id -> "version" (a named version newer than its pin) or "edits" (newer edits). By id: a peer can
    write two components one name."""
    return {r["component"]: "version" if r["update_available"] else "edits" for r, _ in _live_rows(client)}


def _viewer(client) -> bool:
    """Whether the assembly is view only, for any reason (a viewer, read only, held, a newer format or a newer part
    anywhere in its tree): no Review, no update."""
    return client.view_only() is not None


def _refuse_view_only(client, what: str) -> None:
    vo = client.view_only()
    if vo is not None:
        raise DocumentError(f"{what}: this assembly is view only. {vo['message']}")


def banner(client) -> dict | None:
    """{"text": "N parts have newer changes", "as_of": the check's time when it is an earlier one shown offline,
    "review": whether Review and Update all are offered (not to a viewer, not offline)}, or None."""
    n = len(newer(client))
    if not n:
        return None
    online = client.online
    return {"text": "1 part has newer changes" if n == 1 else f"{n} parts have newer changes",
            "as_of": None if online else client.references["time"], "review": online and not _viewer(client)}


# ------------------------------------------------------------------------------------------------ review


def _active():
    """The active cloud assembly's client and document (DocumentError otherwise)."""
    doc = S.APP.documents.get(S.APP.active) if S.APP.active else None
    c = D.client_for(doc)
    if c is None or c.KIND != "assembly":
        raise DocumentError("the active document is not a cloud assembly: open one with collab_open")
    return c, doc


def _can_let_go() -> bool:
    return S.can_unlock()


@contextlib.contextmanager
def _held(client):
    """Remote frames wait (the client's `busy` count) while the command lets go of the lock and until it ends; the
    count is taken back whatever happens, and the applier woken."""
    client.busy += 1
    try:
        yield
    finally:
        client.busy = max(0, client.busy - 1)
        D.APPLIER.poke()


def _entries(client, components) -> list[dict]:
    """newer() for the components named (each must be one), or all of it."""
    entries = newer(client)
    if components is None:
        return entries
    if not isinstance(components, list) or len(components) > MAX_ROWS or not all(
            isinstance(n, str) for n in components):
        raise DocumentError("components: a list of component names")
    names = {c.name for c in client.doc._all_components()}
    for n in components:
        if n not in names:
            raise DocumentError(f"no component {n!r}"[:300])
    want = set(components)
    hits = [e for e in entries if want & set(e["components"])]
    lacking = sorted(want - {n for e in hits for n in e["components"]})
    if lacking:
        raise DocumentError(f"no newer changes for {', '.join(lacking)}"[:300])
    return hits


def _targets(e: dict) -> list[dict]:
    """The latest, then the latest named version where it is newer than the pin and not the latest itself."""
    out = [{"seq": e["head_seq"], "label": "latest"}]
    lv = e["latest_version"]
    if lv is not None and e["pinned"]["seq"] < lv["seq"] < e["head_seq"]:
        out.append({"seq": lv["seq"], "label": lv["name"]})
    return out


def _fetch(client, refs: list) -> R.Resolved:
    """The trees of `refs` fetched into the client's cache (the lock let go by the caller)."""
    from openswx.collab import asmdoc
    return R.resolve(refs, client.cache, asmdoc.fetch_for(client.server, client.cache),
                     keep_deleted=frozenset(client.deleted))


def _json(client, path: str, params: dict | None = None):
    """GET `path` on the client's server (the lock let go by the caller): the JSON answer, or None."""
    from openswx.collab import auth
    if S.lock_held():
        raise RuntimeError(R.LOCK_MESSAGE)
    try:
        with auth.shared(client.server) as c:
            return R._get(c, path, params=params).json()
    except (ST.Offline, ST.Gone, ValueError, RecursionError, auth.AuthError):
        return None


def _history(client, e: dict) -> tuple[list[str], float | None]:
    """(authors, the time of the last change) between the pin and the newest target: one history call."""
    top = max(t["seq"] for t in _targets(e))
    rows = _json(client, f"/api/documents/{e['document']}/history",
                 {"after": e["pinned"]["seq"], "before": top + 1, "limit": 500})
    authors: list[str] = []
    last = None
    for h in rows if isinstance(rows, list) else ():
        if not isinstance(h, dict):
            continue
        name = h.get("author_name")
        if not _text(name) or not name:
            a = h.get("author")
            name = a.get("name") if isinstance(a, dict) else None
        if _text(name) and name and name not in authors:
            authors.append(name)
        t = h.get("time")
        if isinstance(t, (int, float)) and not isinstance(t, bool) and t == t and abs(t) != float("inf"):
            last = t if last is None else max(last, t)
    return authors, last


def _nested(client, e: dict) -> int | None:
    """How many documents a subassembly's own components have with newer changes (its `/references`)."""
    rows = _json(client, f"/api/documents/{e['document']}/references")
    if not isinstance(rows, list):
        return None
    docs = set()
    for r in rows[:MAX_ROWS]:
        if not isinstance(r, dict) or not isinstance(r.get("component"), str):
            continue
        got = _row(r, {r["component"]})
        if got is not None and got["document"]["accessible"] and not got["document"]["deleted"] and (
                got["newer_edits"] or got["update_available"]):
            docs.add(got["document"]["id"])
    return len(docs)


def reusable_docs(prev, filled: dict) -> dict:
    """The documents an assembly already made for pinned states that `filled` can use as they are (load_dict's
    `docs`): a part's (its state never changes), a subassembly's when its filled content is the same."""
    from openswx.core.assembly import FORMAT as ASM_FORMAT
    made: dict = {}
    for c in prev._all_components():
        key = c.state_key
        d = c._doc if c._doc is not None else (c._share._doc if c._share is not None else None)
        if key is not None and not c.placeholder and d is not None:
            made.setdefault(key, (c.part, c.is_subassembly, d))
    docs: dict = {}
    for cd in filled.get("components") or []:
        key = asmform.valid_ref(cd.get("ref")) if isinstance(cd, dict) and "~placeholder" not in cd else None
        old = made.get(key) if key is not None else None
        if old is None or key in docs:
            continue
        part = cd.get("part")
        sub = isinstance(part, dict) and part.get("format") == ASM_FORMAT
        if old[1] == sub and (not sub or old[0] == part):
            docs[key] = old[2]
    return docs


def _mate_names(mate: dict) -> set:
    return {mate[k].get("component") for k in ("a", "b", "a2", "b2") if isinstance(mate.get(k), dict)}


def _would_fail(client, asm, cont: dict, doc_id: str, comps: set[str], pins: set, seq: int, known: dict) -> list[str]:
    """The mates naming one of `comps` that fail once the components of `cont` (the assembly as the command read it)
    pinned to `pins` of `doc_id` show state `seq`: a scratch copy filled from the cache and solved (the lock held:
    nothing is fetched)."""
    from openswx.collab import asmdoc
    from openswx.core.assembly import AssemblyDocument
    scratch = {**cont, "components": []}
    for cd in cont.get("components") or []:
        r = asmform.valid_ref(cd.get("ref")) if isinstance(cd, dict) else None
        if r is not None and r[0] == doc_id and r in pins:
            cd = {**cd, "ref": {"document": doc_id, "seq": seq}}
        scratch["components"].append(cd)

    def state(d: str, s: int):
        return known.get((d, s)) or client.cache.get(d, s)
    filled = asmdoc.bound_expansion(asmform.fill(scratch, state, lambda d, s: "not_here"))
    trial = AssemblyDocument(asm.name)
    trial.load_dict(filled, solve=True, docs=reusable_docs(asm, filled), cloud=True)  # (documents of immutable states only)
    failing = set(trial.status.get("failing", []))
    return [m["name"] for m in trial.mates if isinstance(m, dict) and m.get("name") in failing
            and _mate_names(m) & comps]


def _pins_in(cont: dict, e: dict) -> set:
    """(document, seq) of the pins of `e`'s document that its components have in `cont`."""
    names = set(e["components"])
    out = set()
    for cd in cont.get("components") or []:
        r = asmform.valid_ref(cd.get("ref")) if isinstance(cd, dict) else None
        if r is not None and r[0] == e["document"] and cd.get("name") in names:
            out.add(r)
    return out


def review(components: list[str] | None = None) -> dict:
    """collab_updates (the command lock held, as a command). Remote frames wait while it lets go of the lock (the
    client's `busy`), so the assembly it read before (`cont`) is still the one shown when it is tried."""
    client, asm = _active()
    _refuse_view_only(client, "collab_updates")
    if not _can_let_go():
        raise DocumentError("collab_updates asks the collaboration server, so it cannot run inside a batch or another "
                            "command: call it on its own")
    if not client.online:
        raise DocumentError("reviewing newer changes needs the collaboration server")
    with _held(client):
        entries = _entries(client, components)
        cont = D.plain(asm.to_dict(cloud=True))
        refs_time = (client.references or {}).get("time")
        pins = {e["document"]: _pins_in(cont, e) for e in entries}
        found: dict = {}
        with S.unlocked():
            for e in entries:
                targets = _targets(e)
                res = _fetch(client, [(e["document"], t["seq"]) for t in targets])
                for t in targets:
                    key = (e["document"], t["seq"])
                    uses = key in res.states and client.doc_id in _contains(client, res, key)
                    t["cannot"] = CANNOT if uses else None
                authors, last = _history(client, e)
                found[e["document"]] = {"targets": targets, "res": res, "authors": authors, "last_time": last,
                                        "nested_updates": _nested(client, e) if e["kind"] == "assembly" else None}
        if not any(d is asm for d in S.APP.documents.values()) or D.client_for(asm) is not client:
            raise DocumentError(f"{asm.name} was closed meanwhile")
        out = []
        for e in entries:
            f = found[e["document"]]
            failing = {}
            for t in f["targets"]:
                key = (e["document"], t["seq"])
                if t["cannot"]:
                    continue
                if key not in f["res"].states:
                    t["error"] = "this state could not be had (no access, deleted, or the server could not be reached)"
                    continue
                moving = set(_moving(pins[e["document"]], t["seq"]))  # (exactly what collab_update would move)
                comps = {cd.get("name") for cd in cont.get("components") or []
                         if isinstance(cd, dict) and asmform.valid_ref(cd.get("ref")) in moving}
                try:
                    failing[str(t["seq"])] = _would_fail(client, asm, cont, e["document"], comps, moving, t["seq"],
                                                         f["res"].states)
                except Exception as exc:  # noqa: BLE001 - said on the target, never dropped silently
                    log.exception("could not try %s at seq %s", e["name"], t["seq"])
                    t["error"] = f"could not be tried: {type(exc).__name__}: {exc}"[:300]
            latest = next(t for t in f["targets"] if t["label"] == "latest")
            out.append({**e, "targets": f["targets"], "authors": f["authors"], "last_time": f["last_time"],
                        "failing": failing, "cannot": latest["cannot"], "nested_updates": f["nested_updates"]})
    return {"as_of": refs_time, "documents": out}


def _contains(client, res: R.Resolved, key) -> set[str]:
    """Every document the tree of state `key` uses (from what `res` holds and the cache)."""
    seen, stack, out = set(), [key], set()
    while stack:
        k = stack.pop()
        if k in seen or len(seen) > asmform.MAX_STATES:
            continue
        seen.add(k)
        st = res.states.get(k) or client.cache.get(*k)
        if not isinstance(st, dict):
            continue
        for r in asmform.refs_of(st):
            out.add(r[0])
            stack.append(r)
    return out


# ------------------------------------------------------------------------------------------------ updating


def _target_seq(e: dict, target) -> int:
    """The seq `target` means for entry `e`'s document."""
    if target == "latest":
        return e["head_seq"]
    lv = e["latest_version"]
    if target == "version":
        if lv is None:
            raise DocumentError(f"{e['name']} has no named version")
        return lv["seq"]
    if target > e["head_seq"]:
        raise DocumentError(f"{e['name']} has no state {target} (its latest is {e['head_seq']})")
    return target


def _moving(pins, seq: int) -> list[tuple]:
    """The pins (document, seq) an update to `seq` moves: those older than it (an update never moves one back)."""
    return sorted(p for p in pins if p[1] < seq)


def _groups(asm, e: dict, chosen: set | None) -> list[tuple]:
    """The pins (document, seq) of `e`'s document held by the chosen components (all of `e`'s when None)."""
    names = set(e["components"]) if chosen is None else set(e["components"]) & chosen
    return sorted({c.state_key for c in asm._all_components() if c.name in names and c.state_key is not None
                   and c.state_key[0] == e["document"]})


def update(components: list[str] | None = None, target="latest") -> dict:
    """collab_update (the command lock held, as a command). An update never moves a component back: each pin of
    a document older than the target goes to it, the others stay. Remote frames wait (`busy`) from before the
    command reads the assembly until its change is made."""
    from openswx.collab import commands_collab as cc
    client, asm = _active()
    if not client.online:
        raise DocumentError(OFFLINE_UPDATE)
    _refuse_view_only(client, "collab_update")
    if not _can_let_go():
        raise DocumentError("collab_update fetches the newer states from the collaboration server, so it cannot run "
                            "inside a batch or another command: call it on its own")
    if isinstance(target, bool) or not (target in ("latest", "version") or _int(target)):
        raise DocumentError("target: 'latest', 'version' or a change number (a whole number from 0)")
    with _held(client):
        entries = _entries(client, components)
        if not entries:
            raise DocumentError("no component has newer changes")
        chosen = set(components) if components is not None else None
        plan = []  # (entry, [pins older than the target], seq, version)
        for e in entries:
            seq = _target_seq(e, target)
            groups = _groups(asm, e, chosen)
            older = _moving(groups, seq)
            if not older:
                what = "its latest named version" if target == "version" else f"seq {seq}"
                pinned = ", ".join(str(g[1]) for g in groups)
                raise DocumentError(f"{e['name']}: {what} is not newer than where its components are pinned (seq "
                                    f"{pinned}): an update never moves a component back")
            lv = e["latest_version"]
            plan.append((e, older, seq, lv["name"] if lv is not None and lv["seq"] == seq else None))
        with S.unlocked():
            res = _fetch(client, [(e["document"], seq) for e, _, seq, _ in plan])
        for e, _, seq, _ in plan:
            key = (e["document"], seq)
            if key not in res.states:
                raise DocumentError(f"{e['name']} at seq {seq} could not be had (no access, deleted, or the server "
                                    f"could not be reached): nothing was updated")
            if client.doc_id in _contains(client, res, key):
                raise DocumentError(f"{e['name']}: {CANNOT}")
        if not any(d is asm for d in S.APP.documents.values()) or D.client_for(asm) is not client or not asm.cloud:
            raise DocumentError(f"{asm.name} was closed meanwhile: nothing was changed")
        if not client._catch_up():
            raise DocumentError(f"{asm.name} could not be brought up to date: nothing was changed")
        client._prime()
        done: list[str] = []
        try:
            for e, pins, seq, version in plan:
                got = {"document_id": e["document"], "seq": seq, "content": res.states[(e["document"], seq)]}
                part = cc._state_part(got, client.cache)
                ref = {"document": e["document"], "seq": seq, **({"version": version} if version else {})}
                for pin in pins:  # (components another command re-pinned meanwhile are left alone)
                    lead = next((c for c in asm.components if c.state_key == tuple(pin) and not c.derived), None)
                    if lead is not None:
                        done += asm.replace_with_state(lead.name, part, ref, all_instances=True, need_body=False)
            if not done:
                raise DocumentError("those components were re-pinned meanwhile: nothing was changed")
            client._local("collab_update")
        except BaseException:
            client._reload()  # (nothing half-made stays on screen)
            raise
        client._set_tree([*(client.tree or []), *[list(k) for k in res.states], *[list(k) for k in res.missing]])
    poke(client)  # (the rows are stale now: ask again)
    return {"updated": done, "failing_mates": list(asm.status.get("failing", [])), "assembly": asm.summary()}
