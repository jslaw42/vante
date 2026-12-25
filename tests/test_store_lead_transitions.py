"""The lifecycle of a lead: transitions, reports and holds, each audited."""

import pytest
from store_support import INVESTIGATION, add_entity

from vante.schema import Entity, EntityType, IdKind, Scope, VanteId
from vante.store import (
    Actor,
    InvalidTransitionError,
    Lead,
    LeadState,
    LeadTransition,
    NewLead,
    Store,
    StoreError,
    Transaction,
    UnknownIdError,
)

# Independent spec of the lead lifecycle from ADR-0007 / ADR-0023 / issue #43.
_TRANSITION_CASES = [
    (LeadState.PROPOSED, LeadState.APPROVED, Actor.AUTO_APPROVE),
    (LeadState.PROPOSED, LeadState.DISMISSED, Actor.ANALYST),
    (LeadState.APPROVED, LeadState.RUNNING, Actor.SYSTEM),
    (LeadState.APPROVED, LeadState.DISMISSED, Actor.ANALYST),
    (LeadState.RUNNING, LeadState.DONE, Actor.SYSTEM),
    (LeadState.RUNNING, LeadState.FAILED, Actor.SYSTEM),
    (LeadState.RUNNING, LeadState.APPROVED, Actor.SYSTEM),
    (LeadState.FAILED, LeadState.APPROVED, Actor.ANALYST),
]

_ALLOWED_TRANSITIONS = {(src, dst) for src, dst, _ in _TRANSITION_CASES}

_ALL_TRANSITION_PAIRS: list[tuple[LeadState, LeadState]] = [
    (src, dst) for src in LeadState for dst in LeadState
]

_FORBIDDEN_TRANSITIONS: list[tuple[LeadState, LeadState]] = [
    pair for pair in _ALL_TRANSITION_PAIRS if pair not in _ALLOWED_TRANSITIONS
]


async def _lead_in_state(store: Store, target: LeadState) -> Lead:
    """Create a fresh lead and walk it through valid transitions to `target`."""
    domain = await add_entity(store, Entity(type=EntityType.DOMAIN, value="acme.com"))
    async with store.write() as tx:
        lead = await tx.create_lead(
            INVESTIGATION, NewLead("infra-mapper", [domain], "Lifecycle test", Actor.BLACKBOARD)
        )
        paths: dict[LeadState, list[tuple[LeadState, Actor]]] = {
            LeadState.PROPOSED: [],
            LeadState.APPROVED: [(LeadState.APPROVED, Actor.ANALYST)],
            LeadState.RUNNING: [
                (LeadState.APPROVED, Actor.ANALYST),
                (LeadState.RUNNING, Actor.SYSTEM),
            ],
            LeadState.DONE: [
                (LeadState.APPROVED, Actor.ANALYST),
                (LeadState.RUNNING, Actor.SYSTEM),
                (LeadState.DONE, Actor.SYSTEM),
            ],
            LeadState.FAILED: [
                (LeadState.APPROVED, Actor.ANALYST),
                (LeadState.RUNNING, Actor.SYSTEM),
                (LeadState.FAILED, Actor.SYSTEM),
            ],
            LeadState.DISMISSED: [(LeadState.DISMISSED, Actor.ANALYST)],
        }
        for step, actor in paths[target]:
            lead = await tx.transition_lead(
                lead.id,
                LeadTransition(
                    step,
                    actor,
                    result_summary="finished" if step is LeadState.DONE else None,
                    error="timeout" if step is LeadState.FAILED else None,
                ),
            )
    return lead


@pytest.mark.parametrize(
    ("from_state", "to_state", "actor"),
    _TRANSITION_CASES,
)
async def test_every_allowed_lead_transition_succeeds_and_writes_one_audit_entry(
    store: Store, from_state: LeadState, to_state: LeadState, actor: Actor
) -> None:
    lead = await _lead_in_state(store, from_state)
    audit_before = await store.audit_log(INVESTIGATION)

    async with store.write() as tx:
        updated = await tx.transition_lead(
            lead.id,
            LeadTransition(
                to_state,
                actor,
                details={"error": "fake", "result_summary": "fake", "note": "kept"},
                result_summary="found 3 subdomains" if to_state is LeadState.DONE else None,
                error="container timed out" if to_state is LeadState.FAILED else None,
            ),
        )

    assert updated.state is to_state
    assert updated.updated_at >= lead.updated_at
    assert await store.get_lead(lead.id) == updated

    if to_state is LeadState.RUNNING:
        assert updated.started_at is not None
        assert updated.finished_at is None
    elif to_state is LeadState.DONE:
        assert updated.result_summary == "found 3 subdomains"
        assert updated.error is None
        assert updated.finished_at is not None
    elif to_state is LeadState.FAILED:
        assert updated.error == "container timed out"
        assert updated.result_summary is None
        assert updated.finished_at is not None
    elif from_state is LeadState.FAILED and to_state is LeadState.APPROVED:
        assert updated.error is None
        assert updated.finished_at is None
        assert updated.reported_at is None

    audit_after = await store.audit_log(INVESTIGATION)
    assert len(audit_after) == len(audit_before) + 1
    entry = audit_after[-1]
    assert entry.actor is actor
    assert entry.action == f"lead_{to_state.value}"
    assert entry.subject == lead.id
    assert entry.details["from"] == from_state.value
    assert entry.details["to"] == to_state.value
    assert entry.details["note"] == "kept"
    assert entry.details.get("error") == updated.error
    assert entry.details.get("result_summary") == updated.result_summary


@pytest.mark.parametrize(("from_state", "to_state"), _FORBIDDEN_TRANSITIONS)
async def test_every_disallowed_lead_transition_is_refused_with_nothing_written(
    store: Store, from_state: LeadState, to_state: LeadState
) -> None:
    lead = await _lead_in_state(store, from_state)
    audit_before = await store.audit_log(INVESTIGATION)

    with pytest.raises(InvalidTransitionError):
        async with store.write() as tx:
            await tx.transition_lead(lead.id, LeadTransition(to_state, Actor.ANALYST))

    assert await store.get_lead(lead.id) == lead
    assert await store.audit_log(INVESTIGATION) == audit_before


async def test_transition_rolls_back_lead_and_audit_together_on_transaction_failure(
    store: Store,
) -> None:
    lead = await _lead_in_state(store, LeadState.PROPOSED)
    audit_before = await store.audit_log(INVESTIGATION)

    async def _fail_after_transition() -> None:
        async with store.write() as tx:
            await tx.transition_lead(lead.id, LeadTransition(LeadState.APPROVED, Actor.ANALYST))
            raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        await _fail_after_transition()

    assert await store.get_lead(lead.id) == lead
    assert await store.audit_log(INVESTIGATION) == audit_before


@pytest.mark.parametrize("to_state", [LeadState.DONE, LeadState.FAILED])
@pytest.mark.parametrize("payload", [None, "", " \t\n"])
async def test_terminal_transition_requires_a_report_or_error(
    store: Store, to_state: LeadState, payload: str | None
) -> None:
    lead = await _lead_in_state(store, LeadState.RUNNING)
    audit_before = await store.audit_log(INVESTIGATION)

    async with store.write() as tx:
        with pytest.raises(
            ValueError, match="result_summary" if to_state is LeadState.DONE else "error"
        ):
            await tx.transition_lead(
                lead.id,
                LeadTransition(
                    to_state,
                    Actor.SYSTEM,
                    result_summary=payload if to_state is LeadState.DONE else None,
                    error=payload if to_state is LeadState.FAILED else None,
                ),
            )

    assert await store.get_lead(lead.id) == lead
    assert await store.audit_log(INVESTIGATION) == audit_before


async def test_transition_refuses_mismatched_result_summary_or_error_with_nothing_written(
    store: Store,
) -> None:
    lead = await _lead_in_state(store, LeadState.PROPOSED)
    audit_before = await store.audit_log(INVESTIGATION)

    with pytest.raises(ValueError, match="result_summary"):
        async with store.write() as tx:
            await tx.transition_lead(
                lead.id, LeadTransition(LeadState.APPROVED, Actor.ANALYST, result_summary="nope")
            )

    with pytest.raises(ValueError, match="error"):
        async with store.write() as tx:
            await tx.transition_lead(
                lead.id, LeadTransition(LeadState.APPROVED, Actor.ANALYST, error="nope")
            )

    assert await store.get_lead(lead.id) == lead
    assert await store.audit_log(INVESTIGATION) == audit_before


async def test_mark_lead_reported_records_timestamp_only_on_done_or_failed_leads(
    store: Store,
) -> None:
    done_lead = await _lead_in_state(store, LeadState.DONE)
    failed_lead = await _lead_in_state(store, LeadState.FAILED)
    proposed_lead = await _lead_in_state(store, LeadState.PROPOSED)

    async with store.write() as tx:
        reported_done = await tx.mark_lead_reported(done_lead.id)
        reported_failed = await tx.mark_lead_reported(failed_lead.id)

    assert reported_done.reported_at is not None
    assert reported_failed.reported_at is not None
    assert await store.get_lead(done_lead.id) == reported_done

    # Re-approving a reported failed lead clears reported_at so its retry is delivered again.
    async with store.write() as tx:
        retried = await tx.transition_lead(
            failed_lead.id, LeadTransition(LeadState.APPROVED, Actor.ANALYST)
        )
    assert retried.reported_at is None
    assert retried.error is None

    with pytest.raises(StoreError, match="done or failed"):
        async with store.write() as tx:
            await tx.mark_lead_reported(proposed_lead.id)


@pytest.mark.parametrize("from_state", [LeadState.PROPOSED, LeadState.APPROVED])
async def test_holding_a_lead_returns_it_for_review_with_its_current_scope_and_audits_why(
    store: Store, from_state: LeadState
) -> None:
    lead = await _lead_in_state(store, from_state)

    async with store.write() as tx:
        held = await tx.hold_lead(lead.id, scope=Scope.ACTIVE, reason="its scope widened")

    assert held.state is LeadState.PROPOSED
    assert held.scope is Scope.ACTIVE
    assert await store.get_lead(lead.id) == held
    entry = (await store.audit_log(INVESTIGATION))[-1]
    assert (entry.actor, entry.action, entry.subject) == (Actor.SYSTEM, "lead_held", lead.id)
    assert entry.details == {
        "from": from_state.value,
        "to": "proposed",
        "scope_from": "passive",
        "scope_to": "active",
        "reason": "its scope widened",
    }


async def test_holding_a_failed_lead_keeps_it_failed_with_its_current_scope(store: Store) -> None:
    lead = await _lead_in_state(store, LeadState.FAILED)

    async with store.write() as tx:
        held = await tx.hold_lead(lead.id, scope=Scope.ACTIVE, reason="its scope widened")

    assert held.state is LeadState.FAILED
    assert held.scope is Scope.ACTIVE
    assert held.error == lead.error
    entry = (await store.audit_log(INVESTIGATION))[-1]
    assert (entry.action, entry.details["from"], entry.details["to"]) == (
        "lead_held",
        "failed",
        "failed",
    )


@pytest.mark.parametrize("from_state", [LeadState.RUNNING, LeadState.DONE, LeadState.DISMISSED])
async def test_only_a_lead_waiting_for_review_can_be_held(
    store: Store, from_state: LeadState
) -> None:
    lead = await _lead_in_state(store, from_state)
    audit_before = await store.audit_log(INVESTIGATION)

    with pytest.raises(InvalidTransitionError):
        async with store.write() as tx:
            await tx.hold_lead(lead.id, scope=Scope.ACTIVE, reason="widened")

    assert await store.get_lead(lead.id) == lead
    assert await store.audit_log(INVESTIGATION) == audit_before


async def test_only_a_lead_approved_after_failing_is_a_retry(store: Store) -> None:
    domain = await add_entity(store, Entity(type=EntityType.DOMAIN, value="acme.com"))

    async def approved_lead(tx: Transaction) -> VanteId:
        lead = await tx.create_lead(
            INVESTIGATION, NewLead("infra-mapper", [domain], "Map infra", Actor.ANALYST)
        )
        await tx.transition_lead(lead.id, LeadTransition(LeadState.APPROVED, Actor.ANALYST))
        return lead.id

    async def fail(tx: Transaction, lead: VanteId) -> None:
        await tx.transition_lead(lead, LeadTransition(LeadState.RUNNING, Actor.SYSTEM))
        await tx.transition_lead(
            lead, LeadTransition(LeadState.FAILED, Actor.SYSTEM, error="timeout")
        )

    async with store.write() as tx:
        lead = await approved_lead(tx)
        other = await approved_lead(tx)
        await fail(tx, other)
        await tx.transition_lead(other, LeadTransition(LeadState.APPROVED, Actor.ANALYST))
    assert not await store.is_retried_lead(lead)
    assert await store.is_retried_lead(other)

    # Interrupted: approved again, but from running, so it resumes.
    async with store.write() as tx:
        await tx.transition_lead(other, LeadTransition(LeadState.RUNNING, Actor.SYSTEM))
        await tx.transition_lead(other, LeadTransition(LeadState.APPROVED, Actor.SYSTEM))
    assert not await store.is_retried_lead(other)

    # An approval that doesn't say what it came from isn't a retry.
    async with store.write() as tx:
        await tx.append_audit(
            INVESTIGATION, actor=Actor.SYSTEM, action="lead_approved", subject=other
        )
    assert not await store.is_retried_lead(other)

    with pytest.raises(UnknownIdError, match="no lead l99"):
        await store.is_retried_lead(VanteId(IdKind.LEAD, 99))
