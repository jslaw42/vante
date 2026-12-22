"""Ingest: one adapter run's contract records into the store, all or nothing (ADR-0016)."""

import hashlib
import json
import xml.etree.ElementTree as ET
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx2
import pytest
from test_adapters_dns import RESOLVER, replay_fixtures

from vante.adapters.base import AdapterManifest, AdapterRunError, InputEntity, RunContext
from vante.adapters.dns import DnsAdapter
from vante.config import DnsSettings
from vante.export import export_graphml, export_json
from vante.ingest import AdapterRunMetadata, AdapterRunSummary, IngestError, ingest
from vante.schema import (
    CONTRACT_VERSION,
    AdapterInfo,
    AdapterScope,
    ArtifactRecord,
    ClaimedRelationRecord,
    ClaimRecord,
    ContractRecord,
    Entity,
    EntityRecord,
    EntityType,
    HeaderRecord,
    IdEndpoint,
    RefEndpoint,
    RelationRecord,
    RelationType,
    VanteId,
    parse_record,
)
from vante.store import (
    AdapterRun,
    AnalystInput,
    ArtifactRef,
    ClaimStatus,
    Relation,
    Store,
    StoredRelation,
    Transaction,
    UnknownIdError,
)

INVESTIGATION = "acme"
STARTED = datetime(2026, 12, 16, 9, 0, tzinfo=UTC)
ENDED = STARTED + timedelta(seconds=3)
OURS_MAJOR, OURS_MINOR = (int(part) for part in CONTRACT_VERSION.split("."))
ACME = EntityRecord(ref="acme", type=EntityType.DOMAIN, value="acme.com")

MANIFEST = AdapterManifest(
    name="fake",
    version="1.2.3",
    accepts=frozenset({EntityType.DOMAIN}),
    produces=frozenset(
        {
            EntityType.DOMAIN,
            EntityType.IP,
            EntityType.EMAIL,
            EntityType.PERSON,
            EntityType.PLATFORM,
            EntityType.BREACH,
            EntityType.ORGANIZATION,
        }
    ),
    scope=AdapterScope.PASSIVE,
    batch=True,
    timeout=timedelta(minutes=1),
    proxy=True,
    required_keys=frozenset(),
)


@pytest.fixture
async def store(tmp_path: Path) -> AsyncIterator[Store]:
    project = tmp_path / "project"
    project.mkdir()
    async with await Store.open(project) as store:
        async with store.write() as tx:
            await tx.add_investigation(INVESTIGATION)
        yield store


@pytest.fixture
def artifact_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "run"
    directory.mkdir()
    return directory


def metadata(
    inputs: tuple[InputEntity, ...] = (), *, endpoint: str | None = None
) -> AdapterRunMetadata:
    return AdapterRunMetadata(
        manifest=MANIFEST,
        inputs=inputs,
        investigation=INVESTIGATION,
        started_at=STARTED,
        ended_at=ENDED,
        command="fake lookup acme.com",
        egress="direct",
        endpoint=endpoint,
        image_digest=None,
        exit_status=0,
    )


async def seed(store: Store, entity_type: EntityType, value: str) -> InputEntity:
    """Store an entity the analyst gave, to be an adapter run's input."""
    async with store.write() as tx:
        evidence = await tx.record_evidence(AnalystInput(INVESTIGATION, f"seed {value}"))
        stored = await tx.upsert_entity(Entity(type=entity_type, value=value), evidence=evidence)
    return InputEntity(id=stored.id, type=entity_type, value=value)


async def refused(
    store: Store, run: AdapterRunMetadata, records: list[ContractRecord], artifact_dir: Path
) -> IngestError:
    """Ingest records that must be refused; check nothing was written and return the error."""
    before = await store.snapshot()
    with pytest.raises(IngestError) as caught:
        await ingest(store, run, records, artifact_dir=artifact_dir)
    assert await store.snapshot() == before
    return caught.value


def ref(name: str) -> RefEndpoint:
    return RefEndpoint(ref=name)


def header(contract_version: str = CONTRACT_VERSION) -> HeaderRecord:
    return HeaderRecord(
        contract_version=contract_version, adapter=AdapterInfo(name="fake", version="1.2.3")
    )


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


async def test_relations_link_refs_and_input_entities_even_before_the_ref_is_defined(
    store: Store, artifact_dir: Path
) -> None:
    acme = await seed(store, EntityType.DOMAIN, "acme.com")

    summary = await ingest(
        store,
        metadata((acme,)),
        [
            header(),
            RelationRecord(
                type=RelationType.RESOLVES_TO,
                source=IdEndpoint(id=acme.id),
                target=ref("ip"),
                attributes={"ttl": 300},
            ),
            RelationRecord(
                type=RelationType.ALIAS_OF, source=ref("www"), target=IdEndpoint(id=acme.id)
            ),
            EntityRecord(ref="ip", type=EntityType.IP, value="192.0.2.1"),
            EntityRecord(ref="www", type=EntityType.DOMAIN, value="www.acme.com"),
        ],
        artifact_dir=artifact_dir,
    )

    ip, www = summary.new_entities
    assert await store.relations_of(acme.id) == [
        StoredRelation(
            type=RelationType.RESOLVES_TO,
            source=acme.id,
            target=ip,
            attributes={"ttl": 300},
            evidence=(summary.evidence,),
        ),
        StoredRelation(
            type=RelationType.ALIAS_OF,
            source=www,
            target=acme.id,
            attributes={},
            evidence=(summary.evidence,),
        ),
    ]


async def test_a_relation_to_an_entity_that_is_not_an_input_of_the_run_is_refused(
    store: Store, artifact_dir: Path
) -> None:
    acme = await seed(store, EntityType.DOMAIN, "acme.com")
    other = await seed(store, EntityType.DOMAIN, "other.com")

    error = await refused(
        store,
        metadata((acme,)),
        [
            header(),
            EntityRecord(ref="ip", type=EntityType.IP, value="192.0.2.1"),
            RelationRecord(
                type=RelationType.RESOLVES_TO, source=IdEndpoint(id=other.id), target=ref("ip")
            ),
        ],
        artifact_dir,
    )

    assert error.line == 3
    assert f"{other.id} is not an input entity of this adapter run" in str(error)


async def test_a_relation_to_a_ref_no_entity_record_defines_is_refused(
    store: Store, artifact_dir: Path
) -> None:
    error = await refused(
        store,
        metadata(),
        [
            header(),
            EntityRecord(ref="acme", type=EntityType.DOMAIN, value="acme.com"),
            RelationRecord(type=RelationType.RESOLVES_TO, source=ref("acme"), target=ref("ip")),
        ],
        artifact_dir,
    )

    assert error.line == 3
    assert "no entity record has the ref 'ip'" in str(error)


async def test_a_relation_between_entity_types_its_type_does_not_allow_is_refused(
    store: Store, artifact_dir: Path
) -> None:
    acme = await seed(store, EntityType.DOMAIN, "acme.com")

    error = await refused(
        store,
        metadata((acme,)),
        [
            header(),
            EntityRecord(ref="ip", type=EntityType.IP, value="192.0.2.1"),
            RelationRecord(
                type=RelationType.RESOLVES_TO, source=ref("ip"), target=IdEndpoint(id=acme.id)
            ),
        ],
        artifact_dir,
    )

    assert error.line == 3
    assert "resolves_to is not allowed from ip to domain" in str(error)


async def test_a_subdomain_found_for_an_input_domain_is_stored_as_subdomain_of_it(
    store: Store, artifact_dir: Path
) -> None:
    acme = await seed(store, EntityType.DOMAIN, "acme.com")

    summary = await ingest(
        store,
        metadata((acme,)),
        [
            header(),
            EntityRecord(ref="api", type=EntityType.DOMAIN, value="api.dev.acme.com"),
            RelationRecord(
                type=RelationType.SUBDOMAIN_OF, source=ref("api"), target=IdEndpoint(id=acme.id)
            ),
        ],
        artifact_dir=artifact_dir,
    )

    [api] = summary.new_entities
    assert await store.relations_of(acme.id) == [
        StoredRelation(
            type=RelationType.SUBDOMAIN_OF,
            source=api,
            target=acme.id,
            attributes={},
            evidence=(summary.evidence,),
        )
    ]


@pytest.mark.parametrize(
    ("value", "why"),
    [
        ("evil.com", "evil.com is not a name under acme.com"),
        ("acme.com", "acme.com is not a name under acme.com"),
        ("notacme.com", "notacme.com is not a name under acme.com"),
    ],
)
async def test_subdomain_of_between_names_that_dont_nest_is_refused(
    store: Store, artifact_dir: Path, value: str, why: str
) -> None:
    acme = await seed(store, EntityType.DOMAIN, "acme.com")

    error = await refused(
        store,
        metadata((acme,)),
        [
            header(),
            EntityRecord(ref="other", type=EntityType.DOMAIN, value=value),
            RelationRecord(
                type=RelationType.SUBDOMAIN_OF, source=ref("other"), target=IdEndpoint(id=acme.id)
            ),
        ],
        artifact_dir,
    )

    assert error.line == 3
    assert why in str(error)


async def test_subdomain_of_from_a_domain_to_an_ip_is_refused(
    store: Store, artifact_dir: Path
) -> None:
    acme = await seed(store, EntityType.DOMAIN, "acme.com")

    error = await refused(
        store,
        metadata((acme,)),
        [
            header(),
            EntityRecord(ref="ip", type=EntityType.IP, value="192.0.2.1"),
            RelationRecord(
                type=RelationType.SUBDOMAIN_OF, source=IdEndpoint(id=acme.id), target=ref("ip")
            ),
        ],
        artifact_dir,
    )

    assert error.line == 3
    assert "subdomain_of is not allowed from domain to ip" in str(error)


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
    monkeypatch.setattr("vante.ingest.CONTRACT_VERSION", "1.0")

    summary = await ingest(store, metadata(), [header("1.4"), ACME], artifact_dir=artifact_dir)

    [evidence] = await store.evidence_for(summary.new_entities[0])
    assert isinstance(evidence.record, AdapterRun)
    assert evidence.record.contract_version == "1.4"


async def test_an_older_major_contract_version_is_refused(
    store: Store, artifact_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("vante.ingest.CONTRACT_VERSION", "2.0")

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


async def test_claims_are_proposed_on_the_run_evidence_and_may_point_to_claimed_entities(
    store: Store, artifact_dir: Path
) -> None:
    summary = await ingest(
        store,
        metadata(),
        [
            header(),
            ClaimRecord(
                asserts=ClaimedRelationRecord(
                    type=RelationType.REGISTERED, source=ref("jane"), target=ref("acme")
                ),
                confidence=0.6,
                rationale="the RDAP registrant name matches",
            ),
            ClaimRecord(
                asserts=EntityRecord(ref="jane", type=EntityType.PERSON, value="Jane Doe"),
                confidence=0.8,
                rationale="named on the imprint page",
            ),
            ACME,
        ],
        artifact_dir=artifact_dir,
    )

    [acme] = summary.new_entities
    person_claim, relation_claim = await store.claims()
    assert summary.claims == (person_claim.id, relation_claim.id)
    assert person_claim.asserts == Entity(type=EntityType.PERSON, value="Jane Doe")
    assert (person_claim.confidence, person_claim.rationale) == (0.8, "named on the imprint page")
    assert relation_claim.asserts == Relation(RelationType.REGISTERED, person_claim.id, acme)
    assert relation_claim.confidence == 0.6
    for claim in (person_claim, relation_claim):
        assert claim.status is ClaimStatus.PROPOSED
        assert claim.evidence == (summary.evidence,)
        assert claim.originating_investigation == INVESTIGATION
    assert await store.find_entities(EntityType.PERSON, "Jane Doe") == []


def claimed(record: EntityRecord | ClaimedRelationRecord) -> ClaimRecord:
    return ClaimRecord(asserts=record, confidence=0.5, rationale="the page says so")


async def test_a_fact_relation_to_a_claimed_entity_is_refused(
    store: Store, artifact_dir: Path
) -> None:
    error = await refused(
        store,
        metadata(),
        [
            header(),
            claimed(EntityRecord(ref="jane", type=EntityType.PERSON, value="Jane Doe")),
            ACME,
            RelationRecord(type=RelationType.OWNS, source=ref("jane"), target=ref("acme")),
        ],
        artifact_dir,
    )

    assert error.line == 4
    assert "'jane' is a claimed entity (line 2); a fact can't rest on a claim" in str(error)


async def test_same_as_is_claimed_between_soft_entities_but_refused_between_hard_ones(
    store: Store, artifact_dir: Path
) -> None:
    jane = EntityRecord(ref="jane", type=EntityType.PERSON, value="Jane Doe")
    doe = EntityRecord(ref="doe", type=EntityType.PERSON, value="J. Doe")
    summary = await ingest(
        store,
        metadata(),
        [
            header(),
            claimed(jane),
            ACME,
            claimed(doe),
            claimed(
                ClaimedRelationRecord(
                    type=RelationType.SAME_AS, source=ref("jane"), target=ref("doe")
                )
            ),
        ],
        artifact_dir=artifact_dir,
    )
    jane_claim, doe_claim, same_as = summary.claims
    assert (await store.get_claim(same_as)).asserts == Relation(
        RelationType.SAME_AS, jane_claim, doe_claim
    )

    error = await refused(
        store,
        metadata(),
        [
            header(),
            ACME,
            EntityRecord(ref="www", type=EntityType.DOMAIN, value="www.acme.com"),
            claimed(
                ClaimedRelationRecord(
                    type=RelationType.SAME_AS, source=ref("www"), target=ref("acme")
                )
            ),
        ],
        artifact_dir,
    )
    assert error.line == 4
    assert "same_as is not allowed from domain to domain" in str(error)


def artifact(directory: Path, path: str, content: bytes, media_type: str) -> ArtifactRecord:
    """Write an artifact file the way an adapter does and return the record declaring it."""
    file = directory / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_bytes(content)
    return ArtifactRecord(
        sha256=hashlib.sha256(content).hexdigest(), path=path, media_type=media_type
    )


async def test_artifacts_are_stored_and_listed_on_the_adapter_run_evidence(
    store: Store, artifact_dir: Path
) -> None:
    raw = artifact(artifact_dir, "raw/whois.txt", b"Registrant: ACME\n", "text/plain")
    parsed = artifact(artifact_dir, "parsed.json", b'{"registrant": "ACME"}', "application/json")

    summary = await ingest(
        store, metadata(), [header(), raw, ACME, parsed], artifact_dir=artifact_dir
    )

    evidence = await store.get_evidence(summary.evidence)
    assert isinstance(evidence.record, AdapterRun)
    assert evidence.record.artifacts == (
        ArtifactRef(raw.sha256, "text/plain"),
        ArtifactRef(parsed.sha256, "application/json"),
    )
    assert store.artifact_path(raw.sha256).read_bytes() == b"Registrant: ACME\n"
    assert store.artifact_path(parsed.sha256).read_bytes() == b'{"registrant": "ACME"}'


SECRET = b"outside the artifact directory"
SECRET_SHA256 = hashlib.sha256(SECRET).hexdigest()


def wrong_hash(directory: Path) -> ArtifactRecord:
    (directory / "raw.txt").write_bytes(b"what the adapter wrote")
    return ArtifactRecord(sha256=SECRET_SHA256, path="raw.txt", media_type="text/plain")


def missing(directory: Path) -> ArtifactRecord:
    return ArtifactRecord(sha256=SECRET_SHA256, path="raw.txt", media_type="text/plain")


def symlink_out(directory: Path) -> ArtifactRecord:
    outside = directory.parent / "secret.txt"
    outside.write_bytes(SECRET)
    (directory / "raw.txt").symlink_to(outside)
    return ArtifactRecord(sha256=SECRET_SHA256, path="raw.txt", media_type="text/plain")


def directory_out(directory: Path) -> ArtifactRecord:
    (directory.parent / "elsewhere").mkdir()
    (directory.parent / "elsewhere" / "secret.txt").write_bytes(SECRET)
    (directory / "sub").symlink_to(directory.parent / "elsewhere")
    return ArtifactRecord(sha256=SECRET_SHA256, path="sub/secret.txt", media_type="text/plain")


def not_a_file(directory: Path) -> ArtifactRecord:
    (directory / "raw.txt").mkdir()
    return ArtifactRecord(sha256=SECRET_SHA256, path="raw.txt", media_type="text/plain")


@pytest.mark.parametrize(
    ("declare", "message"),
    [
        (wrong_hash, "the SHA-256 of artifact 'raw.txt' is "),
        (missing, "artifact 'raw.txt' is not a file in the artifact directory"),
        (symlink_out, "artifact 'raw.txt' is outside the artifact directory"),
        (directory_out, "artifact 'sub/secret.txt' is outside the artifact directory"),
        (not_a_file, "artifact 'raw.txt' is not a file in the artifact directory"),
    ],
    ids=["wrong-hash", "missing", "symlink-out", "directory-out", "not-a-file"],
)
async def test_an_artifact_that_is_not_the_declared_file_in_the_artifact_directory_is_refused(
    store: Store,
    artifact_dir: Path,
    declare: Callable[[Path], ArtifactRecord],
    message: str,
) -> None:
    good = artifact(artifact_dir, "good.txt", b"fine", "text/plain")

    error = await refused(
        store, metadata(), [header(), good, declare(artifact_dir), ACME], artifact_dir
    )

    assert error.line == 3
    assert message in str(error)
    for sha256 in (good.sha256, SECRET_SHA256):
        with pytest.raises(UnknownIdError):
            store.artifact_path(sha256)


async def test_artifact_files_with_the_same_content_are_listed_once(
    store: Store, artifact_dir: Path
) -> None:
    first = artifact(artifact_dir, "a.json", b"{}", "application/json")
    second = artifact(artifact_dir, "b.json", b"{}", "application/json")

    summary = await ingest(store, metadata(), [header(), first, second], artifact_dir=artifact_dir)

    evidence = await store.get_evidence(summary.evidence)
    assert isinstance(evidence.record, AdapterRun)
    assert evidence.record.artifacts == (ArtifactRef(first.sha256, "application/json"),)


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


async def test_a_relation_to_an_input_entity_the_store_does_not_know_is_refused(
    store: Store, artifact_dir: Path
) -> None:
    ghost = InputEntity(id=VanteId.parse("e99"), type=EntityType.DOMAIN, value="ghost.com")

    error = await refused(
        store,
        metadata((ghost,)),
        [
            header(),
            EntityRecord(ref="ip", type=EntityType.IP, value="192.0.2.1"),
            RelationRecord(
                type=RelationType.RESOLVES_TO, source=IdEndpoint(id=ghost.id), target=ref("ip")
            ),
        ],
        artifact_dir,
    )

    assert error.line == 3
    assert "input entity e99 is not in the store" in str(error)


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


async def test_a_same_as_claim_from_an_entity_to_itself_is_refused(
    store: Store, artifact_dir: Path
) -> None:
    error = await refused(
        store,
        metadata(),
        [
            header(),
            claimed(EntityRecord(ref="jane", type=EntityType.PERSON, value="Jane Doe")),
            claimed(
                ClaimedRelationRecord(
                    type=RelationType.SAME_AS, source=ref("jane"), target=ref("jane")
                )
            ),
        ],
        artifact_dir,
    )

    assert error.line == 3
    assert "same_as needs two different entities" in str(error)


async def test_registry_matches_conflicts_and_confirmation(
    store: Store, artifact_dir: Path
) -> None:
    async def report(*ids: str) -> AdapterRunSummary:
        record = EntityRecord(ref="p", type=EntityType.PERSON, value="Jane", identifiers=ids)
        return await ingest(store, metadata(), [header("1.2"), record], artifact_dir=artifact_dir)

    (first,) = (await report("gb-coh-officer:Ab")).new_entities
    (second,) = (await report("gb-coh-officer:ab")).new_entities
    assert (await report("gb-coh-officer:Ab", "gb-coh-officer:Cd")).merged_entities == (first,)
    clash = await report("gb-coh-officer:ab", "gb-coh-officer:Cd")
    assert clash.merged_entities == (first,)
    assert clash.evidence in (await store.get_entity(first)).evidence
    assert clash.evidence not in (await store.get_entity(second)).evidence
    (claim,) = clash.claims
    assert (await store.get_claim(claim)).evidence == (clash.evidence,)
    preview = await store.merge_preview(claim)
    async with store.write() as tx:
        await tx.confirm_claim(claim, investigation=INVESTIGATION, merge=preview)
    assert (await store.get_entity(second)).identifiers == (
        "gb-coh-officer:Ab",
        "gb-coh-officer:Cd",
        "gb-coh-officer:ab",
    )
    assert (await report("gb-coh-officer:ab")).merged_entities == (first,)


async def test_a_rerun_reuses_a_french_officer_but_not_a_namesake_at_another_company(
    store: Store, artifact_dir: Path
) -> None:
    async def report(siren: str, name: str) -> AdapterRunSummary:
        records: list[ContractRecord] = [
            header(),
            EntityRecord(
                ref="company",
                type=EntityType.ORGANIZATION,
                value="Exemple SAS",
                identifiers=(f"fr-siren:{siren}",),
            ),
            EntityRecord(
                ref="officer",
                type=EntityType.PERSON,
                value=name,
                identifiers=(f"fr-officer:{siren}:{name}:1961-04",),
            ),
            RelationRecord(
                type=RelationType.OFFICER_OF, source=ref("officer"), target=ref("company")
            ),
        ]
        return await ingest(store, metadata(), records, artifact_dir=artifact_dir)

    first = await report("732829320", "Hélène Lefèvre")
    rerun = await report("732 829 320", "HELENE  LEFEVRE")
    elsewhere = await report("552100554", "Hélène Lefèvre")

    assert len(first.new_entities) == 2
    assert rerun.new_entities == ()
    assert rerun.merged_entities == first.new_entities
    assert len(elsewhere.new_entities) == 2
    assert elsewhere.merged_entities == elsewhere.claims == ()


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


async def test_exposed_in_from_anything_but_an_email_is_refused(
    store: Store, artifact_dir: Path
) -> None:
    breach = EntityRecord(ref="breach", type=EntityType.BREACH, value="Adobe")
    exposed = RelationRecord(type=RelationType.EXPOSED_IN, source=ref("acme"), target=ref("breach"))

    error = await refused(store, metadata(), [header(), ACME, breach, exposed], artifact_dir)

    assert error.line == 4
    assert "exposed_in" in str(error)


async def test_registry_matches_are_scoped_by_type_and_claim_each_other_owner(
    store: Store, artifact_dir: Path
) -> None:
    def officer(name: str, *ids: str) -> EntityRecord:
        return EntityRecord(ref=name, type=EntityType.ORGANIZATION, value=name, identifiers=ids)

    a, b, c = ("gb-coh-officer:A", "gb-coh-officer:B", "gb-coh-officer:C")
    prior = await ingest(
        store,
        metadata(),
        [
            header(),
            EntityRecord(ref="p", type=EntityType.PERSON, value="Jane", identifiers=(a,)),
            officer("one", a),
            officer("two", b),
            officer("three", c),
        ],
        artifact_dir=artifact_dir,
    )
    _, oldest, second, third = prior.new_entities
    result = await ingest(
        store, metadata(), [header(), officer("link", c, b, a)], artifact_dir=artifact_dir
    )
    assert result.merged_entities == (oldest,)
    assert [(await store.get_claim(i)).asserts for i in result.claims] == [
        Relation(RelationType.SAME_AS, oldest, second),
        Relation(RelationType.SAME_AS, oldest, third),
    ]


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


async def test_registry_reuse_makes_a_same_as_claim_redundant(
    store: Store, artifact_dir: Path
) -> None:
    company = EntityRecord(
        ref="org", type=EntityType.ORGANIZATION, value="Acme", identifiers=("gb-coh:123",)
    )
    prior = await ingest(store, metadata(), [header(), company], artifact_dir=artifact_dir)
    subject = InputEntity(id=prior.new_entities[0], type=company.type, value=company.value)
    claim = claimed(
        ClaimedRelationRecord(
            type=RelationType.SAME_AS, source=IdEndpoint(id=subject.id), target=ref("org")
        )
    )
    result = await ingest(
        store, metadata((subject,)), [header(), company, claim], artifact_dir=artifact_dir
    )
    assert result.merged_entities == (subject.id,)
    assert result.claims == ()
