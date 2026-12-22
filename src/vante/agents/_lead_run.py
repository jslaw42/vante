"""The lifecycle of one lead: its state changes around the job, and why a job can't start."""

from vante.schema import VanteId
from vante.specialists import SpecialistCapabilities
from vante.store import Actor, Lead, LeadState, Store, Transaction


async def return_to_approved(
    store: Store, lead_id: VanteId, *, reason: str, by_analyst: bool
) -> bool:
    """Reset a lead its job left `running` to `approved`, with a `system` audit entry and, if
    the analyst cancelled it, their own in the same transaction (ADR-0041).

    Returns `False` without writing if the lead isn't `running`. The state is read in the
    reset's own transaction: a cancelled write's shielded commit can still be queued on the
    writer, and a read on the reader connection would miss it.
    """
    async with store.write() as tx:
        current = await tx.get_lead(lead_id)
        if current.state is not LeadState.RUNNING:
            return False
        await tx.transition_lead(
            lead_id, LeadState.APPROVED, actor=Actor.SYSTEM, details={"reason": reason}
        )
        if by_analyst:
            await audit_analyst_cancel(tx, current)
    return True


async def audit_analyst_cancel(tx: Transaction, lead: Lead) -> None:
    """Record that the analyst cancelled `lead`'s job, which leaves it `approved`."""
    await tx.append_audit(
        lead.investigation,
        actor=Actor.ANALYST,
        action="lead_cancelled",
        subject=lead.id,
        details={"returned_to": LeadState.APPROVED.value},
    )


async def is_retried_failed_lead(store: Store, lead: Lead) -> bool:
    """Whether `lead` reached its current `approved` state from `failed`."""
    entries = await store.audit_log(lead.investigation)
    for entry in reversed(entries):
        if entry.subject == lead.id and entry.action == "lead_approved":
            return entry.details.get("from") == LeadState.FAILED.value
    return False


def unstartable_reason(capabilities: SpecialistCapabilities) -> str:
    """Explain why a specialist has no adapters on its effective allowlist for starting."""
    if capabilities.deselected_by is not None:
        return (
            f"specialist {capabilities.specialist.name!r} is disabled by "
            f"{capabilities.deselected_by}"
        )
    parts: list[str] = []
    for adapter in capabilities.adapters:
        if adapter.pullable or (
            capabilities.session and adapter.name in capabilities.session.declined
        ):
            parts.append(
                f"{adapter.name}: image not pulled yet (run `vante tools pull {adapter.name}`)"
            )
        else:
            parts.append(f"{adapter.name}: {adapter.reason or 'unavailable'}")
    detail = "; ".join(parts)
    return f"specialist {capabilities.specialist.name!r} has no startable adapters ({detail})"
