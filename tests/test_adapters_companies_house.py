"""Companies House HTTP replay through the bundled native adapter."""

import base64
import json
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest

from vante.adapters.base import AdapterRunError, InputEntity, RunContext
from vante.adapters.registry import NATIVE_ADAPTERS
from vante.config import Config
from vante.ingest import AdapterRunSummary
from vante.project import init_project, new_investigation
from vante.runner import run_adapter
from vante.schema import ContractRecord, EntityType, VanteId

KEY = "test-api-key"
REPLIES = json.loads((Path(__file__).parent / "fixtures/companies_house/replies.json").read_text())


async def replay(
    directory: Path, handler: Callable[[httpx.Request], httpx.Response], config: Config, *names: str
) -> list[ContractRecord]:
    native = NATIVE_ADAPTERS["companies-house"]
    inputs = [
        InputEntity(id=VanteId.parse(f"e{i}"), type=EntityType.ORGANIZATION, value=name)
        for i, name in enumerate(names, 1)
    ]
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        context = RunContext(
            inputs=inputs, artifact_dir=directory, http=client, settings=native.settings(config)
        )
        return [record async for record in native.adapter.run(context)]


async def test_missing_key_refuses_before_search(tmp_path: Path) -> None:
    def unexpected(request: httpx.Request) -> httpx.Response:
        pytest.fail("sent a request without a key")

    with pytest.raises(AdapterRunError, match="companies_house"):
        await replay(tmp_path, unexpected, Config(), "Example")


async def test_profile_and_all_officer_pages_for_top_match(tmp_path: Path) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api.company-information.service.gov.uk"
        assert (
            request.headers["authorization"]
            == "Basic " + base64.b64encode(f"{KEY}:".encode()).decode()
        )
        match request.url.path:
            case "/search/companies":
                assert request.url.params["q"] == "Example"
                return httpx.Response(200, json=REPLIES["search"])
            case "/company/01234567":
                return httpx.Response(200, json=REPLIES["profile"])
            case "/company/01234567/officers":
                page = {"0": "current", "1": "resigned"}[request.url.params["start_index"]]
                return httpx.Response(200, json=REPLIES[page])
            case _:
                pytest.fail(str(request.url))

    config = Config.model_validate(
        {"keys": {"companies_house": KEY}, "companies_house": {"max_matches": 1}}
    )
    records = await replay(tmp_path, respond, config, "Example")
    entities = {r.ref: r for r in records if r.kind == "entity"}
    assert [(e.type, e.value, e.identifiers) for e in entities.values()] == [
        ("organization", "EXAMPLE LIMITED", ("gb-coh:01234567",)),
        ("person", "SMITH, Lee", ("gb-coh-officer:Ab-C_1",)),
        ("organization", "SERVICES LTD", ("gb-coh-officer:Co2",)),
    ]
    company, person, corporate = entities
    assert entities[company].attributes == {
        "company_status": "active",
        "company_type": "ltd",
        "date_of_creation": "1990-01-01",
        "jurisdiction": "england-wales",
        "registered_office_address": {
            "address_line_1": "1 Example Street",
            "locality": "London",
            "postal_code": "EC1A 1AA",
        },
    }
    relations = [r for r in records if r.kind == "relation"]
    assert [
        (r.type, r.source.model_dump(), r.target.model_dump(), r.attributes) for r in relations
    ] == [
        (
            "officer_of",
            {"ref": person},
            {"ref": company},
            {"role": "director", "appointed_on": "2011-01-01"},
        ),
        (
            "officer_of",
            {"ref": corporate},
            {"ref": company},
            {
                "role": "corporate-secretary",
                "appointed_on": "2003-01-01",
                "resigned_on": "2010-02-01",
            },
        ),
    ]
    (artifact,) = [r for r in records if r.kind == "artifact"]
    capture = (tmp_path / artifact.path).read_text()
    assert KEY not in capture
    assert "1990-01-01" in capture


async def test_partial_failures_keep_good_rows_and_later_matches(tmp_path: Path) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        match request.url.path:
            case "/search/companies":
                assert request.url.params["items_per_page"] == "5"
                return httpx.Response(200, json=REPLIES["search"])
            case "/company/01234567":
                return httpx.Response(200, json=REPLIES["profile"])
            case "/company/01234567/officers":
                return httpx.Response(200, json={"items": [{}, *REPLIES["current"]["items"]]})
            case "/company/SC123456":
                return httpx.Response(
                    200, json={"company_number": "SC123456", "company_name": "SECOND LTD"}
                )
            case "/company/SC123456/officers":
                return httpx.Response(503)
            case _:
                pytest.fail(str(request.url))

    records = await replay(
        tmp_path, respond, Config.model_validate({"keys": {"companies_house": KEY}}), "Example"
    )
    assert [r.value for r in records if r.kind == "entity"] == [
        "EXAMPLE LIMITED",
        "SMITH, Lee",
        "SECOND LTD",
    ]
    assert [r.status for r in records if r.kind == "outcome"] == ["failed"]


async def test_no_matches_and_no_officers_are_answers_not_failures(tmp_path: Path) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        match request.url.path, request.url.params.get("q"):
            case "/search/companies", "Nothing":
                return httpx.Response(200, json={"total_results": 0})
            case "/search/companies", _:
                return httpx.Response(200, json={"items": [REPLIES["search"]["items"][0]]})
            case "/company/01234567", _:
                return httpx.Response(200, json=REPLIES["profile"])
            case "/company/01234567/officers", _:
                return httpx.Response(404, json={"errors": [{"error": "not-found"}]})
            case _:
                pytest.fail(str(request.url))

    records = await replay(
        tmp_path,
        respond,
        Config.model_validate({"keys": {"companies_house": KEY}}),
        "Nothing",
        "Example",
    )

    assert [r.value for r in records if r.kind == "entity"] == ["EXAMPLE LIMITED"]
    assert not [r for r in records if r.kind == "outcome"]
    (artifact,) = [r for r in records if r.kind == "artifact"]
    capture = json.loads((tmp_path / artifact.path).read_text())
    assert [(c["path"], c["status"]) for c in capture] == [
        ("/search/companies", 200),
        ("/search/companies", 200),
        ("/company/01234567", 200),
        ("/company/01234567/officers", 404),
    ]


async def test_a_rejected_key_fails_the_run_instead_of_each_subject(tmp_path: Path) -> None:
    requests = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(401, json={"error": "Invalid Authorization"})

    with pytest.raises(AdapterRunError, match="refused the companies_house key"):
        await replay(
            tmp_path,
            respond,
            Config.model_validate({"keys": {"companies_house": KEY}}),
            "First",
            "Second",
        )
    assert len(requests) == 1


async def test_persistent_rate_limit_stops_the_batch(
    tmp_path: Path, backoff_waits: list[float]
) -> None:
    queries = []

    def respond(request: httpx.Request) -> httpx.Response:
        queries.append(request.url.params["q"])
        return httpx.Response(429, headers={"Retry-After": "2"})

    records = await replay(
        tmp_path,
        respond,
        Config.model_validate({"keys": {"companies_house": KEY}}),
        "First",
        "Second",
    )
    assert queries == ["First"] * 4
    assert backoff_waits == [2, 2, 2]
    assert [(str(r.subject), r.status) for r in records if r.kind == "outcome"] == [
        ("e1", "rate_limited"),
        ("e2", "rate_limited"),
    ]


async def test_a_rerun_reuses_the_companies_and_officers_but_keeps_the_seed_separate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("VANTE_KEYS__COMPANIES_HOUSE", KEY)
    project = await init_project(tmp_path / "case")
    await new_investigation(project, "uk", ["organization:Example"])
    (project / "vante.toml").write_text("[companies_house]\nmax_matches = 1\n")

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/search/companies":
            return httpx.Response(200, json=REPLIES["search"])
        if request.url.path == "/company/01234567":
            return httpx.Response(200, json=REPLIES["profile"])
        assert request.url.path == "/company/01234567/officers"
        return httpx.Response(
            200, json=REPLIES["current" if request.url.params["start_index"] == "0" else "resigned"]
        )

    async def lookup() -> AdapterRunSummary:
        result = await run_adapter(
            project,
            "companies-house",
            VanteId.parse("e1"),
            "uk",
            transport=httpx.MockTransport(respond),
        )
        return result.summary

    first = await lookup()
    assert len(first.new_entities) == 3
    assert not first.merged_entities
    second = await lookup()
    assert second.merged_entities == first.new_entities
    assert not second.new_entities


async def test_an_officer_listed_twice_in_one_run_is_one_entity_with_two_relations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("VANTE_KEYS__COMPANIES_HOUSE", KEY)
    project = await init_project(tmp_path / "case")
    await new_investigation(project, "uk", ["organization:Example"])
    (project / "vante.toml").write_text("[companies_house]\nmax_matches = 1\n")
    reappointed = {
        "start_index": 0,
        "total_results": 2,
        "items": [
            *REPLIES["current"]["items"],
            {
                "name": "SMITH, Lee",
                "officer_role": "director",
                "appointed_on": "2001-01-01",
                "resigned_on": "2005-01-01",
                "links": {"officer": {"appointments": "/officers/Ab-C_1/appointments"}},
            },
        ],
    }

    def respond(request: httpx.Request) -> httpx.Response:
        match request.url.path:
            case "/search/companies":
                return httpx.Response(200, json=REPLIES["search"])
            case "/company/01234567":
                return httpx.Response(200, json=REPLIES["profile"])
            case "/company/01234567/officers":
                return httpx.Response(200, json=reappointed)
            case _:
                pytest.fail(str(request.url))

    result = await run_adapter(
        project,
        "companies-house",
        VanteId.parse("e1"),
        "uk",
        transport=httpx.MockTransport(respond),
    )

    assert [e.value for e in result.new_entities] == ["EXAMPLE LIMITED", "SMITH, Lee"]
    assert not result.summary.claims


async def test_an_officer_page_that_vanishes_midway_fails_the_subject(tmp_path: Path) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        match request.url.path:
            case "/search/companies":
                return httpx.Response(200, json={"items": [REPLIES["search"]["items"][0]]})
            case "/company/01234567":
                return httpx.Response(200, json=REPLIES["profile"])
            case "/company/01234567/officers" if request.url.params["start_index"] == "0":
                return httpx.Response(200, json=REPLIES["current"])
            case _:
                return httpx.Response(404)

    records = await replay(
        tmp_path, respond, Config.model_validate({"keys": {"companies_house": KEY}}), "Example"
    )

    assert [r.value for r in records if r.kind == "entity"] == ["EXAMPLE LIMITED", "SMITH, Lee"]
    assert [r.status for r in records if r.kind == "outcome"] == ["failed"]
