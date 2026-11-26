"""Bounded loopback HTTP workers and JSON bodies shared by the control API and panel."""
import json
import re
import socket
import threading
import time
from http.server import ThreadingHTTPServer


class BodyError(ValueError):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def read_json_body(handler, limit=1_000_000):
    lengths = handler.headers.get_all("Content-Length") or []
    if len(lengths) > 1 or handler.headers.get_all("Transfer-Encoding"):
        raise BodyError(400, "ambiguous body framing")
    value = lengths[0].strip() if lengths else "0"
    if not re.fullmatch(r"[0-9]{1,10}", value):
        raise BodyError(400, "invalid Content-Length")
    size = int(value)
    if size > limit:
        raise BodyError(413, "body is too large")
    try:
        deadline = time.monotonic() + getattr(handler.server, "read_timeout", 3.0)
        chunks, remaining = [], size
        while remaining:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError
            handler.connection.settimeout(left)
            chunk = handler.rfile.read1(min(remaining, 65536))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        raw = b"".join(chunks)
    except TimeoutError as e:
        raise BodyError(408, "body read timed out") from e
    if len(raw) != size:
        raise BodyError(400, "incomplete body")
    try:
        data = json.loads(raw or b"{}")
    except (ValueError, UnicodeError, RecursionError) as e:
        raise BodyError(400, "bad json") from e
    if not isinstance(data, dict):
        raise BodyError(400, "json object required")
    handler.server.finish_input(handler.connection)
    return data


class BoundedHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False
    request_queue_size = 16

    def __init__(self, address, handler, max_workers=8, read_timeout=3.0):
        if max_workers < 1 or read_timeout <= 0:
            raise ValueError("HTTP worker and timeout limits must be positive")
        self.workers = threading.BoundedSemaphore(max_workers)
        self.read_timeout = read_timeout
        self.request_lock = threading.Lock()
        self.requests = set()
        self.request_threads = set()
        self.input_timers = {}
        self.closing = False
        super().__init__(address, handler)

    def get_request(self):
        request, address = super().get_request()
        try:
            request.settimeout(self.read_timeout)
        except BaseException:
            request.close()
            raise
        return request, address

    def process_request(self, request, address):
        if not self.workers.acquire(blocking=False):
            try:
                request.sendall(b"HTTP/1.0 503 Service Unavailable\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            except OSError:
                pass
            finally:
                self.shutdown_request(request)
            return
        thread = None
        try:
            thread = threading.Thread(target=self.process_request_thread, args=(request, address),
                                      daemon=True, name="pcbridge_http")
            with self.request_lock:
                if self.closing:
                    self.workers.release()
                    self.shutdown_request(request)
                    return
                self.requests.add(request)
                self.request_threads.add(thread)
                # Publish and start under the same lock as server_close's snapshot.
                thread.start()
        except BaseException:
            with self.request_lock:
                self.requests.discard(request)
                self.request_threads.discard(thread)
            self.workers.release()
            self.shutdown_request(request)
            raise

    def process_request_thread(self, request, address):
        try:
            timer = threading.Timer(self.read_timeout, self._expire_input, args=(request,))
            timer.daemon = True
            with self.request_lock:
                if self.closing:
                    return
                self.input_timers[request] = timer
                timer.start()
            self.finish_request(request, address)
        except Exception:
            self.handle_error(request, address)
        finally:
            try:
                self.finish_input(request)
            finally:
                try:
                    self.shutdown_request(request)
                finally:
                    with self.request_lock:
                        self.requests.discard(request)
                        self.request_threads.discard(threading.current_thread())
                    self.workers.release()

    def _expire_input(self, request):
        with self.request_lock:
            if self.input_timers.pop(request, None) is not None:
                try:
                    request.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    def finish_input(self, request):
        with self.request_lock:
            timer = self.input_timers.pop(request, None)
            if timer is not None:
                timer.cancel()
        if timer is not None and timer is not threading.current_thread() and timer.ident is not None:
            timer.join(1)
        try:
            request.settimeout(self.read_timeout)
        except OSError:
            pass

    def server_close(self):
        with self.request_lock:
            self.closing = True
            requests = list(self.requests)
            threads = list(self.request_threads)
        try:
            super().server_close()
        finally:
            for request in requests:
                try:
                    self.finish_input(request)
                finally:
                    try:
                        request.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
                    request.close()
            deadline = time.monotonic() + 5
            for thread in threads:
                if thread is not threading.current_thread():
                    thread.join(max(0, deadline - time.monotonic()))
            if any(thread.is_alive() and thread is not threading.current_thread() for thread in threads):
                raise RuntimeError("HTTP workers did not finish during shutdown")

    def handle_error(self, request, client_address):
        # Never print request bodies, keys or exception text to a crash log.
        pass
