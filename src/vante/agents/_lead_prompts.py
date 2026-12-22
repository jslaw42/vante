"""What the lead agent's model reads: system prompt, recent messages, reports and brief request."""

from collections import Counter
from collections.abc import Sequence

from langchain_core.messages import BaseMessage, HumanMessage, SystemMessage, ToolMessage

from vante.agent_tools import OPEN_LEAD_STATES
from vante.agents.untrusted import UNTRUSTED_RULE, untrusted, untrusted_result
from vante.redaction import process_redactor
from vante.specialists import SpecialistCapabilities
from vante.store import Investigation, Lead, LeadState, Store, StoredEntity
from vante.store.models import CLAIM_CONFIRMED, CLAIM_REJECTED

_BRIEF_ENTITY_LIMIT = 50
_BRIEF_OPEN_LEAD_LIMIT = 50
# Keep this prefix stable to recognize report deliveries in existing checkpoints.
_REPORT_HEADER = (
    "Specialist report turn: the following finished leads have not been delivered yet.\n"
    "Review their reports, inspect the knowledge base with your graph tools if helpful, "
    "propose any worthwhile follow-up leads with `propose_lead`, and write a short summary "
    "for the analyst of what changed.\n\n"
)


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


async def build_system_prompt(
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


def trim_messages(messages: Sequence[BaseMessage], max_messages: int) -> list[BaseMessage]:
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


def prompt_message(message: BaseMessage) -> BaseMessage:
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


async def claim_decisions(store: Store, investigation: str, after: int) -> tuple[int, str]:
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


def format_report_delivery(leads: Sequence[Lead]) -> str:
    reports = "\n\n".join(_format_lead_report(lead) for lead in leads)
    return _REPORT_HEADER + process_redactor().redact_text(reports)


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


async def build_brief_messages(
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
