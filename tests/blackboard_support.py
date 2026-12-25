"""A blackboard over fake containers, and the seeds, leads and adapter runs it proposes from."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

from fake_containers import FakeContainerCli
from fake_registry import fixture_registry

from vante.adapters.base import AdapterManifest, InputEntity
from vante.adapters.registry import Registry
from vante.blackboard import (
    Blackboard,
    load_blackboard,
)
from vante.config import Config
from vante.ingest import AdapterRunMetadata, AdapterRunSummary, ingest
from vante.schema import (
    CONTRACT_VERSION,
    AdapterInfo,
    AdapterScope,
    ContractRecord,
    Entity,
    EntityRecord,
    EntityType,
    HeaderRecord,
)
from vante.specialists import AdapterEnvironment, Specialist
from vante.store import (
    Actor,
    AnalystInput,
    Lead,
    LeadState,
    LeadTransition,
    NewLead,
    Store,
    StoredEntity,
)

INVESTIGATION = "acme"


def specialist(name: str, *adapters: str) -> Specialist:
    """A specialist that accepts Domains and may use `adapters`."""
    return Specialist(
        name=name,
        description=f"{name} specialist",
        accepts=frozenset({EntityType.DOMAIN}),
        adapters=adapters,
        prompt=f"Run {', '.join(adapters)} and report.",
    )


async def blackboard(
    config: Config | None = None,
    *,
    catalog: dict[str, Specialist] | None = None,
    registry: Registry | None = None,
    containers: FakeContainerCli | None = None,
) -> Blackboard:
    """The blackboard over `catalog` (default: the built-in specialists) and `registry`."""
    environment = AdapterEnvironment(
        Config() if config is None else config,
        fixture_registry() if registry is None else registry,
        FakeContainerCli() if containers is None else containers,
        env={},
        uid=1000,
    )
    return await load_blackboard(environment, specialists=catalog)


async def add_seeds(store: Store, *seeds: Entity) -> list[StoredEntity]:
    """Seeds added to the investigation in one batch, as `vante inv new` adds them."""
    added = []
    async with store.write() as tx:
        for seed in seeds:
            evidence = await tx.record_evidence(AnalystInput(INVESTIGATION, f"seed {seed.value}"))
            stored = await tx.upsert_entity(seed, evidence=evidence)
            await tx.add_seed(INVESTIGATION, stored.id)
            added.append(stored)
    return added


def domain(value: str) -> Entity:
    return Entity(type=EntityType.DOMAIN, value=value)


STARTED = datetime(2026, 12, 18, 9, 0, tzinfo=UTC)


def manifest(name: str) -> AdapterManifest:
    return AdapterManifest(
        name=name,
        version="1.0.0",
        accepts=frozenset({EntityType.DOMAIN}),
        produces=frozenset({EntityType.DOMAIN, EntityType.IP}),
        scope=AdapterScope.PASSIVE,
        batch=True,
        timeout=timedelta(minutes=1),
        proxy=True,
        required_keys=frozenset(),
    )


async def run_adapter_output(
    store: Store, tmp_path: Path, adapter: str, inputs: list[StoredEntity], *found: Entity
) -> AdapterRunSummary:
    """Ingest an adapter run's output that found `found`, as `vante.runner` would."""
    records: list[ContractRecord] = [
        HeaderRecord(
            contract_version=CONTRACT_VERSION, adapter=AdapterInfo(name=adapter, version="1.0.0")
        )
    ]
    records += [
        EntityRecord(ref=f"r{n}", type=entity.type, value=entity.value)
        for n, entity in enumerate(found)
    ]
    run = AdapterRunMetadata(
        manifest=manifest(adapter),
        inputs=[InputEntity(id=e.id, type=e.type, value=e.value) for e in inputs],
        investigation=INVESTIGATION,
        started_at=STARTED,
        ended_at=STARTED + timedelta(seconds=1),
        command=f"{adapter} on {', '.join(e.value for e in inputs)}",
        egress="direct",
        endpoint=None,
        image_digest=None,
        exit_status=0,
    )
    artifact_dir = tmp_path / "artifacts-run"
    artifact_dir.mkdir(exist_ok=True)
    return await ingest(store, run, records, artifact_dir=artifact_dir)


async def run_in_lead(
    store: Store, tmp_path: Path, lead: Lead, adapter: str, *found: Entity
) -> AdapterRunSummary:
    """An adapter run of `lead`'s specialist on the lead's subjects, linked to the lead."""
    subjects = [await store.get_entity(s) for s in lead.subjects]
    summary = await run_adapter_output(store, tmp_path, adapter, subjects, *found)
    async with store.write() as tx:
        await tx.add_lead_run(lead.id, summary.evidence)
    return summary


async def running_lead(store: Store, subjects: list[StoredEntity], *, depth: int = 0) -> Lead:
    async with store.write() as tx:
        lead = await tx.create_lead(
            INVESTIGATION,
            NewLead("infra-mapper", [s.id for s in subjects], "map it", Actor.ANALYST, depth=depth),
        )
        await tx.transition_lead(lead.id, LeadTransition(LeadState.APPROVED, Actor.ANALYST))
        return await tx.transition_lead(lead.id, LeadTransition(LeadState.RUNNING, Actor.SYSTEM))
