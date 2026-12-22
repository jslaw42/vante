"""The append-only audit log (ADR-0001)."""

import sqlite3
from collections.abc import Mapping

from pydantic import JsonValue

from vante.schema import VanteId
from vante.store import _values
from vante.store.models import Actor, AuditEntry, UnknownIdError


def audit_log(
    conn: sqlite3.Connection, investigation: str | None = None, *, limit: int | None = None
) -> list[AuditEntry]:
    if limit is not None:
        _values.check_positive("limit", limit)
    if investigation is None:
        sql = (
            "SELECT audit_log.*, investigations.name AS investigation "
            "FROM audit_log "
            "LEFT JOIN investigations ON investigations.id = audit_log.investigation_id "
            "ORDER BY audit_log.id"
        )
        params: list[object] = []
    else:
        inv_id = _values.investigation_number(conn, investigation)
        sql = "SELECT *, ? AS investigation FROM audit_log WHERE investigation_id = ? ORDER BY id"
        params = [investigation, inv_id]
    if limit is not None:
        sql += " LIMIT ?"
        params.append(limit)
    return [audit_entry_from_row(row) for row in conn.execute(sql, params)]


def _audit_entry(conn: sqlite3.Connection, row_number: int) -> AuditEntry:
    row = conn.execute(
        """
        SELECT audit_log.*, investigations.name AS investigation
        FROM audit_log LEFT JOIN investigations ON investigations.id = audit_log.investigation_id
        WHERE audit_log.id = ?
        """,
        (row_number,),
    ).fetchone()
    if row is None:  # pragma: no cover - only called with freshly inserted or selected IDs
        raise UnknownIdError(f"no audit entry {row_number}")
    return audit_entry_from_row(row)


def audit_entry_from_row(row: sqlite3.Row) -> AuditEntry:
    subject_text = row["subject_id"]
    return AuditEntry(
        id=_values.row_id(row),
        recorded_at=_values.from_text(row["recorded_at"]),
        investigation=row["investigation"],
        actor=Actor(row["actor"]),
        action=row["action"],
        subject=None if subject_text is None else VanteId.parse(subject_text),
        details=_values.from_json(row["details"]),
    )


def append_audit(
    conn: sqlite3.Connection,
    investigation: str | None = None,
    *,
    actor: Actor,
    action: str,
    subject: VanteId | None = None,
    details: Mapping[str, JsonValue] | None = None,
) -> AuditEntry:
    """Append one immutable record to the project's audit log (ADR-0001)."""
    inv_id = None if investigation is None else _values.investigation_number(conn, investigation)
    return insert_audit(
        conn,
        inv_id,
        actor=actor,
        action=action,
        subject=subject,
        details=details,
    )


def insert_audit(
    conn: sqlite3.Connection,
    investigation_id: int | None,
    *,
    actor: Actor,
    action: str,
    subject: VanteId | None = None,
    details: Mapping[str, JsonValue] | None = None,
    recorded_at: str | None = None,
) -> AuditEntry:
    if not isinstance(actor, Actor):
        raise TypeError(f"actor must be an Actor, got {actor!r}")
    if not action.strip():
        raise ValueError("an audit action must not be blank")
    if subject is not None and not isinstance(subject, VanteId):
        raise TypeError(f"audit subject must be a VanteId or None, got {subject!r}")
    payload = _values.to_json(dict(details) if details is not None else {})
    timestamp = _values.to_text(_values.now()) if recorded_at is None else recorded_at
    cursor = conn.execute(
        """
        INSERT INTO audit_log (recorded_at, investigation_id, actor, action, subject_id, details)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            timestamp,
            investigation_id,
            actor.value,
            action,
            None if subject is None else str(subject),
            payload,
        ),
    )
    return _audit_entry(conn, _values.inserted_id(cursor))
