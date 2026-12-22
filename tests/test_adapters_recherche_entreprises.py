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

from vante.adapters import recherche_entreprises
from vante.adapters.base import InputEntity, RunContext
from vante.adapters.http import RequestPace
from vante.adapters.registry import NATIVE_ADAPTERS, bundled_registry
from vante.config import Config, ConfigError, load_config
from vante.project import init_project, new_investigation
from vante.runner import AdapterRunResult, run_adapter
from vante.schema import ContractRecord, EntityType, VanteId
from vante.specialists import bundled_specialists
from vante.store import Store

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
    directory: Path, handler: Handler, *names: str, **settings: int
) -> list[ContractRecord]:
    native = NATIVE_ADAPTERS[NAME]
    inputs = [
        InputEntity(id=VanteId.parse(f"e{i}"), type=EntityType.ORGANIZATION, value=name)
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
