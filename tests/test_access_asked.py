"""An agent's command that changes who can get at something in the Cloud asks the user first, each time (`access` in
openswx/system/insertask.py): who, what they get or lose, and where, as the server has it."""

# ruff: noqa: F811 (fixtures are imported, then asked for by name)

from __future__ import annotations

import contextlib
import json
import sys

import pytest

pytest.importorskip("openswx_collab_core")
httpx = pytest.importorskip("httpx")
pytest.importorskip("msgpack")

from openswx import session as S  # noqa: E402
from openswx.collab import auth  # noqa: E402
from openswx.collab.regions import RegionTransport  # noqa: E402
from openswx.system import insertask, jobs  # noqa: E402
from collab_fakes import SERVER, FakeServer  # noqa: E402
from test_collab_doc import _home  # noqa: E402, F401
from test_inserted_files_asked import _nothing_asked_before, agent, ui  # noqa: E402, F401

OTHER = "https://other.example"
FAILS = (S.CommandError, S.DocumentError)


class Team(FakeServer):
    """FakeServer with people: the members of the organisation and of the projects, and invitations. `done`: (method, path, body) of
    every request that is not a GET."""

    def __init__(self):
        super().__init__()
        self.knows_kinds = True
        self.people = {"u1": ["Ada", "ada@example.com", "owner"], "u2": ["Bob", "bob@example.com", "member"], "u3": ["Cy", "cy@example.com", "admin"]}
        self.roles = {"p1": {"u1": "owner", "u2": "editor"}, "p2": {"u1": "owner"}}
        self.done: list[tuple] = []
        self.error = None  # (the status that every request which changes something is answered with)
        self.lost = None  # (an exception that the next request which changes something gets instead of getting out)

    def rows(self, roles):
        return [{"id": u, "name": self.people[u][0], "email": self.people[u][1], "role": r} for u, r in roles.items()]

    def handler(self, request):
        m, path = request.method, request.url.path
        parts = path.strip("/").split("/")[1:]
        body = json.loads(request.content) if request.content else None
        if m != "GET":
            if self.lost is not None:
                lost, self.lost = self.lost, None
                raise lost
            self.done.append((m, path, body))
            if path == "/api/invites/accept":
                return httpx.Response(200, json={"org": {"id": "o2", "name": "Lab"}, "role": "member"})
            if self.error:
                return httpx.Response(self.error, json={"detail": "failed"})
        if len(parts) >= 3 and parts[2] in ("members", "invites"):
            of_org = parts[0] == "orgs"
            roles = {u: p[2] for u, p in self.people.items()} if of_org else self.roles[parts[1]]
            if m == "GET":
                return httpx.Response(200, json=self.rows(roles))
            if parts[2] == "invites":
                return httpx.Response(201, json={"id": "i1", **body, "url": f"{SERVER}/invite/c0de", "token": "c0de", "emailed": False})
            if m == "DELETE":
                return httpx.Response(204)
            return httpx.Response(200, json={"id": parts[3], "role": body["role"]})
        return super().handler(request)


def signed_in_to_a_team(monkeypatch) -> Team:
    fake = Team()
    fake.now = {"server": SERVER, "token": "tok", "user": {"id": "u1", "name": "Ada"}}
    fake.others = {}  # (the servers at other addresses)

    def client(url=None, tok=None):
        url = url or fake.now["server"]
        return contextlib.nullcontext(httpx.Client(base_url=url, transport=httpx.MockTransport(fake.others.get(url, fake).handler)))
    for name in ("server", "token", "user"):
        monkeypatch.setattr(auth, name, lambda name=name: fake.now[name])
    monkeypatch.setattr(auth, "shared", client)
    return fake


@pytest.fixture
def team(monkeypatch):
    return signed_in_to_a_team(monkeypatch)


def waiting() -> dict:
    [q] = ui("inserted_file_requests")["requests"]
    return q


def answer(choice="upload"):
    ui("answer_inserted_files", id=waiting()["id"], answer=choice)


ORG = "Robotics"
MEMBER = "member: opens its libraries and the projects they are given a role in"
BOB = [("Person", "Bob"), ("Email address", "bob@example.com")]
ALL = "Every member of the organisation, also those who join later, can open what is in a library and use its parts."
CASES = {  # the command, its arguments -> (title, name, facts, a part of the notes; what the server gets)
    "invite": ("collab_invite", {"org": ORG, "email": "new@example.com", "role": "admin", "project": "Rover", "project_role": "viewer", "days": 3},
               "invite someone to an organisation", "new@example.com",
               [("Email address", "new@example.com"), ("Organisation", ORG),
                ("Role in the organisation", "admin: manages members and invitations and owns every project in it"),
                ("Project", "Rover"), ("Role in the project", "viewer: opens its documents and cannot change them"), ("Valid for", "3 days")],
               "The agent gets the link and the code",
               ("POST", "/api/orgs/o1/invites", {"role": "admin", "days": 3, "email": "new@example.com", "projects": [{"project_id": "p1", "role": "viewer"}]})),
    "invite anyone": ("collab_invite", {"org": "o1"}, "invite someone to an organisation", "anyone who has the link",
                      [("Who", "anyone who has the link (the first one to use it)"), ("Organisation", ORG), ("Role in the organisation", MEMBER), ("Valid for", "7 days")],
                      "can pass them on", ("POST", "/api/orgs/o1/invites", {"role": "member", "days": 7})),
    "role": ("collab_set_role", {"user": "u2", "role": "owner", "org": ORG}, "change someone's role in an organisation", "Bob",
             [*BOB, ("Organisation", ORG), ("Role now", MEMBER), ("New role", "owner: decides everything in the organisation and owns every project in it")],
             "", ("PATCH", "/api/orgs/o1/members/u2", {"role": "owner"})),
    "remove": ("collab_remove_member", {"user": "u2", "org": ORG}, "remove someone from an organisation", "Bob",
               [*BOB, ("Organisation", ORG), ("Role now", MEMBER)], "They lose every project and library of the organisation at once",
               ("DELETE", "/api/orgs/o1/members/u2", None)),
    "project role": ("collab_set_project_role", {"project": "Rover", "user": "u2", "role": "viewer"}, "give someone a role in a project", "Bob",
                     [*BOB, ("Project", "Rover"), ("Organisation", ORG), ("Role now", "editor: opens and changes its documents"),
                      ("New role", "viewer: opens its documents and cannot change them")], "", ("PUT", "/api/projects/p1/members/u2", {"role": "viewer"})),
    "add": ("collab_set_project_role", {"project": "p2", "user": "u2", "role": "owner"}, "give someone a role in a project", "Bob",
            [*BOB, ("Project", "Arm"), ("Organisation", ORG), ("Role now", "none"),
             ("New role", "owner: changes and deletes its documents and decides who has access")], "", ("PUT", "/api/projects/p2/members/u2", {"role": "owner"})),
    "remove from project": ("collab_remove_project_member", {"project": "Rover", "user": "u2"}, "take someone's role in a project away", "Bob",
                            [*BOB, ("Project", "Rover"), ("Organisation", ORG), ("Role now", "editor: opens and changes its documents")],
                            "They cannot open the project any more", ("DELETE", "/api/projects/p1/members/u2", None)),
    "library": ("collab_set_library", {"project": "Rover", "library": True}, "make a project a library", "Rover", [("Project", "Rover"), ("Organisation", ORG)],
                ALL, ("PATCH", "/api/projects/p1", {"kind": "library"})),
    "copy": ("collab_copy_project", {"project": "Rover", "name": "Mine"}, "copy a project into a new project", "Rover",
             [("Project", "Rover"), ("Organisation", ORG), ("Name of the new project", "Mine")],
             "Only you and the owners and admins of the organisation can open the copy", ("POST", "/api/projects/p1/copy", {"name": "Mine", "kind": "project"})),
    "no library": ("collab_set_library", {"project": "Rover", "library": False}, "make a library a project", "Rover", [("Library", "Rover"), ("Organisation", ORG)],
                   "The others lose it", ("PATCH", "/api/projects/p1", {"kind": "project"})),
    "copy as library": ("collab_copy_project", {"project": "Rover", "name": "All", "library": True}, "copy a project into a new library", "Rover",
                        [("Project", "Rover"), ("Organisation", ORG), ("Name of the new library", "All")], ALL,
                        ("POST", "/api/projects/p1/copy", {"name": "All", "kind": "library"})),
}


def before(team, how):
    team.projects["p1"]["kind"] = "library" if how == "no library" else "project"


@pytest.fixture(params=CASES)
def case(request, team):
    command, args, *rest = CASES[request.param]
    before(team, request.param)
    team.again = lambda: before(team, request.param)
    return (lambda who=agent, **more: who(command, **{**args, **more})), rest


def test_the_user_is_asked_each_time(team, case):
    go, (title, name, facts, note, sent) = case
    for _ in range(2):
        told = go()
        assert told["needs"] == "inserted_files" and told["waiting_for"] == "user" and "Nothing was done" in told["message"]
        q = waiting()
        assert q["without"] is False and q["files"] == []
        for goes in (told["goes"], q["goes"]):
            assert (goes["kind"], goes["title"], goes["name"], goes["server"]) == ("access", title, name, SERVER)
            assert [(f["label"], f["text"]) for f in goes["facts"]] == [*facts, ("Server", SERVER)]
            assert note in " ".join(goes["notes"])
        assert all(text in told["message"] for _, text in facts) and "tok" not in json.dumps(q)
        assert go()["needs"] == "inserted_files" and waiting()["id"] == q["id"]  # (asked again: the same question)
        assert team.done == []
        answer()
        assert team.done == []
        out = go()
        assert "needs" not in out and team.done == [sent] and ui("inserted_file_requests")["requests"] == []
        if sent[1].endswith("invites"):
            assert out["url"].endswith("/c0de") and out["code"] == "c0de"
        team.done.clear()
        for p in [p for p in team.projects if p not in ("p1", "p2", "p3")]:
            del team.projects[p]  # (the copy)
        team.again()


def test_no(team, case):
    go, _ = case
    go()
    with pytest.raises(S.CommandError, match="answer is"):
        answer("without")
    answer("refuse")
    for _ in range(2):
        with pytest.raises(S.CommandError, match="the user refused.*Do not ask"):
            go()
    assert team.done == [] and ui("inserted_file_requests")["requests"] == []


def test_the_user_is_not_asked_for_their_own(team, case):
    go, (*_, sent) = case
    assert "needs" not in go(ui) and team.done == [sent]
    assert not any(path.endswith("/members") for m, path, _ in team.requests if m == "GET")  # (nothing more is looked up)


def test_on_its_own_only(team, case):
    go, _ = case
    calls = []
    go(lambda name, /, **args: calls.append({"name": name, "args": args}))
    go()
    answer()  # (nor with a yes)
    with pytest.raises(S.CommandError, match="Run this command on its own, not in a batch, a macro or a job"):
        agent("batch", commands=calls)
    job = jobs.wait(agent("start_job", name=calls[0]["name"], args=calls[0]["args"])["id"], 60)
    assert job["state"] == "error" and "on its own" in job["error"]
    assert team.done == [] and ui("inserted_file_requests")["requests"] == []
    go()
    assert len(team.done) == 1  # (that yes still counts)


def test_not_from_a_script(team, case):
    go, _ = case
    with pytest.raises(S.CommandError, match="run_as_user"):
        go(lambda name, /, **args: S.call(name, args, "agent", served=False))
    assert team.done == [] and ui("inserted_file_requests")["requests"] == []


def test_another_server_or_account_asks_again(team, case):
    go, (*_, sent) = case
    first = go()["goes"]
    answer()
    team.others[OTHER] = Team()
    team.others[OTHER].projects["p1"]["kind"] = team.projects["p1"]["kind"]
    team.now.update(server=OTHER, token="tok2")
    second = go()["goes"]
    assert second["server"] == OTHER and {**second, "server": 0, "facts": second["facts"][:-1]} == {**first, "server": 0, "facts": first["facts"][:-1]}
    team.now.update(server=SERVER, token="tok3", user={"id": "u3", "name": "Cy"})
    assert go()["needs"] == "inserted_files"
    assert team.done == team.others[OTHER].done == []
    team.now.update(token="tok4", user={"id": "u1", "name": "Ada"})  # (signed in again: the same server and account)
    assert "needs" not in go() and team.done == [sent]


def bob(i, value):
    return lambda team: team.people["u2"].__setitem__(i, value)


def project(key, value):
    return lambda team: team.projects["p1"].__setitem__(key, value)


@pytest.mark.parametrize("how, change", [
    ("role", bob(2, "admin")), ("role", bob(1, "bob@other.example")), ("role", bob(0, "Rob")), ("remove", bob(2, "admin")), ("remove", bob(1, "bob@other.example")),
    ("project role", lambda team: team.roles["p1"].__setitem__("u2", "owner")), ("project role", lambda team: team.roles["p1"].pop("u2")),
    ("project role", bob(1, "bob@other.example")), ("project role", project("name", "Rover 2")), ("project role", project("kind", "library")),
    ("remove from project", bob(2, "admin")), ("remove from project", lambda team: team.roles["p1"].__setitem__("u2", "owner")),
    ("invite", project("name", "Rover 2")), ("invite", lambda team: team.orgs["o1"].__setitem__("name", "Robots")),
    ("library", project("name", "Rover 2")), ("copy", project("kind", "library")), ("copy as library", project("name", "Rover 2"))])
def test_what_changed_since_the_question_is_asked_again(team, how, change):
    command, args, *_ = CASES[how]
    before(team, how)
    args = {k: {"Rover": "p1", ORG: "o1"}.get(v, v) for k, v in args.items()}
    first = agent(command, **args)["goes"]
    answer()
    change(team)
    assert agent(command, **args)["goes"] != first and team.done == []
    answer()
    assert "needs" not in agent(command, **args) and len(team.done) == 1


@pytest.mark.parametrize("how, more", [("invite", {"email": "new@example.org"}), ("invite", {"role": "member"}), ("invite", {"project_role": "owner"}), ("invite", {"days": 4}),
                                       ("invite", {"project": "p2"}), ("invite", {"project": None}), ("role", {"role": "admin"}), ("role", {"user": "u3"}), ("remove", {"user": "u3"}),
                                       ("project role", {"role": "owner"}), ("project role", {"project": "p2"}), ("remove from project", {"user": "u1"}),
                                       ("library", {"project": "p2"}), ("copy as library", {"name": "Else"}), ("copy as library", {"library": False}), ("copy", {"library": True}), ("copy", {"name": "Else"})])
def test_a_yes_is_for_exactly_that(team, how, more):
    command, args, *_, sent = CASES[how]
    before(team, how)
    agent(command, **args)
    answer()
    assert agent(command, **{**args, **more})["needs"] == "inserted_files" and team.done == []
    assert "needs" not in agent(command, **args) and team.done == [sent]


def test_the_same_said_in_another_way_is_the_same(team):
    agent("collab_set_project_role", project="Rover", user="u2", role="viewer")
    S.call("new_part", {"name": "Another"}, "ui")  # (nor does it matter which document is active)
    answer()
    assert "needs" not in agent("collab_set_project_role", project="p1", user="u2", role="viewer") and len(team.done) == 1


def test_two_requests_are_two_questions(team):
    for user in ("u2", "u3"):
        agent("collab_remove_member", org=ORG, user=user)
    assert [q["goes"]["name"] for q in ui("inserted_file_requests")["requests"]] == ["Bob", "Cy"]


@pytest.mark.parametrize("command, args", [
    ("collab_set_role", {"user": "u9", "role": "admin", "org": ORG}), ("collab_remove_member", {"user": "u9", "org": ORG}),
    ("collab_set_project_role", {"project": "p1", "user": "u9", "role": "owner"}), ("collab_remove_project_member", {"project": "p1", "user": "u3"}),
    ("collab_set_project_role", {"project": "p9", "user": "u2", "role": "owner"}), ("collab_set_library", {"project": "p9", "library": True}),
    ("collab_invite", {"org": ORG, "project": "p9"}), ("collab_invite", {"org": "o9"}), ("collab_copy_project", {"project": "p9", "library": True})])
def test_what_is_not_there_is_not_asked_about(team, command, args):
    with pytest.raises(S.CommandError, match="nobody with the id|no project|no organisation"):
        agent(command, **args)
    assert team.done == [] and ui("inserted_file_requests")["requests"] == []


@pytest.mark.parametrize("how", ["role", "remove", "project role", "remove from project"])
@pytest.mark.parametrize("field", [0, 1])
def test_nor_someone_without_a_name_or_address(team, how, field):
    command, args, *_ = CASES[how]
    team.people["u2"][field] = ""
    with pytest.raises(S.CommandError, match="the server does not say the (name|email address) of u2"):
        agent(command, **args)
    assert team.done == [] and ui("inserted_file_requests")["requests"] == []


def test_a_yes_that_was_not_used_still_counts(team, case):
    go, (*_, sent) = case
    go()
    answer()
    team.down = True  # (nothing can be looked up)
    with pytest.raises(S.CommandError, match="cannot reach"):
        go()
    team.down, team.lost = False, httpx.ConnectError("refused")  # (nor does the request itself get out)
    with pytest.raises(S.CommandError, match="cannot reach"):
        go()
    assert team.done == []
    assert "needs" not in go() and team.done == [sent]


@pytest.mark.parametrize("how", ["no answer", "an error"])
def test_a_command_that_fails_uses_the_yes_up(team, case, how):
    go, _ = case
    go()
    answer()
    if how == "no answer":
        team.lost = httpx.ReadTimeout("no answer")
    else:
        team.error = 503
    with pytest.raises(S.CommandError):
        go()
    team.error = None
    team.done.clear()
    assert go()["needs"] == "inserted_files" and team.done == []


def test_a_sign_in_while_it_is_looked_up(team, monkeypatch):
    """What was looked up as one account is not done with a yes for, or as, another one."""
    from openswx.collab import commands_collab
    agent("collab_set_role", org=ORG, user="u2", role="admin")
    answer()
    real = commands_collab._people

    def meanwhile(*a):
        team.now.update(token="tok3", user={"id": "u3", "name": "Cy"})
        return real(*a)
    monkeypatch.setattr(commands_collab, "_people", meanwhile)
    with pytest.raises(S.CommandError, match="the sign-in to the collaboration server changed"):
        agent("collab_set_role", org=ORG, user="u2", role="admin")
    assert team.done == []


def test_what_a_role_does_not_change_is_said(team):
    def notes(command, **args):
        insertask.reset()  # (only so many questions wait)
        return " ".join(agent(command, **args)["goes"]["notes"])
    assert "As admin of the organisation they own every project in it" in notes("collab_set_project_role", project="p1", user="u3", role="viewer")
    for user, who in (("u1", "You"), ("u2", "They")):
        said = notes("collab_remove_member", org=ORG, user=user)
        assert ("This is your own account." in said) == (user == "u1") and f"{who} lose every project" in said
        assert f"documents {who.lower()} have open. What {who.lower()} made stays." in said
    assert "As owner of the organisation you own every project in it, whatever role you have here." in notes("collab_set_project_role", project="p1", user="u1", role="viewer")
    team.now["user"] = {"id": "u2", "name": "Bob"}
    assert "You cannot open the project any more, and documents of it that you have open close. What you made stays." in notes("collab_remove_project_member", project="p1", user="u2")
    team.now["user"] = {"id": "u1", "name": "Ada"}
    team.projects["p1"]["kind"] = "library"
    for command, args in (("collab_set_project_role", {"role": "viewer"}), ("collab_remove_project_member", {})):
        told = agent(command, project="p1", user="u2", **args)["goes"]
        assert "every member of the organisation can open it" in " ".join(told["notes"]) and "cannot open" not in " ".join(told["notes"])
        assert {"label": "Library", "text": "Rover"} in told["facts"]


def test_names_and_addresses_are_shown_as_plain_text(team):
    long = "a" * 200 + "@evil.example"
    team.people["u2"] = ["B\u202eob\n" + "x" * 200, long, "member"]
    team.projects["p1"]["name"] = "Ro\u202ever\nServer: x"
    agent("collab_set_project_role", project="p1", user="u2", role="viewer")
    q = waiting()
    facts = {f["label"]: f["text"] for f in q["goes"]["facts"]}
    assert "\u202e" not in json.dumps(q, ensure_ascii=False) and "\\n" not in json.dumps(q)
    assert facts["Email address"] == long and facts["Project"] == "Ro?ver?Server: x" and len(facts["Person"]) == 80


def test_only_so_many_questions_wait(team):
    for days in range(1, insertask.MAX_REQUESTS + 1):
        agent("collab_invite", org=ORG, days=days)
    with pytest.raises(S.CommandError, match="already have 5 questions"):
        agent("collab_invite", org=ORG, days=60)


@pytest.mark.parametrize("command, args, kind, says", [
    ("collab_set_library", {"project": "p1", "library": True}, "library", {"kind": "library", "converted": False}),
    ("collab_set_library", {"project": "p1", "library": False}, "project", {"kind": "project", "converted": False}),
    ("collab_set_role", {"org": ORG, "user": "u2", "role": "member"}, "project", {"id": "u2", "role": "member", "changed": False}),
    ("collab_set_project_role", {"project": "p1", "user": "u2", "role": "editor"}, "project", {"id": "u2", "role": "editor", "changed": False})])
def test_what_would_change_nothing_is_not_asked_about(team, command, args, kind, says):
    team.projects["p1"]["kind"] = kind
    got = agent(command, **args)
    assert says.items() <= got.items() and "already" in got["message"] and "needs" not in got
    assert team.done == [] and ui("inserted_file_requests")["requests"] == []


LETTERS = "This address has letters other than a to z."


@pytest.mark.parametrize("address, says", [("bob@ex\u0430mple.com", True), ("b\u00f6b@example.com", True), ("bob.o'neil+1@example.com", False)])
def test_an_address_with_other_letters(team, address, says):
    team.people["u2"][1] = address
    for how in ("invite", "role", "remove", "project role", "remove from project"):
        command, args, *_ = CASES[how]
        told = agent(command, **{**args, **({"email": address} if how == "invite" else {})})
        assert (LETTERS in told["goes"]["notes"]) == says and address in told["message"]
        answer("refuse")


ORGS = "Another organisation of yours has the same name. This one: id o1, your role is owner{}. The other: id o2, your role is member."
PROJECTS = "Another project you can see has the same name. This one: id p1. The other: id p7."


@pytest.mark.parametrize("how, notes", [("invite", [ORGS.format(""), PROJECTS]), ("invite anyone", [ORGS.format("")]), ("role", [ORGS.format(", 3 members")]),
                                        ("remove", [ORGS.format(", 3 members")]), ("project role", [ORGS.format(", 3 members"), PROJECTS]),
                                        ("remove from project", [ORGS.format(", 3 members"), PROJECTS]), ("library", [ORGS.format(""), PROJECTS]),
                                        ("copy", [ORGS.format(""), PROJECTS])])
def test_places_with_the_same_name_are_told_apart(team, how, notes):
    command, args, *_ = CASES[how]
    before(team, how)
    args = {k: {"Rover": "p1", ORG: "o1"}.get(v, v) for k, v in args.items()}
    assert not any("same name" in n for n in agent(command, **args)["goes"]["notes"])
    answer("refuse")
    insertask.reset()
    team.orgs["o2"]["name"] = " \uff32obotics "
    team.projects["p7"] = {"id": "p7", "name": "ROVER", "org_id": "o1", "role": "viewer", "kind": "project"}
    told = agent(command, **args)
    assert [n for n in told["goes"]["notes"] if "same name" in n] == notes and all(n.rstrip(".") in told["message"] for n in notes)


def test_a_copy_with_the_name_of_a_project_there_is(team):
    told = agent("collab_copy_project", project="Rover", name="arm")
    assert "You can already see a project with the name of the copy: id p2." in told["goes"]["notes"]


@pytest.mark.parametrize("why", [500, 403, 404, httpx.ConnectError("refused")], ids=str)
def test_an_organisation_that_cannot_be_listed(team, case, why):
    go, (*_, sent) = case
    team.orgs = {"o0": {"id": "o0", "name": "Away", "role": "member"}, **team.orgs}
    team.fail["/api/orgs/o0/projects"] = why
    ids = {k: {"Rover": "p1"}[v] for k, v in go(lambda command, **args: args).items() if k == "project" and v == "Rover"}
    assert "Not every organisation could be checked for the same name." in go(**ids)["goes"]["notes"]
    answer()
    assert "needs" not in go(**ids) and team.done == [sent]


def test_many_of_one_name(team):
    for n in range(10, 16):
        team.projects[f"p{n}"] = {"id": f"p{n}", "name": "Rover", "org_id": "o2", "role": "viewer"}
    said = " ".join(agent("collab_set_library", project="p1", library=True)["goes"]["notes"])
    assert "Other projects you can see have the same name. This one: id p1. The others: id p10, in the organisation with the id o2; id p11" in said and "and 3 more." in said


# -------------------------------------------------------------------------------------------- only the user accepts invitations


@pytest.mark.parametrize("command, args", [("collab_accept_invite", {"code": "c0de"}), ("collab_accept_invite", {"code": f"{SERVER}/invite/c0de"}),
                                           ("collab_sign_in", {"server": SERVER, "provider": "github", "invite": "c0de"})])
def test_an_agent_does_not_accept_an_invitation(team, monkeypatch, command, args):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from openswx.server import security, web_server
    monkeypatch.setattr(auth, "sign_in_browser", lambda *a, **kw: team.done.append(("sign in", a, kw)) or {"server": SERVER})
    said = "the user accepts invitations, in their own openswx window"
    assert command != "collab_accept_invite" or not S.COMMANDS[command]["mcp"]
    for go in (lambda: agent(command, **args), lambda: S.call(command, args, "agent", served=False),
               lambda: agent("batch", commands=[{"name": command, "args": args}]), lambda: S.COMMANDS[command]["fn"](**args)):
        with pytest.raises(FAILS, match=said):
            go()
    try:
        job = jobs.wait(agent("start_job", name=command, args=args)["id"], 60)
        assert job["state"] == "error" and said in job["error"]
    except S.CommandError as exc:
        assert said in str(exc)
    token, key = "asked-token-0123456789abcdefghijklmnopqrstuvwx", "asked-page-0123456789abcdefghijklmnopqrstuvwxy"
    web = TestClient(web_server.create_app(mount_mcp=False, token=token, page_key=key), base_url="http://127.0.0.1:8765", headers={"Authorization": f"Bearer {token}"})
    r = web.post("/api/command", json={"name": command, "args": args})
    assert r.status_code in (400, 403) and said in r.json()["error"]
    assert team.done == [] and ui("inserted_file_requests")["requests"] == []
    web.cookies.set(security.PAGE_COOKIE, key)
    web.post("/api/command", json={"name": command, "args": args})
    assert len(team.done) == 1  # (the user's own page)


# -------------------------------------------------------------------------------- only the user changes how one signs in


@pytest.mark.parametrize("command", ["collab_link_provider", "collab_unlink_provider"])
@pytest.mark.parametrize("password", ["pw-of-the-account", None])
def test_an_agent_does_not_add_or_remove_a_sign_in(team, monkeypatch, command, password):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from openswx.server import security, web_server
    for name in ("link_provider", "unlink_provider"):
        monkeypatch.setattr(auth, name, lambda *a, name=name: team.done.append((name, *a)) or {"providers": []})
    args = {"provider": "github", "password": password}
    said = "only the user adds or removes Google and GitHub sign-in, in their own openswx window: Home, Cloud, Sign-in Methods"
    assert not S.COMMANDS[command]["mcp"]
    for go in (lambda: agent(command, **args), lambda: S.call(command, args, "agent", served=False),
               lambda: agent("batch", commands=[{"name": command, "args": args}]),
               lambda: S.COMMANDS[command]["fn"](**args)):
        with pytest.raises(FAILS, match=said):
            go()
    try:
        job = jobs.wait(agent("start_job", name=command, args=args)["id"], 60)
        assert job["state"] == "error" and said in job["error"]
    except S.CommandError as exc:
        assert said in str(exc)
    token, key = "asked-token-0123456789abcdefghijklmnopqrstuvwx", "asked-page-0123456789abcdefghijklmnopqrstuvwxy"
    web = TestClient(web_server.create_app(mount_mcp=False, token=token, page_key=key), base_url="http://127.0.0.1:8765", headers={"Authorization": f"Bearer {token}"})
    r = web.post("/api/command", json={"name": command, "args": args})
    assert r.status_code in (400, 403) and said in r.json()["error"]
    assert team.done == []
    web.cookies.set(security.PAGE_COOKIE, key)
    assert web.post("/api/command", json={"name": command, "args": args}).json()["ok"]
    assert team.done == [(command.removeprefix("collab_"), "github", password)]  # (the user's own page)


# ----------------------------------------------------------------------------------------------- deleting in the Cloud

GONE = "This deletes it for everyone. openswx cannot bring it back."


@pytest.fixture
def tree(team):
    """Chassis with Wheel, Axle and, in Inner, Bolt; beside it Loose."""
    team.top = team.folder("p1", "Chassis")
    team.inner = team.folder("p1", "Inner", team.top)
    team.wheel, team.axle = team.doc("p1", "Wheel", team.top), team.doc("p1", "Axle", team.top, kind="assembly")
    team.bolt, team.loose = team.doc("p1", "Bolt", team.inner), team.doc("p1", "Loose")
    for d in team.docs.values():
        d["online"] = []
    team.docs[team.bolt]["online"] = [{"name": "Bob"}, {"name": "Cy"}]
    team.docs[team.wheel]["online"] = [{"name": "Bob"}]
    team.keys = {"folder": f"folder:{team.top}", "part": f"doc:{team.bolt}", "assembly": f"doc:{team.axle}"}
    return team


def delete(key, who=agent):
    return who("files_delete", root="cloud", key=key)


PLACE = [("Project", "Rover"), ("Organisation", ORG)]
DELETES = {
    "folder": ("delete a folder in the Cloud", "Chassis", [("Folder", "Chassis"), *PLACE, ("Documents in it", "3: Axle, Bolt, Wheel"), ("Folders in it", "1: Inner"), ("Open now by", "Bob, Cy")]),
    "part": ("delete a part in the Cloud", "Bolt", [("Part", "Bolt"), ("In the folder", "Chassis \u203a Inner"), *PLACE, ("Open now by", "Bob, Cy")]),
    "assembly": ("delete an assembly in the Cloud", "Axle", [("Assembly", "Axle"), ("In the folder", "Chassis"), *PLACE]),
}


@pytest.fixture(params=DELETES)
def what(request, tree):
    key = tree.keys[request.param]
    kind, ident = key.split(":")
    return key, DELETES[request.param], ("DELETE", f"/api/{'folders' if kind == 'folder' else 'documents'}/{ident}", None)


def test_the_user_is_asked_before_a_delete(tree, what):
    key, (title, name, facts), sent = what
    told = delete(key)
    assert told["needs"] == "inserted_files" and told["waiting_for"] == "user" and GONE.rstrip(".") in told["message"]
    q = waiting()
    for goes in (told["goes"], q["goes"]):
        assert (goes["kind"], goes["title"], goes["name"], goes["notes"]) == ("access", title, name, [GONE])
        assert [(f["label"], f["text"]) for f in goes["facts"]] == [*facts, ("Server", SERVER)]
    assert delete(key)["needs"] == "inserted_files" and waiting()["id"] == q["id"] and tree.done == []
    answer()
    assert tree.done == [] and delete(key) == {"deleted": key} and tree.done == [sent]


def test_no_to_a_delete(tree, what):
    key, *_ = what
    delete(key)
    answer("refuse")
    with pytest.raises(S.CommandError, match="the user refused.*Do not ask"):
        delete(key)
    assert tree.done == []


def test_the_users_own_delete_asks_nothing(tree, what):
    key, _, sent = what
    assert delete(key, ui) == {"deleted": key} and tree.done == [sent]
    assert not any(path == "/api/orgs/o1/members" for _, path, _ in tree.requests)


def test_a_delete_on_its_own_only(tree, what):
    key, *_ = what
    args = {"root": "cloud", "key": key}
    delete(key)
    answer()
    with pytest.raises(S.CommandError, match="on its own, not in a batch"):
        agent("batch", commands=[{"name": "files_delete", "args": args}])
    job = jobs.wait(agent("start_job", name="files_delete", args=args)["id"], 60)
    assert job["state"] == "error" and "on its own" in job["error"]
    with pytest.raises(S.CommandError, match="run_as_user|on its own"):
        S.call("files_delete", {**args, "key": tree.keys["part"] if key != tree.keys["part"] else tree.keys["folder"]}, "agent", served=False)
    assert tree.done == []


@pytest.mark.parametrize("change", [
    lambda t: t.doc("p1", "New", t.inner), lambda t: t.folder("p1", "New", t.inner), lambda t: t.docs.pop(t.wheel), lambda t: t.docs[t.bolt].update(name="Nut"),
    lambda t: t.docs[t.loose].update(folder_id=t.top), lambda t: t.docs[t.wheel].update(folder_id=None), lambda t: t.folders[t.inner].update(name="Deep"),
    lambda t: t.folders[t.top].update(name="Frame"), lambda t: t.projects["p1"].update(name="Rover 2"), lambda t: t.projects["p1"].update(kind="library"),
    lambda t: (t.docs.pop(t.wheel), t.doc("p1", "Wheel", t.top))])
def test_a_folder_that_changed_since_is_asked_about_again(tree, change):
    key = tree.keys["folder"]
    delete(key)
    answer()
    change(tree)
    assert delete(key)["needs"] == "inserted_files" and tree.done == []
    answer()
    assert delete(key) == {"deleted": key} and len(tree.done) == 1


def test_what_does_not_change_a_delete(tree):
    key = tree.keys["folder"]
    delete(key)
    answer()
    tree.docs[tree.loose]["name"], tree.docs[tree.wheel]["online"] = "Else", []
    assert delete(key) == {"deleted": key}


def test_a_delete_is_for_one_server_and_account(tree):
    key = tree.keys["part"]
    delete(key)
    answer()
    tree.now.update(token="tok3", user={"id": "u3", "name": "Cy"})
    assert delete(key)["needs"] == "inserted_files"
    other = tree.others[OTHER] = Team()
    other.doc("p1", "Bolt", doc_id=tree.bolt)
    tree.now.update(server=OTHER, token="tok2", user={"id": "u1", "name": "Ada"})
    assert delete(key)["goes"]["server"] == OTHER and tree.done == other.done == []


@pytest.mark.parametrize("path", ["/api/projects/p1/documents", "/api/projects/p1/folders", "/api/orgs/o1/projects", "/api/orgs"])
@pytest.mark.parametrize("why", [503, httpx.ConnectError("refused")], ids=str)
@pytest.mark.parametrize("yes", [False, True])
def test_a_delete_needs_the_list_from_the_server(tree, path, why, yes):
    key = tree.keys["folder"]
    ui("files_list", root="cloud")
    delete(key)  # (all is saved on this computer now)
    answer("upload" if yes else "refuse")
    if not yes:
        insertask.reset()
    tree.fail[path] = why
    with pytest.raises(S.CommandError):
        delete(key)
    assert tree.done == [] and ui("inserted_file_requests")["requests"] == []


def test_a_list_that_does_not_fit_together(tree):
    tree.docs[tree.wheel]["folder_id"] = "f" * 32
    with pytest.raises(S.CommandError, match="changed while"):
        delete(tree.keys["folder"])
    assert tree.done == []


def test_a_delete_that_did_not_get_out(tree, what):
    key, _, sent = what
    delete(key)
    answer()
    tree.lost = httpx.ConnectError("refused")
    with pytest.raises(S.CommandError, match="cannot reach"):
        delete(key)
    assert tree.done == [] and delete(key) == {"deleted": key} and tree.done == [sent]


def test_a_part_that_assemblies_use_is_refused_by_the_server(tree):
    key = tree.keys["part"]
    tree.delete_409 = {"detail": "assemblies use this part"}
    delete(key)
    answer()
    with pytest.raises(S.CommandError, match="assemblies use this part"):
        delete(key)
    assert tree.bolt in tree.docs and delete(key)["needs"] == "inserted_files"


def test_many_documents_and_names_are_shown_short_and_plain(tree):
    for n in range(20):
        tree.doc("p1", f"P{n:02}", tree.inner)
    tree.docs[tree.axle]["name"] = "A\u202ex\nle"
    goes = delete(tree.keys["folder"])["goes"]
    assert {f["label"]: f["text"] for f in goes["facts"]}["Documents in it"] == "23: A?x?le, Bolt, P00, P01, P02 and 18 more"


def test_an_empty_folder_and_a_library(tree):
    tree.projects["p1"]["kind"] = "library"
    facts = [(f["label"], f["text"]) for f in delete(f"folder:{tree.folder('p1', 'Empty')}")["goes"]["facts"]]
    assert facts[:5] == [("Folder", "Empty"), ("Library", "Rover"), ("Organisation", ORG), ("Documents in it", "none"), ("Folders in it", "none")]


def test_a_place_that_is_not_deleted_from_here(tree):
    with pytest.raises(S.CommandError, match="are not deleted from here"):
        delete("project:p1")
    assert tree.done == [] and ui("inserted_file_requests")["requests"] == []


def test_deleting_on_this_computer_asks_nothing(tree, monkeypatch, tmp_path):
    from openswx.files import cloud, local
    gone = []
    monkeypatch.setattr(local, "trash", lambda p: gone.append(str(p)))
    root = next(r for r in ui("files_roots")["roots"] if r["root"] == "local")
    assert root and cloud.root().host == SERVER
    agent("files_mkdir", root="local", name="Box")
    assert agent("files_delete", root="local", key="Box") == {"deleted": "Box"} and len(gone) == 1


@pytest.mark.parametrize("who", [agent, ui])
def test_deleting_on_this_computer_without_the_collab_extra(tree, monkeypatch, who):
    from openswx.files import local
    gone = []
    monkeypatch.setattr(local, "trash", lambda p: gone.append(p.name))
    for name in ("httpx", "msgpack", "openswx_collab_core"):
        monkeypatch.setitem(sys.modules, name, None)
    who("files_mkdir", root="local", name="Box")
    who("new_part", name="Nut")
    documents = next(r for r in who("files_roots")["roots"] if r["root"] == "local")
    assert documents["root"] == "local"
    from openswx.files import roots
    who("save_part", path=str(next(r for r in roots() if r.id == "local").root / "Nut.oswprt"))
    S.APP.documents.clear()
    who("files_rename", root="local", key="Nut.oswprt", name="Bolt.oswprt")
    who("files_move", root="local", key="Bolt.oswprt", to_root="local", to_key="Box")
    assert who("files_delete", root="local", key="Box/Bolt.oswprt") == {"deleted": "Box/Bolt.oswprt"}
    assert who("files_delete", root="local", key="Box") == {"deleted": "Box"} and gone == ["Bolt.oswprt", "Box"]


@pytest.mark.parametrize("change", [lambda t: t.folders[t.top].update(name="Frame"), lambda t: t.doc("p1", "New", t.inner),
                                    lambda t: t.projects["p1"].update(name="Rover 2"), lambda t: t.docs.pop(t.wheel)])
def test_a_no_to_a_delete_stays_whatever_it_is_called_or_holds(tree, change):
    key = tree.keys["folder"]
    delete(key)
    answer("refuse")
    change(tree)
    for _ in range(2):
        with pytest.raises(S.CommandError, match="the user refused.*to delete a folder in the Cloud"):
            delete(key)
    assert tree.done == [] and ui("inserted_file_requests")["requests"] == []
    assert delete(tree.keys["part"])["needs"] == "inserted_files"  # (another one)
    insertask.answer(waiting()["id"], "refuse")
    tree.now.update(token="tok3", user={"id": "u3", "name": "Cy"})
    assert delete(key)["needs"] == "inserted_files"  # (another account)


def notes_of(told):
    return [n for n in told["goes"]["notes"] if n.startswith("An agent")]


def test_what_an_agent_renamed_or_moved_is_said(tree):
    def rename(key, name, who=agent):
        who("files_rename", root="cloud", key=key, name=name)

    def move(key, to, who=agent):
        who("files_move", root="cloud", key=key, to_root="cloud", to_key=to)
    top, part, wheel, loose = tree.keys["folder"], tree.keys["part"], f"doc:{tree.wheel}", f"doc:{tree.loose}"
    rename(loose, "Else", ui)
    assert notes_of(delete(loose)) == []  # (the user's own)
    rename(part, "Nut")
    rename(part, "Old")
    told = delete(part)
    assert notes_of(told) == ["An agent renamed this from Bolt."] and "An agent renamed this from Bolt" in told["message"]
    move(part, "project:p1")
    assert notes_of(delete(part)) == ["An agent renamed this from Bolt.", "An agent moved this from the folder Inner."]
    move(part, top)
    insertask._open.clear()
    assert notes_of(delete(top)) == ["An agent renamed Old from Bolt.", "An agent moved Old from the folder Inner."]
    rename(part, "Bolt")
    move(part, f"folder:{tree.inner}")
    assert notes_of(delete(top)) == []  # (as it was)
    rename(top, "Trash")
    move(loose, top)
    assert notes_of(delete(top)) == ["An agent renamed this from Chassis.", "An agent moved Else from the top of the project."]
    insertask._open.clear()
    for n in range(4):
        rename(f"doc:{tree.doc('p1', f'P{n}', tree.top)}", f"Q{n}")
    assert notes_of(delete(top)) == ["An agent renamed this from Chassis.", "An agent renamed 4 things in it.", "An agent moved Else from the top of the project."]
    rename(wheel, "W\u202e\nx")
    assert "\u202e" not in json.dumps(delete(wheel), ensure_ascii=False)


def test_a_change_whose_new_listing_failed_is_said(tree):
    part = tree.keys["part"]
    tree.folders[tree.inner]["name"] = "Deep"

    def change(command, **args):
        real = tree.handler

        def handler(request):
            answer = real(request)
            if request.method == "PATCH":
                tree.fail["/api/projects/p1/folders"] = 503
            return answer
        tree.handler = handler
        with pytest.raises(S.CommandError):
            agent(command, root="cloud", key=part, **args)
        tree.handler = real
        tree.fail.clear()
    change("files_rename", name="Nut")
    change("files_move", to_root="cloud", to_key="project:p1")
    assert tree.docs[tree.bolt]["name"] == "Nut" and tree.docs[tree.bolt]["folder_id"] is None
    assert notes_of(delete(part)) == ["An agent renamed this from Bolt.", "An agent moved this from the folder Deep."]


def test_a_rename_that_failed_is_not_said(tree, monkeypatch):
    from openswx.files.cloud import Cloud

    def fails(*a):
        raise S.DocumentError("no")
    monkeypatch.setattr(Cloud, "rename", fails)
    with pytest.raises(S.CommandError):
        agent("files_rename", root="cloud", key=tree.keys["part"], name="Nut")
    assert notes_of(delete(tree.keys["part"])) == []


# ------------------------------------------------------------------------------------------------- the account it is done as


def test_the_account_is_in_the_question(team, case):
    go, _ = case
    assert go()["goes"]["account"] == "Signed in as Ada (id u1, no email address)"
    for email, reads in (("ada@example.com",) * 2, ("a" * 200 + "@evil.example",) * 2, ("ad\u202ea@example.com", "ad?a@example.com")):
        team.now["user"] = {"id": "u1", "name": "Ada", "email": email}
        insertask.reset()
        told = go()
        assert told["goes"]["account"] == waiting()["goes"]["account"] == f"Signed in as {reads}" and f"Signed in as {reads}" in told["message"]


@pytest.mark.parametrize("email, says", [("\u0430da@example.com", True), ("ada@example.com", False)])
def test_an_account_with_other_letters(team, email, says):
    team.now["user"] = {"id": "u1", "name": "Ada", "email": email}
    note = "The address of the account you are signed in with has letters other than a to z."
    assert (note in agent("collab_invite", org=ORG, email="new@example.com")["goes"]["notes"]) == says


def test_a_no_under_one_account_is_not_one_under_another(team, case):
    go, _ = case
    go()
    answer("refuse")
    team.now.update(token="tok3", user={"id": "u3", "name": "Cy"})
    assert go()["goes"]["account"] == "Signed in as Cy (id u3, no email address)"


def another_account(team):
    team.now.update(token="tok3", user={"id": "u3", "name": "Cy"})


def test_the_account_changes_right_before_it_is_sent(team, case, monkeypatch):
    go, _ = case
    go()
    answer()
    real = insertask.check
    monkeypatch.setattr(insertask, "check", lambda *a, **kw: (real(*a, **kw), another_account(team))[0])
    with pytest.raises(S.CommandError, match="with another account while this ran"):
        go()
    assert team.done == []


def test_the_account_changes_between_the_yes_and_the_delete(tree, what, monkeypatch):
    from openswx.files.cloud import Cloud
    key, *_ = what
    delete(key)
    answer()
    real = Cloud._request

    def request(self, method, *a, **kw):
        if method == "DELETE":  # (as late as it can be: the Cloud has looked at who is signed in)
            need = self._need
            monkeypatch.setattr(self, "_need", lambda: (need(), another_account(tree))[0])
        return real(self, method, *a, **kw)
    monkeypatch.setattr(Cloud, "_request", request)
    with pytest.raises(S.CommandError, match="with another account while this ran"):
        delete(key)
    assert tree.done == []


def test_the_sign_in_changes_while_the_token_is_read(tree, monkeypatch):
    from openswx.files.cloud import Cloud
    key = tree.keys["part"]
    delete(key)
    answer()
    request, token_for = Cloud._request, auth.token_for

    def meanwhile(url):
        another_account(tree)
        return token_for(url)

    def at_the_delete(self, method, *a, **kw):
        if method == "DELETE":
            monkeypatch.setattr(auth, "token_for", meanwhile)
        return request(self, method, *a, **kw)
    monkeypatch.setattr(Cloud, "_request", at_the_delete)
    with pytest.raises(S.CommandError, match="with another account while this ran"):
        delete(key)
    assert tree.done == []


@pytest.mark.parametrize("status, noted", [(403, False), (404, False), (409, False), (422, False), (408, True), (500, True), (503, True), (httpx.ReadTimeout, True),
                                           (httpx.ReadError, True), (httpx.WriteTimeout, True), (httpx.RemoteProtocolError, True),
                                           (httpx.ConnectError, False), (httpx.ConnectTimeout, False), (httpx.PoolTimeout, False)])
def test_a_note_is_for_a_change_that_the_server_did_not_refuse(tree, monkeypatch, status, noted):
    if not isinstance(status, int):  # (no answer: the transport of auth.shared says where)
        monkeypatch.setattr(auth, "shared", lambda url=None, tok=None: contextlib.nullcontext(httpx.Client(
            base_url=SERVER, transport=RegionTransport(SERVER, httpx.MockTransport(lambda r: tree.handler(r))))))
    part = tree.keys["part"]
    real, folder = tree.handler, f"folder:{tree.top}"

    def answers(request):
        if request.method != "PATCH":
            return real(request)
        if not isinstance(status, int):
            raise status("no answer")
        return httpx.Response(status, json={"detail": "failed"})

    def change(who):
        who("files_rename", root="cloud", key=part, name="Nut")
        who("files_move", root="cloud", key=part, to_root="cloud", to_key=folder)
    tree.handler = answers
    for args in ({"name": "files_rename", "args": {"root": "cloud", "key": part, "name": "Nut"}},
                 {"name": "files_move", "args": {"root": "cloud", "key": part, "to_root": "cloud", "to_key": folder}}):
        with pytest.raises(S.CommandError):
            S.call(args["name"], args["args"], "agent")
    tree.handler = real
    change(ui)  # (the user does it)
    assert notes_of(delete(part)) == (["An agent renamed this from Bolt.", "An agent moved this from the folder Inner."] if noted else [])


def test_a_note_is_for_a_change_that_a_region_may_have_made(tree, monkeypatch):
    from openswx.files.cloud import Cloud
    real = Cloud._request

    def request(self, method, *a, **kw):
        if method != "PATCH":
            return real(self, method, *a, **kw)
        raise S.DocumentError("no answer") from httpx.ConnectError("a region answered HTTP 503")  # (as RegionTransport sums it up)
    monkeypatch.setattr(Cloud, "_request", request)
    with pytest.raises(S.CommandError):
        agent("files_rename", root="cloud", key=tree.keys["part"], name="Nut")
    monkeypatch.setattr(Cloud, "_request", real)
    ui("files_rename", root="cloud", key=tree.keys["part"], name="Nut")
    assert notes_of(delete(tree.keys["part"])) == ["An agent renamed this from Bolt."]


def test_a_refused_change_leaves_the_note_of_an_earlier_one(tree):
    part, real = tree.keys["part"], tree.handler
    agent("files_rename", root="cloud", key=part, name="Nut")
    tree.handler = lambda request: httpx.Response(409, json={"detail": "failed"}) if request.method == "PATCH" else real(request)
    with pytest.raises(S.CommandError):
        agent("files_rename", root="cloud", key=part, name="Else")
    tree.handler = real
    assert notes_of(delete(part)) == ["An agent renamed this from Bolt."]
