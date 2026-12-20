"""Append-only rendering for the session transcript."""

from collections.abc import Sequence

from rich.console import Console, Group, RenderableType
from rich.markdown import Markdown
from rich.style import Style
from rich.table import Table
from rich.text import Text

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


def session_header(
    console: Console,
    *,
    version: str,
    project: str,
    investigation: str,
    model: str,
    purpose: str = "",
    models: Sequence[str] = (),
    disabled_specialists: int = 0,
) -> None:
    """Print the session banner: ASCII art on the left with version, project and model beside it."""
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
    console.print(grid)


def analyst_message(console: Console, text: str) -> None:
    """Shade the full width of each wrapped row on colour terminals."""
    console.line()
    line = Text(f"› {text}")
    if console.color_system is not None and not console.no_color:
        console.print(line, justify="left", style="on bright_black")
    else:
        console.print(line)
    if not text.startswith("/"):
        console.line()


def reply_block(console: Console, text: str, *, first: bool = True) -> bool:
    """Append Markdown with a hanging indent and one marker per reply."""
    markdown = Markdown(text, hyperlinks=False)
    options = console.options.update(width=max(1, console.width - 2))
    output = Text()
    for segments in console.render_lines(markdown, options, pad=False):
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
    if not output:
        return False
    if not first:
        console.print("  ")
    console.print(output)
    return True


class Reply:
    """Append completed blocks from the lead agent's already-redacted text stream."""

    def __init__(self, console: Console) -> None:
        self.console = console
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
        if text.strip() and reply_block(self.console, text, first=self._first):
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
