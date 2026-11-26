import atexit
import json
import subprocess
import types
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

from repair_support import close_server, load_server, safe_argv, temporary
import pcbridge_runtime as R


class OCR(unittest.TestCase):
    def setUp(self):
        self.tmp = temporary()
        self.addCleanup(self.tmp.cleanup)
        self.s = load_server(self.tmp.name, ocr_engine="tesseract", tesseract_path="fake-tesseract")
        self.addCleanup(close_server, self.s)
        atexit.unregister(self.s._stop_all_jobs)
        self.image = Image.new("RGB", (100, 100), "white")
        patch = mock.patch.object(self.s.subprocess, "run", side_effect=AssertionError("unowned OCR process"))
        patch.start()
        self.addCleanup(patch.stop)

    def test_partial_image_save_failure_cleans_only_its_owned_file(self):
        class BrokenImage:
            size = (1600, 1600)
            def convert(self, *args):
                return self
            def save(self, target, **kwargs):
                if hasattr(target, "write"):
                    target.write(b"partial png")
                else:
                    Path(target).write_bytes(b"partial png")
                raise OSError("injected image save failure")
        with mock.patch.object(self.s, "run_owned") as run, self.assertRaises(OSError):
            self.s._ocr_image(BrokenImage())
        run.assert_not_called()
        self.assertEqual(list(self.s.LOGS.glob("ocr_*.png")), [])

    def test_image_collision_preserves_foreign_files_and_never_starts_ocr(self):
        for name in ("ocr_fixed123.png", "ocr_fixed123456789.png"):
            (self.s.LOGS / name).write_bytes(b"foreign png")
        with mock.patch.object(self.s.uuid, "uuid4", return_value=types.SimpleNamespace(hex="fixed123456789")), \
                mock.patch.object(self.s, "run_owned") as run, self.assertRaises(FileExistsError):
            self.s._ocr_image(self.image)
        run.assert_not_called()
        for path in self.s.LOGS.glob("ocr_*.png"):
            self.assertEqual(path.read_bytes(), b"foreign png")

    def test_tesseract_uses_owned_bounded_capture_and_maps_upscaled_boxes(self):
        tsv = ("level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n"
               "5\t1\t1\t1\t1\t1\t20\t40\t60\t80\t95\tSave\n")
        response = subprocess.CompletedProcess([], 0, tsv.encode(), b"")
        with mock.patch.object(self.s, "run_owned", return_value=response) as run:
            result = self.s._ocr_image(self.image)
        self.assertEqual(run.call_args.args[0][0], "fake-tesseract")
        self.assertEqual(run.call_args.kwargs["timeout"], 60)
        self.assertLessEqual(run.call_args.kwargs["limit"], 1024 * 1024 + 1)
        self.assertFalse(run.call_args.kwargs["keep_tail"])
        word = result["lines"][0]["words"][0]
        self.assertEqual([word[key] for key in ("x", "y", "w", "h")], [10, 20, 30, 40])
        self.assertEqual(list(self.s.LOGS.glob("ocr_*.png")), [])

    def test_windows_ocr_uses_owned_runner_and_normalizes_single_item_arrays(self):
        response = {"lang": "en-US", "lines": {"words": {"text": "Save", "x": 20, "y": 40, "w": 60, "h": 80}}}
        with mock.patch.dict(self.s.CFG, {"ocr_engine": "windows"}), \
                mock.patch.object(self.s, "IS_WIN", True), \
                mock.patch.object(self.s, "run_owned", return_value=subprocess.CompletedProcess([], 0, json.dumps(response).encode(), b"")) as run:
            result = self.s._ocr_image(self.image)
        self.assertEqual(run.call_args.args[0][0], "powershell")
        self.assertEqual(result["lang"], "en-US")
        self.assertEqual(result["lines"][0]["words"][0]["x"], 10)

    def test_timeout_nonzero_and_oversized_output_do_not_leave_images(self):
        effects = (subprocess.TimeoutExpired("test-only", 60), subprocess.CompletedProcess([], 2, b"", b"test-only"),
                   subprocess.CompletedProcess([], 0, b"x" * (1024 * 1024 + 1), b""))
        for effect in effects:
            with self.subTest(effect=type(effect).__name__):
                options = {"side_effect": effect} if isinstance(effect, Exception) else {"return_value": effect}
                with mock.patch.object(self.s, "run_owned", **options), self.assertRaises(ValueError):
                    self.s._ocr_image(self.image)
                self.assertEqual(list(self.s.LOGS.glob("ocr_*.png")), [])

    def test_native_ocr_adapter_runs_only_registered_python_stub_and_cleans_process(self):
        processes = []
        original = R.spawn_owned
        def spawn(*args, **kwargs):
            process = original(*args, **kwargs)
            processes.append(process)
            return process
        def run(command, **kwargs):
            return R.run_owned(safe_argv(self.s.WORK, "print('level\\ttext')\n"), **kwargs)
        with mock.patch.object(self.s, "run_owned", side_effect=run), mock.patch.object(R, "spawn_owned", side_effect=spawn):
            self.s._ocr_image(self.image)
        self.assertEqual(len(processes), 1)
        self.assertTrue(processes[0]._pcbridge_stopped)
        self.assertTrue(processes[0].stdout.closed and processes[0].stderr.closed)
        self.assertEqual(list(self.s.LOGS.glob("ocr_*.png")), [])
