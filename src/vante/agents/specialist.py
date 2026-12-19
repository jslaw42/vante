"""The specialist runtime: one LangGraph agent per lead run (ADR-0005, ADR-0022, ADR-0024).

Each lead runs on its own checkpoint thread ``lead-l<n>`` inside ``checkpoints.db``. The
specialist gets its Markdown prompt, its configured model (``[models] specialist`` or the
specialist's front-matter ``model`` override), `run_adapter`, the `AgentTools` graph queries
and `finish(report)`. Specialists have no ``propose_lead`` tool: next steps go into the
report and the lead agent decides (ADR-0022).

Refusals from `run_adapter` (an adapter outside the effective allowlist for starting, an
entity outside the lead's subjects, or an adapter failure) are returned to the model as tool
messages rather than raised, with secrets redacted (ADR-0014). Subjects whose type an adapter
doesn't accept are skipped and named with the reason in the run summary.

Every LLM call records token usage against the lead in the store. Hitting ``max_steps`` ends
the run with the error ``"step limit"``. An interrupted thread resumes from the newest
checkpoint in which every tool call has its result (no dangling tool calls).
"""

import asyncio
import json
from collections.abc import Coroutine, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, cast

import httpcore
import httpcore2
import httpx
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool, StructuredTool, ToolException
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.prebuilt import ToolNode
from langgraph.types import StateSnapshot
from pydantic import BaseModel, ConfigDict, Field

from vante.adapters.base import AdapterRunError, RunnerError
from vante.adapters.registry import Registry, bundled_registry
from vante.agent_tools import MAX_CITED_IDS, AgentTools
from vante.agents.langchain_tools import langchain_tools
from vante.config import Config, ModelRole
from vante.container_runner import ContainerCli
from vante.ingest import IngestError
from vante.llm import chat_model
from vante.redaction import process_redactor, redacting_errors, sync_redactor
from vante.runner import AdapterRunResult
from vante.runner import run_adapter as runner_run_adapter
from vante.schema import IdKind, InvalidIdentifierError, VanteId
from vante.specialists import AdapterCapability, SpecialistCapabilities
from vante.store import Lead, Store, StoredEntity, StoreError, UnknownIdError

STEP_LIMIT_ERROR = "step limit"
"""Error recorded when a specialist exhausts its `max_steps` budget without calling `finish`."""

_STOPPED_WITHOUT_FINISH = "specialist stopped without calling finish"


def thread_id(lead_id: VanteId) -> str:
    """The LangGraph checkpoint thread ID for `lead_id`, e.g. ``lead-l1``."""
    return f"lead-{lead_id}"


async def finish_shielded(write: Coroutine[Any, Any, None]) -> None:
    """Run `write` to completion even if the caller is cancelled, then re-raise the cancellation.

    For store writes that must land once started: a usage row for a call the provider has
    already charged for, or a lead's reset to `approved`.
    """
    task = asyncio.ensure_future(write)
    cancelled = False
    while True:
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            if task.cancelled() or task.done():
                raise
            cancelled = True
            continue
        break
    if cancelled:
        raise asyncio.CancelledError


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
class _SpecialistState:
    messages: Annotated[list[BaseMessage], add_messages]
    steps: int = 0
    report: str | None = None
    step_limit_exceeded: bool = False


class _ToolArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _RunAdapterArgs(_ToolArgs):
    name: str = Field(description="Adapter name on your effective allowlist for starting.")
    entity_ids: list[str] = Field(
        description=(
            "List of subject entity IDs from this lead (e.g. ['e1']). "
            "Only this lead's subjects may be passed; newly discovered entities are refused."
        )
    )


class _FinishArgs(_ToolArgs):
    report: str = Field(
        description=(
            "Concise final report summarizing what your adapter runs found, citing vante IDs "
            "and evidence IDs. Clearly label any suggested follow-ups or hypotheses as claims."
        )
    )


async def run_specialist(
    *,
    project: Path,
    store: Store,
    lead: Lead,
    capabilities: SpecialistCapabilities,
    config: Config,
    checkpointer: BaseCheckpointSaver[Any],
    registry: Registry | None = None,
    containers: ContainerCli | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    network: httpcore.AsyncNetworkBackend | None = None,
    llm_network: httpcore2.NetworkBackend | None = None,
) -> SpecialistOutcome:
    """Run one specialist LangGraph agent for `lead` until `finish`, stop, or `max_steps`.

    Resumes ``lead-<id>`` from the newest checkpoint with no dangling tool calls when a
    prior attempt was interrupted; starts a fresh conversation when no clean checkpoint exists.
    """
    sync_redactor(config)
    effective_registry = bundled_registry() if registry is None else registry
    specialist = capabilities.specialist
    model_spec = (
        specialist.model
        if specialist.model is not None
        else config.models.for_role(ModelRole.SPECIALIST)
    )

    subjects = await _resolve_lead_subjects(store, lead)
    finished_reports: list[str] = []

    run_adapter_tool = _build_run_adapter_tool(
        project=project,
        store=store,
        lead=lead,
        subjects=subjects,
        capabilities=capabilities,
        config=config,
        registry=effective_registry,
        containers=containers,
        transport=transport,
        network=network,
    )
    finish_tool = _build_finish_tool(finished_reports)
    graph_tools = langchain_tools(AgentTools(store, lead.investigation))
    tools: list[BaseTool] = [run_adapter_tool, *graph_tools, finish_tool]

    system_prompt = _build_system_prompt(lead, subjects, capabilities)
    model = chat_model(
        ModelRole.SPECIALIST, config, model=specialist.model, network=llm_network
    ).bind_tools(tools)

    tool_node = ToolNode(tools, handle_tool_errors=False)

    async def model_node(state: _SpecialistState) -> dict[str, Any]:
        prompt_messages: list[BaseMessage] = [
            SystemMessage(content=system_prompt),
            *state.messages,
        ]
        response = await model.ainvoke(prompt_messages)
        input_tokens, output_tokens = _token_counts(response)

        async def record_usage() -> None:
            async with store.write() as tx:
                await tx.record_usage(
                    lead.investigation,
                    role=ModelRole.SPECIALIST.value,
                    model=model_spec,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    lead=lead.id,
                )

        # The provider has charged for the call, so a cancellation must not lose its row.
        await finish_shielded(record_usage())
        return {"messages": [response], "steps": state.steps + 1}

    async def tools_node(state: _SpecialistState) -> dict[str, Any]:
        finished_reports.clear()
        result = await tool_node.ainvoke({"messages": state.messages})
        tool_messages: list[BaseMessage] = list(result.get("messages", ()))
        report = finished_reports[-1] if finished_reports else None
        step_limit_exceeded = report is None and state.steps >= specialist.max_steps
        return {
            "messages": tool_messages,
            "report": report,
            "step_limit_exceeded": step_limit_exceeded,
        }

    def after_model(state: _SpecialistState) -> str:
        last = state.messages[-1]
        if isinstance(last, AIMessage) and last.tool_calls:
            return "tools"
        return END

    def after_tools(state: _SpecialistState) -> str:
        if state.report is not None or state.step_limit_exceeded:
            return END
        return "model"

    builder = StateGraph(_SpecialistState)
    builder.add_node("model", model_node)
    builder.add_node("tools", tools_node)
    builder.add_edge(START, "model")
    builder.add_conditional_edges("model", after_model, {"tools": "tools", END: END})
    builder.add_conditional_edges("tools", after_tools, {"model": "model", END: END})
    graph = builder.compile(checkpointer=checkpointer)

    tid = thread_id(lead.id)
    base_config: RunnableConfig = {"configurable": {"thread_id": tid}}
    recursion_limit = max(25, specialist.max_steps * 2 + 10)

    clean_snapshot = await _newest_clean_checkpoint(graph, base_config)
    if clean_snapshot is None:
        initial_state = _SpecialistState(
            messages=[HumanMessage(content=_initial_user_message(lead, subjects))]
        )
        run_config: RunnableConfig = {
            "configurable": {"thread_id": tid},
            "recursion_limit": recursion_limit,
        }
        final_state = cast(dict[str, Any], await graph.ainvoke(initial_state, config=run_config))
    elif not clean_snapshot.next:
        final_state = dict(clean_snapshot.values)
    else:
        resume_config: RunnableConfig = {
            **clean_snapshot.config,
            "recursion_limit": recursion_limit,
        }
        final_state = cast(dict[str, Any], await graph.ainvoke(None, config=resume_config))

    return _outcome_from_state(final_state)


async def _newest_clean_checkpoint(graph: Any, base_config: RunnableConfig) -> StateSnapshot | None:
    """Newest checkpoint on `thread_id` that has started and has no dangling tool calls."""
    async for snapshot in graph.aget_state_history(base_config):
        messages = _state_messages(snapshot.values)
        if not messages or snapshot.next == ("__start__",):
            continue
        if _has_dangling_tool_calls(messages):
            continue
        return cast(StateSnapshot, snapshot)
    return None


def _state_messages(values: Any) -> list[BaseMessage]:
    """Extract the `messages` list from a LangGraph state dict or dataclass."""
    raw = values.get("messages") if isinstance(values, dict) else getattr(values, "messages", None)
    if not isinstance(raw, list):
        return []
    return [m for m in raw if isinstance(m, BaseMessage)]


def _has_dangling_tool_calls(messages: Sequence[BaseMessage]) -> bool:
    """Whether any `AIMessage` in `messages` has a tool call without a matching `ToolMessage`."""
    answered = {m.tool_call_id for m in messages if isinstance(m, ToolMessage) and m.tool_call_id}
    for message in messages:
        if isinstance(message, AIMessage) and message.tool_calls:
            for call in message.tool_calls:
                call_id = call.get("id")
                if call_id is None or call_id == "" or call_id not in answered:
                    return True
    return False


def _outcome_from_state(state: dict[str, Any]) -> SpecialistOutcome:
    redactor = process_redactor()
    report = state.get("report")
    if isinstance(report, str) and report.strip():
        return SpecialistOutcome(report=redactor.redact_text(report.strip()))
    if state.get("step_limit_exceeded"):
        return SpecialistOutcome(error=STEP_LIMIT_ERROR)
    messages = _state_messages(state)
    for message in reversed(messages):
        if isinstance(message, AIMessage):
            text = _message_text(message).strip()
            if text:
                return SpecialistOutcome(error=redactor.redact_text(text))
            break
    return SpecialistOutcome(error=_STOPPED_WITHOUT_FINISH)


def _message_text(message: AIMessage) -> str:
    content = message.content
    if isinstance(content, str):
        return content
    parts: list[str] = []
    for block in content:
        if isinstance(block, str):
            parts.append(block)
        elif block.get("type") == "text":
            text = block.get("text")
            if isinstance(text, str):
                parts.append(text)
    return "\n".join(parts)


def _token_counts(message: AIMessage) -> tuple[int, int]:
    usage = message.usage_metadata
    if not isinstance(usage, dict):
        return 0, 0
    return int(usage.get("input_tokens") or 0), int(usage.get("output_tokens") or 0)


async def _resolve_lead_subjects(store: Store, lead: Lead) -> tuple[StoredEntity, ...]:
    resolved: list[StoredEntity] = []
    seen: set[VanteId] = set()
    for subject_id in lead.subjects:
        entity = await store.get_entity(subject_id)
        if entity.id not in seen:
            seen.add(entity.id)
            resolved.append(entity)
    return tuple(resolved)


def _build_system_prompt(
    lead: Lead,
    subjects: Sequence[StoredEntity],
    capabilities: SpecialistCapabilities,
) -> str:
    specialist = capabilities.specialist
    starting = capabilities.starting_allowlist
    starting_names = {a.name for a in starting}
    lines = [
        specialist.prompt.strip(),
        "",
        "## Lead context",
        f"- Lead ID: {lead.id}",
        f"- Investigation: {lead.investigation}",
        f"- Rationale: {lead.rationale}",
        f"- Step limit: {specialist.max_steps}",
        "",
        "## Subject entities (only these may be passed to run_adapter)",
    ]
    for entity in subjects:
        lines.append(f"- {entity.id} ({entity.type.value}: {entity.value})")

    lines.append("")
    lines.append("## Effective allowlist for starting")
    if starting:
        for adapter in starting:
            accepts = ", ".join(sorted(t.value for t in adapter.accepts))
            lines.append(f"- {adapter.name} (scope: {adapter.scope.value}, accepts: {accepts})")
    else:
        lines.append("- (none)")

    unavailable = [a for a in capabilities.adapters if a.name not in starting_names]
    if unavailable:
        lines.append("")
        lines.append("## Unavailable adapters")
        for adapter in unavailable:
            lines.append(f"- {adapter.name}: {_unavailable_note(adapter)}")

    lines.extend(
        [
            "",
            "When finished, call `finish(report=...)` with a concise report citing vante IDs "
            "and evidence IDs. Do not propose leads; note suggested follow-ups in your report.",
        ]
    )
    return "\n".join(lines)


def _unavailable_note(adapter: AdapterCapability) -> str:
    if adapter.pullable:
        return f"image not pulled yet; run `vante tools pull {adapter.name}`"
    return adapter.reason or "unavailable"


def _initial_user_message(lead: Lead, subjects: Sequence[StoredEntity]) -> str:
    subject_list = ", ".join(f"{e.id} ({e.type.value}:{e.value})" for e in subjects)
    return (
        f"Investigate lead {lead.id} for investigation {lead.investigation!r}. "
        f"Rationale: {lead.rationale}. "
        f"Subjects: {subject_list}. "
        "Run appropriate allowlisted adapters on these subjects, inspect the graph if helpful, "
        "and call `finish(report=...)` when done."
    )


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


def _build_run_adapter_tool(
    *,
    project: Path,
    store: Store,
    lead: Lead,
    subjects: Sequence[StoredEntity],
    capabilities: SpecialistCapabilities,
    config: Config,
    registry: Registry,
    containers: ContainerCli | None,
    transport: httpx.AsyncBaseTransport | None,
    network: httpcore.AsyncNetworkBackend | None,
) -> BaseTool:
    starting_by_name = {a.name: a for a in capabilities.starting_allowlist}
    declared_by_name = {a.name: a for a in capabilities.adapters}
    allowed_subjects: dict[VanteId, StoredEntity] = {entity.id: entity for entity in subjects}

    async def run_adapter_tool(name: str, entity_ids: list[str]) -> str:
        redactor = process_redactor()
        if name not in starting_by_name:
            raise ToolException(
                redactor.redact_text(
                    _adapter_refusal(name, declared_by_name, sorted(starting_by_name))
                )
            )
        if not entity_ids:
            raise ToolException("entity_ids must contain at least one subject entity ID")

        requested = await _check_subject_entities(store, entity_ids, allowed_subjects)

        registered = registry.get(name)
        manifest = registered.manifest
        if manifest is None:
            raise ToolException(f"adapter {name!r} has no runnable manifest")

        eligible = [e for e in requested if e.type in manifest.accepts]
        skipped = [e for e in requested if e.type not in manifest.accepts]
        accepts_label = ", ".join(sorted(t.value for t in manifest.accepts))
        skipped_entries = [
            {
                "id": str(entity.id),
                "type": entity.type.value,
                "reason": f"{name} accepts {accepts_label}, not {entity.type.value}",
            }
            for entity in skipped
        ]

        if not eligible:
            payload: dict[str, Any] = {
                "adapter": name,
                "ran": False,
                "inputs": [],
                "evidence_ids": [],
                "new_entities_count": 0,
                "new_entity_ids": [],
                "merged_entities_count": 0,
                "claims_count": 0,
                "skipped": skipped_entries,
            }
            return redactor.redact_text(
                json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
            )

        results: list[AdapterRunResult] = []
        try:
            with redacting_errors():
                batches: list[list[VanteId]] = (
                    [[e.id for e in eligible]]
                    if manifest.batch or len(eligible) == 1
                    else [[e.id] for e in eligible]
                )
                for batch in batches:
                    result = await runner_run_adapter(
                        project,
                        name,
                        batch,
                        lead.investigation,
                        transport=transport,
                        network=network,
                        registry=registry,
                        containers=containers,
                        lead=lead.id,
                        store=store,
                        config=config,
                    )
                    results.append(result)
        except (RunnerError, AdapterRunError, IngestError, StoreError) as error:
            raise ToolException(redactor.redact_text(str(error))) from None

        return redactor.redact_text(_format_run_summary(name, eligible, results, skipped_entries))

    return StructuredTool.from_function(
        coroutine=run_adapter_tool,
        name="run_adapter",
        description=(
            "Run an allowlisted adapter on one or more of this lead's subject entity IDs. "
            "Stores the run's output through ingest, links the evidence to this lead, and "
            "returns a compact summary (counts and new entity IDs, never raw output). "
            "Subjects of an unsupported entity type are skipped and named."
        ),
        args_schema=_RunAdapterArgs,
        handle_tool_error=True,
        handle_validation_error=True,
    )


def _adapter_refusal(
    name: str,
    declared_by_name: dict[str, AdapterCapability],
    allowed: list[str],
) -> str:
    cap = declared_by_name.get(name)
    if cap is not None:
        if cap.pullable:
            return (
                f"adapter {name!r} is not on the effective allowlist for starting because its "
                f"image is not pulled yet; run `vante tools pull {name}`"
            )
        reason = cap.reason or "unavailable"
        return f"adapter {name!r} is not available for starting: {reason}"
    allowed_str = ", ".join(allowed) if allowed else "none"
    return (
        f"adapter {name!r} is outside the effective allowlist for starting; "
        f"allowed adapters: {allowed_str}"
    )


async def _check_subject_entities(
    store: Store,
    entity_ids: Sequence[str],
    allowed_subjects: dict[VanteId, StoredEntity],
) -> list[StoredEntity]:
    requested: list[StoredEntity] = []
    seen: set[VanteId] = set()
    refused: list[str] = []

    for raw in entity_ids:
        try:
            parsed = VanteId.parse(raw)
        except InvalidIdentifierError:
            refused.append(raw)
            continue
        if parsed.kind is not IdKind.ENTITY:
            refused.append(raw)
            continue
        try:
            entity = await store.get_entity(parsed)
        except UnknownIdError:
            refused.append(raw)
            continue
        if entity.id not in allowed_subjects:
            refused.append(raw)
            continue
        if entity.id not in seen:
            seen.add(entity.id)
            requested.append(allowed_subjects[entity.id])

    if refused:
        allowed_list = ", ".join(str(eid) for eid in allowed_subjects)
        bad_list = ", ".join(refused)
        raise ToolException(
            f"entity ID(s) outside this lead's subjects: {bad_list}. "
            f"Only this lead's subjects ({allowed_list}) may be passed to run_adapter; "
            "newly discovered entities become follow-up leads when this lead finishes."
        )
    return requested


def _format_run_summary(
    adapter_name: str,
    eligible: Sequence[StoredEntity],
    results: Sequence[AdapterRunResult],
    skipped_entries: list[dict[str, str]],
) -> str:
    new_ids: list[VanteId] = []
    seen_new: set[VanteId] = set()
    merged_ids: set[VanteId] = set()
    evidence_ids: list[str] = []
    claims_count = 0

    for result in results:
        evidence_ids.append(str(result.summary.evidence))
        claims_count += len(result.summary.claims)
        for eid in result.summary.new_entities:
            if eid not in seen_new:
                seen_new.add(eid)
                new_ids.append(eid)
        merged_ids.update(result.summary.merged_entities)

    payload: dict[str, Any] = {
        "adapter": adapter_name,
        "ran": True,
        "inputs": [str(e.id) for e in eligible],
        "evidence_ids": evidence_ids,
        "new_entities_count": len(new_ids),
        "new_entity_ids": [str(eid) for eid in new_ids[:MAX_CITED_IDS]],
        "merged_entities_count": len(merged_ids),
        "claims_count": claims_count,
    }
    if len(new_ids) > MAX_CITED_IDS:
        payload["new_entities_truncated"] = len(new_ids) - MAX_CITED_IDS
    if skipped_entries:
        payload["skipped"] = skipped_entries
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
