"""`AgentTools`: the tools' methods, each answering one question an agent asks."""

import asyncio
import re
from pathlib import Path

from vante.agent_tools._answers import (
    MAX_CITED_IDS,
    cite,
    describe_entity,
    describe_evidence,
    describe_lead,
    describe_relation,
    note_redirects,
)
from vante.agent_tools._paging import Page, ToolResult, add_note, call, past_end, span
from vante.agent_tools._requests import (
    AgentToolError,
    asked_relation_type,
    check_offset,
    parse_asked_id,
    unknown_ids,
)
from vante.schema import (
    HARD_IDENTIFIER_TYPES,
    EntityType,
    IdKind,
    InvalidIdentifierError,
    RelationType,
    normalized_key,
)
from vante.store import AdapterRun, LeadState, Relation, Store, StoredEntity

ARTIFACT_PAGE_SIZE = 4000

DEFAULT_MAX_RESULTS = 50
"""How many items one tool result lists before it truncates and says so."""

_RELATION = re.compile(r"\s*(\w+)\s*-\[\s*(\w+)\s*\]->\s*(\w+)\s*")
"""A relation as tools cite it: `e1 -[owns]-> e5`."""

OPEN_LEAD_STATES = (LeadState.PROPOSED, LeadState.APPROVED, LeadState.RUNNING, LeadState.FAILED)
"""An open lead is not yet done or dismissed; a failed one waits to be approved again."""

_OR_A_RELATION = ", or give a relation in the form `e1 -[owns]-> e5`"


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
        check_offset(offset)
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
        result["entities"] = [describe_entity(entity) for entity in shown]
        if offset and offset >= len(entities):
            result["truncated"] = past_end(offset, len(entities), "matching entities")
        elif len(entities) > offset + len(shown):
            next_page = call(
                "find_entities",
                type=None if entity_type is None else entity_type.value,
                text=text,
                offset=offset + len(shown),
            )
            result["truncated"] = (
                f"Showing entities {span(offset, shown)}; more match. Call {next_page} for the "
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
        check_offset(offset)
        asked = parse_asked_id(entity_id, IdKind.ENTITY)
        with unknown_ids():
            subgraph = await self._store.neighbors(
                asked, relation_types=None if relation is None else [relation]
            )
        root = subgraph.root
        result: ToolResult = {"entity": describe_entity(root)}
        note_redirects(result, [(asked, root.id)])
        page = Page(subgraph.relations, offset, self._max_results)
        result["relations"] = [describe_relation(r) for r in page.shown]
        note = page.note(
            "relations",
            lambda next_offset: call(
                "neighbors",
                entity_id=str(root.id),
                relation=None if relation is None else relation.value,
                offset=next_offset,
            ),
        )
        add_note(result, note)
        ends = {end for r in page.shown for end in (r.source, r.target)} - {root.id}
        result["neighbors"] = [describe_entity(e) for e in subgraph.entities if e.id in ends]
        return result

    async def evidence_for(self, item: str, offset: int = 0) -> ToolResult:
        """The evidence an entity (`e42`) or a relation (`e1 -[owns]-> e5`) rests on, oldest first.

        Follows redirects on the entity or the relation's ends and says so in `redirected`.
        `offset` skips that many records, to page through them.
        """
        check_offset(offset)
        match = _RELATION.fullmatch(item)
        with unknown_ids():
            if match is None:
                asked = parse_asked_id(item, IdKind.ENTITY, _OR_A_RELATION)
                entity = await self._store.get_entity(asked)
                result: ToolResult = {"item": str(entity.id)}
                note_redirects(result, [(asked, entity.id)])
                records = await self._store.evidence_for(entity.id)
            else:
                relation_type = asked_relation_type(match[2])
                ends = [parse_asked_id(match[n], IdKind.ENTITY) for n in (1, 3)]
                source, target = [(await self._store.get_entity(end)).id for end in ends]
                relation = Relation(relation_type, source, target)
                result = {"item": cite(relation)}
                note_redirects(result, zip(ends, (source, target), strict=True))
                records = await self._store.evidence_for(relation)
        cited = result["item"]
        page = Page(records, offset, self._max_results)
        result["evidence"] = [describe_evidence(e) for e in page.shown]
        note = page.note(
            "evidence records",
            lambda next_offset: call("evidence_for", item=cited, offset=next_offset),
        )
        add_note(result, note)
        return result

    async def read_artifact(
        self, evidence_id: str, offset: int = 0, artifact: int = 0
    ) -> ToolResult:
        """Read a page of UTF-8 plain text, by character offset and plain-text artifact index."""
        check_offset(offset)
        check_offset(artifact, "artifact")
        asked = parse_asked_id(evidence_id, IdKind.EVIDENCE)
        with unknown_ids():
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
            result["truncated"] = call(
                "read_artifact",
                evidence_id=str(asked),
                offset=offset + ARTIFACT_PAGE_SIZE,
                artifact=artifact or None,
            )
        elif artifact + 1 < len(refs):
            result["truncated"] = call(
                "read_artifact", evidence_id=str(asked), artifact=artifact + 1
            )
        return result

    async def open_leads(self, offset: int = 0) -> ToolResult:
        """The investigation's open leads, oldest first, without reports or errors.

        `offset` skips that many leads, to page through them.
        """
        check_offset(offset)
        with unknown_ids():
            leads = await self._store.list_leads(self._investigation, state=OPEN_LEAD_STATES)
        page = Page(leads, offset, self._max_results)
        result: ToolResult = {
            "leads": [describe_lead(lead, 0, MAX_CITED_IDS) for lead in page.shown]
        }
        note = page.note("open leads", lambda next_offset: call("open_leads", offset=next_offset))
        add_note(result, note)
        return result

    async def get_lead(
        self, lead_id: str, subjects_offset: int = 0, runs_offset: int = 0
    ) -> ToolResult:
        """One of the investigation's leads in any state, with its report or error and runs.

        `subjects_offset` and `runs_offset` skip that many subjects or runs, to page through
        them.
        """
        check_offset(subjects_offset, "subjects_offset")
        check_offset(runs_offset, "runs_offset")
        asked = parse_asked_id(lead_id, IdKind.LEAD)
        with unknown_ids():
            lead = await self._store.get_lead(asked)
        if lead.investigation != self._investigation:
            raise AgentToolError(f"no lead {asked} in this investigation")
        result = describe_lead(lead, subjects_offset, self._max_results)
        if lead.result_summary is not None:
            result["report"] = lead.result_summary
        if lead.error is not None:
            result["error"] = lead.error
        page = Page(lead.runs, runs_offset, self._max_results)
        result["runs"] = [str(run) for run in page.shown]
        note = page.note(
            "runs",
            lambda next_offset: call("get_lead", lead_id=str(lead.id), runs_offset=next_offset),
        )
        add_note(result, note, "runs_truncated")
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
