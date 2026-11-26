import os
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

from repair_support import safe_argv, temporary
import pcbridge_runtime as R


class Runtime(unittest.TestCase):
    def setUp(self):
        self.tmp = temporary()
        self.root = Path(self.tmp.name)
        self.processes = []
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(self.stop_processes)

    def stop_processes(self):
        for proc in self.processes:
            R.stop_owned(proc)
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None and not stream.closed:
                    stream.close()

    def spawn(self, code):
        proc = R.spawn_owned(safe_argv(self.root, code), stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.processes.append(proc)
        return proc

    def test_bounded_capture_drains_both_pipes(self):
        proc = self.spawn("import sys\nsys.stdout.buffer.write(b'a'*400000+b'OUT_END')\nsys.stderr.buffer.write(b'b'*400000+b'ERR_END')\n")
        capture = R.ProcessCapture(proc, 1024)
        self.assertEqual(proc.wait(10), 0)
        R.stop_owned(proc)
        out, err = capture.finish()
        self.assertEqual((len(out), len(err)), (1024, 1024))
        self.assertTrue(out.endswith(b"OUT_END"))
        self.assertTrue(err.endswith(b"ERR_END"))

    def test_head_capture_preserves_diff_beginning(self):
        proc = self.spawn("import sys\nsys.stdout.buffer.write(b'DIFF_BEGIN'+b'x'*200000)\n")
        capture = R.ProcessCapture(proc, 1024, keep_tail=False)
        self.assertEqual(proc.wait(10), 0)
        R.stop_owned(proc)
        self.assertTrue(capture.finish()[0].startswith(b"DIFF_BEGIN"))

    def test_parent_exit_does_not_leak_descendant(self):
        import psutil
        child = safe_argv(self.root, "import time\ntime.sleep(60)\n")
        pid_file = self.root / "child.pid"
        proc = self.spawn("import subprocess\nfrom pathlib import Path\n"
                          f"p=subprocess.Popen({child!r},stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)\n"
                          f"Path({str(pid_file)!r}).write_text(str(p.pid))\n")
        self.assertEqual(proc.wait(10), 0)
        pid = int(pid_file.read_text())
        descendant = psutil.Process(pid)
        R.stop_owned(proc)
        _, alive = psutil.wait_procs([descendant], timeout=5)
        self.assertEqual(alive, [])
        R.stop_owned(proc)  # idempotent even after closing the native process handle
        if os.name == "nt":
            self.assertIsNone(proc._pcbridge_job.handle)
            self.assertTrue(proc._handle.closed)

    def test_constructor_log_failure_stops_process(self):
        proc = self.spawn("import time\ntime.sleep(60)\n")
        with mock.patch.object(R.BinaryLog, "write", side_effect=PermissionError("injected")):
            with self.assertRaises(PermissionError):
                R.ProcessLogs(proc, self.root / "refused.log")
        self.assertIsNotNone(proc.poll())
        self.assertTrue(proc.stdout.closed and proc.stderr.closed)

    def test_reader_start_failure_stops_process(self):
        proc = self.spawn("import time\ntime.sleep(60)\n")
        with mock.patch.object(R.threading.Thread, "start", side_effect=RuntimeError("injected")):
            with self.assertRaises(RuntimeError):
                R.ProcessCapture(proc)
        self.assertIsNotNone(proc.poll())
        self.assertTrue(proc.stdout.closed and proc.stderr.closed)

    @unittest.skipUnless(os.name == "nt", "Windows Job Objects")
    def test_job_assignment_failure_never_runs_user_code(self):
        marker = self.root / "must-not-run.txt"
        argv = safe_argv(self.root, f"from pathlib import Path\nPath({str(marker)!r}).write_text('ran')\n")
        original = R.subprocess.Popen
        def popen(*args, **kwargs):
            proc = original(*args, **kwargs)
            self.processes.append(proc)
            return proc
        with mock.patch.object(R.subprocess, "Popen", side_effect=popen), mock.patch.object(R.WindowsJob, "assign", side_effect=OSError("injected")):
            with self.assertRaises(OSError):
                R.spawn_owned(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertFalse(marker.exists())
        self.assertIsNotNone(self.processes[-1].poll())
        self.assertTrue(self.processes[-1]._handle.closed)

    @unittest.skipUnless(os.name == "nt", "Windows Job Objects")
    def test_job_creation_failure_does_not_spawn(self):
        with mock.patch.object(R, "WindowsJob", side_effect=OSError("injected")), mock.patch.object(R.subprocess, "Popen") as spawn:
            with self.assertRaises(OSError):
                R.spawn_owned([sys.executable, "-c", "pass"])
            spawn.assert_not_called()

    def test_log_cache_and_observer_survive_rotation(self):
        path = self.root / "child.log"
        path.write_bytes(b"OLD_CRASH\n")
        proc = self.spawn("import sys\nprint('START_URL',flush=True)\nsys.stdout.write('x'*100000+'\\nFINAL_ERROR\\n')\n")
        original = R.BinaryLog
        lines = []
        with mock.patch.object(R, "BinaryLog", side_effect=lambda p: original(p, 4096, 2)):
            logs = R.ProcessLogs(proc, path, self.root / "child.err.log", on_line=lines.append, cache_limit=2048)
        self.assertEqual(proc.wait(10), 0)
        R.stop_owned(proc)
        logs.close()
        self.assertIn("START_URL", lines)
        self.assertIn("FINAL_ERROR", lines)
        self.assertLessEqual(len(logs.snapshot().encode()), 2048)
        self.assertNotIn("OLD_CRASH", logs.snapshot())
        self.assertTrue(all(p.stat().st_size <= 4096 for p in self.root.glob("child.log*")))

    def test_log_restart_appends_instead_of_truncating_crash(self):
        path = self.root / "saved.log"
        path.write_bytes(b"ORIGINAL_CRASH\n")
        proc = self.spawn("print('new run')\n")
        logs = R.ProcessLogs(proc, path)
        proc.wait(10)
        R.stop_owned(proc)
        logs.close()
        text = path.read_text()
        self.assertIn("ORIGINAL_CRASH", text)
        self.assertIn(logs.marker, text)
        self.assertIn("new run", text)

    def test_fixed_utility_timeout_cleans_up(self):
        start = time.monotonic()
        with self.assertRaises(subprocess.TimeoutExpired):
            R.run_owned(safe_argv(self.root, "import time\ntime.sleep(60)\n"), timeout=0.3)
        self.assertLess(time.monotonic() - start, 10)


class EventTail(unittest.TestCase):
    def setUp(self):
        self.tmp = temporary()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "events.jsonl"

    def test_partial_utf8_and_exact_offsets(self):
        raw = '{"text":"привет"}\n'.encode()
        split = raw.index("п".encode()) + 1
        self.path.write_bytes(raw[:split])
        tail = R.EventTail(self.path, start_at_end=False)
        self.assertEqual(tail.read_lines(), [])
        self.assertEqual(tail.pos, split)
        with self.path.open("ab") as fh:
            fh.write(raw[split:])
        self.assertEqual(tail.read_lines(), ['{"text":"привет"}'])
        self.assertEqual(tail.pos, len(raw))
        self.assertEqual(tail.read_lines(), [])

    def test_replacement_and_regrowth_reset(self):
        self.path.write_bytes(b'old\n')
        tail = R.EventTail(self.path, start_at_end=False)
        self.assertEqual(tail.read_lines(), ["old"])
        self.path.write_bytes(b'new and longer\n')  # same file identity, regrown beyond the old offset
        self.assertEqual(tail.read_lines(), ["new and longer"])
        other = self.path.with_suffix(".new")
        other.write_bytes(b'replaced with longer text\n')
        os.replace(other, self.path)
        self.assertEqual(tail.read_lines(), ["replaced with longer text"])

    def test_large_file_reads_only_actual_chunk(self):
        self.path.write_bytes(b"ok\n" * 200000)
        tail = R.EventTail(self.path, start_at_end=False)
        rows = tail.read_lines()
        self.assertEqual(tail.pos, 256 * 1024)
        while tail.pos < self.path.stat().st_size:
            rows += tail.read_lines()
        self.assertEqual(len(rows), 200000)

    def test_oversized_line_drops_its_suffix(self):
        self.path.write_bytes(b"x" * (1024 * 1024 + 200000) + b'{"fake":1}\n{"real":1}\n')
        tail = R.EventTail(self.path, start_at_end=False)
        rows = []
        while tail.pos < self.path.stat().st_size:
            rows += tail.read_lines()
        self.assertEqual(rows, ['{"real":1}'])

    def test_tail_limits_and_old_markers(self):
        self.path.write_bytes(b"previous-run URL\n" + b"x" * 10000)
        self.assertEqual(R.read_tail(self.path, 100, "missing current marker"), "")
        self.assertEqual(len(R.read_tail(self.path, 100)), 100)
        with self.assertRaises(ValueError):
            R.read_tail(self.path, -1)
