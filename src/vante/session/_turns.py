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
    """What the lead agent is doing now and since when, and the messages waiting for it.

    The turn loop and the turns change it. The bottom panel reads it, and interrupts the chat
    turn through it, so the panel needs neither of them.
    """

    def __init__(self) -> None:
        self._changed: Callable[[], None] = lambda: None
        self._started = 0.0
        self._name = ""
        self._interruptible = False
        self._messages: deque[str] = deque()
        self._chat: asyncio.Task[None] | None = None

    def __bool__(self) -> bool:
        """Whether a turn is under way."""
        return bool(self._name)

    def subscribe(self, changed: Callable[[], None]) -> None:
        """Call `changed` whenever the activity begins or ends."""
        self._changed = changed

    @property
    def waiting(self) -> bool:
        """Whether chat messages wait for their turn."""
        return bool(self._messages)

    def enqueue(self, text: str) -> None:
        self._messages.append(text)

    def next_message(self) -> str:
        """Take the message that has waited longest."""
        return self._messages.popleft()

    async def run_chat(self, turn: Coroutine[Any, Any, None]) -> None:
        """Run a chat turn that `interrupt` can discard."""
        self._chat = asyncio.create_task(turn)
        try:
            await self._chat
        finally:
            self._chat = None

    def status(self) -> str:
        if not self._name:
            return ""
        hint = " · esc to interrupt" if self._interruptible else ""
        return f"✻ {self._name}… {self.elapsed()}s{hint}"

    def queued(self) -> str:
        if not self._messages:
            return ""
        more = f" (+{len(self._messages) - 1} more)" if len(self._messages) > 1 else ""
        return "queued: " + redact(self._messages[0]) + more

    def interrupt(self) -> bool:
        """Discard the chat turn under way. Returns `False` when there is none to discard."""
        if self._chat is None or self._chat.done() or not self._interruptible:
            return False
        if not self._chat.cancelling():
            self._chat.cancel()
        return True

    def begin_chat(self) -> None:
        """Begin a chat reply, the one activity the analyst can interrupt."""
        self.begin("Thinking", interruptible=True)

    def begin(self, name: str, *, interruptible: bool = False) -> None:
        self._interruptible = interruptible
        self._name = name
        self._started = time.monotonic()
        self._changed()

    def elapsed(self) -> int:
        """Seconds since the activity began."""
        return int(time.monotonic() - self._started)

    def clear(self) -> None:
        self._interruptible = False
        self._name = ""
        self._changed()


def complete_turn(activity: Activity, display: Display) -> None:
    """Show how long the activity took and clear it."""
    line = f"  Worked for {activity.elapsed()}s · {time.strftime('%H:%M')}"
    display.transcript.turn_timing(redacted_line(line, None))
    activity.clear()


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
        self._ready = asyncio.Event()
        self._reports_ready = False
        self._delivering_reports = False

    @property
    def pending(self) -> bool:
        """Whether messages wait, or reports wait or are being delivered."""
        return self._activity.waiting or self._reports_ready or self._delivering_reports

    def send(self, text: str) -> None:
        """Queue a chat message."""
        self._activity.enqueue(text)
        self._ready.set()

    def reports_ready(self) -> None:
        """Deliver the finished leads' reports before the next message."""
        self._reports_ready = True
        self._ready.set()

    async def run(self) -> None:
        """Take turns until cancelled."""
        while True:
            await self._ready.wait()
            self._ready.clear()
            while self._reports_ready or self._activity.waiting:
                try:
                    if self._reports_ready:
                        self._reports_ready = False
                        self._delivering_reports = True
                        try:
                            await self._deliver_reports()
                        finally:
                            self._delivering_reports = False
                    else:
                        await self._run_chat(self._activity.next_message())
                        await self._refresh_panel()
                except Exception as error:
                    # A failed dispatch or panel refresh must not strand later messages.
                    _logger.exception("The turn loop hit an error")
                    self._display.notice_now(f"error: {error}", style="red")

    async def _run_chat(self, text: str) -> None:
        self._display.transcript.analyst_message(Text(redact(text)))
        self._activity.begin_chat()
        try:
            await self._activity.run_chat(self._chat_turn(text))
        except asyncio.CancelledError:
            parent = asyncio.current_task()
            if parent is None or parent.cancelling():
                raise
            self._display.notice_now("Chat turn discarded.", style="yellow")
        finally:
            self._activity.clear()
