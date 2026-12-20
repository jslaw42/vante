"""Provider summaries live only for a model call. Signed tool history lives for a turn."""

from collections.abc import Awaitable, Callable, Generator, Sequence
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from time import monotonic
from typing import Any, cast
from uuid import uuid4

from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage, message_chunk_to_message
from langsmith import tracing_context

from vante.agents._runtime import chunk_text
from vante.redaction import process_redactor

type Observer = Callable[[str, str | None, int], None]
_observer: ContextVar[Observer | None] = ContextVar("thinking", default=None)


@contextmanager
def observe_thinking(observer: Observer) -> Generator[None]:
    """Receive redacted deltas by lead ID or 'lead', then None and the elapsed seconds."""
    token = _observer.set(observer)
    try:
        yield
    finally:
        _observer.reset(token)


def _summary(chunk: AIMessage) -> str:
    """LangChain maps Anthropic thinking_delta and signature_delta to the same block type."""
    if isinstance(chunk.content, str):
        return ""
    parts: list[str] = []
    for block in chunk.content:
        if isinstance(block, dict) and block.get("type") == "thinking":
            text = block.get("thinking")
            if isinstance(text, str):
                parts.append(text)
    return "".join(parts)


class ModelTurn:
    """One graph run. Restore the original signed blocks only on the provider boundary."""

    def __init__(self, source: str, enabled: bool) -> None:
        self.source = source
        self.enabled = enabled
        self._originals: dict[str, AIMessage] = {}

    async def invoke(
        self,
        model: Any,
        messages: Sequence[BaseMessage],
        emit: Callable[[str], Awaitable[None]] | None = None,
    ) -> AIMessage:
        if not self.enabled and emit is None:
            return cast(AIMessage, await model.ainvoke(messages))

        prompt = [self._originals.get(m.id or "", m) for m in messages]
        observer = _observer.get() if self.enabled else None
        redactor = process_redactor().text_stream()
        started = monotonic()
        last_thought: float | None = None
        full: AIMessage | None = None
        try:
            # The provider callback would see the original summary before sanitization.
            with tracing_context(enabled=False) if self.enabled else nullcontext():
                config = {"callbacks": []} if self.enabled else None
                async for chunk in model.astream(prompt, config=config):
                    if not isinstance(chunk, AIMessage):
                        continue
                    if observer and (delta := _summary(chunk)):
                        last_thought = monotonic()
                        if safe := redactor.feed(delta):
                            observer(self.source, safe, 0)
                    if emit and (text := chunk_text(chunk)):
                        await emit(text)
                    full = chunk if full is None else cast(AIMessageChunk, full + chunk)
            if observer and last_thought is not None and (tail := redactor.flush()):
                observer(self.source, tail, 0)
        finally:
            if observer and last_thought is not None:
                observer(self.source, None, int(last_thought - started))
        if full is None:
            raise ValueError("model returned no response")
        if isinstance(full, AIMessageChunk):
            full = cast(AIMessage, message_chunk_to_message(full))
        if not self.enabled or not isinstance(full.content, list):
            return full
        # Signed blocks must be replayed intact within a tool loop. Omit the
        # entire sequence from durable history so later turns never send edits.
        content = [
            block
            for block in full.content
            if not (
                isinstance(block, dict)
                and block.get("type") in ("thinking", "redacted_thinking", "reasoning")
            )
        ]
        if not full.tool_calls:
            self._originals.clear()
        elif content != full.content:
            key = full.id or str(uuid4())
            self._originals[key] = full
            return full.model_copy(update={"content": content, "id": key})
        return full.model_copy(update={"content": content})
