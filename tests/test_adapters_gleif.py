"""The gleif adapter, replaying GLEIF responses recorded in December 2026.

`search-<name>.json` answers a search for `<name>`, and `<LEI>-<kind>-parent.json` the
request for that record's direct or ultimate parent. GLEIF sends no rate-limit headers, so
its 429s and server errors here are made up.
"""

import json
from collections.abc import Callable
from pathlib import Path

import httpx2
import pytest

from vante.adapters import gleif, http
from vante.adapters.base import InputEntity, RunContext
from vante.adapters.gleif import GleifAdapter
from vante.adapters.http import RequestPace
from vante.config import GleifSettings
from vante.project import init_project, new_investigation
from vante.runner import run_adapter
from vante.schema import (
    ArtifactRecord,
    ContractRecord,
    EntityRecord,
    EntityType,
    RefEndpoint,
    RelationRecord,
    RelationType,
    SubjectOutcomeRecord,
    VanteId,
)
from vante.store import Store

FIXTURES = Path(__file__).parent / "fixtures" / "gleif"

TESCO_PERSONAL_FINANCE = "213800J17G8WI3MJ5660"
TESCO_PERSONAL_FINANCE_GROUP = "213800IZX26LIAH44T95"
TESCO = "2138002P5RNKC5W2JZ46"
CITIGROUP_GLOBAL_MARKETS = "XKZZ2JZF41MRHTR1V493"
CITIGROUP_BAHAMAS = "549300PARXCQ0E6Q1E33"
CITIGROUP = "6SHGI4ZSSLCXXQSBB395"

type Handler = Callable[[httpx2.Request], httpx2.Response]


@pytest.fixture(autouse=True)
def fresh_pace(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each test starts with no requests to GLEIF in the last minute."""
    monkeypatch.setattr(gleif, "PACE", RequestPace(60, period=60))


def fixture_name(request: httpx2.Request) -> str:
    path = request.url.path.removeprefix("/api/v1/lei-records")
    if not path:
        name = request.url.params["filter[entity.legalName]"]
        return "search-" + name.lower().replace(" ", "-")
    lei, parent = path.strip("/").split("/")
    return f"{lei}-{parent}"


def recorded(request: httpx2.Request) -> httpx2.Response:
    """GLEIF's recorded answer to `request`."""
    assert request.method == "GET"
    assert request.url.host == "api.gleif.org"
    return httpx2.Response(200, content=(FIXTURES / f"{fixture_name(request)}.json").read_bytes())


def except_for(name: str, response: httpx2.Response, sent: list[str] | None = None) -> Handler:
    """The recorded answers, but `response` to the request for fixture `name`."""

    def handle(request: httpx2.Request) -> httpx2.Response:
        if sent is not None:
            sent.append(fixture_name(request))
        return response if fixture_name(request) == name else recorded(request)

    return handle


async def replay(
    tmp_path: Path, handler: Handler, name: str, max_matches: int = 5
) -> list[ContractRecord]:
    """Run the adapter on Organization `name`, answering its requests with `handler`."""
    subject = InputEntity(id=VanteId.parse("e1"), type=EntityType.ORGANIZATION, value=name)
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as client:
        context = RunContext(
            inputs=[subject],
            artifact_dir=tmp_path,
            http=client,
            settings=GleifSettings(max_matches=max_matches),
        )
        return [record async for record in GleifAdapter().run(context)]


def organizations(records: list[ContractRecord]) -> dict[str, EntityRecord]:
    return {r.ref: r for r in records if isinstance(r, EntityRecord)}


def owners(records: list[ContractRecord]) -> list[tuple[str, str, object]]:
    return [
        (r.source.ref, r.target.ref, r.attributes["parent"])
        for r in records
        if isinstance(r, RelationRecord)
        and r.type is RelationType.OWNS
        and isinstance(r.source, RefEndpoint)
        and isinstance(r.target, RefEndpoint)
    ]


def outcomes(records: list[ContractRecord]) -> list[tuple[str, str]]:
    return [(str(r.subject), r.status) for r in records if isinstance(r, SubjectOutcomeRecord)]


async def test_matches_and_parents_are_reused_by_their_identifiers_across_runs(
    tmp_path: Path,
) -> None:
    project = await init_project(tmp_path / "case")
    await new_investigation(project, "case", ["organization:Tesco Personal Finance"])
    searches: list[httpx2.Request] = []

    def handle(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/api/v1/lei-records":
            searches.append(request)
        return recorded(request)

    async def run() -> tuple[VanteId, ...]:
        result = await run_adapter(
            project, "gleif", VanteId.parse("e1"), "case", transport=httpx2.MockTransport(handle)
        )
        return result.summary.new_entities

    first = await run()
    second = await run()

    assert [s.url.params["page[size]"] for s in searches] == ["5", "5"]
    assert len(first) == 3
    assert second == ()
    async with await Store.open(project) as store:
        found = {e.value: e for e in [await store.get_entity(id) for id in first]}
        subject = await store.get_entity(VanteId.parse("e1"))
    assert subject.identifiers == ()  # a name match is not the subject
    assert set(found) == {
        "TESCO PERSONAL FINANCE LIMITED",
        "TESCO PERSONAL FINANCE GROUP LIMITED",
        "TESCO PLC",
    }
    assert set(found["TESCO PERSONAL FINANCE LIMITED"].identifiers) == {
        f"lei:{TESCO_PERSONAL_FINANCE}",
        "gb-coh:SC173199",  # registered in Scotland
    }
    assert set(found["TESCO PLC"].identifiers) == {f"lei:{TESCO}", "gb-coh:00445790"}
    assert len(found["TESCO PLC"].evidence) == 2


async def test_a_match_carries_its_legal_form_status_jurisdiction_and_addresses(
    tmp_path: Path,
) -> None:
    records = await replay(tmp_path, recorded, "Tesco Personal Finance")

    match = organizations(records)[TESCO_PERSONAL_FINANCE]
    assert match.value == "TESCO PERSONAL FINANCE LIMITED"
    assert match.attributes["legal_form"] == {"id": "H0PO", "other": None}
    assert match.attributes["status"] == "ACTIVE"
    assert match.attributes["jurisdiction"] == "GB"
    address = match.attributes["legal_address"]
    assert isinstance(address, dict)
    assert address["city"] == "EDINBURGH"
    assert "headquarters_address" in match.attributes
    artifact = next(r for r in records if isinstance(r, ArtifactRecord))
    captured = json.loads((tmp_path / artifact.path).read_text())
    assert len(captured) == 5  # the search and both parents of both matches


async def test_one_parent_both_direct_and_ultimate_owns_each_match_once(tmp_path: Path) -> None:
    records = await replay(tmp_path, recorded, "Tesco Personal Finance")

    assert owners(records) == [
        (TESCO, TESCO_PERSONAL_FINANCE, ["direct", "ultimate"]),
        (TESCO, TESCO_PERSONAL_FINANCE_GROUP, ["direct", "ultimate"]),
    ]
    assert outcomes(records) == []


async def test_direct_and_ultimate_parents_each_own_the_match(tmp_path: Path) -> None:
    records = await replay(tmp_path, recorded, "Citigroup Global Markets Limited", max_matches=1)

    assert owners(records) == [
        (CITIGROUP_BAHAMAS, CITIGROUP_GLOBAL_MARKETS, ["direct"]),
        (CITIGROUP, CITIGROUP_GLOBAL_MARKETS, ["ultimate"]),
    ]
    found = organizations(records)
    assert set(found[CITIGROUP_GLOBAL_MARKETS].identifiers) == {
        f"lei:{CITIGROUP_GLOBAL_MARKETS}",
        "gb-coh:01763297",
    }
    # A company number from a registry vante has no scheme for stays an attribute.
    assert found[CITIGROUP].identifiers == (f"lei:{CITIGROUP}",)
    assert found[CITIGROUP].attributes["registration_authority"] == "RA000602"
    assert found[CITIGROUP].attributes["registered_as"] == "2154254"


@pytest.mark.parametrize(
    ("authority", "number", "identifier"),
    [
        ("RA000189", "903051829", "fr-siren:903051829"),  # Sirene
        ("RA000192", "949 761 134", "fr-siren:949761134"),  # Infogreffe
        ("RA001129", "383945920", "fr-siren:383945920"),  # RNE
        ("RA000217", "HRB 205072B", "de-register:HRB-F1103-205072"),  # Berlin
        ("RA000217", "HRB\xa0265293\xa0B", "de-register:HRB-F1103-265293"),
        ("RA000304", "HRA 123696", "de-register:HRA-D2601-123696"),  # Munich
        ("RA000351", "GsR 1914", "de-register:GsR-B2609-1914"),  # Stuttgart
        ("RA000240", "HRB 18394 FL", "de-register:HRB-X1112-18394FL"),  # Flensburg
        # Without its suffix, the number could be another former court's.
        ("RA000240", "HRB 11984", None),
        ("RA000222", "HRB 11984", None),  # Bremen
        # GLEIF filed it under Bad Homburg, but the suffix is Frankfurt (Oder)'s.
        ("RA000209", "HRB 20687 FF", None),
        ("RA000190", "FDS112346", None),  # a fund's number at the French markets authority
        ("RA000372", "HRB 571201", None),  # the company register names no court
        ("RA999999", "HRB 571201", None),  # an authority vante knows no court for
        ("RA000304", "see register", None),
        ("RA000189", "not a SIREN", None),
    ],
)
async def test_a_french_or_german_registration_becomes_a_registry_identifier(
    tmp_path: Path, authority: str, number: str, identifier: str | None
) -> None:
    search = json.loads((FIXTURES / "search-tesco-personal-finance.json").read_text())
    entity = search["data"][0]["attributes"]["entity"]
    entity["registeredAt"]["id"] = authority
    entity["registeredAs"] = number
    handler = except_for("search-tesco-personal-finance", httpx2.Response(200, json=search))

    records = await replay(tmp_path, handler, "Tesco Personal Finance", max_matches=1)

    match = organizations(records)[search["data"][0]["id"]]
    assert match.normalized_identifiers[1:] == (() if identifier is None else (identifier,))
    assert match.attributes["registered_as"] == number
    assert outcomes(records) == []


async def test_a_rate_limited_parent_keeps_the_matches_and_sends_nothing_more(
    tmp_path: Path, backoff_waits: list[float]
) -> None:
    sent: list[str] = []
    limited = httpx2.Response(429, headers={"Retry-After": "2"})
    handler = except_for(f"{TESCO_PERSONAL_FINANCE}-direct-parent", limited, sent)

    records = await replay(tmp_path, handler, "Tesco Personal Finance")

    assert backoff_waits == [2, 2, 2]
    assert (
        sent == ["search-tesco-personal-finance"] + [f"{TESCO_PERSONAL_FINANCE}-direct-parent"] * 4
    )
    assert set(organizations(records)) == {TESCO_PERSONAL_FINANCE, TESCO_PERSONAL_FINANCE_GROUP}
    assert outcomes(records) == [("e1", "rate_limited")]


async def test_a_failed_parent_keeps_what_the_other_requests_found(tmp_path: Path) -> None:
    handler = except_for(f"{TESCO_PERSONAL_FINANCE}-direct-parent", httpx2.Response(404))

    records = await replay(tmp_path, handler, "Tesco Personal Finance")

    assert owners(records) == [
        (TESCO, TESCO_PERSONAL_FINANCE, ["ultimate"]),
        (TESCO, TESCO_PERSONAL_FINANCE_GROUP, ["direct", "ultimate"]),
    ]
    assert outcomes(records) == [("e1", "failed")]


async def test_a_malformed_match_is_skipped_and_fails_the_subject(tmp_path: Path) -> None:
    search = json.loads((FIXTURES / "search-tesco-personal-finance.json").read_text())
    del search["data"][0]["attributes"]["entity"]["legalName"]
    handler = except_for("search-tesco-personal-finance", httpx2.Response(200, json=search))

    records = await replay(tmp_path, handler, "Tesco Personal Finance")

    assert set(organizations(records)) == {TESCO_PERSONAL_FINANCE_GROUP, TESCO}
    assert outcomes(records) == [("e1", "failed")]


@pytest.mark.parametrize(
    "answer",
    [
        httpx2.Response(503),
        httpx2.Response(200, content=b"<html>maintenance</html>"),
        httpx2.Response(200, json={"errors": [{"status": "400"}]}),
    ],
    ids=["server-error", "not-json", "no-data"],
)
async def test_a_search_gleif_wont_answer_fails_the_subject(
    tmp_path: Path, answer: httpx2.Response
) -> None:
    records = await replay(
        tmp_path, except_for("search-tesco-personal-finance", answer), "Tesco Personal Finance"
    )

    assert organizations(records) == {}
    assert outcomes(records) == [("e1", "failed")]


async def test_runs_keep_together_to_60_requests_a_minute_retries_included(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 0.0
    sent: list[float] = []

    async def wait(seconds: float) -> None:
        nonlocal now
        now += seconds

    monkeypatch.setattr(http, "_now", lambda: now)
    monkeypatch.setattr(http, "_sleep", wait)

    def handle(request: httpx2.Request) -> httpx2.Response:
        sent.append(now)
        if len(sent) == 1:
            return httpx2.Response(429, headers={"Retry-After": "0"})
        return httpx2.Response(200, json={"data": []})

    for _ in range(60):  # one request each, the first retried once
        await replay(tmp_path, handle, "Nothing Ltd")

    assert len(sent) == 61
    assert sent[:60] == [0.0] * 60
    assert sent[60] == 60.0
