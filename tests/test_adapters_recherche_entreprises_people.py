"""The recherche-entreprises adapter's person search, replayed."""

import json
from pathlib import Path
from typing import Any

import httpx2
import pytest
from adapter_runs import run_adapter
from fake_recherche_entreprises import (
    NAME,
    Handler,
    answer,
    entities,
    match,
    officers,
    person,
    replay,
)

from vante.adapters.registry import NATIVE_ADAPTERS
from vante.config import ConfigError, load_config
from vante.project import init_project, new_investigation
from vante.runner import AdapterRunResult
from vante.schema import ContractRecord, EntityType, VanteId
from vante.store import AdapterRun, Store

pytestmark = pytest.mark.usefixtures("fresh_recherche_entreprises_pace")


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
