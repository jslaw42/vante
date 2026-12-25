"""`vante.agents` wraps `AgentTools` as LangChain tools the agents can call."""

import json
from typing import Any

import pytest
from langchain_core.tools import BaseTool
from langchain_core.utils.function_calling import convert_to_openai_tool

from vante.agent_tools import AgentTools
from vante.agents import langchain_tools
from vante.redaction import Redactor, using_redactor
from vante.schema import Entity, EntityType, RelationType
from vante.store import AnalystInput, NewClaim, Relation, Store

INVESTIGATION = "acme"


def parameters(tool: BaseTool) -> dict[str, Any]:
    """The JSON schema of the arguments, as a model bound to the tool sees it."""
    return convert_to_openai_tool(tool)["function"]["parameters"]


def by_name(tools: list[BaseTool]) -> dict[str, BaseTool]:
    return {tool.name: tool for tool in tools}


async def test_every_agent_tool_becomes_a_described_langchain_tool(store: Store) -> None:
    tools = by_name(langchain_tools(AgentTools(store, INVESTIGATION, max_results=25)))

    assert list(tools) == [
        "find_entities",
        "neighbors",
        "evidence_for",
        "read_artifact",
        "open_leads",
        "get_lead",
    ]
    for name in tools:
        cap = 4000 if name == "read_artifact" else 25
        assert f"at most {cap}" in tools[name].description, name
        assert "truncated" in tools[name].description, name
        assert "  " not in tools[name].description, name
        assert ".Lists" not in tools[name].description, name
    find = parameters(tools["find_entities"])
    assert set(find["properties"]) == {"type", "text", "offset"}
    assert "required" not in find


async def test_every_list_a_tool_truncates_can_be_paged_with_an_offset(store: Store) -> None:
    tools = by_name(langchain_tools(AgentTools(store, INVESTIGATION)))

    offsets = {
        name: {p for p in parameters(tool)["properties"] if "offset" in p}
        for name, tool in tools.items()
    }

    assert offsets == {
        "find_entities": {"offset"},
        "neighbors": {"offset"},
        "evidence_for": {"offset"},
        "read_artifact": {"offset"},
        "open_leads": {"offset"},
        "get_lead": {"subjects_offset", "runs_offset"},
    }


async def test_the_descriptions_tell_facts_from_what_an_llm_wrote(store: Store) -> None:
    tools = by_name(langchain_tools(AgentTools(store, INVESTIGATION)))

    for name in ("find_entities", "neighbors", "evidence_for"):
        description = tools[name].description
        assert "Only evidence-backed facts" in description, name
        assert "not found so far" in description, name
    assert (
        "`report` is the specialist's own LLM-written summary, not a fact"
        in tools["get_lead"].description
    )


async def test_a_tool_answers_in_compact_json_and_says_when_it_truncated(store: Store) -> None:
    async with store.write() as tx:
        evidence = await tx.record_evidence(AnalystInput(INVESTIGATION, "seed"))
        for value in ("a.acme.example", "b.acme.example"):
            await tx.upsert_entity(Entity(type=EntityType.DOMAIN, value=value), evidence=evidence)
    find = by_name(langchain_tools(AgentTools(store, INVESTIGATION, max_results=1)))[
        "find_entities"
    ]

    answer = await find.ainvoke({"type": "domain", "text": "ACME"})
    next_page = await find.ainvoke({"type": "domain", "text": "ACME", "offset": 1})

    assert isinstance(answer, str)
    assert "\n" not in answer
    assert json.loads(answer) == {
        "entities": [{"id": "e1", "type": "domain", "value": "a.acme.example", "evidence": ["v1"]}],
        "truncated": (
            'Showing entities 1-1; more match. Call find_entities(type="domain", text="ACME", '
            "offset=1) for the next page, or narrow the search with type or text."
        ),
    }
    assert json.loads(next_page) == {
        "entities": [{"id": "e2", "type": "domain", "value": "b.acme.example", "evidence": ["v1"]}]
    }


async def test_a_tool_answers_for_the_surviving_entity_after_a_merge(store: Store) -> None:
    async with store.write() as tx:
        evidence = await tx.record_evidence(AnalystInput(INVESTIGATION, "seed"))
        jane = await tx.upsert_entity(
            Entity(type=EntityType.PERSON, value="Jane Doe"), evidence=evidence
        )
        j_doe = await tx.upsert_entity(
            Entity(type=EntityType.PERSON, value="J. Doe"), evidence=evidence
        )
        acme = await tx.upsert_entity(
            Entity(type=EntityType.ORGANIZATION, value="Acme Corp"), evidence=evidence
        )
        await tx.upsert_relation(
            Relation(RelationType.EMPLOYED_BY, j_doe.id, acme.id), evidence=evidence
        )
        claim = await tx.propose_claim(
            NewClaim(
                Relation(RelationType.SAME_AS, jane.id, j_doe.id),
                confidence=0.9,
                rationale="same person",
                evidence=[evidence],
            ),
            investigation=INVESTIGATION,
        )
        await tx.confirm_claim(
            claim.id, investigation=INVESTIGATION, merge=await tx.merge_preview(claim.id)
        )
    neighbors = by_name(langchain_tools(AgentTools(store, INVESTIGATION)))["neighbors"]

    answer = json.loads(
        await neighbors.ainvoke({"entity_id": str(j_doe.id), "relation": "employed_by"})
    )

    survivor = jane.id
    assert answer["entity"]["id"] == str(survivor)
    assert answer["redirected"] == (
        f"{j_doe.id} was merged into {survivor}; this answers for {survivor}."
    )
    assert [r["relation"] for r in answer["relations"]] == [f"{jane.id} -[employed_by]-> {acme.id}"]


async def test_a_tool_tells_the_agent_what_it_could_not_answer(store: Store) -> None:
    tools = by_name(langchain_tools(AgentTools(store, INVESTIGATION)))

    answer = await tools["get_lead"].ainvoke({"lead_id": "l7"})

    assert answer == "no lead l7"


async def test_the_lead_tools_need_no_arguments_but_a_lead_id(store: Store) -> None:
    tools = by_name(langchain_tools(AgentTools(store, INVESTIGATION)))

    assert json.loads(await tools["open_leads"].ainvoke({})) == {"leads": []}
    schema = parameters(tools["get_lead"])
    assert schema["required"] == ["lead_id"]


@pytest.mark.parametrize(
    ("tool", "arguments", "message"),
    [
        (
            "find_entities",
            {"type": "subdomain"},
            "invalid type 'subdomain'; use one of: person, organization, ",
        ),
        (
            "neighbors",
            {"entity_id": "e1", "relation": "resolves"},
            "invalid relation 'resolves'; use one of: resolves_to, mail_handled_by, ",
        ),
        ("evidence_for", {"item": "e1", "offset": -1}, "invalid offset -1: "),
        (
            "find_entities",
            {"entity_type": "domain"},
            "unknown argument entity_type; the arguments are: type, text, offset",
        ),
    ],
)
async def test_a_tool_answers_an_invalid_argument_with_the_valid_values(
    store: Store, tool: str, arguments: dict[str, object], message: str
) -> None:
    tools = by_name(langchain_tools(AgentTools(store, INVESTIGATION)))

    answer = await tools[tool].ainvoke(arguments)

    assert isinstance(answer, str)
    assert answer.startswith(message)


async def test_a_tool_explains_a_malformed_id(store: Store) -> None:
    tools = by_name(langchain_tools(AgentTools(store, INVESTIGATION)))

    answer = await tools["get_lead"].ainvoke({"lead_id": "L1"})

    assert answer == "'L1' is not a lead ID; lead IDs look like l12"


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("neighbors", {"entity_id": "SECRET"}),
        ("find_entities", {"type": "SECRET"}),
        ("find_entities", {"offset": "SECRET"}),
        ("find_entities", {"SECRET": "x"}),
    ],
)
async def test_a_tool_redacts_secrets_in_the_input_its_error_repeats(
    store: Store, tool: str, arguments: dict[str, str]
) -> None:
    secret = "super-secret-api-key-987654"  # noqa: S105
    sent = {
        key.replace("SECRET", secret): value.replace("SECRET", secret)
        for key, value in arguments.items()
    }
    tools = by_name(langchain_tools(AgentTools(store, INVESTIGATION)))

    with using_redactor(Redactor({"keys.dummy": secret})):
        answer = await tools[tool].ainvoke(sent)

    assert secret not in answer
    assert "[REDACTED:keys.dummy]" in answer
