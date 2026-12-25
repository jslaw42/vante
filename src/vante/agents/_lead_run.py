"""The lifecycle of one lead: its state changes around the job, the specialist's run between
them, and why a job can't start.

From the move to `running` until `finish_lead` commits, a lead is only `running` while its job
owns it. Whatever ends the job early returns the lead to `approved`.
"""

import asyncio
import logging
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

import httpcore2
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.errors import NodeCancelledError

from vante.agents._holds import clear_provider
from vante.agents._pulls import ImagePulls, JobSettings, PreparedImages
from vante.agents.specialist import (
    SpecialistOutcome,
    SpecialistRequest,
    finish_shielded,
    resolve_lead_subjects,
    run_specialist,
    thread_id,
)
from vante.approvals import ProviderGate
from vante.blackboard import Blackboard, FinishedLead, finish_lead
from vante.config import AutoApprovePolicy
from vante.progress import JobProgress
from vante.redaction import process_redactor
from vante.runner import AdapterRunner
from vante.schema import VanteId
from vante.specialists import SpecialistCapabilities
from vante.store import Actor, Lead, LeadState, LeadTransition, Store, Transaction

_logger = logging.getLogger(__name__)


@dataclass(kw_only=True)
class LeadJobs:
    """Takes approved leads from `running` to done or failed, or back to `approved`."""

    store: Store
    checkpointer: BaseCheckpointSaver[Any]
    runner: AdapterRunner
    pulls: ImagePulls
    provider_gate: ProviderGate
    progress: JobProgress
    auto_approve: Callable[[], AutoApprovePolicy] | None
    """The session's policy when a lead finishes; `None` is the config's."""
    on_capabilities: Callable[[tuple[SpecialistCapabilities, ...]], None] | None
    """Told what specialists can run whenever a job has checked."""
    llm_network: httpcore2.NetworkBackend | None
    _unaudited_cancels: set[VanteId] = field(default_factory=set, init=False, repr=False)
    """Leads the analyst is cancelling, until the entry for it is written."""

    async def run(
        self, lead: Lead, settings: JobSettings, prepared: PreparedImages
    ) -> FinishedLead:
        """Run the approved `lead` to its end, or return it to `approved` and raise."""
        self._report_capabilities(prepared.capabilities)
        if await self.store.is_retried_lead(lead.id):
            await self.checkpointer.adelete_thread(thread_id(lead.id))

        # Anything that ends the job early (a cancellation, even one arriving while a shielded
        # commit lands, or a failing finish) resets the lead. The reset is a no-op if the lead
        # never reached `running` or already finished.
        try:
            outcome = await self._run_job(lead, settings, prepared)
            return await self._finish(lead, settings, outcome)
        except (asyncio.CancelledError, NodeCancelledError):
            await self._reset_to_approved(
                lead.id, reason="cancelled", by_analyst=lead.id in self._unaudited_cancels
            )
            raise asyncio.CancelledError from None
        except BaseException:
            await self._reset_to_approved(lead.id, reason="dispatcher error")
            raise

    @contextmanager
    def cancelled_by_analyst(self, lead_id: VanteId) -> Generator[Callable[[], bool]]:
        """Treat a cancellation of `lead_id`'s job inside this block as the analyst's, so their
        audit entry joins the lead's reset. Yields whether that entry was written."""
        self._unaudited_cancels.add(lead_id)
        try:
            yield lambda: lead_id not in self._unaudited_cancels
        finally:
            self._unaudited_cancels.discard(lead_id)

    def _report_capabilities(self, capabilities: tuple[SpecialistCapabilities, ...]) -> None:
        if self.on_capabilities is not None:
            self.on_capabilities(capabilities)

    async def _run_job(
        self, lead: Lead, settings: JobSettings, prepared: PreparedImages
    ) -> SpecialistOutcome:
        async with self.store.write() as tx:
            running_lead = await tx.transition_lead(
                lead.id, LeadTransition(LeadState.RUNNING, Actor.SYSTEM)
            )
        subjects = await resolve_lead_subjects(self.store, running_lead)
        with self.progress.running(running_lead, subjects):
            if prepared.pull_error is not None:
                return SpecialistOutcome(error=prepared.pull_error)
            caps = next(
                (c for c in prepared.capabilities if c.specialist.name == lead.specialist), None
            )
            return await self._run_specialist(running_lead, caps, settings)

    async def _run_specialist(
        self, lead: Lead, caps: SpecialistCapabilities | None, settings: JobSettings
    ) -> SpecialistOutcome:
        """Run `lead`'s specialist, turning any failure other than cancellation into an error.

        The specialist's provider is cleared first, so a provider that isn't approved fails
        the lead before anything is sent to it, however the lead was approved.
        """
        if caps is None:
            return SpecialistOutcome(error=f"unknown specialist {lead.specialist!r}")
        if not caps.starting_allowlist:
            return SpecialistOutcome(error=unstartable_reason(caps))
        specialist = caps.specialist
        try:
            await clear_provider(self.provider_gate, specialist, settings.config, settings.source)
            return await run_specialist(
                SpecialistRequest(lead=lead, capabilities=caps, config=settings.config),
                runner=self.runner,
                checkpointer=self.checkpointer,
                llm_network=self.llm_network,
            )
        except NodeCancelledError:
            raise
        except Exception as error:
            _logger.exception("The %s specialist failed on lead %s", specialist.name, lead.id)
            message = str(error) or type(error).__name__
            return SpecialistOutcome(error=process_redactor().redact_text(message))

    async def _finish(
        self, lead: Lead, settings: JobSettings, outcome: SpecialistOutcome
    ) -> FinishedLead:
        # Proposals use current availability, independent of the starting allowlist.
        capabilities = await self.pulls.capabilities(settings)
        self._report_capabilities(capabilities)
        config = settings.config
        blackboard = Blackboard(
            specialists=capabilities,
            policy=config.auto_approve if self.auto_approve is None else self.auto_approve(),
            max_depth=config.blackboard.max_depth,
            allow_active=config.allow_active,
        )
        return await finish_lead(
            self.store, lead.id, blackboard, report=outcome.report, error=outcome.error
        )

    async def _reset_to_approved(
        self, lead_id: VanteId, *, reason: str, by_analyst: bool = False
    ) -> None:
        """Reset a lead its job left `running`, even if the job is cancelled again."""

        async def write_reset() -> None:
            if await return_to_approved(self.store, lead_id, reason=reason, by_analyst=by_analyst):
                self._unaudited_cancels.discard(lead_id)

        await finish_shielded(write_reset())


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
            lead_id,
            LeadTransition(LeadState.APPROVED, Actor.SYSTEM, details={"reason": reason}),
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
