"""`AgentTools`: finding entities and following their relations."""

import pytest
from agent_tools_support import adapter_run, add_entity, merge, relate
from store_support import INVESTIGATION, analyst_input

from vante.agent_tools import AgentTools
from vante.schema import Entity, EntityType, RelationType
from vante.store import (
    Relation,
    Store,
)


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


async def test_find_entities_filters_by_type_and_names_the_call_for_the_next_page(
    store: Store,
) -> None:
    evidence = await analyst_input(store)
    first = await add_entity(store, EntityType.DOMAIN, "a.acme.example", evidence)
    second = await add_entity(store, EntityType.DOMAIN, "b.acme.example", evidence)
    third = await add_entity(store, EntityType.DOMAIN, "c.acme.example", evidence)
    await add_entity(store, EntityType.EMAIL, "jane@acme.example", evidence)
    tools = AgentTools(store, INVESTIGATION, max_results=2)

    result = await tools.find_entities(EntityType.DOMAIN, "acme")
    next_page = await tools.find_entities(EntityType.DOMAIN, "acme", offset=2)

    assert [e["id"] for e in result["entities"]] == [first, second]
    assert result["truncated"] == (
        'Showing entities 1-2; more match. Call find_entities(type="domain", text="acme", '
        "offset=2) for the next page, or narrow the search with type or text."
    )
    assert [e["id"] for e in next_page["entities"]] == [third]
    assert "truncated" not in next_page


async def test_find_entities_without_filters_pages_through_every_entity(store: Store) -> None:
    evidence = await analyst_input(store)
    hosts = [
        await add_entity(store, EntityType.DOMAIN, f"h{n}.acme.example", evidence) for n in range(5)
    ]
    tools = AgentTools(store, INVESTIGATION, max_results=2)

    page = await tools.find_entities(offset=2)

    assert [e["id"] for e in page["entities"]] == hosts[2:4]
    assert page["truncated"] == (
        "Showing entities 3-4; more match. Call find_entities(offset=4) for the next page, "
        "or narrow the search with type or text."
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


async def test_neighbors_filters_by_relation_and_names_the_call_for_the_next_page(
    store: Store,
) -> None:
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
    next_page = await tools.neighbors(jane, RelationType.OWNS, offset=1)

    assert "redirected" not in result
    assert result["relations"] == [
        {"relation": f"{jane} -[owns]-> {first}", "evidence": [str(seed)]}
    ]
    assert [e["id"] for e in result["neighbors"]] == [first]
    assert result["truncated"] == (
        f'Showing relations 1-1 of 2. Call neighbors(entity_id="{jane}", relation="owns", '
        "offset=1) for the next page."
    )
    assert [r["relation"] for r in next_page["relations"]] == [f"{jane} -[owns]-> {second}"]
    assert [e["id"] for e in next_page["neighbors"]] == [second]
    assert "truncated" not in next_page


async def test_neighbors_pages_through_more_relations_of_one_type_than_the_cap(
    store: Store,
) -> None:
    seed = await analyst_input(store)
    acme = await add_entity(store, EntityType.DOMAIN, "acme.example", seed)
    hosts = [
        await add_entity(store, EntityType.DOMAIN, f"h{n}.acme.example", seed) for n in range(5)
    ]
    for host in hosts:
        await relate(store, RelationType.SUBDOMAIN_OF, host, acme, seed)
    tools = AgentTools(store, INVESTIGATION, max_results=2)

    middle = await tools.neighbors(acme, RelationType.SUBDOMAIN_OF, offset=2)
    last = await tools.neighbors(acme, RelationType.SUBDOMAIN_OF, offset=4)

    assert [e["id"] for e in middle["neighbors"]] == hosts[2:4]
    assert middle["truncated"] == (
        f'Showing relations 3-4 of 5. Call neighbors(entity_id="{acme}", '
        'relation="subdomain_of", offset=4) for the next page.'
    )
    assert [e["id"] for e in last["neighbors"]] == hosts[4:]
    assert "truncated" not in last


async def test_neighbors_next_page_call_names_the_surviving_entity(store: Store) -> None:
    seed = await analyst_input(store)
    jane = await add_entity(store, EntityType.PERSON, "Jane Doe", seed)
    j_doe = await add_entity(store, EntityType.PERSON, "J. Doe", seed)
    for address in ("a@acme.example", "b@acme.example"):
        email = await add_entity(store, EntityType.EMAIL, address, seed)
        await relate(store, RelationType.OWNS, jane, email, seed)
    await merge(store, jane, j_doe, seed)
    tools = AgentTools(store, INVESTIGATION, max_results=1)

    result = await tools.neighbors(j_doe)

    assert result["truncated"] == (
        f'Showing relations 1-1 of 2. Call neighbors(entity_id="{jane}", offset=1) '
        "for the next page."
    )


async def test_an_entity_cites_at_most_ten_evidence_ids_and_names_the_call_for_the_rest(
    store: Store, tools: AgentTools
) -> None:
    runs = [await adapter_run(store) for _ in range(11)]
    domain = await add_entity(store, EntityType.DOMAIN, "acme.example", runs[0])
    for run in runs[1:]:
        await add_entity(store, EntityType.DOMAIN, "acme.example", run)

    [entity] = (await tools.find_entities(text="acme"))["entities"]

    assert entity["id"] == domain
    assert entity["evidence"] == [str(run) for run in runs[:10]]
    assert entity["evidence_truncated"] == (
        f'Showing evidence 1-10 of 11. Call evidence_for(item="{domain}", offset=10) '
        "for the next page."
    )
    rest = await tools.evidence_for(domain, offset=10)
    assert [r["id"] for r in rest["evidence"]] == [str(runs[10])]


async def test_neighbors_caps_a_relations_evidence_ids_and_names_the_call_for_the_rest(
    store: Store, tools: AgentTools
) -> None:
    runs = [await adapter_run(store) for _ in range(11)]
    jane = await add_entity(store, EntityType.PERSON, "Jane Doe", runs[0])
    email = await add_entity(store, EntityType.EMAIL, "jane@acme.example", runs[0])
    for run in runs:
        await relate(store, RelationType.OWNS, jane, email, run)

    [relation] = (await tools.neighbors(jane))["relations"]

    assert relation["evidence"] == [str(run) for run in runs[:10]]
    assert relation["evidence_truncated"] == (
        f'Showing evidence 1-10 of 11. Call evidence_for(item="{jane} -[owns]-> {email}", '
        "offset=10) for the next page."
    )


async def test_entities_and_relations_carry_their_attributes_when_they_have_any(
    store: Store, tools: AgentTools
) -> None:
    seed = await analyst_input(store)
    async with store.write() as tx:
        host = await tx.upsert_entity(
            Entity(type=EntityType.DOMAIN, value="mail.acme.example", attributes={"ttl": 300}),
            evidence=seed,
        )
        ip = await tx.upsert_entity(Entity(type=EntityType.IP, value="192.0.2.7"), evidence=seed)
        await tx.upsert_relation(
            Relation(RelationType.RESOLVES_TO, host.id, ip.id, {"record": "A"}), evidence=seed
        )

    [found] = (await tools.find_entities(EntityType.DOMAIN))["entities"]
    result = await tools.neighbors(str(host.id))

    assert found["attributes"] == {"ttl": 300}
    assert result["relations"] == [
        {
            "relation": f"{host.id} -[resolves_to]-> {ip.id}",
            "attributes": {"record": "A"},
            "evidence": [str(seed)],
        }
    ]
    assert result["neighbors"] == [
        {"id": str(ip.id), "type": "ip", "value": "192.0.2.7", "evidence": [str(seed)]}
    ]


@pytest.mark.parametrize(
    ("entity_type", "stored", "asked"),
    [
        (EntityType.PHONE, "+14155550100", "+1 415-555-0100"),
        (EntityType.DOMAIN, "acme.example", "ACME.example."),
        (EntityType.IP, "2001:db8::1", "2001:0db8:0000:0000:0000:0000:0000:0001"),
    ],
)
async def test_find_entities_finds_a_hard_identifier_however_it_is_spelled(
    store: Store, tools: AgentTools, entity_type: EntityType, stored: str, asked: str
) -> None:
    evidence = await analyst_input(store)
    found = await add_entity(store, entity_type, stored, evidence)

    typed = await tools.find_entities(entity_type, asked)
    untyped = await tools.find_entities(text=asked)

    assert [e["id"] for e in typed["entities"]] == [found]
    assert [e["id"] for e in untyped["entities"]] == [found]


async def test_find_entities_lists_the_identifier_spelled_otherwise_first_and_once(
    store: Store,
) -> None:
    evidence = await analyst_input(store)
    sub = await add_entity(store, EntityType.DOMAIN, "mail.acme.example", evidence)
    other = await add_entity(store, EntityType.DOMAIN, "www.acme.example", evidence)
    acme = await add_entity(store, EntityType.DOMAIN, "acme.example", evidence)
    tools = AgentTools(store, INVESTIGATION, max_results=2)

    first = await tools.find_entities(EntityType.DOMAIN, "ACME.example")
    second = await tools.find_entities(EntityType.DOMAIN, "ACME.example", offset=2)

    assert [e["id"] for e in first["entities"]] == [acme, sub]
    assert "offset=2)" in first["truncated"]
    assert [e["id"] for e in second["entities"]] == [other]
    assert "truncated" not in second


async def test_find_entities_matches_a_soft_type_by_substring_only(
    store: Store, tools: AgentTools
) -> None:
    evidence = await analyst_input(store)
    await add_entity(store, EntityType.DOMAIN, "acme.example", evidence)

    result = await tools.find_entities(EntityType.ORGANIZATION, "ACME.example.")

    assert result == {"entities": []}
