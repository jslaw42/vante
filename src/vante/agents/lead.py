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
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any, cast

import httpcore2
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.errors import GraphRecursionError
from langgraph.graph import END, START, StateGraph
from langgraph.prebuilt import ToolNode
from langgraph.types import StateSnapshot

from vante.agent_tools import AgentTools
from vante.agents._lead_prompts import (
    build_brief_messages,
    build_system_prompt,
    claim_decisions,
    format_report_delivery,
    initial_brief,
    prompt_message,
    trim_messages,
)
from vante.agents._loop import (
    LoopState,
    accept_reply,
    after_reply,
    find_checkpoint,
    run_tool_calls,
)
from vante.agents._propose_lead import build_propose_lead_tool
from vante.agents._runtime import (
    ModelCalls,
    OnText,
    context_limit_advice,
    deliver_text,
    finish_shielded,
    has_dangling_tool_calls,
    is_context_limit_error,
    message_text,
    state_messages,
)
from vante.agents.claims import ClaimProposals
from vante.agents.langchain_tools import langchain_tools
from vante.config import Config, ModelRole
from vante.errors import VanteError
from vante.llm import chat_model
from vante.redaction import process_redactor, sync_redactor
from vante.schema import VanteId
from vante.specialists import SpecialistCapabilities
from vante.store import Actor, Claim, Lead, LeadState, Store

__all__ = [
    "DEFAULT_MAX_MESSAGES",
    "ChatTurnResult",
    "LeadAgentError",
    "OnReport",
    "OnText",
    "ReportTurnResult",
    "TurnCallbacks",
    "TurnSetup",
    "chat_turn",
    "has_pending_reports",
    "initial_brief",
    "investigation_thread_id",
    "report_turn",
]

DEFAULT_MAX_MESSAGES = 40
"""Default number of recent thread messages sent to the lead agent per call (ADR-0005)."""

BRIEF_UPDATED_ACTION = "brief_updated"
"""Audit action recorded when a report turn updates `investigations.brief`."""

_DEFAULT_RECURSION_LIMIT = 50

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
class _LeadState(LoopState):
    mode: str = "chat"
    decision_cursor: int = 0
    generated_brief: str | None = None


def investigation_thread_id(investigation: str) -> str:
    """The LangGraph checkpoint thread ID for an investigation's lead agent (`inv-<name>`)."""
    return f"inv-{investigation}"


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
    final_state = await turn.run(format_report_delivery(unreported))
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
            build_propose_lead_tool(
                store=setup.store,
                investigation=setup.investigation,
                capabilities=setup.capabilities,
                allow_active=setup.config.allow_active,
                recorded=self.proposed_leads,
            ),
            *(claims.tools() if claims is not None else ()),
        ]
        self._tool_node = ToolNode(self._tools, handle_tool_errors=False)
        self._calls = ModelCalls(
            store=setup.store,
            investigation=setup.investigation,
            config=setup.config,
            role=ModelRole.LEAD,
            model_reference=setup.config.models.for_role(ModelRole.LEAD),
        )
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
                advice = context_limit_advice(ModelRole.LEAD, self._calls.model_reference)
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
            self._decisions = await claim_decisions(
                setup.store, setup.investigation, state.decision_cursor
            )
        cursor, notice = self._decisions
        system_prompt = await build_system_prompt(
            setup.store, setup.investigation, setup.capabilities
        )
        recent = trim_messages(state.messages, setup.max_messages)
        prompt_messages: list[BaseMessage] = [
            SystemMessage(content=system_prompt + notice),
            *map(prompt_message, recent),
        ]
        response = await self._ask(self._bound_model, prompt_messages, self._replies)
        return {**accept_reply(state, response, self._tools), "decision_cursor": cursor}

    async def _tools_node(self, state: _LeadState) -> dict[str, Any]:
        return {"messages": await run_tool_calls(state, self._tool_node, self._claims)}

    async def _brief_node(self, state: _LeadState) -> dict[str, Any]:
        summary = _final_reply_text({"messages": state.messages})
        prompt_messages = await build_brief_messages(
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
        response = await self._calls.ask(
            model, messages, on_text=replies.show if replies is not None else None
        )
        if response is None:
            raise LeadAgentError("lead model returned no response")
        if replies is not None:
            replies.end_reply()
        await self._calls.record(response)
        return response


def _after_model(state: _LeadState) -> str:
    """After its last reply, a report turn goes on to the brief."""
    following = after_reply(state)
    if following == END and state.mode == "report" and state.tool_call_error is None:
        return "brief"
    return following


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
    latest, complete = await find_checkpoint(graph, base_config, _is_complete_turn)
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


def _final_reply_text(state: dict[str, Any]) -> str:
    redactor = process_redactor()
    for message in reversed(state_messages(state)):
        if isinstance(message, AIMessage):
            return redactor.redact_text(message_text(message).strip())
    raise LeadAgentError("lead agent finished without an answer")
