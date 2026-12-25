"""`ADAPTER_PROXY`: its check for a wrapper that hands it to a tool, and a client for one that sends
its own requests, through an HTTP proxy or a SOCKS5 one that resolves names."""

import base64
import http.client
import ipaddress
import socket
import ssl
from collections.abc import Collection, Mapping
from typing import NamedTuple
from urllib.parse import SplitResult, unquote, urlsplit

from adapters.shared.contract import WrapperError

_PROXY_SCHEMES = frozenset({"http", "socks5h"})


class Proxy(NamedTuple):
    """`ADAPTER_PROXY`, parsed."""

    scheme: str
    host: str
    port: int
    username: str | None
    password: str | None


class ProxyError(OSError):
    """The proxy refused or broke the connection. The message never names the proxy."""


def proxy_for_tool(env: Mapping[str, str], schemes: Collection[str]) -> str:
    """`ADAPTER_PROXY` unchanged, for a tool that supports `schemes`, or `""` without a proxy.

    It has no whitespace or line breaks, so it stays one value in the tool's config file.
    """
    value = env.get("ADAPTER_PROXY", "")
    if value:
        _split_proxy(value, schemes)
    return value


def parse_proxy(value: str) -> Proxy:
    """`ADAPTER_PROXY` as the wrapper uses it: an `http` or `socks5h` proxy.

    vante refuses `https` proxies for container adapters (ADR-0021), and `socks5` would resolve
    names locally.
    """
    parts, host = _split_proxy(value, _PROXY_SCHEMES)
    return Proxy(
        scheme=parts.scheme,
        host=host,
        port=parts.port if parts.port is not None else (8080 if parts.scheme == "http" else 1080),
        username=None if parts.username is None else unquote(parts.username),
        password=None if parts.password is None else unquote(parts.password),
    )


def _split_proxy(value: str, schemes: Collection[str]) -> tuple[SplitResult, str]:
    """The proxy URL's parts and its host, its port checked and its scheme one of `schemes`.

    Errors never repeat the value, which may carry credentials.
    """
    if any(char.isspace() or not char.isprintable() for char in value):
        raise WrapperError("ADAPTER_PROXY is not a valid proxy URL")
    try:
        parts = urlsplit(value)
        _ = parts.port
    except ValueError:
        raise WrapperError("ADAPTER_PROXY is not a valid proxy URL") from None
    if parts.hostname is None or parts.hostname == "":
        raise WrapperError("ADAPTER_PROXY is not a valid proxy URL")
    if parts.scheme not in schemes:
        raise WrapperError(f"ADAPTER_PROXY's scheme {parts.scheme or '(none)'!r} isn't supported")
    return parts, parts.hostname


def proxy_authorization(proxy: Proxy) -> dict[str, str]:
    """The `Proxy-Authorization` header an HTTP proxy needs, or none without credentials."""
    if proxy.username is None and proxy.password is None:
        return {}
    credentials = f"{proxy.username or ''}:{proxy.password or ''}".encode()
    return {"Proxy-Authorization": "Basic " + base64.b64encode(credentials).decode()}


def tunnel_connection(
    proxy: Proxy, host: str, port: int, *, timeout: float, tls: ssl.SSLContext
) -> http.client.HTTPSConnection:
    """HTTPS through an HTTP proxy: CONNECT through it, then TLS to the host in the tunnel."""
    connection = http.client.HTTPSConnection(proxy.host, proxy.port, timeout=timeout, context=tls)
    connection.set_tunnel(host, port, headers=proxy_authorization(proxy))
    return connection


def socks_connection(proxy: Proxy, host: str, port: int, timeout: float) -> socket.socket:
    """A socket to `host`:`port` through the SOCKS5 proxy, which resolves the name itself."""
    sock = socket.create_connection((proxy.host, proxy.port), timeout)
    try:
        socks5_connect(sock, host, port, proxy.username, proxy.password)
    except BaseException:
        sock.close()
        raise
    return sock


_SOCKS_REPLIES = {
    1: "general failure",
    2: "connection not allowed",
    3: "network unreachable",
    4: "host unreachable",
    5: "connection refused",
    6: "TTL expired",
    7: "command not supported",
    8: "address type not supported",
}


def socks5_connect(
    sock: socket.socket, host: str, port: int, username: str | None, password: str | None
) -> None:
    """Ask the SOCKS5 proxy on `sock` to connect to `host`:`port` by name (RFC 1928, 1929)."""
    _authenticate(sock, username, password)
    sock.sendall(b"\x05\x01\x00" + _socks_address(host) + port.to_bytes(2, "big"))
    version, reply, _, kind = _receive(sock, 4)
    if version != 5:
        raise ProxyError("the SOCKS proxy doesn't speak SOCKS5")
    if reply != 0:
        raise ProxyError(f"the SOCKS proxy couldn't connect: {_SOCKS_REPLIES.get(reply, reply)}")
    _skip_bound_address(sock, kind)


def _authenticate(sock: socket.socket, username: str | None, password: str | None) -> None:
    """Agree on an authentication method, and log in when the proxy asks for the credentials."""
    auth = username is not None or password is not None
    sock.sendall(b"\x05\x02\x00\x02" if auth else b"\x05\x01\x00")
    version, method = _receive(sock, 2)
    if version != 5:
        raise ProxyError("the SOCKS proxy doesn't speak SOCKS5")
    if method == 2 and auth:
        user = (username or "").encode()
        secret = (password or "").encode()
        if len(user) > 255 or len(secret) > 255:
            raise ProxyError("the SOCKS proxy's credentials are too long")
        sock.sendall(b"\x01" + bytes([len(user)]) + user + bytes([len(secret)]) + secret)
        if _receive(sock, 2)[1] != 0:
            raise ProxyError("the SOCKS proxy refused the credentials")
    elif method != 0:
        raise ProxyError("the SOCKS proxy accepts none of the offered authentication methods")


def _socks_address(host: str) -> bytes:
    """`host` as a SOCKS5 address: an IP as its bytes, a name for the proxy to resolve."""
    name = host.encode("idna")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return b"\x03" + bytes([len(name)]) + name
    packed = ipaddress.ip_address(host).packed
    return (b"\x01" if len(packed) == 4 else b"\x04") + packed


def _skip_bound_address(sock: socket.socket, kind: int) -> None:
    """Read past the address the proxy connected from, which ends its reply."""
    if kind == 1:
        _receive(sock, 4 + 2)
    elif kind == 4:
        _receive(sock, 16 + 2)
    elif kind == 3:
        _receive(sock, _receive(sock, 1)[0] + 2)
    else:
        raise ProxyError("the SOCKS proxy sent an unknown address type")


def _receive(sock: socket.socket, size: int) -> bytes:
    data = b""
    while len(data) < size:
        chunk = sock.recv(size - len(data))
        if not chunk:
            raise ProxyError("the SOCKS proxy closed the connection")
        data += chunk
    return data
