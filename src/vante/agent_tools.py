"""Agent tools: the framework-free operations agents use to reach the knowledge base.

This module holds the graph queries. `AgentTools` is bound to one store and one
investigation. It imports nothing from LangChain or LangGraph; `vante.agents` wraps its methods
as LangChain tools (ADR-0005). Agents get structured knowledge through these graph queries
rather than retrieval (ADR-0012).
"""

import asyncio
import json
import re
from collections.abc import Callable, Generator, Iterable, Sequence, Sized
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from vante.export import serialize_evidence, serialize_snapshots
from vante.schema import (
    HARD_IDENTIFIER_TYPES,
    EntityType,
    IdKind,
    InvalidIdentifierError,
    RelationType,
    VanteId,
    normalized_key,
)
from vante.store import (
    AdapterRun,
    Evidence,
    EvidenceKind,
    Lead,
    LeadState,
    Relation,
    Store,
    StoredEntity,
    StoredRelation,
    UnknownIdError,
)

ARTIFACT_PAGE_SIZE = 4000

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

_OR_A_RELATION = ", or a relation in the form `e1 -[owns]-> e5`"

_KIND_NAMES = {
    IdKind.ENTITY: ("an entity", "e42"),
    IdKind.EVIDENCE: ("an evidence", "v103"),
    IdKind.CLAIM: ("a claim", "c7"),
    IdKind.LEAD: ("a lead", "l12"),
}


class AgentToolError(Exception):
    """A tool can't answer, with a message written for the agent that called it."""


class AgentTools:
    """The graph queries for one investigation's agents: entities, relations, evidence and leads.

    The entity, relation and evidence queries see the whole project's knowledge base; the lead
    queries see only the bound investigation's leads. Every method takes and returns vante IDs
    as text, returns a `ToolResult` and raises `AgentToolError` with a message for the agent
    when it can't answer.
    A list longer than `max_results` is cut there, and the result's `truncated` field names the
    call, with an offset, that lists the next page; a list of IDs inside a listed item is cut at
    `MAX_CITED_IDS`, and a `<list>_truncated` field next to it names that call. An offset past
    the end of a list gets a note in the same field saying how long the list is.

    The notes are written for the model, so they name the LangChain tools `vante.agents` makes
    of these methods, with those tools' argument names, such as `find_entities(type=...)`.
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
        self, entity_type: EntityType | None = None, text: str | None = None, offset: int = 0
    ) -> ToolResult:
        """Current entities of `entity_type` whose value contains `text`.

        `text` matches the value or the normalized key as a substring, ignoring case. A hard
        identifier is also found however `text` spells it, such as a phone number written with
        spaces or a domain with a trailing dot; those matches come first, the substring matches
        follow oldest first. `offset` skips that many matches, to page through them.
        """
        _check_offset(offset)
        spelled = await self._hard_identifiers(entity_type, text)
        substring = await self._store.list_entities(
            entity_type=entity_type,
            query=text,
            limit=offset + self._max_results + 1,
        )
        seen = {entity.id for entity in spelled}
        entities = spelled + [entity for entity in substring if entity.id not in seen]
        result: ToolResult = {}
        shown = entities[offset : offset + self._max_results]
        result["entities"] = [_entity(entity) for entity in shown]
        if offset and offset >= len(entities):
            result["truncated"] = _past_end(offset, len(entities), "matching entities")
        elif len(entities) > offset + len(shown):
            call = _call(
                "find_entities",
                type=None if entity_type is None else entity_type.value,
                text=text,
                offset=offset + len(shown),
            )
            result["truncated"] = (
                f"Showing entities {_span(offset, shown)}; more match. Call {call} for the "
                "next page, or narrow the search with type or text."
            )
        return result

    async def _hard_identifiers(
        self, entity_type: EntityType | None, text: str | None
    ) -> list[StoredEntity]:
        """The entities whose normalized key is `text`'s, for each hard type it is valid as."""
        if text is None:
            return []
        types = HARD_IDENTIFIER_TYPES if entity_type is None else {entity_type}
        found: list[StoredEntity] = []
        for candidate in sorted(types & HARD_IDENTIFIER_TYPES):
            try:
                normalized_key(candidate, text)
            except InvalidIdentifierError:
                continue
            found += await self._store.find_entities(candidate, text)
        return found

    async def neighbors(
        self, entity_id: str, relation: RelationType | None = None, offset: int = 0
    ) -> ToolResult:
        """The relations from and to an entity, optionally of one type, and their other ends.

        Follows a redirect and says so in `redirected`. Relations are cited as
        `e1 -[owns]-> e5`, the form `evidence_for` takes. `offset` skips that many relations,
        to page through them; `neighbors` lists the other ends of the listed relations only.
        """
        _check_offset(offset)
        asked = _parse_id(entity_id, IdKind.ENTITY)
        with _unknown_ids():
            subgraph = await self._store.neighbors(
                asked, relation_types=None if relation is None else [relation]
            )
        root = subgraph.root
        result: ToolResult = {"entity": _entity(root)}
        _note_redirects(result, [(asked, root.id)])
        relations = _page(
            result,
            "relations",
            subgraph.relations,
            offset,
            self._max_results,
            _relation,
            lambda next_offset: _call(
                "neighbors",
                entity_id=str(root.id),
                relation=None if relation is None else relation.value,
                offset=next_offset,
            ),
        )
        ends = {end for r in relations for end in (r.source, r.target)} - {root.id}
        result["neighbors"] = [_entity(e) for e in subgraph.entities if e.id in ends]
        return result

    async def evidence_for(self, item: str, offset: int = 0) -> ToolResult:
        """The evidence an entity (`e42`) or a relation (`e1 -[owns]-> e5`) rests on, oldest first.

        Follows redirects on the entity or the relation's ends and says so in `redirected`.
        `offset` skips that many records, to page through them.
        """
        _check_offset(offset)
        match = _RELATION.fullmatch(item)
        with _unknown_ids():
            if match is None:
                asked = _parse_id(item, IdKind.ENTITY, _OR_A_RELATION)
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
        cited = result["item"]
        _page(
            result,
            "evidence",
            records,
            offset,
            self._max_results,
            _evidence,
            lambda next_offset: _call("evidence_for", item=cited, offset=next_offset),
            what="evidence records",
        )
        return result

    async def read_artifact(
        self, evidence_id: str, offset: int = 0, artifact: int = 0
    ) -> ToolResult:
        """Read a page of UTF-8 plain text, by character offset and plain-text artifact index."""
        _check_offset(offset)
        _check_offset(artifact, "artifact")
        asked = _parse_id(evidence_id, IdKind.EVIDENCE)
        with _unknown_ids():
            record = (await self._store.get_evidence(asked)).record
            refs = (
                [
                    ref
                    for ref in record.artifacts
                    if ref.media_type.partition(";")[0].strip().lower() == "text/plain"
                ]
                if isinstance(record, AdapterRun)
                else []
            )
            if artifact >= len(refs):
                raise AgentToolError(f"{asked} has no extracted text at index {artifact}")
            ref = refs[artifact]
            path = self._store.artifact_path(ref.sha256)
        try:
            page = await asyncio.to_thread(_text_page, path, offset)
        except (OSError, UnicodeError) as error:
            raise AgentToolError(f"Cannot read UTF-8 text for {asked}") from error
        result: ToolResult = {
            "evidence_id": str(asked),
            "sha256": ref.sha256,
            "untrusted_text": page[:ARTIFACT_PAGE_SIZE],
        }
        if len(page) > ARTIFACT_PAGE_SIZE:
            result["truncated"] = _call(
                "read_artifact",
                evidence_id=str(asked),
                offset=offset + ARTIFACT_PAGE_SIZE,
                artifact=artifact or None,
            )
        elif artifact + 1 < len(refs):
            result["truncated"] = _call(
                "read_artifact", evidence_id=str(asked), artifact=artifact + 1
            )
        return result

    async def open_leads(self, offset: int = 0) -> ToolResult:
        """The investigation's open leads, oldest first, without reports or errors.

        `offset` skips that many leads, to page through them.
        """
        _check_offset(offset)
        with _unknown_ids():
            leads = await self._store.list_leads(self._investigation, state=OPEN_LEAD_STATES)
        result: ToolResult = {}
        _page(
            result,
            "leads",
            leads,
            offset,
            self._max_results,
            lambda lead: _lead(lead, 0, MAX_CITED_IDS),
            lambda next_offset: _call("open_leads", offset=next_offset),
            what="open leads",
        )
        return result

    async def get_lead(
        self, lead_id: str, subjects_offset: int = 0, runs_offset: int = 0
    ) -> ToolResult:
        """One of the investigation's leads in any state, with its report or error and runs.

        `subjects_offset` and `runs_offset` skip that many subjects or runs, to page through
        them.
        """
        _check_offset(subjects_offset, "subjects_offset")
        _check_offset(runs_offset, "runs_offset")
        asked = _parse_id(lead_id, IdKind.LEAD)
        with _unknown_ids():
            lead = await self._store.get_lead(asked)
        if lead.investigation != self._investigation:
            raise AgentToolError(f"no lead {asked} in this investigation")
        result = _lead(lead, subjects_offset, self._max_results)
        if lead.result_summary is not None:
            result["report"] = lead.result_summary
        if lead.error is not None:
            result["error"] = lead.error
        _page(
            result,
            "runs",
            lead.runs,
            runs_offset,
            self._max_results,
            str,
            lambda next_offset: _call("get_lead", lead_id=str(lead.id), runs_offset=next_offset),
            note="runs_truncated",
        )
        return result


def _text_page(path: Path, offset: int) -> str:
    """Bound memory even for a large offset. One extra character signals another page."""
    with path.open(encoding="utf-8", newline="") as stream:
        while offset:
            chunk = stream.read(min(offset, 65536))
            if not chunk:
                return ""
            offset -= len(chunk)
        return stream.read(ARTIFACT_PAGE_SIZE + 1)


def _page[T](
    result: ToolResult,
    key: str,
    items: Sequence[T],
    offset: int,
    limit: int,
    describe: Callable[[T], Any],
    next_call: Callable[[int], str],
    *,
    what: str | None = None,
    note: str = "truncated",
) -> Sequence[T]:
    """List at most `limit` items from `offset` under `key` and return them.

    When more items follow, `note` names the call that lists them: `next_call(next_offset)`.
    """
    shown = items[offset : offset + limit]
    result[key] = [describe(item) for item in shown]
    if offset and offset >= len(items):
        result[note] = _past_end(offset, len(items), what or key)
    elif offset + len(shown) < len(items):
        result[note] = (
            f"Showing {what or key} {_span(offset, shown)} of {len(items)}. "
            f"Call {next_call(offset + len(shown))} for the next page."
        )
    return shown


def _past_end(offset: int, total: int, what: str) -> str:
    return f"Offset {offset} is past the end: {total} {what} in total."


def _check_offset(offset: int, name: str = "offset") -> None:
    if offset < 0:
        raise AgentToolError(f"{name} must be 0 or more, got {offset}")


def _span(offset: int, shown: Sized) -> str:
    """The 1-based positions of a page's items, such as `51-100`."""
    return f"{offset + 1}-{offset + len(shown)}"


def _call(tool: str, **arguments: str | int | None) -> str:
    """A tool call as a truncation note names it: `neighbors(entity_id="e1", offset=50)`."""
    given = ", ".join(
        f"{name}={json.dumps(value, ensure_ascii=False)}"
        for name, value in arguments.items()
        if value is not None
    )
    return f"{tool}({given})"


@contextmanager
def _unknown_ids() -> Generator[None]:
    """Turn the store's unknown-ID errors into answers the agent can act on."""
    try:
        yield
    except UnknownIdError as error:
        raise AgentToolError(str(error)) from error


def _parse_id(text: str, kind: IdKind, alternative: str = "") -> VanteId:
    """Parse an ID of `kind`; if it isn't one, say what to give instead, with an example.

    `alternative` names another form the tool takes, such as a relation.
    """
    name, example = _KIND_NAMES[kind]
    wanted = f"give {name} ID such as {example}{alternative}"
    try:
        parsed = VanteId.parse(text.strip())
    except ValueError as error:
        raise AgentToolError(f"{error}; {wanted}") from error
    if parsed.kind is not kind:
        raise AgentToolError(f"{parsed} is {_KIND_NAMES[parsed.kind][0]} ID; {wanted}")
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


def _cite(relation: Relation | StoredRelation) -> str:
    return f"{relation.source} -[{relation.type.value}]-> {relation.target}"


def _relation(relation: StoredRelation) -> ToolResult:
    result: ToolResult = {"relation": _cite(relation)}
    if relation.attributes:
        result["attributes"] = relation.attributes
    _cite_evidence(result, _cite(relation), relation.evidence)
    return result


def _entity(entity: StoredEntity) -> ToolResult:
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
    _page(
        result,
        "evidence",
        evidence,
        0,
        MAX_CITED_IDS,
        str,
        lambda next_offset: _call("evidence_for", item=item, offset=next_offset),
        note="evidence_truncated",
    )


def _evidence(evidence: Evidence) -> ToolResult:
    """The export's view of the record (endpoint redacted, times in UTC), trimmed for an agent."""
    exported = serialize_evidence(evidence)
    keys = _ADAPTER_RUN_KEYS if evidence.kind is EvidenceKind.ADAPTER_RUN else _ANALYST_INPUT_KEYS
    return {key: exported[key] for key in keys}


def _lead(lead: Lead, subjects_offset: int, max_subjects: int) -> ToolResult:
    result: ToolResult = {
        "id": str(lead.id),
        "state": lead.state.value,
        "specialist": lead.specialist,
    }
    _page(
        result,
        "subjects",
        lead.subjects,
        subjects_offset,
        max_subjects,
        str,
        lambda next_offset: _call("get_lead", lead_id=str(lead.id), subjects_offset=next_offset),
        note="subjects_truncated",
    )
    result |= {
        "rationale": lead.rationale,
        "scope": lead.scope.value,
        "proposed_by": lead.proposed_by.value,
        "depth": lead.depth,
    }
    return result
