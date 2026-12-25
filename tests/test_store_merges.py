"""Merging soft entities through a confirmed same_as claim (ADR-0017): preview, then commit.

The merge commits only against the preview the analyst saw. If the store moved on in
between, confirming fails without writing, so the analyst can review it again.
"""

from pathlib import Path

import pytest
from session_support import dump
from store_support import INVESTIGATION, analyst_input, propose

from vante.schema import Entity, EntityType, RelationType, VanteId
from vante.store import (
    Actor,
    AnalystInput,
    ClaimStatus,
    MergePreview,
    NewClaim,
    NewLead,
    Relation,
    Scope,
    Store,
    StoredEntity,
    StoredRelation,
    StoreError,
)

ACME = "acme"


async def said(store: Store, text: str) -> VanteId:
    async with store.write() as tx:
        return await tx.record_evidence(AnalystInput(ACME, text))


async def entity(store: Store, entity_type: EntityType, value: str) -> StoredEntity:
    evidence = await said(store, f"{entity_type} {value}")
    async with store.write() as tx:
        return await tx.upsert_entity(Entity(type=entity_type, value=value), evidence=evidence)


async def same_as(store: Store, one: VanteId, other: VanteId, evidence: VanteId) -> VanteId:
    async with store.write() as tx:
        claim = await tx.propose_claim(
            NewClaim(
                Relation(RelationType.SAME_AS, one, other),
                confidence=0.6,
                rationale="same photo",
                evidence=[evidence],
            ),
            investigation=ACME,
        )
    return claim.id


async def test_the_preview_names_both_entities_the_survivor_redirect_evidence_and_relations(
    store: Store,
) -> None:
    acme = await entity(store, EntityType.ORGANIZATION, "Acme Corp")
    jane = await entity(store, EntityType.PERSON, "Jane Doe")
    jd = await entity(store, EntityType.PERSON, "J. Doe")
    works = await said(store, "J. Doe works at Acme Corp")
    async with store.write() as tx:
        moved = await tx.upsert_relation(
            Relation(RelationType.EMPLOYED_BY, jd.id, acme.id), evidence=works
        )
    page = await said(store, "both names on one page")
    claim = await same_as(store, jd.id, jane.id, page)

    preview = await store.merge_preview(claim)

    assert preview == MergePreview(
        claim=claim,
        survivor=await store.get_entity(jane.id),
        merged=await store.get_entity(jd.id),
        evidence=(*jd.evidence, page),
        relations=(moved,),
    )
    assert preview.redirect == (jd.id, jane.id)
    async with store.write() as tx:
        assert await tx.merge_preview(claim) == preview


async def test_confirming_with_the_current_preview_merges_into_the_oldest_id(
    store: Store,
) -> None:
    jane = await entity(store, EntityType.PERSON, "Jane Doe")
    jd = await entity(store, EntityType.PERSON, "J. Doe")
    page = await said(store, "both names on one page")
    claim = await same_as(store, jd.id, jane.id, page)
    preview = await store.merge_preview(claim)

    async with store.write() as tx:
        confirmed = await tx.confirm_claim(claim, investigation=ACME, merge=preview)

    assert confirmed.status is ClaimStatus.CONFIRMED
    assert confirmed.fact == jane.id
    survivor = await store.get_entity(jd.id)
    assert survivor.id == jane.id
    assert set(preview.evidence) <= set(survivor.evidence)


async def test_a_same_as_claim_is_not_confirmed_without_its_preview(
    store: Store, tmp_path: Path
) -> None:
    jane = await entity(store, EntityType.PERSON, "Jane Doe")
    jd = await entity(store, EntityType.PERSON, "J. Doe")
    claim = await same_as(store, jane.id, jd.id, await said(store, "page"))
    before = dump(tmp_path / "project")

    with pytest.raises(StoreError, match="preview"):
        async with store.write() as tx:
            await tx.confirm_claim(claim, investigation=ACME)

    assert dump(tmp_path / "project") == before


async def test_a_preview_that_went_stale_refuses_the_merge_without_writing(
    store: Store, tmp_path: Path
) -> None:
    acme = await entity(store, EntityType.ORGANIZATION, "Acme Corp")
    jane = await entity(store, EntityType.PERSON, "Jane Doe")
    jd = await entity(store, EntityType.PERSON, "J. Doe")
    claim = await same_as(store, jane.id, jd.id, await said(store, "page"))
    preview = await store.merge_preview(claim)
    later = await said(store, "a lead found J. Doe's employer meanwhile")
    async with store.write() as tx:
        await tx.upsert_relation(Relation(RelationType.EMPLOYED_BY, jd.id, acme.id), evidence=later)
    before = dump(tmp_path / "project")

    with pytest.raises(StoreError, match="changed since"):
        async with store.write() as tx:
            await tx.confirm_claim(claim, investigation=ACME, merge=preview)

    assert dump(tmp_path / "project") == before
    fresh = await store.merge_preview(claim)
    assert fresh != preview
    async with store.write() as tx:
        await tx.confirm_claim(claim, investigation=ACME, merge=fresh)
    assert (await store.get_entity(jd.id)).id == jane.id


async def test_a_preview_of_another_claim_is_refused(store: Store) -> None:
    jane = await entity(store, EntityType.PERSON, "Jane Doe")
    jd = await entity(store, EntityType.PERSON, "J. Doe")
    page = await said(store, "page")
    claim = await same_as(store, jane.id, jd.id, page)
    other = await same_as(store, jd.id, jane.id, await said(store, "another page"))
    wrong = await store.merge_preview(other)

    with pytest.raises(StoreError, match="changed since"):
        async with store.write() as tx:
            await tx.confirm_claim(claim, investigation=ACME, merge=wrong)


async def test_only_a_proposed_same_as_with_confirmed_endpoints_has_a_preview(
    store: Store,
) -> None:
    jane = await entity(store, EntityType.PERSON, "Jane Doe")
    page = await said(store, "page")
    async with store.write() as tx:
        alias = await tx.propose_claim(
            NewClaim(
                Entity(type=EntityType.PERSON, value="J. Doe"),
                confidence=0.5,
                rationale="alias",
                evidence=[page],
            ),
            investigation=ACME,
        )
    claim = await same_as(store, jane.id, alias.id, page)

    with pytest.raises(StoreError, match=f"confirm {alias.id} first"):
        await store.merge_preview(claim)
    with pytest.raises(StoreError, match="not a same_as claim"):
        await store.merge_preview(alias.id)

    async with store.write() as tx:
        await tx.reject_claim(claim, investigation=ACME)
    with pytest.raises(StoreError, match="already rejected"):
        await store.merge_preview(claim)


async def test_after_earlier_merges_the_preview_says_nothing_is_left_to_merge(
    store: Store,
) -> None:
    one = await entity(store, EntityType.ORGANIZATION, "ACME")
    two = await entity(store, EntityType.ORGANIZATION, "ACME Corp")
    three = await entity(store, EntityType.ORGANIZATION, "ACME Corporation")
    page = await said(store, "page")
    first = await same_as(store, two.id, three.id, page)
    second = await same_as(store, one.id, two.id, page)
    redundant = await same_as(store, three.id, one.id, page)
    for claim in (first, second):
        preview = await store.merge_preview(claim)
        async with store.write() as tx:
            await tx.confirm_claim(claim, investigation=ACME, merge=preview)

    preview = await store.merge_preview(redundant)

    assert preview.merged is None
    assert preview.redirect is None
    assert preview.survivor.id == one.id
    async with store.write() as tx:
        confirmed = await tx.confirm_claim(redundant, investigation=ACME, merge=preview)
    assert confirmed.fact == one.id
    for old in (two.id, three.id):
        assert (await store.get_entity(old)).id == one.id


async def test_a_redirect_chain_resolves_seeds_and_lead_subjects_after_reopening(
    tmp_path: Path,
) -> None:
    async with await Store.open(tmp_path) as store:
        async with store.write() as tx:
            await tx.add_investigation(ACME)
        one = await entity(store, EntityType.PERSON, "Jane Doe")
        two = await entity(store, EntityType.PERSON, "J. Doe")
        three = await entity(store, EntityType.PERSON, "Jane D.")
        async with store.write() as tx:
            await tx.add_seed(ACME, three.id)
            lead = await tx.create_lead(
                ACME,
                NewLead(
                    "people",
                    [two.id, three.id],
                    "look",
                    scope=Scope.PASSIVE,
                    proposed_by=Actor.ANALYST,
                ),
            )
        page = await said(store, "page")
        for claim in (
            await same_as(store, two.id, three.id, page),
            await same_as(store, one.id, two.id, page),
        ):
            preview = await store.merge_preview(claim)
            async with store.write() as tx:
                await tx.confirm_claim(claim, investigation=ACME, merge=preview)

    async with await Store.open(tmp_path) as reopened:
        assert [e.id for e in await reopened.seeds(ACME)] == [one.id]
        assert (await reopened.get_lead(lead.id)).subjects == (one.id,)
        for old in (two.id, three.id):
            assert (await reopened.get_entity(old)).id == one.id
        async with reopened.write() as tx:
            assert not await tx.add_seed(ACME, two.id)


async def test_confirming_same_as_merges_into_the_older_entity(store: Store) -> None:
    acme = await entity(store, EntityType.ORGANIZATION, "ACME Corp")
    handle = await entity(store, EntityType.USERNAME, "jdoe")
    first, second = await analyst_input(store, "first"), await analyst_input(store, "second")
    async with store.write() as tx:
        jane = await tx.upsert_entity(
            Entity(type=EntityType.PERSON, value="Jane Doe", attributes={"born": 1980}),
            evidence=first,
        )
        await tx.upsert_relation(
            Relation(RelationType.EMPLOYED_BY, jane.id, acme.id), evidence=first
        )
        jd = await tx.upsert_entity(
            Entity(type=EntityType.PERSON, value="J. Doe", attributes={"born": 1981, "city": "X"}),
            evidence=second,
        )
        await tx.upsert_relation(
            Relation(RelationType.EMPLOYED_BY, jd.id, acme.id), evidence=second
        )
        await tx.upsert_relation(
            Relation(RelationType.USES_ALIAS, jd.id, handle.id), evidence=second
        )
    page = await analyst_input(store, "both names on one page")
    claim = await propose(store, Relation(RelationType.SAME_AS, jd.id, jane.id), page)

    async with store.write() as tx:
        confirmed = await tx.confirm_claim(
            claim.id, investigation=INVESTIGATION, merge=await tx.merge_preview(claim.id)
        )

    assert confirmed.fact == jane.id
    survivor = await store.get_entity(jane.id)
    assert await store.get_entity(jd.id) == survivor
    assert survivor.value == "Jane Doe"
    assert survivor.attributes == {"born": 1980, "city": "X"}
    assert survivor.evidence[:3] == (first, second, page)
    [*_, confirmation] = await store.evidence_for(jd.id)
    assert confirmation.record == AnalystInput(INVESTIGATION, f"confirmed {claim.id}")
    relations = await store.relations_of(jane.id)
    assert await store.relations_of(jd.id) == relations
    assert [(r.type, r.source, r.target, r.evidence) for r in relations] == [
        (RelationType.EMPLOYED_BY, jane.id, acme.id, (first, second)),
        (RelationType.USES_ALIAS, jane.id, handle.id, (second,)),
    ]
    assert await store.relations_of(acme.id) == relations[:1]
    assert await store.find_entities(EntityType.PERSON, "J. Doe") == [survivor]


async def test_a_merged_away_id_keeps_resolving_after_later_merges(store: Store) -> None:
    one = await entity(store, EntityType.ORGANIZATION, "ACME")
    two = await entity(store, EntityType.ORGANIZATION, "ACME Corp")
    three = await entity(store, EntityType.ORGANIZATION, "ACME Corporation")
    page = await analyst_input(store, "page capture")
    later = await propose(store, Relation(RelationType.SAME_AS, one.id, two.id), page)
    first = await propose(store, Relation(RelationType.SAME_AS, two.id, three.id), page)
    also = await propose(store, Relation(RelationType.SAME_AS, three.id, one.id), page)

    async with store.write() as tx:
        await tx.confirm_claim(
            first.id, investigation=INVESTIGATION, merge=await tx.merge_preview(first.id)
        )
        await tx.confirm_claim(
            later.id, investigation=INVESTIGATION, merge=await tx.merge_preview(later.id)
        )
        redundant = await tx.confirm_claim(
            also.id, investigation=INVESTIGATION, merge=await tx.merge_preview(also.id)
        )

    assert redundant.fact == one.id
    for merged in (two, three):
        assert (await store.get_entity(merged.id)).id == one.id


async def test_a_pending_claim_on_a_merged_away_entity_follows_the_redirect(store: Store) -> None:
    jane = await entity(store, EntityType.PERSON, "Jane Doe")
    jd = await entity(store, EntityType.PERSON, "J. Doe")
    acme = await entity(store, EntityType.ORGANIZATION, "ACME Corp")
    page = await analyst_input(store, "page capture")
    same = await propose(store, Relation(RelationType.SAME_AS, jane.id, jd.id), page)
    employed = await propose(store, Relation(RelationType.EMPLOYED_BY, jd.id, acme.id), page)

    async with store.write() as tx:
        await tx.confirm_claim(
            same.id, investigation=INVESTIGATION, merge=await tx.merge_preview(same.id)
        )
        confirmed = await tx.confirm_claim(employed.id, investigation=INVESTIGATION)

    assert isinstance(confirmed.fact, StoredRelation)
    assert confirmed.fact.source == jane.id


async def test_same_as_between_ids_of_one_entity_is_refused(store: Store) -> None:
    jane = await entity(store, EntityType.PERSON, "Jane Doe")
    jd = await entity(store, EntityType.PERSON, "J. Doe")
    page = await analyst_input(store, "page capture")
    same = await propose(store, Relation(RelationType.SAME_AS, jane.id, jd.id), page)
    async with store.write() as tx:
        await tx.confirm_claim(
            same.id, investigation=INVESTIGATION, merge=await tx.merge_preview(same.id)
        )

    async with store.write() as tx:
        with pytest.raises(StoreError, match="already"):
            await tx.propose_claim(
                NewClaim(
                    Relation(RelationType.SAME_AS, jd.id, jane.id),
                    confidence=0.5,
                    rationale="r",
                    evidence=[page],
                ),
                investigation=INVESTIGATION,
            )
