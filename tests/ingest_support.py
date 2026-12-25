"""One fake adapter's run and its records, for the ingest tests."""

import hashlib
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from vante.adapters.base import AdapterManifest, InputEntity
from vante.ingest import AdapterRunMetadata, IngestError, ingest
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
    RefEndpoint,
)
from vante.store import (
    AnalystInput,
    Store,
)

INVESTIGATION = "acme"
STARTED = datetime(2026, 12, 16, 9, 0, tzinfo=UTC)
ENDED = STARTED + timedelta(seconds=3)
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


def claimed(record: EntityRecord | ClaimedRelationRecord) -> ClaimRecord:
    return ClaimRecord(asserts=record, confidence=0.5, rationale="the page says so")


def artifact(directory: Path, path: str, content: bytes, media_type: str) -> ArtifactRecord:
    """Write an artifact file the way an adapter does and return the record declaring it."""
    file = directory / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_bytes(content)
    return ArtifactRecord(
        sha256=hashlib.sha256(content).hexdigest(), path=path, media_type=media_type
    )
