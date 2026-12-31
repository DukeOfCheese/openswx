"""Fakes for the collaboration tests: the network (`FakeNet`), the server's frames (msgpack, as the server sends
them), `settle` (what the applier thread does, run by the test) and the REST server (`FakeServer`, for httpx's
MockTransport). Import after `pytest.importorskip("openswx_collab_core")` and `pytest.importorskip("msgpack")`
(and "httpx" for FakeServer)."""

from __future__ import annotations

import itertools
import json

import msgpack

from openswx.collab import ids

SERVER = "http://collab.test:8787"
HOST = ids.host_of(SERVER)
OTHER = "u2.zyxwvuts99"


# ----------------------------------------------------------------------------------------- the fake network


class FakeNet:
    def __init__(self):
        self.clients: dict = {}  # (document id -> its DocClient)
        self.sent: dict[str, list[dict]] = {}
        self.up: set[str] = set()
        self.reconnects = 0
        self.on_attach = None  # (a function of the client: a server answering at once)
        self.answer = None  # (a function of a sent message: the server's reply frame, or None)

    def attach(self, client):
        self.clients[client.doc_id] = client
        if self.on_attach is not None:
            self.on_attach(client)

    def detach(self, doc_id, client=None):
        if client is not None and self.clients.get(doc_id) is not client:
            return
        self.clients.pop(doc_id, None)
        self.up.discard(doc_id)

    def send(self, doc_id, frame):
        if doc_id in self.up:  # (a closed socket sends nothing: the engine resends after the welcome)
            m = msgpack.unpackb(frame)
            self.sent.setdefault(doc_id, []).append(m)
            reply = self.answer(m) if self.answer else None
            if reply is not None:
                self.clients[doc_id].on_frame(reply)

    def online(self, doc_id):
        return doc_id in self.up

    def reconnect(self, doc_id):
        self.reconnects += 1

    # what the test does as the server
    def connect(self, doc_id, frame):
        c = self.clients[doc_id]
        hello = msgpack.unpackb(c.hello("tok3n", "openswx-test"))
        assert hello["t"] == "hello"
        self.up.add(doc_id)
        c.on_frame(frame)
        return hello

    def drop(self, doc_id):
        self.up.discard(doc_id)
        self.clients[doc_id].on_disconnected()

    def changes(self, doc_id):
        return [m for m in self.sent.get(doc_id, []) if m["t"] == "change"]


def me() -> str:
    return f"u1.{ids.installation(SERVER).client_id}"


def peer(client_id, name):
    return {"client_id": client_id, "user_id": client_id.split(".")[0], "name": name, "colour": "#3366ff"}


def welcome(seq, content=None, changes=None, read_only=False, role=None, reason=None, format_version=None):
    m = {"t": "welcome", "seq": seq, "project_id": "p1", "role": role or ("viewer" if read_only else "editor"),
         "read_only": read_only, "you": peer(me(), "Me"), "peers": [peer(OTHER, "Ada")], "locks": [],
         "broken": {}}
    if reason is not None:
        m["read_only_reason"] = reason
    if format_version is not None:
        m["format_version"] = format_version
    if content is not None:
        m["content"] = content
    if changes is not None:
        m["changes"] = changes
    return msgpack.packb(m)


def accepted(change_id, seq):
    return msgpack.packb({"t": "change.accepted", "change_id": change_id, "seq": seq})


def rejected(change_id, code, conflicts=(), message="no"):
    return msgpack.packb({"t": "change.rejected", "change_id": change_id, "code": code, "message": message,
                          "conflicts": list(conflicts)})


def remote(seq, ops, command="Edit", change_id=None):
    return msgpack.packb({"t": "change", "seq": seq, "client_id": OTHER, "author": "u2", "author_name": "Ada",
                          "change_id": change_id or f"other-{seq}", "ops": ops, "command": command})


def _pos(i: int) -> str:
    digits = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
    n, out = i + 1, ""
    while n:
        n, r = divmod(n, 62)
        out = digits[r] + out
    return out.rjust(3, "0") + "V"


def wire(v):
    """A value in its wire form: keyed lists (maps with distinct string ids) as {"$list": [[pos, item]]}."""
    if isinstance(v, dict):
        return {k: wire(x) for k, x in v.items()}
    if isinstance(v, list):
        if v and all(isinstance(x, dict) and isinstance(x.get("id"), str) for x in v) and \
                len({x["id"] for x in v}) == len(v):
            return {"$list": [[_pos(i), wire(x)] for i, x in enumerate(v)]}
        return [wire(x) for x in v]
    return v


def settle(c):
    for _ in range(200):
        if not c.pump():
            return
    raise AssertionError("the client kept finding work")


# ------------------------------------------------------------------------------------------- the REST server


class FakeServer:
    """Just enough of the REST interface (docs/protocol.md) in memory. `down` makes every request fail to
    connect; `requests` records (method, path, query). Document states (`content?seq=` / `version=`) are what the
    test puts in `states` ((document, seq) -> content); `references` (assembly -> the answer), `versions` (document
    -> [{id, name, seq}], newest last) and `history` (document -> [{seq, ...}]) likewise. A document created
    (POST) is recorded in `posted` and kept at seq 0 with the content it was sent."""

    def __init__(self):
        self.down = False
        self.fail: dict[str, int | Exception] = {}  # (path -> the status every request to it gets, or what it raises)
        self.requests: list[tuple[str, str, str]] = []
        self._ids = (f"{n:032x}" for n in itertools.count(1))
        self.orgs = {"o1": {"id": "o1", "name": "Robotics", "role": "owner"},
                     "o2": {"id": "o2", "name": "Lab", "role": "member"}}
        self.projects = {"p1": {"id": "p1", "name": "Rover", "org_id": "o1", "role": "owner"},
                         "p2": {"id": "p2", "name": "Arm", "org_id": "o1", "role": "editor"},
                         "p3": {"id": "p3", "name": "Notes", "org_id": "o2", "role": "viewer"}}
        self.delete_409 = None
        self.knows_kinds = False  # (an older server: no `kind` on a project, and a `kind` sent is ignored)
        self.project_copy = None  # (the (status, body) every POST /api/projects/{id}/copy gets)
        self.pins_dropped = 0  # (what a copy answers for pins_dropped: components that lost a part the caller cannot open)
        self.copies: list = []  # (source id, body) of the copies made
        self.project_patch = None  # (the (status, body) every PATCH /api/projects/{id} gets)
        self.used_in: dict[str, list] = {}  # (document -> the rows GET /api/documents/{id}/used-in answers)
        self.folders: dict[str, dict] = {}
        self.docs: dict[str, dict] = {}
        self.states: dict[tuple[str, int], dict] = {}
        self.references: dict[str, list] = {}
        self.versions: dict[str, list[dict]] = {}
        self.history: dict[str, list[dict]] = {}
        self.posted: list[dict] = []  # (the bodies of POST /api/projects/{id}/documents: the document made at seq 0)

    def folder(self, project, name, parent=None):
        fid = next(self._ids)
        self.folders[fid] = {"id": fid, "project_id": project, "parent_id": parent, "name": name, "created_at": 1.0}
        return fid

    def doc(self, project, name, folder=None, kind="part", doc_id=None):
        did = doc_id or next(self._ids)
        self.docs[did] = {"id": did, "project_id": project, "folder_id": folder, "name": name, "kind": kind,
                          "format_version": 1, "seq": 3, "created_by": "u1", "created_at": 1.0,
                          "updated_at": 1700000000.0, "online": [{"name": "Bob", "colour": "#00f"}],
                          "online_count": 1}
        return did

    def count(self, method, path):
        return sum(1 for m, p, _ in self.requests if m == method and p == path)

    def handler(self, request):
        import httpx
        if self.down:
            raise httpx.ConnectError("refused", request=request)
        m, path, q = request.method, request.url.path, request.url.params
        self.requests.append((m, path, request.url.query.decode()))
        if isinstance(self.fail.get(path), Exception):
            raise self.fail[path]
        if path in self.fail:
            return httpx.Response(self.fail[path], json={"detail": "failed"})
        body = json.loads(request.content) if request.content else {}
        parts = path.strip("/").split("/")[1:]  # (without "api")
        no = httpx.Response(404, json={"detail": "not found"})
        if parts == ["orgs"] and m == "GET":
            return httpx.Response(200, json=list(self.orgs.values()))
        if len(parts) == 3 and parts[0] == "orgs" and parts[2] == "projects" and m == "POST":
            if parts[1] not in self.orgs:
                return no
            pid = next(self._ids)
            kind = body.get("kind", "project") if self.knows_kinds else None
            self.projects[pid] = {"id": pid, "name": body["name"], "org_id": parts[1], "role": "owner",
                                  **({"kind": kind} if kind else {})}
            return httpx.Response(201, json=self.projects[pid])
        if len(parts) == 2 and parts[0] == "projects" and m == "PATCH":
            if parts[1] not in self.projects:
                return no
            if self.project_patch is not None:
                return httpx.Response(self.project_patch[0], json=self.project_patch[1])
            if not self.knows_kinds:
                return httpx.Response(422, json={"detail": "name is required"})
            self.projects[parts[1]]["kind"] = body["kind"]
            return httpx.Response(200, json=self.projects[parts[1]])
        if len(parts) == 3 and parts[0] == "projects" and parts[2] == "copy" and m == "POST":
            if parts[1] not in self.projects:
                return no
            if self.project_copy is not None:
                status, body = self.project_copy
                return httpx.Response(status, content=body) if isinstance(body, bytes) else httpx.Response(status, json=body)
            src = self.projects[parts[1]]
            pid = next(self._ids)
            self.copies.append((parts[1], body))
            self.projects[pid] = {"id": pid, "name": body["name"], "org_id": src["org_id"], "role": "owner",
                                  "kind": body.get("kind") or "project"}
            return httpx.Response(201, json={"project": {**self.projects[pid], "org_visible": True}, "from": parts[1],
                                             "documents": 0, "folders": 0, "pins_to_source": 0,
                                             "pins_dropped": self.pins_dropped})
        if len(parts) == 3 and parts[0] == "orgs" and parts[2] == "projects":
            return httpx.Response(200, json=[p for p in self.projects.values() if p["org_id"] == parts[1]])
        if len(parts) == 3 and parts[0] == "projects":
            pid = parts[1]
            if pid not in self.projects:
                return no
            role = self.projects[pid]["role"]
            if parts[2] == "folders" and m == "GET":
                return httpx.Response(200, json=sorted((f for f in self.folders.values() if f["project_id"] == pid),
                                                       key=lambda f: f["name"]))
            if parts[2] == "folders" and m == "POST":
                if role == "viewer":
                    return httpx.Response(403, json={"detail": "your role is too low"})
                parent = body.get("parent_id")
                if parent is not None and (parent not in self.folders or self.folders[parent]["project_id"] != pid):
                    return httpx.Response(422, json={"detail": "no such folder in this project"})
                fid = self.folder(pid, body["name"].strip(), parent)
                return httpx.Response(201, json=self.folders[fid])
            if parts[2] == "documents" and m == "POST":
                if role == "viewer":
                    return httpx.Response(403, json={"detail": "your role is too low"})
                self.posted.append(body)
                did = self.doc(pid, body["name"], body.get("folder_id"), body.get("kind", "part"))
                self.docs[did]["seq"] = 0
                self.states[(did, 0)] = body["content"]
                return httpx.Response(201, json={**self.docs[did], "role": role})
            if parts[2] == "documents" and m == "GET":
                where = q.get("folder")
                out = [d for d in self.docs.values() if d["project_id"] == pid
                       and (where is None or d["folder_id"] == (None if where == "root" else where))]
                return httpx.Response(200, json=sorted(out, key=lambda d: d["name"]))
        if len(parts) == 2 and parts[0] == "folders":
            f = self.folders.get(parts[1])
            if f is None:
                return httpx.Response(404, json={"detail": "no such folder"})
            if m == "PATCH":
                if "name" in body:
                    f["name"] = body["name"].strip()
                if "parent_id" in body:
                    p = body["parent_id"]
                    walk = p
                    while walk is not None:
                        if walk == f["id"]:
                            return httpx.Response(422, json={"detail": "a folder cannot go inside itself"})
                        walk = self.folders[walk]["parent_id"]
                    f["parent_id"] = p
                return httpx.Response(200, json=f)
            if m == "DELETE":
                contents = q.get("contents", "move")
                gone = {f["id"]}
                changed = True
                while changed:
                    changed = False
                    for g in self.folders.values():
                        if g["parent_id"] in gone and g["id"] not in gone:
                            gone.add(g["id"])
                            changed = True
                for d in list(self.docs.values()):
                    if d["folder_id"] in gone:
                        if contents == "delete":
                            del self.docs[d["id"]]
                        else:
                            d["folder_id"] = f["parent_id"]
                for g in gone:
                    self.folders.pop(g)
                return httpx.Response(204)
        if len(parts) == 2 and parts[0] == "documents":
            d = self.docs.get(parts[1])
            if d is None:
                return httpx.Response(404, json={"detail": "no such document"})
            if m == "GET":
                return httpx.Response(200, json={**d, "role": self.projects[d["project_id"]]["role"]})
            if m == "PATCH":
                if "name" in body:
                    d["name"] = body["name"].strip()
                if "folder_id" in body:
                    d["folder_id"] = body["folder_id"]
                return httpx.Response(200, json={**d, "role": self.projects[d["project_id"]]["role"]})
            if m == "DELETE":
                if self.delete_409 is not None:  # (the answer a part that assemblies use gets: a body, or a callable)
                    return httpx.Response(409, content=self.delete_409 if isinstance(self.delete_409, bytes)
                                          else json.dumps(self.delete_409).encode(),
                                          headers={"content-type": "application/json"})
                del self.docs[d["id"]]
                return httpx.Response(204)
        if len(parts) >= 3 and parts[0] == "documents":
            return self._document_route(httpx, m, parts, q, body)
        return no

    def _document_route(self, httpx, m, parts, q, body):
        """content?seq= / version=, references, versions and history of a document."""
        did, what = parts[1], parts[2]
        d = self.docs.get(did)
        if d is None:
            return httpx.Response(404, json={"detail": "no such document"})
        if what == "content" and m == "GET" and len(parts) == 3:
            seq = q.get("seq")
            if seq is None and q.get("version") is not None:
                seq = next((v["seq"] for v in self.versions.get(did, []) if v["id"] == q.get("version")), None)
            try:
                seq = d["seq"] if seq is None else int(seq)
            except ValueError:
                return httpx.Response(422, json={"detail": "seq is a number"})
            content = self.states.get((did, seq))
            if content is None:
                return httpx.Response(404, json={"detail": "no such state"})
            return httpx.Response(200, json={"document": {**d, "role": self.projects[d["project_id"]]["role"]},
                                             "seq": seq, "content": content})
        if what == "used-in" and m == "GET" and len(parts) == 3:
            return httpx.Response(200, json=self.used_in.get(did, []))
        if what == "references" and m == "GET" and len(parts) == 3:
            if d["kind"] != "assembly":
                return httpx.Response(422, json={"detail": "only assemblies have references"})
            return httpx.Response(200, json=self.references.get(did, []))
        if what == "versions" and len(parts) == 3:
            if m == "GET":
                return httpx.Response(200, json=list(reversed(self.versions.get(did, []))))
            if m == "POST":
                v = {"id": next(self._ids), "name": body.get("name"), "seq": body.get("seq", d["seq"])}
                self.versions.setdefault(did, []).append(v)
                return httpx.Response(201, json=v)
        if what == "versions" and len(parts) == 4 and m == "DELETE":
            kept = self.versions.get(did, [])
            self.versions[did] = [v for v in kept if v["id"] != parts[3]]
            return httpx.Response(204 if len(self.versions[did]) < len(kept) else 404)
        if what == "history" and m == "GET" and len(parts) == 3:
            before, after = q.get("before"), q.get("after")
            rows = sorted(self.history.get(did, []), key=lambda r: -r["seq"])
            rows = [r for r in rows if (before is None or r["seq"] < int(before))
                    and (after is None or r["seq"] > int(after))]
            return httpx.Response(200, json=rows[:int(q.get("limit") or 100)])
        return httpx.Response(404, json={"detail": "not found"})
