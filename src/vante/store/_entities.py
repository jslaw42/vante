"""Entities, their registry identifiers and their attribute snapshots."""

import json
import sqlite3
from collections.abc import Collection, Mapping, Sequence

from pydantic import JsonValue, ValidationError

from vante.redaction import Redactor
from vante.schema import (
    Entity,
    EntityRecord,
    EntityType,
    IdKind,
    SubjectHosts,
    VanteId,
    normalized_key,
)
from vante.store import _evidence, _values
from vante.store.models import (
    AdapterRun,
    AttributeSnapshot,
    StoredEntity,
    StoreError,
    UnknownIdError,
)


def resolve(conn: sqlite3.Connection, row_number: int) -> int:
    """The entity row an entity ID names now: itself, or the entity it was merged into."""
    row = conn.execute(
        "SELECT coalesce(merged_into, id) AS id FROM entities WHERE id = ?", (row_number,)
    ).fetchone()
    if row is None:
        raise UnknownIdError(f"no entity {VanteId(IdKind.ENTITY, row_number)}")
    return _values.row_id(row)


def read_entity(conn: sqlite3.Connection, row_number: int) -> StoredEntity:
    """The entity with this ID, following a redirect left by a merge."""
    return read_entities(conn, [row_number])[0]


def read_entities(conn: sqlite3.Connection, row_numbers: Sequence[int]) -> list[StoredEntity]:
    """The entities with these IDs, in this order, following redirects left by merges."""
    if not row_numbers:
        return []
    rows = {
        _values.row_id(row, "asked_id"): row
        for row in conn.execute(
            """
            SELECT asked.id AS asked_id, e.id, e.type, e.value, e.normalized_key, e.attributes
            FROM entities asked JOIN entities e ON e.id = coalesce(asked.merged_into, asked.id)
            WHERE asked.id IN (SELECT value FROM json_each(?))
            """,
            (_values.id_list(row_numbers),),
        )
    }
    for n in row_numbers:
        if n not in rows:
            raise UnknownIdError(f"no entity {VanteId(IdKind.ENTITY, n)}")
    current = {_values.row_id(row) for row in rows.values()}
    evidence = _values.linked_evidence(conn, "entity_evidence", "entity_id", current)
    snapshots = _attribute_snapshots(conn, current)
    identifiers: dict[int, list[str]] = {n: [] for n in current}
    for row in conn.execute(
        """
        SELECT entity_id, identifier FROM registry_identifiers
        WHERE entity_id IN (SELECT value FROM json_each(?)) ORDER BY entity_id, identifier
        """,
        (_values.id_list(current),),
    ):
        identifiers[_values.row_id(row, "entity_id")].append(row["identifier"])
    entities = {
        _values.row_id(row): _entity_from_row(row, evidence, snapshots, identifiers)
        for row in rows.values()
    }
    return [entities[_values.row_id(rows[n])] for n in row_numbers]


def _entity_from_row(
    row: sqlite3.Row,
    evidence: Mapping[int, tuple[VanteId, ...]],
    snapshots: Mapping[int, list[tuple[AttributeSnapshot, dict[str, JsonValue]]]],
    identifiers: Mapping[int, list[str]],
) -> StoredEntity:
    """The entity of a current row, picking its own from each of the collections by its ID."""
    number = _values.row_id(row)
    observed = snapshots[number]
    attributes = _values.from_json(row["attributes"])
    for snapshot, values in observed:
        # The newest snapshot that names an attribute answers for it, also with no value: a
        # name can have moved here from another adapter in a newer release.
        attributes = {k: v for k, v in attributes.items() if k not in snapshot.names} | values
    return StoredEntity(
        id=VanteId(IdKind.ENTITY, number),
        type=EntityType(row["type"]),
        value=row["value"],
        normalized_key=row["normalized_key"],
        identifiers=tuple(identifiers[number]),
        # Sorted, as they are stored: exports are deterministic.
        attributes=dict(sorted(attributes.items())),
        evidence=evidence[number],
        snapshots=tuple(snapshot for snapshot, _ in observed),
    )


def attribute_snapshots(
    conn: sqlite3.Connection, entity_number: int
) -> list[tuple[AttributeSnapshot, dict[str, JsonValue]]]:
    """Each adapter's attribute snapshot of the entity row with its values, oldest first."""
    return _attribute_snapshots(conn, [entity_number])[entity_number]


def _attribute_snapshots(
    conn: sqlite3.Connection, entity_numbers: Collection[int]
) -> dict[int, list[tuple[AttributeSnapshot, dict[str, JsonValue]]]]:
    """`attribute_snapshots` of each of these entity rows."""
    found: dict[int, list[tuple[AttributeSnapshot, dict[str, JsonValue]]]] = {
        n: [] for n in entity_numbers
    }
    for row in conn.execute(
        """
        SELECT s.entity_id, s.adapter, s.evidence_id, s.names, s.attributes, evidence.started_at
        FROM attribute_snapshots s JOIN evidence ON evidence.id = s.evidence_id
        WHERE s.entity_id IN (SELECT value FROM json_each(?))
        ORDER BY s.entity_id, s.adapter
        """,
        (_values.id_list(entity_numbers),),
    ):
        snapshot = AttributeSnapshot(
            adapter=row["adapter"],
            observed_at=_values.from_text(row["started_at"]),
            evidence=VanteId(IdKind.EVIDENCE, row["evidence_id"]),
            names=tuple(json.loads(row["names"])),
        )
        found[_values.row_id(row, "entity_id")].append(
            (snapshot, _values.from_json(row["attributes"]))
        )
    for observed in found.values():
        observed.sort(key=lambda item: item[0].age_key)
    return found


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
    return read_entities(conn, [_values.row_id(row) for row in rows])


def list_entities(
    conn: sqlite3.Connection,
    *,
    entity_type: EntityType | None = None,
    query: str | None = None,
    investigation: str | None = None,
    limit: int | None = None,
) -> list[StoredEntity]:
    if limit is not None:
        _values.check_positive("limit", limit)
    clauses = ["entities.merged_into IS NULL"]
    params: list[object] = []
    if entity_type is not None:
        clauses.append("entities.type = ?")
        params.append(entity_type.value)
    if investigation is not None:
        inv_id = _values.investigation_number(conn, investigation)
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
            _values.row_id(row)
            for row in rows
            if needle in row["value"].casefold()
            or (row["normalized_key"] is not None and needle in row["normalized_key"].casefold())
        ]
        if limit is not None:
            matched_ids = matched_ids[:limit]
    else:
        matched_ids = [_values.row_id(row) for row in rows]
    return read_entities(conn, matched_ids)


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


def merged_values(conn: sqlite3.Connection) -> dict[VanteId, str]:
    return {
        VanteId(IdKind.ENTITY, row["id"]): row["value"]
        for row in conn.execute("SELECT id, value FROM entities WHERE merged_into IS NOT NULL")
    }


def known_entity(conn: sqlite3.Connection, entity: Entity, redactor: Redactor) -> int | None:
    """The current row of the stored hard identifier `entity` names; a soft type names none."""
    _, normalized = redacted_identifier(entity, redactor)
    if normalized is None:
        return None
    row = conn.execute(
        "SELECT id FROM entities WHERE type = ? AND normalized_key = ?",
        (entity.type.value, normalized),
    ).fetchone()
    return None if row is None else resolve(conn, _values.row_id(row))


def redacted_identifier(entity: Entity, redactor: Redactor) -> tuple[str, str | None]:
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
    return read_entity(conn, stored.id.number), tuple(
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
    evidence_numbers = _evidence.require_evidence(conn, evidence)
    value, normalized = redacted_identifier(entity, redactor)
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
                _values.to_json(attributes),
            ),
        )
        entity_number = _values.inserted_id(cursor)
    else:
        entity_number = _values.row_id(row)
        if prior is not None:
            prior.update(read_entity(conn, entity_number).evidence)
        _values.add_attributes(conn, "entities", entity_number, row["attributes"], attributes)
    conn.executemany(
        "INSERT OR IGNORE INTO entity_evidence (entity_id, evidence_id) VALUES (?, ?)",
        [(entity_number, e) for e in evidence_numbers],
    )
    if snapshot_attributes is not None and (
        snapshot_attributes or attribute_snapshots(conn, entity_number)
    ):
        values = {k: v for k, v in entity.attributes.items() if k in snapshot_attributes}
        snapshot = _snapshot_of_run(conn, evidence, snapshot_attributes)
        known = {current.adapter for current, _ in attribute_snapshots(conn, entity_number)}
        # Without names there is only something to say about an earlier snapshot: keeping the
        # empty one stops a late run from before it from bringing the names back.
        if snapshot.names or snapshot.adapter in known:
            store_snapshot(conn, entity_number, snapshot, redactor.redact_attributes(values))
        drop_undated_values(conn, entity_number)
    return read_entity(conn, entity_number)


def _snapshot_of_run(
    conn: sqlite3.Connection, evidence: Sequence[VanteId], names: Collection[str]
) -> AttributeSnapshot:
    """What a snapshot resting on `evidence`, which must be one adapter run, says of itself."""
    run = _evidence.read_evidence(conn, evidence[0].number).record
    if len(evidence) != 1 or not isinstance(run, AdapterRun):
        raise StoreError("snapshot attributes must rest on exactly one adapter run")
    return AttributeSnapshot(run.adapter, run.started_at, evidence[0], tuple(sorted(names)))


def store_snapshot(
    conn: sqlite3.Connection,
    entity: int,
    new: AttributeSnapshot,
    values: dict[str, JsonValue],
) -> None:
    """Make `new` the entity's snapshot from its adapter, unless the stored one is newer.

    Two answers from one run, which returned the entity twice or returned two entities
    merged since, are combined; for a name in both, the entity's current value wins.
    """
    for current, current_values in attribute_snapshots(conn, entity):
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
            _values.to_json(values),
        ),
    )


def drop_undated_values(conn: sqlite3.Connection, entity: int) -> None:
    """Drop ordinary values a snapshot answers for, so that they never show again.

    They come from before the name was a snapshot attribute, or from a merged entity.
    """
    names = {name for snapshot, _ in attribute_snapshots(conn, entity) for name in snapshot.names}
    row = conn.execute("SELECT attributes FROM entities WHERE id = ?", (entity,)).fetchone()
    stored = _values.from_json(row["attributes"])
    if not stored.keys().isdisjoint(names):
        kept = {k: v for k, v in stored.items() if k not in names}
        conn.execute(
            "UPDATE entities SET attributes = ? WHERE id = ?", (_values.to_json(kept), entity)
        )
