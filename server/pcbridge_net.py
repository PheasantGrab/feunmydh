"""Validate DNS at the connection boundary and connect to the resulting numeric IP."""
import ipaddress
import socket
import ssl

import anyio
import httpcore
import httpx
from httpcore._backends.anyio import AnyIOBackend


def checked_addresses(host, port=443, allow_lan=False):
    if not host:
        raise ValueError("A URL must have a hostname")
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    addresses = []
    for _, _, _, _, sockaddr in infos:
        raw = str(sockaddr[0]).split("%", 1)[0]
        ip = ipaddress.ip_address(raw)
        ip = getattr(ip, "ipv4_mapped", None) or ip
        if ip.is_multicast or ip.is_unspecified or not allow_lan and not (ip.is_loopback or ip.is_global):
            raise ValueError(f"Local/non-public address blocked: {ip}")
        if str(ip) not in addresses:
            addresses.append(str(ip))
    if not addresses:
        raise ValueError("DNS returned no usable addresses")
    return addresses


class PinnedBackend(httpcore.AsyncNetworkBackend):
    def __init__(self, allow_lan=False, backend=None, resolver=None):
        self.allow_lan = allow_lan
        self.backend = backend or AnyIOBackend()
        self.resolver = resolver or checked_addresses

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        try:
            return await self._connect(host, port, timeout, local_address, socket_options)
        except TimeoutError as e:
            raise httpcore.ConnectTimeout("DNS/connection timeout") from e

    async def _connect(self, host, port, timeout, local_address, socket_options):
        with anyio.fail_after(timeout):
            addresses = await anyio.to_thread.run_sync(
                lambda: self.resolver(host, port, self.allow_lan), abandon_on_cancel=True)
            last_error = None
            for address in addresses:
                try:
                    stream = await self.backend.connect_tcp(address, port, timeout, local_address, socket_options)
                except (OSError, httpcore.ConnectError, httpcore.ConnectTimeout) as e:
                    last_error = e
                    continue
                peer = stream.get_extra_info("server_addr")
                try:
                    actual = ipaddress.ip_address(str(peer[0]).split("%", 1)[0]) if peer else None
                    actual = getattr(actual, "ipv4_mapped", None) or actual
                    if actual != ipaddress.ip_address(address):
                        raise ValueError("Connected peer differs from the validated IP")
                except BaseException:
                    await stream.aclose()
                    raise
                return stream
            raise httpcore.ConnectError("No validated address could be reached") from last_error

    async def connect_unix_socket(self, *args, **kwargs):
        raise ValueError("Unix sockets are not supported for web URLs")

    async def sleep(self, seconds):
        await anyio.sleep(seconds)


_ERRORS = {getattr(httpcore, name): getattr(httpx, name) for name in
           ("ConnectTimeout", "ReadTimeout", "WriteTimeout", "PoolTimeout", "ConnectError",
            "ReadError", "WriteError", "RemoteProtocolError", "LocalProtocolError", "UnsupportedProtocol")}


def _httpx_error(error, request):
    for source, target in _ERRORS.items():
        if isinstance(error, source):
            return target(str(error), request=request)
    return error


class _ResponseStream(httpx.AsyncByteStream):
    def __init__(self, stream, request):
        self.stream, self.request = stream, request

    async def __aiter__(self):
        try:
            async for chunk in self.stream:
                yield chunk
        except tuple(_ERRORS) as e:
            raise _httpx_error(e, self.request) from e

    async def aclose(self):
        await self.stream.aclose()


class PinnedTransport(httpx.AsyncBaseTransport):
    def __init__(self, allow_lan=False, backend=None):
        self.pool = httpcore.AsyncConnectionPool(
            ssl_context=ssl.create_default_context(), network_backend=backend or PinnedBackend(allow_lan),
            max_connections=20, max_keepalive_connections=10)

    async def handle_async_request(self, request):
        if request.url.scheme not in ("http", "https") or request.url.username or request.url.password:
            raise ValueError("Only http(s) URLs without embedded credentials are supported")
        core_request = httpcore.Request(
            method=request.method,
            url=httpcore.URL(scheme=request.url.raw_scheme, host=request.url.raw_host,
                             port=request.url.port, target=request.url.raw_path),
            headers=request.headers.raw, content=request.stream, extensions=request.extensions)
        try:
            response = await self.pool.handle_async_request(core_request)
        except tuple(_ERRORS) as e:
            raise _httpx_error(e, request) from e
        return httpx.Response(response.status, headers=response.headers,
                              stream=_ResponseStream(response.stream, request), extensions=response.extensions)

    async def aclose(self):
        await self.pool.aclose()
