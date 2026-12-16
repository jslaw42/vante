"""Write operations. Each runs on the writer's thread inside the caller's transaction."""

import sqlite3
from collections.abc import Sequence

from pydantic import JsonValue

from vante.schema import Entity, EntityType, IdKind, RelationType, VanteId, is_allowed_relation
from vante.store import _rows
from vante.store.artifacts import ArtifactDirectory
from vante.store.models import (
    AdapterRun,
    AnalystInput,
    Claim,
    ClaimStatus,
    EvidenceRecord,
    Investigation,
    Relation,
    StoredEntity,
    StoredRelation,
    StoreError,
)


def add_investigation(conn: sqlite3.Connection, name: str) -> Investigation:
    if not name.strip():
        raise ValueError("an investigation name must not be blank")
    created_at = _rows.now()
    try:
        conn.execute(
            "INSERT INTO investigations (name, created_at) VALUES (?, ?)",
            (name, _rows.to_text(created_at)),
        )
    except sqlite3.IntegrityError as error:
        raise StoreError(f"an investigation named {name!r} already exists") from error
    return Investigation(name, created_at)


def add_seed(conn: sqlite3.Connection, investigation: str, entity: VanteId) -> None:
    """Link an entity to the investigation it seeds. Linking it again is a no-op."""
    investigation_number = _rows.investigation_number(conn, investigation)
    entity_number = _rows.resolve(conn, _rows.number(entity, IdKind.ENTITY))
    conn.execute(
        "INSERT OR IGNORE INTO seeds (investigation_id, entity_id) VALUES (?, ?)",
        (investigation_number, entity_number),
    )


def record_evidence(
    conn: sqlite3.Connection, artifacts: ArtifactDirectory, record: EvidenceRecord
) -> VanteId:
    investigation = _rows.investigation_number(conn, record.investigation)
    recorded_at = _rows.to_text(_rows.now())
    match record:
        case AdapterRun():
            cursor = _insert_adapter_run(conn, artifacts, record, investigation, recorded_at)
        case AnalystInput(description=description):
            if not description.strip():
                raise ValueError("an analyst input's description must not be blank")
            cursor = conn.execute(
                """
                INSERT INTO evidence (kind, investigation_id, recorded_at, description)
                VALUES ('analyst_input', ?, ?, ?)
                """,
                (investigation, recorded_at, description),
            )
    return VanteId(IdKind.EVIDENCE, _lastrowid(cursor))


def _insert_adapter_run(
    conn: sqlite3.Connection,
    artifacts: ArtifactDirectory,
    run: AdapterRun,
    investigation: int,
    recorded_at: str,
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
            image_digest, command, started_at, ended_at, egress, endpoint, exit_status
        )
        VALUES ('adapter_run', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            investigation,
            recorded_at,
            run.adapter,
            run.adapter_version,
            run.contract_version,
            run.image_digest,
            run.command,
            _rows.to_text(run.started_at),
            _rows.to_text(run.ended_at),
            run.egress,
            run.endpoint,
            run.exit_status,
        ),
    )
    try:
        conn.executemany(
            """
            INSERT INTO evidence_artifacts (evidence_id, sha256, media_type, position)
            VALUES (?, ?, ?, ?)
            """,
            [
                (cursor.lastrowid, artifact.sha256, artifact.media_type, position)
                for position, artifact in enumerate(run.artifacts)
            ],
        )
    except sqlite3.IntegrityError as error:
        raise ValueError("an adapter run lists the same artifact twice") from error
    return cursor


def upsert_entity(
    conn: sqlite3.Connection, entity: Entity, evidence: Sequence[VanteId]
) -> StoredEntity:
    """Insert the entity, or for a known hard identifier attach the evidence to the existing one.

    The unique `(type, normalized_key)` index makes this the automatic merge of
    ADR-0017. The existing entity keeps its display value and its attribute
    values; attributes it doesn't have yet are added. Soft types have no key,
    so they always insert.
    """
    evidence_numbers = _require_evidence(conn, evidence)
    existing = None
    if entity.normalized_key is not None:
        existing = conn.execute(
            "SELECT id, attributes FROM entities WHERE type = ? AND normalized_key = ?",
            (entity.type.value, entity.normalized_key),
        ).fetchone()
    if existing is None:
        cursor = conn.execute(
            "INSERT INTO entities (type, value, normalized_key, attributes) VALUES (?, ?, ?, ?)",
            (
                entity.type.value,
                entity.value,
                entity.normalized_key,
                _rows.to_json(entity.attributes),
            ),
        )
        entity_number = _lastrowid(cursor)
    else:
        entity_number = _rows.row_id(existing)
        _add_attributes(conn, "entities", entity_number, existing["attributes"], entity.attributes)
    conn.executemany(
        "INSERT OR IGNORE INTO entity_evidence (entity_id, evidence_id) VALUES (?, ?)",
        [(entity_number, e) for e in evidence_numbers],
    )
    return _rows.entity(conn, entity_number)


def upsert_relation(
    conn: sqlite3.Connection, relation: Relation, evidence: Sequence[VanteId]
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
    relation_number = _upsert_relation_row(
        conn, relation.type, source.id.number, target.id.number, relation.attributes
    )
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


def propose_claim(
    conn: sqlite3.Connection,
    asserts: Entity | Relation,
    confidence: float,
    rationale: str,
    evidence: Sequence[VanteId],
) -> Claim:
    """Store a proposed claim. A claimed entity gets no entity row until it is confirmed."""
    evidence_numbers = _require_evidence(conn, evidence)
    if not 0 <= confidence <= 1:  # also refuses NaN
        raise ValueError(f"a claim's confidence must be from 0 to 1, got {confidence}")
    if not rationale.strip():
        raise ValueError("a claim's rationale must not be blank")
    columns: dict[str, object] = {
        "status": ClaimStatus.PROPOSED.value,
        "confidence": confidence,
        "rationale": rationale,
        "proposed_at": _rows.to_text(_rows.now()),
        "type": asserts.type.value,
        "attributes": _rows.to_json(asserts.attributes),
    }
    if isinstance(asserts, Entity):
        columns |= {"asserts": "entity", "value": asserts.value}
    else:
        columns |= {"asserts": "relation"} | _claimed_relation_columns(conn, asserts)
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
    return _rows.claim(conn, claim_number)


def _claimed_relation_columns(conn: sqlite3.Connection, relation: Relation) -> dict[str, object]:
    """Check a claimed relation's endpoints and types; return their columns."""
    columns: dict[str, object] = {}
    types: list[EntityType] = []
    for end, endpoint in (("source", relation.source), ("target", relation.target)):
        if endpoint.kind is IdKind.CLAIM:
            claimed = _rows.claim(conn, endpoint.number)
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
) -> Claim:
    """Make a proposed claim a fact, resting on its evidence plus the analyst's confirmation."""
    claim = _proposed_claim(conn, claim_id)
    description = f"confirmed {claim.id}"
    if note is not None and note.strip():
        description += f": {note}"
    confirmation = record_evidence(conn, artifacts, AnalystInput(investigation, description))
    evidence = [*claim.evidence, confirmation]
    fact: dict[str, int] = {}
    asserts = claim.asserts
    if isinstance(asserts, Entity):
        fact["entity_id"] = upsert_entity(conn, asserts, evidence).id.number
    else:
        source = _confirmed_endpoint(conn, asserts.source)
        target = _confirmed_endpoint(conn, asserts.target)
        if asserts.type is RelationType.SAME_AS:
            fact["entity_id"] = _merge(conn, source, target, evidence)
        else:
            relation = Relation(asserts.type, source, target, asserts.attributes)
            stored = upsert_relation(conn, relation, evidence)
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
    return _rows.claim(conn, claim.id.number)


def _merge(
    conn: sqlite3.Connection, one: VanteId, other: VanteId, evidence: Sequence[VanteId]
) -> int:
    """Merge two soft entities into the older one and return its row number (ADR-0017).

    The survivor keeps its value and its attribute values and gains the other's
    attributes, evidence and relations, plus `evidence` for the merge itself.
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
        conn.execute(
            "UPDATE entities SET merged_into = :survivor "
            "WHERE id = :merged OR merged_into = :merged",
            {"survivor": survivor, "merged": merged},
        )
        _move_links(conn, "entity_evidence", "entity_id", "evidence_id", merged, survivor)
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


def reject_claim(conn: sqlite3.Connection, claim_id: VanteId) -> Claim:
    """Mark a proposed claim rejected. Nothing else changes."""
    claim = _proposed_claim(conn, claim_id)
    conn.execute(
        "UPDATE claims SET status = 'rejected', decided_at = ? WHERE id = ?",
        (_rows.to_text(_rows.now()), claim.id.number),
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


def _lastrowid(cursor: sqlite3.Cursor) -> int:
    row_number = cursor.lastrowid
    if row_number is None:  # pragma: no cover - only after a non-INSERT statement
        raise AssertionError("an INSERT returned no row ID")
    return row_number
