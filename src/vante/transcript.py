"""Append-only rendering for the session transcript."""

from rich.console import Console
from rich.markdown import Markdown
from rich.style import Style
from rich.text import Text

_ACCENT = Style(color="cyan")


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
