"""Shared LangGraph runtime helpers for specialists and the lead agent (ADR-0005, ADR-0022)."""

import asyncio
import inspect
import json
import re
from collections.abc import Awaitable, Callable, Coroutine, Generator, Sequence
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from langchain_core.exceptions import ContextOverflowError
from langchain_core.language_models import LanguageModelInput
from langchain_core.messages import (
    AIMessage,
    AIMessageChunk,
    BaseMessage,
    InvalidToolCall,
    ToolCall,
    ToolMessage,
)
from langchain_core.messages.ai import add_ai_message_chunks
from langchain_core.runnables import Runnable, RunnableConfig
from langsmith import tracing_context

from vante.agents.thinking import Thoughts, without_reasoning
from vante.config import Config, ModelRole, model_endpoint
from vante.llm import UNREPORTED_TOKENS
from vante.llm_transport import error_chain
from vante.redaction import process_redactor
from vante.schema import VanteId
from vante.store import Store, TokenUsage, is_token_count


async def finish_shielded[T](write: Coroutine[Any, Any, T]) -> T:
    """Run `write` to completion even if the caller is cancelled, then re-raise the cancellation.

    For store writes that must land once started: a usage row for a call the provider has
    already charged for, or a lead's reset to `approved`.
    """
    task = asyncio.ensure_future(write)
    cancelled = False
    while True:
        try:
            result = await asyncio.shield(task)
        except asyncio.CancelledError:
            if task.cancelled() or task.done():
                raise
            cancelled = True
            continue
        break
    if cancelled:
        raise asyncio.CancelledError
    return result


def state_messages(values: Any) -> list[BaseMessage]:
    """Extract the `messages` list from a LangGraph state dict or dataclass."""
    raw = values.get("messages") if isinstance(values, dict) else getattr(values, "messages", None)
    if not isinstance(raw, list):
        return []
    return [m for m in raw if isinstance(m, BaseMessage)]


def has_dangling_tool_calls(messages: Sequence[BaseMessage]) -> bool:
    """Whether any `AIMessage` in `messages` has a tool call without a matching `ToolMessage`."""
    answered = {m.tool_call_id for m in messages if isinstance(m, ToolMessage) and m.tool_call_id}
    for message in messages:
        if isinstance(message, AIMessage) and message.tool_calls:
            for call in message.tool_calls:
                call_id = call.get("id")
                if call_id is None or call_id == "" or call_id not in answered:
                    return True
    return False


def _text_parts(message: AIMessage | AIMessageChunk) -> list[str]:
    content = message.content
    if isinstance(content, str):
        return [content] if content else []
    parts: list[str] = []
    for block in content:
        if isinstance(block, str):
            if block:
                parts.append(block)
        elif block.get("type") == "text":
            text = block.get("text")
            if isinstance(text, str) and text:
                parts.append(text)
    return parts


def message_text(message: AIMessage) -> str:
    """Extract text content from an `AIMessage`, joining multiple text blocks with newlines."""
    return "\n".join(_text_parts(message))


def chunk_text(chunk: AIMessage | AIMessageChunk) -> str:
    """Extract raw text delta from a streamed `AIMessageChunk`."""
    return "".join(_text_parts(chunk))


type OnText = Callable[[str], Awaitable[None] | None]
"""Receives a reply's text as it arrives, secrets redacted."""


async def deliver_text(on_text: OnText, text: str) -> None:
    """Hand `text` to `on_text`, awaiting it if it is a coroutine function."""
    out = on_text(text)
    if inspect.isawaitable(out):
        await out


async def ask_model(
    model: Runnable[LanguageModelInput, BaseMessage],
    messages: Sequence[BaseMessage],
    *,
    on_text: OnText | None = None,
    thought_source: str | None = None,
) -> AIMessage | None:
    """One reply from `model` to `messages`, or `None` if nothing arrived.

    The reply streams when the model's provider streams (``streaming``), and its text reaches
    `on_text` as it arrives, redacted even where a secret spans chunks. Streamed tool calls
    are assembled before the reply is returned, and their arguments must be one complete JSON
    object: arguments cut off part-way, for example at the output limit, make an invalid tool
    call rather than a repaired guess at what the model meant.

    `thought_source` names the call (``lead`` or a lead ID) for the thinking observer when
    the role's thinking is on, and is `None` when it is off (`vante.agents.thinking`).
    Reasoning the endpoint returns reaches the observer, redacted the same way, and never the
    reply.
    """
    redactor = process_redactor().text_stream()
    thoughts = Thoughts(thought_source)
    chunks: list[AIMessageChunk] = []
    complete: AIMessage | None = None

    async def emit(text: str) -> None:
        if on_text is not None and text:
            await deliver_text(on_text, text)

    completed = False
    try:
        # Tracing callbacks would see the reasoning before redaction.
        with tracing_context(enabled=False) if thought_source is not None else nullcontext():
            config: RunnableConfig | None = (
                {"callbacks": []} if thought_source is not None else None
            )
            async for chunk in model.astream(list(messages), config=config):
                if not isinstance(chunk, (AIMessageChunk, AIMessage)):
                    continue
                thoughts.feed(chunk)
                await emit(redactor.feed(chunk_text(chunk)))
                if isinstance(chunk, AIMessageChunk):
                    chunks.append(chunk)
                else:  # a provider that doesn't stream answers with the complete reply
                    complete = chunk
        completed = True
    finally:
        thoughts.close(completed=completed)
    await emit(redactor.flush())

    if chunks:
        complete = _assembled(add_ai_message_chunks(chunks[0], *chunks[1:]))
    return None if complete is None else without_reasoning(complete)


def _assembled(full: AIMessageChunk) -> AIMessage:
    """The complete reply a stream of chunks adds up to, with strictly parsed tool calls."""
    calls: list[ToolCall] = []
    invalid: list[InvalidToolCall] = []
    for chunk in full.tool_call_chunks:
        name, raw, call_id = chunk.get("name"), chunk.get("args") or "", chunk.get("id")
        arguments = _arguments(raw)
        if name is not None and name != "" and arguments is not None:
            calls.append(ToolCall(name=name, args=arguments, id=call_id, type="tool_call"))
        else:
            invalid.append(
                InvalidToolCall(
                    name=name,
                    args=raw,
                    id=call_id,
                    error="the arguments are not one complete JSON object",
                    type="invalid_tool_call",
                )
            )
    return AIMessage(
        content=full.content,
        tool_calls=calls,
        invalid_tool_calls=invalid,
        usage_metadata=full.usage_metadata,
        response_metadata=full.response_metadata,
        additional_kwargs=full.additional_kwargs,
        id=full.id,
    )


def _arguments(raw: str) -> dict[str, Any] | None:
    if not raw.strip():
        return {}  # a call without arguments
    try:
        arguments = json.loads(raw, strict=False)
    except ValueError:
        return None
    return arguments if isinstance(arguments, dict) else None


_token_observer: ContextVar[Callable[[int], None] | None] = ContextVar(
    "vante_token_observer", default=None
)


@contextmanager
def observe_tokens(observer: Callable[[int], None]) -> Generator[None]:
    """Call `observer` with the tokens of every LLM call made in this context, for all roles.

    Tasks started inside the block inherit the observer, so lead runs started by the
    dispatcher count as well as lead agent turns.
    """
    token = _token_observer.set(observer)
    try:
        yield
    finally:
        _token_observer.reset(token)


def token_counts(message: AIMessage) -> tuple[int | None, int | None]:
    """Return `(input_tokens, output_tokens)` from `message.usage_metadata`.

    A count the provider didn't report is `None` (unknown), including one the provider's
    model client lists as unreported (`UNREPORTED_TOKENS`); a reported zero stays zero.
    """
    usage = message.usage_metadata
    if not isinstance(usage, dict):
        return None, None
    unreported = message.response_metadata.get(UNREPORTED_TOKENS) or ()
    input_tokens, output_tokens = (
        None if field in unreported else _count(usage.get(field))
        for field in ("input_tokens", "output_tokens")
    )
    return input_tokens, output_tokens


def _count(value: object) -> int | None:
    return value if isinstance(value, int) and is_token_count(value) else None


def returned_model(message: AIMessage) -> str | None:
    """The model ID the provider reported answering with, if it reported one."""
    name: object = message.response_metadata.get("model_name")
    if isinstance(name, str) and name.strip():
        return name.strip()
    return None


@dataclass(frozen=True, kw_only=True)
class ModelCalls:
    """How an agent asks its model, and what each call's usage is recorded under."""

    store: Store
    investigation: str
    config: Config
    role: ModelRole
    model_reference: str
    """The configured model."""
    lead: VanteId | None = None
    """The lead a specialist works on, or `None` for the lead agent."""

    async def ask(
        self,
        model: Runnable[LanguageModelInput, BaseMessage],
        messages: Sequence[BaseMessage],
        on_text: OnText | None = None,
    ) -> AIMessage | None:
        """One reply from `model`, as `ask_model` returns it. The caller records its usage."""
        source = "lead" if self.lead is None else str(self.lead)
        return await ask_model(
            model,
            messages,
            on_text=on_text,
            thought_source=source if self.config.thinking.is_on(self.role) else None,
        )

    async def record(self, reply: AIMessage) -> None:
        """Persist the token usage of the call `reply` answers.

        The provider has charged for the call, so a cancellation doesn't lose its row. The
        model the provider reports is recorded next to the configured one.
        """
        input_tokens, output_tokens = token_counts(reply)
        if observer := _token_observer.get():
            observer((input_tokens or 0) + (output_tokens or 0))

        async def _write() -> None:
            async with self.store.write() as tx:
                await tx.record_usage(
                    self.investigation,
                    TokenUsage(
                        role=self.role.value,
                        model=self.model_reference,
                        returned_model=returned_model(reply),
                        endpoint=model_endpoint(self.config, self.model_reference),
                        input_tokens=input_tokens,
                        output_tokens=output_tokens,
                    ),
                    lead=self.lead,
                )

        await finish_shielded(_write())


# Wording servers use when a request exceeds the context window, for errors that don't come
# as LangChain's `ContextOverflowError` (local servers, gateways, older integrations).
_CONTEXT_LIMIT_WORDING = re.compile(
    r"context[ _](length|window)|maximum context|prompt is too long|too many tokens"
    r"|input tokens exceed",
    re.IGNORECASE,
)
REJECTED_REQUEST_STATUSES = frozenset({400, 413, 422})
"""What a provider answers when it won't take a request as sent, such as a conversation in a
shape or of a length its model doesn't accept."""


def is_rejected_request(error: BaseException) -> bool:
    """Whether the provider refused `error`'s request as such, anywhere along its causes."""
    return any(
        getattr(cause, "status_code", None) in REJECTED_REQUEST_STATUSES
        for cause in error_chain(error)
    )


def is_context_limit_error(error: BaseException) -> bool:
    """Whether `error` says the request was larger than the model's context window."""
    if isinstance(error, ContextOverflowError):
        return True
    status = getattr(error, "status_code", None)
    return status in REJECTED_REQUEST_STATUSES and bool(_CONTEXT_LIMIT_WORDING.search(str(error)))


_CONTEXT_LIMIT_ADVICE = {
    ModelRole.LEAD: (
        "Choose a lead model with a larger context window ([models] lead), or send a shorter "
        "message. The brief and the knowledge base are unchanged."
    ),
    ModelRole.SPECIALIST: (
        "Give the specialist a model with a larger context window (its `model` front matter "
        "or [models] specialist), or propose the lead again with fewer subjects or a lower "
        "step limit."
    ),
}


def context_limit_advice(role: ModelRole, model: str) -> str:
    """What to tell the analyst when `model` rejected a request as too large for its context."""
    advice = _CONTEXT_LIMIT_ADVICE.get(role, "Choose a model with a larger context window.")
    return f"the request no longer fits in the context window of {model}. {advice}"
