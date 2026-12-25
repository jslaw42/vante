"""`AgentTools`: the investigation's open leads and one lead in detail."""

import sqlite3
from pathlib import Path

import pytest
from agent_tools_support import adapter_run, add_entity
from store_support import INVESTIGATION, analyst_input

from vante.agent_tools import AgentToolError, AgentTools
from vante.schema import EntityType, VanteId
from vante.store import (
    Actor,
    LeadState,
    LeadTransition,
    NewLead,
    Store,
    TokenUsage,
)


async def add_lead(
    store: Store,
    subjects: list[str],
    *,
    states: tuple[LeadState, ...] = (),
    investigation: str = INVESTIGATION,
    outcome: str | None = None,
) -> str:
    """Take a lead through `states`; `outcome` is the report or error it ends with."""
    async with store.write() as tx:
        lead = await tx.create_lead(
            investigation,
            NewLead(
                "infra-mapper",
                [VanteId.parse(s) for s in subjects],
                "map acme's hosts",
                Actor.BLACKBOARD,
                depth=1,
            ),
        )
        for state in states:
            await tx.transition_lead(
                lead.id,
                LeadTransition(
                    state,
                    Actor.SYSTEM,
                    result_summary=outcome if state is LeadState.DONE else None,
                    error=outcome if state is LeadState.FAILED else None,
                ),
            )
    return str(lead.id)


async def test_open_leads_lists_the_investigations_backlog_but_not_done_or_dismissed_leads(
    store: Store, tools: AgentTools
) -> None:
    seed = await analyst_input(store)
    domain = await add_entity(store, EntityType.DOMAIN, "acme.example", seed)
    async with store.write() as tx:
        await tx.add_investigation("other")
    proposed = await add_lead(store, [domain])
    approved = await add_lead(store, [domain], states=(LeadState.APPROVED,))
    running = await add_lead(store, [domain], states=(LeadState.APPROVED, LeadState.RUNNING))
    failed = await add_lead(
        store,
        [domain],
        states=(LeadState.APPROVED, LeadState.RUNNING, LeadState.FAILED),
        outcome="dns timed out",
    )
    await add_lead(
        store,
        [domain],
        states=(LeadState.APPROVED, LeadState.RUNNING, LeadState.DONE),
        outcome="found 3 hosts",
    )
    await add_lead(store, [domain], states=(LeadState.DISMISSED,))
    await add_lead(store, [domain], investigation="other")

    result = await tools.open_leads()

    assert [(lead["id"], lead["state"]) for lead in result["leads"]] == [
        (proposed, "proposed"),
        (approved, "approved"),
        (running, "running"),
        (failed, "failed"),
    ]
    assert result["leads"][0] == {
        "id": proposed,
        "state": "proposed",
        "specialist": "infra-mapper",
        "subjects": [domain],
        "rationale": "map acme's hosts",
        "scope": "passive",
        "proposed_by": "blackboard",
        "depth": 1,
    }


async def test_get_lead_adds_the_report_and_the_runs_it_produced(
    store: Store, tools: AgentTools
) -> None:
    seed = await analyst_input(store)
    domain = await add_entity(store, EntityType.DOMAIN, "acme.example", seed)
    lead = await add_lead(store, [domain], states=(LeadState.APPROVED, LeadState.RUNNING))
    run = await adapter_run(store, "subfinder")
    async with store.write() as tx:
        await tx.add_lead_run(VanteId.parse(lead), run)
        await tx.transition_lead(
            VanteId.parse(lead),
            LeadTransition(LeadState.DONE, Actor.SYSTEM, result_summary="3 hosts"),
        )

    result = await tools.get_lead(lead)

    assert result["id"] == lead
    assert result["state"] == "done"
    assert result["subjects"] == [domain]
    assert result["report"] == "3 hosts"
    assert result["runs"] == [str(run)]
    assert "error" not in result


async def test_get_lead_reports_a_failed_leads_error(store: Store, tools: AgentTools) -> None:
    seed = await analyst_input(store)
    domain = await add_entity(store, EntityType.DOMAIN, "acme.example", seed)
    lead = await add_lead(
        store,
        [domain],
        states=(LeadState.APPROVED, LeadState.RUNNING, LeadState.FAILED),
        outcome="dns timed out",
    )

    result = await tools.get_lead(lead)

    assert result["error"] == "dns timed out"
    assert "report" not in result


async def test_get_lead_does_not_answer_for_another_investigations_lead(
    store: Store, tools: AgentTools
) -> None:
    seed = await analyst_input(store)
    domain = await add_entity(store, EntityType.DOMAIN, "acme.example", seed)
    async with store.write() as tx:
        await tx.add_investigation("other")
    lead = await add_lead(store, [domain], investigation="other")

    with pytest.raises(AgentToolError, match=f"no lead {lead} in this investigation"):
        await tools.get_lead(lead)
    with pytest.raises(AgentToolError, match="no lead l99"):
        await tools.get_lead("l99")


async def test_open_leads_pages_through_the_backlog(store: Store) -> None:
    seed = await analyst_input(store)
    domain = await add_entity(store, EntityType.DOMAIN, "acme.example", seed)
    oldest = await add_lead(store, [domain])
    approved = await add_lead(store, [domain], states=(LeadState.APPROVED,))
    newest = await add_lead(store, [domain])
    tools = AgentTools(store, INVESTIGATION, max_results=1)

    result = await tools.open_leads()
    second_page = await tools.open_leads(offset=1)
    last_page = await tools.open_leads(offset=2)

    assert [lead["id"] for lead in result["leads"]] == [oldest]
    assert result["truncated"] == (
        "Showing open leads 1-1 of 3. Call open_leads(offset=1) for the next page."
    )
    assert [lead["id"] for lead in second_page["leads"]] == [approved]
    assert second_page["truncated"] == (
        "Showing open leads 2-2 of 3. Call open_leads(offset=2) for the next page."
    )
    assert [lead["id"] for lead in last_page["leads"]] == [newest]
    assert "truncated" not in last_page


async def test_a_leads_subjects_are_capped_and_get_lead_pages_through_them(
    store: Store,
) -> None:
    seed = await analyst_input(store)
    hosts = [
        await add_entity(store, EntityType.DOMAIN, f"h{n}.acme.example", seed) for n in range(12)
    ]
    lead = await add_lead(store, hosts)

    [backlog_entry] = (await AgentTools(store, INVESTIGATION).open_leads())["leads"]
    tools = AgentTools(store, INVESTIGATION, max_results=5)
    detail = await tools.get_lead(lead)
    rest = await tools.get_lead(lead, subjects_offset=10)

    assert backlog_entry["subjects"] == hosts[:10]
    assert backlog_entry["subjects_truncated"] == (
        f'Showing subjects 1-10 of 12. Call get_lead(lead_id="{lead}", subjects_offset=10) '
        "for the next page."
    )
    assert detail["subjects"] == hosts[:5]
    assert detail["subjects_truncated"] == (
        f'Showing subjects 1-5 of 12. Call get_lead(lead_id="{lead}", subjects_offset=5) '
        "for the next page."
    )
    assert rest["subjects"] == hosts[10:]
    assert "subjects_truncated" not in rest


async def test_a_lead_estimated_by_an_earlier_vante_shows_no_price_and_keeps_its_usage(
    tmp_path: Path,
) -> None:
    """ADR-0030: a project from before pricing was removed opens with its leads and token usage
    intact, and nothing shows the old estimate."""
    async with await Store.open(tmp_path) as store:
        async with store.write() as tx:
            await tx.add_investigation(INVESTIGATION)
        seed = await analyst_input(store)
        domain = await add_entity(store, EntityType.DOMAIN, "acme.example", seed)
        async with store.write() as tx:
            lead = await tx.create_lead(
                INVESTIGATION,
                NewLead(
                    "infra-mapper", [VanteId.parse(domain)], "map acme's hosts", Actor.LEAD_AGENT
                ),
            )
            await tx.record_usage(
                INVESTIGATION,
                TokenUsage(
                    role="specialist",
                    model="anthropic:claude-sonnet-5-5",
                    input_tokens=1200,
                    output_tokens=None,
                ),
                lead=lead.id,
            )
    # An earlier vante stored its forecast on the lead.
    with sqlite3.connect(tmp_path / "vante.db") as conn:
        conn.execute("UPDATE leads SET estimated_cost_usd = 0.25")
    conn.close()

    async with await Store.open(tmp_path) as store:
        result = await AgentTools(store, INVESTIGATION).get_lead(str(lead.id))
        reopened = await store.get_lead(lead.id)
        usage = await store.list_usage(INVESTIGATION, lead=lead.id)

    assert result["id"] == str(lead.id)
    assert not any("cost" in key or "price" in key for key in result)
    assert "0.25" not in repr(reopened)
    assert [(u.role, u.input_tokens, u.output_tokens) for u in usage] == [
        ("specialist", 1200, None)
    ]


async def test_open_leads_explains_an_investigation_that_does_not_exist(store: Store) -> None:
    with pytest.raises(AgentToolError, match="no investigation named 'gone'"):
        await AgentTools(store, "gone").open_leads()


async def test_get_lead_pages_through_the_runs_it_produced(store: Store) -> None:
    seed = await analyst_input(store)
    domain = await add_entity(store, EntityType.DOMAIN, "acme.example", seed)
    async with store.write() as tx:
        lead = await tx.create_lead(
            INVESTIGATION,
            NewLead("infra-mapper", [VanteId.parse(domain)], "map acme's hosts", Actor.LEAD_AGENT),
        )
    runs = [await adapter_run(store, "subfinder") for _ in range(3)]
    async with store.write() as tx:
        for run in runs:
            await tx.add_lead_run(lead.id, run)
    tools = AgentTools(store, INVESTIGATION, max_results=2)

    result = await tools.get_lead(str(lead.id))
    rest = await tools.get_lead(str(lead.id), runs_offset=2)

    assert result["runs"] == [str(run) for run in runs[:2]]
    assert result["runs_truncated"] == (
        f'Showing runs 1-2 of 3. Call get_lead(lead_id="{lead.id}", runs_offset=2) '
        "for the next page."
    )
    assert rest["runs"] == [str(runs[2])]
    assert "runs_truncated" not in rest


async def test_lead_lists_say_when_an_offset_is_past_the_end(
    store: Store, tools: AgentTools
) -> None:
    evidence = await analyst_input(store)
    lead = await add_lead(
        store, [await add_entity(store, EntityType.DOMAIN, "acme.example", evidence)]
    )

    leads = await tools.open_leads(offset=4)
    subjects = await tools.get_lead(lead, subjects_offset=2)
    runs = await tools.get_lead(lead, runs_offset=1)

    assert leads["truncated"] == "Offset 4 is past the end: 1 open leads in total."
    assert subjects["subjects_truncated"] == "Offset 2 is past the end: 1 subjects in total."
    assert runs["runs_truncated"] == "Offset 1 is past the end: 0 runs in total."
