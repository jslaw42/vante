"""The leads tests hand to the lead dispatcher, in the investigation `acme`."""

from fake_registry import E1

from vante.schema import Scope, VanteId
from vante.store import Actor, Lead, LeadState, LeadTransition, NewLead, Store


async def create_approved_lead(
    store: Store,
    *,
    specialist: str = "infra-mapper",
    subjects: list[VanteId] | None = None,
    rationale: str = "map seed",
    scope: Scope = Scope.PASSIVE,
) -> Lead:
    """A lead the analyst proposed and approved."""
    async with store.write() as tx:
        lead = await tx.create_lead(
            "acme",
            NewLead(
                specialist,
                subjects if subjects is not None else [E1],
                rationale,
                scope=scope,
                proposed_by=Actor.ANALYST,
            ),
        )
        return await tx.transition_lead(lead.id, LeadTransition(LeadState.APPROVED, Actor.ANALYST))


async def audited_actions(store: Store, lead: VanteId) -> list[tuple[str, Actor]]:
    """What the audit log says happened to `lead`, and who did it."""
    return [(e.action, e.actor) for e in await store.audit_log("acme") if e.subject == lead]
