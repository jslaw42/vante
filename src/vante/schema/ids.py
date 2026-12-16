"""vante IDs: per-project integer IDs shown with a kind prefix (ADR-0017).

The analyst types them in the session and reports cite them, so the text form is
short: `e42` is entity 42, `v103` evidence 103, `c7` claim 7, `l12` lead 12.
Numbers are only unique within one project's store.
"""

import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Self, override

_PATTERN = re.compile(r"([evcl])([1-9][0-9]*)")


class IdKind(StrEnum):
    """What a vante ID names. The value is the prefix in the text form."""

    ENTITY = "e"
    EVIDENCE = "v"
    CLAIM = "c"
    LEAD = "l"


@dataclass(frozen=True, slots=True)
class VanteId:
    """A vante ID such as `e42`: a kind plus a positive per-project number."""

    kind: IdKind
    number: int

    def __post_init__(self) -> None:
        # bool is an int subclass, and a float would render as e.g. `e1.5`.
        if isinstance(self.number, bool) or not isinstance(self.number, int):
            raise TypeError(f"a vante ID number must be an int, got {self.number!r}")
        if self.number < 1:
            raise ValueError(f"a vante ID number must be positive, got {self.number}")

    @classmethod
    def parse(cls, text: str) -> Self:
        """Parse the text form, e.g. `"e42"`."""
        match = _PATTERN.fullmatch(text)
        if match is None:
            raise ValueError(f"not a vante ID: {text!r}")
        return cls(IdKind(match[1]), int(match[2]))

    @override
    def __str__(self) -> str:
        return f"{self.kind.value}{self.number}"
