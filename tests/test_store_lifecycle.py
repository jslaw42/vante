import asyncio
import sqlite3
from pathlib import Path

import pytest

from vante.schema import Entity, EntityType
from vante.store import AnalystInput, Store, StoreError, StoreVersionError

INVESTIGATION = "acme"


async def seed(store: Store, value: str) -> None:
    async with store.write() as tx:
        evidence = await tx.record_evidence(AnalystInput(INVESTIGATION, f"seed {value}"))
        await tx.upsert_entity(Entity(type=EntityType.EMAIL, value=value), evidence=evidence)


async def open_project(project: Path) -> Store:
    store = await Store.open(project)
    async with store.write() as tx:
        await tx.add_investigation(INVESTIGATION)
    return store


async def test_the_knowledge_base_persists_in_the_project_directory(tmp_path: Path) -> None:
    async with await open_project(tmp_path) as store:
        await seed(store, "jane@acme.com")

    assert (tmp_path / "vante.db").is_file()
    async with await Store.open(tmp_path) as reopened:
        [jane] = await reopened.find_entities(EntityType.EMAIL, "jane@acme.com")
        assert jane.value == "jane@acme.com"


async def test_a_database_from_a_newer_vante_is_refused(tmp_path: Path) -> None:
    async with await Store.open(tmp_path):
        pass
    # Stand-in for a database a newer vante migrated further than this one knows.
    with sqlite3.connect(tmp_path / "vante.db") as conn:
        conn.execute("PRAGMA user_version = 9999")
    conn.close()

    with pytest.raises(StoreVersionError, match="9999"):
        await Store.open(tmp_path)


async def test_a_store_opens_only_in_an_existing_directory(tmp_path: Path) -> None:
    with pytest.raises(StoreError, match="not a project directory"):
        await Store.open(tmp_path / "missing")


async def test_concurrent_writers_take_turns(tmp_path: Path) -> None:
    values = [f"user{n}@acme.com" for n in range(20)]

    async with await open_project(tmp_path) as store:
        await asyncio.gather(*(seed(store, value) for value in values))

        found = [await store.find_entities(EntityType.EMAIL, value) for value in values]
    assert all(len(entities) == 1 for entities in found)


async def test_reads_see_only_committed_writes(tmp_path: Path) -> None:
    async with await open_project(tmp_path) as store:
        async with store.write() as tx:
            evidence = await tx.record_evidence(AnalystInput(INVESTIGATION, "seed"))
            await tx.upsert_entity(
                Entity(type=EntityType.EMAIL, value="jane@acme.com"), evidence=evidence
            )
            assert await store.find_entities(EntityType.EMAIL, "jane@acme.com") == []

        assert len(await store.find_entities(EntityType.EMAIL, "jane@acme.com")) == 1


async def test_a_write_inside_a_write_is_refused_instead_of_deadlocking(tmp_path: Path) -> None:
    async with await open_project(tmp_path) as store, store.write():
        with pytest.raises(StoreError, match="already in progress"):
            async with store.write():
                pass


async def test_a_task_started_inside_a_write_may_write_once_that_write_has_ended(
    tmp_path: Path,
) -> None:
    async with await open_project(tmp_path) as store:
        outer_done = asyncio.Event()

        async def write_later() -> None:
            await outer_done.wait()
            async with store.write() as tx:
                await tx.add_investigation("later")

        async with store.write():
            task = asyncio.create_task(write_later())
        outer_done.set()
        await task


async def test_a_transaction_is_unusable_after_its_block(tmp_path: Path) -> None:
    async with await open_project(tmp_path) as store:
        async with store.write() as tx:
            pass

        with pytest.raises(StoreError, match="ended"):
            await tx.add_investigation("late")


async def test_a_closed_store_refuses_work(tmp_path: Path) -> None:
    store = await open_project(tmp_path)
    await store.close()

    with pytest.raises(StoreError, match="closed"):
        await store.find_entities(EntityType.EMAIL, "jane@acme.com")
