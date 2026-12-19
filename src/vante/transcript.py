"""Append-only rendering for the session transcript."""

from rich.console import Console
from rich.markdown import Markdown
from rich.style import Style
from rich.text import Text

_ACCENT = Style(color="cyan")


def analyst_message(console: Console, text: str) -> None:
    """Shade the full width of each wrapped row on colour terminals."""
    line = Text(f"› {text}")
    if console.color_system is not None and not console.no_color:
        console.print(line, justify="left", style="on bright_black")
    else:
        console.print(line)


def reply_block(console: Console, text: str, *, first: bool = True) -> None:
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
    if output:
        console.print(output)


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

        # Only parse complete lines. A partial line can still become a list item,
        # table delimiter, setext underline or closing fence.
        complete = self._pending[: self._pending.rindex("\n") + 1]
        tokens = Markdown(complete).parsed
        for token in reversed(tokens):
            if token.level or token.map is None:
                continue
            start, end = token.map
            lines = complete.split("\n")
            # Earlier top-level blocks have ended. Keep the last container open
            # across blank lines (loose lists and fenced code in particular).
            if (
                token.type in {"heading_open", "hr"}
                or (token.type == "paragraph_open" and end < len(lines) - 1)
                or (token.type == "fence" and end - start == token.content.count("\n") + 2)
            ):
                start = end
            if start:
                boundary = len("\n".join(lines[:start])) + 1
                self._append(self._pending[:boundary])
                self._pending = self._pending[boundary:]
            break

    def flush(self) -> None:
        """Finish a model response, including a final paragraph without a newline."""
        self._append(self._pending)
        self._pending = ""

    def _append(self, text: str) -> None:
        if text.strip():
            reply_block(self.console, text, first=self._first)
            self._first = False
