"""The store's list reads: how many statements they run, and lists too long to bind one by one."""

import sqlite3
from collections.abc import Awaitable, Callable, Sized
from pathlib import Path

import pytest
from store_population import HUB, OTHER_INVESTIGATION, populate
from store_support import INVESTIGATION

from vante.schema import EntityType, VanteId
from vante.store import ClaimStatus, Snapshot, Store, Subgraph

type Read = Callable[[Store, VanteId, VanteId], Awaitable[Sized]]


async def _export(store: Store, hub: VanteId, lead: VanteId) -> Sized:
    return _export_rows(await store.snapshot())


def _export_rows(snapshot: Snapshot) -> Sized:
    return [
        *snapshot.entities,
        *snapshot.relations,
        *snapshot.evidence,
        *snapshot.claims,
        *snapshot.seeds[OTHER_INVESTIGATION],
    ]


async def _graph(store: Store, hub: VanteId, lead: VanteId) -> Sized:
    graph = await store.graph_snapshot()
    return [*graph.entities, *graph.relations]


async def _neighborhood(store: Store, hub: VanteId, lead: VanteId) -> Sized:
    subgraph: Subgraph = await store.neighbors(hub, depth=3)
    return [*subgraph.entities, *subgraph.relations]


async def _new_entities(store: Store, hub: VanteId, lead: VanteId) -> Sized:
    async with store.write() as tx:
        return await tx.new_entities_of_lead(lead)


async def _claim_notices(store: Store, hub: VanteId, lead: VanteId) -> Sized:
    async with store.write() as tx:
        return await tx.take_claim_notices(lead)


READS: dict[str, Read] = {
    "entities": lambda store, hub, lead: store.list_entities(),
    "entities of an investigation": lambda store, hub, lead: store.list_entities(
        entity_type=EntityType.IP, query="10.", investigation=INVESTIGATION, limit=1000
    ),
    "namesakes": lambda store, hub, lead: store.find_entities(HUB.type, HUB.value),
    "seeds": lambda store, hub, lead: store.seeds(INVESTIGATION),
    "evidence": lambda store, hub, lead: store.list_evidence(),
    "evidence of an entity": lambda store, hub, lead: store.evidence_for(hub),
    "relations of an entity": lambda store, hub, lead: store.relations_of(hub),
    "claims": lambda store, hub, lead: store.claims(),
    "confirmed claims": lambda store, hub, lead: store.claims(ClaimStatus.CONFIRMED),
    "neighborhood": _neighborhood,
    "graph": _graph,
    "export": _export,
    "new entities of a lead": _new_entities,
    "claim notices": _claim_notices,
}

SMALL, LARGE = 3, 12


async def _on_each_connection(store: Store, work: Callable[[sqlite3.Connection], object]) -> None:
    for worker in (store._reader, store._writer):
        await worker.run(work)


async def _counted(directory: Path, rounds: int, read: Read) -> tuple[int, int]:
    """How many rows the read returns from a project of this size, and in how many statements."""
    directory.mkdir()
    async with await Store.open(directory) as store:
        async with store.write() as tx:
            await tx.add_investigation(INVESTIGATION)
        hub, lead = await populate(store, rounds)
        statements: list[str] = []
        await _on_each_connection(store, lambda conn: conn.set_trace_callback(statements.append))
        rows = await read(store, hub, lead)
        return len(rows), len(statements)


@pytest.mark.parametrize("name", READS)
async def test_a_list_read_runs_as_many_statements_for_many_rows_as_for_few(
    tmp_path: Path, name: str
) -> None:
    few_rows, for_few = await _counted(tmp_path / "small", SMALL, READS[name])
    many_rows, for_many = await _counted(tmp_path / "large", LARGE, READS[name])

    assert many_rows > few_rows
    assert for_many == for_few


@pytest.mark.parametrize("name", READS)
async def test_a_list_read_takes_more_rows_than_sqlite_takes_variables(
    store: Store, name: str
) -> None:
    hub, lead = await populate(store, LARGE)
    limit = 5
    await _on_each_connection(
        store, lambda conn: conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, limit)
    )

    assert len(await READS[name](store, hub, lead)) > limit
