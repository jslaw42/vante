"""The footer below the input: the session's totals, the shortcuts or the search's hints."""

from collections.abc import Callable
from dataclasses import dataclass

from rich.text import Text

from vante.progress import JobProgress
from vante.transcript import TranscriptSearch

FOOTER_ROWS = 2

_SHORTCUTS = (
    "/ for commands · @ for entities · $ for leads · option/shift-drag to select\n"
    "tab to complete · ↑/↓ for history · ←/→ or ctrl+j for agents · ctrl+d to quit\n"
    "ctrl+c to clear input · esc or ctrl+c to discard chat · ctrl+f to find"
)
_SEARCH_HINTS = "↑ or enter for previous · ↓ for next · esc to end search"


def format_tokens(count: int) -> str:
    """Format a token count compactly: `950`, `12.4k`, `3.1M`."""
    if count < 1000:
        return str(count)
    if round(count / 1000, 1) < 1000:
        return f"{count / 1000:.1f}k"
    return f"{count / 1_000_000:.1f}M"


@dataclass(frozen=True, kw_only=True)
class OpenInvestigation:
    """The investigation a session has open, as the footer names it."""

    name: str
    model: str
    """The lead model."""
    policy: Callable[[], str]
    """The auto-approve policy in force now."""


class Footer:
    """Counts what the session used and has waiting, and draws it."""

    def __init__(self, investigation: OpenInvestigation, progress: JobProgress) -> None:
        self._investigation = investigation
        self._progress = progress
        self.tokens = 0
        self.proposed = 0
        self.showing_shortcuts = False

    def draw(self, search: TranscriptSearch | None) -> Text:
        """The hints of `search` while one runs, else the shortcuts or the totals."""
        if search is not None:
            text = f"{search.status()}\n{_SEARCH_HINTS}"
            return Text(text, no_wrap=True, overflow="crop", style="dim")
        if self.showing_shortcuts:
            return Text(_SHORTCUTS, style="dim")
        return Text(self._totals(), no_wrap=True, overflow="crop", style="dim")

    def _totals(self) -> str:
        jobs = self._progress.jobs()
        running = sum(job.state == "running" for job in jobs)
        queued = len(jobs) - running
        noun = "lead" if self.proposed == 1 else "leads"
        opened = self._investigation
        return (
            f"{opened.model} · {opened.name} · auto: {opened.policy()} · "
            f"{format_tokens(self.tokens)} tokens\n"
            f"{running} running · {queued} queued · {self.proposed} proposed {noun}"
            " · ? for shortcuts"
        )
