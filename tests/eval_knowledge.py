"""A test persona's knowledge base built through the store, for the north-star eval's tests."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path

from evals.north_star.ground_truth import GroundTruth, load_ground_truth
from evals.north_star.observation import Observation
from vante.schema import (
    CONTRACT_VERSION,
    Entity,
    EntityRecord,
    EntityType,
    RelationType,
    Scope,
    SubjectOutcomeRecord,
    VanteId,
)
from vante.store import (
    Actor,
    AdapterRun,
    Claim,
    Lead,
    LeadState,
    Relation,
    Store,
    StoredEntity,
)

INVESTIGATION = "north-star"
EMAIL = "jane@acme.example"
LEI = "529900ACMECORP000042"
OTHER_LEI = "529900OTHERCORP00017"

PERSONA = f"""
seeds = ["email:{EMAIL}"]

[[entities]]
type = "domain"
value = "acme.example"

[[entities]]
type = "platform"
value = "github"

[[entities]]
type = "username"
value = "janedoe"

[[entities]]
type = "person"
value = "Jane Doe"

[[entities]]
type = "organization"
value = "Acme Corp"
aliases = ["ACME CORP LIMITED"]
identifiers = ["lei:{LEI}"]

[[entities]]
type = "ip"
value = "192.0.2.10"
required = false

[[relations]]
source = "email:{EMAIL}"
type = "in_domain"
target = "domain:acme.example"

[[relations]]
source = "email:{EMAIL}"
type = "has_account_on"
target = "platform:github"

[[relations]]
source = "person:Jane Doe"
type = "employed_by"
target = "organization:Acme Corp"

[[relations]]
source = "organization:Acme Corp"
type = "owns"
target = "domain:acme.example"
"""


def persona(directory: Path, text: str = PERSONA) -> GroundTruth:
    path = directory / "persona.toml"
    path.write_text(text)
    return load_ground_truth(path)


def named(entity_type: EntityType, value: str) -> Entity:
    return Entity(type=entity_type, value=value)


class Knowledge:
    """Writes facts, claims, decisions, leads and usage the way a run would."""

    def __init__(self, store: Store) -> None:
        self.store = store

    async def run(
        self,
        adapter: str = "email-domain",
        *,
        failed: tuple[VanteId, ...] = (),
        rate_limited: tuple[VanteId, ...] = (),
    ) -> VanteId:
        now = datetime.now(UTC)
        outcomes = tuple(
            SubjectOutcomeRecord(subject=subject, status=status)
            for status, subjects in (("failed", failed), ("rate_limited", rate_limited))
            for subject in subjects
        )
        async with self.store.write() as tx:
            return await tx.record_evidence(
                AdapterRun(
                    investigation=INVESTIGATION,
                    adapter=adapter,
                    adapter_version="1.0.0",
                    contract_version=CONTRACT_VERSION,
                    image_digest=None,
                    command=f"{adapter} (test)",
                    started_at=now,
                    ended_at=now,
                    egress="direct",
                    endpoint=None,
                    exit_status=0,
                    outcomes=outcomes,
                    subjects=(*failed, *rate_limited),
                )
            )

    async def seed(self) -> StoredEntity:
        async with self.store.write() as tx:
            added = await tx.seed(INVESTIGATION, named(EntityType.EMAIL, EMAIL), description="seed")
        return added.entity

    async def fact(
        self, entity: Entity, *, evidence: VanteId | None = None, identifiers: tuple[str, ...] = ()
    ) -> StoredEntity:
        cited = await self.run() if evidence is None else evidence
        async with self.store.write() as tx:
            if identifiers:
                record = EntityRecord(
                    ref="r", type=entity.type, value=entity.value, identifiers=identifiers
                )
                stored, _ = await tx.upsert_registry_entity(record, evidence=cited)
                return stored
            return await tx.upsert_entity(entity, evidence=cited)

    async def relation(self, source: VanteId, relation_type: RelationType, target: VanteId) -> None:
        evidence = await self.run()
        async with self.store.write() as tx:
            await tx.upsert_relation(Relation(relation_type, source, target), evidence=evidence)

    async def claim(self, asserts: Entity | Relation, evidence: VanteId | None = None) -> Claim:
        cited = await self.run("archive-page") if evidence is None else evidence
        async with self.store.write() as tx:
            return await tx.propose_claim(
                asserts,
                investigation=INVESTIGATION,
                confidence=0.8,
                rationale="the page says so",
                evidence=[cited],
            )

    async def confirm(self, claim: Claim) -> Claim:
        merge = None
        if isinstance(claim.asserts, Relation) and claim.asserts.type is RelationType.SAME_AS:
            merge = await self.store.merge_preview(claim.id)
        async with self.store.write() as tx:
            return await tx.confirm_claim(claim.id, investigation=INVESTIGATION, merge=merge)

    async def reject(self, claim: Claim) -> Claim:
        async with self.store.write() as tx:
            return await tx.reject_claim(claim.id, investigation=INVESTIGATION, reason="no")

    async def lead(
        self,
        *subjects: VanteId,
        specialist: str = "infra-mapper",
        scope: Scope = Scope.PASSIVE,
        to: tuple[LeadState, ...] = (),
        actor: Actor = Actor.ANALYST,
    ) -> Lead:
        async with self.store.write() as tx:
            lead = await tx.create_lead(
                INVESTIGATION,
                specialist=specialist,
                subjects=subjects,
                rationale="test",
                scope=scope,
                proposed_by=Actor.LEAD_AGENT,
            )
            for state in to:
                summary = "done" if state is LeadState.DONE else None
                lead = await tx.transition_lead(lead.id, state, actor=actor, result_summary=summary)
        return lead

    async def usage(self, role: str, tokens: tuple[int | None, int | None]) -> None:
        async with self.store.write() as tx:
            await tx.record_usage(
                INVESTIGATION,
                role=role,
                model="fake:model",
                input_tokens=tokens[0],
                output_tokens=tokens[1],
            )

    async def seen(self) -> Observation:
        return await Observation.read(self.store, INVESTIGATION)


@asynccontextmanager
async def knowledge(directory: Path) -> AsyncGenerator[Knowledge]:
    async with await Store.open(directory) as store:
        async with store.write() as tx:
            await tx.add_investigation(INVESTIGATION)
        yield Knowledge(store)
