"""What an agent asks a tool for: reading IDs, relation types and offsets, and refusing them."""

from collections.abc import Generator
from contextlib import contextmanager

from vante.schema import IdKind, InvalidVanteIdError, RelationType, VanteId, parse_id
from vante.store import UnknownIdError


class AgentToolError(Exception):
    """A tool can't answer, with a message written for the agent that called it."""


def check_offset(offset: int, name: str = "offset") -> None:
    if offset < 0:
        raise AgentToolError(f"{name} must be 0 or more, got {offset}")


@contextmanager
def unknown_ids() -> Generator[None]:
    """Turn the store's unknown-ID errors into answers the agent can act on."""
    try:
        yield
    except UnknownIdError as error:
        raise AgentToolError(str(error)) from error


def parse_asked_id(text: str, kind: IdKind, hint: str = "") -> VanteId:
    """Parse an ID of `kind`. `hint` ends the error, to name another form the tool takes."""
    try:
        return parse_id(text, kind)
    except InvalidVanteIdError as error:
        raise AgentToolError(f"{error}{hint}") from error


def asked_relation_type(text: str) -> RelationType:
    try:
        return RelationType(text)
    except ValueError:
        known = ", ".join(t.value for t in RelationType)
        raise AgentToolError(f"unknown relation type {text!r}; use one of: {known}") from None
