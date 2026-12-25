"""`AgentTools`: the limits and offsets every tool shares."""

from typing import Any

import pytest
from agent_tools_support import add_entity
from store_support import INVESTIGATION, analyst_input

from vante.agent_tools import AgentToolError, AgentTools
from vante.schema import EntityType
from vante.store import (
    Store,
)


@pytest.mark.parametrize("max_results", [0, -1])
def test_agent_tools_need_room_for_at_least_one_result(store: Store, max_results: int) -> None:
    with pytest.raises(ValueError, match="max_results must be at least 1"):
        AgentTools(store, INVESTIGATION, max_results=max_results)


@pytest.mark.parametrize(
    "call",
    [
        lambda tools: tools.find_entities(offset=-1),
        lambda tools: tools.neighbors("e1", offset=-1),
        lambda tools: tools.evidence_for("e1", offset=-1),
        lambda tools: tools.open_leads(offset=-1),
        lambda tools: tools.get_lead("l1", subjects_offset=-1),
        lambda tools: tools.get_lead("l1", runs_offset=-1),
    ],
)
async def test_an_offset_cannot_be_negative(tools: AgentTools, call: Any) -> None:
    with pytest.raises(AgentToolError, match="offset must be 0 or more, got -1"):
        await call(tools)


@pytest.mark.parametrize(
    ("call", "note", "message"),
    [
        (
            lambda tools: tools.find_entities(offset=5),
            "truncated",
            "Offset 5 is past the end: 1 matching entities in total.",
        ),
        (
            lambda tools: tools.evidence_for("e1", offset=3),
            "truncated",
            "Offset 3 is past the end: 1 evidence records in total.",
        ),
        (
            lambda tools: tools.neighbors("e1", offset=1),
            "truncated",
            "Offset 1 is past the end: 0 relations in total.",
        ),
    ],
)
async def test_an_offset_past_the_end_says_so(
    store: Store, tools: AgentTools, call: Any, note: str, message: str
) -> None:
    evidence = await analyst_input(store)
    await add_entity(store, EntityType.DOMAIN, "acme.example", evidence)

    result = await call(tools)

    assert result[note] == message
