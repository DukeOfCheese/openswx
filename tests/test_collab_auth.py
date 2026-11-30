"""Tests: signing in to a collaboration server and the account commands (openswx/collab/auth.py), kept from the
0.1.x client's tests (test_collab_client.py); nothing here depends on the protocol."""
import json
import os
import urllib.parse
import urllib.request

import pytest

pytest.importorskip("httpx")

from openswx import session as S  # noqa: E402
from openswx.collab import auth, backup  # noqa: E402


def test_password_sign_in_keeps_the_server_and_token(monkeypatch, tmp_path):
    import httpx
    monkeypatch.setenv("OPENSWX_HOME", str(tmp_path))

    def server(request):
        if request.url.path == "/api/auth/login":
            body = json.loads(request.content)
            if body == {"email": "ada@example.com", "password": "correct horse"}:
                return httpx.Response(200, json={"token": "t0k3n", "user": {"name": "Ada"}})
            return httpx.Response(401, json={"detail": "wrong e-mail address or password"})
        return httpx.Response(204)
    mock = httpx.MockTransport(server)
    with pytest.raises(auth.AuthError, match="wrong e-mail"):
        auth.sign_in_password("collab.example.com", "ada@example.com", "nope", transport=mock)
    got = auth.sign_in_password("collab.example.com", "ada@example.com", "correct horse", transport=mock)
    assert got == {"server": "https://collab.example.com", "user": {"name": "Ada"}}
    assert auth.token() == "t0k3n" and auth.server() == "https://collab.example.com" and len(auth.client_id()) == 32
    if os.name == "posix":
        assert (tmp_path / "collab" / "token").stat().st_mode & 0o077 == 0
    assert auth.sign_out(transport=mock) and auth.token() is None and auth.client_id()


def test_browser_sign_in_uses_a_loopback_address_and_pkce(monkeypatch, tmp_path):
    import hashlib

    import httpx
    monkeypatch.setenv("OPENSWX_HOME", str(tmp_path))
    seen = {}

    def browser(url):  # the provider and the server, as far as the app can tell: back to the loopback with a code
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
        seen.update(q, path=urllib.parse.urlsplit(url).path)
        urllib.request.urlopen(q["redirect_uri"] + "?code=abc123", timeout=10).read()

    def server(request):
        body = json.loads(request.content)
        ok = body["code"] == "abc123" and hashlib.sha256(body["code_verifier"].encode()).hexdigest() == seen["code_challenge"]
        return httpx.Response(200, json={"token": "gh-token", "user": {"name": "Ada"}}) if ok else httpx.Response(400)

    got = auth.sign_in_browser("http://127.0.0.1:8787", "github", open_browser=browser, timeout=20,
                               transport=httpx.MockTransport(server))
    assert seen["path"] == "/api/auth/oauth/github/start" and seen["redirect_uri"].startswith("http://127.0.0.1:")
    assert len(seen["code_challenge"]) == 64 and got["user"]["name"] == "Ada" and auth.token() == "gh-token"

    def refused(url):
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
        urllib.request.urlopen(q["redirect_uri"] + "?error=invite_required", timeout=10).read()
    with pytest.raises(auth.AuthError, match="needs an invitation"):
        auth.sign_in_browser("http://127.0.0.1:8787", "google", open_browser=refused, timeout=20)



@pytest.mark.skipif(os.name != "nt", reason="Windows access lists")
def test_the_token_file_is_for_this_user_alone_on_windows(monkeypatch, tmp_path):
    import subprocess
    monkeypatch.setenv("OPENSWX_HOME", str(tmp_path))
    auth._save_token("secret-token")
    acl = subprocess.run(["icacls", str(tmp_path / "collab" / "token")], capture_output=True, text=True).stdout
    user = os.environ["USERNAME"].lower()
    grants = [line.rsplit(":(", 1)[0].strip().lower() for line in acl.splitlines() if ":(" in line]
    grants = [g.split(" ", 1)[1].strip() if g.startswith(str(tmp_path).lower()) else g for g in grants]
    assert grants and all(g == user or g.endswith("\\" + user) for g in grants), acl
    assert auth.token() == "secret-token"


def test_backup_folders_stay_inside_the_backup_folder():
    for bad in ("..", ".", "../..", "", "/", "\\"):
        s = backup._slug(bad)
        assert s not in (".", "..", "") and "/" not in s and "\\" not in s and not s.startswith(".")
    assert backup._slug("a1b2") == "a1b2" and backup._slug("127.0.0.1_9") == "127.0.0.1_9"


@pytest.mark.skipif(os.name != "nt", reason="Windows access lists")
def test_explicit_entries_on_the_token_file_are_removed_too(tmp_path):
    """Some machines (GitHub's Windows runners, for one) give new files explicit entries for SYSTEM and
    Administrators, which removing inheritance alone leaves in place."""
    import subprocess
    p = tmp_path / "token"
    p.write_text("x")
    subprocess.run(["icacls", str(p), "/grant", "*S-1-5-18:F", "*S-1-5-32-544:F"], capture_output=True, check=True)
    auth._owner_only(p)
    acl = subprocess.run(["icacls", str(p)], capture_output=True, text=True).stdout
    user = os.environ["USERNAME"].lower()
    grants = [line.rsplit(":(", 1)[0].strip().lower() for line in acl.splitlines() if ":(" in line]
    grants = [g.split(" ", 1)[1].strip() if g.startswith(str(tmp_path).lower()) else g for g in grants]
    assert grants and all(g == user or g.endswith("\\" + user) for g in grants), acl


def test_adding_a_provider_goes_through_the_signed_in_app(monkeypatch, tmp_path):
    import hashlib

    import httpx
    monkeypatch.setenv("OPENSWX_HOME", str(tmp_path))
    auth._remember("http://127.0.0.1:8787", {"token": "pw-session", "user": {"name": "Ada"}})
    seen = {"linked": []}

    def server(request):
        assert request.headers["authorization"] == "Bearer pw-session"  # (always as the signed-in account)
        path = request.url.path
        body = json.loads(request.content) if request.content else {}
        if path == "/api/auth/oauth/github/link":
            if body.get("current_password") != "correct horse":
                return httpx.Response(403, json={"detail": "the current password is wrong"})
            seen.update(body)
            return httpx.Response(200, json={"url": "https://github.example/authorize?state=s"})
        if path == "/api/auth/oauth/link/finish":
            ok = body["code"] == "linkcode" and \
                hashlib.sha256(body["code_verifier"].encode()).hexdigest() == seen["code_challenge"]
            if not ok:
                return httpx.Response(400, json={"detail": "this code was not issued to this app and account"})
            seen["linked"].append("github")
            return httpx.Response(200, json={"linked": "github", "user": {"name": "Ada", "email_verified": True}})
        if path == "/api/me/providers":
            return httpx.Response(200, json={"providers": seen["linked"], "has_password": True})
        if path == "/api/me/providers/github/unlink":
            seen["linked"].remove("github")
            return httpx.Response(204)
        return httpx.Response(404)

    def browser(url):  # GitHub, approving: back to the loopback address the app gave the server
        assert url == "https://github.example/authorize?state=s"
        urllib.request.urlopen(seen["redirect_uri"] + "?code=linkcode", timeout=10).read()

    mock = httpx.MockTransport(server)
    with pytest.raises(auth.AuthError, match="password is wrong"):
        auth.link_provider("github", "nope", open_browser=browser, timeout=20, transport=mock)
    got = auth.link_provider("github", "correct horse", open_browser=browser, timeout=20, transport=mock)
    assert got["linked"] == "github" and seen["redirect_uri"].startswith("http://127.0.0.1:")
    assert auth.config()["user"]["email_verified"] is True and auth.token() == "pw-session"
    assert auth.providers(transport=mock) == {"providers": ["github"], "has_password": True}
    assert auth.unlink_provider("github", "correct horse", transport=mock) == {"providers": [], "has_password": True}

    def refused(url):
        urllib.request.urlopen(seen["redirect_uri"] + "?error=identity_in_use", timeout=10).read()
    with pytest.raises(auth.AuthError, match="already linked to another"):
        auth.link_provider("github", "correct horse", open_browser=refused, timeout=20, transport=mock)
    auth.sign_out(transport=mock)
    with pytest.raises(auth.AuthError, match="not signed in"):
        auth.link_provider("github", "correct horse", open_browser=browser, timeout=20, transport=mock)


def test_sign_in_method_commands(monkeypatch):
    calls = []
    monkeypatch.setattr(auth, "providers", lambda: {"providers": ["github"], "has_password": True})
    monkeypatch.setattr(auth, "link_provider", lambda p, pw: calls.append(("link", p, pw)) or {"linked": p, "user": {}})

    def unlink(p, pw):
        raise auth.AuthError("cannot remove github: this is the only way into the account")
    monkeypatch.setattr(auth, "unlink_provider", unlink)
    assert S.call("collab_sign_in_methods") == {"providers": ["github"], "has_password": True}
    assert S.call("collab_link_provider", {"provider": "google", "password": "pw"}) == {"linked": "google", "user": {}}
    assert calls == [("link", "google", "pw")]
    with pytest.raises(S.CommandError, match="only way into the account"):
        S.call("collab_unlink_provider", {"provider": "github"})




def test_one_http_client_is_kept_per_server_and_token(monkeypatch, tmp_path):
    monkeypatch.setenv("OPENSWX_HOME", str(tmp_path))
    auth._POOL.clear()
    with auth.shared("http://127.0.0.1:9", "a") as c1, auth.shared("http://127.0.0.1:9", "a") as c2:
        assert c1 is c2 and not c1.is_closed
    with auth.shared("http://127.0.0.1:9", "b") as c3:
        assert c3 is not c1 and c3.headers["Authorization"] == "Bearer b"
    assert not c1.is_closed  # (leaving the block keeps it open for the next command)
    auth._POOL.clear()

