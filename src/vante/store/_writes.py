"""Write operations. Each runs on the writer's thread inside the caller's transaction."""

import json
import sqlite3
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime

from pydantic import JsonValue, ValidationError

from vante.redaction import Redactor
from vante.schema import (
    Entity,
    EntityRecord,
    EntityType,
    IdKind,
    RelationType,
    Scope,
    VanteId,
    is_allowed_relation,
    normalize_account,
)
from vante.store import _rows
from vante.store.artifacts import ArtifactDirectory
from vante.store.models import (
    CLAIM_CONFIRMED,
    CLAIM_REJECTED,
    Actor,
    AdapterRun,
    AnalystInput,
    AttributeSnapshot,
    AuditEntry,
    Claim,
    ClaimProposal,
    ClaimStatus,
    EvidenceRecord,
    InvalidTransitionError,
    Investigation,
    Lead,
    LeadState,
    MergePreview,
    ProposalOutcome,
    Relation,
    SeedAddition,
    StoredEntity,
    StoredRelation,
    StoreError,
    UnknownIdError,
    UsageRecord,
    is_token_count,
)

_LEAD_PROPOSERS = frozenset({Actor.BLACKBOARD, Actor.LEAD_AGENT, Actor.ANALYST})


def add_investigation(conn: sqlite3.Connection, name: str, *, purpose: str = "") -> Investigation:
    if not name.strip():
        raise ValueError("an investigation name must not be blank")
    created_at = _rows.now()
    try:
        conn.execute(
            "INSERT INTO investigations (name, created_at, purpose) VALUES (?, ?, ?)",
            (name, _rows.to_text(created_at), purpose),
        )
    except sqlite3.IntegrityError as error:
        raise StoreError(f"an investigation named {name!r} already exists") from error
    return Investigation(name, created_at, purpose=purpose)


def set_brief(conn: sqlite3.Connection, investigation: str, brief: str) -> Investigation:
    """Replace an investigation's rolling brief and record when it was updated."""
    investigation_id = _rows.investigation_number(conn, investigation)
    updated_at = _rows.now()
    conn.execute(
        "UPDATE investigations SET brief = ?, brief_updated_at = ? WHERE id = ?",
        (brief, _rows.to_text(updated_at), investigation_id),
    )
    return _rows.investigation(conn, investigation)


def add_seed(conn: sqlite3.Connection, investigation: str, entity: VanteId) -> bool:
    """Return whether a new seed association was inserted."""
    investigation_number = _rows.investigation_number(conn, investigation)
    entity_number = _rows.resolve(conn, _rows.number(entity, IdKind.ENTITY))
    if _is_seed(conn, investigation_number, entity_number):
        return False
    conn.execute(
        "INSERT INTO seeds (investigation_id, entity_id) VALUES (?, ?)",
        (investigation_number, entity_number),
    )
    return True


def seed(
    conn: sqlite3.Connection,
    artifacts: ArtifactDirectory,
    investigation: str,
    seed: Entity | VanteId,
    description: str,
    redactor: Redactor,
) -> SeedAddition:
    """Make `seed` a seed of `investigation` resting on new analyst input, unless it is one.

    Membership is checked through redirects before anything is written, so a repeat,
    even through a merged-away ID, writes nothing. A hard identifier names its existing
    entity; a soft type always names a new one (ADR-0017).
    """
    investigation_number = _rows.investigation_number(conn, investigation)
    if isinstance(seed, VanteId):
        entity_number = _rows.resolve(conn, _rows.number(seed, IdKind.ENTITY))
    else:
        known = _known_entity(conn, seed, redactor)
        if known is None:  # a new entity can't be a seed yet
            evidence = record_evidence(
                conn, artifacts, AnalystInput(investigation, description), redactor
            )
            stored = upsert_entity(conn, seed, [evidence], redactor)
            return _insert_seed(conn, investigation_number, stored.id.number)
        entity_number = known
    if _is_seed(conn, investigation_number, entity_number):
        return SeedAddition(_rows.entity(conn, entity_number), added=False)
    evidence = record_evidence(conn, artifacts, AnalystInput(investigation, description), redactor)
    conn.execute(
        "INSERT OR IGNORE INTO entity_evidence (entity_id, evidence_id) VALUES (?, ?)",
        (entity_number, evidence.number),
    )
    return _insert_seed(conn, investigation_number, entity_number)


def _known_entity(conn: sqlite3.Connection, entity: Entity, redactor: Redactor) -> int | None:
    """The current row of the stored hard identifier `entity` names; a soft type names none."""
    _, normalized = _redacted_identifier(entity, redactor)
    if normalized is None:
        return None
    row = conn.execute(
        "SELECT id FROM entities WHERE type = ? AND normalized_key = ?",
        (entity.type.value, normalized),
    ).fetchone()
    return None if row is None else _rows.resolve(conn, _rows.row_id(row))


def _insert_seed(conn: sqlite3.Connection, investigation: int, entity: int) -> SeedAddition:
    conn.execute(
        "INSERT INTO seeds (investigation_id, entity_id) VALUES (?, ?)", (investigation, entity)
    )
    return SeedAddition(_rows.entity(conn, entity), added=True)


def _is_seed(conn: sqlite3.Connection, investigation: int, entity: int) -> bool:
    """Whether `entity`, a current entity row, is already a seed, perhaps under an old ID."""
    # A merge points every row merged into the merged-away one at the survivor too.
    row = conn.execute(
        """
        SELECT 1 FROM seeds JOIN entities ON entities.id = seeds.entity_id
        WHERE seeds.investigation_id = ? AND coalesce(entities.merged_into, entities.id) = ?
        """,
        (investigation, entity),
    ).fetchone()
    return row is not None


def record_evidence(
    conn: sqlite3.Connection,
    artifacts: ArtifactDirectory,
    record: EvidenceRecord,
    redactor: Redactor,
) -> VanteId:
    investigation = _rows.investigation_number(conn, record.investigation)
    recorded_at = _rows.to_text(_rows.now())
    match record:
        case AdapterRun():
            cursor = _insert_adapter_run(
                conn, artifacts, record, investigation, recorded_at, redactor
            )
        case AnalystInput(description=description):
            if not description.strip():
                raise ValueError("an analyst input's description must not be blank")
            cursor = conn.execute(
                """
                INSERT INTO evidence (kind, investigation_id, recorded_at, description)
                VALUES ('analyst_input', ?, ?, ?)
                """,
                (investigation, recorded_at, redactor.redact_text(description)),
            )
    return VanteId(IdKind.EVIDENCE, _lastrowid(cursor))


def record_analyst_message(
    conn: sqlite3.Connection,
    artifacts: ArtifactDirectory,
    investigation: str,
    key: str,
    text: str,
    redactor: Redactor,
) -> VanteId:
    """Store a chat message as analyst input once per key; return its evidence."""
    if not key.strip():
        raise ValueError("a message key must not be blank")
    record = AnalystInput(investigation, text)
    investigation_number = _rows.investigation_number(conn, investigation)
    row = conn.execute(
        """
        SELECT evidence.id, evidence.description FROM analyst_messages
        JOIN evidence ON evidence.id = analyst_messages.evidence_id
        WHERE analyst_messages.investigation_id = ? AND analyst_messages.key = ?
        """,
        (investigation_number, key),
    ).fetchone()
    if row is not None:
        if row["description"] != redactor.redact_text(text):
            raise StoreError(f"message key {key!r} already stores a different message")
        return VanteId(IdKind.EVIDENCE, row["id"])
    evidence = record_evidence(conn, artifacts, record, redactor)
    conn.execute(
        "INSERT INTO analyst_messages (investigation_id, key, evidence_id) VALUES (?, ?, ?)",
        (investigation_number, key, evidence.number),
    )
    return evidence


def _insert_adapter_run(
    conn: sqlite3.Connection,
    artifacts: ArtifactDirectory,
    run: AdapterRun,
    investigation: int,
    recorded_at: str,
    redactor: Redactor,
) -> sqlite3.Cursor:
    for name in ("adapter", "adapter_version", "contract_version", "command", "egress"):
        if not getattr(run, name).strip():
            raise ValueError(f"an adapter run's {name} must not be blank")
    if run.ended_at < run.started_at:
        raise ValueError("an adapter run can't end before it starts")
    for artifact in run.artifacts:
        artifacts.path(artifact.sha256)  # raises UnknownIdError unless it is stored
    cursor = conn.execute(
        """
        INSERT INTO evidence (
            kind, investigation_id, recorded_at, adapter, adapter_version, contract_version,
            image_digest, command, started_at, ended_at, egress, endpoint, exit_status, outcomes,
            subjects
        )
        VALUES ('adapter_run', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            investigation,
            recorded_at,
            redactor.redact_text(run.adapter),
            redactor.redact_text(run.adapter_version),
            redactor.redact_text(run.contract_version),
            redactor.redact_text(run.image_digest) if run.image_digest is not None else None,
            redactor.redact_text(run.command),
            _rows.to_text(run.started_at),
            _rows.to_text(run.ended_at),
            redactor.redact_text(run.egress),
            redactor.redact_text(run.endpoint) if run.endpoint is not None else None,
            run.exit_status,
            json.dumps([o.model_dump(mode="json") for o in run.outcomes]),
            json.dumps([str(subject) for subject in run.subjects]),
        ),
    )
    try:
        conn.executemany(
            """
            INSERT INTO evidence_artifacts (evidence_id, sha256, media_type, position)
            VALUES (?, ?, ?, ?)
            """,
            [
                (
                    cursor.lastrowid,
                    artifact.sha256,
                    redactor.redact_text(artifact.media_type),
                    position,
                )
                for position, artifact in enumerate(run.artifacts)
            ],
        )
    except sqlite3.IntegrityError as error:
        raise ValueError("an adapter run lists the same artifact twice") from error
    return cursor


def _redacted_identifier(entity: Entity, redactor: Redactor) -> tuple[str, str | None]:
    """Derive the normalized key from the safe display value, never from a transformed secret."""
    value = redactor.redact_text(entity.value)
    normalized = entity.normalized_key
    if value != entity.value:
        try:
            normalized = Entity(type=entity.type, value=value).normalized_key
        except ValidationError:
            raise StoreError(
                f"cannot redact a configured secret in a {entity.type} identifier"
            ) from None
    if normalized is not None and redactor.redact_text(normalized) != normalized:
        raise StoreError("normalized identifier contains a configured secret")
    return value, normalized


def upsert_registry_entity(
    conn: sqlite3.Connection,
    record: EntityRecord,
    evidence: VanteId,
    redactor: Redactor,
    snapshot_attributes: Collection[str] | None = None,
) -> tuple[StoredEntity, tuple[VanteId, ...]]:
    """One authority can link records, but only the analyst can combine existing owners."""
    identifiers = record.normalized_identifiers
    if any(redactor.redact_text(i) != i for i in (*record.identifiers, *identifiers)):
        raise StoreError("registry identifier contains a configured secret")
    matches = conn.execute(
        """
        SELECT DISTINCT e.id, e.attributes FROM registry_identifiers r
        JOIN entities e ON e.id = r.entity_id
        WHERE r.type = ? AND r.identifier IN (SELECT value FROM json_each(?))
        ORDER BY e.id
        """,
        (record.type.value, json.dumps(identifiers)),
    ).fetchall()
    stored = upsert_entity(
        conn,
        record,
        [evidence],
        redactor,
        existing=matches[0] if matches else None,
        snapshot_attributes=snapshot_attributes,
    )
    conn.executemany(
        """INSERT INTO registry_identifiers (type, identifier, entity_id) VALUES (?, ?, ?)
           ON CONFLICT(type, identifier) DO NOTHING""",
        [(record.type.value, i, stored.id.number) for i in identifiers],
    )
    return _rows.entity(conn, stored.id.number), tuple(
        VanteId(IdKind.ENTITY, r["id"]) for r in matches[1:]
    )


def upsert_entity(
    conn: sqlite3.Connection,
    entity: Entity,
    evidence: Sequence[VanteId],
    redactor: Redactor,
    *,
    existing: sqlite3.Row | None = None,
    prior: set[VanteId] | None = None,
    snapshot_attributes: Collection[str] | None = None,
) -> StoredEntity:
    """Insert the entity, or for a known hard identifier attach the evidence to the existing one.

    The unique `(type, normalized_key)` index makes this the automatic merge of
    ADR-0017. The existing entity keeps its display value and its attribute
    values; attributes it doesn't have yet are added. Soft types insert unless
    a registry match is supplied.

    `snapshot_attributes` are the names the adapter behind the evidence owns: their
    values replace its earlier answer as a set, unless that one is newer (ADR-0039).
    An empty collection says it owns none, which empties the earlier answer; `None` says
    nothing about them, as when a claim is confirmed.
    """
    evidence_numbers = _require_evidence(conn, evidence)
    value, normalized = _redacted_identifier(entity, redactor)
    attributes = redactor.redact_attributes(
        {k: v for k, v in entity.attributes.items() if k not in (snapshot_attributes or ())}
    )
    if normalized is not None:
        row = conn.execute(
            "SELECT id, attributes FROM entities WHERE type = ? AND normalized_key = ?",
            (entity.type.value, normalized),
        ).fetchone()
    else:
        row = existing
    if row is None:
        cursor = conn.execute(
            "INSERT INTO entities (type, value, normalized_key, attributes) VALUES (?, ?, ?, ?)",
            (
                entity.type.value,
                value,
                normalized,
                _rows.to_json(attributes),
            ),
        )
        entity_number = _lastrowid(cursor)
    else:
        entity_number = _rows.row_id(row)
        if prior is not None:
            prior.update(_rows.entity(conn, entity_number).evidence)
        _add_attributes(conn, "entities", entity_number, row["attributes"], attributes)
    conn.executemany(
        "INSERT OR IGNORE INTO entity_evidence (entity_id, evidence_id) VALUES (?, ?)",
        [(entity_number, e) for e in evidence_numbers],
    )
    if snapshot_attributes is not None and (
        snapshot_attributes or _rows.snapshots(conn, entity_number)
    ):
        values = {k: v for k, v in entity.attributes.items() if k in snapshot_attributes}
        snapshot = _snapshot_of_run(conn, evidence, snapshot_attributes)
        known = {current.adapter for current, _ in _rows.snapshots(conn, entity_number)}
        # Without names there is only something to say about an earlier snapshot: keeping the
        # empty one stops a late run from before it from bringing the names back.
        if snapshot.names or snapshot.adapter in known:
            _store_snapshot(conn, entity_number, snapshot, redactor.redact_attributes(values))
        _drop_undated_values(conn, entity_number)
    return _rows.entity(conn, entity_number)


def _snapshot_of_run(
    conn: sqlite3.Connection, evidence: Sequence[VanteId], names: Collection[str]
) -> AttributeSnapshot:
    """What a snapshot resting on `evidence`, which must be one adapter run, says of itself."""
    run = _rows.evidence(conn, evidence[0].number).record
    if len(evidence) != 1 or not isinstance(run, AdapterRun):
        raise StoreError("snapshot attributes must rest on exactly one adapter run")
    return AttributeSnapshot(run.adapter, run.started_at, evidence[0], tuple(sorted(names)))


def _store_snapshot(
    conn: sqlite3.Connection,
    entity: int,
    new: AttributeSnapshot,
    values: dict[str, JsonValue],
) -> None:
    """Make `new` the entity's snapshot from its adapter, unless the stored one is newer.

    Two answers from one run, which returned the entity twice or returned two entities
    merged since, are combined; for a name in both, the entity's current value wins.
    """
    for current, current_values in _rows.snapshots(conn, entity):
        if current.adapter != new.adapter:
            continue
        if current.evidence == new.evidence:
            values = values | current_values
        elif current.is_newer_than(new):
            return
    conn.execute(
        """
        INSERT OR REPLACE INTO attribute_snapshots
            (entity_id, adapter, evidence_id, names, attributes)
        VALUES (?, ?, ?, ?, ?)
        """,
        (
            entity,
            new.adapter,
            new.evidence.number,
            json.dumps(new.names, ensure_ascii=False),
            _rows.to_json(values),
        ),
    )


def _drop_undated_values(conn: sqlite3.Connection, entity: int) -> None:
    """Drop ordinary values a snapshot answers for, so that they never show again.

    They come from before the name was a snapshot attribute, or from a merged entity.
    """
    names = {name for snapshot, _ in _rows.snapshots(conn, entity) for name in snapshot.names}
    row = conn.execute("SELECT attributes FROM entities WHERE id = ?", (entity,)).fetchone()
    stored = _rows.from_json(row["attributes"])
    if not stored.keys().isdisjoint(names):
        kept = {k: v for k, v in stored.items() if k not in names}
        conn.execute(
            "UPDATE entities SET attributes = ? WHERE id = ?", (_rows.to_json(kept), entity)
        )


def upsert_relation(
    conn: sqlite3.Connection,
    relation: Relation,
    evidence: Sequence[VanteId],
    redactor: Redactor,
    *,
    prior: set[VanteId] | None = None,
) -> StoredRelation:
    """Insert the relation, or attach the evidence to the stored one with the same identity.

    The pair of entity types must be allowed for the relation type as a fact,
    so `same_as` is always refused here: it only exists inside a claim.
    """
    evidence_numbers = _require_evidence(conn, evidence)
    source = _rows.entity(conn, _rows.number(relation.source, IdKind.ENTITY))
    target = _rows.entity(conn, _rows.number(relation.target, IdKind.ENTITY))
    if relation.type is RelationType.SAME_AS:
        raise StoreError("same_as is only allowed inside a claim, never as a fact")
    if not is_allowed_relation(relation.type, source.type, target.type):
        raise StoreError(
            f"{relation.type} is not allowed from {source.type} {source.id} "
            f"to {target.type} {target.id}"
        )
    attributes = redactor.redact_attributes(relation.attributes)
    relation_number = _upsert_relation_row(
        conn, relation.type, source.id.number, target.id.number, attributes
    )
    if prior is not None:
        prior.update(_rows.relation(conn, relation_number).evidence)
    conn.executemany(
        "INSERT OR IGNORE INTO relation_evidence (relation_id, evidence_id) VALUES (?, ?)",
        [(relation_number, e) for e in evidence_numbers],
    )
    return _rows.relation(conn, relation_number)


def _upsert_relation_row(
    conn: sqlite3.Connection,
    relation_type: RelationType,
    source: int,
    target: int,
    attributes: dict[str, JsonValue],
) -> int:
    existing = _relation_row(conn, relation_type.value, source, target)
    if existing is not None:
        _add_attributes(conn, "relations", existing["id"], existing["attributes"], attributes)
        return _rows.row_id(existing)
    cursor = conn.execute(
        "INSERT INTO relations (type, source_id, target_id, attributes) VALUES (?, ?, ?, ?)",
        (relation_type.value, source, target, _rows.to_json(attributes)),
    )
    return _lastrowid(cursor)


@dataclass(frozen=True, slots=True)
class _Proposal:
    """What makes two proposals the same: an equal assertion on the same evidence."""

    assertion: tuple[object, ...]
    evidence: frozenset[int]


def propose_claim(
    conn: sqlite3.Connection,
    asserts: Entity | Relation,
    investigation: str,
    confidence: float,
    rationale: str,
    evidence: Sequence[VanteId],
    proposal_key: str | None,
    redactor: Redactor,
    originating_lead: VanteId | None,
) -> ClaimProposal:
    """Store a proposed claim. A claimed entity gets no entity row until it is confirmed.

    Proposing again under the same `proposal_key` in the same investigation returns
    the original claim, whatever has been decided since; the key can't stand for
    a different assertion or different evidence.
    """
    originating_investigation_id = _rows.investigation_number(conn, investigation)
    lead_number = None
    if originating_lead is not None:
        lead_number = _rows.number(originating_lead, IdKind.LEAD)
        if _rows.lead(conn, lead_number).investigation != investigation:
            raise StoreError(f"lead {originating_lead} belongs to a different investigation")
    evidence_numbers = _require_evidence(conn, evidence)
    if not 0 <= confidence <= 1:  # also refuses NaN
        raise ValueError(f"a claim's confidence must be from 0 to 1, got {confidence}")
    if not rationale.strip():
        raise ValueError("a claim's rationale must not be blank")
    proposal = _Proposal(_assertion(conn, asserts, redactor), frozenset(evidence_numbers))
    if proposal_key is not None:
        if not proposal_key.strip():
            raise ValueError("a proposal key must not be blank")
        row = conn.execute(
            "SELECT claim_id FROM claim_proposals WHERE investigation_id = ? AND key = ?",
            (originating_investigation_id, proposal_key),
        ).fetchone()
        if row is not None:
            original = _rows.claim(conn, row["claim_id"])
            if _proposal_of(conn, original, redactor) != proposal:
                raise StoreError(
                    f"proposal key {proposal_key!r} already proposed {original.id} "
                    "with a different assertion or evidence"
                )
            return ClaimProposal(original, ProposalOutcome.RETRY)
    redacted_attributes = redactor.redact_attributes(asserts.attributes)
    columns: dict[str, object] = {
        "status": ClaimStatus.PROPOSED.value,
        "confidence": confidence,
        "rationale": redactor.redact_text(rationale),
        "proposed_at": _rows.to_text(_rows.now()),
        "originating_investigation_id": originating_investigation_id,
        "originating_lead_id": lead_number,
        "notice_pending": int(lead_number is not None),
        "type": asserts.type.value,
        "attributes": _rows.to_json(redacted_attributes),
    }
    if isinstance(asserts, Entity):
        redacted_value, _ = _redacted_identifier(asserts, redactor)
        columns |= {"asserts": "entity", "value": redacted_value}
    else:
        # Checked before looking for an equivalent claim: a relation that is no
        # longer valid, say onto a rejected claim, is refused, not matched.
        columns |= {"asserts": "relation"} | _claimed_relation_columns(conn, asserts)
    # Two namesakes can appear in the same message. Only a retry identifies a soft entity.
    soft = isinstance(asserts, Entity) and asserts.normalized_key is None
    equivalent = None if soft else _equivalent_claim(conn, proposal, redactor)
    if equivalent is not None:
        _remember_key(conn, originating_investigation_id, proposal_key, equivalent.id.number)
        return ClaimProposal(equivalent, ProposalOutcome.EQUIVALENT)
    names = ", ".join(columns)
    placeholders = ", ".join(f":{name}" for name in columns)
    cursor = conn.execute(
        f"INSERT INTO claims ({names}) VALUES ({placeholders})",  # noqa: S608 - names are ours
        columns,
    )
    claim_number = _lastrowid(cursor)
    conn.executemany(
        "INSERT INTO claim_evidence (claim_id, evidence_id) VALUES (?, ?)",
        [(claim_number, e) for e in evidence_numbers],
    )
    _remember_key(conn, originating_investigation_id, proposal_key, claim_number)
    return ClaimProposal(_rows.claim(conn, claim_number), ProposalOutcome.NEW)


def take_claim_notices(conn: sqlite3.Connection, lead: VanteId) -> list[Claim]:
    lead_number = _rows.number(lead, IdKind.LEAD)
    _rows.lead(conn, lead_number)  # raises UnknownIdError if there is none
    rows = conn.execute(
        "UPDATE claims SET notice_pending = 0 "
        "WHERE originating_lead_id = ? AND notice_pending = 1 RETURNING id",
        (lead_number,),
    )
    return [_rows.claim(conn, number) for number in sorted(row["id"] for row in rows)]


def _equivalent_claim(
    conn: sqlite3.Connection, proposal: _Proposal, redactor: Redactor
) -> Claim | None:
    """Match the assertion and evidence, preferring pending claims among legacy duplicates.

    A pending one is reused. A decided one stands: proposing it again on the same
    evidence must not reopen a rejection or re-ask about a fact.
    """
    rows = conn.execute(
        """
        SELECT claims.id FROM claims JOIN claim_evidence ON claim_evidence.claim_id = claims.id
        WHERE claim_evidence.evidence_id = ?
        ORDER BY (claims.status = 'proposed') DESC, claims.id
        """,
        (min(proposal.evidence),),
    ).fetchall()
    for row in rows:
        candidate = _rows.claim(conn, row["id"])
        if _proposal_of(conn, candidate, redactor) == proposal:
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


def _assertion(
    conn: sqlite3.Connection, asserts: Entity | Relation, redactor: Redactor
) -> tuple[object, ...]:
    """An assertion as stored, with entity endpoints followed through redirects."""
    attributes = _rows.to_json(redactor.redact_attributes(asserts.attributes))
    if isinstance(asserts, Entity):
        value, normalized = _redacted_identifier(asserts, redactor)
        return ("entity", asserts.type.value, normalized or value, attributes)
    endpoints = tuple(
        (endpoint.kind, endpoint.number)
        if endpoint.kind is IdKind.CLAIM
        else (IdKind.ENTITY, _rows.resolve(conn, _rows.number(endpoint, IdKind.ENTITY)))
        for endpoint in (asserts.source, asserts.target)
    )
    return ("relation", asserts.type.value, endpoints, attributes)


def _proposal_of(conn: sqlite3.Connection, claim: Claim, redactor: Redactor) -> _Proposal:
    return _Proposal(
        _assertion(conn, claim.asserts, redactor),
        frozenset(e.number for e in claim.evidence),
    )


def _claimed_relation_columns(conn: sqlite3.Connection, relation: Relation) -> dict[str, object]:
    """Check a claimed relation's endpoints and types; return their columns."""
    columns: dict[str, object] = {}
    types: list[EntityType] = []
    for end, endpoint in (("source", relation.source), ("target", relation.target)):
        if endpoint.kind is IdKind.CLAIM:
            claimed = _rows.claim(conn, _rows.number(endpoint, IdKind.CLAIM))
            if not isinstance(claimed.asserts, Entity):
                raise StoreError(f"{endpoint} claims a relation, not an entity")
            if claimed.status is ClaimStatus.REJECTED:
                raise StoreError(f"{endpoint} was rejected")
            types.append(claimed.asserts.type)
            columns[f"{end}_claim_id"] = endpoint.number
        else:
            stored = _rows.entity(conn, _rows.number(endpoint, IdKind.ENTITY))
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


def confirm_claim(
    conn: sqlite3.Connection,
    artifacts: ArtifactDirectory,
    claim_id: VanteId,
    investigation: str,
    note: str | None,
    redactor: Redactor,
    merge: MergePreview | None = None,
) -> Claim:
    """Make a proposed claim a fact, resting on its evidence plus the analyst's confirmation.

    A same_as claim merges only against `merge`, the preview the analyst approved, and
    only while it still matches the store.
    """
    claim = _proposed_claim(conn, claim_id)
    _check_merge(conn, claim, merge)
    description = f"confirmed {claim.id}"
    if note is not None and note.strip():
        description += f": {note}"
    confirmation = record_evidence(
        conn, artifacts, AnalystInput(investigation, description), redactor
    )
    evidence = [*claim.evidence, confirmation]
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
    fact: dict[str, int] = {}
    asserts = claim.asserts
    if isinstance(asserts, Entity):
        fact["entity_id"] = upsert_entity(conn, asserts, evidence, redactor, prior=prior).id.number
    else:
        source = _confirmed_endpoint(conn, asserts.source)
        target = _confirmed_endpoint(conn, asserts.target)
        if asserts.type is RelationType.SAME_AS:
            fact["entity_id"] = _merge(conn, source, target, evidence)
        else:
            relation = Relation(asserts.type, source, target, asserts.attributes)
            stored = upsert_relation(conn, relation, evidence, redactor, prior=prior)
            fact["relation_id"] = _rows.relation_number(conn, stored)
    conn.execute(
        """
        UPDATE claims SET status = 'confirmed', decided_at = :decided_at,
            entity_id = :entity_id, relation_id = :relation_id
        WHERE id = :id
        """,
        {
            "decided_at": _rows.to_text(_rows.now()),
            "entity_id": fact.get("entity_id"),
            "relation_id": fact.get("relation_id"),
            "id": claim.id.number,
        },
    )
    decided = _rows.claim(conn, claim.id.number)
    fact_id = decided.fact
    overlap: list[JsonValue] = [str(e) for e in claim.evidence if e in prior]
    if overlap:
        provenance["prior_evidence"] = overlap
    _insert_audit(
        conn,
        _rows.investigation_number(conn, investigation),
        actor=Actor.ANALYST,
        action=CLAIM_CONFIRMED,
        subject=claim.id,
        details={
            "origin": claim.originating_investigation,
            "evidence": str(confirmation),
            **provenance,
            "fact": str(fact_id) if isinstance(fact_id, VanteId) else _relation_text(fact_id),
        },
    )
    return decided


def merge_preview(conn: sqlite3.Connection, claim_id: VanteId) -> MergePreview:
    """What confirming the proposed same_as claim would merge, without writing anything."""
    claim = _proposed_claim(conn, claim_id)
    asserts = claim.asserts
    if not isinstance(asserts, Relation) or asserts.type is not RelationType.SAME_AS:
        raise StoreError(f"{claim.id} is not a same_as claim, so it merges nothing")
    ends = sorted(
        _rows.resolve(conn, _rows.number(_confirmed_endpoint(conn, end), IdKind.ENTITY))
        for end in (asserts.source, asserts.target)
    )
    survivor = _rows.entity(conn, ends[0])
    merged = None if ends[0] == ends[1] else _rows.entity(conn, ends[1])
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
        relations=() if merged is None else tuple(_rows.relations_of(conn, ends[1])),
        survivor_relations=() if merged is None else tuple(_rows.relations_of(conn, ends[0])),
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


def migrate_account_aliases(conn: sqlite3.Connection) -> None:
    """Rekey pre-1.2 Accounts, keeping old citations when aliases now coincide."""
    rows = conn.execute(
        "SELECT id, normalized_key FROM entities WHERE type = 'account' AND merged_into IS NULL "
        "ORDER BY id"
    ).fetchall()
    # Release the old keys before assigning them in age order. The oldest account
    # can be an alias of a younger account that already holds the canonical key.
    conn.execute("UPDATE entities SET normalized_key = NULL WHERE type = 'account'")
    owners: dict[str, VanteId] = {}
    for row in rows:
        key = normalize_account(row["normalized_key"])
        current = VanteId(IdKind.ENTITY, row["id"])
        if key in owners:
            _merge(conn, owners[key], current, _rows.entity(conn, current.number).evidence)
        else:
            owners[key] = current
            conn.execute(
                "UPDATE entities SET normalized_key = ? WHERE id = ?", (key, current.number)
            )


def _merge(
    conn: sqlite3.Connection, one: VanteId, other: VanteId, evidence: Sequence[VanteId]
) -> int:
    """Merge two entities into the older one and return its row number (ADR-0017).

    The survivor keeps its value and its attribute values and gains the other's
    attributes, evidence and relations, plus `evidence` for the merge itself.
    Of each adapter's snapshot attributes the newer set stays, and it replaces ordinary
    values under the same names (ADR-0039).
    A relation that then duplicates one the survivor already has is folded
    into it. The merged-away row stays as a redirect to the survivor.
    """
    first = _rows.resolve(conn, _rows.number(one, IdKind.ENTITY))
    second = _rows.resolve(conn, _rows.number(other, IdKind.ENTITY))
    survivor, merged = min(first, second), max(first, second)
    if merged != survivor:  # else an earlier merge already made them one
        rows = conn.execute(
            "SELECT id, attributes FROM entities WHERE id IN (?, ?) ORDER BY id",
            (survivor, merged),
        ).fetchall()
        _add_attributes(
            conn,
            "entities",
            survivor,
            rows[0]["attributes"],
            _rows.from_json(rows[1]["attributes"]),
        )
        for snapshot, values in _rows.snapshots(conn, merged):
            _store_snapshot(conn, survivor, snapshot, values)
        conn.execute("DELETE FROM attribute_snapshots WHERE entity_id = ?", (merged,))
        _drop_undated_values(conn, survivor)
        conn.execute(
            "UPDATE entities SET merged_into = :survivor "
            "WHERE id = :merged OR merged_into = :merged",
            {"survivor": survivor, "merged": merged},
        )
        _move_links(conn, "entity_evidence", "entity_id", "evidence_id", merged, survivor)
        conn.execute(
            "UPDATE registry_identifiers SET entity_id = ? WHERE entity_id = ?", (survivor, merged)
        )
        _move_relations(conn, merged, survivor)
    conn.executemany(
        "INSERT OR IGNORE INTO entity_evidence (entity_id, evidence_id) VALUES (?, ?)",
        [(survivor, e) for e in _require_evidence(conn, evidence)],
    )
    return survivor


def _move_relations(conn: sqlite3.Connection, merged: int, survivor: int) -> None:
    rows = conn.execute(
        """
        SELECT id, type, source_id, target_id, attributes FROM relations
        WHERE :merged IN (source_id, target_id) ORDER BY id
        """,
        {"merged": merged},
    ).fetchall()
    for row in rows:
        source = survivor if row["source_id"] == merged else row["source_id"]
        target = survivor if row["target_id"] == merged else row["target_id"]
        existing = _relation_row(conn, row["type"], source, target)
        if existing is None:
            conn.execute(
                "UPDATE relations SET source_id = ?, target_id = ? WHERE id = ?",
                (source, target, row["id"]),
            )
            continue
        _add_attributes(
            conn,
            "relations",
            existing["id"],
            existing["attributes"],
            _rows.from_json(row["attributes"]),
        )
        _move_links(
            conn, "relation_evidence", "relation_id", "evidence_id", row["id"], existing["id"]
        )
        conn.execute(
            "UPDATE claims SET relation_id = ? WHERE relation_id = ?", (existing["id"], row["id"])
        )
        conn.execute("DELETE FROM relations WHERE id = ?", (row["id"],))


def _move_links(
    conn: sqlite3.Connection, table: str, owner: str, linked: str, old: int, new: int
) -> None:
    """Re-point the rows of a link table from one owner to another, without duplicates."""
    # The table and column names are ours, never input.
    conn.execute(
        f"INSERT OR IGNORE INTO {table} ({owner}, {linked}) "  # noqa: S608
        f"SELECT ?, {linked} FROM {table} WHERE {owner} = ?",
        (new, old),
    )
    conn.execute(f"DELETE FROM {table} WHERE {owner} = ?", (old,))  # noqa: S608


def _confirmed_endpoint(conn: sqlite3.Connection, endpoint: VanteId) -> VanteId:
    """The entity a claimed relation's endpoint names once its own claim, if any, is confirmed."""
    if endpoint.kind is IdKind.ENTITY:
        return endpoint
    claim = _rows.claim(conn, _rows.number(endpoint, IdKind.CLAIM))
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
    redactor: Redactor,
) -> Claim:
    """Mark a proposed claim rejected and audit it. Its evidence and dependents stay as they are."""
    claim = _proposed_claim(conn, claim_id)
    acting = _rows.investigation_number(conn, investigation)
    conn.execute(
        "UPDATE claims SET status = 'rejected', decided_at = ? WHERE id = ?",
        (_rows.to_text(_rows.now()), claim.id.number),
    )
    details: dict[str, JsonValue] = {"origin": claim.originating_investigation}
    if reason is not None and reason.strip():
        details["reason"] = redactor.redact_text(reason.strip())
    _insert_audit(
        conn, acting, actor=Actor.ANALYST, action=CLAIM_REJECTED, subject=claim.id, details=details
    )
    return _rows.claim(conn, claim.id.number)


def _proposed_claim(conn: sqlite3.Connection, claim_id: VanteId) -> Claim:
    claim = _rows.claim(conn, _rows.number(claim_id, IdKind.CLAIM))
    if claim.status is not ClaimStatus.PROPOSED:
        raise StoreError(f"{claim.id} was already {claim.status}; only a proposed claim can be")
    return claim


def _require_evidence(conn: sqlite3.Connection, evidence: Sequence[VanteId]) -> list[int]:
    """The row numbers of the evidence, in order without repeats. There must be some."""
    if not evidence:
        raise StoreError("knowledge must rest on at least one piece of evidence (ADR-0003)")
    return list(dict.fromkeys(_rows.require_evidence(conn, e) for e in evidence))


def _relation_row(
    conn: sqlite3.Connection, relation_type: str, source: int, target: int
) -> sqlite3.Row | None:
    row = conn.execute(
        "SELECT id, attributes FROM relations WHERE type = ? AND source_id = ? AND target_id = ?",
        (relation_type, source, target),
    ).fetchone()
    if row is not None and not isinstance(row, sqlite3.Row):  # pragma: no cover
        raise TypeError("the connection's row factory must be sqlite3.Row")
    return row


def _add_attributes(
    conn: sqlite3.Connection,
    table: str,
    row_number: int,
    current_json: str,
    new: dict[str, JsonValue],
) -> None:
    """Add the attributes the row doesn't have yet; values it already has win."""
    current = _rows.from_json(current_json)
    merged = {**new, **current}
    if merged != current:
        conn.execute(
            f"UPDATE {table} SET attributes = ? WHERE id = ?",  # noqa: S608 - table is ours
            (_rows.to_json(merged), row_number),
        )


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
    inv_id = _rows.investigation_number(conn, investigation)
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
        dict.fromkeys(_rows.resolve(conn, _rows.number(s, IdKind.ENTITY)) for s in subjects)
    )

    timestamp = _rows.to_text(_rows.now())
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
    lead_number = _lastrowid(cursor)
    conn.executemany(
        "INSERT INTO lead_subjects (lead_id, entity_id, position) VALUES (?, ?, ?)",
        [(lead_number, entity_id, pos) for pos, entity_id in enumerate(subject_numbers)],
    )
    lead_id = VanteId(IdKind.LEAD, lead_number)
    _insert_audit(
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
    return _rows.lead(conn, lead_number)


def add_lead_run(conn: sqlite3.Connection, lead_id: VanteId, evidence_id: VanteId) -> Lead:
    """Link an adapter run's evidence record to the lead that produced it. Idempotent."""
    lead_number = _rows.number(lead_id, IdKind.LEAD)
    lead_row = conn.execute(
        "SELECT investigation_id FROM leads WHERE id = ?", (lead_number,)
    ).fetchone()
    if lead_row is None:
        raise UnknownIdError(f"no lead {lead_id}")
    evidence_number = _rows.number(evidence_id, IdKind.EVIDENCE)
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
    return _rows.lead(conn, lead_number)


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
    lead_number = _rows.number(lead_id, IdKind.LEAD)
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

    timestamp = _rows.to_text(_rows.now())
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

    _insert_audit(
        conn,
        _rows.row_id(row, "investigation_id"),
        actor=actor,
        action=f"lead_{to_state.value}",
        subject=lead_id,
        details=audit_details,
        recorded_at=timestamp,
    )
    return _rows.lead(conn, lead_number)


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
    lead_number = _rows.number(lead_id, IdKind.LEAD)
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
    timestamp = _rows.to_text(_rows.now())
    conn.execute(
        "UPDATE leads SET state = ?, scope = ?, updated_at = ? WHERE id = ?",
        (to_state.value, scope.value, timestamp, lead_number),
    )
    _insert_audit(
        conn,
        _rows.row_id(row, "investigation_id"),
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
    return _rows.lead(conn, lead_number)


def mark_lead_reported(
    conn: sqlite3.Connection, lead_id: VanteId, *, finished_at: datetime | None
) -> Lead:
    """Record when a done or failed lead's report reached the lead agent (ADR-0022)."""
    lead_number = _rows.number(lead_id, IdKind.LEAD)
    row = conn.execute(
        "SELECT state, finished_at FROM leads WHERE id = ?", (lead_number,)
    ).fetchone()
    if row is None:
        raise UnknownIdError(f"no lead {lead_id}")
    # The writer transaction serializes this comparison with the update below.
    if finished_at is not None and row["finished_at"] != _rows.to_text(finished_at):
        return _rows.lead(conn, lead_number)
    state = LeadState(row["state"])
    if state not in (LeadState.DONE, LeadState.FAILED):
        raise StoreError(
            f"only a done or failed lead can be marked reported, got {lead_id} ({state.value})"
        )
    timestamp = _rows.to_text(_rows.now())
    conn.execute(
        "UPDATE leads SET reported_at = ?, updated_at = ? WHERE id = ?",
        (timestamp, timestamp, lead_number),
    )
    return _rows.lead(conn, lead_number)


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
    inv_id = None if investigation is None else _rows.investigation_number(conn, investigation)
    return _insert_audit(
        conn,
        inv_id,
        actor=actor,
        action=action,
        subject=subject,
        details=details,
    )


def _insert_audit(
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
    payload = _rows.to_json(dict(details) if details is not None else {})
    timestamp = _rows.to_text(_rows.now()) if recorded_at is None else recorded_at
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
    return _rows.audit_entry(conn, _lastrowid(cursor))


def record_usage(
    conn: sqlite3.Connection,
    investigation: str,
    *,
    role: str,
    model: str,
    input_tokens: int | None,
    output_tokens: int | None,
    returned_model: str | None = None,
    endpoint: str | None = None,
    lead: VanteId | None = None,
) -> UsageRecord:
    """Record one LLM call's token counts against an investigation and optional lead.

    `model` is the configured model; `returned_model` is the one the provider reported, if
    any, and `endpoint` the provider's normalized ``base_url``. A count of `None` means the
    provider didn't report it (unknown, not zero).
    """
    inv_id = _rows.investigation_number(conn, investigation)
    if not role.strip():
        raise ValueError("a usage record's role must not be blank")
    if not model.strip():
        raise ValueError("a usage record's model must not be blank")
    if returned_model is not None and not returned_model.strip():
        returned_model = None
    for name, count in (("input_tokens", input_tokens), ("output_tokens", output_tokens)):
        if count is None:
            continue
        if not is_token_count(count):
            raise ValueError(f"{name} must be a non-negative integer or None, got {count!r}")
    lead_number: int | None = None
    if lead is not None:
        lead_number = _rows.number(lead, IdKind.LEAD)
        lead_row = conn.execute(
            "SELECT investigation_id FROM leads WHERE id = ?", (lead_number,)
        ).fetchone()
        if lead_row is None:
            raise UnknownIdError(f"no lead {lead}")
        if lead_row["investigation_id"] != inv_id:
            raise StoreError(
                f"lead {lead} belongs to a different investigation than {investigation!r}"
            )
    cursor = conn.execute(
        """
        INSERT INTO usage (
            recorded_at, investigation_id, lead_id, role, model, returned_model, endpoint,
            input_tokens, output_tokens
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            _rows.to_text(_rows.now()),
            inv_id,
            lead_number,
            role,
            model,
            returned_model,
            endpoint,
            input_tokens,
            output_tokens,
        ),
    )
    return _rows.usage_record(conn, _lastrowid(cursor))


def _lastrowid(cursor: sqlite3.Cursor) -> int:
    row_number = cursor.lastrowid
    if row_number is None:  # pragma: no cover - only after a non-INSERT statement
        raise AssertionError("an INSERT returned no row ID")
    return row_number
