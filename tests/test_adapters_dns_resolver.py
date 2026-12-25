"""The DNS adapter and its resolver: failures, rate limits, concurrency and credentials."""

import asyncio
import json
from collections.abc import Callable
from pathlib import Path

import httpx2
import pytest
from dns_support import entities, relations, run_dns
from fake_dns import FIXTURES, RESOLVER, replay_fixtures

from vante.adapters.base import AdapterRunError
from vante.adapters.dns import MAX_CONCURRENT_QUERIES


def http_503(request: httpx2.Request) -> httpx2.Response:
    return httpx2.Response(503, request=request)


def timeout(request: httpx2.Request) -> httpx2.Response:
    raise httpx2.ConnectTimeout("timed out", request=request)


def not_dns(request: httpx2.Request) -> httpx2.Response:
    return httpx2.Response(200, headers={"content-type": "text/html"}, content=b"<html></html>")


def wrong_question(request: httpx2.Request) -> httpx2.Response:
    return httpx2.Response(200, content=(FIXTURES / "example.com-A.bin").read_bytes())


@pytest.mark.parametrize("handler", [http_503, timeout, not_dns, wrong_question])
async def test_a_transport_failure_fails_the_whole_run(
    tmp_path: Path, handler: Callable[[httpx2.Request], httpx2.Response]
) -> None:
    with pytest.raises(AdapterRunError, match=r"a\.test"):
        await run_dns(tmp_path, "a.test", handler=handler)


async def test_a_rate_limited_query_is_retried_after_the_wait_the_resolver_asks_for(
    tmp_path: Path, backoff_waits: list[float]
) -> None:
    limited: set[bytes] = set()

    def limit_once(request: httpx2.Request) -> httpx2.Response:
        if request.content not in limited:
            limited.add(request.content)
            return httpx2.Response(429, headers={"Retry-After": "2"}, request=request)
        return replay_fixtures(request)

    expected = await run_dns(tmp_path / "one", "example.com")
    retried = await run_dns(tmp_path / "two", "example.com", handler=limit_once)

    assert retried == expected
    assert backoff_waits == [2.0] * len(limited)


async def test_a_resolver_that_stays_rate_limited_reports_the_domains_rate_limited(
    tmp_path: Path,
) -> None:
    sent: list[httpx2.Request] = []

    def always_limited(request: httpx2.Request) -> httpx2.Response:
        sent.append(request)
        return httpx2.Response(429, request=request)

    records = await run_dns(tmp_path, "example.com", "www.example.com", handler=always_limited)

    assert [r for r in records if r["kind"] == "outcome"] == [
        {"kind": "outcome", "subject": "e1", "status": "rate_limited"},
        {"kind": "outcome", "subject": "e2", "status": "rate_limited"},
    ]
    assert not entities(records)
    assert not relations(records)
    queries = json.loads((tmp_path / "dns.json").read_text())["queries"]
    assert len(queries) == 10
    assert all(query["rate_limited"] for query in queries)
    # Once a query gives up, the others stop asking: at most the queries in flight retry.
    assert len(sent) <= MAX_CONCURRENT_QUERIES * 4


async def test_queries_run_concurrently_up_to_the_cap(tmp_path: Path) -> None:
    in_flight = peak = 0

    async def slow_replay(request: httpx2.Request) -> httpx2.Response:
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        await asyncio.sleep(0.01)
        in_flight -= 1
        return replay_fixtures(request)

    sequential = await run_dns(tmp_path / "one", "example.com", "www.example.com", "a.test")
    concurrent = await run_dns(
        tmp_path / "two", "example.com", "www.example.com", "a.test", handler=slow_replay
    )

    assert peak == MAX_CONCURRENT_QUERIES
    assert concurrent == sequential


RESOLVER_WITH_CREDENTIALS = "https://analyst:s3cret@doh.example/dns-query"


async def test_resolver_credentials_never_reach_the_artifact(tmp_path: Path) -> None:
    await run_dns(tmp_path, "example.com", resolver=RESOLVER_WITH_CREDENTIALS)

    raw = (tmp_path / "dns.json").read_text()
    assert "s3cret" not in raw
    assert "analyst" not in raw
    assert json.loads(raw)["resolver"] == "https://***@doh.example/dns-query"


@pytest.mark.parametrize("handler", [http_503, timeout, not_dns, wrong_question])
async def test_resolver_credentials_never_reach_a_run_error(
    tmp_path: Path, handler: Callable[[httpx2.Request], httpx2.Response]
) -> None:
    with pytest.raises(AdapterRunError) as excinfo:
        await run_dns(tmp_path, "a.test", handler=handler, resolver=RESOLVER_WITH_CREDENTIALS)

    message = str(excinfo.value)
    assert "s3cret" not in message
    assert "analyst" not in message


async def test_a_resolver_query_string_never_reaches_the_artifact(tmp_path: Path) -> None:
    await run_dns(tmp_path, "example.com", resolver=f"{RESOLVER}?key=s3cret")

    raw = (tmp_path / "dns.json").read_text()
    assert "s3cret" not in raw
    assert json.loads(raw)["resolver"] == f"{RESOLVER}?***"


async def test_a_resolver_with_an_empty_query_is_recorded_unchanged(tmp_path: Path) -> None:
    await run_dns(tmp_path, "example.com", resolver=f"{RESOLVER}?")

    assert json.loads((tmp_path / "dns.json").read_text())["resolver"] == f"{RESOLVER}?"
