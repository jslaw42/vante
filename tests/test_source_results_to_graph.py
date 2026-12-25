"""What sources say about addresses and email accounts, from a seed to the graph, offline.

Each test goes through vante's own adapters, ingest and store, in a session with the specialists
vante ships and scripted model replies. An `httpx2.MockTransport` stands in for every source;
pytest-socket blocks the network. Every person, breach and address here is invented.
"""

import json
import re
from pathlib import Path
from typing import Any

import httpx2
import pytest
from end_to_end_support import (
    LeadModel,
    SpecialistModel,
    Until,
    World,
    call,
    finish,
    leads,
    only,
    run_on,
    session,
    tool_answers,
    turn,
)
from fake_llm import graph_result, models
from source_support import by_host, runs_in, snapshot

from vante.project import init_project, new_investigation
from vante.schema import Entity, EntityType, RelationType
from vante.store import ClaimStatus, LeadState, Relation, Store

pytestmark = pytest.mark.usefixtures("source_environment")

SHODAN = "internetdb.shodan.io"
XPOSEDORNOT = "api.xposedornot.com"
GRAVATAR = "api.gravatar.com"

FIXTURES = Path(__file__).parent / "fixtures"

# ---------------------------------------------------------------------------------------------
# Two runs of Shodan

IP = "2d00:db8::1"
"""Shodan is only asked about public addresses, and IANA hasn't allocated this one to anybody."""


def host(**found: list[Any]) -> dict[str, Any]:
    empty: dict[str, Any] = {"ports": [], "cpes": [], "hostnames": [], "tags": [], "vulns": []}
    return {"ip": IP} | empty | found


async def test_a_second_shodan_run_shows_the_newer_ports_and_keeps_both_answers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    older = host(ports=[22, 80], tags=["vpn"], hostnames=["stranger.example"])
    newer = host(ports=[80, 443])
    answers = [older, newer]

    def shodan(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == f"/{IP}", request.url
        return httpx2.Response(200, json=answers.pop(0))

    world = World.shipped(tmp_path, by_host({SHODAN: shodan}))
    project = await init_project(tmp_path / "case")
    created = await new_investigation(
        project, "acme", [f"ip:{IP}"], blackboard=lambda: world.blackboard(project)
    )
    first = only(list(created.proposals), "infra-mapper")
    [subject] = first.subjects
    look = turn(call("find_entities", type="ip"))
    specialists = SpecialistModel.of(
        world.specialists, infra_mapper=[[run_on("shodan", "ip"), look, finish()]] * 2
    )
    models(monkeypatch, specialists, LeadModel(script=[]))

    async def ports_after(command: str) -> tuple[Any, dict[str, Any]]:
        """The ports the specialist is shown after its run, and the attributes stored."""
        await session(project, "acme", world, f"{command}\n", until=Until(finished=1))
        [shown] = graph_result(tool_answers(specialists)[-1])["entities"]
        [stored] = (await snapshot(project)).entities  # The hostname became no Domain.
        assert stored.id == subject
        return shown["attributes"]["shodan_ports"], stored.attributes

    assert await ports_after(f"/approve {first.id}") == (
        [22, 80],
        {
            "shodan_ports": [22, 80],
            "shodan_tags": ["vpn"],
            "shodan_hostnames": ["stranger.example"],
        },
    )
    # The tag and hostname that are gone go too.
    assert await ports_after(f"/run infra-mapper {subject}") == (
        [80, 443],
        {"shodan_ports": [80, 443]},
    )

    async with await Store.open(project) as store:
        known = await store.snapshot()
        runs = runs_in(known)
        kept = [
            json.loads(store.artifact_path(a.sha256).read_bytes())
            for run in runs.values()
            for a in run.artifacts
        ]
    [entity] = known.entities
    assert [run.adapter for run in runs.values()] == ["shodan", "shodan"]
    assert set(runs) <= set(entity.evidence)
    assert [answer["response"] for [answer] in kept] == [older, newer]
    [observed] = entity.snapshots
    assert observed.evidence == list(runs)[1]
    assert answers == []
    assert specialists.unused() == {}


# ---------------------------------------------------------------------------------------------
# Breaches and accounts of an email address

EMAIL = "ada@widgets.example"
"""The address whose hash `fixtures/gravatar/profile.json` is for."""
BREACH = {
    "breach": "Fictional-Forum-2024",
    "domain": "forum.example",
    "xposed_data": "Email addresses;Usernames",
    "xposed_date": "2024",
    "xposed_records": 1234,
}


def breaches(request: httpx2.Request) -> httpx2.Response:
    assert request.url.params["email"] == EMAIL
    return httpx2.Response(200, json={"ExposedBreaches": {"breaches_details": [BREACH]}})


def profile(request: httpx2.Request) -> httpx2.Response:
    body = json.loads((FIXTURES / "gravatar" / "profile.json").read_text())
    assert request.url.path == f"/v3/profiles/{body['hash']}"
    return httpx2.Response(200, json=body)


async def test_an_email_seed_yields_its_breach_and_accounts_as_facts_and_its_owner_as_claims(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = World.shipped(tmp_path, by_host({XPOSEDORNOT: breaches, GRAVATAR: profile}))
    project = await init_project(tmp_path / "case")
    created = await new_investigation(
        project, "acme", [f"email:{EMAIL}"], blackboard=lambda: world.blackboard(project)
    )
    recon = only(list(created.proposals), "email-recon")
    [email] = recon.subjects
    specialists = SpecialistModel.of(
        world.specialists,
        email_recon=[[run_on("xposedornot", "email"), run_on("gravatar", "email"), finish()]],
    )
    models(monkeypatch, specialists, LeadModel(script=[]))

    await session(project, "acme", world, f"/approve {recon.id}\n", until=Until(finished=1))
    listed = await session(project, "acme", world, "/claims\n")

    async with await Store.open(project) as store:
        known = await store.snapshot()
        claims = await store.claims()
    # The breach and the accounts are facts, each resting on the run that found it. The account
    # its owner hides is left out, and nothing else became an entity.
    adapter_of = {evidence: run.adapter for evidence, run in runs_in(known).items()}
    values = {e.id: (e.type.value, e.normalized_key) for e in known.entities}
    facts = {
        (r.type, *values[r.target], *(adapter_of[e] for e in r.evidence)) for r in known.relations
    }
    assert facts == {
        (RelationType.EXPOSED_IN, "breach", "fictional-forum-2024", "xposedornot"),
        (RelationType.HAS_ACCOUNT_ON, "platform", "gravatar", "gravatar"),
        (RelationType.HAS_ACCOUNT_ON, "platform", "github", "gravatar"),
        (RelationType.HAS_ACCOUNT_ON, "platform", "social.example", "gravatar"),
    }
    assert {r.source for r in known.relations} == {email}
    assert set(values) == {email, *(r.target for r in known.relations)}

    # The name and the employer are claims, which `/claims` lists for the analyst to decide.
    person, employer, owns, employed_by = claims
    assert person.asserts == Entity(type=EntityType.PERSON, value="Ada Example")
    assert employer.asserts == Entity(type=EntityType.ORGANIZATION, value="Example Widgets Ltd")
    assert owns.asserts == Relation(RelationType.OWNS, person.id, email)
    assert employed_by.asserts == Relation(RelationType.EMPLOYED_BY, person.id, employer.id)
    for claim in claims:
        assert claim.status is ClaimStatus.PROPOSED
        assert [adapter_of[e] for e in claim.evidence] == ["gravatar"]
        assert re.search(rf"\b{claim.id}\b", listed), claim.id

    # Breaches and platforms receive no leads.
    assert [(lead.id, lead.state) for lead in await leads(project)] == [(recon.id, LeadState.DONE)]
    assert specialists.unused() == {}
