"""Turning vante IDs into row numbers and rows into store values."""

import json
import sqlite3
from datetime import UTC, datetime

from pydantic import JsonValue, TypeAdapter

from vante.schema import Entity, EntityType, IdKind, RelationType, VanteId, normalized_key
from vante.store.models import (
    AdapterRun,
    AnalystInput,
    ArtifactRef,
    Claim,
    ClaimStatus,
    Evidence,
    EvidenceRecord,
    Investigation,
    Relation,
    Snapshot,
    StoredEntity,
    StoredRelation,
    StoreError,
    UnknownIdError,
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


def number(vante_id: VanteId, kind: IdKind) -> int:
    """The row number behind a vante ID, after checking that it names the right kind."""
    if not isinstance(vante_id, VanteId) or vante_id.kind is not kind:
        raise TypeError(f"expected a vante ID of kind {kind.name.lower()}, got {vante_id!r}")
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
    return StoredEntity(
        id=VanteId(IdKind.ENTITY, row["id"]),
        type=EntityType(row["type"]),
        value=row["value"],
        normalized_key=row["normalized_key"],
        attributes=from_json(row["attributes"]),
        evidence=tuple(VanteId(IdKind.EVIDENCE, r["evidence_id"]) for r in evidence),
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


def investigations(conn: sqlite3.Connection) -> list[Investigation]:
    return [
        Investigation(row["name"], from_text(row["created_at"]))
        for row in conn.execute("SELECT name, created_at FROM investigations ORDER BY id")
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


def claim(conn: sqlite3.Connection, row_number: int) -> Claim:
    row = conn.execute("SELECT * FROM claims WHERE id = ?", (row_number,)).fetchone()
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
    )


def _endpoint(entity_number: int | None, claim_number: int | None) -> VanteId:
    if entity_number is not None:
        return VanteId(IdKind.ENTITY, entity_number)
    if claim_number is None:  # pragma: no cover - a CHECK constraint prevents it
        raise AssertionError("a claimed relation endpoint has neither an entity nor a claim")
    return VanteId(IdKind.CLAIM, claim_number)


def claims(conn: sqlite3.Connection, status: ClaimStatus | None) -> list[Claim]:
    if status is None:
        rows = conn.execute("SELECT id FROM claims ORDER BY id").fetchall()
    else:
        rows = conn.execute(
            "SELECT id FROM claims WHERE status = ? ORDER BY id", (status.value,)
        ).fetchall()
    return [claim(conn, row["id"]) for row in rows]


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
        claims=[claim(conn, n) for n in ids("SELECT id FROM claims ORDER BY id")],
    )
