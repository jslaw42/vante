"""Relations between entities, and the neighborhoods they form."""

import sqlite3
from collections.abc import Collection, Sequence

from pydantic import JsonValue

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
    return read_relations(conn, [row_number])[0]


def read_relations(conn: sqlite3.Connection, row_numbers: Sequence[int]) -> list[StoredRelation]:
    """The relations in these rows, which must exist, in this order."""
    if not row_numbers:
        return []
    rows = {
        _values.row_id(row): row
        for row in conn.execute(
            """
            SELECT id, type, source_id, target_id, attributes FROM relations
            WHERE id IN (SELECT value FROM json_each(?))
            """,
            (_values.id_list(row_numbers),),
        )
    }
    evidence = _values.linked_evidence(conn, "relation_evidence", "relation_id", rows)
    return [_relation_from_row(rows[n], evidence[n]) for n in row_numbers]


def _relation_from_row(row: sqlite3.Row, evidence: tuple[VanteId, ...]) -> StoredRelation:
    return StoredRelation(
        type=RelationType(row["type"]),
        source=VanteId(IdKind.ENTITY, row["source_id"]),
        target=VanteId(IdKind.ENTITY, row["target_id"]),
        attributes=_values.from_json(row["attributes"]),
        evidence=evidence,
    )


def relations_of(conn: sqlite3.Connection, entity_number: int) -> list[StoredRelation]:
    rows = conn.execute(
        "SELECT id FROM relations WHERE :entity IN (source_id, target_id) ORDER BY id",
        {"entity": _entities.resolve(conn, entity_number)},
    ).fetchall()
    return read_relations(conn, [_values.row_id(row) for row in rows])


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
    frontier = [root_id] if allowed_types is None or allowed_types else []
    distance = 0
    while frontier and distance < depth:
        distance += 1
        reached: list[int] = []
        for rel_id, *ends in _incident_relations(conn, frontier, direction, allowed_types):
            traversed_relations.add(rel_id)
            # One end is in the frontier, so only the other can be new.
            for end in ends:
                if end not in distances_by_row:
                    distances_by_row[end] = distance
                    reached.append(end)
        frontier = reached
    entities = tuple(_entities.read_entities(conn, sorted(distances_by_row)))
    root = next(e for e in entities if e.id.number == root_id)
    distances = {VanteId(IdKind.ENTITY, n): d for n, d in sorted(distances_by_row.items())}
    relations = tuple(read_relations(conn, sorted(traversed_relations)))
    return Subgraph(root=root, entities=entities, distances=distances, relations=relations)


def _incident_relations(
    conn: sqlite3.Connection,
    entity_numbers: Collection[int],
    direction: Direction,
    relation_types: tuple[RelationType, ...] | None,
) -> list[tuple[int, int, int]]:
    """The relations from, to or at any of these entities, as (relation, source, target) rows."""
    entities = _values.id_list(entity_numbers)
    params: list[object] = [entities]
    if direction is Direction.OUT:
        where = "source_id IN (SELECT value FROM json_each(?))"
    elif direction is Direction.IN:
        where = "target_id IN (SELECT value FROM json_each(?))"
    else:
        where = (
            "(source_id IN (SELECT value FROM json_each(?)) "
            "OR target_id IN (SELECT value FROM json_each(?)))"
        )
        params.append(entities)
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


def known_relation(conn: sqlite3.Connection, relation: Relation | StoredRelation) -> int | None:
    """The row of the stored relation with this type, source and target, if there is one."""
    row = conn.execute(
        "SELECT id FROM relations WHERE type = ? AND source_id = ? AND target_id = ?",
        (
            relation.type.value,
            _entities.resolve(conn, _values.number(relation.source, IdKind.ENTITY)),
            _entities.resolve(conn, _values.number(relation.target, IdKind.ENTITY)),
        ),
    ).fetchone()
    return None if row is None else _values.row_id(row)


def relation_number(conn: sqlite3.Connection, relation: Relation | StoredRelation) -> int:
    """`known_relation`, for a relation that must be stored."""
    number = known_relation(conn, relation)
    if number is None:
        raise UnknownIdError(
            f"no relation {relation.source} -[{relation.type}]-> {relation.target}"
        )
    return number


def upsert_relation(
    conn: sqlite3.Connection,
    relation: Relation,
    evidence: Sequence[VanteId],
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
    relation_number = _upsert_relation_row(
        conn, relation.type, source.id.number, target.id.number, relation.attributes
    )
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
