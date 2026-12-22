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
  and resets the lead back to `approved` with a `system` audit entry. When the analyst asked for
  it (`cancel_as_analyst`), their own entry joins that transaction (ADR-0041).

The dispatcher owns the tasks, their turns and their cancellation. Each job goes through
`_holds` (scope), `_pulls` (missing images) and `_lead_run` (the lead's states around the
specialist's run).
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

from vante.adapters.registry import Registry, bundled_registry
from vante.agents._holds import LeadDispatchError, LeadHeldError, ScopeCheck, refuse_unapproved
from vante.agents._lead_run import LeadRuns, audit_analyst_cancel
from vante.agents._pulls import ImagePulls, JobSettings
from vante.agents.specialist import resolve_lead_subjects, thread_id
from vante.approvals import ProviderGate, trusted_providers
from vante.blackboard import FinishedLead
from vante.config import AutoApprovePolicy, Config, load_config, setting_source
from vante.container_runner import ContainerCli
from vante.progress import JobProgress
from vante.project import INVESTIGATIONS_DIR
from vante.redaction import sync_redactor
from vante.runner import AdapterRunner
from vante.schema import VanteId
from vante.specialists import SessionPulls, Specialist, SpecialistCapabilities
from vante.store import Lead, LeadState, Store, UnknownIdError
from vante.tools import SettingSource

__all__ = ["LeadDispatchError", "LeadDispatcher", "LeadHeldError"]

_logger = logging.getLogger(__name__)

type OnLeadFinished = Callable[[FinishedLead], Awaitable[None] | None]
type OnLeadError = Callable[[VanteId, BaseException], None]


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
        self._config = config
        self._setting_source = setting_source
        self._on_finish = on_finish
        self._on_error = on_error
        registry = bundled_registry() if registry is None else registry
        self._runner = AdapterRunner(
            project=self._project,
            store=store,
            registry=registry,
            containers=containers,
            network=network,
            transport=transport,
        )
        self._scope = ScopeCheck(store=store, registry=registry, specialists=specialists)
        self._pulls = ImagePulls(
            registry=registry,
            specialists=specialists,
            session=session_pulls,
            confirm=confirm_pull,
        )

        project_config = config if config is not None else load_config(project_dir=self._project)
        # Without a gate that can ask, no one can approve a provider: fail closed (ADR-0028).
        if provider_gate is None:
            provider_gate = ProviderGate(self._project, trusted=trusted_providers(project_config))
        self._specialist_semaphore = asyncio.Semaphore(project_config.concurrency.specialists)
        # The jobs with their steps, for the session's agent tabs and /jobs.
        self.progress = JobProgress()
        self._runs = LeadRuns(
            store=store,
            checkpointer=checkpointer,
            runner=self._runner,
            pulls=self._pulls,
            provider_gate=provider_gate,
            progress=self.progress,
            auto_approve=auto_approve,
            on_capabilities=on_capabilities,
            llm_network=llm_network,
        )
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

    async def cancel_as_analyst(self, lead_id: VanteId) -> bool:
        """Cancel a lead's task as the analyst's decision, with their audit entry (ADR-0041).

        A running lead returns to `approved` in the same transaction as the entry; one still
        queued never left `approved` and gets only the entry. Returns `False`, without an
        entry, if there was nothing to cancel or the lead ended first.
        """
        self._runs.unaudited_cancels.add(lead_id)
        try:
            if not await self.cancel(lead_id):
                return False
            if lead_id not in self._runs.unaudited_cancels:
                return True  # Written with the reset to `approved`.
            async with self._store.write() as tx:
                lead = await tx.get_lead(lead_id)
                if lead.state is not LeadState.APPROVED:
                    return False
                await audit_analyst_cancel(tx, lead)
            return True
        finally:
            self._runs.unaudited_cancels.discard(lead_id)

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

    def _settings(self, investigation: str) -> JobSettings:
        inv_dir = self._project / INVESTIGATIONS_DIR / investigation
        current = load_config(project_dir=self._project, investigation_dir=inv_dir)
        # Recheck investigation scope at dispatch while retaining session provider choices.
        config = (
            current
            if self._config is None
            else self._config.model_copy(update={"allow_active": current.allow_active})
        )

        def source(key: str) -> str | None:
            return setting_source(key, project_dir=self._project, investigation_dir=inv_dir)

        return JobSettings(
            config=config,
            containers=self._runner.container_cli(config),
            source=source if self._setting_source is None else self._setting_source,
        )

    async def current_capabilities(self, investigation: str) -> tuple[SpecialistCapabilities, ...]:
        """Check local availability with session declines, without prompting or pulling."""
        return await self._pulls.capabilities(self._settings(investigation))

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
            lead = await self._approved_lead(lead_id)
            settings = self._settings(lead.investigation)
            sync_redactor(settings.config)
            # Before anything is pulled, asked or run: the scope as it is now (ADR-0031).
            permitted = await self._scope.permitted_adapters(
                lead, allow_active=settings.config.allow_active
            )
            prepared = await self._pulls.prepare(lead, settings, permitted)
            finished = await self._runs.run(lead, settings, prepared)
            # Before the finish callback, so the job no longer shows as running.
            self.progress.finish(
                finished.lead, proposals=len(finished.proposals), claims=len(finished.claims)
            )
            if self._on_finish is not None:
                callback_result = self._on_finish(finished)
                if inspect.isawaitable(callback_result):
                    await callback_result
            return finished

    async def _approved_lead(self, lead_id: VanteId) -> Lead:
        try:
            lead = await self._store.get_lead(lead_id)
        except UnknownIdError as error:
            raise LeadDispatchError(str(error)) from None
        refuse_unapproved(lead)
        return lead
