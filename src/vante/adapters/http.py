"""HTTP for native adapters: bounded retries on rate limits and server errors.

Every native adapter that calls an HTTP API sends its requests through one `SourceClient` per
run, so they all back off the same way (M5, "Rate limits"). A 429 or 5xx answer is retried
after each wait in `RetryPolicy.waits`, or after the time a `Retry-After` header asks for
instead. When the retries run out, or `Retry-After` asks for longer than
`RetryPolicy.max_retry_after`, `send` gives up with a `SourceError`. A persistent 429 is a
`RateLimitedError`, every other give-up a plain `SourceError`; either one turns into the
subject's outcome record:

    source = SourceClient(context.http)
    for subject in context.inputs:
        try:
            response = await source.send("GET", url, params={"q": subject.value}, timeout=30)
        except SourceError as error:
            yield error.outcome(subject.id)  # failed or rate_limited; other subjects go on
            continue
        if response.status_code == 404:  # any status `send` doesn't retry is the adapter's
            continue
        if not response.is_success:
            yield SubjectOutcomeRecord(subject=subject.id, status="failed")
            continue
        ...

A source's rate limit covers every request of the run, so once the client has given up on a
429, each later `send` raises `RateLimitedError` at once without sending: the remaining
subjects are reported rate limited without waiting out the limit again. Keep the outcome even if no
subject succeeded so the specialist can see the limit. vante adds no budget or quota of
its own (ADR-0030).

**Pacing.** A source that publishes its limit, such as GLEIF's 60 requests a minute, gets a
`RequestPace` shared by every run that calls it, usually a module constant, passed to each run's
client: `SourceClient(context.http, pace=PACE)`. The client then holds each attempt, retries
included, until the limit has room for it. That keeps to the source's own limit; it is not a
budget of vante's (ADR-0030).

**Timing.** Each retry waits `waits[i]`, or the `Retry-After` in its place, so the waits for
one request add up to at most `len(waits) * max(max(waits), max_retry_after)`, 90 s by
default, on top of the attempts themselves. The run's client times a request out only at the
manifest's timeout, which also ends the run and discards everything it found, so pass a
shorter `timeout=` to `send` for a slow source, and keep the manifest's timeout above what
all of a run's requests can take. A pace adds its own waits: `period` for every `requests`
requests the run sends, and more while other runs share it.

**Methods.** The retried statuses are retried whatever the method. For a request that is unsafe
to repeat, use `RetryPolicy(waits=())`. Retried bodies must be replayable, such as bytes
or JSON, because each attempt uses the same request arguments.

Errors name the URL without credentials (`redact_url`) and don't chain the httpx2 error,
whose text would show it in full.
"""

import asyncio
import time
from collections import deque
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

import httpx2

from vante.adapters.base import redact_url
from vante.schema import SubjectOutcomeRecord, SubjectStatus, VanteId

RETRIED_STATUSES = frozenset({429, *range(500, 600)})
"""Rate limited, or a server error that may go away: the statuses retried by default."""


@dataclass(frozen=True, kw_only=True)
class RetryPolicy:
    """How a `SourceClient` retries one request. The default suits most APIs; crt.sh, for one,
    retries 404 and timeouts too."""

    waits: tuple[float, ...] = (1.0, 4.0, 10.0)
    """Seconds to wait before each retry, one entry per retry: at most three by default."""
    max_retry_after: float = 30.0
    """The longest a `Retry-After` may ask the client to wait; a longer one gives up at once."""
    statuses: frozenset[int] = RETRIED_STATUSES
    """The response statuses that are retried."""
    timeouts: bool = False
    """Whether a timed-out request is sent again. Set it only for requests safe to repeat."""

    def __post_init__(self) -> None:
        if any(wait < 0 for wait in self.waits) or self.max_retry_after < 0:
            raise ValueError("a retry policy's waits must not be negative")


DEFAULT_RETRY = RetryPolicy()


class SourceError(Exception):
    """A request the source didn't answer usefully, even after retries."""

    status: SubjectStatus = "failed"
    """The subject outcome this give-up stands for."""

    def outcome(self, subject: VanteId) -> SubjectOutcomeRecord:
        """The outcome record reporting `subject` as failed or rate limited."""
        return SubjectOutcomeRecord(subject=subject, status=self.status)


class RateLimitedError(SourceError):
    """The source kept answering 429 Too Many Requests, or blocks vante for exceeding its limits."""

    status = "rate_limited"


async def _sleep(seconds: float) -> None:
    # The one place a client waits; tests replace it so retries go at once.
    await asyncio.sleep(seconds)


def _now() -> float:
    # The clock a pace reads; tests replace it along with `_sleep`.
    return time.monotonic()


class RequestPace:
    """A source's published rate limit: at most `requests` requests in any `period` seconds.

    Share one between every `SourceClient` that calls the source.
    """

    def __init__(self, requests: int, *, period: float) -> None:
        if requests < 1 or period <= 0:
            raise ValueError("a pace must allow at least one request in a positive period")
        self._requests = requests
        self._period = period
        self._sent: deque[float] = deque(maxlen=requests)
        """When each of the last `requests` requests was, or is due to be, sent."""

    async def wait(self) -> None:
        """Wait until one more request keeps to the limit; it counts as sent from then on."""
        now = _now()
        due = now
        if len(self._sent) == self._requests:
            due = max(now, self._sent[0] + self._period)
        # Taking the turn before waiting gives concurrent requests each a turn of their own.
        self._sent.append(due)
        if due > now:
            await _sleep(due - now)


class SourceClient:
    """One adapter run's requests to its source, over the run's client, retried by `policy`
    and held to the source's `pace`, if it has one.

    Create one per run. It remembers when the source rate-limited the run, and then refuses
    every later request.
    """

    def __init__(
        self,
        http: httpx2.AsyncClient,
        *,
        policy: RetryPolicy = DEFAULT_RETRY,
        pace: RequestPace | None = None,
    ) -> None:
        self._http = http
        self._policy = policy
        self._pace = pace
        self._limited: str | None = None

    @property
    def rate_limited(self) -> bool:
        """Whether the source rate-limited this run, so `send` no longer sends."""
        return self._limited is not None

    async def send(self, method: str, url: str, **request: Any) -> httpx2.Response:
        """Send one request, retrying as the policy says, and return the response.

        `request` takes `httpx2.AsyncClient.request`'s keyword arguments, such as `params`,
        `headers`, `json` or `timeout`. The response returned has a status the policy doesn't
        retry, which may still be an error such as 404: the adapter decides what it means.
        Raises `RateLimitedError` for a persistent 429, or at once after an earlier one, and
        `SourceError` for any other give-up: a persistent retried status, a timeout or a
        transport error.
        """
        if self._limited is not None:
            raise RateLimitedError(f"not sent, the source is still rate limited: {self._limited}")
        try:
            return await self._send(method, url, request)
        except RateLimitedError as error:
            self._limited = self._limited or str(error)
            raise

    async def _send(self, method: str, url: str, request: dict[str, Any]) -> httpx2.Response:
        policy = self._policy
        shown = redact_url(url)
        retries = 0
        while True:
            if self._pace is not None:
                await self._pace.wait()
            if self._limited is not None:  # a concurrent request gave up on the limit
                raise RateLimitedError(
                    f"not sent again, the source is rate limited: {self._limited}"
                )
            try:
                response = await self._http.request(method, url, **request)
            except httpx2.TimeoutException:
                if policy.timeouts and retries < len(policy.waits):
                    await _sleep(policy.waits[retries])
                    retries += 1
                    continue
                raise SourceError(
                    f"{method} {shown} timed out after {_attempts(retries)}"
                ) from None
            except httpx2.HTTPError as error:
                raise SourceError(f"{method} {shown} failed: {_redacted(error, url)}") from None
            code = response.status_code
            if code not in policy.statuses:
                return response
            error_type = RateLimitedError if code == 429 else SourceError
            if retries >= len(policy.waits):
                raise error_type(f"{method} {shown} answered {code} after {_attempts(retries)}")
            asked = _retry_after(response.headers)
            if asked is not None and asked > policy.max_retry_after:
                raise error_type(
                    f"{method} {shown} answered {code} with a Retry-After of {asked:g} s, "
                    f"longer than the {policy.max_retry_after:g} s vante waits"
                )
            await _sleep(policy.waits[retries] if asked is None else asked)
            retries += 1


def _attempts(retries: int) -> str:
    return "1 attempt" if retries == 0 else f"{retries + 1} attempts"


def _redacted(error: httpx2.HTTPError, url: str) -> str:
    """The error's text with the URL asked for, and the URL sent with its query, redacted."""
    urls = [url]
    with suppress(RuntimeError):  # an error raised without a request has no URL to add
        urls.append(str(error.request.url))
    text = str(error)
    for candidate in sorted(set(urls), key=len, reverse=True):
        text = text.replace(candidate, redact_url(candidate))
    return text


def _retry_after(headers: Mapping[str, str]) -> float | None:
    """The seconds a Retry-After header asks for, or `None` without a readable one.

    It is either a whole number of seconds or an HTTP date (RFC 9110, section 10.2.3); a date
    in the past asks for no wait.
    """
    value = headers.get("retry-after", "").strip()
    if value.isascii() and value.isdigit():
        return float(value)
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max((when - datetime.now(UTC)).total_seconds(), 0.0)
