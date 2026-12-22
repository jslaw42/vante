"""What the session shows in the transcript, redacted, and which notices wait for a reply."""

import asyncio
from collections.abc import Sequence

from rich.console import RenderableType
from rich.text import Text

from vante.agents import LeadHeldError
from vante.agents.claims import short_assertion
from vante.blackboard import FinishedLead, scope_refusal
from vante.redaction import process_redactor
from vante.schema import VanteId
from vante.store import Claim, Lead, LeadState
from vante.transcript import ClaimNotice, Reply, Transcript


def redact(text: str) -> str:
    return process_redactor().redact_text(text)


def redacted_line(text: str, style: str | None) -> Text:
    """One redacted transcript line."""
    return Text(redact(text), style=style or "")


class Display:
    """Writes the session's output to the transcript. Notices wait while a reply streams."""

    def __init__(self, transcript: Transcript, *, allow_active: bool) -> None:
        self.transcript = transcript
        self._allow_active = allow_active
        self._stream_done = asyncio.Event()
        self._stream_done.set()
        self._notices: list[RenderableType] = []

    def echo(self, text: str, *, style: str | None = None) -> None:
        """Show one redacted line of command output."""
        self.print(redacted_line(text, style))

    def print(self, renderable: RenderableType) -> None:
        """Show command output on its own line, even mid-stream; plain strings are redacted."""
        self.transcript.command_output(
            Text(redact(renderable)) if isinstance(renderable, str) else renderable
        )

    def notice_now(self, text: str, *, style: str | None = None) -> None:
        """Show one redacted notice line at once, even mid-stream."""
        self.transcript.notice(redacted_line(text, style))

    def notice(self, text: str, *, style: str | None = None) -> None:
        """Show one redacted notice line, held back while a reply streams."""
        self._notice_line(redacted_line(text, style))

    def _notice_line(self, line: RenderableType) -> None:
        """Show a notice now, or after the reply that is streaming, so input stays live."""
        if self._stream_done.is_set():
            self.transcript.notice(line)
        else:
            self._notices.append(line)

    def stream(self, reply: Reply, chunk: str) -> None:
        """Show the next part of `reply` and hold notices back until `end_stream`."""
        self._stream_done.clear()
        reply.feed(chunk)

    def end_stream(self, reply: Reply) -> None:
        """Show the rest of `reply`, then the notices it held back."""
        self._stream_done.set()
        reply.flush()
        for notice in self._notices:
            self.transcript.notice(notice)
        self._notices.clear()

    async def stream_ended(self) -> None:
        """Wait until no reply is streaming."""
        await self._stream_done.wait()

    def announce_claim(self, claim: Claim) -> None:
        """Announce a new claim once, on one line that keeps its ID however narrow."""
        summary = " ".join(short_assertion(claim.asserts).splitlines())
        self._notice_line(ClaimNotice(str(claim.id), redact(summary)))

    def show_lead_finished(self, finished: FinishedLead) -> None:
        """Show how a background lead ended, with the claims and leads it proposed."""
        lead = finished.lead
        if lead.state is LeadState.DONE:
            count = len(finished.proposals)
            noun = "proposal" if count == 1 else "proposals"
            suffix = f" · {count} {noun}" if count else "."
            self.notice(f"⎿ Lead {lead.id} ({lead.specialist}) done{suffix}")
        else:
            detail = lead.error or "failed"
            self.notice(f"⎿ Lead {lead.id} ({lead.specialist}) failed: {detail}", style="red")
        if lead.started_at is not None and lead.finished_at is not None:
            elapsed = max(0, int((lead.finished_at - lead.started_at).total_seconds()))
            self.notice(f"  Worked for {elapsed}s · {lead.finished_at.astimezone():%H:%M}")
        for claim in finished.claims:
            self.announce_claim(claim)
        self.show_proposals(finished.proposals)

    def show_lead_error(self, lead_id: VanteId, error: BaseException) -> None:
        """Show an unexpected background task failure."""
        if isinstance(error, LeadHeldError):
            self.notice(f"⎿ Lead {lead_id} held for review: {error.reason}", style="yellow")
            return
        detail = str(error) or type(error).__name__
        self.notice(f"⎿ Lead {lead_id} failed to finish: {detail}", style="red")

    def show_proposals(self, proposals: Sequence[Lead]) -> None:
        for proposal in proposals:
            if proposal.state is LeadState.APPROVED:
                self.notice(
                    f"  Auto-approved {proposal.id} ({proposal.specialist}): {proposal.rationale}"
                )
            else:
                self.notice(
                    f"  Proposed {proposal.id} ({proposal.specialist}): {proposal.rationale}"
                )
                refusal = scope_refusal(proposal.scope, allow_active=self._allow_active)
                if refusal is not None:
                    self.notice(f"    Waits for review: {refusal}", style="yellow")
