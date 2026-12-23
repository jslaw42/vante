"""Egress: which route an adapter run's traffic takes, and the HTTP transport that takes it.

An adapter run's egress is an egress profile from the effective config (ADR-0021): the
per-adapter pin from the project config if there is one, else the ``egress.profile`` the
config layers select, else ``direct``. `resolve_egress` makes that choice in one place, for
native and container runs alike.

Before a run starts, `refuse_environment_proxy` and `check_reachable` refuse an egress that
can't be used: a proxy profile fails closed and never falls back to direct. Native adapter
runs then send their HTTP traffic through `egress_transport`, which has the proxy resolve
names. Errors and evidence never show the proxy's credentials, and evidence never shows its
host or port either (`Egress.label`).

A native adapter whose manifest says it sends no network traffic takes `NO_EGRESS`, recorded as
``none``, whatever the config selects: no profile, pin or proxy variable concerns it.
"""

import ipaddress
import logging
import os
import re
import ssl
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, override
from urllib.parse import unquote

import certifi
import httpcore2
import httpx2
from pydantic import AnyUrl

from vante.adapters.base import AdapterManifest
from vante.config import DIRECT, Config
from vante.errors import VanteError
from vante.redaction import RedactingFilter, redact_url

PROXY_VARIABLES = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")
"""The environment's proxy variables, which vante's HTTP clients never follow."""

REACHABILITY_TIMEOUT = 10.0
"""Seconds a proxy has to accept a TCP connection before the run is refused."""

_DEFAULT_PORTS = {"http": 80, "https": 443, "socks5h": 1080}
_LIMITS = httpx2.Limits(max_connections=100, max_keepalive_connections=20)
"""httpx2's own default connection limits."""


def _hide_socks_credentials(record: logging.LogRecord) -> bool:
    # The DEBUG trace of the SOCKS5 handshake includes the proxy's credentials. httpcore ends
    # with them; httpcore2 adds the timeouts after them, which go too.
    if isinstance(record.msg, str):
        record.msg = _SOCKS_AUTH.sub("auth=***", record.msg)
    return True


_SOCKS_AUTH = re.compile(r"auth=(?!None(?: |$)).*$", re.DOTALL)


def _is_httpx_url(value: object) -> bool:
    if isinstance(value, httpx2.URL):
        return True
    # LangChain and LangGraph still use httpx, which vante doesn't import.
    cls = type(value)
    return cls.__name__ == "URL" and cls.__module__.partition(".")[0] == "httpx"


def _redact_request_url(record: logging.LogRecord) -> bool:
    # httpx and httpx2 log each request's URL as a %s argument at INFO; a URL may carry a key.
    if isinstance(record.args, tuple):
        record.args = tuple(
            redact_url(str(arg)) if _is_httpx_url(arg) else arg for arg in record.args
        )
    return True


def install_log_scrubbing() -> None:
    """Keep proxy credentials and URL secrets out of the HTTP libraries' logs. Idempotent."""
    for logger_name in ("httpcore.socks", "httpcore2.socks"):
        socks = logging.getLogger(logger_name)
        if _hide_socks_credentials not in socks.filters:
            socks.addFilter(_hide_socks_credentials)
    for logger_name in ("httpx", "httpx2"):
        requests = logging.getLogger(logger_name)
        if _redact_request_url not in requests.filters:
            requests.addFilter(_redact_request_url)
            requests.addFilter(RedactingFilter())
    # hpack's DEBUG log of HTTP/2 headers includes the request path, query and all.
    hpack = logging.getLogger("hpack")
    if hpack.getEffectiveLevel() < logging.WARNING:
        hpack.setLevel(logging.WARNING)


class EgressError(VanteError):
    """The run's egress can't be used, so the run must not start."""


@dataclass(frozen=True)
class Egress:
    """The egress profile one adapter run takes."""

    profile: str
    """The profile name, or the evidence label ``none`` for an offline run."""
    proxy: AnyUrl | None = field(default=None, repr=False)
    """The proxy, credentials included. Kept out of the repr."""
    network: bool = True
    """Whether the run may send traffic. A proxy profile can itself be named ``none``."""

    @property
    def label(self) -> str:
        """How evidence records the egress: ``direct``, or the profile and proxy scheme.

        For example ``tor (socks5h)``. Never the proxy's host, port or credentials (ADR-0021).
        """
        return self.profile if self.proxy is None else f"{self.profile} ({self.proxy.scheme})"

    def redact(self, text: str) -> str:
        """`text`, such as an error message, without the proxy's credentials."""
        text = _URL.sub(_redact_url_match, text)
        # The username only goes with a URL's userinfo: replacing it everywhere would mangle
        # messages when it is a common word. The password is hidden wherever it appears.
        if self.proxy is not None and self.proxy.password is not None:
            secret = self.proxy.password
            text = text.replace(secret, "***").replace(unquote(secret), "***")
        return text


NO_EGRESS = Egress(profile="none", network=False)
"""The egress of an adapter whose manifest says it sends no network traffic.

Evidence records it as ``none``. No egress profile, pin or proxy variable concerns it, and its
transport refuses every request.
"""


_URL = re.compile(r"[a-z][a-z0-9+.-]*://[^\s'\"<>]+", re.IGNORECASE)
"""Any URL in a text. Its userinfo and query string may carry credentials."""


def _redact_url_match(match: re.Match[str]) -> str:
    url = match[0]
    trailing = url[len(url.rstrip(".,:;)]")) :]  # punctuation of the sentence, not the URL
    return redact_url(url.removesuffix(trailing) if trailing else url) + trailing


def _profile_egress(config: Config, profile: str) -> Egress:
    if profile == DIRECT:
        return Egress(profile=DIRECT)
    return Egress(profile=profile, proxy=config.egress.profiles[profile].url)


def resolve_egress(config: Config, adapter: str, *, network: bool = True) -> Egress:
    """The egress a run of `adapter` takes under `config`: its pin, else the selected profile.

    An adapter without `network` (its manifest's) takes `NO_EGRESS` whatever is selected.
    """
    if not network:
        return NO_EGRESS
    profile = config.egress.adapters.get(adapter, config.egress.profile)
    return _profile_egress(config, profile)


def resolve_llm_egress(config: Config) -> Egress:
    """The egress LLM provider calls take under `config`, independent of adapter egress."""
    name = config.llm.egress
    if name != DIRECT and (error := config.egress.profiles[name].llm_error(name)) is not None:
        raise EgressError(f"llm.egress: {error}")
    return _profile_egress(config, name)


def refuse_unproxyable(egress: Egress, manifest: AdapterManifest) -> None:
    """Refuse a proxy profile for an adapter whose manifest says it can't use a proxy."""
    if egress.proxy is not None and not manifest.proxy:
        raise EgressError(
            f"the {manifest.name} adapter can't run behind a proxy, but the egress profile "
            f"{egress.profile} is selected for it; pin it to {DIRECT} in the project config "
            f'([egress.adapters] {manifest.name} = "{DIRECT}") to run it'
        )


def refuse_environment_proxy(egress: Egress, env: Mapping[str, str] | None = None) -> None:
    """Refuse a ``direct`` run while a proxy variable is set in `env` (the process environment).

    vante never takes a proxy from the environment, because the evidence would then record
    the wrong egress. Going direct behind an analyst who relies on that proxy would expose
    their address, so a direct run refuses instead. A proxy profile ignores the variables.
    """
    if egress.proxy is not None or not egress.network:
        return
    env = os.environ if env is None else env
    for name in (*PROXY_VARIABLES, *(v.lower() for v in PROXY_VARIABLES)):
        if env.get(name, ""):  # an empty variable means no proxy
            raise EgressError(
                f"{name} is set, but the egress is {DIRECT}: the run would bypass that proxy "
                "and expose your address. Unset it, or define an egress profile for the proxy "
                "and select it."
            )


def _unreachable_error(egress: Egress, url: AnyUrl, error: Exception) -> EgressError:
    return EgressError(
        f"the egress profile {egress.profile} can't reach its proxy {_shown(url)} "
        f"({egress.redact(str(error))}); the run is refused rather than sent direct"
    )


async def check_reachable(
    egress: Egress, network: httpcore2.AsyncNetworkBackend | None = None
) -> None:
    """Refuse a proxy profile whose proxy doesn't accept a TCP connection over `network`.

    A run under a proxy profile never falls back to direct (ADR-0021). ``direct`` passes.
    `network` is the real network when `None`; tests pass a fake one.
    """
    url = egress.proxy
    if url is None:
        return
    network = httpcore2.AutoBackend() if network is None else network
    host, port = proxy_address(egress)
    try:
        stream = await network.connect_tcp(host, port, timeout=REACHABILITY_TIMEOUT)
    except (httpcore2.ConnectError, httpcore2.ConnectTimeout, OSError) as error:
        raise _unreachable_error(egress, url, error) from None
    await stream.aclose()


def check_reachable_sync(egress: Egress, network: httpcore2.NetworkBackend | None = None) -> None:
    """Synchronous reachability check matching `check_reachable`, for sync call sites."""
    url = egress.proxy
    if url is None:
        return
    backend: httpcore2.NetworkBackend = httpcore2.SyncBackend() if network is None else network
    host, port = proxy_address(egress)
    try:
        stream = backend.connect_tcp(host, port, timeout=REACHABILITY_TIMEOUT)
    except (httpcore2.ConnectError, httpcore2.ConnectTimeout, OSError) as error:
        raise _unreachable_error(egress, url, error) from None
    stream.close()


def proxy_address(egress: Egress) -> tuple[str, int]:
    """The proxy's host and port, the port spelled out; `ValueError` for ``direct``."""
    if egress.proxy is None:
        raise ValueError(f"the egress profile {DIRECT} has no proxy")
    host = egress.proxy.host
    if host is None:  # the config's ProxyUrl requires a host
        raise ValueError(f"the egress profile {egress.profile} has no proxy host")
    return host.removeprefix("[").removesuffix("]"), _port(egress.proxy)


def is_loopback(host: str) -> bool:
    """Whether `host` (as `proxy_address` gives it) names the machine's own loopback."""
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def proxy_via(egress: Egress, host: str, port: int) -> str:
    """The egress's proxy URL, scheme and credentials kept, pointed at `host:port` instead.

    A container adapter gets this as `ADAPTER_PROXY`, aimed at the egress forwarder.
    """
    url = egress.proxy
    if url is None:
        raise ValueError(f"the egress profile {DIRECT} has no proxy")
    userinfo = ""
    if url.username is not None or url.password is not None:
        password = "" if url.password is None else f":{url.password}"
        userinfo = f"{url.username or ''}{password}@"
    address = f"[{host}]" if ":" in host else host
    return f"{url.scheme}://{userinfo}{address}:{port}"


def shown_proxy(egress: Egress) -> str:
    """The proxy URL as an error message may show it: without credentials."""
    if egress.proxy is None:
        raise ValueError(f"the egress profile {DIRECT} has no proxy")
    return _shown(egress.proxy)


def _port(url: AnyUrl) -> int:
    return url.port if url.port is not None else _DEFAULT_PORTS[url.scheme]


def _shown(url: AnyUrl) -> str:
    """The proxy URL as an error message may show it: without credentials."""
    return redact_url(str(url)).removesuffix("/")


class _NoNetworkTransport(httpx2.AsyncBaseTransport):
    """The transport of `NO_EGRESS`: every request fails before anything is sent."""

    @override
    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError(
            "the egress none sends no traffic, so this run can't request "
            f"{redact_url(str(request.url))}",
            request=request,
        )


def egress_transport(
    egress: Egress, network: httpcore2.AsyncNetworkBackend | None = None
) -> httpx2.AsyncBaseTransport:
    """The transport of a native adapter run: its connections take `egress` over `network`.

    `NO_EGRESS` gets a transport that refuses every request. Any other is `async_transport`
    with `in_process_ssl_context`.
    """
    if not egress.network:
        return _NoNetworkTransport()
    return async_transport(egress, in_process_ssl_context(), network)


def in_process_ssl_context() -> ssl.SSLContext:
    """Certificate checks in vante's process, against certifi's CA bundle.

    httpx2's own default leaves them to the operating system on macOS and Windows, and macOS
    downloads a missing intermediate certificate itself: a direct connection that no proxy sees.
    """
    return ssl.create_default_context(cafile=certifi.where())


def async_transport(
    egress: Egress,
    ssl_context: ssl.SSLContext,
    network: httpcore2.AsyncNetworkBackend | None = None,
) -> httpx2.AsyncHTTPTransport:
    """An HTTP/2-capable transport whose connections take `egress` over `network`.

    `network` is the real network when `None`; tests pass a fake one.
    It never reads proxy settings from the environment. A ``socks5h`` proxy is handed the
    names to resolve, so no name is looked up locally; an ``http`` or ``https`` proxy is
    asked to tunnel with ``CONNECT host:port``, which leaves the lookup to the proxy too.
    """
    transport = httpx2.AsyncHTTPTransport(**_transport_options(egress, ssl_context))
    if network is not None:
        _use_network(transport, network, httpcore2.AsyncNetworkBackend)
    return transport


def sync_transport(
    egress: Egress,
    ssl_context: ssl.SSLContext,
    network: httpcore2.NetworkBackend | None = None,
) -> httpx2.HTTPTransport:
    """The synchronous `async_transport`, for the LLM's sync client."""
    transport = httpx2.HTTPTransport(**_transport_options(egress, ssl_context))
    if network is not None:
        _use_network(transport, network, httpcore2.NetworkBackend)
    return transport


def _transport_options(egress: Egress, ssl_context: ssl.SSLContext) -> dict[str, Any]:
    if not egress.network:
        raise EgressError(f"the egress {egress.label} sends no traffic")
    return {
        "verify": ssl_context,
        "http2": True,
        "trust_env": False,
        "proxy": None if egress.proxy is None else _proxy(egress.proxy),
        "limits": _LIMITS,
    }


def _use_network(
    transport: httpx2.HTTPTransport | httpx2.AsyncHTTPTransport, network: object, backend: type
) -> None:
    # Tests only: put `network` under the pool httpx2 built, which it has no parameter for.
    # If httpx2 ever moves either one, fail rather than leave the test network unused.
    pool = getattr(transport, "_pool", None)
    if not isinstance(getattr(pool, "_network_backend", None), backend):
        raise EgressError("vante can't put the test network under this httpx2's transport")
    vars(pool)["_network_backend"] = network


def _proxy(url: AnyUrl) -> httpx2.Proxy:
    """The profile's proxy for httpx2, with its port spelled out and its credentials unquoted."""
    ssl_context = None
    if url.scheme == "https":
        # For the proxy's own certificate: the system's CA files and certifi's. httpcore2's
        # default would have the operating system check it (see `in_process_ssl_context`).
        ssl_context = ssl.create_default_context()
        ssl_context.load_verify_locations(certifi.where())
    return httpx2.Proxy(httpx2.URL(str(url)).copy_with(port=_port(url)), ssl_context=ssl_context)
