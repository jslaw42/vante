"""The Textual session and its pinned bottom panel (ADR-0036)."""

import asyncio
import os
import re
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import override

from prompt_toolkit.buffer import Buffer, CompletionState
from prompt_toolkit.completion import CompleteEvent, Completer, Completion
from prompt_toolkit.document import Document
from prompt_toolkit.history import History
from rich.cells import cell_len, chop_cells
from rich.style import Style
from rich.text import Text
from textual import events
from textual.app import App, ComposeResult
from textual.containers import VerticalScroll
from textual.filter import NoColor
from textual.screen import Screen
from textual.widgets import Static

from vante.progress import JobProgress
from vante.transcript import INPUT_GRAY, TranscriptSearch, TranscriptView

_FOOTER_ROWS = 2
# Keeps the summary column steady while Tab scrolls, without one long entry pushing it away.
_COMPLETION_WIDTH = 24

_PROMPT = "❯ "
_SEARCH_PROMPT = "find: "
_PLACEHOLDER = "Ask about this investigation, or type / for commands"
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_CURSOR = Style(color="#2c2c2c", bgcolor="#acb1aa")

_SHORTCUTS = (
    "/ for commands · @ for entities · $ for leads · option/shift-drag to select\n"
    "tab to complete · ↑/↓ for history · ctrl+j to toggle jobs · ctrl+d to quit\n"
    "ctrl+c to clear input · esc or ctrl+c to discard chat · ctrl+f to find"
)
_SEARCH_HINTS = "↑ or enter for previous · ↓ for next · esc to end search"


def _empty_slot() -> str:
    return ""


def format_tokens(count: int) -> str:
    """Format a token count compactly: `950`, `12.4k`, `3.1M`."""
    if count < 1000:
        return str(count)
    if round(count / 1000, 1) < 1000:
        return f"{count / 1000:.1f}k"
    return f"{count / 1_000_000:.1f}M"


def _wrap(text: str, width: int) -> list[str]:
    """Break `text` into rows between words, keeping every character so a cursor can sit on it.

    Words leave the last column free for the space or cursor after them. Only further spaces
    make a row longer than `width`.
    """
    rows = [""]
    for part in re.findall(r"\S+|\s+", text):
        if part.isspace():
            rows[-1] += part
            continue
        if rows[-1] and cell_len(rows[-1] + part) >= width:
            rows.append("")
        if cell_len(part) >= width:
            rows[-1:] = chop_cells(part, max(1, width - 1))
        else:
            rows[-1] += part
    return rows


class SessionScreen(Screen[None], inherit_bindings=False):
    """Leave Ctrl-C to the editor even when transcript text is selected."""


class SessionApp(App[None], inherit_bindings=False):
    """Keep the editor alive across questions and the transcript across turns."""

    CSS = """
    Screen { background: ansi_default; color: ansi_default; }
    TranscriptView { height: 1fr; margin-bottom: 1; scrollbar-size: 1 1; }
    .analyst { background: #363636; color: #ffffff; padding: 1 0; }
    .reply { color: #ffffff; }
    .notice { color: #888888; }
    #editor {
        text-wrap: nowrap; text-overflow: fold;
        background: #2c2c2c; color: #ffffff;
        max-height: 50%; overflow-y: auto;
        padding: 1 0;
    }
    #editor.no-color {
        padding: 0;
        border-top: solid ansi_default; border-bottom: solid ansi_default;
    }
    #editor.compact { padding: 0; border: none; }
    #footer, #jobs, #queued, #unseen { text-wrap: nowrap; text-overflow: clip; }
    #footer, #completions { padding-left: 2; }
    #completions {
        overlay: screen; offset: 0 -100%;
        background: ansi_default; text-wrap: nowrap; text-overflow: clip;
    }
    #footer.shortcuts { text-wrap: wrap; text-overflow: fold; }
    #job-list { height: auto; max-height: 55%; }
    #editor.question { text-wrap: wrap; }
    """
    AUTO_FOCUS = None

    @override
    def get_default_screen(self) -> SessionScreen:
        return SessionScreen()

    def __init__(
        self,
        *,
        history: History,
        completer: Completer,
        model: str,
        investigation: str,
        policy: Callable[[], str],
        status: Callable[[], str] = _empty_slot,
        interrupt: Callable[[], bool] | None = None,
        queued: Callable[[], str] = _empty_slot,
        progress: JobProgress,
    ) -> None:
        super().__init__(ansi_color=True)
        # Textual treats even an empty NO_COLOR as set.
        if self.no_color and os.getenv("NO_COLOR") == "":
            self.no_color = False
            for line_filter in self.get_line_filters():
                if isinstance(line_filter, NoColor):
                    line_filter.enabled = False
        self._question = ""
        self._status = status
        self._interrupt = interrupt
        self._tokens = 0
        self._progress = progress
        self._thoughts: dict[str, str] = {}
        self._expanded = False
        self._proposed = 0
        self._reading = False
        self._showing_shortcuts = False

        def footer() -> str:
            jobs = progress.jobs()
            running = sum(job.started_at is not None for job in jobs)
            queued = len(jobs) - running
            proposed = self._proposed
            noun = "lead" if proposed == 1 else "leads"
            return (
                f"{model} · {investigation} · auto: {policy()} · "
                f"{format_tokens(self._tokens)} tokens\n"
                f"{running} running · {queued} queued · {proposed} proposed {noun}"
                " · ? for shortcuts"
            )

        self._footer = footer
        self._queued = queued
        self._editor = Buffer(history=history, completer=completer, multiline=False)
        self._answer = Buffer(multiline=False)
        self._query = Buffer(multiline=False)
        self._search: TranscriptSearch | None = None
        self.transcript = TranscriptView()
        self._keys: asyncio.Queue[events.Key | events.Paste | None] = asyncio.Queue()
        self._slots = {
            name: Static(id=name)
            for name in (
                "unseen",
                "queued",
                "jobs",
                "completions",
                "editor",
                "footer",
            )
        }
        # Once shown, the input stays on screen across submits and questions.
        self._input_shown = False

    @override
    def compose(self) -> ComposeResult:
        yield self.transcript
        for name, slot in self._slots.items():
            if name == "jobs":
                yield VerticalScroll(slot, id="job-list", can_focus=False)
            else:
                yield slot

    def on_mount(self) -> None:
        self._unsubscribe = self._progress.subscribe(self.redraw)
        self.set_interval(0.5, self.redraw)
        self.redraw()

    def on_unmount(self) -> None:
        self._unsubscribe()

    def on_resize(self) -> None:
        if self._search is not None:
            # Entries rewrap on the next layout, so count matches after it.
            self.call_after_refresh(self._relayout_search)
        # Textual stores the new size only after this handler.
        self.call_later(self.redraw)

    def _relayout_search(self) -> None:
        if self._search is not None:
            self._search.relayout()
            self.redraw()

    def on_transcript_view_unseen(self) -> None:
        self.redraw()

    def on_key(self, event: events.Key) -> None:
        if event.key == "pageup":
            self.transcript.scroll_page_up(animate=False)
        elif event.key == "pagedown":
            if self.transcript.scroll_y < self.transcript.max_scroll_y:
                self.transcript.scroll_page_down(animate=False)
        else:
            self._keys.put_nowait(event)

    def on_paste(self, event: events.Paste) -> None:
        self._keys.put_nowait(event)

    def thinking(self, source: str, delta: str | None) -> None:
        """Keep a bounded, independent tail per active model call."""
        if delta is None:
            self._thoughts.pop(source, None)
        else:
            clean = "".join(c if c.isprintable() or c == "\n" else " " for c in delta)
            self._thoughts[source] = (self._thoughts.get(source, "") + clean)[-4096:]
        self.redraw()

    def _thinking_rows(self) -> str:
        if not self._thoughts:
            return ""
        source = "lead" if "lead" in self._thoughts else next(iter(self._thoughts))
        prefix = "" if source == "lead" else f"{source} · "
        width = max(1, self.transcript.scrollable_content_region.width - len(prefix))
        rows = [
            prefix + row
            for line in self._thoughts[source].splitlines()[-3:]
            for row in chop_cells(line, width)
        ]
        return "\n".join(rows[-3:])

    def redraw(self) -> None:
        if not self.transcript.is_mounted:
            return
        unseen = self.transcript.unseen
        self._show("unseen", Text(f"↓ {unseen} new" if unseen else "", style="dim"))
        self.transcript.show_busy(self._status(), self._thinking_rows())
        visible = self._input_shown
        self._show("queued", Text(self._queued() if visible else "", style="dim", no_wrap=True))
        self._show("jobs", Text(self._jobs() if visible else "", no_wrap=True))
        editor = self._slots["editor"]
        editor.set_class(bool(self._question), "question")
        editor.set_class(self.no_color, "no-color")
        editor.set_class(self._compact, "compact")
        line = self._input_line()
        self._show("editor", line if visible else Text())
        self._show("completions", self._completions(line) if visible else Text())
        self._slots["footer"].set_class(self._showing_shortcuts, "shortcuts")
        self._show("footer", self._hints() if visible else Text())

    def _show(self, name: str, text: Text) -> None:
        slot = self._slots[name]
        if slot.content != text:
            slot.display = bool(text)
            slot.update(text)

    @property
    def _compact(self) -> bool:
        """Short terminals drop the input's padding or rules to save rows."""
        return self.size.height < 8

    def _input_line(self) -> Text:
        # Reverse video marks the cursor where colours can't.
        cursor_style = "reverse" if self.no_color else _CURSOR
        if self._question and self._search is None:
            line = Text(self._question)
            cursor = len(line) + self._answer.cursor_position
            line.append(self._answer.text + " ")
            line.stylize(cursor_style, cursor, cursor + 1)
            return line
        if self._search is not None:
            buf, prompt = self._query, _SEARCH_PROMPT
        else:
            buf, prompt = self._editor, _PROMPT
        mark = f"bold {INPUT_GRAY}"
        width = max(2, self.size.width - len(prompt))
        if buf is self._editor and not buf.text:
            hint = Text(_PLACEHOLDER, "dim" if self.no_color else INPUT_GRAY)
            hint.truncate(width, overflow="ellipsis")
            hint.stylize(cursor_style, 0, 1)
            return Text.assemble((prompt, mark), hint)
        # One space per control character, tabs included, keeps the cursor's offset.
        wrapped = _wrap(_CONTROL.sub(" ", buf.text) + " ", width)
        cursor, cursor_row = buf.cursor_position, 0
        while cursor >= len(wrapped[cursor_row]):
            cursor -= len(wrapped[cursor_row])
            cursor_row += 1
        rows: list[Text] = []
        for index, content in enumerate(wrapped):
            row = Text(content)
            row.truncate(width, overflow="crop")
            if index == cursor_row:
                # On spaces past the edge, the cursor waits in the last column.
                column = min(cursor, len(row) - 1)
                row.stylize(cursor_style, column, column + 1)
            rows.append(Text.assemble((" " * len(prompt) if index else prompt, mark), row))
        # Keep the cursor in view even when a paste exceeds half the screen.
        height = max(1, self.size.height // 2 - (0 if self._compact else 2))
        first = max(0, cursor_row - height + 1)
        return Text("\n").join(rows[first : first + height])

    def _hints(self) -> Text:
        if self._search is not None:
            text = f"{self._search.status()}\n{_SEARCH_HINTS}"
            return Text(text, no_wrap=True, overflow="crop", style="dim")
        if self._showing_shortcuts:
            return Text(_SHORTCUTS, style="dim")
        return Text(self._footer(), no_wrap=True, overflow="crop", style="dim")

    def _completions(self, input_line: Text) -> Text:
        """Up to eight matches, never more than fit between the top and a wrapped input."""
        if self._question or self._search is not None or not self._editor.text:
            return Text()
        state = self._editor.complete_state
        matches = self._matches() if state is None else state.completions
        if not matches:
            return Text()
        input_rows = input_line.plain.count("\n") + 1
        padding = 0 if self._compact else 2
        limit = min(8, self.size.height - input_rows - padding - _FOOTER_ROWS)
        if limit <= 0:
            return Text()
        selected = 0 if state is None else state.complete_index or 0
        start = max(0, selected + 1 - limit)
        width = min(_COMPLETION_WIDTH, max(len(m.text) for m in matches))
        rows = Text(no_wrap=True, overflow="crop")
        for m in matches[start : start + limit]:
            if rows:
                rows.append("\n")
            rows.append(f"{m.text:<{width}}  ")
            rows.append(m.display_meta_text, style="dim")
        return rows

    @property
    def tokens(self) -> int:
        """LLM tokens used in this session across all roles."""
        return self._tokens

    def add_tokens(self, count: int) -> None:
        """Add LLM tokens used in this session to the footer total."""
        self._tokens += count
        self.redraw()

    def update_proposed(self, count: int) -> None:
        """Show the investigation's proposed lead count in the footer."""
        self._proposed = count
        self.redraw()

    def _jobs(self) -> str:
        rows = self._progress.rows(datetime.now(UTC))
        visible = rows if self._expanded else rows[:3]
        lines = [f"⎿ {row}" for row in visible]
        if len(rows) > 3:
            lines.append(
                "ctrl+j to collapse"
                if self._expanded
                else f"+{len(rows) - 3} more · ctrl+j to expand"
            )
        return "\n".join(lines)

    def _matches(self) -> list[Completion]:
        return list(self._editor.completer.get_completions(self._editor.document, CompleteEvent()))

    def pause(self) -> None:
        if self._reading:
            self._keys.put_nowait(None)

    async def read(self) -> str | None:
        self._input_shown = self._reading = True
        self._editor.load_history_if_not_yet_loaded()
        try:
            line = await self._read_line(self._editor)
        finally:
            self._reading = self._showing_shortcuts = False
        if line is not None and line.strip():
            self.transcript.follow()
        return line

    async def find(self, query: str) -> None:
        """Search the transcript for `query` until the analyst presses Esc."""
        self._input_shown = self._reading = True
        try:
            await self._find(query)
        finally:
            self._reading = False

    async def _find(self, query: str) -> bool:
        """Search until Esc or Ctrl-C. Returns `False` when a question paused the input."""
        search = self._search = TranscriptSearch(self.transcript)
        self._query.reset(Document(query))
        search.find(query)
        try:
            while True:
                self.redraw()
                event = await self._keys.get()
                if event is None:
                    return False
                if isinstance(event, events.Paste):
                    self._query.insert_text(event.text.replace("\r", "").replace("\n", " "))
                elif event.key in ("escape", "ctrl+c"):
                    return True
                elif event.key in ("up", "enter"):
                    search.step(-1)
                elif event.key == "down":
                    search.step(1)
                else:
                    self._edit(self._query, event)
                if self._query.text != search.query:
                    search.find(self._query.text)
        finally:
            search.end()
            self._search = None
            self._showing_shortcuts = False
            self.redraw()

    async def ask(self, question: str, *, default: bool, drop_typeahead: bool = False) -> bool:
        self._question = question
        self._input_shown = True
        self._answer.reset()
        try:
            self.redraw()
            if drop_typeahead:
                # The provider disclosure or merge preview must accompany the question.
                self.transcript.follow()
            # `App.wait_for_refresh` asserts here because `run_async` leaves the app's task unset,
            # and the screen's own can return before the question is painted.
            painted = asyncio.Event()
            self.call_after_refresh(painted.set)
            await painted.wait()
            # Key events may still be in Textual's event queue when consent becomes visible.
            since = time.monotonic() if default or drop_typeahead else 0
            result = await self._read_line(self._answer, since=since)
            if result is None:
                return False
            answer = result.strip().lower()
            return answer in ("y", "yes") if answer else default
        finally:
            self._question = ""
            self.redraw()

    async def _read_line(self, buf: Buffer, *, since: float = 0) -> str | None:
        while True:
            self.redraw()
            event = await self._keys.get()
            if event is None:
                return None
            if event.time < since:
                continue
            if isinstance(event, events.Paste):
                self._showing_shortcuts = False
                buf.insert_text(event.text.replace("\r", "").replace("\n", " "))
                continue
            key = event.key
            shortcuts = self._showing_shortcuts
            self._showing_shortcuts = False
            if key == "enter":
                result = buf.text
                buf.reset(append_to_history=not self._question)
                self.redraw()
                return result
            if key == "ctrl+c":
                if not self._question and self._interrupt and self._interrupt():
                    continue
                buf.reset()
                return None
            if key == "ctrl+d" and (self._question or not buf.text):
                raise EOFError
            if key == "ctrl+j":
                if len(self._progress.jobs()) > 3:
                    self._expanded = not self._expanded
            elif key == "escape":
                if not self._question and not buf.text and self._interrupt:
                    self._interrupt()
            elif event.character == "?" and not self._question and not buf.text:
                self._showing_shortcuts = not shortcuts
            elif key in ("tab", "shift+tab") and not self._question:
                if buf.complete_state is None:
                    matches = self._matches()
                    if not matches:
                        continue
                    buf.complete_state = CompletionState(buf.document, matches)
                if key == "tab":
                    buf.complete_next()
                else:
                    buf.complete_previous()
            elif key == "ctrl+f" and buf is self._editor:
                if not await self._find(""):
                    return None
            elif key == "up":
                buf.history_backward()
            elif key == "down":
                buf.history_forward()
            else:
                self._edit(buf, event)

    def _edit(self, buf: Buffer, event: events.Key) -> None:
        """Apply one line-editing key shared by the input, answers and the search query."""
        key = event.key
        if key == "ctrl+w":
            buf.delete_before_cursor(-(buf.document.find_start_of_previous_word(WORD=True) or 0))
        elif key == "ctrl+t":
            buf.swap_characters_before_cursor()
        elif key == "ctrl+left":
            buf.cursor_position += buf.document.find_previous_word_beginning() or 0
        elif key == "ctrl+right":
            buf.cursor_position += buf.document.find_next_word_ending() or 0
        elif key in ("home", "ctrl+a"):
            buf.cursor_position = 0
        elif key in ("end", "ctrl+e"):
            buf.cursor_position = len(buf.text)
        elif key in ("left", "ctrl+b"):
            buf.cursor_left()
        elif key in ("right", "ctrl+f"):
            buf.cursor_right()
        elif key in ("delete", "ctrl+d"):
            buf.delete()
        elif key == "backspace":
            buf.delete_before_cursor()
        elif key == "ctrl+u":
            buf.delete_before_cursor(buf.cursor_position)
        elif key == "ctrl+k":
            buf.delete(len(buf.text))
        elif event.is_printable and event.character is not None:
            buf.insert_text(event.character)


type SessionDriver = Callable[[SessionApp, Callable[[], Awaitable[None]]], Awaitable[None]]


async def run_app(panel: SessionApp, start: Callable[[], Awaitable[None]]) -> None:
    """Run the session in Textual's context and propagate failures after terminal cleanup."""

    async def session() -> None:
        try:
            await start()
        finally:
            panel.exit()

    task: asyncio.Task[None] | None = None

    def launch() -> None:
        nonlocal task
        task = asyncio.create_task(session())

    panel.call_after_refresh(launch)
    try:
        await panel.run_async()
    finally:
        if task is not None:
            if not task.done():
                task.cancel()
            await task
