"""Ingest: one adapter run's contract records into the store, all or nothing (ADR-0016)."""

import json
import xml.etree.ElementTree as ET
from collections.abc import AsyncIterator
from pathlib import Path

import httpx2
import pytest
from fake_dns import RESOLVER, replay_fixtures
from ingest_support import (
    ACME,
    ENDED,
    INVESTIGATION,
    STARTED,
    artifact,
    claimed,
    header,
    metadata,
    ref,
    refused,
    seed,
)

from vante.adapters.base import AdapterRunError, InputEntity, RunContext
from vante.adapters.dns import DnsAdapter
from vante.config import DnsSettings
from vante.export import export_graphml, export_json
from vante.ingest import AdapterRunMetadata, AdapterRunSummary, IngestError, ingest
from vante.schema import (
    CONTRACT_VERSION,
    AdapterInfo,
    ContractRecord,
    EntityRecord,
    EntityType,
    HeaderRecord,
    RelationRecord,
    RelationType,
    parse_record,
)
from vante.store import (
    AdapterRun,
    AnalystInput,
    Store,
    Transaction,
    UnknownIdError,
)

OURS_MAJOR, OURS_MINOR = (int(part) for part in CONTRACT_VERSION.split("."))


async def test_an_entity_record_is_stored_resting_on_the_adapter_run_evidence(
    store: Store, artifact_dir: Path
) -> None:
    records: list[ContractRecord] = [
        header(),
        EntityRecord(ref="mail", type=EntityType.EMAIL, value="Jane@ACME.com"),
    ]

    summary = await ingest(store, metadata(), records, artifact_dir=artifact_dir)

    [entity_id] = summary.new_entities
    entity = await store.get_entity(entity_id)
    assert (entity.type, entity.value, entity.normalized_key) == (
        EntityType.EMAIL,
        "Jane@ACME.com",
        "jane@acme.com",
    )
    assert entity.evidence == (summary.evidence,)
    [evidence] = await store.evidence_for(entity_id)
    assert evidence.record == AdapterRun(
        investigation=INVESTIGATION,
        adapter="fake",
        adapter_version="1.2.3",
        contract_version=CONTRACT_VERSION,
        image_digest=None,
        command="fake lookup acme.com",
        started_at=STARTED,
        ended_at=ENDED,
        egress="direct",
        endpoint=None,
        exit_status=0,
        artifacts=(),
    )


async def test_a_known_hard_identifier_is_merged_and_gains_the_new_evidence(
    store: Store, artifact_dir: Path
) -> None:
    first = await ingest(
        store,
        metadata(),
        [header(), EntityRecord(ref="mail", type=EntityType.EMAIL, value="jane@acme.com")],
        artifact_dir=artifact_dir,
    )

    second = await ingest(
        store,
        metadata(),
        [
            header(),
            EntityRecord(ref="known", type=EntityType.EMAIL, value="JANE@acme.com"),
            EntityRecord(ref="again", type=EntityType.EMAIL, value="jane@ACME.com"),
            EntityRecord(ref="fresh", type=EntityType.DOMAIN, value="acme.com"),
        ],
        artifact_dir=artifact_dir,
    )

    assert second.merged_entities == first.new_entities
    [domain] = second.new_entities
    assert (await store.get_entity(domain)).value == "acme.com"
    known = await store.get_entity(first.new_entities[0])
    assert known.value == "jane@acme.com"
    assert known.evidence == (first.evidence, second.evidence)


@pytest.mark.parametrize(
    ("records", "line", "message"),
    [
        ([], 1, "no records; the output must start with a header record"),
        ([ACME, header()], 1, "the first record must be a header record, not entity"),
        ([header(), ACME, header()], 3, "a second header record"),
    ],
    ids=["empty", "header-not-first", "second-header"],
)
async def test_output_must_start_with_exactly_one_header(
    store: Store,
    artifact_dir: Path,
    records: list[ContractRecord],
    line: int,
    message: str,
) -> None:
    error = await refused(store, metadata(), records, artifact_dir)

    assert error.line == line
    assert message in str(error)


@pytest.mark.parametrize(
    ("record", "message"),
    [
        (header(f"{OURS_MAJOR + 1}.0"), "is not supported"),
        (
            HeaderRecord(
                contract_version=CONTRACT_VERSION,
                adapter=AdapterInfo(name="other", version="1.2.3"),
            ),
            "the header names adapter other 1.2.3, but the manifest is fake 1.2.3",
        ),
        (
            HeaderRecord(
                contract_version=CONTRACT_VERSION,
                adapter=AdapterInfo(name="fake", version="9.9.9"),
            ),
            "the header names adapter fake 9.9.9, but the manifest is fake 1.2.3",
        ),
    ],
    ids=["newer-major", "other-adapter", "other-version"],
)
async def test_a_header_vante_cannot_read_or_that_names_another_adapter_is_refused(
    store: Store, artifact_dir: Path, record: HeaderRecord, message: str
) -> None:
    error = await refused(store, metadata(), [record, ACME], artifact_dir)

    assert error.line == 1
    assert message in str(error)


@pytest.mark.parametrize("version", ["1.1", "1.2"])
async def test_an_older_minor_contract_version_is_read(
    store: Store, artifact_dir: Path, version: str
) -> None:
    summary = await ingest(store, metadata(), [header(version), ACME], artifact_dir=artifact_dir)

    [evidence] = await store.evidence_for(summary.new_entities[0])
    assert isinstance(evidence.record, AdapterRun)
    assert evidence.record.contract_version == version


async def test_a_newer_minor_contract_version_is_read(
    store: Store, artifact_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Same major, so it is supported (ADR-0016); records using anything this vante
    # doesn't know fail validation instead.
    monkeypatch.setattr("vante.ingest._records.CONTRACT_VERSION", "1.0")

    summary = await ingest(store, metadata(), [header("1.4"), ACME], artifact_dir=artifact_dir)

    [evidence] = await store.evidence_for(summary.new_entities[0])
    assert isinstance(evidence.record, AdapterRun)
    assert evidence.record.contract_version == "1.4"


async def test_an_older_major_contract_version_is_refused(
    store: Store, artifact_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("vante.ingest._records.CONTRACT_VERSION", "2.0")

    error = await refused(store, metadata(), [header("1.5"), ACME], artifact_dir)

    assert error.line == 1
    assert "contract version 1.5 is not supported; this vante reads contract version 2.x" in str(
        error
    )


async def test_two_entity_records_with_one_ref_are_refused(
    store: Store, artifact_dir: Path
) -> None:
    error = await refused(
        store,
        metadata(),
        [header(), ACME, EntityRecord(ref="acme", type=EntityType.DOMAIN, value="acme.org")],
        artifact_dir,
    )

    assert error.line == 3
    assert "the ref 'acme' is already defined on line 2" in str(error)


async def test_an_entity_of_a_type_the_manifest_does_not_produce_is_refused(
    store: Store, artifact_dir: Path
) -> None:
    error = await refused(
        store,
        metadata(),
        [header(), ACME, EntityRecord(ref="jdoe", type=EntityType.USERNAME, value="jdoe")],
        artifact_dir,
    )

    assert error.line == 3
    assert "the fake adapter's manifest doesn't produce username entities" in str(error)


async def test_the_endpoint_is_stored_without_credentials(store: Store, artifact_dir: Path) -> None:
    run = metadata(endpoint="https://user:hunter2@api.example/v1/lookup?key=s3cret")

    summary = await ingest(store, run, [header(), ACME], artifact_dir=artifact_dir)

    evidence = await store.get_evidence(summary.evidence)
    assert isinstance(evidence.record, AdapterRun)
    assert evidence.record.endpoint == "https://***@api.example/v1/lookup?***"


async def test_a_run_whose_records_stop_with_an_error_stores_nothing(
    store: Store, artifact_dir: Path
) -> None:
    good = artifact(artifact_dir, "good.txt", b"fine", "text/plain")

    async def failing_run() -> AsyncIterator[ContractRecord]:
        yield header()
        yield good
        yield ACME
        raise AdapterRunError("DoH query to https://doh.example/dns-query failed: 503")

    before = await store.snapshot()
    with pytest.raises(IngestError) as caught:
        await ingest(store, metadata(), failing_run(), artifact_dir=artifact_dir)

    assert caught.value.line == 4
    assert "the adapter run failed: DoH query to https://doh.example/dns-query failed: 503" in str(
        caught.value
    )
    assert isinstance(caught.value.__cause__, AdapterRunError)
    assert await store.snapshot() == before
    with pytest.raises(UnknownIdError):
        store.artifact_path(good.sha256)


async def test_after_sees_the_stored_run_and_its_writes_commit_with_it(
    store: Store, artifact_dir: Path
) -> None:
    seen: list[tuple[AdapterRunSummary, str]] = []

    async def after(tx: Transaction, summary: AdapterRunSummary) -> None:
        [entity_id] = summary.new_entities
        seen.append((summary, (await tx.get_entity(entity_id)).value))
        await tx.record_evidence(AnalystInput(INVESTIGATION, "noted after the run"))

    summary = await ingest(
        store, metadata(), [header(), ACME], artifact_dir=artifact_dir, after=after
    )

    assert seen == [(summary, "acme.com")]
    notes = [e.record for e in (await store.snapshot()).evidence]
    assert AnalystInput(INVESTIGATION, "noted after the run") in notes


async def test_a_failing_after_rolls_back_the_whole_run(store: Store, artifact_dir: Path) -> None:
    claim = claimed(EntityRecord(ref="jane", type=EntityType.PERSON, value="Jane Doe"))

    async def after(tx: Transaction, summary: AdapterRunSummary) -> None:
        raise RuntimeError("proposing failed")

    before = await store.snapshot()
    with pytest.raises(RuntimeError, match="proposing failed"):
        await ingest(
            store, metadata(), [header(), ACME, claim], artifact_dir=artifact_dir, after=after
        )

    assert await store.snapshot() == before


async def run_dns_into(store: Store, artifact_dir: Path, domain: InputEntity) -> AdapterRunSummary:
    """Run the real DNS adapter on recorded DoH responses and ingest what it returns."""
    adapter = DnsAdapter()
    settings = DnsSettings.model_validate({"resolver": RESOLVER})
    run = AdapterRunMetadata(
        manifest=adapter.manifest,
        inputs=(domain,),
        investigation=INVESTIGATION,
        started_at=STARTED,
        ended_at=ENDED,
        command=f"DoH POST {RESOLVER}: A, AAAA, CNAME, MX, NS for {domain.value}",
        egress="direct",
        endpoint=RESOLVER,
        image_digest=None,
        exit_status=0,
    )
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(replay_fixtures)) as http:
        context = RunContext(
            inputs=run.inputs, artifact_dir=artifact_dir, http=http, settings=settings
        )
        return await ingest(store, run, adapter.run(context), artifact_dir=artifact_dir)


async def test_a_dns_adapter_run_is_stored_with_its_capture_and_merged_when_run_again(
    store: Store, tmp_path: Path
) -> None:
    example = await seed(store, EntityType.DOMAIN, "example.com")
    (tmp_path / "first").mkdir()
    (tmp_path / "second").mkdir()

    first = await run_dns_into(store, tmp_path / "first", example)

    found = [await store.get_entity(entity) for entity in first.new_entities]
    assert [(entity.type, entity.value) for entity in found] == [
        (EntityType.IP, "192.0.2.1"),
        (EntityType.IP, "2001:db8::1"),
        (EntityType.DOMAIN, "mail.example.com"),
        (EntityType.DOMAIN, "ns1.example.com"),
        (EntityType.DOMAIN, "ns2.example.com"),
    ]
    relations = await store.relations_of(example.id)
    assert [(r.type, r.target, r.attributes) for r in relations] == [
        (RelationType.RESOLVES_TO, first.new_entities[0], {"ttl": 3600}),
        (RelationType.RESOLVES_TO, first.new_entities[1], {"ttl": 3600}),
        (RelationType.MAIL_HANDLED_BY, first.new_entities[2], {"preference": 10, "ttl": 1800}),
        (RelationType.NAME_SERVER, first.new_entities[3], {"ttl": 86400}),
        (RelationType.NAME_SERVER, first.new_entities[4], {"ttl": 86400}),
    ]
    assert all(relation.evidence == (first.evidence,) for relation in relations)
    evidence = await store.get_evidence(first.evidence)
    assert isinstance(evidence.record, AdapterRun)
    assert (evidence.record.adapter, evidence.record.endpoint) == ("dns", RESOLVER)
    [capture] = evidence.record.artifacts
    assert capture.media_type == "application/json"
    stored_capture = store.artifact_path(capture.sha256).read_bytes()
    assert stored_capture == (tmp_path / "first" / "dns.json").read_bytes()

    second = await run_dns_into(store, tmp_path / "second", example)

    assert second.new_entities == ()
    assert second.merged_entities == first.new_entities
    assert (await store.get_entity(first.new_entities[0])).evidence == (
        first.evidence,
        second.evidence,
    )


async def test_partial_run_keeps_distinct_subject_outcomes(
    store: Store, artifact_dir: Path
) -> None:
    a = await seed(store, EntityType.DOMAIN, "a.test")
    b = await seed(store, EntityType.DOMAIN, "b.test")
    failed = parse_record('{"kind":"outcome","subject":"e1","status":"failed"}')
    limited = parse_record('{"kind":"outcome","subject":"e2","status":"rate_limited"}')
    summary = await ingest(
        store, metadata((a, b)), [header(), failed, limited, ACME], artifact_dir=artifact_dir
    )
    assert summary.new_entities
    assert summary.outcomes == (failed, limited)
    run = (await store.get_evidence(summary.evidence)).record
    assert isinstance(run, AdapterRun)
    assert run.outcomes == summary.outcomes
    assert run.subjects == (a.id, b.id)
    await refused(store, metadata((a,)), [header(), limited], artifact_dir)
    await refused(store, metadata((a,)), [header(), failed, failed], artifact_dir)


async def test_platform_and_registry_exports(
    store: Store, artifact_dir: Path, tmp_path: Path
) -> None:
    records: list[ContractRecord] = [
        header(),
        EntityRecord(ref="x", type=EntityType.PLATFORM, value="X.com"),
        EntityRecord(ref="twitter", type=EntityType.PLATFORM, value="Twitter"),
        EntityRecord(ref="email", type=EntityType.EMAIL, value="a@example.com"),
        RelationRecord(type=RelationType.HAS_ACCOUNT_ON, source=ref("email"), target=ref("x")),
        EntityRecord(
            ref="org", type=EntityType.ORGANIZATION, value="Acme", identifiers=("gb-coh:123",)
        ),
    ]
    summary = await ingest(store, metadata(), records, artifact_dir=artifact_dir)
    assert len(summary.new_entities) == 3
    project = tmp_path / "project"
    graph = json.loads(await export_json(project))
    platform, _, org = graph["entities"]
    assert platform["value"] == "twitter"
    assert platform["attributes"]["display_name"] == "X"
    assert org["identifiers"] == ["gb-coh:00000123"]
    assert graph["relations"][0]["type"] == "has_account_on"
    xml = await export_graphml(project)
    assert all(value in xml for value in ("platform", "has_account_on", "gb-coh:00000123"))


async def test_two_reports_of_a_breach_are_one_entity_in_both_exports(
    store: Store, artifact_dir: Path, tmp_path: Path
) -> None:
    def report(email: str, breach: str) -> list[ContractRecord]:
        return [
            header(),
            EntityRecord(ref="email", type=EntityType.EMAIL, value=email),
            EntityRecord(
                ref="breach",
                type=EntityType.BREACH,
                value=breach,
                attributes={"date": "2013-10-04", "domain": "adobe.com"},
            ),
            RelationRecord(type=RelationType.EXPOSED_IN, source=ref("email"), target=ref("breach")),
        ]

    first = await ingest(
        store, metadata(), report("a@example.com", "Adobe"), artifact_dir=artifact_dir
    )
    second = await ingest(
        store, metadata(), report("b@example.com", "adobe"), artifact_dir=artifact_dir
    )

    project = tmp_path / "project"
    graph = json.loads(await export_json(project))
    [breach] = [entity for entity in graph["entities"] if entity["type"] == "breach"]
    assert breach["value"] == "Adobe"
    assert breach["normalized_key"] == "adobe"
    assert breach["attributes"] == {"date": "2013-10-04", "domain": "adobe.com"}
    assert breach["evidence"] == [str(first.evidence), str(second.evidence)]
    assert [(r["type"], r["target"]) for r in graph["relations"]] == [
        ("exposed_in", breach["id"])
    ] * 2

    xml = ET.fromstring(await export_graphml(project))  # noqa: S314
    ns = "{http://graphml.graphdrawing.org/xmlns}"
    types = [d.text for d in xml.iter(f"{ns}data") if d.get("key") in ("n_type", "e_type")]
    assert types == ["email", "breach", "email", "exposed_in", "exposed_in"]


@pytest.mark.parametrize(
    "record",
    [
        EntityRecord(ref="x", type=EntityType.PLATFORM, value="AbCdEfGh"),
        EntityRecord(ref="x", type=EntityType.BREACH, value="AbCdEfGh"),
        EntityRecord(
            ref="org",
            type=EntityType.ORGANIZATION,
            value="Acme",
            identifiers=("rir-org:arin:AbCdEfGh",),
        ),
    ],
)
async def test_identifier_normalization_cannot_hide_a_secret(
    tmp_path: Path, artifact_dir: Path, record: EntityRecord
) -> None:
    from vante.redaction import Redactor

    async with await Store.open(tmp_path, redactor=Redactor({"keys.example": "AbCdEfGh"})) as store:
        async with store.write() as tx:
            await tx.add_investigation(INVESTIGATION)
        error = await refused(store, metadata(), [header(), record], artifact_dir)
        assert "AbCdEfGh" not in str(error)
