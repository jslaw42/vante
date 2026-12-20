"""Reasoning text an endpoint returns lives only for one model call.

When a role's thinking is on, its chat model keeps the reasoning an endpoint returns
(`vante.llm.REASONING`). `ask_model` passes it, redacted, to the observer installed with
`observe_thinking`, then takes it out of the reply, so checkpoints and later requests never
hold it.
"""

from collections.abc import Callable, Generator
from contextlib import contextmanager
from contextvars import ContextVar
from time import monotonic

from langchain_core.messages import AIMessage, AIMessageChunk

from vante.llm import REASONING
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


class Thoughts:
    """One model call's reasoning on its way to the observer, redacted even where a secret
    spans deltas. `source` is ``lead`` or a lead ID; `None` shows nothing."""

    def __init__(self, source: str | None) -> None:
        self._source = source or ""
        self._observer = _observer.get() if source is not None else None
        self._redactor = process_redactor().text_stream()
        self._started = monotonic()
        self._last: float | None = None

    def feed(self, message: AIMessage | AIMessageChunk) -> None:
        if self._observer is None:
            return
        delta = message.additional_kwargs.get(REASONING)
        if not isinstance(delta, str) or not delta:
            return
        self._last = monotonic()
        if safe := self._redactor.feed(delta):
            self._observer(self._source, safe, 0)

    def close(self, *, completed: bool) -> None:
        """End the call: the held-back tail if it `completed`, then the time spent thinking."""
        if self._observer is None or self._last is None:
            return
        if completed and (tail := self._redactor.flush()):
            self._observer(self._source, tail, 0)
        self._observer(self._source, None, int(self._last - self._started))


def without_reasoning(message: AIMessage) -> AIMessage:
    """`message` without the reasoning its model call returned."""
    if REASONING not in message.additional_kwargs:
        return message
    kwargs = {k: v for k, v in message.additional_kwargs.items() if k != REASONING}
    return message.model_copy(update={"additional_kwargs": kwargs})
