"""The analyst's decisions on claims: confirming, rejecting and previewing a merge."""

import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass

from pydantic import JsonValue

from vante.schema import Entity, IdKind, RelationType, VanteId, is_allowed_relation
from vante.store import _audit, _claims, _entities, _evidence, _merging, _relations, _values
from vante.store.artifacts import ArtifactDirectory
from vante.store.models import (
    CLAIM_CONFIRMED,
    CLAIM_REJECTED,
    Actor,
    AnalystInput,
    AuditEntry,
    Claim,
    ClaimStatus,
    MergePreview,
    Relation,
    StoredRelation,
    StoreError,
)


def claim_decision(conn: sqlite3.Connection, claim_id: VanteId) -> AuditEntry | None:
    """The latest audited decision on a claim, or `None` if none was audited."""
    # Raises UnknownIdError if there is none.
    _claims.read_claim(conn, _values.number(claim_id, IdKind.CLAIM))
    row = conn.execute(
        """
        SELECT audit_log.*, investigations.name AS investigation
        FROM audit_log
        LEFT JOIN investigations ON investigations.id = audit_log.investigation_id
        WHERE audit_log.subject_id = ? AND audit_log.action IN (?, ?)
        ORDER BY audit_log.id DESC LIMIT 1
        """,
        (str(claim_id), CLAIM_CONFIRMED, CLAIM_REJECTED),
    ).fetchone()
    return None if row is None else _audit.audit_entry_from_row(row)


def new_claim_decisions(
    conn: sqlite3.Connection, investigation: str, after: int
) -> tuple[int, list[AuditEntry]]:
    newest = conn.execute("SELECT id FROM audit_log ORDER BY id DESC LIMIT 1").fetchone()
    rows = conn.execute(
        """
        SELECT audit_log.*, investigations.name AS investigation
        FROM audit_log
        LEFT JOIN investigations ON investigations.id = audit_log.investigation_id
        WHERE audit_log.id > :after AND audit_log.action IN (:confirmed, :rejected)
            AND :investigation IN (
                investigations.name, json_extract(audit_log.details, '$.origin')
            )
        ORDER BY audit_log.id
        """,
        {
            "after": after,
            "confirmed": CLAIM_CONFIRMED,
            "rejected": CLAIM_REJECTED,
            "investigation": investigation,
        },
    )
    decisions = [_audit.audit_entry_from_row(row) for row in rows]
    return (after if newest is None else _values.row_id(newest)), decisions


@dataclass(frozen=True, slots=True, kw_only=True)
class Confirmation:
    """The analyst's decision that a claim is true, made in `investigation`."""

    claim: VanteId
    investigation: str
    note: str | None
    merge: MergePreview | None
    """The merge the analyst approved, which only a same_as claim has."""


def confirm_claim(
    conn: sqlite3.Connection,
    artifacts: ArtifactDirectory,
    confirmation: Confirmation,
    *,
    as_written_now: _claims.AsWrittenNow,
) -> Claim:
    """Make a proposed claim a fact, resting on its evidence plus the analyst's confirmation.

    A same_as claim merges only against the preview the analyst approved, and only while it
    still matches the store.
    """
    merge = confirmation.merge
    claim = _proposed_claim(conn, confirmation.claim)
    _check_merge(conn, claim, merge)
    description = f"confirmed {claim.id}"
    if confirmation.note is not None and confirmation.note.strip():
        description += f": {confirmation.note}"
    confirming = _evidence.record_evidence(
        conn, artifacts, AnalystInput(confirmation.investigation, description)
    )
    evidence = [*claim.evidence, confirming]
    # Evidence links are unique. Preserve which citations already supported the
    # fact before this confirmation so they are not attributed to the claim.
    prior: set[VanteId] = set()
    provenance: dict[str, JsonValue] = {}
    if merge is not None:
        identifiers: dict[str, JsonValue] = {}
        for entity in (merge.survivor, merge.merged):
            if entity is not None:
                prior.update(entity.evidence)
                if entity.identifiers:
                    identifiers[str(entity.id)] = list(entity.identifiers)
        provenance["identifiers"] = identifiers
    fact = _make_fact(conn, as_written_now(claim.asserts), evidence)
    prior.update(fact.prior)
    conn.execute(
        """
        UPDATE claims SET status = 'confirmed', decided_at = :decided_at,
            entity_id = :entity_id, relation_id = :relation_id
        WHERE id = :id
        """,
        {
            "decided_at": _values.to_text(_values.now()),
            "entity_id": fact.entity,
            "relation_id": fact.relation,
            "id": claim.id.number,
        },
    )
    decided = _claims.read_claim(conn, claim.id.number)
    fact_id = decided.fact
    overlap: list[JsonValue] = [str(e) for e in claim.evidence if e in prior]
    if overlap:
        provenance["prior_evidence"] = overlap
    _audit.insert_audit(
        conn,
        _values.investigation_number(conn, confirmation.investigation),
        _audit.AuditEvent(
            actor=Actor.ANALYST,
            action=CLAIM_CONFIRMED,
            subject=claim.id,
            details={
                "origin": claim.originating_investigation,
                "evidence": str(confirming),
                **provenance,
                "fact": str(fact_id) if isinstance(fact_id, VanteId) else _relation_text(fact_id),
            },
        ),
    )
    return decided


@dataclass(frozen=True, slots=True, kw_only=True)
class _Fact:
    """The row a confirmed claim's assertion is stored in, and what it rested on before."""

    entity: int | None = None
    relation: int | None = None
    prior: tuple[VanteId, ...] = ()


def _make_fact(
    conn: sqlite3.Connection, asserts: Entity | Relation, evidence: Sequence[VanteId]
) -> _Fact:
    """Store what a claim asserts as a fact resting on `evidence`."""
    if isinstance(asserts, Entity):
        known = _entities.known_entity(conn, asserts)
        prior = () if known is None else _entities.read_entity(conn, known).evidence
        stored = _entities.upsert_entity(conn, asserts, evidence)
        return _Fact(entity=stored.id.number, prior=prior)
    source = _confirmed_endpoint(conn, asserts.source)
    target = _confirmed_endpoint(conn, asserts.target)
    if asserts.type is RelationType.SAME_AS:
        return _Fact(entity=_merging.merge(conn, source, target, evidence))
    relation = Relation(asserts.type, source, target, asserts.attributes)
    known = _relations.known_relation(conn, relation)
    prior = () if known is None else _relations.read_relation(conn, known).evidence
    number = _relations.relation_number(conn, _relations.upsert_relation(conn, relation, evidence))
    return _Fact(relation=number, prior=prior)


def merge_preview(conn: sqlite3.Connection, claim_id: VanteId) -> MergePreview:
    """What confirming the proposed same_as claim would merge, without writing anything."""
    claim = _proposed_claim(conn, claim_id)
    asserts = claim.asserts
    if not isinstance(asserts, Relation) or asserts.type is not RelationType.SAME_AS:
        raise StoreError(f"{claim.id} is not a same_as claim, so it merges nothing")
    ends = sorted(
        _entities.resolve(conn, _values.number(_confirmed_endpoint(conn, end), IdKind.ENTITY))
        for end in (asserts.source, asserts.target)
    )
    survivor = _entities.read_entity(conn, ends[0])
    merged = None if ends[0] == ends[1] else _entities.read_entity(conn, ends[1])
    if merged is not None and not is_allowed_relation(
        RelationType.SAME_AS, survivor.type, merged.type, in_claim=True
    ):
        raise StoreError(
            f"same_as can't merge {survivor.id} ({survivor.type}) and {merged.id} "
            f"({merged.type}): only two soft entities of one type merge"
        )
    gained = (*(merged.evidence if merged else ()), *claim.evidence)
    return MergePreview(
        claim=claim.id,
        survivor=survivor,
        merged=merged,
        evidence=tuple(e for e in dict.fromkeys(gained) if e not in survivor.evidence),
        relations=() if merged is None else tuple(_relations.relations_of(conn, ends[1])),
        survivor_relations=() if merged is None else tuple(_relations.relations_of(conn, ends[0])),
    )


def _check_merge(conn: sqlite3.Connection, claim: Claim, merge: MergePreview | None) -> None:
    """Refuse a same_as confirmation unless `merge` is its current preview, before any write."""
    if claim.asserts.type is not RelationType.SAME_AS:
        if merge is not None:
            raise StoreError(f"{claim.id} is not a same_as claim, so it merges nothing")
        return
    if merge is None:
        raise StoreError(
            f"confirming {claim.id} merges two entities; pass the merge preview the analyst "
            "approved"
        )
    if merge != merge_preview(conn, claim.id):
        raise StoreError(
            f"the merge {claim.id} asserts changed since it was previewed; "
            "preview it again before confirming"
        )


def _relation_text(relation: StoredRelation | None) -> str | None:
    if relation is None:  # pragma: no cover - a confirmed claim always made a fact
        return None
    return f"{relation.source} {relation.type.value} {relation.target}"


def _confirmed_endpoint(conn: sqlite3.Connection, endpoint: VanteId) -> VanteId:
    """The entity a claimed relation's endpoint names once its own claim, if any, is confirmed."""
    if endpoint.kind is IdKind.ENTITY:
        return endpoint
    claim = _claims.read_claim(conn, _values.number(endpoint, IdKind.CLAIM))
    if claim.status is ClaimStatus.PROPOSED:
        raise StoreError(
            f"the relation's endpoint {endpoint} is a proposed claim; confirm {endpoint} first"
        )
    if not isinstance(claim.fact, VanteId):
        raise StoreError(f"the relation's endpoint {endpoint} was rejected")
    return claim.fact


def reject_claim(
    conn: sqlite3.Connection,
    claim_id: VanteId,
    investigation: str,
    reason: str | None,
) -> Claim:
    """Mark a proposed claim rejected and audit it. Its evidence and dependents stay as they are."""
    claim = _proposed_claim(conn, claim_id)
    acting = _values.investigation_number(conn, investigation)
    conn.execute(
        "UPDATE claims SET status = 'rejected', decided_at = ? WHERE id = ?",
        (_values.to_text(_values.now()), claim.id.number),
    )
    details: dict[str, JsonValue] = {"origin": claim.originating_investigation}
    if reason is not None and reason.strip():
        details["reason"] = reason.strip()
    _audit.insert_audit(
        conn,
        acting,
        _audit.AuditEvent(
            actor=Actor.ANALYST, action=CLAIM_REJECTED, subject=claim.id, details=details
        ),
    )
    return _claims.read_claim(conn, claim.id.number)


def _proposed_claim(conn: sqlite3.Connection, claim_id: VanteId) -> Claim:
    claim = _claims.read_claim(conn, _values.number(claim_id, IdKind.CLAIM))
    if claim.status is not ClaimStatus.PROPOSED:
        raise StoreError(f"{claim.id} was already {claim.status}; only a proposed claim can be")
    return claim
