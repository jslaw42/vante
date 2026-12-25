"""How setup talks to the analyst."""

from collections.abc import Sequence
from typing import Protocol

from vante.doctor import Check


class Prompter(Protocol):
    """How setup shows its progress and asks its questions: the terminal in `vante setup`."""

    def report(self, title: str | None, checks: Sequence[Check]) -> None:
        """Show the heading `title`, if any, then `checks` below it; `None` continues the
        section before."""
        ...

    def say(self, line: str) -> None:
        """Show one line of text."""
        ...

    def ask(self, question: str) -> str:
        """Ask for a line of text, shown as it is typed."""
        ...

    def confirm(self, question: str, *, default: bool = True) -> bool:
        """Ask a yes-or-no question whose answer is `default` unless the analyst says
        otherwise."""
        ...

    def secret(self, question: str) -> str:
        """Ask for a secret without echoing it."""
        ...
