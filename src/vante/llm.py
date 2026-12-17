"""LLM provider seam: the one factory that builds chat models (ADR-0005, ADR-0025).

Every agent gets its chat model through `chat_model`. Keys come only from vante's own secret
sources (``VANTE_*`` environment variables, the global config, then the OS keychain under
service ``vante``), and every environment variable ``langchain-anthropic`` or the
``anthropic`` SDK would otherwise consult is pinned explicitly so foreign credentials, base
URLs, headers, proxies and OpenTelemetry settings have no effect.
"""

import os
from collections.abc import Mapping

import anthropic
import keyring
import keyring.errors
from langchain_anthropic import ChatAnthropic
from langchain_core.language_models.chat_models import BaseChatModel
from pydantic import SecretStr

from vante.config import Config, ModelRole, parse_model_id
from vante.telemetry import configure_tracing

KEYRING_SERVICE = "vante"
"""The OS keychain service name vante stores provider and adapter keys under."""

ANTHROPIC_BASE_URL = "https://api.anthropic.com"
"""Pinned Anthropic API base URL; ``ANTHROPIC_BASE_URL`` and ``ANTHROPIC_API_URL`` are ignored."""

_STREAM_CHUNK_TIMEOUT = 120.0
"""Pinned stream chunk timeout; ``LANGCHAIN_ANTHROPIC_STREAM_CHUNK_TIMEOUT_S`` is ignored."""

_REQUEST_TIMEOUT = anthropic.Timeout(600.0, connect=10.0)
"""Finite deadline for Anthropic requests (10s connect, 10m read/write/pool).

Also distinct from `anthropic.DEFAULT_TIMEOUT` (5s connect), which otherwise triggers the
SDK's non-streaming guard against `langchain-anthropic`'s default 128k `max_tokens`.
"""

_PROVIDER_ENV_VARS = {
    "anthropic": ("VANTE_PROVIDERS__ANTHROPIC__API_KEY", "ANTHROPIC_API_KEY"),
}


class LlmError(Exception):
    """A chat model couldn't be built (missing key, unknown role or invalid model)."""


def keyring_account(provider: str) -> str:
    """The keychain account name for `provider`'s API key (its config key path)."""
    return f"providers.{provider}.api_key"


def resolve_api_key(provider: str, config: Config) -> str | None:
    """Resolve `provider`'s API key: ``VANTE_*`` env > global config > OS keychain.

    `load_config` already merges ``VANTE_PROVIDERS__<PROVIDER>__API_KEY`` over the global
    config's ``[providers.<provider>] api_key`` into `config`. When neither sets it, this
    checks the OS keychain through `keyring` and treats an unavailable keychain as unset.
    """
    configured = _configured_api_key(provider, config)
    if configured is not None:
        return configured
    try:
        from_keychain = keyring.get_password(KEYRING_SERVICE, keyring_account(provider))
    except keyring.errors.KeyringError:
        return None
    if from_keychain is None or not from_keychain.strip():
        return None
    return from_keychain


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
) -> BaseChatModel:
    """Build the chat model for `role` under `config`, optionally overriding `model`.

    `model`, when given, is a ``provider:model`` string (for example a specialist definition's
    override). Tracing is forced off unless ``config.tracing.langsmith`` is enabled.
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

    api_key = resolve_api_key(provider, config)
    if api_key is None:
        raise LlmError(_missing_key_message(provider))

    if provider == "anthropic":
        return _build_anthropic_model(model_name, api_key)
    raise LlmError(f"unsupported provider {provider!r}")


def _parse_role(role: ModelRole | str) -> ModelRole:
    if isinstance(role, ModelRole):
        return role
    try:
        return ModelRole(role)
    except ValueError:
        allowed = ", ".join(member.value for member in ModelRole)
        raise LlmError(f"unknown model role {role!r}; expected one of: {allowed}") from None


def _configured_api_key(provider: str, config: Config) -> str | None:
    if provider == "anthropic":
        secret = config.providers.anthropic.api_key
        return None if secret is None else secret.get_secret_value()
    return None


def _missing_key_message(provider: str) -> str:
    vante_var, foreign_var = _PROVIDER_ENV_VARS[provider]
    note = (
        f" ({foreign_var} is set in the environment, but vante ignores it by design)"
        if os.environ.get(foreign_var, "") != ""
        else ""
    )
    return (
        f"no API key configured for provider {provider!r}{note}; "
        f"run `vante setup` to store one in your keychain, or set {vante_var}"
    )


def _build_anthropic_model(model_name: str, api_key: str) -> ChatAnthropic:
    # Pin every knob `anthropic` and `langchain-anthropic` would otherwise read from the
    # environment: credentials (explicit api_key disables ANTHROPIC_API_KEY,
    # ANTHROPIC_AUTH_TOKEN, profiles and federation), base URL, webhook signing key,
    # OpenTelemetry export/propagation, httpx2 proxy env (trust_env=False), ANTHROPIC_PROXY,
    # stream chunk timeout, and ANTHROPIC_CUSTOM_HEADERS.
    http_client = anthropic.DefaultHttpxClient(trust_env=False)
    http_async_client = anthropic.DefaultAsyncHttpxClient(trust_env=False)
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
        api_key=SecretStr(api_key),
        base_url=ANTHROPIC_BASE_URL,
        anthropic_proxy=None,
        stream_chunk_timeout=_STREAM_CHUNK_TIMEOUT,
        client=sync_client,
        async_client=async_client,
    )


def _discard_env_custom_headers(client: anthropic.Client | anthropic.AsyncClient) -> None:
    # `anthropic.Anthropic.__init__` unconditionally merges `ANTHROPIC_CUSTOM_HEADERS` into
    # `_custom_headers`. Clear it here so that variable has no effect, and fail loudly if the
    # SDK ever renames the attribute instead of letting env headers leak onto requests.
    if not isinstance(getattr(client, "_custom_headers", None), Mapping):
        raise LlmError("vante can't clear environment custom headers on this anthropic SDK")
    client._custom_headers = {}
