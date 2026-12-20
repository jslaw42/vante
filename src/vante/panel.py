"""The bottom panel of an investigation session (ADR-0029).

A non-full-screen prompt_toolkit `Application` stacks, from top to bottom: a status line, the
jobs list, the input (or a question that temporarily replaces it) and a two-line footer. Empty
slots take no rows. The transcript prints above the panel into the terminal's own scrollback.
"""

import asyncio
import os
import select
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from prompt_toolkit import Application
from prompt_toolkit.application import get_app
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.completion import Completer
from prompt_toolkit.filters import Condition, Filter, has_completions
from prompt_toolkit.formatted_text import AnyFormattedText
from prompt_toolkit.history import History
from prompt_toolkit.input import Input, create_pipe_input
from prompt_toolkit.input.typeahead import clear_typeahead
from prompt_toolkit.key_binding import KeyBindings, KeyPressEvent
from prompt_toolkit.key_binding.key_processor import KeyProcessor
from prompt_toolkit.layout import ConditionalContainer, HSplit, Layout, VerticalAlign, Window
from prompt_toolkit.layout.containers import Container
from prompt_toolkit.layout.controls import BufferControl, FormattedTextControl
from prompt_toolkit.layout.menus import CompletionsMenu
from prompt_toolkit.layout.processors import BeforeInput
from prompt_toolkit.output import ColorDepth, Output
from prompt_toolkit.styles import Style
from rich.cells import chop_cells

from vante.progress import JobProgress

_SHORTCUTS = (
    "/ for commands · tab to complete · ↑/↓ for history · ctrl+j to toggle jobs\n"
    "ctrl+c to clear input · esc or ctrl+c to discard chat · ctrl+d to quit"
)


class _Paused(Exception):
    """A question needs the panel while the analyst is typing."""


@dataclass(frozen=True)
class _Line:
    """A one-line input that wraps instead of scrolling sideways."""

    buffer: Buffer
    window: Window


def _empty_slot() -> str:
    return ""


def format_tokens(count: int) -> str:
    """Format a token count compactly: `950`, `12.4k`, `3.1M`."""
    if count < 1000:
        return str(count)
    if round(count / 1000, 1) < 1000:
        return f"{count / 1000:.1f}k"
    return f"{count / 1_000_000:.1f}M"


class BottomPanel:
    """The bottom panel: owns the terminal between transcript writes, including the draft.

    Job progress drives both the list and the footer. Only one of `read` and `ask`
    runs at a time.
    """

    def __init__(
        self,
        *,
        history: History,
        completer: Completer,
        input: Input | None,
        output: Output | None,
        model: str,
        investigation: str,
        policy: Callable[[], str],
        status: Callable[[], str] = _empty_slot,
        interrupt: Callable[[], bool] | None = None,
        queued: Callable[[], str] = _empty_slot,
        progress: JobProgress,
    ) -> None:
        self._question = ""
        self._refresh: Callable[[], None] | None = None
        self._status = status
        self._interrupt = interrupt
        self._tokens = 0
        self._progress = progress
        self._thoughts: dict[str, str] = {}
        self._expanded = False
        self._proposed = 0
        self._reading = False
        self._showing_shortcuts = False
        self._shortcuts_before_key = False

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

        self._editor = self._line(
            [("class:accent bold", "❯ ")], history=history, completer=completer
        )
        self._answer = self._line(lambda: self._question)
        asking = Condition(lambda: bool(self._question))
        showing_shortcuts = Condition(lambda: self._showing_shortcuts)
        layout = HSplit(
            [
                _slot(status),
                _slot(self._thinking_rows, style="dim"),
                ConditionalContainer(
                    Window(FormattedTextControl(queued), style="dim", height=1),
                    Condition(lambda: bool(queued())),
                ),
                _slot(self._jobs),
                _input_rule(),
                ConditionalContainer(self._editor.window, ~asking),
                ConditionalContainer(self._answer.window, asking),
                _input_rule(),
                CompletionsMenu(max_height=8, scroll_offset=1),
                ConditionalContainer(
                    Window(
                        FormattedTextControl(_SHORTCUTS),
                        wrap_lines=True,
                        dont_extend_height=True,
                        style="dim",
                    ),
                    showing_shortcuts & ~has_completions,
                ),
                _footer(footer, ~showing_shortcuts & ~has_completions),
            ],
            align=VerticalAlign.BOTTOM,
        )
        self._app = Application[str](
            layout=Layout(layout, focused_element=self._editor.window),
            input=input,
            output=output,
            key_bindings=self._key_bindings(asking),
            erase_when_done=True,
            style=Style.from_dict({"accent": "ansicyan", "editor": "bg:#243040 #eef4fa"}),
            # no-color.org: a non-empty NO_COLOR turns colour off, whatever the output.
            color_depth=lambda: (
                ColorDepth.DEPTH_1_BIT if bool(os.environ.get("NO_COLOR")) else None
            ),
        )
        self._app.key_processor.before_key_press += self._dismiss_shortcuts

    def _line(
        self,
        prompt: AnyFormattedText,
        *,
        history: History | None = None,
        completer: Completer | None = None,
    ) -> _Line:
        def accept(buffer: Buffer) -> bool:
            self._app.exit(result=buffer.text)
            return False

        buffer = Buffer(
            multiline=False,
            history=history,
            completer=completer,
            complete_while_typing=completer is not None,
            accept_handler=accept,
        )
        control = BufferControl(buffer, input_processors=[BeforeInput(prompt)])
        return _Line(
            buffer, Window(control, wrap_lines=True, dont_extend_height=True, style="class:editor")
        )

    def _key_bindings(self, asking: Filter) -> KeyBindings:
        keys = KeyBindings()
        empty_input = Condition(lambda: not self._editor.buffer.text)

        @keys.add("escape", filter=~asking & empty_input)
        def interrupt_chat(event: KeyPressEvent) -> None:
            if self._interrupt:
                self._interrupt()

        @keys.add("c-j")
        def toggle_jobs(event: KeyPressEvent) -> None:
            if len(self._progress.jobs()) > 3:
                self._expanded = not self._expanded

        @keys.add("c-c")
        @keys.add("<sigint>")
        def cancel(event: KeyPressEvent) -> None:
            if not asking() and self._interrupt and self._interrupt():
                return
            event.app.exit(exception=KeyboardInterrupt())

        @keys.add("c-d", filter=asking | empty_input)
        def eof(event: KeyPressEvent) -> None:
            event.app.exit(exception=EOFError())

        @keys.add("?", filter=~asking & empty_input)
        def toggle_shortcuts(event: KeyPressEvent) -> None:
            self._showing_shortcuts = not self._shortcuts_before_key

        return keys

    def _dismiss_shortcuts(self, _: KeyProcessor) -> None:
        # Any key hides the shortcuts and then does what it normally does; `?` toggles them.
        self._shortcuts_before_key, self._showing_shortcuts = self._showing_shortcuts, False

    def open(self) -> None:
        """Preserve scrollback, then start the transcript in the top left corner."""
        output = self._app.output
        rows = output.get_size().rows
        output.cursor_goto(rows, 1)
        output.write("\n" * rows)
        output.cursor_goto(1, 1)
        output.flush()

    async def startup_status(self, status: Callable[[], str]) -> None:
        """Show startup report progress without consuming the analyst's typeahead."""
        with create_pipe_input() as idle:
            app = Application[None](
                layout=Layout(HSplit([_slot(status), _slot(self._thinking_rows, style="dim")])),
                input=idle,
                output=self._app.output,
                erase_when_done=True,
                refresh_interval=0.25,
            )
            await app.run_async(handle_sigint=False)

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
        width = max(1, self._app.output.get_size().columns - len(prefix))
        rows = [
            prefix + row
            for line in self._thoughts[source].splitlines()[-3:]
            for row in chop_cells(line, width)
        ]
        return "\n".join(rows[-3:])

    def redraw(self) -> None:
        if self._refresh is not None:
            self._refresh()

    def add_tokens(self, count: int) -> None:
        """Add LLM tokens used in this session to the footer total."""
        self._tokens += count
        self._app.invalidate()

    def update_proposed(self, count: int) -> None:
        """Show the investigation's proposed lead count in the footer."""
        self._proposed = count
        self._app.invalidate()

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

    async def _run_panel(self) -> str:
        # Only elapsed time needs a clock. Job changes invalidate the panel immediately.
        timer: asyncio.TimerHandle | None = None

        def refresh() -> None:
            nonlocal timer
            if timer is not None:
                timer.cancel()
                timer = None
            if self._status() or any(job.started_at is not None for job in self._progress.jobs()):
                timer = asyncio.get_running_loop().call_later(1, refresh)
            self._app.invalidate()

        unsubscribe = self._progress.subscribe(refresh)
        self._refresh = refresh
        try:
            refresh()
            return await self._app.run_async()
        finally:
            self._refresh = None
            unsubscribe()
            if timer is not None:
                timer.cancel()

    def pause(self) -> None:
        """Make a pending `read` return `None`, keeping the draft, so a question can ask."""
        if self._reading and self._app.is_running and not self._app.is_done:
            self._app.exit(exception=_Paused())

    async def read(self) -> str | None:
        """Read one line of analyst input.

        Returns `None` when Ctrl-C clears the input or `pause` yields to a question; the caller
        reads again. Raises `EOFError` on Ctrl-D with an empty input.
        """
        self._reading = True
        # Completions computed while the last line was submitted would list every command.
        self._editor.buffer.complete_state = None
        try:
            return await self._run_panel()
        except _Paused:
            return None
        except KeyboardInterrupt:
            self._editor.buffer.reset()
            return None
        finally:
            self._reading = False
            self._showing_shortcuts = False

    async def ask(self, question: str, *, default: bool, drop_typeahead: bool = False) -> bool:
        """Ask a yes/no question in place of the input, then restore the draft.

        Enter gives `default` and Ctrl-C answers no. Raises `EOFError` on Ctrl-D, which each
        caller interprets. When Enter would consent, or `drop_typeahead` is set because the
        answer grants consent, keys typed before the question was visible are dropped.
        """
        self._question = question
        self._answer.buffer.reset()
        self._app.layout.focus(self._answer.window)
        if default or drop_typeahead:
            clear_typeahead(self._app.input)
            self._app.after_render += _discard_pending_keys
        try:
            answer = (await self._run_panel()).strip().lower()
        except KeyboardInterrupt:
            return False
        finally:
            self._app.after_render -= _discard_pending_keys
            self._question = ""
            self._app.layout.focus(self._editor.window)
        return answer in ("y", "yes") if answer else default


def _input_rule() -> Container:
    return ConditionalContainer(
        Window(height=1, char="─", style="class:accent dim"),
        Condition(lambda: get_app().output.get_size().rows >= 8),
    )


def _slot(content: Callable[[], str], *, style: str = "") -> Container:
    window = Window(FormattedTextControl(content), dont_extend_height=True, style=style)
    return ConditionalContainer(window, Condition(lambda: bool(content())))


def _footer(content: str | Callable[[], str], visible: Filter) -> Container:
    # Truncated rather than wrapped on narrow terminals.
    window = Window(FormattedTextControl(content), height=2, wrap_lines=False, style="dim")
    return ConditionalContainer(window, visible)


def _discard_pending_keys(app: Application[str]) -> None:
    """Drop input that arrived while the question was being drawn."""
    app.after_render -= _discard_pending_keys
    terminal = app.input
    while not terminal.closed and select.select([terminal], [], [], 0)[0]:
        terminal.read_keys()
    terminal.flush_keys()
