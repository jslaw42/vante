"""The append-only audit log."""

import sqlite3
from pathlib import Path

import pytest
from store_support import INVESTIGATION

from vante.schema import IdKind, VanteId
from vante.store import Actor, AuditEntry, Store, StoreError, UnknownIdError


async def test_audit_log_appends_and_reads_entries_oldest_first(store: Store) -> None:
    async with store.write() as tx:
        await tx.add_investigation("other")
        first = await tx.append_audit(
            INVESTIGATION,
            actor=Actor.ANALYST,
            action="investigation_created",
            details={"purpose": "Check perimeter"},
        )
        second = await tx.append_audit(
            INVESTIGATION,
            actor=Actor.AUTO_APPROVE,
            action="policy_changed",
            subject=VanteId(IdKind.LEAD, 1),
            details={"policy": "passive"},
        )
        other_entry = await tx.append_audit(
            "other",
            actor=Actor.SYSTEM,
            action="session_started",
        )

    assert isinstance(first, AuditEntry)
    assert first.investigation == INVESTIGATION
    assert first.actor is Actor.ANALYST
    assert first.action == "investigation_created"
    assert first.subject is None
    assert first.details == {"purpose": "Check perimeter"}
    assert first.recorded_at.tzinfo is not None

    assert second.subject == VanteId(IdKind.LEAD, 1)
    assert second.details == {"policy": "passive"}
    assert second.id > first.id

    assert await store.audit_log(INVESTIGATION) == [first, second]
    assert await store.audit_log(INVESTIGATION, limit=1) == [first]
    assert await store.audit_log("other") == [other_entry]


async def test_audit_log_supports_project_level_entries_without_investigation(
    tmp_path: Path,
) -> None:
    async with await Store.open(tmp_path) as store:
        async with store.write() as tx:
            project_entry = await tx.append_audit(
                None,
                actor=Actor.SYSTEM,
                action="run_directories_removed",
                details={"count": 2, "directories": ["aaa", "bbb"]},
            )
            await tx.add_investigation(INVESTIGATION)
            inv_entry = await tx.append_audit(
                INVESTIGATION,
                actor=Actor.ANALYST,
                action="investigation_created",
            )

        assert project_entry.investigation is None
        assert project_entry.actor is Actor.SYSTEM
        assert project_entry.action == "run_directories_removed"
        assert project_entry.details == {"count": 2, "directories": ["aaa", "bbb"]}
        assert await store.audit_log() == [project_entry, inv_entry]
        assert await store.audit_log(limit=1) == [project_entry]
        assert await store.audit_log(INVESTIGATION) == [inv_entry]


async def test_audit_log_validates_inputs(store: Store) -> None:
    with pytest.raises(UnknownIdError, match="no investigation named 'nope'"):
        await store.audit_log("nope")

    with pytest.raises(ValueError, match="positive integer"):
        await store.audit_log(INVESTIGATION, limit=0)

    with pytest.raises(UnknownIdError, match="no investigation named 'nope'"):
        async with store.write() as tx:
            await tx.append_audit("nope", actor=Actor.ANALYST, action="ping")

    with pytest.raises(ValueError, match="blank"):
        async with store.write() as tx:
            await tx.append_audit(INVESTIGATION, actor=Actor.ANALYST, action="   ")

    with pytest.raises(StoreError, match="finite"):
        async with store.write() as tx:
            await tx.append_audit(
                INVESTIGATION,
                actor=Actor.SYSTEM,
                action="bad_number",
                details={"score": float("nan")},
            )


async def test_audit_log_is_append_only_in_sqlite(tmp_path: Path) -> None:
    async with await Store.open(tmp_path) as store, store.write() as tx:
        await tx.add_investigation(INVESTIGATION)
        entry = await tx.append_audit(
            INVESTIGATION, actor=Actor.ANALYST, action="investigation_created"
        )

    conn = sqlite3.connect(tmp_path / "vante.db")
    try:
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("UPDATE audit_log SET action = 'tampered' WHERE id = ?", (entry.id,))
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("DELETE FROM audit_log WHERE id = ?", (entry.id,))
        conn.execute("PRAGMA recursive_triggers = OFF")
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute(
                """INSERT OR REPLACE INTO audit_log
                   SELECT id, recorded_at, investigation_id, actor, 'tampered', subject_id, details
                   FROM audit_log WHERE id = ?""",
                (entry.id,),
            )
    finally:
        conn.close()
