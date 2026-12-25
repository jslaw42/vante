"""How the input, a question or the search query is drawn: prompt, wrapped rows and cursor."""

import re
from dataclasses import dataclass

from prompt_toolkit.buffer import Buffer
from rich.cells import cell_len, chop_cells
from rich.style import Style
from rich.text import Text

from vante.transcript import INPUT_GRAY

_PROMPT = "❯ "
_SEARCH_PROMPT = "find: "
_PLACEHOLDER = "Ask about this investigation, or type / for commands"
_MARK = f"bold {INPUT_GRAY}"
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_CURSOR = Style(color="#2c2c2c", bgcolor="#acb1aa")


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


@dataclass(frozen=True)
class InputRenderer:
    """Draws what the analyst types for a terminal of `width` by `height`."""

    width: int
    height: int
    no_color: bool

    @property
    def compact(self) -> bool:
        """Short terminals drop the input's padding or rules to save rows."""
        return self.height < 8

    @property
    def padding(self) -> int:
        """The rows of padding or rules around the input."""
        return 0 if self.compact else 2

    @property
    def _cursor_style(self) -> str | Style:
        # Reverse video marks the cursor where colours can't.
        return "reverse" if self.no_color else _CURSOR

    def draw_question(self, question: str, answer: Buffer) -> Text:
        line = Text(question)
        cursor = len(line) + answer.cursor_position
        line.append(answer.text + " ")
        line.stylize(self._cursor_style, cursor, cursor + 1)
        return line

    def draw_draft(self, buf: Buffer) -> Text:
        """The analyst's input, or the placeholder while it is empty."""
        if buf.text:
            return self._rows(buf, _PROMPT)
        hint = Text(_PLACEHOLDER, "dim" if self.no_color else INPUT_GRAY)
        hint.truncate(self._text_width(_PROMPT), overflow="ellipsis")
        hint.stylize(self._cursor_style, 0, 1)
        return Text.assemble((_PROMPT, _MARK), hint)

    def draw_search_query(self, buf: Buffer) -> Text:
        return self._rows(buf, _SEARCH_PROMPT)

    def _text_width(self, prompt: str) -> int:
        return max(2, self.width - len(prompt))

    def _rows(self, buf: Buffer, prompt: str) -> Text:
        """The text of `buf` wrapped behind `prompt`, as many rows as fit around the cursor."""
        width = self._text_width(prompt)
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
                row.stylize(self._cursor_style, column, column + 1)
            rows.append(Text.assemble((" " * len(prompt) if index else prompt, _MARK), row))
        # Keep the cursor in view even when a paste exceeds half the screen.
        height = max(1, self.height // 2 - self.padding)
        first = max(0, cursor_row - height + 1)
        return Text("\n").join(rows[first : first + height])
