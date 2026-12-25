"""Records the `AgentTools` tests start from."""

from datetime import UTC, datetime

from vante.schema import Entity, EntityType, RelationType, VanteId
from vante.store import (
    AdapterRun,
    AnalystInput,
    ArtifactRef,
    NewClaim,
    Relation,
    Store,
)

INVESTIGATION = "acme"


async def analyst_input(store: Store, description: str = "seed") -> VanteId:
    async with store.write() as tx:
        return await tx.record_evidence(AnalystInput(INVESTIGATION, description))


async def adapter_run(
    store: Store,
    adapter: str = "dns",
    endpoint: str = "https://dns.quad9.net/dns-query",
    artifacts: tuple[ArtifactRef, ...] = (),
) -> VanteId:
    moment = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
    async with store.write() as tx:
        return await tx.record_evidence(
            AdapterRun(
                investigation=INVESTIGATION,
                adapter=adapter,
                adapter_version="1.0.0",
                contract_version="1.0",
                image_digest=None,
                command=f"{adapter} acme.example",
                started_at=moment,
                ended_at=moment,
                egress="direct",
                endpoint=endpoint,
                exit_status=0,
                artifacts=artifacts,
            )
        )


async def add_entity(store: Store, entity_type: EntityType, value: str, evidence: VanteId) -> str:
    async with store.write() as tx:
        stored = await tx.upsert_entity(Entity(type=entity_type, value=value), evidence=evidence)
    return str(stored.id)


async def relate(
    store: Store, relation_type: RelationType, source: str, target: str, evidence: VanteId
) -> None:
    async with store.write() as tx:
        await tx.upsert_relation(
            Relation(relation_type, VanteId.parse(source), VanteId.parse(target)),
            evidence=evidence,
        )


async def merge(store: Store, survivor: str, merged: str, evidence: VanteId) -> None:
    async with store.write() as tx:
        claim = await tx.propose_claim(
            NewClaim(
                Relation(RelationType.SAME_AS, VanteId.parse(survivor), VanteId.parse(merged)),
                confidence=0.9,
                rationale="same person",
                evidence=[evidence],
            ),
            investigation=INVESTIGATION,
        )
        await tx.confirm_claim(
            claim.id, investigation=INVESTIGATION, merge=await tx.merge_preview(claim.id)
        )
