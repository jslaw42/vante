"""A fake proxy at the TCP level, for testing that proxied runs really go through it.

`FakeProxy` is an `httpcore2.AsyncNetworkBackend`: every TCP connection vante opens is a
connection to the proxy. It answers the SOCKS5 handshake or the HTTP CONNECT request, records
the target the client asks for, and hands each HTTP/1.1 request it then receives to an
httpx2-style handler. It skips TLS, or with `server_tls` runs the handshake in memory, so that the
client really checks a certificate. Nothing touches the network.
"""

import ipaddress
import ssl
import struct
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, override

import httpcore2
import httpx2

FAILURE = "fake_failure"
"""The response extension a handler sets to fail the exchange: ``hang`` never answers (the
client's read times out), ``drop`` sends the response's content and then closes the connection
before the body is complete."""


@dataclass(frozen=True)
class Tunnel:
    """A SOCKS5 or HTTP CONNECT the proxy received: where the client asked it to connect."""

    host: str
    port: int
    by_name: bool
    """Whether the client sent a name for the proxy to resolve, not an address."""


@dataclass
class FakeProxy(httpcore2.AsyncNetworkBackend):
    """A proxy that answers requests with `handler`, or refuses every connection."""

    handler: Callable[[httpx2.Request], httpx2.Response]
    protocol: str = "socks5"
    """``socks5``, ``http`` (HTTP CONNECT), or ``direct`` (no proxy handshake)."""
    reachable: bool = True
    refusal: str = "[Errno 61] Connection refused"
    """The error a connection to an unreachable proxy fails with."""
    server_tls: ssl.SSLContext | None = None
    """The server side of every TLS handshake; `None` skips the handshake."""
    refusals: int = 0
    """How many of the next connections are refused, as if the proxy were unreachable."""
    tcp_connects: list[tuple[str, int]] = field(default_factory=list)
    """Every TCP connection opened through this network: (host, port)."""
    credentials: list[tuple[str, str]] = field(default_factory=list)
    """The SOCKS5 username and password of each connection that sent them."""
    authorizations: list[str] = field(default_factory=list)
    """The Proxy-Authorization header of each HTTP CONNECT that sent one."""
    tunnels: list[Tunnel] = field(default_factory=list)
    requests: list[httpx2.Request] = field(default_factory=list)
    """The HTTP requests that came through the proxy, with the URL of their target."""

    def sync_backend(self) -> httpcore2.NetworkBackend:
        """An `httpcore2.NetworkBackend` view of this proxy for `chat_model(..., network=...)`."""
        return _SyncFakeProxy(self)

    @override
    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> httpcore2.AsyncNetworkStream:
        self.tcp_connects.append((host, port))
        if self.refuses():
            raise httpcore2.ConnectError(self.refusal)
        return _ProxyStream(_ProxySession(self, host, port))

    @override
    async def sleep(self, seconds: float) -> None:
        pass

    def refuses(self) -> bool:
        """Whether the connection being opened is refused."""
        if not self.reachable:
            return True
        if self.refusals > 0:
            self.refusals -= 1
            return True
        return False


class _SyncFakeProxy(httpcore2.NetworkBackend):
    def __init__(self, proxy: FakeProxy) -> None:
        self._proxy = proxy

    @override
    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> httpcore2.NetworkStream:
        self._proxy.tcp_connects.append((host, port))
        if self._proxy.refuses():
            raise httpcore2.ConnectError(self._proxy.refusal)
        return _SyncProxyStream(_ProxySession(self._proxy, host, port))

    @override
    def sleep(self, seconds: float) -> None:
        pass


class _SyncProxyStream(httpcore2.NetworkStream):
    def __init__(self, session: "_ProxySession") -> None:
        self._session = session

    @override
    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        self._session.write(buffer)

    @override
    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        if self._session.hangs():
            raise httpcore2.ReadTimeout("timed out")
        return self._session.read(max_bytes)

    @override
    def close(self) -> None:
        pass

    @override
    def start_tls(
        self,
        ssl_context: ssl.SSLContext,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> httpcore2.NetworkStream:
        self._session.start_tls(ssl_context, server_hostname)
        return self  # Sent in the clear; without an ssl_object the client speaks HTTP/1.1.

    @override
    def get_extra_info(self, info: str) -> Any:
        return False if info == "is_readable" else None


class _ProxyStream(httpcore2.AsyncNetworkStream):
    def __init__(self, session: "_ProxySession") -> None:
        self._session = session

    @override
    async def write(self, buffer: bytes, timeout: float | None = None) -> None:
        self._session.write(buffer)

    @override
    async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        if self._session.hangs():
            raise httpcore2.ReadTimeout("timed out")
        return self._session.read(max_bytes)

    @override
    async def aclose(self) -> None:
        pass

    @override
    async def start_tls(
        self,
        ssl_context: ssl.SSLContext,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> httpcore2.AsyncNetworkStream:
        self._session.start_tls(ssl_context, server_hostname)
        return self  # Sent in the clear; without an ssl_object the client speaks HTTP/1.1.

    @override
    def get_extra_info(self, info: str) -> Any:
        return False if info == "is_readable" else None


class _ProxySession:
    def __init__(self, proxy: FakeProxy, host: str, port: int) -> None:
        self._proxy = proxy
        self._incoming = b""
        self._outgoing = b""
        self.tls = False
        """Whether the client started TLS: the request's URL is then https, else http."""
        self.failure: str | None = None
        """How the handler's last response fails: ``hang`` or ``drop`` (see `FAILURE`)."""
        if proxy.protocol == "direct":
            self._state = "http"
            self._target: Tunnel | None = Tunnel(
                host=host, port=port, by_name=not _is_address(host)
            )
        else:
            self._state = "greeting" if proxy.protocol == "socks5" else "http-connect"
            self._target = None

    def start_tls(self, client: ssl.SSLContext, hostname: str | None) -> None:
        if self._proxy.server_tls is not None:
            try:
                _handshake(client, self._proxy.server_tls, hostname)
            except ssl.SSLError as error:
                raise httpcore2.ConnectError(error) from error  # as httpcore2's backends do
        self.tls = True

    def write(self, buffer: bytes) -> None:
        self._incoming += buffer
        self._outgoing += self._answer()

    def hangs(self) -> bool:
        """Whether a read would wait forever: everything sent, and the answer never comes."""
        return self.failure == "hang" and not self._outgoing

    def read(self, max_bytes: int) -> bytes:
        data, self._outgoing = self._outgoing[:max_bytes], self._outgoing[max_bytes:]
        return data

    def _answer(self) -> bytes:
        data = self._incoming
        if self._state == "http-connect":
            head, separator, self._incoming = data.partition(b"\r\n\r\n")
            if not separator:
                self._incoming = data
                return b""
            request_line, *header_lines = head.decode().split("\r\n")
            method, authority, _ = request_line.split(" ")
            assert method == "CONNECT"
            host, _, port = authority.rpartition(":")
            host = host.removeprefix("[").removesuffix("]")
            self._proxy.authorizations += [
                line.split(": ", 1)[1]
                for line in header_lines
                if line.lower().startswith("proxy-authorization:")
            ]
            self._target = Tunnel(host=host, port=int(port), by_name=not _is_address(host))
            self._proxy.tunnels.append(self._target)
            self._state = "http"
            return b"HTTP/1.1 200 Connection established\r\n\r\n"
        if self._state == "greeting":
            # VER NMETHODS METHODS...: choose username/password when offered.
            methods = data[2 : 2 + data[1]]
            self._incoming = b""
            if 2 in methods:
                self._state = "auth"
                return b"\x05\x02"
            self._state = "connect"
            return b"\x05\x00"
        if self._state == "auth":
            # VER ULEN UNAME PLEN PASSWD
            ulen = data[1]
            username = data[2 : 2 + ulen].decode()
            plen = data[2 + ulen]
            password = data[3 + ulen : 3 + ulen + plen].decode()
            self._proxy.credentials.append((username, password))
            self._incoming = b""
            self._state = "connect"
            return b"\x01\x00"
        if self._state == "connect":
            # VER CMD RSV ATYP ADDR PORT
            assert data[:3] == b"\x05\x01\x00", "only CONNECT is supported"
            if data[3] == 3:
                length = data[4]
                host, rest = data[5 : 5 + length].decode(), data[5 + length :]
            else:
                size = 4 if data[3] == 1 else 16
                host = str(ipaddress.ip_address(data[4 : 4 + size]))
                rest = data[4 + size :]
            (port,) = struct.unpack("!H", rest[:2])
            self._target = Tunnel(host=host, port=port, by_name=data[3] == 3)
            self._proxy.tunnels.append(self._target)
            self._incoming = b""
            self._state = "http"
            return b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00"
        return self._http()

    def _http(self) -> bytes:
        head, separator, body = self._incoming.partition(b"\r\n\r\n")
        if not separator:
            return b""
        request_line, *header_lines = head.decode().split("\r\n")
        headers = [(k, v) for k, _, v in (line.partition(": ") for line in header_lines)]
        length = next((int(v) for k, v in headers if k.lower() == "content-length"), 0)
        if len(body) < length:
            return b""
        self._incoming = body[length:]
        method, target, _ = request_line.split(" ")
        assert self._target is not None
        request = httpx2.Request(
            method,
            f"{'https' if self.tls else 'http'}://{_url_host(self._target.host)}"
            f":{self._target.port}{target}",
            headers=headers,
            content=body[:length],
        )
        self._proxy.requests.append(request)
        response = self._proxy.handler(request)
        self.failure = response.extensions.get(FAILURE)
        if self.failure == "hang":
            return b""
        content = response.read()
        # A dropped connection promises one byte more than it sends before it closes.
        length = len(content) + (1 if self.failure == "drop" else 0)
        lines = [f"HTTP/1.1 {response.status_code} {response.reason_phrase}"]
        lines += [f"{k}: {v}" for k, v in response.headers.items() if k != "content-length"]
        lines.append(f"content-length: {length}")
        return ("\r\n".join(lines) + "\r\n\r\n").encode() + content


def _handshake(client: ssl.SSLContext, server: ssl.SSLContext, hostname: str | None) -> None:
    """A TLS handshake in memory; raises the client's `ssl.SSLError` if it refuses the server."""
    to_client, to_server = ssl.MemoryBIO(), ssl.MemoryBIO()
    client_side = client.wrap_bio(to_client, to_server, server_hostname=hostname)
    server_side = server.wrap_bio(to_server, to_client, server_side=True)
    pending = [client_side, server_side]
    while pending:
        side = pending.pop(0)
        try:
            side.do_handshake()
        except ssl.SSLWantReadError:
            pending.append(side)


def _is_address(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def _url_host(host: str) -> str:
    """`host` as a URL spells it: an IPv6 address in brackets."""
    return f"[{host}]" if ":" in host else host
