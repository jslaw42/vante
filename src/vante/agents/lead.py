"""The lead agent: chat turns, report turns and the rolling brief (ADR-0005, ADR-0006, ADR-0022).

Each investigation has one LangGraph thread (`inv-<name>`) in `checkpoints.db`. Every call
sends a freshly built system prompt (role, purpose, brief, enabled specialists with their
effective allowlist for proposing, and the lead backlog's counts) plus the most recent
messages (40 by default); older messages stay in the checkpoint, and the brief in `vante.db`
is the long-term memory.

The lead agent has only read-only `AgentTools` graph queries and `propose_lead`, plus
`propose_entity` and `propose_relation` in chat turns (`vante.agents.claims`): it never runs
adapters, approves, dismisses or cancels leads, or decides claims. Every LLM call (chat turns,
report turns and regenerating the brief) uses the `lead` model role and records usage with
`lead` empty.

A reply with an invalid tool call runs none of its calls; the model gets the errors and one
corrective turn, and a second invalid reply in a row fails the turn with `LeadAgentError`.
"""

import inspect
import json
from collections import Counter
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Annotated, Any, cast

import httpcore2
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool, StructuredTool, ToolException
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.errors import GraphRecursionError
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.prebuilt import ToolNode
from langgraph.types import StateSnapshot
from pydantic import BaseModel, ConfigDict, Field

from vante.agent_tools import OPEN_LEAD_STATES, AgentTools
from vante.agents._runtime import (
    OnText,
    ask_model,
    context_limit_advice,
    deliver_text,
    finish_shielded,
    has_dangling_tool_calls,
    is_context_limit_error,
    message_text,
    record_llm_usage,
    state_messages,
)
from vante.agents._tool_calls import check_tool_calls, corrective_update
from vante.agents.claims import ClaimProposals
from vante.agents.langchain_tools import langchain_tools
from vante.agents.untrusted import UNTRUSTED_RULE, untrusted, untrusted_result
from vante.blackboard import propose_lead as blackboard_propose_lead
from vante.blackboard import scope_refusal
from vante.config import Config, ModelRole, model_endpoint
from vante.errors import VanteError
from vante.lead_scope import classify_lead
from vante.llm import chat_model
from vante.redaction import process_redactor, sync_redactor
from vante.schema import IdKind, InvalidVanteIdError, VanteId, parse_id
from vante.specialists import SpecialistCapabilities
from vante.store import (
    Actor,
    Claim,
    Investigation,
    Lead,
    LeadState,
    Store,
    StoredEntity,
    StoreError,
    UnknownIdError,
)
from vante.store.models import CLAIM_CONFIRMED, CLAIM_REJECTED

DEFAULT_MAX_MESSAGES = 40
"""Default number of recent thread messages sent to the lead agent per call (ADR-0005)."""

BRIEF_UPDATED_ACTION = "brief_updated"
"""Audit action recorded when a report turn updates `investigations.brief`."""

_DEFAULT_RECURSION_LIMIT = 50
_BRIEF_ENTITY_LIMIT = 50
_BRIEF_OPEN_LEAD_LIMIT = 50
# Keep this prefix stable to recognize report deliveries in existing checkpoints.
_REPORT_HEADER = (
    "Specialist report turn: the following finished leads have not been delivered yet.\n"
    "Review their reports, inspect the knowledge base with your graph tools if helpful, "
    "propose any worthwhile follow-up leads with `propose_lead`, and write a short summary "
    "for the analyst of what changed.\n\n"
)

type OnReport = Callable[[ReportTurnResult], Awaitable[None] | None]


class LeadAgentError(VanteError):
    """A lead-agent turn could not complete cleanly."""


@dataclass(frozen=True, kw_only=True)
class ReportTurnResult:
    """The result of a completed report turn."""

    summary: str
    """Short summary of what changed, written for the analyst."""
    brief: str
    """The regenerated rolling brief saved to `investigations.brief`."""
    delivered_leads: tuple[VanteId, ...]
    """IDs of done or failed leads whose reports were delivered and marked `reported_at`."""
    proposed_leads: tuple[Lead, ...] = ()
    """Leads the lead agent proposed during this report turn."""


@dataclass(frozen=True, kw_only=True)
class ChatTurnResult:
    """The result of one completed chat turn."""

    reply: str
    """The lead agent's reply to the analyst."""
    delivered_report: ReportTurnResult | None = None
    """Pending reports delivered before answering, or `None` if there were none."""
    proposed_leads: tuple[Lead, ...] = ()
    """Leads the lead agent proposed while answering the analyst."""
    proposed_claims: tuple[Claim, ...] = ()
    """Claims the lead agent proposed or got back from a retry while answering, as stored."""


@dataclass(frozen=True, kw_only=True)
class TurnSetup:
    """What every chat and report turn of an investigation's lead agent runs with."""

    store: Store
    investigation: str
    capabilities: Sequence[SpecialistCapabilities]
    config: Config
    checkpointer: BaseCheckpointSaver[Any]
    max_messages: int = DEFAULT_MAX_MESSAGES
    llm_network: httpcore2.NetworkBackend | None = None

    def __post_init__(self) -> None:
        if self.max_messages < 1:
            raise ValueError(f"max_messages must be at least 1, got {self.max_messages}")


@dataclass(frozen=True, kw_only=True)
class TurnCallbacks:
    """What a turn tells its caller while it runs. A report turn streams no text and proposes
    no claims, so it only calls `on_reporting` and `on_report`."""

    on_text: OnText | None = None
    """Hears the reply's text as it streams."""
    on_response_end: Callable[[], None] | None = None
    """Called after each model reply that showed text."""
    on_reporting: Callable[[tuple[VanteId, ...]], None] | None = None
    """Hears which leads a report turn is about to deliver."""
    on_report: OnReport | None = None
    """Hears a report turn's result once it is committed."""
    on_claim: Callable[[Claim], None] | None = None
    """Hears of each new claim as soon as its proposal commits, even if the turn fails or is
    interrupted later."""


_NO_CALLBACKS = TurnCallbacks()


@dataclass
class _LeadState:
    messages: Annotated[list[BaseMessage], add_messages]
    mode: str = "chat"
    decision_cursor: int = 0
    generated_brief: str | None = None
    corrections: int = 0
    """Invalid replies in a row this turn; one corrective turn is allowed."""
    tool_call_error: str | None = None


def investigation_thread_id(investigation: str) -> str:
    """The LangGraph checkpoint thread ID for an investigation's lead agent (`inv-<name>`)."""
    return f"inv-{investigation}"


def initial_brief(investigation: Investigation, seeds: Sequence[StoredEntity]) -> str:
    """Deterministic brief built from purpose and seeds when `investigation.brief` is empty."""
    purpose = investigation.purpose.strip() or "(none set)"
    lines = [
        f"Investigation: {investigation.name}",
        f"Purpose: {purpose}",
        "Seeds:",
    ]
    if seeds:
        for seed in seeds:
            lines.append(f"- {seed.id} ({seed.type.value}: {seed.value})")
    else:
        lines.append("- (none)")
    return "\n".join(lines)


async def report_turn(
    setup: TurnSetup, callbacks: TurnCallbacks = _NO_CALLBACKS
) -> ReportTurnResult | None:
    """Deliver every unreported done or failed lead of the investigation, regenerate the brief,
    and commit the brief, its audit entry and `reported_at` in one `vante.db` transaction.

    Returns `None` without calling the LLM if no leads have pending reports.
    """
    store, investigation = setup.store, setup.investigation
    sync_redactor(setup.config)
    await store.get_investigation(investigation)
    unreported = await _unreported_leads(store, investigation)
    if not unreported:
        return None
    if callbacks.on_reporting is not None:
        callbacks.on_reporting(tuple(lead.id for lead in unreported))

    turn = _Turn(setup, to_report=unreported)
    final_state = await turn.run(_format_report_delivery(unreported))
    summary = _final_reply_text(final_state)
    generated = final_state.get("generated_brief")
    if not isinstance(generated, str) or not generated.strip():
        raise LeadAgentError("report turn finished without regenerating the brief")
    new_brief = process_redactor().redact_text(generated.strip())

    # Cancellation may stop the model, but once delivery starts the commit
    # and its notification must both finish before the session closes.
    async def commit_and_notify() -> ReportTurnResult:
        async with store.write() as tx:
            updated_inv = await tx.set_brief(investigation, new_brief)
            await tx.append_audit(
                investigation,
                actor=Actor.LEAD_AGENT,
                action=BRIEF_UPDATED_ACTION,
                details={"leads": [str(lead.id) for lead in unreported]},
            )
            for lead in unreported:
                await tx.mark_lead_reported(lead.id, finished_at=lead.finished_at)

        stored_brief = updated_inv.brief if updated_inv.brief is not None else new_brief
        result = ReportTurnResult(
            summary=summary,
            brief=stored_brief,
            delivered_leads=tuple(lead.id for lead in unreported),
            proposed_leads=tuple(turn.proposed_leads),
        )
        if callbacks.on_report is not None:
            callback = callbacks.on_report(result)
            if inspect.isawaitable(callback):
                await callback
        return result

    return await finish_shielded(commit_and_notify())


async def has_pending_reports(store: Store, investigation: str) -> bool:
    """Whether `investigation` has done or failed leads whose reports the lead agent hasn't
    taken yet, so a report turn would call the lead model."""
    return bool(await _unreported_leads(store, investigation))


async def _unreported_leads(store: Store, investigation: str) -> list[Lead]:
    finished = await store.list_leads(investigation, state=(LeadState.DONE, LeadState.FAILED))
    return [lead for lead in finished if lead.reported_at is None]


async def chat_turn(
    setup: TurnSetup, text: str, callbacks: TurnCallbacks = _NO_CALLBACKS
) -> ChatTurnResult:
    """Deliver any pending reports, then run one analyst chat turn and stream the reply."""
    if not text.strip():
        raise ValueError("chat message must not be blank")

    # Also checks the investigation and registers the config's secrets for redaction.
    delivered = await report_turn(setup, callbacks)

    claims = ClaimProposals(setup.store, setup.investigation, on_new=callbacks.on_claim)
    replies = None
    if callbacks.on_text is not None:
        replies = _ReplyStream(callbacks.on_text, callbacks.on_response_end)
    turn = _Turn(setup, claims=claims, replies=replies)
    final_state = await turn.run(process_redactor().redact_text(text))
    return ChatTurnResult(
        reply=_final_reply_text(final_state),
        delivered_report=delivered,
        proposed_leads=tuple(turn.proposed_leads),
        proposed_claims=tuple(claims.proposed),
    )


class _Turn:
    """One turn on the investigation's thread: a report turn when it has leads `to_report`,
    otherwise a chat turn, which can also propose `claims` and stream its `replies`."""

    def __init__(
        self,
        setup: TurnSetup,
        *,
        to_report: Sequence[Lead] = (),
        claims: ClaimProposals | None = None,
        replies: "_ReplyStream | None" = None,
    ) -> None:
        self.proposed_leads: list[Lead] = []
        """Leads the lead agent proposed during this turn."""
        self._setup = setup
        self._to_report = to_report
        self._claims = claims
        self._replies = replies
        self._tools: list[BaseTool] = [
            *langchain_tools(AgentTools(setup.store, setup.investigation)),
            _build_propose_lead_tool(
                store=setup.store,
                investigation=setup.investigation,
                capabilities=setup.capabilities,
                allow_active=setup.config.allow_active,
                recorded=self.proposed_leads,
            ),
            *(claims.tools() if claims is not None else ()),
        ]
        self._tool_node = ToolNode(self._tools, handle_tool_errors=False)
        self._model_reference = setup.config.models.for_role(ModelRole.LEAD)
        self._model = chat_model(ModelRole.LEAD, setup.config, network=setup.llm_network)
        self._bound_model = self._model.bind_tools(self._tools)
        # Freeze the notice across tool calls so decisions made mid-turn remain available
        # to the next turn.
        self._decisions: tuple[int, str] | None = None

    async def run(self, text: str) -> dict[str, Any]:
        """Run the turn from the analyst's or vante's `text` and return the final state.

        A runaway graph, a context-limit error or a second invalid reply in a row raises
        `LeadAgentError`.
        """
        graph = self._compile_graph()
        run_config = await _prepare_thread_config(
            graph, self._setup.checkpointer, investigation_thread_id(self._setup.investigation)
        )
        run_config["recursion_limit"] = _DEFAULT_RECURSION_LIMIT
        start = {
            "messages": [HumanMessage(content=text)],
            "mode": "report" if self._to_report else "chat",
            "generated_brief": None,
            "corrections": 0,
            "tool_call_error": None,
        }
        try:
            state = cast(dict[str, Any], await graph.ainvoke(start, config=run_config))
        except GraphRecursionError as error:
            raise LeadAgentError(
                f"lead agent exceeded the {_DEFAULT_RECURSION_LIMIT}-step recursion limit"
            ) from error
        except Exception as error:
            if is_context_limit_error(error):
                advice = context_limit_advice(ModelRole.LEAD, self._model_reference)
                raise LeadAgentError(advice) from error
            raise
        _raise_on_tool_call_error(state)
        return state

    def _compile_graph(self) -> Any:
        builder = StateGraph(_LeadState)
        builder.add_node("model", self._model_node)
        builder.add_node("tools", self._tools_node)
        builder.add_node("brief", self._brief_node)
        builder.add_edge(START, "model")
        builder.add_conditional_edges(
            "model",
            _after_model,
            {"model": "model", "tools": "tools", "brief": "brief", END: END},
        )
        builder.add_edge("tools", "model")
        builder.add_edge("brief", END)
        return builder.compile(checkpointer=self._setup.checkpointer)

    async def _model_node(self, state: _LeadState) -> dict[str, Any]:
        setup = self._setup
        if self._decisions is None:
            self._decisions = await _claim_decisions(
                setup.store, setup.investigation, state.decision_cursor
            )
        cursor, notice = self._decisions
        system_prompt = await _build_system_prompt(
            setup.store, setup.investigation, setup.capabilities
        )
        recent = _trim_messages(state.messages, setup.max_messages)
        prompt_messages: list[BaseMessage] = [
            SystemMessage(content=system_prompt + notice),
            *map(_prompt_message, recent),
        ]
        response = await self._ask(self._bound_model, prompt_messages, self._replies)
        update = corrective_update(check_tool_calls(response, self._tools), state.corrections)
        return {**update, "decision_cursor": cursor}

    async def _tools_node(self, state: _LeadState) -> dict[str, Any]:
        if self._claims is not None:
            self._claims.follow(state.messages)
        result = await self._tool_node.ainvoke({"messages": state.messages})
        return {"messages": list(result.get("messages", ()))}

    async def _brief_node(self, state: _LeadState) -> dict[str, Any]:
        summary = _final_reply_text({"messages": state.messages})
        prompt_messages = await _build_brief_messages(
            self._setup.store, self._setup.investigation, self._to_report, summary
        )
        response = await self._ask(self._model, prompt_messages)
        regenerated = process_redactor().redact_text(message_text(response).strip())
        if not regenerated:
            raise LeadAgentError("lead model returned an empty brief")
        return {"generated_brief": regenerated}

    async def _ask(
        self, model: Any, messages: list[BaseMessage], replies: "_ReplyStream | None" = None
    ) -> AIMessage:
        """Ask the lead model, stream its text to `replies` and record the call's usage."""
        config = self._setup.config
        response = await ask_model(
            model,
            messages,
            on_text=replies.show if replies is not None else None,
            thought_source="lead" if config.thinking.is_on(ModelRole.LEAD) else None,
        )
        if response is None:
            raise LeadAgentError("lead model returned no response")
        if replies is not None:
            replies.end_reply()
        await record_llm_usage(
            self._setup.store,
            self._setup.investigation,
            role=ModelRole.LEAD,
            model=self._model_reference,
            endpoint=model_endpoint(config, self._model_reference),
            message=response,
            lead=None,
        )
        return response


def _after_model(state: _LeadState) -> str:
    if state.tool_call_error is not None:
        return END
    last = state.messages[-1]
    if isinstance(last, ToolMessage):
        return "model"  # the corrective turn after a rejected reply
    if isinstance(last, AIMessage) and last.tool_calls:
        return "tools"
    if state.mode == "report":
        return "brief"
    return END


class _ReplyStream:
    """Passes the text of a chat turn's replies on to `on_text`, with a newline before a reply
    when the shown text before it didn't end with one."""

    def __init__(self, on_text: OnText, on_response_end: Callable[[], None] | None) -> None:
        self._on_text = on_text
        self._on_response_end = on_response_end
        self._separate = False
        self._last_shown: str | None = None
        """The current reply's latest text, or `None` before it shows any."""

    async def show(self, text: str) -> None:
        if self._separate:
            self._separate = False
            await deliver_text(self._on_text, "\n")
        await deliver_text(self._on_text, text)
        self._last_shown = text

    def end_reply(self) -> None:
        if self._last_shown is None:
            return
        if self._on_response_end is not None:
            self._on_response_end()
        self._separate = not self._last_shown.endswith("\n")
        self._last_shown = None


async def _prepare_thread_config(
    graph: Any,
    checkpointer: BaseCheckpointSaver[Any],
    tid: str,
) -> RunnableConfig:
    base_config: RunnableConfig = {"configurable": {"thread_id": tid}}
    latest: StateSnapshot | None = None
    complete: StateSnapshot | None = None
    async for raw_snapshot in graph.aget_state_history(base_config):
        snapshot = cast(StateSnapshot, raw_snapshot)
        if latest is None:
            latest = snapshot
        if _is_complete_turn(snapshot):
            complete = snapshot
            break
    if latest is None:
        return base_config
    if complete is None:
        await checkpointer.adelete_thread(tid)
        return base_config
    if complete is latest:
        return base_config
    return cast(RunnableConfig, dict(complete.config))


def _is_complete_turn(snapshot: StateSnapshot) -> bool:
    if snapshot.next:
        return False
    messages = state_messages(snapshot.values)
    if not messages:
        return False
    last = messages[-1]
    if not isinstance(last, AIMessage) or last.tool_calls:
        return False
    return not has_dangling_tool_calls(messages)


def _raise_on_tool_call_error(state: dict[str, Any]) -> None:
    """Fail the turn if its corrective turn was invalid too. The thread then ends in error
    replies, not a complete turn, so the next turn continues from the last complete one."""
    error = state.get("tool_call_error")
    if isinstance(error, str):
        raise LeadAgentError(error)


def _trim_messages(messages: Sequence[BaseMessage], max_messages: int) -> list[BaseMessage]:
    if len(messages) <= max_messages:
        return list(messages)
    window = list(messages[-max_messages:])
    first_human = next((i for i, m in enumerate(window) if isinstance(m, HumanMessage)), None)
    if first_human is not None:
        return window[first_human:]
    # Current turn itself exceeds `max_messages`: keep everything from its HumanMessage onward
    # so requests always start with a HumanMessage and never split tool calls from ToolMessages.
    last_human = next(
        (i for i in range(len(messages) - 1, -1, -1) if isinstance(messages[i], HumanMessage)),
        None,
    )
    if last_human is not None:
        return list(messages[last_human:])
    while window and isinstance(window[0], ToolMessage):
        window.pop(0)
    return window


def _final_reply_text(state: dict[str, Any]) -> str:
    redactor = process_redactor()
    for message in reversed(state_messages(state)):
        if isinstance(message, AIMessage):
            return redactor.redact_text(message_text(message).strip())
    raise LeadAgentError("lead agent finished without an answer")


async def _claim_decisions(store: Store, investigation: str, after: int) -> tuple[int, str]:
    """Include decisions made here or on this investigation's claims elsewhere."""
    entries = await store.audit_log()
    lines = []
    for entry in entries:
        if entry.id <= after or entry.action not in (CLAIM_CONFIRMED, CLAIM_REJECTED):
            continue
        if investigation not in (entry.investigation, entry.details.get("origin")):
            continue
        if entry.action == CLAIM_CONFIRMED:
            lines.append(f"- {entry.subject} confirmed as {entry.details['fact']}")
        else:
            lines.append(f"- {entry.subject} rejected")
    notice = "\n\n## Claim decisions since your last turn\n" + "\n".join(lines) if lines else ""
    return (entries[-1].id if entries else after), notice


def _prompt_message(message: BaseMessage) -> BaseMessage:
    """Label reports and graph results on every read, including older checkpoints."""
    if isinstance(message, HumanMessage) and message.text.startswith(_REPORT_HEADER):
        reports = message.text.removeprefix(_REPORT_HEADER)
        return message.model_copy(update={"content": _REPORT_HEADER + untrusted(reports)})
    if isinstance(message, ToolMessage) and message.name not in {
        "propose_lead",
        "propose_entity",
        "propose_relation",
    }:
        return untrusted_result(message)
    return message


async def _build_system_prompt(
    store: Store,
    investigation_name: str,
    capabilities: Sequence[SpecialistCapabilities],
) -> str:
    inv = await store.get_investigation(investigation_name)
    seeds = await store.seeds(investigation_name)
    brief = inv.brief if inv.brief is not None else initial_brief(inv, seeds)
    leads = await store.list_leads(investigation_name)
    counts = Counter(lead.state for lead in leads)

    purpose = inv.purpose.strip() or "(none set)"
    enabled = [cap for cap in capabilities if cap.enabled]

    lines = [
        "You are vante's lead agent for an OSINT investigation.",
        UNTRUSTED_RULE,
        "Every lead you propose requires analyst approval.",
        "You talk with the analyst, keep the brief current, triage leads and delegate work by "
        "proposing leads for specialists. You never collect data or run adapters yourself, and "
        "you never approve, dismiss or cancel leads.",
        "Provenance rule: facts in the knowledge base come from evidence-backed tool queries; "
        "specialist reports are LLM summaries, not facts. Anything you infer or extract stays "
        "a claim until the analyst confirms it. Cite vante IDs (e.g. e1, v1, l1) whenever "
        "referring to entities, evidence or leads.",
        "When the analyst states entities or relations, or you infer them from existing "
        "evidence, propose them with `propose_entity` and `propose_relation`: cite the "
        "analyst's message or evidence IDs, never your own output or a specialist's report. "
        "A proposed entity's claim ID can be a relation's endpoint. Only the analyst decides a "
        "claim, and a claim is never a seed or a lead subject until confirmed.",
        "",
        "## Purpose",
        purpose,
        "",
        "## Brief",
        untrusted(brief),
        "",
        "## Enabled specialists",
    ]
    if enabled:
        for cap in enabled:
            accepts = ", ".join(sorted(t.value for t in cap.effective_accepts)) or "none"
            adapters = ", ".join(
                f"{a.name} (not pulled yet; analyst will be asked)" if a.pullable else a.name
                for a in cap.proposing_allowlist
            )
            lines.append(
                f"- {cap.specialist.name}: {cap.specialist.description} "
                f"[scope: {cap.scope.value}; accepts: {accepts}; adapters: {adapters}]"
            )
    else:
        lines.append("- (none)")

    lines.extend(["", "## Lead backlog"])
    for state in OPEN_LEAD_STATES:
        lines.append(f"- {state.value}: {counts[state]}")
    lines.append(f"- done: {counts[LeadState.DONE]}")
    lines.append(f"- dismissed: {counts[LeadState.DISMISSED]}")

    return "\n".join(lines)


class _ProposeLeadArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    specialist: str = Field(
        description="Name of an enabled specialist to run (e.g. 'infra-mapper')."
    )
    subjects: list[str] = Field(
        description=("One or more entity vante IDs (e.g. ['e1']) of types the specialist accepts.")
    )
    rationale: str = Field(
        description="Why this lead is worth running; cite relevant entity, evidence or lead IDs."
    )


def _tool_error(message: str) -> ToolException:
    return ToolException(process_redactor().redact_text(message))


def _build_propose_lead_tool(
    *,
    store: Store,
    investigation: str,
    capabilities: Sequence[SpecialistCapabilities],
    allow_active: bool,
    recorded: list[Lead],
) -> BaseTool:
    by_name = {cap.specialist.name: cap for cap in capabilities}
    enabled_names = sorted(cap.specialist.name for cap in capabilities if cap.enabled)

    async def propose_lead_tool(specialist: str, subjects: list[str], rationale: str) -> str:
        redactor = process_redactor()
        cap = by_name.get(specialist)
        if cap is None:
            known = ", ".join(enabled_names) if enabled_names else "none"
            raise _tool_error(f"unknown specialist {specialist!r}; enabled specialists: {known}")
        if not cap.enabled:
            reason = cap.disabled_reason or "unavailable"
            raise _tool_error(f"specialist {specialist!r} is disabled: {reason}")
        cleaned_rationale = rationale.strip()
        if not cleaned_rationale:
            raise _tool_error("rationale must not be blank")
        if not subjects:
            raise _tool_error("subjects must contain at least one entity ID")

        resolved = await _resolve_propose_subjects(store, subjects, cap)
        prior_leads = await store.list_leads(investigation)
        try:
            async with store.write() as tx:
                # Per adapter and subject, against the subject hosts now (ADR-0033).
                classified = classify_lead(
                    cap.proposal_adapters(allow_active=allow_active),
                    resolved,
                    await tx.subject_hosts(),
                    allow_active=allow_active,
                )
                explanation = classified.explanation()
                if not classified.subjects:
                    raise _tool_error(f"no subject is left for {specialist!r}. {explanation}")
                lead = await blackboard_propose_lead(
                    tx,
                    investigation,
                    specialist=specialist,
                    subjects=[entity.id for entity in classified.subjects],
                    rationale=(
                        cleaned_rationale
                        if explanation is None
                        else f"{cleaned_rationale} {explanation}"
                    ),
                    scope=classified.scope,
                    proposed_by=Actor.LEAD_AGENT,
                    depth=_proposal_depth(prior_leads, classified.subjects),
                    allow_active=allow_active,
                )
        except (StoreError, ValueError) as error:
            raise _tool_error(str(error)) from None

        recorded.append(lead)
        payload: dict[str, object] = {
            "id": str(lead.id),
            "specialist": lead.specialist,
            "subjects": [str(eid) for eid in lead.subjects],
            "scope": lead.scope.value,
            "state": lead.state.value,
            "depth": lead.depth,
            "rationale": lead.rationale,
        }
        held = scope_refusal(lead.scope, allow_active=allow_active)
        if held is not None:
            payload["held"] = held
        if explanation is not None:
            payload["left_off"] = explanation
        return redactor.redact_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))

    return StructuredTool.from_function(
        coroutine=propose_lead_tool,
        name="propose_lead",
        description=(
            "Propose a new lead for an enabled specialist against one or more subject entities. "
            "Every lead you propose waits for analyst approval. "
            "Only the lead dispatcher runs approved leads."
        ),
        args_schema=_ProposeLeadArgs,
        handle_tool_error=True,
        handle_validation_error=True,
    )


async def _resolve_propose_subjects(
    store: Store,
    raw_ids: Sequence[str],
    cap: SpecialistCapabilities,
) -> list[StoredEntity]:
    resolved: list[StoredEntity] = []
    seen: set[VanteId] = set()
    accepts = cap.effective_accepts
    accepts_label = ", ".join(sorted(t.value for t in accepts)) or "none"

    for raw in raw_ids:
        try:
            parsed = parse_id(raw, IdKind.ENTITY)
        except InvalidVanteIdError as error:
            raise _tool_error(str(error)) from None
        try:
            entity = await store.get_entity(parsed)
        except UnknownIdError:
            raise _tool_error(f"unknown entity {raw!r}") from None
        if entity.type not in accepts:
            raise _tool_error(
                f"specialist {cap.specialist.name!r} accepts {accepts_label}, "
                f"not {entity.type.value} ({entity.id})"
            )
        if entity.id not in seen:
            seen.add(entity.id)
            resolved.append(entity)
    return resolved


def _proposal_depth(
    leads: Sequence[Lead],
    subjects: Sequence[StoredEntity],
) -> int:
    """Compute hop depth from seeds: 0 for seeds/external entities, or `parent.depth + 1`
    when a subject's earliest evidence came from an existing lead's run (ADR-0023)."""
    run_depth: dict[VanteId, int] = {}
    for lead in leads:
        for ev_id in lead.runs:
            run_depth[ev_id] = lead.depth
    depth = 0
    for entity in subjects:
        if entity.evidence:
            first_ev = min(entity.evidence, key=lambda eid: eid.number)
            parent = run_depth.get(first_ev)
            if parent is not None:
                depth = max(depth, parent + 1)
    return depth


def _format_lead_report(lead: Lead) -> str:
    subjects = ", ".join(str(eid) for eid in lead.subjects)
    runs = ", ".join(str(ev) for ev in lead.runs) if lead.runs else "none"
    lines = [
        f"### Lead {lead.id} ({lead.specialist}, {lead.state.value}, depth {lead.depth})",
        f"- Subjects: {subjects}",
        f"- Adapter runs: {runs}",
    ]
    if lead.state is LeadState.DONE:
        lines.append(
            f"- Report (specialist summary, not a fact): {lead.result_summary or '(empty)'}"
        )
    else:
        lines.append(f"- Error: {lead.error or '(unknown error)'}")
    return "\n".join(lines)


def _format_report_delivery(leads: Sequence[Lead]) -> str:
    reports = "\n\n".join(_format_lead_report(lead) for lead in leads)
    return _REPORT_HEADER + process_redactor().redact_text(reports)


async def _build_brief_messages(
    store: Store,
    investigation_name: str,
    delivered: Sequence[Lead],
    summary: str,
) -> list[BaseMessage]:
    inv = await store.get_investigation(investigation_name)
    seeds = await store.seeds(investigation_name)
    old_brief = inv.brief if inv.brief is not None else initial_brief(inv, seeds)
    entities = await store.list_entities(investigation=investigation_name)
    open_leads = await store.list_leads(investigation_name, state=OPEN_LEAD_STATES)

    system = (
        "You update the rolling brief for a vante OSINT investigation. "
        "Produce a concise, self-contained Markdown brief covering the purpose, key entities "
        "(citing vante IDs), key findings, open questions and the state of the lead backlog. "
        "Provenance rule: keep evidence-backed facts clearly distinct from specialist summaries, "
        "inferences or unconfirmed claims. Return only the updated brief text."
    )

    lines = [
        f"## Investigation: {inv.name}",
        f"Purpose: {inv.purpose.strip() or '(none set)'}",
        "",
        "## Previous brief",
        old_brief,
        "",
        "## Delivered reports",
    ]
    for lead in delivered:
        lines.append(_format_lead_report(lead))
    lines.extend(["", "## Report turn summary", summary, "", "## Seeds"])
    if seeds:
        for seed in seeds:
            lines.append(f"- {seed.id} ({seed.type.value}: {seed.value})")
    else:
        lines.append("- (none)")

    lines.extend(["", "## Entities in store (investigation)"])
    if entities:
        for entity in entities[:_BRIEF_ENTITY_LIMIT]:
            lines.append(f"- {entity.id} ({entity.type.value}: {entity.value})")
        if len(entities) > _BRIEF_ENTITY_LIMIT:
            lines.append(f"- ... ({len(entities) - _BRIEF_ENTITY_LIMIT} more entities)")
    else:
        lines.append("- (none)")

    lines.extend(["", "## Open lead backlog"])
    if open_leads:
        for lead in open_leads[:_BRIEF_OPEN_LEAD_LIMIT]:
            subs = ", ".join(str(eid) for eid in lead.subjects)
            lines.append(
                f"- {lead.id} [{lead.state.value}] {lead.specialist} on {subs}: {lead.rationale}"
            )
        if len(open_leads) > _BRIEF_OPEN_LEAD_LIMIT:
            lines.append(f"- ... ({len(open_leads) - _BRIEF_OPEN_LEAD_LIMIT} more open leads)")
    else:
        lines.append("- (none)")

    return [
        SystemMessage(content=system + " " + UNTRUSTED_RULE),
        HumanMessage(content=untrusted("\n".join(lines))),
    ]
