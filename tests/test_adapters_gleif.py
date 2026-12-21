"""Replay trimmed GLEIF API examples from https://documenter.getpostman.com/view/7679680/SVYrrxuU.

The child and two parent responses are independent examples combined for the replay.
"""

from collections import deque
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest

from vante.adapters import gleif
from vante.adapters.base import InputEntity, RunContext
from vante.adapters.gleif import GleifAdapter
from vante.config import GleifSettings
from vante.ingest import AdapterRunSummary
from vante.project import init_project, new_investigation
from vante.runner import run_adapter
from vante.schema import (
    ContractRecord,
    EntityRecord,
    EntityType,
    IdEndpoint,
    RefEndpoint,
    RelationRecord,
    RelationType,
    SubjectOutcomeRecord,
    VanteId,
)
from vante.store import Store

FIXTURES = Path(__file__).parent / "fixtures" / "gleif"


def response(name: str) -> httpx.Response:
    return httpx.Response(200, content=(FIXTURES / f"{name}.json").read_bytes())


@pytest.fixture(autouse=True)
def fresh_rate_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each test starts with no requests to GLEIF in the last minute."""
    monkeypatch.setattr(gleif, "_sent", deque(maxlen=gleif.REQUESTS_PER_MINUTE))


async def test_search_reuses_registry_matches_but_keeps_the_seed_separate(tmp_path: Path) -> None:
    project = await init_project(tmp_path / "case")
    await new_investigation(project, "case", ["organization:PRODUCT MANIA LTD"])

    def search(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert str(request.url.copy_with(query=None)) == "https://api.gleif.org/api/v1/lei-records"
        assert request.url.params["filter[entity.legalName]"] == "PRODUCT MANIA LTD"
        assert request.url.params["page[size]"] == "5"
        return response("search")

    async def run() -> AdapterRunSummary:
        return (
            await run_adapter(
                project, "gleif", VanteId.parse("e1"), "case", transport=httpx.MockTransport(search)
            )
        ).summary

    first = await run()
    second = await run()
    assert len(first.new_entities) == 2
    assert not second.new_entities
    async with await Store.open(project) as store:
        uk, german = [await store.get_entity(e) for e in first.new_entities]
    assert uk.value == "PRODUCT MANIA LTD"
    assert set(uk.identifiers) == {"lei:549300VYE1Z8WHRSLA40", "gb-coh:07898985"}
    assert german.identifiers == ("lei:549300PNBS4E1B43X365",)
    assert uk.evidence == (first.evidence, second.evidence)
    assert uk.attributes["legal_form"] == {"id": "H0PO", "other": None}
    assert uk.attributes["status"] == "ACTIVE"
    assert uk.attributes["jurisdiction"] == "GB"
    assert uk.attributes["legal_address"] != uk.attributes["headquarters_address"]
    # A company number from a registry vante has no scheme for stays an attribute.
    assert german.attributes["registration_authority"] == "RA000242"
    assert german.attributes["registered_as"] == "HRA 50675"


async def replay(
    tmp_path: Path, handler: Callable[[httpx.Request], httpx.Response], count: int = 1
) -> list[ContractRecord]:
    inputs = [
        InputEntity(
            id=VanteId.parse(f"e{i + 1}"), type=EntityType.ORGANIZATION, value=f"Company {i}"
        )
        for i in range(count)
    ]
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        context = RunContext(
            inputs=inputs, artifact_dir=tmp_path, http=http, settings=GleifSettings(max_matches=1)
        )
        return [r async for r in GleifAdapter().run(context)]


async def test_parents_own_the_match_and_repeated_matches_share_refs(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/lei-records":
            assert request.url.params["page[size]"] == "1"
            return response("child")
        assert request.url.path.startswith("/api/v1/lei-records/529900W18LQJJN6SJ336/")
        return response(request.url.path.split("/")[-1])

    records = await replay(tmp_path, handler, 2)
    entities = [r for r in records if isinstance(r, EntityRecord)]
    assert len(entities) == 3
    names: dict[RefEndpoint | IdEndpoint, str] = {RefEndpoint(ref=r.ref): r.value for r in entities}
    assert [
        (r.type, names[r.source], names[r.target]) for r in records if isinstance(r, RelationRecord)
    ] == [
        (RelationType.OWNS, "Citicorp Banking Corporation", "Société Générale Effekten GmbH"),
        (RelationType.OWNS, "Citigroup Inc.", "Société Générale Effekten GmbH"),
    ]
    assert [r.attributes for r in records if isinstance(r, RelationRecord)] == [
        {"parent": ["direct"]},
        {"parent": ["ultimate"]},
    ]


async def test_a_parent_both_direct_and_ultimate_owns_the_match_once(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/lei-records":
            return response("child")
        return response("ultimate-parent")

    records = await replay(tmp_path, handler)
    relations = [r for r in records if isinstance(r, RelationRecord)]
    assert [(r.source, r.target, r.attributes) for r in relations] == [
        (
            RefEndpoint(ref="6SHGI4ZSSLCXXQSBB395"),
            RefEndpoint(ref="529900W18LQJJN6SJ336"),
            {"parent": ["direct", "ultimate"]},
        )
    ]


async def test_rate_limit_counts_retries_across_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 0.0
    sent: list[float] = []

    async def advance(seconds: float) -> None:
        nonlocal now
        now += seconds

    monkeypatch.setattr(gleif, "monotonic", lambda: now)
    monkeypatch.setattr(gleif, "sleep", advance)

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(now)
        if len(sent) == 60:
            return httpx.Response(429, headers={"Retry-After": "0"})
        return httpx.Response(200, json={"data": []})

    await replay(tmp_path, handler, 59)
    await replay(tmp_path, handler)
    assert len(sent) == 61
    assert sent[-1] - sent[0] >= 60


async def test_parent_rate_limit_keeps_matches_and_stops_the_batch(
    tmp_path: Path, backoff_waits: list[float]
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/direct-parent"):
            return httpx.Response(429, headers={"Retry-After": "2"})
        assert request.url.params["filter[entity.legalName]"] == "Company 0"
        return response("child")

    records = await replay(tmp_path, handler, 2)
    assert backoff_waits == [2, 2, 2]
    assert [r.value for r in records if isinstance(r, EntityRecord)] == [
        "Société Générale Effekten GmbH"
    ]
    assert [(str(r.subject), r.status) for r in records if isinstance(r, SubjectOutcomeRecord)] == [
        ("e1", "rate_limited"),
        ("e2", "rate_limited"),
    ]


async def test_failed_search_does_not_hide_the_next_subjects_top_match(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.params["filter[entity.legalName]"] == "Company 0":
            return httpx.Response(503)
        return response("search")

    records = await replay(tmp_path, handler, 2)
    assert [r.value for r in records if isinstance(r, EntityRecord)] == ["PRODUCT MANIA LTD"]
    assert [(str(r.subject), r.status) for r in records if isinstance(r, SubjectOutcomeRecord)] == [
        ("e1", "failed")
    ]
