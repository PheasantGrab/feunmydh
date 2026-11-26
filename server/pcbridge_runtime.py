"""Owned subprocesses and bounded output; no configuration or startup side effects."""
import ctypes
import os
import signal
import subprocess
import threading
import time
import uuid
from pathlib import Path


if os.name == "nt":
    from ctypes import wintypes

    class _Limits(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_longlong),
                    ("PerJobUserTimeLimit", ctypes.c_longlong), ("LimitFlags", wintypes.DWORD),
                    ("MinimumWorkingSetSize", ctypes.c_size_t), ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", wintypes.DWORD), ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", wintypes.DWORD), ("SchedulingClass", wintypes.DWORD)]

    class _IO(ctypes.Structure):
        _fields_ = [(name, ctypes.c_ulonglong) for name in
                    ("ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                     "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

    class _ExtendedLimits(ctypes.Structure):
        _fields_ = [("BasicLimitInformation", _Limits), ("IoInfo", _IO),
                    ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

    class _ThreadEntry(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                    ("th32ThreadID", wintypes.DWORD), ("th32OwnerProcessID", wintypes.DWORD),
                    ("tpBasePri", wintypes.LONG), ("tpDeltaPri", wintypes.LONG),
                    ("dwFlags", wintypes.DWORD)]

    _k = ctypes.WinDLL("kernel32", use_last_error=True)
    for _name, _args, _restype in (
        ("CreateJobObjectW", [ctypes.c_void_p, wintypes.LPCWSTR], wintypes.HANDLE),
        ("SetInformationJobObject", [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD], wintypes.BOOL),
        ("AssignProcessToJobObject", [wintypes.HANDLE, wintypes.HANDLE], wintypes.BOOL),
        ("TerminateJobObject", [wintypes.HANDLE, wintypes.UINT], wintypes.BOOL),
        ("CloseHandle", [wintypes.HANDLE], wintypes.BOOL),
        ("CreateToolhelp32Snapshot", [wintypes.DWORD, wintypes.DWORD], wintypes.HANDLE),
        ("Thread32First", [wintypes.HANDLE, ctypes.POINTER(_ThreadEntry)], wintypes.BOOL),
        ("Thread32Next", [wintypes.HANDLE, ctypes.POINTER(_ThreadEntry)], wintypes.BOOL),
        ("OpenThread", [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD], wintypes.HANDLE),
        ("ResumeThread", [wintypes.HANDLE], wintypes.DWORD),
    ):
        _fn = getattr(_k, _name)
        _fn.argtypes, _fn.restype = _args, _restype


class WindowsJob:
    """An unnamed job: closing our handle also kills surviving descendants."""
    def __init__(self):
        if os.name != "nt":
            raise OSError("Windows Job Objects are not available")
        self.lock = threading.RLock()
        self.handle = _k.CreateJobObjectW(None, None)
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())
        limits = _ExtendedLimits()
        # BREAKAWAY_OK is used only by explicitly detached GUI launches.
        limits.BasicLimitInformation.LimitFlags = 0x2000 | 0x0800
        if not _k.SetInformationJobObject(self.handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            error = ctypes.get_last_error()
            self.close()
            raise ctypes.WinError(error)

    def assign(self, proc):
        if not _k.AssignProcessToJobObject(self.handle, int(proc._handle)):
            raise ctypes.WinError(ctypes.get_last_error())

    def close(self):
        with self.lock:
            if self.handle:
                if not _k.CloseHandle(self.handle):
                    raise ctypes.WinError(ctypes.get_last_error())
                self.handle = None

    def terminate(self):
        with self.lock:
            if self.handle:
                try:
                    if not _k.TerminateJobObject(self.handle, 1):
                        raise ctypes.WinError(ctypes.get_last_error())
                finally:
                    self.close()

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass


def _resume_initial_thread(proc):
    """Popen closes the primary thread handle; retrieve it while the process is suspended."""
    snapshot = _k.CreateToolhelp32Snapshot(0x00000004, 0)
    if snapshot == ctypes.c_void_p(-1).value or not snapshot:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        entry = _ThreadEntry()
        entry.dwSize = ctypes.sizeof(entry)
        more = _k.Thread32First(snapshot, ctypes.byref(entry))
        while more:
            if entry.th32OwnerProcessID == proc.pid:
                thread = _k.OpenThread(0x0002, False, entry.th32ThreadID)
                if not thread:
                    raise ctypes.WinError(ctypes.get_last_error())
                try:
                    if _k.ResumeThread(thread) == 0xFFFFFFFF:
                        raise ctypes.WinError(ctypes.get_last_error())
                finally:
                    _k.CloseHandle(thread)
                return
            more = _k.Thread32Next(snapshot, ctypes.byref(entry))
        raise OSError("The suspended process has no initial thread")
    finally:
        _k.CloseHandle(snapshot)


def spawn_owned(argv, **kwargs):
    """Assign before any user code executes; failure never leaves a running unowned child."""
    job, proc = None, None
    try:
        if os.name == "nt":
            job = WindowsJob()
            kwargs["creationflags"] = kwargs.get("creationflags", 0) | 0x00000004
        else:
            kwargs["start_new_session"] = True
        proc = subprocess.Popen(argv, **kwargs)
        proc._pcbridge_job = job
        proc._pcbridge_group = os.name != "nt"
        proc._pcbridge_stop_lock = threading.RLock()
        proc._pcbridge_stopped = False
        if job:
            job.assign(proc)
            _resume_initial_thread(proc)
        return proc
    except BaseException:
        if proc is not None:
            try:
                stop_owned(proc)
            except (OSError, subprocess.TimeoutExpired):
                pass
            finally:
                for stream in (proc.stdin, proc.stdout, proc.stderr):
                    if stream is not None:
                        stream.close()
        if job:
            job.close()
        raise


def stop_owned(proc):
    """Use the owned handle/group, never enumerate and kill potentially reused PIDs."""
    if proc is None:
        return
    lock = getattr(proc, "_pcbridge_stop_lock", None)
    if lock is None:
        lock = proc._pcbridge_stop_lock = threading.RLock()
    with lock:
        if getattr(proc, "_pcbridge_stopped", False):
            return
        job = getattr(proc, "_pcbridge_job", None)
        error = None
        try:
            if job:
                job.terminate()  # also after the parent's exit, before closing the process handle
            elif os.name != "nt" and getattr(proc, "_pcbridge_group", False):
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        except OSError as exc:
            error = exc
        if proc.poll() is None:
            proc.kill()  # the owned process HANDLE still identifies the original process
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            raise RuntimeError("The owned process did not stop")
        if os.name == "nt" and getattr(proc, "_handle", None) is not None:
            proc._handle.Close()  # JOBS may keep this Popen around after it finishes
        proc._pcbridge_group = False
        proc._pcbridge_stopped = True
        if error is not None:
            raise error


class BinaryLog:
    """Append and rotate in bounded chunks; old crash output survives the next start."""
    def __init__(self, path, max_bytes=5 * 1024 * 1024, backups=3):
        if max_bytes < 1 or backups < 1:
            raise ValueError("Log limits must be positive")
        self.path = Path(path)
        self.max_bytes, self.backups = max_bytes, backups
        self.lock = threading.Lock()

    def write(self, data):
        with self.lock:
            view = memoryview(data)
            while view:
                size = self.path.stat().st_size if self.path.exists() else 0
                if size >= self.max_bytes:
                    for i in range(self.backups, 0, -1):
                        src = self.path if i == 1 else Path(str(self.path) + f".{i - 1}")
                        dst = Path(str(self.path) + f".{i}")
                        if src.exists():
                            os.replace(src, dst)
                    size = 0
                n = min(len(view), self.max_bytes - size)
                with self.path.open("ab") as fh:
                    fh.write(view[:n])
                view = view[n:]


class ProcessLogs:
    def __init__(self, proc, stdout_path, stderr_path=None, on_line=None, cache_limit=200_000):
        self.marker = f"[PCBRIDGE_START {uuid.uuid4().hex}]"
        self.closed = False
        self.threads = []
        self.errors = []
        self.error_lock = threading.Lock()
        self.cache_lock = threading.Lock()
        self.cache = bytearray()
        self.cache_limit = cache_limit
        self.on_line = on_line
        streams = [stream for stream in (proc.stdout, proc.stderr) if stream is not None]
        try:
            if not 1 <= cache_limit <= 1024 * 1024:
                raise ValueError("Log cache size must be between 1 byte and 1 MiB")
            out = BinaryLog(stdout_path)
            err = out if not stderr_path or Path(stderr_path) == Path(stdout_path) else BinaryLog(stderr_path)
            sinks = [(stream, sink) for stream, sink in ((proc.stdout, out), (proc.stderr, err)) if stream is not None]
            marker = ("\n" + self.marker + " " + time.strftime("%Y-%m-%d %H:%M:%S") + "\n").encode()
            # Validate/write ALL sinks before starting the first reader.
            for sink in dict.fromkeys(sink for _, sink in sinks):
                sink.write(marker)
            for stream, sink in sinks:
                t = threading.Thread(target=self._drain, args=(stream, sink), daemon=True)
                t.start()
                self.threads.append(t)
        except BaseException:
            try:
                stop_owned(proc)
            finally:
                for t in self.threads:
                    t.join(5)
                for stream in streams:
                    if not stream.closed:
                        stream.close()
            raise

    def _record_error(self, error):
        with self.error_lock:
            if not self.errors:
                self.errors.append(type(error).__name__)

    def _drain(self, stream, sink):
        pending, dropping = b"", False
        try:
            while chunk := stream.read1(65536):
                with self.cache_lock:
                    self.cache.extend(chunk)
                    del self.cache[:-self.cache_limit]
                if self.on_line is not None:
                    if dropping:
                        if b"\n" in chunk:
                            chunk_lines = chunk.split(b"\n", 1)[1]
                            dropping = False
                        else:
                            chunk_lines = b""
                    else:
                        chunk_lines = chunk
                    lines = (pending + chunk_lines).split(b"\n")
                    pending = lines.pop()
                    if len(pending) > self.cache_limit:
                        pending, dropping = b"", True
                    for line in lines:
                        if len(line) <= self.cache_limit:
                            self._observe(line)
                try:
                    sink.write(chunk)
                except OSError as e:
                    self._record_error(e)
                    # Always drain the pipe, even when the filesystem refuses logging.
        except OSError as e:
            self._record_error(e)
        finally:
            if pending and not dropping:
                self._observe(pending)
            stream.close()

    def _observe(self, line):
        if self.on_line is not None:
            try:
                self.on_line(line.decode("utf-8", "replace").rstrip("\r"))
            except Exception as e:
                self._record_error(e)

    def snapshot(self):
        """Only this run's bounded output, independent of disk rotation or old markers."""
        with self.cache_lock:
            return bytes(self.cache).decode("utf-8", "replace")

    def flush(self):
        pass  # every chunk is written and closed immediately

    def close(self):
        for t in self.threads:
            t.join(5)
        self.closed = not any(t.is_alive() for t in self.threads)
        if not self.closed:
            raise RuntimeError("A process output reader did not finish")


class ProcessCapture:
    """Drain stdout/stderr continuously without accumulating arbitrarily large output."""
    def __init__(self, proc, limit=100_000, keep_tail=True):
        self.data = [bytearray(), bytearray()]
        self.threads = []
        self.limit = limit
        self.keep_tail = keep_tail
        self.errors = []
        try:
            if limit < 1:
                raise ValueError("Capture limit must be positive")
            for index, stream in enumerate((proc.stdout, proc.stderr)):
                if stream is not None:
                    t = threading.Thread(target=self._drain, args=(index, stream), daemon=True)
                    t.start()
                    self.threads.append(t)
        except BaseException:
            try:
                stop_owned(proc)
            finally:
                for t in self.threads:
                    t.join(5)
                for stream in (proc.stdout, proc.stderr):
                    if stream is not None and not stream.closed:
                        stream.close()
            raise

    def _drain(self, index, stream):
        try:
            while chunk := stream.read1(65536):
                if self.keep_tail:
                    self.data[index].extend(chunk)
                    del self.data[index][:-self.limit]
                else:
                    self.data[index].extend(chunk[:max(0, self.limit - len(self.data[index]))])
        except OSError as e:
            self.errors.append(type(e).__name__)
        finally:
            stream.close()

    def finish(self):
        for t in self.threads:
            t.join(5)
        if any(t.is_alive() for t in self.threads):
            raise RuntimeError("A process capture reader did not finish")
        return tuple(bytes(data) for data in self.data)


def run_owned(argv, timeout=30, limit=100_000, keep_tail=True, **kwargs):
    """Bounded capture for the supervisor's fixed, short-lived utility commands."""
    proc = spawn_owned(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kwargs)
    capture = None
    try:
        capture = ProcessCapture(proc, limit, keep_tail)
        code = proc.wait(timeout=timeout)
    finally:
        try:
            stop_owned(proc)
        finally:
            if capture is not None:
                out, err = capture.finish()
    return subprocess.CompletedProcess(argv, code, out, err)


def read_tail(path, limit=200_000, marker=None):
    if not 0 <= limit <= 1024 * 1024:
        raise ValueError("Tail size must be between 0 and 1 MiB")
    with Path(path).open("rb") as fh:
        fh.seek(0, os.SEEK_END)
        fh.seek(max(0, fh.tell() - limit))
        text = fh.read(limit).decode("utf-8", "replace")
    if marker:
        # A later START marker must never expose a previous run's successful URL/errors.
        return text.rsplit(marker, 1)[-1] if marker in text else ""
    return text


class EventTail:
    """Byte offsets plus an unfinished line; reset on replacement or truncation."""
    def __init__(self, path, start_at_end=True):
        self.path = Path(path)
        self.pos, self.identity, self.pending = 0, None, b""
        self.anchor = b""
        self.dropping = False
        if start_at_end:
            try:
                with self.path.open("rb") as fh:
                    st = os.fstat(fh.fileno())
                    self.pos, self.identity = st.st_size, (st.st_dev, st.st_ino)
                    fh.seek(max(0, self.pos - 64))
                    self.anchor = fh.read(64)
            except FileNotFoundError:
                pass

    def read_lines(self):
        with self.path.open("rb") as fh:
            st = os.fstat(fh.fileno())
            identity = (st.st_dev, st.st_ino)
            fh.seek(max(0, self.pos - len(self.anchor)))
            changed = self.anchor and fh.read(len(self.anchor)) != self.anchor
            if self.identity != identity or st.st_size < self.pos or changed:
                self.pos, self.pending = 0, b""
                self.dropping = False
            self.identity = identity
            fh.seek(self.pos)
            chunk = fh.read(256 * 1024)
            self.pos = fh.tell()
            fh.seek(max(0, self.pos - 64))
            self.anchor = fh.read(min(64, self.pos))
        if self.dropping:
            if b"\n" not in chunk:
                return []
            chunk = chunk.split(b"\n", 1)[1]
            self.dropping = False
        lines = (self.pending + chunk).split(b"\n")
        self.pending = lines.pop()
        if len(self.pending) > 1024 * 1024:
            self.pending = b""  # refuse an oversized malformed event, not unbounded RAM
            self.dropping = True
        return [line.decode("utf-8", "replace") for line in lines if line.strip() and len(line) <= 1024 * 1024]
