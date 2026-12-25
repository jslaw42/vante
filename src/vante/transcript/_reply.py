"""A reply as it streams in, appended to the transcript block by block."""

from rich.markdown import Markdown

from vante.transcript._transcripts import Transcript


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
