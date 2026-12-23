"""Each organisation's requests go to its region.

A collaboration server may keep organisations in several regions, each at an address of its own (`GET /api/server`:
`regions: [{id, name, api_base}]`; `GET /api/orgs`: each organisation's `api_base`). The signed-in server stays who
everything saved belongs to: only the address a request is sent to changes. `Regions` knows which address holds
which organisation, project, document and folder; `RegionTransport`, under every HTTP client of `auth`, asks it for
each request, learns from the answers, and repeats a request once when a 421 names another address.

What was learned is kept in `<home>/collab/regions.json`, per server, until signing out.

The session token goes to the signed-in server, and to an address that server itself lists, over https (or http on
a loopback host): scheme, host, port and path compared as a whole. A request to any other host loses its
Authorization header here, and no redirect is followed (httpx's default; net.py for the WebSocket).

A project, document or folder of another region answers 404 ("does not exist for you"). So while the server has
regions, a 404 for one that was never learned is asked at the other regions before it is believed: a part opened
here is not taken for deleted because its region was not known.
"""

from __future__ import annotations

import contextlib
import ipaddress
import json
import logging
import os
import threading
import time
import uuid
from urllib.parse import quote, unquote

import httpx

log = logging.getLogger("openswx.collab")

_OWNED = ("orgs", "projects", "documents", "folders")  # (/api/<kind>/<id>...: the paths that may be elsewhere)
_FIXED = ("me", "auth", "server")  # (/api/<these>...: always the signed-in server's)
_TIMEOUT = 30.0
_AGE = 900.0  # (seconds after which the server's list is asked for again)
_PROBE = {"orgs": "/members", "projects": "/members", "documents": ""}  # (a GET that says who has it)


def _unasked(status: int) -> bool:
    """Does this status leave open whether the region has what was asked for?"""
    return status in (401, 408, 425, 429) or 300 <= status < 400 or status >= 500


def _parse(url) -> httpx.URL | None:
    if not isinstance(url, str) or not url:
        return None
    try:
        u = httpx.URL(url.strip())
    except (httpx.InvalidURL, ValueError, TypeError):
        return None
    return u if u.scheme in ("http", "https") and u.host else None


def _origin(u: httpx.URL) -> tuple:
    return u.scheme, u.raw_host.lower(), u.port or (443 if u.scheme == "https" else 80)


def _address(url) -> tuple | None:
    """What two addresses are compared by: (scheme, host, port, path)."""
    u = _parse(url)
    return None if u is None else (*_origin(u), u.path.rstrip("/"))


def _loopback(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _safe(url) -> str | None:
    """A listed api_base as it is used, or None when the token must not go there."""
    u = _parse(url)
    if u is None or u.userinfo or u.query or u.fragment:
        return None
    if u.scheme != "https" and not _loopback(u.host):
        return None
    return str(u).rstrip("/")


def _owner(path: str) -> tuple[str, str] | None:
    """("orgs" | "projects" | "documents" | "folders", id) of a request path, or None."""
    seg = path.split("?", 1)[0].split("/")
    if len(seg) > 3 and seg[1] == "api" and seg[2] in _OWNED and seg[3]:
        return seg[2], unquote(seg[3])
    return None


_SAVE_MU = threading.Lock()
_KINDS = ("orgs", "projects", "documents", "folders", "direct")


class Regions:
    """Which address holds what, for one signed-in server and account. Safe to use from any thread.

    orgs: id -> api_base (as the server said it; allowed or not is decided when it is used); projects: id -> org id;
    documents and folders: id -> project id; direct: "<kind>/<id>" -> the address it was found at, used when the
    chain up to an organisation is not known."""

    def __init__(self, server: str):
        from openswx.collab import auth
        self.server = server.rstrip("/")
        self.file = auth.folder() / "regions.json"
        self.fresh = False  # (the server's list was read in this run)
        self.stale = False  # (a region could not be reached: ask for the list again)
        self._asked = 0.0
        self._held, self._dirty = 0, False
        self._mu = threading.RLock()
        self._listed: list[dict] = []
        self._maps: dict[str, dict[str, str]] = {k: {} for k in _KINDS}
        self._user = self._account()
        self._load()

    @staticmethod
    def _account() -> str:
        """Who is signed in on this computer now ("": nobody)."""
        from openswx.collab import auth
        u = auth.user()
        return "" if u is None else str(u.get("id") or u.get("email") or "?")

    def sync(self) -> bool:
        """False after another account (or none) took over, here or in another process: what was learned is not
        for it, and is dropped."""
        with self._mu:
            who = self._account()
            if who == self._user:
                return True
            self._user = who
            self._clear()
            self._load()
            return False

    def _clear(self) -> None:
        self._listed, self.fresh, self.stale = [], False, False
        for m in self._maps.values():
            m.clear()

    # ------------------------------------------------------------------------------------------------- the file

    def _key(self) -> str:
        return "|".join(map(str, _address(self.server) or (self.server,)))

    def _read(self) -> dict:
        try:
            d = json.loads(self.file.read_text(encoding="utf-8"))
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError, RecursionError):
            return {}

    def _load(self) -> None:
        d = self._read().get(self._key())
        if not isinstance(d, dict) or not self._user or d.get("user") != self._user:
            return
        self._listed = self._entries(d.get("listed"))
        for k in _KINDS:
            got = d.get(k)
            if isinstance(got, dict):
                self._maps[k] = {i: v for i, v in got.items() if isinstance(v, str)}

    def _save(self, forget: bool = False) -> None:
        with self._mu, _SAVE_MU:  # (held over the write, so an older state never lands on a newer one)
            if not forget:
                if self._held:
                    self._dirty = True
                    return
                if not self.sync() or not self._user:  # (never written back after a sign-out)
                    return
            mine = None if forget else {"user": self._user, "listed": self._listed, **self._maps}
            d = self._read()
            if mine is None:
                if d.pop(self._key(), None) is None:
                    return
            else:
                d[self._key()] = mine
            tmp = self.file.with_name(f"{self.file.name}.{uuid.uuid4().hex[:8]}.tmp")
            try:
                self.file.parent.mkdir(parents=True, exist_ok=True)
                tmp.write_text(json.dumps(d), encoding="utf-8")
                os.replace(tmp, self.file)
            except OSError:  # (kept in memory; learned again in another run)
                log.warning("could not save the regions of %s", self.server)
                tmp.unlink(missing_ok=True)

    @contextlib.contextmanager
    def batch(self):
        """One write of the file for all that is learned inside."""
        with self._mu:
            self.sync()
            self._held += 1
            try:
                yield
            finally:
                self._held -= 1
                if not self._held and self._dirty:
                    self._dirty = False
                    self._save()

    def forget(self) -> None:
        with self._mu:
            self._clear()
            self._save(forget=True)

    # ------------------------------------------------------------------------------------------------ the list

    @staticmethod
    def _entries(listed) -> list[dict]:
        out = []
        for r in listed if isinstance(listed, list) else ():
            base = _safe(r.get("api_base")) if isinstance(r, dict) else None
            if base is not None:
                rid = str(r.get("id") or "")[:64]
                out.append({"id": rid, "name": str(r.get("name") or rid)[:200], "api_base": base,
                            **({"accepting": False} if r.get("accepting") is False else {})})
        return out

    def allow(self, listed: list[dict]) -> None:
        """`regions` of the signed-in server's GET /api/server: the only other addresses the token may go to."""
        entries = self._entries(listed)
        with self._mu:
            self.sync()
            self.fresh, self.stale, self._asked = True, False, time.monotonic()
            if entries == self._listed:
                return
            self._listed = entries
            self._save()

    def due(self) -> bool:
        """Is it time to ask for the list again: a region was not reached, or it was read a while ago. Says so
        once."""
        with self._mu:
            now = time.monotonic()
            if not self._listed or not (self.stale or self.fresh and now - self._asked > _AGE):
                return False
            self.stale, self._asked = False, now
            return True

    def listed(self) -> list[dict]:
        """The allowed regions, [{id, name, api_base}]."""
        with self._mu:
            return [dict(r) for r in self._listed]

    def listed_address(self, url) -> str | None:
        """The listed region address that `url` is, or None."""
        want = _address(url)
        u = _parse(url)
        if want is None or u.userinfo or u.query or u.fragment:
            return None
        return next((r["api_base"] for r in self.listed() if _address(r["api_base"]) == want), None)

    def region_of(self, link: str) -> str | None:
        """The listed region address that a link (an invitation's) points into, or None."""
        u = _parse(link)
        if u is None or u.userinfo:
            return None
        return next((r["api_base"] for r in self.listed()
                     if _origin(_parse(r["api_base"])) == _origin(u)
                     and u.path.startswith(_parse(r["api_base"]).path.rstrip("/") + "/")), None)

    def trusted(self, url) -> bool:
        """May the token go with a request for this whole URL: is its scheme, host and port the signed-in server's
        or a listed region's?"""
        u = _parse(str(url))
        if u is None or u.userinfo:
            return False
        return any(o is not None and _origin(o) == _origin(u)
                   for o in (_parse(self.server), *(_parse(r["api_base"]) for r in self.listed())))

    # ------------------------------------------------------------------------------------------------ learning

    def _put(self, kind: str, pairs) -> None:
        """pairs: (key, value or None to forget it)."""
        with self._mu:
            if not self._held:
                self.sync()
            m, changed = self._maps[kind], False
            for key, value in pairs:
                if not isinstance(key, str) or not key or m.get(key) == value:
                    continue
                if isinstance(value, str) and value:
                    m[key] = value
                elif key in m:
                    del m[key]
                else:
                    continue
                changed = True
            if changed:
                self._save()

    def learn_orgs(self, orgs: list[dict]) -> None:
        """GET /api/orgs: each organisation's id and api_base."""
        rows = [o for o in orgs if isinstance(o, dict)] if isinstance(orgs, list) else []
        self._put("orgs", [(o.get("id"), o.get("api_base") if isinstance(o.get("api_base"), str) else None)
                           for o in rows])

    def learn_project(self, project: str, org: str) -> None:
        self._put("projects", [(project, org)])

    def learn_document(self, document: str, project: str) -> None:
        self._put("documents", [(document, project)])

    def learn_folder(self, folder: str, project: str) -> None:
        self._put("folders", [(folder, project)])

    def keep_orgs(self, ids: set) -> None:
        """A listing of all the account's organisations: what belonged to any other is forgotten."""
        with self._mu:
            maps = self._maps
            gone = {"orgs": (set(maps["orgs"]) | set(maps["projects"].values())) - ids}
            if not gone["orgs"]:
                return
            gone["projects"] = {p for p, o in maps["projects"].items() if o in gone["orgs"]}
            for kind in ("documents", "folders"):
                gone[kind] = {i for i, p in maps[kind].items() if p in gone["projects"]}
            for kind, idents in gone.items():
                for i in idents:
                    maps[kind].pop(i, None)
                    maps["direct"].pop(f"{kind}/{i}", None)
            self._save()

    def _org_of(self, kind: str, ident: str) -> str | None:
        """The organisation of what a path names, when known."""
        with self._mu:
            at = ident
            if kind in ("documents", "folders"):
                at = self._maps[kind].get(at)
            if kind != "orgs":
                at = self._maps["projects"].get(at)
            return at

    def found(self, path: str, address: str) -> None:
        """What `path` names was found at `address`: its organisation is there, when it is known."""
        k = _owner(path)
        if k is None or self.resolved(path) == address:
            return
        org = self._org_of(*k)
        if org is not None:
            self._put("orgs", [(org, address)])
        else:
            self._put("direct", [(f"{k[0]}/{k[1]}", address)])

    # ------------------------------------------------------------------------------------------------- asking

    def resolved(self, path: str) -> str | None:
        """The listed address that what `path` names was learned to be at, or None when not known."""
        k = _owner(path)
        if k is None:
            return None
        with self._mu:
            chain = self._maps["orgs"].get(self._org_of(*k))
            direct = self._maps["direct"].get(f"{k[0]}/{k[1]}")
        return self.listed_address(chain) or self.listed_address(direct)

    def base_for(self, path: str) -> str:
        """The address for a request path; the signed-in server's own if unknown."""
        self.sync()
        return self.resolved(path) or self.server

    def moved(self, path: str, api_base: str) -> bool:
        """After a 421: True if the address is allowed and different from where `path` went. Kept for next time."""
        seg = path.split("?", 1)[0].split("/")
        new = self.listed_address(api_base)
        if new is None or (len(seg) > 2 and seg[2] in _FIXED) or _address(new) == _address(self.base_for(path)):
            return False
        self.found(path, new)
        return True

    def locate(self, document: str, token: str) -> bool:
        """Before a WebSocket, which cannot be asked twice (a wrong region closes it as "gone"): find a document
        that was not learned, also before anything was listed (a part kept here from before signing out, or from
        before the server had regions). False: the server or a region could not be asked, so try again later.
        An ended session (401) is left to the WebSocket, whose answer signs out."""
        self.sync()
        if not self.listed():
            if self._no_regions():
                return True
            status = self._status("/api/server", token)
            if status is None or status != 401 and _unasked(status):
                return False
            if not self.listed():
                return True
        path = f"/api/documents/{quote(document, safe='')}"
        if self.resolved(path) is not None:
            return True
        status = self._status(path, token)
        return status is not None and (status < 300 or status in (401, 403, 404))

    def confirm_gone(self, document: str, token: str) -> bool:
        """A WebSocket closed as "gone": is it, or did it move? True only when there are no regions, or every
        one was asked (the transport's search on a 404) and none has it."""
        self.sync()
        if not self.listed() and self._no_regions():
            return True
        return self._status(f"/api/documents/{quote(document, safe='')}", token) in (403, 404)

    def _no_regions(self) -> bool:
        """With nothing listed: is there nothing to ask about (the list was read, or not the signed-in server)?"""
        from openswx.collab import auth
        return self.fresh or self.server != (auth.server() or "").rstrip("/")

    def _status(self, path: str, token: str) -> int | None:
        """The status of a GET through the transport (which learns from it), or None: not reached."""
        from openswx.collab import auth
        try:
            with auth.shared(self.server, token) as c:
                return c.get(path).status_code
        except httpx.HTTPError:
            return None


_ALL: dict[tuple[str, str], Regions] = {}
_ALL_MU = threading.Lock()


def of(server: str) -> Regions:
    """The regions of a signed-in server: one per server, thread-safe."""
    from openswx.collab import auth
    server = server.rstrip("/")
    key = (str(auth.folder()), server.lower())
    with _ALL_MU:
        r = _ALL.get(key)
        if r is None:
            r = _ALL[key] = Regions(server)
        return r


# ------------------------------------------------------------------------------------------------ the transport


class _Direct(httpx.BaseTransport):
    """What an httpx.Client without a transport of its own does (the system's and the environment's proxies
    included, which giving a client a transport would turn off)."""

    def __init__(self):
        self._client = httpx.Client()

    def handle_request(self, request):
        return self._client.send(request, stream=True, follow_redirects=False)

    def close(self):
        self._client.close()


def _direct() -> httpx.BaseTransport:
    return _Direct()


def _json(response):
    try:
        response.read()
        return response.json()
    except (ValueError, RecursionError):
        return None


class RegionTransport(httpx.BaseTransport):
    """Sends each request for the signed-in server `server` to the address that holds what it names, and repeats it
    once when a 421 gives another allowed address. `inner`: for tests."""

    def __init__(self, server: str, inner: httpx.BaseTransport | None = None):
        self.server = server.rstrip("/")
        self.inner = inner if inner is not None else _direct()

    def close(self) -> None:
        self.inner.close()

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        regions = of(self.server)
        base = httpx.URL(self.server)
        prefix = base.raw_path.rstrip(b"/")
        raw = request.url.raw_path
        if _origin(request.url) != _origin(base) or not raw.startswith(prefix + b"/"):
            if not regions.trusted(request.url):
                request.headers.pop("authorization", None)
            return self.inner.handle_request(request)
        rest = raw[len(prefix):]
        path = rest.split(b"?", 1)[0].decode("ascii")
        body = request.read()  # (whole, before anything is sent: it may have to go a second time)

        def send(address: str, probe: str | None = None) -> httpx.Response:
            """The request at `address`; with `probe`, a GET of that path there instead."""
            to = httpx.URL(address)
            target = rest if probe is None else probe.encode("ascii")
            url = to.copy_with(raw_path=to.raw_path.rstrip(b"/") + target)
            headers = request.headers.copy()
            headers["host"] = url.netloc.decode("ascii")
            if probe is not None:
                for name in ("content-length", "content-type", "transfer-encoding"):
                    headers.pop(name, None)
            try:
                return self.inner.handle_request(httpx.Request(
                    request.method if probe is None else "GET", url, headers=headers,
                    stream=httpx.ByteStream(body if probe is None else b""), extensions=request.extensions))
            except httpx.TransportError:
                if _address(address) != _address(self.server):
                    regions.stale = True
                raise

        if path != "/api/server" and regions.due():
            self._refresh(regions, request)
        address = regions.base_for(path)
        response = send(address)
        if response.status_code == 421:
            new = self._elsewhere(regions, path, address, response, request)
            if new is not None:
                response.close()
                address, response = new, send(new)
        if response.status_code == 404 and _owner(path) is not None:
            address, response = self._search(regions, path, address, response, request, send)
        if response.status_code < 300:
            try:
                self._learn(regions, request, path, address, response)
            except (OSError, ValueError, TypeError, AttributeError, KeyError):
                log.exception("could not learn the region of %s", path)
        return response

    def _refresh(self, regions: Regions, request: httpx.Request) -> bool:
        """Ask the signed-in server for its regions (without the token). False: they could not be read (what was
        saved is kept)."""
        url = self.server + "/api/server"
        timeout = request.extensions.get("timeout") or httpx.Timeout(_TIMEOUT).as_dict()
        try:
            r = self.inner.handle_request(httpx.Request("GET", url, extensions={"timeout": timeout}))
            try:
                info = _json(r) if r.status_code == 200 else None
            finally:
                r.close()
        except httpx.HTTPError:
            return False
        if not isinstance(info, dict):
            return False
        regions.allow(info.get("regions") or [])
        return True

    def _elsewhere(self, regions: Regions, path: str, asked: str, response, request) -> str | None:
        """The address a 421 names, when the request may be repeated there."""
        body = _json(response)
        if isinstance(body, dict) and isinstance(body.get("detail"), dict):
            body = body["detail"]
        api_base = body.get("api_base") if isinstance(body, dict) else None
        if not isinstance(api_base, str):
            return None
        if regions.listed_address(api_base) is None:
            self._refresh(regions, request)
        new = regions.listed_address(api_base)
        if new is None or _address(new) == _address(asked):
            return None
        return new if regions.moved(path, api_base) or new == regions.base_for(path) else None

    def _search(self, regions: Regions, path: str, asked: str, response, request, send):
        """A 404 for something of an organisation: (address, answer) of the region that has it, else the 404. The
        404 stands only when the list was read in this run and every listed region said 404; a region that could
        not be asked is an error, as then "not found" is not known."""
        if not regions.fresh and not self._refresh(regions, request):
            response.close()
            raise httpx.ConnectError("the collaboration server's list of regions could not be read",
                                     request=request)
        kind, ident = _owner(path)
        probe = None
        if request.method not in ("GET", "HEAD") and kind in _PROBE:  # (a write goes only to who has it)
            probe = f"/api/{kind}/{quote(ident, safe='')}{_PROBE[kind]}"
        failed = None
        for address in dict.fromkeys(r["api_base"] for r in regions.listed()):
            if _address(address) == _address(asked):
                continue
            try:
                if probe is not None:
                    other = send(address, probe)
                    other.close()
                    if other.status_code == 404:
                        continue
                    if _unasked(other.status_code):
                        failed = httpx.ConnectError(f"a region answered HTTP {other.status_code}", request=request)
                        continue
                other = send(address)
            except httpx.TransportError as exc:
                failed = exc
                continue
            if _unasked(other.status_code):
                failed = httpx.ConnectError(f"a region answered HTTP {other.status_code}", request=request)
            elif other.status_code != 404:
                response.close()
                if other.status_code < 300 or other.status_code == 403:
                    regions.found(path, address)
                return address, other
            other.close()
        if failed is not None:
            response.close()
            raise failed
        return asked, response

    # ------------------------------------------------------------------------------------- learning from answers

    def _learn(self, regions: Regions, request, path: str, address: str, response) -> None:
        seg = [unquote(s) for s in path.split("/")[1:]]
        if len(seg) < 2 or seg[0] != "api":
            return
        method = request.method
        if seg[1:] == ["server"] and method == "GET":
            info = _json(response)
            if isinstance(info, dict):
                regions.allow(info.get("regions") or [])
            return
        if seg[1:] in (["orgs"], ["me"]):
            got = _json(response)
            if seg[1] == "me":
                got = got.get("orgs") if isinstance(got, dict) else None
            elif isinstance(got, dict):
                got = [got]  # (a new organisation)
            every = [o for o in got if isinstance(o, dict)] if isinstance(got, list) else []
            rows = [o for o in every if "api_base" in o]
            said = [o["api_base"] for o in rows if isinstance(o["api_base"], str)]
            if (said or regions.listed()) and (not regions.fresh
                                               or any(regions.listed_address(u) is None for u in said)):
                self._refresh(regions, request)
            if regions.listed():
                with regions.batch():
                    regions.learn_orgs(rows)
                    if method == "GET" and all(isinstance(o.get("id"), str) for o in every):
                        regions.keep_orgs({o["id"] for o in every})
            elif every and not said:
                regions.allow([])  # (no api_base: a server without regions)
            return
        if not regions.listed():  # (no regions: nothing else to know)
            return
        with regions.batch():
            self._learn_owned(regions, seg, address, response)

    def _learn_owned(self, regions: Regions, seg: list[str], address: str, response) -> None:
        """What the answer about an organisation's things (/api/<kind>/...) says."""
        path = "/" + "/".join(quote(s, safe="") for s in seg)
        if _address(address) != _address(self.server):
            regions.found(path, address)

        def rows(got):
            got = got if isinstance(got, list) else [got]
            return [d for d in got if isinstance(d, dict) and isinstance(d.get("id"), str)]

        def document(ident, project):
            if not isinstance(project, str) or not project:
                return
            regions.learn_document(ident, project)
            if _address(address) != _address(self.server):
                regions.found(f"/api/projects/{project}", address)

        kind, last = seg[1], seg[-1]
        if kind == "orgs" and len(seg) == 4 and last == "projects":
            for p in rows(_json(response)):
                regions.learn_project(p["id"], seg[2])
        elif kind == "projects" and len(seg) == 4 and last == "documents":
            for d in rows(_json(response)):
                regions.learn_document(d["id"], seg[2])
        elif kind == "projects" and len(seg) == 4 and last == "folders":
            for f in rows(_json(response)):
                regions.learn_folder(f["id"], seg[2])
        elif kind == "projects" and len(seg) == 4 and last == "copy":
            got = _json(response)
            made = got.get("project") if isinstance(got, dict) else None
            if isinstance(made, dict) and isinstance(made.get("id"), str):
                regions.learn_project(made["id"], made.get("org_id"))
                regions.found(f"/api/projects/{made['id']}", address)
        elif kind == "documents" and len(seg) == 3:
            got = _json(response)
            if isinstance(got, dict):
                document(seg[2], got.get("project_id"))
        elif kind == "documents" and len(seg) == 4 and last == "content" \
                and regions.resolved(f"/api/documents/{seg[2]}") is None:  # (a large answer: read only if needed)
            got = _json(response)
            info = got.get("document") if isinstance(got, dict) else None
            if isinstance(info, dict):
                document(seg[2], info.get("project_id"))
        elif kind == "documents" and len(seg) == 4 and last == "used-in":
            got = _json(response)
            used = [r.get("document") for r in got if isinstance(r, dict)] if isinstance(got, list) else []
            for d in rows(used):
                document(d["id"], d.get("project_id"))
