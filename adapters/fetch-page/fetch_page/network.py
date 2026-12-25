"""The network as the wrapper uses it: host name lookups, and requests bounded by the wall clock."""

import contextlib
import http.client
import socket
import ssl
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import override
from urllib.parse import urlsplit

from adapters.shared.proxy import (
    Proxy,
    proxy_authorization,
    socks_connection,
    tunnel_connection,
)
from adapters.shared.responses import MAX_BODY_BYTES, Response
from fetch_page.destination import DEFAULT_PORTS, Refused, Resolve
from fetch_page.page import wants_body

RESOLVE_TIMEOUT_SECONDS = 10.0
"""The most one host name lookup under `direct` may take."""
_CHUNK = 64 * 1024


@dataclass(frozen=True)
class Request:
    """One GET: the URL, the headers to send, and where to connect."""

    url: str
    headers: Mapping[str, str]
    addresses: tuple[str, ...] | None
    """Under `direct`, the checked addresses of the URL's host, the only ones to connect to.
    `None` behind a proxy, which resolves the name itself."""
    timeout: float
    """Seconds the request may take, its body included."""


type Fetch = Callable[[Request], Response]
"""Sends a request. Raises `OSError` or `http.client.HTTPException`."""


def system_resolve(host: str, port: int) -> list[str]:
    """`host`'s addresses through the container's resolver, within `RESOLVE_TIMEOUT_SECONDS`.
    Raises `OSError` (`TimeoutError` when the resolver takes too long)."""

    def lookup() -> list[str]:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        return [str(info[4][0]) for info in infos]

    return _within(RESOLVE_TIMEOUT_SECONDS, lookup, lambda: None)


@dataclass(frozen=True)
class Network:
    """How the wrapper reaches the web. Tests and a replay answer in its place."""

    fetch: Fetch
    resolve: Resolve = system_resolve


def live_fetch(proxy: Proxy | None) -> Fetch:
    """A `Fetch` over the network: to the checked addresses under `direct`, else through
    `proxy`. The whole request, connecting and the body included, takes at most the request's
    timeout by the wall clock: a server that answers a byte at a time can't stretch it."""

    def fetch(request: Request) -> Response:
        deadline = time.monotonic() + request.timeout
        target, headers = _target_and_headers(request, proxy)
        connection = _connection(request, proxy)
        opened: list[socket.socket] = []

        def exchange() -> Response:
            try:
                connection.connect()
                sock = connection.sock
                if sock is not None:
                    opened.append(sock)
                _settimeout(sock, deadline)
                connection.request("GET", target, headers=headers)
                response = connection.getresponse()
                names = {name.lower(): value for name, value in response.getheaders()}
                body = b""
                if wants_body(response.status, names):
                    body = _read_body(response, sock, deadline)
                return Response(response.status, names, body)
            finally:
                connection.close()

        def abort() -> None:
            for sock in opened:
                with contextlib.suppress(OSError):
                    sock.shutdown(socket.SHUT_RDWR)

        return _within(request.timeout, exchange, abort)

    return fetch


def _target_and_headers(request: Request, proxy: Proxy | None) -> tuple[str, dict[str, str]]:
    """What the request line asks for, and the headers to send with it."""
    parts = urlsplit(request.url)
    target = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
    headers = dict(request.headers)
    if proxy is not None and proxy.scheme == "http" and parts.scheme == "http":
        # A plain-HTTP request goes to an HTTP proxy in absolute form, without userinfo.
        target = f"http://{_authority(parts.hostname or '', parts.port or 80, 80)}{target}"
        headers.update(proxy_authorization(proxy))
    return target, headers


def _within[T](seconds: float, work: Callable[[], T], abort: Callable[[], None]) -> T:
    """`work()`'s result, or `TimeoutError` once `seconds` have passed, after calling `abort`
    to make the abandoned `work` give up. Socket timeouts bound each call, not their sum."""
    results: list[T] = []
    errors: list[BaseException] = []

    def target() -> None:
        try:
            results.append(work())
        except BaseException as error:  # noqa: BLE001 - the waiting thread raises it
            errors.append(error)

    worker = threading.Thread(target=target, daemon=True)
    worker.start()
    worker.join(seconds)
    if worker.is_alive():
        abort()
        raise TimeoutError
    if errors:
        raise errors[0]
    return results[0]


def _settimeout(sock: socket.socket | None, deadline: float) -> None:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError
    if sock is not None:
        sock.settimeout(remaining)


def _read_body(
    response: http.client.HTTPResponse, sock: socket.socket | None, deadline: float
) -> bytes:
    """At most `MAX_BODY_BYTES + 1` bytes of the body, before `deadline`."""
    chunks: list[bytes] = []
    size = 0
    # http.client closes the socket once the body is complete, so check before touching it.
    while size <= MAX_BODY_BYTES and not response.isclosed():
        _settimeout(sock, deadline)
        chunk = response.read(min(_CHUNK, MAX_BODY_BYTES + 1 - size))
        if not chunk:
            break
        chunks.append(chunk)
        size += len(chunk)
    return b"".join(chunks)


def _authority(host: str, port: int, default: int) -> str:
    name = f"[{host}]" if ":" in host else host
    return name if port == default else f"{name}:{port}"


def _connection(request: Request, proxy: Proxy | None) -> http.client.HTTPConnection:
    """The connection `request` takes: to its checked addresses, or through `proxy`."""
    parts = urlsplit(request.url)
    host = parts.hostname or ""
    port = parts.port or DEFAULT_PORTS[parts.scheme]
    timeout = request.timeout
    tls = ssl.create_default_context() if parts.scheme == "https" else None
    if proxy is None:
        checked = request.addresses
        if checked is None or len(checked) == 0:
            raise Refused(f"{host} has no checked address")
        return _Connection(
            host, port, timeout=timeout, tls=tls, opener=lambda t: _connect_any(checked, port, t)
        )
    if proxy.scheme == "socks5h":
        return _Connection(
            host,
            port,
            timeout=timeout,
            tls=tls,
            opener=lambda t: socks_connection(proxy, host, port, t),
        )
    if tls is None:
        # Plain HTTP through an HTTP proxy: the request goes to the proxy, in absolute form.
        return _Connection(
            host,
            port,
            timeout=timeout,
            tls=None,
            opener=lambda t: socket.create_connection((proxy.host, proxy.port), t),
        )
    return tunnel_connection(proxy, host, port, timeout=timeout, tls=tls)


class _Connection(http.client.HTTPConnection):
    """HTTP or HTTPS to `host` over a socket `opener` makes: to checked addresses, or through
    a SOCKS proxy. The `Host` header and the TLS server name are `host` itself."""

    def __init__(
        self,
        host: str,
        port: int,
        *,
        timeout: float,
        tls: ssl.SSLContext | None,
        opener: Callable[[float], socket.socket],
    ) -> None:
        super().__init__(host, port, timeout=timeout)
        self._open_timeout = timeout
        self._tls = tls
        self._opener = opener

    @override
    def connect(self) -> None:
        sock = self._opener(self._open_timeout)
        if self._tls is not None:
            try:
                sock = self._tls.wrap_socket(sock, server_hostname=self.host)
            except BaseException:
                sock.close()
                raise
        self.sock = sock


def _connect_any(addresses: Sequence[str], port: int, timeout: float) -> socket.socket:
    """A connection to the first of `addresses` that answers, all of them within `timeout`."""
    deadline = time.monotonic() + timeout
    failure: OSError | None = None
    for address in addresses:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        try:
            return socket.create_connection((address, port), remaining)
        except OSError as error:
            failure = error
    raise failure or OSError("no address to connect to")
