"""`vante graph`: the confirmed graph, or an entity's neighborhood."""

import asyncio
import json
import sys
from pathlib import Path

import pytest
from cli_support import runner

from vante.cli import app
from vante.inspect import _neighborhood_tree
from vante.schema import Entity, EntityType, IdKind, RelationType, VanteId
from vante.store import (
    AnalystInput,
    Direction,
    NewClaim,
    Relation,
    Store,
    StoredEntity,
    StoredRelation,
    Subgraph,
)

pytestmark = pytest.mark.usefixtures("containers")
"""`inv new` asks the container CLI which specialists can propose: a fake answers."""


def test_graph_on_empty_project_prints_empty_message_and_empty_json(project: Path) -> None:
    human = runner.invoke(app, ["graph"])
    assert human.exit_code == 0, human.output
    assert "No entities in this project." in human.stdout

    as_json = runner.invoke(app, ["graph", "--json"])
    assert as_json.exit_code == 0, as_json.output
    assert json.loads(as_json.stdout) == {"entities": [], "relations": []}


def test_graph_whole_project_groups_relations_shows_isolated_and_excludes_claims(
    project: Path,
) -> None:
    async def seed_graph() -> None:
        async with await Store.open(project) as store, store.write() as tx:
            await tx.add_investigation("acme")
            v1 = await tx.record_evidence(AnalystInput("acme", "seed"))
            d = await tx.upsert_entity(
                Entity(type=EntityType.DOMAIN, value="example.com"), evidence=v1
            )
            ip = await tx.upsert_entity(Entity(type=EntityType.IP, value="192.0.2.1"), evidence=v1)
            lone = await tx.upsert_entity(
                Entity(type=EntityType.PERSON, value="[bold]Unrelated"), evidence=v1
            )
            await tx.upsert_relation(Relation(RelationType.RESOLVES_TO, d.id, ip.id), evidence=v1)
            # Proposed claim must NOT appear in `vante graph` (ADR-0003).
            await tx.propose_claim(
                NewClaim(Relation(RelationType.OWNS, lone.id, d.id), 0.6, "guess", [v1]),
                investigation="acme",
            )

    asyncio.run(seed_graph())

    human = runner.invoke(app, ["graph"])
    assert human.exit_code == 0, human.output
    for token in (
        "e1 (domain) example.com",
        "─[resolves_to]→ e2 (ip) 192.0.2.1 [v1]",
        "Isolated entities",
        "e3 (person) [bold]Unrelated",
    ):
        assert token in human.stdout
    assert "owns" not in human.stdout

    filtered_json = runner.invoke(app, ["graph", "--relation", "alias_of", "--json"])
    assert filtered_json.exit_code == 0, filtered_json.output
    doc = json.loads(filtered_json.stdout)
    assert [e["id"] for e in doc["entities"]] == ["e1", "e2", "e3"]
    assert doc["relations"] == []


def test_graph_neighborhood_supports_depth_direction_relation_and_json(project: Path) -> None:
    async def seed_chain() -> None:
        async with await Store.open(project) as store, store.write() as tx:
            await tx.add_investigation("acme")
            v1 = await tx.record_evidence(AnalystInput("acme", "seed"))
            parent = await tx.upsert_entity(
                Entity(type=EntityType.DOMAIN, value="parent.example"), evidence=v1
            )
            root = await tx.upsert_entity(
                Entity(type=EntityType.DOMAIN, value="root.example"), evidence=v1
            )
            mid = await tx.upsert_entity(
                Entity(type=EntityType.DOMAIN, value="mid.example"), evidence=v1
            )
            leaf = await tx.upsert_entity(
                Entity(type=EntityType.IP, value="192.0.2.9"), evidence=v1
            )
            await tx.upsert_relation(
                Relation(RelationType.ALIAS_OF, parent.id, root.id), evidence=v1
            )
            await tx.upsert_relation(
                Relation(RelationType.NAME_SERVER, root.id, mid.id), evidence=v1
            )
            await tx.upsert_relation(
                Relation(RelationType.RESOLVES_TO, mid.id, leaf.id), evidence=v1
            )

    asyncio.run(seed_chain())

    hop2 = runner.invoke(app, ["graph", "e2", "--depth", "2"])
    assert hop2.exit_code == 0, hop2.output
    for token in (
        "e2 (domain) root.example",
        "←[alias_of]─ e1 (domain) parent.example [v1]",
        "─[name_server]→ e3 (domain) mid.example [v1]",
        "─[resolves_to]→ e4 (ip) 192.0.2.9 [v1]",
    ):
        assert token in hop2.stdout

    out_json = runner.invoke(app, ["graph", "e2", "--depth", "2", "--direction", "out", "--json"])
    assert out_json.exit_code == 0, out_json.output
    doc = json.loads(out_json.stdout)
    assert doc["root"] == "e2"
    assert doc["depth"] == 2
    assert doc["direction"] == "out"
    assert doc["distances"] == {"e2": 0, "e3": 1, "e4": 2}
    assert [e["id"] for e in doc["entities"]] == ["e2", "e3", "e4"]
    assert [(r["type"], r["source"], r["target"]) for r in doc["relations"]] == [
        ("name_server", "e2", "e3"),
        ("resolves_to", "e3", "e4"),
    ]

    rel_filtered = runner.invoke(
        app, ["graph", "e2", "--depth", "2", "--relation", "name_server", "--json"]
    )
    assert rel_filtered.exit_code == 0, rel_filtered.output
    filtered_doc = json.loads(rel_filtered.stdout)
    assert [e["id"] for e in filtered_doc["entities"]] == ["e2", "e3"]
    assert [(r["type"], r["source"], r["target"]) for r in filtered_doc["relations"]] == [
        ("name_server", "e2", "e3")
    ]


def test_graph_handles_cycles_and_merged_entity_redirects(project: Path) -> None:
    async def seed_cycle_and_merge() -> None:
        async with await Store.open(project) as store, store.write() as tx:
            await tx.add_investigation("acme")
            v1 = await tx.record_evidence(AnalystInput("acme", "seed"))
            a = await tx.upsert_entity(
                Entity(type=EntityType.DOMAIN, value="a.example"), evidence=v1
            )
            b = await tx.upsert_entity(
                Entity(type=EntityType.DOMAIN, value="b.example"), evidence=v1
            )
            await tx.upsert_relation(Relation(RelationType.ALIAS_OF, a.id, b.id), evidence=v1)
            await tx.upsert_relation(Relation(RelationType.ALIAS_OF, b.id, a.id), evidence=v1)

            p1 = await tx.upsert_entity(
                Entity(type=EntityType.PERSON, value="Jane Doe"), evidence=v1
            )
            p2 = await tx.upsert_entity(Entity(type=EntityType.PERSON, value="J. Doe"), evidence=v1)
            await tx.upsert_relation(Relation(RelationType.OWNS, p2.id, a.id), evidence=v1)
            merge = await tx.propose_claim(
                NewClaim(Relation(RelationType.SAME_AS, p1.id, p2.id), 0.95, "same person", [v1]),
                investigation="acme",
            )
            await tx.confirm_claim(
                merge.id, investigation="acme", merge=await tx.merge_preview(merge.id)
            )

    asyncio.run(seed_cycle_and_merge())

    cycle = runner.invoke(app, ["graph", "e1", "--depth", "3"])
    assert cycle.exit_code == 0, cycle.output
    assert "(seen)" in cycle.stdout

    redirected = runner.invoke(app, ["graph", "e4"])
    assert redirected.exit_code == 0, redirected.output
    assert "e4 → merged into e3" in redirected.stdout
    assert "e3 (person) Jane Doe" in redirected.stdout

    redirected_json = runner.invoke(app, ["graph", "e4", "--json"])
    assert redirected_json.exit_code == 0, redirected_json.output
    assert json.loads(redirected_json.stdout)["root"] == "e3"


def test_graph_rejects_bad_arguments_and_unknown_entity(project: Path) -> None:
    bad_id = runner.invoke(app, ["graph", "v1"])
    assert bad_id.exit_code == 1
    assert "not an entity ID" in bad_id.stderr

    missing = runner.invoke(app, ["graph", "e999"])
    assert missing.exit_code == 1
    assert "e999" in missing.stderr

    too_large = runner.invoke(app, ["graph", f"e{10**30}"])
    assert too_large.exit_code == 1
    assert too_large.stderr == missing.stderr.replace("e999", f"e{10**30}")

    for args in (
        ["graph", "--depth", "2"],
        ["graph", "--depth", "1"],
        ["graph", "--direction", "both"],
    ):
        rejected = runner.invoke(app, args)
        assert rejected.exit_code == 1
        assert "--depth and --direction require an entity ID" in rejected.stderr


def test_graph_expands_triangle_entity_at_shortest_distance(project: Path) -> None:
    async def seed_triangle() -> None:
        async with await Store.open(project) as store, store.write() as tx:
            await tx.add_investigation("acme")
            v1 = await tx.record_evidence(AnalystInput("acme", "seed"))
            a = await tx.upsert_entity(
                Entity(type=EntityType.DOMAIN, value="a.example"), evidence=v1
            )
            b = await tx.upsert_entity(
                Entity(type=EntityType.DOMAIN, value="b.example"), evidence=v1
            )
            c = await tx.upsert_entity(
                Entity(type=EntityType.DOMAIN, value="c.example"), evidence=v1
            )
            d = await tx.upsert_entity(Entity(type=EntityType.IP, value="192.0.2.55"), evidence=v1)
            # a -> b, a -> c, b -> c (shortcut), c -> d (distance 2 from a)
            await tx.upsert_relation(Relation(RelationType.ALIAS_OF, a.id, b.id), evidence=v1)
            await tx.upsert_relation(Relation(RelationType.NAME_SERVER, a.id, c.id), evidence=v1)
            await tx.upsert_relation(Relation(RelationType.ALIAS_OF, b.id, c.id), evidence=v1)
            await tx.upsert_relation(Relation(RelationType.RESOLVES_TO, c.id, d.id), evidence=v1)

    asyncio.run(seed_triangle())

    result = runner.invoke(app, ["graph", "e1", "--depth", "2", "--direction", "out"])
    assert result.exit_code == 0, result.output
    # b -> c is marked (seen) while c expands at distance 1 to reveal c -> d.
    assert "─[alias_of]→ e3 (domain) c.example [v1] (seen)" in result.stdout
    assert "─[resolves_to]→ e4 (ip) 192.0.2.55 [v1]" in result.stdout


def test_graph_renders_self_loop_for_both_in_and_out_directions(project: Path) -> None:
    async def seed_self_loop() -> None:
        async with await Store.open(project) as store, store.write() as tx:
            await tx.add_investigation("acme")
            v1 = await tx.record_evidence(AnalystInput("acme", "seed"))
            ns = await tx.upsert_entity(
                Entity(type=EntityType.DOMAIN, value="ns1.example"), evidence=v1
            )
            await tx.upsert_relation(Relation(RelationType.NAME_SERVER, ns.id, ns.id), evidence=v1)

    asyncio.run(seed_self_loop())

    incoming = runner.invoke(app, ["graph", "e1", "--direction", "in"])
    assert incoming.exit_code == 0, incoming.output
    assert "←[name_server]─ e1 (domain) ns1.example [v1] (seen)" in incoming.stdout

    outgoing = runner.invoke(app, ["graph", "e1", "--direction", "out"])
    assert outgoing.exit_code == 0, outgoing.output
    assert "─[name_server]→ e1 (domain) ns1.example [v1] (seen)" in outgoing.stdout


def test_graph_marks_diamond_entity_at_depth_cutoff_as_seen(project: Path) -> None:
    async def seed_diamond() -> None:
        async with await Store.open(project) as store, store.write() as tx:
            await tx.add_investigation("acme")
            v1 = await tx.record_evidence(AnalystInput("acme", "seed"))
            a = await tx.upsert_entity(
                Entity(type=EntityType.DOMAIN, value="a.example"), evidence=v1
            )
            b = await tx.upsert_entity(
                Entity(type=EntityType.DOMAIN, value="b.example"), evidence=v1
            )
            c = await tx.upsert_entity(
                Entity(type=EntityType.DOMAIN, value="c.example"), evidence=v1
            )
            d = await tx.upsert_entity(Entity(type=EntityType.IP, value="192.0.2.88"), evidence=v1)
            await tx.upsert_relation(Relation(RelationType.ALIAS_OF, a.id, b.id), evidence=v1)
            await tx.upsert_relation(Relation(RelationType.ALIAS_OF, a.id, c.id), evidence=v1)
            await tx.upsert_relation(Relation(RelationType.RESOLVES_TO, b.id, d.id), evidence=v1)
            await tx.upsert_relation(Relation(RelationType.RESOLVES_TO, c.id, d.id), evidence=v1)

    asyncio.run(seed_diamond())

    result = runner.invoke(app, ["graph", "e1", "--depth", "2", "--direction", "out"])
    assert result.exit_code == 0, result.output
    # First branch at depth 2 prints d cleanly; second branch at depth 2 marks d (seen).
    lines = [line for line in result.stdout.splitlines() if "192.0.2.88" in line]
    assert len(lines) == 2
    assert "(seen)" not in lines[0]
    assert "(seen)" in lines[1]


def test_neighborhood_tree_handles_depth_beyond_python_recursion_limit() -> None:
    hops = sys.getrecursionlimit() + 50
    ev = (VanteId(IdKind.EVIDENCE, 1),)
    entities = tuple(
        StoredEntity(
            id=VanteId(IdKind.ENTITY, i + 1),
            type=EntityType.DOMAIN,
            value=f"h{i}.example",
            normalized_key=f"h{i}.example",
            attributes={},
            evidence=ev,
        )
        for i in range(hops + 1)
    )
    relations = tuple(
        StoredRelation(
            type=RelationType.ALIAS_OF,
            source=entities[i].id,
            target=entities[i + 1].id,
            attributes={},
            evidence=ev,
        )
        for i in range(hops)
    )
    subgraph = Subgraph(
        root=entities[0],
        entities=entities,
        distances={e.id: idx for idx, e in enumerate(entities)},
        relations=relations,
    )

    tree = _neighborhood_tree(subgraph, depth=hops, direction=Direction.OUT)

    depth_reached = 0
    cursor = tree
    while cursor.children:
        cursor = cursor.children[0]
        depth_reached += 1
    assert depth_reached == hops
