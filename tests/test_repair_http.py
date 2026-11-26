import ast
import atexit
import io
import json
import socket
import sys
import threading
import time
import types
import unittest
from email.message import Message
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from unittest import mock

from repair_support import SERVER, close_server, load_server, load_source, temporary
import pcbridge_http as H


def wait_for(predicate, timeout=3):
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        time.sleep(0.01)
    return predicate()


class Bodies(unittest.TestCase):
    def handler(self, headers, body=b""):
        message = Message()
        for key, value in headers:
            message[key] = value
        return types.SimpleNamespace(headers=message, rfile=io.BytesIO(body), connection=mock.Mock(),
                                     server=types.SimpleNamespace(read_timeout=0.5, finish_input=mock.Mock()))

    def test_framing_and_limits_are_checked_before_reading(self):
        cases = [([("Content-Length", value)], 400) for value in ("-1", "+2", "2,2", "abc", "99999999999")]
        cases += [([("Content-Length", "1000001")], 413),
                  ([("Content-Length", "2"), ("Content-Length", "2")], 400),
                  ([("Transfer-Encoding", "chunked")], 400)]
        for headers, status in cases:
            with self.subTest(headers=headers):
                handler = self.handler(headers, b"{}")
                with self.assertRaises(H.BodyError) as error:
                    H.read_json_body(handler)
                self.assertEqual(error.exception.status, status)
                self.assertEqual(handler.rfile.tell(), 0)
                handler.server.finish_input.assert_not_called()

    def test_only_complete_json_objects_are_accepted(self):
        for body in (b"[]", b"null", b"42", b"broken", b'{"x":"\xff"}'):
            with self.subTest(body=body):
                handler = self.handler([("Content-Length", str(len(body)))], body)
                with self.assertRaises(H.BodyError) as error:
                    H.read_json_body(handler)
                self.assertEqual(error.exception.status, 400)
        with self.assertRaises(H.BodyError) as error:
            H.read_json_body(self.handler([("Content-Length", "5")], b"{}"))
        self.assertEqual(error.exception.status, 400)
        for headers, body in (([], b""), ([("Content-Length", "2")], b"{}")):
            handler = self.handler(headers, body)
            self.assertEqual(H.read_json_body(handler), {})
            handler.server.finish_input.assert_called_once_with(handler.connection)

    def test_body_timeout_is_total_not_reset_for_each_chunk(self):
        handler = self.handler([("Content-Length", "3")])
        handler.rfile = mock.Mock(read1=mock.Mock(return_value=b"{"))
        with mock.patch.object(H.time, "monotonic", side_effect=[0, 0.1, 0.3, 0.6]):
            with self.assertRaises(H.BodyError) as error:
                H.read_json_body(handler)
        self.assertEqual(error.exception.status, 408)
        self.assertEqual(handler.rfile.read1.call_count, 2)
        self.assertAlmostEqual(handler.connection.settimeout.call_args_list[-1].args[0], 0.2)


class JsonHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        try:
            data = H.read_json_body(self)
            code = 200
        except H.BodyError as error:
            data, code = {"error": str(error)}, error.status
        body = json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.server.finish_input(self.connection)
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()


class HTTPCase(unittest.TestCase):
    def start_server(self, **kwargs):
        server = H.BoundedHTTPServer(("127.0.0.1", 0), JsonHandler, **kwargs)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        self.addCleanup(self.stop_server, server, thread)
        return server, thread

    def stop_server(self, server, thread):
        if thread.is_alive():
            server.shutdown()
        server.server_close()
        thread.join(3)
        self.assertFalse(thread.is_alive())

    def connect(self, server):
        peer = socket.create_connection(server.server_address, timeout=1)
        self.addCleanup(peer.close)
        return peer

    def receive(self, peer):
        chunks = []
        while True:
            try:
                chunk = peer.recv(4096)
            except ConnectionResetError:
                break
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks)

    def request(self, server, path="/", headers=(), body=b"{}", method="POST", key=None):
        peer = self.connect(server)
        fields = [("Host", f"127.0.0.1:{server.server_address[1]}")] + list(headers)
        if key:
            fields.append(key)
        text = f"{method} {path} HTTP/1.0\r\n" + "".join(f"{k}: {v}\r\n" for k, v in fields) + "\r\n"
        peer.sendall(text.encode() + body)
        peer.shutdown(socket.SHUT_WR)
        return self.receive(peer)


class LocalHTTP(HTTPCase):
    def test_worker_limit_returns_503_and_slots_are_reused(self):
        server, _ = self.start_server(max_workers=2, read_timeout=1)
        peers = [self.connect(server), self.connect(server)]
        for peer in peers:
            peer.sendall(b"POST / HTTP/1.0\r\n")
        self.assertTrue(wait_for(lambda: len(server.requests) == 2))
        self.assertIn(b"503 Service Unavailable", self.request(server, method="GET", body=b""))
        for peer in peers:
            peer.close()
        self.assertTrue(wait_for(lambda: not server.requests))
        self.assertIn(b"200 OK", self.request(server, headers=[("Content-Length", "2")]))

    def test_slow_headers_and_bodies_release_readers_and_timers(self):
        server, _ = self.start_server(max_workers=2, read_timeout=0.2)
        for data in (b"POST / HTTP/1.0\r\n", b"POST / HTTP/1.0\r\nContent-Length: 50\r\n\r\n{"):
            peer = self.connect(server)
            peer.sendall(data)
            self.assertTrue(wait_for(lambda: bool(server.requests)))
            self.assertTrue(wait_for(lambda: not server.requests, timeout=2))
            self.receive(peer)
            self.assertEqual(server.input_timers, {})

    def test_request_thread_start_failure_closes_socket_and_releases_slot(self):
        server = H.BoundedHTTPServer(("127.0.0.1", 0), JsonHandler, max_workers=1)
        self.addCleanup(server.server_close)
        request, peer = socket.socketpair()
        self.addCleanup(request.close)
        self.addCleanup(peer.close)
        with mock.patch.object(threading.Thread, "start", side_effect=RuntimeError("PRIVATE_EXCEPTION")):
            with self.assertRaises(RuntimeError):
                server.process_request(request, ("127.0.0.1", 1))
        self.assertEqual(request.fileno(), -1)
        self.assertEqual(server.requests, set())
        self.assertTrue(server.workers.acquire(blocking=False))
        server.workers.release()

    def test_timer_start_failure_does_not_leak_socket_or_print_exception(self):
        server = H.BoundedHTTPServer(("127.0.0.1", 0), JsonHandler, max_workers=1)
        self.addCleanup(server.server_close)
        request, peer = socket.socketpair()
        self.addCleanup(request.close)
        self.addCleanup(peer.close)
        peer.settimeout(0.5)
        with mock.patch.object(threading.Timer, "start", side_effect=RuntimeError("PRIVATE_EXCEPTION")), \
                mock.patch.object(threading, "excepthook") as exception:
            server.process_request(request, ("127.0.0.1", 1))
            self.assertTrue(wait_for(lambda: not server.requests))
        self.assertEqual(peer.recv(1), b"")
        self.assertEqual(request.fileno(), -1)
        self.assertEqual(server.input_timers, {})
        exception.assert_not_called()

    def test_request_thread_constructor_failure_closes_socket_and_releases_slot(self):
        server = H.BoundedHTTPServer(("127.0.0.1", 0), JsonHandler, max_workers=1)
        self.addCleanup(server.server_close)
        request, peer = socket.socketpair()
        self.addCleanup(request.close)
        self.addCleanup(peer.close)
        with mock.patch.object(H.threading, "Thread", side_effect=RuntimeError("constructor failure")):
            with self.assertRaises(RuntimeError):
                server.process_request(request, ("127.0.0.1", 1))
        self.assertEqual(request.fileno(), -1)
        self.assertEqual(server.requests, set())
        self.assertEqual(server.request_threads, set())
        self.assertTrue(server.workers.acquire(blocking=False))
        server.workers.release()

    def test_timer_constructor_failure_releases_reader_and_worker(self):
        server = H.BoundedHTTPServer(("127.0.0.1", 0), JsonHandler, max_workers=1)
        self.addCleanup(server.server_close)
        request, peer = socket.socketpair()
        self.addCleanup(request.close)
        self.addCleanup(peer.close)
        peer.settimeout(1)
        with mock.patch.object(H.threading, "Timer", side_effect=RuntimeError("constructor failure")), \
                mock.patch.object(threading, "excepthook") as exception:
            server.process_request(request, ("127.0.0.1", 1))
            self.assertTrue(wait_for(lambda: not server.requests))
        self.assertEqual(peer.recv(1), b"")
        self.assertEqual(server.input_timers, {})
        self.assertEqual(server.request_threads, set())
        exception.assert_not_called()

    def test_shutdown_closes_active_readers_before_returning(self):
        server, thread = self.start_server(read_timeout=2)
        peers = [self.connect(server), self.connect(server)]
        for peer in peers:
            peer.sendall(b"POST / HTTP/1.0\r\nContent-Length: 1000\r\n\r\n{")
        self.assertTrue(wait_for(lambda: len(server.input_timers) == 2))
        self.stop_server(server, thread)
        self.assertEqual(server.socket.fileno(), -1)
        self.assertEqual(server.requests, set())
        self.assertEqual(server.input_timers, {})
        self.assertEqual(server.request_threads, set())
        for peer in peers:
            self.receive(peer)


class ControlAndPanel(HTTPCase):
    def setUp(self):
        self.tmp = temporary()
        self.addCleanup(self.tmp.cleanup)
        self.s = load_server(self.tmp.name)
        atexit.unregister(self.s._stop_all_jobs)
        self.addCleanup(close_server, self.s)
        self.pmod = load_source("panel", self.s.ROOT)
        self.panel = self.pmod.Panel(types.SimpleNamespace(cfg={"panel_port": 0}), self.s)
        self.addCleanup(self.panel.stop)

    def start_control(self):
        server = self.s.start_control()
        self.assertIsNotNone(server)
        self.addCleanup(self.stop_server, server, server.pcbridge_thread)
        return server

    def test_control_and_panel_keep_post_api_but_reject_bad_framing(self):
        control = self.start_control()
        self.panel.start()
        self.panel.action = mock.Mock(return_value={"ok": True})
        self.s.control_undo = mock.Mock(return_value={"done": [], "failed": []})
        for server, path, key in ((control, "/ping", ("X-PCB-Key", self.s.ctrl_key(self.s.SECRET))),
                                  (self.panel.httpd, "/api/action", ("X-PCB-Panel", self.panel.key))):
            self.assertEqual(server.server_address[0], "127.0.0.1")
            for headers, status in (([("Content-Length", "-1")], 400), ([("Content-Length", "1000001")], 413),
                                    ([("Content-Length", "2"), ("Content-Length", "2")], 400),
                                    ([("Transfer-Encoding", "chunked")], 400), ([("Content-Length", "10")], 400)):
                with self.subTest(path=path, headers=headers):
                    response = self.request(server, path, headers, key=key)
                    self.assertIn(str(status).encode(), response.split(b"\r\n", 1)[0])
            for body in (b"[]", b"bad-json"):
                self.assertIn(b"400", self.request(server, path, [("Content-Length", str(len(body)))], body, key=key))
            self.assertIn(b"403", self.request(server, path, [("Content-Length", "2")]))
            self.assertIn(b"200", self.request(server, path, [("Content-Length", "2")], key=key))
        self.panel.action.assert_called_once_with("", {})
        key = ("X-PCB-Key", self.s.ctrl_key(self.s.SECRET))
        body = b'{"ids":["test-only"]}'
        self.assertIn(b"200", self.request(control, "/undo", [("Content-Length", str(len(body)))], body, key=key))
        self.s.control_undo.assert_called_once_with(["test-only"])

    def test_ephemeral_panel_start_is_idempotent_and_stop_cleans_url(self):
        first = self.panel.start()
        server, thread = self.panel.httpd, self.panel.http_thread
        self.addCleanup(self.stop_server, server, thread)
        self.assertGreater(first, 0)
        self.assertEqual(self.panel.start(), first)
        self.assertIs(self.panel.httpd, server)
        self.panel.stop()
        self.assertIsNone(self.panel.httpd)
        self.assertEqual(self.panel.port, 0)
        self.assertFalse(thread.is_alive())
        self.assertEqual(server.socket.fileno(), -1)
        self.assertFalse((self.s.LOGS / "panel_url.txt").exists())

    def test_control_and_panel_start_failure_close_listener(self):
        original, created = H.BoundedHTTPServer, []
        def create(*args, **kwargs):
            server = original(*args, **kwargs)
            created.append(server)
            return server
        for module, start in ((H, self.s.start_control), (self.pmod, self.panel.start)):
            with mock.patch.object(module, "BoundedHTTPServer", side_effect=create), \
                    mock.patch.object(threading.Thread, "start", side_effect=RuntimeError("start failure")):
                with self.assertRaises(RuntimeError):
                    start()
            self.assertEqual(created[-1].socket.fileno(), -1)
        self.assertIsNone(self.panel.httpd)
        self.assertIsNone(self.panel.http_thread)
        self.assertEqual(self.panel.port, 0)

    def test_control_and_panel_thread_constructor_failure_close_listener(self):
        original, created = H.BoundedHTTPServer, []
        def create(*args, **kwargs):
            server = original(*args, **kwargs)
            created.append(server)
            return server
        try:
            for module, start in ((H, self.s.start_control), (self.pmod, self.panel.start)):
                with self.subTest(start=start.__name__):
                    with mock.patch.object(module, "BoundedHTTPServer", side_effect=create), \
                            mock.patch.object(threading, "Thread", side_effect=RuntimeError("constructor failure")):
                        with self.assertRaises(RuntimeError):
                            start()
                    self.assertEqual(created[-1].socket.fileno(), -1)
            self.assertIsNone(self.panel.httpd)
            self.assertIsNone(self.panel.http_thread)
            self.assertEqual(self.panel.port, 0)
        finally:
            # Keep a deliberately failing regression from leaking listeners or
            # calling shutdown() on an HTTP server that never entered serve_forever.
            for server in created:
                server.server_close()
            self.panel.httpd, self.panel.http_thread, self.panel.port = None, None, 0

    def test_panel_and_control_shutdown_close_partial_requests(self):
        control = self.start_control()
        self.panel.start()
        panel, panel_thread = self.panel.httpd, self.panel.http_thread
        for server, stop in ((control, lambda: self.stop_server(control, control.pcbridge_thread)),
                             (panel, self.panel.stop)):
            peer = self.connect(server)
            peer.sendall(b"POST / HTTP/1.0\r\n")
            self.assertTrue(wait_for(lambda: bool(server.input_timers)))
            stop()
            self.assertEqual(server.requests, set())
            self.assertEqual(server.input_timers, {})
            self.assertEqual(server.request_threads, set())
            self.receive(peer)
        self.assertFalse(panel_thread.is_alive())

    def test_failed_panel_cleanup_retains_ownership_for_retry(self):
        self.panel.start()
        server = self.panel.httpd
        original, calls = server.server_close, []
        def close():
            calls.append(True)
            original()
            if len(calls) == 1:
                raise OSError("mocked close failure")
        with mock.patch.object(server, "server_close", side_effect=close):
            with self.assertRaises(OSError):
                self.panel.stop()
            self.assertIs(self.panel.httpd, server)
            self.panel.stop()
        self.assertIsNone(self.panel.httpd)

    def test_start_stop_race_keeps_and_closes_the_new_panel_listener(self):
        created, release, servers = threading.Event(), threading.Event(), []
        original = self.pmod.BoundedHTTPServer
        def create(*args, **kwargs):
            server = original(*args, **kwargs)
            servers.append(server)
            created.set()
            release.wait(3)
            return server
        errors = []
        def start():
            try:
                self.panel.start()
            except Exception as error:
                errors.append(error)
        with mock.patch.object(self.pmod, "BoundedHTTPServer", side_effect=create):
            starter = threading.Thread(target=start)
            stopper = threading.Thread(target=self.panel.stop)
            starter.start()
            try:
                self.assertTrue(created.wait(2))
                stopper.start()
            finally:
                release.set()
                starter.join(5)
                if stopper.ident is not None:
                    stopper.join(5)
        self.assertFalse(starter.is_alive() or stopper.is_alive())
        self.assertEqual(errors, [])
        self.assertIsNone(self.panel.httpd)
        self.assertEqual(servers[0].socket.fileno(), -1)

    def test_server_main_finally_covers_app_and_control_startup_failure(self):
        tree = ast.parse((SERVER / "server.py").read_text(encoding="utf-8-sig"))
        main = next(node for node in tree.body if isinstance(node, ast.If) and "__name__" in ast.unparse(node.test))
        code = compile(ast.Module(body=main.body, type_ignores=[]), "server-main-test", "exec")
        for control_failure in (False, True):
            control, stop = mock.Mock(), mock.Mock()
            start = mock.Mock(side_effect=RuntimeError("control failure")) if control_failure else mock.Mock(return_value=control)
            mcp = types.SimpleNamespace(streamable_http_app=mock.Mock(side_effect=RuntimeError("app failure")))
            with mock.patch.dict(sys.modules, {"uvicorn": types.SimpleNamespace()}):
                with self.assertRaises(RuntimeError):
                    exec(code, {"start_control": start, "_stop_all_jobs": stop, "mcp": mcp})
            stop.assert_called_once()
            if not control_failure:
                control.shutdown.assert_called_once()
                control.server_close.assert_called_once()
                control.pcbridge_thread.join.assert_called_once()
