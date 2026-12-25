"""What the company registers say about people and companies, from a seed to the graph, offline.

Each test goes through vante's own adapters, ingest and store, in a session with the specialists
vante ships and scripted model replies. Every person and company here is invented.
"""

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import httpx2
import pytest
from end_to_end_support import (
    LeadModel,
    SpecialistModel,
    Until,
    World,
    finish,
    leads,
    only,
    run_on,
    session,
    tool_answers,
)
from fake_companies_house import both_registers
from fake_llm import graph_result, models
from source_support import Source, by_host, runs_in, snapshot

from vante.project import init_project, new_investigation
from vante.schema import EntityType, RelationType
from vante.store import Actor, LeadState, Store

pytestmark = pytest.mark.usefixtures("source_environment")
COMPANIES_HOUSE = "api.company-information.service.gov.uk"
RECHERCHE = "recherche-entreprises.api.gouv.fr"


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
# Searches for an officer


async def test_only_a_seeded_officer_proposes_a_person_search_and_its_results_propose_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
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
    await session(project, "acme", world, "", until=Until(finished=2))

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
    await session(project, "acme", world, f"/seed {officer}\n", until=Until(finished=1))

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
# People with one name


async def test_people_with_one_name_stay_apart_from_each_other_and_from_the_subject(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Across both registers."""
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

    await session(project, "acme", world, f"/approve {profiler.id}\n", until=Until(finished=1))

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
# The French register, run again


async def test_a_french_rerun_adds_no_copies_and_an_opted_out_officer_is_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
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

    await session(project, "acme", world, f"/approve {profiler.id}\n", until=Until(finished=1))
    first = await snapshot(project)
    await session(project, "acme", world, f"/run org-profiler {subject}\n", until=Until(finished=1))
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
