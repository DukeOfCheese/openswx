"""The Cloud provider: the openswx-collab server the user is signed in to, as one root of the file tree.

Keys: "" or None is the root; `org:<id>` an organisation, `libs:<org id>` the "Libraries" of an organisation (its
projects whose `kind` is "library": the organisation's own list leaves them out and has this entry instead, only
when there is one; a server that says no `kind` has none), `project:<id>` a project (a library too, with
`Entry.library` true), `folder:<id>` a folder,
`doc:<id>` a cloud document (ids as the server gives them). The tree is organisations › projects › folders ›
documents; inside a project or a folder, folders come first, then documents, each by name.

What each entry allows (`Entry.can`) follows the user's role in the project, as the server enforces it:
organisations and projects are listed and opened but never renamed, moved or deleted from here; in a project,
"mkdir"/"create" and renaming or moving folders and documents need an editor; deleting a document, or a folder
(always with everything in it: `DELETE /api/folders/{id}?contents=delete`, for everyone), needs a project
owner. A viewer's entries allow "open" only. Moves stay inside a project.

Signed out (no server or no token, `collab/auth.py`): the provider is still there, as a sign-in prompt. Its
root entry has `sync={"signed_in": False}` and no abilities, `list(None)` is empty with that root entry as
the listing's `parent`, and every other call raises `SignedOut` without asking any server. Signed in, the
root entry's sync is `{"signed_in": True, "server", "user"}`. The root is offered only when the collab extra
is installed (`files.roots()`).

Every listing is saved on this computer as it loads (store.py's `listings.json`, per account). When the
server cannot be reached, `list` serves the saved one: the listing's `parent` carries
`sync={"offline": True, "saved_at": time}` and the entries keep only "open"; a place never listed here raises
`OfflineError`, as does every change (mkdir, rename, move, delete).

Kept up to date, by document id: a document the server answers 404 for (a lookup, a change, or one that
dropped out of a folder's listing since it was saved and is kept on this computer) leaves every saved listing,
its local store and Recent; nothing is asked twice, since the saved listing no longer has it. A 404 also means
"no longer yours to see", so changes in the store never sent are first kept as a copy in Sync copies (the
user's version, as an open part's "gone" does): logged, named in the error of the call that met the 404, and
a "kept_copy" entry of the Sync issues list (collab/issues.py, kept on disk). A store that has to stay (the part is open here, or its waiting changes cannot be read or
kept) is left as it is, and so are its saved row and Recent entry: it stays listed (sync {"gone": True},
"open" only) and opens from the store; the error of the call that met the 404 says which. A document seen
renamed or moved (by this provider, or by someone else and noticed at the next listing or lookup here) brings
along its Recent entry and, when it is open here, its tab title, its status and its store's name: it stays open
and syncing. The server does not announce renames, so a rename made elsewhere shows up here at the next
listing or lookup.

Every document entry's `sync` is its sync state, by document id (collab/syncstate.py: {"state" in the exact words
"Up to date", "N waiting", "Offline, N waiting", "Not on this computer", "Partly on this computer", "View only",
"Sync issue" or "Out of date", "pending", "issues", "here", "open"}), read from the open part's client or else from
its store on this computer without opening it; a listing served offline adds the "offline" and "saved_at" marks to
it. A row the server says is gone keeps {"gone": True} only.

Network calls run without the command lock (`collab/commands_collab._server` lets go of it inside a
command); only the part that renames an open document's tab takes `APP.lock`, waiting for it at most
`LOCK_WAIT` seconds (a listing on a job's thread never hangs on a long command): when it cannot have it, the tab
is renamed at the next listing or lookup.

Requests: a listing asks for the project's folders and the documents in the place listed; a document that left
it since it was saved here and is kept on this computer is asked about once (one request each: these are few,
and none are asked while the server cannot be reached). The project of a folder comes from the listings seen
(this provider's, then those saved on this computer); only a folder never seen here has the projects' folders
asked for, one project at a time until it is found.
"""

from __future__ import annotations

import dataclasses
import datetime
import logging
import re
import sys

from openswx.core.document import DocumentError
from openswx.files import Entry, Listing
from openswx.system import insertask

ROOT = "cloud"
_KEY = re.compile(r"(org|libs|project|folder|doc):([A-Za-z0-9_-]{1,100})")
_EDIT = ("owner", "editor")
SEP = " › "
_MAX_NAME = 200
LOCK_WAIT = 5.0  # seconds _follow waits for APP.lock to rename an open document's tab
log = logging.getLogger(__name__)


class OfflineError(DocumentError):
    """The collaboration server cannot be reached: the saved listing is shown, and changes wait for a connection."""


class SignedOut(DocumentError):
    """No one is signed in to a collaboration server here (the Cloud root is a sign-in prompt)."""


def _gone_words(got) -> str:
    """What a call that met a document's 404 adds to its error about the part kept on this computer."""
    from openswx.collab import store
    if got.outcome == store.UNKEPT and got.copy:
        return (f"; your edits that were never sent were kept: {got.copy}; the part could not be removed from this "
                "computer and still opens from there")
    if got.outcome == store.UNKEPT:
        return ("; it is gone from the server, and its changes that were never sent could not be copied yet: they "
                "stay on this computer, and the part still opens from there")
    if got.outcome == store.OPEN:
        return "; it is open here, and its changes that were never sent stay with it"
    return f"; your edits that were never sent were kept: {got.copy}" if got.copy else ""


_MAX_USERS = 20  # (assemblies named in a "used in" message)
_MAX_USER_NAME = 200
_MAX_USED_MESSAGE = 300


def _used_in(r) -> str | None:
    """The readable message for a 409 that says assemblies use what was to be deleted (`{message, assemblies:
    [{id, name}], in_projects_you_cannot_open}`, bare or inside `detail`): "{message}. Used in: a, b" (at most
    _MAX_USERS names of _MAX_USER_NAME characters, then "and N more"), " and others in projects you cannot open"
    when the server says there are some, or "{message}. Used in assemblies in projects you cannot open" with no
    names. None when the body is not that (the caller says the server's own words). The body is hostile input."""
    try:
        body = r.json()
    except (ValueError, RecursionError):
        return None
    if isinstance(body, dict) and isinstance(body.get("detail"), dict):
        body = body["detail"]
    if not isinstance(body, dict) or not isinstance(body.get("message"), str) or not body["message"].strip():
        return None
    users = body.get("assemblies")
    if not isinstance(users, list):
        return None
    names = [x["name"][:_MAX_USER_NAME] for x in users
             if isinstance(x, dict) and isinstance(x.get("name"), str) and x["name"].strip()]
    hidden = body.get("in_projects_you_cannot_open") is True
    message = body["message"].strip()[:_MAX_USED_MESSAGE]
    if not names:
        return f"{message}. Used in assemblies in projects you cannot open" if hidden else None
    more = len(names) - _MAX_USERS
    text = f"{message}. Used in: {', '.join(names[:_MAX_USERS])}" + (f" and {more} more" if more > 0 else "")
    return text + (" and others in projects you cannot open" if hidden else "")


def key_of(kind: str, ident: str) -> str:
    return f"{kind}:{ident}"


def _parse(key: str | None) -> tuple[str | None, str | None]:
    if key is None or key == "":
        return None, None
    m = _KEY.fullmatch(key) if isinstance(key, str) else None
    if m is None:
        raise ValueError(f"not a Cloud key: {key!r}"[:200])
    return m.group(1), m.group(2)


def _name(name: str) -> str:
    name = (name or "").strip() if isinstance(name, str) else ""
    if not name or len(name) > _MAX_NAME or "\0" in name:
        raise ValueError(f"not a usable name (1 to {_MAX_NAME} characters): {name!r}"[:250])
    return name


def _time(v) -> float | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        try:
            return datetime.datetime.fromisoformat(v.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    return None


def _can_project(role) -> frozenset:
    return frozenset({"open"} | ({"mkdir", "create"} if role in _EDIT else set()))


def _can_folder(role) -> frozenset:
    can = {"open"}
    if role in _EDIT:
        can |= {"mkdir", "create", "rename", "move"}
    if role == "owner":
        can.add("delete")
    return frozenset(can)


def _can_doc(role) -> frozenset:
    can = {"open"}
    if role in _EDIT:
        can |= {"rename", "move"}
    if role == "owner":
        can.add("delete")
    return frozenset(can)


def _cc():
    from openswx.collab import commands_collab
    return commands_collab


def _clients() -> dict:
    """The open cloud parts by id (none when no cloud part was ever opened: doc.py is not even loaded)."""
    mod = sys.modules.get("openswx.collab.doc")
    return getattr(mod, "CLIENTS", {}) if mod is not None else {}


def root() -> Cloud:
    """The Cloud root for whoever is signed in now; a sign-in prompt when no one is."""
    from openswx.collab import auth
    url, user, tok = auth.signed_in()
    if url and tok:
        return Cloud(url, user or {})
    return Cloud(None, None)


def folder_path(fid: str | None, folders: dict[str, dict]) -> tuple[str, ...]:
    """The names from the top of the project down to folder fid (itself included)."""
    out: list[str] = []
    seen: set[str] = set()
    while fid is not None and fid in folders and fid not in seen and len(out) < 40:
        seen.add(fid)
        out.append(str(folders[fid].get("name") or ""))
        fid = folders[fid].get("parent_id")
    return tuple(reversed(out))


def _inside(fid: str, folders: dict[str, dict]) -> set[str]:
    """fid and every folder inside it."""
    out = {fid}
    grew = True
    while grew:
        grew = False
        for f in folders.values():
            if f.get("parent_id") in out and f.get("id") not in out:
                out.add(f["id"])
                grew = True
    return out


def org_projects(orgs, project_id: str | None) -> list[dict]:
    """The projects of the organisation that holds `project_id`, from an organisations listing ([{..., projects}]
    as `collab_projects` and the Cloud root list them); [] when none holds it."""
    for o in orgs if isinstance(orgs, list) else ():
        ps = [p for p in o.get("projects") or [] if isinstance(p, dict)] if isinstance(o, dict) else []
        if any(p.get("id") == project_id for p in ps):
            return ps
    return []


def place(project: dict, folder_id: str | None, folders: dict[str, dict]) -> str:
    """Where a document of `project` is: "Project › Folder › Sub" (folder_id: its folder; folders: the project's
    folders by id)."""
    return SEP.join((str(project.get("name") or project.get("id")), *folder_path(folder_id, folders)))


def cached_place(server: str | None, project_id: str | None, folder_id: str | None = None) -> str:
    """Where a cloud document is, from what this computer saved ("Organisation › Project › Folder"), for Recent;
    "" when nothing is known. Never asks the server."""
    return SEP.join(n for n in _cached_names(server, project_id, folder_id) if n)


def cached_orgs(server: str | None) -> list[dict]:
    """The organisations with their projects, as this computer saved them for the signed-in account; [] when it did not."""
    from openswx.collab import auth, ids, store
    try:
        kept = (store.cached_listing(ids.host_of(server or "")).get("orgs") or {}).get("")
    except ValueError:
        return []
    mine = isinstance(kept, dict) and kept.get("user") == str((auth.user() or {}).get("id") or "")
    return [o for o in kept.get("data") or [] if isinstance(o, dict)] if mine else []


def _cached_names(server: str | None, project_id: str | None, folder_id: str | None = None) -> tuple[str, ...]:
    from openswx.collab import auth, ids, store
    try:
        saved = store.cached_listing(ids.host_of(server or ""))
    except ValueError:
        return ()
    me = str((auth.user() or {}).get("id") or "")
    names: tuple[str, ...] = ()
    for o in cached_orgs(server):
        for p in o.get("projects") or []:
            if isinstance(p, dict) and p.get("id") == project_id:
                names = (str(o.get("name") or ""), *(("Libraries",) if p.get("kind") == "library" else ()),
                         str(p.get("name") or ""))
    if folder_id:
        for kept in (saved.get("contents") or {}).values():
            data = kept.get("data") if isinstance(kept, dict) and kept.get("user") == me else None
            if isinstance(data, dict) and data.get("project_id") == project_id:
                folders = {f["id"]: f for f in data.get("folders") or [] if isinstance(f, dict) and "id" in f}
                if folder_id in folders:
                    names += folder_path(folder_id, folders)
                    break
    return names


class Cloud:
    """The Cloud root. host: the server's address (None: signed out); account: the signed-in user ({id, name})."""

    id = ROOT

    def __init__(self, host: str | None, account: dict | None):
        self.host = host.rstrip("/") if host else None
        self.account = dict(account) if host and isinstance(account, dict) else None
        self._tree: list | None = None  # (organisations with their projects, as last fetched or saved)
        self._tree_extra: dict = {}
        self._no_libs: set[str] = set()  # (organisations the tree, read fresh, shows without a library)
        self._folder_project: dict[str, str] = {}

    # --------------------------------------------------------------------------------- sign-in and server
    def _signed_in(self) -> bool:
        from openswx.collab import auth
        if not self.host or not auth.token() or (auth.server() or "").rstrip("/") != self.host:
            return False
        mine = (self.account or {}).get("id")
        return not mine or (auth.user() or {}).get("id") == mine

    def _need(self) -> None:
        if not self._signed_in():
            insertask.elsewhere(self.host)  # (a request for another server says so itself)
            from openswx.collab import auth
            raise SignedOut(auth.unusable() or "not signed in to a collaboration server: sign in to use the Cloud")

    def _host_dir(self) -> str:
        from openswx.collab import ids
        return ids.host_of(self.host or "")

    def _request(self, method: str, path: str, what: str, **kw):
        """One request to the server (without the command lock); OfflineError when it cannot be reached."""
        cc = _cc()
        self._need()
        try:
            with cc._server(self.host) as s:
                return s.request(method, path, **kw)
        except DocumentError as exc:
            if cc._unreachable(exc):
                raise OfflineError(f"{what}: cannot reach {self._where(exc.__cause__)}; this needs a connection to "
                                   f"the collaboration server") from exc
            raise

    def _where(self, cause: BaseException | None) -> str:
        """The server's address, or the region's that did not answer."""
        where = _cc()._where(self.host or "", cause)
        return where if where.startswith("the region ") else str(self.host)

    def _answer(self, r, what: str, doc_id: str | None = None):
        """The server's answer, or the error it means: 404 is FileNotFoundError (a document's 404 also forgets
        it here), 400/422 ValueError, 403 a DocumentError naming the role."""
        from openswx.collab import auth
        if r.status_code == 404:
            raise FileNotFoundError(f"{what}: not found on the server (deleted, or not yours to see)"
                                    + (_gone_words(self._gone(doc_id)) if doc_id is not None else ""))
        if r.status_code in (400, 422):
            raise ValueError(f"{what}: {auth.error_text(r)}")
        if r.status_code == 403:
            raise DocumentError(f"{what}: your role in this project does not allow it")
        if r.status_code == 409 and (used := _used_in(r)) is not None:
            raise DocumentError(f"{what}: {used}")
        return _cc()._ok(r, what)

    def _saved(self, kind: str, key: str, fetch):
        """`fetch()` online, saved as it loads; the saved one when the server cannot be reached ((data, extra))."""
        cc = _cc()
        self._need()
        try:
            return cc._listing(kind, key, fetch)
        except DocumentError as exc:
            if cc._unreachable(exc):
                raise OfflineError(f"cannot reach {self._where(exc.__cause__)}, and this was never listed on this "
                                   f"computer") from exc
            raise

    def _saved_only(self, kind: str, key: str, saved: dict | None = None):
        """What this account saved for (kind, key), or None. saved: the listings (store.cached_listing), when they were read already."""
        from openswx.collab import store
        kept = ((store.cached_listing(self._host_dir()) if saved is None else saved).get(kind) or {}).get(key)
        if not isinstance(kept, dict) or kept.get("user") != _cc()._me() or "data" not in kept:
            return None
        return kept

    # ------------------------------------------------------------------------- organisations and projects
    def _orgs(self, fresh: bool) -> tuple[list, dict]:
        if not fresh and self._tree is not None:
            return self._tree, self._tree_extra
        if not fresh:
            kept = self._saved_only("orgs", "")
            if kept is not None and isinstance(kept["data"], list):
                self._tree, self._tree_extra = kept["data"], {}
                return self._tree, {}

        def fetch():
            with _cc()._server(self.host) as s:
                return _cc()._fetch_orgs(s)
        data, extra = self._saved("orgs", "", fetch)
        self._tree = [o for o in data if isinstance(o, dict)] if isinstance(data, list) else []
        self._no_libs = set()
        self._tree_extra = extra
        return self._tree, extra

    def orgs_around(self, pid: str, fresh: bool = True) -> tuple[list, bool]:
        """The organisations with their projects, to look for the project pid or ask about it, and whether they are what the server says
        now (fresh: they are to be). Unlike the Cloud's own list, only the organisation of that project may fail it: another that does is unavailable."""
        orgs = first = None
        try:
            orgs, extra = self._orgs(fresh)
            if not extra.get("offline"):
                return orgs, fresh
        except DocumentError as exc:
            first = exc
        self._need()
        try:
            with _cc()._server(self.host) as s:
                self._tree, self._tree_extra = _cc()._orgs_around(s, pid), {}
            return self._tree, True
        except DocumentError as exc:
            if not _cc()._unreachable(exc):
                raise
            if first is not None:
                raise first from first.__cause__
            return orgs, False

    def _project(self, pid: str) -> tuple[dict, dict]:
        """(organisation, project) of a project id: from what is known, asked again when it is not there."""
        for fresh in (False, True):
            for o in self.orgs_around(pid, fresh)[0]:
                for p in o.get("projects") or []:
                    if isinstance(p, dict) and p.get("id") == pid:
                        return o, p
        if any(o.get("unavailable") for o in self._orgs(False)[0]):
            raise OfflineError(f"project {pid}: an organisation's region cannot be reached, so it cannot be looked up")
        raise FileNotFoundError(f"no project {pid} that you can use")

    @staticmethod
    def _is_library(p) -> bool:
        return isinstance(p, dict) and p.get("kind") == "library"

    def _libraries(self, o: dict) -> list[dict]:
        return [p for p in o.get("projects") or [] if self._is_library(p) and isinstance(p.get("id"), str)]

    def _libs_entry(self, o: dict, extra: dict) -> Entry:
        return Entry(ROOT, key_of("libs", o["id"]), "Libraries", "folder",
                     (str(o.get("name") or o.get("id")), "Libraries"), None, None, role=o.get("role"),
                     sync=self._offline(self._org_extra(o, extra)), can=frozenset({"open"}), library=True)

    def _org_entry(self, o: dict, extra: dict) -> Entry:
        name = str(o.get("name") or o.get("id"))
        return Entry(ROOT, key_of("org", o["id"]), name, "folder", (name,), None, None, role=o.get("role"),
                     sync=self._offline(self._org_extra(o, extra)), can=frozenset({"open"}))

    def _project_entry(self, o: dict, p: dict, extra: dict) -> Entry:
        name = str(p.get("name") or p.get("id"))
        extra = self._org_extra(o, extra)
        can = frozenset({"open"}) if extra else _can_project(p.get("role"))
        return Entry(ROOT, key_of("project", p["id"]), name, "folder", self._base(o, p), None, None,
                     role=p.get("role"), sync=self._offline(extra), can=can, library=self._is_library(p))

    @classmethod
    def _base(cls, o: dict, p: dict) -> tuple[str, ...]:
        """The names down to a project: organisation, (Libraries,) project."""
        return (str(o.get("name") or o.get("id")), *(("Libraries",) if cls._is_library(p) else ()),
                str(p.get("name") or p.get("id")))

    @staticmethod
    def _org_extra(o: dict, extra: dict) -> dict:
        """An organisation whose region did not answer is offline by itself."""
        if not o.get("unavailable"):
            return extra
        return {"offline": True, "saved_at": extra.get("saved_at"), "unavailable": True}

    @staticmethod
    def _offline(extra: dict) -> dict | None:
        if not extra.get("offline"):
            return None
        return {"offline": True, "saved_at": extra.get("saved_at"),
                **({"unavailable": True} if extra.get("unavailable") else {})}

    # ------------------------------------------------------------------------------- folders and documents
    def _fetch_folders(self, s, pid: str) -> list:
        r = s.get(f"/api/projects/{pid}/folders")
        got = self._answer(r, "listing folders")
        return [f for f in got or [] if isinstance(f, dict) and isinstance(f.get("id"), str)]

    def _folders(self, pid: str) -> tuple[dict[str, dict], dict]:
        """Every folder of a project by id: from the server, or as saved (offline)."""
        def fetch():
            with _cc()._server(self.host) as s:
                return self._fetch_folders(s, pid)
        try:
            data, extra = self._saved("folders", pid, fetch)
        except OfflineError:
            for kept in self._all_contents():
                if kept.get("project_id") == pid:
                    data, extra = kept.get("folders") or [], {"offline": True, "saved_at": None}
                    break
            else:
                raise
        folders = {f["id"]: f for f in data if isinstance(f, dict) and isinstance(f.get("id"), str)}
        self._folder_project.update({fid: pid for fid in folders})
        return folders, extra

    # ------------------------------------------------------- whole-organisation listings (collab_insertable)
    def projects_of_org(self, pid: str) -> tuple[list[dict], dict]:
        """The projects of the organisation that holds project pid, fresh from the server (as saved when it cannot
        be reached: the extra then has offline), and the listing's extra. OfflineError when never listed here."""
        orgs, extra = self._orgs(True)
        mine = next((o for o in orgs if any(isinstance(p, dict) and p.get("id") == pid
                                            for p in o.get("projects") or [])), None)
        # (not found while an organisation could not be asked: it may be that one's)
        of = mine if mine is not None else next((o for o in orgs if o.get("unavailable")), {})
        return org_projects(orgs, pid), self._org_extra(of, extra)

    def project_folders(self, pid: str) -> tuple[dict[str, dict], dict]:
        """Every folder of a project by id, and the listing's extra (offline: as saved)."""
        return self._folders(pid)

    def project_documents(self, pid: str) -> tuple[list[dict], dict]:
        """Every document of a project, in any folder (saved as it loads, as collab_documents saves it), and the
        listing's extra (offline: as saved). A refusal: FileNotFoundError (404), ValueError or DocumentError."""
        def fetch():
            with _cc()._server(self.host) as s:
                return self._answer(s.get(f"/api/projects/{pid}/documents"), "listing documents")
        data, extra = self._saved("documents", pid, fetch)
        docs = [d for d in data if isinstance(d, dict) and isinstance(d.get("id"), str)] if isinstance(data, list) else []
        return docs, extra

    def _all_contents(self) -> list[dict]:
        from openswx.collab import store
        me = _cc()._me()
        out = []
        for kept in (store.cached_listing(self._host_dir()).get("contents") or {}).values():
            if isinstance(kept, dict) and kept.get("user") == me and isinstance(kept.get("data"), dict):
                out.append(kept["data"])
        return out

    def _project_of_folder(self, fid: str) -> str:
        if fid in self._folder_project:
            return self._folder_project[fid]
        for data in self._all_contents():
            for f in data.get("folders") or []:
                if isinstance(f, dict) and f.get("id") == fid and isinstance(data.get("project_id"), str):
                    self._folder_project[fid] = data["project_id"]
                    return data["project_id"]
        from openswx.collab import store
        me = _cc()._me()
        for pid, kept in (store.cached_listing(self._host_dir()).get("folders") or {}).items():
            data = kept.get("data") if isinstance(kept, dict) and kept.get("user") == me else None
            if isinstance(data, list) and any(isinstance(f, dict) and f.get("id") == fid for f in data):
                self._folder_project[fid] = pid
                return pid
        for o in self._orgs(False)[0]:  # (never seen here: look through the projects)
            for p in o.get("projects") or []:
                if isinstance(p, dict) and fid in self._folders(p["id"])[0]:
                    return p["id"]
        raise FileNotFoundError(f"no folder {fid} that you can see")

    def _folder_entry(self, f: dict, pid: str, folders: dict, extra: dict) -> Entry:
        o, p = self._project(pid)
        base = self._base(o, p)
        can = frozenset({"open"}) if extra else _can_folder(p.get("role"))
        return Entry(ROOT, key_of("folder", f["id"]), str(f.get("name") or ""), "folder",
                     base + folder_path(f["id"], folders), None, _time(f.get("created_at")), role=p.get("role"),
                     sync=self._offline(extra), can=can)

    def _doc_entry(self, d: dict, folders: dict, extra: dict) -> Entry:
        o, p = self._project(d.get("project_id"))
        base = self._base(o, p)
        name = str(d.get("name") or "")
        online = tuple(str(x.get("name") or "") for x in d.get("online") or [] if isinstance(x, dict))
        can = frozenset({"open"}) if extra else _can_doc(p.get("role"))
        kind = "assembly" if d.get("kind") == "assembly" else "part"
        return Entry(ROOT, key_of("doc", d["id"]), name, kind,
                     base + folder_path(d.get("folder_id"), folders) + (name,), None, _time(d.get("updated_at")),
                     doc_id=d["id"], role=p.get("role"), online=online,
                     sync=self._doc_sync(d["id"], p.get("role"), extra, kind), can=can)

    def _doc_sync(self, doc_id: str, role, extra: dict, kind=None) -> dict:
        """A document's sync state (collab/syncstate.py: the open part's, else its store's, by id), with the
        offline marks when the listing is the one saved here."""
        from openswx.collab import syncstate
        return {**(self._offline(extra) or {}),
                **syncstate.file_state(self.host, doc_id, role=role, online=not extra.get("offline"),
                                       kind="assembly" if kind == "assembly" else "part")}

    def _contents(self, kind: str, ident: str) -> tuple[Listing, Entry]:
        pid = ident if kind == "project" else self._project_of_folder(ident)
        fid = None if kind == "project" else ident
        key = key_of(kind, ident)
        before = self._saved_only("contents", key)
        before_ids = {d.get("id") for d in ((before or {}).get("data") or {}).get("documents") or []
                      if isinstance(d, dict)}

        def fetch():
            with _cc()._server(self.host) as s:
                folders = self._fetch_folders(s, pid)
                if fid is not None and fid not in {f["id"] for f in folders}:
                    raise FileNotFoundError(f"no folder {fid} that you can see")
                docs = self._answer(s.get(f"/api/projects/{pid}/documents", params={"folder": fid or "root"}),
                                    "listing documents")
            return {"project_id": pid, "folders": folders,
                    "documents": [d for d in docs or [] if isinstance(d, dict) and isinstance(d.get("id"), str)]}
        try:
            data, extra = self._saved("contents", key, fetch)
        except FileNotFoundError:
            from openswx.collab import store
            store.drop_listing(self._host_dir(), "contents", key)
            raise
        folders = {f["id"]: f for f in data.get("folders") or [] if isinstance(f, dict) and "id" in f}
        self._folder_project.update({x: pid for x in folders})
        docs = [d for d in data.get("documents") or [] if isinstance(d, dict) and "id" in d]
        gone_here: set = {d["id"] for d in docs if d.get("gone") is True} if extra else set()
        if not extra:
            gone_here = self._check_dropped(before_ids - {d["id"] for d in docs})
            if gone_here:  # (still shown and saved, marked gone: its store holds what could not be kept; it opens
                # from there, offline too)
                docs += [{**d, "gone": True} for d in ((before or {}).get("data") or {}).get("documents") or []
                         if isinstance(d, dict) and d.get("id") in gone_here]
                _cc()._save_listing("contents", key, {**data, "documents": docs})
        children = sorted((f for f in folders.values() if f.get("parent_id") == fid),
                          key=lambda f: str(f.get("name") or "").lower())
        out = Listing([self._folder_entry(f, pid, folders, extra) for f in children]
                      + [self._gone_entry(self._doc_entry(d, folders, extra)) if d["id"] in gone_here
                         else self._doc_entry(d, folders, extra)
                         for d in sorted(docs, key=lambda d: str(d.get("name") or "").lower())])
        if not extra:
            self._follow_all(docs, folders)
        if not extra:
            self._reached(pid)
        if kind == "project":
            o, p = self._project(pid)
            parent = self._project_entry(o, p, extra)
        else:
            parent = self._folder_entry(folders[fid], pid, folders, extra)
        return out, parent

    def _reached(self, pid: str) -> None:
        """A project's contents were just read online: its organisation's region is back, whatever the
        organisations listing, kept here and saved, still says."""
        orgs, extra = self._orgs(False)
        for o in orgs:
            if o.get("unavailable") and any(isinstance(p, dict) and p.get("id") == pid for p in o.get("projects") or []):
                del o["unavailable"]
                if not extra:
                    _cc()._save_listing("orgs", "", orgs)

    def _check_dropped(self, ids: set) -> set:
        """Documents that left a folder's listing since it was saved and are kept on this computer: asked about
        once per listing; a 404 forgets them here (moved elsewhere, they stay). Never raises. Returns those the
        server says are gone but whose store had to stay (open here, or unsent changes not copied): the listing
        keeps showing them."""
        from openswx.collab import store
        kept = store.kept_documents(self._host_dir())
        stays: set = set()
        for doc_id in sorted(i for i in ids if isinstance(i, str) and i in kept):
            try:
                r = self._request("GET", f"/api/documents/{doc_id}", "looking up a document")
            except OfflineError:
                break  # (no server now: every one is looked at again at the next listing)
            except (DocumentError, ValueError):
                continue  # (no answer now: looked at again at the next listing)
            if r.status_code == 404:
                if self._gone(doc_id).outcome != store.REMOVED:
                    stays.add(doc_id)
            elif r.status_code >= 300:  # (a 200: moved elsewhere, it stays; anything else is asked again next time)
                log.warning("looking up cloud document %s that left a listing: the server answered %s", doc_id,
                            r.status_code)
        return stays

    # ---------------------------------------------------------------------------------- following documents
    @staticmethod
    def _gone_entry(e: Entry) -> Entry:
        """A document the server says is gone whose store stays here: shown, to be opened, and nothing else."""
        return dataclasses.replace(e, sync={"gone": True}, can=frozenset({"open"}))

    def _gone(self, doc_id: str, rows: bool = True):
        """The server says the document is gone (deleted, or no longer yours): out of the saved listings, its
        store, its Sync issues, and Recent. Changes in its store never sent are kept first as a copy in Sync copies
        (logged, and a "kept_copy" Sync issue: collab/issues.py). When the store has to stay (the part is open here, or its unsent changes
        could not be copied), its saved rows and Recent entry stay too, so it can still be opened. Returns
        store.forget_document's Forgotten. rows: False when the caller takes it out of the saved listings."""
        from openswx.collab import store
        from openswx.system import recent
        try:
            got = store.forget_document(self._host_dir(), doc_id, **({} if rows else {"rows": False}))
        except (OSError, ValueError):
            got = store.Forgotten(store.UNKEPT)  # (a store that cannot be removed now is left, and shown)
        if got.outcome == store.UNKEPT and got.copy is None:
            log.warning("cloud document %s is gone from the server; its unsent changes could not be copied yet "
                        "and stay on this computer", doc_id)
        if got.outcome == store.REMOVED:
            recent.remove(doc_id=doc_id, server=self.host)
        copy = got.copy
        if copy is not None and not got.again:  # (again: the same copy as the last try, already reported)
            from openswx.collab import issues
            log.warning("cloud document %s is gone; its unsent edits were kept as %s", doc_id, copy)
            try:
                issues.add(self._host_dir(), issues.KEPT_COPY, doc_id, copy.stem.split(" (your edits,")[0],
                           "This cloud part was deleted or you no longer have access to it; your edits that were "
                           f"never sent were kept: {copy}", copy=copy)
            except (OSError, ValueError):
                log.exception("could not record the kept copy of %s as a Sync issue", doc_id)
        return got

    @staticmethod
    def _tab_fits(doc, name: str) -> bool:
        """Is the open document's tab named for `name` (itself, or "name (n)" when another tab had it)?"""
        from openswx.session import APP
        tab = next((k for k, v in list(APP.documents.items()) if v is doc), None) if doc is not None else None
        return tab is None or tab == name or re.fullmatch(re.escape(name) + r" \(\d+\)", tab) is not None

    def _follow_all(self, docs: list[dict], folders: dict) -> None:
        from openswx.system import recent
        in_recent = {e.get("doc_id") for e in recent.entries()}
        clients = _clients()
        for d in docs:
            if d["id"] in in_recent or d["id"] in clients:
                self._follow(d, folders)

    def _follow(self, d: dict, folders: dict) -> None:
        """A document as the server has it now: its Recent entry, and (open here) its tab, status and store,
        take its name and place."""
        from openswx.system import recent
        doc_id, name = d.get("id"), d.get("name")
        if not isinstance(doc_id, str) or not isinstance(name, str) or not name:
            return
        try:
            o, p = self._project(d.get("project_id"))
            place = SEP.join([*self._base(o, p), *folder_path(d.get("folder_id"), folders)])
        except (FileNotFoundError, DocumentError):
            place = None
        recent.follow(doc_id, name=name, folder=place, server=self.host)
        c = _clients().get(doc_id)
        if c is None or c.closed or c.server.rstrip("/") != self.host:
            return
        if c.meta.get("name") == name and self._tab_fits(c.doc, name):
            return
        from openswx.session import APP
        if not APP.lock.acquire(timeout=LOCK_WAIT):  # (renames the open document's tab: between commands)
            log.info("cloud document %s was renamed: its tab follows at the next listing", doc_id)
            return
        try:
            with c.mu:
                if c.meta.get("name") != name:
                    c.meta["name"] = name
                    c._write_meta()
            doc = c.doc
            old = next((k for k, v in APP.documents.items() if v is doc), None) if doc is not None else None
            if old is None or self._tab_fits(doc, name):
                return
            new, n = name, 2
            while new in APP.documents and new != old:
                new, n = f"{name} ({n})", n + 1
            items = [(new if k == old else k, v) for k, v in APP.documents.items()]
            APP.documents.clear()
            APP.documents.update(items)  # (in place, in the same order: others hold this dict)
            doc.name = new
            if APP.active == old:
                APP.active = new
            if isinstance(APP.context, dict) and APP.context.get("part") == old:
                APP.context["part"] = new
            APP.version += 1
        finally:
            APP.lock.release()

    def _doc(self, doc_id: str, what: str) -> dict:
        d = self._answer(self._request("GET", f"/api/documents/{doc_id}", what), what, doc_id)
        if not isinstance(d, dict) or d.get("id") != doc_id:
            raise DocumentError(f"{what}: the server's answer is not a document")
        return d

    # ------------------------------------------------------------------------------------------- provider
    def _root_entry(self) -> Entry:
        if not self._signed_in():
            return Entry(ROOT, "", "Cloud", "folder", (), None, None, sync={"signed_in": False})
        who = (self.account or {}).get("name") or (self.account or {}).get("email")
        return Entry(ROOT, "", "Cloud", "folder", (), None, None,
                     sync={"signed_in": True, "server": self.host, "user": who}, can=frozenset({"open"}))

    def list(self, key: str | None) -> Listing:
        kind, ident = _parse(key)
        if kind is None and not self._signed_in():
            out = Listing()
            out.parent = self._root_entry()
            return out
        self._need()
        if kind is None:
            tree, extra = self._orgs(True)
            out = Listing(sorted((self._org_entry(o, extra) for o in tree if "id" in o), key=lambda e: e.name.lower()))
            root = self._root_entry()
            parent = dataclasses.replace(root, sync={**root.sync, **self._offline(extra)}) if extra else root
        elif kind == "org":
            tree, extra = self._orgs(True)
            o = next((o for o in tree if o.get("id") == ident), None)
            if o is None:
                raise FileNotFoundError(f"no organisation {ident} that you are in")
            out = Listing(sorted((self._project_entry(o, p, extra) for p in o.get("projects") or []
                                  if isinstance(p, dict) and "id" in p and not self._is_library(p)),
                                 key=lambda e: e.name.lower()))
            if self._libraries(o):
                out.insert(0, self._libs_entry(o, extra))
            parent = self._org_entry(o, extra)
        elif kind == "libs":
            tree, extra = self._orgs(True)
            o = next((o for o in tree if o.get("id") == ident), None)
            if o is None:  # (an organisation without libraries lists none: the last one may just have become a project)
                raise FileNotFoundError(f"no organisation {ident} that you are in")
            out = Listing(sorted((self._project_entry(o, p, extra) for p in self._libraries(o)),
                                 key=lambda e: e.name.lower()))
            parent = self._libs_entry(o, extra)
        elif kind in ("project", "folder"):
            out, parent = self._contents(kind, ident)
        else:
            raise ValueError("a document is not a folder: open it instead")
        out.parent = parent
        return out

    def stat(self, key: str | None) -> Entry:
        kind, ident = _parse(key)
        if kind is None:
            return self._root_entry()
        self._need()
        if kind == "org":
            for fresh in (False, True):
                o = next((o for o in self._orgs(fresh)[0] if o.get("id") == ident), None)
                if o is not None:
                    return self._org_entry(o, self._tree_extra)
            raise FileNotFoundError(f"no organisation {ident} that you are in")
        if kind == "libs":  # (the cached tree can be stale: one without a library is looked up again, once)
            for fresh in (False, True):
                o = next((o for o in self._orgs(fresh)[0] if o.get("id") == ident), None)
                if o is not None and (fresh or self._libraries(o) or ident in self._no_libs):
                    if not self._libraries(o):
                        self._no_libs.add(ident)  # (known to have none: not asked again for this tree)
                    return self._libs_entry(o, self._tree_extra)
            raise FileNotFoundError(f"no organisation {ident} that you are in")
        if kind == "project":
            o, p = self._project(ident)
            return self._project_entry(o, p, self._tree_extra)
        if kind == "folder":
            pid = self._project_of_folder(ident)
            folders, extra = self._folders(pid)
            if ident not in folders:
                raise FileNotFoundError(f"no folder {ident} that you can see")
            return self._folder_entry(folders[ident], pid, folders, extra)
        try:
            d = self._doc(ident, "looking up the document")
        except DocumentError as exc:
            if not (isinstance(exc, OfflineError) or _cc()._unreachable(exc)):
                raise
            for data in self._all_contents():
                for d in data.get("documents") or []:
                    if isinstance(d, dict) and d.get("id") == ident:
                        folders = {f["id"]: f for f in data.get("folders") or [] if isinstance(f, dict) and "id" in f}
                        return self._doc_entry(d, folders, {"offline": True, "saved_at": None})
            raise
        folders = self._folders(d.get("project_id"))[0]
        self._follow(d, folders)
        return self._doc_entry(d, folders, {})

    def mkdir(self, parent_key: str | None, name: str) -> Entry:
        kind, ident = _parse(parent_key)
        if kind not in ("project", "folder"):
            raise ValueError("folders are made inside a project or a folder")
        name = _name(name)
        self._need()
        pid = ident if kind == "project" else self._project_of_folder(ident)
        body = {"name": name, **({"parent_id": ident} if kind == "folder" else {})}
        f = self._answer(self._request("POST", f"/api/projects/{pid}/folders", "making the folder", json=body),
                         "making the folder")
        folders = self._folders(pid)[0]
        folders.setdefault(f["id"], f)
        return self._folder_entry(folders[f["id"]], pid, folders, {})

    may_have_changed = False  # whether a rename or move went out and the server did not refuse it (its answer can be missing)

    def _change(self, path: str, what: str, body: dict, doc_id: str | None = None):
        """The answer to a request that renames or moves something."""
        self.may_have_changed = True
        try:
            r = self._request("PATCH", path, what, json=body)
        except DocumentError as exc:
            # (an error with an address is of that connection; one without sums up what several regions answered)
            self.may_have_changed = getattr(insertask.unsent(exc), "address", None) is None
            raise
        self.may_have_changed = not 400 <= r.status_code < 500 or r.status_code == 408  # (408: it took too long)
        return self._answer(r, what, doc_id)

    def rename(self, key: str, name: str) -> Entry:
        kind, ident = _parse(key)
        if kind not in ("folder", "doc"):
            raise ValueError("organisations, libraries and projects are not renamed from here; folders and documents are")
        name = _name(name)
        self._need()
        if kind == "folder":
            f = self._change(f"/api/folders/{ident}", "renaming the folder", {"name": name})
            pid = f.get("project_id") or self._project_of_folder(ident)
            folders = self._folders(pid)[0]
            return self._folder_entry(folders.get(ident, f), pid, folders, {})
        d = self._change(f"/api/documents/{ident}", "renaming the document", {"name": name}, ident)
        folders = self._folders(d.get("project_id"))[0]
        self._follow(d, folders)
        return self._doc_entry(d, folders, {})

    def move(self, key: str, new_parent_key: str | None) -> Entry:
        kind, ident = _parse(key)
        to_kind, to_id = _parse(new_parent_key)
        if kind not in ("folder", "doc"):
            raise ValueError("only folders and documents move")
        if to_kind not in ("project", "folder"):
            raise ValueError("folders and documents move into a project or a folder")
        self._need()
        to_pid = to_id if to_kind == "project" else self._project_of_folder(to_id)
        to_folder = to_id if to_kind == "folder" else None
        if kind == "doc":
            d = self._doc(ident, "moving the document")
            if d.get("project_id") != to_pid:
                raise ValueError("documents move only inside their project")
            d = self._change(f"/api/documents/{ident}", "moving the document", {"folder_id": to_folder}, ident)
            folders = self._folders(to_pid)[0]
            self._follow(d, folders)
            return self._doc_entry(d, folders, {})
        pid = self._project_of_folder(ident)
        if pid != to_pid:
            raise ValueError("folders move only inside their project")
        folders = self._folders(pid)[0]
        if to_folder is not None and to_folder in _inside(ident, folders):
            raise ValueError("a folder cannot be moved into itself or a folder inside it")
        f = self._change(f"/api/folders/{ident}", "moving the folder", {"parent_id": to_folder})
        folders = self._folders(pid)[0]
        return self._folder_entry(folders.get(ident, f), pid, folders, {})

    def placed(self, key: str) -> tuple[str, str | None, str | None] | None:
        """What a folder or document is called now, and the id and name of the folder it is in (None: it is at the top of its project)."""
        kind, ident = _parse(key)
        if kind not in ("folder", "doc"):
            return None
        self._need()
        if kind == "doc":
            item = self._doc(ident, "looking up the document")
            folders = self._folders(item.get("project_id"))[0]
        else:
            folders = self._folders(self._project_of_folder(ident))[0]
            item = folders.get(ident) or {}
        up = item.get("parent_id" if kind == "folder" else "folder_id")
        return str(item.get("name") or ""), up, str(folders[up].get("name") or "") if up in folders else None

    def goes_with(self, key: str) -> dict | None:
        """What `delete` of a folder or document takes with it, from the server now: {name, kind, up (the id of the folder it is in), inside (the names of the folders it is in),
        documents, folders (those in the folder), project, place (insertask.place_in)}; None for what is not deleted from here. An error when
        the server does not say all of it."""
        kind, ident = _parse(key)
        if kind not in ("folder", "doc"):
            return None
        self._need()
        if kind == "doc":
            item = self._doc(ident, "looking up the document")
            pid, docs, saved = str(item.get("project_id")), [item], {}
        else:
            pid = self._project_of_folder(ident)
            docs, saved = self.project_documents(pid)
        folders, kept = self._folders(pid)  # (after the documents: the folder of each is there)
        orgs, fresh = self.orgs_around(pid)
        o, p = self._project(pid)
        if saved.get("offline") or kept.get("offline") or not fresh or o.get("unavailable"):
            raise OfflineError("the server does not say now what is in the project, so nothing was deleted: try again when it answers")
        if kind == "folder" and ident not in folders:
            raise FileNotFoundError(f"no folder {ident} that you can see")
        if any(d.get("folder_id") is not None and d["folder_id"] not in folders for d in docs):
            raise DocumentError("the project changed while it was listed, so nothing was deleted: try again")
        inner: set[str] = set()
        if kind == "folder":
            item, inner = folders[ident], _inside(ident, folders)
            docs = [d for d in docs if d.get("folder_id") in inner]
        return {"name": str(item.get("name") or ""), "kind": "folder" if kind == "folder" else str(item.get("kind") or "part"),
                "up": item.get("parent_id" if kind == "folder" else "folder_id"),
                "inside": folder_path(item.get("parent_id" if kind == "folder" else "folder_id"), folders), "documents": docs,
                "folders": [folders[f] for f in inner if f != ident], "project": str(p.get("name") or pid), "place": insertask.place_in(orgs, pid)}

    def delete(self, key: str) -> None:
        kind, ident = _parse(key)
        if kind not in ("folder", "doc"):
            raise ValueError("organisations, libraries and projects are not deleted from here; folders and documents are")
        self._need()
        if kind == "doc":
            self._answer(self._request("DELETE", f"/api/documents/{ident}", "deleting the document"),
                         "deleting the document", ident)
            self._gone(ident)
            return
        pid = self._project_of_folder(ident)
        folders = self._folders(pid)[0]
        self._answer(self._request("DELETE", f"/api/folders/{ident}", "deleting the folder",
                                   params={"contents": "delete"}), "deleting the folder")
        from openswx.collab import store
        gone = _inside(ident, folders)
        stays: list[dict] = []
        removed: set[str] = set()
        saved = store.cached_listing(self._host_dir())
        for fid in gone:  # (what was saved of the folders deleted: their documents are gone too)
            kept = self._saved_only("contents", key_of("folder", fid), saved)
            for d in ((kept or {}).get("data") or {}).get("documents") or []:
                if isinstance(d, dict) and isinstance(d.get("id"), str):
                    if self._gone(d["id"], rows=False).outcome == store.REMOVED:
                        removed.add(d["id"])
                    else:
                        stays.append({**d, "gone": True})
        rows = (self._saved_only("documents", pid, saved) or {}).get("data")
        listed = {d["id"] for d in rows if isinstance(d, dict) and isinstance(d.get("id"), str) and d.get("folder_id") in gone} if isinstance(rows, list) else set()
        if listed := listed - {d["id"] for d in stays}:  # (in folders that were not listed here; one with a store here keeps its row)
            removed |= listed - store.kept_documents(self._host_dir())
        store.forget_rows(self._host_dir(), removed, [key_of("folder", fid) for fid in gone])
        if stays:  # (a store that had to stay keeps a saved row, and Recent, to be opened from: in the place above)
            up = folders[ident].get("parent_id") if ident in folders else None
            up_key = key_of("folder", up) if up in folders and up not in gone else key_of("project", pid)
            kept = self._saved_only("contents", up_key)
            if kept is None or not isinstance(kept["data"], dict):  # (never listed here: listed now, to hold them)
                try:
                    self._contents(*_parse(up_key))
                except (DocumentError, OSError, ValueError):
                    pass
                kept = self._saved_only("contents", up_key)
            if kept is not None and isinstance(kept["data"], dict):
                data = kept["data"]
            else:  # (that failed too: a listing of the place above that holds only them, and its folders)
                data = {"project_id": pid, "folders": [f for x, f in folders.items() if x not in gone],
                        "documents": []}
            moved = {d["id"] for d in stays}
            docs = [d for d in data.get("documents") or [] if isinstance(d, dict) and d.get("id") not in moved]
            _cc()._save_listing("contents", up_key, {**data, "documents": docs + stays})
