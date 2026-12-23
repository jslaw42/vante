"""The session itself: it holds what is open and coordinates the parts that do the work."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from rich.console import RenderableType
from rich.text import Text

from vante import __version__
from vante.agents import (
    DispatchCallbacks,
    DispatchSettings,
    LeadDispatcher,
    OpenProject,
    Surroundings,
    TurnSetup,
    finish_shielded,
)
from vante.blackboard import FinishedLead
from vante.config import AutoApprovePolicy, Config
from vante.panel import SessionApp, SessionDriver
from vante.progress import JobProgress
from vante.project import ProjectLock
from vante.session._agent_turns import AgentTurns
from vante.session._command_definition import CompletionSnapshot
from vante.session._commands import VanteCompleter, dispatch_command
from vante.session._model_notices import (
    SessionModels,
    disclose_model_change,
    last_lead_call,
    model_lines,
    warn_mixed_providers,
)
from vante.session._questions import Questions
from vante.session._rendering import Display, redact
from vante.session._turns import Activity, TurnLoop, complete_turn
from vante.specialists import SpecialistCapabilities
from vante.store import ClaimStatus, LeadState
from vante.tools import SettingSource
from vante.transcript import SavedTranscript, session_header

_logger = logging.getLogger(__name__)

type ChatHandler = Callable[["Session", str], Awaitable[None]]
type LeadFinishedHandler = Callable[["Session", FinishedLead], Awaitable[None]]
type SessionOpenedHandler = Callable[["Session"], None]


@dataclass(kw_only=True)
class SessionState:
    """What changes while a session runs and its parts read as it is now."""

    policy: AutoApprovePolicy
    capabilities: tuple[SpecialistCapabilities, ...]

    def update_capabilities(self, current: tuple[SpecialistCapabilities, ...]) -> None:
        self.capabilities = current


@dataclass(frozen=True, kw_only=True)
class SessionContext:
    """What a session works on and with, settled when it opens."""

    opened: OpenProject
    investigation: str
    config: Config
    source: SettingSource
    """Names the config layer that sets a key."""
    models: SessionModels
    surroundings: Surroundings


@dataclass(frozen=True, kw_only=True)
class SessionView:
    """What the analyst sees of a session and answers in."""

    panel: SessionApp
    completer: VanteCompleter
    display: Display
    questions: Questions
    saved: SavedTranscript
    activity: Activity
    progress: JobProgress


@dataclass(frozen=True, kw_only=True)
class SessionHost:
    """How a session is driven. The defaults are an analyst at the terminal."""

    driver: SessionDriver | None = None
    """Runs the bottom panel: `None`, on the terminal."""
    unattended: bool = False
    """Whether nobody can answer, so the session can't grant new provider approvals."""
    on_open: SessionOpenedHandler | None = None
    """Gets the session once it is built, before it starts."""
    on_chat: ChatHandler | None = None
    """Takes chat messages instead of the lead agent."""
    on_lead_finished: LeadFinishedHandler | None = None


class Session:
    """An open investigation session driving a `LeadDispatcher` and a REPL command loop."""

    def __init__(
        self,
        context: SessionContext,
        view: SessionView,
        state: SessionState,
        host: SessionHost,
    ) -> None:
        self.opened = context.opened
        self.store = context.opened.store
        self.investigation = context.investigation
        self.config = context.config
        self.models = context.models
        self.state = state
        self.view = view
        self.display = view.display
        self.questions = view.questions
        self.transcript = view.display.transcript
        self._llm_network = context.surroundings.llm_network
        self._panel = view.panel
        self._activity = view.activity
        self._host = host
        self._dispatched = False
        self._running = False
        self._agent = AgentTurns(
            setup=self._turn_setup,
            clear_provider=lambda: self.models.gate.clear(self.models.lead_use),
            progress=view.progress,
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
        # Last, so everything its callbacks reach is there.
        self.dispatcher = LeadDispatcher(
            context.opened,
            context.surroundings,
            settings=DispatchSettings(
                config=context.config, source=context.source, provider_gate=context.models.gate
            ),
            callbacks=DispatchCallbacks(
                confirm_pull=self.questions.confirm_pull,
                auto_approve=lambda: state.policy,
                on_capabilities=state.update_capabilities,
                on_finish=self._lead_finished,
                on_error=self.display.show_lead_error,
            ),
            progress=view.progress,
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
        disabled = sum(not cap.enabled for cap in self.state.capabilities)
        banner = session_header(
            version=__version__,
            project=redact(self.opened.project.name),
            investigation=redact(inv.name),
            model=redact(self.config.models.lead or "no lead model"),
            purpose=redact(inv.purpose),
            models=model_lines(self.models),
            disabled_specialists=disabled,
        )
        self.transcript.header(banner)
        warn_mixed_providers(self.models, self.display)
        last = await last_lead_call(self.opened, self.investigation)
        self._agent.earlier_model = disclose_model_change(self.models, last, self.display)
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

    async def _lead_finished(self, finished: FinishedLead) -> None:
        """Report a finished background lead in the transcript and dispatch auto-approved leads."""
        self.display.show_lead_finished(finished)
        if self._running:
            for proposal in finished.proposals:
                if proposal.state is LeadState.APPROVED:
                    self.dispatcher.start(proposal.id)
        self._turns.reports_ready()
        await self._refresh_panel()
        if self._host.on_lead_finished is not None:
            await self._host.on_lead_finished(self, finished)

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
        if self._host.on_chat is None:
            await self._agent.chat(text)
            return
        await self._host.on_chat(self, text)
        complete_turn(self._activity, self.display)

    def _turn_setup(self) -> TurnSetup:
        """The setup for one lead agent turn, with the capabilities as they are now."""
        return TurnSetup(
            store=self.store,
            investigation=self.investigation,
            capabilities=self.state.capabilities,
            config=self.config,
            checkpointer=self.opened.checkpointer,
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
        active = tuple(str(lid) for lid in self.dispatcher.active_leads())
        specialists = tuple(c.specialist.name for c in self.state.capabilities if c.enabled)
        self.view.completer.snapshot = CompletionSnapshot(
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
