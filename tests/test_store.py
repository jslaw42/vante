import math
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path

import pytest

from vante.schema import (
    Entity,
    EntityType,
    IdKind,
    InvalidIdentifierError,
    RelationType,
    VanteId,
)
from vante.store import (
    AdapterRun,
    AnalystInput,
    ArtifactRef,
    Claim,
    ClaimStatus,
    Relation,
    Store,
    StoredEntity,
    StoredRelation,
    StoreError,
    UnknownIdError,
)

INVESTIGATION = "acme"


@pytest.fixture
async def store(tmp_path: Path) -> AsyncIterator[Store]:
    async with await Store.open(tmp_path) as store:
        async with store.write() as tx:
            await tx.add_investigation(INVESTIGATION)
        yield store


async def analyst_input(store: Store, description: str = "the analyst typed it") -> VanteId:
    async with store.write() as tx:
        return await tx.record_evidence(AnalystInput(INVESTIGATION, description))


async def test_an_entity_is_stored_with_its_evidence_and_read_back_by_id(store: Store) -> None:
    evidence = await analyst_input(store)

    async with store.write() as tx:
        stored = await tx.upsert_entity(
            Entity(type=EntityType.EMAIL, value="Jane@ACME.com", attributes={"name": "Jane"}),
            evidence=evidence,
        )

    assert stored.id.kind is IdKind.ENTITY
    assert evidence.kind is IdKind.EVIDENCE
    fetched = await store.get_entity(stored.id)
    assert fetched == stored
    assert fetched.type is EntityType.EMAIL
    assert fetched.value == "Jane@ACME.com"
    assert fetched.normalized_key == "jane@acme.com"
    assert fetched.attributes == {"name": "Jane"}
    assert fetched.evidence == (evidence,)


async def test_the_same_hard_identifier_is_merged_into_one_entity(store: Store) -> None:
    first, second = await analyst_input(store, "first"), await analyst_input(store, "second")

    async with store.write() as tx:
        original = await tx.upsert_entity(
            Entity(type=EntityType.EMAIL, value="Jane@ACME.com", attributes={"name": "Jane"}),
            evidence=first,
        )
        again = await tx.upsert_entity(
            Entity(
                type=EntityType.EMAIL,
                value="jane@acme.com",
                attributes={"name": "J. Doe", "breached": True},
            ),
            evidence=second,
        )

    assert again.id == original.id
    assert again.value == "Jane@ACME.com"
    assert again.attributes == {"name": "Jane", "breached": True}
    assert again.evidence == (first, second)
    assert await store.get_entity(original.id) == again


async def test_soft_entities_with_the_same_value_stay_apart(store: Store) -> None:
    evidence = await analyst_input(store)

    async with store.write() as tx:
        one = await tx.upsert_entity(
            Entity(type=EntityType.PERSON, value="Jane Doe"), evidence=evidence
        )
        two = await tx.upsert_entity(
            Entity(type=EntityType.PERSON, value="Jane Doe"), evidence=evidence
        )

    assert one.id != two.id


async def test_an_entity_is_found_by_its_type_and_any_spelling_of_its_value(store: Store) -> None:
    evidence = await analyst_input(store)
    async with store.write() as tx:
        email = await tx.upsert_entity(
            Entity(type=EntityType.EMAIL, value="jane@acme.com"), evidence=evidence
        )
        person = await tx.upsert_entity(
            Entity(type=EntityType.PERSON, value="Jane Doe"), evidence=evidence
        )

    assert await store.find_entities(EntityType.EMAIL, "  JANE@acme.COM ") == [email]
    assert await store.find_entities(EntityType.EMAIL, "john@acme.com") == []
    with pytest.raises(InvalidIdentifierError):
        await store.find_entities(EntityType.DOMAIN, "jane@acme.com")
    assert await store.find_entities(EntityType.PERSON, "Jane Doe") == [person]
    assert await store.find_entities(EntityType.PERSON, "jane doe") == []


async def test_an_entity_needs_evidence_that_exists(store: Store) -> None:
    jane = Entity(type=EntityType.EMAIL, value="jane@acme.com")

    async with store.write() as tx:
        with pytest.raises(UnknownIdError, match="v99"):
            await tx.upsert_entity(jane, evidence=VanteId(IdKind.EVIDENCE, 99))
        with pytest.raises(TypeError):
            await tx.upsert_entity(jane, evidence=VanteId(IdKind.CLAIM, 1))

    assert await store.find_entities(EntityType.EMAIL, "jane@acme.com") == []


async def test_a_failed_unit_of_work_writes_nothing(store: Store) -> None:
    class Boom(Exception):
        pass

    written: list[VanteId] = []

    async def seed_then_fail() -> None:
        async with store.write() as tx:
            evidence = await tx.record_evidence(AnalystInput(INVESTIGATION, "seed"))
            written.append(evidence)
            await tx.upsert_entity(
                Entity(type=EntityType.EMAIL, value="jane@acme.com"), evidence=evidence
            )
            raise Boom

    with pytest.raises(Boom):
        await seed_then_fail()

    assert await store.find_entities(EntityType.EMAIL, "jane@acme.com") == []
    with pytest.raises(UnknownIdError):
        await store.get_evidence(written[0])


async def test_evidence_names_a_registered_investigation(store: Store) -> None:
    async with store.write() as tx:
        with pytest.raises(UnknownIdError, match="nope"):
            await tx.record_evidence(AnalystInput("nope", "seed"))
        with pytest.raises(StoreError, match="already exists"):
            await tx.add_investigation(INVESTIGATION)


RAW = b'{"found": true}\n'
RAW_SHA256 = "e359add73be26f420af34a1d9dbb5dc3f1dfb2b9a5004f03971f364b3c35987d"


async def test_an_artifact_is_stored_once_under_its_sha256(store: Store, tmp_path: Path) -> None:
    capture = tmp_path / "capture.json"
    capture.write_bytes(RAW)

    from_bytes = await store.put_artifact(RAW)
    again = await store.put_artifact(RAW)
    from_file = await store.put_artifact_file(capture)

    assert from_bytes == again == from_file == RAW_SHA256
    path = store.artifact_path(from_bytes)
    assert path == tmp_path / "artifacts" / from_bytes
    assert path.read_bytes() == RAW
    assert sorted(p.name for p in path.parent.iterdir()) == [from_bytes]


async def test_an_unknown_artifact_has_no_path(store: Store) -> None:
    with pytest.raises(UnknownIdError):
        store.artifact_path("0" * 64)
    with pytest.raises(ValueError, match="SHA-256"):
        store.artifact_path("../vante.db")


def adapter_run(*artifacts: ArtifactRef) -> AdapterRun:
    return AdapterRun(
        investigation=INVESTIGATION,
        adapter="holehe",
        adapter_version="1.61",
        contract_version="1.0",
        image_digest="sha256:" + "a" * 64,
        command="docker run --rm ghcr.io/jslaw42/vante-adapter-holehe@sha256:aaaa",
        started_at=datetime(2026, 12, 1, 10, 0, tzinfo=UTC),
        ended_at=datetime(2026, 12, 1, 10, 0, 42, tzinfo=UTC),
        egress="direct",
        endpoint=None,
        exit_status=0,
        artifacts=artifacts,
    )


async def test_an_adapter_run_is_stored_as_evidence_with_its_artifacts(store: Store) -> None:
    sha256 = await store.put_artifact(RAW)
    run = adapter_run(ArtifactRef(sha256, "application/json"))

    async with store.write() as tx:
        evidence = await tx.record_evidence(run)

    stored = await store.get_evidence(evidence)
    assert stored.id == evidence
    assert stored.record == run
    assert stored.kind == "adapter_run"
    assert stored.recorded_at.tzinfo is not None


async def test_an_adapter_run_can_only_cite_stored_artifacts(store: Store) -> None:
    async with store.write() as tx:
        with pytest.raises(UnknownIdError, match="artifact"):
            await tx.record_evidence(adapter_run(ArtifactRef(RAW_SHA256, "application/json")))


async def test_analyst_input_is_evidence_too(store: Store) -> None:
    evidence = await analyst_input(store, "seed from the brief")

    stored = await store.get_evidence(evidence)
    assert stored.record == AnalystInput(INVESTIGATION, "seed from the brief")
    assert stored.kind == "analyst_input"


async def entity(store: Store, entity_type: EntityType, value: str) -> StoredEntity:
    evidence = await analyst_input(store, f"{entity_type} {value}")
    async with store.write() as tx:
        return await tx.upsert_entity(Entity(type=entity_type, value=value), evidence=evidence)


async def test_a_relation_is_stored_once_with_all_its_evidence(store: Store) -> None:
    domain = await entity(store, EntityType.DOMAIN, "acme.com")
    ip = await entity(store, EntityType.IP, "192.0.2.1")
    first, second = await analyst_input(store, "first"), await analyst_input(store, "second")
    resolves = Relation(RelationType.RESOLVES_TO, domain.id, ip.id, {"ttl": 300})

    async with store.write() as tx:
        stored = await tx.upsert_relation(resolves, evidence=first)
        again = await tx.upsert_relation(
            Relation(RelationType.RESOLVES_TO, domain.id, ip.id, {"ttl": 60, "record": "A"}),
            evidence=second,
        )

    assert stored.evidence == (first,)
    assert again == StoredRelation(
        type=RelationType.RESOLVES_TO,
        source=domain.id,
        target=ip.id,
        attributes={"ttl": 300, "record": "A"},
        evidence=(first, second),
    )
    assert await store.relations_of(domain.id) == [again]
    assert await store.relations_of(ip.id) == [again]


async def test_relations_of_an_entity_go_both_ways(store: Store) -> None:
    jane = await entity(store, EntityType.PERSON, "Jane Doe")
    acme = await entity(store, EntityType.ORGANIZATION, "ACME Corp")
    handle = await entity(store, EntityType.USERNAME, "jdoe")
    evidence = await analyst_input(store)

    async with store.write() as tx:
        employed = await tx.upsert_relation(
            Relation(RelationType.EMPLOYED_BY, jane.id, acme.id), evidence=evidence
        )
        alias = await tx.upsert_relation(
            Relation(RelationType.USES_ALIAS, jane.id, handle.id), evidence=evidence
        )

    assert await store.relations_of(jane.id) == [employed, alias]
    assert await store.relations_of(acme.id) == [employed]


async def test_a_relation_between_disallowed_types_is_refused(store: Store) -> None:
    jane = await entity(store, EntityType.PERSON, "Jane Doe")
    other = await entity(store, EntityType.PERSON, "J. Doe")
    ip = await entity(store, EntityType.IP, "192.0.2.1")
    acme = await entity(store, EntityType.ORGANIZATION, "ACME Corp")
    evidence = await analyst_input(store)

    async with store.write() as tx:
        with pytest.raises(StoreError, match="resolves_to"):
            await tx.upsert_relation(
                Relation(RelationType.RESOLVES_TO, jane.id, ip.id), evidence=evidence
            )
        with pytest.raises(StoreError, match="claim"):
            await tx.upsert_relation(
                Relation(RelationType.SAME_AS, jane.id, other.id), evidence=evidence
            )
        with pytest.raises(UnknownIdError, match="e99"):
            await tx.upsert_relation(
                Relation(RelationType.EMPLOYED_BY, jane.id, VanteId(IdKind.ENTITY, 99)),
                evidence=evidence,
            )
        with pytest.raises(UnknownIdError, match="v99"):
            await tx.upsert_relation(
                Relation(RelationType.EMPLOYED_BY, jane.id, acme.id),
                evidence=VanteId(IdKind.EVIDENCE, 99),
            )

    assert await store.relations_of(jane.id) == []


async def test_the_evidence_for_an_entity_or_relation_is_read_in_full(store: Store) -> None:
    sha256 = await store.put_artifact(RAW)
    run = adapter_run(ArtifactRef(sha256, "application/json"))
    async with store.write() as tx:
        from_run = await tx.record_evidence(run)
        domain = await tx.upsert_entity(
            Entity(type=EntityType.DOMAIN, value="acme.com"), evidence=from_run
        )
        ip = await tx.upsert_entity(
            Entity(type=EntityType.IP, value="192.0.2.1"), evidence=from_run
        )
        resolves = await tx.upsert_relation(
            Relation(RelationType.RESOLVES_TO, domain.id, ip.id), evidence=from_run
        )
    from_analyst = await analyst_input(store, "I looked it up myself")
    async with store.write() as tx:
        await tx.upsert_entity(
            Entity(type=EntityType.DOMAIN, value="ACME.com"), evidence=from_analyst
        )

    domain_evidence = await store.evidence_for(domain.id)
    relation_evidence = await store.evidence_for(resolves)

    assert [e.id for e in domain_evidence] == [from_run, from_analyst]
    assert [e.record for e in domain_evidence] == [
        run,
        AnalystInput(INVESTIGATION, "I looked it up myself"),
    ]
    assert relation_evidence == [domain_evidence[0]]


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


async def propose(store: Store, asserts: Entity | Relation, evidence: VanteId) -> Claim:
    async with store.write() as tx:
        return await tx.propose_claim(
            asserts,
            investigation=INVESTIGATION,
            confidence=0.8,
            rationale="it looks that way",
            evidence=[evidence],
        )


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


# The largest number SQLite's integers hold, the first past it and one far beyond.
@pytest.mark.parametrize("number", [2**63 - 1, 2**63, 10**30])
@pytest.mark.parametrize(
    ("kind", "look_up"),
    [
        (IdKind.ENTITY, Store.get_entity),
        (IdKind.ENTITY, Store.evidence_for),
        (IdKind.ENTITY, Store.relations_of),
        (IdKind.ENTITY, Store.neighbors),
        (IdKind.EVIDENCE, Store.get_evidence),
        (IdKind.CLAIM, Store.get_claim),
        (IdKind.CLAIM, Store.merge_preview),
        (IdKind.CLAIM, Store.claim_decision),
        (IdKind.LEAD, Store.get_lead),
        (IdKind.LEAD, lambda store, lead: store.list_usage(INVESTIGATION, lead=lead)),
    ],
)
async def test_a_lookup_refuses_unknown_ids_of_any_size(
    store: Store,
    kind: IdKind,
    look_up: Callable[[Store, VanteId], Awaitable[object]],
    number: int,
) -> None:
    unknown = VanteId(kind, number)

    with pytest.raises(UnknownIdError, match=f"^no {kind.name.lower()} {unknown}$"):
        await look_up(store, unknown)


@pytest.mark.parametrize("number", [99, 2**63, 10**30])
async def test_a_write_refuses_unknown_ids_of_any_size(store: Store, number: int) -> None:
    jane = await entity(store, EntityType.PERSON, "Jane Doe")
    page = await analyst_input(store, "page capture")
    claim = VanteId(IdKind.CLAIM, number)
    evidence = VanteId(IdKind.EVIDENCE, number)
    lead = VanteId(IdKind.LEAD, number)

    with pytest.raises(UnknownIdError, match=f"^no claim {claim}$"):
        await propose(store, Relation(RelationType.EMPLOYED_BY, jane.id, claim), page)
    async with store.write() as tx:
        with pytest.raises(UnknownIdError, match=f"^no evidence {evidence}$"):
            await tx.upsert_entity(
                Entity(type=EntityType.PERSON, value="John Doe"), evidence=evidence
            )
        with pytest.raises(UnknownIdError, match=f"^no lead {lead}$"):
            await tx.take_claim_notices(lead)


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


async def test_a_snapshot_holds_the_whole_knowledge_base(store: Store) -> None:
    sha256 = await store.put_artifact(RAW)
    async with store.write() as tx:
        second_investigation = await tx.add_investigation("acme-infra")
        run = await tx.record_evidence(adapter_run(ArtifactRef(sha256, "application/json")))
        domain = await tx.upsert_entity(
            Entity(type=EntityType.DOMAIN, value="acme.com"), evidence=run
        )
        ip = await tx.upsert_entity(Entity(type=EntityType.IP, value="192.0.2.1"), evidence=run)
        resolves = await tx.upsert_relation(
            Relation(RelationType.RESOLVES_TO, domain.id, ip.id), evidence=run
        )
        one = await tx.upsert_entity(Entity(type=EntityType.PERSON, value="Jane"), evidence=run)
        two = await tx.upsert_entity(Entity(type=EntityType.PERSON, value="J."), evidence=run)
        same = await tx.propose_claim(
            Relation(RelationType.SAME_AS, one.id, two.id),
            investigation=INVESTIGATION,
            confidence=0.9,
            rationale="same photo",
            evidence=[run],
        )
        same = await tx.confirm_claim(
            same.id, investigation=INVESTIGATION, merge=await tx.merge_preview(same.id)
        )
        open_claim = await tx.propose_claim(
            Entity(type=EntityType.EMAIL, value="jane@acme.com"),
            investigation=INVESTIGATION,
            confidence=0.4,
            rationale="guessed from the pattern",
            evidence=[run],
        )

    snapshot = await store.snapshot()

    assert [i.name for i in snapshot.investigations] == [INVESTIGATION, "acme-infra"]
    assert snapshot.investigations[1] == second_investigation
    assert [e.id for e in snapshot.entities] == [domain.id, ip.id, one.id]
    assert snapshot.entities[2] == await store.get_entity(one.id)
    assert snapshot.redirects == {two.id: one.id}
    assert snapshot.relations == [resolves]
    assert [e.kind for e in snapshot.evidence] == ["adapter_run", "analyst_input"]
    assert snapshot.evidence[0] == await store.get_evidence(run)
    assert snapshot.claims == [same, await store.get_claim(open_claim.id)]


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
                Relation(RelationType.SAME_AS, jd.id, jane.id),
                investigation=INVESTIGATION,
                confidence=0.5,
                rationale="r",
                evidence=[page],
            )


@pytest.mark.parametrize("number", [math.nan, math.inf, -math.inf])
async def test_non_finite_numbers_in_attributes_are_refused(store: Store, number: float) -> None:
    async with store.write() as tx:
        evidence = await tx.record_evidence(
            AnalystInput(investigation=INVESTIGATION, description="the analyst typed it")
        )
        with pytest.raises(StoreError, match="finite"):
            await tx.upsert_entity(
                Entity(type=EntityType.PERSON, value="Jane Doe", attributes={"score": number}),
                evidence=evidence,
            )
