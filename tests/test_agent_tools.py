"""`AgentTools`: the framework-free queries agents read the knowledge base through."""

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from vante.agent_tools import AgentToolError, AgentTools
from vante.schema import Entity, EntityType, RelationType, VanteId
from vante.store import Actor, AdapterRun, AnalystInput, LeadState, Relation, Store

INVESTIGATION = "acme"


@pytest.fixture
async def store(tmp_path: Path) -> AsyncIterator[Store]:
    async with await Store.open(tmp_path) as store:
        async with store.write() as tx:
            await tx.add_investigation(INVESTIGATION)
        yield store


@pytest.fixture
def tools(store: Store) -> AgentTools:
    return AgentTools(store, INVESTIGATION)


async def analyst_input(store: Store, description: str = "seed") -> VanteId:
    async with store.write() as tx:
        return await tx.record_evidence(AnalystInput(INVESTIGATION, description))


async def adapter_run(
    store: Store, adapter: str = "dns", endpoint: str = "https://dns.quad9.net/dns-query"
) -> VanteId:
    moment = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
    async with store.write() as tx:
        return await tx.record_evidence(
            AdapterRun(
                investigation=INVESTIGATION,
                adapter=adapter,
                adapter_version="1.0.0",
                contract_version="1.0",
                image_digest=None,
                command=f"{adapter} acme.example",
                started_at=moment,
                ended_at=moment,
                egress="direct",
                endpoint=endpoint,
                exit_status=0,
            )
        )


async def add_entity(store: Store, entity_type: EntityType, value: str, evidence: VanteId) -> str:
    async with store.write() as tx:
        stored = await tx.upsert_entity(Entity(type=entity_type, value=value), evidence=evidence)
    return str(stored.id)


async def relate(
    store: Store, relation_type: RelationType, source: str, target: str, evidence: VanteId
) -> None:
    async with store.write() as tx:
        await tx.upsert_relation(
            Relation(relation_type, VanteId.parse(source), VanteId.parse(target)),
            evidence=evidence,
        )


async def merge(store: Store, survivor: str, merged: str, evidence: VanteId) -> None:
    async with store.write() as tx:
        claim = await tx.propose_claim(
            Relation(RelationType.SAME_AS, VanteId.parse(survivor), VanteId.parse(merged)),
            confidence=0.9,
            rationale="same person",
            evidence=[evidence],
        )
        await tx.confirm_claim(claim.id, investigation=INVESTIGATION)


async def test_find_entities_matches_a_case_insensitive_substring(
    store: Store, tools: AgentTools
) -> None:
    evidence = await analyst_input(store)
    acme = await add_entity(store, EntityType.DOMAIN, "acme.example", evidence)
    mail = await add_entity(store, EntityType.DOMAIN, "mail.ACME.example", evidence)
    await add_entity(store, EntityType.DOMAIN, "other.example", evidence)

    result = await tools.find_entities(text="Acme")

    assert result == {
        "entities": [
            {"id": acme, "type": "domain", "value": "acme.example", "evidence": [str(evidence)]},
            {
                "id": mail,
                "type": "domain",
                "value": "mail.ACME.example",
                "evidence": [str(evidence)],
            },
        ]
    }


async def test_find_entities_filters_by_type_and_says_when_it_truncated(store: Store) -> None:
    evidence = await analyst_input(store)
    first = await add_entity(store, EntityType.DOMAIN, "a.acme.example", evidence)
    second = await add_entity(store, EntityType.DOMAIN, "b.acme.example", evidence)
    await add_entity(store, EntityType.DOMAIN, "c.acme.example", evidence)
    await add_entity(store, EntityType.EMAIL, "jane@acme.example", evidence)
    tools = AgentTools(store, INVESTIGATION, max_results=2)

    result = await tools.find_entities(EntityType.DOMAIN)

    assert [e["id"] for e in result["entities"]] == [first, second]
    assert result["truncated"] == (
        "Showing the first 2 entities; more match. Narrow the search with type or text."
    )


async def test_find_entities_lists_every_match_without_a_truncation_note_at_the_cap(
    store: Store,
) -> None:
    evidence = await analyst_input(store)
    await add_entity(store, EntityType.DOMAIN, "a.acme.example", evidence)
    await add_entity(store, EntityType.DOMAIN, "b.acme.example", evidence)
    tools = AgentTools(store, INVESTIGATION, max_results=2)

    result = await tools.find_entities(EntityType.DOMAIN)

    assert len(result["entities"]) == 2
    assert "truncated" not in result


async def test_neighbors_answers_for_the_surviving_entity_and_says_it_followed_a_redirect(
    store: Store, tools: AgentTools
) -> None:
    seed = await analyst_input(store)
    run = await adapter_run(store, "rdap")
    jane = await add_entity(store, EntityType.PERSON, "Jane Doe", seed)
    j_doe = await add_entity(store, EntityType.PERSON, "J. Doe", run)
    acme = await add_entity(store, EntityType.ORGANIZATION, "Acme Corp", seed)
    email = await add_entity(store, EntityType.EMAIL, "jane@acme.example", run)
    await relate(store, RelationType.EMPLOYED_BY, jane, acme, seed)
    await relate(store, RelationType.OWNS, j_doe, email, run)
    await merge(store, jane, j_doe, seed)

    result = await tools.neighbors(j_doe)

    assert result["entity"]["id"] == jane
    assert result["redirected"] == f"{j_doe} was merged into {jane}; this answers for {jane}."
    assert result["relations"] == [
        {"relation": f"{jane} -[employed_by]-> {acme}", "evidence": [str(seed)]},
        {"relation": f"{jane} -[owns]-> {email}", "evidence": [str(run)]},
    ]
    assert result["neighbors"] == [
        {"id": acme, "type": "organization", "value": "Acme Corp", "evidence": [str(seed)]},
        {"id": email, "type": "email", "value": "jane@acme.example", "evidence": [str(run)]},
    ]


async def test_neighbors_filters_by_relation_and_says_when_it_truncated(store: Store) -> None:
    seed = await analyst_input(store)
    jane = await add_entity(store, EntityType.PERSON, "Jane Doe", seed)
    acme = await add_entity(store, EntityType.ORGANIZATION, "Acme Corp", seed)
    first = await add_entity(store, EntityType.EMAIL, "jane@acme.example", seed)
    second = await add_entity(store, EntityType.EMAIL, "jd@acme.example", seed)
    await relate(store, RelationType.EMPLOYED_BY, jane, acme, seed)
    await relate(store, RelationType.OWNS, jane, first, seed)
    await relate(store, RelationType.OWNS, jane, second, seed)
    tools = AgentTools(store, INVESTIGATION, max_results=1)

    result = await tools.neighbors(jane, RelationType.OWNS)

    assert "redirected" not in result
    assert result["relations"] == [
        {"relation": f"{jane} -[owns]-> {first}", "evidence": [str(seed)]}
    ]
    assert [e["id"] for e in result["neighbors"]] == [first]
    assert result["truncated"] == (
        "Showing the first 1 relations; more exist. Narrow the query with relation."
    )


def without_times(records: list[dict[str, object]]) -> list[dict[str, object]]:
    return [{k: v for k, v in r.items() if k != "recorded_at"} for r in records]


async def test_evidence_for_an_entity_follows_a_redirect_and_describes_each_record(
    store: Store, tools: AgentTools
) -> None:
    seed = await analyst_input(store, "analyst named Jane")
    run = await adapter_run(store, "rdap")
    jane = await add_entity(store, EntityType.PERSON, "Jane Doe", seed)
    j_doe = await add_entity(store, EntityType.PERSON, "J. Doe", run)
    confirmation = await analyst_input(store, "analyst confirmed the merge")
    await merge(store, jane, j_doe, confirmation)

    result = await tools.evidence_for(j_doe)

    assert result["item"] == jane
    assert result["redirected"] == f"{j_doe} was merged into {jane}; this answers for {jane}."
    assert without_times(result["evidence"])[:2] == [
        {
            "id": str(seed),
            "kind": "analyst_input",
            "investigation": INVESTIGATION,
            "description": "analyst named Jane",
        },
        {
            "id": str(run),
            "kind": "adapter_run",
            "investigation": INVESTIGATION,
            "adapter": "rdap",
            "adapter_version": "1.0.0",
            "started_at": "2026-12-17T12:00:00Z",
            "egress": "direct",
            "endpoint": "https://dns.quad9.net/dns-query",
            "exit_status": 0,
            "artifacts": [],
        },
    ]
    assert all("recorded_at" in r for r in result["evidence"])


async def test_evidence_for_a_relation_takes_the_form_neighbors_cites_and_truncates(
    store: Store,
) -> None:
    seed = await analyst_input(store)
    first_run = await adapter_run(store, "dns")
    second_run = await adapter_run(store, "dns")
    jane = await add_entity(store, EntityType.PERSON, "Jane Doe", seed)
    email = await add_entity(store, EntityType.EMAIL, "jane@acme.example", seed)
    await relate(store, RelationType.OWNS, jane, email, first_run)
    await relate(store, RelationType.OWNS, jane, email, second_run)
    tools = AgentTools(store, INVESTIGATION, max_results=1)

    result = await tools.evidence_for(f"{jane} -[owns]-> {email}")

    assert result["item"] == f"{jane} -[owns]-> {email}"
    assert [r["id"] for r in result["evidence"]] == [str(first_run)]
    assert result["truncated"] == "Showing the first 1 evidence records of 2."


@pytest.mark.parametrize(
    ("item", "message"),
    [
        ("e99", "no entity e99"),
        ("l1", "l1 is a lead ID; give an entity ID such as e42"),
        ("jane", "not a vante ID: 'jane'"),
        ("e1 -[knows]-> e2", "unknown relation type 'knows'"),
        ("e1 -[owns]-> e2", "no relation e1 -[owns]-> e2"),
    ],
)
async def test_evidence_for_explains_what_it_cannot_answer(
    store: Store, tools: AgentTools, item: str, message: str
) -> None:
    seed = await analyst_input(store)
    await add_entity(store, EntityType.PERSON, "Jane Doe", seed)
    await add_entity(store, EntityType.EMAIL, "jane@acme.example", seed)

    with pytest.raises(AgentToolError) as raised:
        await tools.evidence_for(item)

    assert message in str(raised.value)


async def add_lead(
    store: Store,
    subjects: list[str],
    *,
    states: tuple[LeadState, ...] = (),
    investigation: str = INVESTIGATION,
    result_summary: str | None = None,
    error: str | None = None,
) -> str:
    async with store.write() as tx:
        lead = await tx.create_lead(
            investigation,
            specialist="infra-mapper",
            subjects=[VanteId.parse(s) for s in subjects],
            rationale="map acme's hosts",
            proposed_by=Actor.BLACKBOARD,
            depth=1,
        )
        for state in states:
            await tx.transition_lead(
                lead.id,
                state,
                actor=Actor.SYSTEM,
                result_summary=result_summary if state is LeadState.DONE else None,
                error=error if state is LeadState.FAILED else None,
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
        error="dns timed out",
    )
    await add_lead(
        store,
        [domain],
        states=(LeadState.APPROVED, LeadState.RUNNING, LeadState.DONE),
        result_summary="found 3 hosts",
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
            VanteId.parse(lead), LeadState.DONE, actor=Actor.SYSTEM, result_summary="3 hosts"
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
        error="dns timed out",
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


async def test_open_leads_says_when_it_truncated(store: Store) -> None:
    seed = await analyst_input(store)
    domain = await add_entity(store, EntityType.DOMAIN, "acme.example", seed)
    oldest = await add_lead(store, [domain])
    await add_lead(store, [domain], states=(LeadState.APPROVED,))
    await add_lead(store, [domain])
    tools = AgentTools(store, INVESTIGATION, max_results=1)

    result = await tools.open_leads()

    assert [lead["id"] for lead in result["leads"]] == [oldest]
    assert result["truncated"] == "Showing the oldest 1 of 3 open leads."


@pytest.mark.parametrize("max_results", [0, -1])
def test_agent_tools_need_room_for_at_least_one_result(store: Store, max_results: int) -> None:
    with pytest.raises(ValueError, match="max_results must be at least 1"):
        AgentTools(store, INVESTIGATION, max_results=max_results)


async def test_evidence_for_never_shows_the_agent_credentials_in_an_endpoint(
    store: Store, tools: AgentTools
) -> None:
    run = await adapter_run(store, "shodan", "https://user:pw@api.example/host?key=secret")
    host = await add_entity(store, EntityType.DOMAIN, "acme.example", run)

    result = await tools.evidence_for(host)

    assert result["evidence"][0]["endpoint"] == "https://***@api.example/host?***"


async def test_an_entity_cites_at_most_ten_evidence_ids_and_says_where_the_rest_are(
    store: Store, tools: AgentTools
) -> None:
    runs = [await adapter_run(store) for _ in range(11)]
    domain = await add_entity(store, EntityType.DOMAIN, "acme.example", runs[0])
    for run in runs[1:]:
        await add_entity(store, EntityType.DOMAIN, "acme.example", run)

    [entity] = (await tools.find_entities(text="acme"))["entities"]

    assert entity["id"] == domain
    assert entity["evidence"] == [str(run) for run in runs[:10]]
    assert entity["evidence_truncated"] == "Showing 10 of 11; evidence_for lists them all."


async def test_a_lead_lists_at_most_ten_subjects_in_the_backlog_and_the_cap_in_get_lead(
    store: Store,
) -> None:
    seed = await analyst_input(store)
    hosts = [
        await add_entity(store, EntityType.DOMAIN, f"h{n}.acme.example", seed) for n in range(12)
    ]
    lead = await add_lead(store, hosts)

    [backlog_entry] = (await AgentTools(store, INVESTIGATION).open_leads())["leads"]
    detail = await AgentTools(store, INVESTIGATION, max_results=11).get_lead(lead)

    assert backlog_entry["subjects"] == hosts[:10]
    assert backlog_entry["subjects_truncated"] == "Showing 10 of 12; get_lead lists more."
    assert detail["subjects"] == hosts[:11]
    assert detail["subjects_truncated"] == "Showing 11 of 12."


async def test_evidence_for_a_relation_follows_a_redirect_on_either_end(
    store: Store, tools: AgentTools
) -> None:
    seed = await analyst_input(store)
    run = await adapter_run(store, "rdap")
    jane = await add_entity(store, EntityType.PERSON, "Jane Doe", seed)
    j_doe = await add_entity(store, EntityType.PERSON, "J. Doe", seed)
    email = await add_entity(store, EntityType.EMAIL, "jane@acme.example", seed)
    await relate(store, RelationType.OWNS, j_doe, email, run)
    await merge(store, jane, j_doe, seed)

    result = await tools.evidence_for(f"{j_doe} -[owns]-> {email}")

    assert result["item"] == f"{jane} -[owns]-> {email}"
    assert result["redirected"] == f"{j_doe} was merged into {jane}; this answers for {jane}."
    assert [r["id"] for r in result["evidence"]] == [str(run)]


async def test_open_leads_explains_an_investigation_that_does_not_exist(store: Store) -> None:
    with pytest.raises(AgentToolError, match="no investigation named 'gone'"):
        await AgentTools(store, "gone").open_leads()
