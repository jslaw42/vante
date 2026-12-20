"""Claim proposal tools for chat and specialist leads (M4, ADR-0003).

During an ordinary chat turn the lead agent can propose entities and relations it reads in the
analyst's message or infers from existing evidence, in the same turn and without a separate
extraction call. A proposal is only a claim: it never seeds an investigation or starts work, and
only the analyst decides it.

A proposal that cites the analyst's message stores that message once as analyst input, which
every claim from the message cites. A message nothing cites stores no evidence. A proposal that
fails validation writes nothing.

Keys come from the thread as checkpointed: the analyst's message by its ID, and each proposal by
that ID with the reply's ID and the tool call's. Replaying a tool call from a checkpoint returns
the original claim, whatever was decided since, and reuses the message's evidence; calls in
different messages or replies never share a key, even when a server reuses tool call IDs.
"""

import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Annotated

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage
from langchain_core.tools import BaseTool, InjectedToolCallId, StructuredTool, ToolException
from pydantic import BaseModel, ConfigDict, Field

from vante.redaction import process_redactor
from vante.schema import (
    HARD_IDENTIFIER_TYPES,
    Entity,
    EntityType,
    IdKind,
    RelationType,
    VanteId,
)
from vante.store import Claim, ProposalOutcome, Relation, Store, StoreError

_EVIDENCE = (
    "IDs of existing evidence the claim rests on, such as ['v3'], when inferring from what "
    "the knowledge base already holds. Never cite model output or a specialist's report."
)
_CITES_MESSAGE = (
    "True when the analyst's current message states this; vante stores the message as "
    "analyst input evidence. Cite the message, evidence IDs or both."
)
_CONFIDENCE = "How likely the claim is true, from 0 to 1. It never decides the claim."
_RATIONALE = "Why the claim follows from its evidence, in a sentence."


def short_assertion(asserts: Entity | Relation) -> str:
    """A claim's assertion in a line: `person: Jane Doe` or `c1 -[employed_by]-> c2`."""
    if isinstance(asserts, Entity):
        return f"{asserts.type.value}: {asserts.value}"
    return f"{asserts.source} -[{asserts.type.value}]-> {asserts.target}"


class _ProposalArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    confidence: float = Field(ge=0, le=1, description=_CONFIDENCE)
    rationale: str = Field(min_length=1, description=_RATIONALE)
    evidence: list[str] = Field(default_factory=list, description=_EVIDENCE)


class _ProposeEntityArgs(_ProposalArgs):
    type: EntityType = Field(description="The entity's type.")
    value: str = Field(min_length=1, description="The value in the format its type describes.")


class _ProposeRelationArgs(_ProposalArgs):
    source: str = Field(description="An entity ID (e5) or a proposed entity's claim ID (c3).")
    type: RelationType = Field(description="The relation type, read as source -[type]-> target.")
    target: str = Field(description="An entity ID (e5) or a proposed entity's claim ID (c3).")


class _ChatEntityArgs(_ProposeEntityArgs):
    cites_message: bool = Field(default=False, description=_CITES_MESSAGE)


class _ChatRelationArgs(_ProposeRelationArgs):
    cites_message: bool = Field(default=False, description=_CITES_MESSAGE)


@dataclass(frozen=True, slots=True)
class _Reply:
    """The analyst's message and the model reply whose tool calls are running."""

    message_id: str
    message_text: str
    reply_id: str


class ClaimProposals:
    """`propose_entity` and `propose_relation` for one chat turn in one investigation.

    Call `follow` with the thread's messages before running a reply's tool calls. `proposed`
    lists the claims the tools returned this turn, in order and without repeats.
    `on_new` hears of each new claim once its proposal has committed.
    """

    def __init__(
        self,
        store: Store,
        investigation: str,
        *,
        lead: VanteId | None = None,
        on_new: Callable[[Claim], None] | None = None,
    ) -> None:
        self._lead = lead
        self._store = store
        self._investigation = investigation
        self._on_new = on_new
        self._reply: _Reply | None = None
        self.proposed: list[Claim] = []

    def follow(self, messages: Sequence[BaseMessage]) -> None:
        """Take the latest analyst message and model reply from the thread as checkpointed."""
        human = next(m for m in reversed(messages) if isinstance(m, HumanMessage))
        reply = next(m for m in reversed(messages) if isinstance(m, AIMessage))
        if human.id is None or reply.id is None:
            raise ValueError("a checkpointed message has no ID")
        self._reply = _Reply(human.id, str(human.content), reply.id)

    def tools(self) -> list[BaseTool]:
        """The two proposal tools, as LangChain tools."""
        return [
            StructuredTool.from_function(
                coroutine=self._propose_entity,
                name="propose_entity",
                description=(
                    "Propose an entity as a claim for the analyst to review, such as a person "
                    "or organization the analyst mentions. Returns the claim's ID, which a "
                    "propose_relation call can use as an endpoint, or the ID of an existing "
                    "entity with the same hard identifier. Proposing never seeds, starts work "
                    "or decides anything."
                ),
                args_schema=_ProposeEntityArgs if self._lead else _ChatEntityArgs,
                handle_tool_error=True,
                handle_validation_error=True,
            ),
            StructuredTool.from_function(
                coroutine=self._propose_relation,
                name="propose_relation",
                description=(
                    "Propose a relation between two entities or proposed entities as a claim "
                    "for the analyst to review, such as a person employed_by an organization. "
                    "Returns the claim's ID, or says the relation is already a fact."
                ),
                args_schema=_ProposeRelationArgs if self._lead else _ChatRelationArgs,
                handle_tool_error=True,
                handle_validation_error=True,
            ),
        ]

    async def _propose_entity(
        self,
        type: EntityType,
        value: str,
        confidence: float,
        rationale: str,
        tool_call_id: Annotated[str, InjectedToolCallId],
        evidence: list[str] | None = None,
        cites_message: bool = False,
    ) -> str:
        try:
            asserts = Entity(type=type, value=value)
        except ValueError as error:
            raise _tool_error(f"invalid {type.value} {value!r}: {error}") from None
        key = self._key(tool_call_id)
        return await self._propose(asserts, key, confidence, rationale, evidence, cites_message)

    async def _propose_relation(
        self,
        source: str,
        type: RelationType,
        target: str,
        confidence: float,
        rationale: str,
        tool_call_id: Annotated[str, InjectedToolCallId],
        evidence: list[str] | None = None,
        cites_message: bool = False,
    ) -> str:
        asserts = Relation(type, _endpoint(source), _endpoint(target))
        key = self._key(tool_call_id)
        return await self._propose(asserts, key, confidence, rationale, evidence, cites_message)

    async def _propose(
        self,
        asserts: Entity | Relation,
        key: str,
        confidence: float,
        rationale: str,
        evidence: list[str] | None,
        cites_message: bool,
    ) -> str:
        cited = [_evidence_id(raw) for raw in evidence or ()]
        if self._lead is not None and (not cited or cites_message):
            raise _tool_error("cite existing evidence IDs for a specialist claim")
        if not cited and not cites_message:
            raise _tool_error("cite the analyst's message, existing evidence IDs or both")
        if not rationale.strip():
            raise _tool_error("a claim's rationale must not be blank")
        reply = self._current()
        try:
            if await self._store.proposed_claim(self._investigation, key) is None:
                existing = await self._existing_fact(asserts)
                if existing is not None:
                    # No proposal will be written, so check the citations here as well.
                    for evidence_id in cited:
                        await self._store.get_evidence(evidence_id)
                    return existing
            async with self._store.write() as tx:
                if cites_message:
                    message = await tx.record_analyst_message(
                        self._investigation,
                        key=f"chat:{reply.message_id}",
                        text=reply.message_text,
                    )
                    cited.append(message)
                proposal = await tx.propose_claim_with_outcome(
                    asserts,
                    investigation=self._investigation,
                    confidence=confidence,
                    rationale=rationale,
                    evidence=list(dict.fromkeys(cited)),
                    proposal_key=key,
                    originating_lead=self._lead,
                )
        except (StoreError, ValueError) as error:
            raise _tool_error(str(error)) from None
        claim = proposal.claim
        if all(c.id != claim.id for c in self.proposed):
            self.proposed.append(claim)
        if proposal.outcome is ProposalOutcome.NEW and self._on_new is not None:
            self._on_new(claim)
        return _payload(
            {
                "claim": str(claim.id),
                "status": claim.status.value,
                "asserts": short_assertion(claim.asserts),
            }
        )

    async def _existing_fact(self, asserts: Entity | Relation) -> str | None:
        if isinstance(asserts, Relation):
            relation = await self._fact(asserts)
            return _payload({"relation": relation}) if relation is not None else None
        if asserts.type not in HARD_IDENTIFIER_TYPES:
            return None
        known = await self._store.find_entities(asserts.type, asserts.value)
        if len(known) != 1:
            return None
        fact = known[0]
        return _payload({"entity": str(fact.id), "asserts": f"{fact.type.value}: {fact.value}"})

    async def _fact(self, relation: Relation) -> str | None:
        """The stored relation `relation` already is, if both endpoints are entities."""
        if IdKind.CLAIM in (relation.source.kind, relation.target.kind):
            return None
        try:
            source = await self._store.get_entity(relation.source)
            target = await self._store.get_entity(relation.target)
        except StoreError as error:
            raise _tool_error(str(error)) from None
        for stored in await self._store.relations_of(source.id):
            if (stored.type, stored.source, stored.target) == (relation.type, source.id, target.id):
                return f"{source.id} -[{relation.type.value}]-> {target.id}"
        return None

    def _key(self, tool_call_id: str) -> str:
        reply = self._current()
        if self._lead is not None:
            return f"lead:{self._lead}:{reply.message_id}:{reply.reply_id}:{tool_call_id}"
        return f"chat:{reply.message_id}:{reply.reply_id}:{tool_call_id}"

    def _current(self) -> _Reply:
        if self._reply is None:
            raise RuntimeError("ClaimProposals.follow must run before a proposal tool")
        return self._reply


def _endpoint(raw: str) -> VanteId:
    try:
        parsed = VanteId.parse(raw.strip())
    except ValueError:
        parsed = None
    if parsed is None or parsed.kind not in (IdKind.ENTITY, IdKind.CLAIM):
        raise _tool_error(f"{raw!r} is not an entity ID (e5) or an entity claim's ID (c3)")
    return parsed


def _evidence_id(raw: str) -> VanteId:
    try:
        parsed = VanteId.parse(raw.strip())
    except ValueError:
        parsed = None
    if parsed is None or parsed.kind is not IdKind.EVIDENCE:
        raise _tool_error(f"{raw!r} is not an evidence ID; evidence IDs look like v3")
    return parsed


def _payload(data: dict[str, object]) -> str:
    return process_redactor().redact_text(
        json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    )


def _tool_error(message: str) -> ToolException:
    return ToolException(process_redactor().redact_text(message))
