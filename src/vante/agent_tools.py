"""Agent tools: the framework-free queries agents read the knowledge base through.

`AgentTools` is bound to one store and one investigation. It imports nothing from LangChain
or LangGraph; `vante.agents` wraps its methods as LangChain tools (ADR-0005). Agents get
structured knowledge through these graph queries rather than retrieval (ADR-0012).
"""

import re
from collections.abc import Callable, Generator, Iterable, Sequence
from contextlib import contextmanager
from typing import Any

from vante.export import serialize_evidence
from vante.schema import EntityType, IdKind, RelationType, VanteId
from vante.store import (
    Evidence,
    Lead,
    LeadState,
    Relation,
    Store,
    StoredEntity,
    StoredRelation,
    UnknownIdError,
)

DEFAULT_MAX_RESULTS = 50
"""How many items one tool result lists before it truncates and says so."""

type ToolResult = dict[str, Any]
"""A tool's answer: plain JSON-serializable data that cites vante IDs."""

_RELATION = re.compile(r"\s*(\w+)\s*-\[\s*(\w+)\s*\]->\s*(\w+)\s*")
"""A relation as tools cite it: `e1 -[owns]-> e5`."""

OPEN_LEAD_STATES = (LeadState.PROPOSED, LeadState.APPROVED, LeadState.RUNNING, LeadState.FAILED)
"""An open lead is not yet done or dismissed; a failed one waits to be approved again."""

MAX_CITED_IDS = 10
"""How many IDs a list inside a listed item cites, such as an entity's evidence."""

_EVIDENCE_KEYS = (
    "id",
    "kind",
    "recorded_at",
    "investigation",
    "description",
    "adapter",
    "adapter_version",
    "started_at",
    "egress",
    "endpoint",
    "exit_status",
    "artifacts",
)
"""What an agent sees of an evidence record. The full command line is left out for size."""

_EVIDENCE_FOR_LISTS_ALL = "evidence_for lists them all"

_KIND_NAMES = {
    IdKind.ENTITY: ("an entity", "e42"),
    IdKind.EVIDENCE: ("an evidence", "v103"),
    IdKind.CLAIM: ("a claim", "c7"),
    IdKind.LEAD: ("a lead", "l12"),
}


class AgentToolError(Exception):
    """A tool can't answer, with a message written for the agent that called it."""


class AgentTools:
    """Read-only graph and lead queries for one investigation's agents.

    The graph queries see the whole project's knowledge base; the lead queries see only the
    bound investigation's leads. Every method takes and returns vante IDs as text, returns a
    `ToolResult` and raises `AgentToolError` with a message for the agent when it can't answer.
    A list longer than `max_results` is cut there, and the result's `truncated` field says so;
    a list of IDs inside a listed item is cut at `MAX_CITED_IDS`, and a `<list>_truncated`
    field next to it says so.
    """

    def __init__(
        self, store: Store, investigation: str, *, max_results: int = DEFAULT_MAX_RESULTS
    ) -> None:
        if max_results < 1:
            raise ValueError(f"max_results must be at least 1, got {max_results}")
        self._store = store
        self._investigation = investigation
        self._max_results = max_results

    @property
    def max_results(self) -> int:
        """How many items one result lists before it truncates and says so."""
        return self._max_results

    async def find_entities(
        self, entity_type: EntityType | None = None, text: str | None = None
    ) -> ToolResult:
        """Current entities, oldest first, of `entity_type` and whose value contains `text`.

        `text` matches the value or the normalized key as a substring, ignoring case.
        """
        entities = await self._store.list_entities(
            entity_type=entity_type, query=text, limit=self._max_results + 1
        )
        result: ToolResult = {}
        self._cap(
            result,
            "entities",
            entities,
            _entity,
            f"Showing the first {self._max_results} entities; more match. "
            "Narrow the search with type or text.",
        )
        return result

    async def neighbors(self, entity_id: str, relation: RelationType | None = None) -> ToolResult:
        """The relations from and to an entity, optionally of one type, and their other ends.

        Follows a redirect and says so in `redirected`. Relations are cited as
        `e1 -[owns]-> e5`, the form `evidence_for` takes.
        """
        asked = _parse_id(entity_id, IdKind.ENTITY)
        with _unknown_ids():
            subgraph = await self._store.neighbors(
                asked, relation_types=None if relation is None else [relation]
            )
        root = subgraph.root
        result: ToolResult = {"entity": _entity(root)}
        _note_redirects(result, [(asked, root.id)])
        relations = self._cap(
            result,
            "relations",
            subgraph.relations,
            _relation,
            f"Showing the first {self._max_results} relations; more exist. "
            "Narrow the query with relation.",
        )
        ends = {end for r in relations for end in (r.source, r.target)} - {root.id}
        result["neighbors"] = [_entity(e) for e in subgraph.entities if e.id in ends]
        return result

    async def evidence_for(self, item: str) -> ToolResult:
        """The evidence an entity (`e42`) or a relation (`e1 -[owns]-> e5`) rests on, oldest first.

        Follows redirects on the entity or the relation's ends and says so in `redirected`.
        """
        match = _RELATION.fullmatch(item)
        with _unknown_ids():
            if match is None:
                asked = _parse_id(item, IdKind.ENTITY)
                entity = await self._store.get_entity(asked)
                result: ToolResult = {"item": str(entity.id)}
                _note_redirects(result, [(asked, entity.id)])
                records = await self._store.evidence_for(entity.id)
            else:
                relation_type = _relation_type(match[2])
                ends = [_parse_id(match[n], IdKind.ENTITY) for n in (1, 3)]
                source, target = [(await self._store.get_entity(end)).id for end in ends]
                relation = Relation(relation_type, source, target)
                result = {"item": _cite(relation)}
                _note_redirects(result, zip(ends, (source, target), strict=True))
                records = await self._store.evidence_for(relation)
        self._cap(
            result,
            "evidence",
            records,
            _evidence,
            f"Showing the first {self._max_results} evidence records of {len(records)}.",
        )
        return result

    async def open_leads(self) -> ToolResult:
        """The investigation's open leads, oldest first, without reports or errors."""
        with _unknown_ids():
            leads = await self._store.list_leads(self._investigation, state=OPEN_LEAD_STATES)
        result: ToolResult = {}
        self._cap(
            result,
            "leads",
            leads,
            lambda lead: _lead(lead, MAX_CITED_IDS, "get_lead lists more"),
            f"Showing the oldest {self._max_results} of {len(leads)} open leads.",
        )
        return result

    async def get_lead(self, lead_id: str) -> ToolResult:
        """One of the investigation's leads in any state, with its report or error and runs."""
        asked = _parse_id(lead_id, IdKind.LEAD)
        with _unknown_ids():
            lead = await self._store.get_lead(asked)
        if lead.investigation != self._investigation:
            raise AgentToolError(f"no lead {asked} in this investigation")
        result = _lead(lead, self._max_results)
        if lead.estimated_cost_usd is not None:
            result["estimated_cost_usd"] = lead.estimated_cost_usd
        if lead.result_summary is not None:
            result["report"] = lead.result_summary
        if lead.error is not None:
            result["error"] = lead.error
        _cite_ids(result, "runs", lead.runs, self._max_results)
        return result

    def _cap[T](
        self,
        result: ToolResult,
        key: str,
        items: Sequence[T],
        describe: Callable[[T], ToolResult],
        note: str,
    ) -> Sequence[T]:
        """List the first `max_results` items under `key`; if there are more, say `note`.

        Returns the items it listed.
        """
        shown = items[: self._max_results]
        result[key] = [describe(item) for item in shown]
        if len(items) > self._max_results:
            result["truncated"] = note
        return shown


@contextmanager
def _unknown_ids() -> Generator[None]:
    """Turn the store's unknown-ID errors into answers the agent can act on."""
    try:
        yield
    except UnknownIdError as error:
        raise AgentToolError(str(error)) from error


def _parse_id(text: str, kind: IdKind) -> VanteId:
    try:
        parsed = VanteId.parse(text.strip())
    except ValueError as error:
        raise AgentToolError(str(error)) from error
    if parsed.kind is not kind:
        name, example = _KIND_NAMES[kind]
        raise AgentToolError(
            f"{parsed} is {_KIND_NAMES[parsed.kind][0]} ID; give {name} ID such as {example}"
        )
    return parsed


def _relation_type(text: str) -> RelationType:
    try:
        return RelationType(text)
    except ValueError:
        known = ", ".join(t.value for t in RelationType)
        raise AgentToolError(f"unknown relation type {text!r}; use one of: {known}") from None


def _note_redirects(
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


def _cite_ids(
    result: ToolResult, key: str, ids: Sequence[VanteId], limit: int, where: str = ""
) -> None:
    """Cite up to `limit` IDs under `key`; when there are more, `<key>_truncated` says so."""
    result[key] = [str(i) for i in ids[:limit]]
    if len(ids) > limit:
        shown = f"Showing {limit} of {len(ids)}"
        result[f"{key}_truncated"] = f"{shown}; {where}." if where else f"{shown}."


def _cite(relation: Relation | StoredRelation) -> str:
    return f"{relation.source} -[{relation.type.value}]-> {relation.target}"


def _relation(relation: StoredRelation) -> ToolResult:
    result: ToolResult = {"relation": _cite(relation)}
    _cite_ids(result, "evidence", relation.evidence, MAX_CITED_IDS, _EVIDENCE_FOR_LISTS_ALL)
    return result


def _entity(entity: StoredEntity) -> ToolResult:
    result: ToolResult = {
        "id": str(entity.id),
        "type": entity.type.value,
        "value": entity.value,
    }
    _cite_ids(result, "evidence", entity.evidence, MAX_CITED_IDS, _EVIDENCE_FOR_LISTS_ALL)
    return result


def _evidence(evidence: Evidence) -> ToolResult:
    """The export's view of the record (endpoint redacted, times in UTC), trimmed for an agent."""
    exported = serialize_evidence(evidence)
    return {key: exported[key] for key in _EVIDENCE_KEYS if key in exported}


def _lead(lead: Lead, max_subjects: int, where: str = "") -> ToolResult:
    result: ToolResult = {
        "id": str(lead.id),
        "state": lead.state.value,
        "specialist": lead.specialist,
    }
    _cite_ids(result, "subjects", lead.subjects, max_subjects, where)
    result |= {
        "rationale": lead.rationale,
        "scope": lead.scope.value,
        "proposed_by": lead.proposed_by.value,
        "depth": lead.depth,
    }
    return result
