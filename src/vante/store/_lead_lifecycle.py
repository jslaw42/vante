"""The lifecycle of a lead: its transitions, holding it for review and marking it reported."""

import sqlite3
from datetime import datetime

from pydantic import JsonValue

from vante.schema import IdKind, Scope, VanteId
from vante.store import _audit, _leads, _values
from vante.store._inputs import LeadTransition
from vante.store.models import (
    Actor,
    InvalidTransitionError,
    Lead,
    LeadState,
    StoreError,
    UnknownIdError,
)

_ALLOWED_LEAD_TRANSITIONS: dict[LeadState, frozenset[LeadState]] = {
    LeadState.PROPOSED: frozenset({LeadState.APPROVED, LeadState.DISMISSED}),
    LeadState.APPROVED: frozenset({LeadState.RUNNING, LeadState.DISMISSED}),
    LeadState.RUNNING: frozenset({LeadState.DONE, LeadState.FAILED, LeadState.APPROVED}),
    LeadState.FAILED: frozenset({LeadState.APPROVED}),
    LeadState.DONE: frozenset(),
    LeadState.DISMISSED: frozenset(),
}


def transition_lead(conn: sqlite3.Connection, lead_id: VanteId, transition: LeadTransition) -> Lead:
    """Move a lead along its lifecycle and record the audit entry in the same transaction."""
    lead_number = _values.number(lead_id, IdKind.LEAD)
    if not isinstance(transition.to_state, LeadState):
        raise TypeError(f"to_state must be a LeadState, got {transition.to_state!r}")
    if not isinstance(transition.actor, Actor):
        raise TypeError(f"actor must be an Actor, got {transition.actor!r}")
    row = conn.execute(
        "SELECT investigation_id, state FROM leads WHERE id = ?", (lead_number,)
    ).fetchone()
    if row is None:
        raise UnknownIdError(f"no lead {lead_id}")
    from_state = LeadState(row["state"])
    if transition.to_state not in _ALLOWED_LEAD_TRANSITIONS[from_state]:
        raise InvalidTransitionError(
            f"can't transition lead {lead_id} from {from_state.value} "
            f"to {transition.to_state.value}"
        )
    _check_result(transition)

    timestamp = _values.to_text(_values.now())
    updates = {
        "state": transition.to_state.value,
        "updated_at": timestamp,
        **_attempt_columns(from_state, transition, timestamp),
    }
    assignments = ", ".join(f"{col} = :{col}" for col in updates)
    conn.execute(
        f"UPDATE leads SET {assignments} WHERE id = :id",  # noqa: S608 - column names are ours
        updates | {"id": lead_number},
    )
    _audit.insert_audit(
        conn,
        _values.row_id(row, "investigation_id"),
        _audit.AuditEvent(
            actor=transition.actor,
            action=f"lead_{transition.to_state.value}",
            subject=lead_id,
            details=_transition_details(from_state, transition),
        ),
        recorded_at=timestamp,
    )
    return _leads.read_lead(conn, lead_number)


def _check_result(transition: LeadTransition) -> None:
    """Refuse a move without the result its state needs, or with one its state doesn't have."""
    to_state, summary, error = transition.to_state, transition.result_summary, transition.error
    if to_state is LeadState.DONE and (summary is None or not summary.strip()):
        raise ValueError("a done lead requires a non-blank result_summary")
    if to_state is LeadState.FAILED and (error is None or not error.strip()):
        raise ValueError("a failed lead requires a non-blank error")
    if summary is not None and to_state is not LeadState.DONE:
        raise ValueError("result_summary is only valid when transitioning a lead to done")
    if error is not None and to_state is not LeadState.FAILED:
        raise ValueError("error is only valid when transitioning a lead to failed")


def _attempt_columns(
    from_state: LeadState, transition: LeadTransition, timestamp: str
) -> dict[str, object]:
    """What the move changes in the record of the lead's current attempt: its times and result."""
    match from_state, transition.to_state:
        case _, LeadState.RUNNING:
            return {"started_at": timestamp, "finished_at": None}
        case _, LeadState.DONE:
            return {
                "finished_at": timestamp,
                "result_summary": transition.result_summary,
                "error": None,
            }
        case _, LeadState.FAILED:
            return {"finished_at": timestamp, "error": transition.error, "result_summary": None}
        case LeadState.RUNNING, LeadState.APPROVED:
            return {"started_at": None, "finished_at": None}
        case LeadState.FAILED, LeadState.APPROVED:
            return {
                "error": None,
                "result_summary": None,
                "started_at": None,
                "finished_at": None,
                "reported_at": None,
            }
        case _:
            return {}


def _transition_details(from_state: LeadState, transition: LeadTransition) -> dict[str, JsonValue]:
    """The audit entry's details: the caller's, the result and the two states."""
    details = dict(transition.details) if transition.details is not None else {}
    for name, result in (
        ("result_summary", transition.result_summary),
        ("error", transition.error),
    ):
        details.pop(name, None)  # only the lead's own result may stand under its name
        if result is not None:
            details[name] = result
    return details | {"from": from_state.value, "to": transition.to_state.value}


_HELD_LEAD_STATES: dict[LeadState, LeadState] = {
    LeadState.PROPOSED: LeadState.PROPOSED,
    LeadState.APPROVED: LeadState.PROPOSED,
    LeadState.FAILED: LeadState.FAILED,
}
"""Where holding a lead leaves it: waiting for the analyst, never approved."""


def hold_lead(conn: sqlite3.Connection, lead_id: VanteId, *, scope: Scope, reason: str) -> Lead:
    """Record `lead_id`'s current `scope` and leave it waiting for the analyst's fresh review:
    an approved lead goes back to `proposed`, a proposed or failed one stays as it is. Audits
    why as `system` in the same transaction (ADR-0031)."""
    lead_number = _values.number(lead_id, IdKind.LEAD)
    if not isinstance(scope, Scope):
        raise TypeError(f"scope must be a Scope, got {scope!r}")
    if not reason.strip():
        raise ValueError("holding a lead requires a non-blank reason")
    row = conn.execute(
        "SELECT investigation_id, state, scope FROM leads WHERE id = ?", (lead_number,)
    ).fetchone()
    if row is None:
        raise UnknownIdError(f"no lead {lead_id}")
    from_state = LeadState(row["state"])
    to_state = _HELD_LEAD_STATES.get(from_state)
    if to_state is None:
        raise InvalidTransitionError(f"can't hold lead {lead_id}: it is {from_state.value}")
    timestamp = _values.to_text(_values.now())
    conn.execute(
        "UPDATE leads SET state = ?, scope = ?, updated_at = ? WHERE id = ?",
        (to_state.value, scope.value, timestamp, lead_number),
    )
    _audit.insert_audit(
        conn,
        _values.row_id(row, "investigation_id"),
        _audit.AuditEvent(
            actor=Actor.SYSTEM,
            action="lead_held",
            subject=lead_id,
            details={
                "from": from_state.value,
                "to": to_state.value,
                "scope_from": row["scope"],
                "scope_to": scope.value,
                "reason": reason,
            },
        ),
        recorded_at=timestamp,
    )
    return _leads.read_lead(conn, lead_number)


def mark_lead_reported(
    conn: sqlite3.Connection, lead_id: VanteId, *, finished_at: datetime | None
) -> Lead:
    """Record when a done or failed lead's report reached the lead agent (ADR-0022)."""
    lead_number = _values.number(lead_id, IdKind.LEAD)
    row = conn.execute(
        "SELECT state, finished_at FROM leads WHERE id = ?", (lead_number,)
    ).fetchone()
    if row is None:
        raise UnknownIdError(f"no lead {lead_id}")
    # The writer transaction serializes this comparison with the update below.
    if finished_at is not None and row["finished_at"] != _values.to_text(finished_at):
        return _leads.read_lead(conn, lead_number)
    state = LeadState(row["state"])
    if state not in (LeadState.DONE, LeadState.FAILED):
        raise StoreError(
            f"only a done or failed lead can be marked reported, got {lead_id} ({state.value})"
        )
    timestamp = _values.to_text(_values.now())
    conn.execute(
        "UPDATE leads SET reported_at = ?, updated_at = ? WHERE id = ?",
        (timestamp, timestamp, lead_number),
    )
    return _leads.read_lead(conn, lead_number)
