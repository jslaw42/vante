"""The JSON export: the whole knowledge base as one deterministic document."""

import hashlib
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx2
import pytest
from test_adapters_dns import RESOLVER, replay_fixtures

import vante
from vante.export import export_json
from vante.project import init_project, new_investigation
from vante.runner import run_adapter
from vante.schema import Entity, EntityType, RelationType, VanteId
from vante.store import AdapterRun, AnalystInput, Relation, Store


@pytest.fixture(autouse=True)
def environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """No real global config or developer `VANTE_*` variables; the resolver is the fake one."""
    for name in os.environ:
        if name.startswith("VANTE_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("VANTE_DNS__RESOLVER", f"{RESOLVER}?key=s3cret")


@pytest.fixture
async def project(tmp_path: Path) -> Path:
    return await init_project(tmp_path / "case")


async def exported(project: Path) -> dict[str, Any]:
    document = json.loads(await export_json(project))
    assert isinstance(document, dict)
    return document


async def test_an_empty_project_exports_its_versions_and_empty_sections(project: Path) -> None:
    assert await exported(project) == {
        "export_version": "1",
        "vante_version": vante.__version__,
        "investigations": [],
        "entities": [],
        "redirects": {},
        "relations": [],
        "evidence": [],
        "claims": [],
    }


def utc(text: object) -> datetime:
    """Parse an exported time, which must be ISO 8601 in UTC with a `Z`."""
    assert isinstance(text, str)
    assert text.endswith("Z")
    parsed = datetime.fromisoformat(text)
    assert parsed.utcoffset() == UTC.utcoffset(None)
    return parsed


async def test_investigations_are_exported_with_their_seeds_in_order(project: Path) -> None:
    await new_investigation(project, "acme", ["domain:example.com", "email:jane@example.com"])
    await new_investigation(project, "empty", [])
    async with await Store.open(project) as store:
        created = [i.created_at for i in await store.investigations()]

    investigations = (await exported(project))["investigations"]

    assert isinstance(investigations, list)
    assert [utc(i.pop("created_at")) for i in investigations] == created
    assert investigations == [
        {"name": "acme", "seeds": ["e1", "e2"]},
        {"name": "empty", "seeds": []},
    ]


async def test_a_seed_is_exported_as_an_entity_resting_on_analyst_input(project: Path) -> None:
    await new_investigation(project, "acme", ["domain:Example.COM"])

    document = await exported(project)

    assert document["entities"] == [
        {
            "id": "e1",
            "type": "domain",
            "value": "Example.COM",
            "normalized_key": "example.com",
            "attributes": {},
            "evidence": ["v1"],
        }
    ]
    [evidence] = document["evidence"]
    assert utc(evidence.pop("recorded_at"))
    assert evidence == {
        "id": "v1",
        "kind": "analyst_input",
        "investigation": "acme",
        "description": "the analyst gave domain:Example.COM as a seed",
    }


async def dns_run(project: Path) -> None:
    """Seed example.com in investigation acme and run the dns adapter on it."""
    await new_investigation(project, "acme", ["domain:example.com"])
    await run_adapter(
        project, "dns", VanteId.parse("e1"), "acme", transport=httpx2.MockTransport(replay_fixtures)
    )


async def test_an_adapter_run_is_exported_with_every_field_and_its_artifact_hashes(
    project: Path,
) -> None:
    await dns_run(project)

    document = await exported(project)

    [_, evidence] = document["evidence"]
    times = [utc(evidence.pop(key)) for key in ("recorded_at", "started_at", "ended_at")]
    assert times[1] <= times[2] <= times[0]
    [artifact] = evidence.pop("artifacts")
    assert evidence == {
        "id": "v2",
        "kind": "adapter_run",
        "lead": None,
        "investigation": "acme",
        "adapter": "dns",
        "adapter_version": vante.__version__,
        "contract_version": "1.3",
        "image_digest": None,
        "command": f"dns {vante.__version__} on e1 (domain:example.com)",
        "egress": "direct",
        "endpoint": f"{RESOLVER}?***",
        "exit_status": 0,
        "subjects": ["e1"],
    }
    assert artifact["media_type"] == "application/json"
    async with await Store.open(project) as store:
        content = store.artifact_path(artifact["sha256"]).read_bytes()
    assert hashlib.sha256(content).hexdigest() == artifact["sha256"]
    assert json.loads(content)["queries"][0]["name"] == "example.com"


async def test_relations_are_exported_with_their_endpoints_attributes_and_evidence(
    project: Path,
) -> None:
    await dns_run(project)

    document = await exported(project)

    assert document["relations"] == [
        {
            "type": "resolves_to",
            "source": "e1",
            "target": "e2",
            "attributes": {"ttl": 3600},
            "evidence": ["v2"],
        },
        {
            "type": "resolves_to",
            "source": "e1",
            "target": "e3",
            "attributes": {"ttl": 3600},
            "evidence": ["v2"],
        },
        {
            "type": "mail_handled_by",
            "source": "e1",
            "target": "e4",
            "attributes": {"preference": 10, "ttl": 1800},
            "evidence": ["v2"],
        },
        {
            "type": "name_server",
            "source": "e1",
            "target": "e5",
            "attributes": {"ttl": 86400},
            "evidence": ["v2"],
        },
        {
            "type": "name_server",
            "source": "e1",
            "target": "e6",
            "attributes": {"ttl": 86400},
            "evidence": ["v2"],
        },
    ]


async def test_a_confirmed_same_as_leaves_a_redirect_and_claims_carry_their_status_and_fact(
    project: Path,
) -> None:
    await new_investigation(
        project, "acme", ["person:Jane Doe", "person:J. Doe", "organization:Acme"]
    )
    e1, e2, e3, v1 = (VanteId.parse(text) for text in ("e1", "e2", "e3", "v1"))
    async with await Store.open(project) as store, store.write() as tx:
        same = await tx.propose_claim(
            Relation(RelationType.SAME_AS, e1, e2),
            investigation="acme",
            confidence=0.9,
            rationale="same photo",
            evidence=[v1],
        )
        await tx.confirm_claim(same.id, investigation="acme", merge=await tx.merge_preview(same.id))
        employed = await tx.propose_claim(
            Relation(RelationType.EMPLOYED_BY, e2, e3, {"role": "CFO"}),
            investigation="acme",
            confidence=0.7,
            rationale="press release",
            evidence=[v1],
        )
        await tx.confirm_claim(employed.id, investigation="acme")
        await tx.propose_claim(
            Entity(type=EntityType.EMAIL, value="jane@acme.com"),
            investigation="acme",
            confidence=0.4,
            rationale="the usual pattern",
            evidence=[v1],
        )

    document = await exported(project)

    assert document["redirects"] == {"e2": "e1"}
    assert [e["id"] for e in document["entities"]] == ["e1", "e3"]
    assert document["claims"] == [
        {
            "id": "c1",
            "status": "confirmed",
            "asserts": {
                "kind": "relation",
                "type": "same_as",
                "source": "e1",
                "target": "e2",
                "attributes": {},
            },
            "confidence": 0.9,
            "rationale": "same photo",
            "evidence": ["v1"],
            "fact": {"entity": "e1"},
        },
        {
            "id": "c2",
            "status": "confirmed",
            "asserts": {
                "kind": "relation",
                "type": "employed_by",
                "source": "e1",
                "target": "e3",
                "attributes": {"role": "CFO"},
            },
            "confidence": 0.7,
            "rationale": "press release",
            "evidence": ["v1"],
            "fact": {
                "relation": {
                    "type": "employed_by",
                    "source": "e1",
                    "target": "e3",
                    "attributes": {"role": "CFO"},
                    "evidence": ["v1", "v5"],
                }
            },
        },
        {
            "id": "c3",
            "status": "proposed",
            "asserts": {
                "kind": "entity",
                "type": "email",
                "value": "jane@acme.com",
                "attributes": {},
            },
            "confidence": 0.4,
            "rationale": "the usual pattern",
            "evidence": ["v1"],
            "fact": None,
        },
    ]


async def test_the_export_is_deterministic_and_carries_no_secret(project: Path) -> None:
    await dns_run(project)

    first = await export_json(project)
    second = await export_json(project)

    assert first == second
    assert "s3cret" not in first
    assert first.endswith("}\n")
    assert list(json.loads(first)) == [
        "export_version",
        "vante_version",
        "investigations",
        "entities",
        "redirects",
        "relations",
        "evidence",
        "claims",
    ]


async def test_a_subdomain_of_relation_is_exported(project: Path) -> None:
    await new_investigation(project, "acme", ["domain:acme.com"])
    async with await Store.open(project) as store, store.write() as tx:
        evidence = await tx.record_evidence(AnalystInput("acme", "found in a TLS report"))
        api = await tx.upsert_entity(
            Entity(type=EntityType.DOMAIN, value="api.acme.com"), evidence=evidence
        )
        await tx.upsert_relation(
            Relation(RelationType.SUBDOMAIN_OF, api.id, VanteId.parse("e1")), evidence=evidence
        )

    document = await exported(project)

    assert document["relations"] == [
        {
            "type": "subdomain_of",
            "source": "e2",
            "target": "e1",
            "attributes": {},
            "evidence": ["v2"],
        }
    ]


async def test_attribute_keys_are_exported_sorted_at_every_level(project: Path) -> None:
    await new_investigation(project, "acme", [])
    async with await Store.open(project) as store, store.write() as tx:
        evidence = await tx.record_evidence(AnalystInput("acme", "noted"))
        await tx.upsert_entity(
            Entity(
                type=EntityType.PERSON,
                value="Jane Doe",
                attributes={"zeta": 1, "alpha": {"y": 1, "b": [{"d": 1, "c": 2}]}},
            ),
            evidence=evidence,
        )

    text = await export_json(project)

    attributes = json.loads(text)["entities"][0]["attributes"]
    assert list(attributes) == ["alpha", "zeta"]
    assert list(attributes["alpha"]) == ["b", "y"]
    assert list(attributes["alpha"]["b"][0]) == ["c", "d"]


async def test_an_endpoint_stored_without_ingest_is_still_exported_redacted(
    project: Path,
) -> None:
    # Ingest redacts endpoints, but the store accepts evidence written directly too.
    await new_investigation(project, "acme", [])
    async with await Store.open(project) as store, store.write() as tx:
        await tx.record_evidence(
            AdapterRun(
                investigation="acme",
                adapter="dns",
                adapter_version="1",
                contract_version="1.0",
                image_digest=None,
                command="dns 1 on e1",
                started_at=datetime(2026, 12, 16, tzinfo=UTC),
                ended_at=datetime(2026, 12, 16, tzinfo=UTC),
                egress="direct",
                endpoint="https://analyst:hunter2@doh.example/dns-query?key=s3cret",
                exit_status=0,
            )
        )

    text = await export_json(project)

    assert "hunter2" not in text
    assert "s3cret" not in text
    [run] = json.loads(text)["evidence"]
    assert run["endpoint"] == "https://***@doh.example/dns-query?***"
