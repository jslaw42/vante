"""A fake terminal output that records what the bottom panel draws.

prompt_toolkit redraws only the cells that changed, so the raw text written can miss a line
that changed one character at a time. `screen` replays the writes and cursor moves into a
grid of cells and shows what the terminal would show now.
"""

import asyncio
from collections.abc import Generator
from contextlib import contextmanager
from typing import override
from unittest.mock import patch

from prompt_toolkit import input as terminal_input
from prompt_toolkit.data_structures import Size
from prompt_toolkit.input import PipeInput
from prompt_toolkit.output import ColorDepth, DummyOutput
from prompt_toolkit.styles import Attrs


class PanelOutput(DummyOutput):
    """Record the text and colours the bottom panel draws, on a terminal of the given width."""

    def __init__(self, columns: int = 80) -> None:
        self.text = ""
        self.columns = columns
        self.colours: set[str] = set()
        self.backgrounds: set[str] = set()
        self._cells: dict[int, dict[int, str]] = {}
        self._row = 0
        self._column = 0

    @override
    def write(self, data: str) -> None:
        self.text += data
        for char in data:
            if char == "\r":
                self._column = 0
            elif char == "\n":
                self._row += 1
            else:
                self._cells.setdefault(self._row, {})[self._column] = char
                self._column += 1

    @override
    def cursor_goto(self, row: int = 0, column: int = 0) -> None:
        self._row, self._column = max(row - 1, 0), max(column - 1, 0)

    @override
    def cursor_up(self, amount: int) -> None:
        self._row -= amount

    @override
    def cursor_down(self, amount: int) -> None:
        self._row += amount

    @override
    def cursor_forward(self, amount: int) -> None:
        self._column += amount

    @override
    def cursor_backward(self, amount: int) -> None:
        self._column -= amount

    @override
    def erase_end_of_line(self) -> None:
        line = self._cells.get(self._row, {})
        for column in [c for c in line if c >= self._column]:
            del line[column]

    @override
    def erase_down(self) -> None:
        self.erase_end_of_line()
        for row in [r for r in self._cells if r > self._row]:
            del self._cells[row]

    @override
    def erase_screen(self) -> None:
        self._cells.clear()

    def screen(self) -> str:
        """The text on the terminal now, one line per row, trailing blanks stripped."""
        if not self._cells:
            return ""
        rows = range(min(self._cells), max(self._cells) + 1)
        return "\n".join(
            "".join(line.get(c, " ") for c in range(max(line, default=-1) + 1)).rstrip()
            for line in (self._cells.get(row, {}) for row in rows)
        )

    @override
    def set_attributes(self, attrs: Attrs, color_depth: ColorDepth) -> None:
        if bool(attrs.color) and color_depth is not ColorDepth.DEPTH_1_BIT:
            self.colours.add(attrs.color)
        if bool(attrs.bgcolor) and color_depth is not ColorDepth.DEPTH_1_BIT:
            self.backgrounds.add(attrs.bgcolor)

    @override
    def get_default_color_depth(self) -> ColorDepth:
        return ColorDepth.DEPTH_8_BIT

    @override
    def get_rows_below_cursor_position(self) -> int:
        return max(1, self.get_size().rows - self._row)

    @override
    def get_size(self) -> Size:
        return Size(rows=40, columns=self.columns)

    async def drawn(self, text: str, *, after: int = 0) -> int:
        """Wait until `text` is written after offset `after`; return the offset just past it."""
        while (found := self.text.find(text, after)) == -1:
            await asyncio.sleep(0.01)
        return found + len(text)

    async def showing(self, text: str) -> None:
        """Wait until the terminal shows `text`."""
        while text not in self.screen():
            await asyncio.sleep(0.01)

    def last_content_row(self) -> int:
        return max(row for row, cells in self._cells.items() if "".join(cells.values()).strip())


@contextmanager
def create_pipe_input() -> Generator[PipeInput]:
    """Script lines with Enter (CR). Send raw Ctrl-J (LF) with send_bytes."""
    with terminal_input.create_pipe_input() as pipe:
        send = pipe.send_text
        with patch.object(pipe, "send_text", lambda text: send(text.replace("\n", "\r"))):
            yield pipe
