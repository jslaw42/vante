"""The lead dispatcher: deterministic asyncio runner for approved leads (ADR-0022).

The dispatcher contains no LLM and is the one component that runs leads. It picks up approved
leads up to `concurrency.specialists` (default 3), recomputes specialist capabilities before
starting each lead (ADR-0020), manages checkpoint threads (`lead-l<n>`), and finishes each
lead atomically via `finish_lead` (state transition, report or error, blackboard proposals,
auto-approvals and every audit entry in one transaction).

- An interrupted lead (`running` back to `approved`) resumes `lead-l<n>` from its newest
  checkpoint with no dangling tool calls.
- A retried failed lead (`failed` back to `approved`) deletes its `lead-l<n>` thread and
  starts fresh.
- Cancelling a running lead task kills any running containers (handled by `container_runner`)
  and resets the lead back to `approved` with a `system` audit entry.
"""

import asyncio
import inspect
import logging
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Any

import httpcore2
import httpx2
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.errors import NodeCancelledError

from vante.adapters.base import RunnerError
from vante.adapters.registry import Registry, bundled_registry
from vante.agents.specialist import (
    SpecialistOutcome,
    finish_shielded,
    resolve_lead_subjects,
    run_specialist,
    thread_id,
)
from vante.approvals import ProviderGate, provider_use, trusted_providers
from vante.blackboard import Blackboard, FinishedLead, finish_lead, hold_reason
from vante.config import AutoApprovePolicy, Config, ModelRole, load_config, setting_source
from vante.container_runner import ContainerCli, DockerCli, PullError
from vante.errors import VanteError
from vante.lead_scope import lead_scope
from vante.progress import JobProgress
from vante.project import INVESTIGATIONS_DIR
from vante.redaction import process_redactor, sync_redactor
from vante.schema import VanteId
from vante.specialists import (
    SessionPulls,
    Specialist,
    SpecialistCapabilities,
    allowlist_manifests,
    bundled_specialists,
    specialist_capabilities,
)
from vante.store import Actor, Lead, LeadState, Store, UnknownIdError
from vante.tools import SettingSource, pull_image

_logger = logging.getLogger(__name__)

type OnLeadFinished = Callable[[FinishedLead], Awaitable[None] | None]
type OnLeadError = Callable[[VanteId, BaseException], None]


class LeadDispatchError(VanteError):
    """A lead cannot be dispatched (unknown lead ID or not in `approved` state)."""


class LeadHeldError(LeadDispatchError):
    """An approved lead went back to `proposed` before it started, because the investigation
    scope doesn't permit it or its scope widened since approval (ADR-0031, ADR-0033)."""

    def __init__(self, lead: VanteId, reason: str) -> None:
        super().__init__(f"held {lead} for review: {reason}")
        self.lead = lead
        self.reason = reason


class LeadDispatcher:
    """Runs approved leads concurrently up to `concurrency.specialists` (ADR-0022)."""

    def __init__(
        self,
        *,
        project: Path,
        store: Store,
        checkpointer: BaseCheckpointSaver[Any],
        config: Config | None = None,
        registry: Registry | None = None,
        containers: ContainerCli | None = None,
        specialists: Mapping[str, Specialist] | None = None,
        session_pulls: SessionPulls | None = None,
        on_capabilities: Callable[[tuple[SpecialistCapabilities, ...]], None] | None = None,
        confirm_pull: Callable[[str], Awaitable[bool]] | None = None,
        auto_approve: Callable[[], AutoApprovePolicy] | None = None,
        setting_source: SettingSource | None = None,
        transport: httpx2.AsyncBaseTransport | None = None,
        network: httpcore2.AsyncNetworkBackend | None = None,
        llm_network: httpcore2.NetworkBackend | None = None,
        provider_gate: ProviderGate | None = None,
        on_finish: OnLeadFinished | None = None,
        on_error: OnLeadError | None = None,
    ) -> None:
        self._project = project.resolve()
        self._store = store
        self._checkpointer = checkpointer
        self._config = config
        self._registry = bundled_registry() if registry is None else registry
        self._containers = containers
        self._specialists = specialists
        self._session_pulls = session_pulls
        self._on_capabilities = on_capabilities
        self._confirm_pull = confirm_pull
        self._pull_lock = asyncio.Lock()
        self._auto_approve = auto_approve
        self._setting_source = setting_source
        self._transport = transport
        self._network = network
        self._llm_network = llm_network
        self._on_finish = on_finish
        self._on_error = on_error

        project_config = config if config is not None else load_config(project_dir=self._project)
        # Without a gate that can ask, no one can approve a provider: fail closed (ADR-0028).
        self._provider_gate = (
            ProviderGate(self._project, trusted=trusted_providers(project_config))
            if provider_gate is None
            else provider_gate
        )
        self._specialist_semaphore = asyncio.Semaphore(project_config.concurrency.specialists)
        # The jobs with their steps, for the session's agent tabs and /jobs.
        self.progress = JobProgress()
        self._tasks: dict[VanteId, asyncio.Task[FinishedLead]] = {}

    def active_leads(self) -> tuple[VanteId, ...]:
        """IDs of leads currently tracked by this dispatcher (queued or running)."""
        return tuple(self._tasks)

    def start(self, lead_id: VanteId) -> asyncio.Task[FinishedLead]:
        """Start running `lead_id` in the background, or return its existing active task."""
        existing = self._tasks.get(lead_id)
        if existing is not None and not existing.done():
            return existing
        task: asyncio.Task[FinishedLead] = asyncio.create_task(
            self._run_one(lead_id), name=f"vante-{thread_id(lead_id)}"
        )
        self._tasks[lead_id] = task
        self.progress.queue(lead_id)
        task.add_done_callback(lambda done, lid=lead_id: self._on_task_done(lid, done))
        return task

    def _on_task_done(self, lead_id: VanteId, task: asyncio.Task[FinishedLead]) -> None:
        """Untrack `task`. Log its failure, if any and unexpected, and report it via `on_error`."""
        if self._tasks.get(lead_id) is task:
            del self._tasks[lead_id]
            self.progress.remove(lead_id)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is None:
            return
        if not isinstance(exc, LeadDispatchError):  # an ordinary refusal, not a failure
            _logger.error("Lead %s failed to finish", lead_id, exc_info=exc)
        if self._on_error is not None:
            self._on_error(lead_id, exc)

    async def run_lead(self, lead_id: VanteId) -> FinishedLead:
        """Run one approved lead to completion and return its `FinishedLead`."""
        task = self.start(lead_id)
        try:
            return await task
        except asyncio.CancelledError:
            await self.cancel(lead_id)
            raise

    async def dispatch_approved(self, investigation: str) -> list[asyncio.Task[FinishedLead]]:
        """Start tasks for every currently approved lead in `investigation` not already active."""
        approved = await self._store.list_leads(investigation, state=LeadState.APPROVED)
        started: list[asyncio.Task[FinishedLead]] = []
        for lead in approved:
            if lead.id not in self._tasks or self._tasks[lead.id].done():
                started.append(self.start(lead.id))
        return started

    async def cancel(self, lead_id: VanteId) -> bool:
        """Cancel a running or queued lead task and wait for its clean rollback to `approved`.

        Returns `True` if a live task was cancelled, `False` if `lead_id` was not active
        or ended with an error rather than cancellation.
        """
        task = self._tasks.get(lead_id)
        if task is None or task.done():
            return False
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            return True
        except Exception:  # noqa: BLE001 - `_on_task_done` handles it
            return False
        return False

    async def cancel_all(self) -> None:
        """Cancel every active lead task and wait for all containers and state rollbacks."""
        tasks = [task for task in self._tasks.values() if not task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def drain(self) -> list[FinishedLead]:
        """Wait for all currently active lead tasks to finish and return their results."""
        tasks = list(self._tasks.values())
        if not tasks:
            return []
        return list(await asyncio.gather(*tasks))

    def _context(self, investigation: str) -> tuple[Config, ContainerCli, SettingSource]:
        inv_dir = self._project / INVESTIGATIONS_DIR / investigation
        current = load_config(project_dir=self._project, investigation_dir=inv_dir)
        # Recheck investigation scope at dispatch while retaining session provider choices.
        effective_config = (
            current
            if self._config is None
            else self._config.model_copy(update={"allow_active": current.allow_active})
        )
        cli = (
            self._containers
            if self._containers is not None
            else DockerCli(effective_config.container.cli)
        )
        source = self._setting_source
        if source is None:

            def source(key: str) -> str | None:
                return setting_source(key, project_dir=self._project, investigation_dir=inv_dir)

        return effective_config, cli, source

    async def current_capabilities(self, investigation: str) -> tuple[SpecialistCapabilities, ...]:
        """Check local availability with session declines, without prompting or pulling."""
        config, cli, source = self._context(investigation)
        return await self._capabilities(config, cli, source)

    async def _capabilities(
        self, config: Config, cli: ContainerCli, source: SettingSource
    ) -> tuple[SpecialistCapabilities, ...]:
        # A concurrent lead can decline an image while the runtime checks are in flight.
        while True:
            pulls = self._session_pulls
            current = await specialist_capabilities(
                config,
                self._registry,
                cli,
                specialists=self._specialists,
                source=source,
                session=pulls,
            )
            if pulls is self._session_pulls:
                return current

    async def _describe(self, lead_id: VanteId) -> None:
        """Show what the queued job will do. A failure here never stops the job."""
        try:
            lead = await self._store.get_lead(lead_id)
            self.progress.describe(lead, await resolve_lead_subjects(self._store, lead))
        except Exception:
            _logger.exception("Couldn't describe the queued job of %s", lead_id)

    async def _run_one(self, lead_id: VanteId) -> FinishedLead:
        # Separately, so reading the store never costs the job its place in the queue.
        describing = asyncio.create_task(self._describe(lead_id))
        try:
            return await self._run_in_turn(lead_id)
        finally:
            describing.cancel()

    async def _run_in_turn(self, lead_id: VanteId) -> FinishedLead:
        async with self._specialist_semaphore:
            try:
                lead = await self._store.get_lead(lead_id)
            except UnknownIdError as error:
                raise LeadDispatchError(str(error)) from None
            if lead.state is not LeadState.APPROVED:
                raise LeadDispatchError(f"lead {lead.id} is {lead.state.value}, not approved")

            effective_config, cli, source = self._context(lead.investigation)
            sync_redactor(effective_config)
            # Before anything is pulled, asked or run: the scope as it is now (ADR-0031).
            permitted = await self._hold_out_of_scope(lead, effective_config)
            caps_list, pull_error = await self._prepare_capabilities(
                lead, effective_config, cli, source, permitted
            )
            if self._on_capabilities is not None:
                self._on_capabilities(caps_list)
            caps = next((c for c in caps_list if c.specialist.name == lead.specialist), None)

            if await _is_retried_failed_lead(self._store, lead):
                await self._checkpointer.adelete_thread(thread_id(lead.id))

            # From the move to `running` until `finish_lead` commits, the lead is only `running`
            # while this task owns it: anything that ends the task early (a cancellation, even
            # one arriving while a shielded commit lands, or a failing finish) resets it to
            # `approved`. The reset is a no-op if the lead never reached `running` or already
            # finished.
            try:
                async with self._store.write() as tx:
                    running_lead = await tx.transition_lead(
                        lead.id, LeadState.RUNNING, actor=Actor.SYSTEM
                    )
                subjects = await resolve_lead_subjects(self._store, running_lead)
                with self.progress.running(running_lead, subjects):
                    if pull_error is not None:
                        outcome = SpecialistOutcome(error=pull_error)
                    else:
                        outcome = await self._run_specialist(
                            running_lead, caps, effective_config, cli, source
                        )
                # Proposals use current availability, independent of the starting allowlist.
                caps_list = await self._capabilities(effective_config, cli, source)
                if self._on_capabilities is not None:
                    self._on_capabilities(caps_list)
                policy = (
                    self._auto_approve()
                    if self._auto_approve is not None
                    else effective_config.auto_approve
                )
                blackboard = Blackboard(
                    specialists=caps_list,
                    policy=policy,
                    max_depth=effective_config.blackboard.max_depth,
                    allow_active=effective_config.allow_active,
                )
                finished = await finish_lead(
                    self._store,
                    lead.id,
                    blackboard,
                    report=outcome.report,
                    error=outcome.error,
                )
            except (asyncio.CancelledError, NodeCancelledError):
                await self._reset_to_approved(lead.id, reason="cancelled")
                raise asyncio.CancelledError from None
            except BaseException:
                await self._reset_to_approved(lead.id, reason="dispatcher error")
                raise
            # Before the finish callback, so the job no longer shows as running.
            self.progress.finish(
                finished.lead, proposals=len(finished.proposals), claims=len(finished.claims)
            )
            if self._on_finish is not None:
                callback_result = self._on_finish(finished)
                if inspect.isawaitable(callback_result):
                    await callback_result
            return finished

    async def _hold_out_of_scope(self, lead: Lead, config: Config) -> set[str]:
        """Return permitted adapter names, or hold the lead and raise `LeadHeldError`.

        The lead is classified per adapter and subject from the manifests of the specialist's
        whole allowlist and the project's subject hosts now (ADR-0033), so classifying it
        checks no container image.
        """
        catalog = (
            bundled_specialists(self._registry) if self._specialists is None else self._specialists
        )
        specialist = catalog.get(lead.specialist)
        if specialist is None:
            return set()  # An unknown specialist fails the lead without running anything.
        adapters = allowlist_manifests(specialist, self._registry)
        allowed = config.allow_active
        current = await lead_scope(self._store, adapters, lead.subjects, allow_active=allowed)
        reason = hold_reason(lead, current, allow_active=allowed)
        if reason is None:
            return {pair.adapter for pair in current.pairs}
        async with self._store.write() as tx:
            latest = await tx.get_lead(lead.id)
            if latest.state is not LeadState.APPROVED:
                raise LeadDispatchError(f"lead {lead.id} is {latest.state.value}, not approved")
            await tx.hold_lead(lead.id, scope=current.scope, reason=reason)
        raise LeadHeldError(lead.id, process_redactor().redact_text(reason))

    async def _prepare_capabilities(
        self,
        lead: Lead,
        config: Config,
        cli: ContainerCli,
        source: SettingSource,
        permitted: set[str],
    ) -> tuple[tuple[SpecialistCapabilities, ...], str | None]:
        """Resolve missing images before starting the lead, returning any pull failure."""

        async def refresh() -> tuple[SpecialistCapabilities, ...]:
            return await self._capabilities(config, cli, source)

        if self._confirm_pull is None:
            return await refresh(), None
        # Check inside the lock so waiting leads see the preceding answer.
        async with self._pull_lock:
            capabilities = await refresh()
            missing = [
                a.name
                for caps in capabilities
                if caps.specialist.name == lead.specialist
                for a in caps.proposing_allowlist
                if a.pullable and a.name in permitted
            ]
            for name in missing:
                if not await self._confirm_pull(name):
                    pulls = self._session_pulls or SessionPulls()
                    self._session_pulls = SessionPulls(
                        approved=pulls.approved - {name},
                        declined=pulls.declined | {name},
                    )
                    continue
                try:
                    await pull_image(
                        cli, self._registry.images[name], platform=config.container.platform
                    )
                except (PullError, RunnerError) as error:
                    detail = process_redactor().redact_text(str(error))
                    return (
                        await refresh(),
                        f"couldn't pull {name}: {detail} (run `vante tools pull {name}`)",
                    )
            return (await refresh() if missing else capabilities), None

    async def _run_specialist(
        self,
        lead: Lead,
        caps: SpecialistCapabilities | None,
        config: Config,
        cli: ContainerCli,
        source: SettingSource,
    ) -> SpecialistOutcome:
        """Run `lead`'s specialist, turning any failure other than cancellation into an error.

        The specialist's provider is cleared first, so a provider that isn't approved fails
        the lead before anything is sent to it, however the lead was approved.
        """
        if caps is None:
            return SpecialistOutcome(error=f"unknown specialist {lead.specialist!r}")
        if not caps.starting_allowlist:
            return SpecialistOutcome(error=_unstartable_reason(caps))
        specialist = caps.specialist
        try:
            await self._provider_gate.clear(
                provider_use(
                    config,
                    ModelRole.SPECIALIST,
                    purpose=f"the {specialist.name} specialist",
                    source=source,
                    model=specialist.model,
                    model_source=f"the {specialist.name} specialist definition (model)",
                )
            )
            return await run_specialist(
                project=self._project,
                store=self._store,
                lead=lead,
                capabilities=caps,
                config=config,
                checkpointer=self._checkpointer,
                registry=self._registry,
                containers=cli,
                transport=self._transport,
                network=self._network,
                llm_network=self._llm_network,
            )
        except NodeCancelledError:
            raise
        except Exception as error:
            _logger.exception("The %s specialist failed on lead %s", specialist.name, lead.id)
            message = str(error) or type(error).__name__
            return SpecialistOutcome(error=process_redactor().redact_text(message))

    async def _reset_to_approved(self, lead_id: VanteId, *, reason: str) -> None:
        """Reset a lead this task left `running` to `approved` with a `system` audit entry.

        The state is read in the reset's own transaction: a cancelled write's shielded commit
        can still be queued on the writer, and a read on the reader connection would miss it.
        """

        async def _write_reset() -> None:
            async with self._store.write() as tx:
                current = await tx.get_lead(lead_id)
                if current.state is not LeadState.RUNNING:
                    return
                await tx.transition_lead(
                    lead_id,
                    LeadState.APPROVED,
                    actor=Actor.SYSTEM,
                    details={"reason": reason},
                )

        await finish_shielded(_write_reset())


async def _is_retried_failed_lead(store: Store, lead: Lead) -> bool:
    """Whether `lead` reached its current `approved` state from `failed`."""
    entries = await store.audit_log(lead.investigation)
    for entry in reversed(entries):
        if entry.subject == lead.id and entry.action == "lead_approved":
            return entry.details.get("from") == LeadState.FAILED.value
    return False


def _unstartable_reason(capabilities: SpecialistCapabilities) -> str:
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
