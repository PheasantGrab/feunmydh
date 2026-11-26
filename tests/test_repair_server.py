import atexit
import os
import subprocess
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

import anyio

from repair_support import call, close_server, load_server, safe_argv, temporary
import pcbridge_runtime as R


class ServerCase(unittest.TestCase):
    def setUp(self):
        self.tmp = temporary()
        self.addCleanup(self.tmp.cleanup)
        self.s = load_server(self.tmp.name)
        self.addCleanup(close_server, self.s)
        atexit.unregister(self.s._stop_all_jobs)
        for name, value in (("_dialog", "no"), ("_confirm_box", "unavailable"), ("launch_detached", None)):
            patch = mock.patch.object(self.s, name, return_value=value)
            patch.start()
            self.addCleanup(patch.stop)


class Approvals(ServerCase):
    def test_regex_absence_and_unknown_modes_are_not_authorization(self):
        s = self.s
        for value in ("off", "typo", "allow_all"):
            other = load_server(Path(self.tmp.name) / value, dangerous_commands=value)
            try:
                self.assertEqual(other.DANGER_MODE, "ask")
            finally:
                close_server(other)
                atexit.unregister(other._stop_all_jobs)
        self.assertEqual(s.danger_reasons("cargo test"), [])
        self.assertFalse(s.check_command("cargo test", str(s.WORK))["ran"])

    def test_explicit_modes_and_instructions_match_config(self):
        for index, (value, expected) in enumerate((("ask", "ask"), ("block", "block"),
                                                    ("critical", "critical"), ("allow", "critical"), (" ALLOW ", "critical"))):
            with self.subTest(value=value):
                other = load_server(Path(self.tmp.name) / str(index), dangerous_commands=value)
                try:
                    self.assertEqual(other.DANGER_MODE, expected)
                    self.assertEqual(call(other.server_info)["dangerous_commands"], expected)
                    self.assertIn("dangerous_commands = " + expected, other.INSTRUCTIONS)
                    if expected == "critical":
                        self.assertIn("without any local confirmation, including critical actions", other.INSTRUCTIONS)
                        self.assertNotIn("every arbitrary command requires local approval", other.INSTRUCTIONS)
                    elif expected == "block":
                        self.assertIn("disabled", other.INSTRUCTIONS)
                    else:
                        self.assertIn("exact command", other.INSTRUCTIONS)
                finally:
                    close_server(other)
                    atexit.unregister(other._stop_all_jobs)

    def test_full_access_runs_everything_without_dialogs(self):
        s = self.s
        with mock.patch.object(s, "DANGER_MODE", "critical"), \
                mock.patch.object(s, "_ask_user", return_value="no") as ask:
            for command in ("cargo test", "python missing.py", "git reset --hard", "x" * 20001,
                            "Format-Volume -DriveLetter D", "shutdown /s /t 0", "Restart-Computer",
                            "Remove-Item C:\\Windows -Recurse -Force", "Remove-Item -Recurse -Force ."):
                self.assertIsNone(s.check_command(command, str(s.WORK)), command)
            ask.assert_not_called()

    def test_block_never_uses_confirmation_or_cached_grants(self):
        s = self.s
        with mock.patch.object(s, "DANGER_MODE", "block"), mock.patch.object(s, "_ask_user") as ask:
            result = s.check_command("cargo test", str(s.WORK))
        self.assertFalse(result["ran"])
        self.assertEqual(result["user_answer"], "block")
        ask.assert_not_called()

    def test_allow_logging_does_not_expose_command_or_claim_a_dialog_answer(self):
        s = self.s
        command = "Write-Output 'private-allow-command-marker'"
        with mock.patch.object(s, "DANGER_MODE", "critical"), mock.patch.object(s.log, "info") as log, \
                mock.patch.object(s, "act") as activity:
            self.assertIsNone(s.check_command(command, str(s.WORK)))
        self.assertTrue(log.called)
        self.assertIn("mode=critical", str(log.call_args_list))
        self.assertNotIn(command, str(log.call_args_list) + str(activity.call_args_list))
        self.assertNotIn("ответ пользователя", str(activity.call_args_list))

    def test_allow_shell_dispatches_foreground_and_background_without_dialogs(self):
        s = self.s
        with mock.patch.object(s, "DANGER_MODE", "critical"), \
                mock.patch.object(s, "arun", new=mock.AsyncMock(return_value={"exit_code": 0})) as run, \
                mock.patch.object(s, "start_job", return_value={"job_id": "mock-only"}) as job:
            self.assertEqual(call(s.run_command, command="Write-Output 'mock-only'")["exit_code"], 0)
            self.assertEqual(call(s.run_command, command="Write-Output 'mock-only'", background=True)["job_id"], "mock-only")
        self.assertEqual(run.await_count, 1)
        self.assertEqual(job.call_count, 1)
        s._dialog.assert_not_called()
        s._confirm_box.assert_not_called()

    def test_allow_does_not_bypass_pause_read_only_or_pending_confirmation(self):
        s = self.s
        with mock.patch.object(s, "DANGER_MODE", "allow"), mock.patch.object(s, "arun") as run:
            for guard, message in (("is_paused", "PAUSED"), ("is_read_only", "READ-ONLY")):
                with mock.patch.object(s, guard, return_value=True):
                    with self.assertRaisesRegex(ValueError, message):
                        call(s.run_command, command="Write-Output 'mock-only'")
            with s._confirmation_session() as allowed:
                self.assertTrue(allowed)
                with self.assertRaisesRegex(ValueError, "confirmation is open"):
                    call(s.run_command, command="Write-Output 'mock-only'")
            run.assert_not_called()
        self.assertEqual(s._active_writes, 0)
        self.assertFalse(s._confirm_pending.is_set())

    def test_allow_does_not_bypass_cwd_or_service_file_guards(self):
        s = self.s
        outside = Path(self.tmp.name) / "outside"
        outside.mkdir()
        config = s.ROOT / "config.json"
        before = config.read_bytes()
        with mock.patch.object(s, "DANGER_MODE", "allow"), mock.patch.object(s, "arun") as run:
            with self.assertRaises(ValueError):
                call(s.run_command, command="Write-Output 'mock-only'", cwd=str(outside))
            with mock.patch.object(s, "FULL_DISK", True):
                with self.assertRaises(ValueError):
                    call(s.run_command, command="Write-Output 'mock-only'", cwd=str(s.ROOT / "server"))
                with self.assertRaises(ValueError):
                    call(s.write_text_file, path=str(config), content="must not write")
            run.assert_not_called()
        self.assertEqual(config.read_bytes(), before)

    def test_allow_does_not_enable_disabled_command_or_editor_modules(self):
        other = load_server(Path(self.tmp.name) / "disabled", dangerous_commands="allow", enable_shell=False)
        try:
            self.assertEqual(other.DANGER_MODE, "critical")
            self.assertIsNone(call(other.server_info)["dangerous_commands"])
            for name in ("run_command", "blender_run_python", "godot_run_script", "unreal_run_python", "unity_call_tool"):
                self.assertFalse(hasattr(other, name), name)
        finally:
            close_server(other)
            atexit.unregister(other._stop_all_jobs)

    def test_allow_does_not_bypass_http_or_websocket_token_auth(self):
        s = self.s
        with mock.patch.object(s, "DANGER_MODE", "allow"), mock.patch.object(s, "note_client"):
            for kind in ("http", "websocket"):
                for authorized in (False, True):
                    with self.subTest(kind=kind, authorized=authorized):
                        application, receive, send = mock.AsyncMock(), mock.AsyncMock(), mock.AsyncMock()
                        token = s.SECRET if authorized else "wrong-test-token"
                        scope = {"type": kind, "method": "POST", "path": "/mcp", "query_string": b"",
                                 "client": ("127.0.0.1", 12345), "headers": [(b"authorization", ("Bearer " + token).encode())]}
                        anyio.run(lambda: s.TokenAuth(application, s.SECRET)(scope, receive, send))
                        if authorized:
                            application.assert_awaited_once_with(scope, receive, send)
                        else:
                            application.assert_not_awaited()
                            message = send.await_args_list[0].args[0]
                            self.assertEqual(message.get("status") if kind == "http" else message.get("code"),
                                             401 if kind == "http" else 1008)

    def test_legacy_grants_are_preserved_but_unused(self):
        s = self.s
        legacy = s.ROOT / "always_allow.json"
        raw = b'{"keys":["old-broad-grant"],"version":1}'
        legacy.write_bytes(raw)
        self.assertFalse(s.check_command("cargo test", str(s.WORK))["ran"])
        self.assertEqual(legacy.read_bytes(), raw)
        self.assertFalse(s.ALWAYS_FILE.exists())

    def test_exact_approval_covers_text_cwd_and_script_bytes(self):
        s = self.s
        script = s.WORK / "task.py"
        script.write_bytes(b"print('first')\n")
        command = "python task.py --one"
        with mock.patch.object(s, "_dialog", return_value="always") as dialog:
            self.assertIsNone(s.check_command(command, str(s.WORK)))
            self.assertIsNone(s.check_command(command, str(s.WORK)))
            self.assertEqual(dialog.call_count, 1)
        with mock.patch.object(s, "_dialog", return_value="no") as dialog:
            self.assertFalse(s.check_command(command + " --two", str(s.WORK))["ran"])
            sub = s.WORK / "sub"
            sub.mkdir()
            (sub / "task.py").write_bytes(script.read_bytes())
            self.assertFalse(s.check_command(command, str(sub))["ran"])
            script.write_bytes(b"print('changed')\n")
            self.assertFalse(s.check_command(command, str(s.WORK))["ran"])
            self.assertEqual(dialog.call_count, 3)

    def test_unavailable_scripts_never_create_cached_grants(self):
        s = self.s
        large = s.WORK / "large.py"
        large.write_bytes(b"#" * 1_000_001)
        for command in ("python missing.py", "python large.py"):
            self.assertIsNone(s._similar_key(command, [], str(s.WORK)))
            with mock.patch.object(s, "_dialog", return_value="always") as dialog:
                self.assertIsNone(s.check_command(command, str(s.WORK)))
                self.assertFalse(dialog.call_args.args[-1])
            self.assertFalse(s.ALWAYS_FILE.exists())
        with mock.patch.object(Path, "open", side_effect=PermissionError("test-only")):
            self.assertIsNone(s._similar_key("python large.py", [], str(s.WORK)))

    def test_change_during_confirmation_fails_closed(self):
        s = self.s
        script = s.WORK / "task.py"
        script.write_text("print('first')\n", encoding="utf-8")
        def confirm(*_):
            script.write_text("print('second')\n", encoding="utf-8")
            return "yes"
        with mock.patch.object(s, "_dialog", side_effect=confirm):
            result = s.check_command("python task.py", str(s.WORK))
        self.assertFalse(result["ran"])
        self.assertEqual(result["user_answer"], "changed")
        self.assertIn("new confirmation", result["error"])

    def test_unknown_answer_and_truncated_fallback_are_denied(self):
        s = self.s
        with mock.patch.object(s, "_dialog", return_value="unexpected"):
            self.assertFalse(s.check_command("cargo test", str(s.WORK))["ran"])
        with mock.patch.object(s, "_dialog", return_value=None), mock.patch.object(s, "_confirm_box") as fallback:
            self.assertFalse(s.check_command("x" * 1600, str(s.WORK))["ran"])
            fallback.assert_not_called()
        for text in ("x" * 20001, "hidden\0command"):
            self.assertFalse(s.check_command(text, str(s.WORK))["ran"])

    def test_critical_actions_never_cache_an_always_answer(self):
        s = self.s
        with mock.patch.object(s, "_dialog", return_value="always") as dialog:
            self.assertIsNone(s.check_command("Format-Volume -DriveLetter D", str(s.WORK)))
            self.assertFalse(dialog.call_args.args[-1])
        self.assertFalse(s.ALWAYS_FILE.exists())

    def test_confirmation_blocks_writes_and_focus_without_input(self):
        s = self.s
        with s._confirmation_session() as allowed:
            self.assertTrue(allowed)
            with self.assertRaises(ValueError):
                call(s.write_text_file, path="blocked.txt", content="not written")
            with self.assertRaises(ValueError):
                s._before_tool("screenshot", {"bring_to_front": True})
        self.assertFalse((s.WORK / "blocked.txt").exists())
        self.assertEqual(s._active_writes, 0)
        self.assertFalse(s._confirm_pending.is_set())

    def test_confirmation_waits_for_other_mutations(self):
        s = self.s
        entered, release = threading.Event(), threading.Event()
        def clipboard_set(text):
            entered.set()
            release.wait(5)
        thread = threading.Thread(target=lambda: s._guarded(clipboard_set)("fake input"))
        thread.start()
        try:
            self.assertTrue(entered.wait(2))
            result = call(s.run_command, command="cargo test")
            self.assertEqual(result["user_answer"], "busy")
            s._dialog.assert_not_called()
        finally:
            release.set()
            thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(s._active_writes, 0)

    def test_running_owned_job_prevents_confirmation(self):
        s = self.s
        job = s.start_job(safe_argv(s.WORK, "import time\ntime.sleep(60)\n"))
        self.assertEqual(call(s.run_command, command="cargo test")["user_answer"], "busy")
        s._dialog.assert_not_called()
        call(s.job_stop, job_id=job["job_id"])


class Files(ServerCase):
    def test_atomic_replace_failure_keeps_original_and_removes_own_temp(self):
        s = self.s
        target = s.WORK / "original.txt"
        target.write_bytes(b"original")
        with mock.patch.object(s.os, "replace", side_effect=PermissionError("test-only")):
            with self.assertRaises(PermissionError):
                s.atomic_write(target, b"replacement")
        self.assertEqual(target.read_bytes(), b"original")
        self.assertEqual(list(s.WORK.glob(".*.tmp")), [])

    def test_atomic_temp_collision_never_truncates_or_deletes_unowned_file(self):
        s = self.s
        target = s.WORK / "target.txt"
        target.write_bytes(b"original")
        conflict = s.WORK / ".target.txt.fixed.tmp"
        conflict.write_bytes(b"belongs to another call")
        with mock.patch.object(s.uuid, "uuid4", return_value=types.SimpleNamespace(hex="fixed")):
            with self.assertRaises(FileExistsError):
                s.atomic_write(target, b"replacement")
        self.assertEqual(target.read_bytes(), b"original")
        self.assertEqual(conflict.read_bytes(), b"belongs to another call")

    def test_service_paths_and_recursive_ancestors_are_protected(self):
        s = self.s
        with mock.patch.object(s, "FULL_DISK", True):
            for relative in ("config.json", "TOKEN.txt", "always_allow.json", "always_allow_v2.json", "server/x.py",
                             "logs/x", "history/x", ".unity-backups/x", "backups/x", "START.bat"):
                with self.assertRaises(ValueError, msg=relative):
                    s.P(str(s.ROOT / relative))
            for tool, arguments in ((s.delete_path, {"path": self.tmp.name, "permanent": True}),
                                    (s.copy_path, {"source": self.tmp.name, "destination": str(s.WORK / "copy")}),
                                    (s.make_zip, {"source": self.tmp.name, "zip_path": str(s.WORK / "copy.zip")})):
                with self.assertRaises(ValueError):
                    call(tool, **arguments)
        self.assertTrue((s.ROOT / "config.json").is_file())

    @unittest.skipUnless(os.name == "nt", "Win32 path aliases")
    def test_win32_ambiguous_paths_and_hardlink_aliases_are_rejected(self):
        s = self.s
        for path in ("C:relative.txt", "\\\\?\\C:\\hidden", "\\\\.\\NUL", "x.txt:stream", "START.bat.", "NUL.txt", "COM¹", "x\0y"):
            with self.assertRaises(ValueError, msg=path):
                s.P(path)
        alias = s.WORK / "linked-config.txt"
        os.link(s.ROOT / "config.json", alias)
        with self.assertRaises(ValueError):
            s.P(str(alias))

    @unittest.skipUnless(os.name == "nt", "Win32 reparse points on Python 3.11")
    def test_reparse_detection_does_not_depend_on_path_is_junction(self):
        path = self.s.WORK / "ordinary-dir"
        path.mkdir()
        with mock.patch.object(self.s.os, "lstat", return_value=types.SimpleNamespace(st_file_attributes=0x400, st_mode=0o040755)):
            self.assertTrue(self.s._is_link(path))
            with self.assertRaises(ValueError):
                self.s._no_service_tree(self.s.WORK)

    def test_service_symlinks_are_filtered_and_recursive_copy_is_denied(self):
        s = self.s
        alias = s.WORK / "alias.txt"
        try:
            alias.symlink_to(s.ROOT / "config.json")
        except OSError as exc:
            self.skipTest(f"symlink creation unavailable: {type(exc).__name__}")
        with mock.patch.object(s, "FULL_DISK", True):
            self.assertNotIn(alias, list(s.walk(s.WORK, include_ignored=True)))
            with self.assertRaises(ValueError):
                call(s.copy_path, source=str(s.WORK), destination=str(Path(self.tmp.name) / "copy"))

    def test_undo_validates_all_targets_before_any_change(self):
        s = self.s
        good = s.WORK / "good.txt"
        good.write_bytes(b"keep")
        entry = {"op": "write", "snaps": [{"path": str(good), "state": "absent"},
                                           {"path": str(s.ROOT / "config.json"), "state": "absent"}]}
        with mock.patch.object(s, "FULL_DISK", True):
            with self.assertRaises(ValueError):
                s._restore(entry)
        self.assertEqual(good.read_bytes(), b"keep")

    def test_undo_rejects_traversal_and_links_in_backup_store(self):
        s = self.s
        for name in ("../config.json", "..", "x/y", "x\\y", "x:stream"):
            with self.assertRaises(ValueError):
                s._blob_path(name)
        s.HIST_BLOBS.mkdir(parents=True)
        alias = s.HIST_BLOBS / "alias"
        try:
            alias.symlink_to(s.ROOT / "config.json")
        except OSError as exc:
            self.skipTest(f"symlink creation unavailable: {type(exc).__name__}")
        with self.assertRaises(ValueError):
            s._blob_path("alias")

    def test_undo_tree_cannot_restore_links_to_service_files(self):
        s = self.s
        s.HIST_BLOBS.mkdir(parents=True)
        blob = s.HIST_BLOBS / "tree"
        blob.mkdir()
        try:
            (blob / "alias.txt").symlink_to(s.ROOT / "config.json")
        except OSError as exc:
            self.skipTest(f"symlink creation unavailable: {type(exc).__name__}")
        target = s.WORK / "target"
        target.mkdir()
        (target / "keep.txt").write_bytes(b"keep")
        entry = {"op": "delete", "snaps": [{"path": str(target), "state": "tree", "blob": "tree"}]}
        with mock.patch.object(s, "FULL_DISK", True):
            with self.assertRaises(ValueError):
                s._restore(entry)
        self.assertEqual((target / "keep.txt").read_bytes(), b"keep")


class Git(ServerCase):
    def test_hardened_read_command_uses_owned_runner_and_sanitized_environment(self):
        s = self.s
        injected = {"GIT_EXTERNAL_DIFF": "PRIVATE_COMMAND", "GIT_CONFIG_PARAMETERS": "PRIVATE_COMMAND",
                    "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.fsmonitor", "GIT_CONFIG_VALUE_0": "PRIVATE_COMMAND",
                    "GIT_CONFIG": "PRIVATE_PATH", "GIT_DIR": "PRIVATE_PATH", "GIT_WORK_TREE": "PRIVATE_PATH"}
        result = subprocess.CompletedProcess([], 0, b"safe output", b"")
        with mock.patch.dict(os.environ, injected), mock.patch.object(s, "GIT", "fake-git"), \
                mock.patch.object(s, "run_owned", return_value=result) as run:
            self.assertEqual(s._git(["status", "--short"]), "safe output")
        command = run.call_args.args[0]
        for option in ("--no-pager", "core.fsmonitor=false", "core.hooksPath=" + os.devnull,
                       "diff.submodule=short", "submodule.recurse=false"):
            self.assertIn(option, command)
        kwargs = run.call_args.kwargs
        self.assertEqual(kwargs["cwd"], str(s.WORK))
        self.assertEqual(kwargs["timeout"], 60)
        self.assertFalse(kwargs["keep_tail"])
        self.assertEqual(kwargs["env"]["GIT_OPTIONAL_LOCKS"], "0")
        self.assertEqual(kwargs["env"]["GIT_CONFIG_NOSYSTEM"], "1")
        self.assertEqual(kwargs["env"]["GIT_CONFIG_GLOBAL"], os.devnull)
        self.assertTrue(all(key not in kwargs["env"] for key in injected))

    def test_diff_log_and_show_disable_external_diff_and_textconv(self):
        s = self.s
        with mock.patch.object(s, "_git", return_value="(no output)") as git:
            for tool, args in ((s.git_diff, {"path": "file.txt", "ref": "HEAD"}),
                               (s.git_log, {"path": "file.txt", "ref": "HEAD"}),
                               (s.git_show, {"ref": "HEAD"}), (s.git_show, {"ref": "HEAD", "path": "file.txt"})):
                with self.subTest(tool=tool.__name__, args=args):
                    call(tool, **args)
                    command = git.call_args.args[0]
                    self.assertIn("--no-ext-diff", command)
                    self.assertIn("--no-textconv", command)
                    if tool is not s.git_show:
                        self.assertEqual(command[-2:], ["--", str(s.WORK / "file.txt")])

    def test_git_ref_options_and_protected_path_are_rejected_before_runner(self):
        s = self.s
        with mock.patch.object(s, "run_owned") as run:
            for ref in ("--output=hidden", "-R", "HEAD;bad", "HEAD\n--bad"):
                with self.subTest(ref=ref), self.assertRaises(ValueError):
                    call(s.git_show, ref=ref)
            with mock.patch.object(s, "FULL_DISK", True), self.assertRaises(ValueError):
                call(s.git_show, path=str(s.ROOT / "config.json"))
            run.assert_not_called()

    def test_git_timeout_and_capture_limits_are_bounded(self):
        s = self.s
        with mock.patch.object(s, "GIT", "fake-git"), mock.patch.object(s, "run_owned", side_effect=subprocess.TimeoutExpired("hidden", 60)):
            with self.assertRaisesRegex(ValueError, "60 s"):
                s._git(["status"])
        with mock.patch.object(s, "GIT", "fake-git"), \
                mock.patch.object(s, "run_owned", return_value=subprocess.CompletedProcess([], 0, b"x" * 100, b"")) as run:
            output = s._git(["show", "HEAD"], max_chars=20)
            self.assertIn("truncated", output)
            self.assertEqual(run.call_args.kwargs["limit"], 4001)
            s._git(["show", "HEAD"], max_chars=10_000_000)
            self.assertEqual(run.call_args.kwargs["limit"], 1024 * 1024)

    def test_read_only_mode_keeps_git_reads_without_shell_approval(self):
        s = self.s
        with mock.patch.object(s, "is_read_only", return_value=True), mock.patch.object(s, "_git", return_value="test-only"):
            self.assertIn("test-only", call(s.git_status))
            call(s.git_diff, staged=True)
            call(s.git_log)
            call(s.git_show)
        s._dialog.assert_not_called()


class Processes(ServerCase):
    def test_background_cleanup_preserves_a_replacement_at_an_owned_helper_path(self):
        s = self.s
        helper = s.WORK / "helper.py"
        helper.write_bytes(b"owned helper")
        result = s.start_job(safe_argv(s.WORK, "import time\ntime.sleep(60)\n"), cleanup_paths=(helper,))
        job = s.JOBS[result["job_id"]]
        helper.rename(s.WORK / "original-helper.py")
        helper.write_bytes(b"foreign replacement")
        s._stop_all_jobs()
        self.assertFalse(job["watcher"].is_alive())
        self.assertTrue(helper.exists(), "background cleanup deleted a file it did not create")
        self.assertEqual(helper.read_bytes(), b"foreign replacement")

    def test_background_cleanup_never_follows_a_replaced_parent_directory(self):
        s = self.s
        parent = s.WORK / "helpers"
        parent.mkdir()
        helper = parent / "helper.py"
        helper.write_bytes(b"owned helper")
        outside = s.WORK / "foreign-directory"
        outside.mkdir()
        foreign = outside / helper.name
        foreign.write_bytes(b"foreign file")
        result = s.start_job(safe_argv(s.WORK, "import time\ntime.sleep(60)\n"), cleanup_paths=(helper,))
        job = s.JOBS[result["job_id"]]
        parent.rename(s.WORK / "original-helpers")
        try:
            parent.symlink_to(outside, target_is_directory=True)
        except OSError as error:
            self.skipTest(f"test symlink unavailable: {type(error).__name__}")
        s._stop_all_jobs()
        self.assertFalse(job["watcher"].is_alive())
        self.assertTrue(foreign.exists(), "background cleanup followed a replaced parent")
        self.assertEqual(foreign.read_bytes(), b"foreign file")

    def test_background_helper_cleanup_also_runs_on_watcher_start_failure(self):
        s = self.s
        helper = s.WORK / "helper.py"
        helper.write_bytes(b"owned helper")
        original, processes = threading.Thread.start, []
        def start(thread):
            if thread.name.startswith("pcbridge_job_"):
                raise RuntimeError("injected watcher start failure")
            return original(thread)
        def spawn(*args, **kwargs):
            proc = R.spawn_owned(*args, **kwargs)
            processes.append(proc)
            self.addCleanup(R.stop_owned, proc)
            return proc
        with mock.patch.object(s, "spawn_owned", side_effect=spawn), mock.patch.object(threading.Thread, "start", new=start):
            with self.assertRaises(RuntimeError):
                s.start_job(safe_argv(s.WORK, "import time\ntime.sleep(60)\n"), cleanup_paths=(helper,))
        self.assertTrue(processes[0]._pcbridge_stopped)
        self.assertTrue(processes[0].stdout.closed)
        self.assertEqual(s.JOBS, {})
        self.assertFalse(helper.exists())

    def test_job_start_shutdown_race_retains_and_stops_new_process(self):
        s = self.s
        entered, release = threading.Event(), threading.Event()
        processes, errors, results = [], [], []
        argv = safe_argv(s.WORK, "import time\ntime.sleep(60)\n")
        def spawn(*args, **kwargs):
            proc = R.spawn_owned(*args, **kwargs)
            processes.append(proc)
            self.addCleanup(R.stop_owned, proc)
            entered.set()
            release.wait(5)
            return proc
        def start():
            try:
                results.append(s.start_job(argv))
            except Exception as error:
                errors.append(error)
        starter = threading.Thread(target=start)
        stopper = threading.Thread(target=s._stop_all_jobs)
        with mock.patch.object(s, "spawn_owned", side_effect=spawn):
            starter.start()
            try:
                self.assertTrue(entered.wait(3))
                stopper.start()
            finally:
                release.set()
                starter.join(10)
                if stopper.ident is not None:
                    stopper.join(10)
        self.assertFalse(starter.is_alive() or stopper.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 1)
        job = s.JOBS[results[0]["job_id"]]
        self.assertTrue(processes[0]._pcbridge_stopped)
        self.assertTrue(processes[0].stdout.closed)
        self.assertFalse(job["watcher"].is_alive())
        self.assertTrue(s._jobs_stopping)

    def test_watcher_constructor_failure_cleans_owned_job_and_readers(self):
        s = self.s
        original, processes = threading.Thread, []
        def thread(*args, **kwargs):
            if kwargs.get("name", "").startswith("pcbridge_job_"):
                raise RuntimeError("watcher constructor failure")
            return original(*args, **kwargs)
        def spawn(*args, **kwargs):
            proc = R.spawn_owned(*args, **kwargs)
            processes.append(proc)
            self.addCleanup(R.stop_owned, proc)
            return proc
        with mock.patch.object(s, "spawn_owned", side_effect=spawn), mock.patch.object(threading, "Thread", side_effect=thread):
            with self.assertRaises(RuntimeError):
                s.start_job(safe_argv(s.WORK, "import time\ntime.sleep(60)\n"))
        self.assertEqual(s.JOBS, {})
        self.assertTrue(processes[0]._pcbridge_stopped)
        self.assertTrue(processes[0].stdout.closed)

    @unittest.skipUnless(os.name == "nt", "native detached lifetime inside Windows Job Object")
    def test_explicit_detached_stub_survives_managed_parent_shutdown(self):
        import psutil
        s = self.s
        root = s.WORK
        pid_file, ready, stop = root / "detached.pid", root / "detached.ready", root / "detached.stop"
        child = safe_argv(root, "import time\nfrom pathlib import Path\n"
                          f"Path({str(ready)!r}).write_bytes(b'ready')\n"
                          "end=time.monotonic()+30\n"
                          f"while not Path({str(stop)!r}).exists() and time.monotonic()<end: time.sleep(0.02)\n")
        worker = safe_argv(root, "import importlib.util,platform,time\nfrom pathlib import Path\n"
                           "platform.system=lambda:'Windows'\nplatform.platform=lambda:'isolated-detached-test'\n"
                           f"spec=importlib.util.spec_from_file_location('stub_bridge',{s.__file__!r})\n"
                           "bridge=importlib.util.module_from_spec(spec)\nspec.loader.exec_module(bridge)\n"
                           f"p=bridge.launch_detached({child!r},cwd={str(root)!r})\n"
                           f"Path({str(pid_file)!r}).write_text(str(p.pid))\ntime.sleep(60)\n")
        detached = []
        def cleanup_child():
            stop.write_bytes(b"stop")
            if detached:
                process = detached[0]
                try:
                    process.wait(5)
                except psutil.TimeoutExpired:
                    # psutil caches the original PID/create_time; additionally
                    # require the exact authored stub path before forced cleanup.
                    if process.is_running() and child[-1] in process.cmdline():
                        process.kill()
                        process.wait(5)
        self.addCleanup(cleanup_child)
        proc = R.spawn_owned(worker, env=dict(os.environ, PCBRIDGE_ROOT=str(s.ROOT)),
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(R.stop_owned, proc)
        deadline = time.monotonic() + 8
        while not (pid_file.exists() and ready.exists()) and proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(pid_file.exists() and ready.exists(), "safe detached stub did not start")
        detached.append(psutil.Process(int(pid_file.read_text())))
        R.stop_owned(proc)
        self.assertTrue(detached[0].is_running())
        self.assertIn(child[-1], detached[0].cmdline())
        cleanup_child()
        self.assertFalse(detached[0].is_running())

    def test_async_cancellation_stops_the_owned_process(self):
        s = self.s
        marker = s.WORK / "started.txt"
        argv = safe_argv(s.WORK, f"from pathlib import Path\nimport time\nPath({str(marker)!r}).write_text('started')\ntime.sleep(60)\n")
        processes = []
        def spawn(*args, **kwargs):
            proc = R.spawn_owned(*args, **kwargs)
            processes.append(proc)
            self.addCleanup(R.stop_owned, proc)
            return proc
        async def exercise():
            async with anyio.create_task_group() as group:
                group.start_soon(s.arun, argv)
                with anyio.fail_after(5):
                    while not marker.exists():
                        await anyio.sleep(0.01)
                group.cancel_scope.cancel()
        with mock.patch.object(s, "spawn_owned", side_effect=spawn):
            anyio.run(exercise)
        self.assertEqual(len(processes), 1)
        self.assertIsNotNone(processes[0].poll())
        self.assertTrue(processes[0]._pcbridge_stopped)

    def test_watcher_start_failure_does_not_publish_a_live_job(self):
        s = self.s
        argv = safe_argv(s.WORK, "import time\ntime.sleep(60)\n")
        original, starts, processes = threading.Thread.start, [], []
        def start(thread):
            starts.append(thread)
            if len(starts) == 2:
                raise RuntimeError("watcher start failure")
            return original(thread)
        def spawn(*args, **kwargs):
            proc = R.spawn_owned(*args, **kwargs)
            processes.append(proc)
            self.addCleanup(R.stop_owned, proc)
            return proc
        with mock.patch.object(s, "spawn_owned", side_effect=spawn), mock.patch.object(threading.Thread, "start", new=start):
            with self.assertRaises(RuntimeError):
                s.start_job(argv)
        self.assertEqual(s.JOBS, {})
        self.assertTrue(processes[0]._pcbridge_stopped)
        self.assertTrue(processes[0].stdout.closed)

    def test_shutdown_is_a_startup_barrier_for_jobs(self):
        s = self.s
        s._stop_all_jobs()
        with mock.patch.object(s, "spawn_owned") as spawn:
            with self.assertRaises(RuntimeError):
                s.start_job(safe_argv(s.WORK, "print('must not run')\n"))
            spawn.assert_not_called()

    def test_cleanup_error_still_finishes_capture(self):
        s = self.s
        def stop_then_error(proc):
            R.stop_owned(proc)
            raise OSError("test-only cleanup failure")
        with mock.patch.object(s, "kill_tree", side_effect=stop_then_error), mock.patch.object(s.ProcessCapture, "finish", autospec=True, side_effect=s.ProcessCapture.finish) as finish:
            with self.assertRaises(OSError):
                s.run(safe_argv(s.WORK, "print('done')\n"))
            finish.assert_called_once()

    def test_ordinary_logs_do_not_include_commands_or_exception_text(self):
        s = self.s
        marker = "REPAIR_SECRET_TEXT_42"
        self.assertNotIn(marker, s._args_text({"command": marker, "headers": {"key": marker}, "arguments": {"text": marker}}))
        with mock.patch.object(s, "_undo", side_effect=RuntimeError(marker)):
            s.control_undo(["unknown-id"])
        actions = s.ACTIONS.read_text(encoding="utf-8")
        self.assertNotIn(marker, actions)
        self.assertIn("RuntimeError", actions)
