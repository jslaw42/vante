"""How claims become facts or don't: proposing, confirming and rejecting."""

import pytest
from store_support import INVESTIGATION, analyst_input, entity, propose

from vante.schema import Entity, EntityType, IdKind, RelationType, VanteId
from vante.store import (
    AnalystInput,
    Claim,
    ClaimStatus,
    Relation,
    Store,
    StoredRelation,
    StoreError,
    UnknownIdError,
)


async def test_a_claimed_entity_is_not_an_entity_until_confirmed(store: Store) -> None:
    page = await analyst_input(store, "page capture")
    jane = Entity(type=EntityType.PERSON, value="Jane Doe", attributes={"role": "CFO"})

    async with store.write() as tx:
        claim = await tx.propose_claim(
            jane,
            investigation=INVESTIGATION,
            confidence=0.7,
            rationale="named as CFO on the team page",
            evidence=[page],
        )

    assert claim.id.kind is IdKind.CLAIM
    assert claim == Claim(
        id=claim.id,
        asserts=jane,
        confidence=0.7,
        rationale="named as CFO on the team page",
        evidence=(page,),
        status=ClaimStatus.PROPOSED,
        fact=None,
        originating_investigation=INVESTIGATION,
        decided_at=None,
    )
    assert await store.get_claim(claim.id) == claim
    assert await store.claims(ClaimStatus.PROPOSED) == [claim]
    assert await store.claims(ClaimStatus.CONFIRMED) == []
    assert await store.find_entities(EntityType.PERSON, "Jane Doe") == []


async def test_a_claim_needs_evidence_and_a_confidence_from_0_to_1(store: Store) -> None:
    jane = Entity(type=EntityType.PERSON, value="Jane Doe")
    evidence = await analyst_input(store)

    async with store.write() as tx:
        with pytest.raises(StoreError, match="evidence"):
            await tx.propose_claim(
                jane, investigation=INVESTIGATION, confidence=0.5, rationale="because", evidence=[]
            )
        with pytest.raises(UnknownIdError, match="v99"):
            await tx.propose_claim(
                jane,
                investigation=INVESTIGATION,
                confidence=0.5,
                rationale="because",
                evidence=[VanteId(IdKind.EVIDENCE, 99)],
            )
        with pytest.raises(ValueError, match="confidence"):
            await tx.propose_claim(
                jane,
                investigation=INVESTIGATION,
                confidence=1.5,
                rationale="because",
                evidence=[evidence],
            )
        with pytest.raises(ValueError, match="rationale"):
            await tx.propose_claim(
                jane,
                investigation=INVESTIGATION,
                confidence=0.5,
                rationale=" ",
                evidence=[evidence],
            )

    assert await store.claims() == []


async def test_confirming_an_entity_claim_makes_it_a_fact(store: Store) -> None:
    page = await analyst_input(store, "page capture")
    claim = await propose(store, Entity(type=EntityType.PERSON, value="Jane Doe"), page)

    async with store.write() as tx:
        confirmed = await tx.confirm_claim(claim.id, investigation=INVESTIGATION, note="seen it")

    assert confirmed.status is ClaimStatus.CONFIRMED
    assert isinstance(confirmed.fact, VanteId)
    jane = await store.get_entity(confirmed.fact)
    assert (jane.type, jane.value) == (EntityType.PERSON, "Jane Doe")
    assert jane.evidence[0] == page
    [_, confirmation] = await store.evidence_for(jane.id)
    assert confirmation.record == AnalystInput(INVESTIGATION, f"confirmed {claim.id}: seen it")
    assert await store.claims(ClaimStatus.PROPOSED) == []
    assert await store.claims(ClaimStatus.CONFIRMED) == [confirmed]


async def test_confirming_a_claimed_hard_identifier_merges_it(store: Store) -> None:
    known = await entity(store, EntityType.EMAIL, "jane@acme.com")
    page = await analyst_input(store, "page capture")
    claim = await propose(store, Entity(type=EntityType.EMAIL, value="JANE@acme.com"), page)

    async with store.write() as tx:
        confirmed = await tx.confirm_claim(claim.id, investigation=INVESTIGATION)

    assert confirmed.fact == known.id
    [_, from_page, confirmation] = await store.evidence_for(known.id)
    assert from_page.id == page
    assert confirmation.record == AnalystInput(INVESTIGATION, f"confirmed {claim.id}")


async def test_rejecting_a_claim_keeps_it_and_makes_no_fact(store: Store) -> None:
    page = await analyst_input(store, "page capture")
    claim = await propose(store, Entity(type=EntityType.PERSON, value="Jane Doe"), page)

    async with store.write() as tx:
        rejected = await tx.reject_claim(claim.id, investigation=INVESTIGATION)

    assert rejected.decided_at is not None
    assert rejected == Claim(
        id=claim.id,
        asserts=claim.asserts,
        confidence=claim.confidence,
        rationale=claim.rationale,
        evidence=claim.evidence,
        status=ClaimStatus.REJECTED,
        fact=None,
        originating_investigation=INVESTIGATION,
        decided_at=rejected.decided_at,
    )
    assert await store.find_entities(EntityType.PERSON, "Jane Doe") == []


async def test_only_a_proposed_claim_can_be_decided(store: Store) -> None:
    page = await analyst_input(store, "page capture")
    claim = await propose(store, Entity(type=EntityType.PERSON, value="Jane Doe"), page)
    async with store.write() as tx:
        await tx.reject_claim(claim.id, investigation=INVESTIGATION)

    async with store.write() as tx:
        with pytest.raises(StoreError, match="rejected"):
            await tx.confirm_claim(claim.id, investigation=INVESTIGATION)
        with pytest.raises(StoreError, match="rejected"):
            await tx.reject_claim(claim.id, investigation=INVESTIGATION)
        with pytest.raises(UnknownIdError, match="c99"):
            await tx.reject_claim(VanteId(IdKind.CLAIM, 99), investigation=INVESTIGATION)


async def test_confirming_a_relation_claim_stores_the_relation(store: Store) -> None:
    jane = await entity(store, EntityType.PERSON, "Jane Doe")
    acme = await entity(store, EntityType.ORGANIZATION, "ACME Corp")
    page = await analyst_input(store, "page capture")
    employed = Relation(RelationType.EMPLOYED_BY, jane.id, acme.id, {"title": "CFO"})
    claim = await propose(store, employed, page)
    assert await store.relations_of(jane.id) == []

    async with store.write() as tx:
        confirmed = await tx.confirm_claim(claim.id, investigation=INVESTIGATION)

    [relation] = await store.relations_of(jane.id)
    assert (relation.type, relation.source, relation.target) == (
        RelationType.EMPLOYED_BY,
        jane.id,
        acme.id,
    )
    assert relation.attributes == {"title": "CFO"}
    assert relation.evidence[0] == page
    assert len(relation.evidence) == 2
    assert confirmed.fact == relation


async def test_a_relation_to_a_claimed_entity_waits_for_that_claim(store: Store) -> None:
    acme = await entity(store, EntityType.ORGANIZATION, "ACME Corp")
    page = await analyst_input(store, "page capture")
    jane_claim = await propose(store, Entity(type=EntityType.PERSON, value="Jane Doe"), page)
    employed_claim = await propose(
        store, Relation(RelationType.EMPLOYED_BY, jane_claim.id, acme.id), page
    )

    async with store.write() as tx:
        with pytest.raises(StoreError, match=f"confirm {jane_claim.id} first"):
            await tx.confirm_claim(employed_claim.id, investigation=INVESTIGATION)
        jane = await tx.confirm_claim(jane_claim.id, investigation=INVESTIGATION)
        employed = await tx.confirm_claim(employed_claim.id, investigation=INVESTIGATION)

    assert isinstance(employed.fact, StoredRelation)
    assert employed.fact.source == jane.fact
    assert employed.fact.target == acme.id


async def test_a_claimed_relation_must_be_allowed_in_a_claim(store: Store) -> None:
    jane = await entity(store, EntityType.PERSON, "Jane Doe")
    acme = await entity(store, EntityType.ORGANIZATION, "ACME Corp")
    one = await entity(store, EntityType.EMAIL, "jane@acme.com")
    two = await entity(store, EntityType.EMAIL, "jdoe@acme.com")
    page = await analyst_input(store, "page capture")

    async with store.write() as tx:
        for relation in (
            Relation(RelationType.SAME_AS, jane.id, acme.id),
            Relation(RelationType.SAME_AS, one.id, two.id),
            Relation(RelationType.SAME_AS, jane.id, jane.id),
            Relation(RelationType.EMPLOYED_BY, acme.id, jane.id),
        ):
            with pytest.raises(StoreError):
                await tx.propose_claim(
                    relation,
                    investigation=INVESTIGATION,
                    confidence=0.5,
                    rationale="r",
                    evidence=[page],
                )
