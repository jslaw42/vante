"""HTTP for native adapters: bounded retries on rate limits and server errors.

Every native adapter that calls an HTTP API sends its requests through `send`, so they all
back off the same way (M5, "Rate limits"). A 429 or 5xx answer is retried after each wait in
`RetryPolicy.waits`, or after the time a `Retry-After` header asks for instead. When the
retries run out, or `Retry-After` asks for longer than `RetryPolicy.max_retry_after`, `send`
gives up with a `SourceError`. A persistent 429 is a `RateLimitedError`, every other give-up
a plain `SourceError`; either one turns into the subject's outcome record:

    for subject in context.inputs:
        try:
            response = await send(context.http, "GET", url, params={"q": subject.value})
        except SourceError as error:
            yield error.outcome(subject.id)  # failed or rate_limited, other subjects go on
            continue
        if response.status_code == 404:  # any status `send` doesn't retry is the adapter's
            continue
        response.raise_for_status()
        ...

An adapter that can't go on without the source raises `AdapterRunError` from the
`SourceError` instead. Either way the run reports the limit rather than waiting it out:
vante adds no budget or quota of its own (ADR-0030). The worst case of the waits adds up to
`sum(waits) + max_retry_after` per request at most, so keep the manifest's timeout above
what an adapter's requests can wait.

Errors name the URL without credentials (`redact_url`) and don't chain the httpx error,
whose text would show it in full.
"""

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any, Literal

import httpx

from vante.adapters.base import redact_url
from vante.schema import SubjectOutcomeRecord, VanteId

RETRIED_STATUSES = frozenset({429, 500, 502, 503, 504})
"""Rate limited, or a server error that may go away: the statuses `send` retries by default."""


@dataclass(frozen=True, kw_only=True)
class RetryPolicy:
    """How `send` retries one request. The default suits most APIs; crt.sh, for one, retries
    404 and timeouts too."""

    waits: tuple[float, ...] = (1.0, 4.0, 10.0)
    """Seconds to wait before each retry, one entry per retry: at most three by default."""
    max_retry_after: float = 30.0
    """The longest a `Retry-After` may ask `send` to wait; a longer one gives up at once."""
    statuses: frozenset[int] = field(default=RETRIED_STATUSES)
    """The response statuses that are retried."""
    timeouts: bool = False
    """Whether a timed-out request is sent again. Set it only for requests safe to repeat."""

    def __post_init__(self) -> None:
        if any(wait < 0 for wait in self.waits) or self.max_retry_after < 0:
            raise ValueError("a retry policy's waits must not be negative")


DEFAULT_RETRY = RetryPolicy()


class SourceError(Exception):
    """A request the source didn't answer usefully, even after retries."""

    status: Literal["failed", "rate_limited"] = "failed"
    """The subject outcome this give-up stands for."""

    def outcome(self, subject: VanteId) -> SubjectOutcomeRecord:
        """The outcome record reporting `subject` as failed or rate limited."""
        return SubjectOutcomeRecord(subject=subject, status=self.status)


class RateLimitedError(SourceError):
    """The source kept answering 429 Too Many Requests."""

    status = "rate_limited"


async def _sleep(seconds: float) -> None:
    # The one place `send` waits; tests replace it so retries go at once.
    await asyncio.sleep(seconds)


async def send(
    http: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    policy: RetryPolicy = DEFAULT_RETRY,
    **request: Any,
) -> httpx.Response:
    """Send one request through `http`, retrying as `policy` says, and return the response.

    `request` takes `httpx.AsyncClient.request`'s keyword arguments, such as `params`,
    `headers` or `json`. The response returned has a status `policy` doesn't retry, which
    may still be an error such as 404: the adapter decides what it means. Raises
    `RateLimitedError` for a persistent 429 and `SourceError` for any other give-up: a
    persistent retried status, a timeout or a transport error.
    """
    shown = redact_url(url)
    retries = 0
    while True:
        try:
            response = await http.request(method, url, **request)
        except httpx.TimeoutException:
            if policy.timeouts and retries < len(policy.waits):
                await _sleep(policy.waits[retries])
                retries += 1
                continue
            raise SourceError(f"{method} {shown} timed out after {_attempts(retries)}") from None
        except httpx.HTTPError as error:
            reason = str(error).replace(url, shown)
            raise SourceError(f"{method} {shown} failed: {reason}") from None
        if response.status_code not in policy.statuses:
            return response
        code = response.status_code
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


def _retry_after(headers: Mapping[str, str]) -> float | None:
    """The seconds a Retry-After header asks for, or `None` without a readable one.

    It is either a number of seconds or an HTTP date (RFC 9110, section 10.2.3); a date in
    the past asks for no wait.
    """
    value = headers.get("retry-after")
    if value is None:
        return None
    try:
        return max(float(value), 0.0)
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max((when - datetime.now(UTC)).total_seconds(), 0.0)
