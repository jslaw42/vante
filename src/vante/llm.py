"""LLM provider seam: the one factory that builds chat models (ADR-0005, ADR-0025).

Every agent gets its chat model through `chat_model`. Keys come only from vante's own secret
sources (``VANTE_*`` environment variables, the global config, then the OS keychain under
service ``vante``), and every environment variable ``langchain-anthropic`` or the
``anthropic`` SDK would otherwise consult is pinned explicitly so foreign credentials, base
URLs, headers, proxies and OpenTelemetry settings have no effect.

LLM calls use their own global-only egress profile (``llm.egress``, default ``direct``),
independent of adapter egress, under ADR-0021's fail-closed rules: ``trust_env=False``, a
reachability check before returning the client when a proxy is configured, the environment
proxy guard under ``direct``, and ``socks5h`` only.
"""

import os
import ssl
from collections.abc import Mapping
from typing import Any, cast, override

import anthropic
import httpcore
import httpcore2
import httpx2
from langchain_anthropic import ChatAnthropic
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import HumanMessage
from pydantic import SecretStr

from vante.config import (
    DIRECT,
    AnthropicProviderSettings,
    Config,
    ModelRole,
    ThinkingLevel,
    parse_model_id,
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
from vante.keys import (
    PROVIDER_ENDPOINTS,
    IgnoredVariable,
    ignored_variables_in,
    provider_account,
    provider_key,
    provider_key_advice,
)
from vante.telemetry import configure_tracing

ANTHROPIC_BASE_URL = PROVIDER_ENDPOINTS["anthropic"]
"""Pinned Anthropic API base URL; ``ANTHROPIC_BASE_URL`` and ``ANTHROPIC_API_URL`` are ignored."""

_STREAM_CHUNK_TIMEOUT = 120.0
"""Pinned stream chunk timeout; ``LANGCHAIN_ANTHROPIC_STREAM_CHUNK_TIMEOUT_S`` is ignored."""

_REQUEST_TIMEOUT = anthropic.Timeout(600.0, connect=10.0)
"""Finite deadline for Anthropic requests (10s connect, 10m read/write/pool).

Also distinct from `anthropic.DEFAULT_TIMEOUT` (5s connect), which otherwise triggers the
SDK's non-streaming guard against `langchain-anthropic`'s default 128k `max_tokens`.
"""

_MIN_REDACTED = 8
"""Secrets shorter than this aren't redacted, since that would mangle ordinary text."""


class LlmError(Exception):
    """A chat model couldn't be built (missing key, unknown role, invalid model or bad egress)."""


def test_chat_model(role: ModelRole, config: Config, model: str) -> BaseChatModel | None:
    """A chat model injected by tests, or `None` to build the real provider client.

    This is the one seam for CLI and integration tests, which replace it via
    ``monkeypatch.setattr(llm, "test_chat_model", ...)``, matching `vante.cli.dev_run_transport`.
    """
    return None


def chat_model(
    role: ModelRole | str,
    config: Config,
    *,
    model: str | None = None,
    network: httpcore2.NetworkBackend | None = None,
) -> BaseChatModel:
    """Build the chat model for `role` under `config`, optionally overriding `model`.

    `model`, when given, is a ``provider:model`` string (for example a specialist definition's
    override). `network` is the network backend provider connections and the reachability
    check use; `None` is the real network, and tests pass a fake proxy. Tracing is forced off
    unless ``config.tracing.langsmith`` is enabled.
    """
    resolved_role = _parse_role(role)
    model_spec = model if model is not None else config.models.for_role(resolved_role)
    try:
        provider, model_name = parse_model_id(model_spec)
    except ValueError as error:
        raise LlmError(f"invalid model {model_spec!r}: {error}") from None

    configure_tracing(enabled=config.tracing.langsmith)

    injected = test_chat_model(resolved_role, config, model_spec)
    if injected is not None:
        return injected

    install_log_scrubbing()

    api_key = provider_key(provider, config)
    if api_key is None:
        raise LlmError(_missing_key_message(provider))

    try:
        egress = resolve_llm_egress(config)
        refuse_environment_proxy(egress)
        check_reachable_sync(egress, None if network is None else _HttpcoreSyncAdapter(network))
    except EgressError as error:
        raise LlmError(str(error)) from None

    if provider == "anthropic":
        return _build_anthropic_model(
            model_name, api_key, egress, network, config.thinking.for_role(resolved_role)
        )
    raise LlmError(f"unsupported provider {provider!r}")


def check_provider_key(provider: str, key: str, config: Config) -> str | None:
    """Why `provider` doesn't accept `key`, or `None` if it does.

    Sends one authenticated request that costs nothing, counting a prompt's tokens, with the
    chat model `chat_model` builds for the first role whose model `provider` serves, so it
    takes the same client and egress as every LLM call. The answer never contains the key.
    """
    role = next(
        role for role in ModelRole if parse_model_id(config.models.for_role(role))[0] == provider
    )
    keyed = config.model_copy(
        update={
            "providers": config.providers.model_copy(
                update={provider: AnthropicProviderSettings(api_key=SecretStr(key))}
            )
        }
    )
    try:
        chat_model(role, keyed).get_num_tokens_from_messages([HumanMessage("vante setup")])
    except anthropic.AuthenticationError:
        return "the provider refused the key"
    except anthropic.PermissionDeniedError:
        return f"the key may not use {config.models.for_role(role)}"
    except anthropic.NotFoundError:
        # Storing the key wouldn't help: every session would ask for the same model.
        return (
            f"the provider doesn't know the model {config.models.for_role(role)}; set a model it "
            "knows in the [models] setting"
        )
    except anthropic.APIStatusError as error:
        # A rate limit or an outage isn't the provider accepting the key, so it isn't stored
        # (docs/design.md §2); the analyst may try again or store it unchecked.
        answer = (
            f"the provider answered with HTTP {error.status_code}: {error.message}; run "
            "`vante setup` again later, or `vante setup --no-verify` to store the key without "
            "checking it"
        )
        return _redact(answer, key, provider)
    except anthropic.APIConnectionError:
        route = (
            ""
            if config.llm.egress == DIRECT
            else f" through the egress profile {config.llm.egress}"
        )
        return (
            f"couldn't reach {ANTHROPIC_BASE_URL}{route}; check your connection, or run "
            "`vante setup --no-verify` to store the key without checking it"
        )
    except LlmError as error:
        return _redact(str(error), key, provider)
    return None


def _redact(text: str, key: str, provider: str) -> str:
    # As everywhere else, values too short to be a key aren't redacted (ADR-0014).
    if len(key) < _MIN_REDACTED:
        return text
    return text.replace(key, f"[REDACTED:{provider_account(provider)}]")


def _parse_role(role: ModelRole | str) -> ModelRole:
    if isinstance(role, ModelRole):
        return role
    try:
        return ModelRole(role)
    except ValueError:
        allowed = ", ".join(member.value for member in ModelRole)
        raise LlmError(f"unknown model role {role!r}; expected one of: {allowed}") from None


def _missing_key_message(provider: str) -> str:
    ignored = [
        name
        for name, kind in ignored_variables_in(provider, os.environ).items()
        if kind is IgnoredVariable.KEY
    ]
    note = (
        f" ({' and '.join(ignored)} {'is' if len(ignored) == 1 else 'are'} set in the "
        "environment, but vante ignores it by design)"
        if ignored
        else ""
    )
    return f"no API key configured for provider {provider!r}{note}; {provider_key_advice(provider)}"


def _build_anthropic_model(
    model_name: str,
    api_key: str,
    egress: Egress,
    network: httpcore2.NetworkBackend | None,
    thinking: ThinkingLevel,
) -> ChatAnthropic:
    # Pin every knob `anthropic` and `langchain-anthropic` would otherwise read from the
    # environment: credentials (explicit api_key disables ANTHROPIC_API_KEY,
    # ANTHROPIC_AUTH_TOKEN, profiles and federation), base URL, webhook signing key,
    # OpenTelemetry export/propagation, httpx2 proxy env (trust_env=False), ANTHROPIC_PROXY,
    # stream chunk timeout, and ANTHROPIC_CUSTOM_HEADERS.
    http_client = anthropic.DefaultHttpxClient(
        trust_env=False, transport=_egress_sync_transport(egress, network)
    )
    http_async_client = anthropic.DefaultAsyncHttpxClient(
        trust_env=False, transport=_egress_async_transport(egress, network)
    )
    sync_client = anthropic.Client(
        api_key=api_key,
        base_url=ANTHROPIC_BASE_URL,
        timeout=_REQUEST_TIMEOUT,
        webhook_key="",
        open_telemetry={"propagation": False, "traces": False},
        http_client=http_client,
    )
    async_client = anthropic.AsyncClient(
        api_key=api_key,
        base_url=ANTHROPIC_BASE_URL,
        timeout=_REQUEST_TIMEOUT,
        webhook_key="",
        open_telemetry={"propagation": False, "traces": False},
        http_client=http_async_client,
    )
    _discard_env_custom_headers(sync_client)
    _discard_env_custom_headers(async_client)
    return ChatAnthropic(
        model_name=model_name,
        # Keep Anthropic's native signed blocks regardless of LC_OUTPUT_VERSION.
        output_version="v0",
        thinking=None if thinking == "off" else {"type": "adaptive", "display": "summarized"},
        reasoning_effort=None if thinking == "off" else thinking,
        api_key=SecretStr(api_key),
        base_url=ANTHROPIC_BASE_URL,
        anthropic_proxy=None,
        stream_chunk_timeout=_STREAM_CHUNK_TIMEOUT,
        client=sync_client,
        async_client=async_client,
    )


def _httpx2_proxy(egress: Egress) -> httpx2.Proxy:
    url = egress.proxy
    if url is None:
        raise ValueError(f"the egress profile {egress.profile} has no proxy")
    _, port = proxy_address(egress)
    return httpx2.Proxy(httpx2.URL(str(url)).copy_with(port=port))


def _egress_sync_transport(
    egress: Egress, network: httpcore2.NetworkBackend | None
) -> httpx2.HTTPTransport:
    ssl_context = httpx2.create_ssl_context(trust_env=False)
    limits = anthropic.DEFAULT_CONNECTION_LIMITS
    proxy = None if egress.proxy is None else _httpx2_proxy(egress)
    transport = httpx2.HTTPTransport(
        verify=ssl_context,
        http2=True,
        trust_env=False,
        proxy=proxy,
        limits=limits,
    )
    if network is None:
        return transport
    if not isinstance(getattr(transport, "_pool", None), httpcore2.ConnectionPool):
        raise LlmError("vante can't put the test network under this httpx2's transport")
    transport._pool = _sync_pool(egress, ssl_context, limits, network)
    return transport


def _egress_async_transport(
    egress: Egress, network: httpcore2.NetworkBackend | None
) -> httpx2.AsyncHTTPTransport:
    ssl_context = httpx2.create_ssl_context(trust_env=False)
    limits = anthropic.DEFAULT_CONNECTION_LIMITS
    proxy = None if egress.proxy is None else _httpx2_proxy(egress)
    transport = httpx2.AsyncHTTPTransport(
        verify=ssl_context,
        http2=True,
        trust_env=False,
        proxy=proxy,
        limits=limits,
    )
    if network is None:
        return transport
    if not isinstance(getattr(transport, "_pool", None), httpcore2.AsyncConnectionPool):
        raise LlmError("vante can't put the test network under this httpx2's transport")
    transport._pool = _async_pool(egress, ssl_context, limits, _AsyncNetworkAdapter(network))
    return transport


def _sync_pool(
    egress: Egress,
    ssl_context: ssl.SSLContext,
    limits: httpx2.Limits,
    network: httpcore2.NetworkBackend,
) -> httpcore2.ConnectionPool:
    if egress.proxy is None:
        return httpcore2.ConnectionPool(
            ssl_context=ssl_context,
            http2=True,
            network_backend=network,
            max_connections=limits.max_connections,
            max_keepalive_connections=limits.max_keepalive_connections,
            keepalive_expiry=limits.keepalive_expiry,
        )
    proxy = _httpx2_proxy(egress)
    _, port = proxy_address(egress)
    proxy_url = httpcore2.URL(
        scheme=proxy.url.raw_scheme,
        host=proxy.url.raw_host,
        port=port,
        target=b"/",
    )
    pool = httpcore2.SOCKSProxy(
        proxy_url=proxy_url,
        proxy_auth=proxy.raw_auth,
        ssl_context=ssl_context,
        http2=True,
        network_backend=network,
        max_connections=limits.max_connections,
        max_keepalive_connections=limits.max_keepalive_connections,
        keepalive_expiry=limits.keepalive_expiry,
    )
    return cast(httpcore2.ConnectionPool, pool)


def _async_pool(
    egress: Egress,
    ssl_context: ssl.SSLContext,
    limits: httpx2.Limits,
    network: httpcore2.AsyncNetworkBackend,
) -> httpcore2.AsyncConnectionPool:
    if egress.proxy is None:
        return httpcore2.AsyncConnectionPool(
            ssl_context=ssl_context,
            http2=True,
            network_backend=network,
            max_connections=limits.max_connections,
            max_keepalive_connections=limits.max_keepalive_connections,
            keepalive_expiry=limits.keepalive_expiry,
        )
    proxy = _httpx2_proxy(egress)
    _, port = proxy_address(egress)
    proxy_url = httpcore2.URL(
        scheme=proxy.url.raw_scheme,
        host=proxy.url.raw_host,
        port=port,
        target=b"/",
    )
    pool = httpcore2.AsyncSOCKSProxy(
        proxy_url=proxy_url,
        proxy_auth=proxy.raw_auth,
        ssl_context=ssl_context,
        http2=True,
        network_backend=network,
        max_connections=limits.max_connections,
        max_keepalive_connections=limits.max_keepalive_connections,
        keepalive_expiry=limits.keepalive_expiry,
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
    """Wraps a sync `httpcore2.NetworkBackend` for `AsyncClient` tests."""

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


def _discard_env_custom_headers(client: anthropic.Client | anthropic.AsyncClient) -> None:
    # `anthropic.Anthropic.__init__` unconditionally merges `ANTHROPIC_CUSTOM_HEADERS` into
    # `_custom_headers`. Clear it here so that variable has no effect, and fail loudly if the
    # SDK ever renames the attribute instead of letting env headers leak onto requests.
    if not isinstance(getattr(client, "_custom_headers", None), Mapping):
        raise LlmError("vante can't clear environment custom headers on this anthropic SDK")
    client._custom_headers = {}
