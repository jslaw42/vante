"""Claims: reading and proposing them."""

import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from vante.schema import Entity, EntityType, IdKind, RelationType, VanteId, is_allowed_relation
from vante.store import _entities, _evidence, _leads, _relations, _values
from vante.store._inputs import NewClaim
from vante.store.models import (
    Claim,
    ClaimProposal,
    ClaimStatus,
    ProposalOutcome,
    Relation,
    StoredRelation,
    StoreError,
)


def read_claim(conn: sqlite3.Connection, row_number: int) -> Claim:
    return read_claims(conn, [row_number])[0]


def read_claims(conn: sqlite3.Connection, row_numbers: Sequence[int]) -> list[Claim]:
    """The claims with these IDs, in this order."""
    if not row_numbers:
        return []
    rows = {
        _values.row_id(row): row
        for row in conn.execute(
            """
            SELECT claims.*, investigations.name AS originating_investigation,
                coalesce(entities.merged_into, entities.id) AS current_entity_id
            FROM claims
            LEFT JOIN investigations ON investigations.id = claims.originating_investigation_id
            LEFT JOIN entities ON entities.id = claims.entity_id
            WHERE claims.id IN (SELECT value FROM json_each(?))
            """,
            (_values.id_list(row_numbers),),
        )
    }
    _values.require_rows(row_numbers, rows, IdKind.CLAIM)
    evidence = _values.linked_evidence(conn, "claim_evidence", "claim_id", rows)
    related = [n for n, row in rows.items() if row["relation_id"] is not None]
    relations = _relations.read_relations(
        conn, [_values.row_id(rows[n], "relation_id") for n in related]
    )
    facts: dict[int, VanteId | StoredRelation] = dict(zip(related, relations, strict=True))
    for n, row in rows.items():
        if n not in facts and row["current_entity_id"] is not None:
            facts[n] = VanteId(IdKind.ENTITY, row["current_entity_id"])
    return [_claim_from_row(rows[n], facts.get(n), evidence[n]) for n in row_numbers]


def _claim_from_row(
    row: sqlite3.Row, fact: VanteId | StoredRelation | None, evidence: tuple[VanteId, ...]
) -> Claim:
    asserts: Entity | Relation
    if row["asserts"] == "entity":
        asserts = Entity(
            type=EntityType(row["type"]),
            value=row["value"],
            attributes=_values.from_json(row["attributes"]),
        )
    else:
        asserts = Relation(
            type=RelationType(row["type"]),
            source=_endpoint(row["source_entity_id"], row["source_claim_id"]),
            target=_endpoint(row["target_entity_id"], row["target_claim_id"]),
            attributes=_values.from_json(row["attributes"]),
        )
    return Claim(
        id=VanteId(IdKind.CLAIM, row["id"]),
        asserts=asserts,
        confidence=row["confidence"],
        rationale=row["rationale"],
        evidence=evidence,
        status=ClaimStatus(row["status"]),
        fact=fact,
        originating_lead=VanteId(IdKind.LEAD, row["originating_lead_id"])
        if row["originating_lead_id"] is not None
        else None,
        originating_investigation=row["originating_investigation"],
        decided_at=None if row["decided_at"] is None else _values.from_text(row["decided_at"]),
    )


def _endpoint(entity_number: int | None, claim_number: int | None) -> VanteId:
    if entity_number is not None:
        return VanteId(IdKind.ENTITY, entity_number)
    if claim_number is None:  # pragma: no cover - a CHECK constraint prevents it
        raise AssertionError("a claimed relation endpoint has neither an entity nor a claim")
    return VanteId(IdKind.CLAIM, claim_number)


def count_claims(conn: sqlite3.Connection, status: ClaimStatus) -> int:
    row = conn.execute("SELECT COUNT(*) FROM claims WHERE status = ?", (status.value,)).fetchone()
    return int(row[0])


def claims(conn: sqlite3.Connection, status: ClaimStatus | None) -> list[Claim]:
    if status is None:
        rows = conn.execute("SELECT id FROM claims ORDER BY id").fetchall()
    else:
        rows = conn.execute(
            "SELECT id FROM claims WHERE status = ? ORDER BY id", (status.value,)
        ).fetchall()
    return read_claims(conn, [_values.row_id(row) for row in rows])


def proposed_claim(conn: sqlite3.Connection, investigation: str, key: str) -> Claim | None:
    row = conn.execute(
        "SELECT claim_id FROM claim_proposals WHERE investigation_id = ? AND key = ?",
        (_values.investigation_number(conn, investigation), key),
    ).fetchone()
    return None if row is None else read_claim(conn, row["claim_id"])


type AsWrittenNow = Callable[[Entity | Relation], Entity | Relation]
"""Gives a stored claim's assertion as the transaction would redact it today (ADR-0014). The
claim may be older than a secret configured since."""


@dataclass(frozen=True, slots=True)
class _Proposal:
    """What makes two proposals the same: an equal assertion on the same evidence."""

    assertion: tuple[object, ...]
    evidence: frozenset[int]


@dataclass(frozen=True, slots=True)
class _Origin:
    """Where a claim is proposed: the rows of its investigation and, if one did, its lead."""

    investigation: int
    lead: int | None


def propose_claim(
    conn: sqlite3.Connection,
    claim: NewClaim,
    investigation: str,
    proposal_key: str | None,
    *,
    as_written_now: AsWrittenNow,
) -> ClaimProposal:
    """Store a proposed claim. A claimed entity gets no entity row until it is confirmed.

    Proposing again under the same `proposal_key` in the same investigation returns
    the original claim, whatever has been decided since; the key can't stand for
    a different assertion or different evidence.

    Stored claims are compared `as_written_now`, so that one older than a configured secret
    still matches the same assertion proposed again.
    """
    origin = _origin(conn, investigation, claim.originating_lead)
    evidence = _evidence.require_evidence(conn, claim.evidence)
    _check_reasoning(claim)
    proposal = _Proposal(_assertion(conn, claim.asserts), frozenset(evidence))
    if proposal_key is not None:
        original = _claim_under_key(conn, origin.investigation, proposal_key)
        if original is not None:
            if _proposal_of(conn, original, as_written_now) != proposal:
                raise StoreError(
                    f"proposal key {proposal_key!r} already proposed {original.id} "
                    "with a different assertion or evidence"
                )
            return ClaimProposal(original, ProposalOutcome.RETRY)
    # Checked before looking for an equivalent claim: a relation that is no
    # longer valid, say onto a rejected claim, is refused, not matched.
    asserted = _asserted_columns(conn, claim.asserts)
    equivalent = _equivalent_claim(conn, claim.asserts, proposal, as_written_now)
    if equivalent is not None:
        _remember_key(conn, origin.investigation, proposal_key, equivalent.id.number)
        return ClaimProposal(equivalent, ProposalOutcome.EQUIVALENT)
    claim_number = _insert_claim(conn, claim, origin, asserted, evidence)
    _remember_key(conn, origin.investigation, proposal_key, claim_number)
    return ClaimProposal(read_claim(conn, claim_number), ProposalOutcome.NEW)


def _origin(conn: sqlite3.Connection, investigation: str, lead: VanteId | None) -> _Origin:
    investigation_number = _values.investigation_number(conn, investigation)
    if lead is None:
        return _Origin(investigation_number, None)
    lead_number = _values.number(lead, IdKind.LEAD)
    if _leads.read_lead(conn, lead_number).investigation != investigation:
        raise StoreError(f"lead {lead} belongs to a different investigation")
    return _Origin(investigation_number, lead_number)


def _check_reasoning(claim: NewClaim) -> None:
    """Refuse a confidence that isn't one and a rationale that says nothing."""
    if not 0 <= claim.confidence <= 1:  # also refuses NaN
        raise ValueError(f"a claim's confidence must be from 0 to 1, got {claim.confidence}")
    if not claim.rationale.strip():
        raise ValueError("a claim's rationale must not be blank")


def _claim_under_key(conn: sqlite3.Connection, investigation: int, key: str) -> Claim | None:
    """The claim first proposed under this proposal key in the investigation, if any."""
    if not key.strip():
        raise ValueError("a proposal key must not be blank")
    row = conn.execute(
        "SELECT claim_id FROM claim_proposals WHERE investigation_id = ? AND key = ?",
        (investigation, key),
    ).fetchone()
    return None if row is None else read_claim(conn, row["claim_id"])


def _asserted_columns(conn: sqlite3.Connection, asserts: Entity | Relation) -> dict[str, object]:
    """The columns that hold what a claim asserts, once a relation is known to be valid."""
    columns: dict[str, object] = {
        "type": asserts.type.value,
        "attributes": _values.to_json(asserts.attributes),
    }
    if isinstance(asserts, Entity):
        return columns | {"asserts": "entity", "value": asserts.value}
    return columns | {"asserts": "relation"} | _claimed_relation_columns(conn, asserts)


def _insert_claim(
    conn: sqlite3.Connection,
    claim: NewClaim,
    origin: _Origin,
    asserted: dict[str, object],
    evidence: Sequence[int],
) -> int:
    """Store the proposed claim with its evidence links and return its row number."""
    columns: dict[str, object] = {
        "status": ClaimStatus.PROPOSED.value,
        "confidence": claim.confidence,
        "rationale": claim.rationale,
        "proposed_at": _values.to_text(_values.now()),
        "originating_investigation_id": origin.investigation,
        "originating_lead_id": origin.lead,
        "notice_pending": int(origin.lead is not None),
        **asserted,
    }
    names = ", ".join(columns)
    placeholders = ", ".join(f":{name}" for name in columns)
    cursor = conn.execute(
        f"INSERT INTO claims ({names}) VALUES ({placeholders})",  # noqa: S608 - names are ours
        columns,
    )
    claim_number = _values.inserted_id(cursor)
    conn.executemany(
        "INSERT INTO claim_evidence (claim_id, evidence_id) VALUES (?, ?)",
        [(claim_number, e) for e in evidence],
    )
    return claim_number


def take_claim_notices(conn: sqlite3.Connection, lead: VanteId) -> list[Claim]:
    lead_number = _values.number(lead, IdKind.LEAD)
    _leads.read_lead(conn, lead_number)  # raises UnknownIdError if there is none
    rows = conn.execute(
        "UPDATE claims SET notice_pending = 0 "
        "WHERE originating_lead_id = ? AND notice_pending = 1 RETURNING id",
        (lead_number,),
    )
    return read_claims(conn, sorted(_values.row_id(row) for row in rows))


def _equivalent_claim(
    conn: sqlite3.Connection,
    asserts: Entity | Relation,
    proposal: _Proposal,
    as_written_now: AsWrittenNow,
) -> Claim | None:
    """Match the assertion and evidence, preferring pending claims among legacy duplicates.

    A pending one is reused. A decided one stands: proposing it again on the same
    evidence must not reopen a rejection or re-ask about a fact.
    """
    # Two namesakes can appear in the same message. Only a retry identifies a soft entity.
    if isinstance(asserts, Entity) and asserts.normalized_key is None:
        return None
    rows = conn.execute(
        """
        SELECT claims.id FROM claims JOIN claim_evidence ON claim_evidence.claim_id = claims.id
        WHERE claim_evidence.evidence_id = ?
        ORDER BY (claims.status = 'proposed') DESC, claims.id
        """,
        (min(proposal.evidence),),
    ).fetchall()
    for row in rows:
        candidate = read_claim(conn, row["id"])
        if _proposal_of(conn, candidate, as_written_now) == proposal:
            return candidate
    return None


def _remember_key(
    conn: sqlite3.Connection, investigation: int, proposal_key: str | None, claim: int
) -> None:
    if proposal_key is not None:
        conn.execute(
            "INSERT INTO claim_proposals (investigation_id, key, claim_id) VALUES (?, ?, ?)",
            (investigation, proposal_key, claim),
        )


def _assertion(conn: sqlite3.Connection, asserts: Entity | Relation) -> tuple[object, ...]:
    """An assertion in comparable form, with entity endpoints followed through redirects."""
    attributes = _values.to_json(asserts.attributes)
    if isinstance(asserts, Entity):
        return ("entity", asserts.type.value, asserts.normalized_key or asserts.value, attributes)
    endpoints = tuple(
        (endpoint.kind, endpoint.number)
        if endpoint.kind is IdKind.CLAIM
        else (IdKind.ENTITY, _entities.resolve(conn, _values.number(endpoint, IdKind.ENTITY)))
        for endpoint in (asserts.source, asserts.target)
    )
    return ("relation", asserts.type.value, endpoints, attributes)


def _proposal_of(
    conn: sqlite3.Connection,
    claim: Claim,
    as_written_now: AsWrittenNow,
) -> _Proposal:
    return _Proposal(
        _assertion(conn, as_written_now(claim.asserts)),
        frozenset(e.number for e in claim.evidence),
    )


def _claimed_relation_columns(conn: sqlite3.Connection, relation: Relation) -> dict[str, object]:
    """Check a claimed relation's endpoints and types; return their columns."""
    columns: dict[str, object] = {}
    types: list[EntityType] = []
    for end, endpoint in (("source", relation.source), ("target", relation.target)):
        if endpoint.kind is IdKind.CLAIM:
            claimed = read_claim(conn, _values.number(endpoint, IdKind.CLAIM))
            if not isinstance(claimed.asserts, Entity):
                raise StoreError(f"{endpoint} claims a relation, not an entity")
            if claimed.status is ClaimStatus.REJECTED:
                raise StoreError(f"{endpoint} was rejected")
            types.append(claimed.asserts.type)
            columns[f"{end}_claim_id"] = endpoint.number
        else:
            stored = _entities.read_entity(conn, _values.number(endpoint, IdKind.ENTITY))
            types.append(stored.type)
            columns[f"{end}_entity_id"] = stored.id.number
    if not is_allowed_relation(relation.type, types[0], types[1], in_claim=True):
        raise StoreError(f"{relation.type} is not allowed from {types[0]} to {types[1]}")
    if relation.type is RelationType.SAME_AS and (
        relation.source == relation.target
        or columns.get("source_entity_id", -1) == columns.get("target_entity_id", -2)
    ):
        raise StoreError(f"{relation.source} and {relation.target} are already one entity")
    return columns
