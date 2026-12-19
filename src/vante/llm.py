"""LLM seam: the one factory that builds chat models (ADR-0005, ADR-0025).

Every agent gets its chat model through `chat_model`: a `ChatOpenAI` that speaks the OpenAI
Chat Completions protocol to the provider the role's ``provider:model`` names. vante has no
built-in providers: each is an endpoint the analyst defines in the global config or
``VANTE_*`` (`vante.config.ProviderSettings`).

`vante.llm_transport` decides how a provider's requests travel (direct to the loopback, else
``llm.egress``), resolves its key and builds the HTTP clients; this module builds the OpenAI
SDK clients on them and pins every setting the SDK or LangChain would otherwise take from the
environment, so foreign credentials, base URLs, organizations, projects, headers, proxies and
gateways have no effect. The Responses API is never selected, and the SDK never retries on its
own.
"""

from typing import Any, override

import httpcore2
import openai
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_openai import ChatOpenAI
from pydantic import SecretStr

from vante import llm_transport
from vante.config import Config, ConfigError, ModelRole, resolve_model
from vante.llm_transport import (
    ProbeResult,
    ProbeStatus,
    Route,
    TransportError,
    probe_provider,
)
from vante.telemetry import configure_tracing

__all__ = [
    "LlmError",
    "ProbeResult",
    "ProbeStatus",
    "chat_model",
    "probe_provider",
    "test_chat_model",
]

STREAM_CHUNK_TIMEOUT = 120.0
"""Pinned stream chunk timeout; ``LANGCHAIN_OPENAI_STREAM_CHUNK_TIMEOUT_S`` is ignored."""


class LlmError(Exception):
    """A chat model couldn't be built: no model or key, an unknown role or provider, or a
    refused route."""


def test_chat_model(role: ModelRole, config: Config, model: str) -> BaseChatModel | None:
    """A chat model injected by tests, or `None` to build the real provider client.

    This is the one seam for CLI and integration tests, which replace it via
    ``monkeypatch.setattr(llm, "test_chat_model", ...)``, matching `vante.cli.dev_run_transport`.
    `model` is the ``provider:model`` string the role or override selects.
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
    override). `network` is the network provider connections and the reachability check use;
    `None` is the real network, and tests pass a fake one. Tracing is forced off unless
    ``config.tracing.langsmith`` is enabled.
    """
    resolved_role = _parse_role(role)
    try:
        spec = model if model is not None else config.models.for_role(resolved_role)
    except ConfigError as error:
        raise LlmError(str(error)) from None

    configure_tracing(enabled=config.tracing.langsmith)

    injected = test_chat_model(resolved_role, config, spec)
    if injected is not None:
        return injected

    try:
        choice = resolve_model(config, resolved_role, spec)
        path = llm_transport.route(choice.alias, config, network=network)
        return _build(choice.model, path)
    except (ConfigError, TransportError) as error:
        raise LlmError(str(error)) from None


def _parse_role(role: ModelRole | str) -> ModelRole:
    if isinstance(role, ModelRole):
        return role
    try:
        return ModelRole(role)
    except ValueError:
        allowed = ", ".join(member.value for member in ModelRole)
        raise LlmError(f"unknown model role {role!r}; expected one of: {allowed}") from None


def _build(model_name: str, path: Route) -> ChatOpenAI:
    # Explicit values for everything the SDK would otherwise read from the environment:
    # OPENAI_API_KEY and OPENAI_ADMIN_KEY (an explicit key, "" without auth), OPENAI_BASE_URL,
    # OPENAI_ORG_ID, OPENAI_PROJECT_ID and OPENAI_WEBHOOK_SECRET. OPENAI_CUSTOM_HEADERS is
    # always read, so the headers it set are cleared afterwards.
    options: dict[str, Any] = {
        "api_key": path.key or "",
        "admin_api_key": "",
        "organization": "",
        "project": "",
        "webhook_secret": "",
        "base_url": path.base_url,
        "timeout": llm_transport.REQUEST_TIMEOUT,
        "max_retries": 0,
        "default_headers": {},
        "_enforce_credentials": False,
    }
    sync_type, async_type = (
        (openai.OpenAI, openai.AsyncOpenAI)
        if path.key is not None
        else (_KeylessOpenAI, _KeylessAsyncOpenAI)
    )
    root = sync_type(http_client=path.sync_client(), **options)
    root_async = async_type(http_client=path.async_client(), **options)
    for client in (root, root_async):
        _pin(client, path)
    # With its clients given, ChatOpenAI builds none, so OPENAI_API_BASE, OPENAI_PROXY, the
    # LangSmith gateway variables and the TCP keepalive variables never reach a request.
    return ChatOpenAI(
        model=model_name,
        api_key=SecretStr(path.key or "unused"),
        base_url=path.base_url,
        organization=None,
        openai_proxy=None,
        http_socket_options=(),
        client=root.chat.completions,
        async_client=root_async.chat.completions,
        root_client=root,
        root_async_client=root_async,
        use_responses_api=False,
        streaming=path.provider.streaming,
        stream_usage=True,
        stream_chunk_timeout=STREAM_CHUNK_TIMEOUT,
        max_retries=0,
        request_timeout=llm_transport.REQUEST_TIMEOUT,
        default_headers=None,
    )


def _pin(client: openai.OpenAI | openai.AsyncOpenAI, path: Route) -> None:
    # `OPENAI_CUSTOM_HEADERS` is merged into `_custom_headers` by the SDK's constructor, and
    # an Authorization among them is remembered as ambient. An organization or project of ""
    # would still be sent as an empty header, while `None` given to the constructor would read
    # OPENAI_ORG_ID and OPENAI_PROJECT_ID. Fail loudly if the SDK renames any of them, rather
    # than let the environment reach a request.
    for name in ("_custom_headers", "_ambient_authorizations", "organization", "project"):
        if not hasattr(client, name):
            raise LlmError(f"vante can't pin {name} on this openai SDK")
    client._custom_headers = {}
    client._ambient_authorizations = frozenset()
    client.organization = None
    client.project = None


class _KeylessOpenAI(openai.OpenAI):
    """The SDK's client for a provider with ``auth = false``: requests carry no Authorization
    header, which the SDK otherwise refuses to send."""

    @override
    def _validate_headers(self, headers: Any, custom_headers: Any) -> None:
        return None


class _KeylessAsyncOpenAI(openai.AsyncOpenAI):
    """`_KeylessOpenAI` for async requests."""

    @override
    def _validate_headers(self, headers: Any, custom_headers: Any) -> None:
        return None
