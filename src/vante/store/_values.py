"""What the store's domain modules share: conversions between vante's values and SQLite's, and
small helpers on rows."""

import json
import sqlite3
from collections.abc import Collection, Container
from datetime import UTC, datetime

from pydantic import JsonValue, TypeAdapter

from vante.schema import IdKind, VanteId
from vante.store.models import StoreError, UnknownIdError


def now() -> datetime:
    return datetime.now(UTC)


def to_text(moment: datetime) -> str:
    if moment.tzinfo is None:
        raise ValueError(f"a timestamp must carry a time zone, got {moment!r}")
    return moment.astimezone(UTC).isoformat()


def from_text(text: str) -> datetime:
    return datetime.fromisoformat(text)


def optional_time(text: str | None) -> datetime | None:
    return None if text is None else from_text(text)


def to_json(attributes: dict[str, JsonValue]) -> str:
    try:
        return json.dumps(attributes, sort_keys=True, ensure_ascii=False, allow_nan=False)
    except ValueError:
        # NaN and infinities aren't JSON; storing them would make exports invalid.
        raise StoreError("attribute numbers must be finite (no NaN or infinity)") from None


_ATTRIBUTES: TypeAdapter[dict[str, JsonValue]] = TypeAdapter(dict[str, JsonValue])


def from_json(text: str) -> dict[str, JsonValue]:
    return _ATTRIBUTES.validate_json(text)


def row_id(row: sqlite3.Row, column: str = "id") -> int:
    """An integer ID column of a row, typed."""
    value = row[column]
    if not isinstance(value, int):  # pragma: no cover - the schema makes IDs integers
        raise TypeError(f"column {column} holds {value!r}, not an integer ID")
    return value


def inserted_id(cursor: sqlite3.Cursor) -> int:
    row_number = cursor.lastrowid
    if row_number is None:  # pragma: no cover - only after a non-INSERT statement
        raise AssertionError("an INSERT returned no row ID")
    return row_number


_MAX_ROW_NUMBER = 2**63 - 1
"""The largest integer SQLite stores; binding a larger one raises `OverflowError`."""


def number(vante_id: VanteId, kind: IdKind) -> int:
    """The row number behind a vante ID, after checking that it names the right kind.

    Raises `UnknownIdError` for a number too large to be a row's.
    """
    if not isinstance(vante_id, VanteId) or vante_id.kind is not kind:
        raise TypeError(f"expected a vante ID of kind {kind.name.lower()}, got {vante_id!r}")
    if vante_id.number > _MAX_ROW_NUMBER:
        raise UnknownIdError(f"no {kind.name.lower()} {vante_id}")
    return vante_id.number


def investigation_number(conn: sqlite3.Connection, name: str) -> int:
    row = conn.execute("SELECT id FROM investigations WHERE name = ?", (name,)).fetchone()
    if row is None:
        raise UnknownIdError(f"no investigation named {name!r}")
    return row_id(row)


def id_list(row_numbers: Collection[int]) -> str:
    """Row numbers as one value to bind in `IN (SELECT value FROM json_each(?))`.

    One variable each would hit SQLite's variable limit on a long list.
    """
    return json.dumps(list(row_numbers))


def require_rows(row_numbers: Collection[int], found: Container[int], kind: IdKind) -> None:
    """Raise `UnknownIdError` for the first of these row numbers that wasn't found."""
    for n in row_numbers:
        if n not in found:
            raise UnknownIdError(f"no {kind.name.lower()} {VanteId(kind, n)}")


def linked_evidence(
    conn: sqlite3.Connection, table: str, owner: str, row_numbers: Collection[int]
) -> dict[int, tuple[VanteId, ...]]:
    """The evidence a link table holds for each of these owner rows, oldest first."""
    found: dict[int, list[VanteId]] = {n: [] for n in row_numbers}
    # The table and column names are ours, never input.
    for row in conn.execute(
        f"SELECT {owner}, evidence_id FROM {table} "  # noqa: S608
        f"WHERE {owner} IN (SELECT value FROM json_each(?)) ORDER BY {owner}, evidence_id",
        (id_list(row_numbers),),
    ):
        found[row_id(row, owner)].append(VanteId(IdKind.EVIDENCE, row_id(row, "evidence_id")))
    return {n: tuple(evidence) for n, evidence in found.items()}


def check_positive(name: str, value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} must be a positive integer, got {value!r}")
    return value


def add_attributes(
    conn: sqlite3.Connection,
    table: str,
    row_number: int,
    current_json: str,
    new: dict[str, JsonValue],
) -> None:
    """Add the attributes the row doesn't have yet; values it already has win."""
    current = from_json(current_json)
    merged = {**new, **current}
    if merged != current:
        conn.execute(
            f"UPDATE {table} SET attributes = ? WHERE id = ?",  # noqa: S608 - table is ours
            (to_json(merged), row_number),
        )
