from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from vante.schema import Entity, EntityType, IdKind, RelationType, VanteId
from vante.store import AnalystInput, Relation, Store, StoredEntity, UnknownIdError

INVESTIGATION = "acme"


@pytest.fixture
async def store(tmp_path: Path) -> AsyncIterator[Store]:
    async with await Store.open(tmp_path) as store:
        async with store.write() as tx:
            await tx.add_investigation(INVESTIGATION)
        yield store


async def seed(store: Store, entity: Entity, investigation: str = INVESTIGATION) -> StoredEntity:
    async with store.write() as tx:
        evidence = await tx.record_evidence(AnalystInput(investigation, "the analyst seeded it"))
        stored = await tx.upsert_entity(entity, evidence=evidence)
        await tx.add_seed(investigation, stored.id)
    return stored


async def test_an_investigations_seeds_are_listed_in_the_order_they_were_added(
    store: Store,
) -> None:
    domain = await seed(store, Entity(type=EntityType.DOMAIN, value="Example.com"))
    email = await seed(store, Entity(type=EntityType.EMAIL, value="jane@example.com"))

    assert await store.seeds(INVESTIGATION) == [domain, email]


async def test_an_investigation_without_seeds_has_none(store: Store) -> None:
    assert await store.seeds(INVESTIGATION) == []


async def test_seeds_belong_to_their_own_investigation(store: Store) -> None:
    async with store.write() as tx:
        await tx.add_investigation("other")
    domain = await seed(store, Entity(type=EntityType.DOMAIN, value="example.com"))

    assert await store.seeds("other") == []
    assert await store.seeds(INVESTIGATION) == [domain]


async def test_one_entity_can_seed_several_investigations(store: Store) -> None:
    async with store.write() as tx:
        await tx.add_investigation("other")
    first = await seed(store, Entity(type=EntityType.DOMAIN, value="example.com"))
    second = await seed(store, Entity(type=EntityType.DOMAIN, value="EXAMPLE.com"), "other")

    assert second.id == first.id
    assert await store.seeds("other") == [second]
    assert second.evidence == (*first.evidence, second.evidence[-1])


async def test_seeding_the_same_entity_twice_lists_it_once(store: Store) -> None:
    first = await seed(store, Entity(type=EntityType.DOMAIN, value="example.com"))
    again = await seed(store, Entity(type=EntityType.DOMAIN, value="Example.COM"))

    assert await store.seeds(INVESTIGATION) == [again]
    assert again.id == first.id


async def test_seeding_an_unknown_investigation_is_refused(store: Store) -> None:
    with pytest.raises(UnknownIdError, match="no investigation named 'nope'"):
        async with store.write() as tx:
            await tx.add_seed("nope", VanteId(IdKind.ENTITY, 1))


async def test_seeding_an_unknown_entity_is_refused(store: Store) -> None:
    with pytest.raises(UnknownIdError, match="no entity e99"):
        async with store.write() as tx:
            await tx.add_seed(INVESTIGATION, VanteId(IdKind.ENTITY, 99))


async def test_listing_the_seeds_of_an_unknown_investigation_is_refused(store: Store) -> None:
    with pytest.raises(UnknownIdError, match="no investigation named 'nope'"):
        await store.seeds("nope")


async def test_a_seed_merged_into_another_entity_is_listed_as_the_surviving_entity(
    store: Store,
) -> None:
    older = await seed(store, Entity(type=EntityType.PERSON, value="Jane Doe"))
    newer = await seed(store, Entity(type=EntityType.PERSON, value="J. Doe"))
    async with store.write() as tx:
        evidence = await tx.record_evidence(AnalystInput(INVESTIGATION, "same face"))
        claim = await tx.propose_claim(
            Relation(type=RelationType.SAME_AS, source=older.id, target=newer.id),
            investigation=INVESTIGATION,
            confidence=0.9,
            rationale="same photo",
            evidence=[evidence],
        )
        await tx.confirm_claim(
            claim.id, investigation=INVESTIGATION, merge=await tx.merge_preview(claim.id)
        )

    seeds = await store.seeds(INVESTIGATION)

    assert [s.id for s in seeds] == [older.id]


async def test_the_investigations_are_listed_oldest_first(store: Store) -> None:
    async with store.write() as tx:
        other = await tx.add_investigation("other")

    investigations = await store.investigations()

    assert [i.name for i in investigations] == [INVESTIGATION, "other"]
    assert investigations[1] == other


async def test_the_snapshot_holds_each_investigations_seeds(store: Store) -> None:
    async with store.write() as tx:
        await tx.add_investigation("other")
    domain = await seed(store, Entity(type=EntityType.DOMAIN, value="example.com"))
    email = await seed(store, Entity(type=EntityType.EMAIL, value="jane@example.com"))

    snapshot = await store.snapshot()

    assert snapshot.seeds == {INVESTIGATION: [domain.id, email.id], "other": []}


async def seeded(
    store: Store, seed: Entity | VanteId, investigation: str = INVESTIGATION
) -> tuple[StoredEntity, bool]:
    async with store.write() as tx:
        added = await tx.seed(investigation, seed, description=f"the analyst gave {seed} as a seed")
    return added.entity, added.added


async def test_a_typed_seed_rests_on_new_analyst_input(store: Store) -> None:
    entity, added = await seeded(store, Entity(type=EntityType.DOMAIN, value="Example.com"))

    assert added
    assert await store.seeds(INVESTIGATION) == [entity]
    (evidence,) = entity.evidence
    record = (await store.get_evidence(evidence)).record
    assert isinstance(record, AnalystInput)
    assert record.investigation == INVESTIGATION


async def test_repeating_a_typed_hard_seed_writes_nothing(store: Store) -> None:
    first, _ = await seeded(store, Entity(type=EntityType.DOMAIN, value="example.com"))

    again, added = await seeded(store, Entity(type=EntityType.DOMAIN, value="EXAMPLE.com."))

    assert not added
    assert again == first
    assert await store.list_evidence() == [await store.get_evidence(first.evidence[0])]


async def test_an_entity_id_seed_gets_evidence_once_and_never_again(store: Store) -> None:
    async with store.write() as tx:
        await tx.add_investigation("other")
    known, _ = await seeded(store, Entity(type=EntityType.PERSON, value="Jane Doe"), "other")

    entity, added = await seeded(store, known.id)
    again, added_again = await seeded(store, known.id)

    assert added
    assert not added_again
    assert entity.id == known.id
    assert len(entity.evidence) == 2
    assert again == entity
    assert await store.seeds(INVESTIGATION) == [entity]
    assert [s.id for s in await store.seeds("other")] == [known.id]


async def test_a_typed_soft_seed_always_names_a_new_entity(store: Store) -> None:
    first, _ = await seeded(store, Entity(type=EntityType.PERSON, value="Jane Doe"))

    second, added = await seeded(store, Entity(type=EntityType.PERSON, value="Jane Doe"))

    assert added
    assert second.id != first.id


async def test_seeding_through_a_redirect_adds_nothing_to_the_survivor(store: Store) -> None:
    older, _ = await seeded(store, Entity(type=EntityType.PERSON, value="Jane Doe"))
    async with store.write() as tx:
        newer = await tx.upsert_entity(
            Entity(type=EntityType.PERSON, value="J. Doe"),
            evidence=await tx.record_evidence(AnalystInput(INVESTIGATION, "a namesake")),
        )
    await seeded(store, newer.id)
    async with store.write() as tx:
        evidence = await tx.record_evidence(AnalystInput(INVESTIGATION, "same face"))
        claim = await tx.propose_claim(
            Relation(type=RelationType.SAME_AS, source=older.id, target=newer.id),
            investigation=INVESTIGATION,
            confidence=0.9,
            rationale="same photo",
            evidence=[evidence],
        )
        await tx.confirm_claim(
            claim.id, investigation=INVESTIGATION, merge=await tx.merge_preview(claim.id)
        )
    evidence_before = await store.list_evidence()

    for seed in (newer.id, older.id):
        entity, added = await seeded(store, seed)
        assert not added
        assert entity.id == older.id
    assert await store.list_evidence() == evidence_before


async def test_seeding_an_old_id_when_only_the_survivor_is_a_seed_adds_nothing(
    store: Store,
) -> None:
    async with store.write() as tx:
        await tx.add_investigation("other")
    older, _ = await seeded(store, Entity(type=EntityType.PERSON, value="Jane Doe"))
    newer, _ = await seeded(store, Entity(type=EntityType.PERSON, value="J. Doe"), "other")
    async with store.write() as tx:
        evidence = await tx.record_evidence(AnalystInput(INVESTIGATION, "same face"))
        claim = await tx.propose_claim(
            Relation(type=RelationType.SAME_AS, source=older.id, target=newer.id),
            investigation=INVESTIGATION,
            confidence=0.9,
            rationale="same photo",
            evidence=[evidence],
        )
        await tx.confirm_claim(
            claim.id, investigation=INVESTIGATION, merge=await tx.merge_preview(claim.id)
        )

    _, added = await seeded(store, newer.id)
    assert not added
    assert [s.id for s in await store.seeds(INVESTIGATION)] == [older.id]


async def test_seeding_an_unknown_entity_id_writes_nothing(store: Store) -> None:
    with pytest.raises(UnknownIdError, match="no entity e9"):
        await seeded(store, VanteId(IdKind.ENTITY, 9))

    assert await store.list_evidence() == []


async def test_seeding_one_namesake_by_id_does_not_seed_the_other(store: Store) -> None:
    async with store.write() as tx:
        await tx.add_investigation("other")
    person = Entity(type=EntityType.PERSON, value="Jane Doe")
    first, _ = await seeded(store, person, "other")
    second, _ = await seeded(store, person, "other")

    await seeded(store, second.id)

    assert first.id != second.id
    assert [s.id for s in await store.seeds(INVESTIGATION)] == [second.id]
