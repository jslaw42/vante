"""The native adapters' shared HTTP helper: bounded retries on rate limits and server errors."""

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import httpx2
import pytest

from vante.adapters import http
from vante.adapters.http import (
    DEFAULT_RETRY,
    RateLimitedError,
    RequestPace,
    RetryPolicy,
    SourceClient,
    SourceError,
)
from vante.schema import SubjectOutcomeRecord, VanteId

URL = "https://api.example.org/lookup"
E1 = VanteId.parse("e1")


def replies(
    *responses: httpx2.Response | Exception,
) -> tuple[httpx2.AsyncClient, list[httpx2.Request]]:
    """A client whose requests get `responses` in turn; the list records each request."""
    seen: list[httpx2.Request] = []
    queue = list(responses)

    def handle(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        reply = queue.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    return httpx2.AsyncClient(transport=httpx2.MockTransport(handle)), seen


def status(code: int, **headers: str) -> httpx2.Response:
    return httpx2.Response(code, headers=headers, json={"status": code})


async def test_a_success_is_returned_without_retrying(backoff_waits: list[float]) -> None:
    client, seen = replies(status(200))
    async with client:
        response = await SourceClient(client).send("GET", URL, params={"q": "acme"})

    assert response.status_code == 200
    assert response.json() == {"status": 200}
    assert [str(r.url) for r in seen] == [f"{URL}?q=acme"]
    assert backoff_waits == []


async def test_a_status_that_isnt_retried_is_returned_for_the_adapter_to_judge(
    backoff_waits: list[float],
) -> None:
    client, seen = replies(status(404))
    async with client:
        response = await SourceClient(client).send("GET", URL)

    assert response.status_code == 404
    assert len(seen) == 1
    assert backoff_waits == []


@pytest.mark.parametrize("code", [429, 500, 501, 502, 503, 504, 599])
async def test_rate_limits_and_server_errors_are_retried_with_backoff(
    code: int, backoff_waits: list[float]
) -> None:
    client, seen = replies(status(code), status(code), status(200))
    async with client:
        response = await SourceClient(client).send("GET", URL)

    assert response.status_code == 200
    assert len(seen) == 3
    assert backoff_waits == list(DEFAULT_RETRY.waits[:2])


async def test_retry_after_in_seconds_replaces_the_backoff(backoff_waits: list[float]) -> None:
    client, _ = replies(status(429, **{"Retry-After": "7"}), status(200))
    async with client:
        response = await SourceClient(client).send("GET", URL)

    assert response.status_code == 200
    assert backoff_waits == [7.0]


async def test_retry_after_as_an_http_date_is_honoured(backoff_waits: list[float]) -> None:
    later = format_datetime(datetime.now(UTC) + timedelta(seconds=20), usegmt=True)
    past = format_datetime(datetime.now(UTC) - timedelta(hours=1), usegmt=True)
    client, _ = replies(
        status(503, **{"Retry-After": later}), status(503, **{"Retry-After": past}), status(200)
    )
    async with client:
        await SourceClient(client).send("GET", URL)

    first, second = backoff_waits
    assert 15 <= first <= 20
    assert second == 0


@pytest.mark.parametrize("asked", ["soon", "nan", "inf", "-5", "1e3", "2.5", ""])
async def test_an_unreadable_retry_after_falls_back_to_the_backoff(
    asked: str, backoff_waits: list[float]
) -> None:
    client, _ = replies(status(429, **{"Retry-After": asked}), status(200))
    async with client:
        await SourceClient(client).send("GET", URL)

    assert backoff_waits == [DEFAULT_RETRY.waits[0]]


async def test_a_persistent_rate_limit_gives_up_as_rate_limited(
    backoff_waits: list[float],
) -> None:
    attempts = len(DEFAULT_RETRY.waits) + 1
    client, seen = replies(*[status(429)] * attempts)
    async with client:
        with pytest.raises(RateLimitedError) as raised:
            await SourceClient(client).send("GET", URL)

    assert len(seen) == attempts
    assert backoff_waits == list(DEFAULT_RETRY.waits)
    assert raised.value.outcome(E1) == SubjectOutcomeRecord(subject=E1, status="rate_limited")
    assert "429" in str(raised.value)


async def test_a_retry_after_longer_than_allowed_gives_up_at_once(
    backoff_waits: list[float],
) -> None:
    asked = DEFAULT_RETRY.max_retry_after + 1
    client, seen = replies(status(429, **{"Retry-After": f"{asked:g}"}))
    async with client:
        with pytest.raises(RateLimitedError, match="Retry-After"):
            await SourceClient(client).send("GET", URL)

    assert len(seen) == 1
    assert backoff_waits == []


async def test_after_a_rate_limit_the_client_sends_nothing_more_in_the_run(
    backoff_waits: list[float],
) -> None:
    client, seen = replies(*[status(429)] * (len(DEFAULT_RETRY.waits) + 1))
    source = SourceClient(client)
    async with client:
        with pytest.raises(RateLimitedError):
            await source.send("GET", URL)
        sent, waited = len(seen), len(backoff_waits)
        with pytest.raises(RateLimitedError, match="still rate limited") as raised:
            await source.send("GET", f"{URL}/other")

    assert source.rate_limited
    assert (len(seen), len(backoff_waits)) == (sent, waited)
    assert raised.value.outcome(E1).status == "rate_limited"


async def test_a_server_error_doesnt_stop_later_requests() -> None:
    client, _ = replies(*[status(500)] * (len(DEFAULT_RETRY.waits) + 1), status(200))
    source = SourceClient(client)
    async with client:
        with pytest.raises(SourceError):
            await source.send("GET", URL)
        response = await source.send("GET", URL)

    assert not source.rate_limited
    assert response.status_code == 200


async def test_a_persistent_server_error_gives_up_as_failed(backoff_waits: list[float]) -> None:
    client, _ = replies(*[status(502)] * (len(DEFAULT_RETRY.waits) + 1))
    async with client:
        with pytest.raises(SourceError) as raised:
            await SourceClient(client).send("GET", URL)

    assert not isinstance(raised.value, RateLimitedError)
    assert raised.value.outcome(E1) == SubjectOutcomeRecord(subject=E1, status="failed")


async def test_a_policy_sets_the_waits_and_the_statuses_retried(
    backoff_waits: list[float],
) -> None:
    policy = RetryPolicy(waits=(0.5,), statuses=frozenset({404, 429}))
    client, seen = replies(status(404), status(404))
    async with client:
        with pytest.raises(SourceError):
            await SourceClient(client, policy=policy).send("GET", URL)

    assert len(seen) == 2
    assert backoff_waits == [0.5]


@pytest.mark.parametrize(
    ("policy", "attempts"),
    [(DEFAULT_RETRY, 1), (RetryPolicy(waits=(1.0,), timeouts=True), 2)],
)
async def test_timeouts_are_retried_only_when_the_policy_says_so(
    policy: RetryPolicy, attempts: int
) -> None:
    client, seen = replies(*[httpx2.ReadTimeout("slow")] * attempts)
    async with client:
        with pytest.raises(SourceError, match="timed out") as raised:
            await SourceClient(client, policy=policy).send("GET", URL)

    assert len(seen) == attempts
    assert raised.value.outcome(E1).status == "failed"


async def test_a_timeout_then_success_returns_the_response() -> None:
    client, _ = replies(httpx2.ConnectTimeout("slow"), status(200))
    async with client:
        response = await SourceClient(client, policy=RetryPolicy(timeouts=True)).send("GET", URL)

    assert response.status_code == 200


async def test_a_transport_error_fails_without_retrying() -> None:
    client, seen = replies(httpx2.ConnectError("refused"))
    async with client:
        with pytest.raises(SourceError, match="refused"):
            await SourceClient(client).send("GET", URL)

    assert len(seen) == 1


@pytest.mark.parametrize(
    "make",
    [
        lambda: status(429),
        lambda: httpx2.ConnectError("refused for https://user:pw@api.example.org/x?key=s3cret"),
    ],
)
async def test_errors_name_the_url_without_credentials(
    make: Callable[[], httpx2.Response | Exception],
) -> None:
    url = "https://user:pw@api.example.org/x?key=s3cret"
    client, _ = replies(*[make() for _ in range(len(DEFAULT_RETRY.waits) + 1)])
    async with client:
        with pytest.raises(SourceError) as raised:
            await SourceClient(client).send("GET", url)

    message = str(raised.value)
    assert "api.example.org/x" in message
    assert "pw" not in message
    assert "s3cret" not in message
    assert raised.value.__cause__ is None
    assert raised.value.__context__ is None or raised.value.__suppress_context__


async def test_a_transport_error_hides_the_query_string_sent_as_params() -> None:
    def refuse(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError(f"refused for {request.url}", request=request)

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(refuse)) as client:
        with pytest.raises(SourceError) as raised:
            await SourceClient(client).send("GET", URL, params={"key": "s3cret"})

    assert "s3cret" not in str(raised.value)
    assert f"{URL}?***" in str(raised.value)


def test_a_policy_must_allow_at_least_the_first_attempt() -> None:
    with pytest.raises(ValueError, match="negative"):
        RetryPolicy(waits=(-1.0,))
    with pytest.raises(ValueError, match="negative"):
        RetryPolicy(max_retry_after=-1)


class Clock:
    """`http`'s clock, stopped at 100 s until a wait moves it on."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.now = 100.0
        monkeypatch.setattr(http, "_now", lambda: self.now)
        monkeypatch.setattr(http, "_sleep", self.sleep)

    async def sleep(self, seconds: float) -> None:
        self.now += seconds


def timed(clock: Clock, *responses: httpx2.Response) -> tuple[httpx2.AsyncClient, list[float]]:
    """A client answering `responses` in turn; the list records when each request was sent."""
    sent: list[float] = []
    queue = list(responses)

    def handle(request: httpx2.Request) -> httpx2.Response:
        sent.append(clock.now)
        return queue.pop(0)

    return httpx2.AsyncClient(transport=httpx2.MockTransport(handle)), sent


async def test_a_pace_holds_a_request_until_the_period_has_room_for_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = Clock(monkeypatch)
    client, sent = timed(clock, *[status(200)] * 4)
    source = SourceClient(client, pace=RequestPace(2, period=60))
    async with client:
        for _ in range(4):
            await source.send("GET", URL)
            clock.now += 1

    assert sent == [100, 101, 160, 161]


async def test_a_pace_counts_every_attempt_and_every_client_sharing_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = Clock(monkeypatch)
    pace = RequestPace(2, period=60)
    client, sent = timed(clock, status(429, **{"Retry-After": "0"}), status(200), status(200))
    async with client:
        await SourceClient(client, pace=pace).send("GET", URL)
        await SourceClient(client, pace=pace).send("GET", URL)

    assert sent == [100, 100, 160]


async def test_concurrent_requests_each_wait_for_their_own_turn(
    monkeypatch: pytest.MonkeyPatch, backoff_waits: list[float]
) -> None:
    monkeypatch.setattr(http, "_now", lambda: 100.0)
    client, seen = replies(*[status(200)] * 3)
    source = SourceClient(client, pace=RequestPace(1, period=10))
    async with client:
        await asyncio.gather(*(source.send("GET", URL) for _ in range(3)))

    assert len(seen) == 3
    assert sorted(backoff_waits) == [10, 20]


@pytest.mark.parametrize(("requests", "period"), [(0, 60.0), (1, 0.0)])
def test_a_pace_allows_some_requests_in_some_time(requests: int, period: float) -> None:
    with pytest.raises(ValueError, match="pace"):
        RequestPace(requests, period=period)
