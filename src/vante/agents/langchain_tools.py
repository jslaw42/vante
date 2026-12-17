"""`AgentTools` as LangChain tools (ADR-0005).

Each method of `AgentTools` becomes one tool with a description written for the model. A tool
answers in compact JSON that cites vante IDs, lists at most `AgentTools.max_results` items and
says so in a `truncated` field when there were more. When the agent asks about an entity that
was merged away, the answer is about the surviving entity and a `redirected` field says so.
A question a tool can't answer (an unknown or malformed ID) comes back as a plain-text message
for the model instead of an exception.
"""

import json
from collections.abc import Awaitable, Callable

from langchain_core.tools import BaseTool, StructuredTool, ToolException
from pydantic import BaseModel, Field

from vante.agent_tools import MAX_CITED_IDS, AgentToolError, AgentTools, ToolResult
from vante.schema import EntityType, RelationType

_ENTITY_ID = "An entity's vante ID, such as e42."
_CITED = (
    f"Each list of evidence IDs stops at {MAX_CITED_IDS}; an `evidence_truncated` field "
    "says when there are more, and evidence_for lists them all. "
)
_REDIRECTS = (
    "If the ID was merged into another entity, the answer is about the surviving entity "
    "and a `redirected` field says so."
)


class _FindEntitiesArgs(BaseModel):
    type: EntityType | None = Field(default=None, description="Only entities of this type.")
    text: str | None = Field(
        default=None,
        description=(
            "Only entities whose value or normalized key contains this text, ignoring case."
        ),
    )


class _NeighborsArgs(BaseModel):
    entity_id: str = Field(description=_ENTITY_ID)
    relation: RelationType | None = Field(default=None, description="Only relations of this type.")


class _EvidenceForArgs(BaseModel):
    item: str = Field(
        description=(
            "An entity's vante ID such as e42, or a relation as the other tools cite it, "
            "such as `e1 -[owns]-> e5`."
        )
    )


class _NoArgs(BaseModel):
    pass


class _GetLeadArgs(BaseModel):
    lead_id: str = Field(description="A lead's vante ID, such as l12.")


def langchain_tools(tools: AgentTools) -> list[BaseTool]:
    """The agent tools for one store and investigation, as LangChain tools."""
    cap = tools.max_results

    def capped(items: str) -> str:
        return f" Lists at most {cap} {items}; if there are more, a `truncated` field says so."

    async def find_entities(
        type: EntityType | None = None,
        text: str | None = None,
    ) -> ToolResult:
        return await tools.find_entities(type, text)

    return [
        _tool(
            find_entities,
            "find_entities",
            "Search the project's knowledge base for entities, optionally by type and by "
            "text in their value or normalized key. Without arguments it lists every entity, "
            "oldest first. Each entity has its vante ID, type, value and the IDs of the "
            "evidence it rests on. " + _CITED + capped("entities"),
            _FindEntitiesArgs,
        ),
        _tool(
            tools.neighbors,
            "neighbors",
            "The relations from and to one entity, optionally only of one relation type, "
            "and the entities at their other ends. Each relation is cited as "
            "`source -[type]-> target` with the IDs of the evidence it rests on. "
            + _CITED
            + _REDIRECTS
            + capped("relations"),
            _NeighborsArgs,
        ),
        _tool(
            tools.evidence_for,
            "evidence_for",
            "The evidence an entity or a relation rests on, oldest first: adapter runs "
            "(adapter, version, when it ran, egress, endpoint, exit status, artifacts) and "
            "analyst inputs (what the analyst stated). " + _REDIRECTS + capped("evidence records"),
            _EvidenceForArgs,
        ),
        _tool(
            tools.open_leads,
            "open_leads",
            "This investigation's lead backlog, oldest first: every lead that is proposed, "
            "approved, running or failed, with its specialist, subjects, rationale, scope, "
            "who proposed it and its depth. Done and dismissed leads are left out; get_lead "
            "reads any lead." + capped("leads"),
            _NoArgs,
        ),
        _tool(
            tools.get_lead,
            "get_lead",
            "One lead of this investigation in any state, with its specialist's report if it "
            "is done, its error if it failed, and the evidence IDs of the adapter runs it "
            f"produced. Lists at most {cap} subjects and runs; if there are more, "
            "`subjects_truncated` or `runs_truncated` says so.",
            _GetLeadArgs,
        ),
    ]


def _tool(
    method: Callable[..., Awaitable[ToolResult]],
    name: str,
    description: str,
    args_schema: type[BaseModel],
) -> BaseTool:
    async def answer(**kwargs: object) -> str:
        try:
            result = await method(**kwargs)
        except AgentToolError as error:
            raise ToolException(str(error)) from error
        return json.dumps(result, ensure_ascii=False, separators=(",", ":"))

    return StructuredTool.from_function(
        coroutine=answer,
        name=name,
        description=description,
        args_schema=args_schema,
        handle_tool_error=True,
    )
