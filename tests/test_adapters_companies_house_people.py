"""Companies House's officer search for a person, replayed through the bundled native adapter."""

from collections.abc import Callable
from pathlib import Path

import httpx2
import pytest
from adapter_runs import run_adapter
from fake_companies_house import KEY, PEOPLE, officer_register, replay

from vante.config import Config
from vante.project import init_project, new_investigation
from vante.runner import AdapterRunResult
from vante.schema import ContractRecord, EntityType, VanteId
from vante.store import AdapterRun, Store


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
