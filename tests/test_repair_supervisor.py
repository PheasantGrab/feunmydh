import ast
import ctypes
import json
import os
import sys
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

from repair_support import SERVER, load_source, safe_argv, temporary
import pcbridge_runtime as R


class SupervisorCase(unittest.TestCase):
    def setUp(self):
        self.tmp = temporary()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name) / "supervised"
        root.mkdir()
        (root / "config.json").write_text(json.dumps({"secret": "repair-test-" + "x" * 32,
                                                     "port": 0, "panel_port": 0, "ai_check": "off"}), encoding="utf-8")
        self.s = load_source("supervisor", root)
        self.sup = self.s.Supervisor()
        self.sup.notify = mock.Mock()
        self.addCleanup(self.sup.shutdown)

    def fake_run_environment(self, icon):
        sup = self.sup
        entered = threading.Event()
        for child in sup.children:
            child.check = lambda: entered.set()
        sup.image, sup.menu = mock.Mock(), mock.Mock()
        sup.start_panel = lambda: None
        sup.watch_events = sup.animate = lambda: sup.quit.wait()
        sup.hotkeys = lambda: None
        patch = mock.patch.dict(sys.modules, {"pystray": types.SimpleNamespace(Icon=icon)})
        patch.start()
        self.addCleanup(patch.stop)
        return entered


class Lifecycle(SupervisorCase):
    def test_headless_fallback_keeps_supervising_until_stop(self):
        sup = self.sup
        entered = self.fake_run_environment(mock.Mock(side_effect=RuntimeError("no tray")))
        thread = threading.Thread(target=sup.run)
        thread.start()
        try:
            self.assertTrue(entered.wait(3))
            self.assertTrue(thread.is_alive())
            self.assertFalse(sup.quit.is_set())
        finally:
            sup.stop_all()
            thread.join(8)
        self.assertFalse(thread.is_alive())
        self.assertTrue(sup._shutdown_complete)
        self.assertFalse(any(t.is_alive() for t in sup._threads))

    def test_tray_run_exception_always_cleans_up(self):
        sup = self.sup
        icon = types.SimpleNamespace(run=mock.Mock(side_effect=RuntimeError("tray failure")), stop=mock.Mock())
        self.fake_run_environment(lambda *_, **__: icon)
        sup.panel = types.SimpleNamespace(stop=mock.Mock())
        panel = sup.panel
        for child in sup.children:
            child.stop = mock.Mock()
        with self.assertRaises(RuntimeError):
            sup.run()
        self.assertTrue(sup.quit.is_set())
        for child in sup.children:
            child.stop.assert_called_once()
        panel.stop.assert_called_once()
        self.assertTrue(sup._shutdown_complete)
        self.assertFalse(any(t.is_alive() for t in sup._threads))

    def test_worker_start_failure_cleans_panel_and_children(self):
        sup = self.sup
        self.fake_run_environment(mock.Mock())
        panel = types.SimpleNamespace(stop=mock.Mock())
        sup.panel = panel
        with mock.patch.object(threading.Thread, "start", side_effect=RuntimeError("start failure")):
            with self.assertRaises(RuntimeError):
                sup.run()
        panel.stop.assert_called_once()
        self.assertTrue(sup._shutdown_complete)

    def test_loop_exception_runs_finally_cleanup(self):
        sup = self.sup
        for child in sup.children:
            child.check, child.stop = mock.Mock(), mock.Mock()
        with mock.patch.object(sup, "save_state", side_effect=RuntimeError("state failure")):
            with self.assertRaises(RuntimeError):
                sup.loop()
        for child in sup.children:
            child.stop.assert_called_once()

    def test_one_cleanup_error_does_not_skip_other_resources_and_is_retryable(self):
        sup = self.sup
        panel = types.SimpleNamespace(stop=mock.Mock())
        sup.panel = panel
        sup.log = mock.Mock()
        for child in sup.children:
            child.stop = mock.Mock()
        sup.server.stop.side_effect = RuntimeError("PRIVATE_EXCEPTION")
        sup.shutdown()
        self.assertFalse(sup._shutdown_complete)
        sup.ngrok.stop.assert_called_once()
        sup.llm.stop.assert_called_once()
        panel.stop.assert_called_once()
        self.assertNotIn("PRIVATE_EXCEPTION", str(sup.log.call_args_list))
        sup.server.stop.side_effect = None
        sup.shutdown()
        self.assertTrue(sup._shutdown_complete)

    def test_restart_is_queued_and_shutdown_prevents_late_restarts(self):
        sup = self.sup
        for child in sup.children:
            child.stop = mock.Mock()
        sup.restart_bridge()
        first = sup._restart_at
        sup.restart_bridge()
        self.assertGreaterEqual(sup._restart_at, first)
        sup._restart_now()
        self.assertTrue(sup._wake.is_set())
        for child in sup.children:
            child.stop.assert_not_called()
        sup.shutdown()
        sup._restart_now()
        sup.restart_bridge()
        sup._apply_restart()
        self.assertIsNone(sup._restart_at)
        for child in sup.children:
            child.stop.assert_called_once()

    def test_shutdown_during_start_does_not_lose_the_new_owned_process(self):
        sup, s = self.sup, self.s
        argv = safe_argv(Path(self.tmp.name), "import time\ntime.sleep(60)\n")
        sup.server.cmd = lambda: (argv, s.LOGS / "stub.log", None)
        created, release, processes = threading.Event(), threading.Event(), []
        def spawn(*args, **kwargs):
            proc = R.spawn_owned(*args, **kwargs)
            processes.append(proc)
            self.addCleanup(R.stop_owned, proc)
            created.set()
            release.wait(5)
            return proc
        errors = []
        def start():
            try:
                sup.server.start()
            except Exception as exc:
                errors.append(exc)
        with mock.patch.object(s, "spawn_owned", side_effect=spawn):
            starter = threading.Thread(target=start)
            stopper = threading.Thread(target=sup.shutdown)
            starter.start()
            try:
                self.assertTrue(created.wait(3))
                stopper.start()
                self.assertTrue(sup.quit.wait(3))
                self.assertTrue(stopper.is_alive())
            finally:
                release.set()
                starter.join(8)
                if stopper.ident is not None:
                    stopper.join(8)
        self.assertEqual(errors, [])
        self.assertFalse(starter.is_alive() or stopper.is_alive())
        self.assertTrue(processes[0]._pcbridge_stopped)
        self.assertTrue(processes[0].stdout.closed)
        self.assertIsNone(sup.server.proc)
        self.assertTrue(sup._shutdown_complete)

    def test_main_releases_mutex_even_when_constructor_fails(self):
        tree = ast.parse((SERVER / "supervisor.py").read_text(encoding="utf-8-sig"))
        main = next(node for node in tree.body if isinstance(node, ast.If) and "__name__" in ast.unparse(node.test))
        release = mock.Mock()
        def construct():
            raise RuntimeError("constructor failure")
        scope = {"single_instance": lambda: True, "Supervisor": construct, "release_instance": release, "sys": sys}
        with self.assertRaises(RuntimeError):
            exec(compile(ast.Module(body=main.body, type_ignores=[]), "supervisor-main-test", "exec"), scope)
        release.assert_called_once()


class Ngrok(SupervisorCase):
    def test_fast_exit_drains_final_permanent_error(self):
        sup, s = self.sup, self.s
        sup.server.status = "ok"
        argv = safe_argv(Path(self.tmp.name), "print('authentication failed ERR_NGROK_4018',flush=True)\n")
        sup.ngrok.cmd = lambda: (argv, s.LOGS / "ngrok.log", None)
        sup.ngrok.start()
        self.assertEqual(sup.ngrok.proc.wait(5), 0)
        sup.ngrok.check()
        self.assertEqual(sup.ngrok.error, "ERR_NGROK_4018")
        self.assertEqual(sup.ngrok.status, "error")
        self.assertGreater(sup.ngrok.next_try - time.time(), 590)
        self.assertIsNone(sup.ngrok.proc)

    def test_old_disk_log_cannot_supply_current_url(self):
        sup, s = self.sup, self.s
        sup.server.status = "ok"
        (s.LOGS / "ngrok.log").write_text('msg="started tunnel" url=https://old.example\n', encoding="utf-8")
        argv = safe_argv(Path(self.tmp.name), "import time\nprint('starting',flush=True)\ntime.sleep(60)\n")
        sup.ngrok.cmd = lambda: (argv, s.LOGS / "ngrok.log", None)
        sup.ngrok.probe = mock.Mock()
        sup.ngrok.start()
        sup.ngrok.check()
        self.assertEqual(sup.ngrok.url, "")
        sup.ngrok.probe.assert_not_called()

    def test_url_diagnostics_survive_a_large_current_output_tail(self):
        sup, s = self.sup, self.s
        sup.server.status = "ok"
        argv = safe_argv(Path(self.tmp.name), "import time\nprint('msg=\"started tunnel\" url=https://repair.example',flush=True)\n"
                         "print('x'*300000,flush=True)\nprint('READY',flush=True)\ntime.sleep(60)\n")
        sup.ngrok.cmd = lambda: (argv, s.LOGS / "ngrok.log", None)
        sup.ngrok.probe = mock.Mock()
        sup.ngrok.start()
        deadline = time.monotonic() + 5
        while "READY" not in sup.ngrok.output.snapshot() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertNotIn("started tunnel", sup.ngrok.output.snapshot())
        sup.ngrok.check()
        self.assertEqual(sup.ngrok.url, "https://repair.example")
        self.assertEqual(sup.ngrok.status, "ok")
        sup.ngrok.probe.assert_called_once()


@unittest.skipUnless(os.name == "nt", "Win32 signatures and failure handling (mocked APIs)")
class Win32(SupervisorCase):
    def test_native_signatures_preserve_handle_width(self):
        kernel, user = self.s._win32()
        self.assertEqual(kernel.CreateMutexW.restype, ctypes.c_void_p)
        self.assertEqual(kernel.CloseHandle.argtypes, [ctypes.c_void_p])
        self.assertEqual(user.GetMessageW.restype, ctypes.c_int)
        self.assertIsNotNone(user.PostThreadMessageW.argtypes)

    def test_mutex_creation_duplicate_and_close_failures_are_distinct(self):
        s = self.s
        kernel = types.SimpleNamespace(CreateMutexW=mock.Mock(return_value=1 << 40), CloseHandle=mock.Mock(return_value=True))
        with mock.patch.object(s, "_win32", return_value=(kernel, None)), mock.patch.object(ctypes, "get_last_error", return_value=0):
            self.assertTrue(s.single_instance())
            self.assertEqual(s._MUTEX, 1 << 40)
            s.release_instance()
            self.assertIsNone(s._MUTEX)
        with mock.patch.object(s, "_win32", return_value=(kernel, None)), mock.patch.object(ctypes, "get_last_error", return_value=183):
            self.assertFalse(s.single_instance())
            self.assertIsNone(s._MUTEX)
        kernel.CreateMutexW.return_value = 0
        with mock.patch.object(s, "_win32", return_value=(kernel, None)), mock.patch.object(ctypes, "get_last_error", return_value=5):
            with self.assertRaises(OSError):
                s.single_instance()
        s._MUTEX = 1 << 40
        kernel.CloseHandle.return_value = False
        try:
            with mock.patch.object(s, "_win32", return_value=(kernel, None)), mock.patch.object(ctypes, "get_last_error", return_value=5):
                with self.assertRaises(OSError):
                    s.release_instance()
                self.assertEqual(s._MUTEX, 1 << 40)
        finally:
            s._MUTEX = None

    def test_hotkey_queue_is_created_first_and_partial_registration_is_freed(self):
        sup, s = self.sup, self.s
        def peek(*_):
            self.assertIsNone(sup._hk_tid)
            return False  # Empty queue, not a Win32 error.
        kernel = types.SimpleNamespace(GetCurrentThreadId=lambda: 123)
        user = types.SimpleNamespace(PeekMessageW=peek, RegisterHotKey=mock.Mock(side_effect=[True, False]),
                                     GetMessageW=mock.Mock(return_value=-1), UnregisterHotKey=mock.Mock(return_value=True))
        with mock.patch.object(s, "_win32", return_value=(kernel, user)):
            sup.hotkeys()
        user.UnregisterHotKey.assert_called_once_with(None, 1)
        self.assertIsNone(sup._hk_tid)

    def test_hotkey_stop_failure_never_prevents_owned_process_cleanup(self):
        sup, s = self.sup, self.s
        sup._hk_tid = 123
        for child in sup.children:
            child.stop = mock.Mock()
        sup.log = mock.Mock()
        try:
            with mock.patch.object(s, "_win32", side_effect=OSError("PRIVATE_EXCEPTION")):
                sup.shutdown()
            self.assertFalse(sup._shutdown_complete)
            self.assertNotIn("PRIVATE_EXCEPTION", str(sup.log.call_args_list))
        finally:
            sup._hk_tid = None
        for child in sup.children:
            child.stop.assert_called_once()
        sup.shutdown()
        self.assertTrue(sup._shutdown_complete)

    def test_one_hotkey_unregister_exception_does_not_skip_the_other_or_thread_id(self):
        sup, s = self.sup, self.s
        kernel = types.SimpleNamespace(GetCurrentThreadId=lambda: 123)
        user = types.SimpleNamespace(PeekMessageW=mock.Mock(return_value=False), RegisterHotKey=mock.Mock(return_value=True),
                                     GetMessageW=mock.Mock(return_value=0),
                                     UnregisterHotKey=mock.Mock(side_effect=[OSError("PRIVATE_EXCEPTION"), True]))
        sup.log = mock.Mock()
        with mock.patch.object(s, "_win32", return_value=(kernel, user)):
            sup.hotkeys()
        self.assertEqual(user.UnregisterHotKey.call_count, 2)
        self.assertIsNone(sup._hk_tid)
        self.assertNotIn("PRIVATE_EXCEPTION", str(sup.log.call_args_list))
