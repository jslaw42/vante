"""Shared LangGraph runtime helpers for specialists and the lead agent (ADR-0005, ADR-0022)."""

import asyncio
from collections.abc import Callable, Coroutine, Generator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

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


def token_counts(message: AIMessage) -> tuple[int, int]:
    """Return `(input_tokens, output_tokens)` from `message.usage_metadata`."""
    usage = message.usage_metadata
    if not isinstance(usage, dict):
        return 0, 0
    return int(usage.get("input_tokens") or 0), int(usage.get("output_tokens") or 0)


async def record_llm_usage(
    store: Store,
    investigation: str,
    *,
    role: ModelRole,
    model: str,
    message: AIMessage,
    lead: VanteId | None = None,
) -> None:
    """Persist token usage for one LLM call, shielded against cancellation."""
    input_tokens, output_tokens = token_counts(message)
    if observer := _token_observer.get():
        observer(input_tokens + output_tokens)

    async def _write() -> None:
        async with store.write() as tx:
            await tx.record_usage(
                investigation,
                role=role.value,
                model=model,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                lead=lead,
            )

    await finish_shielded(_write())
