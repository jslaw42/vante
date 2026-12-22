"""The recherche-entreprises adapter, replaying the company search.

`search-exemple.json` has the shape the API answered with in December 2026, but its companies
and officers are invented. The withheld values are those the source's own code writes.
"""

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx2
import pytest
from adapter_runs import run_adapter

from vante.adapters import recherche_entreprises
from vante.adapters.base import InputEntity, RunContext
from vante.adapters.http import RequestPace
from vante.adapters.registry import NATIVE_ADAPTERS, bundled_registry
from vante.config import Config, ConfigError, load_config
from vante.project import init_project, new_investigation
from vante.runner import AdapterRunResult
from vante.schema import ContractRecord, EntityType, VanteId
from vante.specialists import bundled_specialists
from vante.store import AdapterRun, Store

NAME = "recherche-entreprises"
ANSWER = (Path(__file__).parent / "fixtures" / NAME / "search-exemple.json").read_text()

type Handler = Callable[[httpx2.Request], httpx2.Response]


@pytest.fixture(autouse=True)
def fresh_pace(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each test starts with no requests to the source in the last second."""
    monkeypatch.setattr(recherche_entreprises, "PACE", RequestPace(7, period=1))


def answer(body: object) -> Handler:
    return lambda request: httpx2.Response(200, text=json.dumps(body))


def match(**fields: object) -> dict[str, Any]:
    """The first match of `ANSWER` without officers, changed by `fields`."""
    return json.loads(ANSWER)["results"][0] | {"dirigeants": []} | fields


def person(**fields: object) -> dict[str, object]:
    officer: dict[str, object] = {
        "nom": "FICTIF",
        "prenoms": "PAUL",
        "date_de_naissance": "1960-12",
        "qualite": "Gérant",
        "type_dirigeant": "personne physique",
    }
    return officer | fields


async def replay(
    directory: Path,
    handler: Handler,
    *names: str,
    type: EntityType = EntityType.ORGANIZATION,
    **settings: int,
) -> list[ContractRecord]:
    native = NATIVE_ADAPTERS[NAME]
    inputs = [
        InputEntity(id=VanteId.parse(f"e{i}"), type=type, value=name)
        for i, name in enumerate(names or ("Exemple",), 1)
    ]
    config = Config.model_validate({"recherche_entreprises": settings})
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as client:
        context = RunContext(
            inputs=inputs, artifact_dir=directory, http=client, settings=native.settings(config)
        )
        return [record async for record in native.adapter.run(context)]


def entities(records: list[ContractRecord]) -> list[tuple[str, str, tuple[str, ...]]]:
    return [(r.type, r.value, r.identifiers) for r in records if r.kind == "entity"]


def officers(records: list[ContractRecord]) -> list[tuple[str, str, str, object]]:
    """Every relation as its type, the names of its ends, and its attributes."""
    names = {r.ref: r.value for r in records if r.kind == "entity"}
    return [
        (
            r.type,
            names[r.source.model_dump()["ref"]],
            names[r.target.model_dump()["ref"]],
            r.attributes,
        )
        for r in records
        if r.kind == "relation"
    ]


def outcomes(records: list[ContractRecord]) -> list[tuple[str, str]]:
    return [(str(r.subject), r.status) for r in records if r.kind == "outcome"]


async def test_matches_are_recorded_with_their_siren_and_officers(tmp_path: Path) -> None:
    asked: list[httpx2.URL] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        asked.append(request.url)
        return httpx2.Response(200, text=ANSWER)

    records = await replay(tmp_path, respond)

    assert [(u.host, u.path, dict(u.params)) for u in asked] == [
        (
            "recherche-entreprises.api.gouv.fr",
            "/search",
            {"q": "Exemple", "per_page": "5", "minimal": "true", "include": "siege,dirigeants"},
        )
    ]
    assert entities(records) == [
        ("organization", "EXEMPLE SAS", ("fr-siren:123456782",)),
        (
            "person",
            "ZOÉ ANNE MARTIN-EXEMPLE",
            ("fr-officer:123456782:zoe anne martin-exemple:1970-03",),
        ),
        ("person", "PAUL FICTIF", ()),
        ("organization", "AUDIT FICTIF", ("fr-siren:222222226",)),
        ("organization", "FOREIGN HOLDING LTD", ()),
        ("organization", "EXEMPLE CONSEIL", ("fr-siren:111111118",)),
        (
            "person",
            "ZOÉ ANNE MARTIN-EXEMPLE",
            ("fr-officer:111111118:zoe anne martin-exemple:1970-03",),
        ),
    ]
    attributes = [r.attributes for r in records if r.kind == "entity"]
    assert attributes[0] == {
        "company_status": "active",
        "legal_form_code": "5710",
        "activity_code": "62.01Z",
        "date_of_creation": "2001-02-03",
        "registered_office_address": "1 RUE DE L'EXEMPLE 75001 PARIS",
    }
    assert attributes[1:5] == [{"month_of_birth": "1970-03"}, {}, {}, {}]
    assert attributes[5] == {  # Its address is withheld.
        "company_status": "ceased",
        "legal_form_code": "5710",
        "activity_code": "62.01Z",
        "date_of_creation": "2001-02-03",
        "date_of_cessation": "2020-01-31",
    }
    two_roles = {"appointments": [{"role": "Président de SAS"}, {"role": "Administrateur"}]}
    assert officers(records) == [
        ("officer_of", "ZOÉ ANNE MARTIN-EXEMPLE", "EXEMPLE SAS", two_roles),
        ("officer_of", "PAUL FICTIF", "EXEMPLE SAS", {"role": "Directeur Général"}),
        (
            "officer_of",
            "AUDIT FICTIF",
            "EXEMPLE SAS",
            {"role": "Commissaire aux comptes titulaire"},
        ),
        ("officer_of", "FOREIGN HOLDING LTD", "EXEMPLE SAS", {}),
        ("officer_of", "ZOÉ ANNE MARTIN-EXEMPLE", "EXEMPLE CONSEIL", {"role": "Gérant"}),
    ]
    assert outcomes(records) == []
    (artifact,) = [r for r in records if r.kind == "artifact"]
    (captured,) = json.loads((tmp_path / artifact.path).read_text())
    assert captured["response"] == json.loads(ANSWER)


async def test_only_the_top_matches_are_kept(tmp_path: Path) -> None:
    asked: list[str] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        asked.append(request.url.params["per_page"])
        return httpx2.Response(200, text=ANSWER)

    records = await replay(tmp_path, respond, max_matches=1)

    companies = [i for _, _, ids in entities(records) for i in ids if i.startswith("fr-siren")]
    assert asked == ["1"]
    assert companies == ["fr-siren:123456782", "fr-siren:222222226"]  # and its auditor


@pytest.mark.parametrize("mask", ["[PROTÉGÉ]", "[NON-DIFFUSIBLE]"])
async def test_an_officer_who_opted_out_is_left_out_and_the_company_kept(
    tmp_path: Path, mask: str
) -> None:
    hidden = person(nom=mask, prenoms=mask, date_de_naissance=mask)

    records = await replay(tmp_path, answer({"results": [match(dirigeants=[hidden, person()])]}))

    assert [value for _, value, _ in entities(records)] == ["EXEMPLE SAS", "PAUL FICTIF"]
    assert outcomes(records) == []


@pytest.mark.parametrize("trade_name", ["", " (CHEZ PAUL)"])
async def test_a_sole_trader_who_opted_out_is_left_out(tmp_path: Path, trade_name: str) -> None:
    hidden = match(nom_complet=f"[NON-DIFFUSIBLE]{trade_name}", nom_raison_sociale=None)
    trader = match(siren="111111118", nom_complet="PAUL FICTIF", nom_raison_sociale=None)

    records = await replay(tmp_path, answer({"results": [hidden, trader]}))

    assert entities(records) == [("organization", "PAUL FICTIF", ("fr-siren:111111118",))]
    assert outcomes(records) == []


async def test_a_withheld_role_is_left_out(tmp_path: Path) -> None:
    listed = [person(qualite="[NON-DIFFUSIBLE]")]

    records = await replay(tmp_path, answer({"results": [match(dirigeants=listed)]}))

    assert officers(records) == [("officer_of", "PAUL FICTIF", "EXEMPLE SAS", {})]


async def test_an_identifier_its_scheme_refuses_is_left_out(tmp_path: Path) -> None:
    corporate = {"siren": "123456789", "denomination": "AUDIT", "type_dirigeant": "personne morale"}
    colon = person(nom="FIC:TIF")

    records = await replay(tmp_path, answer({"results": [match(dirigeants=[corporate, colon])]}))

    assert entities(records)[1:] == [("organization", "AUDIT", ()), ("person", "PAUL FIC:TIF", ())]
    assert outcomes(records) == []


async def test_officers_with_one_name_stay_apart_unless_their_month_of_birth_matches(
    tmp_path: Path,
) -> None:
    listed = [
        person(),
        person(date_de_naissance="1990-01"),
        person(date_de_naissance=None),
        person(date_de_naissance=None),
        person(qualite="Gérant"),
    ]

    records = await replay(tmp_path, answer({"results": [match(dirigeants=listed)]}))

    assert [r.attributes for r in records if r.kind == "entity" and r.type == "person"] == [
        {"month_of_birth": "1960-12"},
        {"month_of_birth": "1990-01"},
        {},
        {},
    ]
    assert [attributes for *_, attributes in officers(records)] == [{"role": "Gérant"}] * 4


async def test_what_cant_be_read_fails_the_subject_and_the_rest_is_kept(tmp_path: Path) -> None:
    results = [
        "not a company",
        match(siren="123456789"),  # its check digit is wrong
        match(dirigeants=[person(nom=None), person(nom="\ud800"), {}, person()]),
    ]

    records = await replay(tmp_path, answer({"results": results}))

    assert [value for _, value, _ in entities(records)] == ["EXEMPLE SAS", "PAUL FICTIF"]
    assert outcomes(records) == [("e1", "failed")]
    assert any(r.kind == "artifact" for r in records)


@pytest.mark.parametrize(
    "response",
    [
        httpx2.Response(400, json={"erreur": "3 caractères minimum"}),
        httpx2.Response(200, text="<html>"),
        httpx2.Response(200, json={}),
    ],
)
async def test_an_answer_without_results_fails_the_subject(
    tmp_path: Path, response: httpx2.Response
) -> None:
    records = await replay(tmp_path, lambda request: response)

    assert entities(records) == []
    assert outcomes(records) == [("e1", "failed")]


async def test_no_match_is_a_result(tmp_path: Path) -> None:
    records = await replay(tmp_path, answer({"results": [], "total_results": 0}))

    assert [r.kind for r in records] == ["header", "artifact"]


async def test_a_persistent_rate_limit_stops_the_run(
    tmp_path: Path, backoff_waits: list[float]
) -> None:
    asked: list[str] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        asked.append(request.url.params["q"])
        if request.url.params["q"] == "First":
            return httpx2.Response(200, text=ANSWER)
        return httpx2.Response(429, headers={"Retry-After": "2"})

    records = await replay(tmp_path, respond, "First", "Second", "Third")

    assert asked == ["First"] + ["Second"] * 4
    assert backoff_waits == [2, 2, 2]
    assert outcomes(records) == [("e2", "rate_limited"), ("e3", "rate_limited")]
    assert entities(records)[0][1] == "EXEMPLE SAS"


async def test_requests_keep_to_7_a_second(tmp_path: Path, backoff_waits: list[float]) -> None:
    names = [f"Company {i}" for i in range(8)]

    await replay(tmp_path, answer({"results": []}), *names)

    assert len(backoff_waits) == 1


async def test_a_rerun_reuses_the_companies_and_officers(tmp_path: Path) -> None:
    project = await init_project(tmp_path / "case")
    await new_investigation(project, "fr", ["organization:Exemple"])
    recorded = json.loads(ANSWER)
    for company in recorded["results"]:  # Without an identifier, nothing recognizes an officer.
        company["dirigeants"] = [
            o
            for o in company["dirigeants"]
            if o.get("date_de_naissance", o.get("siren")) is not None
        ]

    async def lookup() -> AdapterRunResult:
        return await run_adapter(
            project,
            NAME,
            VanteId.parse("e1"),
            "fr",
            transport=httpx2.MockTransport(answer(recorded)),
        )

    first = await lookup()
    second = await lookup()

    assert [e.value for e in first.new_entities] == [
        "EXEMPLE SAS",
        "ZOÉ ANNE MARTIN-EXEMPLE",
        "AUDIT FICTIF",
        "EXEMPLE CONSEIL",
        "ZOÉ ANNE MARTIN-EXEMPLE",
    ]
    assert not second.summary.new_entities
    assert second.summary.merged_entities == first.summary.new_entities
    assert not second.summary.claims
    async with await Store.open(project) as store:
        (subject,) = await store.seeds("fr")
        assert subject.id not in first.summary.new_entities


type Split = tuple[str | None, str | None]
"""The first names and the family name one person search asks for."""


def register(answers: dict[Split, object], asked: list[Split] | None = None) -> Handler:
    """The person search: the answer for each split, and no match for any other."""

    def respond(request: httpx2.Request) -> httpx2.Response:
        params = request.url.params
        split = (params.get("prenoms_personne"), params.get("nom_personne"))
        if asked is not None:
            asked.append(split)
        found = answers.get(split, {"results": [], "total_results": 0})
        return found if isinstance(found, httpx2.Response) else httpx2.Response(200, json=found)

    return respond


async def search_people(
    directory: Path, handler: Handler, *names: str, **settings: int
) -> list[ContractRecord]:
    return await replay(directory, handler, *names, type=EntityType.PERSON, **settings)


def totals(records: list[ContractRecord]) -> list[tuple[str, str, int | None]]:
    return [(str(r.subject), r.status, r.total) for r in records if r.kind == "outcome"]


def found(*results: object, total: int | None = None) -> dict[str, object]:
    return {"results": list(results), "total_results": len(results) if total is None else total}


SIRENS = ("123456782", "111111118", "222222226", "333333334")


async def test_a_person_search_records_only_the_officers_who_match(tmp_path: Path) -> None:
    asked: list[dict[str, str]] = []
    auditor = {
        "siren": SIRENS[2],
        "denomination": "PAUL FICTIF",
        "type_dirigeant": "personne morale",
    }
    listed = [
        person(),
        person(qualite="Administrateur"),
        person(prenoms="LUC"),
        person(nom="FICTIFS"),  # The source's stemming finds plurals too.
        person(nom=None),
        person(nom="[PROTÉGÉ]", prenoms="[PROTÉGÉ]", date_de_naissance="[PROTÉGÉ]"),
        auditor,
    ]

    def respond(request: httpx2.Request) -> httpx2.Response:
        asked.append(dict(request.url.params))
        return httpx2.Response(200, json=found(match(dirigeants=listed)))

    records = await search_people(tmp_path, respond, "Paul Fictif")

    assert asked == [
        {
            "prenoms_personne": "Paul",
            "nom_personne": "Fictif",
            "type_personne": "dirigeant",
            "per_page": "10",
            "minimal": "true",
            "include": "siege,dirigeants",
        }
    ]
    assert entities(records) == [
        ("organization", "EXEMPLE SAS", ("fr-siren:123456782",)),
        ("person", "PAUL FICTIF", ("fr-officer:123456782:paul fictif:1960-12",)),
    ]
    assert officers(records) == [
        (
            "officer_of",
            "PAUL FICTIF",
            "EXEMPLE SAS",
            {"appointments": [{"role": "Gérant"}, {"role": "Administrateur"}]},
        )
    ]
    assert totals(records) == []
    (artifact,) = [r for r in records if r.kind == "artifact"]
    assert len(json.loads((tmp_path / artifact.path).read_text())) == 1


async def test_each_split_of_the_name_is_tried_and_the_answers_merged(tmp_path: Path) -> None:
    asked: list[Split] = []
    both = person(prenoms="ANNE LUCE", nom="LUCE EXEMPLE")
    shared = match(siren=SIRENS[0], nom_raison_sociale="SHARED", dirigeants=[both])
    long_family = match(
        siren=SIRENS[1],
        nom_raison_sociale="LONG FAMILY NAME",
        dirigeants=[person(prenoms="ANNE", nom="LUCE EXEMPLE")],
    )
    two_first = match(
        siren=SIRENS[2],
        nom_raison_sociale="TWO FIRST NAMES",
        dirigeants=[person(prenoms="ANNE MARIE LUCE", nom="EXEMPLE")],
    )
    answers: dict[Split, object] = {
        ("Anne", "Luce Exemple"): found(long_family, shared),
        ("Anne Luce", "Exemple"): found(two_first, shared),
    }

    records = await search_people(tmp_path, register(answers, asked), "Anne Luce Exemple")

    assert asked == [("Anne", "Luce Exemple"), ("Anne Luce", "Exemple")]
    assert [(name, company) for _, name, company, _ in officers(records)] == [
        ("ANNE LUCE EXEMPLE", "LONG FAMILY NAME"),
        ("ANNE MARIE LUCE EXEMPLE", "TWO FIRST NAMES"),
        ("ANNE LUCE LUCE EXEMPLE", "SHARED"),
    ]
    assert totals(records) == []


@pytest.mark.parametrize(
    ("name", "splits"),
    [
        ("Exemple", [(None, "Exemple")]),
        ("Zoé de la Fontaine-Exemple", [("Zoé", "de la Fontaine-Exemple")]),
        ("de la Fontaine", [(None, "de la Fontaine")]),
        ("Zoé  D'Exemple", [("Zoé", "D'Exemple")]),
        (
            "Zoé Anne Van Exemple",
            [("Zoé", "Anne Van Exemple"), ("Zoé Anne", "Van Exemple"), ("Zoé Anne Van", "Exemple")],
        ),
    ],
)
async def test_a_particle_stays_with_the_family_name(
    tmp_path: Path, name: str, splits: list[Split]
) -> None:
    asked: list[Split] = []

    records = await search_people(tmp_path, register({}, asked), name)

    assert asked == splits
    assert [r.kind for r in records] == ["header", "artifact"]


@pytest.mark.parametrize(
    ("name", "split"),
    [
        ("FICTIF, Paul", ("Paul", "FICTIF")),
        ("DE LA FONTAINE EXEMPLE,Zoé  Anne", ("Zoé Anne", "DE LA FONTAINE EXEMPLE")),
        ("FICTIF, Paul, Dr", ("Paul", "FICTIF")),
        ("Paul Fictif,", ("Paul", "Fictif,")),
    ],
)
async def test_a_comma_after_the_family_name_gives_the_only_split(
    tmp_path: Path, name: str, split: Split
) -> None:
    """The order in which Companies House records an officer."""
    asked: list[Split] = []

    await search_people(tmp_path, register({}, asked), name)

    assert asked == [split]


async def test_an_officer_is_found_by_a_name_with_the_family_name_first(tmp_path: Path) -> None:
    listed = match(dirigeants=[person(), person(prenoms="FICTIF", nom="PAUL")])

    records = await search_people(tmp_path, answer(found(listed)), "FICTIF, Paul")

    assert [value for _, value, _ in entities(records)] == ["EXEMPLE SAS", "PAUL FICTIF"]


@pytest.mark.parametrize(
    ("name", "first", "family"),
    [
        ("Zoe d\u2019Exemple", "ZOÉ ANNE", "D'EXEMPLE"),
        ("Zoé Martin Exemple", "Zoe", "MARTIN-EXEMPLE"),
        ("Zoé de la Fontaine", "ZOÉ", "FONTAINE (EXEMPLE)"),
        ("Zoé O'Exemple", "ZOÉ", "OEXEMPLE"),
        ("Zoe\u0301 Exemple", "ZOÉ", "EXEMPLE"),
        ("Zoé Boeuf-Exemple", "ZOÉ", "BŒUF EXEMPLE"),
        ("Paul İnan", "PAUL", "INAN"),
        ("Exemple", "ZOÉ", "EXEMPLE"),
    ],
)
async def test_names_match_whatever_their_accents_case_and_punctuation(
    tmp_path: Path, name: str, first: str, family: str
) -> None:
    listed = match(dirigeants=[person(prenoms=first, nom=family), person(prenoms=family, nom="X")])

    records = await search_people(tmp_path, answer(found(listed)), name)

    assert [value for _, value, _ in entities(records)] == ["EXEMPLE SAS", f"{first} {family}"]


@pytest.mark.parametrize("name", ["Yann Le", "de la", "Ma Exemple", "Jean D. Exemple", "...", "-"])
async def test_a_name_the_register_ignores_part_of_is_reported_failed(
    tmp_path: Path, name: str
) -> None:
    asked: list[Split] = []

    records = await search_people(tmp_path, register({}, asked), name)

    assert asked == []
    assert totals(records) == [("e1", "failed", None)]


async def test_people_beyond_the_limit_are_counted(tmp_path: Path) -> None:
    namesakes = [person(date_de_naissance=f"19{year}-01") for year in (50, 60, 70)]
    first = match(siren=SIRENS[0], dirigeants=namesakes[:1])
    second = match(siren=SIRENS[1], dirigeants=namesakes)
    third = match(siren=SIRENS[2], nom_raison_sociale="THIRD", dirigeants=namesakes[:1])

    handler = answer(found(first, second, third, total=40))
    records = await search_people(tmp_path, handler, "Paul Fictif", max_people=3)

    people = [r for r in records if r.kind == "entity" and r.type == "person"]
    assert [p.attributes["month_of_birth"] for p in people] == ["1950-01", "1950-01", "1960-01"]
    assert "THIRD" not in [value for _, value, _ in entities(records)]
    assert totals(records) == [("e1", "incomplete", 40)]


async def test_more_people_in_one_company_than_the_limit_are_incomplete(tmp_path: Path) -> None:
    namesakes = [person(date_de_naissance=f"1950-{month:02}") for month in range(1, 13)]

    records = await search_people(
        tmp_path, answer(found(match(dirigeants=namesakes))), "Paul Fictif"
    )

    assert len([r for r in records if r.kind == "relation"]) == 10
    assert totals(records) == [("e1", "incomplete", 12)]


async def test_a_split_with_many_matches_doesnt_crowd_out_the_others(tmp_path: Path) -> None:
    def at(siren: str, first: str, family: str) -> dict[str, Any]:
        return match(siren=siren, dirigeants=[person(prenoms=first, nom=family)])

    answers: dict[Split, object] = {
        ("Anne", "Luce Exemple"): found(
            at(SIRENS[0], "ANNE", "LUCE EXEMPLE"), at(SIRENS[1], "ANNE", "LUCE EXEMPLE"), total=9
        ),
        ("Anne Luce", "Exemple"): found(at(SIRENS[2], "ANNE LUCE", "EXEMPLE")),
    }

    records = await search_people(tmp_path, register(answers), "Anne Luce Exemple", max_people=2)

    assert [i for _, _, ids in entities(records) for i in ids if i.startswith("fr-siren")] == [
        f"fr-siren:{SIRENS[0]}",
        f"fr-siren:{SIRENS[2]}",
    ]
    assert totals(records) == [("e1", "incomplete", 9)]


async def test_a_rate_limit_partway_keeps_what_arrived_and_stops_the_run(tmp_path: Path) -> None:
    asked: list[Split] = []
    listed = match(dirigeants=[person(prenoms="ANNE", nom="LUCE EXEMPLE")])
    answers: dict[Split, object] = {
        ("Anne", "Luce Exemple"): found(listed, total=30),
        ("Anne Luce", "Exemple"): httpx2.Response(429),
    }

    records = await search_people(
        tmp_path, register(answers, asked), "Anne Luce Exemple", "Paul Fictif"
    )

    assert [value for _, value, _ in entities(records)] == ["EXEMPLE SAS", "ANNE LUCE EXEMPLE"]
    assert totals(records) == [("e1", "rate_limited", 30), ("e2", "rate_limited", None)]
    assert asked == [("Anne", "Luce Exemple")] + [("Anne Luce", "Exemple")] * 4


@pytest.mark.parametrize(
    "response", [httpx2.Response(400), httpx2.Response(503), httpx2.Response(200, text="<html>")]
)
async def test_a_split_that_fails_keeps_the_others(
    tmp_path: Path, response: httpx2.Response
) -> None:
    listed = match(dirigeants=[person(prenoms="ANNE LUCE", nom="EXEMPLE")])
    answers: dict[Split, object] = {
        ("Anne", "Luce Exemple"): response,
        ("Anne Luce", "Exemple"): found(listed),
    }

    records = await search_people(tmp_path, register(answers), "Anne Luce Exemple")

    assert [value for _, value, _ in entities(records)] == ["EXEMPLE SAS", "ANNE LUCE EXEMPLE"]
    assert totals(records) == [("e1", "failed", None)]


async def test_what_a_person_search_cant_read_fails_the_subject(tmp_path: Path) -> None:
    unnamed = match(siren=SIRENS[1], nom_raison_sociale=None, nom_complet=None)
    results = [
        "not a company",
        unnamed | {"dirigeants": [person()]},
        match(dirigeants=[{}, person()]),
    ]

    records = await search_people(tmp_path, answer(found(*results)), "Paul Fictif")

    assert [value for _, value, _ in entities(records)] == ["EXEMPLE SAS", "PAUL FICTIF"]
    assert totals(records) == [("e1", "failed", None)]


async def test_a_company_without_the_officers_it_was_found_by_fails_the_subject(
    tmp_path: Path,
) -> None:
    records = await search_people(tmp_path, answer(found(match(dirigeants=None))), "Paul Fictif")

    assert entities(records) == []
    assert totals(records) == [("e1", "failed", None)]


async def test_matches_whose_officers_only_resemble_the_name_are_no_result(tmp_path: Path) -> None:
    similar = [match(dirigeants=[person(nom="FICTIFS")]), match(dirigeants=[person(prenoms="LUC")])]

    records = await search_people(tmp_path, answer(found(*similar)), "Paul Fictif")

    assert [r.kind for r in records] == ["header", "artifact"]


async def test_a_long_name_fits_the_timeout_and_is_reported_failed(tmp_path: Path) -> None:
    asked: list[Split] = []

    records = await search_people(tmp_path, register({}, asked), " ".join("ABEFGHIKOPQR"))

    assert len(asked) == 8
    assert totals(records) == [("e1", "failed", None)]
    # Each request can take four attempts of 30 s and 90 s of waits (`vante.adapters.http`).
    worst = len(asked) * (4 * 30 + 90)
    assert NATIVE_ADAPTERS[NAME].adapter.manifest.timeout.total_seconds() > worst


async def test_people_with_one_name_stay_apart_from_each_other_and_the_subject(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    project = await init_project(tmp_path / "case")
    await new_investigation(project, "fr", ["person:PAUL FICTIF"])
    subject = VanteId.parse("e1")
    results = [
        match(siren=SIRENS[0], dirigeants=[person(), person(date_de_naissance="1990-01")]),
        match(siren=SIRENS[1], nom_raison_sociale="OTHER SAS", dirigeants=[person()]),
    ]

    async def lookup() -> AdapterRunResult:
        transport = httpx2.MockTransport(answer(found(*results, total=137)))
        return await run_adapter(project, NAME, subject, "fr", transport=transport)

    async with await Store.open(project) as store:
        before = await store.get_entity(subject)
    first = await lookup()
    second = await lookup()
    async with await Store.open(project) as store:
        assert await store.get_entity(subject) == before
        people = await store.list_entities(entity_type=EntityType.PERSON)
        evidence = (await store.get_evidence(first.summary.evidence)).record

    assert [(p.value, p.identifiers) for p in people] == [
        ("PAUL FICTIF", ()),
        ("PAUL FICTIF", ("fr-officer:123456782:paul fictif:1960-12",)),
        ("PAUL FICTIF", ("fr-officer:123456782:paul fictif:1990-01",)),
        ("PAUL FICTIF", ("fr-officer:111111118:paul fictif:1960-12",)),
    ]
    assert not first.summary.claims
    assert not second.new_entities
    assert isinstance(evidence, AdapterRun)
    assert [(o.status, o.total) for o in evidence.outcomes] == [("incomplete", 137)]


def test_max_people_is_10_unless_configured_and_fits_one_page(tmp_path: Path) -> None:
    env = {"XDG_CONFIG_HOME": str(tmp_path)}
    assert load_config(env=env).recherche_entreprises.max_people == 10

    variable = "VANTE_RECHERCHE_ENTREPRISES__MAX_PEOPLE"
    assert load_config(env={**env, variable: "25"}).recherche_entreprises.max_people == 25
    for refused in ("0", "26"):
        with pytest.raises(ConfigError, match=variable):
            load_config(env={**env, variable: refused})


def test_max_matches_is_5_unless_configured_and_fits_one_page(tmp_path: Path) -> None:
    env = {"XDG_CONFIG_HOME": str(tmp_path)}
    assert load_config(env=env).recherche_entreprises.max_matches == 5

    project = tmp_path / "project"
    project.mkdir()
    (project / "vante.toml").write_text("[recherche_entreprises]\nmax_matches = 2\n")
    assert load_config(project_dir=project, env=env).recherche_entreprises.max_matches == 2

    variable = "VANTE_RECHERCHE_ENTREPRISES__MAX_MATCHES"
    assert load_config(env={**env, variable: "25"}).recherche_entreprises.max_matches == 25
    for refused in ("0", "26"):
        with pytest.raises(ConfigError, match=variable):
            load_config(env={**env, variable: refused})


def test_the_org_profiler_prompt_states_the_rule_for_choosing_registers() -> None:
    profiler = bundled_specialists(bundled_registry())["org-profiler"]

    prompt = " ".join(profiler.prompt.split())
    assert "Run `gleif` first" in prompt
    assert "| `companies-house` | United Kingdom | none |" in prompt
    assert "| `recherche-entreprises` | France | none |" in prompt
    assert "points to one or more countries, run only their registers" in prompt
    assert (
        "When the country is unknown, run every register without a monthly limit, "
        "and leave out those with one." in prompt
    )
