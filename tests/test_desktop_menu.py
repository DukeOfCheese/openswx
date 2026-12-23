"""macOS desktop app: the page's menus as native menu-bar menus (openswx/shell/desktop.py)."""
import sys

import pytest

webview = pytest.importorskip("webview", reason="pywebview (the desktop extra) is not installed")


def test_mac_window_retries_only_its_own_refused_page_once():
    from types import SimpleNamespace
    from unittest.mock import Mock
    from openswx.shell import desktop

    home = "http://127.0.0.1:8765/"
    window = Mock()
    received = desktop.retry_refused_page(window, home, "test")
    for url in (home + "api/state", home + "?token=test", "http://127.0.0.1:8766/"):
        received(SimpleNamespace(url=url, status_code=401))
    window.load_url.assert_not_called()
    received(SimpleNamespace(url=home, status_code=401))
    received(SimpleNamespace(url=home, status_code=401))
    window.load_url.assert_called_once_with(home + "?token=test")
    received(SimpleNamespace(url=home, status_code=200))
    received(SimpleNamespace(url=home, status_code=401))
    assert window.load_url.call_count == 2


def test_the_window_keeps_its_title_bar_until_the_shell_takes_it_over():
    from openswx.shell import desktop
    api = desktop.DesktopApi()
    assert api.window_chrome() == ""  # (the page then draws no window buttons and starts no drags)
    assert api.window_control("close") is False and api.window_control("drag") is False


@pytest.mark.skipif(sys.platform != "win32", reason="the page's window buttons are a Windows feature")
def test_the_close_button_closes_only_after_its_call_has_returned(monkeypatch):
    """pywebview sends a js_api call's result back to the page with evaluate_js. If the window were already
    closed by then, that call hits a disposed WebView2, and during interpreter shutdown that killed the process
    with an unhandled .NET exception. So WM_CLOSE is posted a moment after window_control returns."""
    import ctypes
    import threading
    from openswx.shell import desktop
    posted, sent = [], threading.Event()

    class User32:
        def PostMessageW(self, *args):
            posted.append(args)
            sent.set()

    monkeypatch.setattr(ctypes, "windll", type("W", (), {"user32": User32()})())
    monkeypatch.setattr(desktop, "CLOSE_AFTER", 0.2)
    api = desktop.DesktopApi()
    api._chrome, api._hwnd = "windows", 1234
    assert api.window_control("close") is True
    assert posted == []  # (not yet: the call's result goes back to the page first)
    assert sent.wait(5) and posted == [(1234, 0x0010, 0, 0)]


def test_closing_during_start_up_has_nothing_to_save(monkeypatch):
    """The window can be closed while the splash shows, with openswx.session missing or half imported."""
    import types
    from openswx.shell import desktop
    monkeypatch.setitem(sys.modules, "openswx.session", types.ModuleType("openswx.session"))  # (no APP yet)
    assert desktop.unsaved_documents() == []
    doc = types.SimpleNamespace(dirty=True)
    sys.modules["openswx.session"].APP = types.SimpleNamespace(documents={"Part1": doc, "Part2": types.SimpleNamespace()})
    assert desktop.unsaved_documents() == ["Part1"]


def test_the_page_starts_below_the_frame_only_when_maximised():
    """With the caption removed the page starts at the window's top edge. Maximised, Windows places the window
    with its frame hanging off the screen (top = -frame), so the page starts one frame lower: at screen y = 0."""
    from openswx.shell import desktop
    assert desktop.client_top(200, False, 8) == 200
    assert desktop.client_top(-8, True, 8) == 0


def test_menu_tree_becomes_pywebview_menus():
    from webview.menu import Menu, MenuAction, MenuSeparator
    from openswx.shell.desktop import install_native_menu, menu_objects
    called = []
    tree = [{"title": "File", "items": [{"title": "New Part...", "id": 0}, "-",
                                        {"title": "Export", "items": [{"title": "STEP...", "id": 1}]}]},
            {"title": "Help", "items": [{"title": "About openswx", "id": 2}]}]
    menus = menu_objects(tree, called.append)
    assert [m.title for m in menus] == ["File", "Help"]
    new, sep, export = menus[0].items
    assert isinstance(new, MenuAction) and new.title == "New Part..." and isinstance(sep, MenuSeparator)
    assert isinstance(export, Menu) and export.items[0].title == "STEP..."
    new.function()
    export.items[0].function()
    menus[1].items[0].function()
    assert called == [0, 1, 2]  # each item runs its own id in the page
    if sys.platform != "darwin":
        assert install_native_menu(None, tree) is False  # elsewhere the window keeps its own menu bar


@pytest.mark.skipif(sys.platform != "darwin", reason="the macOS system menu bar")
def test_menus_reach_the_macos_menu_bar():
    """A real (hidden) pywebview window on macOS: the page's menus become the system menu bar after the app menu,
    with no second Edit menu, and Edit starts with Cut, Copy, Paste and Select All for text fields."""
    import json
    import subprocess
    from pathlib import Path
    probe = Path(__file__).with_name("macos_menu_probe.py")
    r = subprocess.run([sys.executable, str(probe)], capture_output=True, text=True, timeout=120,
                       cwd=Path(__file__).resolve().parent.parent)
    line = [x for x in r.stdout.splitlines() if x.startswith("{")]
    assert line, r.stdout + r.stderr
    out = json.loads(line[-1])
    assert out["ok"] is True
    assert out["bar"][1:] == ["File", "Edit", "Help"]  # (the first is the app menu)
    assert out["edit"][:4] == ["Cut", "Copy", "Paste", "Select All"] and out["edit"][5] == "Undo"


def test_closing_asks_without_deadlocking_on_macos(monkeypatch):
    """Quitting with unsaved changes hung on macOS: pywebview runs closing handlers on the main thread, and its
    create_confirmation_dialog waits for that same thread. On the main thread on macOS the alert is shown
    directly; elsewhere (other platforms, or another thread) pywebview's dialog is used as before."""
    import threading
    import types
    from openswx.shell import desktop
    asked = []

    class Win:
        def create_confirmation_dialog(self, title, msg):
            asked.append(("pywebview", msg))
            return True
    fake = types.ModuleType("webview.platforms.cocoa")
    fake.BrowserView = types.SimpleNamespace(display_confirmation_dialog=lambda a, b, msg: asked.append(("direct", msg)) or False)
    monkeypatch.setitem(sys.modules, "webview.platforms.cocoa", fake)
    monkeypatch.setattr(desktop.sys, "platform", "darwin")
    assert desktop.confirm_close(Win(), "Close?") is False and asked[-1] == ("direct", "Close?")
    out = []
    t = threading.Thread(target=lambda: out.append(desktop.confirm_close(Win(), "Close?")))
    t.start(); t.join()  # noqa: E702
    assert out == [True] and asked[-1] == ("pywebview", "Close?")
    monkeypatch.setattr(desktop.sys, "platform", "win32")
    assert desktop.confirm_close(Win(), "Close?") is True and asked[-1] == ("pywebview", "Close?")


def test_every_file_dialog_has_filters_pywebview_accepts(monkeypatch):
    """pywebview refuses the whole dialog over one name with brackets or a slash in it: Save As did not open at all
    from the day '3MF (3D printing)' was a format. So its own check runs on each dialog here."""
    import re
    from pathlib import Path
    from types import SimpleNamespace
    from webview.util import parse_file_type
    from openswx.exchange import formats
    from openswx.session import APP, call
    from openswx.shell import desktop
    seen = []

    def create_file_dialog(mode, save_filename="", file_types=()):
        seen.append([parse_file_type(t) for t in file_types])
    api = desktop.DesktopApi()
    api._window = SimpleNamespace(create_file_dialog=create_file_dialog)
    call("new_part", {"name": "Dialogs"})
    assert APP.active_doc.name == "Dialogs"
    assert api.save_as() == api.open_file() == {"cancelled": True}
    assert ("3MF 3D printing", "*.3mf") in seen[0] and ("3MF 3D printing", "*.3mf") in seen[1]
    for f in formats.all_formats():
        if f.export:
            assert api.export(f.id) == {"cancelled": True}
            assert seen[-1] == [(seen[-1][0][0], ";".join("*" + e for e in f.extensions))]
    web = Path(desktop.__file__).parent.parent / "web" / "js"  # (the filters the page asks for)
    page = {t for js in web.rglob("*.js") for t in re.findall(r'"([^"\n]*\(\*\.[^"()\n]*\))"', js.read_text("utf-8"))}
    assert "DXF/DWG drawing (*.dxf;*.dwg)" in page
    for t in page:
        api.pick_file("open", "", [t])
        assert len(seen[-1]) == 1, t


def test_a_filter_with_patterns_pywebview_cannot_read_is_left_out():
    from openswx.shell.desktop import dialog_types
    assert dialog_types(["Odd (*.a-b)", "A/B, c (x) (*.ab;*.c)", "((( (*.*)", "none"]) == ("A B c x (*.ab;*.c)", "Files (*.*)")
