"""Per-document taskbar previews (shell/taskbar.py): the bookkeeping between open documents and the taskbar's
proxy tabs, with the Win32 / COM calls replaced by a fake that records them."""

import sys

import numpy as np
import pytest

from openswx.shell import taskbar
from openswx.shell.taskbar import TabBook, TaskbarPreviews, fit, tab_list, tab_title


class FakeBackend:
    def __init__(self):
        self.calls, self.next, self.titles, self.bar = [], 100, {}, []

    def add(self, title):
        self.next += 1
        self.titles[self.next] = title
        self.calls.append(("add", title))
        return self.next

    def remove(self, h):
        self.calls.append(("remove", self.titles.pop(h)))
        if h in self.bar:
            self.bar.remove(h)

    def retitle(self, h, title):
        self.calls.append(("retitle", self.titles[h], title))
        self.titles[h] = title

    def invalidate(self, h):
        self.calls.append(("invalidate", self.titles[h]))

    def order(self, h):  # (to the end, as SetTabOrder(h, NULL) does)
        if h in self.bar:
            self.bar.remove(h)
        self.bar.append(h)

    def activate(self, h):
        self.calls.append(("activate", self.titles[h]))

    def strip(self):
        return [self.titles[h] for h in self.bar]


def test_tab_titles():
    assert tab_title("Bracket", False) == "Bracket"
    assert tab_title("Bracket", True) == "Bracket *"
    assert tab_title("Gearbox > Shaft", False) == "Gearbox › Shaft"


def test_tab_list_follows_the_window_order():
    docs = [("A", False, 1), ("B", True, 4), ("C", False, 0)]
    assert tab_list(docs, []) == [("A", "A", 1), ("B", "B *", 4), ("C", "C", 0)]  # (opened order)
    assert [t[0] for t in tab_list(docs, ["C", "A", "B"])] == ["C", "A", "B"]
    # a stale page order: closed documents are dropped, documents it has not heard of go last
    assert [t[0] for t in tab_list(docs, ["Gone", "B"])] == ["B", "A", "C"]


def test_fit_keeps_the_aspect_inside_the_box():
    assert fit(200, 120, 2.0) == (200, 100)
    assert fit(200, 120, 1.0) == (120, 120)
    assert fit(200, 120, 0) == (160, 120)  # (no size yet: 4:3)
    w, h = fit(197, 109, 16 / 9)
    assert w <= 197 and h <= 109 and abs(w / h - 16 / 9) < 0.02


def test_tabs_are_added_ordered_and_activated():
    b = FakeBackend()
    book = TabBook(b)
    book.sync(tab_list([("A", False, 0), ("B", False, 0)], []), "B")
    assert b.strip() == ["A", "B"]
    assert b.calls == [("add", "A"), ("add", "B"), ("activate", "B")]
    b.calls.clear()
    book.sync(tab_list([("A", False, 0), ("B", False, 0)], []), "B")
    assert b.calls == []  # (nothing changed: no taskbar calls at all)


def test_switching_documents_moves_the_active_tab():
    b = FakeBackend()
    book = TabBook(b)
    docs = [("A", False, 0), ("B", False, 0)]
    book.sync(tab_list(docs, []), "A")
    b.calls.clear()
    book.sync(tab_list(docs, []), "B")
    assert b.calls == [("activate", "B")]
    assert book.name_of(book.tabs["B"]) == "B" and book.name_of(12345) is None


def test_reorder_closes_and_renames():
    b = FakeBackend()
    book = TabBook(b)
    book.sync(tab_list([("A", False, 0), ("B", False, 0), ("C", False, 0)], []), "A")
    book.sync(tab_list([("A", False, 0), ("B", False, 0), ("C", False, 0)], ["C", "A", "B"]), "A")
    assert b.strip() == ["C", "A", "B"]
    b.calls.clear()
    # B closed, A active and now unsaved
    book.sync(tab_list([("A", True, 0), ("C", False, 0)], ["C", "A", "B"]), "A")
    assert ("remove", "B") in b.calls and ("retitle", "A", "A *") in b.calls
    assert b.strip() == ["C", "A *"]
    # closing the active document: the next one becomes the active tab
    b.calls.clear()
    book.sync(tab_list([("C", False, 0)], []), "C")
    assert b.calls == [("remove", "A *"), ("activate", "C")]
    assert b.strip() == ["C"]


def test_an_edit_invalidates_only_that_preview():
    b = FakeBackend()
    book = TabBook(b)
    book.sync(tab_list([("A", False, 0), ("B", False, 0)], []), "A")
    b.calls.clear()
    book.sync(tab_list([("A", True, 3), ("B", False, 0)], []), "A")
    assert b.calls == [("retitle", "A", "A *"), ("invalidate", "A *")]


def test_clear_takes_every_tab_off():
    b = FakeBackend()
    book = TabBook(b)
    book.sync(tab_list([("A", False, 0), ("B", False, 0)], []), "B")
    book.clear()
    assert b.strip() == [] and book.tabs == {} and book.active is None


def test_poll_reads_documents_and_page_order():
    b = FakeBackend()
    book = TabBook(b)
    state = {"v": ([("P1", False, 0), ("P2", False, 0)], "P1")}
    tp = TaskbarPreviews(1, None, None, documents=lambda: state["v"], render=None)
    tp.poll(book)
    assert b.strip() == ["P1", "P2"]
    tp.page_order = ["P2", "P1"]
    tp.poll(book)
    assert b.strip() == ["P2", "P1"]
    state["v"] = None  # (the documents changed while being read: skipped, nothing touched)
    b.calls.clear()
    tp.poll(book)
    assert b.calls == []


def test_open_documents_reads_the_session():
    from openswx import session
    session.call("new_part", {"name": "TaskbarDoc"})
    docs, active = taskbar.open_documents()
    assert active == "TaskbarDoc"
    assert ("TaskbarDoc", False, session.APP.documents["TaskbarDoc"].revision) in docs
    session.call("close_document", {"name": "TaskbarDoc"})


def test_render_document_is_bgra_of_the_render():
    from openswx import session
    from openswx.analysis.render import render_rgb
    session.call("new_part", {"name": "TaskbarRender"})
    sk = session.call("create_sketch", {"plane": "Front"})["sketch"]
    session.call("sketch_rectangle", {"sketch": sk, "corner1": [0, 0], "corner2": [30, 10]})
    session.call("extrude", {"sketch": sk, "depth": 5})
    try:
        pic = taskbar.render_document("TaskbarRender", 160, 90)
        assert pic.shape == (90, 160, 4) and pic.dtype == np.uint8
        assert (pic[..., 3] == 255).all()
        rgb = render_rgb(session.APP.documents["TaskbarRender"], "isometric", 160, 90)
        assert (pic[..., 2] == rgb[..., 0]).all() and (pic[..., 0] == rgb[..., 2]).all()  # (B and R swapped)
        small = taskbar.render_document("TaskbarRender", 40, 30)  # (below the renderer's 64 px: scaled down)
        assert small.shape == (30, 40, 4)
        assert taskbar.render_document("No such document", 100, 100) is None
    finally:
        session.call("close_document", {"name": "TaskbarRender"})


def test_start_does_nothing_off_windows(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    assert taskbar.start(1234, None, None) is None
    monkeypatch.setattr(sys, "platform", "win32")
    assert taskbar.start(0, None, None) is None  # (no window)


def test_start_respects_the_setting(monkeypatch):
    from openswx.system import settings
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(settings, "get", lambda k: False if k == "taskbar_previews" else settings.SETTINGS[k]["default"])
    started = []
    monkeypatch.setattr(TaskbarPreviews, "start", lambda self: started.append(1) or True)
    assert taskbar.start(1234, None, None) is None and not started


def test_desktop_api_passes_the_tab_order():
    from openswx.shell.desktop import DesktopApi
    api = DesktopApi()
    assert api.taskbar_order(["A"]) is False  # (no taskbar previews: nothing to order)
    api._taskbar = TaskbarPreviews(1, None, None)
    assert api.taskbar_order(["B", "A"]) is True
    assert api._taskbar.page_order == ["B", "A"]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows taskbar")
def test_win32_backend_fails_quietly_without_a_taskbar_button():
    # a window that is not on the taskbar (a message-only window): start() must come back, not hang or raise
    import ctypes
    user32 = ctypes.windll.user32
    user32.CreateWindowExW.restype = ctypes.c_void_p
    user32.CreateWindowExW.argtypes = [ctypes.c_uint32, ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint32] + \
        [ctypes.c_int] * 4 + [ctypes.c_void_p] * 4
    hwnd = user32.CreateWindowExW(0, "STATIC", "openswx test", 0, 0, 0, 10, 10, ctypes.c_void_p(-3), None, None, None)
    assert hwnd
    try:
        previews = TaskbarPreviews(hwnd, lambda n: None, lambda n: None, documents=lambda: ([], None))
        previews.start()
        previews.stop()
        assert not previews._thread.is_alive()
    finally:
        user32.DestroyWindow.argtypes = [ctypes.c_void_p]
        user32.DestroyWindow(hwnd)
