"""The specialists and adapters vante ships, working together from seed to graph, offline.

Model replies are scripted and the adapters are fake: an `httpx2.MockTransport` stands in for
every source a native adapter asks, and a fake container CLI for every adapter image.
pytest-socket blocks the network, so a call that slips past a fake fails loudly instead of
leaving the machine.
"""

import json
import re
from dataclasses import dataclass
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest
from end_to_end_support import (
    LEAD_AGENT_TOOLS,
    LeadModel,
    Seen,
    SpecialistModel,
    Step,
    Until,
    World,
    asked_with,
    asserting,
    call,
    entity_id,
    finish,
    leads,
    only,
    run_on,
    session,
    turn,
)
from fake_llm import ScriptedTurn, models
from shipped_sources import COMPANY_NUMBER, EMAIL, LEI, image_output, sources

from vante.agent_tools import OPEN_LEAD_STATES
from vante.export import export_graphml, export_json
from vante.project import init_project, new_investigation
from vante.schema import EntityType, RelationType, VanteId
from vante.store import Actor, Claim, ClaimStatus, Lead, LeadState, Store

pytestmark = pytest.mark.usefixtures("shipped_environment")

GRAPHML = "{http://graphml.graphdrawing.org/xmlns}"


def states(found: list[Lead]) -> dict[VanteId, LeadState]:
    return {lead.id: lead.state for lead in found}


async def claim_of(project: Path, wanted: str) -> str:
    """The ID of the one claim asserting `wanted` (see `asserting`)."""
    async with await Store.open(project) as store:
        [claim] = [c for c in await store.claims() if asserting(c, wanted)]
    return str(claim.id)


async def of_type(store: Store, type_: EntityType) -> list[VanteId]:
    return [e.id for e in (await store.snapshot()).entities if e.type is type_]


@dataclass(frozen=True)
class EmailCase:
    """The investigation of `EMAIL`, carried from one session to the next."""

    project: Path
    world: World
    specialists: SpecialistModel
    lead_agent: LeadModel
    known: dict[str, str]
    """The ID of each entity the specialists' plans cite, by value, once it is stored."""


@dataclass(frozen=True)
class Outcome:
    """The claims and leads once the last specialist finished. Nothing after it changes them."""

    claims: list[Claim]
    leads: list[Lead]


def email_case_plans(world: World, known: dict[str, str]) -> SpecialistModel:
    """What each specialist does on its leads. page-reader reads the domain's ID from `known`."""

    def username_from_local_part(ctx: Seen) -> ScriptedTurn:
        return turn(
            call(
                "propose_entity",
                type="username",
                value="jane",
                confidence=0.5,
                rationale="the local part of the address",
                evidence=["v1"],
            )
        )

    def team_page_claims(ctx: Seen) -> ScriptedTurn:
        [capture] = ctx.results[0]["evidence_ids"]
        cite = {"evidence": [capture], "confidence": 0.9, "rationale": "the team page says so"}
        return turn(
            call("propose_entity", type="person", value="Jane Doe", **cite),
            call("propose_entity", type="organization", value="Acme Corp", **cite),
        )

    def team_page_relations(ctx: Seen) -> ScriptedTurn:
        capture = ctx.results[0]["evidence_ids"][0]
        jane, acme = (answer["claim"] for answer in ctx.results[-2:])
        cite = {"evidence": [capture], "confidence": 0.9}
        return turn(
            call(
                "propose_relation",
                source=jane,
                type="employed_by",
                target=acme,
                rationale="the team page names Jane Doe at Acme Corp",
                **cite,
            ),
            call(
                "propose_relation",
                source=acme,
                type="owns",
                target=known["acme.com"],
                rationale="the team page is Acme Corp's own site",
                **cite,
            ),
        )

    def same_as(ctx: Seen) -> ScriptedTurn:
        gleif = next(r for r in ctx.results if isinstance(r, dict) and r.get("adapter") == "gleif")
        match = gleif["new_entity_ids"][0]  # GLEIF records the match before its parent
        return turn(
            call(
                "propose_relation",
                source=ctx.subject("organization"),
                type="same_as",
                target=match,
                evidence=gleif["evidence_ids"],
                confidence=0.8,
                rationale="same name and jurisdiction, and the officer Jane Doe",
            )
        )

    org_runs: list[Step] = [
        run_on("gleif", "organization"),
        run_on("companies-house", "organization"),
    ]
    return SpecialistModel.of(
        world.specialists,
        email_recon=[
            [
                run_on("user-scanner", "email"),
                run_on("email-domain", "email"),
                run_on("web-search", "email"),
                username_from_local_part,
                finish("e1 is on github; proposed username jane."),
            ]
        ],
        infra_mapper=[
            [
                run_on("dns", "domain"),
                run_on("crtsh", "domain"),
                run_on("rdap", "domain"),
                finish(),
            ],
            [run_on("rdap", "ip"), finish()],
        ],
        page_reader=[
            [
                run_on("archive-page", "url"),
                lambda ctx: turn(
                    call("read_artifact", evidence_id=ctx.results[0]["evidence_ids"][0])
                ),
                team_page_claims,
                team_page_relations,
                finish("Proposed Jane Doe, Acme Corp, employed_by and owns from the capture."),
            ]
        ],
        username_hunter=[
            [run_on("maigret", "username"), run_on("web-search", "username"), finish()]
        ],
        org_profiler=[
            [*org_runs, same_as, finish("Proposed same_as for the GLEIF match.")],
            [*org_runs, finish("The registry identifiers resolve to the subject.")],
        ],
    )


async def follow_the_email(case: EmailCase, recon: VanteId) -> None:
    """Approve the lead on the email, then the leads its results bring."""
    project, world = case.project, case.world

    # The email leads to its domain and a search result: infra-mapper and page-reader leads.
    await session(project, "acme", world, f"/approve {recon}\n", until=Until(finished=1))
    after_recon = await leads(project)
    domain_lead = only(after_recon, "infra-mapper")
    page_lead = only(after_recon, "page-reader")
    assert {domain_lead.state, page_lead.state} == {LeadState.PROPOSED}
    case.known["acme.com"] = str(await entity_id(project, EntityType.DOMAIN, "acme.com"))

    # The domain's address leads to another infra-mapper lead; the page to claims.
    await session(
        project,
        "acme",
        world,
        f"/approve {domain_lead.id}\n/approve {page_lead.id}\n",
        until=Until(finished=2),
    )
    ip_lead = only(await leads(project), "infra-mapper", LeadState.PROPOSED)
    await session(project, "acme", world, f"/approve {ip_lead.id}\n", until=Until(finished=1))

    async with await Store.open(project) as store:
        claims = {str(c.id): c for c in await store.claims()}
    assert {c.status for c in claims.values()} == {ClaimStatus.PROPOSED}


async def confirm_what_the_page_says(case: EmailCase) -> tuple[str, ...]:
    """Confirm four claims under the policy `on`, and return them."""
    project, world = case.project, case.world

    jane = await claim_of(project, "Jane Doe")
    acme = await claim_of(project, "Acme Corp")
    works = await claim_of(project, "employed_by")
    username_claim = await claim_of(project, "jane")
    confirmed = (username_claim, jane, acme, works)
    backlog_before = states(await leads(project))
    runs_before = len(world.containers.runs)
    served_before = len(case.specialists.served)
    confirm = "".join(f"/confirm {c}\n" for c in confirmed)
    await session(project, "acme", world, f"/auto on\n{confirm}")
    # Confirmation starts no work, even when the policy approves everything (ADR-0027).
    assert states(await leads(project)) == backlog_before
    assert len(world.containers.runs) == runs_before
    assert len(case.specialists.served) == served_before
    return confirmed


async def ask_for_the_next_leads(
    case: EmailCase, confirmed: tuple[str, ...]
) -> tuple[VanteId, VanteId]:
    """The lead agent proposes username-hunter on the username and org-profiler on the
    organization. Returns their leads."""
    project, world = case.project, case.world

    username = await entity_id(project, EntityType.USERNAME, "jane")
    organization = await entity_id(project, EntityType.ORGANIZATION, "Acme Corp")
    case.lead_agent.on["Who should we look at next?"] = turn(
        call(
            "propose_lead",
            specialist="username-hunter",
            subjects=[str(username)],
            rationale="the confirmed username",
        ),
        call(
            "propose_lead",
            specialist="org-profiler",
            subjects=[str(organization)],
            rationale="the confirmed employer",
        ),
    )
    await session(
        project, "acme", world, "/auto on\nWho should we look at next?\n", ("• Done.", "")
    )
    proposed = await leads(project)
    hunter = only(proposed, "username-hunter")
    profiler = only(proposed, "org-profiler")
    for lead in (hunter, profiler):
        assert (lead.proposed_by, lead.state) == (Actor.LEAD_AGENT, LeadState.PROPOSED)
    # The lead agent was told what the analyst decided since its last turn.
    asked = asked_with(case.lead_agent, "Who should we look at next?")
    told = str(asked.messages[0].content)
    assert "## Claim decisions since your last turn" in told
    for claim in confirmed:
        assert f"- {claim} confirmed as e" in told
    assert set(asked.tool_names) == LEAD_AGENT_TOOLS
    return hunter.id, profiler.id


async def merge_with_the_registry_match(case: EmailCase, hunter: VanteId, profiler: VanteId) -> str:
    """org-profiler records the registry match and its officer, and proposes same_as. Returns
    that claim, confirmed."""
    project, world = case.project, case.world

    await session(
        project, "acme", world, f"/approve {hunter} {profiler}\n", until=Until(finished=2)
    )
    merge = await claim_of(project, "same_as")
    out = await session(
        project, "acme", world, f"/confirm {merge}\n", ("[y/N]", "y\n"), ("redirects", "")
    )
    assert f"Confirmed {merge}" in out
    return merge


async def rerun_on_the_merged_organization(case: EmailCase, organization: VanteId) -> Outcome:
    """A rerun reuses the merged organization through its registry identifiers."""
    project, world = case.project, case.world

    async with await Store.open(project) as store:
        organizations = await of_type(store, EntityType.ORGANIZATION)
    await session(
        project, "acme", world, f"/run org-profiler {organization}\n", until=Until(finished=1)
    )
    async with await Store.open(project) as store:
        assert await of_type(store, EntityType.ORGANIZATION) == organizations
        survivor = await store.get_entity(organization)
        officers = [
            r for r in await store.relations_of(organization) if r.type is RelationType.OFFICER_OF
        ]
        outcome = Outcome(await store.claims(), await store.list_leads("acme"))
    assert survivor.id == organization
    assert f"lei:{LEI}" in survivor.identifiers
    assert f"gb-coh:{COMPANY_NUMBER}" in survivor.identifiers
    assert len(officers) == 1
    assert sum(asserting(c, "same_as") for c in outcome.claims) == 1
    return outcome


async def check_the_export(project: Path, organization: VanteId) -> None:
    """The export holds the sourced cross-domain graph with the new types and relations."""
    document = json.loads(await export_json(project))
    types = {e["type"] for e in document["entities"]}
    assert {"email", "platform", "domain", "ip", "certificate", "netblock", "username"} <= types
    assert {"person", "organization"} <= types
    relations = {r["type"] for r in document["relations"]}
    assert {
        "has_account_on",
        "in_domain",
        "resolves_to",
        "subdomain_of",
        "name_server",
        "covers",
        "in_netblock",
        "owns",
        "officer_of",
        "employed_by",
    } <= relations
    [(parent, owned)] = [
        (r["source"], r["target"])
        for r in document["relations"]
        if r["type"] == "owns" and r["attributes"] == {"parent": ["ultimate"]}
    ]
    names = {e["id"]: e["value"] for e in document["entities"]}
    assert (names[parent], owned) == ("ACME HOLDINGS PLC", str(organization))
    evidence = {ev["id"] for ev in document["evidence"]}
    for fact in [*document["entities"], *document["relations"]]:
        assert fact["evidence"]
        assert set(fact["evidence"]) <= evidence
    graph = ET.fromstring(await export_graphml(project))  # noqa: S314
    data = {
        key: {d.text for d in graph.iter(f"{GRAPHML}data") if d.get("key") == key}
        for key in ("n_type", "e_type")
    }
    assert data == {"n_type": types, "e_type": relations}


async def check_what_is_left_open(
    project: Path, outcome: Outcome, confirmed: tuple[str, ...]
) -> list[str]:
    """The result: decided and open claims, and an open lead backlog. Returns their IDs."""
    status = {str(c.id): c.status for c in outcome.claims}
    for claim in confirmed:
        assert status[claim] is ClaimStatus.CONFIRMED
    open_claim = await claim_of(project, "owns")
    assert status[open_claim] is ClaimStatus.PROPOSED
    backlog = [lead for lead in outcome.leads if lead.state in OPEN_LEAD_STATES]
    [forum] = backlog  # The username's search result waits for the analyst.
    assert (forum.specialist, forum.state) == ("page-reader", LeadState.PROPOSED)
    return [*status, *(str(lead.id) for lead in backlog)]


async def reopen_without_a_model(case: EmailCase, outcome: Outcome, open_ids: list[str]) -> None:
    """The leads and claims read back as they were left."""
    project, world = case.project, case.world
    reopened = await session(project, "acme", world, "/leads\n/claims all\n")
    assert "no lead model" in reopened
    assert await leads(project) == outcome.leads
    async with await Store.open(project) as store:
        assert await store.claims() == outcome.claims
    for vante_id in open_ids:
        assert re.search(rf"\b{vante_id}\b", reopened), vante_id


async def test_an_email_seed_leads_to_a_confirmed_employer_infrastructure_officers_and_a_merge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = World.shipped(tmp_path, sources, image_output())
    project = await init_project(tmp_path / "case")
    created = await new_investigation(
        project,
        "acme",
        [f"email:{EMAIL}"],
        purpose="Who is behind jane@acme.com?",
        blackboard=lambda: world.blackboard(project),
    )
    [recon] = created.proposals
    assert (recon.specialist, recon.proposed_by) == ("email-recon", Actor.BLACKBOARD)

    known: dict[str, str] = {}
    case = EmailCase(project, world, email_case_plans(world, known), LeadModel(script=[]), known)
    models(monkeypatch, case.specialists, case.lead_agent)

    await follow_the_email(case, recon.id)
    confirmed = await confirm_what_the_page_says(case)
    hunter, profiler = await ask_for_the_next_leads(case, confirmed)
    merge = await merge_with_the_registry_match(case, hunter, profiler)
    organization = await entity_id(project, EntityType.ORGANIZATION, "Acme Corp")
    outcome = await rerun_on_the_merged_organization(case, organization)
    await check_the_export(project, organization)
    assert case.specialists.unused() == {}
    assert case.lead_agent.on == {}
    open_ids = await check_what_is_left_open(project, outcome, (*confirmed, merge))

    # Reopen with no model at all.
    monkeypatch.delenv("VANTE_MODELS__LEAD")
    await reopen_without_a_model(case, outcome, open_ids)
