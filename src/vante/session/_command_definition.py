"""What a slash command is, and the IDs and names its completion draws on."""

from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from vante.completions import Argument

if TYPE_CHECKING:
    from vante.session._session import Session

type CommandHandler = Callable[["Session", list[str]], Awaitable[bool]]
type CompletionSource = Callable[["CompletionSnapshot", Sequence[str]], Iterable[tuple[str, str]]]
"""What may follow a command's earlier arguments: each text with its description."""


@dataclass(frozen=True, slots=True)
class CompletionSnapshot:
    """Point-in-time IDs and names for tab completion at the session prompt."""

    entity_ids: tuple[tuple[str, str], ...] = ()
    lead_ids: tuple[tuple[str, str], ...] = ()
    claim_ids: tuple[tuple[str, str], ...] = ()
    active_lead_ids: tuple[str, ...] = ()
    specialists: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class SessionCommand:
    """A slash command. Help, usage errors, completion and dispatch all come from it."""

    name: str
    arguments: str
    """As help shows them, separated by spaces: `<ids>` is required and `[state]` optional."""
    summary: str
    handler: CommandHandler
    """Runs the command. Returns `False` when the session should exit."""
    hint: str = ""
    """An example or restriction that help and usage errors add in parentheses."""
    candidates: CompletionSource | None = None
    """What completion offers for an argument, given those before it."""
    repeats: bool = False
    """Whether more words may follow than `arguments` names."""
    free_text: bool = False
    """Whether the handler gets everything after the name as typed, in one argument."""

    @property
    def usage(self) -> str:
        return f"{self.name} {self.arguments}".rstrip()

    @property
    def help(self) -> str:
        return self._with_hint(self.summary)

    @property
    def usage_error(self) -> str:
        return self._with_hint(f"Usage: {self.usage}")

    @property
    def argument(self) -> Argument:
        if not self.arguments:
            return "none"
        return "optional" if self.accepts(0) else "required"

    def accepts(self, count: int) -> bool:
        """Whether the command runs with `count` arguments."""
        arguments = self.arguments.split()
        required = sum(argument.startswith("<") for argument in arguments)
        return required <= count and (self.repeats or count <= len(arguments))

    def completions(
        self, snapshot: CompletionSnapshot, before: Sequence[str]
    ) -> Iterable[tuple[str, str]]:
        """What the argument after `before` may be."""
        full = not self.repeats and len(before) >= len(self.arguments.split())
        return () if full or self.candidates is None else self.candidates(snapshot, before)

    def _with_hint(self, text: str) -> str:
        return f"{text} ({self.hint})" if self.hint else text
