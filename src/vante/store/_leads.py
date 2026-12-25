"""Leads: creating them, their subjects and their runs."""

import sqlite3
from collections import Counter
from collections.abc import Collection

from vante.schema import IdKind, Scope, VanteId
from vante.store import _audit, _entities, _values
from vante.store._inputs import NewLead
from vante.store.models import (
    Actor,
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


def create_lead(conn: sqlite3.Connection, investigation: str, lead: NewLead) -> Lead:
    """Create a proposed lead with its subject set and record its audit entry."""
    inv_id = _values.investigation_number(conn, investigation)
    _check_new_lead(lead)
    subject_numbers = list(
        dict.fromkeys(
            _entities.resolve(conn, _values.number(s, IdKind.ENTITY)) for s in lead.subjects
        )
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
            lead.specialist,
            lead.rationale,
            lead.scope.value,
            lead.proposed_by.value,
            lead.depth,
            timestamp,
            timestamp,
        ),
    )
    lead_number = _values.inserted_id(cursor)
    conn.executemany(
        "INSERT INTO lead_subjects (lead_id, entity_id, position) VALUES (?, ?, ?)",
        [(lead_number, entity_id, pos) for pos, entity_id in enumerate(subject_numbers)],
    )
    _audit.insert_audit(
        conn,
        inv_id,
        _audit.AuditEvent(
            actor=lead.proposed_by,
            action="lead_proposed",
            subject=VanteId(IdKind.LEAD, lead_number),
            details={
                "specialist": lead.specialist,
                "subjects": [str(VanteId(IdKind.ENTITY, n)) for n in subject_numbers],
                "scope": lead.scope.value,
                "depth": lead.depth,
            },
        ),
        recorded_at=timestamp,
    )
    return read_lead(conn, lead_number)


def _check_new_lead(lead: NewLead) -> None:
    """Refuse a lead that says too little or that nobody may propose."""
    if not lead.specialist.strip():
        raise ValueError("a lead's specialist must not be blank")
    if not lead.rationale.strip():
        raise ValueError("a lead's rationale must not be blank")
    if not isinstance(lead.scope, Scope):
        raise TypeError(f"scope must be a Scope, got {lead.scope!r}")
    if not isinstance(lead.proposed_by, Actor):
        raise TypeError(f"proposed_by must be an Actor, got {lead.proposed_by!r}")
    if lead.proposed_by not in _LEAD_PROPOSERS:
        allowed = ", ".join(sorted(a.value for a in _LEAD_PROPOSERS))
        raise ValueError(f"proposed_by must be one of {allowed}, got {lead.proposed_by.value!r}")
    if isinstance(lead.depth, bool) or not isinstance(lead.depth, int) or lead.depth < 0:
        raise ValueError(f"depth must be a non-negative integer, got {lead.depth!r}")
    if not lead.subjects:
        raise ValueError("a lead must have at least one subject entity (ADR-0023)")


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
