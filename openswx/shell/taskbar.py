"""Windows desktop app: one taskbar preview per open document. Hovering the app's taskbar button shows a
thumbnail for each document, as SOLIDWORKS and Office do, and clicking one switches the window to it.

How: Windows' "tabbed thumbnails" (ITaskbarList3 RegisterTab / SetTabOrder / SetTabActive). Each document gets a
hidden proxy window that stands for it on the taskbar; when the taskbar wants the proxy's picture it sends
WM_DWMSENDICONICTHUMBNAIL and the proxy answers with DwmSetIconicThumbnail. The active document shows the
window itself (ITaskbarList4 SetTabProperties), the others a render of the part (analysis/render.py).

Everything runs on one daemon thread of its own (the proxies' message loop and the COM calls), never on the
window's GUI thread. Off Windows, or if any of it fails, nothing happens: the taskbar shows the one window."""

from __future__ import annotations

import sys
import threading

POLL = 0.5  # seconds between looks at the open documents


def tab_title(name: str, dirty: bool) -> str:
    """The text under a document's thumbnail: its name (an assembly's sub-part as "Asm › Part"), * when unsaved."""
    return name.replace(" > ", " › ") + (" *" if dirty else "")


def tab_list(documents: list, page_order: list) -> list:
    """The taskbar's tabs as [(name, title, stamp)] from the open documents [(name, dirty, revision)] (in the
    order they were opened): in the window's tab order where the page told it (page_order, which may be stale),
    any others after. The stamp changes whenever the document's picture may have."""
    names = [d[0] for d in documents]
    order = [n for n in page_order if n in names] + [n for n in names if n not in page_order]
    by = {d[0]: d for d in documents}
    return [(n, tab_title(n, bool(by[n][1])), by[n][2]) for n in order]


def fit(max_w: int, max_h: int, aspect: float) -> tuple:
    """The largest picture of width/height `aspect` inside max_w x max_h pixels (at least 1 x 1)."""
    aspect = aspect if aspect > 0 else 4 / 3
    w, h = max_w, round(max_w / aspect)
    if h > max_h:
        w, h = round(max_h * aspect), max_h
    return max(1, int(w)), max(1, int(h))


class TabBook:
    """Which proxy tab stands for which document, in what order, and which is active. The taskbar calls go to
    `backend` (Win32Backend, or a fake in the tests):
      add(title) -> handle    create a proxy tab for a document (not yet in any order)
      remove(handle)          take it off the taskbar and destroy it
      retitle(handle, title)  change the text under its thumbnail
      invalidate(handle)      its picture is out of date: the taskbar asks again next time
      order(handle)           move it to the end of the tabs (called for every tab, in order)
      activate(handle)        mark it as the active tab"""

    def __init__(self, backend):
        self.backend = backend
        self.tabs: dict = {}  # document name -> handle
        self.titles: dict = {}
        self.stamps: dict = {}
        self.order: list = []
        self.active = None

    def sync(self, tabs: list, active) -> None:
        """Bring the taskbar in line with `tabs` [(name, title, stamp)] (in taskbar order) and the active one."""
        names = [t[0] for t in tabs]
        for name in [n for n in self.tabs if n not in names]:
            self.backend.remove(self.tabs.pop(name))
            self.titles.pop(name, None)
            self.stamps.pop(name, None)
            if self.active == name:
                self.active = None
        for name, title, stamp in tabs:
            h = self.tabs.get(name)
            if h is None:
                self.tabs[name] = self.backend.add(title)
                self.titles[name], self.stamps[name] = title, stamp
                continue
            if self.titles[name] != title:
                self.backend.retitle(h, title)
                self.titles[name] = title
            if self.stamps[name] != stamp:
                self.backend.invalidate(h)
                self.stamps[name] = stamp
        if names != self.order:
            for name in names:
                self.backend.order(self.tabs[name])
            self.order = names
        if active in self.tabs and active != self.active:
            self.backend.activate(self.tabs[active])
            self.active = active

    def name_of(self, handle):
        return next((n for n, h in self.tabs.items() if h == handle), None)

    def clear(self) -> None:
        self.sync([], None)


def open_documents() -> tuple:
    """([(name, dirty, revision)], active) of the session, or ([], None) while it is not loaded yet."""
    app = getattr(sys.modules.get("openswx.session"), "APP", None)
    if app is None:
        return [], None
    try:
        items = list(app.documents.items())
    except RuntimeError:  # (changed while being read: next time)
        return None
    return [(n, bool(getattr(d, "dirty", False)), getattr(d, "revision", 0)) for n, d in items], app.active


def render_document(name: str, width: int, height: int):
    """A (height, width, 4) BGRA picture of an open document from the isometric view, or None (no such
    document, or the session is busy with a long command)."""
    import numpy as np
    from openswx.analysis.render import render_rgb
    app = getattr(sys.modules.get("openswx.session"), "APP", None)
    if app is None or not app.lock.acquire(timeout=2):
        return None
    try:
        doc = app.documents.get(name)
        if doc is None:
            return None
        rgb = render_rgb(doc, "isometric", width, height)
    finally:
        app.lock.release()
    if rgb.shape[0] != height or rgb.shape[1] != width:  # (the renderer keeps to 64-2048 pixels: scale to fit)
        ys = np.arange(height) * rgb.shape[0] // height
        xs = np.arange(width) * rgb.shape[1] // width
        rgb = rgb[ys][:, xs]
    bgra = np.empty((height, width, 4), np.uint8)
    bgra[..., 0], bgra[..., 1], bgra[..., 2], bgra[..., 3] = rgb[..., 2], rgb[..., 1], rgb[..., 0], 255
    return bgra


class TaskbarPreviews:
    """The thread that keeps the taskbar's document tabs. `on_activate(name)` / `on_close(name)` are called (on
    this thread) when a thumbnail is clicked or closed from the taskbar."""

    def __init__(self, main_hwnd: int, on_activate, on_close, documents=open_documents, render=render_document):
        self.main = main_hwnd
        self.on_activate, self.on_close = on_activate, on_close
        self.documents, self.render = documents, render
        self.page_order: list = []  # the window's tab order, from the page (DesktopApi.taskbar_order)
        self.ready = threading.Event()
        self.ok = False
        self._tid = 0
        self._thread = threading.Thread(target=self._run, name="openswx-taskbar", daemon=True)

    def start(self) -> bool:
        """Start the thread; True if the taskbar took the tabs (waits up to two seconds to find out)."""
        self._thread.start()
        self.ready.wait(2)
        return self.ok

    def stop(self) -> None:
        """Take the tabs off the taskbar and end the thread (the window is closing)."""
        if self._tid and self._thread.is_alive():
            import ctypes
            ctypes.windll.user32.PostThreadMessageW(self._tid, 0x0012, 0, 0)  # WM_QUIT
            self._thread.join(2)

    def poll(self, book: TabBook) -> None:
        state = self.documents()
        if state is None:
            return
        docs, active = state
        book.sync(tab_list(docs, self.page_order), active)

    def _run(self) -> None:
        backend = None
        try:
            backend = Win32Backend(self)
            self._tid = backend.thread_id
            book = TabBook(backend)
            backend.book = book
            self.ok = True
        except Exception as exc:  # noqa: BLE001 - no taskbar previews; the window works as before
            print(f"openswx: no per-document taskbar previews ({exc})", file=sys.stderr)
            if backend is not None:
                backend.close()
            self.ready.set()
            return
        self.ready.set()
        try:
            backend.loop(lambda: self.poll(book), POLL)
        except Exception as exc:  # noqa: BLE001
            print(f"openswx: taskbar previews stopped ({exc})", file=sys.stderr)
        finally:
            try:
                book.clear()
            except Exception:  # noqa: BLE001 - the taskbar forgets the tabs when their windows go anyway
                pass
            backend.close()


class Win32Backend:
    """The taskbar calls for TabBook, and the proxy windows' window procedure. Made and used on one thread."""

    CLASS = "openswx.DocumentTab"

    def __init__(self, owner: TaskbarPreviews):
        import ctypes
        from ctypes import wintypes as W
        self.ct, self.W, self.owner, self.book = ctypes, W, owner, None
        self.user32, self.dwm, self.gdi = ctypes.windll.user32, ctypes.windll.dwmapi, ctypes.windll.gdi32
        self.ole = ctypes.windll.ole32
        self.kernel = ctypes.windll.kernel32
        self.thread_id = self.kernel.GetCurrentThreadId()
        self.taskbar = self.taskbar4 = None
        self.atom, self._com = 0, False
        try:
            self._open()
        except Exception:
            self.close()
            raise

    def _open(self) -> None:
        ct, W, owner = self.ct, self.W, self.owner
        ctypes = ct
        import uuid
        u, d, g = self.user32, self.dwm, self.gdi
        L = ctypes.c_ssize_t
        self.WNDPROC = ctypes.WINFUNCTYPE(L, W.HWND, W.UINT, W.WPARAM, W.LPARAM)
        u.DefWindowProcW.restype = L
        u.DefWindowProcW.argtypes = [W.HWND, W.UINT, W.WPARAM, W.LPARAM]
        u.SendMessageW.restype = L
        u.SendMessageW.argtypes = [W.HWND, W.UINT, W.WPARAM, W.LPARAM]
        u.PostMessageW.argtypes = [W.HWND, W.UINT, W.WPARAM, W.LPARAM]
        u.CreateWindowExW.restype = W.HWND
        u.CreateWindowExW.argtypes = [W.DWORD, W.LPCWSTR, W.LPCWSTR, W.DWORD, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                      ctypes.c_int, W.HWND, W.HMENU, W.HINSTANCE, W.LPVOID]
        u.DestroyWindow.argtypes = u.IsIconic.argtypes = u.SetForegroundWindow.argtypes = [W.HWND]
        u.SetWindowTextW.argtypes = [W.HWND, W.LPCWSTR]
        u.ShowWindow.argtypes = [W.HWND, ctypes.c_int]
        u.GetClientRect.argtypes = u.GetWindowRect.argtypes = [W.HWND, ctypes.POINTER(W.RECT)]
        u.ClientToScreen.argtypes = [W.HWND, ctypes.POINTER(W.POINT)]
        u.PeekMessageW.argtypes = [ctypes.POINTER(W.MSG), W.HWND, W.UINT, W.UINT, W.UINT]
        u.MsgWaitForMultipleObjects.argtypes = [W.DWORD, W.LPVOID, W.BOOL, W.DWORD, W.DWORD]
        u.TranslateMessage.argtypes = u.DispatchMessageW.argtypes = [ctypes.POINTER(W.MSG)]
        u.GetClassLongPtrW.restype = ctypes.c_size_t
        u.GetClassLongPtrW.argtypes = [W.HWND, ctypes.c_int]
        d.DwmSetWindowAttribute.argtypes = [W.HWND, W.DWORD, W.LPVOID, W.DWORD]
        d.DwmSetIconicThumbnail.argtypes = [W.HWND, W.HBITMAP, W.DWORD]
        d.DwmSetIconicLivePreviewBitmap.argtypes = [W.HWND, W.HBITMAP, ctypes.POINTER(W.POINT), W.DWORD]
        d.DwmInvalidateIconicBitmaps.argtypes = [W.HWND]
        g.CreateDIBSection.restype = W.HBITMAP
        g.CreateDIBSection.argtypes = [W.HDC, W.LPVOID, W.UINT, ctypes.POINTER(W.LPVOID), W.HANDLE, W.DWORD]
        g.DeleteObject.argtypes = [W.HGDIOBJ]
        self.kernel.GetModuleHandleW.restype = W.HMODULE

        # COM: ITaskbarList3 (ITaskbarList4 where there is one), in a single-threaded apartment of this thread
        if self.ole.CoInitialize(None) < 0:
            raise OSError("CoInitialize failed")
        self._com = True
        self.hinst = self.kernel.GetModuleHandleW(None)

        class GUID(ctypes.Structure):
            _fields_ = [("b", ctypes.c_ubyte * 16)]

        def guid(s):
            g_ = GUID()
            ctypes.memmove(g_.b, uuid.UUID(s).bytes_le, 16)
            return g_
        ptr = ctypes.c_void_p()
        hr = self.ole.CoCreateInstance(ctypes.byref(guid("56FDF344-FD6D-11d0-958A-006097C9A090")), None, 1,
                                       ctypes.byref(guid("ea1afb91-9e28-4b86-90e9-9e9f8a5eefaf")), ctypes.byref(ptr))
        if hr < 0 or not ptr.value:
            raise OSError(f"no ITaskbarList3 (0x{hr & 0xFFFFFFFF:08x})")
        self.taskbar = ptr.value
        self._call(3)  # HrInit
        p4 = ctypes.c_void_p()
        if self._call(0, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p),
                      args=(ctypes.byref(guid("c43dc798-95d1-4bea-9030-bb99e2983a1a")), ctypes.byref(p4))) >= 0 and p4.value:
            self.taskbar4 = p4.value  # QueryInterface ITaskbarList4

        # the proxy windows' class
        self.proc = self.WNDPROC(self._proc)  # (kept: the class refers to it while any proxy lives)

        class WNDCLASSEXW(ctypes.Structure):
            _fields_ = [("cbSize", W.UINT), ("style", W.UINT), ("lpfnWndProc", self.WNDPROC), ("cbClsExtra", ctypes.c_int),
                        ("cbWndExtra", ctypes.c_int), ("hInstance", W.HINSTANCE), ("hIcon", W.HICON), ("hCursor", W.HANDLE),
                        ("hbrBackground", W.HBRUSH), ("lpszMenuName", W.LPCWSTR), ("lpszClassName", W.LPCWSTR), ("hIconSm", W.HICON)]
        icon = u.GetClassLongPtrW(owner.main, -14) or None  # GCLP_HICON: the window's own icon on every tab
        icon_sm = u.GetClassLongPtrW(owner.main, -34) or icon  # GCLP_HICONSM
        wc = WNDCLASSEXW(ctypes.sizeof(WNDCLASSEXW), 0, self.proc, 0, 0, self.hinst, icon, None, None, None,
                         self.CLASS, icon_sm)
        u.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
        self.atom = u.RegisterClassExW(ctypes.byref(wc))
        if not self.atom:
            raise OSError("RegisterClassExW failed")

    def _call(self, index, *argtypes, args=(), ptr=None):
        """Call method `index` of the COM interface at `ptr` (default ITaskbarList3); returns the HRESULT."""
        ct = self.ct
        ptr = ptr or self.taskbar
        vtbl = ct.cast(ptr, ct.POINTER(ct.POINTER(ct.c_void_p))).contents
        fn = ct.WINFUNCTYPE(ct.c_long, ct.c_void_p, *argtypes)(vtbl[index])
        return fn(ptr, *args)

    # --- TabBook's backend -------------------------------------------------------------------------------------
    def add(self, title: str) -> int:
        W, ct = self.W, self.ct
        # WS_POPUP | WS_CAPTION | WS_SYSMENU, WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE: never shown, only stands in
        h = self.user32.CreateWindowExW(0x00000080 | 0x08000000, self.CLASS, title, 0x80000000 | 0x00C00000 | 0x00080000,
                                        -32000, -32000, 10, 10, None, None, self.hinst, None)
        if not h:
            raise OSError("CreateWindowExW failed")
        on = W.BOOL(True)
        for attr in (7, 10):  # DWMWA_FORCE_ICONIC_REPRESENTATION, DWMWA_HAS_ICONIC_BITMAP
            self.dwm.DwmSetWindowAttribute(h, attr, ct.byref(on), ct.sizeof(on))
        hr = self._call(11, W.HWND, W.HWND, args=(h, self.owner.main))  # RegisterTab
        if hr < 0:
            self.user32.DestroyWindow(h)
            raise OSError(f"RegisterTab failed (0x{hr & 0xFFFFFFFF:08x})")
        if self.taskbar4:  # the active document's thumbnail and peek are the window itself
            self._call(21, W.HWND, ct.c_int, args=(h, 0x2 | 0x8), ptr=self.taskbar4)  # SetTabProperties
        return h

    def remove(self, h) -> None:
        self._call(12, self.W.HWND, args=(h,))  # UnregisterTab
        self.user32.DestroyWindow(h)

    def retitle(self, h, title: str) -> None:
        self.user32.SetWindowTextW(h, title)

    def invalidate(self, h) -> None:
        self.dwm.DwmInvalidateIconicBitmaps(h)

    def order(self, h) -> None:
        self._call(13, self.W.HWND, self.W.HWND, args=(h, None))  # SetTabOrder: to the end

    def activate(self, h) -> None:
        self._call(14, self.W.HWND, self.W.HWND, self.ct.c_uint, args=(h, self.owner.main, 0))  # SetTabActive

    # --- the proxies' window procedure -------------------------------------------------------------------------
    def _bitmap(self, bgra):
        """A 32-bit DIB section holding the (h, w, 4) BGRA picture; the caller deletes it."""
        ct, W = self.ct, self.W
        hgt, wid = bgra.shape[:2]
        info = (ct.c_uint32 * 10)(40, wid, (-hgt) & 0xFFFFFFFF, 1 | (32 << 16), 0, 0, 0, 0, 0, 0)  # BITMAPINFOHEADER, top-down
        bits = W.LPVOID()
        hbmp = self.gdi.CreateDIBSection(None, info, 0, ct.byref(bits), None, 0)
        if hbmp and bits.value:
            ct.memmove(bits, bgra.tobytes(), wid * hgt * 4)
        return hbmp

    def _client(self):
        """The main window's client area: (width, height, x offset, y offset from the window's corner)."""
        W, ct = self.W, self.ct
        r, wr, p = W.RECT(), W.RECT(), W.POINT(0, 0)
        self.user32.GetClientRect(self.owner.main, ct.byref(r))
        self.user32.GetWindowRect(self.owner.main, ct.byref(wr))
        self.user32.ClientToScreen(self.owner.main, ct.byref(p))
        return max(r.right, 1), max(r.bottom, 1), p.x - wr.left, p.y - wr.top

    def _thumbnail(self, h, max_w, max_h) -> None:
        name = self.book.name_of(h) if self.book else None
        if not name:
            return
        cw, ch, _, _ = self._client()
        w, hh = fit(max_w, max_h, cw / ch)
        pic = self.owner.render(name, w, hh)
        if pic is None:
            return
        hbmp = self._bitmap(pic)
        if hbmp:
            self.dwm.DwmSetIconicThumbnail(h, hbmp, 0)
            self.gdi.DeleteObject(hbmp)

    def _live_preview(self, h) -> None:
        name = self.book.name_of(h) if self.book else None
        if not name:
            return
        cw, ch, dx, dy = self._client()
        pic = self.owner.render(name, cw, ch)
        if pic is None:
            return
        hbmp = self._bitmap(pic)
        if hbmp:
            self.dwm.DwmSetIconicLivePreviewBitmap(h, hbmp, self.ct.byref(self.W.POINT(dx, dy)), 0)
            self.gdi.DeleteObject(hbmp)

    def _show_main(self) -> None:
        if self.user32.IsIconic(self.owner.main):
            self.user32.ShowWindow(self.owner.main, 9)  # SW_RESTORE
        self.user32.SetForegroundWindow(self.owner.main)

    def _proc(self, h, msg, wparam, lparam):
        try:
            if msg == 0x0323:  # WM_DWMSENDICONICTHUMBNAIL: lParam = max width << 16 | max height
                self._thumbnail(h, (lparam >> 16) & 0xFFFF, lparam & 0xFFFF)
                return 0
            if msg == 0x0326:  # WM_DWMSENDICONICLIVEPREVIEWBITMAP
                self._live_preview(h)
                return 0
            if msg == 0x0006 and (wparam & 0xFFFF):  # WM_ACTIVATE (not WA_INACTIVE): its thumbnail was clicked
                self._show_main()
                name = self.book.name_of(h) if self.book else None
                if name:
                    self.owner.on_activate(name)
                return 0
            if msg == 0x0010:  # WM_CLOSE: the thumbnail's close button; the window asks about unsaved changes
                name = self.book.name_of(h) if self.book else None
                if name:
                    self._show_main()
                    self.owner.on_close(name)
                return 0
            if msg == 0x0112 and (wparam & 0xFFF0) != 0xF060:  # WM_SYSCOMMAND other than SC_CLOSE: the main window's
                return self.user32.SendMessageW(self.owner.main, msg, wparam, lparam)
        except Exception as exc:  # noqa: BLE001 - never let an exception out of a window procedure
            print(f"openswx: taskbar preview: {exc}", file=sys.stderr)
        return self.user32.DefWindowProcW(h, msg, wparam, lparam)

    def loop(self, tick, every: float) -> None:
        """Pump this thread's messages until WM_QUIT, calling tick() about every `every` seconds."""
        import time
        ct, W = self.ct, self.W
        msg = W.MSG()
        tick()
        last = time.monotonic()
        while True:
            self.user32.MsgWaitForMultipleObjects(0, None, False, int(every * 1000), 0x04FF)  # QS_ALLINPUT
            while self.user32.PeekMessageW(ct.byref(msg), None, 0, 0, 1):  # PM_REMOVE
                if msg.message == 0x0012:  # WM_QUIT
                    return
                self.user32.TranslateMessage(ct.byref(msg))
                self.user32.DispatchMessageW(ct.byref(msg))
            if time.monotonic() - last >= every:
                tick()
                last = time.monotonic()

    def close(self) -> None:
        for name in ("taskbar4", "taskbar"):
            p = getattr(self, name)
            if p:
                self._call(2, ptr=p)  # Release
                setattr(self, name, None)
        if self.atom:
            self.user32.UnregisterClassW.argtypes = [self.W.LPCWSTR, self.W.HINSTANCE]
            self.user32.UnregisterClassW(self.CLASS, self.hinst)
            self.atom = 0
        if self._com:
            self.ole.CoUninitialize()
            self._com = False


def start(main_hwnd: int, on_activate, on_close):
    """Start per-document taskbar previews for the window `main_hwnd`; the TaskbarPreviews, or None (not
    Windows, turned off in User Settings, or the taskbar would not take them)."""
    if sys.platform != "win32" or not main_hwnd:
        return None
    try:
        from openswx.system import settings
        if not settings.get("taskbar_previews"):
            return None
        previews = TaskbarPreviews(main_hwnd, on_activate, on_close)
        return previews if previews.start() else None
    except Exception as exc:  # noqa: BLE001
        print(f"openswx: no per-document taskbar previews ({exc})", file=sys.stderr)
        return None
