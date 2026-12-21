"""Append-only session transcript. Callers redact text before showing it."""

import re
from bisect import bisect_right
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Protocol, cast, override

from rich.console import Console, ConsoleOptions, Group, RenderableType, RenderResult
from rich.markdown import Markdown
from rich.protocol import is_renderable
from rich.segment import Segment
from rich.style import Style
from rich.table import Table
from rich.text import Text
from textual.containers import VerticalScroll
from textual.geometry import Region
from textual.message import Message
from textual.reactive import Reactive
from textual.visual import Visual, VisualType
from textual.widget import Widget
from textual.widgets import Static

from vante.redaction import process_redactor

# The marks in front of the input and the analyst's messages, and the input's placeholder.
INPUT_GRAY = "#969696"
_REPLY_MARK = Style(color="#888888")
_ANALYST_PREFIX = "› "
_REPLY_PREFIX = "• "
# Reverse video and underline stay visible without colour, under NO_COLOR too.
_CURRENT_MATCH = Style(reverse=True, bold=True)
_OTHER_MATCH = Style(underline=True)

# Long sessions stay responsive by keeping only the newest entries as widgets.
_MOUNTED_ENTRIES = 500

_LOGO: tuple[tuple[str, str], ...] = (
    ("    ___     ", "bold cyan"),
    ("   /\\__\\    ", "bold cyan"),
    ("  /:/  /    ", "bold cyan"),
    (" /:/  /     ", "cyan"),
    ("/:/__/  ___ ", "cyan"),
    ("|:|  | /\\__\\", "cyan"),
    ("|:|  |/:/  /", "cyan"),
    ("|:|__/:/  / ", "cyan"),
    (" \\::::/__/  ", "dim cyan"),
    ("  ~~~~      ", "dim cyan"),
)


def _logo() -> Text:
    text = Text()
    for index, (line, style) in enumerate(_LOGO):
        if index:
            text.append("\n")
        text.append(line, style=style)
    return text


class Transcript(Protocol):
    """The session's append-only transcript, one method per kind of entry."""

    def header(self, banner: RenderableType) -> None:
        """Open the transcript with the session banner."""
        ...

    def analyst_message(self, message: Text) -> None:
        """Keep a chat message or slash command the analyst sent, one blank line around it."""
        ...

    def reply_block(self, block: Markdown, *, first: bool) -> bool:
        """Append one finished Markdown block of a reply; `first` marks a reply's opening block.

        Returns whether anything visible was appended, so an empty block keeps the marker for the
        next one.
        """
        ...

    def notice(self, line: RenderableType) -> None:
        """Tell the analyst about something the session or its jobs did."""
        ...

    def command_output(self, renderable: RenderableType) -> None:
        """Show what a slash command printed."""
        ...

    def turn_timing(self, line: RenderableType) -> None:
        """Close a lead agent turn with how long it took, one blank line below the turn."""
        ...


@dataclass(frozen=True)
class ClaimNotice:
    """Preserve the claim ID and fit the redacted summary on one row at any width."""

    claim_id: str
    summary: str

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        prefix = f"  Proposed {self.claim_id} for review"
        if options.max_width <= len(prefix):
            prefix = self.claim_id
        line = Text(f"{prefix}: {self.summary}")
        line.truncate(options.max_width, overflow="ellipsis")
        yield line


@dataclass(frozen=True)
class AnalystMessage:
    """Wrap a message at each new width with its rows aligned to the text, not the mark."""

    message: Text

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        width = max(1, options.max_width - len(_ANALYST_PREFIX))
        for index, row in enumerate(self.message.wrap(console, width)):
            prefix = " " * len(_ANALYST_PREFIX) if index else _ANALYST_PREFIX
            yield Text.assemble((prefix, INPUT_GRAY), row)


@dataclass
class ReplyBlock:
    """Keep Markdown as source so Rich lays it out again at each new width."""

    block: Markdown
    first: bool

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        block, first = self.block, self.first
        options = options.update(width=max(1, options.max_width - 2))
        output = Text()
        for segments in console.render_lines(block, options, pad=False):
            line = Text()
            for segment in segments:
                style = segment.style
                if style is not None:
                    # Bold still sets inline code apart from the text around it.
                    style = style.without_color
                line.append(segment.text, style)
            line.rstrip()
            if not output and not line:
                continue
            if output:
                output.append("\n")
            output.append(_REPLY_PREFIX if first and not output else "  ", style=_REPLY_MARK)
            output.append(line)
        if output:
            if not first:
                yield Text("  ")
            yield output


class BusyIndicator(Static):
    """The temporary busy indicator and reasoning rows, never a retained transcript entry."""


class TranscriptView(VerticalScroll, can_focus=False):
    """One reflowable widget per entry, following new output unless the analyst scrolled up."""

    class Unseen(Message):
        """The number of entries below the analyst's reading position changed."""

    def __init__(self) -> None:
        super().__init__()
        self._busy: BusyIndicator | None = None
        self._has_activity = False
        self.unseen = 0
        self._trimmed = Static(Text("earlier messages trimmed", style="dim"))

    @property
    def following(self) -> bool:
        """Whether new output scrolls into view, which stops once the analyst scrolls up."""
        # Textual releases the anchor on scrolling and restores it at the bottom.
        return not self._anchor_released

    def on_mount(self) -> None:
        self.anchor()

    @override
    def set_reactive[T](self, reactive: Reactive[T], value: T) -> None:
        # Textual scrolls an anchored view that isn't full to a negative offset, which drops the
        # header to the bottom: https://github.com/Textualize/textual/issues/6652
        if reactive in (Widget.scroll_y, Widget.scroll_target_y) and cast(float, value) < 0:
            value = cast(T, 0)
        super().set_reactive(reactive, value)

    def follow(self) -> None:
        """Jump to the newest entry and follow new output again."""
        self.scroll_end(animate=False)
        self._set_unseen(0)

    @override
    def watch_scroll_y(self, old_value: float, new_value: float) -> None:
        super().watch_scroll_y(old_value, new_value)
        if self.following:
            self._set_unseen(0)
            self._trim()

    def _set_unseen(self, count: int) -> None:
        if count != self.unseen:
            self.unseen = count
            self.post_message(self.Unseen())

    def _append(self, entry: Static) -> None:
        # Scrolling a transcript that still fits releases the anchor without leaving the bottom.
        if not self.following and (self.scroll_y >= self.max_scroll_y or not self.max_scroll_y):
            self.scroll_end(animate=False)
        # Reasoning without a turn, from a specialist between turns, stays below newer entries.
        idle_thinking = self._busy is not None and not self._has_activity
        self.mount(entry, before=self._busy if idle_thinking else None)
        if self.following:
            self._trim()
        else:
            self._set_unseen(self.unseen + 1)

    def show_busy(self, activity: str, thoughts: str) -> None:
        """Keep live output at the start of the turn, even as reply blocks arrive."""
        # A turn starting or ending remounts the indicator at the end, below the newest entry.
        if self._busy is not None and (
            not (activity or thoughts) or bool(activity) != self._has_activity
        ):
            # Removal finishes on a later frame; blank it so nothing reads stale rows meanwhile.
            self._busy.update(Text())
            self._busy.remove()
            self._busy = None
        if not (activity or thoughts):
            return
        text = Text(activity)
        if thoughts:
            if activity:
                text.append("\n")
            text.append(thoughts, style="dim")
        if self._busy is None:
            self._has_activity = bool(activity)
            self._busy = BusyIndicator(text)
            self.mount(self._busy)
        elif self._busy.content != text:
            self._busy.update(text)

    @property
    def entries(self) -> list[Static]:
        """The mounted entries, oldest first, without the trimmed line or the busy indicator."""
        return [
            child
            for child in self.children
            if isinstance(child, Static)
            and child is not self._trimmed
            and not isinstance(child, BusyIndicator)
        ]

    @property
    def trimmed(self) -> bool:
        """Whether older entries were dropped from the mounted transcript."""
        return self._trimmed.is_attached

    def _trim(self) -> None:
        """Drop the oldest entries, but never from under a held reading position."""
        entries = self.entries
        excess = len(entries) - _MOUNTED_ENTRIES
        if excess <= 0:
            return
        self.remove_children(entries[:excess])
        if not self._trimmed.is_attached:
            self.mount(self._trimmed, before=0)

    def header(self, banner: RenderableType) -> None:
        self._append(Static(banner, markup=False))

    def analyst_message(self, message: Text) -> None:
        entry = Static(AnalystMessage(message), classes="analyst")
        entry.styles.margin = (1, 0)
        self._append(entry)

    def reply_block(self, block: Markdown, *, first: bool) -> bool:
        if not block.parsed:
            return False
        self._append(Static(ReplyBlock(block, first), classes="reply"))
        return True

    def notice(self, line: RenderableType) -> None:
        self._append(Static(line, markup=False, classes="notice"))

    def command_output(self, renderable: RenderableType) -> None:
        self._append(Static(renderable, markup=False))

    def turn_timing(self, line: RenderableType) -> None:
        entry = Static(line, markup=False, classes="notice")
        # A margin rather than a blank row collapses against the entry above it.
        entry.styles.margin = (1, 0, 0, 0)
        self._append(entry)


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
        source, prefix = renderable.block.markup, _REPLY_PREFIX
    elif isinstance(renderable, AnalystMessage):
        source, prefix = renderable.message.plain, _ANALYST_PREFIX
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


class SavedTranscript:
    """The transcript appended as plain text to a file, one session after another.

    Each entry is rendered without colour at a fixed width and redacted again before it is
    written. The first failed write stops saving for the rest of the session and calls `on_error`,
    so a full disk or a missing directory never ends the session.
    """

    WIDTH = 100

    def __init__(
        self,
        path: Path,
        *,
        on_error: Callable[[OSError], None] = lambda _: None,
        now: Callable[[], datetime] = lambda: datetime.now().astimezone(),
    ) -> None:
        self.path = path
        self.error: OSError | None = None
        self._on_error = on_error
        self._now = now
        self._opened = False
        self._blank = False
        self._console = Console(
            width=self.WIDTH,
            color_system=None,
            force_terminal=False,
            force_jupyter=False,
            markup=False,
            emoji=False,
            highlight=False,
        )

    def _render(self, renderable: RenderableType) -> list[str]:
        lines = self._capture(renderable, soft_wrap=False)
        joined = "".join(line.strip() for line in lines)
        if _redact(joined) != joined:
            # A secret can straddle a wrapped line, so render this entry unwrapped to redact it.
            lines = self._capture(renderable, soft_wrap=True)
        return lines

    def _capture(self, renderable: RenderableType, *, soft_wrap: bool) -> list[str]:
        with self._console.capture() as capture:
            self._console.print(renderable, soft_wrap=soft_wrap)
        return [line.rstrip() for line in capture.get().splitlines()]

    def _write(self, lines: list[str], *, gap_above: bool = False, gap_below: bool = False) -> None:
        """Append `lines`, with blank lines around them that collapse like the view's margins."""
        if self.error is not None:
            return
        out: list[str] = []
        blank = self._blank
        if not self._opened:
            # A boundary line keeps sessions apart in the shared file.
            if not self._is_empty():
                out.append("")
            out.append(f"=== Session opened {self._now():%Y-%m-%d %H:%M:%S %z} ===")
            blank = False
        if gap_above and not blank:
            out.append("")
        out.extend(lines)
        if lines:
            blank = not lines[-1]
        if gap_below and not blank:
            out.append("")
            blank = True
        try:
            # Replacing what UTF-8 can't encode, such as a lone surrogate, keeps the turn going.
            with self.path.open("a", encoding="utf-8", errors="replace") as file:
                file.write(_redact("".join(f"{line}\n" for line in out)))
        except OSError as error:
            self.error = error
            self._on_error(error)
            return
        self._opened = True
        self._blank = blank

    def _is_empty(self) -> bool:
        try:
            return self.path.stat().st_size == 0
        except OSError:
            return True

    def header(self, banner: RenderableType) -> None:
        self._write(self._render(banner))

    def analyst_message(self, message: Text) -> None:
        self._write(self._render(Text(_ANALYST_PREFIX) + message), gap_above=True, gap_below=True)

    def reply_block(self, block: Markdown, *, first: bool) -> bool:
        if not block.parsed:
            return False
        self._write(self._render(ReplyBlock(block, first)))
        return True

    def notice(self, line: RenderableType) -> None:
        self._write(self._render(line))

    def command_output(self, renderable: RenderableType) -> None:
        self._write(self._render(renderable))

    def turn_timing(self, line: RenderableType) -> None:
        self._write(self._render(line), gap_above=True)


class Transcripts:
    """Several transcripts fed the same entries, such as the view and the saved transcript."""

    def __init__(self, *transcripts: Transcript) -> None:
        self._transcripts = transcripts

    def header(self, banner: RenderableType) -> None:
        for transcript in self._transcripts:
            transcript.header(banner)

    def analyst_message(self, message: Text) -> None:
        for transcript in self._transcripts:
            transcript.analyst_message(message)

    def reply_block(self, block: Markdown, *, first: bool) -> bool:
        shown = [transcript.reply_block(block, first=first) for transcript in self._transcripts]
        return any(shown)

    def notice(self, line: RenderableType) -> None:
        for transcript in self._transcripts:
            transcript.notice(line)

    def command_output(self, renderable: RenderableType) -> None:
        for transcript in self._transcripts:
            transcript.command_output(renderable)

    def turn_timing(self, line: RenderableType) -> None:
        for transcript in self._transcripts:
            transcript.turn_timing(line)


def _redact(text: str) -> str:
    return process_redactor().redact_text(text)


def session_header(
    *,
    version: str,
    project: str,
    investigation: str,
    model: str,
    purpose: str = "",
    models: Sequence[str] = (),
    disabled_specialists: int = 0,
) -> RenderableType:
    """The session banner: ASCII art on the left with version, project and model beside it."""
    title = Text.assemble(("vante", "bold cyan"), (f" {version}", "dim"))
    context = Text.assemble(
        (project, "bold"),
        (" / ", "dim"),
        investigation,
        (" · ", "dim"),
        (model, "dim"),
    )
    right: list[RenderableType] = [title, context]
    details: list[RenderableType] = []
    if purpose:
        details.append(Text.assemble(("Purpose: ", "dim"), purpose))
    for index, model_line in enumerate(models):
        prefix = "Models: " if index == 0 else " " * 8
        details.append(Text(f"{prefix}{model_line}", style="dim"))
    if disabled_specialists:
        noun = "specialist" if disabled_specialists == 1 else "specialists"
        details.append(
            Text(f"{disabled_specialists} {noun} disabled · /status for details", style="dim")
        )
    if details:
        right.append(Text(""))
        right.extend(details)

    grid = Table.grid(padding=(0, 3, 0, 0))
    grid.add_column(no_wrap=True)
    grid.add_column(vertical="middle")
    grid.add_row(_logo(), Group(*right))
    return grid


def reply_markdown(text: str) -> Markdown:
    """One block of a reply, or a whole report summary, as the transcript renders it."""
    return Markdown(text, hyperlinks=False)


class Reply:
    """Append completed blocks from the lead agent's already-redacted text stream."""

    def __init__(self, transcript: Transcript) -> None:
        self.transcript = transcript
        self._pending = ""
        self._first = True

    def feed(self, chunk: str) -> None:
        self._pending += chunk
        if "\n" not in chunk:
            return

        boundary = _completed_prefix(self._pending)
        if boundary:
            self._append(self._pending[:boundary])
            self._pending = self._pending[boundary:]

    def flush(self) -> None:
        """Finish a model response, including a final paragraph without a newline."""
        self._append(self._pending)
        self._pending = ""

    def _append(self, text: str) -> None:
        if text.strip() and self.transcript.reply_block(reply_markdown(text), first=self._first):
            self._first = False


def _completed_prefix(text: str) -> int:
    """Find a safe cut between Markdown blocks, measured in source characters."""
    # A reference link and its definition may occur in either order. Keep the
    # potentially dependent suffix together until the model response ends.
    bracket = text.find("[")
    end = text.rfind("\n", 0, bracket if bracket >= 0 else len(text)) + 1
    if not end:
        return 0
    complete = text[:end]
    lines = complete.splitlines(keepends=True)
    for token in reversed(Markdown(complete).parsed):
        if token.level or token.map is None:
            continue
        start, stop = token.map
        # A partial line can still become a list item, table delimiter, setext
        # underline or closing fence. Keep loose lists open across blank lines.
        closed = (
            token.type in {"heading_open", "hr"}
            or (token.type == "paragraph_open" and stop < len(lines))
            or (token.type == "fence" and stop - start == token.content.count("\n") + 2)
        )
        return sum(map(len, lines[: stop if closed else start]))
    return 0
