"""The completions above the session's input: which are open and which one is highlighted."""

from typing import Literal

from prompt_toolkit.buffer import Buffer
from prompt_toolkit.completion import CompleteEvent, Completion
from prompt_toolkit.document import Document
from rich.style import Style
from rich.text import Text

_MAX_ROWS = 8
# Fits every command, so the summaries stay put while typing narrows the list, without one
# long entry pushing them away.
_MIN_NAME_WIDTH = 8
_MAX_NAME_WIDTH = 24
_GAP = 5

_SUMMARY = Style(color="#888888")
_HIGHLIGHT = Style(color="#030431", bgcolor="#73a6f2")


class CommandCompletion(Completion):
    """A slash command, with whether it takes an argument."""

    def __init__(
        self,
        text: str,
        start_position: int,
        *,
        summary: str,
        argument: Literal["none", "optional", "required"],
    ) -> None:
        super().__init__(text, start_position, display_meta=summary)
        self.argument = argument


class CompletionMenu:
    """Offers completions for `buffer` and keeps one of them highlighted."""

    def __init__(self, buffer: Buffer) -> None:
        self._buffer = buffer
        self._draft = Document()
        # Kept by text: a lead that finishes meanwhile must not shift the highlight to another.
        self._highlighted: str | None = None
        self._top = 0
        self._closed = False

    def close(self) -> None:
        """Hide the completions until the draft changes."""
        self._draft = self._buffer.document
        self._closed = True

    def _open(self) -> list[Completion]:
        """The open completions. A changed draft resets the highlight."""
        document = self._buffer.document
        matches = (
            list(self._buffer.completer.get_completions(document, CompleteEvent()))
            if document.text.strip() and document.text_after_cursor[:1] in ("", " ")
            else []
        )
        if document != self._draft:
            self._draft = document
            self._highlighted = self._default(matches)
            self._top = 0
            self._closed = False
        return [] if self._closed else matches

    def _default(self, matches: list[Completion]) -> str | None:
        """What Enter takes before an arrow key: nothing until the analyst types part of it."""
        typed = [m for m in matches if m.start_position < 0]
        before = self._draft.text_before_cursor.lower()
        # `l1` typed in full wins over an earlier `l12`.
        exact = (m for m in typed if before.endswith(m.text))
        match = next(exact, typed[0] if typed else None)
        return None if match is None else match.text

    def _index(self, matches: list[Completion]) -> int | None:
        return next((i for i, m in enumerate(matches) if m.text == self._highlighted), None)

    def press(self, key: str) -> bool:
        """Handle `key` if the open completions use it. An unhandled Enter sends the input."""
        matches = self._open()
        if not matches:
            return False
        index = self._index(matches)
        if key == "enter":
            return index is not None and self._enter(matches[index])
        if key == "tab":
            match = matches[index or 0]
            self._accept(match)
            if isinstance(match, CommandCompletion) and match.argument != "none":
                self._start_argument()
            return True
        if key == "escape":
            self.close()
            return True
        if key == "down":
            index = 0 if index is None else (index + 1) % len(matches)
        elif key == "up":
            index = ((index or 0) - 1) % len(matches)
        else:
            return False
        self._highlighted = matches[index].text
        return True

    def _enter(self, match: Completion) -> bool:
        """Accept `match`. Returns `False` when that completes a line to send."""
        document = self._buffer.document
        command = isinstance(match, CommandCompletion)
        needs_argument = isinstance(match, CommandCompletion) and match.argument == "required"
        if needs_argument and not document.text_after_cursor.strip():
            self._accept(match)
            self._start_argument()
            return True
        complete = document.text_before_cursor.lower().endswith(match.text)
        self._accept(match)
        return not (command or complete)

    def _accept(self, match: Completion) -> None:
        self._buffer.delete_before_cursor(-match.start_position)
        self._buffer.insert_text(match.text)
        self.close()

    def _start_argument(self) -> None:
        """Step past the command's space, which opens the completions for its argument."""
        if self._buffer.document.text_after_cursor:
            self._buffer.cursor_right()
        else:
            self._buffer.insert_text(" ")

    def render(self, width: int, height: int) -> Text:
        """At most eight rows that fit `width` and `height`, scrolled to the highlight."""
        matches = self._open()
        limit = min(_MAX_ROWS, height)
        if not matches or limit <= 0:
            return Text()
        index = self._index(matches)
        at = index or 0
        # Scroll only when the highlight would leave the window.
        self._top = max(0, min(max(self._top, at - limit + 1), at, len(matches) - limit))
        longest = max(len(m.text) for m in matches)
        name_width = min(_MAX_NAME_WIDTH, max(_MIN_NAME_WIDTH, longest)) + _GAP
        rows: list[Text] = []
        for i in range(self._top, min(self._top + limit, len(matches))):
            match, selected = matches[i], i == index
            row = Text.assemble(
                "› " if selected else "  ",
                (f"{match.text:<{name_width}}", "bold" if selected else ""),
                (match.display_meta_text, "" if selected else _SUMMARY),
            )
            row.truncate(width, overflow="ellipsis", pad=True)
            if selected:
                row.stylize(_HIGHLIGHT)
            rows.append(row)
        return Text("\n", no_wrap=True).join(rows)
