"""The transcript saved as plain text in the investigation's directory."""

from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from rich.console import Console, RenderableType
from rich.markdown import Markdown
from rich.text import Text

from vante.redaction import process_redactor
from vante.transcript._entries import ANALYST_PREFIX, ReplyBlock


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
        self._write(self._render(Text(ANALYST_PREFIX) + message), gap_above=True, gap_below=True)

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


def _redact(text: str) -> str:
    return process_redactor().redact_text(text)
