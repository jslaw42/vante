"""The M6 walking skeleton (#269): the new sources, followed from a seed to the graph, offline.

Each test exercises one exit criterion of docs/m6.md through vante's own adapters, ingest and
store, in a session with the specialists vante ships and scripted model replies. An
`httpx2.MockTransport` stands in for every source; pytest-socket blocks the network. Every
person, company, breach and address here is invented.
"""

import json
import re
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

import httpx2
import pytest
from fake_companies_house import both_registers
from fake_llm import FAKE_LEAD, graph_result, models
from skeleton_support import (
    LeadModel,
    SpecialistModel,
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

from vante.project import init_project, new_investigation
from vante.schema import Entity, EntityType, RelationType, VanteId
from vante.store import Actor, AdapterRun, ClaimStatus, LeadState, Relation, Snapshot, Store

type Source = Callable[[httpx2.Request], httpx2.Response]

SHODAN = "internetdb.shodan.io"
XPOSEDORNOT = "api.xposedornot.com"
GRAVATAR = "api.gravatar.com"
COMPANIES_HOUSE = "api.company-information.service.gov.uk"
RECHERCHE = "recherche-entreprises.api.gouv.fr"

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(autouse=True)
def environment(clean_environment: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("VANTE_MODELS__LEAD", FAKE_LEAD)
    monkeypatch.setenv("VANTE_KEYS__COMPANIES_HOUSE", "ch-test-key")


def by_host(sources: Mapping[str, Source]) -> Source:
    """Every source a test's adapters ask, by host. Any other request fails its adapter run."""

    def answer(request: httpx2.Request) -> httpx2.Response:
        assert request.url.host in sources, f"no fake answers {request.url}"
        return sources[request.url.host](request)

    return answer


async def snapshot(project: Path) -> Snapshot:
    async with await Store.open(project) as store:
        return await store.snapshot()


def runs_in(known: Snapshot) -> dict[VanteId, AdapterRun]:
    """The adapter runs by their evidence ID, oldest first; seeds have evidence of their own."""
    return {e.id: e.record for e in known.evidence if isinstance(e.record, AdapterRun)}


# ---------------------------------------------------------------------------------------------
# The registers


def french_officer(first_names: str, family_name: str, born: str, role: str) -> dict[str, Any]:
    return {
        "nom": family_name,
        "prenoms": first_names,
        "date_de_naissance": born,
        "qualite": role,
        "type_dirigeant": "personne physique",
    }


OPTED_OUT = french_officer("[PROTÉGÉ]", "[PROTÉGÉ]", "[PROTÉGÉ]", "Administrateur")
AUDITOR = {
    "siren": "222222226",
    "denomination": "AUDIT FICTIF",
    "qualite": "Commissaire aux comptes titulaire",
    "type_dirigeant": "personne morale",
}


def french_company(siren: str, name: str, *officers: dict[str, Any]) -> dict[str, Any]:
    return {
        "siren": siren,
        "nom_complet": name,
        "nom_raison_sociale": name,
        "etat_administratif": "A",
        "siege": {"adresse": "1 RUE DE L'EXEMPLE 75001 PARIS"},
        "dirigeants": list(officers),
    }


EXEMPLE = french_company(
    "123456782",
    "EXEMPLE SAS",
    french_officer("ZOÉ ANNE", "MARTIN-EXEMPLE", "1970-03", "Président de SAS"),
    OPTED_OUT,
    AUDITOR,
)
"""A company with a person, an opted-out person and an organization as officers."""

NAMESAKES = (
    french_company(
        "123456782",
        "EXEMPLE SAS",
        french_officer("ROBIN", "SAMPLE", "1960-12", "Gérant"),
        french_officer("ROBIN", "SAMPLE", "1990-01", "Directeur Général"),
        french_officer("LUC", "FICTIF", "1980-05", "Administrateur"),
    ),
    french_company(
        "111111118", "AUTRE SAS", french_officer("ROBIN", "SAMPLE", "1960-12", "Gérant")
    ),
)
"""What the French person search finds for Robin Sample: three officers and a colleague."""


def french_register(
    companies: Mapping[str, Sequence[dict[str, Any]]] | None = None,
    people: Mapping[tuple[str, str], Sequence[dict[str, Any]]] | None = None,
    *,
    people_total: int | None = None,
) -> Source:
    """The French search: the companies for each company name, and for each officer's first and
    family names. Any other name finds nothing. `people_total` is the total it reports for a
    person when that is more than it lists."""

    def answer(request: httpx2.Request) -> httpx2.Response:
        params = request.url.params
        assert request.url.path == "/search", request.url
        total = None
        if "nom_personne" in params:
            found = (people or {}).get((params["prenoms_personne"], params["nom_personne"]), ())
            total = people_total if found else None
        else:
            found = (companies or {}).get(params["q"], ())
        return httpx2.Response(
            200, json={"results": list(found), "total_results": total or len(found)}
        )

    return answer


def uk_register(name: str, *more: str) -> Source:
    """Companies House's recorded replies, for searches of these names only."""

    def answer(request: httpx2.Request) -> httpx2.Response:
        if request.url.path.startswith("/search/") and request.url.params["q"] not in (name, *more):
            return httpx2.Response(200, json={"items": [], "total_results": 0})
        return both_registers(request)

    return answer


# ---------------------------------------------------------------------------------------------
# Exit criterion 2

IP = "2d00:db8::1"
"""Shodan is only asked about public addresses, and IANA hasn't allocated this one to anybody."""


def host(**found: list[Any]) -> dict[str, Any]:
    empty: dict[str, Any] = {"ports": [], "cpes": [], "hostnames": [], "tags": [], "vulns": []}
    return {"ip": IP} | empty | found


async def test_a_second_shodan_run_shows_the_newer_ports_and_keeps_both_answers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exit criterion 2."""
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
        await session(project, "acme", world, f"{command}\n", finished=1)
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
# Exit criterion 3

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
    """Exit criterion 3."""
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

    await session(project, "acme", world, f"/approve {recon.id}\n", finished=1)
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


# ---------------------------------------------------------------------------------------------
# Exit criterion 4


async def test_only_a_seeded_officer_proposes_a_person_search_and_its_results_propose_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exit criterion 4."""
    namesake = french_company(
        "111111118", "AUTRE SAS", french_officer("LEE", "SMITH", "1960-12", "Gérant")
    )
    french = french_register({"Example": [EXEMPLE]}, {("Lee", "SMITH"): [namesake]})
    british = uk_register("Example", "SMITH, Lee")
    world = World.shipped(tmp_path, by_host({COMPANIES_HOUSE: british, RECHERCHE: french}))
    project = await init_project(tmp_path / "case")
    (project / "vante.toml").write_text('auto_approve = "passive"\n')
    created = await new_investigation(
        project,
        "acme",
        ["organization:Example"],
        blackboard=lambda: world.blackboard(project),
    )
    profiler = only(list(created.proposals), "org-profiler")
    assert profiler.state is LeadState.APPROVED
    specialists = SpecialistModel.of(
        world.specialists,
        org_profiler=[
            [
                run_on("companies-house", "organization"),
                run_on("recherche-entreprises", "organization"),
                finish(),
            ],
            [finish("Nothing to add.")],
        ],
        person_profiler=[
            [
                run_on("companies-house", "person"),
                run_on("recherche-entreprises", "person"),
                finish(),
            ]
        ],
    )
    models(monkeypatch, specialists, LeadModel(script=[]))

    # The policy starts the lead, and then the one for the companies it found.
    await session(project, "acme", world, "", finished=2)

    known = await snapshot(project)
    people = {e.id: e.value for e in known.entities if e.type is EntityType.PERSON}
    assert sorted(people.values()) == ["SMITH, Lee", "ZOÉ ANNE MARTIN-EXEMPLE"]
    officers = {r.source for r in known.relations if r.type is RelationType.OFFICER_OF}
    assert set(people) <= officers
    found = await leads(project)
    first, second = found  # Leads for organizations only.
    assert first.id == profiler.id
    assert second.proposed_by is Actor.BLACKBOARD
    organizations = {e.id for e in known.entities if e.type is EntityType.ORGANIZATION}
    assert set(second.subjects) == organizations - set(first.subjects)
    for lead in found:
        assert (lead.specialist, lead.state) == ("org-profiler", LeadState.DONE)

    # Seeding one of the officers proposes one person search, which the policy starts.
    [officer] = [vante_id for vante_id, name in people.items() if name == "SMITH, Lee"]
    await session(project, "acme", world, f"/seed {officer}\n", finished=1)

    *earlier, search = await leads(project)
    # Not the whole leads: a report turn may have been left for this session.
    assert [(lead.id, lead.state) for lead in earlier] == [(lead.id, lead.state) for lead in found]
    assert (search.specialist, search.subjects) == ("person-profiler", (officer,))
    assert (search.proposed_by, search.state) == (Actor.BLACKBOARD, LeadState.DONE)
    assert search.rationale == "1 Person from new seeds"
    # It found strangers and their companies in both registers, and nothing was proposed for them.
    after = await snapshot(project)
    strangers = {e.value for e in after.entities} - {e.value for e in known.entities}
    assert {"Robin SAMPLE", "THIRD SAMPLE LTD", "LEE SMITH", "AUTRE SAS"} <= strangers
    assert specialists.unused() == {}


# ---------------------------------------------------------------------------------------------
# Exit criterion 5


async def test_people_with_one_name_stay_apart_from_each_other_and_from_the_subject(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exit criterion 5, across both registers."""
    world = World.shipped(
        tmp_path,
        by_host(
            {
                COMPANIES_HOUSE: uk_register("Robin Sample"),
                RECHERCHE: french_register(
                    people={("Robin", "Sample"): NAMESAKES}, people_total=40
                ),
            }
        ),
    )
    project = await init_project(tmp_path / "case")
    created = await new_investigation(
        project,
        "acme",
        ["person:Robin Sample"],
        blackboard=lambda: world.blackboard(project),
    )
    profiler = only(list(created.proposals), "person-profiler")
    [subject] = profiler.subjects
    [before] = (await snapshot(project)).entities
    specialists = SpecialistModel.of(
        world.specialists,
        person_profiler=[
            [
                run_on("companies-house", "person"),
                run_on("recherche-entreprises", "person"),
                finish(),
            ]
        ],
    )
    models(monkeypatch, specialists, LeadModel(script=[]))

    await session(project, "acme", world, f"/approve {profiler.id}\n", finished=1)

    async with await Store.open(project) as store:
        known = await store.snapshot()
        claims = await store.claims()
    [unchanged] = [e for e in known.entities if e.id == subject]
    assert unchanged == before
    # Each match is a Person of its own with its companies, and the French colleague isn't recorded.
    names = {e.id: e.value for e in known.entities}
    companies = {
        (*e.identifiers, e.attributes.get("month_of_birth")): sorted(
            names[r.target]
            for r in known.relations
            if (r.type, r.source) == (RelationType.OFFICER_OF, e.id)
        )
        for e in known.entities
        if e.type is EntityType.PERSON and e.id != subject
    }
    assert companies == {
        ("gb-coh-officer:Rob-1_a", "1970-03"): ["FIRST SAMPLE LTD", "SECOND SAMPLE LTD"],
        ("gb-coh-officer:Rob2", None): ["THIRD SAMPLE LTD"],
        ("fr-officer:123456782:robin sample:1960-12", "1960-12"): ["EXEMPLE SAS"],
        ("fr-officer:123456782:robin sample:1990-01", "1990-01"): ["EXEMPLE SAS"],
        ("fr-officer:111111118:robin sample:1960-12", "1960-12"): ["AUTRE SAS"],
    }
    # Nothing links a match to the subject.
    assert subject not in {end for r in known.relations for end in (r.source, r.target)}
    assert claims == []
    # Each register's total is on its run, and the specialist is told it.
    assert [
        (run.adapter, [(o.subject, o.status, o.total) for o in run.outcomes])
        for run in runs_in(known).values()
    ] == [
        ("companies-house", [(subject, "incomplete", 137)]),
        ("recherche-entreprises", [(subject, "incomplete", 40)]),
    ]
    told = [graph_result(answer)["source_totals"] for answer in tool_answers(specialists)]
    assert told == [{str(subject): 137}, {str(subject): 40}]
    assert (await leads(project))[0].state is LeadState.DONE
    assert specialists.unused() == {}


# ---------------------------------------------------------------------------------------------
# Exit criterion 6


async def test_a_french_rerun_adds_no_copies_and_an_opted_out_officer_is_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exit criterion 6."""
    world = World.shipped(tmp_path, by_host({RECHERCHE: french_register({"Exemple": [EXEMPLE]})}))
    project = await init_project(tmp_path / "case")
    created = await new_investigation(
        project, "acme", ["organization:Exemple"], blackboard=lambda: world.blackboard(project)
    )
    profiler = only(list(created.proposals), "org-profiler")
    [subject] = profiler.subjects
    specialists = SpecialistModel.of(
        world.specialists,
        org_profiler=[[run_on("recherche-entreprises", "organization"), finish()]] * 2,
    )
    models(monkeypatch, specialists, LeadModel(script=[]))

    await session(project, "acme", world, f"/approve {profiler.id}\n", finished=1)
    first = await snapshot(project)
    await session(project, "acme", world, f"/run org-profiler {subject}\n", finished=1)
    second = await snapshot(project)

    # The company and its officers, without the one who opted out.
    assert [(e.type.value, e.value, e.identifiers) for e in first.entities] == [
        ("organization", "Exemple", ()),
        ("organization", "EXEMPLE SAS", ("fr-siren:123456782",)),
        (
            "person",
            "ZOÉ ANNE MARTIN-EXEMPLE",
            ("fr-officer:123456782:zoe anne martin-exemple:1970-03",),
        ),
        ("organization", "AUDIT FICTIF", ("fr-siren:222222226",)),
    ]
    _, company, person, auditor = (e.id for e in first.entities)
    assert [(r.type, r.source, r.target) for r in first.relations] == [
        (RelationType.OFFICER_OF, person, company),
        (RelationType.OFFICER_OF, auditor, company),
    ]
    # The rerun found the same ones again, and only added its evidence to them.
    assert [(e.id, e.value) for e in second.entities] == [(e.id, e.value) for e in first.entities]
    assert [(r.source, r.target) for r in second.relations] == [
        (r.source, r.target) for r in first.relations
    ]
    runs = tuple(runs_in(second))
    assert len(runs) == 2
    for fact in (*second.entities[1:], *second.relations):
        assert fact.evidence == runs
    assert specialists.unused() == {}
