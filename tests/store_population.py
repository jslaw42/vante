"""A generated project that uses every kind of row the store's list reads assemble."""

from datetime import UTC, datetime, timedelta

from store_support import INVESTIGATION

from vante.schema import Entity, EntityRecord, EntityType, RelationType, VanteId
from vante.store import (
    Actor,
    AdapterRun,
    AnalystInput,
    ArtifactRef,
    Claim,
    Relation,
    Store,
    StoredEntity,
    Transaction,
)

OTHER_INVESTIGATION = "other"
HUB = EntityRecord(
    ref="hub", type=EntityType.PERSON, value="Hub", identifiers=("gb-coh-officer:Hub",)
)
NAMESAKE = Entity(type=HUB.type, value=HUB.value)
START = datetime(2026, 12, 14, 9, 0, tzinfo=UTC)


async def populate(store: Store, rounds: int) -> tuple[VanteId, VanteId]:
    """Add `rounds` of the same rows and return the hub entity and the lead they belong to.

    Each round adds entities with attribute snapshots, registry identifiers and a merge, stored
    relations, and proposed, confirmed and rejected claims, in two investigations. The hub is
    linked to every round, so its evidence, relations and neighborhood grow too.
    """
    artifact = ArtifactRef(await store.put_artifact(b"answer"), "text/plain")
    async with store.write() as tx:
        await tx.add_investigation(OTHER_INVESTIGATION)
        first = await tx.record_evidence(AnalystInput(INVESTIGATION, "the hub"))
        hub = (await tx.upsert_registry_entity(HUB, evidence=first))[0].id
        lead = await tx.create_lead(
            INVESTIGATION,
            specialist="infra",
            subjects=[hub],
            rationale="look around",
            proposed_by=Actor.ANALYST,
        )
        for n in range(rounds):
            investigation = (INVESTIGATION, OTHER_INVESTIGATION)[n % 2]
            runs = [
                await tx.record_evidence(_run(investigation, adapter, n, artifact))
                for adapter in ("scanner", "resolver")
            ]
            if investigation == INVESTIGATION:
                await tx.add_lead_run(lead.id, runs[0])
            domain = await _add_infrastructure(tx, n, runs)
            person = await _add_merged_person(tx, n, runs[0], investigation)
            await tx.add_seed(investigation, person)
            await tx.upsert_registry_entity(HUB, evidence=runs[0])
            origin = lead.id if investigation == INVESTIGATION else None
            await _link_hub(tx, hub, domain, runs[1], investigation, origin)
            namesake = await _propose(tx, NAMESAKE, runs[1], investigation, origin)
            if n % 4 == 1:
                await tx.reject_claim(namesake.id, investigation=investigation)
            else:
                await tx.confirm_claim(namesake.id, investigation=investigation)
    return hub, lead.id


def _run(investigation: str, adapter: str, n: int, artifact: ArtifactRef) -> AdapterRun:
    started = START + timedelta(minutes=n)
    return AdapterRun(
        investigation=investigation,
        adapter=adapter,
        adapter_version="1.0",
        contract_version="1.0",
        image_digest=None,
        command=f"{adapter} {n}",
        started_at=started,
        ended_at=started,
        egress="direct",
        endpoint=None,
        exit_status=0,
        artifacts=(artifact,),
    )


async def _add_infrastructure(tx: Transaction, n: int, runs: list[VanteId]) -> StoredEntity:
    """A domain that resolves to an IP on which both adapters left a snapshot."""
    domain = await tx.upsert_entity(
        Entity(type=EntityType.DOMAIN, value=f"d{n}.example"), evidence=runs[0]
    )
    address = f"10.{n >> 16 & 255}.{n >> 8 & 255}.{n & 255}"
    [ip, _] = [
        await tx.upsert_entity(
            Entity(type=EntityType.IP, value=address, attributes={name: [n], "first": name}),
            evidence=run,
            snapshot_attributes={name},
        )
        for run, name in zip(runs, ("ports", "tags"), strict=True)
    ]
    relation = Relation(RelationType.RESOLVES_TO, domain.id, ip.id, {"ttl": n})
    await tx.upsert_relation(relation, evidence=runs[0])
    await tx.upsert_relation(relation, evidence=runs[1])
    return domain


async def _add_merged_person(
    tx: Transaction, n: int, evidence: VanteId, investigation: str
) -> VanteId:
    """Two registry persons merged into one; return the ID that was merged away."""
    [survivor, merged] = [
        (
            await tx.upsert_registry_entity(
                EntityRecord(
                    ref="p",
                    type=EntityType.PERSON,
                    value=f"Person {n} {alias}",
                    identifiers=(f"gb-coh-officer:{alias}{n}",),
                ),
                evidence=evidence,
            )
        )[0].id
        for alias in ("Ab", "Cd")
    ]
    same = Relation(RelationType.SAME_AS, survivor, merged)
    claim = await _propose(tx, same, evidence, investigation, None)
    preview = await tx.merge_preview(claim.id)
    await tx.confirm_claim(claim.id, investigation=investigation, merge=preview)
    return merged


async def _link_hub(
    tx: Transaction,
    hub: VanteId,
    domain: StoredEntity,
    evidence: VanteId,
    investigation: str,
    origin: VanteId | None,
) -> None:
    """The hub owns the domain, by a confirmed claim; two more claims stay without a fact."""
    owns = Relation(RelationType.OWNS, hub, domain.id)
    claim = await _propose(tx, owns, evidence, investigation, origin)
    await tx.confirm_claim(claim.id, investigation=investigation)
    email = Entity(type=EntityType.EMAIL, value=f"info@{domain.value}")
    claimed = await _propose(tx, email, evidence, investigation, origin)
    await _propose(
        tx, Relation(RelationType.OWNS, hub, claimed.id), evidence, investigation, origin
    )


async def _propose(
    tx: Transaction,
    asserts: Entity | Relation,
    evidence: VanteId,
    investigation: str,
    lead: VanteId | None,
) -> Claim:
    proposal = await tx.propose_claim_with_outcome(
        asserts,
        investigation=investigation,
        confidence=0.7,
        rationale="it looks that way",
        evidence=[evidence],
        originating_lead=lead,
    )
    return proposal.claim
