"""The bottom panel of an investigation session (ADR-0029).

A non-full-screen prompt_toolkit `Application` stacks, from top to bottom: a status line, the
jobs list, the input (or a question that temporarily replaces it) and a two-line footer. Empty
slots take no rows. The transcript prints above the panel into the terminal's own scrollback.
"""

import os
import select
from collections.abc import Callable

from prompt_toolkit import Application
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.completion import Completer
from prompt_toolkit.filters import Condition, Filter, has_completions
from prompt_toolkit.history import DummyHistory, History
from prompt_toolkit.input import Input
from prompt_toolkit.input.typeahead import clear_typeahead
from prompt_toolkit.key_binding import KeyBindings, KeyPressEvent
from prompt_toolkit.key_binding.key_processor import KeyProcessor
from prompt_toolkit.layout import ConditionalContainer, HSplit, Layout, Window
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.layout.menus import CompletionsMenu
from prompt_toolkit.output import Output
from prompt_toolkit.styles import Style
from prompt_toolkit.widgets import TextArea

_SHORTCUTS = (
    "/ for commands · tab to complete · ↑/↓ for history\n"
    "ctrl+c to clear the input or discard a chat turn · ctrl+d to quit"
)


class _Paused(Exception):
    """A question needs the panel while the analyst is typing."""


def _nothing() -> str:
    return ""


def format_tokens(count: int) -> str:
    """Format a token count compactly: `950`, `12.4k`, `3.1M`."""
    if count < 1000:
        return str(count)
    if count < 1_000_000:
        return f"{count / 1000:.1f}k"
    return f"{count / 1_000_000:.1f}M"


class Panel:
    """The bottom panel: owns the terminal between transcript writes, including the draft.

    `status` and `jobs` return the text of their slots, re-read on every redraw; an empty
    string hides the slot. Footer counts and tokens are pushed in with `update_counts` and
    `add_tokens`. Only one of `read` and `ask` runs at a time.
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
        status: Callable[[], str] = _nothing,
        jobs: Callable[[], str] = _nothing,
    ) -> None:
        self._question = ""
        self._tokens = 0
        self._counts = (0, 0, 0)
        self._reading = False
        self._shortcuts = False
        self._shortcuts_before_key = False

        def footer() -> str:
            running, queued, proposed = self._counts
            noun = "lead" if proposed == 1 else "leads"
            return (
                f"{model} · {investigation} · auto: {policy()} · "
                f"{format_tokens(self._tokens)} tokens\n"
                f"{running} running · {queued} queued · {proposed} proposed {noun}"
                " · ? for shortcuts"
            )

        def accept(buffer: Buffer) -> bool:
            self._app.exit(result=buffer.text)
            return False

        self._editor = TextArea(
            multiline=False,
            history=history,
            completer=completer,
            accept_handler=accept,
            prompt=[("class:accent", "❯ ")],
        )
        self._answer = TextArea(
            multiline=False,
            history=DummyHistory(),
            accept_handler=accept,
            prompt=lambda: self._question,
        )
        asking = Condition(lambda: bool(self._question))
        showing_shortcuts = Condition(lambda: self._shortcuts)
        keys = KeyBindings()

        @keys.add("c-c")
        @keys.add("<sigint>")
        def cancel(event: KeyPressEvent) -> None:
            event.app.exit(exception=KeyboardInterrupt())

        @keys.add("c-d", filter=asking | Condition(lambda: not self._editor.text))
        def eof(event: KeyPressEvent) -> None:
            event.app.exit(exception=EOFError())

        @keys.add("?", filter=~asking & Condition(lambda: not self._editor.text))
        def toggle_shortcuts(event: KeyPressEvent) -> None:
            self._shortcuts = not self._shortcuts_before_key

        def footer_slot(content: str | Callable[[], str], visible: Filter) -> ConditionalContainer:
            window = Window(FormattedTextControl(content), height=2, wrap_lines=False, style="dim")
            return ConditionalContainer(window, visible & ~has_completions)

        def slot(content: Callable[[], str]) -> ConditionalContainer:
            window = Window(FormattedTextControl(content), dont_extend_height=True)
            return ConditionalContainer(window, Condition(lambda: bool(content())))

        layout = HSplit(
            [
                slot(status),
                slot(jobs),
                ConditionalContainer(self._editor, ~asking),
                ConditionalContainer(self._answer, asking),
                CompletionsMenu(max_height=8, scroll_offset=1),
                footer_slot(_SHORTCUTS, showing_shortcuts),
                footer_slot(footer, ~showing_shortcuts),
            ]
        )
        # no-color.org: an empty NO_COLOR does not count.
        accent = "" if os.environ.get("NO_COLOR", "") else "ansicyan"
        self._app = Application[str](
            layout=Layout(layout, focused_element=self._editor),
            input=input,
            output=output,
            key_bindings=keys,
            erase_when_done=True,
            style=Style.from_dict({"accent": accent}),
        )

        def dismiss_shortcuts(_: KeyProcessor) -> None:
            # Any key hides the shortcuts and then does what it normally does; `?` toggles them.
            self._shortcuts_before_key, self._shortcuts = self._shortcuts, False

        self._app.key_processor.before_key_press += dismiss_shortcuts

    def open(self) -> None:
        """Scroll the visible screen into scrollback so the panel starts at the bottom rows."""
        output = self._app.output
        rows = output.get_size().rows
        output.cursor_goto(rows, 1)
        output.write("\n" * rows)
        output.flush()

    def add_tokens(self, count: int) -> None:
        """Add LLM tokens used in this session to the footer total."""
        self._tokens += count
        self._app.invalidate()

    def update_counts(self, running: int, queued: int, proposed: int) -> None:
        """Show the running and queued jobs and the proposed leads in the footer."""
        self._counts = (running, queued, proposed)
        self._app.invalidate()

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
        try:
            return await self._app.run_async()
        except _Paused:
            return None
        except KeyboardInterrupt:
            self._editor.buffer.reset()
            return None
        finally:
            self._reading = False
            self._shortcuts = False

    async def ask(self, question: str, *, default: bool) -> bool:
        """Ask a yes/no question in place of the input, then restore the draft.

        Enter gives `default`; Ctrl-C and Ctrl-D answer no. When Enter would consent, keys
        typed before the question was visible are dropped.
        """
        self._question = question
        self._answer.buffer.reset()
        self._app.layout.focus(self._answer)
        if default:
            clear_typeahead(self._app.input)
            self._app.after_render += _discard_pending_keys
        try:
            answer = (await self._app.run_async()).strip().lower()
            return answer in ("y", "yes") if answer else default
        except (KeyboardInterrupt, EOFError):
            return False
        finally:
            self._app.after_render -= _discard_pending_keys
            self._question = ""
            self._app.layout.focus(self._editor)


def _discard_pending_keys(app: Application[str]) -> None:
    """Drop input that arrived while the question was being drawn."""
    app.after_render -= _discard_pending_keys
    terminal = app.input
    while not terminal.closed and select.select([terminal], [], [], 0)[0]:
        terminal.read_keys()
    terminal.flush_keys()
