"""Investigations and their seeds."""

import sqlite3

from vante.redaction import Redactor
from vante.schema import Entity, IdKind, VanteId
from vante.store import _entities, _evidence, _values
from vante.store.artifacts import ArtifactDirectory
from vante.store.models import (
    AnalystInput,
    Investigation,
    SeedAddition,
    StoredEntity,
    StoreError,
    UnknownIdError,
)


def read_investigation(conn: sqlite3.Connection, name: str) -> Investigation:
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


def _investigation_from_row(row: sqlite3.Row) -> Investigation:
    brief_updated = row["brief_updated_at"]
    return Investigation(
        name=row["name"],
        created_at=_values.from_text(row["created_at"]),
        purpose=row["purpose"],
        brief=row["brief"],
        brief_updated_at=None if brief_updated is None else _values.from_text(brief_updated),
    )


def seeds(conn: sqlite3.Connection, investigation: str) -> list[StoredEntity]:
    """An investigation's seeds in the order they were added, each once, following redirects."""
    rows = conn.execute(
        """
        SELECT coalesce(entities.merged_into, entities.id) AS id
        FROM seeds JOIN entities ON entities.id = seeds.entity_id
        WHERE seeds.investigation_id = ? ORDER BY seeds.id
        """,
        (_values.investigation_number(conn, investigation),),
    ).fetchall()
    return _entities.read_entities(conn, list(dict.fromkeys(_values.row_id(row) for row in rows)))


def seed_ids(conn: sqlite3.Connection) -> dict[str, list[VanteId]]:
    """The IDs of every investigation's `seeds`, by its name, oldest investigation first."""
    found: dict[str, dict[VanteId, None]] = {i.name: {} for i in investigations(conn)}
    for row in conn.execute(
        """
        SELECT investigations.name, coalesce(entities.merged_into, entities.id) AS id
        FROM seeds JOIN entities ON entities.id = seeds.entity_id
        JOIN investigations ON investigations.id = seeds.investigation_id
        ORDER BY seeds.id
        """
    ):
        found[row["name"]][VanteId(IdKind.ENTITY, _values.row_id(row))] = None
    return {name: list(ids) for name, ids in found.items()}


def add_investigation(conn: sqlite3.Connection, name: str, *, purpose: str = "") -> Investigation:
    if not name.strip():
        raise ValueError("an investigation name must not be blank")
    created_at = _values.now()
    try:
        conn.execute(
            "INSERT INTO investigations (name, created_at, purpose) VALUES (?, ?, ?)",
            (name, _values.to_text(created_at), purpose),
        )
    except sqlite3.IntegrityError as error:
        raise StoreError(f"an investigation named {name!r} already exists") from error
    return Investigation(name, created_at, purpose=purpose)


def set_brief(conn: sqlite3.Connection, investigation: str, brief: str) -> Investigation:
    """Replace an investigation's rolling brief and record when it was updated."""
    investigation_id = _values.investigation_number(conn, investigation)
    updated_at = _values.now()
    conn.execute(
        "UPDATE investigations SET brief = ?, brief_updated_at = ? WHERE id = ?",
        (brief, _values.to_text(updated_at), investigation_id),
    )
    return read_investigation(conn, investigation)


def add_seed(conn: sqlite3.Connection, investigation: str, entity: VanteId) -> bool:
    """Return whether a new seed association was inserted."""
    investigation_number = _values.investigation_number(conn, investigation)
    entity_number = _entities.resolve(conn, _values.number(entity, IdKind.ENTITY))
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
    investigation_number = _values.investigation_number(conn, investigation)
    if isinstance(seed, VanteId):
        entity_number = _entities.resolve(conn, _values.number(seed, IdKind.ENTITY))
    else:
        known = _entities.known_entity(conn, seed, redactor)
        if known is None:  # a new entity can't be a seed yet
            evidence = _evidence.record_evidence(
                conn, artifacts, AnalystInput(investigation, description), redactor
            )
            stored = _entities.upsert_entity(conn, seed, [evidence], redactor)
            return _insert_seed(conn, investigation_number, stored.id.number)
        entity_number = known
    if _is_seed(conn, investigation_number, entity_number):
        return SeedAddition(_entities.read_entity(conn, entity_number), added=False)
    evidence = _evidence.record_evidence(
        conn, artifacts, AnalystInput(investigation, description), redactor
    )
    conn.execute(
        "INSERT OR IGNORE INTO entity_evidence (entity_id, evidence_id) VALUES (?, ?)",
        (entity_number, evidence.number),
    )
    return _insert_seed(conn, investigation_number, entity_number)


def _insert_seed(conn: sqlite3.Connection, investigation: int, entity: int) -> SeedAddition:
    conn.execute(
        "INSERT INTO seeds (investigation_id, entity_id) VALUES (?, ?)", (investigation, entity)
    )
    return SeedAddition(_entities.read_entity(conn, entity), added=True)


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
