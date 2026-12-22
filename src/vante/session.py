"""The interactive investigation session: REPL shell, lead backlog and dispatcher lifecycle.

`vante open <investigation>` runs `run_session`, which holds the project lock, recovers any
interrupted leads, shows the investigation header, starts the `LeadDispatcher`, and reads input
in the bottom panel (`vante.panel`, ADR-0036) below the scrolling transcript.

One worker serializes chat and report turns on the investigation thread. It drains pending
reports before queued messages while the panel continues to accept input.
"""

import asyncio
import difflib
import re
import shlex
import time
from collections import Counter, deque
from collections.abc import (
    AsyncGenerator,
    Awaitable,
    Callable,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, override

import httpcore
import httpcore2
import httpx
from prompt_toolkit.completion import CompleteEvent, Completer, Completion
from prompt_toolkit.document import Document
from prompt_toolkit.history import FileHistory
from rich.console import Console, RenderableType
from rich.table import Table
from rich.text import Text

from vante import __version__
from vante.adapters.images import download_size
from vante.adapters.registry import Registry, bundled_registry
from vante.agents import (
    LeadDispatcher,
    LeadHeldError,
    ReportTurnResult,
    chat_turn,
    finish_shielded,
    has_pending_reports,
    investigation_thread_id,
    is_rejected_request,
    observe_thinking,
    observe_tokens,
    open_checkpointer,
    report_turn,
)
from vante.agents.claims import short_assertion
from vante.approvals import (
    LEAD_AGENT,
    ApprovalError,
    Clearance,
    ProviderGate,
    ProviderNotApproved,
    ProviderUse,
    describe_use,
    provider_use,
    trusted_providers,
)
from vante.blackboard import Blackboard, FinishedLead, hold_reason, scope_refusal
from vante.claim_review import (
    UNKNOWN_ORIGIN,
    assertion,
    blocked_reason,
    decision,
    endpoint_label,
    endpoint_state,
    endpoints,
    fact_label,
    merge_outcome,
    merge_preview_lines,
    merge_question,
    origin,
    rejected_endpoints,
)
from vante.completions import Argument, CommandCompletion
from vante.config import (
    AutoApprovePolicy,
    Config,
    ModelRole,
    load_config,
    parse_model_reference,
    setting_source,
)
from vante.container_runner import ContainerCli, DockerCli
from vante.export import format_timestamp
from vante.lead_scope import lead_scope
from vante.panel import SessionApp, SessionDriver, run_app
from vante.progress import Job, job_detail
from vante.project import (
    INVESTIGATIONS_DIR,
    ProjectError,
    ProjectLock,
    add_seeds,
    choose_investigation,
    parse_seed,
    project_lock,
)
from vante.providers import ModelInUse, model_route, models_in_use, remote_when_mixed
from vante.redaction import process_redactor, sync_redactor
from vante.schema import IdKind, RelationType, Scope, VanteId
from vante.specialists import (
    AdapterCapability,
    AdapterState,
    Specialist,
    SpecialistCapabilities,
    specialist_capabilities,
)
from vante.store import (
    Actor,
    AdapterRun,
    AnalystInput,
    Claim,
    ClaimStatus,
    Evidence,
    EvidenceKind,
    InvalidTransitionError,
    Investigation,
    Lead,
    LeadState,
    MergePreview,
    Store,
    StoredEntity,
    StoreError,
    Transaction,
    UnknownIdError,
    UsageRecord,
)
from vante.tools import format_size
from vante.transcript import (
    ClaimNotice,
    Reply,
    SavedTranscript,
    Transcript,
    Transcripts,
    reply_markdown,
    session_header,
)
from vante.usage import (
    PARTIAL_NOTE,
    PARTIAL_SUBJECTS_NOTE,
    UsageTotals,
    by_adapter,
    by_model,
    by_role,
    totals,
)

HISTORY_NAME = ".history"
"""Per-investigation REPL history filename under `<project>/investigations/<name>/`."""

SAVED_TRANSCRIPT_NAME = "transcript.txt"
"""Per-investigation saved transcript filename under `<project>/investigations/<name>/`."""

type ChatHandler = Callable[["Session", str], Awaitable[None]]
type LeadFinishedHandler = Callable[["Session", FinishedLead], Awaitable[None]]
type SessionOpenedHandler = Callable[["Session"], None]
type CommandHandler = Callable[[list[str]], Awaitable[bool]]

_LEAD_STATE_ORDER = (
    LeadState.PROPOSED,
    LeadState.APPROVED,
    LeadState.RUNNING,
    LeadState.DONE,
    LeadState.FAILED,
    LeadState.DISMISSED,
)
_OPEN_LEAD_STATES = frozenset(
    {LeadState.PROPOSED, LeadState.APPROVED, LeadState.RUNNING, LeadState.FAILED}
)
_MAX_ID_RANGE = 10_000
_SUBJECT_PREVIEW_LIMIT = 3

_COMMAND_HELP: tuple[tuple[str, str, str], ...] = (
    (
        "/leads",
        "/leads [state]",
        "List leads (filter: proposed|approved|running|done|failed|dismissed|open)",
    ),
    ("/approve", "/approve <ids>", "Approve one or more leads or ranges (e.g. l1 l3-l7)"),
    ("/dismiss", "/dismiss <ids>", "Dismiss proposed or approved leads or ranges (e.g. l3-l7)"),
    (
        "/auto",
        "/auto [off|passive|on]",
        "Show or change the auto-approve policy for this session only",
    ),
    ("/run", "/run <specialist> <entity…>", "Create and approve a lead manually as analyst"),
    ("/jobs", "/jobs [<lead-id>]", "List jobs or show progress and evidence for one lead"),
    ("/cancel", "/cancel <l-id>", "Cancel a running job and return its lead to approved"),
    ("/entity", "/entity <e-id>", "Show an entity's details, relations and evidence"),
    (
        "/seed",
        "/seed <type:value|e-id>",
        "Add a seed to this investigation, typed or by a confirmed entity's ID",
    ),
    (
        "/claims",
        "/claims [all|confirmed|rejected|<c-id>|<l-id>]",
        "List proposed claims, filter by decision or lead, or inspect a claim",
    ),
    (
        "/confirm",
        "/confirm <c-id>",
        "Confirm one proposed claim (same_as previews the merge first); it starts no work",
    ),
    (
        "/reject",
        "/reject <ids> [reason]",
        "Reject IDs or ranges (c1 c3-c7). Use -- before a reason starting with an ID",
    ),
    (
        "/usage",
        "/usage [models|adapters|<l-id>]",
        "Show LLM calls and tokens by role, by endpoint and model or for one lead, or adapter runs",
    ),
    (
        "/status",
        "/status",
        "Show investigation status, models, specialists, leads, usage and proposed claims",
    ),
    (
        "/find",
        "/find <text>",
        "Search the transcript (also ctrl+f); ↑/↓ step through matches, esc returns",
    ),
    ("/help", "/help", "Show available commands"),
    ("/quit", "/quit", "Exit the session (asks before cancelling running jobs)"),
)

_CLAIMS_USAGE = "/claims [all|confirmed|rejected|<claim-id>|<lead-id>]"

_FUTURE_MILESTONE_COMMANDS: Mapping[str, str] = {
    "/graph": "M6 (Graph view and reports)",
    "/report": "M6 (Graph view and reports)",
}


class RedactingFileHistory(FileHistory):
    """A `FileHistory` that redacts configured secrets before saving to disk (ADR-0014)."""

    @override
    def append_string(self, string: str) -> None:
        super().append_string(_redact(string))

    @override
    def store_string(self, string: str) -> None:
        super().store_string(_redact(string))


@dataclass(frozen=True, slots=True)
class CompletionSnapshot:
    """Point-in-time IDs and names for tab completion at the session prompt."""

    entity_ids: tuple[tuple[str, str], ...] = ()
    lead_ids: tuple[tuple[str, str], ...] = ()
    claim_ids: tuple[tuple[str, str], ...] = ()
    active_lead_ids: tuple[str, ...] = ()
    specialists: tuple[str, ...] = ()


def _command_argument(name: str, usage: str) -> Argument:
    """Read a command's usage: `<ids>` is a required argument and `[state]` an optional one."""
    argument = usage.removeprefix(name).strip()
    if not argument:
        return "none"
    return "required" if argument.startswith("<") else "optional"


class VanteCompleter(Completer):
    """Tab-completes slash commands, their arguments and vante IDs from a `CompletionSnapshot`."""

    def __init__(self, snapshot: CompletionSnapshot | None = None) -> None:
        self.snapshot = CompletionSnapshot() if snapshot is None else snapshot

    @override
    def get_completions(
        self, document: Document, complete_event: CompleteEvent
    ) -> Iterator[Completion]:
        text = document.text_before_cursor
        stripped = text.lstrip()

        if not stripped or (stripped.startswith("/") and " " not in stripped):
            prefix = stripped.lower()
            for name, usage, summary in _COMMAND_HELP:
                if name.startswith(prefix):
                    yield CommandCompletion(
                        name,
                        start_position=-len(stripped),
                        summary=summary,
                        argument=_command_argument(name, usage),
                    )
            return

        if stripped.startswith("/"):
            yield from self._complete_command_args(stripped)
            return

        # Chat text: `@` completes entity IDs and `$` lead IDs. Accepting one replaces the
        # sigil too, so the lead agent sees the bare vante ID.
        word = document.get_word_before_cursor(WORD=True)
        if word.startswith("@"):
            yield from self._complete_ids(
                word[1:], include_entities=True, include_leads=False, sigil="@"
            )
        elif word.startswith("$"):
            yield from self._complete_ids(
                word[1:], include_entities=False, include_leads=True, sigil="$"
            )

    def _complete_command_args(self, stripped: str) -> Iterator[Completion]:
        trailing_space = stripped.endswith(" ")
        parts = stripped.split()
        command = parts[0].lower()
        word = "" if trailing_space else parts[-1]
        arg_index = len(parts) - 1 if trailing_space else len(parts) - 2

        if command == "/leads" and arg_index == 0:
            options = [*(s.value for s in _LEAD_STATE_ORDER), "open", "all"]
            for opt in options:
                if opt.startswith(word.lower()):
                    yield Completion(
                        opt, start_position=-len(word), display_meta=f"Show {opt} leads"
                    )
            return

        if command == "/auto" and arg_index == 0:
            summaries = {
                AutoApprovePolicy.OFF: "Require review",
                AutoApprovePolicy.PASSIVE: "Approve passive leads",
                AutoApprovePolicy.ON: "Approve every permitted lead",
            }
            for policy in AutoApprovePolicy:
                if policy.value.startswith(word.lower()):
                    yield Completion(
                        policy.value, start_position=-len(word), display_meta=summaries[policy]
                    )
            return

        if command in ("/approve", "/dismiss") or (command == "/jobs" and arg_index == 0):
            yield from self._complete_ids(word, include_entities=False, include_leads=True)
            return

        if command == "/usage" and arg_index == 0:
            for opt, summary in (
                ("models", "Show usage by model"),
                ("adapters", "Show usage by adapter"),
            ):
                if opt.startswith(word.lower()):
                    yield Completion(opt, start_position=-len(word), display_meta=summary)
            yield from self._complete_ids(word, include_entities=False, include_leads=True)
            return

        if command == "/claims" and arg_index == 0:
            for opt in ("all", ClaimStatus.CONFIRMED.value, ClaimStatus.REJECTED.value):
                if opt.startswith(word.lower()):
                    yield Completion(
                        opt, start_position=-len(word), display_meta=f"Show {opt} claims"
                    )
            yield from self._complete_ids(word, include_entities=False, include_leads=True)

        if (command in ("/claims", "/confirm") and arg_index == 0) or (
            command == "/reject" and all(_is_id_token(t) for t in parts[1 : 1 + arg_index])
        ):
            for cid, status in self.snapshot.claim_ids:
                if command != "/claims" and status != ClaimStatus.PROPOSED.value:
                    continue
                if cid.startswith(word.lower()):
                    yield Completion(cid, start_position=-len(word), display_meta=status)
            return

        if command == "/cancel" and arg_index == 0:
            for lid in self.snapshot.active_lead_ids:
                if lid.startswith(word.lower()):
                    yield Completion(lid, start_position=-len(word), display_meta="active")
            return

        if command == "/run":
            if arg_index == 0:
                for spec in self.snapshot.specialists:
                    if spec.startswith(word.lower()):
                        yield Completion(spec, start_position=-len(word), display_meta="specialist")
            else:
                yield from self._complete_ids(word, include_entities=True, include_leads=False)
            return

        if command in ("/entity", "/seed") and arg_index == 0:
            yield from self._complete_ids(word, include_entities=True, include_leads=False)

    def _complete_ids(
        self, word: str, *, include_entities: bool, include_leads: bool, sigil: str = ""
    ) -> Iterator[Completion]:
        """Complete IDs starting with `word`, replacing it and any `sigil` typed before it."""
        prefix = word.lower()
        start = -len(sigil + word)
        if include_entities:
            for eid, meta in self.snapshot.entity_ids:
                if eid.startswith(prefix):
                    yield Completion(eid, start_position=start, display_meta=meta)
        if include_leads:
            for lid, meta in self.snapshot.lead_ids:
                if lid.startswith(prefix):
                    yield Completion(lid, start_position=start, display_meta=meta)


def parse_lead_ids(tokens: Sequence[str]) -> list[VanteId]:
    """Parse lead IDs and inclusive ranges such as ``l1``, ``l3-l7``, ``l1,l3-l5``.

    Returns unique lead `VanteId`s in input order. Raises `ValueError` on malformed tokens,
    non-lead IDs, descending ranges or overly large ranges.
    """
    return _parse_ids(tokens, IdKind.LEAD)


def _parse_ids(tokens: Sequence[str], kind: IdKind) -> list[VanteId]:
    name, prefix = kind.name.lower(), kind.value
    pieces: list[str] = []
    for token in tokens:
        for part in token.split(","):
            part = part.strip()
            if part:
                pieces.append(part)
    if not pieces:
        raise ValueError(f"expected at least one {name} ID, e.g. {prefix}1 or {prefix}3-{prefix}7")

    result: list[VanteId] = []
    seen: set[VanteId] = set()
    for piece in pieces:
        if "-" in piece:
            parts = piece.split("-")
            if len(parts) != 2 or not parts[0] or not parts[1]:
                raise ValueError(
                    f"invalid {name} range {piece!r}; write ranges like {prefix}3-{prefix}7"
                )
            start = _parse_id(parts[0], kind)
            end = _parse_id(parts[1], kind)
            if end.number < start.number:
                raise ValueError(f"invalid {name} range {piece!r}: {start} is greater than {end}")
            if end.number - start.number > _MAX_ID_RANGE:
                raise ValueError(
                    f"{name} range {piece!r} is too large (at most {_MAX_ID_RANGE + 1} IDs at once)"
                )
            ids = [VanteId(kind, n) for n in range(start.number, end.number + 1)]
        else:
            ids = [_parse_id(piece, kind)]
        for item in ids:
            if item not in seen:
                seen.add(item)
                result.append(item)
    return result


def _parse_id(text: str, kind: IdKind) -> VanteId:
    name, prefix = kind.name.lower(), kind.value
    try:
        parsed = VanteId.parse(text)
    except ValueError:
        parsed = None
    if parsed is None or parsed.kind is not kind:
        raise ValueError(f"{text!r} is not a {name} ID; {name} IDs look like {prefix}1")
    return parsed


def _is_id_token(token: str) -> bool:
    """An ID or range candidate, including malformed ranges for the parser to reject."""
    return re.match(r"-?[cevl]\d+($|[-,])|,", token) is not None


def _looks_like_id(text: str) -> bool:
    """Whether a command argument is meant as a vante ID (`c7`, `e2`) rather than a keyword."""
    return len(text) > 1 and text[0].isalpha() and text[1:].isdigit()


def _parse_single_entity_id(text: str) -> VanteId:
    try:
        parsed = VanteId.parse(text)
    except ValueError:
        parsed = None
    if parsed is None or parsed.kind is not IdKind.ENTITY:
        raise ValueError(f"{text!r} is not an entity ID; entity IDs look like e1")
    return parsed


def _usage_line(sums: UsageTotals) -> str:
    """The investigation's cumulative LLM usage across sessions, on one `/status` line."""
    if not sums.calls:
        return "LLM usage: none recorded"
    calls = "1 call" if sums.calls == 1 else f"{sums.calls:,} calls"
    return (
        f"LLM usage: {calls} · input {sums.input} · output {sums.output} · "
        f"total {sums.total} tokens · /usage for details"
    )


def _claims_line(outstanding: int) -> str:
    """The project's proposed claims awaiting the analyst, on one `/status` line."""
    if not outstanding:
        return "Claims: none awaiting review"
    return f"Claims: {outstanding:,} proposed in this project · /claims to review"


def _count(count: int, noun: str) -> str:
    return f"{count:,} {noun}" + ("" if count == 1 else "s")


def _redact(text: str) -> str:
    return process_redactor().redact_text(text)


def _line(text: str, style: str | None) -> Text:
    """One redacted transcript line."""
    return Text(_redact(text), style=style or "")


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
        self.earlier_model: str | None = None
        """The lead model the conversation used before this session, when it was another."""
        self.capabilities = capabilities
        self.policy: AutoApprovePolicy = config.auto_approve
        self.transcript = transcript
        self._terminal = asyncio.Lock()
        self._questions = 0
        self._reporting_jobs: tuple[Job, ...] = ()
        self._panel = panel
        self._completer = completer
        self._on_chat = on_chat
        self._on_lead_finished = on_lead_finished
        self._queue: deque[str] = deque()
        self._ready = asyncio.Event()
        self._reports_ready = False
        self._delivering_reports = False
        self._dispatched = False
        self._chat: asyncio.Task[None] | None = None
        self._started = 0.0
        self._activity = ""
        self._interruptible = False
        self._stream_done = asyncio.Event()
        self._stream_done.set()
        self._notices: list[RenderableType] = []
        self._running = False
        self._commands: dict[str, CommandHandler] = {
            "/leads": self._cmd_leads,
            "/approve": self._cmd_approve,
            "/dismiss": self._cmd_dismiss,
            "/auto": self._cmd_auto,
            "/run": self._cmd_run,
            "/jobs": self._cmd_jobs,
            "/cancel": self._cmd_cancel,
            "/entity": self._cmd_entity,
            "/seed": self._cmd_seed,
            "/claims": self._cmd_claims,
            "/confirm": self._cmd_confirm,
            "/reject": self._cmd_reject,
            "/status": self._cmd_status,
            "/usage": self._cmd_usage,
            "/find": self._cmd_find,
            "/help": self._cmd_help,
            "/quit": self._cmd_quit,
        }

    def echo(self, text: str, *, style: str | None = None) -> None:
        """Show one redacted line of command output."""
        self.print(_line(text, style))

    def print(self, renderable: RenderableType) -> None:
        """Show command output on its own line, even mid-stream; plain strings are redacted."""
        self.transcript.command_output(
            Text(_redact(renderable)) if isinstance(renderable, str) else renderable
        )

    def _notice_now(self, text: str, *, style: str | None = None) -> None:
        """Show one redacted notice line at once, even mid-stream."""
        self.transcript.notice(_line(text, style))

    def _notice(self, text: str, *, style: str | None = None) -> None:
        """Show one redacted notice line, held back while a reply streams."""
        self._notice_line(_line(text, style))

    def _notice_line(self, line: RenderableType) -> None:
        """Show a notice now, or after the reply that is streaming, so input stays live."""
        if self._stream_done.is_set():
            self.transcript.notice(line)
        else:
            self._notices.append(line)

    def _announce_claim(self, claim: Claim) -> None:
        """Announce a new claim once, on one line that keeps its ID however narrow."""
        summary = " ".join(short_assertion(claim.asserts).splitlines())
        self._notice_line(ClaimNotice(str(claim.id), _redact(summary)))

    async def show_start_summary(self, lock: ProjectLock) -> None:
        """Open the transcript with the investigation and any recovery notices."""
        inv = await self.store.get_investigation(self.investigation)
        disabled = sum(not cap.enabled for cap in self.capabilities)
        banner = session_header(
            version=__version__,
            project=_redact(self.project.name),
            investigation=_redact(inv.name),
            model=_redact(self.config.models.lead or "no lead model"),
            purpose=_redact(inv.purpose),
            models=self._model_lines(),
            disabled_specialists=disabled,
        )
        self.transcript.header(banner)
        self._warn_mixed_providers()
        await self._disclose_model_change()
        if lock.recovered_leads:
            inv_recovered = [
                lead for lead in lock.recovered_leads if lead.investigation == self.investigation
            ]
            if inv_recovered:
                ids = ", ".join(str(lead.id) for lead in inv_recovered)
                noun = "lead" if len(inv_recovered) == 1 else "leads"
                self._notice_now(
                    f"Recovered {len(inv_recovered)} interrupted {noun} back to approved: {ids}",
                    style="yellow",
                )

        await self._deliver_reports()

    def _model_lines(self) -> list[str]:
        """One redacted line per model: who calls it, how its requests travel, and whether its
        provider still needs approval."""
        lines: list[str] = []
        for model in self.models:
            route = model_route(model, self.config)
            line = f"{model.reference} for {', '.join(model.users)} · {route}"
            clearance = self._clearance(model)
            if clearance not in (None, Clearance.TRUSTED, Clearance.APPROVED):
                line += f" · {clearance}"
            lines.append(_redact(line))
        return lines

    def _warn_mixed_providers(self) -> None:
        remote = remote_when_mixed(self.models)
        if remote:
            places = ", ".join(
                dict.fromkeys(f"{m.alias} ({m.provider.base_url})" for m in remote if m.provider)
            )
            self._notice_now(
                "This session mixes local and remote providers: evidence and conversation history "
                f"sent to {places} leave this machine.",
                style="bold yellow",
            )

    async def _disclose_model_change(self) -> None:
        """Say so before anything is sent when the conversation goes on with another model, or
        with the same model reference at another endpoint."""
        current = self.config.models.lead
        last = await self._last_lead_call()
        if current is None or last is None:
            return
        use = self.lead_use
        earlier, earlier_endpoint = last.model, last.endpoint
        endpoint = None if use is None else use.endpoint
        # A new alias names its provider itself; the same alias may point somewhere else now.
        moved = (
            _alias(earlier) == _alias(current)
            and earlier_endpoint is not None
            and endpoint is not None
            and earlier_endpoint != endpoint
        )
        if earlier == current and not moved:
            return
        if earlier != current:
            self.earlier_model = earlier
        if moved:
            notice = (
                f"The conversation so far used {earlier} at {earlier_endpoint}; this session "
                f"continues it with {current} at {endpoint}."
            )
        else:
            notice = (
                f"The conversation so far used {earlier}; this session continues it with {current}."
            )
        try:
            cleared = self.provider_gate.is_cleared(use)
        except ApprovalError:
            cleared = False
        if use is not None and not cleared:
            notice += (
                f" Its history goes to {use.alias} ({use.endpoint}) only once you approve that "
                "provider."
            )
        self._notice_now(notice, style="yellow")

    async def _last_lead_call(self) -> UsageRecord | None:
        """The usage record of the lead model's last answer on this investigation's thread,
        if it has one."""
        thread = {"configurable": {"thread_id": investigation_thread_id(self.investigation)}}
        if await self.checkpointer.aget_tuple(thread) is None:
            return None
        usage = await self.store.list_usage(self.investigation)
        lead_calls = [u for u in usage if u.role == ModelRole.LEAD.value and u.lead is None]
        return lead_calls[-1] if lead_calls else None

    def _show_endpoints(self) -> None:
        """Each model's endpoint, route and approval, as the session resolved them at open."""
        if not self.models:
            self.echo("Models: none (no lead model)")
            return
        self.echo("Models:")
        for model in self.models:
            self.echo(f"  {model.reference} for {', '.join(model.users)}")
            route = model_route(model, self.config)
            if model.provider is None:
                self.echo(f"    {route}", style="yellow")
            else:
                self.echo(f"    {model.provider.base_url} · {route} · {self._clearance(model)}")

    def _clearance(self, model: ModelInUse) -> Clearance | str | None:
        """Whether `model`'s provider is trusted, approved or needs approval; `None` without a
        provider."""
        if model.provider is None:
            return None
        try:
            return self.provider_gate.clearance(model.alias, model.provider.base_url)
        except ApprovalError:
            return "approval unknown"

    def _show_brief(self, inv: Investigation, seeds: list[StoredEntity]) -> None:
        if inv.brief is not None and inv.brief:
            self.echo("Brief:", style="bold")
            for line in inv.brief.splitlines():
                self.echo(f"  {line}" if line else "")
            return
        if seeds:
            seed_list = ", ".join(f"{s.id} ({s.type.value}: {s.value})" for s in seeds)
            self.echo(f"Seeds: {seed_list}")
        else:
            self.echo("Seeds: none")

    def _show_specialists(self) -> None:
        enabled = [c for c in self.capabilities if c.enabled]
        disabled = [c for c in self.capabilities if not c.enabled]
        if enabled:
            parts: list[str] = []
            for caps in enabled:
                adapters = ", ".join(
                    f"{a.name} (not pulled)" if a.state is AdapterState.PULLABLE else a.name
                    for a in caps.proposing_allowlist
                )
                parts.append(f"{caps.specialist.name} [{adapters}]")
            self.echo(f"Specialists: {'; '.join(parts)}")
        else:
            self.echo("Specialists: none enabled", style="yellow")
        for caps in disabled:
            reason = caps.disabled_reason or "unavailable"
            self.echo(f"Disabled specialist: {caps.specialist.name} ({reason})", style="yellow")

    def _show_lead_counts(self, leads: list[Lead]) -> None:
        if not leads:
            self.echo("Leads: none")
            return
        counts = Counter(lead.state for lead in leads)
        summary = ", ".join(
            f"{counts[state]} {state.value}" for state in _LEAD_STATE_ORDER if counts[state]
        )
        self.echo(f"Leads: {summary}")

    async def handle_lead_finished(self, finished: FinishedLead) -> None:
        """Report a finished background lead in the transcript and dispatch auto-approved leads."""
        lead = finished.lead
        if lead.state is LeadState.DONE:
            count = len(finished.proposals)
            noun = "proposal" if count == 1 else "proposals"
            suffix = f" · {count} {noun}" if count else "."
            self._notice(f"⎿ Lead {lead.id} ({lead.specialist}) done{suffix}")
        else:
            detail = lead.error or "failed"
            self._notice(f"⎿ Lead {lead.id} ({lead.specialist}) failed: {detail}", style="red")
        if lead.started_at is not None and lead.finished_at is not None:
            elapsed = max(0, int((lead.finished_at - lead.started_at).total_seconds()))
            self._notice(f"  Worked for {elapsed}s · {lead.finished_at.astimezone():%H:%M}")
        for claim in finished.claims:
            self._announce_claim(claim)
        self._show_proposals(finished.proposals)
        if self._running:
            for proposal in finished.proposals:
                if proposal.state is LeadState.APPROVED:
                    self.dispatcher.start(proposal.id)
        self._reports_ready = True
        self._ready.set()
        await self._refresh_panel()
        if self._on_lead_finished is not None:
            await self._on_lead_finished(self, finished)

    def _show_proposals(self, proposals: Sequence[Lead]) -> None:
        for proposal in proposals:
            if proposal.state is LeadState.APPROVED:
                self._notice(
                    f"  Auto-approved {proposal.id} ({proposal.specialist}): {proposal.rationale}"
                )
            else:
                self._notice(
                    f"  Proposed {proposal.id} ({proposal.specialist}): {proposal.rationale}"
                )
                refusal = scope_refusal(proposal.scope, allow_active=self.config.allow_active)
                if refusal is not None:
                    self._notice(f"    Waits for review: {refusal}", style="yellow")

    async def _scope_label(self, lead: Lead) -> str:
        """A lead's scope now, marked when the investigation scope doesn't permit it or it
        widened since it was proposed or approved (ADR-0031, ADR-0033)."""
        waiting = lead.state in (LeadState.PROPOSED, LeadState.APPROVED, LeadState.FAILED)
        caps = next((c for c in self.capabilities if c.specialist.name == lead.specialist), None)
        if not waiting or caps is None:
            return lead.scope.value
        allow_active = self.config.allow_active
        if scope_refusal(lead.scope, allow_active=allow_active) is not None:
            return f"{lead.scope.value} (not permitted)"
        current = await lead_scope(
            self.store, caps.adapters, lead.subjects, allow_active=allow_active
        )
        if not current.subjects:
            return f"{current.scope.value} (no adapter left)"
        if current.scope is Scope.ACTIVE and lead.scope is Scope.PASSIVE:
            return "active (widened)"
        return current.scope.value

    def _investigation_scope(self) -> str:
        if self.config.allow_active:
            return "active (allow_active = true in this investigation's vante.toml)"
        return "passive"

    def thinking(self, source: str, delta: str | None, seconds: int) -> None:
        self._panel.thinking(source, delta)
        if delta is None:
            prefix = "" if source == "lead" else f"{source} · "
            self._notice(f"{prefix}✻ Thought for {seconds}s")

    def _reporting(self, ids: tuple[VanteId, ...]) -> None:
        self._reporting_jobs = self.dispatcher.progress.finished(ids)
        self._begin("Reporting on " + ", ".join(map(str, ids)))

    def _show_report(self, report: ReportTurnResult) -> None:
        self.transcript.reply_block(reply_markdown(_redact(report.summary)), first=True)
        self._show_proposals(report.proposed_leads)
        self.dispatcher.progress.reported(self._reporting_jobs)
        self._completed()
        if self._chat is not None:
            self._begin("Thinking", interruptible=True)

    @asynccontextmanager
    async def _guard_turn(self) -> AsyncGenerator[None]:
        try:
            yield
        except (ProviderNotApproved, ApprovalError) as error:
            # Only this turn is blocked; the session goes on (ADR-0028).
            self._notice_now(f"Lead agent: {error}", style="red")
        except Exception as error:
            detail = str(error) or type(error).__name__
            self._notice_now(
                f"Lead agent: {detail} Check your provider with `vante setup`.", style="red"
            )
            if self.earlier_model is not None and is_rejected_request(error):
                # The history may be what the new model refused; it stays, never deleted.
                self._notice_now(
                    f"vante kept the conversation held with {self.earlier_model}; if "
                    f"{self.config.models.lead} can't continue it, set [models] lead back to "
                    f"{self.earlier_model}.",
                    style="yellow",
                )
        finally:
            self._clear_activity()
            # Proposals commit independently of the turn, even on Ctrl-C or provider errors.
            # Startup dispatches after the summary, and shutdown must not start new jobs.
            if self._running:
                await self.dispatcher.dispatch_approved(self.investigation)

    @property
    def idle(self) -> bool:
        """Initial dispatch finished and no leads, turns or report delivery are active."""
        return (
            self._running
            and self._dispatched
            and not self.dispatcher.active_leads()
            and not self._activity
            and not self._queue
            and not self._reports_ready
            and not self._delivering_reports
        )

    async def _deliver_reports(self) -> None:
        async with self._guard_turn():
            if not await has_pending_reports(self.store, self.investigation):
                return
            # Before any history is sent; denying leaves the reports pending.
            await self.provider_gate.clear(self.lead_use)
            report = await report_turn(
                store=self.store,
                investigation=self.investigation,
                config=self.config,
                capabilities=self.capabilities,
                checkpointer=self.checkpointer,
                policy=lambda: self.policy,
                llm_network=self._llm_network,
                on_report=self._show_report,
                on_reporting=self._reporting,
            )
            if report is not None:
                await self._refresh_panel()

    def interrupt(self) -> bool:
        if self._chat is None or self._chat.done() or not self._interruptible:
            return False
        if not self._chat.cancelling():
            self._chat.cancel()
        return True

    def status(self) -> str:
        if not self._activity:
            return ""
        elapsed = int(time.monotonic() - self._started)
        hint = " · esc to interrupt" if self._interruptible else ""
        return f"✻ {self._activity}… {elapsed}s{hint}"

    def queued(self) -> str:
        if not self._queue:
            return ""
        more = f" (+{len(self._queue) - 1} more)" if len(self._queue) > 1 else ""
        return "queued: " + _redact(self._queue[0]) + more

    def _begin(self, activity: str, *, interruptible: bool = False) -> None:
        self._interruptible = interruptible
        self._activity = activity
        self._started = time.monotonic()
        self._panel.redraw()

    def _completed(self) -> None:
        elapsed = int(time.monotonic() - self._started)
        line = f"  Worked for {elapsed}s · {time.strftime('%H:%M')}"
        self.transcript.turn_timing(_line(line, None))
        self._clear_activity()

    def _clear_activity(self) -> None:
        self._interruptible = False
        self._activity = ""
        self._panel.redraw()

    async def _turn_loop(self) -> None:
        """One writer for the lead agent thread. Reports take priority over queued chat."""
        while True:
            await self._ready.wait()
            self._ready.clear()
            while self._reports_ready or self._queue:
                try:
                    if self._reports_ready:
                        self._reports_ready = False
                        self._delivering_reports = True
                        try:
                            await self._deliver_reports()
                        finally:
                            self._delivering_reports = False
                    else:
                        await self._run_chat(self._queue.popleft())
                        await self._refresh_panel()
                except Exception as error:
                    # A failed dispatch or panel refresh must not strand later messages.
                    self._notice_now(f"error: {error}", style="red")

    async def _run_chat(self, text: str) -> None:
        self.transcript.analyst_message(Text(_redact(text)))
        self._begin("Thinking", interruptible=True)
        self._chat = asyncio.create_task(self.handle_chat(text))
        try:
            await self._chat
        except asyncio.CancelledError:
            parent = asyncio.current_task()
            if parent is None or parent.cancelling():
                raise
            self._notice_now("Chat turn discarded.", style="yellow")
        finally:
            self._chat = None
            self._clear_activity()

    def handle_lead_error(self, lead_id: VanteId, error: BaseException) -> None:
        """Report an unexpected background task failure in the transcript, redacted."""
        if isinstance(error, LeadHeldError):
            self._notice(f"⎿ Lead {lead_id} held for review: {error.reason}", style="yellow")
            return
        detail = str(error) or type(error).__name__
        self._notice(f"⎿ Lead {lead_id} failed to finish: {detail}", style="red")

    async def handle_line(self, line: str) -> bool:
        """Process one line of analyst input. Returns `False` when the session should exit."""
        stripped = line.strip()
        if not stripped:
            return True
        if stripped.startswith("/"):
            return await self.dispatch_command(stripped)
        self._queue.append(stripped)
        self._ready.set()
        return True

    async def handle_chat(self, text: str) -> None:
        """Stream a foreground chat turn on this investigation's thread."""
        if self._on_chat is not None:
            await self._on_chat(self, text)
            self._completed()
            return

        reply = Reply(self.transcript)

        def stream(chunk: str) -> None:
            self._stream_done.clear()
            reply.feed(chunk)

        async with self._guard_turn():
            await self.provider_gate.clear(self.lead_use)
            try:
                result = await chat_turn(
                    store=self.store,
                    investigation=self.investigation,
                    config=self.config,
                    capabilities=self.capabilities,
                    checkpointer=self.checkpointer,
                    policy=lambda: self.policy,
                    llm_network=self._llm_network,
                    text=text,
                    on_text=stream,
                    on_response_end=reply.flush,
                    on_report=self._show_report,
                    on_reporting=self._reporting,
                    on_claim=self._announce_claim,
                )
            finally:
                self._stream_done.set()
                reply.flush()
                for notice in self._notices:
                    self.transcript.notice(notice)
                self._notices.clear()
            self._show_proposals(result.proposed_leads)
            self._completed()

    async def dispatch_command(self, line: str) -> bool:
        """Dispatch a slash command. Returns `False` when the session should exit."""
        try:
            # Rejection reasons and search text are free text. Preserve punctuation and
            # internal whitespace, so the audit log can redact the original reason.
            parts = line.split(maxsplit=1)
            if not parts or parts[0].lower() not in ("/reject", "/find"):
                parts = shlex.split(line)
        except ValueError as error:
            self.echo(f"Invalid command syntax: {error}", style="red")
            return True
        command = parts[0].lower()
        args = parts[1:]
        handler = self._commands.get(command)
        if handler is not None:
            return await handler(args)
        milestone = _FUTURE_MILESTONE_COMMANDS.get(command)
        if milestone is not None:
            self.echo(
                f"{command} is not implemented yet; it arrives in {milestone}.",
                style="yellow",
            )
            return True
        matches = difflib.get_close_matches(command, self._commands.keys(), n=1, cutoff=0.6)
        if matches:
            self.echo(
                f"Unknown command {command!r}. Did you mean {matches[0]!r}? "
                "Use /help to list commands.",
                style="red",
            )
        else:
            self.echo(f"Unknown command {command!r}. Use /help to list commands.", style="red")
        return True

    async def _cmd_leads(self, args: list[str]) -> bool:
        if len(args) > 1:
            self.echo("Usage: /leads [state]", style="red")
            return True
        state_filter: LeadState | frozenset[LeadState] | None = None
        label = ""
        if args:
            raw = args[0].lower()
            if raw == "open":
                state_filter = _OPEN_LEAD_STATES
                label = "open "
            elif raw != "all":
                try:
                    state_filter = LeadState(raw)
                    label = f"{state_filter.value} "
                except ValueError:
                    valid = ", ".join([*(s.value for s in _LEAD_STATE_ORDER), "open", "all"])
                    self.echo(
                        f"Unknown lead state {args[0]!r}; use one of: {valid}",
                        style="red",
                    )
                    return True
        leads = await self.store.list_leads(self.investigation, state=state_filter)
        if not leads:
            self.echo(f"No {label}leads.")
            return True

        entities = await self._load_entities(
            eid for lead in leads for eid in lead.subjects[:_SUBJECT_PREVIEW_LIMIT]
        )

        table = Table(show_edge=False)
        for col in ("ID", "State", "Specialist", "Subjects", "Scope", "Proposed by", "Rationale"):
            table.add_column(
                col, no_wrap=col in ("ID", "State", "Specialist", "Scope", "Proposed by")
            )
        for lead in leads:
            table.add_row(
                Text(str(lead.id)),
                Text(lead.state.value),
                Text(lead.specialist),
                Text(_redact(_format_subjects(lead.subjects, entities))),
                Text(await self._scope_label(lead)),
                Text(lead.proposed_by.value),
                Text(_redact(lead.rationale)),
            )
        self.print(table)
        return True

    async def _cmd_approve(self, args: list[str]) -> bool:
        if not args:
            self.echo(
                "Usage: /approve <lead-id…> (e.g. /approve l1 or /approve l3-l7)", style="red"
            )
            return True
        try:
            lead_ids = parse_lead_ids(args)
        except ValueError as error:
            self.echo(str(error), style="red")
            return True

        approved: list[Lead] = []
        errors: list[str] = []
        # Approval is checked against the lead's scope now, not when it was proposed. The
        # adapters' scopes come from the manifests, so the session's snapshot is current.
        allowlists = {c.specialist.name: c.adapters for c in self.capabilities}
        async with self.store.write() as tx:
            for lead_id in lead_ids:
                try:
                    lead = await tx.get_lead(lead_id)
                except UnknownIdError:
                    errors.append(f"{lead_id}: no such lead")
                    continue
                if lead.investigation != self.investigation:
                    errors.append(f"{lead_id}: belongs to investigation {lead.investigation!r}")
                    continue
                if lead.state in (LeadState.PROPOSED, LeadState.FAILED):
                    refusal = await self._refuse_approval(tx, lead, allowlists.get(lead.specialist))
                    if refusal is not None:
                        errors.append(f"{lead_id}: {refusal}")
                        continue
                try:
                    updated = await tx.transition_lead(
                        lead_id, LeadState.APPROVED, actor=Actor.ANALYST
                    )
                except InvalidTransitionError:
                    errors.append(f"{lead_id}: cannot approve (currently {lead.state.value})")
                    continue
                approved.append(updated)

        for lead in approved:
            self.dispatcher.start(lead.id)
        if approved:
            ids = ", ".join(str(lead.id) for lead in approved)
            self.echo(f"Approved {ids}.", style="green")
        for msg in errors:
            self.echo(msg, style="red")
        return True

    async def _refuse_approval(
        self, tx: Transaction, lead: Lead, adapters: Sequence[AdapterCapability] | None
    ) -> str | None:
        """Why the analyst can't approve `lead` now, or `None` (ADR-0031, ADR-0033).

        `adapters` is its specialist's whole allowlist, `None` for an unknown specialist. A
        lead whose scope changed since it was proposed records its new scope and waits for a
        fresh approval, so no approval given for the other scope covers it.
        """
        allow_active = self.config.allow_active
        if adapters is None:
            return scope_refusal(lead.scope, allow_active=allow_active)
        current = await lead_scope(tx, adapters, lead.subjects, allow_active=allow_active)
        reason = hold_reason(lead, current, allow_active=allow_active)
        if reason is not None and lead.scope is not current.scope:
            await tx.hold_lead(lead.id, scope=current.scope, reason=reason)
        return reason

    async def _cmd_dismiss(self, args: list[str]) -> bool:
        if not args:
            self.echo(
                "Usage: /dismiss <lead-id…> (e.g. /dismiss l1 or /dismiss l3-l7)", style="red"
            )
            return True
        try:
            lead_ids = parse_lead_ids(args)
        except ValueError as error:
            self.echo(str(error), style="red")
            return True

        dismissed: list[Lead] = []
        errors: list[str] = []
        async with self.store.write() as tx:
            for lead_id in lead_ids:
                try:
                    lead = await tx.get_lead(lead_id)
                except UnknownIdError:
                    errors.append(f"{lead_id}: no such lead")
                    continue
                if lead.investigation != self.investigation:
                    errors.append(f"{lead_id}: belongs to investigation {lead.investigation!r}")
                    continue
                try:
                    updated = await tx.transition_lead(
                        lead_id, LeadState.DISMISSED, actor=Actor.ANALYST
                    )
                except InvalidTransitionError:
                    hint = " (use /cancel first)" if lead.state is LeadState.RUNNING else ""
                    errors.append(f"{lead_id}: cannot dismiss (currently {lead.state.value}){hint}")
                    continue
                dismissed.append(updated)

        # Cancel any queued (not yet running) tasks for leads that actually became dismissed.
        active = set(self.dispatcher.active_leads())
        for lead in dismissed:
            if lead.id in active:
                await self.dispatcher.cancel(lead.id)

        if dismissed:
            ids = ", ".join(str(lead.id) for lead in dismissed)
            self.echo(f"Dismissed {ids}.")
        for msg in errors:
            self.echo(msg, style="red")
        return True

    async def _cmd_auto(self, args: list[str]) -> bool:
        if not args:
            self.echo(f"Auto-approve policy: {self.policy.value} (this session)")
            return True
        if len(args) > 1:
            self.echo("Usage: /auto [off|passive|on]", style="red")
            return True
        raw = args[0].lower()
        try:
            new_policy = AutoApprovePolicy(raw)
        except ValueError:
            self.echo(
                f"Unknown auto-approve policy {args[0]!r}; use 'off', 'passive' or 'on'.",
                style="red",
            )
            return True
        previous = self.policy
        async with self.store.write() as tx:
            await tx.append_audit(
                self.investigation,
                actor=Actor.ANALYST,
                action="auto_approve_changed",
                details={"from": previous.value, "to": new_policy.value, "scope": "session"},
            )
        self.policy = new_policy
        self.echo(f"Auto-approve policy set to {new_policy.value} (this session only).")
        self.echo(
            "It applies to new proposals within the investigation scope "
            f"({self._investigation_scope()}); existing leads are unchanged.",
            style="dim",
        )
        return True

    async def _cmd_run(self, args: list[str]) -> bool:
        if len(args) < 2:
            self.echo("Usage: /run <specialist> <entity-id…>", style="red")
            return True
        specialist_name = args[0]
        self.capabilities = await self.dispatcher.current_capabilities(self.investigation)
        caps_by_name = {c.specialist.name: c for c in self.capabilities}
        caps = caps_by_name.get(specialist_name)
        if caps is None:
            known = ", ".join(sorted(caps_by_name)) or "none"
            self.echo(
                f"Unknown specialist {specialist_name!r}; known specialists: {known}",
                style="red",
            )
            return True
        if not caps.enabled:
            reason = caps.disabled_reason or "unavailable"
            self.echo(
                f"Specialist {specialist_name!r} is disabled ({reason}).",
                style="red",
            )
            return True
        entity_tokens = [
            part.strip() for token in args[1:] for part in token.split(",") if part.strip()
        ]
        if not entity_tokens:
            self.echo("Usage: /run <specialist> <entity-id…>", style="red")
            return True

        resolved_entities: list[StoredEntity] = []
        seen_ids: set[VanteId] = set()
        for token in entity_tokens:
            try:
                entity_id = _parse_single_entity_id(token)
            except ValueError as error:
                self.echo(str(error), style="red")
                return True
            try:
                entity = await self.store.get_entity(entity_id)
            except UnknownIdError:
                self.echo(f"No entity {entity_id}.", style="red")
                return True
            if entity.type not in caps.specialist.accepts:
                accepted = ", ".join(sorted(t.value for t in caps.specialist.accepts))
                self.echo(
                    f"Specialist {specialist_name!r} does not accept {entity.type.value} "
                    f"({entity.id}); accepts: {accepted}",
                    style="red",
                )
                return True
            if entity.id not in seen_ids:
                seen_ids.add(entity.id)
                resolved_entities.append(entity)

        classified = await lead_scope(
            self.store,
            caps.proposal_adapters(allow_active=self.config.allow_active),
            [entity.id for entity in resolved_entities],
            allow_active=self.config.allow_active,
        )
        explanation = classified.explanation()
        if not classified.subjects:
            self.echo(f"Nothing for {specialist_name!r} to run. {explanation}", style="red")
            return True
        if explanation is not None:
            self.echo(explanation, style="yellow")
        rationale = f"Manual run of {specialist_name} requested by analyst"
        async with self.store.write() as tx:
            lead = await tx.create_lead(
                self.investigation,
                specialist=specialist_name,
                subjects=[entity.id for entity in classified.subjects],
                rationale=rationale if explanation is None else f"{rationale}. {explanation}",
                scope=classified.scope,
                proposed_by=Actor.ANALYST,
                depth=0,
            )
            lead = await tx.transition_lead(lead.id, LeadState.APPROVED, actor=Actor.ANALYST)

        self.dispatcher.start(lead.id)
        targets = ", ".join(str(eid) for eid in lead.subjects)
        self.echo(
            f"Created and approved {lead.id} ({lead.specialist} on {targets}).", style="green"
        )
        return True

    async def _lead_in_investigation(self, text: str) -> Lead | None:
        """The lead `text` names in this investigation, or `None` after echoing why not."""
        try:
            lead_id = _parse_id(text, IdKind.LEAD)
        except ValueError as error:
            self.echo(str(error), style="red")
            return None
        try:
            lead = await self.store.get_lead(lead_id)
        except UnknownIdError:
            self.echo(f"No lead {lead_id}.", style="red")
            return None
        if lead.investigation != self.investigation:
            self.echo(f"{lead_id} belongs to investigation {lead.investigation!r}.", style="red")
            return None
        return lead

    async def _cmd_jobs(self, args: list[str]) -> bool:
        if len(args) > 1:
            self.echo("Usage: /jobs [<lead-id>]", style="red")
            return True
        if args:
            lead = await self._lead_in_investigation(args[0])
            if lead is not None:
                self.echo(await job_detail(self.store, lead, self.dispatcher.progress))
            return True
        active_ids = self.dispatcher.active_leads()
        if not active_ids:
            self.echo("No jobs running.")
            return True
        leads: list[Lead] = []
        for lead_id in active_ids:
            try:
                lead = await self.store.get_lead(lead_id)
            except UnknownIdError:
                continue
            if lead.investigation == self.investigation:
                leads.append(lead)
        if not leads:
            self.echo("No jobs running.")
            return True

        entities = await self._load_entities(
            eid for lead in leads for eid in lead.subjects[:_SUBJECT_PREVIEW_LIMIT]
        )

        table = Table(show_edge=False)
        for col in ("ID", "State", "Specialist", "Subjects", "Started"):
            table.add_column(col, no_wrap=col != "Subjects")
        for lead in leads:
            status = "running" if lead.state is LeadState.RUNNING else "queued"
            started = (
                lead.started_at.strftime("%Y-%m-%d %H:%M:%S UTC")
                if lead.started_at is not None
                else "-"
            )
            table.add_row(
                Text(str(lead.id)),
                Text(status),
                Text(lead.specialist),
                Text(_redact(_format_subjects(lead.subjects, entities))),
                Text(started),
            )
        self.print(table)
        return True

    async def _cmd_cancel(self, args: list[str]) -> bool:
        if len(args) != 1:
            self.echo("Usage: /cancel <lead-id>", style="red")
            return True
        lead = await self._lead_in_investigation(args[0])
        if lead is None:
            return True
        lead_id = lead.id
        if lead_id not in self.dispatcher.active_leads():
            self.echo(f"Lead {lead_id} is not running (currently {lead.state.value}).")
            return True
        cancelled = await self.dispatcher.cancel(lead_id)
        if cancelled:
            async with self.store.write() as tx:
                await tx.append_audit(
                    self.investigation,
                    actor=Actor.ANALYST,
                    action="lead_cancelled",
                    subject=lead_id,
                    details={"returned_to": LeadState.APPROVED.value},
                )
            self.echo(f"Cancelled {lead_id} (returned to approved).", style="yellow")
        else:
            self.echo(f"Lead {lead_id} already finished.")
        return True

    async def _cmd_entity(self, args: list[str]) -> bool:
        if len(args) != 1:
            self.echo("Usage: /entity <entity-id>", style="red")
            return True
        try:
            entity_id = _parse_single_entity_id(args[0])
        except ValueError as error:
            self.echo(str(error), style="red")
            return True
        try:
            entity = await self.store.get_entity(entity_id)
        except UnknownIdError:
            self.echo(f"No entity {entity_id}.", style="red")
            return True

        # Load every piece of store data before printing so background output can't interleave.
        relations = await self.store.relations_of(entity.id)
        others: dict[VanteId, StoredEntity] = {}
        if relations:
            other_ids = {rel.target if rel.source == entity.id else rel.source for rel in relations}
            others = await self._load_entities(other_ids)
        evidence_list = await self.store.evidence_for(entity.id)

        self.echo(f"{entity.id} ({entity.type.value}): {entity.value}", style="bold")
        if entity.id != entity_id:
            self.echo(f"Merged: {entity_id} -> {entity.id}", style="yellow")
        if entity.attributes:
            self.echo("Attributes:", style="bold")
            for key, value in sorted(entity.attributes.items()):
                self.echo(f"  {key}: {value}")
        for snapshot in filter(lambda s: s.names, entity.snapshots):
            self.echo(
                f"Observed by {snapshot.adapter} at {format_timestamp(snapshot.observed_at)} "
                f"({snapshot.evidence}): {', '.join(snapshot.names)}"
            )

        if relations:
            rel_table = Table(title="Relations", show_edge=False)
            for col in ("Dir", "Relation", "Entity", "Evidence"):
                rel_table.add_column(col, no_wrap=col in ("Dir", "Relation"))
            for rel in relations:
                outgoing = rel.source == entity.id
                other_id = rel.target if outgoing else rel.source
                other = others.get(other_id)
                other_label = (
                    f"{other.id} ({other.type.value}: {other.value})"
                    if other is not None
                    else str(other_id)
                )
                rel_table.add_row(
                    Text("->" if outgoing else "<-"),
                    Text(rel.type.value),
                    Text(_redact(other_label)),
                    Text(", ".join(str(v) for v in rel.evidence)),
                )
            self.print(rel_table)
        else:
            self.echo("Relations: none")

        if evidence_list:
            ev_table = Table(title="Evidence", show_edge=False)
            for col in ("ID", "Recorded", "Kind", "Details"):
                ev_table.add_column(col, no_wrap=col in ("ID", "Recorded", "Kind"))
            for ev in evidence_list:
                ev_table.add_row(
                    Text(str(ev.id)),
                    Text(format_timestamp(ev.recorded_at)),
                    Text(ev.kind.value),
                    Text(_redact(_format_evidence_summary(ev))),
                )
            self.print(ev_table)
        else:
            self.echo("Evidence: none")
        return True

    async def _cmd_seed(self, args: list[str]) -> bool:
        if not args:
            self.echo("Usage: /seed <type:value> or /seed <entity-id>", style="red")
            return True
        # One seed per command, so a soft value such as `person:Jane Doe` needs no quotes.
        text = " ".join(args)
        try:
            target = parse_seed(text)
            # New seeds propose under the session's policy, like every other proposal now
            # (ADR-0027); the blackboard's config keeps the investigation scope (ADR-0031).
            board = replace(
                Blackboard.from_config(
                    self.config, await self.dispatcher.current_capabilities(self.investigation)
                ),
                policy=self.policy,
            )
            async with self.store.write() as tx:
                result = await add_seeds(tx, self.investigation, [(text, target)], board)
        except ProjectError as error:
            self.echo(str(error), style="red")
            return True
        for entity in result.repeated:
            self.echo(
                f"{entity.id} ({entity.type.value}: {entity.value}) is already a seed of "
                f"{self.investigation}; nothing added.",
                style="yellow",
            )
        for entity in result.added:
            self.echo(f"Seeded {entity.id} ({entity.type.value}: {entity.value}).", style="green")
        self._show_proposals(result.proposals)
        for lead in result.proposals:
            if lead.state is LeadState.APPROVED:
                self.dispatcher.start(lead.id)
        return True

    async def _cmd_claims(self, args: list[str]) -> bool:
        if len(args) > 1:
            self.echo(f"Usage: {_CLAIMS_USAGE}", style="red")
            return True
        raw = args[0].lower() if args else ClaimStatus.PROPOSED.value
        lead = None
        if _looks_like_id(raw):
            if not raw.startswith("l"):
                return await self._show_claim(raw)
            try:
                lead = _parse_id(raw, IdKind.LEAD)
            except ValueError as error:
                self.echo(str(error), style="red")
                return True
            raw = "all"
        if raw != "all" and raw not in ClaimStatus:
            self.echo(
                f"Unknown claim filter {args[0]!r}; use all, confirmed, rejected or a claim ID "
                "such as c7, or a lead ID such as l12",
                style="red",
            )
            return True
        status = None if raw == "all" else ClaimStatus(raw)
        # Load every piece of store data before printing so background output can't interleave.
        every_claim = {claim.id: claim for claim in await self.store.claims()}
        shown = [claim for claim in every_claim.values() if status in (None, claim.status)]
        if lead is not None:
            shown = [claim for claim in shown if claim.originating_lead == lead]
            if not shown:
                self.echo(f"No claims from lead {lead}.")
                return True
        if not shown:
            label = "" if status is None else f"{status.value} "
            self.echo(f"No {label}claims in this project.")
            return True
        entities = await self._load_entities(
            endpoint
            for claim in shown
            for endpoint in endpoints(claim)
            if endpoint.kind is IdKind.ENTITY
        )

        table = Table(show_edge=False)
        for col in ("ID", "Status", "Origin", "Confidence", "Assertion", "Note"):
            table.add_column(col, no_wrap=col in ("ID", "Status", "Confidence"))
        for claim in shown:
            rejected = rejected_endpoints(claim, every_claim)
            table.add_row(
                Text(str(claim.id)),
                Text(claim.status.value),
                Text(_redact(origin(claim))),
                Text(f"{claim.confidence:.2f}"),
                Text(_redact(assertion(claim, every_claim, entities))),
                Text(blocked_reason(rejected) if rejected else "", style="yellow"),
            )
        self.print(table)
        return True

    async def _cmd_confirm(self, args: list[str]) -> bool:
        if len(args) != 1:
            self.echo("Usage: /confirm <claim-id> (one claim at a time)", style="red")
            return True
        parsed = self._claim_id(args[0])
        if parsed is None:
            return True
        every_claim = {claim.id: claim for claim in await self.store.claims()}
        claim = self._proposed_claim(parsed, every_claim)
        if claim is None:
            return True
        rejected = rejected_endpoints(claim, every_claim)
        if rejected:
            self.echo(f"{claim.id} is {blocked_reason(rejected)}.", style="red")
            return True
        merge: MergePreview | None = None
        if claim.asserts.type is RelationType.SAME_AS:
            merge = await self._approved_merge(claim)
            if merge is None:
                return True
        try:
            async with self.store.write() as tx:
                # The store refuses the merge unless the store still matches the preview.
                confirmed = await tx.confirm_claim(
                    claim.id, investigation=self.investigation, merge=merge
                )
        except StoreError as error:
            again = f"; run /confirm {claim.id} to review it again" if merge else ""
            self.echo(f"{claim.id}: {error}{again}", style="red")
            return True
        if merge is not None:
            self.echo(
                f"Confirmed {confirmed.id} in {self.investigation}: {merge_outcome(merge)}. "
                "Confirming adds no seed and starts no work.",
                style="green",
            )
            return True
        summary = await self._assertion(confirmed, every_claim)
        self.echo(
            f"Confirmed {confirmed.id} ({summary}) in {self.investigation}: "
            f"{fact_label(confirmed)}. Confirming adds no seed and starts no work.",
            style="green",
        )
        return True

    async def _approved_merge(self, claim: Claim) -> MergePreview | None:
        """Preview the merge a same_as claim makes and ask for a second, explicit yes.

        Returns the approved preview, or `None` after saying why nothing was written.
        """
        try:
            preview = await self.store.merge_preview(claim.id)
        except StoreError as error:
            self.echo(f"{claim.id}: {error}", style="red")
            return None
        for line in merge_preview_lines(claim, preview):
            self.echo(_redact(line), style="yellow")
        if not await self._ask(
            _redact(merge_question(claim, preview)), default=False, drop_typeahead=True
        ):
            self.echo(f"Merge cancelled; {claim.id} stays proposed and nothing changed.")
            return None
        return preview

    async def _cmd_reject(self, args: list[str]) -> bool:
        if not args:
            self.echo("Usage: /reject <ids> [reason]", style="red")
            return True
        tokens = []
        reason = None
        for match in re.finditer(r"\S+", args[0]):
            word = match.group()
            if tokens and word == "--":
                reason = args[0][match.end() :].lstrip() or None
                break
            if tokens and not _is_id_token(word):
                reason = args[0][match.start() :]
                break
            tokens.append(word)
        try:
            ids = _parse_ids(tokens, IdKind.CLAIM)
        except ValueError as error:
            self.echo(str(error), style="red")
            return True

        every_claim = {claim.id: claim for claim in await self.store.claims()}
        proposed = [cid for cid in ids if self._proposed_claim(cid, every_claim) is not None]
        if not proposed:
            return True
        try:
            async with self.store.write() as tx:
                for claim_id in proposed:
                    every_claim[claim_id] = await tx.reject_claim(
                        claim_id, investigation=self.investigation, reason=reason
                    )
        except StoreError as error:
            self.echo(f"Could not reject claims: {error}", style="red")
            return True
        rejected = set(proposed)
        for claim_id in proposed:
            claim = every_claim[claim_id]
            summary = await self._assertion(claim, every_claim)
            self.echo(f"Rejected {claim.id} ({summary}).")
        for dependent in every_claim.values():
            blocked = rejected_endpoints(dependent, every_claim)
            if rejected.intersection(blocked):
                self.echo(f"{dependent.id} is now {blocked_reason(blocked)}.", style="yellow")
        return True

    def _proposed_claim(
        self, parsed: VanteId, every_claim: Mapping[VanteId, Claim]
    ) -> Claim | None:
        claim = every_claim.get(parsed)
        if claim is None:
            self.echo(f"No claim {parsed}. Use /claims to list proposed claims.", style="red")
            return None
        if claim.status is not ClaimStatus.PROPOSED:
            self.echo(
                f"{claim.id} was already {claim.status.value}; a decision can't be changed.",
                style="red",
            )
            return None
        return claim

    async def _assertion(self, claim: Claim, every_claim: Mapping[VanteId, Claim]) -> str:
        entities = await self._load_entities(
            endpoint for endpoint in endpoints(claim) if endpoint.kind is IdKind.ENTITY
        )
        return assertion(claim, every_claim, entities)

    def _claim_id(self, text: str) -> VanteId | None:
        try:
            return _parse_id(text, IdKind.CLAIM)
        except ValueError as error:
            self.echo(str(error), style="red")
            return None

    async def _show_claim(self, text: str) -> bool:
        parsed = self._claim_id(text)
        if parsed is None:
            return True
        # Load every piece of store data before printing so background output can't interleave.
        every_claim = {claim.id: claim for claim in await self.store.claims()}
        claim = every_claim.get(parsed)
        if claim is None:
            self.echo(f"No claim {parsed}. Use /claims all to list claims.", style="red")
            return True
        audit = await self.store.claim_decision(claim.id)
        evidence_list = [await self.store.get_evidence(ev) for ev in claim.evidence]
        entities = await self._load_entities(
            endpoint for endpoint in endpoints(claim) if endpoint.kind is IdKind.ENTITY
        )

        kind = "relation" if endpoints(claim) else "entity"
        summary = assertion(claim, every_claim, entities)
        self.echo(f"{claim.id} ({kind}, {claim.status.value}): {summary}", style="bold")
        claim_origin = origin(claim)
        if claim.originating_investigation is None:
            claim_origin = f"{UNKNOWN_ORIGIN} (proposed before vante recorded origins)"
        if claim.originating_lead is not None:
            claim_origin += f" · lead {claim.originating_lead}"
        self.echo(f"Origin: {claim_origin}")
        self.echo(f"Confidence: {claim.confidence:.2f}")
        self.echo(f"Rationale: {claim.rationale}")

        ev_table = Table(title="Evidence", show_edge=False)
        for col in ("ID", "Investigation", "Kind", "Source"):
            ev_table.add_column(col, no_wrap=col in ("ID", "Kind"))
        for ev in evidence_list:
            ev_table.add_row(
                Text(str(ev.id)),
                Text(_redact(ev.record.investigation)),
                Text(ev.kind.value),
                Text(_redact(_format_evidence_summary(ev))),
            )
        self.print(ev_table)

        if endpoints(claim):
            ends = Table(title="Endpoints", show_edge=False)
            for col in ("End", "Refers to", "State"):
                ends.add_column(col)
            for end, endpoint in zip(("source", "target"), endpoints(claim), strict=True):
                ends.add_row(
                    Text(end),
                    Text(_redact(endpoint_label(endpoint, every_claim, entities))),
                    Text(endpoint_state(endpoint, every_claim, entities)),
                )
            self.print(ends)
            rejected = rejected_endpoints(claim, every_claim)
            if rejected:
                self.echo(blocked_reason(rejected).capitalize() + ".", style="yellow")
        self.echo(f"Decision: {decision(claim, audit)}")
        return True

    async def _cmd_status(self, args: list[str]) -> bool:
        if args:
            self.echo("Usage: /status", style="red")
            return True
        inv = await self.store.get_investigation(self.investigation)
        seeds = await self.store.seeds(self.investigation)
        leads = await self.store.list_leads(self.investigation)
        entities = await self.store.list_entities(investigation=self.investigation)

        self.echo(f"Investigation: {inv.name}", style="bold")
        if inv.purpose:
            self.echo(f"Purpose: {inv.purpose}")
        policy_note = (
            f"this session (config: {self.config.auto_approve.value})"
            if self.policy is not self.config.auto_approve
            else "from config"
        )
        self.echo(f"Auto-approve policy: {self.policy.value} ({policy_note})")
        self.echo(f"Investigation scope: {self._investigation_scope()}")
        self._show_endpoints()
        self.echo(f"Entities: {len(entities)} ({len(seeds)} seeds)")
        self._show_brief(inv, seeds)
        self._show_specialists()
        self._show_lead_counts(leads)
        self.echo(_usage_line(totals(await self.store.list_usage(self.investigation))))
        self.echo(_claims_line(await self.store.count_claims(ClaimStatus.PROPOSED)))
        active = self.dispatcher.active_leads()
        if active:
            ids = ", ".join(str(lid) for lid in active)
            self.echo(f"Active jobs: {len(active)} ({ids})")
        else:
            self.echo("Active jobs: none")
        return True

    async def _cmd_usage(self, args: list[str]) -> bool:
        if len(args) > 1:
            self.echo("Usage: /usage [models|adapters|<lead-id>]", style="red")
            return True
        if args and args[0].lower() == "adapters":
            await self._show_adapter_usage()
            return True
        if args and args[0].lower() != "models":
            lead = await self._lead_in_investigation(args[0])
            if lead is None:
                return True
            records = await self.store.list_usage(self.investigation, lead=lead.id)
            if not records:
                self.echo(f"No LLM usage recorded for {lead.id}.")
                return True
            self.echo(f"Usage for {lead.id} · {lead.specialist}", style="bold")
            rows = [([role], sums) for role, sums in by_role(records)]
            self._print_usage(["Role"], rows, totals(records))
            return True
        records = await self.store.list_usage(self.investigation)
        if not records:
            self.echo("No LLM usage recorded for this investigation.")
            return True
        if args:
            models = [
                ([key.endpoint, key.model, key.reported_model], sums)
                for key, sums in by_model(records)
            ]
            self._print_usage(["Endpoint", "Model", "Reported model"], models, totals(records))
            return True
        rows = [([role], sums) for role, sums in by_role(records)]
        self._print_usage(["Role"], rows, totals(records))
        return True

    async def _show_adapter_usage(self) -> None:
        """Runs, subjects, failed and rate-limited subjects per adapter in this investigation."""
        evidence = await self.store.list_evidence(
            investigation=self.investigation, kind=EvidenceKind.ADAPTER_RUN
        )
        runs = [e.record for e in evidence if isinstance(e.record, AdapterRun)]
        if not runs:
            self.echo("No adapter runs recorded for this investigation.")
            return
        table = Table(show_edge=False)
        table.add_column("Adapter")
        for column in ("Runs", "Subjects", "Failed", "Rate limited"):
            table.add_column(column, justify="right")
        usage_by_adapter = by_adapter(runs)
        for name, usage in usage_by_adapter:
            counts = (
                f"{usage.runs:,}",
                usage.subjects_label,
                f"{len(usage.failed):,}",
                f"{len(usage.rate_limited):,}",
            )
            table.add_row(Text(_redact(name)), *(Text(count) for count in counts))
        self.print(table)
        self.echo(
            "Failed and rate limited count subjects an adapter reported so at least once. "
            "Runs that failed as a whole stored nothing and aren't counted.",
            style="dim",
        )
        if any(usage.subjects_unknown for _, usage in usage_by_adapter):
            self.echo(PARTIAL_SUBJECTS_NOTE, style="dim")

    def _print_usage(
        self, labels: list[str], rows: list[tuple[list[str], UsageTotals]], total: UsageTotals
    ) -> None:
        """A table of calls and tokens with one row per group and a total row."""
        table = Table(show_edge=False)
        for label in labels:
            table.add_column(label)
        for column in ("Calls", "Input", "Output", "Total"):
            table.add_column(column, justify="right")

        def cells(sums: UsageTotals) -> list[Text]:
            counts = (sums.input, sums.output, sums.total)
            return [Text(f"{sums.calls:,}"), *(Text(str(count)) for count in counts)]

        for names, sums in rows:
            table.add_row(*(Text(_redact(name)) for name in names), *cells(sums))
        table.add_section()
        padding = [Text("")] * (len(labels) - 1)
        table.add_row(Text("Total", style="bold"), *padding, *cells(total))
        self.print(table)
        if total.partial:
            self.echo(PARTIAL_NOTE, style="dim")

    async def _cmd_find(self, args: list[str]) -> bool:
        """Search the transcript until Esc; a question from a background job ends the search."""
        async with self._input():
            await self._panel.find(args[0] if args else "")
        return True

    async def _cmd_help(self, args: list[str]) -> bool:
        if args:
            self.echo("Usage: /help", style="red")
            return True
        table = Table(show_edge=False)
        table.add_column("Command", no_wrap=True)
        table.add_column("Description")
        for _name, usage, summary in _COMMAND_HELP:
            table.add_row(Text(usage), Text(summary))
        self.print(table)
        return True

    async def _cmd_quit(self, args: list[str]) -> bool:
        if args:
            self.echo("Usage: /quit", style="red")
            return True
        return not await self._confirm_quit()

    async def confirm_pull(self, name: str, size: int | None) -> bool:
        detail = "size unknown" if size is None else f"≈{format_size(size)}"
        return await self._ask(
            f"{name}'s image isn't pulled ({detail}). Pull it now? [Y/n] ", default=True
        )

    async def confirm_provider(self, use: ProviderUse) -> bool:
        """Show where `use` would send data and ask for the analyst's affirmative approval."""
        for line in describe_use(use):
            self._notice_now(line, style="yellow")
        return await self._ask(
            f"Approve {use.alias} for this project? [y/N] ", default=False, drop_typeahead=True
        )

    @asynccontextmanager
    async def _question(self) -> AsyncGenerator[None]:
        """Hold the bottom panel for a question, pausing the input if it is being read."""
        self._questions += 1
        try:
            # Once is enough: a second pause would answer the first question.
            if self._questions == 1:
                self._panel.pause()
            async with self._terminal:
                yield
        finally:
            self._questions -= 1

    @asynccontextmanager
    async def _input(self) -> AsyncGenerator[None]:
        """Hold the bottom panel for the input once no question waits for it.

        A question that arrives while another one shows has no input to pause, so the input
        would otherwise keep it waiting until the analyst's next line.
        """
        while True:
            async with self._terminal:
                if not self._questions:
                    yield
                    return
            # A cancelled question may still have to leave.
            await asyncio.sleep(0)

    async def _ask(self, question: str, *, default: bool, drop_typeahead: bool = False) -> bool:
        """Ask a yes/no question once any streamed reply has finished; Ctrl-D answers no."""
        await self._stream_done.wait()
        async with self._question():
            try:
                return await self._panel.ask(
                    question, default=default, drop_typeahead=drop_typeahead
                )
            except EOFError:
                return False

    async def _confirm_quit(self) -> bool:
        """Ask before cancelling running jobs on exit. Returns `True` when exit is confirmed."""
        active = self.dispatcher.active_leads()
        if not active:
            return True
        ids = ", ".join(str(lid) for lid in active)
        noun = "1 job is" if len(active) == 1 else f"{len(active)} jobs are"
        self._notice_now(
            f"{noun} still running ({ids}). Cancel and return leads to approved?",
            style="yellow",
        )
        try:
            async with self._question():
                if await self._panel.ask("Cancel running jobs and quit? [y/N] ", default=False):
                    return True
        except EOFError:
            # Ctrl-D at the question confirms, so Ctrl-D twice quits.
            return True
        self._notice_now("Staying in session.")
        return False

    async def _load_entities(self, entity_ids: Iterable[VanteId]) -> dict[VanteId, StoredEntity]:
        loaded: dict[VanteId, StoredEntity] = {}
        for eid in entity_ids:
            if eid not in loaded:
                with suppress(UnknownIdError):
                    loaded[eid] = await self.store.get_entity(eid)
        return loaded

    async def session_summary(self) -> Text:
        """The redacted line printed on the normal screen once the session has ended."""
        leads = await self.store.list_leads(self.investigation, state=LeadState.PROPOSED)
        claims = await self.store.count_claims(ClaimStatus.PROPOSED)

        def awaiting(count: int, noun: str) -> tuple[str, str]:
            return _count(count, f"proposed {noun}"), "yellow" if count else ""

        return Text.assemble(
            _redact(self.investigation),
            f" · {self._panel.tokens:,} session tokens · ",
            awaiting(len(leads), "lead"),
            " · ",
            awaiting(claims, "claim"),
            " in the project",
        )

    async def _refresh_panel(self) -> None:
        """Refresh the footer counts and the completion snapshot."""
        leads = await self.store.list_leads(self.investigation)
        self._panel.update_proposed(sum(lead.state is LeadState.PROPOSED for lead in leads))
        if self._completer is None:
            return
        entities = await self.store.list_entities()
        active = tuple(str(lid) for lid in self.dispatcher.active_leads())
        specialists = tuple(c.specialist.name for c in self.capabilities if c.enabled)
        self._completer.snapshot = CompletionSnapshot(
            entity_ids=tuple((str(e.id), _redact(f"{e.type.value}: {e.value}")) for e in entities),
            lead_ids=tuple(
                (str(lead.id), _redact(f"{lead.state.value} · {lead.specialist}")) for lead in leads
            ),
            claim_ids=tuple((str(c.id), c.status.value) for c in await self.store.claims()),
            active_lead_ids=active,
            specialists=specialists,
        )

    async def run(self) -> None:
        """Read and handle analyst input in the bottom panel until `/quit` or EOF."""
        self._running = True
        turns = asyncio.create_task(self._turn_loop())
        try:
            await self.dispatcher.dispatch_approved(self.investigation)
            self._dispatched = True
            while True:
                try:
                    await self._refresh_panel()
                except Exception as error:
                    self._notice_now(f"error: {error}", style="red")
                try:
                    async with self._input():
                        line = await self._panel.read()
                except EOFError:
                    if await self._confirm_quit():
                        break
                    continue
                if line is None:
                    continue
                # A search leaves no entry, so the next one doesn't find it.
                if line.strip().startswith("/") and line.split()[0].lower() != "/find":
                    # The panel erases the input, so keep the analyst's line in the transcript.
                    self.transcript.analyst_message(Text(_redact(line.strip())))
                try:
                    should_continue = await self.handle_line(line)
                except Exception as error:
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


def _alias(model: str) -> str | None:
    try:
        return parse_model_reference(model)[0]
    except ValueError:
        return None


def _stopped_saving(path: Path, error: OSError) -> str:
    return f"Stopped saving the transcript to {path}: {error.strerror or error}"


def _format_evidence_summary(evidence: Evidence) -> str:
    record = evidence.record
    if isinstance(record, AnalystInput):
        return record.description
    return f"{record.adapter} {record.adapter_version} (exit {record.exit_status}, {record.egress})"


def _format_subjects(
    subjects: tuple[VanteId, ...],
    entities: Mapping[VanteId, StoredEntity],
) -> str:
    """Format a lead's subject set as its count plus the first few entities."""
    preview_items: list[str] = []
    for eid in subjects[:_SUBJECT_PREVIEW_LIMIT]:
        entity = entities.get(eid)
        if entity is not None:
            preview_items.append(f"{eid} ({entity.value})")
        else:
            preview_items.append(str(eid))
    preview = ", ".join(preview_items)
    extra = len(subjects) - len(preview_items)
    if extra > 0:
        preview = f"{preview}, +{extra} more"
    return f"{len(subjects)}: {preview}"


async def run_session(
    project: Path,
    investigation: str | None = None,
    *,
    cwd: Path | None = None,
    registry: Registry | None = None,
    containers: ContainerCli | None = None,
    specialists: Mapping[str, Specialist] | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    network: httpcore.AsyncNetworkBackend | None = None,
    llm_network: httpcore2.NetworkBackend | None = None,
    driver: SessionDriver | None = None,
    on_chat: ChatHandler | None = None,
    on_lead_finished: LeadFinishedHandler | None = None,
    on_open: SessionOpenedHandler | None = None,
    unattended: bool = False,
) -> None:
    """Open an interactive session for `investigation` inside `project`.

    Holds the project lock (recovering any leads left `running`), resolves `investigation`
    if omitted, opens the store and checkpointer, starts the `LeadDispatcher`, and runs
    the bottom panel until exit. On exit, active jobs are cancelled (containers
    killed, leads returned to `approved`), the session summary prints on the normal
    screen, the databases close, the WAL is checkpointed, and the lock is released.

    `on_open` gets the session once it is built, before it starts. A `driver` that acts as
    the analyst without a terminal, such as the north-star eval's, reads its state there.
    Unattended sessions cannot grant new provider approvals.
    """
    project = project.resolve()

    async with project_lock(project) as lock:
        resolved_inv = await choose_investigation(
            project,
            project if cwd is None else cwd,
            investigation,
            usage_hint="pass its name to `vante open <name>`",
        )
        inv_dir = project / INVESTIGATIONS_DIR / resolved_inv
        async with (
            await Store.open(project) as store,
            open_checkpointer(project) as checkpointer,
        ):
            config = load_config(project_dir=project, investigation_dir=inv_dir)
            sync_redactor(config)

            reg = bundled_registry() if registry is None else registry
            cli = DockerCli(config.container.cli) if containers is None else containers

            def source(key: str) -> str | None:
                return setting_source(key, project_dir=project, investigation_dir=inv_dir)

            caps = await specialist_capabilities(
                config,
                reg,
                cli,
                specialists=specialists,
                source=source,
            )

            inv_dir.mkdir(parents=True, exist_ok=True)
            completer = VanteCompleter()
            history = RedactingFileHistory(str(inv_dir / HISTORY_NAME))
            session_ref: list[Session] = []

            def stop_saving(error: OSError) -> None:
                # Only the view: the file is what failed.
                panel.transcript.notice(_line(_stopped_saving(saved.path, error), "yellow"))

            saved = SavedTranscript(inv_dir / SAVED_TRANSCRIPT_NAME, on_error=stop_saving)

            def current_policy() -> AutoApprovePolicy:
                return session_ref[0].policy if session_ref else config.auto_approve

            async def handle_finish(finished: FinishedLead) -> None:
                if session_ref:
                    await session_ref[0].handle_lead_finished(finished)

            def handle_error(lead_id: VanteId, error: BaseException) -> None:
                if session_ref:
                    session_ref[0].handle_lead_error(lead_id, error)

            async def confirm_pull(name: str) -> bool:
                return await session_ref[0].confirm_pull(name, download_size(reg.images[name]))

            def update_capabilities(current: tuple[SpecialistCapabilities, ...]) -> None:
                session_ref[0].capabilities = current

            async def confirm_provider(use: ProviderUse) -> bool:
                return await session_ref[0].confirm_provider(use)

            # One gate for the session: chat, report turns and every lead's specialist.
            gate = ProviderGate(
                project,
                trusted=trusted_providers(config),
                ask=None if unattended else confirm_provider,
            )
            lead_use = provider_use(config, ModelRole.LEAD, purpose=LEAD_AGENT, source=source)

            dispatcher = LeadDispatcher(
                on_capabilities=update_capabilities,
                confirm_pull=confirm_pull,
                project=project,
                store=store,
                checkpointer=checkpointer,
                config=config,
                registry=reg,
                containers=cli,
                specialists=specialists,
                auto_approve=current_policy,
                setting_source=source,
                transport=transport,
                network=network,
                llm_network=llm_network,
                provider_gate=gate,
                on_finish=handle_finish,
                on_error=handle_error,
            )

            panel = SessionApp(
                progress=dispatcher.progress,
                history=history,
                completer=completer,
                model=_redact(config.models.lead or "no lead model"),
                investigation=_redact(resolved_inv),
                policy=current_policy,
                interrupt=lambda: session_ref[0].interrupt(),
                status=lambda: session_ref[0].status(),
                queued=lambda: session_ref[0].queued(),
            )
            session = Session(
                project=project,
                investigation=resolved_inv,
                config=config,
                store=store,
                checkpointer=checkpointer,
                dispatcher=dispatcher,
                provider_gate=gate,
                lead_use=lead_use,
                llm_network=llm_network,
                capabilities=caps,
                models=models_in_use(
                    config,
                    {
                        cap.specialist.name: cap.specialist.model
                        for cap in caps
                        if cap.enabled and cap.specialist.model is not None
                    },
                ),
                transcript=Transcripts(panel.transcript, saved),
                panel=panel,
                completer=completer,
                on_chat=on_chat,
                on_lead_finished=on_lead_finished,
            )
            session_ref.append(session)
            if on_open is not None:
                on_open(session)

            started = False

            async def start() -> None:
                nonlocal started
                started = True
                with observe_tokens(panel.add_tokens), observe_thinking(session.thinking):
                    await session.show_start_summary(lock)
                    await session.run()

            async def print_summary() -> None:
                # Textual has left the alternate screen by now, so this lands on the normal one.
                if started:
                    console = Console(highlight=False, soft_wrap=True)
                    console.print(await session.session_summary())
                    if saved.error is None:
                        console.print(_line(f"Transcript saved to {saved.path}", None))
                    else:
                        console.print(_line(_stopped_saving(saved.path, saved.error), "yellow"))

            try:
                await (driver or run_app)(panel, start)
            except BaseException:
                # The session's own error matters more than a summary that fails or is cancelled.
                with suppress(BaseException):
                    await print_summary()
                raise
            await print_summary()
