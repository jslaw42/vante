"""The lead agent's chat and report turns: what they need first and what they show."""

import logging
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass

from vante.agents import (
    ReportTurnResult,
    TurnCallbacks,
    TurnSetup,
    chat_turn,
    has_pending_reports,
    is_rejected_request,
    report_turn,
)
from vante.approvals import ApprovalError, ProviderNotApproved
from vante.progress import Job, JobProgress
from vante.schema import VanteId
from vante.session._rendering import Display, redact
from vante.session._turns import Activity, complete_turn
from vante.transcript import Reply, reply_markdown

_logger = logging.getLogger(__name__)


@dataclass(kw_only=True)
class AgentTurns:
    """Runs one lead agent turn at a time and shows it as it goes."""

    setup: Callable[[], TurnSetup]
    """The setup for one turn, with the capabilities as they are now."""
    clear_provider: Callable[[], Awaitable[None]]
    """Clears the lead model's provider, asking if needed; raises unless it is approved."""
    progress: JobProgress
    display: Display
    activity: Activity
    after_turn: Callable[[], Awaitable[None]]
    """Called after every turn, even one that failed or was interrupted."""
    refresh_panel: Callable[[], Awaitable[None]]
    earlier_model: str | None = None
    """The lead model the conversation used before this session, when it was another."""
    _reporting_jobs: tuple[Job, ...] = ()

    async def chat(self, text: str) -> None:
        """Stream a foreground chat turn on this investigation's thread."""
        reply = Reply(self.display.transcript)

        def show_report(report: ReportTurnResult) -> None:
            self._show_report(report)
            self.activity.begin_chat()

        async with self._guard():
            await self.clear_provider()
            try:
                callbacks = TurnCallbacks(
                    on_text=lambda chunk: self.display.stream(reply, chunk),
                    on_response_end=reply.flush,
                    on_report=show_report,
                    on_reporting=self._reporting,
                    on_claim=self.display.announce_claim,
                )
                result = await chat_turn(self.setup(), text, callbacks)
            finally:
                self.display.end_stream(reply)
            self.display.show_proposals(result.proposed_leads)
            complete_turn(self.activity, self.display)

    async def deliver_reports(self) -> None:
        """Run a report turn if finished leads have reports the lead agent hasn't read."""
        async with self._guard():
            setup = self.setup()
            if not await has_pending_reports(setup.store, setup.investigation):
                return
            # Before any history is sent; denying leaves the reports pending.
            await self.clear_provider()
            callbacks = TurnCallbacks(on_report=self._show_report, on_reporting=self._reporting)
            report = await report_turn(self.setup(), callbacks)
            if report is not None:
                await self.refresh_panel()

    def _reporting(self, ids: tuple[VanteId, ...]) -> None:
        self._reporting_jobs = self.progress.finished(ids)
        self.activity.begin("Reporting on " + ", ".join(map(str, ids)))

    def _show_report(self, report: ReportTurnResult) -> None:
        self.display.transcript.reply_block(reply_markdown(redact(report.summary)), first=True)
        self.display.show_proposals(report.proposed_leads)
        self.progress.reported(self._reporting_jobs)
        complete_turn(self.activity, self.display)

    @asynccontextmanager
    async def _guard(self) -> AsyncGenerator[None]:
        """Show a failed turn as a notice, so the session goes on."""
        try:
            yield
        except (ProviderNotApproved, ApprovalError) as error:
            # Only this turn is blocked; the session goes on (ADR-0028).
            self.display.notice_now(f"Lead agent: {error}", style="red")
        except Exception as error:
            _logger.exception("A lead agent turn failed")
            detail = str(error) or type(error).__name__
            self.display.notice_now(
                f"Lead agent: {detail} Check your provider with `vante setup`.", style="red"
            )
            if self.earlier_model is not None and is_rejected_request(error):
                # The history may be what the new model refused; it stays, never deleted.
                self.display.notice_now(
                    f"vante kept the conversation held with {self.earlier_model}; if "
                    f"{self.setup().config.models.lead} can't continue it, set [models] lead "
                    f"back to {self.earlier_model}.",
                    style="yellow",
                )
        finally:
            self.activity.clear()
            await self.after_turn()
