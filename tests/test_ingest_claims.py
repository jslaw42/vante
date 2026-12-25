"""Ingest of claims and registry matches: what is proposed, merged or refused."""

from pathlib import Path

from ingest_support import ACME, INVESTIGATION, claimed, header, metadata, ref, refused

from vante.adapters.base import InputEntity
from vante.ingest import AdapterRunSummary, ingest
from vante.schema import (
    ClaimedRelationRecord,
    ClaimRecord,
    ContractRecord,
    Entity,
    EntityRecord,
    EntityType,
    IdEndpoint,
    RelationRecord,
    RelationType,
)
from vante.store import (
    ClaimStatus,
    Relation,
    Store,
)


async def test_claims_are_proposed_on_the_run_evidence_and_may_point_to_claimed_entities(
    store: Store, artifact_dir: Path
) -> None:
    summary = await ingest(
        store,
        metadata(),
        [
            header(),
            ClaimRecord(
                asserts=ClaimedRelationRecord(
                    type=RelationType.REGISTERED, source=ref("jane"), target=ref("acme")
                ),
                confidence=0.6,
                rationale="the RDAP registrant name matches",
            ),
            ClaimRecord(
                asserts=EntityRecord(ref="jane", type=EntityType.PERSON, value="Jane Doe"),
                confidence=0.8,
                rationale="named on the imprint page",
            ),
            ACME,
        ],
        artifact_dir=artifact_dir,
    )

    [acme] = summary.new_entities
    person_claim, relation_claim = await store.claims()
    assert summary.claims == (person_claim.id, relation_claim.id)
    assert person_claim.asserts == Entity(type=EntityType.PERSON, value="Jane Doe")
    assert (person_claim.confidence, person_claim.rationale) == (0.8, "named on the imprint page")
    assert relation_claim.asserts == Relation(RelationType.REGISTERED, person_claim.id, acme)
    assert relation_claim.confidence == 0.6
    for claim in (person_claim, relation_claim):
        assert claim.status is ClaimStatus.PROPOSED
        assert claim.evidence == (summary.evidence,)
        assert claim.originating_investigation == INVESTIGATION
    assert await store.find_entities(EntityType.PERSON, "Jane Doe") == []


async def test_a_fact_relation_to_a_claimed_entity_is_refused(
    store: Store, artifact_dir: Path
) -> None:
    error = await refused(
        store,
        metadata(),
        [
            header(),
            claimed(EntityRecord(ref="jane", type=EntityType.PERSON, value="Jane Doe")),
            ACME,
            RelationRecord(type=RelationType.OWNS, source=ref("jane"), target=ref("acme")),
        ],
        artifact_dir,
    )

    assert error.line == 4
    assert "'jane' is a claimed entity (line 2); a fact can't rest on a claim" in str(error)


async def test_same_as_is_claimed_between_soft_entities_but_refused_between_hard_ones(
    store: Store, artifact_dir: Path
) -> None:
    jane = EntityRecord(ref="jane", type=EntityType.PERSON, value="Jane Doe")
    doe = EntityRecord(ref="doe", type=EntityType.PERSON, value="J. Doe")
    summary = await ingest(
        store,
        metadata(),
        [
            header(),
            claimed(jane),
            ACME,
            claimed(doe),
            claimed(
                ClaimedRelationRecord(
                    type=RelationType.SAME_AS, source=ref("jane"), target=ref("doe")
                )
            ),
        ],
        artifact_dir=artifact_dir,
    )
    jane_claim, doe_claim, same_as = summary.claims
    assert (await store.get_claim(same_as)).asserts == Relation(
        RelationType.SAME_AS, jane_claim, doe_claim
    )

    error = await refused(
        store,
        metadata(),
        [
            header(),
            ACME,
            EntityRecord(ref="www", type=EntityType.DOMAIN, value="www.acme.com"),
            claimed(
                ClaimedRelationRecord(
                    type=RelationType.SAME_AS, source=ref("www"), target=ref("acme")
                )
            ),
        ],
        artifact_dir,
    )
    assert error.line == 4
    assert "same_as is not allowed from domain to domain" in str(error)


async def test_a_same_as_claim_from_an_entity_to_itself_is_refused(
    store: Store, artifact_dir: Path
) -> None:
    error = await refused(
        store,
        metadata(),
        [
            header(),
            claimed(EntityRecord(ref="jane", type=EntityType.PERSON, value="Jane Doe")),
            claimed(
                ClaimedRelationRecord(
                    type=RelationType.SAME_AS, source=ref("jane"), target=ref("jane")
                )
            ),
        ],
        artifact_dir,
    )

    assert error.line == 3
    assert "same_as needs two different entities" in str(error)


async def test_registry_matches_conflicts_and_confirmation(
    store: Store, artifact_dir: Path
) -> None:
    async def report(*ids: str) -> AdapterRunSummary:
        record = EntityRecord(ref="p", type=EntityType.PERSON, value="Jane", identifiers=ids)
        return await ingest(store, metadata(), [header("1.2"), record], artifact_dir=artifact_dir)

    (first,) = (await report("gb-coh-officer:Ab")).new_entities
    (second,) = (await report("gb-coh-officer:ab")).new_entities
    assert (await report("gb-coh-officer:Ab", "gb-coh-officer:Cd")).merged_entities == (first,)
    clash = await report("gb-coh-officer:ab", "gb-coh-officer:Cd")
    assert clash.merged_entities == (first,)
    assert clash.evidence in (await store.get_entity(first)).evidence
    assert clash.evidence not in (await store.get_entity(second)).evidence
    (claim,) = clash.claims
    assert (await store.get_claim(claim)).evidence == (clash.evidence,)
    preview = await store.merge_preview(claim)
    async with store.write() as tx:
        await tx.confirm_claim(claim, investigation=INVESTIGATION, merge=preview)
    assert (await store.get_entity(second)).identifiers == (
        "gb-coh-officer:Ab",
        "gb-coh-officer:Cd",
        "gb-coh-officer:ab",
    )
    assert (await report("gb-coh-officer:ab")).merged_entities == (first,)


async def test_a_rerun_reuses_a_french_officer_but_not_a_namesake_at_another_company(
    store: Store, artifact_dir: Path
) -> None:
    async def report(siren: str, name: str) -> AdapterRunSummary:
        records: list[ContractRecord] = [
            header(),
            EntityRecord(
                ref="company",
                type=EntityType.ORGANIZATION,
                value="Exemple SAS",
                identifiers=(f"fr-siren:{siren}",),
            ),
            EntityRecord(
                ref="officer",
                type=EntityType.PERSON,
                value=name,
                identifiers=(f"fr-officer:{siren}:{name}:1961-04",),
            ),
            RelationRecord(
                type=RelationType.OFFICER_OF, source=ref("officer"), target=ref("company")
            ),
        ]
        return await ingest(store, metadata(), records, artifact_dir=artifact_dir)

    first = await report("732829320", "Hélène Lefèvre")
    rerun = await report("732 829 320", "HELENE  LEFEVRE")
    elsewhere = await report("552100554", "Hélène Lefèvre")

    assert len(first.new_entities) == 2
    assert rerun.new_entities == ()
    assert rerun.merged_entities == first.new_entities
    assert len(elsewhere.new_entities) == 2
    assert elsewhere.merged_entities == elsewhere.claims == ()


async def test_registry_matches_are_scoped_by_type_and_claim_each_other_owner(
    store: Store, artifact_dir: Path
) -> None:
    def officer(name: str, *ids: str) -> EntityRecord:
        return EntityRecord(ref=name, type=EntityType.ORGANIZATION, value=name, identifiers=ids)

    a, b, c = ("gb-coh-officer:A", "gb-coh-officer:B", "gb-coh-officer:C")
    prior = await ingest(
        store,
        metadata(),
        [
            header(),
            EntityRecord(ref="p", type=EntityType.PERSON, value="Jane", identifiers=(a,)),
            officer("one", a),
            officer("two", b),
            officer("three", c),
        ],
        artifact_dir=artifact_dir,
    )
    _, oldest, second, third = prior.new_entities
    result = await ingest(
        store, metadata(), [header(), officer("link", c, b, a)], artifact_dir=artifact_dir
    )
    assert result.merged_entities == (oldest,)
    assert [(await store.get_claim(i)).asserts for i in result.claims] == [
        Relation(RelationType.SAME_AS, oldest, second),
        Relation(RelationType.SAME_AS, oldest, third),
    ]


async def test_registry_reuse_makes_a_same_as_claim_redundant(
    store: Store, artifact_dir: Path
) -> None:
    company = EntityRecord(
        ref="org", type=EntityType.ORGANIZATION, value="Acme", identifiers=("gb-coh:123",)
    )
    prior = await ingest(store, metadata(), [header(), company], artifact_dir=artifact_dir)
    subject = InputEntity(id=prior.new_entities[0], type=company.type, value=company.value)
    claim = claimed(
        ClaimedRelationRecord(
            type=RelationType.SAME_AS, source=IdEndpoint(id=subject.id), target=ref("org")
        )
    )
    result = await ingest(
        store, metadata((subject,)), [header(), company, claim], artifact_dir=artifact_dir
    )
    assert result.merged_entities == (subject.id,)
    assert result.claims == ()
