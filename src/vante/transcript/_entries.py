"""The entries that lay themselves out at each width: claim notices, messages and reply blocks."""

from dataclasses import dataclass

from rich.console import Console, ConsoleOptions, RenderResult
from rich.markdown import Markdown
from rich.style import Style
from rich.text import Text

# The marks in front of the input and the analyst's messages, and the input's placeholder.
INPUT_GRAY = "#969696"
_REPLY_MARK = Style(color="#888888")
ANALYST_PREFIX = "› "
REPLY_PREFIX = "• "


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
        width = max(1, options.max_width - len(ANALYST_PREFIX))
        for index, row in enumerate(self.message.wrap(console, width)):
            prefix = " " * len(ANALYST_PREFIX) if index else ANALYST_PREFIX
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
            output.append(REPLY_PREFIX if first and not output else "  ", style=_REPLY_MARK)
            output.append(line)
        if output:
            if not first:
                yield Text("  ")
            yield output
