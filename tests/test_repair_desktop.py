import atexit
import ctypes
import json
import os
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image as PILImage

from repair_support import call, close_server, load_server, temporary
# Load third-party/native helper definitions before replacing Win32 bindings.
# Their module-level ctypes declarations are not part of the mocked desktop API.
import pcbridge_runtime
import pcbridge_net
import pcbridge_clipboard
from mcp.server.fastmcp import FastMCP


@unittest.skipUnless(os.name == "nt", "mocked Win32 screen and input integration")
class Desktop(unittest.TestCase):
    def setUp(self):
        self.tmp = temporary()
        self.addCleanup(self.tmp.cleanup)
        self.gui = mock.Mock()
        dlls = {name: mock.Mock() for name in ("user32", "gdi32", "kernel32", "dwmapi")}
        dlls["user32"].IsIconic.return_value = False
        dlls["user32"].MapVirtualKeyW.side_effect = lambda vk, mode: vk
        dlls["user32"].SendInput.side_effect = lambda count, array, size: count
        # Never import real pyautogui, change DPI awareness, capture the desktop,
        # send input, open a program or allocate/touch the real clipboard.
        with mock.patch.dict(sys.modules, {"pyautogui": self.gui}), \
                mock.patch.object(ctypes, "WinDLL", side_effect=lambda name, **kw: dlls[name]), \
                mock.patch.object(ctypes, "windll", types.SimpleNamespace(user32=dlls["user32"])):
            self.s = load_server(self.tmp.name, enable_screen=True, enable_input=True, enable_desktop=True)
        self.addCleanup(close_server, self.s)
        atexit.unregister(self.s._stop_all_jobs)
        self.image = PILImage.new("RGB", (400, 200), "white")
        for owner, name, value in ((self.s.ImageGrab, "grab", self.image), (self.s, "_dialog", "no"),
                                   (self.s, "_confirm_box", "unavailable"), (self.s, "launch_detached", None),
                                   (self.s.os, "startfile", None)):
            patch = mock.patch.object(owner, name, return_value=value)
            patch.start()
            self.addCleanup(patch.stop)
        self.clipboard = mock.Mock()
        patch = mock.patch.object(self.s, "_clipboard", return_value=self.clipboard)
        patch.start()
        self.addCleanup(patch.stop)

    def test_screenshot_ids_preserve_each_scale_and_origin(self):
        s = self.s
        first = json.loads(call(s.screenshot, max_side=200)[0])
        self.assertEqual(first["scale"], 0.5)
        with mock.patch.object(s, "_virtual_origin", return_value=(-100, 20)):
            second = json.loads(call(s.screenshot, all_screens=True, max_side=100)[0])
        self.assertNotEqual(first["screenshot_id"], second["screenshot_id"])
        self.assertEqual(call(s.mouse_click, x=10, y=20, screenshot_id=first["screenshot_id"])["clicked"], [20, 40])
        self.assertEqual(call(s.mouse_click, x=10, y=20, screenshot_id=second["screenshot_id"])["clicked"], [-60, 100])
        self.gui.click.reset_mock()
        with self.assertRaises(ValueError):
            call(s.mouse_click, x=10, y=20)
        self.gui.click.assert_not_called()

    def test_unknown_expired_and_out_of_bounds_shots_never_click(self):
        s = self.s
        sid = s._remember_shot(0.5, (0, 0), (400, 200))
        for x, y, request_id in ((0, 0, "unknown"), (-1, 0, sid), (200, 0, sid), (0, 100, sid)):
            with self.subTest(x=x, y=y, screenshot_id=request_id), self.assertRaises(ValueError):
                call(s.mouse_click, x=x, y=y, screenshot_id=request_id)
        s.SHOTS[sid]["time"] -= s._SHOT_TTL + 1
        with self.assertRaises(ValueError):
            call(s.mouse_click, x=0, y=0, screenshot_id=sid)
        self.gui.click.assert_not_called()
        self.assertEqual(call(s.mouse_click, x=-10, y=4, from_screenshot=False)["clicked"], [-10, 4])

    def test_shot_cache_is_bounded_and_single_shot_compatibility_is_unambiguous(self):
        s = self.s
        first = s._remember_shot(1.0, (3, 4), (100, 100))
        self.assertEqual(s._shot_coords(2, 3), (5, 7))
        for _ in range(70):
            s._remember_shot(1.0, (0, 0), (100, 100))
        self.assertEqual(len(s.SHOTS), 64)
        self.assertNotIn(first, s.SHOTS)

    def test_moved_resized_or_minimized_window_requires_new_image(self):
        s = self.s
        window = {"hwnd": 42, "title": "test-only", "exe": "fake.exe"}
        rect = (10, 20, 410, 220)
        with mock.patch.object(s, "_find_window", return_value=window), mock.patch.object(s, "_client_rect", return_value=rect):
            shot = json.loads(call(s.screenshot, window="fake", method="screen", max_side=200)[0])
        with mock.patch.object(s, "_client_rect", return_value=rect):
            self.assertEqual(call(s.mouse_click, x=10, y=20, screenshot_id=shot["screenshot_id"])["clicked"], [30, 60])
        self.gui.click.reset_mock()
        for changed in ((11, 20, 411, 220), (10, 20, 510, 220)):
            with mock.patch.object(s, "_client_rect", return_value=changed), self.assertRaises(ValueError):
                call(s.mouse_click, x=10, y=20, screenshot_id=shot["screenshot_id"])
        with mock.patch.object(s, "_client_rect", return_value=rect), \
                mock.patch.object(s._u32, "IsIconic", return_value=True), self.assertRaises(ValueError):
            call(s.mouse_click, x=10, y=20, screenshot_id=shot["screenshot_id"])
        self.gui.click.assert_not_called()

    def test_confirmation_blocks_all_input_clipboard_and_focus(self):
        s = self.s
        s._u32.reset_mock()
        with s._confirmation_session() as allowed:
            self.assertTrue(allowed)
            for tool, args in ((s.mouse_click, {"x": 1, "y": 2, "from_screenshot": False}),
                               (s.mouse_drag, {"x1": 1, "y1": 2, "x2": 3, "y2": 4, "from_screenshot": False}),
                               (s.scroll, {"amount": 1}), (s.type_text, {"text": "test-only", "method": "keys"}),
                               (s.press_keys, {"keys": "enter"}), (s.clipboard_set, {"text": "test-only"}),
                               (s.open_path, {"target": "https://test.invalid"}),
                               (s.screenshot, {"window": "fake", "bring_to_front": True})):
                with self.subTest(tool=tool.__name__), self.assertRaises(ValueError):
                    call(tool, **args)
            # Read-only capture is allowed, but must not activate a window.
            call(s.screenshot)
        self.gui.click.assert_not_called()
        self.gui.moveTo.assert_not_called()
        self.gui.dragTo.assert_not_called()
        self.gui.scroll.assert_not_called()
        self.gui.write.assert_not_called()
        self.clipboard.set.assert_not_called()
        s.os.startfile.assert_not_called()
        s._u32.ShowWindow.assert_not_called()
        s._u32.SetForegroundWindow.assert_not_called()
        s._ui32.SendInput.assert_not_called()
        self.assertEqual(s._active_writes, 0)

    def test_unicode_emits_utf16_surrogates_and_sendinput_failures_are_reported(self):
        s = self.s
        events = []
        def send(count, array, size):
            events.extend((array[i].u.ki.wVk, array[i].u.ki.wScan, array[i].u.ki.dwFlags) for i in range(count))
            return count
        with mock.patch.object(s._ui32, "SendInput", side_effect=send):
            s._type_unicode("Я😀\n", 0)
        self.assertEqual([event[1] for event in events[:6]], [0x42F, 0x42F, 0xD83D, 0xD83D, 0xDE00, 0xDE00])
        self.assertEqual([event[0] for event in events[-2:]], [0x0D, 0x0D])
        with mock.patch.object(s._ui32, "SendInput", return_value=0), self.assertRaises(OSError):
            s._send([(0x0D, 0, 0)])

    def test_paste_uses_shared_clipboard_and_nontext_fallback(self):
        s = self.s
        def paste(text, send, fallback):
            fallback(text)
            return False
        self.clipboard.paste.side_effect = paste
        with mock.patch.object(s, "_type_unicode") as unicode:
            result = call(s.type_text, text="test-only\nline", method="paste")
            unicode.assert_called_once_with("test-only\nline", 0.0)
        self.assertFalse(result["clipboard_restored"])
        call(s.clipboard_set, text="test-only")
        self.clipboard.set.assert_called_once_with("test-only")
        self.clipboard.get.return_value = "test-only"
        self.assertEqual(call(s.clipboard_get)["text"], "test-only")

    def test_open_path_rejects_indirect_executables_uris_and_win32_aliases(self):
        s = self.s
        for suffix in (".exe", ".bat", ".py", ".lnk", ".url", ".scf", ".hta", ".cpl", ".msc", ".reg",
                       ".application", ".appref-ms", ".settingcontent-ms", ".library-ms", ".wsb", ".docm"):
            file = s.WORK / ("blocked" + suffix)
            file.write_bytes(b"test-only")
            with self.subTest(suffix=suffix), self.assertRaises(ValueError):
                call(s.open_path, target=str(file))
        for target in ("shell:AppsFolder", "file:///C:/test", "ms-settings:display", "C:relative.txt", "blocked.bat.", "x.txt:stream"):
            with self.subTest(target=target), self.assertRaises(ValueError):
                call(s.open_path, target=target)
        s.os.startfile.assert_not_called()

    def test_open_path_uses_only_normalized_document_or_http_target(self):
        s = self.s
        document = s.WORK / "document.txt"
        document.write_bytes(b"test-only")
        result = call(s.open_path, target=" document.txt ")
        self.assertEqual(result["opened"], str(document))
        s.os.startfile.assert_called_once_with(str(document))
        s.os.startfile.reset_mock()
        call(s.open_path, target="https://test.invalid/path?q=test-only")
        s.os.startfile.assert_called_once_with("https://test.invalid/path?q=test-only")
        s.launch_detached.assert_not_called()
