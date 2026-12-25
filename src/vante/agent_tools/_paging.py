"""Pages of a long list, and the notes that name the call for the next one."""

import json
from collections.abc import Callable, Sequence, Sized
from dataclasses import dataclass
from typing import Any

type ToolResult = dict[str, Any]
"""A tool's answer: plain JSON-serializable data that cites vante IDs."""


@dataclass(frozen=True, slots=True)
class Page[T]:
    """At most `limit` of `items`, from `offset`."""

    items: Sequence[T]
    offset: int
    limit: int

    @property
    def shown(self) -> Sequence[T]:
        return self.items[self.offset : self.offset + self.limit]

    def note(self, what: str, next_call: Callable[[int], str]) -> str | None:
        """What to tell the agent about a list of `what` this page doesn't show the end of.

        When more items follow, it names the call that lists them: `next_call(next_offset)`.
        """
        total, end = len(self.items), self.offset + len(self.shown)
        if self.offset and self.offset >= total:
            return past_end(self.offset, total, what)
        if end < total:
            return (
                f"Showing {what} {span(self.offset, self.shown)} of {total}. "
                f"Call {next_call(end)} for the next page."
            )
        return None


def add_note(result: ToolResult, note: str | None, key: str = "truncated") -> None:
    """Put a page's note, if it has one, next to its list."""
    if note is not None:
        result[key] = note


def past_end(offset: int, total: int, what: str) -> str:
    return f"Offset {offset} is past the end: {total} {what} in total."


def span(offset: int, shown: Sized) -> str:
    """The 1-based positions of a page's items, such as `51-100`."""
    return f"{offset + 1}-{offset + len(shown)}"


def call(tool: str, **arguments: str | int | None) -> str:
    """A tool call as a truncation note names it: `neighbors(entity_id="e1", offset=50)`."""
    given = ", ".join(
        f"{name}={json.dumps(value, ensure_ascii=False)}"
        for name, value in arguments.items()
        if value is not None
    )
    return f"{tool}({given})"
