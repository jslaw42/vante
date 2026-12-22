"""Relations between entities, and the neighborhoods they form."""

import sqlite3
from collections import deque
from collections.abc import Collection, Sequence

from pydantic import JsonValue

from vante.redaction import Redactor
from vante.schema import IdKind, RelationType, VanteId, is_allowed_relation
from vante.store import _entities, _evidence, _values
from vante.store.models import (
    Direction,
    Relation,
    StoredRelation,
    StoreError,
    Subgraph,
    UnknownIdError,
)


def read_relation(conn: sqlite3.Connection, row_number: int) -> StoredRelation:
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
        attributes=_values.from_json(row["attributes"]),
        evidence=tuple(VanteId(IdKind.EVIDENCE, r["evidence_id"]) for r in evidence),
    )


def relations_of(conn: sqlite3.Connection, entity_number: int) -> list[StoredRelation]:
    rows = conn.execute(
        "SELECT id FROM relations WHERE :entity IN (source_id, target_id) ORDER BY id",
        {"entity": _entities.resolve(conn, entity_number)},
    ).fetchall()
    return [read_relation(conn, row["id"]) for row in rows]


def neighbors(
    conn: sqlite3.Connection,
    entity_number: int,
    *,
    depth: int = 1,
    direction: Direction = Direction.BOTH,
    relation_types: Collection[RelationType] | None = None,
) -> Subgraph:
    _values.check_positive("depth", depth)
    root_id = _entities.resolve(conn, entity_number)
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
    entities = tuple(_entities.read_entity(conn, n) for n in sorted(distances_by_row))
    root = next(e for e in entities if e.id.number == root_id)
    distances = {VanteId(IdKind.ENTITY, n): d for n, d in sorted(distances_by_row.items())}
    relations = tuple(read_relation(conn, rel_id) for rel_id in sorted(traversed_relations))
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
    return [
        (_values.row_id(r), _values.row_id(r, "source_id"), _values.row_id(r, "target_id"))
        for r in rows
    ]


def relation_number(conn: sqlite3.Connection, relation: Relation | StoredRelation) -> int:
    """The row of the stored relation with this type, source and target."""
    row = conn.execute(
        "SELECT id FROM relations WHERE type = ? AND source_id = ? AND target_id = ?",
        (
            relation.type.value,
            _entities.resolve(conn, _values.number(relation.source, IdKind.ENTITY)),
            _entities.resolve(conn, _values.number(relation.target, IdKind.ENTITY)),
        ),
    ).fetchone()
    if row is None:
        raise UnknownIdError(
            f"no relation {relation.source} -[{relation.type}]-> {relation.target}"
        )
    return _values.row_id(row)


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
    evidence_numbers = _evidence.require_evidence(conn, evidence)
    source = _entities.read_entity(conn, _values.number(relation.source, IdKind.ENTITY))
    target = _entities.read_entity(conn, _values.number(relation.target, IdKind.ENTITY))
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
        prior.update(read_relation(conn, relation_number).evidence)
    conn.executemany(
        "INSERT OR IGNORE INTO relation_evidence (relation_id, evidence_id) VALUES (?, ?)",
        [(relation_number, e) for e in evidence_numbers],
    )
    return read_relation(conn, relation_number)


def _upsert_relation_row(
    conn: sqlite3.Connection,
    relation_type: RelationType,
    source: int,
    target: int,
    attributes: dict[str, JsonValue],
) -> int:
    existing = relation_row(conn, relation_type.value, source, target)
    if existing is not None:
        _values.add_attributes(
            conn, "relations", existing["id"], existing["attributes"], attributes
        )
        return _values.row_id(existing)
    cursor = conn.execute(
        "INSERT INTO relations (type, source_id, target_id, attributes) VALUES (?, ?, ?, ?)",
        (relation_type.value, source, target, _values.to_json(attributes)),
    )
    return _values.inserted_id(cursor)


def relation_row(
    conn: sqlite3.Connection, relation_type: str, source: int, target: int
) -> sqlite3.Row | None:
    row = conn.execute(
        "SELECT id, attributes FROM relations WHERE type = ? AND source_id = ? AND target_id = ?",
        (relation_type, source, target),
    ).fetchone()
    if row is not None and not isinstance(row, sqlite3.Row):  # pragma: no cover
        raise TypeError("the connection's row factory must be sqlite3.Row")
    return row
