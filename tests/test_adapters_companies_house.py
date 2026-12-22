"""Companies House HTTP replay through the bundled native adapter."""

import base64
import json
from collections.abc import Callable
from pathlib import Path

import httpx2
import pytest
from fake_companies_house import PEOPLE, officer_register
from fake_containers import FakeContainerCli

from vante.adapters.base import AdapterRunError, InputEntity, RunContext
from vante.adapters.registry import NATIVE_ADAPTERS, bundled_registry
from vante.blackboard import Blackboard, load_blackboard
from vante.config import AutoApprovePolicy, Config
from vante.ingest import AdapterRunSummary
from vante.project import init_project, new_investigation
from vante.runner import AdapterRunResult, run_adapter
from vante.schema import ContractRecord, EntityType, VanteId
from vante.store import AdapterRun, LeadState, Store

KEY = "test-api-key"
REPLIES = json.loads((Path(__file__).parent / "fixtures/companies_house/replies.json").read_text())


async def replay(
    directory: Path,
    handler: Callable[[httpx2.Request], httpx2.Response],
    config: Config,
    *names: str,
    type: EntityType = EntityType.ORGANIZATION,
) -> list[ContractRecord]:
    native = NATIVE_ADAPTERS["companies-house"]
    inputs = [
        InputEntity(id=VanteId.parse(f"e{i}"), type=type, value=name)
        for i, name in enumerate(names, 1)
    ]
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as client:
        context = RunContext(
            inputs=inputs, artifact_dir=directory, http=client, settings=native.settings(config)
        )
        return [record async for record in native.adapter.run(context)]


async def test_missing_key_refuses_before_search(tmp_path: Path) -> None:
    def unexpected(request: httpx2.Request) -> httpx2.Response:
        pytest.fail("sent a request without a key")

    with pytest.raises(AdapterRunError, match="companies_house"):
        await replay(tmp_path, unexpected, Config(), "Example")


async def test_profile_and_all_officer_pages_for_top_match(tmp_path: Path) -> None:
    def respond(request: httpx2.Request) -> httpx2.Response:
        assert request.url.host == "api.company-information.service.gov.uk"
        assert (
            request.headers["authorization"]
            == "Basic " + base64.b64encode(f"{KEY}:".encode()).decode()
        )
        match request.url.path:
            case "/search/companies":
                assert request.url.params["q"] == "Example"
                return httpx2.Response(200, json=REPLIES["search"])
            case "/company/01234567":
                return httpx2.Response(200, json=REPLIES["profile"])
            case "/company/01234567/officers":
                page = {"0": "current", "1": "resigned"}[request.url.params["start_index"]]
                return httpx2.Response(200, json=REPLIES[page])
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
    def respond(request: httpx2.Request) -> httpx2.Response:
        match request.url.path:
            case "/search/companies":
                assert request.url.params["items_per_page"] == "5"
                return httpx2.Response(200, json=REPLIES["search"])
            case "/company/01234567":
                return httpx2.Response(200, json=REPLIES["profile"])
            case "/company/01234567/officers":
                return httpx2.Response(200, json={"items": [{}, *REPLIES["current"]["items"]]})
            case "/company/SC123456":
                return httpx2.Response(
                    200, json={"company_number": "SC123456", "company_name": "SECOND LTD"}
                )
            case "/company/SC123456/officers":
                return httpx2.Response(503)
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
    def respond(request: httpx2.Request) -> httpx2.Response:
        match request.url.path, request.url.params.get("q"):
            case "/search/companies", "Nothing":
                return httpx2.Response(200, json={"total_results": 0})
            case "/search/companies", _:
                return httpx2.Response(200, json={"items": [REPLIES["search"]["items"][0]]})
            case "/company/01234567", _:
                return httpx2.Response(200, json=REPLIES["profile"])
            case "/company/01234567/officers", _:
                return httpx2.Response(404, json={"errors": [{"error": "not-found"}]})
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

    def respond(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return httpx2.Response(401, json={"error": "Invalid Authorization"})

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

    def respond(request: httpx2.Request) -> httpx2.Response:
        queries.append(request.url.params["q"])
        return httpx2.Response(429, headers={"Retry-After": "2"})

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

    def respond(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/search/companies":
            return httpx2.Response(200, json=REPLIES["search"])
        if request.url.path == "/company/01234567":
            return httpx2.Response(200, json=REPLIES["profile"])
        assert request.url.path == "/company/01234567/officers"
        return httpx2.Response(
            200, json=REPLIES["current" if request.url.params["start_index"] == "0" else "resigned"]
        )

    async def lookup() -> AdapterRunSummary:
        result = await run_adapter(
            project,
            "companies-house",
            VanteId.parse("e1"),
            "uk",
            transport=httpx2.MockTransport(respond),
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

    def respond(request: httpx2.Request) -> httpx2.Response:
        match request.url.path:
            case "/search/companies":
                return httpx2.Response(200, json=REPLIES["search"])
            case "/company/01234567":
                return httpx2.Response(200, json=REPLIES["profile"])
            case "/company/01234567/officers":
                return httpx2.Response(200, json=reappointed)
            case _:
                pytest.fail(str(request.url))

    result = await run_adapter(
        project,
        "companies-house",
        VanteId.parse("e1"),
        "uk",
        transport=httpx2.MockTransport(respond),
    )

    assert [e.value for e in result.new_entities] == ["EXAMPLE LIMITED", "SMITH, Lee"]
    assert not result.summary.claims


async def test_an_officer_page_that_vanishes_midway_fails_the_subject(tmp_path: Path) -> None:
    def respond(request: httpx2.Request) -> httpx2.Response:
        match request.url.path:
            case "/search/companies":
                return httpx2.Response(200, json={"items": [REPLIES["search"]["items"][0]]})
            case "/company/01234567":
                return httpx2.Response(200, json=REPLIES["profile"])
            case "/company/01234567/officers" if request.url.params["start_index"] == "0":
                return httpx2.Response(200, json=REPLIES["current"])
            case _:
                return httpx2.Response(404)

    records = await replay(
        tmp_path, respond, Config.model_validate({"keys": {"companies_house": KEY}}), "Example"
    )

    assert [r.value for r in records if r.kind == "entity"] == ["EXAMPLE LIMITED", "SMITH, Lee"]
    assert [r.status for r in records if r.kind == "outcome"] == ["failed"]


def people_config(**settings: int) -> Config:
    return Config.model_validate({"keys": {"companies_house": KEY}, "companies_house": settings})


async def search_people(
    directory: Path,
    handler: Callable[[httpx2.Request], httpx2.Response],
    *names: str,
    **settings: int,
) -> list[ContractRecord]:
    return await replay(
        directory, handler, people_config(**settings), *names, type=EntityType.PERSON
    )


def outcomes(records: list[ContractRecord]) -> list[tuple[str, str, int | None]]:
    return [(str(r.subject), r.status, r.total) for r in records if r.kind == "outcome"]


async def test_each_person_match_is_its_own_person_with_its_companies(tmp_path: Path) -> None:
    asked: list[tuple[str, dict[str, str]]] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        asked.append((request.url.path, dict(request.url.params)))
        return officer_register(request)

    records = await search_people(tmp_path, respond, "Robin Sample", max_people=2)

    assert asked[0] == ("/search/officers", {"q": "Robin Sample", "items_per_page": "2"})
    assert [path for path, _ in asked[1:]] == [
        "/officers/Rob-1_a/appointments",
        "/officers/Rob-1_a/appointments",
        "/officers/Rob2/appointments",
    ]
    entities = {r.ref: r for r in records if r.kind == "entity"}
    assert [(e.type, e.value, e.identifiers, e.attributes) for e in entities.values()] == [
        (
            "person",
            "Robin Example SAMPLE",
            ("gb-coh-officer:Rob-1_a",),
            {"month_of_birth": "1970-03"},
        ),
        ("organization", "FIRST SAMPLE LTD", ("gb-coh:01234567",), {"company_status": "active"}),
        (
            "organization",
            "SECOND SAMPLE LTD",
            ("gb-coh:SC123456",),
            {"company_status": "dissolved"},
        ),
        ("person", "Robin SAMPLE", ("gb-coh-officer:Rob2",), {}),
        ("organization", "THIRD SAMPLE LTD", ("gb-coh:07654321",), {}),
    ]
    named = {ref: e.value for ref, e in entities.items()}
    relations = [
        (
            r.type,
            named[r.source.model_dump()["ref"]],
            named[r.target.model_dump()["ref"]],
            r.attributes,
        )
        for r in records
        if r.kind == "relation"
    ]
    assert relations == [
        (
            "officer_of",
            "Robin Example SAMPLE",
            "FIRST SAMPLE LTD",
            {
                "appointments": [
                    {"role": "director", "appointed_on": "2011-01-01"},
                    {
                        "role": "secretary",
                        "appointed_on": "2009-01-01",
                        "resigned_on": "2011-01-01",
                    },
                ]
            },
        ),
        (
            "officer_of",
            "Robin Example SAMPLE",
            "SECOND SAMPLE LTD",
            {"role": "director", "appointed_before": "1992-01-01"},
        ),
        (
            "officer_of",
            "Robin SAMPLE",
            "THIRD SAMPLE LTD",
            {"role": "director", "appointed_on": "2020-05-05"},
        ),
    ]
    assert outcomes(records) == [("e1", "incomplete", 137)]


async def test_a_person_search_reads_10_matches_and_leaves_out_corporate_officers(
    tmp_path: Path,
) -> None:
    def respond(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/search/officers":
            assert request.url.params["items_per_page"] == "10"
            return httpx2.Response(200, json=PEOPLE["search"] | {"total_results": 3})
        return officer_register(request)

    records = await search_people(tmp_path, respond, "Robin Sample")

    values = [r.value for r in records if r.kind == "entity"]
    assert "ROBIN SAMPLE SERVICES LTD" not in values
    assert values.count("THIRD SAMPLE LTD") == 1
    assert outcomes(records) == []  # every match was read, so the list is complete


async def test_a_person_nobody_matches_is_an_answer(tmp_path: Path) -> None:
    def respond(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json={"kind": "search#officers", "total_results": 0})

    records = await search_people(tmp_path, respond, "Nobody Sample")

    assert [r.kind for r in records] == ["header", "artifact"]


async def test_two_roles_at_one_company_are_stored_without_mixing_their_dates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("VANTE_KEYS__COMPANIES_HOUSE", KEY)
    project = await init_project(tmp_path / "case")
    await new_investigation(project, "uk", ["person:Robin Sample"])

    await run_adapter(
        project,
        "companies-house",
        VanteId.parse("e1"),
        "uk",
        transport=httpx2.MockTransport(officer_register),
    )

    async with await Store.open(project) as store:
        relations = (await store.graph_snapshot()).relations
    (both,) = [r for r in relations if "appointments" in r.attributes]
    assert both.attributes == {
        "appointments": [
            {"role": "director", "appointed_on": "2011-01-01"},
            {"role": "secretary", "appointed_on": "2009-01-01", "resigned_on": "2011-01-01"},
        ]
    }


async def test_a_match_that_fails_keeps_the_others_and_the_total(tmp_path: Path) -> None:
    def respond(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/officers/Rob-1_a/appointments":
            if request.url.params["start_index"] == "0":
                return officer_register(request)
            return httpx2.Response(503)
        return officer_register(request)

    records = await search_people(tmp_path, respond, "Robin Sample", max_people=2)

    assert [r.value for r in records if r.kind == "entity"] == [
        "Robin Example SAMPLE",
        "FIRST SAMPLE LTD",
        "Robin SAMPLE",
        "THIRD SAMPLE LTD",
    ]
    assert len([r for r in records if r.kind == "relation"]) == 2
    assert outcomes(records) == [("e1", "failed", 137)]


async def test_unreadable_matches_and_appointments_are_skipped_and_reported(
    tmp_path: Path,
) -> None:
    page = PEOPLE["Rob2"][0]
    nameless = page["items"][0] | {
        "appointed_to": {"company_name": " ", "company_number": "11111111"}
    }

    def respond(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/search/officers":
            items = [{"title": "No link"}, PEOPLE["search"]["items"][1]]
            return httpx2.Response(200, json={"items": items, "total_results": 2})
        return httpx2.Response(
            200,
            json=page | {"items": [{"name": "x"}, *page["items"], nameless], "total_results": 3},
        )

    records = await search_people(tmp_path, respond, "Robin Sample")

    assert [r.value for r in records if r.kind == "entity"] == ["Robin SAMPLE", "THIRD SAMPLE LTD"]
    assert len([r for r in records if r.kind == "relation"]) == 1
    assert outcomes(records) == [("e1", "failed", 2)]  # neither was read in full


async def test_a_rate_limit_during_a_person_search_keeps_what_arrived_and_the_total(
    tmp_path: Path,
) -> None:
    asked = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        asked.append(request.url.path)
        if request.url.path == "/officers/Rob2/appointments":
            return httpx2.Response(429)
        return officer_register(request)

    records = await search_people(tmp_path, respond, "Robin Sample", "Someone Else")

    assert [r.value for r in records if r.kind == "entity" and r.type == "person"] == [
        "Robin Example SAMPLE"
    ]
    assert outcomes(records) == [("e1", "rate_limited", 137), ("e2", "rate_limited", None)]
    assert asked.count("/officers/Rob2/appointments") == 4
    assert asked[-1] == "/officers/Rob2/appointments"


async def test_a_name_with_the_family_name_first_is_searched_as_it_is(tmp_path: Path) -> None:
    """Officers are recorded this way, and no match is dropped for its name."""
    asked: list[httpx2.QueryParams] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/search/officers":
            asked.append(request.url.params)
        return officer_register(request)

    records = await search_people(tmp_path, respond, "SAMPLE, Robin", max_people=1)

    assert [params["q"] for params in asked] == ["SAMPLE, Robin"]
    assert "Robin Example SAMPLE" in [r.value for r in records if r.kind == "entity"]


async def test_people_with_one_name_stay_apart_from_each_other_and_the_subject(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("VANTE_KEYS__COMPANIES_HOUSE", KEY)
    project = await init_project(tmp_path / "case")
    await new_investigation(project, "uk", ["person:Robin SAMPLE"])
    subject = VanteId.parse("e1")

    def respond(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/search/officers":
            return officer_register(request)
        if request.url.path == "/officers/Corp3/appointments":
            return officer_register(request)
        return httpx2.Response(200, json=PEOPLE["Rob2"][0])  # each has the subject's name

    async def lookup() -> AdapterRunResult:
        return await run_adapter(
            project, "companies-house", subject, "uk", transport=httpx2.MockTransport(respond)
        )

    async with await Store.open(project) as store:
        before = await store.get_entity(subject)
    first = await lookup()
    second = await lookup()
    async with await Store.open(project) as store:
        assert await store.get_entity(subject) == before
        people = await store.list_entities(entity_type=EntityType.PERSON)
        evidence = (await store.get_evidence(first.summary.evidence)).record

    assert [(p.value, p.identifiers) for p in people] == [
        ("Robin SAMPLE", ()),
        ("Robin SAMPLE", ("gb-coh-officer:Rob-1_a",)),
        ("Robin SAMPLE", ("gb-coh-officer:Rob2",)),
    ]
    assert not first.summary.claims
    assert not second.new_entities
    assert isinstance(evidence, AdapterRun)
    assert [(o.status, o.total) for o in evidence.outcomes] == [("incomplete", 137)]


async def test_the_shipped_specialists_start_no_person_search(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only a specialist that declares ADR-0038's rule may search for people."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("VANTE_KEYS__COMPANIES_HOUSE", KEY)
    project = await init_project(tmp_path / "case")
    board = await load_blackboard(
        people_config().model_copy(update={"auto_approve": AutoApprovePolicy.PASSIVE}),
        bundled_registry(),
        FakeContainerCli(),
        env={},
        uid=1000,
    )
    (profiler,) = [c for c in board.specialists if c.specialist.name == "org-profiler"]
    assert "companies-house" in [a.name for a in profiler.starting_allowlist]

    async def shipped() -> Blackboard:
        return board

    await new_investigation(
        project, "uk", ["organization:Example", "person:Robin Sample"], blackboard=shipped
    )

    def respond(request: httpx2.Request) -> httpx2.Response:
        match request.url.path:
            case "/search/companies":
                return httpx2.Response(200, json={"items": REPLIES["search"]["items"][:1]})
            case "/company/01234567":
                return httpx2.Response(200, json=REPLIES["profile"])
            case "/company/01234567/officers":
                page = "current" if request.url.params["start_index"] == "0" else "resigned"
                return httpx2.Response(200, json=REPLIES[page])
            case _:
                pytest.fail(str(request.url))

    result = await run_adapter(
        project,
        "companies-house",
        VanteId.parse("e1"),
        "uk",
        transport=httpx2.MockTransport(respond),
        blackboard=board,
    )

    assert "person" in [e.type for e in result.new_entities]
    async with await Store.open(project) as store:
        leads = await store.list_leads("uk")
        types = [[(await store.get_entity(s)).type for s in lead.subjects] for lead in leads]
    assert [(lead.specialist, lead.state) for lead in leads] == [
        ("org-profiler", LeadState.APPROVED)
    ] * 2
    assert types == [["organization"], ["organization", "organization"]]
