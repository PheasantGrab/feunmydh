import datetime
import ipaddress
import socket
import ssl
import threading
import time
import types
import unittest
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from unittest import mock

import anyio
import httpcore
import httpx

from repair_support import temporary
import pcbridge_http as H
import pcbridge_net as N


def addresses(*values):
    return [(socket.AF_INET6 if ":" in value else socket.AF_INET, socket.SOCK_STREAM, 6, "", (value, 443))
            for value in values]


class Stream:
    def __init__(self, peer):
        self.peer = peer
        self.aclose = mock.AsyncMock()

    def get_extra_info(self, name):
        return (self.peer, 443) if name == "server_addr" else None


class Pinning(unittest.TestCase):
    def test_address_policy_keeps_loopback_but_rejects_private_and_mixed_dns(self):
        for value in ("127.0.0.1", "::1", "::ffff:127.0.0.1", "8.8.8.8", "2606:4700:4700::1111"):
            with mock.patch.object(N.socket, "getaddrinfo", return_value=addresses(value)):
                result = N.checked_addresses("example.test")
                ip = ipaddress.ip_address(value)
                self.assertEqual(result, [str(getattr(ip, "ipv4_mapped", None) or ip)])
        for values in (("10.0.0.5",), ("169.254.169.254",), ("0.0.0.0",), ("224.0.0.1",),
                       ("fc00::1",), ("8.8.8.8", "192.168.1.1"), ("::ffff:10.0.0.5",)):
            with mock.patch.object(N.socket, "getaddrinfo", return_value=addresses(*values)):
                with self.assertRaises(ValueError):
                    N.checked_addresses("example.test")
        with mock.patch.object(N.socket, "getaddrinfo", return_value=addresses("10.0.0.5")):
            self.assertEqual(N.checked_addresses("example.test", allow_lan=True), ["10.0.0.5"])
        for values in ((), ("0.0.0.0",), ("224.0.0.1",)):
            with mock.patch.object(N.socket, "getaddrinfo", return_value=addresses(*values)):
                with self.assertRaises(ValueError):
                    N.checked_addresses("example.test", allow_lan=True)

    def test_connect_uses_only_one_resolved_numeric_address_not_hostname(self):
        stream = Stream("8.8.8.8")
        backend = types.SimpleNamespace(connect_tcp=mock.AsyncMock(return_value=stream))
        resolver = mock.Mock(side_effect=[["8.8.8.8"], ["10.0.0.5"]])
        pinned = N.PinnedBackend(backend=backend, resolver=resolver)
        result = anyio.run(lambda: pinned.connect_tcp("rebind.test", 443, timeout=1))
        self.assertIs(result, stream)
        resolver.assert_called_once_with("rebind.test", 443, False)
        self.assertEqual(backend.connect_tcp.call_args.args[:2], ("8.8.8.8", 443))

    def test_peer_mismatch_is_closed_and_never_accepted(self):
        stream = Stream("10.0.0.5")
        backend = types.SimpleNamespace(connect_tcp=mock.AsyncMock(return_value=stream))
        pinned = N.PinnedBackend(backend=backend, resolver=lambda *args: ["8.8.8.8"])
        with self.assertRaises(ValueError):
            anyio.run(lambda: pinned.connect_tcp("example.test", 443, timeout=1))
        stream.aclose.assert_awaited_once()

    def test_validated_fallback_address_and_dns_timeout(self):
        stream = Stream("1.1.1.1")
        backend = types.SimpleNamespace(connect_tcp=mock.AsyncMock(side_effect=[OSError("first IP failed"), stream]))
        pinned = N.PinnedBackend(backend=backend, resolver=lambda *args: ["8.8.8.8", "1.1.1.1"])
        self.assertIs(anyio.run(lambda: pinned.connect_tcp("example.test", 443, timeout=1)), stream)
        self.assertEqual([call.args[0] for call in backend.connect_tcp.call_args_list], ["8.8.8.8", "1.1.1.1"])
        entered, release, finished = threading.Event(), threading.Event(), threading.Event()
        def resolve(*args):
            entered.set()
            try:
                release.wait(2)
                return ["127.0.0.1"]
            finally:
                finished.set()
        backend.connect_tcp.reset_mock()
        pinned = N.PinnedBackend(backend=backend, resolver=resolve)
        try:
            start = time.monotonic()
            with self.assertRaises(httpcore.ConnectTimeout):
                anyio.run(lambda: pinned.connect_tcp("slow.test", 443, timeout=0.1))
            self.assertLess(time.monotonic() - start, 1)
            self.assertTrue(entered.is_set())
            backend.connect_tcp.assert_not_called()
        finally:
            release.set()
            self.assertTrue(finished.wait(3))

    def test_transport_rejects_credentials_and_unsupported_schemes(self):
        async def exercise():
            transport = N.PinnedTransport()
            try:
                for url in ("file:///test", "ftp://example.test/test", "http://user:password@example.test/"):
                    with self.assertRaises(ValueError):
                        await transport.handle_async_request(httpx.Request("GET", url))
            finally:
                await transport.aclose()
        anyio.run(exercise)

    def test_default_tls_context_still_requires_valid_chain_and_hostname(self):
        transport = N.PinnedTransport()
        self.assertEqual(transport.pool._ssl_context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(transport.pool._ssl_context.check_hostname)
        anyio.run(transport.aclose)

    def test_httpcore_error_types_are_translated_without_losing_request(self):
        request = httpx.Request("GET", "http://example.test/")
        error = N._httpx_error(httpcore.ConnectTimeout("test-only timeout"), request)
        self.assertIsInstance(error, httpx.ConnectTimeout)
        self.assertIs(error.request, request)
        class FailedStream:
            def __aiter__(self):
                async def chunks():
                    yield b"prefix"
                    raise httpcore.ReadTimeout("test-only read timeout")
                return chunks()
            async def aclose(self):
                pass
        async def exercise():
            stream = N._ResponseStream(FailedStream(), request)
            with self.assertRaises(httpx.ReadTimeout) as caught:
                async for _ in stream:
                    pass
            self.assertIs(caught.exception.request, request)
            await stream.aclose()
        anyio.run(exercise)


class TLSHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.server.finish_input(self.connection)
        self.server.hosts.append(self.headers.get("Host"))
        redirect = self.path == "/redirect"
        self.send_response(302 if redirect else 200)
        if redirect:
            self.send_header("Location", "http://blocked.test/private")
        body = b"" if redirect else b"test-only TLS response"
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class NativeTLS(unittest.TestCase):
    """Ephemeral test certificate/key in the isolated root; never inspect live keys."""
    def setUp(self):
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.x509.oid import NameOID
        self.tmp = temporary()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "PCBridge isolated TLS test")])
        now = datetime.datetime.now(datetime.timezone.utc)
        cert = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject).public_key(key.public_key())
                .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(days=1))
                .not_valid_after(now + datetime.timedelta(days=1))
                .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
                .add_extension(x509.SubjectAlternativeName([x509.DNSName("pinned.test")]), critical=False)
                .sign(key, hashes.SHA256()))
        cert_path, key_path = root / "test-cert.pem", root / "test-key.pem"
        cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                               serialization.NoEncryption()))
        self.cert_path = cert_path
        server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server_context.load_cert_chain(cert_path, key_path)
        self.sni, self.resolutions = [], []
        server_context.set_servername_callback(lambda sock, name, context: self.sni.append(name))
        self.server = H.BoundedHTTPServer(("127.0.0.1", 0), TLSHandler, read_timeout=1)
        self.server.hosts = []
        self.server.socket = server_context.wrap_socket(self.server.socket, server_side=True)
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop)

    def stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(3)
        self.assertFalse(self.thread.is_alive())
        self.assertEqual(self.server.requests, set())

    def resolver(self, host, port, allow_lan):
        self.resolutions.append(host)
        values = addresses("10.0.0.5" if host == "blocked.test" else "127.0.0.1")
        with mock.patch.object(N.socket, "getaddrinfo", return_value=values):
            return N.checked_addresses(host, port, allow_lan)

    def get(self, host="pinned.test", path="/", trusted=True):
        context = ssl.create_default_context(cafile=str(self.cert_path)) if trusted else ssl.create_default_context()
        async def exercise():
            backend = N.PinnedBackend(resolver=self.resolver)
            with mock.patch.object(N.ssl, "create_default_context", return_value=context):
                transport = N.PinnedTransport(backend=backend)
            async with httpx.AsyncClient(transport=transport, timeout=2, follow_redirects=True, trust_env=False) as client:
                return await client.get(f"https://{host}:{self.server.server_address[1]}{path}")
        return anyio.run(exercise)

    def test_actual_tls_keeps_original_host_and_sni_while_connecting_to_loopback_ip(self):
        with mock.patch.dict("os.environ", {"HTTPS_PROXY": "http://blocked.test:1", "ALL_PROXY": "http://blocked.test:1"}):
            response = self.get()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b"test-only TLS response")
        self.assertEqual(self.sni, ["pinned.test"])
        self.assertEqual(self.server.hosts, [f"pinned.test:{self.server.server_address[1]}"])
        self.assertEqual(self.resolutions, ["pinned.test"])

    def test_actual_tls_rejects_untrusted_chain_and_wrong_hostname(self):
        with self.assertRaises(httpx.ConnectError):
            self.get(trusted=False)
        with self.assertRaises(httpx.ConnectError):
            self.get(host="wrong.test")
        self.assertEqual(self.server.hosts, [])

    def test_cross_host_redirect_is_validated_and_private_destination_never_connected(self):
        with self.assertRaises(ValueError):
            self.get(path="/redirect")
        self.assertEqual(self.resolutions, ["pinned.test", "blocked.test"])
        self.assertEqual(len(self.server.hosts), 1)
