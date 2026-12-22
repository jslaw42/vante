"""The session itself: it holds what is open and coordinates the parts that do the work."""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Any

import httpcore2
from rich.console import RenderableType
from rich.text import Text

from vante import __version__
from vante.agents import LeadDispatcher, TurnSetup, finish_shielded
from vante.approvals import ProviderGate, ProviderUse
from vante.blackboard import FinishedLead
from vante.config import AutoApprovePolicy, Config
from vante.panel import SessionApp
from vante.project import ProjectLock
from vante.providers import ModelInUse
from vante.schema import VanteId
from vante.session._agent_turns import AgentTurns
from vante.session._command_definition import CompletionSnapshot
from vante.session._commands import VanteCompleter, dispatch_command
from vante.session._model_notices import disclose_model_change, model_lines, warn_mixed_providers
from vante.session._questions import Questions
from vante.session._rendering import Display, redact
from vante.session._turns import Activity, TurnLoop
from vante.specialists import SpecialistCapabilities
from vante.store import ClaimStatus, LeadState, Store
from vante.transcript import Transcript, session_header

_logger = logging.getLogger(__name__)

type ChatHandler = Callable[["Session", str], Awaitable[None]]
type LeadFinishedHandler = Callable[["Session", FinishedLead], Awaitable[None]]
type SessionOpenedHandler = Callable[["Session"], None]


class Session:
    """An open investigation session driving a `LeadDispatcher` and a REPL command loop."""

    def __init__(
        self,
        *,
        project: Path,
        investigation: str,
        config: Config,
        store: Store,
        checkpointer: Any,
        llm_network: httpcore2.NetworkBackend | None = None,
        dispatcher: LeadDispatcher,
        provider_gate: ProviderGate,
        lead_use: ProviderUse | None,
        models: Sequence[ModelInUse] = (),
        capabilities: tuple[SpecialistCapabilities, ...],
        transcript: Transcript,
        panel: SessionApp,
        completer: VanteCompleter | None = None,
        on_chat: ChatHandler | None = None,
        on_lead_finished: LeadFinishedHandler | None = None,
    ) -> None:
        self.project = project
        self.investigation = investigation
        self.config = config
        self.store = store
        self.checkpointer = checkpointer
        self._llm_network = llm_network
        self.dispatcher = dispatcher
        self.provider_gate = provider_gate
        self.lead_use = lead_use
        """The lead model's provider, which chat and report turns must clear first."""
        self.models = tuple(models)
        """The models this session may call, as resolved when it opened (ADR-0028)."""
        self.capabilities = capabilities
        self.policy: AutoApprovePolicy = config.auto_approve
        self.transcript = transcript
        self._panel = panel
        self._completer = completer
        self._on_chat = on_chat
        self._on_lead_finished = on_lead_finished
        self._dispatched = False
        self._running = False
        self.display = Display(transcript, allow_active=config.allow_active)
        self.questions = Questions(panel, self.display)
        self._activity = Activity(self.display, panel.redraw)
        self._agent = AgentTurns(
            setup=self._turn_setup,
            clear_provider=lambda: self.provider_gate.clear(self.lead_use),
            progress=dispatcher.progress,
            display=self.display,
            activity=self._activity,
            after_turn=self._dispatch_approved,
            refresh_panel=self._refresh_panel,
        )
        self._turns = TurnLoop(
            self.display,
            self._activity,
            chat=self._chat,
            deliver_reports=self._agent.deliver_reports,
            refresh_panel=self._refresh_panel,
        )

    def echo(self, text: str, *, style: str | None = None) -> None:
        """Show one redacted line of command output."""
        self.display.echo(text, style=style)

    def print(self, renderable: RenderableType) -> None:
        """Show command output on its own line, even mid-stream; plain strings are redacted."""
        self.display.print(renderable)

    async def show_start_summary(self, lock: ProjectLock) -> None:
        """Open the transcript with the investigation and any recovery notices."""
        inv = await self.store.get_investigation(self.investigation)
        disabled = sum(not cap.enabled for cap in self.capabilities)
        banner = session_header(
            version=__version__,
            project=redact(self.project.name),
            investigation=redact(inv.name),
            model=redact(self.config.models.lead or "no lead model"),
            purpose=redact(inv.purpose),
            models=model_lines(self),
            disabled_specialists=disabled,
        )
        self.transcript.header(banner)
        warn_mixed_providers(self)
        self._agent.earlier_model = await disclose_model_change(self)
        if lock.recovered_leads:
            inv_recovered = [
                lead for lead in lock.recovered_leads if lead.investigation == self.investigation
            ]
            if inv_recovered:
                ids = ", ".join(str(lead.id) for lead in inv_recovered)
                noun = "lead" if len(inv_recovered) == 1 else "leads"
                self.display.notice_now(
                    f"Recovered {len(inv_recovered)} interrupted {noun} back to approved: {ids}",
                    style="yellow",
                )

        await self._agent.deliver_reports()

    async def handle_lead_finished(self, finished: FinishedLead) -> None:
        """Report a finished background lead in the transcript and dispatch auto-approved leads."""
        self.display.show_lead_finished(finished)
        if self._running:
            for proposal in finished.proposals:
                if proposal.state is LeadState.APPROVED:
                    self.dispatcher.start(proposal.id)
        self._turns.reports_ready()
        await self._refresh_panel()
        if self._on_lead_finished is not None:
            await self._on_lead_finished(self, finished)

    def handle_lead_error(self, lead_id: VanteId, error: BaseException) -> None:
        """Report an unexpected background task failure in the transcript, redacted."""
        self.display.show_lead_error(lead_id, error)

    def thinking(self, source: str, delta: str | None, seconds: int) -> None:
        self._panel.thinking(source, delta)
        if delta is None:
            prefix = "" if source == "lead" else f"{source} · "
            self.display.notice(f"{prefix}✻ Thought for {seconds}s")

    @property
    def idle(self) -> bool:
        """Initial dispatch finished and no leads, turns or report delivery are active."""
        return (
            self._running
            and self._dispatched
            and not self.dispatcher.active_leads()
            and not self._activity
            and not self._turns.pending
        )

    def interrupt(self) -> bool:
        return self._turns.interrupt()

    def status(self) -> str:
        return self._activity.status()

    def queued(self) -> str:
        return self._turns.queued()

    async def handle_line(self, line: str) -> bool:
        """Process one line of analyst input. Returns `False` when the session should exit."""
        stripped = line.strip()
        if not stripped:
            return True
        if stripped.startswith("/"):
            return await dispatch_command(self, stripped)
        self._turns.send(stripped)
        return True

    async def search(self, query: str) -> None:
        """Search the transcript until Esc; a question from a background job ends the search."""
        async with self.questions.input():
            await self._panel.find(query)

    async def confirm_quit(self) -> bool:
        """Ask before cancelling running jobs on exit. Returns `True` when exit is confirmed."""
        return await self.questions.confirm_quit(self.dispatcher.active_leads())

    async def _chat(self, text: str) -> None:
        if self._on_chat is None:
            await self._agent.chat(text)
            return
        await self._on_chat(self, text)
        self._activity.complete()

    def _turn_setup(self) -> TurnSetup:
        """The setup for one lead agent turn, with the capabilities as they are now."""
        return TurnSetup(
            store=self.store,
            investigation=self.investigation,
            capabilities=self.capabilities,
            config=self.config,
            checkpointer=self.checkpointer,
            llm_network=self._llm_network,
        )

    async def _dispatch_approved(self) -> None:
        """Start the leads a turn left approved."""
        # Proposals commit independently of the turn, even on Ctrl-C or provider errors.
        # Startup dispatches after the summary, and shutdown must not start new jobs.
        if self._running:
            await self.dispatcher.dispatch_approved(self.investigation)

    async def session_summary(self) -> Text:
        """The redacted line printed on the normal screen once the session has ended."""
        leads = await self.store.count_leads(self.investigation)
        claims = await self.store.count_claims(ClaimStatus.PROPOSED)

        def awaiting(count: int, noun: str) -> tuple[str, str]:
            return _count(count, f"proposed {noun}"), "yellow" if count else ""

        return Text.assemble(
            redact(self.investigation),
            f" · {self._panel.tokens:,} session tokens · ",
            awaiting(leads[LeadState.PROPOSED], "lead"),
            " · ",
            awaiting(claims, "claim"),
            " in the project",
        )

    async def _refresh_panel(self) -> None:
        """Refresh the footer counts and the completion snapshot."""
        items = await self.store.completion_items(self.investigation)
        self._panel.update_proposed(sum(lead.state is LeadState.PROPOSED for lead in items.leads))
        if self._completer is None:
            return
        active = tuple(str(lid) for lid in self.dispatcher.active_leads())
        specialists = tuple(c.specialist.name for c in self.capabilities if c.enabled)
        self._completer.snapshot = CompletionSnapshot(
            entity_ids=tuple((str(e.id), redact(f"{e.type}: {e.value}")) for e in items.entities),
            lead_ids=tuple((str(i.id), redact(f"{i.state} · {i.specialist}")) for i in items.leads),
            claim_ids=tuple((str(c.id), c.status.value) for c in items.claims),
            active_lead_ids=active,
            specialists=specialists,
        )

    async def run(self) -> None:
        """Read and handle analyst input in the bottom panel until `/quit` or EOF."""
        self._running = True
        turns = asyncio.create_task(self._turns.run())
        try:
            await self.dispatcher.dispatch_approved(self.investigation)
            self._dispatched = True
            while True:
                try:
                    await self._refresh_panel()
                except Exception as error:
                    _logger.exception("Refreshing the panel failed")
                    self.display.notice_now(f"error: {error}", style="red")
                try:
                    async with self.questions.input():
                        line = await self._panel.read()
                except EOFError:
                    if await self.confirm_quit():
                        break
                    continue
                if line is None:
                    continue
                # A search leaves no entry, so the next one doesn't find it.
                if line.strip().startswith("/") and line.split()[0].lower() != "/find":
                    # The panel erases the input, so keep the analyst's line in the transcript.
                    self.transcript.analyst_message(Text(redact(line.strip())))
                try:
                    should_continue = await self.handle_line(line)
                except Exception as error:
                    _logger.exception("Handling the analyst's input failed")
                    self.echo(f"error: {error}", style="red")
                    continue
                if not should_continue:
                    break
        finally:
            self._running = False
            turns.cancel()
            await finish_shielded(self._shutdown(turns))

    async def _shutdown(self, *tasks: asyncio.Task[None]) -> None:
        try:
            await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            await self.dispatcher.cancel_all()


def _count(count: int, noun: str) -> str:
    return f"{count:,} {noun}" + ("" if count == 1 else "s")
