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

Through a proxy, certificates are checked in vante's process, so that the operating system never
downloads a missing one past the proxy (ADR-0021). Otherwise the operating system's check stays.

Clients never read proxy or TLS settings from the environment and never follow redirects.
A provider with ``auth`` sends ``Authorization: Bearer <key>``; one without sends no
Authorization header at all. Nothing here imports LangChain or the OpenAI SDK (ADR-0005), so
`vante doctor` and `vante setup` can probe a provider without loading them.
"""

import os
import ssl
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum
from typing import Any, override
from urllib.parse import urlsplit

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
    async_transport,
    check_reachable_sync,
    in_process_ssl_context,
    install_log_scrubbing,
    refuse_environment_proxy,
    resolve_llm_egress,
    sync_transport,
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

_UNTRUSTED_ISSUER = frozenset({2, 18, 19, 20, 21})
"""OpenSSL's verify codes (``X509_V_ERR_*``) for a certificate that leads to no trusted CA: an
issuer that is missing or unknown, or a self-signed certificate."""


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
        with _egress_refusals():
            transport = sync_transport(self.egress, self._ssl_context(), self.network)
        return httpx2.Client(
            transport=transport,
            trust_env=False,
            follow_redirects=False,
            timeout=REQUEST_TIMEOUT,
        )

    def async_client(self) -> httpx2.AsyncClient:
        """An async HTTP client over this route; it never follows redirects."""
        network = None if self.network is None else _AsyncNetworkAdapter(self.network)
        with _egress_refusals():
            transport = async_transport(self.egress, self._ssl_context(), network)
        return httpx2.AsyncClient(
            transport=transport,
            trust_env=False,
            follow_redirects=False,
            timeout=REQUEST_TIMEOUT,
        )

    def _ssl_context(self) -> ssl.SSLContext:
        """vante's own certificate checks through a proxy, else httpx2's default ones.

        By default the operating system does the check on macOS and Windows, so a CA the
        analyst installed there works for a gateway. That can cause a direct connection, which
        a proxy profile must not (ADR-0021).
        """
        if self.egress.proxy is not None:
            return in_process_ssl_context()
        return httpx2.create_ssl_context(trust_env=False)

    def certificate_refusal(self, error: BaseException) -> str | None:
        """Why the endpoint's certificate was refused through the proxy and what the analyst
        can do; `None` if `error` is something else or the route has no proxy."""
        if self.egress.proxy is None:
            return None
        causes = error_chain(error)
        refusal = next((c for c in causes if isinstance(c, ssl.SSLCertVerificationError)), None)
        if refusal is None:
            return None
        if refusal.verify_code in _UNTRUSTED_ISSUER:
            advice = (
                "through a proxy, vante trusts only the public CAs in its own bundle, not a CA "
                "installed only in the operating system. Have the endpoint send its full "
                'certificate chain, from a public CA, or set llm.egress = "direct" in the global '
                "config if the endpoint may see your address"
            )
        else:
            advice = "check the provider's base_url, the endpoint's certificate and your clock"
        host = urlsplit(self.base_url).hostname
        reason = refusal.verify_message.rstrip(".")
        return self.redact(f"the certificate of {host} was refused{self.via} ({reason}); {advice}")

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
    with _egress_refusals():
        egress = resolve_llm_egress(config)
        refuse_environment_proxy(egress)
        check_reachable_sync(egress, network)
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
        detail = provider_route.certificate_refusal(error) or provider_route.redact(
            f"couldn't reach {url}{provider_route.via}: {error}"
        )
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


@contextmanager
def _egress_refusals() -> Generator[None]:
    """Turn an `EgressError` into the `TransportError` callers of this module expect."""
    try:
        yield
    except EgressError as error:
        raise TransportError(str(error)) from None


def error_chain(error: BaseException) -> Iterator[BaseException]:
    """`error` and the exceptions it was raised from, outermost first."""
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = current.__cause__ or current.__context__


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
