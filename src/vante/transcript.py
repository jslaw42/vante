"""Append-only session transcript. Callers redact text before showing it."""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

from rich.console import Console, ConsoleOptions, Group, RenderableType, RenderResult
from rich.markdown import Markdown
from rich.style import Style
from rich.table import Table
from rich.text import Text
from textual.containers import VerticalScroll
from textual.widgets import Static

_ACCENT = Style(color="cyan")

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

    def analyst_message(self, message: Text, *, command: bool) -> None:
        """Keep a chat message, or with `command` a slash command, the analyst sent."""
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
                if style is not None and style.color is not None:
                    style = style.without_color + _ACCENT
                line.append(segment.text, style)
            line.rstrip()
            if not output and not line:
                continue
            if output:
                output.append("\n")
            output.append("● " if first and not output else "  ", style=_ACCENT)
            output.append(line)
        if output:
            if not first:
                yield Text("  ")
            yield output


class TranscriptView(VerticalScroll, can_focus=False):
    """One reflowable widget per entry, anchored until the analyst scrolls up."""

    def on_mount(self) -> None:
        self.anchor()

    def header(self, banner: RenderableType) -> None:
        self.mount(Static(banner, markup=False))

    def analyst_message(self, message: Text, *, command: bool) -> None:
        entry = Static(Text("› ") + message, classes="analyst")
        entry.styles.margin = (1, 0, 0 if command else 1, 0)
        self.mount(entry)

    def reply_block(self, block: Markdown, *, first: bool) -> bool:
        if not block.parsed:
            return False
        self.mount(Static(ReplyBlock(block, first)))
        return True

    def notice(self, line: RenderableType) -> None:
        self.mount(Static(line, markup=False))

    def command_output(self, renderable: RenderableType) -> None:
        self.mount(Static(renderable, markup=False))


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
