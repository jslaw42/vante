"""CLI inspection commands: `vante ls` and `vante graph`."""

import asyncio
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fake_containers import FakeContainerCli
from typer.testing import CliRunner

from vante import cli
from vante.cli import app
from vante.inspect import _neighborhood_tree
from vante.schema import Entity, EntityType, IdKind, RelationType, VanteId
from vante.store import (
    AdapterRun,
    AnalystInput,
    ArtifactRef,
    Direction,
    Relation,
    Store,
    StoredEntity,
    StoredRelation,
    Subgraph,
)

runner = CliRunner()


@pytest.fixture(autouse=True)
def fake_containers(monkeypatch: pytest.MonkeyPatch) -> None:
    """`inv new` asks the container CLI which specialists can propose: a fake answers."""
    monkeypatch.setattr(cli, "container_cli", FakeContainerCli)


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    directory = tmp_path / "case"
    directory.mkdir()
    monkeypatch.chdir(directory)
    assert runner.invoke(app, ["init"]).exit_code == 0
    return directory


def test_ls_on_empty_project_prints_empty_message_and_empty_json(project: Path) -> None:
    human = runner.invoke(app, ["ls"])
    assert human.exit_code == 0, human.output
    assert "No entities found." in human.stdout

    as_json = runner.invoke(app, ["ls", "--json"])
    assert as_json.exit_code == 0, as_json.output
    assert json.loads(as_json.stdout) == []


def test_ls_entities_supports_bare_invocation_subcommand_and_filters(project: Path) -> None:
    assert (
        runner.invoke(
            app,
            ["inv", "new", "acme", "--seed", "domain:Example.COM", "--seed", "email:jane@acme.com"],
        ).exit_code
        == 0
    )
    assert runner.invoke(app, ["inv", "new", "other", "--seed", "ip:192.0.2.1"]).exit_code == 0

    bare = runner.invoke(app, ["ls"])
    assert bare.exit_code == 0, bare.output
    for token in ("ID", "Type", "Value", "Evidence", "e1", "domain", "Example.COM", "v1"):
        assert token in bare.stdout

    filtered = runner.invoke(
        app, ["ls", "--type", "email", "--inv", "acme", "--query", "JANE", "--json"]
    )
    assert filtered.exit_code == 0, filtered.output
    rows = json.loads(filtered.stdout)
    assert rows == [
        {
            "id": "e2",
            "type": "email",
            "value": "jane@acme.com",
            "normalized_key": "jane@acme.com",
            "attributes": {},
            "evidence": ["v2"],
        }
    ]

    subcmd = runner.invoke(app, ["ls", "entities", "--limit", "1", "--json"])
    assert subcmd.exit_code == 0, subcmd.output
    assert [row["id"] for row in json.loads(subcmd.stdout)] == ["e1"]


def test_ls_refuses_entity_only_filters_when_invoking_another_subcommand(project: Path) -> None:
    result = runner.invoke(app, ["ls", "--type", "domain", "inv"])

    assert result.exit_code == 1
    assert result.stderr.startswith("error: ")


def test_ls_inv_lists_investigations_with_seeds(project: Path) -> None:
    assert (
        runner.invoke(
            app, ["inv", "new", "acme", "--seed", "domain:example.com", "--seed", "ip:192.0.2.1"]
        ).exit_code
        == 0
    )
    assert runner.invoke(app, ["inv", "new", "empty"]).exit_code == 0

    human = runner.invoke(app, ["ls", "inv"])
    assert human.exit_code == 0, human.output
    for token in ("Name", "Created", "Seeds", "acme", "e1, e2", "empty"):
        assert token in human.stdout

    as_json = runner.invoke(app, ["ls", "inv", "--json"])
    assert as_json.exit_code == 0, as_json.output
    rows = json.loads(as_json.stdout)
    assert [(r["name"], r["seeds"]) for r in rows] == [("acme", ["e1", "e2"]), ("empty", [])]
    assert all(r["created_at"].endswith("Z") for r in rows)


def test_ls_claims_lists_and_filters_by_status(project: Path) -> None:
    async def seed_claims() -> None:
        async with await Store.open(project) as store, store.write() as tx:
            await tx.add_investigation("acme")
            v1 = await tx.record_evidence(AnalystInput("acme", "analyst note"))
            e1 = await tx.upsert_entity(
                Entity(type=EntityType.PERSON, value="Jane Doe"), evidence=v1
            )
            e2 = await tx.upsert_entity(
                Entity(type=EntityType.ORGANIZATION, value="Acme Corp"), evidence=v1
            )
            c1 = await tx.propose_claim(
                Relation(RelationType.EMPLOYED_BY, e1.id, e2.id),
                investigation="acme",
                confidence=0.85,
                rationale="listed on about page",
                evidence=[v1],
            )
            c2 = await tx.propose_claim(
                Entity(type=EntityType.PERSON, value="Bob"),
                investigation="acme",
                confidence=0.4,
                rationale="weak mention",
                evidence=[v1],
            )
            await tx.reject_claim(c2.id, investigation="acme")
            assert c1.id.number == 1

    asyncio.run(seed_claims())

    human = runner.invoke(app, ["ls", "claims"])
    assert human.exit_code == 0, human.output
    for token in ("c1", "proposed", "0.85", "e1 -[employed_by]-> e2", "c2", "rejected"):
        assert token in human.stdout

    only_proposed = runner.invoke(app, ["ls", "claims", "--status", "proposed", "--json"])
    assert only_proposed.exit_code == 0, only_proposed.output
    rows = json.loads(only_proposed.stdout)
    assert len(rows) == 1
    assert rows[0]["id"] == "c1"
    assert rows[0]["status"] == "proposed"
    assert rows[0]["asserts"] == {
        "kind": "relation",
        "type": "employed_by",
        "source": "e1",
        "target": "e2",
        "attributes": {},
    }


def test_ls_evidence_lists_filters_and_redacts_endpoint_credentials(project: Path) -> None:
    async def seed_evidence() -> None:
        async with await Store.open(project) as store:
            sha = await store.put_artifact(b'{"ok": true}')
            started = datetime(2026, 12, 17, 10, 0, tzinfo=UTC)
            ended = datetime(2026, 12, 17, 10, 1, tzinfo=UTC)
            async with store.write() as tx:
                await tx.add_investigation("acme")
                await tx.record_evidence(AnalystInput("acme", "manual seed"))
                await tx.record_evidence(
                    AdapterRun(
                        investigation="acme",
                        adapter="dns",
                        adapter_version="1.0",
                        contract_version="1.0",
                        image_digest=None,
                        command="dns 1.0 on e1",
                        started_at=started,
                        ended_at=ended,
                        egress="direct",
                        endpoint="https://user:s3cret@dns.quad9.net/dns-query?key=topsecret",
                        exit_status=0,
                        artifacts=(ArtifactRef(sha, "application/json"),),
                    )
                )

    asyncio.run(seed_evidence())

    human = runner.invoke(app, ["ls", "evidence"])
    assert human.exit_code == 0, human.output
    assert "s3cret" not in human.stdout
    assert "topsecret" not in human.stdout
    for token in ("v1", "analyst_input", "manual seed", "v2", "adapter_run", "dns 1.0"):
        assert token in human.stdout

    as_json = runner.invoke(
        app, ["ls", "evidence", "--inv", "acme", "--kind", "adapter_run", "--limit", "1", "--json"]
    )
    assert as_json.exit_code == 0, as_json.output
    assert "s3cret" not in as_json.stdout
    assert "topsecret" not in as_json.stdout
    [record] = json.loads(as_json.stdout)
    assert record["id"] == "v2"
    assert record["kind"] == "adapter_run"
    assert record["endpoint"] == "https://***@dns.quad9.net/dns-query?***"


def test_ls_errors_outside_project_and_on_unknown_investigation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    outside = runner.invoke(app, ["ls"])
    assert outside.exit_code == 1
    assert outside.stderr.startswith("error: no vante project in ")

    proj = tmp_path / "case"
    proj.mkdir()
    monkeypatch.chdir(proj)
    assert runner.invoke(app, ["init"]).exit_code == 0
    bad_inv = runner.invoke(app, ["ls", "--inv", "nope"])
    assert bad_inv.exit_code == 1
    assert bad_inv.stderr.startswith("error: ")
    assert "nope" in bad_inv.stderr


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
                Relation(RelationType.OWNS, lone.id, d.id),
                investigation="acme",
                confidence=0.6,
                rationale="guess",
                evidence=[v1],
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
                Relation(RelationType.SAME_AS, p1.id, p2.id),
                investigation="acme",
                confidence=0.95,
                rationale="same person",
                evidence=[v1],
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


def test_ls_empty_states_for_inv_claims_and_evidence(project: Path) -> None:
    for subcmd, message in (
        ("inv", "No investigations found."),
        ("claims", "No claims found."),
        ("evidence", "No evidence found."),
    ):
        human = runner.invoke(app, ["ls", subcmd])
        assert human.exit_code == 0, human.output
        assert message in human.stdout
        as_json = runner.invoke(app, ["ls", subcmd, "--json"])
        assert as_json.exit_code == 0, as_json.output
        assert json.loads(as_json.stdout) == []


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
