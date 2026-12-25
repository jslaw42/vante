"""The analyst's decisions on leads, without a session (`vante.leads`, ADR-0041)."""

from collections.abc import AsyncIterator, Sequence
from pathlib import Path

import pytest

from vante.leads import (
    LeadRefusal,
    RunConditions,
    RunRefusedError,
    approve_leads,
    create_manual_run,
    dismiss_leads,
)
from vante.schema import AdapterScope, Entity, EntityType, Scope, VanteId
from vante.specialists import AdapterCapability, AdapterState, Specialist, SpecialistCapabilities
from vante.store import (
    Actor,
    AnalystInput,
    AuditEntry,
    Lead,
    LeadState,
    LeadTransition,
    NewLead,
    Store,
    Transaction,
)

ACME = "acme"
E1, E2 = VanteId.parse("e1"), VanteId.parse("e2")
L1, L2, L9 = (VanteId.parse(text) for text in ("l1", "l2", "l9"))
DOMAIN = frozenset({EntityType.DOMAIN})


def mapper(
    scope: AdapterScope = AdapterScope.PASSIVE, state: AdapterState = AdapterState.RUNNABLE
) -> SpecialistCapabilities:
    """A specialist for Domains with one adapter, `scan`, of `scope`."""
    reason = "no image" if state is AdapterState.UNAVAILABLE else None
    return SpecialistCapabilities(
        specialist=Specialist(
            name="mapper", description="Map", accepts=DOMAIN, adapters=("scan",), prompt="Map."
        ),
        adapters=(
            AdapterCapability(name="scan", state=state, reason=reason, accepts=DOMAIN, scope=scope),
        ),
        session=None,
    )


def conditions(*specialists: SpecialistCapabilities, allow_active: bool = False) -> RunConditions:
    return RunConditions(specialists=specialists or (mapper(),), allow_active=allow_active)


@pytest.fixture
async def store(tmp_path: Path) -> AsyncIterator[Store]:
    """Two investigations, the Domain e1 and the email address e2."""
    async with await Store.open(tmp_path) as store:
        async with store.write() as tx:
            await tx.add_investigation(ACME)
            await tx.add_investigation("beta")
            said = await tx.record_evidence(AnalystInput(ACME, "seeds"))
            for kind, value in (
                (EntityType.DOMAIN, "example.com"),
                (EntityType.EMAIL, "jane@example.com"),
            ):
                await tx.upsert_entity(Entity(type=kind, value=value), evidence=said)
        yield store


async def lead_in(
    store: Store,
    *states: LeadState,
    investigation: str = ACME,
    scope: Scope = Scope.PASSIVE,
    specialist: str = "mapper",
) -> Lead:
    """A lead on e1 taken through `states`."""
    async with store.write() as tx:
        lead = await tx.create_lead(
            investigation,
            NewLead(specialist, [E1], "map it", scope=scope, proposed_by=Actor.BLACKBOARD),
        )
        for state in states:
            lead = await tx.transition_lead(
                lead.id,
                LeadTransition(
                    state,
                    Actor.SYSTEM,
                    error="broke" if state is LeadState.FAILED else None,
                    result_summary="Done." if state is LeadState.DONE else None,
                ),
            )
    return lead


async def audit_of(store: Store, lead: VanteId) -> list[AuditEntry]:
    return [entry for entry in await store.audit_log() if entry.subject == lead]


RUNNING = (LeadState.APPROVED, LeadState.RUNNING)


@pytest.mark.parametrize("path", [(), (*RUNNING, LeadState.FAILED)])
async def test_approving_a_proposed_or_failed_lead_is_audited_as_the_analyst(
    store: Store, path: Sequence[LeadState]
) -> None:
    lead = await lead_in(store, *path)

    result = await approve_leads(store, ACME, [lead.id], conditions())

    assert [(d.id, d.state) for d in result.decided] == [(lead.id, LeadState.APPROVED)]
    assert result.refused == ()
    assert await store.get_lead(lead.id) == result.decided[0]
    entry = (await audit_of(store, lead.id))[-1]
    assert (entry.action, entry.actor) == ("lead_approved", Actor.ANALYST)
    assert entry.details["from"] == lead.state.value


@pytest.mark.parametrize("path", [(), (LeadState.APPROVED,)])
async def test_dismissing_a_lead_that_hasnt_started_is_audited_as_the_analyst(
    store: Store, path: Sequence[LeadState]
) -> None:
    lead = await lead_in(store, *path)

    result = await dismiss_leads(store, ACME, [lead.id])

    assert [d.state for d in result.decided] == [LeadState.DISMISSED]
    entry = (await audit_of(store, lead.id))[-1]
    assert (entry.action, entry.actor) == ("lead_dismissed", Actor.ANALYST)


@pytest.mark.parametrize(
    ("verb", "path"),
    [
        ("approve", (LeadState.APPROVED,)),
        ("approve", RUNNING),
        ("approve", (*RUNNING, LeadState.DONE)),
        ("approve", (LeadState.DISMISSED,)),
        ("dismiss", RUNNING),
        ("dismiss", (*RUNNING, LeadState.DONE)),
        ("dismiss", (*RUNNING, LeadState.FAILED)),
        ("dismiss", (LeadState.DISMISSED,)),
    ],
)
async def test_an_invalid_transition_is_refused_without_writing(
    store: Store, verb: str, path: Sequence[LeadState]
) -> None:
    lead = await lead_in(store, *path)
    before = await store.audit_log()

    result = (
        await approve_leads(store, ACME, [lead.id], conditions())
        if verb == "approve"
        else await dismiss_leads(store, ACME, [lead.id])
    )

    reason = f"cannot {verb} (currently {lead.state.value})"
    assert result.decided == ()
    assert result.refused == (LeadRefusal(lead=lead.id, reason=reason, state=lead.state),)
    assert await store.get_lead(lead.id) == lead
    assert await store.audit_log() == before


@pytest.mark.parametrize("verb", ["approve", "dismiss"])
async def test_a_refused_lead_doesnt_stop_the_others(store: Store, verb: str) -> None:
    elsewhere = await lead_in(store, investigation="beta")
    here = await lead_in(store)
    ids = [L9, elsewhere.id, here.id]

    result = (
        await approve_leads(store, ACME, ids, conditions())
        if verb == "approve"
        else await dismiss_leads(store, ACME, ids)
    )

    assert [lead.id for lead in result.decided] == [here.id]
    assert [(r.lead, r.reason) for r in result.refused] == [
        (L9, "no such lead"),
        (elsewhere.id, "belongs to investigation 'beta'"),
    ]
    assert (await store.get_lead(elsewhere.id)).state is LeadState.PROPOSED


async def test_a_widened_lead_records_its_new_scope_and_needs_a_second_approval(
    store: Store,
) -> None:
    lead = await lead_in(store)
    active = conditions(mapper(AdapterScope.ACTIVE), allow_active=True)

    first = await approve_leads(store, ACME, [lead.id], active)

    assert first.decided == ()
    assert "widened from passive to active" in first.refused[0].reason
    held = await store.get_lead(lead.id)
    assert (held.state, held.scope) == (LeadState.PROPOSED, Scope.ACTIVE)
    second = await approve_leads(store, ACME, [lead.id], active)
    assert [d.id for d in second.decided] == [lead.id]
    actions = [entry.action for entry in await audit_of(store, lead.id)]
    assert actions == ["lead_proposed", "lead_held", "lead_approved"]


@pytest.mark.parametrize("specialist", ["mapper", "retired"])
async def test_an_active_lead_isnt_approved_in_a_passive_investigation(
    store: Store, specialist: str
) -> None:
    lead = await lead_in(store, scope=Scope.ACTIVE, specialist=specialist)

    result = await approve_leads(store, ACME, [lead.id], conditions(mapper(AdapterScope.ACTIVE)))

    assert result.decided == ()
    assert "active scope isn't permitted" in result.refused[0].reason
    assert (await store.get_lead(lead.id)).state is LeadState.PROPOSED


async def test_a_manual_run_is_a_lead_the_analyst_proposed_and_approved(store: Store) -> None:
    run = await create_manual_run(store, ACME, "mapper", [E1, E1], conditions())

    lead = await store.get_lead(run.lead.id)
    assert run.lead == lead
    assert run.explanation is None
    assert (lead.subjects, lead.state, lead.depth) == ((E1,), LeadState.APPROVED, 0)
    assert lead.rationale == "Manual run of mapper requested by analyst"
    assert [(e.action, e.actor) for e in await audit_of(store, lead.id)] == [
        ("lead_proposed", Actor.ANALYST),
        ("lead_approved", Actor.ANALYST),
    ]


@pytest.mark.parametrize(
    ("specialist", "entity", "known", "message"),
    [
        ("nope", E1, mapper(), "Unknown specialist 'nope'; known specialists: mapper"),
        ("mapper", VanteId.parse("e9"), mapper(), "No entity e9."),
        ("mapper", E2, mapper(), "does not accept email (e2); accepts: domain"),
        ("mapper", E1, mapper(state=AdapterState.UNAVAILABLE), "is disabled (no runnable"),
        ("mapper", E1, mapper(AdapterScope.ACTIVE), "Nothing for 'mapper' to run. Left off"),
    ],
)
async def test_a_refused_manual_run_writes_nothing(
    store: Store, specialist: str, entity: VanteId, known: SpecialistCapabilities, message: str
) -> None:
    before = await store.audit_log()

    with pytest.raises(RunRefusedError) as refused:
        await create_manual_run(store, ACME, specialist, [E1, entity], conditions(known))

    assert message in str(refused.value)
    assert await store.list_leads(ACME) == []
    assert await store.audit_log() == before


@pytest.mark.parametrize("decision", ["approve", "dismiss", "run"])
async def test_a_failing_decision_leaves_no_change_and_no_audit_entry(
    store: Store, monkeypatch: pytest.MonkeyPatch, decision: str
) -> None:
    """The second lead's transition fails after the first one's was written."""
    if decision != "run":
        await lead_in(store)
        await lead_in(store)
    leads, audit = await store.list_leads(ACME), await store.audit_log()
    real = Transaction.transition_lead

    async def fail_late(self: Transaction, lead: VanteId, transition: LeadTransition) -> Lead:
        changed = await real(self, lead, transition)
        if decision == "run" or lead == L2:
            raise RuntimeError("disk full")
        return changed

    monkeypatch.setattr(Transaction, "transition_lead", fail_late)

    decide = {
        "approve": lambda: approve_leads(store, ACME, [L1, L2], conditions()),
        "dismiss": lambda: dismiss_leads(store, ACME, [L1, L2]),
        "run": lambda: create_manual_run(store, ACME, "mapper", [E1], conditions()),
    }[decision]
    with pytest.raises(RuntimeError, match="disk full"):
        await decide()

    assert await store.list_leads(ACME) == leads
    assert await store.audit_log() == audit
