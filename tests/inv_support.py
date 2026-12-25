"""Read what `vante inv new` stored, or check that it stored nothing."""

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path

from vante.store import Lead, Store, StoredEntity


def read_store[T](project: Path, read: Callable[[Store], Awaitable[T]]) -> T:
    async def run() -> T:
        async with await Store.open(project) as store:
            return await read(store)

    return asyncio.run(run())


def seeds(project: Path, investigation: str) -> list[StoredEntity]:
    return read_store(project, lambda store: store.seeds(investigation))


def assert_nothing_created(project: Path) -> None:
    snapshot = read_store(project, Store.snapshot)
    assert snapshot.investigations == []
    assert snapshot.entities == []
    assert snapshot.evidence == []
    investigations = project / "investigations"
    assert not investigations.exists() or list(investigations.iterdir()) == []


def leads(project: Path, investigation: str) -> list[Lead]:
    return read_store(project, lambda store: store.list_leads(investigation))
