"""The native web-search adapter, against recorded SearXNG answers."""

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx2
import pytest

from vante.adapters.base import AdapterRunError, InputEntity, RunContext
from vante.adapters.registry import NATIVE_ADAPTERS
from vante.config import Config
from vante.schema import (
    ArtifactRecord,
    ContractRecord,
    EntityRecord,
    EntityType,
    SubjectOutcomeRecord,
    VanteId,
)

RESULTS = Path(__file__).parent / "fixtures/web-search/results.json"
"""A SearXNG JSON answer as recorded, trimmed to three hits, one of them without a URL."""

NATIVE = NATIVE_ADAPTERS["web-search"]
JANE = InputEntity(id=VanteId.parse("e1"), type=EntityType.EMAIL, value="jane@example.com")


def recorded(request: httpx2.Request) -> httpx2.Response:
    return httpx2.Response(200, content=RESULTS.read_bytes())


async def run(
    tmp_path: Path,
    replay: Callable[[httpx2.Request], httpx2.Response],
    inputs: list[InputEntity],
    **config: Any,
) -> list[ContractRecord]:
    settings = NATIVE.settings(Config.model_validate(config))
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(replay)) as http:
        context = RunContext(inputs=inputs, artifact_dir=tmp_path, http=http, settings=settings)
        return [record async for record in NATIVE.adapter.run(context)]


async def test_a_search_records_ranked_urls_and_no_relation_to_the_subject(
    tmp_path: Path,
) -> None:
    sent: list[httpx2.Request] = []

    def replay(request: httpx2.Request) -> httpx2.Response:
        sent.append(request)
        return recorded(request)

    records = await run(
        tmp_path, replay, [JANE], search={"url": "https://search.example/searx/?key=private"}
    )

    [request] = sent
    assert request.method == "GET"
    assert request.url.path == "/searx/search"
    assert dict(request.url.params) == {
        "key": "private",
        "q": '"jane@example.com"',
        "format": "json",
    }
    header, *hits, artifact = records
    assert header == NATIVE.manifest.header()
    assert all(isinstance(hit, EntityRecord) and hit.type is EntityType.URL for hit in hits)
    assert [(hit.value, hit.attributes) for hit in hits if isinstance(hit, EntityRecord)] == [
        (
            "https://example.com/team",
            {
                "title": "Our team",
                "snippet": "Contact Jane",
                "engines": ["bing", "duckduckgo"],
                "rank": 1,
            },
        ),
        # The second hit has no URL: skipped, but it keeps its place in the ranking.
        ("https://example.com/about", {"title": "About", "engines": ["bing"], "rank": 3}),
    ]
    assert isinstance(artifact, ArtifactRecord)
    assert artifact.media_type == "application/json"
    assert (tmp_path / artifact.path).read_bytes() == RESULTS.read_bytes()


async def test_it_keeps_the_configured_number_of_results(tmp_path: Path) -> None:
    records = await run(
        tmp_path,
        recorded,
        [JANE],
        search={"url": "https://search.example"},
        web_search={"results": 1},
    )

    assert [r.value for r in records if isinstance(r, EntityRecord)] == ["https://example.com/team"]


def test_ten_results_are_kept_by_default() -> None:
    settings = NATIVE.settings(Config.model_validate({"search": {"url": "https://s.example"}}))

    assert settings.results == 10
    assert settings.endpoint == "https://s.example/search"


async def test_a_value_is_searched_as_one_exact_phrase(tmp_path: Path) -> None:
    queries: list[str] = []

    def replay(request: httpx2.Request) -> httpx2.Response:
        queries.append(request.url.params["q"])
        return httpx2.Response(200, json={"results": []})

    acme = InputEntity(
        id=VanteId.parse("e2"), type=EntityType.ORGANIZATION, value='Acme  "Holdings" Ltd'
    )
    await run(tmp_path, replay, [acme], search={"url": "https://search.example/search"})

    assert queries == ['"Acme Holdings Ltd"']


async def test_without_an_instance_the_run_fails_before_sending(tmp_path: Path) -> None:
    def replay(request: httpx2.Request) -> httpx2.Response:
        raise AssertionError("nothing may be sent")

    with pytest.raises(AdapterRunError, match=r"\[search\] url"):
        await run(tmp_path, replay, [JANE])


@pytest.mark.parametrize(
    "answer",
    [
        httpx2.Response(403, text="format not allowed"),  # SearXNG with JSON turned off
        httpx2.Response(200, text="<html>search</html>"),
        httpx2.Response(200, json={"query": "jane"}),
    ],
)
async def test_an_unusable_answer_fails_that_subject_alone(
    tmp_path: Path, answer: httpx2.Response
) -> None:
    def replay(request: httpx2.Request) -> httpx2.Response:
        return answer if request.url.params["q"] == '"jane@example.com"' else recorded(request)

    username = InputEntity(id=VanteId.parse("e3"), type=EntityType.USERNAME, value="jdoe")
    records = await run(tmp_path, replay, [JANE, username], search={"url": "https://s.example"})

    outcomes = [r for r in records if isinstance(r, SubjectOutcomeRecord)]
    assert [(str(r.subject), r.status) for r in outcomes] == [("e1", "failed")]
    assert len([r for r in records if isinstance(r, EntityRecord)]) == 2
    [artifact] = [r for r in records if isinstance(r, ArtifactRecord)]
    assert artifact.path == "search-e3.json"


async def test_a_batch_keeps_its_results_and_stops_sending_after_a_rate_limit(
    tmp_path: Path, backoff_waits: list[float]
) -> None:
    calls: list[str] = []

    def replay(request: httpx2.Request) -> httpx2.Response:
        query = json.loads(request.url.params["q"])
        calls.append(query)
        if query == "Acme Ltd":
            return recorded(request)
        return httpx2.Response(503 if query == "first" else 429)

    inputs = [
        InputEntity(
            id=VanteId.parse(f"e{i}"),
            type=EntityType.ORGANIZATION if i == 2 else EntityType.USERNAME,
            value=value,
        )
        for i, value in enumerate(["first", "Acme Ltd", "limited", "last"], 1)
    ]
    records = await run(tmp_path, replay, inputs, search={"url": "https://search.example"})

    assert calls == ["first"] * 4 + ["Acme Ltd"] + ["limited"] * 4
    assert backoff_waits == [1.0, 4.0, 10.0] * 2
    assert [r.attributes["rank"] for r in records if isinstance(r, EntityRecord)] == [1, 3]
    assert [(str(r.subject), r.status) for r in records if r.kind == "outcome"] == [
        ("e1", "failed"),
        ("e3", "rate_limited"),
        ("e4", "rate_limited"),
    ]


@pytest.mark.parametrize(
    ("unresponsive", "status"),
    [
        ([["google", "too many requests"], ["bing", "timeout"]], "rate_limited"),
        ([["duckduckgo", "CAPTCHA"]], "rate_limited"),
        ([["bing", "timeout"]], "failed"),
    ],
)
async def test_no_results_because_engines_didnt_answer_isnt_a_completed_search(
    tmp_path: Path, unresponsive: list[list[str]], status: str
) -> None:
    def replay(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json={"results": [], "unresponsive_engines": unresponsive})

    records = await run(tmp_path, replay, [JANE], search={"url": "https://s.example"})

    assert [(str(r.subject), r.status) for r in records if isinstance(r, SubjectOutcomeRecord)] == [
        ("e1", status)
    ]
    assert len([r for r in records if isinstance(r, ArtifactRecord)]) == 1


async def test_results_count_even_when_some_engines_didnt_answer(tmp_path: Path) -> None:
    answer = json.loads(RESULTS.read_text())
    answer["unresponsive_engines"] = [["google", "too many requests"]]

    def replay(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json=answer)

    records = await run(tmp_path, replay, [JANE], search={"url": "https://s.example"})

    assert not [r for r in records if isinstance(r, SubjectOutcomeRecord)]
    assert len([r for r in records if isinstance(r, EntityRecord)]) == 2


TOR = {"profiles": {"tor": {"url": "socks5h://127.0.0.1:9050"}}, "profile": "tor"}


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "[::1]"])
def test_a_loopback_instance_behind_a_proxy_needs_a_direct_pin(host: str) -> None:
    config = Config.model_validate({"search": {"url": f"http://{host}:8888"}, "egress": TOR})

    assert NATIVE.config_refusal(config) == (
        "web-search can't reach a search instance on the loopback through egress profile tor; "
        'pin it to direct: [egress.adapters] web-search = "direct"'
    )
    pinned = Config.model_validate(
        {
            "search": {"url": f"http://{host}:8888"},
            "egress": {**TOR, "adapters": {"web-search": "direct"}},
        }
    )
    assert NATIVE.config_refusal(pinned) is None


def test_a_remote_instance_can_be_searched_through_a_proxy() -> None:
    config = Config.model_validate({"search": {"url": "https://search.example"}, "egress": TOR})

    assert NATIVE.config_refusal(config) is None
