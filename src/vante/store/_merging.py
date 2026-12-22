"""Merging two entities into one (ADR-0017)."""

import sqlite3
from collections.abc import Sequence

from vante.schema import IdKind, VanteId, normalize_account
from vante.store import _entities, _evidence, _relations, _values


def merge(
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
    first = _entities.resolve(conn, _values.number(one, IdKind.ENTITY))
    second = _entities.resolve(conn, _values.number(other, IdKind.ENTITY))
    survivor, merged = min(first, second), max(first, second)
    if merged != survivor:  # else an earlier merge already made them one
        rows = conn.execute(
            "SELECT id, attributes FROM entities WHERE id IN (?, ?) ORDER BY id",
            (survivor, merged),
        ).fetchall()
        _values.add_attributes(
            conn,
            "entities",
            survivor,
            rows[0]["attributes"],
            _values.from_json(rows[1]["attributes"]),
        )
        for snapshot, values in _entities.attribute_snapshots(conn, merged):
            _entities.store_snapshot(conn, survivor, snapshot, values)
        conn.execute("DELETE FROM attribute_snapshots WHERE entity_id = ?", (merged,))
        _entities.drop_undated_values(conn, survivor)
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
        [(survivor, e) for e in _evidence.require_evidence(conn, evidence)],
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
        existing = _relations.relation_row(conn, row["type"], source, target)
        if existing is None:
            conn.execute(
                "UPDATE relations SET source_id = ?, target_id = ? WHERE id = ?",
                (source, target, row["id"]),
            )
            continue
        _values.add_attributes(
            conn,
            "relations",
            existing["id"],
            existing["attributes"],
            _values.from_json(row["attributes"]),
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
            merge(conn, owners[key], current, _entities.read_entity(conn, current.number).evidence)
        else:
            owners[key] = current
            conn.execute(
                "UPDATE entities SET normalized_key = ? WHERE id = ?", (key, current.number)
            )
