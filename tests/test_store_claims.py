"""Claim origins and idempotent proposals (M4): retries, reuse and preserved decisions."""

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from vante.schema import Entity, EntityType, RelationType, VanteId
from vante.store import (
    AnalystInput,
    Claim,
    ClaimProposal,
    ClaimStatus,
    ProposalOutcome,
    Relation,
    Store,
    StoreError,
)

ACME = "acme"
OTHER = "globex-review"

DOMAIN = Entity(type=EntityType.DOMAIN, value="example.org")
JANE = Entity(type=EntityType.PERSON, value="Jane Doe")


@pytest.fixture
async def store(tmp_path: Path) -> AsyncIterator[Store]:
    async with await Store.open(tmp_path) as store:
        async with store.write() as tx:
            await tx.add_investigation(ACME)
            await tx.add_investigation(OTHER)
        yield store


async def message(store: Store, text: str, investigation: str = ACME) -> VanteId:
    async with store.write() as tx:
        return await tx.record_evidence(AnalystInput(investigation, text))


async def propose(
    store: Store,
    asserts: Entity | Relation,
    evidence: list[VanteId],
    *,
    investigation: str = ACME,
    key: str | None = None,
) -> Claim:
    async with store.write() as tx:
        return await tx.propose_claim(
            asserts,
            investigation=investigation,
            confidence=0.8,
            rationale="the analyst said so",
            evidence=evidence,
            proposal_key=key,
        )


async def test_a_claim_records_its_originating_investigation_apart_from_its_evidence(
    store: Store,
) -> None:
    said_in_acme = await message(store, "Jane Doe works at Acme")

    claim = await propose(store, JANE, [said_in_acme], investigation=OTHER)

    assert claim.originating_investigation == OTHER
    assert (await store.get_claim(claim.id)).originating_investigation == OTHER
    evidence = await store.get_evidence(said_in_acme)
    assert evidence.record.investigation == ACME


async def test_retrying_a_proposal_returns_the_original_claim_even_after_a_decision(
    store: Store,
) -> None:
    said = await message(store, "Jane Doe works at Acme")
    original = await propose(store, JANE, [said], key="toolu_01")
    async with store.write() as tx:
        await tx.reject_claim(original.id, investigation=ACME)

    retried = await propose(store, JANE, [said], key="toolu_01")

    assert retried.id == original.id
    assert retried.status is ClaimStatus.REJECTED
    assert [claim.id for claim in await store.claims()] == [original.id]


async def test_a_proposal_key_cannot_stand_for_a_changed_assertion_or_evidence(
    store: Store,
) -> None:
    said = await message(store, "Jane Doe works at Acme")
    later = await message(store, "Jane Doe is the CFO")
    original = await propose(store, JANE, [said], key="toolu_01")

    with pytest.raises(StoreError, match="toolu_01"):
        await propose(
            store, Entity(type=EntityType.PERSON, value="John Doe"), [said], key="toolu_01"
        )
    with pytest.raises(StoreError, match="toolu_01"):
        await propose(store, JANE, [said, later], key="toolu_01")

    assert [claim.id for claim in await store.claims()] == [original.id]


async def test_an_equivalent_pending_claim_on_the_same_evidence_is_reused(store: Store) -> None:
    said = await message(store, "Acme uses example.org")
    first = await propose(store, DOMAIN, [said], key="toolu_01")

    again = await propose(store, DOMAIN, [said], investigation=OTHER, key="toolu_02")
    retried = await propose(store, DOMAIN, [said], investigation=OTHER, key="toolu_02")

    assert again.id == retried.id == first.id
    assert again.originating_investigation == ACME
    assert [claim.id for claim in await store.claims()] == [first.id]


async def test_distinct_messages_and_changed_assertions_make_distinct_claims(
    store: Store,
) -> None:
    said = await message(store, "Jane Doe works at Acme")
    repeated = await message(store, "Jane Doe works at Acme")
    first = await propose(store, JANE, [said])

    from_another_message = await propose(store, JANE, [repeated])
    on_more_evidence = await propose(store, JANE, [said, repeated])
    with_attributes = await propose(
        store, Entity(type=EntityType.PERSON, value="Jane Doe", attributes={"role": "CFO"}), [said]
    )

    ids = {first.id, from_another_message.id, on_more_evidence.id, with_attributes.id}
    assert len(ids) == 4


async def test_proposing_a_rejected_assertion_again_never_reopens_it(store: Store) -> None:
    said = await message(store, "Acme uses example.org")
    rejected = await propose(store, DOMAIN, [said], key="toolu_01")
    async with store.write() as tx:
        await tx.reject_claim(rejected.id, investigation=ACME)

    same_evidence = await propose(store, DOMAIN, [said], key="toolu_02")
    new_evidence = await propose(store, DOMAIN, [await message(store, "Acme owns example.org")])

    assert same_evidence.id == rejected.id
    assert same_evidence.status is ClaimStatus.REJECTED
    assert new_evidence.id != rejected.id
    assert new_evidence.status is ClaimStatus.PROPOSED
    assert (await store.get_claim(rejected.id)).status is ClaimStatus.REJECTED


async def test_concurrent_retries_store_one_claim(store: Store, tmp_path: Path) -> None:
    said = await message(store, "Jane Doe works at Acme")

    async with await Store.open(tmp_path) as second_store:
        results = await asyncio.gather(
            *(propose(store, JANE, [said], key="toolu_01") for _ in range(4)),
            *(propose(second_store, JANE, [said], key="toolu_01") for _ in range(4)),
        )

    assert {claim.id for claim in results} == {results[0].id}
    assert [claim.id for claim in await store.claims()] == [results[0].id]


async def test_soft_entities_with_equal_names_stay_distinct_in_claims(store: Store) -> None:
    said = await message(store, "Jane Doe works at Acme")
    async with store.write() as tx:
        jane = await tx.upsert_entity(JANE, evidence=said)
        namesake = await tx.upsert_entity(JANE, evidence=said)
        acme = await tx.upsert_entity(
            Entity(type=EntityType.ORGANIZATION, value="Acme"), evidence=said
        )

    works = await propose(store, Relation(RelationType.EMPLOYED_BY, jane.id, acme.id), [said])
    namesake_works = await propose(
        store, Relation(RelationType.EMPLOYED_BY, namesake.id, acme.id), [said]
    )
    claimed_jane = await propose(store, JANE, [said])

    assert jane.id != namesake.id
    assert works.id != namesake_works.id
    assert claimed_jane.fact is None
    assert len(await store.claims()) == 3


async def test_a_retry_names_a_merged_entity_through_its_redirect(store: Store) -> None:
    said = await message(store, "Jane Doe works at Acme")
    async with store.write() as tx:
        jane = await tx.upsert_entity(JANE, evidence=said)
        j_doe = await tx.upsert_entity(
            Entity(type=EntityType.PERSON, value="J. Doe"), evidence=said
        )
        acme = await tx.upsert_entity(
            Entity(type=EntityType.ORGANIZATION, value="Acme"), evidence=said
        )
    works = await propose(
        store, Relation(RelationType.EMPLOYED_BY, j_doe.id, acme.id), [said], key="toolu_01"
    )
    same = await propose(store, Relation(RelationType.SAME_AS, jane.id, j_doe.id), [said])
    async with store.write() as tx:
        await tx.confirm_claim(same.id, investigation=ACME, merge=await tx.merge_preview(same.id))

    retried = await propose(
        store, Relation(RelationType.EMPLOYED_BY, jane.id, acme.id), [said], key="toolu_01"
    )

    assert retried.id == works.id


async def test_a_retry_returns_a_relation_claim_after_its_claimed_endpoint_was_rejected(
    store: Store,
) -> None:
    said = await message(store, "Jane Doe works at Acme")
    async with store.write() as tx:
        acme = await tx.upsert_entity(
            Entity(type=EntityType.ORGANIZATION, value="Acme"), evidence=said
        )
    jane = await propose(store, JANE, [said], key="toolu_01")
    works = await propose(
        store, Relation(RelationType.EMPLOYED_BY, jane.id, acme.id), [said], key="toolu_02"
    )
    async with store.write() as tx:
        await tx.reject_claim(jane.id, investigation=ACME)

    retried = await propose(
        store, Relation(RelationType.EMPLOYED_BY, jane.id, acme.id), [said], key="toolu_02"
    )

    assert retried.id == works.id
    with pytest.raises(StoreError, match="rejected"):
        await propose(store, Relation(RelationType.EMPLOYED_BY, jane.id, acme.id), [said])


async def test_two_namesakes_in_one_message_have_independent_decisions(store: Store) -> None:
    said = await message(store, "Jane Doe the CEO met Jane Doe the plumber")
    first = await propose(store, JANE, [said], key="ceo")
    second = await propose(store, JANE, [said], key="plumber")
    assert first.id != second.id
    async with store.write() as tx:
        await tx.reject_claim(first.id, investigation=ACME)
    assert (await propose(store, JANE, [said], key="ceo")).status is ClaimStatus.REJECTED
    assert (await propose(store, JANE, [said], key="plumber")).status is ClaimStatus.PROPOSED


async def test_equivalent_hard_identifiers_reuse_the_pending_claim(store: Store) -> None:
    said = await message(store, "Acme uses EXAMPLE.org")
    first = await propose(store, DOMAIN, [said], key="first")
    alias = Entity(type=EntityType.DOMAIN, value="EXAMPLE.org")
    assert (await propose(store, alias, [said], key="second")).id == first.id


async def record_message(store: Store, key: str, text: str, investigation: str = ACME) -> VanteId:
    async with store.write() as tx:
        return await tx.record_analyst_message(investigation, key=key, text=text)


async def test_one_chat_message_is_stored_once_as_analyst_input(store: Store) -> None:
    first = await record_message(store, "m1", "Jane Doe works at Acme")
    again = await record_message(store, "m1", "Jane Doe works at Acme")
    other = await record_message(store, "m2", "Jane Doe works at Acme")
    elsewhere = await record_message(store, "m1", "Jane Doe works at Acme", investigation=OTHER)

    assert again == first
    assert len({first, other, elsewhere}) == 3
    evidence = await store.get_evidence(first)
    assert evidence.record == AnalystInput(ACME, "Jane Doe works at Acme")
    assert (await store.get_evidence(elsewhere)).record == AnalystInput(
        OTHER, "Jane Doe works at Acme"
    )


async def test_a_message_key_cannot_stand_for_different_text(store: Store) -> None:
    await record_message(store, "m1", "Jane Doe works at Acme")

    with pytest.raises(StoreError, match="m1"):
        await record_message(store, "m1", "John Roe works at Globex")


@pytest.mark.parametrize(("key", "text"), [(" ", "Jane Doe"), ("m1", " ")])
async def test_a_message_needs_a_key_and_text(store: Store, key: str, text: str) -> None:
    with pytest.raises(ValueError, match="blank"):
        await record_message(store, key, text)
    assert await store.list_evidence() == []


async def test_a_proposal_key_looks_up_its_claim_in_its_investigation(store: Store) -> None:
    said = await message(store, "Jane Doe works at Acme")
    claim = await propose(store, JANE, [said], key="call-1")

    assert await store.proposed_claim(ACME, "call-1") == claim
    assert await store.proposed_claim(ACME, "call-2") is None
    assert await store.proposed_claim(OTHER, "call-1") is None


async def propose_with_outcome(
    store: Store,
    asserts: Entity | Relation,
    evidence: list[VanteId],
    *,
    investigation: str = ACME,
    key: str | None = None,
) -> ClaimProposal:
    async with store.write() as tx:
        return await tx.propose_claim_with_outcome(
            asserts,
            investigation=investigation,
            confidence=0.8,
            rationale="the analyst said so",
            evidence=evidence,
            proposal_key=key,
        )


async def test_a_proposal_says_whether_it_stored_a_new_claim_or_reused_one(
    store: Store,
) -> None:
    said = await message(store, "Acme uses example.org")

    first = await propose_with_outcome(store, DOMAIN, [said], key="toolu_01")
    retried = await propose_with_outcome(store, DOMAIN, [said], key="toolu_01")
    equivalent = await propose_with_outcome(store, DOMAIN, [said], investigation=OTHER, key="k2")
    async with store.write() as tx:
        await tx.reject_claim(first.claim.id, investigation=OTHER)
    after_decision = await propose_with_outcome(store, DOMAIN, [said], key="toolu_03")

    assert [p.outcome for p in (first, retried, equivalent, after_decision)] == [
        ProposalOutcome.NEW,
        ProposalOutcome.RETRY,
        ProposalOutcome.EQUIVALENT,
        ProposalOutcome.EQUIVALENT,
    ]
    assert {p.claim.id for p in (first, retried, equivalent, after_decision)} == {first.claim.id}
    assert after_decision.claim.status is ClaimStatus.REJECTED
