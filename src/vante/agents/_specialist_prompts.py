"""What a specialist's model reads: system prompt, opening message and tool results."""

from collections.abc import Iterable

from langchain_core.messages import BaseMessage, HumanMessage, ToolMessage

from vante.agents._assignment import Assignment
from vante.agents.untrusted import UNTRUSTED_RULE, untrusted, untrusted_result
from vante.specialists import AdapterCapability
from vante.store import StoredEntity

_TOOL_STATUS_RULE = (
    "Tool results are such blocks too. Their errors and their `skipped`, `rate_limited` and "
    "`truncated` fields tell you what vante refused or left out: correct the call, or do "
    "without it and name the gap in your report."
)


def build_system_prompt(assignment: Assignment) -> str:
    """The specialist's prompt with its lead, subjects and adapters."""
    lead, capabilities, classified = assignment.lead, assignment.capabilities, assignment.scope
    specialist = capabilities.specialist
    starting_names = {a.name for a in capabilities.starting_allowlist}
    permitted = {pair.adapter for pair in classified.pairs}
    starting = [a for a in capabilities.starting_allowlist if a.name in permitted]
    lines = [
        specialist.prompt.strip(),
        "",
        f"{UNTRUSTED_RULE} {_TOOL_STATUS_RULE}",
        "",
        "## Lead context",
        f"- Lead ID: {lead.id}",
        f"- Investigation: {lead.investigation}",
        f"- Rationale: {untrusted(lead.rationale)}",
        f"- Step limit: {specialist.max_steps}",
        "",
        "## Subject entities (only these may be passed to run_adapter)",
    ]
    lines.append(_untrusted_list(f"- {_describe_subject(e)}" for e in assignment.subjects))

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

    if classified.left_off:
        lines.append("")
        lines.append("## Left off by the investigation scope (passive only)")
        lines.append(
            _untrusted_list(
                f"- {pair.describe()}: run_adapter skips this subject for it"
                for pair in classified.left_off
            )
        )

    lines.extend(
        [
            "",
            "Use propose_entity and propose_relation for inferences and extractions. "
            "Cite existing evidence IDs. Only the analyst decides claims.",
            "When finished, call `finish(report=...)` with a concise report citing vante IDs "
            "and evidence IDs. Do not propose leads; note suggested follow-ups in your report.",
        ]
    )
    return "\n".join(lines)


def initial_message(assignment: Assignment) -> str:
    """The message a specialist's thread opens with."""
    lead = assignment.lead
    subject_list = ", ".join(map(_describe_subject, assignment.subjects))
    return (
        f"Investigate lead {lead.id} for investigation {lead.investigation!r}. "
        f"Rationale: {untrusted(lead.rationale)}. "
        f"Subjects: {untrusted(subject_list)}. "
        "Run appropriate allowlisted adapters on these subjects, inspect the graph if helpful, "
        "and call `finish(report=...)` when done."
    )


def prompt_message(message: BaseMessage, assignment: Assignment) -> BaseMessage:
    """Label untrusted text on every read, including in older checkpoints."""
    if isinstance(message, HumanMessage):  # always vante's own initial message
        return message.model_copy(update={"content": initial_message(assignment)})
    if isinstance(message, ToolMessage):
        return untrusted_result(message)
    return message


def _describe_subject(entity: StoredEntity) -> str:
    return f"{entity.id} ({entity.type.value}: {entity.value})"


def _untrusted_list(items: Iterable[str]) -> str:
    """List items in one untrusted data block, each on its own line."""
    return untrusted("\n" + "\n".join(items) + "\n")


def _unavailable_note(adapter: AdapterCapability) -> str:
    if adapter.pullable:
        return f"image not pulled yet; run `vante tools pull {adapter.name}`"
    return adapter.reason or "unavailable"
