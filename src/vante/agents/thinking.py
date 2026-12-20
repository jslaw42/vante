"""Reasoning text an endpoint returns lives only for one model call."""

from collections.abc import Callable, Generator
from contextlib import contextmanager
from contextvars import ContextVar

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
