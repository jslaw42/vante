"""Finishing a cleanup that a cancellation or Ctrl-C would otherwise cut short."""

import asyncio
import contextlib
import signal
import threading
from collections.abc import Coroutine, Generator
from types import FrameType
from typing import Any, ClassVar


class _DeferredSigint:
    """A SIGINT handler that holds an interrupt back until the last cleanup under it ends.

    `KeyboardInterrupt` stops the event loop even when it is raised inside one task, so only the
    last of several concurrent cleanups may raise it. The first to start installs a handler, and
    the others join it.
    """

    _current: ClassVar["_DeferredSigint | None"] = None
    """The one that cleanups are under now. SIGINT is the whole process's, so it is too."""

    def __init__(self, previous: Any) -> None:
        self._previous = previous
        self._active = 0
        self._received = False

    def __call__(self, _signum: int, _frame: FrameType | None) -> None:
        self._received = True

    @classmethod
    def join(cls) -> "_DeferredSigint | None":
        """The handler to hold SIGINT under, installed if no cleanup is under one yet. `None`
        where SIGINT can't be deferred: outside the main thread, or when it is ignored or not
        Python's to handle."""
        if threading.current_thread() is not threading.main_thread():
            return None
        if cls._current is not None:
            return cls._current
        previous = signal.getsignal(signal.SIGINT)
        if previous is None or previous is signal.SIG_IGN:
            return None
        deferred = cls(previous)
        try:
            signal.signal(signal.SIGINT, deferred)
        except ValueError:
            return None
        cls._current = deferred
        return deferred

    @contextlib.contextmanager
    def hold(self) -> Generator[None]:
        """Defer SIGINT for the block. The last block to end restores the previous handler and
        raises the interrupt if one arrived."""
        self._active += 1
        try:
            yield
        finally:
            self._active -= 1
            if not self._active:
                signal.signal(signal.SIGINT, self._previous)
                type(self)._current = None
                if self._received:
                    raise KeyboardInterrupt


async def uninterruptible(coro: Coroutine[Any, Any, None]) -> None:
    """Finish `coro` even if the calling task is cancelled or interrupted, then re-raise any
    `CancelledError` or `KeyboardInterrupt` that arrived while waiting.

    `coro` must bound itself with a deadline so a stuck operation can't hang forever.
    """
    task = asyncio.create_task(coro)
    interrupted: BaseException | None = None
    deferred = _DeferredSigint.join()
    with contextlib.nullcontext() if deferred is None else deferred.hold():
        while not task.done():
            try:
                await asyncio.shield(task)
            except (asyncio.CancelledError, KeyboardInterrupt) as error:
                if interrupted is None or isinstance(error, KeyboardInterrupt):
                    interrupted = error
    if interrupted is not None:
        if not task.cancelled():
            task.exception()
        raise interrupted
