"""openswx where no window can be made (the packed Linux app has no GTK or Qt): it opens in the browser, and the
programs it starts do not get the packed app's library path."""
import os
import sys
import types

import pytest

from openswx import __main__ as cli
from openswx import session as S
from openswx.shell import desktop, tray
from openswx.system import browser


def _no_web_view(monkeypatch):
    """A stand-in for pywebview (not installed everywhere the tests run) that finds neither GTK nor Qt."""
    class WebViewException(Exception):
        pass

    def start(*a, **k):
        raise WebViewException("You must have either QT or GTK with Python extensions installed")
    errors = types.ModuleType("webview.errors")
    errors.WebViewException = WebViewException
    webview = types.ModuleType("webview")
    webview.errors, webview.settings, webview.start = errors, {}, start
    webview.create_window = lambda *a, **k: _Window()
    monkeypatch.setitem(sys.modules, "webview", webview)
    monkeypatch.setitem(sys.modules, "webview.errors", errors)


class _Event:
    def __iadd__(self, handler):
        return self


class _Window:
    def __init__(self):
        self.events = type("Events", (), {n: _Event() for n in ("before_show", "shown", "closing", "closed")})()


@pytest.fixture
def served(monkeypatch):
    """The desktop app started without a web view: what it serves and shows in the tray, without serving it."""
    from openswx.server import web_server, windows
    _no_web_view(monkeypatch)
    got = {}
    monkeypatch.setattr(web_server, "run", lambda host, port, **k: got.update(host=host, port=port, **k))
    monkeypatch.setattr(windows, "register", lambda port, kind: got.update(registered=port))
    monkeypatch.setattr(tray, "start", lambda title, url=None: got.update(tray=url))
    monkeypatch.setattr(browser, "open_url", lambda url: True)
    return got


def test_the_window_says_when_there_is_no_web_view(monkeypatch):
    _no_web_view(monkeypatch)
    with pytest.raises(desktop.NoWebView):
        desktop.run()


def test_the_app_opens_in_the_browser_without_a_web_view(served, monkeypatch, capsys):
    monkeypatch.setattr(desktop, "_free_port", lambda preferred: 9123)  # (8765 is taken)
    assert cli.main([]) == 0
    assert (served["host"], served["port"], served["registered"]) == ("127.0.0.1", 9123, 9123)
    assert served["token"]  # (never without the token)
    assert served["tray"].startswith("http://127.0.0.1:9123/?token=")
    assert "opening in the browser instead" in capsys.readouterr().err


def test_without_pywebview_it_says_so_and_opens_in_the_browser(served, monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "webview", None)  # (as when it is not installed)
    monkeypatch.setitem(sys.modules, "webview.errors", None)
    assert cli.main([]) == 0
    said = capsys.readouterr().err
    assert "pywebview" in said and "opening in the browser instead" in said and "Traceback" not in said
    assert served["port"] and served["token"] and served["tray"].startswith("http://127.0.0.1:")


def test_the_file_is_opened_and_one_that_cannot_be_does_not_stop_the_app(served, monkeypatch, capsys):
    asked = []

    def call(name, args, source):
        asked.append((name, args["path"], source))
        raise ValueError("not a part")
    monkeypatch.setattr(S, "call", call)
    assert cli.main(["Bad.oswprt"]) == 0
    assert asked == [("open_part", "Bad.oswprt", "ui")]
    assert served["port"]
    assert "could not open Bad.oswprt: not a part" in capsys.readouterr().err


def test_programs_openswx_starts_get_the_users_library_path(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setenv("LD_LIBRARY_PATH", "/opt/openswx/_internal")
    assert browser.child_env() is None  # (from source: inherited as it is)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.delenv("LD_LIBRARY_PATH_ORIG", raising=False)
    assert "LD_LIBRARY_PATH" not in browser.child_env()
    monkeypatch.setenv("LD_LIBRARY_PATH_ORIG", "/usr/local/lib")
    env = browser.child_env()
    assert env["LD_LIBRARY_PATH"] == "/usr/local/lib" and "LD_LIBRARY_PATH_ORIG" not in env


def test_the_packed_linux_app_opens_urls_with_a_clean_environment(monkeypatch):
    started = []
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setenv("LD_LIBRARY_PATH", "/opt/openswx/_internal")
    monkeypatch.setattr(browser.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(browser.subprocess, "Popen", lambda cmd, env=None, **k: started.append((cmd, env)))
    assert browser.open_url("http://127.0.0.1:1/")
    assert started[0][0] == ["xdg-open", "http://127.0.0.1:1/"]
    assert "LD_LIBRARY_PATH" not in started[0][1]


NOT_WEB = ["file:///C:/x.exe", r"C:\x.exe", r"\\host\share\x.exe", "//host/share/x", "ms-settings:", "javascript:alert(1)", "", 5, None, b"https://github.com/", ["https://github.com/"],
           "https:", "https://", "http:///x", "https://:80/x", "https://github.com/a b", "https://github.com/a\nb", "https://github.com/\x00", "https://github.com/a\u202eb",
           " https://github.com/", "https://github.com\\@other.example/", 'https://github.com/" --x', "github.com/login", "https://[bad", "https://github.com:port/"]


@pytest.fixture
def started(monkeypatch):
    """What was given to any of the ways to start something."""
    out = []
    monkeypatch.setattr(browser.webbrowser, "open", lambda url, *a, **kw: out.append(url) or True)
    monkeypatch.setattr(browser.subprocess, "Popen", lambda cmd, *a, **kw: out.append(cmd))
    monkeypatch.setattr(os, "startfile", lambda path, *a: out.append(path), raising=False)
    return out


@pytest.mark.parametrize("packed", [False, True])
@pytest.mark.parametrize("url", NOT_WEB, ids=repr)
def test_only_web_addresses_are_opened_in_the_browser(monkeypatch, started, url, packed):
    if packed:
        monkeypatch.setattr(browser, "child_env", dict)
        monkeypatch.setattr(browser.shutil, "which", lambda name: "/usr/bin/" + name)
    with pytest.raises(ValueError, match="only web addresses"):
        browser.open_url(url)
    assert started == []


@pytest.mark.parametrize("url", ["https://accounts.google.com/o/oauth2/v2/auth?client_id=a.b&redirect_uri=https%3A%2F%2Fcollab.example.com%2Fcb&scope=openid%20email&state=x",
                                 "https://github.com/login/oauth/authorize?client_id=1&state=s#x", "http://127.0.0.1:8765/?token=t&page=p", "HTTP://localhost:8765/"])
def test_web_addresses_are_opened(started, url):
    assert browser.open_url(url) and started == [url]


@pytest.mark.parametrize("host, shown", [("::1", "[::1]"), ("[::1]", "[::1]"), ("127.0.0.1", "127.0.0.1"), ("localhost", "localhost")])
def test_the_address_of_a_host(served, monkeypatch, capsys, host, shown):
    from openswx.server import mcp_bridge, mcp_server, windows
    opened, asked = [], []
    monkeypatch.setattr(browser, "open_url", opened.append)
    monkeypatch.setattr(cli.threading, "Timer", lambda seconds, do: types.SimpleNamespace(start=do))
    assert cli.main(["serve", "--host", host, "--port", "9123", "--open"]) == 0
    [link] = opened
    assert link.startswith(f"http://{shown}:9123/?token=") and browser.web_address(link) and served["host"] == host
    assert f"MCP (streamable HTTP): http://{shown}:9123/mcp" in capsys.readouterr().err
    monkeypatch.setattr(mcp_server, "build_mcp", lambda: types.SimpleNamespace(run=lambda how: None))
    assert cli.main(["mcp", "--standalone", "--host", host, "--port", "9124"]) == 0
    assert served["tray"].startswith(f"http://{shown}:9124/?token=") and f"live UI at http://{shown}:9124/ " in capsys.readouterr().err

    def answers(url, timeout):
        asked.append(url)
        raise OSError
    monkeypatch.setattr(windows.urllib.request, "urlopen", answers)
    assert windows.health(9125, host) is None and asked == [f"http://{shown}:9125/api/health"]
    monkeypatch.setattr(windows, "health", lambda *a: {"app": "openswx"})
    assert mcp_bridge.find_running(9125, host) == f"http://{shown}:9125"


def test_the_window_sets_where_programs_are_looked_for_before_webview_is_imported(monkeypatch):
    name, met = "NoDefaultCurrentDirectoryInExePath", []

    class Finder:
        @staticmethod
        def find_spec(module, path=None, target=None):
            if module == "webview":
                met.append(os.environ.get(name))
                raise ImportError("no webview")
    monkeypatch.setenv(name, "")  # (put back afterwards)
    monkeypatch.delenv(name)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.delitem(sys.modules, "webview", raising=False)
    monkeypatch.setattr(sys, "meta_path", [Finder, *sys.meta_path])
    with pytest.raises(desktop.NoWebView):
        desktop.run()
    assert met == ["1"]
