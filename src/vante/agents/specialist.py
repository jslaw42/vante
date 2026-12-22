"""The specialist runtime: one LangGraph agent per lead run (ADR-0005, ADR-0022, ADR-0024).

Each lead runs on its own checkpoint thread ``lead-l<n>`` inside ``checkpoints.db``. The
specialist gets its Markdown prompt, its configured model (``[models] specialist`` or the
specialist's front-matter ``model`` override), `run_adapter`, the `AgentTools` queries, claim tools
and `finish(report)`. Specialists have no ``propose_lead`` tool: next steps go into the
report and the lead agent decides (ADR-0022).

Refusals from `run_adapter` (an adapter outside the effective allowlist for starting, an
entity outside the lead's subjects, an adapter cut off by a rate limit, or an adapter failure)
are returned to the model as tool messages rather than raised, with secrets redacted
(ADR-0014). Subjects whose type an adapter doesn't accept, subjects the investigation scope
leaves the adapter off for (ADR-0033), and subjects an adapter reported failed or rate limited
are skipped and named with the reason in the run summary. The summary also names the subjects
whose source has more matches than the adapter read, with the source's total.

An adapter that reports a subject rate limited is cut off for the rest of the lead: the run
summary says so, later calls to it are refused with the reason, and a one-subject adapter
doesn't go on to the lead's other subjects. The cut-off is read back from the lead's runs, so
it holds when an interrupted lead resumes. vante sets no budget of its own (ADR-0030).

A reply with an invalid tool call (an unknown tool, or malformed or schema-violating
arguments) runs none of its calls; the model gets the errors and one corrective turn, which
counts toward ``max_steps``. A second invalid reply in a row ends the run with an
``"invalid tool call ..."`` error. A context-limit error ends it with advice on what to change.

Every LLM call records token usage against the lead in the store. Hitting ``max_steps`` ends
the run with the error ``"step limit"``. An interrupted thread resumes from the newest
checkpoint in which every tool call has its result (no dangling tool calls).
"""

import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any, cast

import httpcore2
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool, StructuredTool, ToolException
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.prebuilt import ToolNode
from langgraph.prebuilt.tool_node import ToolCallRequest
from langgraph.types import Command, StateSnapshot
from pydantic import BaseModel, ConfigDict, Field

from vante.adapters.run import AdapterRunRequest
from vante.agent_tools import AgentTools
from vante.agents._adapter_tool import AdapterTool, rate_limited_adapters
from vante.agents._assignment import Assignment, assignment_for, resolve_lead_subjects
from vante.agents._loop import (
    LoopState,
    accept_reply,
    after_reply,
    find_checkpoint,
    run_tool_calls,
)
from vante.agents._runtime import (
    ModelCalls,
    context_limit_advice,
    finish_shielded,
    has_dangling_tool_calls,
    is_context_limit_error,
    message_text,
    state_messages,
)
from vante.agents._specialist_prompts import build_system_prompt, initial_message, prompt_message
from vante.agents.claims import ClaimProposals
from vante.agents.langchain_tools import langchain_tools
from vante.config import Config, ModelRole
from vante.llm import chat_model
from vante.progress import track_step
from vante.redaction import process_redactor, sync_redactor
from vante.runner import AdapterRunner, AdapterRunResult
from vante.schema import VanteId
from vante.specialists import SpecialistCapabilities
from vante.store import Lead, Store

STEP_LIMIT_ERROR = "step limit"
"""Error recorded when a specialist exhausts its `max_steps` budget without calling `finish`."""

_logger = logging.getLogger(__name__)

_STOPPED_WITHOUT_FINISH = "specialist stopped without calling finish"


def thread_id(lead_id: VanteId) -> str:
    """The LangGraph checkpoint thread ID for `lead_id`, e.g. ``lead-l1``."""
    return f"lead-{lead_id}"


__all__ = [
    "STEP_LIMIT_ERROR",
    "SpecialistOutcome",
    "SpecialistRequest",
    "finish_shielded",
    "resolve_lead_subjects",
    "run_specialist",
    "thread_id",
]


@dataclass(frozen=True, kw_only=True)
class SpecialistOutcome:
    """The result of running a specialist graph for one lead."""

    report: str | None = None
    """The final report passed to `finish(report)`, when the specialist finished cleanly."""
    error: str | None = None
    """Why the run failed (e.g. ``"step limit"`` or the model's final message), when it didn't."""

    @property
    def succeeded(self) -> bool:
        """Whether the specialist completed cleanly with a report."""
        return self.report is not None


@dataclass
class _SpecialistState(LoopState):
    steps: int = 0
    report: str | None = None
    step_limit_exceeded: bool = False


class _FinishArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    report: str = Field(
        description=(
            "Concise final report summarizing what your adapter runs found, citing vante IDs "
            "and evidence IDs. Clearly label any suggested follow-ups or hypotheses as claims."
        )
    )


@dataclass(frozen=True, kw_only=True)
class SpecialistRequest:
    """Which lead a specialist runs, and with what: everything that differs between leads."""

    lead: Lead
    capabilities: SpecialistCapabilities
    config: Config


async def run_specialist(
    request: SpecialistRequest,
    *,
    runner: AdapterRunner,
    checkpointer: BaseCheckpointSaver[Any],
    llm_network: httpcore2.NetworkBackend | None = None,
) -> SpecialistOutcome:
    """Run one specialist LangGraph agent for the lead until `finish`, stop, or `max_steps`.

    Resumes ``lead-<id>`` from the newest checkpoint with no dangling tool calls when a
    prior attempt was interrupted; starts a fresh conversation when no clean checkpoint exists.
    """
    lead, store = request.lead, runner.store
    sync_redactor(request.config)
    assignment = await assignment_for(store, lead, request.capabilities, request.config)

    async def run_adapter(name: str, entity_ids: Sequence[VanteId]) -> AdapterRunResult:
        return await runner.run(
            AdapterRunRequest(
                adapter=name,
                entities=tuple(entity_ids),
                investigation=lead.investigation,
                lead=lead.id,
                config=request.config,
            )
        )

    cut_off = await rate_limited_adapters(store, lead)
    adapter_tool = AdapterTool(assignment, store, runner.registry, run_adapter, cut_off)
    run = _SpecialistRun(assignment, store, adapter_tool.tool(), llm_network)
    return await run.outcome(checkpointer)


class _SpecialistRun:
    """One specialist at work on its lead's thread."""

    def __init__(
        self,
        assignment: Assignment,
        store: Store,
        adapter_tool: BaseTool,
        llm_network: httpcore2.NetworkBackend | None,
    ) -> None:
        lead, config = assignment.lead, assignment.config
        specialist = assignment.capabilities.specialist
        self._assignment = assignment
        self._max_steps = specialist.max_steps
        self._system_prompt = build_system_prompt(assignment)
        self._reports: list[str] = []
        """The reports `finish` accepted from the reply whose tool calls are running."""
        self._claims = ClaimProposals(store, lead.investigation, lead=lead.id)
        self._tools: list[BaseTool] = [
            adapter_tool,
            *langchain_tools(AgentTools(store, lead.investigation)),
            *self._claims.tools(),
            _build_finish_tool(self._reports),
        ]
        self._tool_node = ToolNode(
            self._tools, handle_tool_errors=False, awrap_tool_call=_tracked_call
        )
        self._calls = ModelCalls(
            store=store,
            investigation=lead.investigation,
            config=config,
            role=ModelRole.SPECIALIST,
            model_reference=(
                specialist.model
                if specialist.model is not None
                else config.models.for_role(ModelRole.SPECIALIST)
            ),
            lead=lead.id,
        )
        self._model = chat_model(
            ModelRole.SPECIALIST, config, model=specialist.model, network=llm_network
        ).bind_tools(self._tools)

    async def outcome(self, checkpointer: BaseCheckpointSaver[Any]) -> SpecialistOutcome:
        """Run or resume the thread to its end. A context-limit error becomes advice."""
        try:
            final_state = await self._final_state(self._compile_graph(checkpointer))
        except Exception as error:
            if not is_context_limit_error(error):
                raise
            _logger.exception(
                "Lead %s exceeded the model's context limit", self._assignment.lead.id
            )
            advice = context_limit_advice(ModelRole.SPECIALIST, self._calls.model_reference)
            return SpecialistOutcome(error=advice)
        return _outcome_from_state(final_state)

    async def _final_state(self, graph: Any) -> dict[str, Any]:
        thread: RunnableConfig = {
            "configurable": {"thread_id": thread_id(self._assignment.lead.id)}
        }
        recursion_limit = max(25, self._max_steps * 2 + 10)
        _, clean = await find_checkpoint(graph, thread, _is_clean)
        if clean is not None and not clean.next:
            return dict(clean.values)
        start: _SpecialistState | None = None  # resume
        if clean is None:
            start = _SpecialistState(
                messages=[HumanMessage(content=initial_message(self._assignment))]
            )
        else:
            thread = clean.config
        run_config: RunnableConfig = {**thread, "recursion_limit": recursion_limit}
        return cast(dict[str, Any], await graph.ainvoke(start, config=run_config))

    def _compile_graph(self, checkpointer: BaseCheckpointSaver[Any]) -> Any:
        builder = StateGraph(_SpecialistState)
        builder.add_node("model", self._model_node)
        builder.add_node("tools", self._tools_node)
        builder.add_edge(START, "model")
        builder.add_conditional_edges(
            "model", _after_model, {"model": "model", "tools": "tools", END: END}
        )
        builder.add_conditional_edges("tools", _after_tools, {"model": "model", END: END})
        return builder.compile(checkpointer=checkpointer)

    async def _model_node(self, state: _SpecialistState) -> dict[str, Any]:
        prompt_messages = [
            SystemMessage(content=self._system_prompt),
            *(prompt_message(m, self._assignment) for m in state.messages),
        ]
        with track_step("model_call"):
            response = await self._calls.ask(self._model, prompt_messages)
        if response is None:
            raise RuntimeError("the specialist's model returned no response")
        await self._calls.record(response)
        steps = state.steps + 1
        update = {**accept_reply(state, response, self._tools), "steps": steps}
        if update.get("corrections", 0) > 0 and steps >= self._max_steps:
            # No step is left for the corrective turn.
            del update["corrections"]
            update["step_limit_exceeded"] = True
        return update

    async def _tools_node(self, state: _SpecialistState) -> dict[str, Any]:
        self._reports.clear()
        results = await run_tool_calls(state, self._tool_node, self._claims)
        report = self._reports[-1] if self._reports else None
        return {
            "messages": results,
            "report": report,
            "step_limit_exceeded": report is None and state.steps >= self._max_steps,
        }


async def _tracked_call(
    request: ToolCallRequest,
    execute: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command[Any]]],
) -> ToolMessage | Command[Any]:
    """Run a tool call as a job step."""
    with track_step(request.tool_call["name"]) as outcome:
        result = await execute(request)
        outcome.failed = isinstance(result, ToolMessage) and result.status == "error"
        return result


def _after_model(state: _SpecialistState) -> str:
    return END if state.step_limit_exceeded else after_reply(state)


def _after_tools(state: _SpecialistState) -> str:
    if state.report is not None or state.step_limit_exceeded:
        return END
    return "model"


def _is_clean(snapshot: StateSnapshot) -> bool:
    """Whether the thread has started at `snapshot` and has no dangling tool calls."""
    messages = state_messages(snapshot.values)
    if not messages or snapshot.next == ("__start__",):
        return False
    return not has_dangling_tool_calls(messages)


def _outcome_from_state(state: dict[str, Any]) -> SpecialistOutcome:
    redactor = process_redactor()
    report = state.get("report")
    if isinstance(report, str) and report.strip():
        return SpecialistOutcome(report=redactor.redact_text(report.strip()))
    if state.get("step_limit_exceeded"):
        return SpecialistOutcome(error=STEP_LIMIT_ERROR)
    tool_call_error = state.get("tool_call_error")
    if isinstance(tool_call_error, str):
        return SpecialistOutcome(error=tool_call_error)
    messages = state_messages(state)
    for message in reversed(messages):
        if isinstance(message, AIMessage):
            text = message_text(message).strip()
            if text:
                return SpecialistOutcome(error=redactor.redact_text(text))
            break
    return SpecialistOutcome(error=_STOPPED_WITHOUT_FINISH)


def _build_finish_tool(recorded_reports: list[str]) -> BaseTool:
    async def finish(report: str) -> str:
        cleaned = report.strip()
        if not cleaned:
            raise ToolException("report must not be empty")
        recorded_reports.append(process_redactor().redact_text(cleaned))
        return "Final report recorded."

    return StructuredTool.from_function(
        coroutine=finish,
        name="finish",
        description=(
            "Complete this lead and submit your final report. Cite entity and evidence vante IDs, "
            "and clearly distinguish adapter-backed facts from any observations or follow-up ideas."
        ),
        args_schema=_FinishArgs,
        handle_tool_error=True,
        handle_validation_error=True,
    )
