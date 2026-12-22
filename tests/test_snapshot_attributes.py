"""Snapshot attributes: a later run of the same adapter replaces them as a set (ADR-0039)."""

import hashlib
import json
from collections.abc import AsyncIterator, Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import JsonValue

from vante.adapters.base import AdapterManifest
from vante.agent_tools import AgentTools
from vante.claim_review import merge_preview_lines
from vante.export import export_graphml, export_json
from vante.ingest import AdapterRunMetadata, AdapterRunSummary, IngestError, ingest
from vante.schema import (
    CONTRACT_VERSION,
    AdapterInfo,
    AdapterScope,
    ArtifactRecord,
    ClaimRecord,
    ContractRecord,
    Entity,
    EntityRecord,
    EntityType,
    HeaderRecord,
    RelationType,
    VanteId,
)
from vante.store import (
    AdapterRun,
    AnalystInput,
    AttributeSnapshot,
    MergePreview,
    Relation,
    Store,
    StoreError,
)

INVESTIGATION = "acme"
MONDAY = datetime(2026, 12, 14, 9, 0, tzinfo=UTC)
TUESDAY = MONDAY + timedelta(days=1)
WEDNESDAY = MONDAY + timedelta(days=2)
IP = "192.0.2.1"
PORTS_AND_TAGS = frozenset({"ports", "tags"})


def manifest(name: str, snapshot_attributes: frozenset[str] = frozenset()) -> AdapterManifest:
    return AdapterManifest(
        name=name,
        version="1.0",
        accepts=frozenset({EntityType.IP}),
        produces=frozenset({EntityType.IP, EntityType.DOMAIN, EntityType.PERSON}),
        scope=AdapterScope.PASSIVE,
        batch=True,
        timeout=timedelta(minutes=1),
        proxy=True,
        required_keys=frozenset(),
        snapshot_attributes=snapshot_attributes,
    )


SCANNER = manifest("scanner", PORTS_AND_TAGS)
OTHER = manifest("other")


@pytest.fixture
async def store(tmp_path: Path) -> AsyncIterator[Store]:
    project = tmp_path / "project"
    project.mkdir()
    async with await Store.open(project) as store:
        async with store.write() as tx:
            await tx.add_investigation(INVESTIGATION)
        yield store


def ran(adapter: AdapterManifest, started_at: datetime) -> AdapterRunMetadata:
    return AdapterRunMetadata(
        manifest=adapter,
        inputs=(),
        investigation=INVESTIGATION,
        started_at=started_at,
        ended_at=started_at + timedelta(seconds=3),
        command=f"{adapter.name} lookup",
        egress="direct",
        endpoint=None,
        image_digest=None,
        exit_status=0,
    )


async def report(
    store: Store,
    run: AdapterRunMetadata,
    *records: ContractRecord,
    artifact_dir: Path = Path(),
) -> AdapterRunSummary:
    header = HeaderRecord(
        contract_version=CONTRACT_VERSION,
        adapter=AdapterInfo(name=run.manifest.name, version=run.manifest.version),
    )
    return await ingest(store, run, [header, *records], artifact_dir=artifact_dir)


def ip(attributes: dict[str, JsonValue], *, ref: str = "ip") -> EntityRecord:
    return EntityRecord(ref=ref, type=EntityType.IP, value=IP, attributes=attributes)


async def attributes(store: Store) -> Mapping[str, JsonValue]:
    [entity] = await store.find_entities(EntityType.IP, IP)
    return entity.attributes


async def test_a_later_run_replaces_the_set_and_records_when_it_was_observed(
    store: Store,
) -> None:
    await report(store, ran(SCANNER, MONDAY), ip({"ports": [22, 80], "tags": ["vpn"]}))

    later = await report(store, ran(SCANNER, TUESDAY), ip({"ports": [443]}))

    [entity] = await store.find_entities(EntityType.IP, IP)
    assert entity.attributes == {"ports": [443]}
    assert entity.snapshots == (
        AttributeSnapshot(
            adapter="scanner",
            observed_at=TUESDAY,
            evidence=later.evidence,
            names=("ports", "tags"),
        ),
    )


async def test_an_earlier_observation_that_arrives_late_changes_nothing_but_the_evidence(
    store: Store,
) -> None:
    newer = await report(store, ran(SCANNER, TUESDAY), ip({}))

    older = await report(store, ran(SCANNER, MONDAY), ip({"ports": [22], "asn": 64500}))

    [entity] = await store.find_entities(EntityType.IP, IP)
    assert entity.attributes == {"asn": 64500}
    assert [s.evidence for s in entity.snapshots] == [newer.evidence]
    assert entity.evidence == (newer.evidence, older.evidence)


async def test_other_attributes_keep_their_first_value(store: Store) -> None:
    await report(store, ran(SCANNER, MONDAY), ip({"ports": [22], "asn": 64500}))
    await report(store, ran(SCANNER, TUESDAY), ip({"ports": [80], "asn": 64501, "org": "Acme"}))
    await report(store, ran(OTHER, WEDNESDAY), ip({"org": "Other", "country": "DE"}))

    assert await attributes(store) == {
        "ports": [80],
        "asn": 64500,
        "org": "Acme",
        "country": "DE",
    }


async def test_one_run_that_returns_an_entity_twice_combines_its_snapshot(store: Store) -> None:
    await report(
        store,
        ran(SCANNER, MONDAY),
        ip({"ports": [22]}),
        ip({"ports": [80], "tags": ["vpn"]}, ref="again"),
    )

    assert await attributes(store) == {"ports": [22], "tags": ["vpn"]}


async def test_each_answer_stays_in_its_runs_artifact(store: Store, tmp_path: Path) -> None:
    async def scan(started_at: datetime, port: int) -> VanteId:
        content = json.dumps({"ports": [port]}).encode()
        (tmp_path / "raw.json").write_bytes(content)
        artifact = ArtifactRecord(
            path="raw.json",
            sha256=hashlib.sha256(content).hexdigest(),
            media_type="application/json",
        )
        summary = await report(
            store, ran(SCANNER, started_at), ip({"ports": [port]}), artifact, artifact_dir=tmp_path
        )
        return summary.evidence

    runs = [await scan(MONDAY, 22), await scan(TUESDAY, 443)]

    kept = []
    for evidence in runs:
        record = (await store.get_evidence(evidence)).record
        assert isinstance(record, AdapterRun)
        kept.append(json.loads(store.artifact_path(record.artifacts[0].sha256).read_bytes()))
    assert kept == [{"ports": [22]}, {"ports": [443]}]


@pytest.mark.parametrize("claimed", [False, True])
async def test_another_adapter_cant_write_a_snapshot_attribute(store: Store, claimed: bool) -> None:
    await report(store, ran(SCANNER, MONDAY), ip({"ports": [22]}))
    run = replace(ran(OTHER, TUESDAY), snapshot_owners={(EntityType.IP, "ports"): SCANNER.name})
    record: ContractRecord = ip({"ports": [80]})
    if claimed:
        record = ClaimRecord(asserts=ip({"ports": [80]}), confidence=0.5, rationale="a guess")
    before = await store.snapshot()

    with pytest.raises(IngestError, match="'ports' is a snapshot attribute of the scanner adapter"):
        await report(store, run, record)

    assert await store.snapshot() == before
    # The name is only taken on the entity types its adapter produces.
    await report(
        store,
        run,
        EntityRecord(
            ref="d", type=EntityType.DOMAIN, value="acme.com", attributes={"ports": "many"}
        ),
    )


async def test_an_adapter_cant_claim_its_own_snapshot_attributes(store: Store) -> None:
    claim = ClaimRecord(asserts=ip({"ports": [80]}), confidence=0.5, rationale="a guess")

    with pytest.raises(IngestError, match=r"line 2: .*'ports'.*can't be claimed"):
        await report(store, ran(SCANNER, MONDAY), claim)


async def test_a_value_stored_before_the_attribute_was_a_snapshot_never_shows_again(
    store: Store,
) -> None:
    await report(store, ran(manifest("scanner"), MONDAY), ip({"ports": [22]}))
    await report(store, ran(SCANNER, TUESDAY), ip({}))
    assert await attributes(store) == {}

    only_tags = manifest("scanner", frozenset({"tags"}))
    await report(store, ran(only_tags, WEDNESDAY), ip({}))
    assert await attributes(store) == {}


async def test_a_name_that_moved_to_another_adapter_shows_the_newest_answer(
    store: Store,
) -> None:
    await report(store, ran(SCANNER, MONDAY), ip({"ports": [22]}))
    successor = manifest("another", PORTS_AND_TAGS)
    await report(store, ran(successor, TUESDAY), ip({"ports": [443]}))
    assert await attributes(store) == {"ports": [443]}

    await report(store, ran(successor, WEDNESDAY), ip({}))
    assert await attributes(store) == {}


async def test_an_adapter_that_stops_naming_snapshot_attributes_drops_its_old_snapshot(
    store: Store,
) -> None:
    await report(store, ran(SCANNER, TUESDAY), ip({"ports": [22]}))
    plain = manifest("scanner")
    await report(store, ran(plain, MONDAY), ip({}))
    await report(store, ran(OTHER, WEDNESDAY), ip({}))
    assert await attributes(store) == {"ports": [22]}

    await report(store, ran(plain, WEDNESDAY), ip({"ports": [443]}))

    [entity] = await store.find_entities(EntityType.IP, IP)
    assert entity.attributes == {"ports": [443]}
    assert [s.names for s in entity.snapshots] == [()]

    # A run from the release that named them, stored late, doesn't bring them back.
    late = TUESDAY + timedelta(hours=1)
    await report(store, ran(SCANNER, late), ip({"ports": [80]}))
    assert await attributes(store) == {"ports": [443]}


async def test_an_undated_value_that_arrives_behind_a_snapshot_never_shows(store: Store) -> None:
    plain = manifest("scanner")
    await report(store, ran(SCANNER, TUESDAY), ip({"ports": [80]}))
    await report(store, ran(plain, MONDAY), ip({"ports": [22]}))

    await report(store, ran(plain, WEDNESDAY), ip({"ports": [443]}))

    assert await attributes(store) == {"ports": [443]}


async def test_a_merge_drops_an_undated_value_the_survivors_snapshot_answers_for(
    store: Store,
) -> None:
    officer = ("gb-coh-officer:Ab",)
    first = await report(store, ran(SCANNER, MONDAY), person({"ports": [80]}, identifiers=officer))
    second = await report(store, ran(OTHER, MONDAY), person({"ports": [22]}))
    await merge(store, *first.new_entities, *second.new_entities)

    only_tags = manifest("scanner", frozenset({"tags"}))
    await report(store, ran(only_tags, TUESDAY), person({}, identifiers=officer))

    assert (await store.get_entity(first.new_entities[0])).attributes == {}


async def test_confirming_a_claim_from_a_later_run_leaves_the_snapshot_alone(
    store: Store,
) -> None:
    await report(store, ran(SCANNER, MONDAY), ip({"ports": [22]}))
    claim = ClaimRecord(asserts=ip({"org": "Acme"}), confidence=0.5, rationale="a guess")
    [proposed] = (await report(store, ran(SCANNER, TUESDAY), claim)).claims

    async with store.write() as tx:
        await tx.confirm_claim(proposed, investigation=INVESTIGATION)

    [entity] = await store.find_entities(EntityType.IP, IP)
    assert entity.attributes == {"ports": [22], "org": "Acme"}
    assert [s.observed_at for s in entity.snapshots] == [MONDAY]


async def test_of_two_runs_that_started_together_the_later_stored_is_current(
    store: Store,
) -> None:
    await report(store, ran(SCANNER, MONDAY), ip({"ports": [22]}))
    await report(store, ran(SCANNER, MONDAY), ip({"ports": [443]}))

    assert await attributes(store) == {"ports": [443]}


async def test_snapshot_attributes_need_an_adapter_run_as_evidence(store: Store) -> None:
    async with store.write() as tx:
        said = await tx.record_evidence(AnalystInput(INVESTIGATION, "seen"))
        with pytest.raises(StoreError, match="adapter run"):
            await tx.upsert_entity(
                Entity(type=EntityType.IP, value=IP, attributes={"ports": [22]}),
                evidence=said,
                snapshot_attributes=PORTS_AND_TAGS,
            )


def person(
    attributes: dict[str, JsonValue], *, ref: str = "p", identifiers: tuple[str, ...] = ()
) -> EntityRecord:
    return EntityRecord(
        ref=ref,
        type=EntityType.PERSON,
        value="Jane Doe",
        attributes=attributes,
        identifiers=identifiers,
    )


async def test_a_registry_match_replaces_the_snapshot_too(store: Store) -> None:
    officer = ("gb-coh-officer:Ab",)
    first = await report(
        store, ran(SCANNER, MONDAY), person({"tags": ["active"]}, identifiers=officer)
    )
    again = await report(store, ran(SCANNER, TUESDAY), person({}, identifiers=officer))

    assert again.merged_entities == first.new_entities
    assert (await store.get_entity(first.new_entities[0])).attributes == {}


async def merge(store: Store, one: VanteId, other: VanteId) -> tuple[MergePreview, str]:
    """Merge two entities; the preview and what the analyst read before confirming."""
    async with store.write() as tx:
        evidence = await tx.record_evidence(AnalystInput(INVESTIGATION, "same photo"))
        claim = await tx.propose_claim(
            Relation(RelationType.SAME_AS, one, other),
            investigation=INVESTIGATION,
            confidence=0.6,
            rationale="same photo",
            evidence=[evidence],
        )
        preview = await tx.merge_preview(claim.id)
        await tx.confirm_claim(claim.id, investigation=INVESTIGATION, merge=preview)
    return preview, "\n".join(merge_preview_lines(claim, preview))


@pytest.mark.parametrize("newer_survives", [True, False])
async def test_a_merge_keeps_the_newer_snapshot_as_a_set(
    store: Store, newer_survives: bool
) -> None:
    old: tuple[datetime, dict[str, JsonValue]] = (MONDAY, {"ports": [22], "tags": ["old"]})
    new: tuple[datetime, dict[str, JsonValue]] = (TUESDAY, {"ports": [443]})
    ids = []
    for started_at, found in (new, old) if newer_survives else (old, new):
        summary = await report(store, ran(SCANNER, started_at), person({**found, "born": 1980}))
        ids += summary.new_entities

    _, lines = await merge(store, *ids)

    survivor = await store.get_entity(ids[1])
    assert survivor.id == ids[0]
    assert survivor.attributes == {"ports": [443], "born": 1980}
    assert [s.observed_at for s in survivor.snapshots] == [TUESDAY]
    effect = "Keeps the newer" if newer_survives else "Takes the newer"
    assert f"  {effect} scanner snapshot (2026-12-15T09:00:00Z) of: ports, tags" in lines
    assert "Keeps existing values for: born" in lines
    assert "Copies attributes" not in lines


async def test_a_merge_takes_a_snapshot_only_the_merged_entity_has(store: Store) -> None:
    first = await report(store, ran(OTHER, WEDNESDAY), person({"ports": "stale"}))
    second = await report(store, ran(SCANNER, MONDAY), person({"ports": [22]}))

    _, lines = await merge(store, *first.new_entities, *second.new_entities)

    survivor = await store.get_entity(first.new_entities[0])
    assert survivor.attributes == {"ports": [22]}
    assert "Takes the scanner snapshot (2026-12-14T09:00:00Z) of: ports, tags" in lines
    assert "Keeps existing values" not in lines


async def test_a_merge_keeps_that_an_adapter_stopped_naming_snapshot_attributes(
    store: Store, tmp_path: Path
) -> None:
    officer = ("gb-coh-officer:Ab",)
    first = await report(store, ran(SCANNER, MONDAY), person({"ports": [22]}))
    second = await report(store, ran(SCANNER, MONDAY), person({"ports": [80]}, identifiers=officer))
    await report(store, ran(manifest("scanner"), WEDNESDAY), person({}, identifiers=officer))

    _, lines = await merge(store, *first.new_entities, *second.new_entities)
    assert "Takes the newer scanner snapshot (2026-12-16T09:00:00Z) of: none" in lines

    await report(store, ran(SCANNER, TUESDAY), person({"ports": [443]}, identifiers=officer))
    assert (await store.get_entity(first.new_entities[0])).attributes == {}
    entities = json.loads(await export_json(tmp_path / "project"))["entities"]
    assert all("snapshots" not in entity for entity in entities)


async def test_the_merge_preview_names_a_value_that_replaces_an_outdated_snapshot(
    store: Store,
) -> None:
    officer = ("gb-coh-officer:Ab",)
    first = await report(store, ran(SCANNER, MONDAY), person({"ports": [22]}))
    second = await report(store, ran(SCANNER, MONDAY), person({}, identifiers=officer))
    plain = manifest("scanner")
    await report(store, ran(plain, WEDNESDAY), person({"ports": [443]}, identifiers=officer))

    _, lines = await merge(store, *first.new_entities, *second.new_entities)

    assert "Copies attributes: ports" in lines
    assert "Keeps existing values" not in lines
    assert (await store.get_entity(first.new_entities[0])).attributes == {"ports": [443]}


async def test_a_merge_combines_what_one_run_returned_for_both_entities(store: Store) -> None:
    summary = await report(
        store,
        ran(SCANNER, MONDAY),
        person({"ports": [22]}),
        person({"ports": [80], "tags": ["vpn"]}, ref="q"),
    )

    _, lines = await merge(store, *summary.new_entities)

    survivor = await store.get_entity(summary.new_entities[1])
    assert survivor.attributes == {"ports": [22], "tags": ["vpn"]}
    assert "Combines the scanner snapshots (2026-12-14T09:00:00Z) of: ports, tags" in lines


async def test_exports_and_agents_see_when_a_snapshot_was_observed(
    store: Store, tmp_path: Path
) -> None:
    summary = await report(store, ran(SCANNER, MONDAY), ip({"ports": [22]}))
    expected = [
        {
            "adapter": "scanner",
            "observed_at": "2026-12-14T09:00:00Z",
            "attributes": ["ports", "tags"],
            "evidence": str(summary.evidence),
        }
    ]

    [entity] = json.loads(await export_json(tmp_path / "project"))["entities"]
    assert entity["snapshots"] == expected
    graphml = await export_graphml(tmp_path / "project")
    assert '<data key="n_snapshots">[{"adapter":"scanner","attributes":["ports","tags"]' in graphml
    result = await AgentTools(store, INVESTIGATION).find_entities(EntityType.IP)
    assert json.loads(json.dumps(result))["entities"][0]["snapshots"] == expected
