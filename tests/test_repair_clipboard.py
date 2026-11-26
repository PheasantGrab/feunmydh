import ctypes
import threading
import unittest
from unittest import mock

import pcbridge_clipboard as C


class Memory:
    """Private ctypes buffers only: no real GlobalAlloc or system clipboard calls."""
    def __init__(self):
        self.next = 1 << 40
        self.blocks, self.owned = {}, set()
        for name, function in (("GlobalAlloc", self.allocate), ("GlobalLock", self.lock),
                               ("GlobalUnlock", lambda handle: False), ("GlobalFree", self.free),
                               ("GlobalSize", lambda handle: ctypes.sizeof(self.blocks[handle]))):
            setattr(self, name, mock.Mock(side_effect=function))

    def store(self, buffer):
        self.next += 1
        self.blocks[self.next] = buffer
        return self.next

    def allocate(self, flags, size):
        return self.store(ctypes.create_string_buffer(size))

    def lock(self, handle):
        return ctypes.addressof(self.blocks[handle])

    def free(self, handle):
        if handle in self.owned:
            raise AssertionError("The caller freed Windows-owned clipboard memory")
        self.blocks.pop(handle)
        return None


class ClipboardAPI:
    def __init__(self, kernel):
        self.kernel = kernel
        self.data, self.sequence = {}, 0
        self.window, self.opened = None, False
        self.threads = []
        functions = (("CreateWindowExW", self.create), ("DestroyWindow", self.destroy),
                     ("OpenClipboard", self.open), ("CloseClipboard", self.close),
                     ("EmptyClipboard", self.empty), ("SetClipboardData", self.set),
                     ("GetClipboardData", lambda fmt: self.data.get(fmt)),
                     ("IsClipboardFormatAvailable", lambda fmt: fmt in self.data),
                     ("EnumClipboardFormats", self.enumerate),
                     ("GetClipboardSequenceNumber", lambda: self.sequence))
        for name, function in functions:
            setattr(self, name, mock.Mock(side_effect=function))

    def create(self, *args):
        self.threads.append(threading.get_ident())
        self.window = (1 << 42) + 7
        return self.window

    def destroy(self, window):
        self.threads.append(threading.get_ident())
        self.window = None
        return True

    def open(self, window):
        self.threads.append(threading.get_ident())
        if not window or window != self.window:
            raise AssertionError("OpenClipboard must use the owned HWND, not NULL")
        self.opened = True
        return True

    def close(self):
        self.opened = False
        return True

    def empty(self):
        for handle in self.data.values():
            if handle in self.kernel.owned:
                self.kernel.owned.remove(handle)
                self.kernel.blocks.pop(handle)
        self.data = {}
        self.sequence += 1
        return True

    def set(self, fmt, handle):
        self.kernel.owned.add(handle)
        self.data[fmt] = handle
        self.sequence += 1
        return handle

    def enumerate(self, fmt):
        return next((value for value in sorted(self.data) if value > fmt), 0)

    def seed(self, text):
        self.empty()
        self.set(13, self.kernel.store(ctypes.create_unicode_buffer(text)))

    def text(self):
        handle = self.data.get(13)
        return ctypes.wstring_at(self.kernel.lock(handle)) if handle else None


class Clipboard(unittest.TestCase):
    def setUp(self):
        self.kernel = Memory()
        self.user = ClipboardAPI(self.kernel)
        self.clip = C.Clipboard(self.user, self.kernel)
        self.user.seed("original текст")
        patch = mock.patch.object(C.time, "sleep")
        patch.start()
        self.addCleanup(patch.stop)

    def assert_closed(self):
        self.assertIsNone(self.clip.owner)
        self.assertIsNone(self.user.window)
        self.assertFalse(self.user.opened)
        self.assertEqual(set(self.user.threads), {threading.get_ident()})

    def test_get_and_set_use_owned_full_width_hwnd_and_transfer_memory_once(self):
        self.assertEqual(self.clip.get(), "original текст")
        self.clip.set("replacement 😀")
        self.assertEqual(self.user.text(), "replacement 😀")
        self.assertEqual(len(self.kernel.blocks), 1)
        self.assertEqual(set(self.kernel.blocks), self.kernel.owned)
        self.kernel.GlobalFree.assert_not_called()
        self.assert_closed()

    def test_allocation_lock_and_unlock_fail_before_emptying_clipboard(self):
        for failure in ("allocate", "lock", "unlock"):
            with self.subTest(failure=failure):
                kernel, user = Memory(), None
                user = ClipboardAPI(kernel)
                user.seed("keep")
                clip = C.Clipboard(user, kernel)
                if failure == "allocate":
                    kernel.GlobalAlloc.side_effect = lambda *args: 0
                elif failure == "lock":
                    kernel.GlobalLock.side_effect = lambda *args: 0
                def error():
                    return 5 if failure == "unlock" else 0
                with mock.patch.object(C, "_last_error", side_effect=error):
                    with self.assertRaises(OSError):
                        clip.set("must not replace")
                self.assertEqual(user.text(), "keep")
                self.assertEqual(len(kernel.blocks), 1)
                user.EmptyClipboard.assert_not_called()
                self.assertIsNone(clip.owner)

    def test_set_failure_frees_untransferred_memory_and_still_closes_owner(self):
        self.user.SetClipboardData.side_effect = lambda *args: 0
        with self.assertRaises(OSError):
            self.clip.set("new")
        self.kernel.GlobalFree.assert_called_once()
        self.assertEqual(self.kernel.blocks, {})
        self.assert_closed()

    def test_busy_open_or_missing_owner_never_allocates_or_changes_data(self):
        for missing in (False, True):
            with self.subTest(missing=missing):
                if missing:
                    self.user.CreateWindowExW.side_effect = lambda *args: 0
                else:
                    self.user.OpenClipboard.side_effect = lambda *args: False
                with self.assertRaises(OSError):
                    self.clip.set("must not change")
                self.kernel.GlobalAlloc.assert_not_called()
                self.assertEqual(self.user.text(), "original текст")
                self.assertIsNone(self.clip.owner)

    def test_null_or_invalid_clipboard_text_is_not_read_out_of_bounds(self):
        handle = self.user.data[13]
        for size in (0, 3, 16 * 1024 * 1024 + 2):
            with mock.patch.object(self.kernel, "GlobalSize", return_value=size):
                with self.assertRaises(OSError):
                    self.clip.get()
        self.kernel.blocks[handle] = ctypes.create_unicode_buffer("abc", 3)  # no terminator
        with self.assertRaises(OSError):
            self.clip.get()
        self.assert_closed()

    def test_paste_restores_unicode_and_prepares_both_handles_before_publish(self):
        paste, unicode = mock.Mock(), mock.Mock()
        def publish(fmt, handle):
            self.assertEqual(self.kernel.GlobalAlloc.call_count, 2)
            return self.user.set(fmt, handle)
        self.user.SetClipboardData.side_effect = publish
        self.assertTrue(self.clip.paste("insert", paste, unicode))
        paste.assert_called_once()
        unicode.assert_not_called()
        self.assertEqual(self.user.text(), "original текст")
        self.assertEqual(set(self.kernel.blocks), self.kernel.owned)
        self.assert_closed()

    def test_image_or_non_unicode_text_uses_input_without_touching_clipboard(self):
        for formats in ({2: 99}, {1: 99}, {13: self.user.data[13], 2: 99}):
            self.user.data = formats
            paste, unicode = mock.Mock(), mock.Mock()
            self.assertTrue(self.clip.paste("insert 😀", paste, unicode))
            paste.assert_not_called()
            unicode.assert_called_once_with("insert 😀")
            self.user.EmptyClipboard.assert_not_called()
            self.kernel.GlobalAlloc.assert_not_called()
        self.assert_closed()

    def test_restore_allocation_failure_leaves_original_untouched(self):
        count = []
        def allocate(*args):
            count.append(True)
            return self.kernel.allocate(*args) if len(count) == 1 else 0
        self.kernel.GlobalAlloc.side_effect = allocate
        with self.assertRaises(OSError):
            self.clip.paste("insert", mock.Mock(), mock.Mock())
        self.assertEqual(self.user.text(), "original текст")
        self.user.EmptyClipboard.assert_not_called()
        self.kernel.GlobalFree.assert_called_once()
        self.assertEqual(len(self.kernel.blocks), 1)
        self.assert_closed()

    def test_publish_failure_restores_previous_and_does_not_send_paste(self):
        count, paste = [], mock.Mock()
        def publish(fmt, handle):
            count.append(True)
            return 0 if len(count) == 1 else self.user.set(fmt, handle)
        self.user.SetClipboardData.side_effect = publish
        with self.assertRaises(OSError):
            self.clip.paste("insert", paste, mock.Mock())
        self.assertEqual(self.user.text(), "original текст")
        paste.assert_not_called()
        self.assertEqual(set(self.kernel.blocks), self.kernel.owned)
        self.kernel.GlobalFree.assert_called_once()
        self.assert_closed()

    def test_input_failure_still_restores_previous_clipboard(self):
        with self.assertRaises(RuntimeError):
            self.clip.paste("insert", mock.Mock(side_effect=RuntimeError("mocked input failure")), mock.Mock())
        self.assertEqual(self.user.text(), "original текст")
        self.assertEqual(set(self.kernel.blocks), self.kernel.owned)
        self.assert_closed()

    def test_sequence_change_is_not_overwritten_by_restore(self):
        self.clip.paste("insert", lambda: self.user.seed("other application"), mock.Mock())
        self.assertEqual(self.user.text(), "other application")
        self.kernel.GlobalFree.assert_called_once()  # unneeded, untransferred restore handle
        self.assertEqual(set(self.kernel.blocks), self.kernel.owned)
        self.assert_closed()

    def test_empty_clipboard_is_restored_to_empty(self):
        self.user.empty()
        self.clip.paste("insert", mock.Mock(), mock.Mock())
        self.assertEqual(self.user.data, {})
        self.assertEqual(self.kernel.blocks, {})
        self.assert_closed()

    def test_format_enumeration_failure_or_cycle_does_not_change_clipboard(self):
        with mock.patch.object(C, "_last_error", return_value=5):
            with self.assertRaises(OSError):
                self.clip.paste("insert", mock.Mock(), mock.Mock())
        with mock.patch.object(self.user, "EnumClipboardFormats", return_value=13):
            with self.assertRaises(OSError):
                self.clip.paste("insert", mock.Mock(), mock.Mock())
        self.assertEqual(self.user.text(), "original текст")
        self.user.EmptyClipboard.assert_not_called()
        self.assert_closed()

    def test_destroy_window_failure_retains_handle_for_cleanup_retry(self):
        self.clip.open()
        owner = self.clip.owner
        with mock.patch.object(self.user, "DestroyWindow", return_value=False):
            with self.assertRaises(OSError):
                self.clip.close()
        self.assertEqual(self.clip.owner, owner)
        close_calls = self.user.CloseClipboard.call_count
        self.clip.close()
        self.assertEqual(self.user.CloseClipboard.call_count, close_calls)
        self.assert_closed()

    def test_busy_open_cleanup_checks_destroy_and_retains_window_on_failure(self):
        with mock.patch.object(self.user, "OpenClipboard", return_value=False), \
                mock.patch.object(self.user, "DestroyWindow", return_value=False):
            with self.assertRaises(OSError):
                self.clip.open()
        self.assertIsNotNone(self.clip.owner)
        self.assertFalse(self.clip._opened)
        self.clip.close()
        self.kernel.GlobalAlloc.assert_not_called()
        self.assert_closed()

    def test_close_clipboard_failure_still_attempts_window_cleanup(self):
        self.clip.open()
        with mock.patch.object(self.user, "CloseClipboard", side_effect=lambda: self.user.close() and False):
            with self.assertRaises(OSError):
                self.clip.close()
        self.assert_closed()
