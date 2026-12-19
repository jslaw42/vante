"""Shared LangGraph runtime helpers for specialists and the lead agent (ADR-0005, ADR-0022)."""

import asyncio
import re
from collections.abc import Coroutine, Sequence
from typing import Any

from langchain_core.exceptions import ContextOverflowError
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage, ToolMessage

from vante.config import ModelRole
from vante.schema import VanteId
from vante.store import Store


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


def token_counts(message: AIMessage) -> tuple[int | None, int | None]:
    """Return `(input_tokens, output_tokens)` from `message.usage_metadata`.

    A count the provider didn't report is `None` (unknown); a reported zero stays zero.
    """
    usage = message.usage_metadata
    if not isinstance(usage, dict):
        return None, None
    return _count(usage.get("input_tokens")), _count(usage.get("output_tokens"))


def _count(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def returned_model(message: AIMessage) -> str | None:
    """The model ID the provider reported answering with, if it reported one."""
    name: object = message.response_metadata.get("model_name")
    if isinstance(name, str) and name.strip():
        return name.strip()
    return None


async def record_llm_usage(
    store: Store,
    investigation: str,
    *,
    role: ModelRole,
    model: str,
    message: AIMessage,
    lead: VanteId | None = None,
) -> None:
    """Persist token usage for one LLM call, shielded against cancellation.

    `model` is the configured model; the model the provider reports is recorded next to it.
    """
    input_tokens, output_tokens = token_counts(message)
    reported_model = returned_model(message)

    async def _write() -> None:
        async with store.write() as tx:
            await tx.record_usage(
                investigation,
                role=role.value,
                model=model,
                returned_model=reported_model,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                lead=lead,
            )

    await finish_shielded(_write())


# Wording servers use when a request exceeds the context window, for errors that don't come
# as LangChain's `ContextOverflowError` (local servers, gateways, older integrations).
_CONTEXT_LIMIT_WORDING = re.compile(
    r"context[ _](length|window)|maximum context|prompt is too long|too many tokens"
    r"|input tokens exceed",
    re.IGNORECASE,
)
_BAD_REQUEST_STATUSES = frozenset({400, 413})


def is_context_limit_error(error: BaseException) -> bool:
    """Whether `error` says the request was larger than the model's context window."""
    if isinstance(error, ContextOverflowError):
        return True
    status = getattr(error, "status_code", None)
    return status in _BAD_REQUEST_STATUSES and bool(_CONTEXT_LIMIT_WORDING.search(str(error)))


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
