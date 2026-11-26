"""Checked CF_UNICODETEXT ownership; typed input never silently destroys other formats."""
import ctypes
import os
import threading
import time


def _clear_error():
    getattr(ctypes, "set_last_error", lambda _: None)(0)


def _last_error():
    return getattr(ctypes, "get_last_error", lambda: 0)()


class Clipboard:
    TEXT_FORMATS = {1, 7, 13, 16}  # text, OEM text, Unicode text and locale

    def __init__(self, user=None, kernel=None):
        if user is None:
            if os.name != "nt":
                raise OSError("Windows clipboard is not available")
            from ctypes import wintypes
            user = ctypes.WinDLL("user32", use_last_error=True)
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            for lib, name, args, result in (
                (user, "OpenClipboard", [wintypes.HWND], wintypes.BOOL),
                (user, "CloseClipboard", [], wintypes.BOOL),
                (user, "EmptyClipboard", [], wintypes.BOOL),
                (user, "IsClipboardFormatAvailable", [wintypes.UINT], wintypes.BOOL),
                (user, "GetClipboardData", [wintypes.UINT], wintypes.HANDLE),
                (user, "SetClipboardData", [wintypes.UINT, wintypes.HANDLE], wintypes.HANDLE),
                (user, "EnumClipboardFormats", [wintypes.UINT], wintypes.UINT),
                (user, "GetClipboardSequenceNumber", [], wintypes.DWORD),
                (user, "CreateWindowExW", [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
                                           ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                           wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, ctypes.c_void_p], wintypes.HWND),
                (user, "DestroyWindow", [wintypes.HWND], wintypes.BOOL),
                (kernel, "GlobalAlloc", [wintypes.UINT, ctypes.c_size_t], wintypes.HGLOBAL),
                (kernel, "GlobalLock", [wintypes.HGLOBAL], ctypes.c_void_p),
                (kernel, "GlobalUnlock", [wintypes.HGLOBAL], wintypes.BOOL),
                (kernel, "GlobalFree", [wintypes.HGLOBAL], wintypes.HGLOBAL),
                (kernel, "GlobalSize", [wintypes.HGLOBAL], ctypes.c_size_t),
            ):
                fn = getattr(lib, name)
                fn.argtypes, fn.restype = args, result
        self.user, self.kernel = user, kernel
        self.lock = threading.RLock()
        self.owner = None
        self._opened = False

    def open(self):
        if self.owner is not None:
            raise RuntimeError("Clipboard is already open")
        # A message-only STATIC window is owned and destroyed on this same worker thread.
        # OpenClipboard(NULL) would leave no valid owner after EmptyClipboard.
        owner = self.user.CreateWindowExW(0, "STATIC", "PCBridgeClipboard", 0, 0, 0, 0, 0,
                                         ctypes.c_void_p(-3).value, None, None, None)
        if not owner:
            raise OSError("Could not create the clipboard owner window")
        self.owner, self._opened = owner, False
        try:
            for _ in range(40):
                if self.user.OpenClipboard(owner):
                    self._opened = True
                    return
                time.sleep(0.05)
            raise OSError("The clipboard is busy (another program keeps it open)")
        except BaseException:
            self.close()
            raise

    def close(self):
        owner = self.owner
        if owner is None:
            return
        try:
            if self._opened:
                if not self.user.CloseClipboard():
                    raise OSError("CloseClipboard failed")
                self._opened = False
        finally:
            if not self.user.DestroyWindow(owner):
                raise OSError("Could not destroy the clipboard owner window")
            self.owner, self._opened = None, False

    def _formats_open(self):
        formats, fmt = set(), 0
        while True:
            _clear_error()
            fmt = self.user.EnumClipboardFormats(fmt)
            if not fmt:
                if _last_error():
                    raise OSError("EnumClipboardFormats failed; the clipboard was not changed")
                return formats
            if fmt in formats or len(formats) >= 256:
                raise OSError("Invalid or excessive clipboard formats; the clipboard was not changed")
            formats.add(fmt)

    def _get_open(self):
        if not self.user.IsClipboardFormatAvailable(13):
            return None
        h = self.user.GetClipboardData(13)
        size = self.kernel.GlobalSize(h) if h else 0
        if not size or size > 16 * 1024 * 1024 or size % ctypes.sizeof(ctypes.c_wchar):
            raise OSError("Invalid or oversized clipboard text")
        p = self.kernel.GlobalLock(h) if h else None
        if not p:
            raise OSError("Could not lock clipboard text")
        try:
            text = ctypes.wstring_at(p, size // ctypes.sizeof(ctypes.c_wchar))
            if "\0" not in text:
                raise OSError("Clipboard text is not null-terminated")
            return text.split("\0", 1)[0]
        finally:
            self.kernel.GlobalUnlock(h)

    def get(self):
        with self.lock:
            self.open()
            try:
                return self._get_open()
            finally:
                self.close()

    def _prepare_text(self, text):
        if "\0" in text:
            raise ValueError("Clipboard text must not contain NUL characters")
        buf = ctypes.create_unicode_buffer(text)
        h = self.kernel.GlobalAlloc(0x0002, ctypes.sizeof(buf))
        if not h:
            raise OSError("GlobalAlloc failed")
        prepared = False
        try:
            p = self.kernel.GlobalLock(h)
            if not p:
                raise OSError("GlobalLock failed")
            try:
                ctypes.memmove(p, buf, ctypes.sizeof(buf))
            finally:
                _clear_error()
                self.kernel.GlobalUnlock(h)
                if _last_error():
                    raise OSError("GlobalUnlock failed")
            prepared = True
            return h
        finally:
            if not prepared:
                self.kernel.GlobalFree(h)

    def _publish_open(self, handle):
        if not self.user.EmptyClipboard():
            raise OSError("EmptyClipboard failed")
        if not self.user.SetClipboardData(13, handle):
            raise OSError("SetClipboardData failed")
        # On success Windows owns handle. The caller must not free it.

    def _set_open(self, text):
        handle = self._prepare_text(text)
        try:
            self._publish_open(handle)
        except BaseException:
            self.kernel.GlobalFree(handle)
            raise

    def set(self, text):
        with self.lock:
            self.open()  # no allocation exists yet if OpenClipboard fails
            try:
                self._set_open(text)
            finally:
                self.close()

    def paste(self, text, send_paste, send_unicode):
        with self.lock:
            restore = new = None
            use_unicode = False
            try:
                self.open()
                try:
                    formats = self._formats_open()
                    use_unicode = bool(formats - self.TEXT_FORMATS)
                    if not use_unicode:
                        previous = self._get_open()
                        use_unicode = bool(formats) and previous is None
                    if not use_unicode:
                        # Prepare restoration BEFORE touching the clipboard, including allocation failures.
                        new = self._prepare_text(text)
                        restore = self._prepare_text(previous) if previous is not None else None
                        try:
                            self._publish_open(new)
                            new = None
                        except BaseException:
                            if restore is not None:
                                self._publish_open(restore)
                                restore = None
                            else:
                                self.user.EmptyClipboard()
                            raise
                        sequence = self.user.GetClipboardSequenceNumber()
                finally:
                    self.close()
                if use_unicode:
                    send_unicode(text)
                    return True  # clipboard was never changed
                try:
                    send_paste()
                    time.sleep(0.4)
                finally:
                    self.open()
                    try:
                        if self.user.GetClipboardSequenceNumber() == sequence:
                            if restore is None:
                                if not self.user.EmptyClipboard():
                                    raise OSError("Could not restore the empty clipboard")
                            else:
                                self._publish_open(restore)
                                restore = None
                    finally:
                        self.close()
                return True
            finally:
                for handle in (new, restore):
                    if handle is not None:
                        self.kernel.GlobalFree(handle)
