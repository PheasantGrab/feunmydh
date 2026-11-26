"""PC Bridge - desktop app. Native window (pywebview / WebView2), no browser UI.
Frontend: server/ui/index.html (design: ui-ux-pro-max Glassmorphism + anthropic frontend-design).
Falls back to the tkinter app (app_tk.py) when pywebview is unavailable."""
import json
import os
import subprocess
import sys
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LOGS = ROOT / "logs"
UI = Path(__file__).resolve().parent / "ui" / "index.html"


def apply_icon(hwnd: int, app_id: str) -> None:
    """Own taskbar button with the PC Bridge icon instead of the python one."""
    import ctypes
    ico = str(Path(__file__).resolve().with_name("icon.ico"))
    u = ctypes.windll.user32
    u.SetClassLongPtrW.restype = ctypes.c_void_p
    u.SetClassLongPtrW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]
    u.LoadImageW.restype = ctypes.c_void_p
    u.SendMessageW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_void_p]
    for size, which, gcl in ((16, 0, -34), (32, 1, -14)):
        h = u.LoadImageW(None, ico, 1, size, size, 0x10)
        if h:
            u.SendMessageW(hwnd, 0x80, which, h)
            try:
                u.SetClassLongPtrW(hwnd, gcl, h)
            except Exception:
                pass


def set_app_id(app_id: str) -> None:
    import ctypes
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(app_id)
    except Exception:
        pass


def _set_icon():
    import ctypes, time as _t
    u = ctypes.windll.user32
    for _ in range(150):
        hwnd = u.FindWindowW(None, "PC Bridge")
        if hwnd and u.IsWindowVisible(hwnd):
            apply_icon(hwnd, "PCBridge.App")
            try:
                (LOGS / "app.hwnd").write_text(str(hwnd))
            except OSError:
                pass
            return
        _t.sleep(0.1)


_MUTEX = None


def single_instance(name: str, hwnd_file, find_title: str = "") -> bool:
    """True if this is the only copy. Otherwise bring the existing window to front and return False."""
    import ctypes
    global _MUTEX
    k, u = ctypes.windll.kernel32, ctypes.windll.user32
    _MUTEX = k.CreateMutexW(None, False, "Local\\" + name)
    if k.GetLastError() != 183:
        return True
    hwnd = 0
    try:
        hwnd = int(Path(hwnd_file).read_text().strip())
    except (OSError, ValueError):
        pass
    if (not hwnd or not u.IsWindow(hwnd)) and find_title:
        hwnd = u.FindWindowW(None, find_title)
    if hwnd:
        u.ShowWindow(hwnd, 9)
        u.SetForegroundWindow(hwnd)
    return False


class Api:
    def __init__(self):
        self.base, self.key, self.ws = "", "", ""

    def _load(self):
        u = urllib.parse.urlparse((LOGS / "panel_url.txt").read_text(encoding="utf-8").strip())
        self.base = f"{u.scheme}://{u.netloc}"
        self.key = urllib.parse.parse_qs(u.query).get("k", [""])[0]

    def call(self, path, body=None):
        try:
            if not self.key:
                self._load()
            data = None if body is None else json.dumps(body).encode("utf-8")
            req = urllib.request.Request(self.base + path, data=data, method="POST" if data is not None else "GET",
                                         headers={"X-PCB-Panel": self.key, "Content-Type": "application/json"})
            op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with op.open(req, timeout=60) as r:
                d = json.loads(r.read().decode("utf-8"))
            if isinstance(d, dict) and d.get("workspace"):
                self.ws = d["workspace"]
            return {"ok": True, "data": d}
        except Exception as e:  # bridge down or restarted -> new key next time
            self.key = ""
            return {"ok": False, "error": "Мост не отвечает: " + str(e)}

    def action(self, body):
        r = self.call("/api/action", body)
        if r["ok"] and isinstance(r["data"], dict) and r["data"].get("ok") is False:
            return {"ok": False, "error": r["data"].get("error") or "Не получилось"}
        return r

    def bat(self, name):
        f = ROOT / name
        if f.suffix.lower() != ".bat" or f.parent != ROOT or not f.exists():
            return {"ok": False, "error": "Нет файла " + name}
        try:
            subprocess.Popen(["cmd", "/c", str(f)], cwd=str(ROOT), creationflags=0x00000010)
            return {"ok": True}
        except OSError as e:
            return {"ok": False, "error": str(e)}

    def open_path(self, key):
        t = {"workspace": self.ws or ROOT / "workspace", "logs": LOGS, "root": ROOT,
             "readme": ROOT / "README.txt"}.get(key)
        try:
            os.startfile(str(t))
            return {"ok": True}
        except (OSError, TypeError) as e:
            return {"ok": False, "error": "Не удалось открыть: " + str(e)}


def main():
    set_app_id("PCBridge.App")
    if "--selftest" not in sys.argv and not single_instance("PCBridgeApp", LOGS / "app.hwnd", "PC Bridge"):
        return
    try:
        import webview
    except ImportError:
        if "--selftest" in sys.argv:
            raise
        import app_tk
        return app_tk.main()
    if "--selftest" in sys.argv:
        assert UI.exists(), UI
        a = Api()
        assert a.bat("nope.bat")["ok"] is False
        a.call("/api/state")
        print("APP SELFTEST OK")
        return
    webview.create_window("PC Bridge", url=UI.as_uri(), js_api=Api(), width=1180, height=760,
                          min_size=(900, 600), background_color="#14112B")
    webview.start(_set_icon, gui="edgechromium", private_mode=True)


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    main()
