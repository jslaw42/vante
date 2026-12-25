"""Leads in the project store: their subjects, runs and listing."""

import pytest
from store_support import INVESTIGATION, add_adapter_run, add_entity

from vante.schema import Entity, EntityType, IdKind, RelationType, Scope, VanteId
from vante.store import (
    Actor,
    AnalystInput,
    Lead,
    LeadState,
    LeadTransition,
    NewClaim,
    NewLead,
    Relation,
    Store,
    StoreError,
    UnknownIdError,
)


async def test_lead_round_trips_with_subjects_and_run_evidence_ids(store: Store) -> None:
    e1 = await add_entity(store, Entity(type=EntityType.DOMAIN, value="acme.com"))
    e2 = await add_entity(store, Entity(type=EntityType.DOMAIN, value="api.acme.com"))
    e3 = await add_entity(store, Entity(type=EntityType.IP, value="192.0.2.10"))
    run1 = await add_adapter_run(store, "dns")
    run2 = await add_adapter_run(store, "subfinder")

    async with store.write() as tx:
        created = await tx.create_lead(
            INVESTIGATION,
            NewLead(
                "infra-mapper",
                [e2, e1, e3, e2],
                "Map infrastructure for newly found hosts",
                scope=Scope.PASSIVE,
                proposed_by=Actor.BLACKBOARD,
                depth=1,
            ),
        )
        with_run1 = await tx.add_lead_run(created.id, run1)
        with_runs = await tx.add_lead_run(created.id, run2)
        # Adding the same run evidence twice is idempotent.
        again = await tx.add_lead_run(created.id, run1)

    assert isinstance(created, Lead)
    assert created.id == VanteId.parse("l1")
    assert created.id.kind is IdKind.LEAD
    assert created.investigation == INVESTIGATION
    assert created.specialist == "infra-mapper"
    # Subjects keep insertion order, with duplicates removed.
    assert created.subjects == (e2, e1, e3)
    assert created.rationale == "Map infrastructure for newly found hosts"
    assert created.scope is Scope.PASSIVE
    assert created.proposed_by is Actor.BLACKBOARD
    assert created.depth == 1
    assert created.state is LeadState.PROPOSED
    assert created.result_summary is None
    assert created.error is None
    assert created.runs == ()
    assert created.reported_at is None
    assert created.started_at is None
    assert created.finished_at is None

    assert with_run1.runs == (run1,)
    assert with_runs.runs == (run1, run2)
    assert again == with_runs
    assert await store.get_lead(VanteId.parse("l1")) == with_runs

    [audit] = await store.audit_log(INVESTIGATION)
    assert audit.actor is Actor.BLACKBOARD
    assert audit.action == "lead_proposed"
    assert audit.subject == created.id
    assert audit.details["specialist"] == "infra-mapper"
    assert audit.details["subjects"] == [str(e2), str(e1), str(e3)]


async def test_lead_subjects_follow_entity_merge_redirects(store: Store) -> None:
    older = await add_entity(store, Entity(type=EntityType.PERSON, value="Jane Doe"))
    newer = await add_entity(store, Entity(type=EntityType.PERSON, value="J. Doe"))
    org = await add_entity(store, Entity(type=EntityType.ORGANIZATION, value="Acme Corp"))

    async with store.write() as tx:
        lead = await tx.create_lead(
            INVESTIGATION,
            NewLead("corp-registry", [newer, org], "Check corporate filings", Actor.LEAD_AGENT),
        )
        ev = await tx.record_evidence(AnalystInput(INVESTIGATION, "confirmed same person"))
        claim = await tx.propose_claim(
            NewClaim(
                Relation(RelationType.SAME_AS, older, newer),
                confidence=0.95,
                rationale="same person",
                evidence=[ev],
            ),
            investigation=INVESTIGATION,
        )
        await tx.confirm_claim(
            claim.id, investigation=INVESTIGATION, merge=await tx.merge_preview(claim.id)
        )

    fetched = await store.get_lead(lead.id)
    assert fetched.subjects == (older, org)


async def test_list_leads_filters_by_investigation_and_state(store: Store) -> None:
    domain = await add_entity(store, Entity(type=EntityType.DOMAIN, value="acme.com"))
    async with store.write() as tx:
        await tx.add_investigation("other")
        first = await tx.create_lead(
            INVESTIGATION, NewLead("infra-mapper", [domain], "First", Actor.BLACKBOARD)
        )
        second = await tx.create_lead(
            INVESTIGATION, NewLead("web-researcher", [domain], "Second", Actor.LEAD_AGENT)
        )
        other_lead = await tx.create_lead(
            "other", NewLead("infra-mapper", [domain], "Other inv", Actor.ANALYST)
        )

    assert await store.list_leads(INVESTIGATION) == [first, second]
    assert await store.list_leads(INVESTIGATION, state=LeadState.PROPOSED) == [first, second]
    assert await store.list_leads(INVESTIGATION, state=LeadState.APPROVED) == []
    assert await store.list_leads(
        INVESTIGATION, state=(LeadState.PROPOSED, LeadState.APPROVED)
    ) == [
        first,
        second,
    ]
    assert await store.list_leads(INVESTIGATION, state=()) == []
    assert await store.list_leads("other") == [other_lead]

    with pytest.raises(UnknownIdError, match="no investigation named 'nope'"):
        await store.list_leads("nope")


async def test_create_lead_and_add_lead_run_validate_inputs(store: Store) -> None:
    domain = await add_entity(store, Entity(type=EntityType.DOMAIN, value="acme.com"))
    async with store.write() as tx:
        await tx.add_investigation("other")
        analyst_ev = await tx.record_evidence(AnalystInput(INVESTIGATION, "analyst note"))
    other_run = await add_adapter_run(store, "dns", investigation="other")

    with pytest.raises(UnknownIdError, match="no lead l99"):
        await store.get_lead(VanteId(IdKind.LEAD, 99))

    with pytest.raises(TypeError, match="lead"):
        await store.get_lead(domain)

    with pytest.raises(ValueError, match="at least one subject"):
        async with store.write() as tx:
            await tx.create_lead(
                INVESTIGATION, NewLead("infra-mapper", [], "No subjects", Actor.ANALYST)
            )

    with pytest.raises(UnknownIdError, match="no entity e99"):
        async with store.write() as tx:
            await tx.create_lead(
                INVESTIGATION,
                NewLead(
                    "infra-mapper", [VanteId(IdKind.ENTITY, 99)], "Missing subject", Actor.ANALYST
                ),
            )

    for bad_proposer in (Actor.AUTO_APPROVE, Actor.SYSTEM):
        with pytest.raises(ValueError, match="proposed_by"):
            async with store.write() as tx:
                await tx.create_lead(
                    INVESTIGATION,
                    NewLead("infra-mapper", [domain], "Invalid proposer", bad_proposer),
                )

    with pytest.raises(ValueError, match="specialist"):
        async with store.write() as tx:
            await tx.create_lead(
                INVESTIGATION, NewLead("  ", [domain], "Blank specialist", Actor.ANALYST)
            )

    with pytest.raises(ValueError, match="rationale"):
        async with store.write() as tx:
            await tx.create_lead(
                INVESTIGATION, NewLead("infra-mapper", [domain], "   ", Actor.ANALYST)
            )

    with pytest.raises(ValueError, match="depth"):
        async with store.write() as tx:
            await tx.create_lead(
                INVESTIGATION,
                NewLead("infra-mapper", [domain], "Negative depth", Actor.ANALYST, depth=-1),
            )

    async with store.write() as tx:
        lead = await tx.create_lead(
            INVESTIGATION, NewLead("infra-mapper", [domain], "Valid lead", Actor.ANALYST)
        )

    with pytest.raises(StoreError, match="adapter_run"):
        async with store.write() as tx:
            await tx.add_lead_run(lead.id, analyst_ev)

    with pytest.raises(StoreError, match="different investigation"):
        async with store.write() as tx:
            await tx.add_lead_run(lead.id, other_run)

    with pytest.raises(UnknownIdError, match="no lead l99"):
        async with store.write() as tx:
            await tx.add_lead_run(VanteId(IdKind.LEAD, 99), other_run)


async def test_counting_leads_by_state_covers_one_investigation(store: Store) -> None:
    domain = await add_entity(store, Entity(type=EntityType.DOMAIN, value="acme.com"))
    async with store.write() as tx:
        await tx.add_investigation("other")
        leads = [
            await tx.create_lead(
                investigation, NewLead("infra-mapper", [domain], "Map infra", Actor.ANALYST)
            )
            for investigation in (INVESTIGATION, INVESTIGATION, INVESTIGATION, "other")
        ]
        await tx.transition_lead(leads[0].id, LeadTransition(LeadState.DISMISSED, Actor.ANALYST))

    counts = await store.count_leads(INVESTIGATION)
    assert counts == {LeadState.PROPOSED: 2, LeadState.DISMISSED: 1}
    assert counts[LeadState.DONE] == 0
    with pytest.raises(UnknownIdError, match="no investigation named 'nope'"):
        await store.count_leads("nope")
