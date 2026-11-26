"""Local isolated verification; fail closed on non-stub processes or external connections."""
import argparse
import ast
import hashlib
import json
import logging
import os
import platform
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock


def main():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pattern", default="test_*.py")
    parser.add_argument("--report", type=Path)
    options = parser.parse_args()
    project = Path(__file__).resolve().parent.parent
    approved = Path(os.environ.get("LOCALAPPDATA", "")) / "Temp" / "opencode" if os.name == "nt" else Path(tempfile.gettempdir())
    errors, checked = [], 0
    for path in sorted((project / "server").glob("*.py")) + sorted((project / "tests").glob("*.py")):
        checked += 1
        try:
            ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
        except SyntaxError as exc:
            errors.append({"file": str(path.relative_to(project)), "line": exc.lineno, "error": exc.msg})
    if errors:
        print(json.dumps({"ast_errors": errors}, ensure_ascii=False))
        return 1

    with tempfile.TemporaryDirectory(prefix="pcbridge_repair_runner_", dir=str(approved)) as temp:
        root = Path(temp).resolve()
        os.environ.update(PCBRIDGE_ROOT=temp, PCBRIDGE_TEST_TEMP=temp, TEMP=temp, TMP=temp,
                          PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
        tempfile.tempdir = None
        sys.path.insert(0, str(project / "tests"))
        sys.path.insert(0, str(project / "server"))
        from repair_support import SAFE_COMMANDS
        launches, blocked = [], []
        baseline_threads = {id(thread) for thread in threading.enumerate()}
        started_threads = {}
        original_start = threading.Thread.start
        def track_start(thread):
            target = getattr(thread, "_target", None)
            started_threads[id(thread)] = (thread, getattr(target, "__qualname__", type(thread).__name__ + ".run"))
            return original_start(thread)

        def audit(event, args):
            if event == "subprocess.Popen":
                executable, command, _, _ = args
                text = command if isinstance(command, str) else subprocess.list2cmdline(command)
                record = SAFE_COMMANDS.get(text)
                if (record is None or not record[0].resolve().is_relative_to(root)
                        or hashlib.sha256(record[0].read_bytes()).hexdigest() != record[1]
                        or executable is not None and Path(executable).resolve() != Path(sys.executable).resolve()):
                    blocked.append("non-stub process")
                    raise RuntimeError("Repair test blocked a non-stub process")
                launches.append(record[0].name)
            elif event in {"os.startfile", "os.startfile/2", "os.system"}:
                blocked.append("desktop launch or system command")
                raise RuntimeError("Repair test blocked a desktop launch or system command")
            elif event in {"socket.connect", "socket.bind"}:
                address = args[1]
                if isinstance(address, tuple) and address[0] not in ("127.0.0.1", "::1", "localhost"):
                    blocked.append("non-loopback network")
                    raise RuntimeError("Repair test blocked non-loopback networking")

        sys.addaudithook(audit)
        try:
            # Python 3.11's platform.uname() may secretly run `cmd /c ver` on Windows.
            # OS metadata is irrelevant to repair tests; do not weaken the process guard.
            with mock.patch.multiple(platform, system=lambda: "Windows" if os.name == "nt" else "Linux",
                                     platform=lambda: "isolated-repair-test"), \
                    mock.patch.object(threading.Thread, "start", new=track_start):
                suite = unittest.defaultTestLoader.discover(str(project / "tests"), pattern=options.pattern)
                result = unittest.TextTestRunner(verbosity=1).run(suite)
        finally:
            # Legacy tests use module-level temporary servers and a shared logger.
            seen = set()
            for test_module in list(sys.modules.values()):
                module = getattr(test_module, "S", None)
                if hasattr(module, "_stop_all_jobs") and id(module) not in seen and module.ROOT.resolve().is_relative_to(root):
                    seen.add(id(module))
                    module._stop_all_jobs()
            for handler in list(logging.getLogger("bridge").handlers):
                if getattr(handler, "baseFilename", None) and Path(handler.baseFilename).resolve().is_relative_to(root):
                    logging.getLogger("bridge").removeHandler(handler)
                    handler.close()

        import psutil
        # Cleanup must finish in this process too: daemon readers/workers would
        # otherwise disappear only when the runner exits, hiding lifecycle bugs.
        deadline = time.monotonic() + 5
        for thread in threading.enumerate():
            if id(thread) not in baseline_threads:
                thread.join(max(0, deadline - time.monotonic()))
        remaining_threads = [{"name": thread.name, "target": started_threads.get(id(thread), (None, "unknown"))[1]}
                             for thread in threading.enumerate() if id(thread) not in baseline_threads]
        remaining_readers = [item for item in remaining_threads if item["target"] in
                             {"ProcessLogs._drain", "ProcessCapture._drain"}]
        remaining_watchers = [item for item in remaining_threads if item["name"].startswith("pcbridge_job_")]
        listeners, connections, resource_errors = [], [], []
        try:
            for connection in psutil.Process().net_connections(kind="inet"):
                if not connection.laddr:
                    continue
                address = {"host": connection.laddr.ip, "port": connection.laddr.port, "status": connection.status}
                if connection.status == psutil.CONN_LISTEN:
                    listeners.append(address)
                elif connection.status not in (psutil.CONN_NONE, psutil.CONN_TIME_WAIT, psutil.CONN_CLOSE):
                    connections.append(address)
        except (psutil.Error, OSError) as error:
            resource_errors.append(type(error).__name__)
        orphans = []
        for process in psutil.process_iter(["cmdline"]):
            try:
                if any(str(root).lower() in arg.lower() and "pcbridge_repair_stub_" in arg for arg in process.info["cmdline"] or []):
                    orphans.append(process.pid)
            except psutil.Error:
                pass
        report = {"python": sys.version.split()[0], "platform": sys.platform,
                  "ast_checked": checked, "tests": result.testsRun, "failures": len(result.failures),
                  "errors": len(result.errors), "skipped": len(result.skipped), "stub_launches": len(launches),
                  "skip_details": [{"test": test.id(), "reason": reason} for test, reason in result.skipped],
                  "blocked_unsafe_actions": blocked, "remaining_stub_pids": orphans,
                  "remaining_threads": remaining_threads, "remaining_readers": remaining_readers,
                  "remaining_job_watchers": remaining_watchers, "remaining_listeners": listeners,
                  "remaining_connections": connections, "resource_check_errors": resource_errors}
        print(json.dumps(report, ensure_ascii=False))
        if options.report:
            options.report.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return int(not result.wasSuccessful() or bool(orphans) or bool(blocked) or bool(remaining_threads)
                   or bool(listeners) or bool(connections) or bool(resource_errors))


if __name__ == "__main__":
    raise SystemExit(main())
