"""`vante ls`: what the knowledge base holds."""

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from cli_support import runner

from vante.cli import app
from vante.schema import Entity, EntityType, RelationType
from vante.store import AdapterRun, AnalystInput, ArtifactRef, NewClaim, Relation, Store

pytestmark = pytest.mark.usefixtures("containers")
"""`inv new` asks the container CLI which specialists can propose: a fake answers."""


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
                NewClaim(
                    Relation(RelationType.EMPLOYED_BY, e1.id, e2.id),
                    0.85,
                    "listed on about page",
                    [v1],
                ),
                investigation="acme",
            )
            c2 = await tx.propose_claim(
                NewClaim(Entity(type=EntityType.PERSON, value="Bob"), 0.4, "weak mention", [v1]),
                investigation="acme",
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
