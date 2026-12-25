"""Searching the transcript on screen: finding matches, highlighting them and stepping through."""

import re
from bisect import bisect_right
from collections.abc import Sequence
from dataclasses import dataclass
from typing import cast

from rich.console import Console, ConsoleOptions, RenderableType, RenderResult
from rich.protocol import is_renderable
from rich.segment import Segment
from rich.style import Style
from rich.text import Text
from textual.geometry import Region
from textual.visual import Visual, VisualType
from textual.widgets import Static

from vante.transcript._entries import ANALYST_PREFIX, REPLY_PREFIX, AnalystMessage, ReplyBlock
from vante.transcript._view import TranscriptView

# Reverse video and underline stay visible without colour, under NO_COLOR too.
_CURRENT_MATCH = Style(reverse=True, bold=True)
_OTHER_MATCH = Style(underline=True)


def _search_pattern(query: str) -> re.Pattern[str] | None:
    """Match `query` case-insensitively; its whitespace matches any run of it, wraps included."""
    words = query.split()
    if not words:
        return None
    return re.compile(r"\s+".join(map(re.escape, words)), re.IGNORECASE)


def _lines(console: Console, renderable: RenderableType, options: ConsoleOptions) -> list[Text]:
    """An entry's lines as laid out at `options`' width, styles kept."""
    if isinstance(renderable, str):
        renderable = Text(renderable)
    lines: list[Text] = []
    # Textual measures with the previous height; an entry's lines must all count.
    for segments in console.render_lines(renderable, options.update(height=None), pad=False):
        line = Text()
        for segment in segments:
            if segment.control is None:
                line.append(segment.text, segment.style)
        lines.append(line)
    return lines


@dataclass
class _SearchLayout:
    """Map searchable text offsets back to the rendered rows, including folded words."""

    text: str
    starts: list[int]
    indents: list[int]

    def row(self, offset: int) -> int:
        return bisect_right(self.starts, offset) - 1


def _layout_lines(lines: Sequence[Text], renderable: RenderableType) -> _SearchLayout:
    # Only join fragments that are contiguous in the source. A hard newline or a
    # space at a word boundary must still separate the words in the search.
    source = prefix = ""
    if isinstance(renderable, Text):
        source = renderable.plain
    elif isinstance(renderable, ReplyBlock):
        source, prefix = renderable.block.markup, REPLY_PREFIX
    elif isinstance(renderable, AnalystMessage):
        source, prefix = renderable.message.plain, ANALYST_PREFIX
    elif isinstance(renderable, str):
        source = renderable
    parts: list[str] = []
    starts: list[int] = []
    indents: list[int] = []
    offset = 0
    source_end = 0
    for line in lines:
        text = line.plain
        indent = 0
        if parts:
            if source_end and text.strip() and source.startswith(text.lstrip(), source_end):
                indent = len(text) - len(text.lstrip())
                text = text[indent:]
            else:
                parts.append("\n")
                offset += 1
        starts.append(offset)
        indents.append(indent)
        parts.append(text)
        offset += len(text)
        # Replies and messages add a mark or indentation that is absent from the source.
        fragment = text.removeprefix(prefix).lstrip() if prefix else text
        position = source.find(fragment, source_end) if fragment else -1
        source_end = position + len(fragment) if position >= 0 else 0
    return _SearchLayout("".join(parts), starts, indents)


@dataclass(frozen=True)
class _Highlighted:
    """An entry's own renderable with search matches marked, laid out again at each width."""

    renderable: RenderableType
    pattern: re.Pattern[str]
    current: int | None

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        lines = _lines(console, self.renderable, options)
        layout = _layout_lines(lines, self.renderable)
        for index, match in enumerate(self.pattern.finditer(layout.text)):
            style = _CURRENT_MATCH if index == self.current else _OTHER_MATCH
            for row in range(layout.row(match.start()), layout.row(match.end() - 1) + 1):
                line = lines[row]
                indent = layout.indents[row]
                offset = layout.starts[row] - indent
                begin = max(indent, match.start() - offset)
                end = min(len(line), match.end() - offset)
                if begin < end:
                    line.stylize(style, begin, end)
        for line in lines:
            yield from line.render(console)
            # Textual counts an entry's height by its newlines, so the last line ends with one too.
            yield Segment.line()


def _rich(content: VisualType) -> RenderableType | None:
    if isinstance(content, Visual) or not is_renderable(content):
        return None
    return cast(RenderableType, content)


@dataclass(frozen=True)
class _Match:
    entry: Static
    occurrence: int
    line: int


class TranscriptSearch:
    """Case-insensitive matches in the mounted entries, one of them current.

    Highlighting wraps each matching entry's renderable without changing it, and `end` puts the
    renderable back, so entries keep reflowing on resize. The busy indicator is not an entry, so
    it is never searched.
    """

    def __init__(self, view: TranscriptView) -> None:
        self._view = view
        self.query = ""
        self._pattern: re.Pattern[str] | None = None
        self._matches: list[_Match] = []
        self._current = 0
        self._originals: dict[Static, RenderableType] = {}
        # Entries never change, so each is laid out again only at a new width.
        self._layouts: dict[Static, tuple[int, _SearchLayout]] = {}

    def find(self, query: str) -> None:
        """Search for `query` and make the newest match current."""
        self.query = query
        self._pattern = _search_pattern(query)
        self._collect()
        self._current = len(self._matches) - 1
        self._show()

    def step(self, delta: int) -> None:
        """Move `delta` matches down the transcript, or up when negative, wrapping around.

        Entries that arrived since the last step count too; without a match to step from, the
        newest match becomes current.
        """
        held = self._matches[self._current] if self._matches else None
        self._collect()
        index = self._index(held)
        if index is None:
            self._current = len(self._matches) - 1
        else:
            self._current = (index + delta) % len(self._matches)
        self._show()

    def relayout(self) -> None:
        """Lay out matches again after a resize, keeping the current one where it still exists."""
        self.step(0)

    def status(self) -> str:
        """`match k of n` or `no matches`, and whether trimmed entries were left out."""
        if self._matches:
            parts = [f"match {self._current + 1} of {len(self._matches)}"]
        elif self._pattern is not None:
            parts = ["no matches"]
        else:
            parts = ["type to search the transcript"]
        if self._view.trimmed:
            parts.append("trimmed entries not searched")
        return "\n".join(parts)

    def end(self) -> None:
        """Remove every highlight, leaving the view where it is."""
        for entry in list(self._originals):
            self._restore(entry)
        self._matches = []

    def _restore(self, entry: Static) -> None:
        original = self._originals.pop(entry)
        if entry.is_attached:
            entry.update(original)

    def _index(self, held: _Match | None) -> int | None:
        if held is None:
            return None
        for index, match in enumerate(self._matches):
            if (match.entry, match.occurrence) == (held.entry, held.occurrence):
                return index
        return None

    def _collect(self) -> None:
        self._matches = []
        pattern = self._pattern
        if pattern is None:
            return
        for entry in self._view.entries:
            layout = self._layout(entry)
            for occurrence, match in enumerate(pattern.finditer(layout.text)):
                self._matches.append(_Match(entry, occurrence, layout.row(match.start())))

    def _layout(self, entry: Static) -> _SearchLayout:
        width = max(1, entry.size.width or self._view.size.width or 80)
        cached = self._layouts.get(entry)
        if cached is not None and cached[0] == width:
            return cached[1]
        renderable = self._own(entry)
        layout = _SearchLayout("", [], [])
        if renderable is not None:
            console = self._view.app.console
            lines = _lines(console, renderable, console.options.update_width(width))
            layout = _layout_lines(lines, renderable)
        self._layouts[entry] = (width, layout)
        return layout

    def _own(self, entry: Static) -> RenderableType | None:
        """The entry's renderable without highlights, or `None` for content Rich can't render."""
        own = self._originals.get(entry)
        return own if own is not None else _rich(entry.content)

    def _show(self) -> None:
        current = self._matches[self._current] if self._matches else None
        matched = {match.entry for match in self._matches}
        for entry in [e for e in self._originals if e not in matched]:
            self._restore(entry)
        if self._pattern is None:
            return
        for entry in matched:
            original = self._own(entry)
            if original is None:
                continue
            self._originals[entry] = original
            local = current.occurrence if current is not None and current.entry is entry else None
            highlighted = _Highlighted(original, self._pattern, local)
            if entry.content != highlighted:
                entry.update(highlighted)
        if current is not None:
            top = current.entry.virtual_region.y + current.line
            self._view.scroll_to_region(
                Region(0, top, 1, 1), animate=False, center=True, immediate=True
            )
