"""What the session writes to: one transcript, or several fed the same entries."""

from typing import Protocol

from rich.console import RenderableType
from rich.markdown import Markdown
from rich.text import Text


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
