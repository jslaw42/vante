"""Leads: their subjects, runs and lifecycle."""

import sqlite3
from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from datetime import datetime

from pydantic import JsonValue

from vante.schema import IdKind, Scope, VanteId
from vante.store import _audit, _entities, _values
from vante.store.models import (
    Actor,
    InvalidTransitionError,
    Lead,
    LeadState,
    StoredEntity,
    StoreError,
    UnknownIdError,
)


def read_lead(conn: sqlite3.Connection, row_number: int) -> Lead:
    matches = _select_leads(conn, "leads.id = ?", [row_number])
    if not matches:
        raise UnknownIdError(f"no lead {VanteId(IdKind.LEAD, row_number)}")
    return matches[0]


def _select_leads(conn: sqlite3.Connection, where: str, params: list[object]) -> list[Lead]:
    """Read the selected leads and their two ordered collections without a cross product."""
    rows = conn.execute(
        f"""
        SELECT leads.*, investigations.name AS investigation
        FROM leads JOIN investigations ON investigations.id = leads.investigation_id
        WHERE {where} ORDER BY leads.id
        """,  # noqa: S608 - internal predicates, all values bound
        params,
    ).fetchall()
    if not rows:
        return []
    subjects: dict[int, dict[int, None]] = {_values.row_id(row): {} for row in rows}
    runs: dict[int, list[VanteId]] = {_values.row_id(row): [] for row in rows}
    for item in conn.execute(
        f"""
        SELECT lead_id, coalesce(entities.merged_into, entities.id) AS entity_id
        FROM lead_subjects JOIN leads ON leads.id = lead_id
        JOIN entities ON entities.id = entity_id
        WHERE {where} ORDER BY lead_id, position
        """,  # noqa: S608 - internal predicates, all values bound
        params,
    ):
        subjects[_values.row_id(item, "lead_id")][_values.row_id(item, "entity_id")] = None
    for item in conn.execute(
        f"""
        SELECT lead_id, evidence_id FROM lead_runs JOIN leads ON leads.id = lead_id
        WHERE {where} ORDER BY lead_id, evidence_id
        """,  # noqa: S608 - internal predicates, all values bound
        params,
    ):
        runs[_values.row_id(item, "lead_id")].append(
            VanteId(IdKind.EVIDENCE, _values.row_id(item, "evidence_id"))
        )
    return [
        _lead_from_row(row, subjects[_values.row_id(row)], runs[_values.row_id(row)])
        for row in rows
    ]


def _lead_from_row(row: sqlite3.Row, subjects: Collection[int], runs: list[VanteId]) -> Lead:
    return Lead(
        id=VanteId(IdKind.LEAD, _values.row_id(row)),
        investigation=row["investigation"],
        specialist=row["specialist"],
        subjects=tuple(VanteId(IdKind.ENTITY, n) for n in subjects),
        rationale=row["rationale"],
        scope=Scope(row["scope"]),
        proposed_by=Actor(row["proposed_by"]),
        depth=row["depth"],
        state=LeadState(row["state"]),
        result_summary=row["result_summary"],
        error=row["error"],
        runs=tuple(runs),
        reported_at=_values.optional_time(row["reported_at"]),
        created_at=_values.from_text(row["created_at"]),
        updated_at=_values.from_text(row["updated_at"]),
        started_at=_values.optional_time(row["started_at"]),
        finished_at=_values.optional_time(row["finished_at"]),
    )


def list_leads(
    conn: sqlite3.Connection,
    investigation: str,
    *,
    state: LeadState | Collection[LeadState] | None = None,
) -> list[Lead]:
    inv_id = _values.investigation_number(conn, investigation)
    where = "leads.investigation_id = ?"
    params: list[object] = [inv_id]
    if state is not None:
        wanted = (state,) if isinstance(state, LeadState) else tuple(dict.fromkeys(state))
        if not wanted:
            return []
        placeholders = ", ".join("?" for _ in wanted)
        where += f" AND leads.state IN ({placeholders})"
        params.extend(LeadState(s).value for s in wanted)
    return _select_leads(conn, where, params)


def count_leads(conn: sqlite3.Connection, investigation: str) -> Counter[LeadState]:
    rows = conn.execute(
        "SELECT state, count(*) FROM leads WHERE investigation_id = ? GROUP BY state",
        (_values.investigation_number(conn, investigation),),
    )
    return Counter({LeadState(state): count for state, count in rows})


def is_retried_lead(conn: sqlite3.Connection, lead_number: int) -> bool:
    lead = conn.execute(
        "SELECT investigation_id FROM leads WHERE id = ?", (lead_number,)
    ).fetchone()
    lead_id = VanteId(IdKind.LEAD, lead_number)
    if lead is None:
        raise UnknownIdError(f"no lead {lead_id}")
    approval = conn.execute(
        """
        SELECT json_extract(details, '$.from') AS from_state FROM audit_log
        WHERE investigation_id = ? AND subject_id = ? AND action = ?
        ORDER BY id DESC LIMIT 1
        """,
        (lead["investigation_id"], str(lead_id), f"lead_{LeadState.APPROVED.value}"),
    ).fetchone()
    return approval is not None and bool(approval["from_state"] == LeadState.FAILED.value)


def lead_subjects_of_specialist(
    conn: sqlite3.Connection, investigation: str, specialist: str
) -> set[VanteId]:
    """Every subject of the investigation's leads for `specialist`, in any state, as the
    entities they are now (a merged-away subject counts as the entity it was merged into)."""
    inv_id = _values.investigation_number(conn, investigation)
    rows = conn.execute(
        """
        SELECT DISTINCT coalesce(entities.merged_into, entities.id) AS id
        FROM lead_subjects JOIN leads ON leads.id = lead_subjects.lead_id
        JOIN entities ON entities.id = lead_subjects.entity_id
        WHERE leads.investigation_id = ? AND leads.specialist = ?
        """,
        (inv_id, specialist),
    ).fetchall()
    return {VanteId(IdKind.ENTITY, _values.row_id(row)) for row in rows}


def new_entities_of_lead(conn: sqlite3.Connection, lead_number: int) -> list[StoredEntity]:
    """Current entities whose first evidence (lowest ID) is a run of the lead, oldest first.

    Every attempt's runs count, so what an interrupted attempt stored first still counts
    when a later attempt finds it again (ADR-0023).
    """
    read_lead(conn, lead_number)  # raises UnknownIdError if there is none
    rows = conn.execute(
        """
        SELECT entity_evidence.entity_id AS id
        FROM entity_evidence JOIN entities ON entities.id = entity_evidence.entity_id
        WHERE entities.merged_into IS NULL AND entity_evidence.entity_id IN (
            SELECT entity_id FROM entity_evidence
            WHERE evidence_id IN (SELECT evidence_id FROM lead_runs WHERE lead_id = :lead)
        )
        GROUP BY entity_evidence.entity_id
        HAVING min(entity_evidence.evidence_id) IN (
            SELECT evidence_id FROM lead_runs WHERE lead_id = :lead
        )
        ORDER BY entity_evidence.entity_id
        """,
        {"lead": lead_number},
    ).fetchall()
    return _entities.read_entities(conn, [_values.row_id(row) for row in rows])


_LEAD_PROPOSERS = frozenset({Actor.BLACKBOARD, Actor.LEAD_AGENT, Actor.ANALYST})


def create_lead(
    conn: sqlite3.Connection,
    investigation: str,
    *,
    specialist: str,
    subjects: Sequence[VanteId],
    rationale: str,
    scope: Scope = Scope.PASSIVE,
    proposed_by: Actor,
    depth: int = 0,
) -> Lead:
    """Create a proposed lead with its subject set and record its audit entry."""
    inv_id = _values.investigation_number(conn, investigation)
    if not specialist.strip():
        raise ValueError("a lead's specialist must not be blank")
    if not rationale.strip():
        raise ValueError("a lead's rationale must not be blank")
    if not isinstance(scope, Scope):
        raise TypeError(f"scope must be a Scope, got {scope!r}")
    if not isinstance(proposed_by, Actor):
        raise TypeError(f"proposed_by must be an Actor, got {proposed_by!r}")
    if proposed_by not in _LEAD_PROPOSERS:
        allowed = ", ".join(sorted(a.value for a in _LEAD_PROPOSERS))
        raise ValueError(f"proposed_by must be one of {allowed}, got {proposed_by.value!r}")
    if isinstance(depth, bool) or not isinstance(depth, int) or depth < 0:
        raise ValueError(f"depth must be a non-negative integer, got {depth!r}")
    if not subjects:
        raise ValueError("a lead must have at least one subject entity (ADR-0023)")
    subject_numbers = list(
        dict.fromkeys(_entities.resolve(conn, _values.number(s, IdKind.ENTITY)) for s in subjects)
    )

    timestamp = _values.to_text(_values.now())
    # `estimated_cost_usd` stays in the schema so older projects keep their rows untouched, but
    # vante no longer writes or reads it (ADR-0030).
    cursor = conn.execute(
        """
        INSERT INTO leads (
            investigation_id, specialist, rationale, scope, proposed_by, depth,
            state, created_at, updated_at
        )
        VALUES (?, ?, ?, ?, ?, ?, 'proposed', ?, ?)
        """,
        (
            inv_id,
            specialist,
            rationale,
            scope.value,
            proposed_by.value,
            depth,
            timestamp,
            timestamp,
        ),
    )
    lead_number = _values.inserted_id(cursor)
    conn.executemany(
        "INSERT INTO lead_subjects (lead_id, entity_id, position) VALUES (?, ?, ?)",
        [(lead_number, entity_id, pos) for pos, entity_id in enumerate(subject_numbers)],
    )
    lead_id = VanteId(IdKind.LEAD, lead_number)
    _audit.insert_audit(
        conn,
        inv_id,
        actor=proposed_by,
        action="lead_proposed",
        subject=lead_id,
        details={
            "specialist": specialist,
            "subjects": [str(VanteId(IdKind.ENTITY, n)) for n in subject_numbers],
            "scope": scope.value,
            "depth": depth,
        },
        recorded_at=timestamp,
    )
    return read_lead(conn, lead_number)


def add_lead_run(conn: sqlite3.Connection, lead_id: VanteId, evidence_id: VanteId) -> Lead:
    """Link an adapter run's evidence record to the lead that produced it. Idempotent."""
    lead_number = _values.number(lead_id, IdKind.LEAD)
    lead_row = conn.execute(
        "SELECT investigation_id FROM leads WHERE id = ?", (lead_number,)
    ).fetchone()
    if lead_row is None:
        raise UnknownIdError(f"no lead {lead_id}")
    evidence_number = _values.number(evidence_id, IdKind.EVIDENCE)
    evidence_row = conn.execute(
        "SELECT kind, investigation_id FROM evidence WHERE id = ?", (evidence_number,)
    ).fetchone()
    if evidence_row is None:
        raise UnknownIdError(f"no evidence {evidence_id}")
    if evidence_row["kind"] != "adapter_run":
        raise StoreError(
            f"lead runs must be adapter_run evidence, got {evidence_row['kind']!r} ({evidence_id})"
        )
    if evidence_row["investigation_id"] != lead_row["investigation_id"]:
        raise StoreError(
            f"evidence {evidence_id} belongs to a different investigation than lead {lead_id}"
        )
    conn.execute(
        "INSERT OR IGNORE INTO lead_runs (lead_id, evidence_id) VALUES (?, ?)",
        (lead_number, evidence_number),
    )
    return read_lead(conn, lead_number)


_ALLOWED_LEAD_TRANSITIONS: dict[LeadState, frozenset[LeadState]] = {
    LeadState.PROPOSED: frozenset({LeadState.APPROVED, LeadState.DISMISSED}),
    LeadState.APPROVED: frozenset({LeadState.RUNNING, LeadState.DISMISSED}),
    LeadState.RUNNING: frozenset({LeadState.DONE, LeadState.FAILED, LeadState.APPROVED}),
    LeadState.FAILED: frozenset({LeadState.APPROVED}),
    LeadState.DONE: frozenset(),
    LeadState.DISMISSED: frozenset(),
}


def transition_lead(
    conn: sqlite3.Connection,
    lead_id: VanteId,
    to_state: LeadState,
    *,
    actor: Actor,
    result_summary: str | None = None,
    error: str | None = None,
    details: Mapping[str, JsonValue] | None = None,
) -> Lead:
    """Move a lead along its lifecycle and record the audit entry in the same transaction."""
    lead_number = _values.number(lead_id, IdKind.LEAD)
    if not isinstance(to_state, LeadState):
        raise TypeError(f"to_state must be a LeadState, got {to_state!r}")
    if not isinstance(actor, Actor):
        raise TypeError(f"actor must be an Actor, got {actor!r}")
    row = conn.execute(
        "SELECT investigation_id, state FROM leads WHERE id = ?", (lead_number,)
    ).fetchone()
    if row is None:
        raise UnknownIdError(f"no lead {lead_id}")
    from_state = LeadState(row["state"])
    if to_state not in _ALLOWED_LEAD_TRANSITIONS[from_state]:
        raise InvalidTransitionError(
            f"can't transition lead {lead_id} from {from_state.value} to {to_state.value}"
        )
    if to_state is LeadState.DONE and (result_summary is None or not result_summary.strip()):
        raise ValueError("a done lead requires a non-blank result_summary")
    if to_state is LeadState.FAILED and (error is None or not error.strip()):
        raise ValueError("a failed lead requires a non-blank error")
    if result_summary is not None and to_state is not LeadState.DONE:
        raise ValueError("result_summary is only valid when transitioning a lead to done")
    if error is not None and to_state is not LeadState.FAILED:
        raise ValueError("error is only valid when transitioning a lead to failed")

    timestamp = _values.to_text(_values.now())
    updates: dict[str, object] = {
        "state": to_state.value,
        "updated_at": timestamp,
    }
    if to_state is LeadState.RUNNING:
        updates["started_at"] = timestamp
        updates["finished_at"] = None
    elif to_state is LeadState.DONE:
        updates["finished_at"] = timestamp
        updates["result_summary"] = result_summary
        updates["error"] = None
    elif to_state is LeadState.FAILED:
        updates["finished_at"] = timestamp
        updates["error"] = error
        updates["result_summary"] = None
    elif from_state is LeadState.RUNNING and to_state is LeadState.APPROVED:
        updates["started_at"] = None
        updates["finished_at"] = None
    elif from_state is LeadState.FAILED and to_state is LeadState.APPROVED:
        updates["error"] = None
        updates["result_summary"] = None
        updates["started_at"] = None
        updates["finished_at"] = None
        updates["reported_at"] = None

    assignments = ", ".join(f"{col} = :{col}" for col in updates)
    conn.execute(
        f"UPDATE leads SET {assignments} WHERE id = :id",  # noqa: S608 - column names are ours
        updates | {"id": lead_number},
    )

    audit_details: dict[str, JsonValue] = dict(details) if details is not None else {}
    audit_details.pop("error", None)
    audit_details.pop("result_summary", None)
    if result_summary is not None:
        audit_details["result_summary"] = result_summary
    if error is not None:
        audit_details["error"] = error
    audit_details["from"] = from_state.value
    audit_details["to"] = to_state.value

    _audit.insert_audit(
        conn,
        _values.row_id(row, "investigation_id"),
        actor=actor,
        action=f"lead_{to_state.value}",
        subject=lead_id,
        details=audit_details,
        recorded_at=timestamp,
    )
    return read_lead(conn, lead_number)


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
        recorded_at=timestamp,
    )
    return read_lead(conn, lead_number)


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
        return read_lead(conn, lead_number)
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
    return read_lead(conn, lead_number)
