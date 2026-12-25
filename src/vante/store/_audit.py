"""The append-only audit log (ADR-0001)."""

import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass, field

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


@dataclass(frozen=True, slots=True, kw_only=True)
class AuditEvent:
    """What an audit entry says happened: who did what, to which entity, claim or lead."""

    actor: Actor
    action: str
    subject: VanteId | None = None
    details: Mapping[str, JsonValue] | None = field(default=None, hash=False)


def append_audit(
    conn: sqlite3.Connection, investigation: str | None, event: AuditEvent
) -> AuditEntry:
    """Append one immutable record to the project's audit log (ADR-0001)."""
    inv_id = None if investigation is None else _values.investigation_number(conn, investigation)
    return insert_audit(conn, inv_id, event)


def insert_audit(
    conn: sqlite3.Connection,
    investigation_id: int | None,
    event: AuditEvent,
    *,
    recorded_at: str | None = None,
) -> AuditEntry:
    if not isinstance(event.actor, Actor):
        raise TypeError(f"actor must be an Actor, got {event.actor!r}")
    if not event.action.strip():
        raise ValueError("an audit action must not be blank")
    if event.subject is not None and not isinstance(event.subject, VanteId):
        raise TypeError(f"audit subject must be a VanteId or None, got {event.subject!r}")
    payload = _values.to_json(dict(event.details) if event.details is not None else {})
    timestamp = _values.to_text(_values.now()) if recorded_at is None else recorded_at
    cursor = conn.execute(
        """
        INSERT INTO audit_log (recorded_at, investigation_id, actor, action, subject_id, details)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            timestamp,
            investigation_id,
            event.actor.value,
            event.action,
            None if event.subject is None else str(event.subject),
            payload,
        ),
    )
    return _audit_entry(conn, _values.inserted_id(cursor))
