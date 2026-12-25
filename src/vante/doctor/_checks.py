"""How one check went, the unit every section of a report is made of."""

from dataclasses import dataclass
from enum import StrEnum


class Status(StrEnum):
    """How one check went."""

    OK = "ok"
    WARNING = "warning"
    """Worth knowing, but it stops nothing that is selected from running."""
    FAILED = "failed"
    """Something selected can't run because of it."""
    SKIPPED = "skipped"


@dataclass(frozen=True, kw_only=True)
class Check:
    """One thing `vante doctor` checked."""

    name: str
    status: Status
    detail: str
