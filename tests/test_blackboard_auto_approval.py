"""The auto-approve policy and the investigation scope it stays in (ADR-0022, ADR-0031)."""

import pytest
from blackboard_support import INVESTIGATION

from vante.blackboard import (
    propose_lead,
    scope_refusal,
)
from vante.config import AutoApprovePolicy
from vante.schema import (
    Entity,
    EntityType,
    Scope,
    VanteId,
)
from vante.store import (
    Actor,
    AnalystInput,
    LeadState,
    NewLead,
    Store,
)

pytestmark = pytest.mark.usefixtures("registry_specialists")


async def add_seed(store: Store, value: str) -> VanteId:
    async with store.write() as tx:
        evidence = await tx.record_evidence(AnalystInput(INVESTIGATION, f"seed {value}"))
        stored = await tx.upsert_entity(
            Entity(type=EntityType.DOMAIN, value=value), evidence=evidence
        )
        await tx.add_seed(INVESTIGATION, stored.id)
    return stored.id


async def test_under_off_a_proposed_lead_waits_for_the_analyst(store: Store) -> None:
    subject = await add_seed(store, "example.com")

    async with store.write() as tx:
        lead = await propose_lead(
            tx,
            INVESTIGATION,
            NewLead(
                "infra-mapper",
                [subject],
                "map it",
                scope=Scope.PASSIVE,
                proposed_by=Actor.LEAD_AGENT,
                depth=0,
            ),
            policy=AutoApprovePolicy.OFF,
        )

    assert lead.state is LeadState.PROPOSED
    actions = [(e.actor, e.action) for e in await store.audit_log(INVESTIGATION)]
    assert actions == [(Actor.LEAD_AGENT, "lead_proposed")]


@pytest.mark.parametrize("proposed_by", [Actor.BLACKBOARD, Actor.LEAD_AGENT, Actor.ANALYST])
async def test_under_passive_only_a_passive_blackboard_lead_is_auto_approved(
    store: Store, proposed_by: Actor
) -> None:
    subject = await add_seed(store, "example.com")

    async with store.write() as tx:
        lead = await propose_lead(
            tx,
            INVESTIGATION,
            NewLead(
                "infra-mapper",
                [subject],
                "map it",
                scope=Scope.PASSIVE,
                proposed_by=proposed_by,
                depth=0,
            ),
            policy=AutoApprovePolicy.PASSIVE,
        )

    log = await store.audit_log(INVESTIGATION)
    if proposed_by is not Actor.BLACKBOARD:
        assert lead.state is LeadState.PROPOSED
        assert [e.action for e in log] == ["lead_proposed"]
        return
    assert lead.state is LeadState.APPROVED
    assert [(e.actor, e.action, e.subject) for e in log] == [
        (proposed_by, "lead_proposed", lead.id),
        (Actor.AUTO_APPROVE, "lead_approved", lead.id),
    ]
    assert log[1].details["policy"] == "passive"


async def test_under_passive_an_active_lead_waits_for_the_analyst(store: Store) -> None:
    subject = await add_seed(store, "example.com")

    async with store.write() as tx:
        lead = await propose_lead(
            tx,
            INVESTIGATION,
            NewLead(
                "infra-mapper",
                [subject],
                "scan it",
                scope=Scope.ACTIVE,
                proposed_by=Actor.LEAD_AGENT,
                depth=0,
            ),
            policy=AutoApprovePolicy.PASSIVE,
        )

    assert lead.state is LeadState.PROPOSED


@pytest.mark.parametrize(
    ("policy", "scope", "allow_active", "approved"),
    [
        (AutoApprovePolicy.OFF, Scope.PASSIVE, False, False),
        (AutoApprovePolicy.OFF, Scope.ACTIVE, True, False),
        (AutoApprovePolicy.PASSIVE, Scope.PASSIVE, False, True),
        (AutoApprovePolicy.PASSIVE, Scope.ACTIVE, True, False),
        (AutoApprovePolicy.ON, Scope.PASSIVE, False, True),
        (AutoApprovePolicy.ON, Scope.ACTIVE, False, False),
        (AutoApprovePolicy.ON, Scope.ACTIVE, True, True),
    ],
)
async def test_the_policy_approves_only_within_the_investigation_scope(
    store: Store, policy: AutoApprovePolicy, scope: Scope, allow_active: bool, approved: bool
) -> None:
    subject = await add_seed(store, "example.com")

    async with store.write() as tx:
        lead = await propose_lead(
            tx,
            INVESTIGATION,
            NewLead(
                "infra-mapper",
                [subject],
                "map it",
                scope=scope,
                proposed_by=Actor.BLACKBOARD,
                depth=0,
            ),
            policy=policy,
            allow_active=allow_active,
        )

    assert (lead.state is LeadState.APPROVED) is approved


def test_only_active_leads_outside_a_passive_investigation_are_refused() -> None:
    assert scope_refusal(Scope.PASSIVE, allow_active=False) is None
    assert scope_refusal(Scope.ACTIVE, allow_active=True) is None
    reason = scope_refusal(Scope.ACTIVE, allow_active=False)
    assert reason is not None
    assert "allow_active = true" in reason
