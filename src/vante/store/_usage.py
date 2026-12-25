"""Token usage of LLM calls."""

import sqlite3

from vante.schema import IdKind, VanteId
from vante.store import _values
from vante.store._inputs import TokenUsage
from vante.store.models import StoreError, UnknownIdError, UsageRecord, is_token_count


def list_usage(
    conn: sqlite3.Connection, investigation: str, *, lead: VanteId | None = None
) -> list[UsageRecord]:
    inv_id = _values.investigation_number(conn, investigation)
    sql = "SELECT *, ? AS investigation FROM usage WHERE investigation_id = ?"
    params: list[object] = [investigation, inv_id]
    if lead is not None:
        lead_num = _values.number(lead, IdKind.LEAD)
        if conn.execute("SELECT 1 FROM leads WHERE id = ?", (lead_num,)).fetchone() is None:
            raise UnknownIdError(f"no lead {lead}")
        sql += " AND lead_id = ?"
        params.append(lead_num)
    return [_usage_record_from_row(row) for row in conn.execute(sql + " ORDER BY id", params)]


def latest_usage_outside_leads(
    conn: sqlite3.Connection, investigation: str, role: str
) -> UsageRecord | None:
    row = conn.execute(
        """
        SELECT *, ? AS investigation FROM usage
        WHERE investigation_id = ? AND role = ? AND lead_id IS NULL
        ORDER BY id DESC LIMIT 1
        """,
        (investigation, _values.investigation_number(conn, investigation), role),
    ).fetchone()
    return None if row is None else _usage_record_from_row(row)


def _usage_record(conn: sqlite3.Connection, row_number: int) -> UsageRecord:
    row = conn.execute(
        """
        SELECT usage.*, investigations.name AS investigation
        FROM usage JOIN investigations ON investigations.id = usage.investigation_id
        WHERE usage.id = ?
        """,
        (row_number,),
    ).fetchone()
    if row is None:  # pragma: no cover - only called with freshly inserted or selected IDs
        raise UnknownIdError(f"no usage record {row_number}")
    return _usage_record_from_row(row)


def _usage_record_from_row(row: sqlite3.Row) -> UsageRecord:
    lead_num = row["lead_id"]
    return UsageRecord(
        id=_values.row_id(row),
        recorded_at=_values.from_text(row["recorded_at"]),
        investigation=row["investigation"],
        lead=None if lead_num is None else VanteId(IdKind.LEAD, lead_num),
        role=row["role"],
        model=row["model"],
        returned_model=row["returned_model"],
        endpoint=row["endpoint"],
        input_tokens=row["input_tokens"],
        output_tokens=row["output_tokens"],
    )


def record_usage(
    conn: sqlite3.Connection, investigation: str, usage: TokenUsage, lead: VanteId | None
) -> UsageRecord:
    """Record one LLM call's token counts against an investigation and optional lead."""
    inv_id = _values.investigation_number(conn, investigation)
    if not usage.role.strip():
        raise ValueError("a usage record's role must not be blank")
    if not usage.model.strip():
        raise ValueError("a usage record's model must not be blank")
    returned_model = usage.returned_model
    if returned_model is not None and not returned_model.strip():
        returned_model = None
    for name, count in (
        ("input_tokens", usage.input_tokens),
        ("output_tokens", usage.output_tokens),
    ):
        if count is not None and not is_token_count(count):
            raise ValueError(f"{name} must be a non-negative integer or None, got {count!r}")
    lead_number = None if lead is None else _lead_in(conn, inv_id, lead)
    if lead is not None and lead_number is None:
        raise StoreError(f"lead {lead} belongs to a different investigation than {investigation!r}")
    cursor = conn.execute(
        """
        INSERT INTO usage (
            recorded_at, investigation_id, lead_id, role, model, returned_model, endpoint,
            input_tokens, output_tokens
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            _values.to_text(_values.now()),
            inv_id,
            lead_number,
            usage.role,
            usage.model,
            returned_model,
            usage.endpoint,
            usage.input_tokens,
            usage.output_tokens,
        ),
    )
    return _usage_record(conn, _values.inserted_id(cursor))


def _lead_in(conn: sqlite3.Connection, investigation: int, lead: VanteId) -> int | None:
    """The row of `lead`, or `None` if it belongs to another investigation."""
    lead_number = _values.number(lead, IdKind.LEAD)
    row = conn.execute("SELECT investigation_id FROM leads WHERE id = ?", (lead_number,)).fetchone()
    if row is None:
        raise UnknownIdError(f"no lead {lead}")
    return lead_number if row["investigation_id"] == investigation else None
