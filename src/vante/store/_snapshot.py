"""Reads that span the store's domains."""

import sqlite3
from collections.abc import Collection

from vante.schema import IdKind, RelationType, VanteId
from vante.store import _claims, _entities, _evidence, _investigations, _relations, _values
from vante.store.models import Evidence, GraphSnapshot, Relation, Snapshot, StoredRelation


def evidence_for(
    conn: sqlite3.Connection, item: VanteId | Relation | StoredRelation
) -> list[Evidence]:
    if isinstance(item, VanteId):
        evidence_ids = _entities.read_entity(conn, _values.number(item, IdKind.ENTITY)).evidence
    else:
        evidence_ids = _relations.read_relation(
            conn, _relations.relation_number(conn, item)
        ).evidence
    return [_evidence.read_evidence(conn, evidence_id.number) for evidence_id in evidence_ids]


def graph_snapshot(
    conn: sqlite3.Connection, *, relation_types: Collection[RelationType] | None = None
) -> GraphSnapshot:
    entity_rows = conn.execute(
        "SELECT id FROM entities WHERE merged_into IS NULL ORDER BY id"
    ).fetchall()
    entities = tuple(_entities.read_entity(conn, _values.row_id(row)) for row in entity_rows)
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
    relations = tuple(_relations.read_relation(conn, _values.row_id(row)) for row in rel_rows)
    return GraphSnapshot(entities=entities, relations=relations)


def snapshot(conn: sqlite3.Connection) -> Snapshot:
    def ids(sql: str) -> list[int]:
        return [row[0] for row in conn.execute(sql).fetchall()]

    names = [investigation.name for investigation in _investigations.investigations(conn)]
    return Snapshot(
        investigations=_investigations.investigations(conn),
        seeds={name: [seed.id for seed in _investigations.seeds(conn, name)] for name in names},
        entities=[
            _entities.read_entity(conn, n)
            for n in ids("SELECT id FROM entities WHERE merged_into IS NULL ORDER BY id")
        ],
        redirects={
            VanteId(IdKind.ENTITY, row["id"]): VanteId(IdKind.ENTITY, row["merged_into"])
            for row in conn.execute(
                "SELECT id, merged_into FROM entities WHERE merged_into IS NOT NULL ORDER BY id"
            )
        },
        relations=[
            _relations.read_relation(conn, n) for n in ids("SELECT id FROM relations ORDER BY id")
        ],
        evidence=[
            _evidence.read_evidence(conn, n) for n in ids("SELECT id FROM evidence ORDER BY id")
        ],
        run_leads={
            VanteId(IdKind.EVIDENCE, row["evidence_id"]): VanteId(IdKind.LEAD, row["lead_id"])
            for row in conn.execute("SELECT evidence_id, lead_id FROM lead_runs")
        },
        claims=[_claims.read_claim(conn, n) for n in ids("SELECT id FROM claims ORDER BY id")],
    )
