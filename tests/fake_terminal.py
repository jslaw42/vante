"""Drive a Textual session headlessly and read its transcript widgets."""

import asyncio
import io
from collections.abc import Awaitable, Callable
from typing import override

import pytest
from rich.console import Console
from rich.text import Text
from textual import events
from textual.app import App
from textual.pilot import Pilot
from textual.widgets import Static

from vante.panel import SessionApp, SessionDriver
from vante.transcript import BusyIndicator


class PanelOutput:
    columns = 120
    painted = ""
    after_paint: Callable[[], None] | None = None

    def __init__(self, columns: int = 120) -> None:
        self.columns = columns
        self.text = ""
        self.current = ""

    def write(self, data: str) -> None:
        self.text += data

    def record_paint(self, screen: str) -> None:
        self.painted += screen + "\n"

    def screen(self) -> str:
        return self.current

    async def drawn(self, text: str, *, after: int = 0) -> int:
        while (found := self.text.find(text, after)) == -1:
            await asyncio.sleep(0.01)
        return found + len(text)

    async def showing(self, text: str) -> None:
        while text not in self.current:
            await asyncio.sleep(0.01)


_KEYS = {
    "\n": "enter",
    "\r": "enter",
    "\x03": "ctrl+c",
    "\x04": "ctrl+d",
    "\x15": "ctrl+u",
    "\x1b": "escape",
    "\t": "tab",
}


class Script:
    def __init__(self) -> None:
        self.pending: list[events.Key] = []
        self._print_transcript: Callable[[], None] = lambda: None

    def send_text(self, text: str) -> None:
        self.pending.extend(events.Key(_KEYS.get(char, char), char) for char in text)

    def print_transcript(self) -> None:
        """Print entries the session appended since the driver last polled.

        The driver copies the transcript only between polls, so a fake model or container that
        checks the console mid-turn calls this first to see what the session has shown so far.
        """
        self._print_transcript()

    def drive(self, output: PanelOutput, console: Console) -> SessionDriver:
        async def run(app: SessionApp, start: Callable[[], Awaitable[None]]) -> None:
            # Trimming drops the oldest entries, so remember printed ones rather than a count.
            printed: set[Static] = set()

            def print_transcript() -> None:
                _print_new_entries(app, console, printed)

            self._print_transcript = print_transcript
            async with app.run_test(size=(min(console.width, output.columns), 40)) as pilot:
                task = asyncio.ensure_future(start())
                last = ""
                try:
                    while True:
                        finished = task.done()
                        print_transcript()
                        screen = _panel_text(app)
                        if screen != last:
                            last = screen
                            await _show_panel(pilot, output, screen)
                        if finished:
                            await task
                            return
                        for event in self.pending:
                            pilot.app.post_message(event)
                        self.pending.clear()
                        await asyncio.sleep(0.005)
                finally:
                    if not task.done():
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)

        return run


def _print_new_entries(app: SessionApp, console: Console, printed: set[Static]) -> None:
    """Print the transcript entries that aren't in `printed` yet, and add them to it."""
    for entry in app.transcript.query(Static):
        if isinstance(entry, BusyIndicator) or entry in printed:
            continue
        if entry.styles.margin.top:
            console.line()
        console.print(entry.content)
        if entry.styles.margin.bottom:
            console.line()
        printed.add(entry)


def _panel_text(app: App[None]) -> str:
    """What the busy indicator and the bottom panel's rows show now."""
    slots = [
        w for w in app.screen.query(Static) if (w.id or isinstance(w, BusyIndicator)) and w.display
    ]
    return "\n".join(w.content.plain for w in slots if isinstance(w.content, Text))


async def _show_panel(pilot: Pilot[None], output: PanelOutput, screen: str) -> None:
    """Hand `screen`, the panel's new text, to `output`, now and once it is painted."""
    app = pilot.app
    output.current = screen
    output.write(screen + "\n")
    app.call_after_refresh(output.record_paint, screen)
    if output.after_paint is not None:
        await app.wait_for_refresh()
        await pilot.pause()
        output.after_paint()
        output.after_paint = None


def capture_console() -> tuple[Console, io.StringIO]:
    buf = io.StringIO()
    return Console(file=buf, width=120, no_color=True), buf


def type_while_drawing(
    monkeypatch: pytest.MonkeyPatch, pipe: Script, question: str, keys: str
) -> None:
    """Type `keys` once the session asks a question containing `question`, before it is painted.

    The driver only polls the screen, so keys it sends on seeing the question can come after the
    paint on a busy computer, and then they are an answer.
    """
    ask = SessionApp.ask

    async def ask_with_keys(
        app: SessionApp, asked: str, *, default: bool, drop_typeahead: bool = False
    ) -> bool:
        if question in asked:
            after_refresh = app.call_after_refresh

            def type_then_refresh(callback: Callable[[], None]) -> bool:
                # ask() has set the question but not painted it.
                monkeypatch.setattr(app, "call_after_refresh", after_refresh)
                pipe.send_text(keys)
                return after_refresh(callback)

            monkeypatch.setattr(app, "call_after_refresh", type_then_refresh)
        return await ask(app, asked, default=default, drop_typeahead=drop_typeahead)

    monkeypatch.setattr(SessionApp, "ask", ask_with_keys)


class Answer(PanelOutput):
    """Send `answer` on the event loop once `question` has been rendered. `before` runs first, but
    maybe after the paint: to type before it, use `type_while_drawing`."""

    def __init__(
        self,
        send: Callable[[str], None],
        answer: str,
        question: str,
        before: Callable[[], None] = lambda: None,
    ) -> None:
        self.send = send
        self.answer = answer
        self.question = question
        self.before = before
        self.text = ""
        self.answered = False

    @override
    def write(self, data: str) -> None:
        if self.answered:
            return
        self.text += data
        if self.question in self.text:
            self.answered = True
            self.before()
            self.after_paint = lambda: self.send(self.answer)


class PullAnswer(Answer):
    """Answers the question whether to pull an image."""

    def __init__(self, send: Callable[[str], None], answer: str) -> None:
        super().__init__(send, f"{answer}\n", "[Y/n]")
