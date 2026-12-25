"""How a tool describes what is stored: entities, relations, evidence and leads."""

from collections.abc import Iterable, Sequence

from vante.agent_tools._paging import Page, ToolResult, add_note, call
from vante.export import serialize_evidence, serialize_snapshots
from vante.schema import VanteId
from vante.store import (
    Evidence,
    EvidenceKind,
    Lead,
    Relation,
    StoredEntity,
    StoredRelation,
)

MAX_CITED_IDS = 10
"""How many IDs a list inside a listed item cites, such as an entity's evidence."""

_ANALYST_INPUT_KEYS = ("id", "kind", "recorded_at", "investigation", "description")
"""What an agent sees of an analyst input: all of it."""

_ADAPTER_RUN_KEYS = (
    "id",
    "kind",
    "recorded_at",
    "investigation",
    "adapter",
    "adapter_version",
    "started_at",
    "egress",
    "endpoint",
    "exit_status",
    "artifacts",
)
"""What an agent sees of an adapter run.

The command line is left out for size, and `contract_version`, `image_digest` and `ended_at`
because they don't help an agent decide what to do next; `vante export` keeps all of it.
"""


def note_redirects(
    result: ToolResult, asked_and_current: Iterable[tuple[VanteId, VanteId]]
) -> None:
    """Say in `redirected` which asked-for IDs were merged into the entity answered for."""
    notes = [
        f"{asked} was merged into {current}; this answers for {current}."
        for asked, current in asked_and_current
        if asked != current
    ]
    if notes:
        result["redirected"] = " ".join(notes)


def cite(relation: Relation | StoredRelation) -> str:
    return f"{relation.source} -[{relation.type.value}]-> {relation.target}"


def describe_relation(relation: StoredRelation) -> ToolResult:
    result: ToolResult = {"relation": cite(relation)}
    if relation.attributes:
        result["attributes"] = relation.attributes
    _cite_evidence(result, cite(relation), relation.evidence)
    return result


def describe_entity(entity: StoredEntity) -> ToolResult:
    result: ToolResult = {
        "id": str(entity.id),
        "type": entity.type.value,
        "value": entity.value,
    }
    if entity.attributes:
        result["attributes"] = entity.attributes
    if snapshots := serialize_snapshots(entity):
        result["snapshots"] = snapshots
    _cite_evidence(result, str(entity.id), entity.evidence)
    return result


def _cite_evidence(result: ToolResult, item: str, evidence: Sequence[VanteId]) -> None:
    """Cite the first `MAX_CITED_IDS` evidence IDs; a note names the call that lists the rest."""
    page = Page(evidence, 0, MAX_CITED_IDS)
    result["evidence"] = [str(e) for e in page.shown]
    note = page.note(
        "evidence", lambda next_offset: call("evidence_for", item=item, offset=next_offset)
    )
    add_note(result, note, "evidence_truncated")


def describe_evidence(evidence: Evidence) -> ToolResult:
    """The export's view of the record (endpoint redacted, times in UTC), trimmed for an agent."""
    exported = serialize_evidence(evidence)
    keys = _ADAPTER_RUN_KEYS if evidence.kind is EvidenceKind.ADAPTER_RUN else _ANALYST_INPUT_KEYS
    return {key: exported[key] for key in keys}


def describe_lead(lead: Lead, subjects_offset: int, max_subjects: int) -> ToolResult:
    subjects = Page(lead.subjects, subjects_offset, max_subjects)
    result: ToolResult = {
        "id": str(lead.id),
        "state": lead.state.value,
        "specialist": lead.specialist,
        "subjects": [str(s) for s in subjects.shown],
    }
    note = subjects.note(
        "subjects",
        lambda next_offset: call("get_lead", lead_id=str(lead.id), subjects_offset=next_offset),
    )
    add_note(result, note, "subjects_truncated")
    result |= {
        "rationale": lead.rationale,
        "scope": lead.scope.value,
        "proposed_by": lead.proposed_by.value,
        "depth": lead.depth,
    }
    return result
