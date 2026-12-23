"""LLM seam: the one factory that builds chat models (ADR-0005, ADR-0028).

Every agent gets its chat model through `chat_model`: a `ChatOpenAI` that speaks the OpenAI
Chat Completions protocol to the provider the role's model reference names. vante has no
built-in providers: each is an endpoint the analyst defines in the global config or
``VANTE_*`` (`vante.config.ProviderSettings`).

`vante.llm_transport` decides how a provider's requests travel (direct to the loopback, else
``llm.egress``), resolves its key and builds the HTTP clients; this module builds the OpenAI
SDK clients on them and pins every setting the SDK or LangChain would otherwise take from the
environment, so foreign credentials, base URLs, organizations, projects, headers, proxies and
gateways have no effect. The Responses API is never selected, and the SDK never retries on its
own.

vante retries instead (`RETRY_WAIT`): at most twice per request, and only for failures that
clearly happened before the provider began a response, such as a rate limit or a connection
that could not be established. A response that broke off is never replayed, streamed or not.

A role's ``thinking`` other than ``off`` asks for that ``reasoning_effort``, and the reasoning
text an endpoint returns (``reasoning_content`` or ``reasoning``, neither part of the OpenAI
API) is kept under `REASONING` for `vante.agents.ask_model`, which shows it and drops it.
"""

import asyncio
import time
from collections.abc import AsyncIterator, Iterator, Mapping
from typing import Any, override

import httpcore2
import httpx2
import openai
from langchain_core.callbacks import AsyncCallbackManagerForLLMRun, CallbackManagerForLLMRun
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import BaseMessage
from langchain_core.outputs import ChatGenerationChunk, ChatResult
from langchain_openai import ChatOpenAI
from pydantic import PrivateAttr, SecretStr

from vante import llm_transport
from vante.config import Config, ConfigError, ModelRole, ThinkingLevel, resolve_model
from vante.errors import VanteError
from vante.llm_transport import (
    ProbeResult,
    ProbeStatus,
    Route,
    TransportError,
    error_chain,
    probe_provider,
)
from vante.store import is_token_count
from vante.telemetry import configure_tracing

__all__ = [
    "REASONING",
    "UNREPORTED_TOKENS",
    "LlmError",
    "ProbeResult",
    "ProbeStatus",
    "chat_model",
    "probe_provider",
    "test_chat_model",
]

STREAM_CHUNK_TIMEOUT = 120.0
"""Pinned stream chunk timeout; ``LANGCHAIN_OPENAI_STREAM_CHUNK_TIMEOUT_S`` is ignored."""

RETRY_WAIT: tuple[float, ...] = (1.0, 4.0)
"""Seconds to wait before each retry of a request; one entry per retry, so at most two."""

MAX_RETRY_WAIT = 30.0
"""The longest a provider's Retry-After may ask vante to wait; a longer one fails at once."""

UNREPORTED_TOKENS = "unreported_tokens"
"""The response metadata key listing the token counts (``input_tokens``, ``output_tokens``) a
provider's usage left out, which LangChain would otherwise report as 0."""

REASONING = "reasoning_content"
"""The ``additional_kwargs`` key holding the reasoning text an endpoint returned, when the
role's thinking is on. It never leaves the model call: `vante.agents.ask_model` shows it and
takes it out of the reply."""

_REASONING_FIELDS = ("reasoning_content", "reasoning")
"""Where OpenAI-compatible endpoints put reasoning text; neither is part of the OpenAI API, and
an endpoint sending both sends the same text twice."""

_TOKEN_FIELDS = (("input_tokens", "prompt_tokens"), ("output_tokens", "completion_tokens"))

_RETRIED_STATUSES = frozenset({429, 503})
"""Rate limited or overloaded: the provider refused the request without working on it."""


class LlmError(VanteError):
    """A chat model couldn't be built (no model or key, an unknown role or provider, or a
    refused route), or the endpoint's certificate was refused through a proxy."""


def test_chat_model(role: ModelRole, config: Config, model: str) -> BaseChatModel | None:
    """A chat model injected by tests, or `None` to build the real provider client.

    This is the one seam for CLI and integration tests, which replace it via
    ``monkeypatch.setattr(llm, "test_chat_model", ...)``.
    `model` is the model reference the role or override selects.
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

    `model`, when given, is a model reference (for example a specialist definition's
    override). `network` is the network provider connections and the reachability check use;
    `None` is the real network, and tests pass a fake one. Tracing is forced off unless
    ``config.tracing.langsmith`` is enabled.
    """
    resolved_role = _parse_role(role)
    try:
        reference = model if model is not None else config.models.for_role(resolved_role)
    except ConfigError as error:
        raise LlmError(str(error)) from None

    configure_tracing(enabled=config.tracing.langsmith)

    injected = test_chat_model(resolved_role, config, reference)
    if injected is not None:
        return injected

    try:
        choice = resolve_model(config, resolved_role, reference)
        route = llm_transport.route(choice.alias, config, network=network)
        return _build(choice.model, route, config.thinking.for_role(resolved_role))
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


def _build(model_name: str, route: Route, thinking: ThinkingLevel) -> ChatOpenAI:
    # Explicit values for everything the SDK would otherwise read from the environment:
    # OPENAI_API_KEY and OPENAI_ADMIN_KEY (an explicit key, "" without auth), OPENAI_BASE_URL,
    # OPENAI_ORG_ID, OPENAI_PROJECT_ID and OPENAI_WEBHOOK_SECRET. OPENAI_CUSTOM_HEADERS is
    # always read, so the headers it set are cleared afterwards.
    options: dict[str, Any] = {
        "api_key": route.key or "",
        "admin_api_key": "",
        "organization": "",
        "project": "",
        "webhook_secret": "",
        "base_url": route.base_url,
        "timeout": llm_transport.REQUEST_TIMEOUT,
        "max_retries": 0,
        "default_headers": {},
        "_enforce_credentials": False,
    }
    sync_type, async_type = (
        (openai.OpenAI, openai.AsyncOpenAI)
        if route.key is not None
        else (_KeylessOpenAI, _KeylessAsyncOpenAI)
    )
    root = sync_type(http_client=route.sync_client(), **options)
    root_async = async_type(http_client=route.async_client(), **options)
    for client in (root, root_async):
        _pin(client)
    # With its clients given, ChatOpenAI builds none, so OPENAI_API_BASE, OPENAI_PROXY, the
    # LangSmith gateway variables and the TCP keepalive variables never reach a request.
    chat = _ProviderChatModel(
        model=model_name,
        api_key=SecretStr(route.key or "unused"),
        base_url=route.base_url,
        organization=None,
        openai_proxy=None,
        http_socket_options=(),
        client=root.chat.completions,
        async_client=root_async.chat.completions,
        root_client=root,
        root_async_client=root_async,
        use_responses_api=False,
        # Not LC_OUTPUT_VERSION: replies keep one shape in checkpoints and the transcript.
        output_version="v0",
        # `off` leaves the endpoint's default; `reasoning` would select the Responses API.
        reasoning_effort=None if thinking == "off" else thinking,
        show_reasoning=thinking != "off",
        streaming=route.provider.streaming,
        stream_usage=True,
        stream_chunk_timeout=STREAM_CHUNK_TIMEOUT,
        max_retries=0,
        request_timeout=llm_transport.REQUEST_TIMEOUT,
        default_headers=None,
    )
    chat._route = route
    return chat


def _pin(client: openai.OpenAI | openai.AsyncOpenAI) -> None:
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


class _ProviderChatModel(ChatOpenAI):
    """`ChatOpenAI` with vante's retry policy, and token counts a provider left out marked
    as unreported (`UNREPORTED_TOKENS`).

    A failed request is sent again only while `_retry_wait` allows it, and a response that
    has begun is never sent again. With `show_reasoning`, reasoning text the endpoint returns
    is kept under `REASONING`; otherwise it is dropped, as `ChatOpenAI` does.
    """

    show_reasoning: bool = False
    _route: Route = PrivateAttr()
    """Private, because it holds the key and pydantic shows a model's fields in its repr."""

    def _retry_wait_or_raise(self, error: Exception, retries: int) -> float | None:
        """`_retry_wait`, except that a certificate refused through a proxy is an `LlmError`:
        the SDK would only say "Connection error.", and a retry gets the same certificate."""
        if (refusal := self._route.certificate_refusal(error)) is not None:
            raise LlmError(f"{refusal}.") from error
        return _retry_wait(error, retries)

    @override
    def _create_chat_result(
        self,
        response: dict[str, Any] | openai.BaseModel,
        generation_info: dict[str, Any] | None = None,
    ) -> ChatResult:
        result = super()._create_chat_result(response, generation_info)
        usage = (result.llm_output or {}).get("token_usage")
        for generation in result.generations:
            _mark_unreported(generation.message.response_metadata, usage)
        if self.show_reasoning:
            raw = (
                response
                if isinstance(response, dict)
                else response.model_dump(
                    exclude={"choices": {"__all__": {"message": {"parsed"}}}}, warnings=False
                )
            )
            for generation, choice in zip(
                result.generations, raw.get("choices") or (), strict=False
            ):
                _keep_reasoning(generation.message.additional_kwargs, choice.get("message"))
        return result

    @override
    def _convert_chunk_to_generation_chunk(
        self,
        chunk: dict[str, Any],
        default_chunk_class: type,
        base_generation_info: dict[str, Any] | None,
    ) -> ChatGenerationChunk | None:
        generation = super()._convert_chunk_to_generation_chunk(
            chunk, default_chunk_class, base_generation_info
        )
        if generation is not None:
            _mark_unreported(generation.message.response_metadata, chunk.get("usage"))
            if self.show_reasoning and (choices := chunk.get("choices")):
                _keep_reasoning(generation.message.additional_kwargs, choices[0].get("delta"))
        return generation

    @override
    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        retries = 0
        while True:
            try:
                return super()._generate(messages, stop, run_manager, **kwargs)
            except Exception as error:  # raised again unless a retry follows
                wait = self._retry_wait_or_raise(error, retries)
                if wait is None:
                    raise
            retries += 1
            time.sleep(wait)

    @override
    async def _agenerate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        retries = 0
        while True:
            try:
                return await super()._agenerate(messages, stop, run_manager, **kwargs)
            except Exception as error:  # raised again unless a retry follows
                wait = self._retry_wait_or_raise(error, retries)
                if wait is None:
                    raise
            retries += 1
            await asyncio.sleep(wait)

    @override
    def _stream(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> Iterator[ChatGenerationChunk]:
        retries = 0
        while True:
            began = False
            try:
                for chunk in super()._stream(messages, stop, run_manager, **kwargs):
                    began = True
                    yield chunk
                return
            except Exception as error:  # raised again unless a retry follows
                wait = None if began else self._retry_wait_or_raise(error, retries)
                if wait is None:
                    raise
            retries += 1
            time.sleep(wait)

    @override
    async def _astream(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[ChatGenerationChunk]:
        retries = 0
        while True:
            began = False
            try:
                async for chunk in super()._astream(messages, stop, run_manager, **kwargs):
                    began = True
                    yield chunk
                return
            except Exception as error:  # raised again unless a retry follows
                wait = None if began else self._retry_wait_or_raise(error, retries)
                if wait is None:
                    raise
            retries += 1
            await asyncio.sleep(wait)


def _keep_reasoning(kwargs: dict[str, Any], message: object) -> None:
    """Keep under `REASONING` in `kwargs` the reasoning text in `message`, a returned message
    or a streamed delta."""
    if not isinstance(message, Mapping):
        return
    for field in _REASONING_FIELDS:
        text = message.get(field)
        if isinstance(text, str) and text:
            kwargs[REASONING] = text
            return


def _mark_unreported(metadata: dict[str, Any], usage: object) -> None:
    """List in `metadata` the token counts `usage`, a provider's usage object, leaves out.

    No usage object at all already gives no usage metadata, so there is nothing to mark.
    """
    if not isinstance(usage, Mapping) or not usage:
        return
    missing = [
        field for field, reported in _TOKEN_FIELDS if not is_token_count(usage.get(reported))
    ]
    if missing:
        metadata[UNREPORTED_TOKENS] = missing


def _retry_wait(error: BaseException, retries: int) -> float | None:
    """How long to wait before sending a request again after `error`, or `None` not to.

    `retries` is how many times the request was already sent again. Only a refusal the
    provider gave before working on the request (`_RETRIED_STATUSES`) or a connection that
    was never established is retried; a timeout or a dropped connection may have reached the
    provider, so it isn't.
    """
    if retries >= len(RETRY_WAIT):
        return None
    wait = RETRY_WAIT[retries]
    for cause in error_chain(error):
        if isinstance(cause, openai.APIStatusError):
            if cause.status_code not in _RETRIED_STATUSES:
                return None
            asked = _retry_after(cause.response)
            if asked is None:
                return wait
            return asked if asked <= MAX_RETRY_WAIT else None
        if isinstance(cause, (httpx2.ConnectError, httpx2.ConnectTimeout, httpx2.ProxyError)):
            return wait
    return None


def _retry_after(response: httpx2.Response) -> float | None:
    """The seconds a Retry-After header asks for; `None` without one or for an HTTP date."""
    value = response.headers.get("retry-after")
    if value is None:
        return None
    try:
        seconds = float(value)
    except ValueError:
        return None
    return max(seconds, 0.0)
