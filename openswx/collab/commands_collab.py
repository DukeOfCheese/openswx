"""Live collaboration commands (collab_*): sign in to an openswx-collab server, share a part as a cloud document,
open one, and work with the others in it (locks, history, versions, presence).

They import nothing of the optional collab extra until they run, so they are listed (and documented) whether or
not it is installed; without it they say how to install it.
"""

from __future__ import annotations

import contextlib
import logging
import re
import threading
import time
from typing import Any, Literal

from openswx.core import inserted
from openswx.core.document import DocumentError
from openswx.session import ACCEPTS, APP, SIGN_IN_METHODS, by_agent, command, confine, lock_held, newer_format, unlocked
from openswx.collab import MISSING, available
from openswx.system import insertask, shares
from openswx.system.shareask import shown

log = logging.getLogger("openswx.collab")

__all__ = ["collab_sign_in", "collab_server_info", "collab_sign_out", "collab_status", "collab_projects", "collab_create_project",
           "collab_documents", "collab_enable", "collab_open", "collab_disable", "collab_lock", "collab_unlock",
           "collab_history", "collab_name_version", "collab_restore", "collab_presence", "collab_new_part",
           "collab_create_org", "collab_members", "collab_invite", "collab_cancel_invite", "collab_set_role",
           "collab_remove_member", "collab_accept_invite", "collab_project_members", "collab_set_project_role",
           "collab_remove_project_member", "collab_discard_held", "collab_revert", "collab_issues", "collab_issue_open",
           "collab_issue_apply", "collab_issue_dismiss", "collab_new_assembly", "collab_fetch_state",
           "collab_insertable", "collab_updates", "collab_update", "collab_apply_repins", "collab_libraries",
           "collab_set_library", "collab_copy_project", "collab_used_in"]


def _need():
    if not available():
        raise DocumentError(MISSING)
    from openswx.collab import auth
    from openswx.collab import doc as client
    return auth, client


@contextlib.contextmanager
def _server(url: str | None = None, unlock: bool = True):
    """An HTTP client signed in to the saved server (kept open between commands); network trouble becomes a plain
    error. unlock: other commands run while this waits for the server (the block must only talk to the server,
    not read or change open documents: read a document under the lock first, as share_part does)."""
    import httpx
    auth, _ = _need()
    url = url or auth.server()
    try:
        tok = insertask.token_for(url) if url else None
    except auth.AuthError as exc:
        raise DocumentError(str(exc)) from exc
    if not tok:
        raise DocumentError(auth.signed_out())
    try:
        with (unlocked() if unlock else contextlib.nullcontext()), auth.shared(url, tok) as c:
            yield c
    except httpx.HTTPError as exc:
        raise DocumentError(f"cannot reach {_where(url, exc)}: {exc}") from exc


def _where(url: str, exc: BaseException | None) -> str:
    """What could not be reached, for a message: the region, when it was one's own address."""
    from openswx.collab import regions
    address = getattr(exc, "address", None)
    if address and regions._address(address) != regions._address(url):
        name = regions.of(url).name_of(address)
        if name:
            return f"the region {name} ({address})"
    return f"the collaboration server at {url}"


def _busy(r) -> bool:
    """A read answered by a server that cannot serve now (a region or the directory is down), where the server has
    regions: as good as not reached, so what was saved here is used."""
    if r.status_code not in (502, 503, 504):
        return False
    from openswx.collab import auth, regions
    try:
        return r.request.method == "GET" and regions.of(auth.server()).had()
    except (AttributeError, RuntimeError):
        return False


def _ok(r, what: str):
    if r.status_code >= 300:
        auth, _ = _need()
        if r.status_code == 401:
            raise DocumentError(f"{what}: the server asks you to sign in again (collab_sign_in)")
        error = DocumentError(f"{what}: {auth.error_text(r)}")
        if _busy(r):
            import httpx
            cause = httpx.HTTPStatusError(str(error), request=r.request, response=r)
            cause.address = r.extensions.get("address")
            raise error from cause
        raise error
    return r.json() if r.content else None


def _client(document: str | None = None):
    _, client = _need()
    if document:  # (a cloud document by id, active or not)
        c = client.CLIENTS.get(document)
        if c is None or c.closed or c.doc is None:  # (without a document: still opening)
            raise DocumentError(f"no cloud document {document!r} is open")
        return c
    c = client.client_for(APP.active_doc)
    if c is None:
        raise DocumentError("the active document is not a cloud document: share it with collab_enable, or open one "
                            "with collab_open")
    return c


@command(mutates=False, category="collab")
def collab_sign_in(server: str, email: str | None = None, password: str | None = None,
                   provider: Literal["google", "github"] | None = None, invite: str | None = None) -> dict:
    """Sign in to an openswx-collab server for live collaboration (shared cloud documents). Give the server's
    address (e.g. https://collab.example.com) and either email + password, or provider 'google' / 'github' to sign
    in through the system browser (the command waits up to 5 minutes for the browser to come back; invite: an
    invitation token, for a first sign-in on a server that needs one; a new user signs in at the address in the
    invite link, as only that address knows the invitation; only the user gives one, in the openswx window). The server and a session
    token are kept in the openswx home folder, so this is needed once per machine. Returns {server, user}."""
    if invite is not None:
        _only_the_user_accepts()
    auth, _ = _need()
    if provider is not None:
        with unlocked():  # (the user is busy in the browser: openswx stays usable meanwhile)
            return auth.sign_in_browser(server, provider, invite=invite)
    if not email or not password:
        raise DocumentError("give email and password, or provider='google' / 'github'")
    try:
        with unlocked():  # (talks to the server only: other commands run meanwhile)
            return auth.sign_in_password(server, email, password)
    except Exception as exc:  # noqa: BLE001 - network trouble, said plainly
        if isinstance(exc, (DocumentError, ValueError)):
            raise
        raise DocumentError(f"cannot reach the collaboration server at {server}: {exc}") from exc


@command(mutates=False, category="collab")
def collab_server_info(server: str) -> dict:
    """What a collaboration server offers before anyone signs in, as a sign-in dialog needs it: its name and
    version, the protocol it speaks, how accounts are made (registration: e.g. 'open' or 'invite') and the
    browser sign-in providers it has set up (oauth: e.g. ['google', 'github']; empty: email and password only).
    server: its address, e.g. https://collab.example.com. Returns that, with the address as used (server)."""
    import httpx
    auth, _ = _need()
    try:
        url = auth.normalise(server)
        with unlocked(), auth.http(url, "") as c:  # (a slow server never holds up other commands)
            r = c.get("/api/server")
    except httpx.HTTPError as exc:
        raise DocumentError(f"cannot reach the collaboration server at {server}: {exc}") from exc
    info = _ok(r, "asking the server what it offers")
    if not isinstance(info, dict):
        raise DocumentError(f"{server} did not answer like an openswx-collab server")
    out = {**info, "server": url}
    try:
        proto = int(info.get("protocol") or 1)
    except (TypeError, ValueError):
        proto = 1
    if proto < PROTOCOL:
        out["too_old"] = True
        out["message"] = " ".join(f"{info.get('name') or 'This server'} {info.get('version') or ''} speaks "
                                  f"collaboration protocol {proto}; this openswx needs protocol {PROTOCOL}: the "
                                  f"server must be updated".split())
    return out


PROTOCOL = 2  # the collaboration protocol this openswx speaks (docs/protocol.md of openswx-collab)
KINDS = ("part", "assembly")  # the kinds of cloud document openswx opens
ASSEMBLY_ON_ITS_OWN = ("an assembly goes into the Cloud with the parts it uses: collab_enable on the open assembly, "
                       "or files_move")


def _auth_call(fn, *args, **kw):
    """Run an auth call (it only talks to the server: without the command lock), saying network and server
    refusals plainly."""
    auth, _ = _need()
    try:
        with unlocked():
            return fn(*args, **kw)
    except auth.AuthError as exc:
        raise DocumentError(str(exc)) from exc
    except Exception as exc:  # noqa: BLE001 - network trouble
        if isinstance(exc, (DocumentError, ValueError)):
            raise
        raise DocumentError(f"cannot reach the collaboration server: {exc}") from exc


@command(mutates=False, category="collab")
def collab_sign_in_methods() -> dict:
    """The ways into the signed-in collaboration account: which of Google and GitHub are linked (providers) and
    whether it has a password (has_password)."""
    auth, _ = _need()
    return _auth_call(auth.providers)


def _only_the_user_changes_sign_in() -> None:
    if by_agent():
        raise DocumentError(SIGN_IN_METHODS)


@command(mutates=False, category="collab", mcp=False)
def collab_link_provider(provider: Literal["google", "github"], password: str | None = None) -> dict:
    """Add Google or GitHub sign-in to the signed-in collaboration account, through the system browser (the
    command waits up to 5 minutes for it). password: the account's password (needed if it has one; an account
    without one needs a sign-in from the last ten minutes instead). Afterwards that provider signs in to this
    account. Only the user does this, in the openswx window. Returns {linked, user}."""
    _only_the_user_changes_sign_in()
    auth, _ = _need()
    return _auth_call(auth.link_provider, provider, password)  # (the user is busy in the browser: openswx stays usable)


@command(mutates=False, category="collab", mcp=False)
def collab_unlink_provider(provider: Literal["google", "github"], password: str | None = None) -> dict:
    """Stop Google or GitHub signing in to the collaboration account. password: the account's password if it
    has one. The last way into an account cannot be removed. Only the user does this, in the openswx window.
    Returns the remaining sign-in methods."""
    _only_the_user_changes_sign_in()
    auth, _ = _need()
    return _auth_call(auth.unlink_provider, provider, password)


@command(mutates=False, category="collab")
def collab_sign_out() -> dict:
    """Sign out of the collaboration server: every cloud document stops syncing (each stays open as a local copy)
    and the saved session token is deleted."""
    auth, client = _need()
    stopped = [c.part_name() for c in list(client.CLIENTS.values())]  # (a part still waiting for its welcome has no doc yet)
    for c in list(client.CLIENTS.values()):
        c.close()
    tok, url = auth.forget()  # (with the clients closed, under the command lock: nothing opens in between)
    with _MEMO_MU:
        _PINS.clear()  # (what was fetched for that account)
        _NAMES.clear()
    with unlocked():  # (ending the session on the server: other commands run meanwhile)
        auth.logout(url, tok)
    return {"signed_out": tok is not None, "stopped": stopped}


@command(mutates=False, category="collab")
def collab_status() -> dict:
    """Live collaboration status: the server and who is signed in, and for every open cloud document its
    connection state, sequence number (seq), role, the other people in it (peers, with their presence and
    drafts), locks (who is editing which feature), features broken by someone's change (broken: feature id ->
    {error, by_name, command}), refused changes (conflicts: who changed what first), recent changes from others,
    how many of your changes are still waiting for the server (pending), and its sync state (sync_state, in
    exactly these words: "Up to date", "N waiting", "Offline, N waiting", "View only", "Sync issue" or "Out of
    date"; sync_issues counts what needs you), and view_only: null, or why you can only look at it ({"reason":
    "viewer" | "read_only" | "newer_format" | "held", "message": the banner's words}; edits to it are refused
    with them). message: only when the saved server cannot be used, and why. Documents are keyed by document_id (two may share a name); "active" is the active document's id."""
    if not available():
        return {"available": False, "message": MISSING, "server": None, "user": None, "documents": []}
    auth, client = _need()
    active = client.client_for(APP.documents.get(APP.active)) if APP.active else None
    why = auth.unusable()
    return {"available": True, "server": auth.server(), "user": auth.user(), "signed_in": auth.token() is not None, **({"message": why} if why else {}),
            "active": active.document_id if active else None, **client.status()}


@command(mutates=False, category="collab")
def collab_projects() -> dict:
    """The organisations and projects you can use on the collaboration server: [{id, name, role, projects:
    [{id, name, role, kind}]}]. A project is where collab_enable puts a shared document; kind is "project" or
    "library" (a library holds the organisation's shared parts: collab_libraries lists them). When the server cannot be
    reached, the list last seen here is given, with offline: true and saved_at (the time it was seen). On a server
    with several regions, an organisation whose region cannot be reached has unavailable: true and the projects seen
    here last; the others are listed as usual."""
    def fetch():
        with _server() as s:
            return _fetch_orgs(s)
    orgs, offline = _listing("orgs", "", fetch)
    return {"orgs": orgs, **offline}


def _fetch_orgs(s, failed: dict | None = None) -> list:
    """The organisations with their projects ([{id, name, role, projects: [{id, name, org_id, role, kind}]}]), as the
    collab_orgs and the file browser's Cloud root (files/cloud.py) list and save them. failed: when given, an organisation whose
    projects cannot be listed is unavailable, as one in a region that does not answer, and its error is put there by its id."""
    import httpx
    orgs = _ok(s.get("/api/orgs", timeout=_listing_timeout()), "listing organisations")
    saved, out, dead = None, [], set()
    for o in orgs:
        try:
            got = _org_projects(s, o, dead)
        except (DocumentError, httpx.HTTPError, ValueError) as exc:
            if failed is None:
                raise
            failed[o["id"]], got = exc, None
        if got is _GONE:
            continue
        out.append(o)
        if got is None:  # (its region does not answer: the projects seen last, and the rest is listed)
            saved = _saved_projects() if saved is None else saved
            o["projects"], o["unavailable"] = saved.get(o["id"], []), True
            continue
        o["projects"] = got
        for p in o["projects"]:  # (a server that does not know libraries says no kind: a plain project)
            if isinstance(p, dict) and p.get("kind") not in ("project", "library"):
                p["kind"] = "project"
    return out


def _orgs_around(s, project_id: str | None = None) -> list:
    """`_fetch_orgs` for a question that compares names. Only the organisation that has the project may fail it."""
    failed: dict = {}
    orgs = _fetch_orgs(s, failed)
    if project_id is not None and failed:
        mine = next((o["id"] for o in orgs for p in o["projects"] if isinstance(p, dict) and p.get("id") == project_id), None)
        why = failed.get(mine) if mine is not None else next(iter(failed.values()))  # (in none: it may be in one that failed)
        if why is not None:
            raise why
    return orgs


_GONE = object()


def _listing_timeout():
    """A region that is down is given up on quickly: one is asked for every organisation. An ordinary server keeps
    the client's own limit."""
    import httpx

    from openswx.collab import auth, regions
    return httpx.Timeout(30.0, connect=5.0) if regions.of(auth.server()).had() else httpx.USE_CLIENT_DEFAULT


def _org_projects(s, o: dict, dead: set):
    """An organisation's projects. When the server has several regions, a failure is that organisation's alone:
    None when its region could not be asked, _GONE when the server says there is no such organisation. `dead`: the
    addresses that did not answer in this pass, which are not asked again."""
    import httpx

    from openswx.collab import auth, regions
    home = regions.of(auth.server())
    at = regions._address(o.get("api_base"))
    if regions.unlisted(o) or at is not None and at in dead:  # (nowhere to ask, or it did not answer just now)
        return None
    several = home.several()
    try:
        r = s.get(f"/api/orgs/{o['id']}/projects", timeout=_listing_timeout())
    except httpx.HTTPError as exc:
        if not several:
            raise
        if isinstance(exc, httpx.TransportError) and (down := regions._address(getattr(exc, "address", None))):
            dead.add(down)
        return None
    if r.status_code == 421 and home.had():  # (in a region that cannot be asked, even with only one accepted)
        return None
    if several and (r.status_code in (408, 425, 429) or r.status_code >= 500):
        return None
    if several and r.status_code == 404:
        return _GONE if regions._own_error(r) else None
    return _ok(r, "listing projects")


def _saved_projects() -> dict:
    """Organisation id -> its projects as listed last on this computer for this account."""
    from openswx.collab import store
    host = _host()
    kept = (store.cached_listing(host).get("orgs") or {}).get("") if host else None
    if not isinstance(kept, dict) or kept.get("user") != _me() or not isinstance(kept.get("data"), list):
        return {}
    return {o.get("id"): o["projects"] for o in kept["data"]
            if isinstance(o, dict) and isinstance(o.get("projects"), list)}


def _remember(document_id: str, info: dict, url: str | None) -> None:
    """Put a cloud part or assembly in Recent, by its id (it keeps its entry when it is renamed or moved)."""
    from openswx.files import cloud
    from openswx.system import recent
    kind = info.get("kind") if info.get("kind") in KINDS else "part"
    try:
        recent.add(doc_id=document_id, kind=kind, name=info.get("name"), server=url,
                   folder=cloud.cached_place(url, info.get("project_id"), info.get("folder_id")) or None)
    except ValueError:
        pass  # (an id Recent cannot keep: the open still stands)


def _host() -> str | None:
    from openswx.collab import auth, ids
    url = auth.server()
    try:
        return ids.host_of(url) if url else None
    except ValueError:
        return None


def _me() -> str:
    from openswx.collab import auth
    u = auth.user() or {}
    return str(u.get("id") or u.get("email") or "")


def _unreachable(exc: BaseException) -> bool:
    """Is this the server not answering (as opposed to answering no)?"""
    import httpx
    return isinstance(exc, DocumentError) and isinstance(exc.__cause__, httpx.HTTPError)


def _save_listing(kind: str, key: str, data) -> None:
    from openswx.collab import store
    host = _host()
    if host is None:
        return
    try:
        store.save_listing(host, kind, key, {"user": _me(), "time": time.time(), "data": data})
    except (OSError, ValueError, TypeError):
        pass  # (only a convenience for offline: never fails the listing)


def _listing(kind: str, key: str, fetch):
    """A Cloud listing (collab_orgs, collab_documents): fetched from the server and saved on this computer (store.save_listing), or, when
    the server cannot be reached, the one saved last for this account ({"offline": True, "saved_at": time}).
    Returns (data, extra fields)."""
    from openswx.collab import store
    host = _host()
    try:
        data = fetch()
    except DocumentError as exc:
        if not _unreachable(exc) or host is None:
            raise
        kept = (store.cached_listing(host).get(kind) or {}).get(key)
        if not isinstance(kept, dict) or kept.get("user") != _me() or "data" not in kept:
            raise
        return kept["data"], {"offline": True, "saved_at": kept.get("time"), "error": str(exc)}
    _save_listing(kind, key, data)
    return data, {}


def _kept_here(documents) -> None:
    """Mark the documents that have a store on this computer (kept: they open offline too)."""
    from openswx.collab import store
    host = _host()
    if host is None or not isinstance(documents, list):
        return
    here = store.kept_documents(host)
    for d in documents:
        if isinstance(d, dict):
            d["kept"] = d.get("id") in here


_OLD_SERVER = "this server does not know libraries; update openswx-collab"


@command(mutates=False, category="collab")
def collab_create_project(name: str, org: str | None = None, library: bool = False) -> dict:
    """Create a project on the collaboration server (you become its owner). org: organisation id or name; default:
    your only organisation. library: make it a library instead, a project that holds the organisation's shared
    parts: every member of the organisation can open them and insert them into assemblies, and the project
    roles decide who changes them. Returns the project {id, name, org_id, role, kind}. A server that does not know
    libraries makes a plain project instead: the answer is then that project with library_refused: true and a
    message saying so (it is not an error: the project exists; turn it into a library once the server is
    updated with collab_set_library)."""
    with _server() as s:
        orgs = _ok(s.get("/api/orgs"), "listing organisations")
        pick = [o for o in orgs if org is None or org in (o["id"], o["name"])]
        if len(pick) != 1:
            raise DocumentError(f"name the organisation (org=) among: {[o['name'] for o in orgs]}" if pick or org is None
                                else f"no organisation {org!r}; yours: {[o['name'] for o in orgs]}")
        made = _ok(s.post(f"/api/orgs/{pick[0]['id']}/projects",
                          json={"name": name, "kind": "library" if library else "project"}), "creating the project")
    if library and (not isinstance(made, dict) or made.get("kind") != "library"):
        pid = made.get("id") if isinstance(made, dict) else None
        if not isinstance(pid, str):
            raise DocumentError("creating the project: the server's answer is not a project")
        pid = _id(pid, "project")
        return {**made, "id": pid, "name": str(made.get("name") or name), "kind": "project", "library_refused": True,
                "message": f"{_OLD_SERVER} (the project {name!r} was made, as a plain project: id {pid})"}
    return made


def _project(s, project: str) -> dict:
    import httpx
    found, unasked, dead, failed = [], None, set(), None
    for o in _ok(s.get("/api/orgs", timeout=_listing_timeout()), "listing organisations"):
        try:
            got = _org_projects(s, o, dead)
        except (DocumentError, httpx.HTTPError) as exc:  # (no matter when an id is found in another one)
            failed = failed or exc
            continue
        if got is _GONE:
            continue
        if got is None:
            unasked = o.get("name") or o.get("id")
            continue
        for p in got:
            if project == p["id"]:  # (an id is one project: nothing more to look for)
                return {**p, "org_name": o["name"]}
            if project.lower() == p["name"].lower():
                found.append({**p, "org_name": o["name"]})
    if failed is not None:
        raise failed
    if unasked is not None:
        # (not missing, and a name may be another's too: only an id found is sure)
        raise DocumentError(f"cannot look for the project {project!r} everywhere: the organisation {unasked} "
                            f"cannot be reached (give the project's id, or try again)"
                            ) from httpx.ConnectError("a region cannot be reached")
    if not found:
        raise DocumentError(f"no project {project!r} that you can use (collab_projects lists them)")
    if len(found) > 1:
        raise DocumentError(f"several projects are called {project!r}: give its id ({[p['id'] for p in found]})")
    return found[0]


@command(mutates=False, category="collab")
def collab_documents(project: str) -> dict:
    """The cloud documents in a project (project id or name): [{id, name, kind, seq, updated_at, online: who has it
    open, kept: it is kept on this computer and opens offline too, ...}]. Open one with collab_open(id). When the
    server cannot be reached, the list last seen here is given, with offline: true and saved_at."""
    found: dict = {}

    def fetch():
        with _server() as s:
            if _ID.fullmatch(project):  # (an id: straight to its documents, no listing of every organisation)
                r = s.get(f"/api/projects/{project}/documents")
                if r.status_code != 404:
                    found["project"] = {"id": project}
                    return _ok(r, "listing documents")
            p = found["project"] = _project(s, project)
            return _ok(s.get(f"/api/projects/{p['id']}/documents"), "listing documents")
    try:
        docs, offline = _listing("documents", project, fetch)
    except DocumentError as exc:
        p = _cached_project(project) if _unreachable(exc) else None
        if p is None or p["id"] == project:
            raise
        docs, offline = _listing("documents", p["id"], fetch)  # (asked by name: saved under the id)
        found["project"] = p
    if offline and "project" not in found:
        found["project"] = _cached_project(project) or {"id": project}
    elif not offline and found["project"].get("id") != project:
        _save_listing("documents", found["project"]["id"], docs)
    _kept_here(docs)
    return {"project": found["project"], "documents": docs, **offline}


def _cached_project(project: str) -> dict | None:
    """A project by id or name in the organisations listing saved on this computer (offline)."""
    from openswx.collab import store
    host = _host()
    kept = (store.cached_listing(host).get("orgs") or {}).get("") if host else None
    if not isinstance(kept, dict) or kept.get("user") != _me():
        return None
    hits = [{**p, "org_name": o.get("name")} for o in kept.get("data") or [] if isinstance(o, dict)
            for p in o.get("projects") or [] if isinstance(p, dict)
            and (project == p.get("id") or project.lower() == str(p.get("name", "")).lower())]
    return hits[0] if len(hits) == 1 else None


@command(category="collab")
def collab_enable(project: str, name: str | None = None,
                  changed_files: dict[str, Literal["cloud", "upload"]] | None = None) -> dict:
    """Turn live collaboration on for the active part or assembly: it becomes a cloud document in the given
    project (id or name; see collab_projects), which others open with collab_open and edit at the same time. From
    then on every change is sent to the server as you make it (offline, changes wait on disk and go when the
    connection is back); changes from others appear in the model as they come. Undo takes back only your own
    changes, and a change that clashes with someone else's is rolled back a moment later with the reason. name:
    the cloud document's name (default: the part's or assembly's). A part made with a newer openswx is refused
    (this version would change it). A part returns the document id and status; or opened_meanwhile: true and a
    message when someone here (another agent, the Cloud list) opened the new cloud document before this part had
    switched over to it: that one is then the cloud document, and this part stays local, as it was; or
    closed_meanwhile: true when this part was closed before then (it is in the Cloud all the same).

    An assembly is copied into the project with every part and subassembly it uses, each once, in cloud folders
    that keep the local layout, each component pinned to the document it became; it goes as it is on screen,
    unsaved changes included, and so does each open document a component follows (one never saved, or changed
    since it was saved, becomes a document made from what is on screen). No local file is moved or changed (to
    move the files, use files_move). The open assembly then becomes the cloud assembly: its tab is replaced by it;
    its open parts stay local. A file changed since an earlier copy put it in the Cloud must be answered first:
    the answer is then {needs: "changed_files", shared: false, changed: [{path, name, kind, doc_id}]}; call again
    with changed_files {path: "cloud" (use the cloud document) or "upload" (a new document from the file)}. An
    agent's request never reads a file outside the agent workspace (a component whose file is outside it is made
    from the copy the assembly keeps). An assembly returns {document_id, name, project, items: [{name, source,
    state, reason, doc_id}], shared, ...status}; if it stopped before the whole assembly was in the Cloud,
    shared is false and the items say why (run it again to finish: nothing is made twice).

    For an agent the user is asked first, always: {needs: "inserted_files", waiting_for: "user", goes: {kind: "share", name,
    count, files: [names]}, files, message}, and nothing was done. They answer in the openswx window; tell them, and call this
    again once they have. Their yes is for that once. When they refuse, the call fails and says so. Inside a batch it is
    refused: run it on its own.

    A file the user has not chosen on this computer goes along only when they say so (in the same question): the shape of an inserted part, and a
    component's file from outside the folder of the open assembly (and the folders below it) that they did not put in that
    assembly themselves; an assembly that was never saved, or lies directly in a Local root or outside the Local folders, has no
    folder of its own. The answer
    is then {needs: "inserted_files", files: [{name, used, kind, copy, leaves}], message} (see files_move) and nothing was done. The user
    answers in the openswx window; call this again then. `warning` names the components that go without their file, and those
    whose shape the assembly file on this computer does not have either."""
    auth, client = _need()
    doc = APP.active_doc
    if getattr(doc, "kind", "part") == "assembly":
        return _enable_assembly(doc, project, name, changed_files)
    _only_parts(doc)
    if client.client_for(doc) is not None:
        raise DocumentError(f"{doc.name} is already a cloud document")
    server = auth.server()
    with _server(server) as s:
        p = _project(s, project)
        place = {"org": p.get("org_name"), "library": p.get("kind") == "library", **insertask.place_in(_orgs_around(s, p["id"]), p["id"])} if by_agent() else {}
    insertask.check(files_to_ask(doc), without=True, project=p["name"],
                    goes=insertask.going("share", doc.name, [(doc.path, doc.name, insertask.stamp(doc.path, doc))], target=f"project:{p['id']}",
                                        server=server, **place))
    said: list[str] = []
    info, c = share_part(doc, p, name=name, said=said)
    out = {"document_id": info["id"], "name": info["name"], "project": p["name"], **({"warning": " ".join(said)} if said else {})}
    if c is None and any(d is doc for d in APP.documents.values()):  # (opened from the Cloud before it switched over)
        return {**out, "opened_meanwhile": True, "message": f"{info['name']} was opened from the Cloud while it was "
                f"being shared: that one is the cloud document, and {doc.name} stays a local part"}
    if c is None:
        return {**out, "closed_meanwhile": True}
    return {**out, **_brief(c)}


def _enable_assembly(doc, project: str, name: str | None, changed_files) -> dict:
    """collab_enable on an open local assembly: a copy of it, as on screen, with everything it uses (asmmove.move,
    keep_local), its tab then replaced by the cloud assembly."""
    from pathlib import Path

    from openswx.commands.files import in_workspace
    from openswx.files import asmmove, asmplan
    from openswx.files.transfer import TransferResult
    from openswx.session import agent_workspace
    _, client = _need()
    if client.client_for(doc) is not None:
        raise DocumentError(f"{doc.name} is already a cloud document")
    answers = asmplan.checked_answers(changed_files)
    if name is not None and (not isinstance(name, str) or not name.strip() or len(name) > 200 or "\0" in name):
        raise DocumentError("name: the cloud document's name, 1 to 200 characters")
    path = Path(doc.path) if getattr(doc, "path", None) else None
    top = asmplan.Top(path, path, data=doc.to_dict(), live=asmplan.shown(doc), name=name, doc=doc)
    with _server() as s:
        p = _project(s, project)
    result = TransferResult()
    try:
        plan = asmmove.move([top], f"project:{p['id']}", keep_local=True, answers=answers, within=agent_workspace(),
                            anchor=asmplan.AT_FIRST_TOP, accepted=[], since=None, reopen="top", on_progress=None,
                            result=result)
    except asmmove.Unanswered as exc:
        return {"needs": "changed_files", "shared": False, "changed": exc.changed}
    items = result.to_dict()["items"]
    first = plan.sources.get(plan.tops[0]) if plan is not None and plan.tops else None
    source = str(first.path) if first is not None and first.path is not None else first.key if first is not None else None
    doc_id = next((i["doc_id"] for i in items if i["source"] == source and i["doc_id"]), None)
    if doc_id is not None and not any(d is doc for d in APP.documents.values()):  # (else its tab still shows all of it)
        result.said += asmmove.not_in_files(plan, doc)
    items = in_workspace({"items": items}, agent_workspace())["items"]
    out = {"project": p["name"], "items": items, **({"warning": result.warning} if result.warning else {})}
    if first is None:
        return {**out, "document_id": None, "name": name or doc.name, "shared": False}
    out.update(document_id=doc_id, name=first.doc_name or first.name, shared=doc_id is not None)
    c = client.CLIENTS.get(doc_id) if doc_id else None
    return {**out, **_brief(c)} if c is not None and not c.closed else out


def _only_parts(doc) -> None:
    """Refuse to share anything but a part on its own (an assembly goes with its parts: collab_enable on the open
    assembly, or the files_* moves)."""
    kind = getattr(doc, "kind", "part")
    if kind == "assembly":
        raise DocumentError(ASSEMBLY_ON_ITS_OWN)
    if kind != "part":
        raise DocumentError(f"only parts can be put in the Cloud this way (this is a {kind})")


def files_to_ask(doc) -> list[dict]:
    """The files of inserted parts that the open local part `doc` would take into the Cloud and the user did not give on
    this computer (inserted.not_given; call with the command lock held)."""
    with shares.allowing(getattr(doc, "shares_once", ())):
        return inserted.not_given(doc.to_dict(), doc.name, shares.whose(doc), {f for f, _ in doc.ctx.files})


def part_content(doc, said: list[str], shapes: dict | None = None) -> tuple[dict, dict[str, bytes]]:
    """A part as a cloud document's first state (call with the command lock held): its content, with the shape of each
    inserted part stored in it and long strings (imported bodies, those shapes) as blob references, and those blobs
    (sha -> bytes). said: gets a sentence for each inserted part whose file could not be read. shapes: gets what was
    stored (PartDocument.stop_following_files). The open part is not changed."""
    _, client = _need()
    from openswx.collab import blobs
    if newer_format(doc):  # (this version's reading of it would go up labelled as the newer one)
        raise DocumentError(newer_refusal(doc))
    with shares.allowing(getattr(doc, "shares_once", ())):
        content = inserted.with_shapes(doc.to_dict(), said, shares.whose(doc))
    if shapes is not None:
        shapes.update({(f["id"], inserted.path_of(f)): f.get(inserted.KEY) for f in content["features"] if inserted.inserted(f)})
    sink: dict[str, bytes] = {}
    return client.plain(blobs.externalize(content, sink)), sink


def newer_refusal(doc) -> str:
    """Why a part of a newer format is not put in the Cloud from here."""
    return (f"{getattr(doc, 'name', 'this part')} was made with a newer openswx: update to edit it or put it in the "
            f"Cloud (this version would change it on the way)")


def create_document(project_id: str, name: str, content: dict, sink: dict[str, bytes],
                    folder_id: str | None = None, url: str | None = None, kind: str = "part", whose=()) -> dict:
    """Upload a document's blobs, then create it as a cloud document of `kind` ("part" or "assembly") in a project
    (folder_id: in that folder; whose: the local part that it was, shares.whose). Talks to the server only, without the command lock; never reads or changes an
    open document. Returns the server's document row. DocumentError when the server refuses or cannot be reached
    (_unreachable says which)."""
    from openswx.collab import blobs
    if kind not in KINDS:
        raise DocumentError(f"not a kind of cloud document: {kind!r}"[:200])
    body: dict[str, Any] = {"name": name, "content": content}
    if kind != "part":  # (the server's default; a part's request stays as it was)
        body["kind"] = kind
    if folder_id is not None:
        body["folder_id"] = folder_id
    with _server(url) as s:
        try:
            blobs.upload(s, project_id, sink)
        except blobs.TransferError as exc:
            raise DocumentError(f"could not upload the imported bodies of {name}: {exc}") from exc
        info = _ok(s.post(f"/api/projects/{project_id}/documents", json=body), "creating the cloud document")
    if not isinstance(info, dict) or not isinstance(info.get("id"), str):
        raise DocumentError("creating the cloud document: the server's answer is not a document")
    shares.same_inserted(whose, shares.of_cloud(info["id"]))
    return info


_SHARING: set[int] = set()  # (ids of the open parts being shared right now: one share at a time each)


def being_shared(doc) -> bool:
    return id(doc) in _SHARING


def share_part(doc, project: dict, *, name: str | None = None, folder_id: str | None = None,
               before_create=None, on_created=None, said: list[str] | None = None) -> tuple[dict, Any]:
    """Make an open part a cloud document in `project` ({id, name}; folder_id: in that folder of it), as
    collab_enable does, keeping the command lock only while the part is read and switched over: its content is
    taken under the lock, uploaded without it (other commands, edits of this part included, run meanwhile), and
    the open part becomes the cloud part with the lock taken again; edits made meanwhile are diffed into its first
    change. before_create(content): called with the content to be sent, before the upload; on_created(info):
    called as soon as the server has made the document, before anything else that can fail; said: see part_content.
    Returns (the server's document row, the part's client; None when the part was closed meanwhile, or someone here opened the new cloud
    document first, which then keeps its tab and its connection: the cloud document then holds the part as it was when
    the share began, and an open part stays local). An assembly is refused: it goes into the
    Cloud with the parts it uses (collab_enable on the open assembly, or files_move)."""
    auth, client = _need()
    with APP.lock:
        _only_parts(doc)
        if client.client_for(doc) is not None:
            raise DocumentError(f"{doc.name} is already a cloud document")
        if id(doc) in _SHARING:
            raise DocumentError(f"{doc.name} is being shared already")
        if newer_format(doc):  # (refused before anything is sent: see part_content)
            raise DocumentError(newer_refusal(doc))
        _SHARING.add(id(doc))
    url = auth.server()
    try:
        with APP.lock:
            said, shapes = [] if said is None else said, {}
            content, sink = part_content(doc, said, shapes)
            whose = shares.whose(doc)
            shares.same_inserted(whose, whose[-1])
        if before_create is not None:
            before_create(content)
        info = create_document(project["id"], name or doc.name, content, sink, folder_id, url, whose=whose)
        if on_created is not None:
            on_created(info)
        info = {**info, "project_id": info.get("project_id") or project["id"]}
        try:
            opening = _claim(info["id"], _not_cancelled)
        except DocumentError:  # (someone here is opening it, and that is not waited for: it is theirs)
            opening = None
    except BaseException:
        _SHARING.discard(id(doc))
        raise
    try:
        with APP.lock:  # (the open part switches over: between commands)
            if opening is None or not any(d is doc for d in APP.documents.values()) or client.client_for(doc) is not None:
                _remember(info["id"], info, url)
                return info, None
            meta = {**info, "project_name": project.get("name")}
            client.DocClient.open(url, info["id"], meta, network=client.network(), doc=doc, content=content,
                                  seq=int(info.get("seq") or 0), blobs=sink)
            c = client.client_for(doc)
            c._feature_json = client._feature_strings(content.get("features") or [])
            said += doc.stop_following_files(shapes)
            c._local("edits made while sharing")  # (made nothing meanwhile: no change)
            APP.version += 1
            _remember(info["id"], info, url)
            return info, c
    finally:
        _SHARING.discard(id(doc))
        if opening is not None:
            opening.end()


class _Opening:
    """One cloud document being opened (or shared) by one thread; the others that want it wait for `done`."""

    def __init__(self, document_id: str, sign_in: tuple):
        self.document_id, self.sign_in = document_id, sign_in
        self.done = threading.Event()
        self.error: DocumentError | None = None  # (why it was not opened, for those who asked for the same thing)

    def end(self, error: BaseException | None = None) -> None:
        self.error = error if isinstance(error, DocumentError) else None
        _OPENING.pop(self.document_id, None)  # (before `done`: whoever wakes may open it themselves)
        self.done.set()


# cloud document id -> who is opening it here. One at a time each, so a document never gets a second client (which would
# close the first one's connection) or a second tab; different documents open side by side.
#
# The order of the locks: APP.lock, then DocClient.mu, a store's gate or _MEMO_MU. An _Opening is none of them: it is
# taken under APP.lock, in one hold with the look at what is open, and its holder needs APP.lock again to finish. So it
# is waited for only with APP.lock let go (`_claim` refuses where that cannot be done), and it is given back by
# `end()`, which takes no lock and runs in a `finally`.
_OPENING: dict[str, _Opening] = {}


def _shown_client(document_id: str):
    """The client of a cloud document that is open in a tab here, or None (call with the command lock held)."""
    _, client = _need()
    c = client.CLIENTS.get(document_id)
    return c if c is not None and not c.closed and c._shown_here() else None


def _claim(document_id: str, check=None, together: bool = False) -> _Opening | None:
    """The right to open cloud document `document_id`: an _Opening (call its `end()` whatever happens), or None when it
    is open in a tab here. While someone else opens it, that is waited for with the command lock let go; `check()` is
    called meanwhile and may raise to stop waiting. together: this caller asked for the same open, so a refusal of it
    is the answer here too (unless the other was only cancelled, or signed in otherwise: then it is tried again)."""
    from openswx.collab import auth
    sign_in = (auth.server(), auth.token())
    while True:
        with APP.lock:
            if _shown_client(document_id) is not None:
                return None
            other = _OPENING.get(document_id)
            if other is None:
                mine = _OPENING[document_id] = _Opening(document_id, sign_in)
                return mine
        with unlocked():
            if lock_held():  # (inside a batch: the other one needs the command lock to finish)
                raise DocumentError("that cloud document is being opened just now: try again in a moment")
            while not other.done.wait(0.1):
                if check is not None:
                    check()
        if together and other.error is not None and other.sign_in == sign_in:
            raise DocumentError(str(other.error)) from (other.error.__cause__ or other.error)


def _not_cancelled() -> None:
    """`_claim`'s check for a command that has changed something already (the document is on the server): its cancelled
    job stops waiting and says where the document is, never that nothing happened."""
    from openswx.system import jobs
    if jobs.cancelled():
        raise DocumentError("cancelled while the cloud document was being opened here by something else: it is in the "
                            "Cloud (collab_open opens it)")


def _brief(c) -> dict:
    st = c.status()
    return {k: st[k] for k in ("document", "seq", "role", "read_only", "read_only_reason", "state")} | \
        {"peers": [p["name"] for p in st["peers"]]}


_ID = re.compile(r"[0-9a-f]{32}")  # (the server's ids)


def _offline(url: str | None) -> DocumentError:
    return DocumentError(f"cannot reach {url or 'the collaboration server'}; a cloud part opens offline only once "
                         f"it has been opened on this computer, and new cloud parts are made only while connected")


@contextlib.contextmanager
def _online(url: str | None):
    """Network trouble inside becomes the plain 'cannot reach; cloud parts open only while connected'."""
    import httpx
    try:
        yield
    except DocumentError as exc:
        if isinstance(exc.__cause__, httpx.HTTPError):
            raise _offline(url) from exc
        raise


def _open(document_id: str, info: dict | None = None, check=None) -> dict:
    """Open a cloud document as a new part or assembly (by its kind; from its local store when it has one: offline
    too), or fail leaving nothing behind. The caller holds its opening (`_open_once`). check(): called while the server
    is waited for; what it raises ends the open."""
    from openswx.commands.document import _not_inserted
    auth, client = _need()
    document_id = _id(document_id, "document")
    url, tok = auth.server(), auth.token()
    if not url or not tok:
        raise DocumentError(auth.signed_out())

    def same_sign_in() -> None:  # (the command lock was let go: a sign-out or another sign-in meanwhile ends this)
        if auth.server() != url or auth.token() != tok:
            raise DocumentError("signed out of the collaboration server meanwhile: nothing was opened")
    if info is None:
        try:
            with _server() as s:
                info = _ok(s.get(f"/api/documents/{document_id}"), "opening the cloud document")
        except DocumentError as exc:
            if not _unreachable(exc):
                raise
            info = _stored_meta(url, document_id)  # (offline: what the store says, if it has the part)
            if info is None:
                raise _offline(url) from exc
    same_sign_in()
    if check is not None:
        check()
    if not isinstance(info, dict):
        raise DocumentError("opening the cloud document: the server's answer is not a document")
    info = {**info, "kind": info.get("kind") or "part"}  # (an unknown kind: client_class refuses it)
    # (waits for the welcome without the command lock)
    doc = client.DocClient.open(url, document_id, info, network=client.network(), stop_check=check)
    with APP.lock:  # (its tab, in one hold with the last look at the sign-in: a move opens it with the lock let go)
        opened = client.client_for(doc)
        try:
            same_sign_in()
            if opened is None:  # (closed at the last moment: never shown half open)
                raise DocumentError("the cloud document was closed while it opened: nothing was opened")
        except DocumentError:
            if opened is not None:
                opened.close()
            raise
        APP.drop_throwaway()
        name, n = info.get("name") or doc.name, 2
        key = name
        while key in APP.documents:
            key, n = f"{name} ({n})", n + 1
        doc.name = key
        APP.documents[key] = doc
        opened.shown = True  # (its tab was there: closing the tab before the first pump now closes the part)
        APP.active = key
        doc.dirty = False
        out = {"document_id": document_id, "name": info.get("name") or key, **_brief(opened),
               **(_not_inserted(doc) if info["kind"] == "part" else {})}
    _remember(document_id, info, url)
    return out


def _stored_meta(url: str | None, document_id: str) -> dict | None:
    """The name, project and kind of a cloud document kept on this computer (its store), for opening it offline."""
    from openswx.collab import ids, store
    from openswx.collab.states import store_gate
    try:
        host = ids.host_of(url or "")
        with store_gate(host, document_id):  # (an open of it meanwhile waits for this short read)
            return _read_stored_meta(store, host, document_id)
    except (ValueError, store.StoreInUse):
        return None


def _read_stored_meta(store, host: str, document_id: str) -> dict | None:
    st = store.DocStore(host, document_id)
    try:
        meta = st.read_meta()
        return {"id": document_id, **meta} if meta and (st.dir / "snapshot.bin").exists() else None
    finally:
        st.close()


@command(category="collab")
def collab_open(document_id: str) -> dict:
    """Open a cloud document (live collaboration) by its id (collab_documents lists them): a part opens as a new
    part, an assembly as a new assembly whose components show the part (or subassembly) states they are pinned to,
    fetched into this computer's state cache first ("Not available" placeholders for those you cannot see). It
    shows the server's current state and stays in sync with everyone editing it. If it is already open it is
    made active. A document opened on this computer before opens offline too, from what is kept here (your
    changes wait on disk and go when the server is back); one never opened here needs the server, and otherwise
    nothing is opened. Returns its status (role, read_only and why, peers)."""
    return open_cloud_document(document_id)


# the commands a cancelled job may stop while the server is waited for: they have changed nothing by then (the others,
# a move or a new part, have: they go on, and say what they did)
_STOPPABLE = frozenset({"collab_open", "files_open", "collab_issue_open"})


def _open_once(document_id: str, info: dict | None = None) -> tuple[dict, bool]:
    """Open a cloud document, or make it active when it is open: one connection and one tab for it, however many ask at
    once. Returns (what collab_open returns, whether this call opened it)."""
    from openswx.system import jobs
    document_id = _id(document_id, "document")
    running = APP.running.get(threading.get_ident())
    check = jobs.progress if running is not None and running[0] in _STOPPABLE else None
    while True:
        opening = _claim(document_id, check or _not_cancelled, together=True)
        if opening is None:
            with APP.lock:
                c = _shown_client(document_id)
                if c is None:
                    continue  # (its tab was closed again meanwhile)
                for n, d in APP.documents.items():
                    if d is c.doc:
                        APP.active = n
                return {"document_id": document_id, **_brief(c)}, False
        error: BaseException | None = None
        try:
            return _open(document_id, info, check), True
        except BaseException as exc:
            error = exc
            raise
        finally:
            opening.end(error)


def open_cloud_document(document_id: str) -> dict:
    """What collab_open does, for callers that are commands themselves (files_open): a command called by a command
    runs with the command lock held throughout, so they call this from their own context instead, where the
    server is waited for without the lock."""
    _need()
    return _open_once(document_id)[0]


@command(category="collab")
def collab_new_part(project: str, name: str = "Part") -> dict:
    """Create a new, empty part straight in the cloud, in a project (id or name; see collab_projects), and open
    it: everyone in the project can open it and edit it with you, at any time, whether or not you are online.
    Nothing is made if the server cannot be reached. Returns the document id and status."""
    from openswx.core.document import PartDocument
    auth, client = _need()
    name = (name or "").strip()[:200] or "Part"
    url = auth.server()
    with _online(url), _server() as s:
        p = _project(s, project)
        info = _ok(s.post(f"/api/projects/{p['id']}/documents",
                          json={"name": name, "content": client.plain(PartDocument(name).to_dict())}),
                   "creating the cloud part")
    return {**_open_once(info["id"], info)[0], "project": p["name"]}


@command(category="collab")
def collab_new_assembly(project: str, name: str = "Assem1", folder: str | None = None) -> dict:
    """Create a new, empty assembly straight in the Cloud, in a project (id or name; see collab_projects; folder:
    a folder id of that project, from files_list), and open it: everyone in the project can open it and edit it
    with you. Put parts and subassemblies of the same organisation into it with insert_component(document_id=...)
    (collab_insertable lists them); each component is pinned to a state of its document. Nothing is made if the
    server cannot be reached. Returns {document_id, name, project} and its status."""
    from openswx.core.assembly import AssemblyDocument
    auth, client = _need()
    name = (name or "").strip()[:200] or "Assem1"
    folder = _id(folder, "folder") if folder is not None else None
    url = auth.server()
    with _online(url), _server() as s:
        p = _project(s, project)
    content = client.plain(AssemblyDocument(name).to_dict(cloud=True))
    with _online(url):
        info = create_document(p["id"], name, content, {}, folder_id=folder, url=url, kind="assembly")
    info = {**info, "kind": "assembly", "project_id": info.get("project_id") or p["id"]}
    return {**_open_once(info["id"], info)[0], "project": p["name"]}


# ------------------------------------------------------------------------------- states of other documents

# (server host, document, version name or None for the latest) -> the seq a fetch of the latest state (or of that
# version) last found: what a command that cannot let go of the command lock (inside a batch) pins to without asking
# the server. A fetch of an explicit seq records nothing. At most MAX_PINS, the oldest forgotten first; cleared at
# sign-out.
_PINS: dict[tuple[str, str, str | None], int] = {}
MAX_PINS = 1024
# (server host, document) -> the document's name, as last read from the server. A state's content has no name (the
# server keeps it on the document's row), so a component inserted inside a batch or offline is named from here, the
# open document or what is kept on this computer. At most MAX_PINS; cleared at sign-out.
_NAMES: dict[tuple[str, str], str] = {}
_MEMO_MU = threading.Lock()  # (_PINS and _NAMES: written with the command lock let go too)
_NO_CACHE = "this part is not on this computer yet: collab_fetch_state first"
UNSENT_WAIT = 15.0  # seconds the latest state waits for this user's edits of it to be answered by the server
UNSENT_OFFLINE_WAIT = 2.0  # of them, while the document is offline (a dropped connection may be back at once)
_NESTED = "inside another command (a batch): from what is on this computer only"


def _remember_name(host: str, doc: str, name) -> None:
    if not isinstance(name, str) or not name:
        return
    key = (host, doc)
    with _MEMO_MU:
        _NAMES.pop(key, None)
        _NAMES[key] = name[:200]
        while len(_NAMES) > MAX_PINS:
            _NAMES.pop(next(iter(_NAMES)))


def _name_here(url: str, doc: str, state: dict) -> str | None:
    """A document's name without asking the server: the state's own (a document made before names left the content),
    the open document's, the one last read from the server, or its store's. None when none is known."""
    from openswx.collab import ids
    _, client = _need()
    with _MEMO_MU:
        known = _NAMES.get((ids.host_of(url), doc))
    for name in (state.get("name"), (getattr(client.CLIENTS.get(doc), "meta", None) or {}).get("name"), known):
        if isinstance(name, str) and name:
            return name
    meta = _stored_meta(url, doc) or {}
    return meta.get("name") if isinstance(meta.get("name"), str) and meta.get("name") else None


def _pin(host: str, doc: str, version: str | None, seq: int) -> None:
    key = (host, doc, version)
    with _MEMO_MU:
        _PINS.pop(key, None)
        _PINS[key] = seq
        while len(_PINS) > MAX_PINS:
            _PINS.pop(next(iter(_PINS)))


def _can_let_go() -> bool:
    """Whether this command can let go of the command lock to wait for the server (not inside another command or
    a preview). Lets go of it for a moment to find out."""
    with unlocked():
        return not lock_held()


def check_pin(document_id, seq=None, version=None) -> None:
    """Refuse a pin a client should not send (before anything is fetched): document_id 32 lowercase hex digits,
    seq an int from 0 (not a bool), version a name of 1 to 200 characters, not seq and version together."""
    from openswx.collab import asmform
    if not isinstance(document_id, str) or asmform.valid_ref({"document": document_id, "seq": 0}) is None:
        raise DocumentError(f"not a valid cloud document id: {document_id!r}"[:200])
    if seq is not None and asmform.valid_ref({"document": document_id, "seq": seq}) is None:
        raise DocumentError("seq: a state of the document, a change number from 0 up (collab_history lists them)")
    if version is not None and asmform.valid_ref({"document": document_id, "seq": 0, "version": version}) is None:
        raise DocumentError("version: the name of one of the document's named versions (1 to 200 characters)")
    if seq is not None and version is not None:
        raise DocumentError("give seq or version, not both")


def _cache_for(url: str):
    """The state cache of the server: the active cloud assembly's, or one of its own (they share the files)."""
    from openswx.collab import ids
    from openswx.collab import states as ST
    _, client = _need()
    c = client.client_for(APP.documents.get(APP.active)) if APP.active else None
    if c is not None and c.KIND == "assembly" and c.server == url.rstrip("/"):
        return c.cache
    return ST.cache_for(ids.host_of(url))


def _contains(cache, doc: str, seq: int) -> set[str] | None:
    """Every document the tree of state (doc, seq) uses, from the state cache only (`Resolved.contains`), with the
    command lock let go; None inside a command that cannot let go of it (the server decides then)."""
    from openswx.collab import resolve as R
    from openswx.collab import states as ST

    def cache_only(d: str, s: int):
        raise ST.Offline("from the cache only")
    with unlocked():
        if lock_held():
            return None
        return R.resolve([(doc, seq)], cache, cache_only).contains


def _seq_of(v) -> int:
    if isinstance(v, bool) or not isinstance(v, int) or v < 0:
        raise DocumentError("the server's answer has no usable seq")
    return v


def _fetch_online(url: str, cache, doc: str, seq: int | None, version: str | None) -> dict | None:
    """With the command lock let go: the state's seq (given; a version's; else the open document's confirmed seq,
    or the server's latest) and its tree fetched into the cache. None when the server cannot be reached.
    RuntimeError under the command lock (never a network call there)."""
    from openswx.collab import asmdoc
    from openswx.collab import resolve as R
    if lock_held():
        raise RuntimeError(R.LOCK_MESSAGE)
    _, client = _need()
    row = None
    try:
        with _server(url, unlock=False) as s:
            if seq is None and version is not None:
                r = s.get(f"/api/documents/{doc}/versions")
                if r.status_code == 404:
                    raise DocumentError(f"no cloud document {doc} that you can use")
                hits = [v for v in _ok(r, "reading the versions") or [] if isinstance(v, dict)
                        and v.get("name") == version]
                if not hits:
                    raise DocumentError(f"no version named {version!r} of that document (collab_history lists its "
                                        f"versions)"[:300])
                seq = _seq_of(hits[0].get("seq"))
            elif seq is None:
                open_c = client.CLIENTS.get(doc)
                seq = open_c.seq if open_c is not None and not open_c.closed else None
                if seq is None:
                    r = s.get(f"/api/documents/{doc}")
                    if r.status_code == 404:
                        raise DocumentError(f"no cloud document {doc} that you can use")
                    row = _ok(r, "reading the cloud document")
                    seq = _seq_of(row.get("seq") if isinstance(row, dict) else None)
    except DocumentError as exc:
        if _unreachable(exc):
            return None
        raise
    res = R.resolve([(doc, seq)], cache, asmdoc.fetch_for(url, cache))
    why = res.missing.get((doc, seq))
    if why == "not_here":
        return None  # (the server stopped answering: what this computer has)
    if why is not None or (doc, seq) not in res.states:
        raise DocumentError(f"that document is not available to you at seq {seq} (deleted, no access, or no such "
                            f"state)")
    state = res.states[(doc, seq)]
    name = (row or {}).get("name") if isinstance((row or {}).get("name"), str) else None
    name = name or _name_here(url, doc, state)
    if name is None:  # (the content has no name: the document's row has it)
        try:
            with _server(url, unlock=False) as s:
                r = s.get(f"/api/documents/{doc}")
                got = _ok(r, "reading the cloud document") if r.status_code != 404 else None
            name = got.get("name") if isinstance(got, dict) and isinstance(got.get("name"), str) else None
        except DocumentError:
            name = None  # (named after its id this time)
    from openswx.collab import ids
    _remember_name(ids.host_of(url), doc, name)
    return {"document_id": doc, "seq": seq, "version": version, "kind": res.kinds.get(doc, "part"),
            "name": name or doc, "content": state, "contains": res.contains}


def _fetch_here(url: str, cache, doc: str, seq: int | None, version: str | None, free: bool) -> dict:
    """The state from this computer (the command lock held, or the server out of reach): the seq given; for a
    version, the seq last fetched for it; for the latest, the open document's confirmed seq, else the newer of the
    one last fetched as the latest and (offline) its store's confirmed seq. The content from the state cache, else from its store at
    that seq (then kept in the cache)."""
    from openswx.collab import blobs as B
    from openswx.collab import ids
    from openswx.collab import states as ST
    _, client = _need()
    host = ids.host_of(url)
    stored = None
    if seq is None and version is not None:
        with _MEMO_MU:
            seq = _PINS.get((host, doc, version))
    elif seq is None:
        open_c = client.CLIENTS.get(doc)
        seq = open_c.seq if open_c is not None and not open_c.closed else None
        if seq is None:
            with _MEMO_MU:
                known = [_PINS.get((host, doc, None))]
            if free:  # (offline: the confirmed state kept here too; the newer of it and the remembered latest wins)
                stored = ST.from_store(host, doc)
                known.append(stored[0] if stored is not None else None)
            known = [k for k in known if k is not None]
            seq = max(known) if known else None
    words = _NO_CACHE if not free else (f"cannot reach {url}, and that state is not on this computer (a document "
                                        f"opened here before can be used offline)")
    if seq is None:
        raise DocumentError(words)
    state = cache.get(doc, seq)
    if state is None:
        stored = stored or ST.from_store(host, doc)
        if stored is not None and stored[0] == seq:
            sink: dict[str, bytes] = {}
            try:
                cache.put(doc, seq, B.externalize(stored[1], sink), sink)
            except (OSError, ValueError):
                pass  # (used from memory this time)
            state = stored[1]
    if state is None:
        raise DocumentError(words)
    kind = "assembly" if isinstance(state.get("components"), list) else "part"
    name = _name_here(url, doc, state) or doc
    return {"document_id": doc, "seq": seq, "version": version, "kind": kind, "name": name, "content": state,
            "contains": _contains(cache, doc, seq) if kind == "assembly" else set()}


@contextlib.contextmanager
def _receiving(c, hooked: bool):
    """Let the client `c` apply what arrives for the block, inside a command the collab hook made it `busy` for
    (doc.Hook: hooked; nothing is applied to any open document while such a command runs). Call with the command lock
    held; the block lets go of it. What the hook noted of the document is noted again after it."""
    ours = hooked and c.busy > 0 and c._shown_here()
    if ours:
        c.busy -= 1
    try:
        yield
    finally:
        if ours:
            c.busy += 1
            if not c.closed and c.doc is not None:
                c._catch_up()
                c._prime()


def _wait_unsent(url: str, doc: str, hooked: bool) -> None:
    """Before the latest state of `doc` is taken: this user's edits of it still waiting for the server are waited for
    (the command lock let go, at most UNSENT_WAIT s), so the state has them. DocumentError when they stay unsent
    (offline, held, a viewer's, inside a batch, or waiting in the store of a closed document): an older state never
    stands for the latest without a word. hooked: the command is one the collab hook runs around."""
    from openswx.collab import ids, store
    _, client = _need()
    c = client.CLIENTS.get(doc)
    if c is None or c.closed:
        peeked = store.peek(ids.host_of(url), doc)
        if peeked is not None and peeked.pending:
            meta = _stored_meta(url, doc) or {}
            _refuse_unsent(meta.get("name"), peeked.pending, "it is closed: open it so that they are sent", None)
        return

    def waiting() -> bool:
        with c.mu:
            return not c.closed and c.engine is not None and c.engine.has_pending

    def done() -> None:
        if c.closed:  # (closed meanwhile: what it had not sent waits in its store)
            _wait_unsent(url, doc, hooked)

    def stuck() -> bool:
        return c.held_reason is not None or c.read_only
    if not waiting():
        return done()
    with _receiving(c, hooked), unlocked():
        nested = lock_held()
        start = time.monotonic()
        offline_since = None
        while not nested and waiting() and not stuck() and (now := time.monotonic()) - start < UNSENT_WAIT:
            offline_since = None if c.online else offline_since if offline_since is not None else now
            if offline_since is not None and now - offline_since >= UNSENT_OFFLINE_WAIT:
                break
            time.sleep(0.02)
    if not waiting():
        return done()
    why = ("inside a batch they cannot be waited for" if nested else "they are held on this computer" if stuck()
           else "it is offline" if not c.online else "no answer yet")
    with c.mu:
        n, seq = c.engine.pending_count, c.engine.seq
    _refuse_unsent(c.cloud_name, n, why, seq)


def _refuse_unsent(name, n: int, why: str, seq: int | None) -> None:
    the = f" (seq={seq} takes the state the server has)" if seq is not None else ""
    raise DocumentError(f"{name or 'that document'} has {n} change{'' if n == 1 else 's'} the server does not have yet "
                        f"({why}), and its latest state would leave {'it' if n == 1 else 'them'} out: try again once "
                        f"sent{the}")


def fetch_state(document_id: str, seq: int | None = None, version: str | None = None, cache=None,
                hooked: bool = False) -> dict:
    """A state of a cloud document, fetched into the state cache with the command lock let go (call with it held,
    as a command): {document_id, seq, version, kind, name, content (blobs in), contains (the documents its tree
    uses; None: not known)}. Inside a command that cannot let go of the lock, or offline, from this computer only
    (`_fetch_here`). The latest state has this user's edits made so far, or is refused (`_wait_unsent`, which takes
    `hooked`). DocumentError for a hostile pin (`check_pin`) before anything is fetched."""
    check_pin(document_id, seq, version)
    auth, _ = _need()
    from openswx.collab import ids
    url = auth.server()
    if not url or not auth.token():
        raise DocumentError(auth.signed_out())
    if seq is None and version is None:
        _wait_unsent(url, document_id, hooked)
    cache = cache if cache is not None else _cache_for(url)
    got, free = None, False
    with unlocked():
        if not lock_held():
            free = True
            got = _fetch_online(url, cache, document_id, seq, version)
    if got is None:
        got = _fetch_here(url, cache, document_id, seq, version, free)
    if seq is None:  # (the latest, or a version: an explicit seq is never taken for either)
        _pin(ids.host_of(url), document_id, version, got["seq"])
    return got


@command(mutates=False, category="collab")
def collab_fetch_state(document_id: str, seq: int | None = None, version: str | None = None) -> dict:
    """Fetch a state of a cloud part or assembly into this computer's state cache (with what a subassembly's
    state uses), so insert_component / replace_component with that document_id can use it even inside a batch
    (a command inside a batch cannot wait for the server). document_id: from collab_insertable. seq: that state
    (a change number); version: a named version's name (e.g. 'Rev A'); neither: the latest (the open document's
    confirmed seq, else the server's); your own edits of it still on their way to the server are waited for, and
    when they cannot be sent it is refused (seq takes the state the server has). Offline: the state kept on this
    computer for a document opened here.
    Returns {document_id, seq, version, kind ('part' or 'assembly'), name}."""
    got = fetch_state(document_id, seq, version)
    return {k: got[k] for k in ("document_id", "seq", "version", "kind", "name")}


def _state_part(got: dict, cache) -> dict:
    """The state of `got` as a component's `part`: a part's content, or a subassembly's filled from the cache."""
    from openswx.collab import asmform
    top = (got["document_id"], got["seq"])

    def state(d: str, s: int):
        return got["content"] if (d, s) == top else cache.get(d, s)
    wrapper = {"components": [{"ref": {"document": top[0], "seq": top[1]}}]}
    cd = asmform.fill(wrapper, state, lambda d, s: "not_here")["components"][0]
    if "~placeholder" in cd:
        raise DocumentError(_NO_CACHE)
    return cd["part"]


def _cloud_target(asm, document_id: str, seq, version) -> tuple[dict, dict, Any]:
    """For insert/replace in the cloud assembly `asm`: (the fetched state, its ref, the cache). The lock may be let
    go meanwhile: the assembly must still be open and a cloud assembly afterwards."""
    auth, _ = _need()
    c = asm._collab
    if document_id == c.doc_id:
        raise DocumentError("an assembly cannot contain itself")
    if (auth.server() or "").rstrip("/") != c.server:
        raise DocumentError("signed in to another collaboration server than this assembly's")
    got = fetch_state(document_id, seq, version, cache=c.cache, hooked=True)
    if not any(d is asm for d in APP.documents.values()) or not asm.cloud:
        raise DocumentError(f"{asm.name} was closed meanwhile: nothing was changed")
    if got.get("contains") and c.doc_id in got["contains"]:
        raise DocumentError(f"{got['name']} uses this assembly: it cannot go into it")
    ref = {"document": got["document_id"], "seq": got["seq"], **({"version": version} if version else {})}
    return got, ref, c.cache


def insert_cloud(asm, document_id: str, seq=None, version=None, position=None, rotation=None, fixed=None) -> dict:
    """insert_component(document_id=...) in a cloud assembly (the command lock held)."""
    got, ref, cache = _cloud_target(asm, document_id, seq, version)
    comp = asm.insert_state(got["name"], _state_part(got, cache), ref, position or [0, 0, 0], rotation or [0, 0, 0],
                            fixed)
    return {"component": comp.name, "document_id": got["document_id"], "seq": got["seq"], "version": version,
            "assembly": asm.summary()}


def replace_cloud(asm, name: str, document_id: str, seq=None, version=None, all_instances: bool = False) -> dict:
    """replace_component(document_id=...) in a cloud assembly (the command lock held)."""
    asm.component(name)  # (an unknown name: refused before anything is fetched)
    got, ref, cache = _cloud_target(asm, document_id, seq, version)
    done = asm.replace_with_state(name, _state_part(got, cache), ref, all_instances)
    return {"replaced": done, "document_id": got["document_id"], "seq": got["seq"], "version": version,
            "failing_mates": asm.status.get("failing", []), "assembly": asm.summary()}


def edit_cloud_in_context(asm, comp) -> dict:
    """edit_in_context on a component of the cloud assembly `asm` (the command lock held; let go while the part opens,
    when it must wait for the server). Its part's cloud document is opened (live, at its latest state) and made
    active; every component pinned to the same state follows it (asmdoc.AsmClient.follow: a local link, never
    written); APP.context records what return_to_assembly re-pins, held by the documents' ids (`cloud`: host,
    assembly, component, document, ...), never by tab names, which a rename changes: the tab names in it are those
    of now (`cloud_context_names`)."""
    from openswx.session import view_only
    _, client = _need()
    key = comp.state_key
    if key is None or comp.placeholder:
        raise DocumentError(f"the part of {comp.name} is not available here, so it cannot be edited in context")
    ac = asm._collab
    asm_name = next((n for n, d in APP.documents.items() if d is asm), None)
    document, from_seq = key
    not_part = f"the document {comp.name} is pinned to is not a part: open it with collab_open"
    kinds = ac.resolved.kinds if ac.resolved is not None else {}
    if kinds.get(document) == "assembly":  # (the server's word, before anything opens; any other value is unknown)
        raise DocumentError(not_part)
    _, opened_here = _open_once(document)
    if not any(d is asm for d in APP.documents.values()) or not asm.cloud or client.client_for(asm) is not ac:
        raise DocumentError(f"{asm.name} was closed meanwhile: nothing is edited in its context")
    pc = client.CLIENTS.get(document)
    part_name = next((n for n, d in APP.documents.items() if pc is not None and d is pc.doc), None)
    if pc is None or pc.closed or pc.KIND != "part" or part_name is None:
        if pc is not None and part_name is not None and opened_here:
            from openswx.commands.document import close_document
            close_document.__wrapped__(part_name)  # (a tab this call opened goes again; one open before stays)
        APP.active = asm_name
        raise DocumentError(not_part)
    APP.context = {"assembly": asm_name, "component": comp.name, "part": part_name,
                   "cloud": {"host": ac.host, "assembly": ac.doc_id, "component": comp.id, "document": document,
                             "components": [x.id for x in asm._all_components() if x.state_key == key],
                             "from_seq": from_seq, "since": pc.own_count()}}
    ac.follow()
    APP.active = part_name
    return {"editing": part_name, "component": comp.name, "document_id": document, "view_only": view_only(pc.doc),
            "model": pc.doc.summary()}


def _open_client(host, document, kind: str):
    """The open (not closed) client of cloud document `document` on `host` when it is of `kind`, else None."""
    from openswx.collab import doc as D
    c = D.CLIENTS.get(document) if isinstance(document, str) else None
    if c is None or c.closed or c.host != host or getattr(c, "KIND", None) != kind or c.doc is None:
        return None
    return c


def _tab_of(c) -> str | None:
    """The tab name of client `c`'s document when it is open in the window, else None."""
    doc = c.doc if c is not None else None
    return next((n for n, d in APP.documents.items() if d is doc), None) if doc is not None else None


def _context_tabs(cl: dict):
    """(the assembly's client, its tab, the part's tab) of Edit Part in context on a cloud assembly
    (APP.context["cloud"]), found by their ids, or None when the assembly or the cloud part is not open here."""
    ac = _open_client(cl.get("host"), cl.get("assembly"), "assembly")
    pc = _open_client(cl.get("host"), cl.get("document"), "part")
    asm_name, part_name = _tab_of(ac), _tab_of(pc)
    return None if asm_name is None or part_name is None else (ac, asm_name, part_name)


def cloud_context_names(cl: dict) -> tuple[str, str, str] | None:
    """(the assembly's tab, the part's tab, the component's name) of Edit Part in context on a cloud assembly
    (APP.context["cloud"]), found by their ids: None when the assembly or the cloud part is not open here."""
    got = _context_tabs(cl)
    if got is None:
        return None
    ac, asm_name, part_name = got
    comp = next((c.name for c in ac.doc._all_components() if c.id == cl.get("component")), None)
    return asm_name, part_name, comp if comp is not None else str((APP.context or {}).get("component") or "")


def end_cloud_context(ctx: dict, why: str = "closed") -> None:
    """Edit Part in context on a cloud assembly (`ctx`, APP.context) ends without return_to_assembly: its part was
    closed, or the assembly, or another Edit Part in context started (`why`). It ends as a return does (the command
    lock held; nothing waits for the network): the part's edits made since (counted per document in this process,
    so the part's client need not be open) become a pending re-pin of the assembly, made by the applier as soon as
    the server has answered them and the state is here (or when the assembly opens again: kept in its store's meta),
    and the components stop following. When the assembly is no longer open either, the re-pin is written into its
    store's meta (made when it opens again); only when that store cannot be taken (open in another window) are the
    edits not re-pinned: the part's notices say which (the assembly's Updates offers the newer state)."""
    from openswx.collab import doc as D
    if APP.context is ctx:
        APP.context = None
    cl = ctx.get("cloud") if isinstance(ctx, dict) else None
    if not isinstance(cl, dict):
        return
    host, document = cl.get("host"), cl.get("document")
    waits = D.own_since(host, document, cl.get("since")) if isinstance(host, str) and isinstance(document, str) else []
    ac = _open_client(host, cl.get("assembly"), "assembly")
    if ac is None:
        if waits:
            from openswx.collab import asmdoc
            asm = str(ctx.get("assembly") or "the assembly")
            pc = _open_client(host, document, "part")
            rp = {"components": list(cl.get("components") or []), "document": document, "from_seq": cl.get("from_seq"),
                  "waits": waits}
            # (kept in the closed assembly's store, made when it opens again; not when that store is in use: open in
            # another window, or gone)
            written = asmdoc.add_repin_to_store(host, cl.get("assembly"), rp)
            if written and pc is not None:
                pc.watch_changes(waits[-asmdoc.WAITS_KEPT:])
            log.info("Edit Part in context on %s ended (%s) with the assembly closed: %s", document, why,
                     "re-pin kept in its store" if written else "not re-pinned")
            if pc is not None:
                name = pc.cloud_name
                pc._notice("repin", f"Your edits of {name} made in the context of {asm} will be re-pinned there when "
                           f"{asm} opens again." if written else
                           f"Your edits of {name} made in the context of {asm} were not re-pinned there: {asm} was "
                           "no longer open. Open it and use Updates to move its components on.", None)
        return
    if not waits:
        ac.follow()
        return
    ac.add_repin({"components": list(cl.get("components") or []), "document": document,
                  "from_seq": cl["from_seq"], "waits": waits}, fetch=False, make=False)


def settle_cloud_context() -> None:
    """End Edit Part in context on a cloud assembly whose part or assembly is no longer open here (closed in any way:
    its tab, collab_disable, a sign-out), as a return (end_cloud_context). The command lock held."""
    ctx = APP.context
    cl = ctx.get("cloud") if isinstance(ctx, dict) else None
    if isinstance(cl, dict) and _context_tabs(cl) is None:
        end_cloud_context(ctx)


def return_cloud(ctx: dict) -> dict:
    """return_to_assembly from a cloud part edited in the context of a cloud assembly (`ctx`, APP.context; the
    command lock held). The assembly (found by its document id) is made active again; the part need not be open any
    more. The part's changes made since (`D.own_since`: counted per document in this process, so a part closed and
    opened again while it was edited still counts the edits made before, and its answers are read from its store's
    meta when it is closed): none, nothing changes; else they become a re-pin of the components edited
    (asmdoc.AsmClient.add_repin), made now when they are all accepted (the state from the part's engine, else
    fetched with the lock let go), else kept pending."""
    from openswx.collab import doc as D
    cl = ctx["cloud"]
    ac = _open_client(cl.get("host"), cl.get("assembly"), "assembly")
    asm_name = _tab_of(ac)
    if asm_name is None:  # (the assembly is closed: ended as a return would, as far as it can be)
        end_cloud_context(ctx)
        raise DocumentError("not editing a part in an assembly's context")
    APP.context = None
    APP.active = asm_name
    asm = ac.doc
    waits = D.own_since(cl["host"], cl["document"], cl.get("since"))
    if not waits:
        ac.follow()
        return {**asm.summary(), "repin": None}
    got = ac.add_repin({"components": list(cl.get("components") or []), "document": cl["document"],
                        "from_seq": cl["from_seq"], "waits": waits}, fetch=True)
    made = [n for m in got["made"] for n in m["components"]]
    asm.revision += 1
    return {**asm.summary(), "repin": {"made": made, "pending": ac.repin_pending(cl["document"], cl["from_seq"],
                                                                               cl.get("components"))}}


@command(category="collab")
def collab_apply_repins(document: str | None = None) -> dict:
    """Make the pending re-pins of the open cloud assemblies now: after Edit Part in context (edit_in_context, then
    return_to_assembly) with edits the server had not answered yet, the components edited wait to be re-pinned to the
    state your last edit made. Each whose edits are all accepted is made (one change per assembly; the state is
    fetched with the command lock let go); one with a refused edit is dropped (the refusal is the part's Sync
    issue); components removed meanwhile, or re-pinned elsewhere by someone, are left out (a pin never moves back).
    This happens on its own when the part's answers arrive and when the assembly opens; this command does it at
    once. document: only the re-pins of that part (its cloud document id); None: all. Returns {made: [{document,
    components, seq}], dropped: [{document, components, why: 'refused' | 'removed' | 'older' | 'no_access' (the
    server no longer has that state for you: the part deleted, or your access ended)}], waiting: [{document,
    components, waits: how many edits still wait for the server}]}."""
    _, client = _need()
    if document is not None:
        check_pin(document)
    out: dict[str, list] = {"made": [], "dropped": [], "waiting": []}
    for c in list(client.CLIENTS.values()):
        if getattr(c, "KIND", None) == "assembly" and not c.closed and c._shown_here():
            got = c.make_repins(fetch=True, document=document, command="collab_apply_repins")
            for k in out:
                out[k] += got[k]
    return out


@command(mutates=False, category="collab")
def collab_insertable() -> dict:
    """What can go into the active cloud assembly (Insert Component from the Cloud): the parts and assemblies of
    its organisation, from every project of it you can open, without the assembly itself and without assemblies
    whose latest state (as kept on this computer) uses it (the server has the last word). Parts of the
    organisation's libraries come first. Each: {id, name, kind ('part' or 'assembly'), library (it is in a library
    project), project_id, project, path (where it is: 'Project › Folder'), seq (its latest state,
    which insert_component(document_id=id) pins to), kept (kept on this computer: usable offline)}. A project
    whose listing is refused is left out and named in failed ([{project_id, project, error}]). Offline, or inside
    a batch (which cannot wait for the server), only the documents kept on this computer, at their last confirmed
    state: here_only true, offline true when the server could not be reached, and note says why. Returns
    {documents, offline, here_only, failed, note?}."""
    from openswx.collab import store
    _, client = _need()
    c = client.client_for(APP.documents.get(APP.active)) if APP.active else None
    if c is None or c.KIND != "assembly":
        raise DocumentError("the active document is not a cloud assembly: open one with collab_open")
    project_id = c.project_id or c.meta.get("project_id")
    got, failed, offline, note = None, [], False, None
    if not _can_let_go():
        note = _NESTED
    else:
        got = _insertable_online(c, project_id, failed)
        if got is None:
            offline, note = True, f"cannot reach {c.server}: from what is on this computer only"
    if got is None:
        got = _insertable_here(c, project_id)
    here = store.kept_documents(c.host)
    docs = []
    for d in got:
        if d["id"] == c.doc_id:
            continue
        if d["kind"] == "assembly" and isinstance(d["seq"], int) and c.cache.has(d["id"], d["seq"]):
            uses = _contains(c.cache, d["id"], d["seq"])  # (its latest state as kept here; None: not known)
            if uses and c.doc_id in uses:
                continue
        docs.append({**d, "kept": d["id"] in here})
    docs.sort(key=lambda d: not d["library"])  # (stable: libraries first, the rest as listed)
    return {"documents": docs, "offline": offline, "here_only": note is not None, "failed": failed,
            **({"note": note} if note is not None else {})}


@command(mutates=False, category="collab")
def collab_updates(components: list[str] | None = None) -> dict:
    """Review the newer changes of the parts and subassemblies the active cloud assembly's components are pinned
    to (what the update banner counts): for each document that moved on since a component's pin, the states it can
    be updated to and what that would do. Each target state is fetched (into this computer's state cache) and tried
    on a copy of the assembly, which is solved: the mates naming one of that document's components that would fail
    are listed. components: only the documents of these component names (each must have newer changes); None: all.
    Needs the collaboration server, and runs on its own (not inside a batch). Returns {as_of (the time of the
    update check), documents: [{document, name, kind ('part' or 'assembly'), components (names), pinned: {seq,
    versions}, head_seq, latest_version, update ('version': a named version newer than the pin; 'edits'), changes,
    targets: [{seq, label: 'latest' or the version's name, cannot ('latest uses this assembly: cannot
    update' when that state uses this assembly, else None), error (only when it could not be fetched or tried)}], authors (names of who changed it since the pin),
    last_time, failing: {'<target seq>': [mate names that would fail]}, cannot ('latest uses this assembly: cannot
    update' when the latest state uses this assembly, else None), nested_updates (a subassembly: how many of its
    own parts have newer changes)}]}. Update with collab_update."""
    from openswx.collab import updates
    _need()
    return updates.review(components)


@command(category="collab")
def collab_update(components: list[str] | None = None, target: Literal["latest", "version"] | int = "latest") -> dict:
    """Update components of the active cloud assembly to a newer state of the part or subassembly they are pinned
    to, for everyone, as one change. Updating needs the collaboration server (the newer states are fetched first)
    and runs on its own (not inside a batch); undo takes the update back, offline too. Each chosen component and
    every instance pinned to the same state of that document are re-pinned together; an update never moves a
    component back (instances already pinned at or past the target stay). The assembly is solved, and mates that
    no longer resolve are left failing (never deleted; collab_updates shows them first). components: component
    names (each must have newer changes: see collab_updates); None: every component with newer changes. target:
    'latest' (the document's latest state), 'version' (its latest named version), or a change number of that
    document; refused when it is not newer than any chosen pin. The new pin carries the version's name when the
    state is a named version. Returns {updated: the re-pinned component names, failing_mates, assembly: the summary}."""
    from openswx.collab import updates
    _need()
    return updates.update(components, target)


def _row(d: dict, p: dict, folders: dict) -> dict | None:
    """A listing's document as collab_insertable gives it (None: not a part or assembly, or a bad row)."""
    from openswx.files import cloud
    if not isinstance(d, dict) or not isinstance(d.get("id"), str) or d.get("kind", "part") not in KINDS:
        return None
    seq = d.get("seq")
    return {"id": d["id"], "name": str(d.get("name") or ""), "kind": d.get("kind", "part"),
            "library": p.get("kind") == "library", "project_id": p["id"], "project": str(p.get("name") or p["id"]),
            "path": cloud.place(p, d.get("folder_id"), folders),
            "seq": seq if isinstance(seq, int) and not isinstance(seq, bool) and seq >= 0 else None}


def _insertable_online(c, project_id, failed: list) -> list[dict] | None:
    """Every part and assembly of the assembly's organisation, from the Cloud listings (files/cloud.py: each saved on
    this computer as it loads); a project whose listing is refused goes in `failed`. None when the server cannot be
    reached (or a listing came from what was saved). Call able to let go of the command lock (`_can_let_go`): each
    request lets go of it."""
    from openswx.files import cloud
    root = cloud.root()
    if root.host != c.server:
        raise DocumentError("signed in to another collaboration server than this assembly's")
    try:
        projects, extra = root.projects_of_org(project_id)
        if extra.get("offline"):
            return None
        out = []
        for p in projects:
            if not isinstance(p.get("id"), str):
                continue
            try:
                folders, f_extra = root.project_folders(p["id"])
                docs, d_extra = root.project_documents(p["id"])
            except cloud.OfflineError:
                raise
            except (DocumentError, FileNotFoundError, ValueError) as exc:
                failed.append({"project_id": p["id"], "project": str(p.get("name") or p["id"]),
                               "error": str(exc)[:300]})
                continue
            if f_extra.get("offline") or d_extra.get("offline"):
                return None
            out += [r for r in (_row(d, p, folders) for d in docs) if r is not None]
        return out
    except cloud.OfflineError:
        return None


def _insertable_here(c, project_id) -> list[dict]:
    """From this computer only (offline, or inside a batch): the documents of the organisation kept here (the saved
    organisations listing says which projects; else the assembly's own), at their confirmed seq. No network."""
    from openswx.collab import states as ST
    from openswx.collab import store
    from openswx.files import cloud
    host = c.host
    kept = (store.cached_listing(host).get("orgs") or {}).get("")
    orgs = kept.get("data") if isinstance(kept, dict) and kept.get("user") == _me() else None
    projects = {p.get("id"): p for p in cloud.org_projects(orgs, project_id)} or (
        {project_id: {"id": project_id, "name": c.meta.get("project_name") or project_id}} if project_id else {})
    _, client = _need()
    out = []
    for doc_id in sorted(store.kept_documents(host)):
        if doc_id == c.doc_id:
            continue
        open_c = client.CLIENTS.get(doc_id)
        meta = dict(open_c.meta) if open_c is not None and not open_c.closed else _stored_meta(c.server, doc_id)
        if meta is None or meta.get("project_id") not in projects or (meta.get("kind") or "part") not in KINDS:
            continue
        got = ST.from_store(host, doc_id)
        if got is None:
            continue
        p = projects[meta["project_id"]]
        out.append({"id": doc_id, "name": str(meta.get("name") or ""), "kind": meta.get("kind") or "part",
                    "library": p.get("kind") == "library", "project_id": p["id"],
                    "project": str(p.get("name") or p["id"]), "path": cloud.place(p, None, {}),
                    "seq": got[0]})
    return out


def _pick_org(orgs: list, org: str | None) -> dict:
    pick = [o for o in orgs if org is None or org == o["id"] or org.lower() == o["name"].lower()]
    if len(pick) == 1:
        return pick[0]
    if not pick and org is not None:
        raise DocumentError(f"no organisation {org!r} that you are in; yours: {[o['name'] for o in orgs]}")
    raise DocumentError(f"name the organisation (org=) among: {[o['name'] for o in orgs]}" if orgs
                        else "you are not in any organisation on this server yet")


def _org(s, org: str | None) -> dict:
    return _pick_org(_ok(s.get("/api/orgs"), "listing organisations"), org)


def _id(v: str, what: str) -> str:
    """An id from the server, as it may go into an address: letters, digits, '-' and '_'."""
    if not isinstance(v, str) or not v or len(v) > 100 or not all(ch.isalnum() or ch in "-_" for ch in v):
        raise DocumentError(f"not a valid {what} id: {v!r}"[:200])
    return v


def _regions(s, required: bool = False) -> list:
    """The regions the signed-in server lists, asked now ([] when it has none, or does not say; `required`: an
    error when it does not answer)."""
    from openswx.collab import auth, regions
    r = s.get("/api/server")  # (the transport takes the list from the answer)
    if required and r.status_code != 200:
        raise DocumentError(f"cannot read the server's list of regions (HTTP {r.status_code}), which says where "
                            f"an organisation may be kept: try again")
    return regions.of(auth.server()).listed() if r.status_code == 200 else []


@command(mutates=False, category="collab")
def collab_create_org(name: str, region: str | None = None) -> dict:
    """Create an organisation on the collaboration server (you become its owner). Organisations hold projects
    and the people who work in them. Servers may allow only their admin to do this. region: where its data is
    kept, on a server with several regions (collab_server_info lists them: id or name); it must be given when
    more than one accepts new organisations, and cannot be changed later. Returns {id, name, role}."""
    name = name.strip()
    if not name:
        raise DocumentError("give the organisation a name")
    body = {"name": name[:200]}
    with _server() as s:
        listed = _regions(s, required=True)
        accepting = [r for r in listed if r.get("accepting") is not False]
        if region is None:
            if len(accepting) > 1:
                names = ", ".join(f"{r['id']} ({r['name']})" for r in accepting)
                raise DocumentError(f"name the region (region=) among: {names}")
            if accepting:
                body["region"] = accepting[0]["id"]
        else:
            body["region"] = next((r["id"] for r in listed
                                   if region.lower() in (r["id"].lower(), r["name"].lower())), region)
        return _ok(s.post("/api/orgs", json=body), "creating the organisation")


@command(mutates=False, category="collab")
def collab_libraries(org: str | None = None) -> dict:
    """The libraries of an organisation that you can open: projects that hold its shared parts, which every member
    can insert into assemblies (collab_insertable lists their parts first). org: organisation id or name; default:
    your only organisation. Returns {libraries: [{id, name, org_id, role}]} (role: yours in that library); empty
    when there are none, or when the server does not know libraries. When the server cannot be reached, the list
    last seen here is given, with offline: true and saved_at. When only the organisation's region cannot be reached,
    the answer has unavailable: true and the libraries seen here last (an empty list then does not mean none). Make one with collab_create_project(library=True)."""
    def fetch():
        with _server() as s:
            return _fetch_orgs(s)
    orgs, offline = _listing("orgs", "", fetch)
    orgs = [o for o in orgs if isinstance(o, dict) and isinstance(o.get("id"), str) and isinstance(o.get("name"), str)]
    o = _pick_org(orgs, org)
    libs = [{"id": p["id"], "name": p.get("name"), "org_id": o["id"], "role": p.get("role")}
            for p in o.get("projects") or [] if isinstance(p, dict) and p.get("kind") == "library"
            and isinstance(p.get("id"), str)]
    return {"libraries": libs, **({"unavailable": True} if o.get("unavailable") else {}), **offline}


@command(mutates=False, category="collab")
def collab_set_library(project: str, library: bool) -> dict:
    """Turn a project into a library (library=True) or a library back into a project (library=False); you must
    own it. A library's parts can be opened and inserted by every member of the organisation; a project's only by
    its own members, so a library that becomes a project is no longer open to those who had no role in it. A
    library whose parts assemblies in other projects use cannot become a project: the answer is {converted: false,
    copy_instead: true, message (who uses it)} and nothing changed; the library stays for its users, and
    collab_copy_project makes a project of a copy of it. Otherwise returns the project {id, name, org_id, role,
    kind, converted}; converted is false when it already was what you asked for (nothing changed).

    For an agent the user is asked first, each time: {needs: "inserted_files", waiting_for: "user", goes: {kind: "access", title,
    name, server, facts: [{label, text}], notes}, message}, and nothing was done. They answer in the openswx window; tell them, and call this
    again with the same arguments once they have. Their yes is for that once. When they refuse, the call fails and says so. In a
    batch, a macro or a job it is refused: run it on its own."""
    from openswx.collab import auth
    from openswx.files import cloud
    who = insertask.sign_in()
    with _server(who[0]) as s:
        p = _project(s, project)
        if by_agent():
            org, kind = _said(p, "org_name", "the organisation's name"), "library" if library else "project"
            if p.get("kind") == kind:
                return {**{k: p[k] for k in ("id", "name", "org_id", "role", "kind") if k in p}, "converted": False, "message": f"it is a {kind} already: nothing was done"}
            insertask.access("collab_set_library", who, title="make a project a library" if library else "make a library a project", name=shown(_said(p, "name", "the project's name")),
                             facts=_place_facts(org, p), notes=[*insertask.namesakes(_orgs_around(s, p["id"]), p["org_id"], p["id"]), *(
                                 [_FOR_ALL, "Once assemblies in other projects use its parts, it can only be copied, not changed back."] if library else
                                 ["Then only people with a role in it, and the owners and admins of the organisation, can open it. The others lose it.",
                                  "If assemblies in other projects use its parts, nothing changes."])],
                             same=(p["id"], bool(library)), now=(p["name"], org, p.get("kind")))
        with insertask.sending():
            r = s.patch(f"/api/projects/{_id(p['id'], 'project')}", json={"kind": "library" if library else "project"})
    what = "turning the project into a library" if library else "turning the library into a project"
    if r.status_code == 409:
        message = cloud._used_in(r) or f"{what}: {auth.error_text(r)}"
        if not library and _copy_instead(r):
            return {"converted": False, "copy_instead": True, "message": message}
        raise DocumentError(f"{what}: {message}")
    if r.status_code == 422 and "kind must be" not in auth.error_text(r):
        raise DocumentError(_OLD_SERVER)
    made = _ok(r, what)
    if not isinstance(made, dict) or made.get("kind") != ("library" if library else "project"):
        raise DocumentError(_OLD_SERVER)
    was = "library" if p.get("kind") == "library" else "project"
    return {**made, "converted": was != made["kind"]}


@command(mutates=False, category="collab")
def collab_copy_project(project: str, name: str | None = None, library: bool = False) -> dict:
    """Copy a project (id or name) into a new project in the same organisation; you become the new project's
    owner. Its folders and documents are copied as they are now (each document's latest state, without history,
    versions or members); assemblies in the copy use the copied parts. name: default "<name> (copy)". library:
    make the copy a library. This is how a library that other projects use becomes a project: the library stays
    as it is. Returns the new project {id, name, org_id, role, kind, org_visible} with {from (the source's id),
    documents, folders, pins_to_source, pins_dropped}; pins_to_source counts components that still use the
    source's older states; pins_dropped counts components of the copied assemblies that lost their part because
    it lives in a project you cannot open (0 from a server that does not say). Needs the server to be reachable
    (and to know copies: a server before 4b does not).

    For an agent the user is asked first, each time: {needs: "inserted_files", waiting_for: "user", goes: {kind: "access", title,
    name, server, facts: [{label, text}], notes}, message}, and nothing was done. They answer in the openswx window; tell them, and call this
    again with the same arguments once they have. Their yes is for that once. When they refuse, the call fails and says so. In a
    batch, a macro or a job it is refused: run it on its own."""
    who = insertask.sign_in()
    with _server(who[0]) as s:
        p = _project(s, project)
        body = {"name": name if name is not None else f"{p['name'][:190]} (copy)",
                "kind": "library" if library else "project"}
        if by_agent():  # (a plain copy too: the agent chooses its name, and later questions show that name)
            org, kind = _said(p, "org_name", "the organisation's name"), body["kind"]
            insertask.access("collab_copy_project", who, title=f"copy a {'library' if p.get('kind') == 'library' else 'project'} into a new {kind}", name=shown(_said(p, "name", "the project's name")),
                             facts=[*_place_facts(org, p), (f"Name of the new {kind}", insertask.whole(body["name"]))],
                             notes=[*insertask.namesakes(_orgs_around(s, p["id"]), p["org_id"], p["id"], copy=body["name"]), "The copy has all folders and documents of it, as they are now.",
                                    _FOR_ALL if library else "Only you and the owners and admins of the organisation can open the copy. You own it and decide who else can."],
                             same=(p["id"], body["name"], kind), now=(p["name"], org, p.get("kind")))
        with insertask.sending():
            r = s.post(f"/api/projects/{_id(p['id'], 'project')}/copy", json=body)
    if r.status_code == 405 or (r.status_code == 404 and not r.content):  # (no such route, not "no such project")
        raise DocumentError("copying the project: this server does not know copies; update openswx-collab")
    made = _ok(r, "copying the project")
    proj = made.get("project") if isinstance(made, dict) else None
    if not isinstance(proj, dict) or not isinstance(proj.get("id"), str):
        raise DocumentError("copying the project: the server's answer is not a project")

    def count(key):
        v = made.get(key)
        return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else 0
    return {**proj, "from": made.get("from") if isinstance(made.get("from"), str) else p["id"],
            "documents": count("documents"), "folders": count("folders"), "pins_to_source": count("pins_to_source"),
            "pins_dropped": count("pins_dropped")}


def _json_or_none(r, default):
    try:
        v = r.json()
    except (ValueError, RecursionError):
        return default
    return v if isinstance(v, dict) else default


def _copy_instead(r) -> bool:
    """Does a 409 say `copy_instead: true` (bare or inside `detail`)? The body is hostile input."""
    try:
        body = r.json()
    except (ValueError, RecursionError):
        return False
    if isinstance(body, dict) and isinstance(body.get("detail"), dict):
        body = body["detail"]
    return isinstance(body, dict) and body.get("copy_instead") is True


_MAX_USED_ROWS = 500
_MAX_USED_NAME = 200
_MAX_USED_COMPONENTS = 500  # per assembly
_MAX_USED_ID = 100  # an id; a component's name is cut at _MAX_USED_NAME


@command(mutates=False, category="collab")
def collab_used_in(document_id: str) -> dict:
    """The assemblies that use a cloud part or subassembly directly (the ones in projects you can open): {assemblies:
    [{id, name, project_id, components: [{component, seq}]}], hidden: false, truncated}; components are the
    assembly's components that use it and the state (seq) each is pinned to. Assemblies in projects you cannot
    open are not listed or counted (the server does not say whether there are any). At most 500 assemblies and
    500 components of each are given, names cut to 200 characters: truncated is true when any of that cut
    something off (the list is then partial). Use it before changing or deleting a part, for instance one in a
    library."""
    document_id = _id(document_id, "document")
    with _server() as s:
        got = _ok(s.get(f"/api/documents/{document_id}/used-in"), "listing where it is used")
    if not isinstance(got, list):
        raise DocumentError("listing where it is used: the server's answer is not a list")
    out = []
    truncated = len(got) > _MAX_USED_ROWS
    for row in got[:_MAX_USED_ROWS]:
        d = row.get("document") if isinstance(row, dict) else None
        if not isinstance(d, dict) or not all(isinstance(d.get(k), str) and d[k] for k in ("id", "name", "project_id")):
            continue
        if len(d["id"]) > _MAX_USED_ID or len(d["project_id"]) > _MAX_USED_ID:
            truncated = True
            continue
        comps = row.get("components")
        if len(d["name"]) > _MAX_USED_NAME or (isinstance(comps, list) and (
                len(comps) > _MAX_USED_COMPONENTS
                or any(isinstance(c, dict) and len(str(c.get("component"))) > _MAX_USED_NAME for c in comps))):
            truncated = True
        out.append({"id": d["id"], "name": d["name"][:_MAX_USED_NAME], "project_id": d["project_id"],
                    "components": [{"component": c["component"][:_MAX_USED_NAME], "seq": c["seq"]}
                                   for c in comps[:_MAX_USED_COMPONENTS]
                                   if isinstance(c, dict) and isinstance(c.get("component"), str)
                                   and isinstance(c.get("seq"), int) and not isinstance(c.get("seq"), bool)]
                    if isinstance(comps, list) else []})
    return {"assemblies": out, "hidden": False, "truncated": truncated}


# what a role lets someone do, for the question about an agent's request (docs/protocol.md of openswx-collab, "Roles")
_ORG_ROLES = {"owner": "owner: decides everything in the organisation and owns every project in it",
              "admin": "admin: manages members and invitations and owns every project in it",
              "member": "member: opens its libraries and the projects they are given a role in"}
_PROJECT_ROLES = {"owner": "owner: changes and deletes its documents and decides who has access",
                  "editor": "editor: opens and changes its documents", "viewer": "viewer: opens its documents and cannot change them"}
_FOR_ALL = "Every member of the organisation, also those who join later, can open what is in a library and use its parts."


def _said(row: dict, key: str, what: str) -> str:
    """What the server says, for a question to the user; DocumentError when it does not say it."""
    v = row.get(key) if isinstance(row, dict) else None
    if not isinstance(v, str) or not v.strip():
        raise DocumentError(f"the server does not say {what}, so the user cannot be asked about this and nothing was done")
    return v


def _people(s, path: str) -> list[dict]:
    got = _ok(s.get(path), "looking up who this is about")
    return [m for m in got if isinstance(m, dict)] if isinstance(got, list) else []


def _person(people: list[dict], user: str, where: str) -> tuple[str, str, str]:
    """(name, email address, role) of the user with this id among `people`; DocumentError when they are not there."""
    m = next((m for m in people if m.get("id") == user), None)
    if m is None:
        raise DocumentError(f"nobody with the id {user!r} is in {where}")
    return tuple(_said(m, k, f"the {what} of {user}") for k, what in (("name", "name"), ("email", "email address"), ("role", "role")))


def _place_facts(o: str, p: dict | None = None) -> list[tuple[str, str]]:
    kind = "Library" if p is not None and p.get("kind") == "library" else "Project"
    return [*([(kind, shown(_said(p, "name", "the project's name")))] if p is not None else []), ("Organisation", shown(o))]


def _person_facts(name: str, email: str) -> list[tuple[str, str]]:
    return [("Person", shown(name)), ("Email address", insertask.whole(email))]


def _letters(email: str) -> list[str]:
    """A note when an email address has letters that can look like others."""
    return insertask.letters(email, "This address")


def _role(role: str | None, roles: dict) -> str:
    return "none" if role is None else roles.get(role) or shown(role)


_YOURSELF = "This is your own account."


@command(mutates=False, category="collab")
def collab_members(org: str | None = None) -> dict:
    """The people in an organisation (id or name; default: your only one) with their roles (owner, admin,
    member), and, for owners and admins, the invitations not yet accepted. Returns {org, members, invites}; on a
    server with several regions, org.region_name says where the organisation's data is kept."""
    with _server() as s:
        o = _org(s, org)
        members = _ok(s.get(f"/api/orgs/{o['id']}/members"), "listing the members")
        invites = []
        if o.get("role") in ("owner", "admin"):
            invites = _ok(s.get(f"/api/orgs/{o['id']}/invites"), "listing the invitations")
    from openswx.collab import auth, regions
    listed = regions.of(auth.server()).listed()
    if len(listed) > 1:
        name = next((r["name"] for r in listed if r["id"] == o.get("region")), None)
        if name:
            o = {**o, "region_name": name}
    return {"org": o, "members": members, "invites": invites}


@command(mutates=False, category="collab")
def collab_invite(org: str | None = None, email: str | None = None, role: Literal["admin", "member"] = "member",
                  project: str | None = None, project_role: Literal["owner", "editor", "viewer"] = "editor",
                  days: int = 7) -> dict:
    """Invite someone to an organisation (owners and admins). email: their address (the server emails them the
    link if it can; without an address, anyone with the link can join). project: also give them a role in this
    project (id or name). Returns the invite with its link (url) and code, to send them yourself: they are shown
    only now. They accept it themselves, in their openswx window, with the link or the code.

    For an agent the user is asked first, each time: {needs: "inserted_files", waiting_for: "user", goes: {kind: "access", title,
    name, server, facts: [{label, text}], notes}, message}, and nothing was done. They answer in the openswx window; tell them, and call this
    again with the same arguments once they have. Their yes is for that once. When they refuse, the call fails and says so. In a
    batch, a macro or a job it is refused: run it on its own."""
    body: dict[str, Any] = {"role": role, "days": max(1, min(int(days), 90))}
    if email and email.strip():
        body["email"] = email.strip()[:320]
    who, p = insertask.sign_in(), None
    with _server(who[0]) as s:
        o = _org(s, org)
        if project:
            p = _project(s, project)
            if p["org_id"] != o["id"]:
                raise DocumentError(f"project {p['name']!r} is not in {o['name']}")
            body["projects"] = [{"project_id": p["id"], "role": project_role}]
        if by_agent():
            to, name = body.get("email"), _said(o, "name", "the organisation's name")
            anyone = "anyone who has the link"
            insertask.access("collab_invite", who, title="invite someone to an organisation", name=insertask.whole(to) if to else anyone,
                             facts=[("Email address", insertask.whole(to)) if to else ("Who", f"{anyone} (the first one to use it)"), *_place_facts(name),
                                    ("Role in the organisation", _role(role, _ORG_ROLES)),
                                    *([*_place_facts(name, p)[:1], ("Role in the project", _role(project_role, _PROJECT_ROLES))] if p else []),
                                    ("Valid for", f"{body['days']} day{'s' if body['days'] != 1 else ''}")],
                             notes=[*_letters(to or ""), *insertask.namesakes(_orgs_around(s, p["id"] if p else None), o["id"], p["id"] if p else None),
                                    "The agent gets the link and the code of the invitation too, and can pass them on.",
                                    *(["The server also emails the link to that address if it can. Only an account with that address can use it."] if to else [])],
                             same=(o["id"], to, role, body["days"], *((p["id"], project_role) if p else ())), now=(name, *((p["name"], p.get("kind")) if p else ())))
        with insertask.sending():
            r = s.post(f"/api/orgs/{o['id']}/invites", json=body)
        inv = _ok(r, "inviting")
    return {"org": o["name"], **{k: inv.get(k) for k in ("id", "email", "role", "projects", "expires_at", "url", "emailed")},
            "code": inv.get("token")}


@command(mutates=False, category="collab")
def collab_cancel_invite(invite: str, org: str | None = None) -> dict:
    """Withdraw an invitation that has not been accepted (its id, from collab_members)."""
    invite = _id(invite, "invitation")
    with _server() as s:
        o = _org(s, org)
        _ok(s.delete(f"/api/orgs/{o['id']}/invites/{invite}"), "withdrawing the invitation")
    return {"cancelled": invite}


@command(mutates=False, category="collab")
def collab_set_role(user: str, role: Literal["owner", "admin", "member"], org: str | None = None) -> dict:
    """Change someone's role in an organisation (user: their id, from collab_members). Admins manage members and
    invitations; only an owner can make or unmake owners, and an organisation keeps at least one owner. An
    agent that asks for the role they have already gets {id, role, changed: false, message}.

    For an agent the user is asked first, each time: {needs: "inserted_files", waiting_for: "user", goes: {kind: "access", title,
    name, server, facts: [{label, text}], notes}, message}, and nothing was done. They answer in the openswx window; tell them, and call this
    again with the same arguments once they have. Their yes is for that once. When they refuse, the call fails and says so. In a
    batch, a macro or a job it is refused: run it on its own."""
    user = _id(user, "user")
    who = insertask.sign_in()
    with _server(who[0]) as s:
        o = _org(s, org)
        if by_agent():
            place = _said(o, "name", "the organisation's name")
            people = _people(s, f"/api/orgs/{o['id']}/members")
            name, email, was = _person(people, user, place)
            about = [*([_YOURSELF] if user == who[1] else []), *_letters(email)]
            if was == role:
                return {"id": user, "role": role, "changed": False, "message": "they have that role already: nothing was done"}
            insertask.access("collab_set_role", who, title="change someone's role in an organisation", name=shown(name),
                             facts=[*_person_facts(name, email), *_place_facts(place), ("Role now", _role(was, _ORG_ROLES)), ("New role", _role(role, _ORG_ROLES))],
                             notes=[*about, *insertask.namesakes(_orgs_around(s), o["id"], members=len(people))], same=(o["id"], user, role), now=(name, email, was, place))
        with insertask.sending():
            r = s.patch(f"/api/orgs/{o['id']}/members/{user}", json={"role": role})
        return _ok(r, "changing the role")


@command(mutates=False, category="collab")
def collab_remove_member(user: str, org: str | None = None) -> dict:
    """Remove someone from an organisation (user: their id; your own id leaves it). They lose its projects and
    their open cloud documents at once; their past work stays.

    For an agent the user is asked first, each time: {needs: "inserted_files", waiting_for: "user", goes: {kind: "access", title,
    name, server, facts: [{label, text}], notes}, message}, and nothing was done. They answer in the openswx window; tell them, and call this
    again with the same arguments once they have. Their yes is for that once. When they refuse, the call fails and says so. In a
    batch, a macro or a job it is refused: run it on its own."""
    user = _id(user, "user")
    who = insertask.sign_in()
    with _server(who[0]) as s:
        o = _org(s, org)
        if by_agent():
            place = _said(o, "name", "the organisation's name")
            people = _people(s, f"/api/orgs/{o['id']}/members")
            name, email, was = _person(people, user, place)
            about = [*([_YOURSELF] if user == who[1] else []), *_letters(email)]
            insertask.access("collab_remove_member", who, title="remove someone from an organisation", name=shown(name),
                             facts=[*_person_facts(name, email), *_place_facts(place), ("Role now", _role(was, _ORG_ROLES))],
                             notes=[*about, *insertask.namesakes(_orgs_around(s), o["id"], members=len(people)),
                                    "{0} lose every project and library of the organisation at once, also documents {1} have open. What {1} made stays.".format(
                                        *(("You", "you") if user == who[1] else ("They", "they")))],
                             same=(o["id"], user), now=(name, email, was, place))
        with insertask.sending():
            r = s.delete(f"/api/orgs/{o['id']}/members/{user}")
        _ok(r, "removing the member")
    return {"removed": user, "org": o["name"]}


def _only_the_user_accepts() -> None:
    if by_agent():
        raise DocumentError(ACCEPTS)


@command(mutates=False, category="collab", mcp=False)
def collab_accept_invite(code: str) -> dict:
    """Join an organisation with the code (or the whole link) from an invitation, as the signed-in account. Only the user does this, in the
    openswx window. Returns {org, role}."""
    _only_the_user_accepts()
    link = code.strip().rstrip("/")
    code = link.rsplit("/", 1)[-1]
    if not code or len(code) > 200:
        raise DocumentError("give the invitation code or link")
    with _server() as s:
        return _ok(_accept(s, link, code), "accepting the invitation")


def _accept(s, link: str, code: str):
    """An invitation is accepted in its organisation's region (elsewhere it does not exist: 404). A link to a
    listed region says which; else the signed-in server is asked, then each region."""
    from openswx.collab import auth, regions
    home = regions.of(auth.server())

    def accept(base: str = ""):
        return s.post(f"{base}/api/invites/accept", json={"token": code})

    def attempt(base: str = ""):
        """(answer, None) or (None, why): where there are regions, one that is down does not stop the others."""
        import httpx
        try:
            return accept(base), None
        except httpx.TransportError as exc:
            if not home.listed():
                raise
            return None, exc

    if "://" in link and not link.startswith(auth.server() + "/"):
        _regions(s)
        base = home.region_of(link)
        if base is not None:
            return accept(base)
    r, failed = attempt()
    busy = r is not None and r.status_code >= 500 and len(home.listed()) > 1
    if r is None or r.status_code == 404 or busy:
        listed = _regions(s) if r is not None and r.status_code == 404 else home.listed()
        asked = regions._address(auth.server())
        for base in dict.fromkeys(x["api_base"] for x in listed):
            if regions._address(base) == asked:
                continue
            other, why = attempt(base)
            if other is None:
                failed = why
            elif other.status_code >= 500:
                r = other  # (kept, to be told when no region takes it)
            elif other.status_code != 404:
                return other
        if failed is not None and (r is None or r.status_code < 500):
            raise failed
    return r


@command(mutates=False, category="collab")
def collab_project_members(project: str) -> dict:
    """Who has a role in a project (id or name): owner, editor or viewer. Returns {project, members}."""
    with _server() as s:
        p = _project(s, project)
        return {"project": p, "members": _ok(s.get(f"/api/projects/{p['id']}/members"), "listing the project's members")}


def _ask_project_role(s, who: tuple, p: dict, user: str, role: str | None) -> dict | None:
    """Ask the user before an agent gives someone the role `role` in project `p`, or takes theirs away (None). The answer for the agent when they
    have that role already, else None."""
    org, command = _said(p, "org_name", "the organisation's name"), "collab_set_project_role" if role else "collab_remove_project_member"
    title = "give someone a role in a project" if role else "take someone's role in a project away"
    has = next((m for m in _people(s, f"/api/projects/{p['id']}/members") if m.get("id") == user), None)
    if role is None and has is None:
        raise DocumentError(f"nobody with the id {user!r} has a role in {p['name']}")
    was = _said(has, "role", f"the role of {user}") if has is not None else None
    if role is not None and was == role:
        return {"id": user, "role": role, "changed": False, "message": "they have that role already: nothing was done"}
    people = _people(s, f"/api/orgs/{_id(p['org_id'], 'organisation')}/members")
    name, email, in_org = _person(people, user, org)
    own = user == who[1]
    they, start = ("you", "You") if own else ("they", "They")
    notes = [*([_YOURSELF] if own else []), *_letters(email), *insertask.namesakes(_orgs_around(s, p["id"]), p["org_id"], p["id"], members=len(people))]
    if in_org in ("owner", "admin"):
        notes.append(f"As {in_org} of the organisation {they} own every project in it, whatever role {they} have here.")
    elif p.get("kind") == "library":
        notes.append(f"It is a library: every member of the organisation can open it, whatever role {they} have here.")
    elif role is None:
        notes.append(f"{start} cannot open the project any more, and documents of it that {they} have open close. What {they} made stays.")
    insertask.access(command, who, title=title, name=shown(name), notes=notes,
                     facts=[*_person_facts(name, email), *_place_facts(org, p), ("Role now", _role(was, _PROJECT_ROLES)), *([("New role", _role(role, _PROJECT_ROLES))] if role else [])],
                     same=(p["id"], user, role), now=(name, email, was, in_org, p["name"], org, p.get("kind")))


@command(mutates=False, category="collab")
def collab_set_project_role(project: str, user: str, role: Literal["owner", "editor", "viewer"]) -> dict:
    """Give someone in the organisation a role in a project, or change it (project owners): owner, editor (can
    change its documents) or viewer (can only look). user: their id. An
    agent that asks for the role they have already gets {id, role, changed: false, message}.

    For an agent the user is asked first, each time: {needs: "inserted_files", waiting_for: "user", goes: {kind: "access", title,
    name, server, facts: [{label, text}], notes}, message}, and nothing was done. They answer in the openswx window; tell them, and call this
    again with the same arguments once they have. Their yes is for that once. When they refuse, the call fails and says so. In a
    batch, a macro or a job it is refused: run it on its own."""
    user = _id(user, "user")
    who = insertask.sign_in()
    with _server(who[0]) as s:
        p = _project(s, project)
        if by_agent():
            if (same := _ask_project_role(s, who, p, user, role)) is not None:
                return same
        with insertask.sending():
            r = s.put(f"/api/projects/{p['id']}/members/{user}", json={"role": role})
        return _ok(r, "setting the project role")


@command(mutates=False, category="collab")
def collab_remove_project_member(project: str, user: str) -> dict:
    """Take someone's role in a project away (project owners). user: their id.

    For an agent the user is asked first, each time: {needs: "inserted_files", waiting_for: "user", goes: {kind: "access", title,
    name, server, facts: [{label, text}], notes}, message}, and nothing was done. They answer in the openswx window; tell them, and call this
    again with the same arguments once they have. Their yes is for that once. When they refuse, the call fails and says so. In a
    batch, a macro or a job it is refused: run it on its own."""
    user = _id(user, "user")
    who = insertask.sign_in()
    with _server(who[0]) as s:
        p = _project(s, project)
        if by_agent():
            _ask_project_role(s, who, p, user, None)
        with insertask.sending():
            r = s.delete(f"/api/projects/{p['id']}/members/{user}")
        _ok(r, "removing them from the project")
    return {"removed": user, "project": p["name"]}


@command(category="collab")
def collab_disable() -> dict:
    """Stop live collaboration for the active document: it stops syncing and stays open as an ordinary local part
    (save it with save_part to keep it). The cloud document itself stays on the server for the others. Changes
    still waiting for the server stay on disk and go the next time you open the cloud part (pending_kept says
    how many)."""
    c = _client()
    pending = c.status()["pending"]
    name = c.doc.name
    c.close()
    from openswx.collab import doc as D
    for other in list(D.CLIENTS.values()):  # (components that followed this part show their pinned state at once)
        if not other.closed and getattr(other, "KIND", None) == "assembly":
            other.follow()
    return {"stopped": c.document_id, "document": name, "pending_kept": pending}


@command(mutates=False, category="collab")
def collab_lock(features: list[str], document: str | None = None, owner: str | None = None) -> dict:
    """Lock features or sketches of the active cloud document (by name) so nobody else can change them while you
    work on them, as opening a sketch or a feature's panel does. 'structure' locks the feature tree's shape
    (deleting and reordering). Locks last while you are connected (and 60 s after a dropped connection); free
    them with collab_unlock. document: a cloud document id instead of the active one. owner: who in this app took
    them (the UI passes its page's id, so the locks are freed when that page goes away). Returns {granted:
    [names], denied: {name: who holds it}}."""
    c = _client(document)
    names = {"/".join(c.feature_target(n)): n for n in features}
    res = c.lock([k.split("/") for k in names])
    granted = ["/".join(p) for p in res["granted"]]
    if owner:
        _need()[1].own(owner, c.document_id, res["granted"])
    denied = {}
    for d in res["denied"]:
        key = "/".join(d.get("path") or [])
        denied[names.get(key, key)] = (d.get("holder") or {}).get("name") or d.get("why") or "not lockable"
    return {"granted": [names.get(k, k) for k in granted], "denied": denied}


@command(mutates=False, category="collab")
def collab_unlock(features: list[str], document: str | None = None, owner: str | None = None) -> dict:
    """Release locks taken with collab_lock (feature or sketch names, or 'structure'). document: a cloud document id
    instead of the active one; owner: as given to collab_lock."""
    c = _client(document)
    targets = [c.feature_target(n) for n in features]
    c.unlock(targets)
    if owner:
        _need()[1].disown(owner, c.document_id, targets)
    return {"released": features}


@command(mutates=False, category="collab")
def collab_history(limit: int = 50, document_id: str | None = None, after: int | None = None,
                   before: int | None = None) -> dict:
    """The edit history of the active cloud document, newest first: [{seq, author: {id, name}, time, command,
    reverts, reverted_by, broke, by_server: a restore or a revert the server made}], plus its named versions. Use a
    seq or version name with collab_restore (the whole document back to then), or a seq with collab_revert (that
    one change taken back). document_id: another cloud document's history instead (open or not; e.g. a part a
    cloud assembly uses, to see what changed since the state it is pinned to). after / before: only the changes
    with a seq above `after` and below `before`. limit: at most this many (1 to 500). Returns {document_id, seq
    (the open document's seq, or None), history, versions}."""
    def number(v, what: str):
        if v is not None and (isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= 2**53 - 1):
            raise DocumentError(f"{what}: a change number (a whole number from 0)")
        return v
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise DocumentError("limit: a whole number from 1 to 500")
    after, before = number(after, "after"), number(before, "before")
    if document_id is not None:
        check_pin(document_id)
    if not _can_let_go():  # (never a network call under the command lock)
        raise DocumentError("collab_history asks the collaboration server, so it cannot run inside a batch or another "
                            "command: call it on its own")
    if document_id is None:
        c = _client()
        doc, url, seq = c.document_id, c.server, c.seq
    else:
        auth, client = _need()
        c = client.CLIENTS.get(document_id)
        open_c = c is not None and not c.closed
        doc, url, seq = document_id, c.server if open_c else auth.server(), c.seq if open_c else None
    params: dict[str, Any] = {"limit": max(1, min(limit, 500))}
    if after is not None:
        params["after"] = after
    if before is not None:
        params["before"] = before
    with _server(url) as s:
        hist = _ok(s.get(f"/api/documents/{doc}/history", params=params), "reading the history")
        versions = _ok(s.get(f"/api/documents/{doc}/versions"), "reading the versions")
    return {"document_id": doc, "seq": seq, "history": [_entry(h) for h in hist or [] if isinstance(h, dict)],
            "versions": versions}


def _entry(h: dict) -> dict:
    """A history entry as the commands show it: the author as {id, name}, without the operations (large)."""
    out = {k: h.get(k) for k in ("seq", "time", "command", "reverts", "reverted_by", "broke", "client_id",
                                 "change_id")}
    author = h.get("author")
    out["author"] = author if isinstance(author, dict) else {"id": author, "name": h.get("author_name") or ""}
    out["by_server"] = h.get("client_id") in (None, "~server")  # (a restore or a revert from history)
    return out


@command(mutates=False, category="collab")
def collab_name_version(name: str, note: str = "", seq: int | None = None) -> dict:
    """Name the current state of the active cloud document (or the state after change `seq`) as a version, e.g.
    'Rev A'. Named versions are what assemblies pin and what collab_restore can go back to."""
    c = _client()
    body: dict[str, Any] = {"name": name, "note": note}
    if seq is not None:
        body["seq"] = seq
    with _server(c.server) as s:
        return _ok(s.post(f"/api/documents/{c.document_id}/versions", json=body), "naming the version")


@command(category="collab")
def collab_restore(seq: int | None = None, version: str | None = None) -> dict:
    """Put the active cloud document back to an earlier state, for everyone: the state after change `seq`, or a
    named version. Nothing is lost: the restore is itself a new change in the history (and can be restored
    away). Refused while someone else holds a lock (your own locks do not stand in the way)."""
    c = _client()
    if (seq is None) == (version is None):
        raise DocumentError("give seq or version (one of them)")
    with _server(c.server) as s:
        r = s.post(f"/api/documents/{c.document_id}/restore", json={"seq": seq} if seq is not None else {"version": version})
    if r.status_code == 409:
        auth, _ = _need()
        try:
            d = r.json().get("detail")
            d = d if isinstance(d, dict) else {"message": str(d)}
            who = sorted({c._name_of(x.get("by")) for x in d.get("conflicts") or [] if isinstance(x, dict)})
        except (ValueError, AttributeError):
            d, who = {}, []
        raise DocumentError(f"cannot restore: {d.get('message') or auth.error_text(r)}" + (f" ({', '.join(who)})" if who else ""))
    new = _ok(r, "restoring")["seq"]
    end = time.time() + 15.0
    with unlocked():  # (the applier brings the restore in meanwhile)
        while (c.seq or 0) < new and c.connected and time.time() < end:
            time.sleep(0.05)
    return {"seq": new, **APP.active_doc.summary()}


@command(mutates=False, category="collab")
def collab_revert(seq: int) -> dict:
    """Take back one change from the active cloud document's history, anyone's (editors): the server applies
    that change's inverse as a new change, for everyone. Refused when someone has changed the same thing since,
    holds a lock on it, or it was reverted already (the reason is given). seq: the change, from collab_history.
    Returns {seq: the document's seq afterwards, reverted: seq}."""
    c = _client()
    if isinstance(seq, bool) or not isinstance(seq, int) or seq < 1:
        raise DocumentError("seq is a change number from collab_history (1 or more)")
    out = c.revert(seq)
    return {"seq": out["seq"], "reverted": seq}


@command(mutates=False, category="collab")
def collab_presence(pointer: dict | None = None, selection: list[str] | None = None, tool: str | None = None,
                    camera: dict | None = None, draft: dict | None = None, clear_draft: bool = False) -> dict:
    """Tell the others in the active cloud document where you are: pointer ({point: [x, y, z], face: persistent
    face name}), selection (persistent names), tool (the command or panel in use), camera (for follow-my-view);
    draft: unfinished work to preview on their screens (sketch entities, panel parameters), clear_draft to remove
    it. Relayed as given, never stored. Returns {sent}."""
    return send_presence(pointer=pointer, selection=selection, tool=tool, camera=camera, draft=draft,
                         clear_draft=clear_draft)


PRESENCE_ARGS = {"pointer": dict, "selection": list, "tool": str, "camera": dict, "draft": dict, "clear_draft": bool}


def send_presence(**args) -> dict:
    """collab_presence without the command lock (the UI sends it about 20 times a second; it reads no document,
    so it never waits behind a rebuild). Arguments as collab_presence's, checked here."""
    for k, v in args.items():
        if k not in PRESENCE_ARGS:
            raise DocumentError(f"collab_presence has no argument {k!r}")
        if v is not None and not isinstance(v, PRESENCE_ARGS[k]):
            raise DocumentError(f"collab_presence: {k} must be a {PRESENCE_ARGS[k].__name__}")
    c = _client()
    data = {k: args[k] for k in ("pointer", "selection", "tool", "camera") if args.get(k) is not None}
    sent = c.presence(data) if data else True
    if args.get("draft") is not None or args.get("clear_draft"):
        sent = c.draft(None if args.get("clear_draft") else args["draft"]) and sent
    return {"sent": bool(sent)}


@command(category="collab")
def collab_discard_held() -> dict:
    """Give up the changes of yours that the active cloud part holds and has not sent: those made while it is
    read-only for you (the status says "Read only: N changes held"), those held because the server refused an
    imported body ("Held: N changes not sent"), or ones the server never answered. The part
    as it was with them is kept first as a local file in the "Sync copies" folder (copy), then the part shows
    the server's state. Returns {discarded: how many, copy: the file}."""
    return _client().discard_pending()


# ----------------------------------------------------------------------------------------------- Sync issues


def _issue(issue_id) -> tuple[str, dict]:
    """(the signed-in server, the Sync issue with this id) or DocumentError."""
    auth, _ = _need()
    from openswx.collab import issues
    url = auth.server()
    if not url:
        raise DocumentError(auth.signed_out())
    if not isinstance(issue_id, str):
        raise DocumentError("id: a Sync issue's id, from collab_issues")
    try:
        it = issues.find(url, issue_id)
    except ValueError:
        it = None
    if it is None:
        raise DocumentError(f"no Sync issue {issue_id!r}: collab_issues lists them"[:200])
    return url, it


def _issue_client(it: dict):
    """The open client of the issue's part, made the active part (opened first when it is not open: from its
    store, or from the server, the command lock let go while it is waited for), so what is done to it and its
    undo are on the part on screen."""
    _, client = _need()
    doc_id = it.get("doc_id")
    if not doc_id:
        raise DocumentError("this issue is not about a cloud part")
    open_cloud_document(doc_id)
    c = client.CLIENTS.get(doc_id)
    if c is None or c.closed:
        raise DocumentError(f"the cloud part {it.get('part') or doc_id} could not be opened")
    return c


def _open_local(path) -> dict:
    from pathlib import Path

    from openswx.commands.document import _ask_about, _open, _recent
    from openswx.system import shareask
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(str(p))
    with shareask.opening() as ask:
        waiting = _ask_about(ask, p)
        if waiting is not None:  # (the user's page then opens the file itself, with the answer)
            return waiting
        APP.drop_throwaway()
        got = _open(p, True)
        _recent(p)
        return {"opened": str(p), "path": str(p), **got}


def _keep_yours(url: str, it: dict):
    """A refused change that kept no copy: one is made now from your version saved with the issue (Open)."""
    from openswx.collab import blobs as B
    from openswx.collab import copies, ids, issues, store
    _, client = _need()
    host = ids.host_of(url)
    try:
        _base, yours = issues.versions(host, it["id"])
    except issues.IssueError as exc:
        raise DocumentError(str(exc)) from exc
    c = client.CLIENTS.get(it["doc_id"])
    if c is not None and not c.closed and c.blobs is not None:
        doc = c.blobs.internalize(yours, strict=False)
    else:
        b = B.Blobs(store._server_folder(host) / store._safe_doc_id(it["doc_id"]) / "blobs")
        try:
            doc = b.internalize(yours, strict=False)
        finally:
            b.close()
    path = copies.keep(doc, it.get("part") or "Part")
    issues.set_copy(host, it["id"], path)
    return path


@command(mutates=False, category="collab")
def collab_issues() -> dict:
    """The Sync issues list: everything about your cloud parts that needs you, on the signed-in server, newest
    first. Each issue: {id, kind, doc_id (the cloud part), part (its name), when (seconds since 1970; None for a
    held queue, which is now), why (what happened, with who clashed), who (their names), copy (a kept copy in
    the Sync copies folder, or None), copy_exists, actions (of "open", "apply", "dismiss")}. Kinds: "refused" (a
    change of yours the server refused and openswx undid: collab_issue_apply makes it again on the part as it is
    now), "held" (changes kept on this computer and not sent: dismissing gives them up, as collab_discard_held),
    "kept_copy" (a copy of your edits in Sync copies, kept when the part was deleted or taken from you or held
    changes were given up), "move_failed" (a move into the Cloud that did not finish, or a copy when copied is true: source, target). Returns
    {issues, count}; signed out, none."""
    if not available():
        return {"issues": [], "count": 0}
    auth, _ = _need()
    from openswx.collab import issues
    url = auth.server()
    if not url:
        return {"issues": [], "count": 0}
    try:
        got = issues.listing(url)
    except ValueError:
        got = []
    return {"issues": got, "count": len(got)}


@command(category="collab")
def collab_issue_open(id: str) -> dict:
    """Open what a Sync issue is about (id: from collab_issues): its kept copy in Sync copies when it has one (a
    refused change without one gets one now, from your version saved with the issue), the local file of a move
    that failed, or else the cloud part itself (as collab_open does). Returns {opened: the file or document id}
    with what opening it returns."""
    from pathlib import Path

    from openswx.collab import copies
    url, it = _issue(id)
    copy = it.get("copy")
    if copy and Path(copy).is_file():
        confine("collab_issue_open", copy, "kept copy")  # (an agent with a workspace: only files inside it)
        return {"issue": it["id"], **_open_local(copy)}
    if it["kind"] == "refused" and it.get("versions"):
        confine("collab_issue_open", copies.folder(), "Sync copies folder")  # (before the copy is written)
        return {"issue": it["id"], **_open_local(_keep_yours(url, it))}
    if it["kind"] == "move_failed" and it.get("source") and Path(it["source"]).is_file():
        confine("collab_issue_open", it["source"], "file")
        return {"issue": it["id"], **_open_local(it["source"])}
    if it.get("doc_id"):
        return {"issue": it["id"], "opened": it["doc_id"], **open_cloud_document(it["doc_id"])}
    raise DocumentError("there is nothing left to open for this issue (its copy and file are gone): dismiss it")


@command(category="collab")
def collab_issue_apply(id: str) -> dict:
    """Apply again a refused change of yours (a Sync issue of kind "refused"; id: from collab_issues): your edit
    is made again on top of the cloud part as it is now (opened first if it is not open), as one new change
    that the server judges like any other (it may be refused again) and that undo takes back in one step. When
    what the edit changed is gone (deleted or replaced by someone since), it says so, nothing is applied and the
    issue stays (collab_issue_open shows your version). Done, the issue goes. Returns {applied, changed (False:
    the part had your edit already), pending, document_id}."""
    from openswx.collab import ids, issues
    url, it = _issue(id)
    if it["kind"] != "refused" or not it.get("versions"):
        raise DocumentError("only a refused change can be applied again (this issue is a "
                            f"{it['kind'].replace('_', ' ')})")
    if it.get("no_apply"):
        raise DocumentError("this change cannot be applied again: " + str(it.get("why") or "").rstrip("."))
    host = ids.host_of(url)
    try:
        base, yours = issues.versions(host, it["id"])
    except issues.IssueError as exc:
        raise DocumentError(str(exc)) from exc
    c = _issue_client(it)
    if issues.get(host, it["id"]) is None:  # (opening it let go of the lock: applied or dismissed meanwhile)
        raise DocumentError(f"the Sync issue {it['id']} was applied or dismissed meanwhile: nothing was applied")
    out = c.apply_again(base, yours)
    issues.remove(host, it["id"])
    return {**out, "document_id": c.document_id, "issue": it["id"]}


@command(category="collab")
def collab_issue_dismiss(id: str, delete_copy: bool = False) -> dict:
    """Take an issue off the Sync issues list (id: from collab_issues). A held queue is given up, as
    collab_discard_held does (the part is opened first if it is not open; a copy is kept); a move that failed
    is forgotten (the local file stays, and moving it again starts afresh). The kept copy in Sync copies stays
    unless delete_copy is true (then it goes to the system trash). Returns {dismissed: id, copy_deleted, and for
    a held queue discarded: how many changes were given up (0, with a message, when once opened the part
    turned out to hold nothing any more)}."""
    from openswx.collab import ids, issues
    from openswx.files import transfer
    if not isinstance(delete_copy, bool):
        raise DocumentError("delete_copy: true or false")
    url, it = _issue(id)
    host = ids.host_of(url)
    if delete_copy:  # (copies are only ever deleted from Sync copies: an agent with a workspace, only inside it)
        from openswx.collab import copies
        confine("collab_issue_dismiss", copies.folder(), "Sync copies folder")
    out: dict[str, Any] = {"dismissed": it["id"], "copy_deleted": False}
    copy = it.get("copy")
    if it["kind"] == "held":
        c = _issue_client(it)
        # (opening it may have ended the hold: a welcome that is not read only, a store read whole; looked at and
        # given up in one hold of the part's lock)
        got = c.discard_pending(only_held=True)
        if got.get("held") is False:
            out.update(discarded=0, message=f"{c.part_name()} holds nothing any more (its changes go to the server "
                                            f"as usual): nothing was given up")
            return out
        out["discarded"] = got["discarded"]
        copy = got.get("copy")
        if delete_copy and got.get("issue"):
            issues.remove(host, got["issue"])  # (its copy goes too: nothing of it is left to list)
    elif it["kind"] == "move_failed":
        with unlocked():  # (records on disk only, behind another openswx's records lock: other commands run meanwhile)
            transfer.drop(url, it["id"].removeprefix("move-"))
    else:
        issues.remove(host, it["id"])
    if delete_copy and copy and issues.in_copies(copy):
        from openswx.files.local import trash
        try:
            trash(copy)
            out["copy_deleted"] = True
        except OSError as exc:
            raise DocumentError(f"the issue was dismissed, but its copy could not be put in the trash: {exc}") from exc
    return out
