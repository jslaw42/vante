"""The analyst's decisions on leads: approving, dismissing and running (ADR-0041).

Each decision writes its change and audit entries in one transaction and returns what it did.
None of them starts a lead: the caller hands the approved ones to the lead dispatcher, which
also owns cancelling.
"""

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass

from vante.blackboard import hold_reason, propose_lead, scope_refusal
from vante.errors import VanteError
from vante.lead_scope import lead_scope
from vante.schema import VanteId
from vante.specialists import SpecialistCapabilities
from vante.store import (
    Actor,
    Lead,
    LeadState,
    LeadTransition,
    NewLead,
    Store,
    StoredEntity,
    Transaction,
    UnknownIdError,
)

_VERBS = {LeadState.APPROVED: "approve", LeadState.DISMISSED: "dismiss"}

_DECIDABLE = {
    LeadState.APPROVED: frozenset({LeadState.PROPOSED, LeadState.FAILED}),
    LeadState.DISMISSED: frozenset({LeadState.PROPOSED, LeadState.APPROVED}),
}
"""The states the analyst can decide from. The store also lets a running lead return to
`approved`, but only the dispatcher, which owns its job, may do that."""

type _Check = Callable[[Transaction, Lead], Awaitable[str | None]]
"""Why the analyst can't make this decision on a lead now, or `None`."""


class RunRefusedError(VanteError):
    """The analyst can't run this specialist on these entities. Nothing was written."""


@dataclass(frozen=True, kw_only=True)
class RunConditions:
    """What can run in the investigation when the analyst decides."""

    specialists: Sequence[SpecialistCapabilities]
    allow_active: bool
    """The investigation scope: whether it permits active collection (ADR-0031)."""

    def find(self, specialist: str) -> SpecialistCapabilities | None:
        return next((c for c in self.specialists if c.specialist.name == specialist), None)


@dataclass(frozen=True, kw_only=True)
class LeadRefusal:
    """A lead a decision left undecided, and why."""

    lead: VanteId
    reason: str
    state: LeadState | None = None
    """The state that rules the decision out; `None` when the reason is another one."""


@dataclass(frozen=True, kw_only=True)
class LeadDecisions:
    """What one decision on several leads did to each of them."""

    decided: tuple[Lead, ...]
    refused: tuple[LeadRefusal, ...]


@dataclass(frozen=True, kw_only=True)
class ManualRun:
    """The approved lead of a manual run."""

    lead: Lead
    explanation: str | None
    """Which adapters and subjects the investigation scope left out; `None` if none."""


async def approve_leads(
    store: Store,
    investigation: str,
    leads: Sequence[VanteId],
    conditions: RunConditions,
) -> LeadDecisions:
    """Approve each proposed or failed lead that is still permitted (ADR-0031, ADR-0033).

    Each is checked against its scope now, not when it was proposed. A lead whose scope changed
    since records its new scope and waits for a fresh approval, so no approval given for the
    other scope covers it.
    """
    allow_active = conditions.allow_active

    async def check(tx: Transaction, lead: Lead) -> str | None:
        capabilities = conditions.find(lead.specialist)
        if capabilities is None:
            return scope_refusal(lead.scope, allow_active=allow_active)
        # The whole allowlist, whether or not an adapter can run now.
        current = await lead_scope(
            tx, capabilities.adapters, lead.subjects, allow_active=allow_active
        )
        reason = hold_reason(lead, current, allow_active=allow_active)
        if reason is not None and lead.scope is not current.scope:
            await tx.hold_lead(lead.id, scope=current.scope, reason=reason)
        return reason

    return await _decide(store, investigation, leads, LeadState.APPROVED, check)


async def dismiss_leads(
    store: Store, investigation: str, leads: Sequence[VanteId]
) -> LeadDecisions:
    """Dismiss each lead that hasn't started. The caller cancels the queued ones' tasks."""
    return await _decide(store, investigation, leads, LeadState.DISMISSED)


async def create_manual_run(
    store: Store,
    investigation: str,
    specialist: str,
    entities: Sequence[VanteId],
    conditions: RunConditions,
) -> ManualRun:
    """Create and approve a lead of `specialist` on `entities`, as the analyst.

    Raises `RunRefusedError` for a specialist that is unknown or disabled, an entity that is
    unknown or not accepted, or when the investigation scope leaves nothing to run.
    """
    capabilities = _enabled(specialist, conditions)
    allow_active = conditions.allow_active
    async with store.write() as tx:
        subjects = [await _accepted(tx, entity, capabilities) for entity in entities]
        classified = await lead_scope(
            tx,
            capabilities.proposal_adapters(allow_active=allow_active),
            [subject.id for subject in subjects],
            allow_active=allow_active,
        )
        explanation = classified.explanation()
        if not classified.subjects:
            raise RunRefusedError(f"Nothing for {specialist!r} to run. {explanation}")
        rationale = f"Manual run of {specialist} requested by analyst"
        lead = await propose_lead(
            tx,
            investigation,
            NewLead(
                specialist=specialist,
                subjects=[subject.id for subject in classified.subjects],
                rationale=rationale if explanation is None else f"{rationale}. {explanation}",
                scope=classified.scope,
                proposed_by=Actor.ANALYST,
                depth=0,
            ),
        )
        lead = await tx.transition_lead(lead.id, LeadTransition(LeadState.APPROVED, Actor.ANALYST))
    return ManualRun(lead=lead, explanation=explanation)


async def _decide(
    store: Store,
    investigation: str,
    leads: Sequence[VanteId],
    to_state: LeadState,
    check: _Check | None = None,
) -> LeadDecisions:
    """Move each lead to `to_state` as the analyst, all in one transaction.

    A lead that can't be decided is refused and doesn't stop the others.
    """
    verb = _VERBS[to_state]
    decided: list[Lead] = []
    refused: list[LeadRefusal] = []
    async with store.write() as tx:
        for lead_id in leads:
            try:
                lead = await tx.get_lead(lead_id)
            except UnknownIdError:
                refused.append(LeadRefusal(lead=lead_id, reason="no such lead"))
                continue
            if lead.investigation != investigation:
                reason = f"belongs to investigation {lead.investigation!r}"
                refused.append(LeadRefusal(lead=lead_id, reason=reason))
                continue
            if lead.state not in _DECIDABLE[to_state]:
                reason = f"cannot {verb} (currently {lead.state.value})"
                refused.append(LeadRefusal(lead=lead_id, reason=reason, state=lead.state))
                continue
            refusal = None if check is None else await check(tx, lead)
            if refusal is not None:
                refused.append(LeadRefusal(lead=lead_id, reason=refusal))
                continue
            decided.append(
                await tx.transition_lead(lead_id, LeadTransition(to_state, Actor.ANALYST))
            )
    return LeadDecisions(decided=tuple(decided), refused=tuple(refused))


def _enabled(name: str, conditions: RunConditions) -> SpecialistCapabilities:
    capabilities = conditions.find(name)
    if capabilities is None:
        known = ", ".join(sorted(c.specialist.name for c in conditions.specialists)) or "none"
        raise RunRefusedError(f"Unknown specialist {name!r}; known specialists: {known}")
    if not capabilities.enabled:
        reason = capabilities.disabled_reason or "unavailable"
        raise RunRefusedError(f"Specialist {name!r} is disabled ({reason}).")
    return capabilities


async def _accepted(
    tx: Transaction, entity_id: VanteId, capabilities: SpecialistCapabilities
) -> StoredEntity:
    try:
        entity = await tx.get_entity(entity_id)
    except UnknownIdError:
        raise RunRefusedError(f"No entity {entity_id}.") from None
    specialist = capabilities.specialist
    if entity.type not in specialist.accepts:
        accepted = ", ".join(sorted(t.value for t in specialist.accepts))
        raise RunRefusedError(
            f"Specialist {specialist.name!r} does not accept {entity.type.value} "
            f"({entity.id}); accepts: {accepted}"
        )
    return entity
