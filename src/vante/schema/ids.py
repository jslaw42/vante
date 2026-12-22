"""vante IDs: per-project integer IDs shown with a kind prefix (ADR-0017).

The analyst types them in the session and reports cite them, so the text form is
short: `e42` is entity 42, `v103` evidence 103, `c7` claim 7, `l12` lead 12.
Numbers are only unique within one project's store.

`VanteId.parse` reads the exact text form, as the store and the adapter contract write it.
`parse_id` and `parse_ids` read what an analyst or an agent gives, and say what was expected.
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Self, override

_PATTERN = re.compile(r"([evcl])([1-9][0-9]*)")
_ID_ARGUMENT = re.compile(r"-?[evcl][0-9]+($|[-,])|,")
_MAX_RANGE = 10_000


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


_EXAMPLES = {
    IdKind.ENTITY: "e42",
    IdKind.EVIDENCE: "v103",
    IdKind.CLAIM: "c7",
    IdKind.LEAD: "l12",
}


class InvalidVanteIdError(ValueError):
    """Text that isn't the vante ID, or list of them, that was expected.

    The message names the wrong ID and what was expected; an interface may append its own hint.
    """

    def __init__(self, message: str, *, found: VanteId | None = None) -> None:
        super().__init__(message)
        self.found = found
        """The vante ID the text is, when only its kind is wrong."""


def parse_id(text: str, *kinds: IdKind) -> VanteId:
    """Parse one ID of any of `kinds`, ignoring whitespace around it.

    Raises `InvalidVanteIdError` if it is malformed or of another kind.
    """
    try:
        found = VanteId.parse(text.strip())
    except ValueError:
        found = None
    if found is None or found.kind not in kinds:
        names = [kind.name.lower() for kind in kinds]
        article = "an" if names[0][0] in "aeiou" else "a"
        expected = " or ".join(f"{name} ID" for name in names)
        examples = ", ".join(
            f"{name} IDs look like {_EXAMPLES[kind]}"
            for name, kind in zip(names, kinds, strict=True)
        )
        raise InvalidVanteIdError(f"{text!r} is not {article} {expected}; {examples}", found=found)
    return found


def parse_ids(tokens: Sequence[str], kind: IdKind) -> list[VanteId]:
    """Parse IDs of `kind`, comma-separated lists and inclusive ranges: `l1`, `l1,l4`, `l3-l7`.

    Returns each ID once, in input order. Raises `InvalidVanteIdError` if there is none, one is
    malformed or of another kind, or a range is malformed, descending or too large.
    """
    name, prefix = kind.name.lower(), kind.value
    pieces = [piece.strip() for token in tokens for piece in token.split(",") if piece.strip()]
    if not pieces:
        raise InvalidVanteIdError(
            f"expected at least one {name} ID, e.g. {prefix}1 or {prefix}3-{prefix}7"
        )
    ids: dict[VanteId, None] = {}
    for piece in pieces:
        if "-" not in piece:
            ids[parse_id(piece, kind)] = None
            continue
        ends = piece.split("-")
        if len(ends) != 2 or not all(ends):
            raise InvalidVanteIdError(
                f"invalid {name} range {piece!r}; write ranges like {prefix}3-{prefix}7"
            )
        start, end = (parse_id(text, kind) for text in ends)
        if end.number < start.number:
            raise InvalidVanteIdError(
                f"invalid {name} range {piece!r}: {start} is greater than {end}"
            )
        if end.number - start.number > _MAX_RANGE:
            raise InvalidVanteIdError(
                f"{name} range {piece!r} is too large (at most {_MAX_RANGE + 1} IDs at once)"
            )
        ids.update((VanteId(kind, n), None) for n in range(start.number, end.number + 1))
    return list(ids)


def is_id_argument(token: str) -> bool:
    """Whether `token` is meant as IDs for `parse_ids` rather than as a keyword or free text.

    True for malformed lists and ranges too, so that the parser gets to reject them.
    """
    return _ID_ARGUMENT.match(token) is not None
