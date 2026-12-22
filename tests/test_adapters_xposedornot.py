"""The xposedornot adapter, replaying XposedOrNot's answers.

`breaches.json` is the answer to `test@example.com`, the example address of XposedOrNot's docs,
recorded in December 2026 and cut to a few breaches without the metrics. `miss.json` is the body
its docs give for an address in no breach, and `rate-limited.json` follows the 429 example in its
published source.
"""

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx2
import pytest

from vante.adapters import xposedornot
from vante.adapters.base import InputEntity, RunContext
from vante.adapters.http import RequestPace
from vante.adapters.xposedornot import XposedOrNotAdapter
from vante.project import init_project, new_investigation
from vante.runner import run_adapter
from vante.schema import (
    ArtifactRecord,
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

FIXTURES = Path(__file__).parent / "fixtures" / "xposedornot"
LISTED = "test@example.com"

type Handler = Callable[[httpx2.Request], httpx2.Response]


@pytest.fixture(autouse=True)
def fresh_pace(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each test starts with no requests to XposedOrNot in the last second."""
    monkeypatch.setattr(xposedornot, "PACE", RequestPace(2, period=1))


def fixture(name: str) -> bytes:
    return (FIXTURES / f"{name}.json").read_bytes()


def source(request: httpx2.Request) -> httpx2.Response:
    """The recorded breaches of the listed address, and a miss for any other."""
    assert request.method == "GET"
    assert request.url.host == "api.xposedornot.com"
    assert request.url.path == "/v1/breach-analytics"
    listed = request.url.params["email"] == LISTED
    return httpx2.Response(200, content=fixture("breaches" if listed else "miss"))


def listing(*breaches: object) -> Handler:
    """An answer listing just these breaches."""
    body = json.loads(fixture("breaches"))
    body["ExposedBreaches"] = {"breaches_details": list(breaches)}
    content = json.dumps(body).encode()  # ASCII with escapes, so it can carry any text.
    return lambda _request: httpx2.Response(200, content=content)


def breach(name: object, **fields: object) -> dict[str, Any]:
    return {"breach": name, **fields}


async def replay(tmp_path: Path, handler: Handler, *emails: str) -> list[ContractRecord]:
    """Run the adapter on the addresses, as e1, e2 and so on, answered by `handler`."""
    inputs = [
        InputEntity(id=VanteId.parse(f"e{n}"), type=EntityType.EMAIL, value=email)
        for n, email in enumerate(emails or (LISTED,), start=1)
    ]
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as client:
        context = RunContext(inputs=inputs, artifact_dir=tmp_path, http=client, settings=None)
        return [record async for record in XposedOrNotAdapter().run(context)]


def breaches(records: list[ContractRecord]) -> dict[str, dict[str, Any]]:
    return {r.value: r.attributes for r in records if isinstance(r, EntityRecord)}


def exposures(records: list[ContractRecord]) -> list[tuple[str, str]]:
    """Each `exposed_in` fact as its email and breach."""
    names = {r.ref: r.value for r in records if isinstance(r, EntityRecord)}
    return [
        (str(r.source.id), names[r.target.ref])
        for r in records
        if isinstance(r, RelationRecord)
        and r.type is RelationType.EXPOSED_IN
        and isinstance(r.source, IdEndpoint)
        and isinstance(r.target, RefEndpoint)
    ]


def outcomes(records: list[ContractRecord]) -> list[tuple[str, str]]:
    return [(str(r.subject), r.status) for r in records if isinstance(r, SubjectOutcomeRecord)]


async def test_the_emails_breaches_are_facts_in_the_knowledge_base(tmp_path: Path) -> None:
    project = await init_project(tmp_path / "case")
    await new_investigation(project, "case", [f"email:{LISTED}"])
    email = VanteId.parse("e1")

    result = await run_adapter(
        project, "xposedornot", email, "case", transport=httpx2.MockTransport(source)
    )

    assert result.summary.outcomes == ()
    async with await Store.open(project) as store:
        found = [await store.get_entity(i) for i in result.summary.new_entities]
        assert [(e.type, e.value, e.normalized_key) for e in found] == [
            (EntityType.BREACH, "Doordash-2026", "doordash-2026"),
            (EntityType.BREACH, "BreachForums-2026", "breachforums-2026"),
            (EntityType.BREACH, "Apollo", "apollo"),
            (EntityType.BREACH, "Collection-1", "collection-1"),
        ]
        assert [(r.type, r.source, r.target) for r in await store.relations_of(email)] == [
            (RelationType.EXPOSED_IN, email, e.id) for e in found
        ]
        assert await store.claims() == []


async def test_a_breach_carries_its_date_domain_size_and_kinds_of_data(tmp_path: Path) -> None:
    records = await replay(tmp_path, source)

    assert breaches(records) == {
        "Doordash-2026": {
            "date": "2026",
            "domain": "doordash.com",
            "records": 6898474,
            "exposed_data": ["Email addresses", "Names", "Physical addresses", "Phone numbers"],
        },
        "BreachForums-2026": {
            "date": "2026",
            "domain": "bf.st",
            "records": 718860,
            "exposed_data": ["Email addresses", "Usernames", "Passwords"],
        },
        "Apollo": {
            "date": "2018",
            "domain": "apollo.io",
            "records": 56478358,
            "exposed_data": [
                "Names",
                "Email addresses",
                "Phone numbers",
                "Geographic locations",
                "Social media profiles",
            ],
        },
        "Collection-1": {  # The source gives it no domain.
            "date": "2019",
            "records": 790803860,
            "exposed_data": ["Email addresses", "Passwords"],
        },
    }


async def test_a_breach_the_source_lists_twice_is_recorded_once(tmp_path: Path) -> None:
    listed = json.loads(fixture("breaches"))["ExposedBreaches"]["breaches_details"]
    assert [b["breach"] for b in listed].count("Apollo") == 2

    records = await replay(tmp_path, source)

    assert exposures(records).count(("e1", "Apollo")) == 1


async def test_a_200_with_empty_fields_is_a_miss_and_its_answer_is_kept(tmp_path: Path) -> None:
    records = await replay(tmp_path, source, "nobody@widgets.example")

    _header, artifact = records
    assert isinstance(artifact, ArtifactRecord)
    [captured] = json.loads((tmp_path / artifact.path).read_text())
    assert captured["email"] == "nobody@widgets.example"
    assert captured["response"] == json.loads(fixture("miss"))


async def test_paste_summaries_stay_in_the_artifact(tmp_path: Path) -> None:
    body = json.loads(fixture("miss"))
    body["PastesSummary"] = {"cnt": 1, "domain": "pastebin.com", "tmpstmp": "2019"}

    records = await replay(tmp_path, lambda _request: httpx2.Response(200, json=body))

    _header, artifact = records
    assert isinstance(artifact, ArtifactRecord)
    [captured] = json.loads((tmp_path / artifact.path).read_text())
    assert captured["response"]["PastesSummary"] == body["PastesSummary"]


async def test_an_hourly_limit_is_reported_at_once_and_stops_the_run_asking(
    tmp_path: Path, backoff_waits: list[float]
) -> None:
    sent: list[str] = []

    def limited(request: httpx2.Request) -> httpx2.Response:
        sent.append(request.url.params["email"])
        if len(sent) == 1:
            return source(request)
        return httpx2.Response(
            429, content=fixture("rate-limited"), headers={"Retry-After": "1794"}
        )

    records = await replay(tmp_path, limited, LISTED, "b@widgets.example", "c@widgets.example")

    assert outcomes(records) == [("e2", "rate_limited"), ("e3", "rate_limited")]
    assert sent == [LISTED, "b@widgets.example"]
    assert backoff_waits == []
    assert ("e1", "Apollo") in exposures(records)


async def test_a_block_for_going_over_the_limits_counts_as_a_rate_limit(tmp_path: Path) -> None:
    sent: list[httpx2.Request] = []

    def blocked(request: httpx2.Request) -> httpx2.Response:
        sent.append(request)
        return httpx2.Response(403, json={"detail": {"error": "Access blocked"}})

    records = await replay(tmp_path, blocked, LISTED, "b@widgets.example")

    assert outcomes(records) == [("e1", "rate_limited"), ("e2", "rate_limited")]
    assert len(sent) == 1


async def test_runs_share_the_limit_of_two_requests_a_second(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, backoff_waits: list[float]
) -> None:
    monkeypatch.setattr("vante.adapters.http._now", lambda: 100.0)

    for _run in range(3):
        await replay(tmp_path, source)

    assert backoff_waits == [1.0]


@pytest.mark.parametrize(
    "answer",
    [
        httpx2.Response(404, json={"detail": "Not found"}),
        httpx2.Response(200, content=b"<html>"),
        httpx2.Response(200, json={"status": "success"}),
        httpx2.Response(200, json={"ExposedBreaches": {}}),
    ],
    ids=["refused", "not JSON", "no breaches field", "no list of breaches"],
)
async def test_an_unusable_answer_fails_only_its_subject(
    tmp_path: Path, answer: httpx2.Response
) -> None:
    def handle(request: httpx2.Request) -> httpx2.Response:
        return source(request) if request.url.params["email"] == LISTED else answer

    records = await replay(tmp_path, handle, "b@widgets.example", LISTED)

    assert outcomes(records) == [("e1", "failed")]
    assert ("e2", "Apollo") in exposures(records)


@pytest.mark.parametrize(
    "bad",
    [breach(" "), breach("Ado\nbe"), breach(None), {"domain": "adobe.com"}, "Adobe"],
    ids=["blank name", "control character", "null name", "no name", "not a breach"],
)
async def test_an_unreadable_breach_fails_the_subject_but_keeps_the_rest(
    tmp_path: Path, bad: object
) -> None:
    project = await init_project(tmp_path / "case")
    await new_investigation(project, "case", [f"email:{LISTED}"])
    email = VanteId.parse("e1")

    result = await run_adapter(
        project,
        "xposedornot",
        email,
        "case",
        transport=httpx2.MockTransport(listing(bad, breach("Canva", xposed_date="2019"))),
    )

    assert [(o.subject, o.status) for o in result.summary.outcomes] == [(email, "failed")]
    async with await Store.open(project) as store:
        [canva] = [await store.get_entity(i) for i in result.summary.new_entities]
    assert (canva.value, canva.attributes) == ("Canva", {"date": "2019"})


async def test_text_that_isnt_valid_unicode_doesnt_fail_the_run(tmp_path: Path) -> None:
    half_an_emoji = "\ud83d"
    project = await init_project(tmp_path / "case")
    await new_investigation(project, "case", [f"email:{LISTED}"])
    email = VanteId.parse("e1")
    listed = listing(
        breach("Canva", details=half_an_emoji), breach("Adobe", domain=f"{half_an_emoji}.com")
    )

    result = await run_adapter(
        project, "xposedornot", email, "case", transport=httpx2.MockTransport(listed)
    )

    # The description is never recorded, but the domain would be an attribute.
    assert [(o.subject, o.status) for o in result.summary.outcomes] == [(email, "failed")]
    async with await Store.open(project) as store:
        assert [(await store.get_entity(i)).value for i in result.summary.new_entities] == ["Canva"]


async def test_the_artifact_keeps_text_that_isnt_valid_unicode_escaped(tmp_path: Path) -> None:
    records = await replay(tmp_path, listing(breach("Canva", details="\ud83d")))

    [artifact] = [r for r in records if isinstance(r, ArtifactRecord)]
    [captured] = json.loads((tmp_path / artifact.path).read_text())
    [canva] = captured["response"]["ExposedBreaches"]["breaches_details"]
    assert canva["details"] == "\ud83d"


async def test_two_emails_in_one_breach_share_it(tmp_path: Path) -> None:
    records = await replay(tmp_path, listing(breach("Canva")), LISTED, "b@widgets.example")

    assert breaches(records) == {"Canva": {}}
    assert exposures(records) == [("e1", "Canva"), ("e2", "Canva")]


def test_the_terms_state_the_non_commercial_limit_and_the_credit_due() -> None:
    terms = XposedOrNotAdapter.manifest.terms

    assert terms is not None
    assert "Non-commercial" in terms
    assert "Credit XposedOrNot" in terms
