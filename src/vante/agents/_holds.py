"""What must hold before a lead runs: it is approved, within the investigation scope as it is
now (ADR-0031, ADR-0033), and its specialist's provider is approved (ADR-0028)."""

from collections.abc import Mapping
from dataclasses import dataclass

from vante.adapters.registry import Registry
from vante.approvals import ProviderGate, SelectedModel, provider_use
from vante.blackboard import hold_reason
from vante.config import Config, ModelRole
from vante.errors import VanteError
from vante.lead_scope import lead_scope
from vante.redaction import process_redactor
from vante.schema import VanteId
from vante.specialists import Specialist, allowlist_manifests, bundled_specialists
from vante.store import Lead, LeadState, Store
from vante.tools import SettingSource


class LeadDispatchError(VanteError):
    """A lead cannot be dispatched (unknown lead ID or not in `approved` state)."""


class LeadHeldError(LeadDispatchError):
    """An approved lead went back to `proposed` before it started, because the investigation
    scope doesn't permit it or its scope widened since approval (ADR-0031, ADR-0033)."""

    def __init__(self, lead: VanteId, reason: str) -> None:
        super().__init__(f"held {lead} for review: {reason}")
        self.lead = lead
        self.reason = reason


def refuse_unapproved(lead: Lead) -> None:
    """Raise `LeadDispatchError` unless `lead` is `approved`."""
    if lead.state is not LeadState.APPROVED:
        raise LeadDispatchError(f"lead {lead.id} is {lead.state.value}, not approved")


@dataclass(frozen=True, kw_only=True)
class ScopeCheck:
    """Holds leads whose scope isn't permitted when they are about to start."""

    store: Store
    registry: Registry
    specialists: Mapping[str, Specialist] | None
    """The specialists by name; `None` is the bundled ones."""

    async def permitted_adapters(self, lead: Lead, *, allow_active: bool) -> set[str]:
        """Return permitted adapter names, or hold the lead and raise `LeadHeldError`.

        The lead is classified per adapter and subject from the manifests of the specialist's
        whole allowlist and the project's subject hosts now (ADR-0033), so classifying it
        checks no container image.
        """
        catalog = (
            bundled_specialists(self.registry) if self.specialists is None else self.specialists
        )
        specialist = catalog.get(lead.specialist)
        if specialist is None:
            return set()  # An unknown specialist fails the lead without running anything.
        adapters = allowlist_manifests(specialist, self.registry)
        current = await lead_scope(self.store, adapters, lead.subjects, allow_active=allow_active)
        reason = hold_reason(lead, current, allow_active=allow_active)
        if reason is None:
            return {pair.adapter for pair in current.pairs}
        async with self.store.write() as tx:
            # Read again in the hold's own transaction: the lead may have changed meanwhile.
            refuse_unapproved(await tx.get_lead(lead.id))
            await tx.hold_lead(lead.id, scope=current.scope, reason=reason)
        raise LeadHeldError(lead.id, process_redactor().redact_text(reason))


async def clear_provider(
    gate: ProviderGate, specialist: Specialist, config: Config, source: SettingSource
) -> None:
    """Have `gate` clear the provider `specialist`'s model runs on, or raise its refusal."""
    model = None
    if specialist.model is not None:
        model = SelectedModel(
            reference=specialist.model,
            source=f"the {specialist.name} specialist definition (model)",
        )
    await gate.clear(
        provider_use(
            config,
            ModelRole.SPECIALIST,
            purpose=f"the {specialist.name} specialist",
            source=source,
            model=model,
        )
    )
