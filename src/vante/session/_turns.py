"""The turn loop: one worker that serializes chat and report turns on the investigation thread.

It drains pending reports before queued messages while the panel continues to accept input.
What a turn does is up to the functions the loop is given.
"""

import asyncio
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable, Coroutine
from typing import Any

from rich.text import Text

from vante.session._rendering import Display, redact, redacted_line

_logger = logging.getLogger(__name__)


class Activity:
    """What the lead agent is doing now and since when, for the panel's busy indicator."""

    def __init__(self, display: Display, redraw: Callable[[], None]) -> None:
        self._display = display
        self._redraw = redraw
        self._started = 0.0
        self._name = ""
        self.interruptible = False

    def __bool__(self) -> bool:
        """Whether a turn is under way."""
        return bool(self._name)

    def status(self) -> str:
        if not self._name:
            return ""
        elapsed = int(time.monotonic() - self._started)
        hint = " · esc to interrupt" if self.interruptible else ""
        return f"✻ {self._name}… {elapsed}s{hint}"

    def begin_chat(self) -> None:
        """Begin a chat reply, the one activity the analyst can interrupt."""
        self.begin("Thinking", interruptible=True)

    def begin(self, name: str, *, interruptible: bool = False) -> None:
        self.interruptible = interruptible
        self._name = name
        self._started = time.monotonic()
        self._redraw()

    def complete(self) -> None:
        """Show how long the activity took and clear it."""
        elapsed = int(time.monotonic() - self._started)
        line = f"  Worked for {elapsed}s · {time.strftime('%H:%M')}"
        self._display.transcript.turn_timing(redacted_line(line, None))
        self.clear()

    def clear(self) -> None:
        self.interruptible = False
        self._name = ""
        self._redraw()


class TurnLoop:
    """One writer for the lead agent thread. Reports take priority over queued chat."""

    def __init__(
        self,
        display: Display,
        activity: Activity,
        *,
        chat: Callable[[str], Coroutine[Any, Any, None]],
        deliver_reports: Callable[[], Awaitable[None]],
        refresh_panel: Callable[[], Awaitable[None]],
    ) -> None:
        self._display = display
        self._activity = activity
        self._chat_turn = chat
        self._deliver_reports = deliver_reports
        self._refresh_panel = refresh_panel
        self._queue: deque[str] = deque()
        self._ready = asyncio.Event()
        self._reports_ready = False
        self._delivering_reports = False
        self._chat: asyncio.Task[None] | None = None

    @property
    def pending(self) -> bool:
        """Whether messages wait, or reports wait or are being delivered."""
        return bool(self._queue) or self._reports_ready or self._delivering_reports

    def send(self, text: str) -> None:
        """Queue a chat message."""
        self._queue.append(text)
        self._ready.set()

    def reports_ready(self) -> None:
        """Deliver the finished leads' reports before the next message."""
        self._reports_ready = True
        self._ready.set()

    def interrupt(self) -> bool:
        """Discard the chat turn under way. Returns `False` when there is none to discard."""
        if self._chat is None or self._chat.done() or not self._activity.interruptible:
            return False
        if not self._chat.cancelling():
            self._chat.cancel()
        return True

    def queued(self) -> str:
        if not self._queue:
            return ""
        more = f" (+{len(self._queue) - 1} more)" if len(self._queue) > 1 else ""
        return "queued: " + redact(self._queue[0]) + more

    async def run(self) -> None:
        """Take turns until cancelled."""
        while True:
            await self._ready.wait()
            self._ready.clear()
            while self._reports_ready or self._queue:
                try:
                    if self._reports_ready:
                        self._reports_ready = False
                        self._delivering_reports = True
                        try:
                            await self._deliver_reports()
                        finally:
                            self._delivering_reports = False
                    else:
                        await self._run_chat(self._queue.popleft())
                        await self._refresh_panel()
                except Exception as error:
                    # A failed dispatch or panel refresh must not strand later messages.
                    _logger.exception("The turn loop hit an error")
                    self._display.notice_now(f"error: {error}", style="red")

    async def _run_chat(self, text: str) -> None:
        self._display.transcript.analyst_message(Text(redact(text)))
        self._activity.begin_chat()
        self._chat = asyncio.create_task(self._chat_turn(text))
        try:
            await self._chat
        except asyncio.CancelledError:
            parent = asyncio.current_task()
            if parent is None or parent.cancelling():
                raise
            self._display.notice_now("Chat turn discarded.", style="yellow")
        finally:
            self._chat = None
            self._activity.clear()
