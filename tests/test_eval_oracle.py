"""The north-star eval's oracle analyst: claims and leads decided from the ground truth."""

from pathlib import Path

from eval_knowledge import LEI, OTHER_LEI, knowledge, named, persona

from evals.north_star.oracle import Action, Decision, Oracle
from vante.schema import EntityType, RelationType, Scope, VanteId
from vante.store import LeadState, Relation

PERSON, ORG, DOMAIN = EntityType.PERSON, EntityType.ORGANIZATION, EntityType.DOMAIN


async def test_entity_claims_in_the_ground_truth_are_confirmed_and_others_rejected(
    tmp_path: Path,
) -> None:
    oracle = Oracle(persona(tmp_path))
    async with knowledge(tmp_path) as kb:
        jane = await kb.claim(named(PERSON, "jane   DOE"))
        john = await kb.claim(named(PERSON, "John Doe"))
        seen = await kb.seen()

        assert oracle.decide_claim(jane, seen) == Decision(
            Action.CONFIRM, jane.id, "is person:Jane Doe"
        )
        assert oracle.decide_claim(john, seen) == Decision(
            Action.REJECT, john.id, "not in the ground truth"
        )
        decided = await kb.confirm(jane)
        assert oracle.decide_claim(decided, await kb.seen()) is None


async def test_a_claimed_relation_waits_for_its_endpoint_claims_then_follows_the_truth(
    tmp_path: Path,
) -> None:
    oracle = Oracle(persona(tmp_path))
    async with knowledge(tmp_path) as kb:
        jane = await kb.claim(named(PERSON, "Jane Doe"))
        acme = await kb.claim(named(ORG, "Acme Corp"))
        domain = await kb.fact(named(DOMAIN, "acme.example"))
        works = await kb.claim(Relation(RelationType.EMPLOYED_BY, jane.id, acme.id))
        owns = await kb.claim(Relation(RelationType.OWNS, acme.id, domain.id))
        owned = await kb.claim(Relation(RelationType.OWNS, jane.id, domain.id))

        assert oracle.decide_claim(works, await kb.seen()) is None

        await kb.confirm(jane)
        await kb.confirm(acme)
        seen = await kb.seen()
        assert oracle.decide_claim(works, seen) == Decision(
            Action.CONFIRM,
            works.id,
            "is person:Jane Doe employed_by organization:Acme Corp",
        )
        assert oracle.decide_claim(owns, seen) == Decision(
            Action.CONFIRM, owns.id, "is organization:Acme Corp owns domain:acme.example"
        )
        assert oracle.decide_claim(owned, seen) == Decision(
            Action.REJECT, owned.id, "not in the ground truth"
        )


async def test_a_relation_on_a_rejected_claim_is_rejected(tmp_path: Path) -> None:
    oracle = Oracle(persona(tmp_path))
    async with knowledge(tmp_path) as kb:
        john = await kb.claim(named(PERSON, "John Doe"))
        acme = await kb.fact(named(ORG, "Acme Corp"))
        works = await kb.claim(Relation(RelationType.EMPLOYED_BY, john.id, acme.id))
        await kb.reject(john)

        assert oracle.decide_claim(works, await kb.seen()) == Decision(
            Action.REJECT, works.id, "an endpoint was rejected"
        )


async def test_same_as_is_confirmed_only_between_two_names_of_one_ground_truth_entity(
    tmp_path: Path,
) -> None:
    oracle = Oracle(persona(tmp_path))
    async with knowledge(tmp_path) as kb:
        acme = await kb.fact(named(ORG, "Acme Corp"))
        match = await kb.fact(named(ORG, "ACME CORP LIMITED"), identifiers=(f"lei:{LEI}",))
        namesake = await kb.fact(named(ORG, "ACME CORP LIMITED"), identifiers=(f"lei:{OTHER_LEI}",))
        right = await kb.claim(Relation(RelationType.SAME_AS, acme.id, match.id))
        wrong = await kb.claim(Relation(RelationType.SAME_AS, acme.id, namesake.id))
        seen = await kb.seen()

        assert oracle.decide_claim(right, seen) == Decision(
            Action.CONFIRM, right.id, "both are organization:Acme Corp"
        )
        assert oracle.decide_claim(wrong, seen) == Decision(
            Action.REJECT, wrong.id, "not one entity of the ground truth"
        )


async def test_leads_are_approved_only_when_every_subject_is_in_the_ground_truth(
    tmp_path: Path,
) -> None:
    oracle = Oracle(persona(tmp_path))
    async with knowledge(tmp_path) as kb:
        seed = await kb.seed()
        domain = await kb.fact(named(DOMAIN, "acme.example"))
        stranger = await kb.fact(named(DOMAIN, "elsewhere.example"))
        known = await kb.lead(seed.id, domain.id, specialist="email-recon")
        mixed = await kb.lead(domain.id, stranger.id)
        active = await kb.lead(domain.id, scope=Scope.ACTIVE)
        running = await kb.lead(domain.id, to=(LeadState.APPROVED,))
        seen = await kb.seen()

        assert oracle.decide_lead(known, seen, allow_active=False) == Decision(
            Action.APPROVE, known.id, "every subject is in the ground truth"
        )
        assert oracle.decide_lead(mixed, seen, allow_active=False) == Decision(
            Action.DISMISS, mixed.id, f"not in the ground truth: {stranger.id}"
        )
        dismissed = oracle.decide_lead(active, seen, allow_active=False)
        assert dismissed is not None
        assert dismissed.action is Action.DISMISS
        assert "active scope" in dismissed.reason
        assert oracle.decide_lead(active, seen, allow_active=True) is not None
        assert oracle.decide_lead(running, seen, allow_active=False) is None


def test_a_decision_is_carried_out_by_the_command_the_analyst_would_type() -> None:
    claim, lead = VanteId.parse("c3"), VanteId.parse("l2")

    assert Decision(Action.CONFIRM, claim, "is x").command == "/confirm c3"
    assert Decision(Action.REJECT, claim, "not in it").command == "/reject c3 -- not in it"
    assert Decision(Action.APPROVE, lead, "in it").command == "/approve l2"
    assert Decision(Action.DISMISS, lead, "not in it").command == "/dismiss l2"
