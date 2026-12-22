"""The store's list reads: how many statements they run, and lists too long to bind one by one."""

import sqlite3
from collections.abc import Awaitable, Callable, Sized
from pathlib import Path

import pytest
from store_population import HUB, OTHER_INVESTIGATION, populate
from store_support import INVESTIGATION

from vante.schema import EntityType, VanteId
from vante.store import (
    AdapterRun,
    ClaimStatus,
    Snapshot,
    Store,
    StoredRelation,
    Subgraph,
)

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


async def test_each_row_of_a_list_gets_its_own_links_in_order(store: Store) -> None:
    await populate(store, SMALL)

    export = await store.snapshot()

    investigations = {
        e.record.command: e.record.investigation
        for e in export.evidence
        if isinstance(e.record, AdapterRun)
    }
    assert investigations == {
        "scanner 0": INVESTIGATION,
        "resolver 0": INVESTIGATION,
        "scanner 1": OTHER_INVESTIGATION,
        "resolver 1": OTHER_INVESTIGATION,
        "scanner 2": INVESTIGATION,
        "resolver 2": INVESTIGATION,
    }
    commands = {e.id: e.record.command for e in export.evidence if isinstance(e.record, AdapterRun)}
    addresses = [e for e in export.entities if e.type is EntityType.IP]
    assert [(e.value, e.attributes, [commands[v] for v in e.evidence]) for e in addresses] == [
        ("10.0.0.0", {"ports": [0], "tags": [0]}, ["scanner 0", "resolver 0"]),
        ("10.0.0.1", {"ports": [1], "tags": [1]}, ["scanner 1", "resolver 1"]),
        ("10.0.0.2", {"ports": [2], "tags": [2]}, ["scanner 2", "resolver 2"]),
    ]
    assert [[s.adapter for s in e.snapshots] for e in addresses] == [["scanner", "resolver"]] * 3
    persons = {e.id: e for e in export.entities if e.value.startswith("Person")}
    assert [(e.value, e.identifiers) for e in persons.values()] == [
        ("Person 0 Ab", ("gb-coh-officer:Ab0", "gb-coh-officer:Cd0")),
        ("Person 1 Ab", ("gb-coh-officer:Ab1", "gb-coh-officer:Cd1")),
        ("Person 2 Ab", ("gb-coh-officer:Ab2", "gb-coh-officer:Cd2")),
    ]
    # Seeded under the IDs merged away.
    assert {name: [persons[e].value for e in ids] for name, ids in export.seeds.items()} == {
        INVESTIGATION: ["Person 0 Ab", "Person 2 Ab"],
        OTHER_INVESTIGATION: ["Person 1 Ab"],
    }
    values = {e.id: e.value for e in export.entities}
    facts = [c.fact for c in export.claims if isinstance(c.fact, StoredRelation)]
    assert [(values[f.source], values[f.target], commands[f.evidence[0]]) for f in facts] == [
        ("Hub", "d0.example", "resolver 0"),
        ("Hub", "d1.example", "resolver 1"),
        ("Hub", "d2.example", "resolver 2"),
    ]
