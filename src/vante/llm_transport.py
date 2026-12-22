"""LLM transport: where a provider's requests go and how, and the HTTP probe (ADR-0028).

A provider is one OpenAI-compatible endpoint. `route` decides, before any request, how its
traffic travels, and every LLM request takes that route: the chat model's sync and async
clients alike, and the verification `probe_provider`.

- A provider on ``localhost`` or a literal loopback address is reached directly, bypassing
  ``llm.egress`` and every proxy, and may use plain HTTP: its traffic never leaves the machine.
- Any other provider, private network addresses included, takes the global ``llm.egress``
  profile under ADR-0021's fail-closed rules (the environment proxy guard under ``direct``, a
  reachability check before a proxy is used, ``socks5h`` only) and needs HTTPS unless it sets
  ``allow_insecure``.

Clients never read proxy or TLS settings from the environment and never follow redirects.
A provider with ``auth`` sends ``Authorization: Bearer <key>``; one without sends no
Authorization header at all. Nothing here imports LangChain or the OpenAI SDK (ADR-0005), so
`vante doctor` and `vante setup` can probe a provider without loading them.
"""

import os
import ssl
from dataclasses import dataclass
from enum import Enum
from typing import Any, cast, override

import httpcore
import httpcore2
import httpx2

from vante.config import (
    DIRECT,
    Config,
    ProviderSettings,
    define_provider_advice,
    is_plain_http_off_loopback,
)
from vante.egress import (
    Egress,
    EgressError,
    check_reachable_sync,
    install_log_scrubbing,
    proxy_address,
    refuse_environment_proxy,
    resolve_llm_egress,
)
from vante.errors import VanteError
from vante.keys import (
    IgnoredVariable,
    ignored_variables_in,
    provider_key,
    provider_key_advice,
    provider_key_path,
)
from vante.redaction import process_redactor, register_secret

REQUEST_TIMEOUT = httpx2.Timeout(600.0, connect=10.0)
"""A finite deadline for LLM requests: 10s to connect, 10m to read, write or wait for a slot."""

PROBE_TIMEOUT = httpx2.Timeout(30.0, connect=10.0)

_LIMITS = httpx2.Limits(max_connections=100, max_keepalive_connections=20)


class TransportError(VanteError):
    """A provider can't be used: it isn't defined, has no key, or its route is refused."""


def test_network() -> httpcore2.NetworkBackend | None:
    """The network tests put under every LLM client built without an explicit one; `None`
    is the real network.

    This is the one seam for CLI and integration tests, which replace it via
    ``monkeypatch.setattr(llm_transport, "test_network", ...)``.
    """
    return None


_DIRECT = Egress(profile=DIRECT)


@dataclass(frozen=True)
class Route:
    """How one provider's requests travel."""

    alias: str
    provider: ProviderSettings
    key: str | None = None
    """The Bearer key; `None` for a provider with ``auth = false``."""
    egress: Egress = _DIRECT
    """``direct`` for a loopback provider, else ``llm.egress``."""
    network: httpcore2.NetworkBackend | None = None

    @property
    def base_url(self) -> str:
        return self.provider.base_url

    @property
    def via(self) -> str:
        """How messages name the route: `` through the egress profile <name>`` or nothing."""
        if self.egress.proxy is None:
            return ""
        return f" through the egress profile {self.egress.profile}"

    def headers(self) -> dict[str, str]:
        """The headers that authenticate a request, and nothing else."""
        return {} if self.key is None else {"Authorization": f"Bearer {self.key}"}

    def sync_client(self) -> httpx2.Client:
        """An HTTP client over this route; it never follows redirects."""
        return httpx2.Client(
            transport=_sync_transport(self.egress, self.network),
            trust_env=False,
            follow_redirects=False,
            timeout=REQUEST_TIMEOUT,
        )

    def async_client(self) -> httpx2.AsyncClient:
        """An async HTTP client over this route; it never follows redirects."""
        return httpx2.AsyncClient(
            transport=_async_transport(self.egress, self.network),
            trust_env=False,
            follow_redirects=False,
            timeout=REQUEST_TIMEOUT,
        )

    def redact(self, text: str) -> str:
        """`text` without the key, the proxy's credentials or any other registered secret."""
        return process_redactor().redact_text(self.egress.redact(text))


def route(
    alias: str,
    config: Config,
    *,
    key: str | None = None,
    network: httpcore2.NetworkBackend | None = None,
) -> Route:
    """How `alias`'s requests travel under `config`, checked before any request is sent.

    `key` replaces the configured key, for checking one that isn't stored yet. `network` is
    the network connections open over; `test_network`'s, else the real one, when `None`.
    Raises `TransportError` when the provider isn't defined, needs a key and has none, or its
    route is refused, such as a proxy that doesn't answer.
    """
    install_log_scrubbing()
    provider = config.providers.get(alias)
    if provider is None:
        raise TransportError(f"no provider is named {alias!r}; {define_provider_advice(alias)}")
    if network is None:
        network = test_network()
    if provider.auth:
        if key is not None:
            register_secret(provider_key_path(alias), key)
        else:
            key = provider_key(alias, config)
        if key is None:
            raise TransportError(missing_key_message(alias))
    else:
        key = None
    if provider.is_loopback:
        return Route(alias=alias, provider=provider, key=key, network=network)
    if is_plain_http_off_loopback(provider.base_url) and not provider.allow_insecure:
        raise TransportError(
            f"provider {alias!r} uses plain http:// off the loopback; use https:// or set "
            "allow_insecure = true"
        )
    try:
        egress = resolve_llm_egress(config)
        refuse_environment_proxy(egress)
        check_reachable_sync(egress, None if network is None else _HttpcoreSyncAdapter(network))
    except EgressError as error:
        raise TransportError(str(error)) from None
    return Route(alias=alias, provider=provider, key=key, egress=egress, network=network)


def missing_key_message(alias: str) -> str:
    """Why `alias` has no key and how to give it one, naming SDK key variables vante ignores."""
    ignored = [
        name
        for name, kind in ignored_variables_in(os.environ).items()
        if kind is IgnoredVariable.KEY
    ]
    note = (
        f" ({' and '.join(ignored)} {'is' if len(ignored) == 1 else 'are'} set in the "
        "environment, but vante ignores it by design)"
        if ignored
        else ""
    )
    return f"no API key configured for provider {alias!r}{note}; {provider_key_advice(alias)}"


class ProbeStatus(Enum):
    """What `probe_provider` learned about an endpoint."""

    CONNECTED = "connected"
    """The models resource answered with success: HTTP connectivity, nothing more."""
    AUTH_REJECTED = "auth-rejected"
    """The endpoint refused the credentials (401 or 403)."""
    INCONCLUSIVE = "inconclusive"
    """The endpoint answered, but not in a way that says whether inference would work: an
    unsupported route, a redirect, or another error status."""
    UNREACHABLE = "unreachable"
    """No HTTP answer: the connection failed or timed out."""
    REFUSED = "refused"
    """vante sent nothing: the provider isn't usable as configured (no key, refused route)."""


@dataclass(frozen=True)
class ProbeResult:
    status: ProbeStatus
    detail: str
    """What happened, for the analyst; never a secret."""
    http_status: int | None = None


def probe_provider(
    alias: str,
    config: Config,
    *,
    key: str | None = None,
    network: httpcore2.NetworkBackend | None = None,
) -> ProbeResult:
    """GET ``<base_url>/models`` on `alias`'s route with its normal authentication.

    Requests no inference, discards the response body and never follows a redirect, so the
    result says whether HTTP reaches the endpoint and whether it accepts the credentials, not
    whether any model is available or supports tools. `key` checks a key that isn't stored
    yet.
    """
    try:
        provider_route = route(alias, config, key=key, network=network)
    except TransportError as error:
        return ProbeResult(ProbeStatus.REFUSED, process_redactor().redact_text(str(error)))
    url = f"{provider_route.base_url}/models"
    try:
        with (
            provider_route.sync_client() as client,
            client.stream(
                "GET",
                url,
                headers={**provider_route.headers(), "Accept": "application/json"},
                timeout=PROBE_TIMEOUT,
            ) as response,
        ):
            status = response.status_code
            location = response.headers.get("location")
    except httpx2.TimeoutException:
        return ProbeResult(
            ProbeStatus.UNREACHABLE, f"{url} didn't answer in time{provider_route.via}"
        )
    except httpx2.HTTPError as error:
        detail = provider_route.redact(f"couldn't reach {url}{provider_route.via}: {error}")
        return ProbeResult(ProbeStatus.UNREACHABLE, detail)
    return _probe_result(url, status, location, provider_route)


def _probe_result(
    url: str, status: int, location: str | None, provider_route: Route
) -> ProbeResult:
    if 200 <= status < 300:
        detail = f"{url} answered HTTP {status}"
        return ProbeResult(ProbeStatus.CONNECTED, detail, status)
    if status in (401, 403):
        detail = f"{url} refused the credentials with HTTP {status}"
        return ProbeResult(ProbeStatus.AUTH_REJECTED, detail, status)
    if 300 <= status < 400:
        where = f" to {provider_route.redact(location)}" if location is not None else ""
        detail = (
            f"{url} answered HTTP {status}, a redirect{where}; vante never follows redirects, "
            "so check base_url"
        )
        return ProbeResult(ProbeStatus.INCONCLUSIVE, detail, status)
    detail = f"{url} answered HTTP {status}; it may not offer a models list, which says nothing "
    detail += "about inference"
    return ProbeResult(ProbeStatus.INCONCLUSIVE, detail, status)


def _httpx2_proxy(egress: Egress) -> httpx2.Proxy:
    url = egress.proxy
    if url is None:
        raise ValueError(f"the egress profile {egress.profile} has no proxy")
    _, port = proxy_address(egress)
    return httpx2.Proxy(httpx2.URL(str(url)).copy_with(port=port))


def _sync_transport(
    egress: Egress, network: httpcore2.NetworkBackend | None
) -> httpx2.HTTPTransport:
    ssl_context = httpx2.create_ssl_context(trust_env=False)
    proxy = None if egress.proxy is None else _httpx2_proxy(egress)
    transport = httpx2.HTTPTransport(
        verify=ssl_context, http2=True, trust_env=False, proxy=proxy, limits=_LIMITS
    )
    if network is None:
        return transport
    # Tests only: swap in the same pool over `network`, which httpx2 has no parameter for.
    # If httpx2 ever moves its pool, fail rather than leave the test network unused.
    if not isinstance(getattr(transport, "_pool", None), httpcore2.ConnectionPool):
        raise TransportError("vante can't put the test network under this httpx2's transport")
    transport._pool = _sync_pool(egress, ssl_context, network)
    return transport


def _async_transport(
    egress: Egress, network: httpcore2.NetworkBackend | None
) -> httpx2.AsyncHTTPTransport:
    ssl_context = httpx2.create_ssl_context(trust_env=False)
    proxy = None if egress.proxy is None else _httpx2_proxy(egress)
    transport = httpx2.AsyncHTTPTransport(
        verify=ssl_context, http2=True, trust_env=False, proxy=proxy, limits=_LIMITS
    )
    if network is None:
        return transport
    if not isinstance(getattr(transport, "_pool", None), httpcore2.AsyncConnectionPool):
        raise TransportError("vante can't put the test network under this httpx2's transport")
    transport._pool = _async_pool(egress, ssl_context, _AsyncNetworkAdapter(network))
    return transport


def _pool_options(ssl_context: ssl.SSLContext) -> dict[str, Any]:
    return {
        "ssl_context": ssl_context,
        "http2": True,
        "max_connections": _LIMITS.max_connections,
        "max_keepalive_connections": _LIMITS.max_keepalive_connections,
        "keepalive_expiry": _LIMITS.keepalive_expiry,
    }


def _proxy_url(egress: Egress) -> tuple[httpcore2.URL, Any]:
    proxy = _httpx2_proxy(egress)
    _, port = proxy_address(egress)
    url = httpcore2.URL(
        scheme=proxy.url.raw_scheme, host=proxy.url.raw_host, port=port, target=b"/"
    )
    return url, proxy.raw_auth


def _sync_pool(
    egress: Egress, ssl_context: ssl.SSLContext, network: httpcore2.NetworkBackend
) -> httpcore2.ConnectionPool:
    options = _pool_options(ssl_context)
    if egress.proxy is None:
        return httpcore2.ConnectionPool(network_backend=network, **options)
    proxy_url, auth = _proxy_url(egress)
    pool = httpcore2.SOCKSProxy(
        proxy_url=proxy_url, proxy_auth=auth, network_backend=network, **options
    )
    return cast(httpcore2.ConnectionPool, pool)


def _async_pool(
    egress: Egress, ssl_context: ssl.SSLContext, network: httpcore2.AsyncNetworkBackend
) -> httpcore2.AsyncConnectionPool:
    options = _pool_options(ssl_context)
    if egress.proxy is None:
        return httpcore2.AsyncConnectionPool(network_backend=network, **options)
    proxy_url, auth = _proxy_url(egress)
    pool = httpcore2.AsyncSOCKSProxy(
        proxy_url=proxy_url, proxy_auth=auth, network_backend=network, **options
    )
    return cast(httpcore2.AsyncConnectionPool, pool)


class _HttpcoreSyncAdapter(httpcore.NetworkBackend):
    """Bridges an `httpcore2.NetworkBackend` into `egress.check_reachable_sync`."""

    def __init__(self, backend: httpcore2.NetworkBackend) -> None:
        self._backend = backend

    @override
    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> httpcore.NetworkStream:
        try:
            stream = self._backend.connect_tcp(
                host,
                port,
                timeout=timeout,
                local_address=local_address,
                socket_options=socket_options,
            )
        except httpcore2.ConnectTimeout as error:
            raise httpcore.ConnectTimeout(str(error)) from None
        except httpcore2.ConnectError as error:
            raise httpcore.ConnectError(str(error)) from None
        return _HttpcoreSyncStreamAdapter(stream)


class _HttpcoreSyncStreamAdapter(httpcore.NetworkStream):
    def __init__(self, stream: httpcore2.NetworkStream) -> None:
        self._stream = stream

    @override
    def close(self) -> None:
        self._stream.close()


class _AsyncNetworkAdapter(httpcore2.AsyncNetworkBackend):
    """Wraps a sync `httpcore2.NetworkBackend` for async clients in tests."""

    def __init__(self, backend: httpcore2.NetworkBackend) -> None:
        self._backend = backend

    @override
    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> httpcore2.AsyncNetworkStream:
        stream = self._backend.connect_tcp(
            host,
            port,
            timeout=timeout,
            local_address=local_address,
            socket_options=socket_options,
        )
        return _AsyncStreamAdapter(stream)

    @override
    async def sleep(self, seconds: float) -> None:
        self._backend.sleep(seconds)


class _AsyncStreamAdapter(httpcore2.AsyncNetworkStream):
    def __init__(self, stream: httpcore2.NetworkStream) -> None:
        self._stream = stream

    @override
    async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        return self._stream.read(max_bytes, timeout=timeout)

    @override
    async def write(self, buffer: bytes, timeout: float | None = None) -> None:
        self._stream.write(buffer, timeout=timeout)

    @override
    async def aclose(self) -> None:
        self._stream.close()

    @override
    async def start_tls(
        self,
        ssl_context: ssl.SSLContext,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> httpcore2.AsyncNetworkStream:
        return _AsyncStreamAdapter(
            self._stream.start_tls(ssl_context, server_hostname=server_hostname, timeout=timeout)
        )

    @override
    def get_extra_info(self, info: str) -> Any:
        return self._stream.get_extra_info(info)
