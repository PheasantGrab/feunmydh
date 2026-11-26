import json
import os
import sys
import time
import types
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest import mock

from repair_support import temporary
import unreal_templates as T


class UnrealIO(unittest.TestCase):
    def setUp(self):
        self.tmp = temporary()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.saved = self.root / "project" / "Saved"
        self.pb = self.saved / "PCBridge"
        for directory in ("requests", "results", "scripts"):
            (self.pb / directory).mkdir(parents=True, exist_ok=True)
        self.unreal = types.SimpleNamespace(
            Paths=types.SimpleNamespace(project_saved_dir=lambda: str(self.saved), convert_relative_path_to_full=lambda p: p),
            SystemLibrary=types.SimpleNamespace(get_command_line=lambda: "-nullrhi", get_engine_version=lambda: "5.6-test"),
            ScopedEditorTransaction=lambda name: nullcontext(), log=mock.Mock(), log_error=mock.Mock())
        patch = mock.patch.dict(sys.modules, {"unreal": self.unreal})
        patch.start()
        self.addCleanup(patch.stop)
        self.scope = {"__name__": "test_only_listener"}
        exec(compile(T.LISTENER.replace("__VERSION__", "repair"), "test-only-listener", "exec"), self.scope)
        self.scope["_state"]["beat"] = time.time() + 3600
        self.secret = self.root / "test-only-protected.json"
        self.secret.write_bytes(b"test-only protected bytes")

    def script(self, rid="valid", code="RESULT=7\n"):
        path = self.pb / "scripts" / (rid + ".py")
        path.write_text(code, encoding="utf-8")
        return path

    def request(self, rid="valid", **overrides):
        script = self.pb / "scripts" / (rid + ".py")
        value = {"id": rid, "script": str(script), "transaction": False}
        value.update(overrides)
        path = self.pb / "requests" / (rid + ".json")
        path.write_text(json.dumps(value), encoding="utf-8")
        return path

    def wrapper(self, rid="valid", code=None):
        code = code or self.pb / "scripts" / (rid + ".py")
        source = T.WRAPPER.replace("__RID__", json.dumps(rid)).replace("__CODE__", json.dumps(str(code)))
        return source.replace("__RES__", json.dumps(str(self.pb / "results")))

    def test_result_id_and_hard_link_target_are_rejected_before_writing(self):
        write = self.scope["write_result"]
        for rid in ("../escape", "x/escape", "x:stream", "x" * 81):
            with self.subTest(rid=rid), self.assertRaises(ValueError):
                write(rid, True, "", None)
        target = self.pb / "results" / "valid.json"
        os.link(self.secret, target)
        with self.assertRaises(ValueError):
            write("valid", True, "", None)
        self.assertEqual(target.read_bytes(), self.secret.read_bytes())

    def test_result_temp_collision_never_overwrites_or_deletes_foreign_files(self):
        old, new = self.pb / "results" / "valid.tmp", self.pb / "results" / ".valid.json.fixed.tmp"
        for path in (old, new):
            path.write_bytes(b"foreign temporary file")
        with mock.patch("uuid.uuid4", return_value=types.SimpleNamespace(hex="fixed")), self.assertRaises(FileExistsError):
            self.scope["write_result"]("valid", True, "", None)
        for path in (old, new):
            self.assertEqual(path.read_bytes(), b"foreign temporary file")
        self.assertFalse((self.pb / "results" / "valid.json").exists())

    def test_partial_json_write_and_replace_failures_clean_owned_temp(self):
        def failed_dump(value, file, **kwargs):
            file.write('{"partial":')
            raise OSError("injected write failure")
        for patch in (mock.patch.object(json, "dump", side_effect=failed_dump),
                      mock.patch.object(os, "replace", side_effect=PermissionError("injected replace failure"))):
            with self.subTest(patch=patch.attribute), patch, self.assertRaises(OSError):
                self.scope["write_result"]("valid", True, "", None)
            self.assertEqual(list((self.pb / "results").iterdir()), [])

    def test_heartbeat_alias_and_temp_collision_preserve_foreign_data(self):
        heartbeat = self.pb / "listener.json"
        os.link(self.secret, heartbeat)
        self.scope["_beat"]()
        self.assertEqual(heartbeat.read_bytes(), self.secret.read_bytes())
        heartbeat.unlink()
        old, new = self.pb / "listener.tmp", self.pb / ".listener.json.fixed.tmp"
        for path in (old, new):
            path.write_bytes(b"foreign heartbeat temporary file")
        with mock.patch("uuid.uuid4", return_value=types.SimpleNamespace(hex="fixed")):
            self.scope["_beat"]()
        for path in (old, new):
            self.assertEqual(path.read_bytes(), b"foreign heartbeat temporary file")
        self.assertFalse(heartbeat.exists())

    def test_invalid_requests_do_not_execute_or_remove_an_unrelated_script(self):
        outside = self.root / "unrelated.py"
        outside.write_text("RESULT='unrelated'\n", encoding="utf-8")
        for overrides in ({"id": "../escape"}, {"id": "other"}, {"script": str(outside)}, {"transaction": "yes"}):
            with self.subTest(overrides=overrides):
                script = self.script()
                request = self.request(**overrides)
                run = mock.Mock()
                with mock.patch.dict(self.scope, {"run_file": run}):
                    self.scope["_state"]["next"] = 0
                    self.scope["_tick"](0)
                run.assert_not_called()
                self.assertTrue(outside.exists())
                self.assertTrue(script.exists())
                request.unlink(missing_ok=True)

    def test_script_alias_and_oversized_request_are_rejected_without_execution(self):
        script = self.pb / "scripts" / "valid.py"
        os.link(self.secret, script)
        request = self.request()
        run = mock.Mock()
        with mock.patch.dict(self.scope, {"run_file": run}):
            self.scope["_tick"](0)
        run.assert_not_called()
        self.assertEqual(script.read_bytes(), self.secret.read_bytes())
        request.unlink(missing_ok=True)
        script.unlink()
        self.script()
        self.request(padding="x" * 65536)
        with mock.patch.dict(self.scope, {"run_file": run}):
            self.scope["_state"]["next"] = 0
            self.scope["_tick"](0)
        run.assert_not_called()

    def test_failed_request_removal_does_not_execute_or_delete_script(self):
        script, request = self.script(), self.request()
        unlink = Path.unlink
        def failed_unlink(path, *args, **kwargs):
            if path == request:
                raise PermissionError("request cannot be claimed")
            return unlink(path, *args, **kwargs)
        run = mock.Mock()
        with mock.patch.dict(self.scope, {"run_file": run}), \
                mock.patch.object(Path, "unlink", new=failed_unlink), mock.patch.object(os, "remove", side_effect=PermissionError("test-only")):
            self.scope["_tick"](0)
        run.assert_not_called()
        self.assertTrue(script.exists())
        self.assertTrue(request.exists())

    def test_valid_request_produces_result_and_cleans_its_script(self):
        script, request = self.script(), self.request()
        self.scope["_tick"](0)
        result = json.loads((self.pb / "results" / "valid.json").read_text(encoding="utf-8"))
        self.assertTrue(result["ok"])
        self.assertEqual(result["result"], 7)
        self.assertFalse(request.exists())
        self.assertFalse(script.exists())
        self.assertFalse(self.scope["_state"]["busy"])

    def test_batch_preflight_refuses_result_alias_before_running_code(self):
        marker = self.root / "must-not-execute"
        code = self.script(code=f"from pathlib import Path\nPath({str(marker)!r}).write_bytes(b'ran')\n")
        target = self.pb / "results" / "valid.json"
        os.link(self.secret, target)
        with self.assertRaises(ValueError):
            exec(compile(self.wrapper(code=code), "test-only-batch", "exec"), {})
        self.assertFalse(marker.exists())
        self.assertEqual(target.read_bytes(), self.secret.read_bytes())

    def test_batch_script_alias_and_invalid_id_are_rejected(self):
        code = self.pb / "scripts" / "valid.py"
        os.link(self.secret, code)
        with self.assertRaises(ValueError):
            exec(compile(self.wrapper(code=code), "test-only-batch", "exec"), {})
        code.unlink()
        self.script()
        with self.assertRaises(ValueError):
            exec(compile(self.wrapper(rid="../escape", code=code), "test-only-batch", "exec"), {})

    def test_batch_temp_collision_is_not_truncated_or_removed(self):
        self.script()
        old, new = self.pb / "results" / "valid.tmp", self.pb / "results" / ".valid.json.fixed.tmp"
        for path in (old, new):
            path.write_bytes(b"foreign batch temporary file")
        with mock.patch("uuid.uuid4", return_value=types.SimpleNamespace(hex="fixed")), self.assertRaises(FileExistsError):
            exec(compile(self.wrapper(), "test-only-batch", "exec"), {})
        for path in (old, new):
            self.assertEqual(path.read_bytes(), b"foreign batch temporary file")
