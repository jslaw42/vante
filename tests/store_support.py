"""Records that several store tests start from."""

from datetime import UTC, datetime

from vante.schema import Entity, EntityType, VanteId
from vante.store import AdapterRun, AnalystInput, Claim, Relation, Store, StoredEntity

INVESTIGATION = "acme"


async def analyst_input(store: Store, description: str = "the analyst typed it") -> VanteId:
    async with store.write() as tx:
        return await tx.record_evidence(AnalystInput(INVESTIGATION, description))


async def entity(store: Store, entity_type: EntityType, value: str) -> StoredEntity:
    """A stored entity resting on analyst input that names it."""
    evidence = await analyst_input(store, f"{entity_type} {value}")
    async with store.write() as tx:
        return await tx.upsert_entity(Entity(type=entity_type, value=value), evidence=evidence)


async def propose(store: Store, asserts: Entity | Relation, evidence: VanteId) -> Claim:
    async with store.write() as tx:
        return await tx.propose_claim(
            asserts,
            investigation=INVESTIGATION,
            confidence=0.8,
            rationale="it looks that way",
            evidence=[evidence],
        )


async def add_entity(
    store: Store, entity: Entity, *, investigation: str = INVESTIGATION
) -> VanteId:
    """Store `entity` with analyst input from `investigation`, in one write; return its ID."""
    async with store.write() as tx:
        evidence = await tx.record_evidence(AnalystInput(investigation, "seed"))
        stored = await tx.upsert_entity(entity, evidence=evidence)
    return stored.id


async def add_adapter_run(
    store: Store, adapter: str = "dns", *, investigation: str = INVESTIGATION
) -> VanteId:
    now = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
    async with store.write() as tx:
        return await tx.record_evidence(
            AdapterRun(
                investigation=investigation,
                adapter=adapter,
                adapter_version="1.0.0",
                contract_version="1.0",
                image_digest=None,
                command=f"{adapter} example.com",
                started_at=now,
                ended_at=now,
                egress="direct",
                endpoint="https://dns.quad9.net/dns-query",
                exit_status=0,
            )
        )
