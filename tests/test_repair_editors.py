import ast
import atexit
import io
import json
import os
import sys
import time
import types
import unittest
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from unittest import mock

import anyio
import httpx

from repair_support import call, close_server, load_server, safe_argv, temporary
import pcbridge_unity as U
import unreal_templates as T


class EditorCase(unittest.TestCase):
    def setUp(self):
        self.tmp = temporary()
        self.addCleanup(self.tmp.cleanup)

    def server(self, label="case", **flags):
        server = load_server(Path(self.tmp.name) / label, **flags)
        self.addCleanup(close_server, server)
        atexit.unregister(server._stop_all_jobs)
        for name, value in (("_dialog", "no"), ("_confirm_box", "unavailable")):
            patch = mock.patch.object(server, name, return_value=value)
            patch.start()
            self.addCleanup(patch.stop)
        return server

    def godot_project(self, root):
        root.mkdir(parents=True, exist_ok=True)
        (root / "project.godot").write_text("config_version=5\n", encoding="utf-8")
        return root

    def unreal_project(self, root):
        root.mkdir(parents=True, exist_ok=True)
        project = root / "Test.uproject"
        project.write_text('{"EngineAssociation":"5.6"}', encoding="utf-8")
        return project

    def unity_project(self, root):
        for part in ("Assets", "Packages", "ProjectSettings"):
            (root / part).mkdir(parents=True, exist_ok=True)
        (root / "ProjectSettings" / "ProjectVersion.txt").write_text("m_EditorVersion: test-only\n", encoding="utf-8")
        (root / "Packages" / "manifest.json").write_bytes(b'\xef\xbb\xbf{\r\n  "dependencies": {"existing": "1.0"}\r\n}\r\n')
        return root


class CodePolicy(EditorCase):
    def enabled_server(self, label="case", **flags):
        return self.server(label, enable_shell=False, enable_blender=True, enable_godot=True,
                           enable_unreal=True, enable_unity=True, **flags)

    def code_calls(self, s):
        godot = self.godot_project(s.WORK / "godot")
        unreal = self.unreal_project(s.WORK / "unreal")
        return ((s.blender_run_python, {"code": "print('mock-only')"}),
                (s.godot_run_script, {"project": str(godot), "code": "print('mock-only')"}),
                (s.unreal_run_python, {"project": str(unreal), "code": "print('mock-only')", "mode": "batch"}),
                (s.unity_call_tool, {"name": "manage_scene", "arguments": {"action": "mock-only"}}))

    def test_allow_dispatches_all_editor_code_without_dialogs(self):
        s = self.enabled_server(dangerous_commands="allow")
        s.UNITY.request = mock.AsyncMock(return_value={"isError": False})
        with mock.patch.object(s, "_ask_user", side_effect=AssertionError("allow must not ask")), \
                mock.patch.object(s, "arun", new=mock.AsyncMock(return_value={"stdout": "mock-only", "exit_code": 0})) as run, \
                mock.patch.object(s, "_godot_run", return_value={"stdout": "mock-only", "exit_code": 0}) as godot, \
                mock.patch.object(s, "_engine_for", return_value={}), mock.patch.object(s, "_ensure_python", return_value=False), \
                mock.patch.object(s, "_live", return_value=None), mock.patch.object(s, "_editor_running", return_value=False), \
                mock.patch.object(s, "_batch_cmd", return_value=["mock-only-not-launched"]), \
                mock.patch.object(s, "_read_result", return_value={"ok": True, "result": "mock-only"}):
            for tool, args in self.code_calls(s):
                with self.subTest(tool=tool.__name__):
                    self.assertIsNot(call(tool, **args).get("ran"), False)
        self.assertEqual(run.await_count, 2)
        self.assertEqual(godot.call_count, 1)
        s.UNITY.request.assert_awaited_once()
        s._dialog.assert_not_called()
        s._confirm_box.assert_not_called()
        self.assertFalse(s.ALWAYS_FILE.exists())
        self.assertEqual(list(s.LOGS.glob("bl_*")), [])
        self.assertEqual(list((s.WORK / "godot").glob(".pcbridge_*")), [])
        self.assertEqual(list((s.WORK / "unreal" / "Saved" / "PCBridge" / "scripts").glob("*.py")), [])

    def test_block_denies_all_editor_code_before_dispatch(self):
        s = self.enabled_server(dangerous_commands="block")
        s.UNITY.request = mock.AsyncMock()
        with mock.patch.object(s, "arun") as run, mock.patch.object(s, "_godot_run") as godot, \
                mock.patch.object(s, "_engine_for") as engine:
            for tool, args in self.code_calls(s):
                result = call(tool, **args)
                self.assertFalse(result["ran"])
                self.assertEqual(result["user_answer"], "block")
            for function in (run, godot, engine, s.UNITY.request, s._dialog):
                function.assert_not_called()

    def test_allow_preserves_editor_pause_and_read_only_guards(self):
        s = self.enabled_server(dangerous_commands="allow")
        with mock.patch.object(s, "_ask_user") as ask:
            for guard, message in (("is_paused", "PAUSED"), ("is_read_only", "READ-ONLY")):
                with mock.patch.object(s, guard, return_value=True):
                    for tool, args in self.code_calls(s):
                        with self.assertRaisesRegex(ValueError, message):
                            call(tool, **args)
            ask.assert_not_called()
        self.assertEqual(s._active_writes, 0)

    def test_allow_preserves_editor_paths_and_local_unity_endpoint(self):
        s = self.enabled_server(dangerous_commands="allow")
        outside = Path(self.tmp.name) / "outside"
        godot = self.godot_project(outside / "godot")
        unreal = self.unreal_project(outside / "unreal")
        config = s.ROOT / "config.json"
        before = config.read_bytes()
        s.UNITY.request = mock.AsyncMock()
        with mock.patch.object(s, "arun") as run, mock.patch.object(s, "_godot_run") as godot_run:
            for tool, args in ((s.godot_run_script, {"project": str(godot), "code": "print('mock-only')"}),
                               (s.unreal_run_python, {"project": str(unreal), "code": "print('mock-only')"}),
                               (s.blender_run_python, {"code": "print('mock-only')", "save_as": str(config)})):
                with self.assertRaises(ValueError):
                    call(tool, **args)
            s.UNITY.url = "http://10.0.0.5:8080/mcp"
            with self.assertRaises(ValueError):
                call(s.unity_call_tool, name="manage_scene", arguments={"action": "mock-only"})
            for function in (run, godot_run, s.UNITY.request):
                function.assert_not_called()
        self.assertEqual(config.read_bytes(), before)

    def test_allow_keeps_unity_instance_and_nested_argument_snapshots(self):
        s = self.enabled_server(dangerous_commands="allow")
        s.UNITY.instance = "project-A"
        s.UNITY.request = mock.AsyncMock(return_value={"isError": False})
        arguments = {"nested": {"items": ["snapshot"]}}
        gate = s.check_command
        def mutate_after_gate(command, cwd):
            result = gate(command, cwd)
            arguments["nested"]["items"][0] = "changed"
            s.UNITY.instance = "project-B"
            return result
        with mock.patch.object(s, "check_command", side_effect=mutate_after_gate):
            call(s.unity_call_tool, name="manage_scene", arguments=arguments)
        s.UNITY.request.assert_awaited_once()
        request = s.UNITY.request.call_args.kwargs
        self.assertEqual(request["instance"], "project-A")
        self.assertEqual(request["arguments"], {"nested": {"items": ["snapshot"]}})
        self.assertEqual(request["endpoint"], "http://127.0.0.1:8080/mcp")
        self.assertFalse(request["use_default_instance"])
        self.assertIsNone(s._unity_approved_endpoint.get())
        s._dialog.assert_not_called()

    def test_allow_still_denies_a_unity_endpoint_changed_during_gate(self):
        s = self.enabled_server(dangerous_commands="allow")
        s.UNITY.request = mock.AsyncMock()
        gate = s.check_command
        def change_endpoint(command, cwd):
            result = gate(command, cwd)
            s.UNITY.url = "http://127.0.0.1:9999/mcp"
            return result
        with mock.patch.object(s, "check_command", side_effect=change_endpoint):
            result = call(s.unity_call_tool, name="manage_scene", arguments={"action": "mock-only"})
        self.assertFalse(result["ran"])
        self.assertEqual(result["user_answer"], "changed")
        s.UNITY.request.assert_not_called()
        s._dialog.assert_not_called()

    def test_status_reports_allow_for_each_editor_without_shell(self):
        for module in ("blender", "godot", "unreal", "unity"):
            s = self.server(module, dangerous_commands="allow", enable_shell=False, **{"enable_" + module: True})
            with mock.patch.object(s, "find_unreal_engines", return_value=[]):
                self.assertEqual(call(s.server_info)["dangerous_commands"], "critical")
            self.assertIn("dangerous_commands = critical", s.INSTRUCTIONS)


class Godot(EditorCase):
    def test_partial_script_write_failure_cleans_own_file_without_running(self):
        s = self.server(enable_godot=True)
        project = self.godot_project(s.WORK / "project")
        original = Path.open
        @contextmanager
        def failed_open(path, mode="r", *args, **kwargs):
            with original(path, mode, *args, **kwargs) as file:
                if path.name.startswith(".pcbridge_") and path.suffix == ".gd" and mode in ("x", "xb"):
                    def write(value):
                        file.write(value[:5])
                        raise OSError("injected partial script write")
                    yield types.SimpleNamespace(write=write, flush=file.flush, fileno=file.fileno)
                else:
                    yield file
        with mock.patch.object(Path, "open", new=failed_open), mock.patch.object(s, "_dialog", return_value="yes"), \
                mock.patch.object(s, "_godot_run") as run:
            with self.assertRaises(OSError):
                call(s.godot_run_script, project=str(project), code="print('test-only')")
        run.assert_not_called()
        self.assertEqual(list(project.glob(".pcbridge_*")), [])

    def test_all_project_tools_refuse_existing_project_outside_workspace(self):
        s = self.server(enable_godot=True)
        project = self.godot_project(Path(self.tmp.name) / "outside")
        with mock.patch.object(s, "_godot_run") as run, mock.patch.object(s, "launch_detached") as launch:
            for tool, args in ((s.godot_run_script, {"code": "print('test')"}), (s.godot_open, {}),
                               (s.godot_import, {}), (s.godot_export, {"preset": "test", "output": "out.exe"})):
                with self.assertRaises(ValueError):
                    call(tool, project=str(project), **args)
            run.assert_not_called()
            launch.assert_not_called()
        self.assertEqual(list(project.glob(".pcbridge*")), [])

    def test_code_is_gated_and_changed_code_needs_new_exact_approval(self):
        s = self.server(enable_godot=True)
        project = self.godot_project(s.WORK / "project")
        with mock.patch.object(s, "_godot_run", return_value={"stdout": "test-only", "exit_code": 0}) as run:
            self.assertFalse(call(s.godot_run_script, project=str(project), code="print('one')")["ran"])
            run.assert_not_called()
            with mock.patch.object(s, "_dialog", return_value="always") as approve:
                call(s.godot_run_script, project=str(project), code="print('one')")
                call(s.godot_run_script, project=str(project), code="print('one')")
                self.assertEqual(approve.call_count, 1)
            self.assertFalse(call(s.godot_run_script, project=str(project), code="print('two')")["ran"])
            self.assertEqual(run.call_count, 2)
        self.assertEqual(list(project.glob(".pcbridge*")), [])

    def test_headless_work_does_not_block_event_loop(self):
        s = self.server(enable_godot=True)
        project = self.godot_project(s.WORK / "project")
        argv = safe_argv(s.WORK, "import time\ntime.sleep(0.2)\nprint('fake godot')\n")
        ticks = []
        def run(*args):
            return s.run(argv, str(project), 5)
        async def exercise():
            async def ticker():
                for _ in range(8):
                    ticks.append(time.monotonic())
                    await anyio.sleep(0.02)
            async with anyio.create_task_group() as group:
                group.start_soon(ticker)
                result = await s.godot_import(project=str(project))
                self.assertIn("fake godot", result["stdout"])
        with mock.patch.object(s, "_godot_run", side_effect=run):
            anyio.run(exercise)
        self.assertEqual(len(ticks), 8)
        self.assertLess(max(b - a for a, b in zip(ticks, ticks[1:])), 0.15)

    def test_derived_project_file_and_temporary_script_aliases_are_protected(self):
        s = self.server(enable_godot=True)
        project = s.WORK / "project"
        project.mkdir()
        config = s.ROOT / "config.json"
        original = config.read_bytes()
        alias = project / "project.godot"
        os.link(config, alias)
        with self.assertRaises(ValueError):
            s._godot_project(str(project))
        alias.unlink()
        alias.write_text("config_version=5\n", encoding="utf-8")
        temp = project / ".pcbridge_fixed123.gd"
        os.link(config, temp)
        with mock.patch.object(s.uuid, "uuid4", return_value=types.SimpleNamespace(hex="fixed123")), \
                mock.patch.object(s, "_dialog", return_value="yes"), mock.patch.object(s, "_godot_run") as run:
            with self.assertRaises((ValueError, FileExistsError)):
                call(s.godot_run_script, project=str(project), code="print('must not write')")
            run.assert_not_called()
        self.assertEqual(config.read_bytes(), original)


class Blender(EditorCase):
    def test_helper_collisions_are_preflighted_without_overwriting_or_creating_files(self):
        for suffix in ("code.py", "wrap.py"):
            with self.subTest(suffix=suffix):
                s = self.server(label=suffix, enable_blender=True)
                rid = "f" * 32
                foreign = [s.LOGS / f"bl_{key}.{suffix}" for key in (rid[:8], rid)]
                for path in foreign:
                    path.write_bytes(b"foreign helper")
                save = s.WORK / "not-created" / "scene.blend"
                with mock.patch.object(s.uuid, "uuid4", return_value=types.SimpleNamespace(hex=rid)), \
                        mock.patch.object(s, "_dialog", return_value="yes"), mock.patch.object(s, "arun") as run, \
                        mock.patch.object(s, "start_job") as job:
                    with self.assertRaises((ValueError, FileExistsError)):
                        call(s.blender_run_python, code="print('test-only')", save_as=str(save))
                run.assert_not_called()
                job.assert_not_called()
                self.assertFalse(save.parent.exists())
                self.assertEqual(set(s.LOGS.glob("bl_*")), set(foreign))
                for path in foreign:
                    self.assertEqual(path.read_bytes(), b"foreign helper")

    def test_partial_helper_write_failure_removes_only_owned_files(self):
        original = Path.open
        for suffix in ("code.py", "wrap.py"):
            with self.subTest(suffix=suffix):
                s = self.server(label=suffix, enable_blender=True)
                @contextmanager
                def failed_open(path, mode="r", *args, **kwargs):
                    with original(path, mode, *args, **kwargs) as file:
                        if path.name.startswith("bl_") and path.name.endswith(suffix) and mode in ("w", "x", "xb"):
                            def write(value):
                                file.write(value[:5])
                                raise OSError("injected partial Blender helper write")
                            yield types.SimpleNamespace(write=write, flush=file.flush, fileno=file.fileno)
                        else:
                            yield file
                with mock.patch.object(Path, "open", new=failed_open), mock.patch.object(s, "_dialog", return_value="yes"), \
                        mock.patch.object(s, "arun") as run:
                    with self.assertRaises(OSError):
                        call(s.blender_run_python, code="print('test-only')")
                run.assert_not_called()
                self.assertEqual(list(s.LOGS.glob("bl_*")), [])

    def test_foreground_helpers_are_removed_on_success_and_execution_failure(self):
        for fail in (False, True):
            with self.subTest(fail=fail):
                s = self.server(label=str(fail), enable_blender=True)
                async def run(command, *args):
                    wrapper = Path(command[-1])
                    code = wrapper.with_name(wrapper.name.replace(".wrap.py", ".code.py"))
                    self.assertTrue(wrapper.exists() and code.exists())
                    self.assertEqual(code.read_text(encoding="utf-8"), "print('test-only')")
                    if fail:
                        raise OSError("injected Blender runner failure")
                    return {"exit_code": 0, "stdout": "test-only", "stderr": ""}
                with mock.patch.object(s, "_dialog", return_value="yes"), mock.patch.object(s, "arun", side_effect=run):
                    if fail:
                        with self.assertRaises(OSError):
                            call(s.blender_run_python, code="print('test-only')")
                    else:
                        self.assertEqual(call(s.blender_run_python, code="print('test-only')")["exit_code"], 0)
                self.assertEqual(list(s.LOGS.glob("bl_*")), [])

    def test_cancellation_stops_stub_before_removing_foreground_helpers(self):
        import pcbridge_runtime as runtime
        s = self.server(enable_blender=True)
        marker, processes = s.WORK / "started", []
        original_run = s.arun
        def spawn(*args, **kwargs):
            process = runtime.spawn_owned(*args, **kwargs)
            processes.append(process)
            self.addCleanup(runtime.stop_owned, process)
            return process
        async def run(command, cwd, timeout):
            helpers = list(s.LOGS.glob("bl_*"))
            self.assertEqual(len(helpers), 2)
            argv = safe_argv(s.WORK, "import time\nfrom pathlib import Path\n"
                             f"files=[open(path,'rb') for path in {[str(path) for path in helpers]!r}]\n"
                             f"Path({str(marker)!r}).write_bytes(b'ready')\ntime.sleep(60)\n")
            return await original_run(argv, cwd, timeout)
        async def exercise():
            async with anyio.create_task_group() as group:
                group.start_soon(s.blender_run_python, "print('test-only')")
                with anyio.fail_after(5):
                    while not marker.exists():
                        await anyio.sleep(0.01)
                self.assertEqual(len(list(s.LOGS.glob("bl_*"))), 2)
                group.cancel_scope.cancel()
        with mock.patch.object(s, "_dialog", return_value="yes"), mock.patch.object(s, "arun", side_effect=run), \
                mock.patch.object(s, "spawn_owned", side_effect=spawn):
            anyio.run(exercise)
        self.assertEqual(len(processes), 1)
        self.assertTrue(processes[0]._pcbridge_stopped)
        self.assertTrue(processes[0].stdout.closed and processes[0].stderr.closed)
        self.assertEqual(list(s.LOGS.glob("bl_*")), [])

    def test_background_helpers_belong_to_job_until_all_children_stop(self):
        s = self.server(enable_blender=True)
        original, paths = s.start_job, []
        marker = s.WORK / "started"
        def start(command, *args, **kwargs):
            paths.extend(kwargs.get("cleanup_paths", ()))
            self.assertEqual(set(paths), set(s.LOGS.glob("bl_*")))
            self.assertEqual(len(paths), 2)
            argv = safe_argv(s.WORK, "import time\nfrom pathlib import Path\n"
                             f"files=[open(path,'rb') for path in {[str(path) for path in paths]!r}]\n"
                             f"Path({str(marker)!r}).write_bytes(b'ready')\ntime.sleep(60)\n")
            return original(argv, *args, **kwargs)
        with mock.patch.object(s, "_dialog", return_value="yes"), mock.patch.object(s, "start_job", side_effect=start):
            result = call(s.blender_run_python, code="print('test-only')", background=True)
        job = s.JOBS[result["job_id"]]
        deadline = time.monotonic() + 5
        while not marker.exists() and job["proc"].poll() is None and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(marker.exists())
        self.assertTrue(all(path.exists() for path in paths))
        s._stop_all_jobs()
        self.assertTrue(job["proc"]._pcbridge_stopped)
        self.assertFalse(job["watcher"].is_alive())
        self.assertTrue(all(not thread.is_alive() for thread in job["fh"].threads))
        self.assertTrue(all(not path.exists() for path in paths))

    def test_wrapper_string_literals_handle_quotes_backslashes_and_unicode(self):
        s = self.server(enable_blender=True)
        code = "C:\\quoted'folder\\код.py"
        save = "C:\\quoted'folder\\scene.blend"
        source = s.WRAPPER.format(code=code, save=save)
        tree = ast.parse(source)
        strings = [node.value for node in ast.walk(tree) if isinstance(node, ast.Constant) and isinstance(node.value, str)]
        self.assertIn(code, strings)
        self.assertIn(save, strings)
        self.assertNotIn("r'" + code, source)

    def test_denied_code_never_creates_wrapper_or_starts_blender(self):
        s = self.server(enable_blender=True)
        with mock.patch.object(s, "arun") as run, mock.patch.object(s, "start_job") as job:
            self.assertFalse(call(s.blender_run_python, code="print('test-only')")["ran"])
            run.assert_not_called()
            job.assert_not_called()
        self.assertEqual(list(s.LOGS.glob("bl_*")), [])

    def test_gui_open_uses_detached_launcher_and_validated_project(self):
        s = self.server(enable_blender=True)
        project = s.WORK / "scene.blend"
        project.write_bytes(b"test-only placeholder")
        with mock.patch.object(s, "launch_detached") as launch, mock.patch.object(s, "spawn_owned") as owned:
            self.assertTrue(call(s.blender_open_gui, blend_file=str(project))["opened"])
            launch.assert_called_once_with([s.BLENDER, str(project)], cwd=str(s.WORK))
            owned.assert_not_called()
            with self.assertRaises(ValueError):
                call(s.blender_open_gui, blend_file=str(s.ROOT / "config.json"))


class Unreal(EditorCase):
    def test_background_helpers_are_cleaned_after_normal_exit_and_bridge_shutdown(self):
        for stop in (False, True):
            with self.subTest(stop=stop):
                s = self.server(label=str(stop), enable_unreal=True)
                up = self.unreal_project(s.WORK / "project")
                original, paths = s.start_job, []
                marker = s.WORK / "started"
                def start(command, *args, **kwargs):
                    paths.extend(kwargs.get("cleanup_paths", ()))
                    self.assertEqual(set(paths), set((s._pb(up) / "scripts").glob("*.py")))
                    self.assertEqual(len(paths), 2)
                    argv = safe_argv(s.WORK, "import time\nfrom pathlib import Path\n"
                                     f"files=[open(path,'rb') for path in {[str(path) for path in paths]!r}]\n"
                                     f"Path({str(marker)!r}).write_bytes(b'ready')\ntime.sleep({60 if stop else 0.2})\n")
                    return original(argv, *args, **kwargs)
                with mock.patch.object(s, "_dialog", return_value="yes"), mock.patch.object(s, "_engine_for", return_value={}), \
                        mock.patch.object(s, "_editor_running", return_value=False), mock.patch.object(s, "_batch_cmd", return_value=[]), \
                        mock.patch.object(s, "start_job", side_effect=start):
                    result = call(s.unreal_run_python, project=str(up), code="print('test-only')", mode="batch", background=True)
                job = s.JOBS[result["job_id"]]
                deadline = time.monotonic() + 5
                while not marker.exists() and job["proc"].poll() is None and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue(marker.exists())
                if stop:
                    self.assertTrue(all(path.exists() for path in paths))
                    s._stop_all_jobs()
                job["watcher"].join(5)
                self.assertTrue(job["proc"]._pcbridge_stopped)
                self.assertFalse(job["watcher"].is_alive())
                self.assertTrue(all(not thread.is_alive() for thread in job["fh"].threads))
                self.assertTrue(all(not path.exists() for path in paths))

    def test_heartbeat_and_log_aliases_are_rejected_before_reading(self):
        s = self.server(enable_unreal=True)
        up = self.unreal_project(s.WORK / "project")
        pb = s._pb(up)
        os.link(s.ROOT / "config.json", pb / "listener.json")
        with self.assertRaises(ValueError):
            s._live(up)
        (pb / "listener.json").unlink()
        logs = up.parent / "Saved" / "Logs"
        logs.mkdir()
        os.link(s.ROOT / "config.json", logs / (up.stem + ".log"))
        with self.assertRaises(ValueError):
            s._log_file(up)

    def test_generated_script_collision_does_not_touch_service_alias_or_start_engine(self):
        s = self.server(enable_unreal=True)
        up = self.unreal_project(s.WORK / "project")
        pb = s._pb(up)
        config, project_before = s.ROOT / "config.json", up.read_bytes()
        before = config.read_bytes()
        for rid in ("fixed12345", "fixed123456789"):
            os.link(config, pb / "scripts" / (rid + ".py"))
        with mock.patch.object(s.uuid, "uuid4", return_value=types.SimpleNamespace(hex="fixed123456789")), \
                mock.patch.object(s, "_dialog", return_value="yes"), mock.patch.object(s, "_engine_for", return_value={}), \
                mock.patch.object(s, "_editor_running", return_value=False), mock.patch.object(s, "arun") as run:
            with self.assertRaises((ValueError, FileExistsError)):
                call(s.unreal_run_python, project=str(up), code="print('must not write')", mode="batch")
            run.assert_not_called()
        self.assertEqual(config.read_bytes(), before)
        self.assertEqual(up.read_bytes(), project_before)

    def test_live_request_preflight_does_not_replace_service_alias(self):
        s = self.server(enable_unreal=True)
        up = self.unreal_project(s.WORK / "project")
        pb = s._pb(up)
        script = pb / "scripts" / "valid.py"
        script.write_text("RESULT=1\n", encoding="utf-8")
        target = pb / "requests" / "valid.json"
        os.link(s.ROOT / "config.json", target)
        before = (s.ROOT / "config.json").read_bytes()
        with mock.patch.object(s, "_read_result", return_value={"ok": True}):
            with self.assertRaises(ValueError):
                s._run_live(up, "valid", script, 10, False)
        self.assertEqual((s.ROOT / "config.json").read_bytes(), before)
        self.assertEqual(target.read_bytes(), before)
        self.assertFalse((pb / "requests" / "valid.tmp").exists())

    def test_templates_are_lazy_even_with_unreal_enabled(self):
        for enabled in (False, True):
            s = self.server(str(enabled), enable_unreal=enabled)
            self.assertIsNone(s._UET)
            with mock.patch.object(s, "_load_unreal_templates", side_effect=FileNotFoundError("test-only helper missing")):
                self.assertIn("files", call(s.server_info)["modules"])
                self.assertIsNone(s._UET)

    def test_result_ids_aliases_bom_and_size_limits(self):
        s = self.server(enable_unreal=True)
        up = self.unreal_project(s.WORK / "project")
        for rid in ("../config", "x/y", "x\\y", "x:stream", ".", "x" * 81):
            with self.assertRaises(ValueError):
                s._read_result(up, rid)
        results = s._pb(up) / "results"
        file = results / "valid.json"
        file.write_bytes(b'\xef\xbb\xbf{"ok":true,"log":"test","result":3}')
        self.assertEqual(s._read_result(up, "valid")["result"], 3)
        file.write_bytes(b"x" * (2 * 1024 * 1024 + 1))
        self.assertIsNone(s._read_result(up, "valid"))
        file.unlink()
        os.link(s.ROOT / "config.json", file)
        with self.assertRaises(ValueError):
            s._read_result(up, "valid")

    def test_derived_listener_and_saved_directories_cannot_alias_service_files(self):
        s = self.server(enable_unreal=True)
        up = self.unreal_project(s.WORK / "project")
        pydir = up.parent / "Content" / "Python"
        pydir.mkdir(parents=True)
        config = s.ROOT / "config.json"
        before = config.read_bytes()
        os.link(config, pydir / "pcbridge_listener.py")
        with self.assertRaises(ValueError):
            s._ensure_python(up)
        self.assertEqual(config.read_bytes(), before)
        self.assertEqual(up.read_text(encoding="utf-8"), '{"EngineAssociation":"5.6"}')
        saved = up.parent / "Saved"
        try:
            saved.symlink_to(s.LOGS, target_is_directory=True)
        except OSError as error:
            self.skipTest(f"test symlink unavailable: {type(error).__name__}")
        with self.assertRaises(ValueError):
            s._pb(up)

    def test_listener_and_batch_tee_bound_single_large_write(self):
        for source, live in ((T.LISTENER, True), (T.WRAPPER.replace("__RID__", "'test'").replace("__CODE__", "''").replace("__RES__", "''"), False)):
            tree = ast.parse(source)
            tee = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "_Tee")
            buffer, original = io.StringIO(), io.StringIO()
            scope = {"io": io, "buf": buffer}
            exec(compile(ast.Module(body=[tee], type_ignores=[]), "test-tee", "exec"), scope)
            stream = scope["_Tee"](original, buffer) if live else scope["_Tee"](original)
            stream.write("p" * 1000)
            self.assertEqual(stream.write("x" * 300000), 300000)
            self.assertEqual(len(buffer.getvalue()), 200000)

    def test_windows_batch_result_with_safe_python_stub_and_fake_unreal_module(self):
        s = self.server(enable_unreal=True)
        up = self.unreal_project(s.WORK / "quoted' проект")
        engine = {"root": str(s.WORK / "fake engine"), "version": "5.6", "installed_build": True}
        wrappers = []
        def command(project, eng, wrapper):
            wrappers.append(wrapper)
            return safe_argv(s.WORK, "import runpy,sys,types\n"
                             "sys.modules['unreal']=types.SimpleNamespace(SystemLibrary=types.SimpleNamespace("
                             "get_engine_version=lambda:'5.6-fake'),log_error=lambda text:None)\n"
                             f"runpy.run_path({str(wrapper)!r},run_name='__main__')\n")
        with mock.patch.object(s, "_dialog", return_value="yes"), mock.patch.object(s, "_engine_for", return_value=engine), \
                mock.patch.object(s, "_editor_running", return_value=False), mock.patch.object(s, "_batch_cmd", side_effect=command):
            result = call(s.unreal_run_python, project=str(up), code="print('safe batch test')\nRESULT={'value':3}", mode="batch")
        self.assertTrue(result["ok"])
        self.assertEqual(result["result"], {"value": 3})
        self.assertIn("safe batch test", result["log"])
        self.assertEqual(result["exit_code"], 0)
        self.assertFalse(wrappers[0].exists())


class UnityFailures(EditorCase):
    def test_nested_arguments_changed_in_dialog_do_not_change_approved_call(self):
        s = self.server(enable_unity=True)
        arguments = {"action": "test-only", "nested": {"items": ["approved"]}}
        s.UNITY.request = mock.AsyncMock(return_value={"isError": False})
        def approve(*args):
            arguments["nested"]["items"][0] = "not approved"
            arguments["extra"] = "not approved"
            return "yes"
        with mock.patch.object(s, "_dialog", side_effect=approve):
            call(s.unity_call_tool, name="manage_scene", arguments=arguments)
        approved = s.UNITY.request.call_args.kwargs
        self.assertEqual(approved["arguments"], {"action": "test-only", "nested": {"items": ["approved"]}})
        self.assertEqual(approved["endpoint"], "http://127.0.0.1:8080/mcp")
        self.assertIsNone(s._unity_approved_endpoint.get())

    def test_proxy_keeps_endpoint_instance_and_nested_arguments_after_awaits(self):
        proxy = U.UnityProxy("http://127.0.0.1:8080/mcp", "project-A")
        arguments = {"nested": {"items": ["approved"]}}
        endpoints, calls = [], []
        dumped = types.SimpleNamespace(model_dump=lambda **kwargs: {"isError": False}, isError=False)
        initialized = types.SimpleNamespace(serverInfo=types.SimpleNamespace(model_dump=lambda **kwargs: {}))
        class Session:
            async def __aenter__(self):
                return self
            async def __aexit__(self, *args):
                pass
            async def initialize(self):
                proxy.url = "http://127.0.0.1:9999/mcp"
                proxy.instance = "project-C"
                arguments["nested"]["items"][0] = "not approved"
                await anyio.sleep(0)
                return initialized
            async def call_tool(self, name, values):
                calls.append((name, json.loads(json.dumps(values))))
                await anyio.sleep(0)
                return dumped
        @asynccontextmanager
        async def transport(url, http_client):
            endpoints.append(url)
            proxy.url = "http://127.0.0.1:9998/mcp"
            proxy.instance = "project-B"
            await anyio.sleep(0)
            hook = http_client.event_hooks["request"][0]
            await hook(httpx.Request("POST", url))
            with self.assertRaises(ValueError):
                await hook(httpx.Request("POST", proxy.url))
            yield None, None, None
        with mock.patch.object(U, "streamable_http_client", side_effect=transport), \
                mock.patch.object(U, "ClientSession", return_value=Session()):
            anyio.run(lambda: proxy.request("call", name="manage_scene", arguments=arguments))
        self.assertEqual(endpoints, ["http://127.0.0.1:8080/mcp"])
        self.assertEqual(calls, [("set_active_instance", {"instance": "project-A"}),
                                 ("manage_scene", {"nested": {"items": ["approved"]}})])

    def test_explicit_approved_endpoint_does_not_fall_back_to_changed_default(self):
        proxy = U.UnityProxy("http://127.0.0.1:9999/mcp", "project-B")
        endpoints = []
        initialized = types.SimpleNamespace(serverInfo=types.SimpleNamespace(model_dump=lambda **kwargs: {}))
        session = types.SimpleNamespace(initialize=mock.AsyncMock(return_value=initialized))
        @asynccontextmanager
        async def session_context(*args, **kwargs):
            yield session
        @asynccontextmanager
        async def transport(url, http_client):
            endpoints.append(url)
            await anyio.sleep(0)
            yield None, None, None
        with mock.patch.object(U, "streamable_http_client", side_effect=transport), \
                mock.patch.object(U, "ClientSession", side_effect=session_context):
            result = anyio.run(lambda: proxy.request("status", endpoint="http://127.0.0.1:8080/mcp"))
        self.assertEqual(endpoints, ["http://127.0.0.1:8080/mcp"])
        self.assertEqual(result["endpoint"], endpoints[0])

    def test_atomic_replace_failure_preserves_manifest_and_removes_own_temp(self):
        project = self.unity_project(Path(self.tmp.name) / "project")
        manifest = project / "Packages" / "manifest.json"
        before = manifest.read_bytes()
        with mock.patch.object(U.os, "replace", side_effect=PermissionError("test-only")):
            with self.assertRaises(PermissionError):
                U.atomic_write(manifest, b"must not replace")
        self.assertEqual(manifest.read_bytes(), before)
        self.assertEqual(list(manifest.parent.glob(".*.tmp")), [])

    def test_manifest_change_after_backup_is_not_overwritten(self):
        project = self.unity_project(Path(self.tmp.name) / "project")
        manifest, backups = project / "Packages" / "manifest.json", Path(self.tmp.name) / "backups"
        before, changed = manifest.read_bytes(), b'{"dependencies":{"changed":"locally"}}'
        original = U.atomic_write
        def write(path, data):
            original(path, data)
            if Path(path).parent == backups:
                manifest.write_bytes(changed)
        with mock.patch.object(U, "atomic_write", side_effect=write):
            with self.assertRaisesRegex(ValueError, "changed"):
                U.install_project(project, backups)
        self.assertEqual(manifest.read_bytes(), changed)
        self.assertEqual(next(backups.iterdir()).read_bytes(), before)

    def test_dialog_default_selection_change_cannot_change_approved_instance(self):
        for initial in ("", "project-A"):
            s = self.server(label="selection-" + (initial or "empty"), enable_unity=True)
            s.UNITY.instance = initial
            s.UNITY.request = mock.AsyncMock(return_value={"isError": False})
            def approve(*args):
                s.UNITY.instance = "project-B"
                return "yes"
            with mock.patch.object(s, "_dialog", side_effect=approve):
                call(s.unity_call_tool, name="manage_scene", arguments={"action": "test-only"})
            self.assertEqual(s.UNITY.request.call_args.kwargs["instance"], initial)
            self.assertFalse(s.UNITY.request.call_args.kwargs["use_default_instance"])

    def test_endpoint_change_during_dialog_requires_fresh_confirmation(self):
        s = self.server(enable_unity=True)
        s.UNITY.request = mock.AsyncMock(return_value={"isError": False})
        def approve(*args):
            s.UNITY.url = "http://127.0.0.1:9999/mcp"
            return "yes"
        with mock.patch.object(s, "_dialog", side_effect=approve):
            result = call(s.unity_call_tool, name="manage_scene", arguments={"action": "test-only"})
        self.assertFalse(result["ran"])
        self.assertEqual(result["user_answer"], "changed")
        s.UNITY.request.assert_not_called()


class Roblox(EditorCase):
    def test_derived_script_alias_cannot_write_service_files(self):
        s = self.server(enable_roblox=True)
        project = s._proj("Project")
        project.mkdir(parents=True)
        config = s.ROOT / "config.json"
        before = config.read_bytes()
        os.link(config, project / "alias.luau")
        with self.assertRaises(ValueError):
            call(s.roblox_write_script, project="Project", path="alias.luau", code="must not write")
        self.assertEqual(config.read_bytes(), before)

    def test_initialization_preflights_derived_paths_before_creating_project(self):
        s = self.server(enable_roblox=True)
        project = s._proj("Project")
        project.mkdir(parents=True)
        config = s.ROOT / "config.json"
        before = config.read_bytes()
        os.link(config, project / "default.project.json")
        with self.assertRaises(ValueError):
            call(s.roblox_init_project, name="Project")
        self.assertEqual(config.read_bytes(), before)
        self.assertFalse((project / "src").exists())

    def test_live_sync_is_a_tracked_owned_job_and_bridge_shutdown_stops_it(self):
        s = self.server(enable_roblox=True)
        project = s._proj("Project")
        project.mkdir(parents=True)
        (project / "default.project.json").write_text("{}", encoding="utf-8")
        original, jobs = s.start_job, []
        def start(command, *args, **kwargs):
            job = original(safe_argv(s.WORK, "import time\nprint('fake rojo',flush=True)\ntime.sleep(60)\n"), *args, **kwargs)
            jobs.append(job)
            return job
        import pcbridge_runtime as runtime
        popen = runtime.subprocess.Popen
        def guarded_popen(*args, **kwargs):
            self.assertTrue(kwargs.get("creationflags", 0) & 0x4 if os.name == "nt" else kwargs.get("start_new_session"),
                            "Rojo was not placed in an owned job/session before execution")
            return popen(*args, **kwargs)
        with mock.patch.object(s, "start_job", side_effect=start), mock.patch.object(s.time, "sleep"), \
                mock.patch.object(s.subprocess, "Popen", side_effect=guarded_popen):
            result = call(s.roblox_serve, project="Project")
        self.assertTrue(result["serving"])
        self.assertEqual(len(jobs), 1)
        job = s.JOBS[jobs[0]["job_id"]]
        self.assertIs(s.SERVE["proc"], job["proc"])
        s._stop_all_jobs()
        self.assertTrue(job["proc"]._pcbridge_stopped)
        self.assertTrue(job["proc"].stdout.closed)
        self.assertFalse(job["watcher"].is_alive())
        self.assertTrue(all(not thread.is_alive() for thread in job["fh"].threads))


class Unity(EditorCase):
    def test_local_endpoint_policy_normalizes_without_dns(self):
        with mock.patch.object(U.httpx, "AsyncClient") as client:
            self.assertEqual(U.local_url("http://localhost:8080/mcp/"), "http://127.0.0.1:8080/mcp")
            self.assertEqual(U.local_url("http://[::1]:8080/mcp"), "http://[::1]:8080/mcp")
            for url in ("http://10.0.0.5:8080/mcp", "http://localhost.evil/mcp", "file:///mcp",
                        "http://user:pw@127.0.0.1/mcp", "http://127.0.0.1/mcp?q=x", "http://127.0.0.1/other"):
                with self.assertRaises(ValueError):
                    U.UnityProxy(url)
            client.assert_not_called()

    def test_proxy_does_not_use_environment_proxies_or_follow_redirects(self):
        sessions, clients = [], []
        dumped = types.SimpleNamespace(model_dump=lambda **kwargs: {"isError": False, "content": []}, isError=False)
        initialized = types.SimpleNamespace(serverInfo=types.SimpleNamespace(model_dump=lambda **kwargs: {"name": "test-only"}))
        class Session:
            async def __aenter__(self):
                return self
            async def __aexit__(self, *args):
                pass
            initialize = mock.AsyncMock(return_value=initialized)
            call_tool = mock.AsyncMock(return_value=dumped)
        def session(*args, **kwargs):
            value = Session()
            sessions.append(value)
            return value
        original = httpx.AsyncClient
        def client(**kwargs):
            clients.append(kwargs)
            return original(**kwargs)
        @asynccontextmanager
        async def transport(url, http_client):
            hook = http_client.event_hooks["request"][0]
            await hook(httpx.Request("POST", url))
            with self.assertRaises(ValueError):
                await hook(httpx.Request("POST", "http://127.0.0.1:9999/mcp"))
            yield None, None, None
        proxy = U.UnityProxy("http://localhost:8080/mcp", "project-A")
        with mock.patch.object(U, "streamable_http_client", side_effect=transport), \
                mock.patch.object(U, "ClientSession", side_effect=session), mock.patch.object(U.httpx, "AsyncClient", side_effect=client):
            self.assertFalse(anyio.run(lambda: proxy.request("call", name="manage_scene", arguments={"action": "test"}))["isError"])
        self.assertFalse(clients[0]["trust_env"])
        self.assertFalse(clients[0]["follow_redirects"])
        self.assertEqual(sessions[0].call_tool.call_args_list[0].args, ("set_active_instance", {"instance": "project-A"}))

    def test_call_approval_covers_endpoint_and_effective_instance(self):
        s = self.server(enable_unity=True)
        s.UNITY.instance = "project-A"
        s.UNITY.request = mock.AsyncMock(return_value={"isError": False})
        self.assertFalse(call(s.unity_call_tool, name="manage_scene", arguments={"action": "test"})["ran"])
        s.UNITY.request.assert_not_called()
        with mock.patch.object(s, "_dialog", return_value="always"):
            call(s.unity_call_tool, name="manage_scene", arguments={"action": "test"})
        s.UNITY.instance = "project-B"
        self.assertFalse(call(s.unity_call_tool, name="manage_scene", arguments={"action": "test"})["ran"])
        self.assertEqual(s.UNITY.request.call_count, 1)

    def test_workspace_gate_rejects_outside_install_without_editing_manifest(self):
        s = self.server(enable_unity=True)
        project = self.unity_project(Path(self.tmp.name) / "outside")
        before = (project / "Packages" / "manifest.json").read_bytes()
        with self.assertRaises(ValueError):
            call(s.unity_install_package, project=str(project))
        self.assertEqual((project / "Packages" / "manifest.json").read_bytes(), before)

    def test_isolated_manifest_edit_preserves_backup_bom_and_existing_dependencies(self):
        project = self.unity_project(Path(self.tmp.name) / "project")
        manifest = project / "Packages" / "manifest.json"
        before = manifest.read_bytes()
        result = U.install_project(project, Path(self.tmp.name) / "backups")
        self.assertTrue(result["changed"])
        self.assertEqual(Path(result["backup"]).read_bytes(), before)
        raw = manifest.read_bytes()
        self.assertTrue(raw.startswith(b"\xef\xbb\xbf"))
        self.assertIn(b"\r\n", raw)
        self.assertEqual(json.loads(raw.decode("utf-8-sig"))["dependencies"]["existing"], "1.0")
        self.assertFalse(U.install_project(project, Path(self.tmp.name) / "backups")["changed"])

    def test_manifest_and_atomic_temp_aliases_are_not_truncated(self):
        project = self.unity_project(Path(self.tmp.name) / "project")
        manifest = project / "Packages" / "manifest.json"
        alias = project / "alias.json"
        os.link(manifest, alias)
        before = manifest.read_bytes()
        with self.assertRaises(ValueError):
            U.inspect_project(project)
        self.assertEqual(manifest.read_bytes(), before)
        alias.unlink()
        conflict = manifest.with_name(".manifest.json.fixed.tmp")
        conflict.write_bytes(b"belongs to another write")
        with mock.patch.object(U.uuid, "uuid4", return_value=types.SimpleNamespace(hex="fixed")):
            with self.assertRaises(FileExistsError):
                U.atomic_write(manifest, b"must not replace")
        self.assertEqual(manifest.read_bytes(), before)
        self.assertEqual(conflict.read_bytes(), b"belongs to another write")
