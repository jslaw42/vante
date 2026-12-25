"""Reading one URL: its redirects and retries, and the artifacts of what came back."""

import http.client
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal
from urllib.parse import urldefrag, urljoin, urlsplit

from adapters.shared.budget import Budget
from adapters.shared.contract import Artifact, Record, SubjectFailed
from adapters.shared.extraction import (
    EXTRACT_TIMEOUT_SECONDS,
    ExtractionError,
    Trafilatura,
    extract_text,
)
from adapters.shared.responses import (
    LIMIT_STATUSES,
    MAX_BODY_BYTES,
    MAX_REDIRECTS,
    REDIRECT_STATUSES,
    Response,
    decode,
    describe,
    media_type_of,
    retry_after,
)
from fetch_page import note
from fetch_page.destination import Guard, Refused, url_host
from fetch_page.network import Fetch, Request
from fetch_page.page import HTML_TYPES, PAGE_TYPES, Page, charset_of, is_too_long

FETCH_TIMEOUT_SECONDS = 30.0
"""The most one fetch may take by the wall clock, every lookup, redirect and the whole body
included. A rate-limited fetch that is retried gets the time again for each attempt."""
MAX_ATTEMPTS = 3
"""Fetches per URL while the answer is a limit: the first and two retries."""
BACKOFF_SECONDS = (5.0, 15.0)
"""Waits before each retry when the answer gives no usable `Retry-After`."""
MAX_RETRY_AFTER_SECONDS = 60.0
"""A longer `Retry-After` is a persistent limit: the wrapper stops instead of waiting."""


class Limited(Exception):
    """The page's server kept limiting requests."""

    def __init__(self, problem: str, host: str) -> None:
        super().__init__(problem)
        self.host = host


@dataclass(frozen=True)
class Read:
    artifacts: list[Artifact]
    page: Page | None = None
    outcome: Literal["failed", "rate_limited"] | None = None
    limited_host: str | None = None


@dataclass
class Exchange:
    """What one fetch sent and got, every hop, kept as the subject's exchange artifact."""

    url: str
    request_headers: Mapping[str, str]
    hops: list[Record] = field(default_factory=list)
    refused: str | None = None

    def artifact(self, subject: str) -> Artifact:
        data: Record = {
            "url": self.url,
            "request_headers": dict(self.request_headers),
            "hops": self.hops,
        }
        if self.refused is not None:
            data["refused"] = self.refused
        content = (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode()
        return Artifact(f"{subject}-exchange.json", "application/json", content)


class Reader:
    def __init__(
        self,
        fetch: Fetch,
        guard: Guard,
        trafilatura: Trafilatura,
        *,
        user_agent: str,
        budget: Budget,
    ) -> None:
        self._fetch = fetch
        self._guard = guard
        self._trafilatura = trafilatura
        self._budget = budget
        # No Cookie header, ever: the wrapper keeps no cookies between hops or pages.
        self._headers = {
            "User-Agent": user_agent,
            "Accept": "text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.1",
            "Accept-Encoding": "gzip",
            "Connection": "close",
        }

    def read(self, subject: str, url: str) -> Read:
        """The page at `url` with its exchange and text, or the subject's outcome."""
        exchange = Exchange(url, self._headers)
        try:
            final_url, response = self._fetch_retrying(url, exchange)
            artifacts, page = self._keep(subject, final_url, response)
        except Limited as error:
            note(f"{url}: {error.host} kept limiting requests ({error}); giving up")
            return Read(
                [exchange.artifact(subject)], outcome="rate_limited", limited_host=error.host
            )
        except Refused as error:
            exchange.refused = str(error)
            note(f"{url}: refused: {error}")
            return Read([exchange.artifact(subject)], outcome="failed")
        except SubjectFailed as error:
            note(f"{url}: {error}")
            kept = [exchange.artifact(subject)] if exchange.hops else []
            return Read(kept, outcome="failed")
        return Read([exchange.artifact(subject), *artifacts], page)

    def _fetch_retrying(self, url: str, exchange: Exchange) -> tuple[str, Response]:
        """The final URL and answer, once it isn't a limit. Raises `Limited` when it stays one."""
        for attempt in range(MAX_ATTEMPTS):
            final_url, response = self._follow(url, exchange)
            if response.status not in LIMIT_STATUSES:
                return final_url, response
            problem = f"HTTP {response.status}"
            host = url_host(final_url) or final_url
            if attempt + 1 == MAX_ATTEMPTS:
                raise Limited(problem, host)
            wait = retry_after(response.headers)
            delay = BACKOFF_SECONDS[attempt] if wait is None else wait
            if delay > MAX_RETRY_AFTER_SECONDS or delay >= self._budget.remaining():
                raise Limited(problem, host)
            note(f"{problem} from {host}; retrying in {delay:g}s")
            self._budget.sleep(delay)
        raise AssertionError("unreachable")  # pragma: no cover

    def _follow(self, url: str, exchange: Exchange) -> tuple[str, Response]:
        """The first answer that isn't a redirect, and its URL, checking every hop first."""
        fetch_budget = self._budget.at_most(FETCH_TIMEOUT_SECONDS)
        current = url
        for hop in range(MAX_REDIRECTS + 1):
            addresses = self._guard.check(current)
            remaining = fetch_budget.remaining()
            if remaining <= 0:
                if self._budget.remaining() <= 0:
                    raise SubjectFailed("the run's time budget ran out")
                raise SubjectFailed(f"the fetch took longer than {FETCH_TIMEOUT_SECONDS:g}s")
            try:
                response = self._fetch(Request(current, self._headers, addresses, remaining))
            except (OSError, http.client.HTTPException, ValueError) as error:
                raise SubjectFailed(describe(error)) from None
            exchange.hops.append(
                {"url": current, "status": response.status, "headers": dict(response.headers)}
            )
            if response.status not in REDIRECT_STATUSES:
                return current, response
            location = response.headers.get("location", "").strip()
            if not location:
                raise SubjectFailed(f"HTTP {response.status} without a Location")
            if hop == MAX_REDIRECTS:
                raise SubjectFailed(f"more than {MAX_REDIRECTS} redirects")
            current = _redirect_target(current, location)
        raise AssertionError("unreachable")  # pragma: no cover

    def _keep(
        self, subject: str, final_url: str, response: Response
    ) -> tuple[list[Artifact], Page]:
        """The page's artifacts and what the URL entity records about it."""
        content_type = response.headers.get("content-type", "")
        media_type = media_type_of(content_type)
        if media_type not in PAGE_TYPES:
            raise SubjectFailed(
                f"the page is {media_type or 'untyped'}, not HTML, XHTML or plain text"
            )
        if is_too_long(response.headers):
            raise SubjectFailed(f"the page is larger than {MAX_BODY_BYTES} bytes")
        body = decode(response, "the page")
        name = f"{subject}-page.{PAGE_TYPES[media_type]}"
        if media_type not in HTML_TYPES:
            # A plain-text page is its own text. Kept as text/plain only when it is UTF-8, so
            # every text/plain artifact is text an agent can read (ADR-0034).
            try:
                text = body.decode(charset_of(content_type), errors="replace").encode()
            except (UnicodeError, LookupError):
                # A codec that decodes no text, such as `idna`, `undefined` or `base64`.
                text = body.decode("utf-8", errors="replace").encode()
            if text == body:
                return [Artifact(name, "text/plain", body)], Page(
                    final_url, response.status, media_type, None
                )
            artifacts = [
                Artifact(name, "application/octet-stream", body),
                Artifact(f"{subject}-text.txt", "text/plain", text),
            ]
            return artifacts, Page(final_url, response.status, media_type, None)
        artifacts = [Artifact(name, media_type, body)]
        remaining = self._budget.remaining()
        if remaining <= 0:
            raise SubjectFailed("the run's time budget ran out")
        try:
            extracted = extract_text(
                body,
                timeout=min(EXTRACT_TIMEOUT_SECONDS, remaining),
                trafilatura=self._trafilatura,
            )
        except ExtractionError as error:
            raise SubjectFailed(str(error)) from None
        if extracted is None:
            note(f"{final_url}: trafilatura found no text in the page")
            return artifacts, Page(final_url, response.status, media_type, None)
        artifacts.append(Artifact(f"{subject}-trafilatura.json", "application/json", extracted.raw))
        artifacts.append(Artifact(f"{subject}-text.txt", "text/plain", extracted.text.encode()))
        return artifacts, Page(final_url, response.status, media_type, extracted.title)


def _redirect_target(current: str, location: str) -> str:
    """Where a redirect points, without a fragment. Non-ASCII bytes are percent-encoded as a
    browser does; http.client hands header values over decoded as Latin-1."""
    try:
        raw = location.encode("latin-1")
    except UnicodeEncodeError:
        raise SubjectFailed("the redirect's Location isn't a valid URL") from None
    if any(byte <= 0x20 or byte == 0x7F for byte in raw):
        raise SubjectFailed("the redirect's Location isn't a valid URL")
    escaped = "".join(chr(byte) if byte < 0x80 else f"%{byte:02X}" for byte in raw)
    try:
        target = urldefrag(urljoin(current, escaped)).url
        urlsplit(target).port  # noqa: B018 - parses the port, raising for a bad one
    except ValueError:
        raise SubjectFailed("the redirect's Location isn't a valid URL") from None
    return target
