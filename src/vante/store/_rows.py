"""Turning vante IDs into row numbers and rows into store values."""

import json
import sqlite3
from collections import deque
from collections.abc import Collection
from datetime import UTC, datetime

from pydantic import JsonValue, TypeAdapter

from vante.schema import (
    Entity,
    EntityType,
    IdKind,
    RelationType,
    Scope,
    SubjectHosts,
    SubjectOutcomeRecord,
    VanteId,
    normalized_key,
)
from vante.store.models import (
    CLAIM_CONFIRMED,
    CLAIM_REJECTED,
    Actor,
    AdapterRun,
    AnalystInput,
    ArtifactRef,
    AttributeSnapshot,
    AuditEntry,
    Claim,
    ClaimStatus,
    Direction,
    Evidence,
    EvidenceKind,
    EvidenceRecord,
    GraphSnapshot,
    Investigation,
    Lead,
    LeadState,
    Relation,
    Snapshot,
    StoredEntity,
    StoredRelation,
    StoreError,
    Subgraph,
    UnknownIdError,
    UsageRecord,
)


def now() -> datetime:
    return datetime.now(UTC)


def to_text(moment: datetime) -> str:
    if moment.tzinfo is None:
        raise ValueError(f"a timestamp must carry a time zone, got {moment!r}")
    return moment.astimezone(UTC).isoformat()


def from_text(text: str) -> datetime:
    return datetime.fromisoformat(text)


def to_json(attributes: dict[str, JsonValue]) -> str:
    try:
        return json.dumps(attributes, sort_keys=True, ensure_ascii=False, allow_nan=False)
    except ValueError:
        # NaN and infinities aren't JSON; storing them would make exports invalid.
        raise StoreError("attribute numbers must be finite (no NaN or infinity)") from None


_ATTRIBUTES: TypeAdapter[dict[str, JsonValue]] = TypeAdapter(dict[str, JsonValue])


def from_json(text: str) -> dict[str, JsonValue]:
    return _ATTRIBUTES.validate_json(text)


def row_id(row: sqlite3.Row, column: str = "id") -> int:
    """An integer ID column of a row, typed."""
    value = row[column]
    if not isinstance(value, int):  # pragma: no cover - the schema makes IDs integers
        raise TypeError(f"column {column} holds {value!r}, not an integer ID")
    return value


_MAX_ROW_NUMBER = 2**63 - 1
"""The largest integer SQLite stores; binding a larger one raises `OverflowError`."""


def number(vante_id: VanteId, kind: IdKind) -> int:
    """The row number behind a vante ID, after checking that it names the right kind.

    Raises `UnknownIdError` for a number too large to be a row's.
    """
    if not isinstance(vante_id, VanteId) or vante_id.kind is not kind:
        raise TypeError(f"expected a vante ID of kind {kind.name.lower()}, got {vante_id!r}")
    if vante_id.number > _MAX_ROW_NUMBER:
        raise UnknownIdError(f"no {kind.name.lower()} {vante_id}")
    return vante_id.number


def investigation_number(conn: sqlite3.Connection, name: str) -> int:
    row = conn.execute("SELECT id FROM investigations WHERE name = ?", (name,)).fetchone()
    if row is None:
        raise UnknownIdError(f"no investigation named {name!r}")
    return row_id(row)


def require_evidence(conn: sqlite3.Connection, evidence: VanteId) -> int:
    row_number = number(evidence, IdKind.EVIDENCE)
    if conn.execute("SELECT 1 FROM evidence WHERE id = ?", (row_number,)).fetchone() is None:
        raise UnknownIdError(f"no evidence {evidence}")
    return row_number


def resolve(conn: sqlite3.Connection, row_number: int) -> int:
    """The entity row an entity ID names now: itself, or the entity it was merged into."""
    row = conn.execute(
        "SELECT coalesce(merged_into, id) AS id FROM entities WHERE id = ?", (row_number,)
    ).fetchone()
    if row is None:
        raise UnknownIdError(f"no entity {VanteId(IdKind.ENTITY, row_number)}")
    return row_id(row)


def snapshots(
    conn: sqlite3.Connection, entity_number: int
) -> list[tuple[AttributeSnapshot, dict[str, JsonValue]]]:
    """Each adapter's attribute snapshot of the entity row with its values, oldest first."""
    rows = conn.execute(
        """
        SELECT s.adapter, s.evidence_id, s.names, s.attributes, evidence.started_at
        FROM snapshot_attributes s JOIN evidence ON evidence.id = s.evidence_id
        WHERE s.entity_id = ?
        """,
        (entity_number,),
    )
    found = [
        (
            AttributeSnapshot(
                adapter=row["adapter"],
                observed_at=from_text(row["started_at"]),
                evidence=VanteId(IdKind.EVIDENCE, row["evidence_id"]),
                names=tuple(json.loads(row["names"])),
            ),
            from_json(row["attributes"]),
        )
        for row in rows
    ]
    return sorted(found, key=lambda item: item[0].age_key)


def entity(conn: sqlite3.Connection, row_number: int) -> StoredEntity:
    """The entity with this ID, following a redirect left by a merge."""
    current = resolve(conn, row_number)
    row = conn.execute(
        "SELECT id, type, value, normalized_key, attributes FROM entities WHERE id = ?",
        (current,),
    ).fetchone()
    evidence = conn.execute(
        "SELECT evidence_id FROM entity_evidence WHERE entity_id = ? ORDER BY evidence_id",
        (current,),
    ).fetchall()
    attributes = from_json(row["attributes"])
    observed = snapshots(conn, current)
    for snapshot, values in observed:
        # The newest snapshot that names an attribute answers for it, also with no value: a
        # name can have moved here from another adapter in a newer release.
        attributes = {k: v for k, v in attributes.items() if k not in snapshot.names} | values
    return StoredEntity(
        id=VanteId(IdKind.ENTITY, row["id"]),
        type=EntityType(row["type"]),
        value=row["value"],
        normalized_key=row["normalized_key"],
        identifiers=tuple(
            r["identifier"]
            for r in conn.execute(
                "SELECT identifier FROM registry_identifiers "
                "WHERE entity_id = ? ORDER BY identifier",
                (current,),
            )
        ),
        # Sorted, as they are stored: exports are deterministic.
        attributes=dict(sorted(attributes.items())),
        evidence=tuple(VanteId(IdKind.EVIDENCE, r["evidence_id"]) for r in evidence),
        snapshots=tuple(snapshot for snapshot, _ in observed),
    )


def evidence(conn: sqlite3.Connection, row_number: int) -> Evidence:
    row = conn.execute(
        """
        SELECT evidence.*, investigations.name AS investigation
        FROM evidence JOIN investigations ON investigations.id = evidence.investigation_id
        WHERE evidence.id = ?
        """,
        (row_number,),
    ).fetchone()
    if row is None:
        raise UnknownIdError(f"no evidence {VanteId(IdKind.EVIDENCE, row_number)}")
    record: EvidenceRecord
    if row["kind"] == "analyst_input":
        record = AnalystInput(row["investigation"], row["description"])
    else:
        artifacts = conn.execute(
            """
            SELECT sha256, media_type FROM evidence_artifacts
            WHERE evidence_id = ? ORDER BY position
            """,
            (row_number,),
        ).fetchall()
        record = AdapterRun(
            investigation=row["investigation"],
            adapter=row["adapter"],
            adapter_version=row["adapter_version"],
            contract_version=row["contract_version"],
            image_digest=row["image_digest"],
            command=row["command"],
            started_at=from_text(row["started_at"]),
            ended_at=from_text(row["ended_at"]),
            egress=row["egress"],
            endpoint=row["endpoint"],
            exit_status=row["exit_status"],
            outcomes=tuple(
                SubjectOutcomeRecord.model_validate(o) for o in json.loads(row["outcomes"])
            ),
            subjects=tuple(VanteId.parse(s) for s in json.loads(row["subjects"])),
            artifacts=tuple(ArtifactRef(a["sha256"], a["media_type"]) for a in artifacts),
        )
    return Evidence(
        id=VanteId(IdKind.EVIDENCE, row["id"]),
        recorded_at=from_text(row["recorded_at"]),
        record=record,
    )


def find_entities(
    conn: sqlite3.Connection, entity_type: EntityType, value: str
) -> list[StoredEntity]:
    key = normalized_key(entity_type, value)
    if key is None:
        rows = conn.execute(
            """
            SELECT DISTINCT coalesce(merged_into, id) AS id FROM entities
            WHERE type = ? AND value = ? ORDER BY 1
            """,
            (entity_type.value, value),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT id FROM entities WHERE type = ? AND normalized_key = ?",
            (entity_type.value, key),
        ).fetchall()
    return [entity(conn, row["id"]) for row in rows]


def _check_positive(name: str, value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} must be a positive integer, got {value!r}")
    return value


def list_entities(
    conn: sqlite3.Connection,
    *,
    entity_type: EntityType | None = None,
    query: str | None = None,
    investigation: str | None = None,
    limit: int | None = None,
) -> list[StoredEntity]:
    if limit is not None:
        _check_positive("limit", limit)
    clauses = ["entities.merged_into IS NULL"]
    params: list[object] = []
    if entity_type is not None:
        clauses.append("entities.type = ?")
        params.append(entity_type.value)
    if investigation is not None:
        inv_id = investigation_number(conn, investigation)
        clauses.append(
            "EXISTS ("
            "SELECT 1 FROM entity_evidence ee "
            "JOIN evidence ev ON ev.id = ee.evidence_id "
            "WHERE ee.entity_id = entities.id AND ev.investigation_id = ?"
            ")"
        )
        params.append(inv_id)
    where = " AND ".join(clauses)
    sql = (
        "SELECT entities.id, entities.value, entities.normalized_key "  # noqa: S608 - fixed clauses
        f"FROM entities WHERE {where} ORDER BY entities.id"
    )
    if query is None and limit is not None:
        sql += " LIMIT ?"
        params.append(limit)
    rows = conn.execute(sql, params).fetchall()
    if query is not None:
        needle = query.casefold()
        matched_ids = [
            row_id(row)
            for row in rows
            if needle in row["value"].casefold()
            or (row["normalized_key"] is not None and needle in row["normalized_key"].casefold())
        ]
        if limit is not None:
            matched_ids = matched_ids[:limit]
    else:
        matched_ids = [row_id(row) for row in rows]
    return [entity(conn, n) for n in matched_ids]


def list_evidence(
    conn: sqlite3.Connection,
    *,
    investigation: str | None = None,
    kind: EvidenceKind | None = None,
    limit: int | None = None,
) -> list[Evidence]:
    if limit is not None:
        _check_positive("limit", limit)
    clauses: list[str] = []
    params: list[object] = []
    if investigation is not None:
        clauses.append("investigation_id = ?")
        params.append(investigation_number(conn, investigation))
    if kind is not None:
        clauses.append("kind = ?")
        params.append(EvidenceKind(kind).value)
    sql = "SELECT id FROM evidence"
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY id"
    if limit is not None:
        sql += " LIMIT ?"
        params.append(limit)
    rows = conn.execute(sql, params).fetchall()
    return [evidence(conn, row_id(row)) for row in rows]


def _investigation_from_row(row: sqlite3.Row) -> Investigation:
    brief_updated = row["brief_updated_at"]
    return Investigation(
        name=row["name"],
        created_at=from_text(row["created_at"]),
        purpose=row["purpose"],
        brief=row["brief"],
        brief_updated_at=None if brief_updated is None else from_text(brief_updated),
    )


def investigation(conn: sqlite3.Connection, name: str) -> Investigation:
    row = conn.execute(
        "SELECT name, created_at, purpose, brief, brief_updated_at "
        "FROM investigations WHERE name = ?",
        (name,),
    ).fetchone()
    if row is None:
        raise UnknownIdError(f"no investigation named {name!r}")
    return _investigation_from_row(row)


def investigations(conn: sqlite3.Connection) -> list[Investigation]:
    return [
        _investigation_from_row(row)
        for row in conn.execute(
            "SELECT name, created_at, purpose, brief, brief_updated_at "
            "FROM investigations ORDER BY id"
        )
    ]


def seeds(conn: sqlite3.Connection, investigation: str) -> list[StoredEntity]:
    """An investigation's seeds in the order they were added, each once, following redirects."""
    rows = conn.execute(
        "SELECT entity_id FROM seeds WHERE investigation_id = ? ORDER BY id",
        (investigation_number(conn, investigation),),
    ).fetchall()
    current = dict.fromkeys(resolve(conn, row_id(row, "entity_id")) for row in rows)
    return [entity(conn, n) for n in current]


def relation(conn: sqlite3.Connection, row_number: int) -> StoredRelation:
    row = conn.execute(
        "SELECT type, source_id, target_id, attributes FROM relations WHERE id = ?",
        (row_number,),
    ).fetchone()
    evidence = conn.execute(
        "SELECT evidence_id FROM relation_evidence WHERE relation_id = ? ORDER BY evidence_id",
        (row_number,),
    ).fetchall()
    return StoredRelation(
        type=RelationType(row["type"]),
        source=VanteId(IdKind.ENTITY, row["source_id"]),
        target=VanteId(IdKind.ENTITY, row["target_id"]),
        attributes=from_json(row["attributes"]),
        evidence=tuple(VanteId(IdKind.EVIDENCE, r["evidence_id"]) for r in evidence),
    )


def relations_of(conn: sqlite3.Connection, entity_number: int) -> list[StoredRelation]:
    rows = conn.execute(
        "SELECT id FROM relations WHERE :entity IN (source_id, target_id) ORDER BY id",
        {"entity": resolve(conn, entity_number)},
    ).fetchall()
    return [relation(conn, row["id"]) for row in rows]


def neighbors(
    conn: sqlite3.Connection,
    entity_number: int,
    *,
    depth: int = 1,
    direction: Direction = Direction.BOTH,
    relation_types: Collection[RelationType] | None = None,
) -> Subgraph:
    _check_positive("depth", depth)
    root_id = resolve(conn, entity_number)
    allowed_types = None if relation_types is None else tuple(dict.fromkeys(relation_types))
    distances_by_row: dict[int, int] = {root_id: 0}
    traversed_relations: set[int] = set()
    if allowed_types is None or allowed_types:
        queue: deque[tuple[int, int]] = deque([(root_id, 0)])
        while queue:
            current, dist = queue.popleft()
            if dist >= depth:
                continue
            for rel_id, source_id, target_id in _incident_relations(
                conn, current, direction, allowed_types
            ):
                traversed_relations.add(rel_id)
                other = target_id if source_id == current else source_id
                if other not in distances_by_row:
                    distances_by_row[other] = dist + 1
                    if dist + 1 < depth:
                        queue.append((other, dist + 1))
    entities = tuple(entity(conn, n) for n in sorted(distances_by_row))
    root = next(e for e in entities if e.id.number == root_id)
    distances = {VanteId(IdKind.ENTITY, n): d for n, d in sorted(distances_by_row.items())}
    relations = tuple(relation(conn, rel_id) for rel_id in sorted(traversed_relations))
    return Subgraph(root=root, entities=entities, distances=distances, relations=relations)


def _incident_relations(
    conn: sqlite3.Connection,
    entity_number: int,
    direction: Direction,
    relation_types: tuple[RelationType, ...] | None,
) -> list[tuple[int, int, int]]:
    params: list[object]
    if direction is Direction.OUT:
        where = "source_id = ?"
        params = [entity_number]
    elif direction is Direction.IN:
        where = "target_id = ?"
        params = [entity_number]
    else:
        where = "(source_id = ? OR target_id = ?)"
        params = [entity_number, entity_number]
    if relation_types is not None:
        placeholders = ", ".join("?" for _ in relation_types)
        where += f" AND type IN ({placeholders})"
        params.extend(t.value for t in relation_types)
    rows = conn.execute(
        f"SELECT id, source_id, target_id FROM relations WHERE {where} ORDER BY id",  # noqa: S608 - fixed structure
        params,
    ).fetchall()
    return [(row_id(r), row_id(r, "source_id"), row_id(r, "target_id")) for r in rows]


def relation_number(conn: sqlite3.Connection, relation: Relation | StoredRelation) -> int:
    """The row of the stored relation with this type, source and target."""
    row = conn.execute(
        "SELECT id FROM relations WHERE type = ? AND source_id = ? AND target_id = ?",
        (
            relation.type.value,
            resolve(conn, number(relation.source, IdKind.ENTITY)),
            resolve(conn, number(relation.target, IdKind.ENTITY)),
        ),
    ).fetchone()
    if row is None:
        raise UnknownIdError(
            f"no relation {relation.source} -[{relation.type}]-> {relation.target}"
        )
    return row_id(row)


def evidence_for(
    conn: sqlite3.Connection, item: VanteId | Relation | StoredRelation
) -> list[Evidence]:
    if isinstance(item, VanteId):
        evidence_ids = entity(conn, number(item, IdKind.ENTITY)).evidence
    else:
        evidence_ids = relation(conn, relation_number(conn, item)).evidence
    return [evidence(conn, evidence_id.number) for evidence_id in evidence_ids]


def proposed_claim(conn: sqlite3.Connection, investigation: str, key: str) -> Claim | None:
    row = conn.execute(
        "SELECT claim_id FROM claim_proposals WHERE investigation_id = ? AND key = ?",
        (investigation_number(conn, investigation), key),
    ).fetchone()
    return None if row is None else claim(conn, row["claim_id"])


def claim(conn: sqlite3.Connection, row_number: int) -> Claim:
    row = conn.execute(
        """
        SELECT claims.*, investigations.name AS originating_investigation
        FROM claims LEFT JOIN investigations
            ON investigations.id = claims.originating_investigation_id
        WHERE claims.id = ?
        """,
        (row_number,),
    ).fetchone()
    if row is None:
        raise UnknownIdError(f"no claim {VanteId(IdKind.CLAIM, row_number)}")
    asserts: Entity | Relation
    if row["asserts"] == "entity":
        asserts = Entity(
            type=EntityType(row["type"]),
            value=row["value"],
            attributes=from_json(row["attributes"]),
        )
    else:
        asserts = Relation(
            type=RelationType(row["type"]),
            source=_endpoint(row["source_entity_id"], row["source_claim_id"]),
            target=_endpoint(row["target_entity_id"], row["target_claim_id"]),
            attributes=from_json(row["attributes"]),
        )
    fact: VanteId | StoredRelation | None = None
    if row["relation_id"] is not None:
        fact = relation(conn, row["relation_id"])
    elif row["entity_id"] is not None:
        fact = VanteId(IdKind.ENTITY, resolve(conn, row["entity_id"]))
    evidence = conn.execute(
        "SELECT evidence_id FROM claim_evidence WHERE claim_id = ? ORDER BY evidence_id",
        (row_number,),
    ).fetchall()
    return Claim(
        id=VanteId(IdKind.CLAIM, row["id"]),
        asserts=asserts,
        confidence=row["confidence"],
        rationale=row["rationale"],
        evidence=tuple(VanteId(IdKind.EVIDENCE, r["evidence_id"]) for r in evidence),
        status=ClaimStatus(row["status"]),
        fact=fact,
        originating_lead=VanteId(IdKind.LEAD, row["originating_lead_id"])
        if row["originating_lead_id"] is not None
        else None,
        originating_investigation=row["originating_investigation"],
        decided_at=None if row["decided_at"] is None else from_text(row["decided_at"]),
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
    return [claim(conn, row["id"]) for row in rows]


def graph_snapshot(
    conn: sqlite3.Connection, *, relation_types: Collection[RelationType] | None = None
) -> GraphSnapshot:
    entity_rows = conn.execute(
        "SELECT id FROM entities WHERE merged_into IS NULL ORDER BY id"
    ).fetchall()
    entities = tuple(entity(conn, row_id(row)) for row in entity_rows)
    if relation_types is None:
        rel_rows = conn.execute("SELECT id FROM relations ORDER BY id").fetchall()
    else:
        allowed = tuple(dict.fromkeys(relation_types))
        if not allowed:
            rel_rows = []
        else:
            placeholders = ", ".join("?" for _ in allowed)
            rel_rows = conn.execute(
                f"SELECT id FROM relations WHERE type IN ({placeholders}) ORDER BY id",  # noqa: S608 - fixed placeholders
                [t.value for t in allowed],
            ).fetchall()
    relations = tuple(relation(conn, row_id(row)) for row in rel_rows)
    return GraphSnapshot(entities=entities, relations=relations)


def _optional_time(text: str | None) -> datetime | None:
    return None if text is None else from_text(text)


def lead(conn: sqlite3.Connection, row_number: int) -> Lead:
    matches = _leads(conn, "leads.id = ?", [row_number])
    if not matches:
        raise UnknownIdError(f"no lead {VanteId(IdKind.LEAD, row_number)}")
    return matches[0]


def _leads(conn: sqlite3.Connection, where: str, params: list[object]) -> list[Lead]:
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
    subjects: dict[int, dict[int, None]] = {row_id(row): {} for row in rows}
    runs: dict[int, list[VanteId]] = {row_id(row): [] for row in rows}
    for item in conn.execute(
        f"""
        SELECT lead_id, coalesce(entities.merged_into, entities.id) AS entity_id
        FROM lead_subjects JOIN leads ON leads.id = lead_id
        JOIN entities ON entities.id = entity_id
        WHERE {where} ORDER BY lead_id, position
        """,  # noqa: S608 - internal predicates, all values bound
        params,
    ):
        subjects[row_id(item, "lead_id")][row_id(item, "entity_id")] = None
    for item in conn.execute(
        f"""
        SELECT lead_id, evidence_id FROM lead_runs JOIN leads ON leads.id = lead_id
        WHERE {where} ORDER BY lead_id, evidence_id
        """,  # noqa: S608 - internal predicates, all values bound
        params,
    ):
        runs[row_id(item, "lead_id")].append(VanteId(IdKind.EVIDENCE, row_id(item, "evidence_id")))
    return [_lead_from_row(row, subjects[row_id(row)], runs[row_id(row)]) for row in rows]


def _lead_from_row(row: sqlite3.Row, subjects: Collection[int], runs: list[VanteId]) -> Lead:
    return Lead(
        id=VanteId(IdKind.LEAD, row_id(row)),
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
        reported_at=_optional_time(row["reported_at"]),
        created_at=from_text(row["created_at"]),
        updated_at=from_text(row["updated_at"]),
        started_at=_optional_time(row["started_at"]),
        finished_at=_optional_time(row["finished_at"]),
    )


def list_leads(
    conn: sqlite3.Connection,
    investigation: str,
    *,
    state: LeadState | Collection[LeadState] | None = None,
) -> list[Lead]:
    inv_id = investigation_number(conn, investigation)
    where = "leads.investigation_id = ?"
    params: list[object] = [inv_id]
    if state is not None:
        wanted = (state,) if isinstance(state, LeadState) else tuple(dict.fromkeys(state))
        if not wanted:
            return []
        placeholders = ", ".join("?" for _ in wanted)
        where += f" AND leads.state IN ({placeholders})"
        params.extend(LeadState(s).value for s in wanted)
    return _leads(conn, where, params)


def subject_hosts(conn: sqlite3.Connection) -> SubjectHosts:
    """Every current Domain and IP in the project, by normalized key (ADR-0033).

    The entities table holds facts and confirmed claims only, so each of them counts.
    """
    rows = conn.execute(
        "SELECT type, normalized_key FROM entities WHERE merged_into IS NULL AND type IN (?, ?)",
        (EntityType.DOMAIN.value, EntityType.IP.value),
    ).fetchall()
    keys = {EntityType.DOMAIN.value: set[str](), EntityType.IP.value: set[str]()}
    for row in rows:
        keys[row["type"]].add(row["normalized_key"])
    return SubjectHosts(
        domains=frozenset(keys[EntityType.DOMAIN.value]),
        ips=frozenset(keys[EntityType.IP.value]),
    )


def lead_subjects_of_specialist(
    conn: sqlite3.Connection, investigation: str, specialist: str
) -> set[VanteId]:
    """Every subject of the investigation's leads for `specialist`, in any state, as the
    entities they are now (a merged-away subject counts as the entity it was merged into)."""
    inv_id = investigation_number(conn, investigation)
    rows = conn.execute(
        """
        SELECT DISTINCT coalesce(entities.merged_into, entities.id) AS id
        FROM lead_subjects JOIN leads ON leads.id = lead_subjects.lead_id
        JOIN entities ON entities.id = lead_subjects.entity_id
        WHERE leads.investigation_id = ? AND leads.specialist = ?
        """,
        (inv_id, specialist),
    ).fetchall()
    return {VanteId(IdKind.ENTITY, row_id(row)) for row in rows}


def new_entities_of_lead(conn: sqlite3.Connection, lead_number: int) -> list[StoredEntity]:
    """Current entities whose first evidence (lowest ID) is a run of the lead, oldest first.

    Every attempt's runs count, so what an interrupted attempt stored first still counts
    when a later attempt finds it again (ADR-0023).
    """
    lead(conn, lead_number)  # raises UnknownIdError if there is none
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
    return [entity(conn, row_id(row)) for row in rows]


def audit_entry(conn: sqlite3.Connection, row_number: int) -> AuditEntry:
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
    return _audit_entry_from_row(row)


def _audit_entry_from_row(row: sqlite3.Row) -> AuditEntry:
    subject_text = row["subject_id"]
    return AuditEntry(
        id=row_id(row),
        recorded_at=from_text(row["recorded_at"]),
        investigation=row["investigation"],
        actor=Actor(row["actor"]),
        action=row["action"],
        subject=None if subject_text is None else VanteId.parse(subject_text),
        details=from_json(row["details"]),
    )


def claim_decision(conn: sqlite3.Connection, claim_id: VanteId) -> AuditEntry | None:
    """The latest audited decision on a claim, or `None` if none was audited."""
    claim(conn, number(claim_id, IdKind.CLAIM))  # raises UnknownIdError if there is none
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
    return None if row is None else _audit_entry_from_row(row)


def audit_log(
    conn: sqlite3.Connection, investigation: str | None = None, *, limit: int | None = None
) -> list[AuditEntry]:
    if limit is not None:
        _check_positive("limit", limit)
    if investigation is None:
        sql = (
            "SELECT audit_log.*, investigations.name AS investigation "
            "FROM audit_log "
            "LEFT JOIN investigations ON investigations.id = audit_log.investigation_id "
            "ORDER BY audit_log.id"
        )
        params: list[object] = []
    else:
        inv_id = investigation_number(conn, investigation)
        sql = "SELECT *, ? AS investigation FROM audit_log WHERE investigation_id = ? ORDER BY id"
        params = [investigation, inv_id]
    if limit is not None:
        sql += " LIMIT ?"
        params.append(limit)
    return [_audit_entry_from_row(row) for row in conn.execute(sql, params)]


def usage_record(conn: sqlite3.Connection, row_number: int) -> UsageRecord:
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
        id=row_id(row),
        recorded_at=from_text(row["recorded_at"]),
        investigation=row["investigation"],
        lead=None if lead_num is None else VanteId(IdKind.LEAD, lead_num),
        role=row["role"],
        model=row["model"],
        returned_model=row["returned_model"],
        endpoint=row["endpoint"],
        input_tokens=row["input_tokens"],
        output_tokens=row["output_tokens"],
    )


def list_usage(
    conn: sqlite3.Connection, investigation: str, *, lead: VanteId | None = None
) -> list[UsageRecord]:
    inv_id = investigation_number(conn, investigation)
    sql = "SELECT *, ? AS investigation FROM usage WHERE investigation_id = ?"
    params: list[object] = [investigation, inv_id]
    if lead is not None:
        lead_num = number(lead, IdKind.LEAD)
        if conn.execute("SELECT 1 FROM leads WHERE id = ?", (lead_num,)).fetchone() is None:
            raise UnknownIdError(f"no lead {lead}")
        sql += " AND lead_id = ?"
        params.append(lead_num)
    return [_usage_record_from_row(row) for row in conn.execute(sql + " ORDER BY id", params)]


def merged_values(conn: sqlite3.Connection) -> dict[VanteId, str]:
    return {
        VanteId(IdKind.ENTITY, row["id"]): row["value"]
        for row in conn.execute("SELECT id, value FROM entities WHERE merged_into IS NOT NULL")
    }


def snapshot(conn: sqlite3.Connection) -> Snapshot:
    def ids(sql: str) -> list[int]:
        return [row[0] for row in conn.execute(sql).fetchall()]

    names = [investigation.name for investigation in investigations(conn)]
    return Snapshot(
        investigations=investigations(conn),
        seeds={name: [seed.id for seed in seeds(conn, name)] for name in names},
        entities=[
            entity(conn, n)
            for n in ids("SELECT id FROM entities WHERE merged_into IS NULL ORDER BY id")
        ],
        redirects={
            VanteId(IdKind.ENTITY, row["id"]): VanteId(IdKind.ENTITY, row["merged_into"])
            for row in conn.execute(
                "SELECT id, merged_into FROM entities WHERE merged_into IS NOT NULL ORDER BY id"
            )
        },
        relations=[relation(conn, n) for n in ids("SELECT id FROM relations ORDER BY id")],
        evidence=[evidence(conn, n) for n in ids("SELECT id FROM evidence ORDER BY id")],
        run_leads={
            VanteId(IdKind.EVIDENCE, row["evidence_id"]): VanteId(IdKind.LEAD, row["lead_id"])
            for row in conn.execute("SELECT evidence_id, lead_id FROM lead_runs")
        },
        claims=[claim(conn, n) for n in ids("SELECT id FROM claims ORDER BY id")],
    )
