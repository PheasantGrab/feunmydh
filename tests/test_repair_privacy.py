import ast
import atexit
import io
import logging
import json
import types
import unittest
from unittest import mock

import anyio
import httpx

from repair_support import SERVER, close_server, load_server, temporary


class Privacy(unittest.TestCase):
    def setUp(self):
        self.tmp = temporary()
        self.addCleanup(self.tmp.cleanup)
        self.s = load_server(self.tmp.name)
        self.addCleanup(close_server, self.s)
        atexit.unregister(self.s._stop_all_jobs)
        self.marker = "REPAIR_PRIVATE_TEXT_42"

    def capture(self, name):
        logger = logging.getLogger(name)
        output = io.StringIO()
        handler = logging.StreamHandler(output)
        handler.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
        logger.addHandler(handler)
        old_level, old_propagate = logger.level, logger.propagate
        logger.setLevel(logging.DEBUG)
        logger.propagate = False
        def cleanup():
            logger.removeHandler(handler)
            handler.close()
            logger.setLevel(old_level)
            logger.propagate = old_propagate
        self.addCleanup(cleanup)
        return logger, output

    def test_sdk_logs_keep_exception_class_but_never_request_or_traceback_text(self):
        for name in ("httpx", "httpcore.connection", "mcp.server.lowlevel.server", "mcp.server.fastmcp.tools.tool_manager",
                     "uvicorn.error", "asyncio", "client", "sse_starlette.sse", "websockets.server"):
            with self.subTest(logger=name):
                logger, output = self.capture(name)
                try:
                    raise RuntimeError(self.marker)
                except RuntimeError:
                    logger.error("request https://test.invalid/%s?key=%s failed", self.marker, self.marker,
                                 exc_info=True, stack_info=True)
                text = output.getvalue()
                self.assertNotIn(self.marker, text)
                self.assertNotIn("Traceback", text)
                self.assertNotIn("https://", text)
                self.assertIn("RuntimeError", text)
                self.assertIn("ERROR", text)

    def test_real_mcp_client_logger_cannot_reveal_a_remote_tool_name(self):
        from mcp.client.session import ClientSession
        _, output = self.capture("client")
        session = ClientSession(mock.Mock(), mock.Mock())
        session.list_tools = mock.AsyncMock()
        result = types.SimpleNamespace(structuredContent=None)
        anyio.run(lambda: session._validate_tool_result(self.marker, result))
        self.assertNotIn(self.marker, output.getvalue())
        self.assertIn("details hidden", output.getvalue())

    def test_real_mcp_resource_log_extra_is_redacted_before_a_handler_sees_it(self):
        logger, _ = self.capture("mcp.server.fastmcp.resources.resource_manager")
        records = []
        handler = logging.Handler()
        handler.emit = lambda record: records.append(dict(record.__dict__))
        logger.addHandler(handler)
        self.addCleanup(logger.removeHandler, handler)
        self.addCleanup(handler.close)
        uri = "file:///test-only/" + self.marker
        with self.assertRaises(ValueError):
            anyio.run(lambda: self.s.mcp._resource_manager.get_resource(uri))
        self.assertTrue(records)
        self.assertNotIn(self.marker, json.dumps(records, default=str))
        self.assertIn("uri", records[0])

    def test_real_asgi_trace_does_not_log_request_path_query_or_headers(self):
        from uvicorn.middleware.message_logger import MessageLoggerMiddleware
        logger, output = self.capture("uvicorn.asgi")
        logger.setLevel(5)
        async def app(scope, receive, send):
            await receive()
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"test-only"})
        async def request():
            transport = httpx.ASGITransport(app=MessageLoggerMiddleware(app))
            async with httpx.AsyncClient(transport=transport, trust_env=False) as client:
                response = await client.post("http://test.invalid/" + self.marker + "?key=" + self.marker,
                                             headers={"Authorization": self.marker}, content=self.marker)
                self.assertEqual(response.status_code, 200)
        anyio.run(request)
        self.assertTrue(output.getvalue())
        self.assertNotIn(self.marker, output.getvalue())
        self.assertNotIn("Authorization", output.getvalue())

    def test_redaction_is_idempotent_and_does_not_hide_bridge_metadata(self):
        from pcbridge_privacy import install_private_logging
        factory, make_record = logging.getLogRecordFactory(), logging.Logger.makeRecord
        install_private_logging()
        install_private_logging()
        self.assertIs(logging.getLogRecordFactory(), factory)
        self.assertIs(logging.Logger.makeRecord, make_record)
        logger, output = self.capture("bridge")
        logger.info("safe operation=%s", "read")
        self.assertIn("safe operation=read", output.getvalue())

    def test_real_httpx_mocktransport_info_log_never_contains_url_path_or_query(self):
        _, output = self.capture("httpx")
        async def request():
            transport = httpx.MockTransport(lambda request: httpx.Response(200, text="test-only"))
            async with httpx.AsyncClient(transport=transport, trust_env=False) as client:
                response = await client.get("https://test.invalid/" + self.marker + "?key=" + self.marker)
                self.assertEqual(response.status_code, 200)
        anyio.run(request)
        self.assertNotIn(self.marker, output.getvalue())
        self.assertNotIn("https://", output.getvalue())

    def test_uvicorn_raw_access_logging_is_disabled_in_both_auth_modes(self):
        tree = ast.parse((SERVER / "server.py").read_text(encoding="utf-8-sig"))
        calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                 and isinstance(node.func.value, ast.Name) and node.func.value.id == "uvicorn" and node.func.attr == "run"]
        self.assertEqual(len(calls), 1)
        access = next(keyword.value for keyword in calls[0].keywords if keyword.arg == "access_log")
        self.assertIsInstance(access, ast.Constant)
        self.assertIs(access.value, False)

    def test_auth_rejection_does_not_log_client_controlled_headers_or_method(self):
        for kind in ("http", "websocket"):
            with self.subTest(kind=kind):
                s = self.s
                _, output = self.capture("bridge")
                application = mock.AsyncMock()
                auth = s.TokenAuth(application, s.SECRET)
                scope = {"type": kind, "method": self.marker, "client": ("127.0.0.1", 12345),
                         "path": "/" + self.marker, "query_string": self.marker.encode(),
                         "headers": [(b"authorization", self.marker.encode()),
                                     (b"x-forwarded-for", self.marker.encode()),
                                     (b"user-agent", self.marker.encode())]}
                send = mock.AsyncMock()
                with mock.patch.object(s, "note_client"):
                    anyio.run(lambda: auth(scope, mock.AsyncMock(), send))
                application.assert_not_awaited()
                messages = [item.args[0] for item in send.await_args_list]
                if kind == "http":
                    self.assertEqual(messages[0]["status"], 401)
                else:
                    self.assertEqual(messages, [{"type": "websocket.close", "code": 1008}])
                self.assertIn("AUTH FAIL", output.getvalue())
                self.assertNotIn(self.marker, output.getvalue())

    def test_wrapper_metadata_does_not_contain_arguments_results_or_diff_content_by_default(self):
        s = self.s
        self.assertFalse(s.CONSOLE_CONTENT)
        inputs = {name: self.marker for name in ("command", "code", "text", "keys", "url", "query", "target")}
        inputs.update(headers={"Authorization": self.marker}, arguments={"nested": self.marker})
        self.assertNotIn(self.marker, s._args_text(inputs))
        _, summary, extra = s._result_text({"error": self.marker, "stdout": self.marker, "content": self.marker,
                                           "url": "https://test.invalid/" + self.marker, "result": self.marker})
        self.assertNotIn(self.marker, summary + "\n".join(extra))
        with mock.patch.object(s, "CONSOLE_CONTENT", True):
            self.assertIn(self.marker, "\n".join(s._out_tail("stdout", self.marker)))
