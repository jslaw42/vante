"""The archive-page adapter's wrapper: the newest Internet Archive capture of a URL (ADR-0020).

The image runs `main()`, which reads an `AdapterInput` of URLs on stdin and handles them one
after another, one request at a time. For each URL it asks the Wayback Machine's CDX API for the
newest capture with status 200 and an HTML type, fetches that capture raw (the `id_` form, without
the Wayback Machine's rewriting) and extracts the page's text with trafilatura. It writes contract
records on stdout: the header, then per URL the CDX response as an artifact and, when there is a
capture, the capture and its extracted text as artifacts and the input URL as a URL entity with
the capture's timestamp, Wayback URL and title as attributes.

Reading an archive touches nothing the subject owns, so the adapter is passive (ADR-0033).

A URL that can't be read gets a `failed` subject outcome and the others go on. A 429 or 5xx is
the Internet Archive asking to slow down: the wrapper waits as `Retry-After` says, or backs off,
a bounded number of times, and when the limit persists it reports the URL and every URL after it
as `rate_limited` without asking again. Network errors are retried the same way
and end in `failed`.

Stdlib-only, with the code all wrappers share in `adapters.shared` (ADR-0040), so it runs on the
shared Python base as is; trafilatura runs as its own command. Importing it has no side effects:
host pytest imports it for the golden tests.
"""

import http.client
import json
import os
import re
import ssl
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TextIO, override
from urllib.parse import urlencode, urljoin, urlsplit

from adapters.shared.contract import (
    ARTIFACTS,
    Artifact,
    Record,
    SubjectFailed,
    WrapperError,
    adapter_version,
    note,
    outcome,
    parse_timeout,
    read_input,
    run_main,
    write_artifacts,
    write_records,
)
from adapters.shared.proxy import (
    Proxy,
    parse_proxy,
    socks_connection,
    tunnel_connection,
)
from adapters.shared.responses import (
    LIMIT_STATUSES,
    MAX_BODY_BYTES,
    MAX_REDIRECTS,
    REDIRECT_STATUSES,
    Replay,
    Response,
    decode,
    describe,
    media_type_of,
    retry_after,
)
from adapters.shared.trafilatura import (
    EXTRACT_TIMEOUT_SECONDS,
    ExtractionError,
    Trafilatura,
    exec_trafilatura,
    extract_text,
)

CONTRACT_VERSION = "1.2"
"""The adapter contract version this wrapper writes. vante takes any 1.x minor up to its own."""

NAME = "archive-page"
USER_AGENT = "vante-archive-page (+https://github.com/jslaw42/vante)"

CDX_API = "https://web.archive.org/cdx/search/cdx"
WAYBACK = "https://web.archive.org/web/"
HTML_TYPES = ("text/html", "application/xhtml+xml")
"""The media types a capture may have: what trafilatura reads as a page."""

DEFAULT_TIMEOUT_SECONDS = 540.0
"""Default budget for the whole run, leaving headroom under the 600 s manifest timeout."""
REQUEST_TIMEOUT_SECONDS = 30.0
MAX_ATTEMPTS = 4
"""Tries per request: the first and three retries."""
BACKOFF_SECONDS = (5.0, 10.0, 20.0)
"""Waits before each retry when the answer gives no usable `Retry-After`."""
MAX_RETRY_AFTER_SECONDS = 120.0
"""A longer `Retry-After` is a persistent limit: the wrapper stops instead of waiting."""

_TIMESTAMP = re.compile(r"[0-9]{14}")
_CAPTURE_PATH = re.compile(r"/web/(?P<timestamp>[0-9]{14})id_/(?P<original>.+)", re.DOTALL)

type Fetch = Callable[[str, float], Response]
"""GETs a URL with a timeout (seconds). Raises `OSError` or `http.client.HTTPException`."""

type Sleep = Callable[[float], None]
type Clock = Callable[[], float]
"""Monotonic seconds."""


def run(
    stdin: TextIO,
    stdout: TextIO,
    *,
    env: Mapping[str, str],
    artifacts: Path,
    fetch: Fetch | None = None,
    trafilatura: Trafilatura | None = None,
    sleep: Sleep = time.sleep,
    clock: Clock = time.monotonic,
) -> None:
    """One adapter run: read an `AdapterInput` from `stdin` and write JSONL to `stdout`.

    The CDX responses, captures and extracted texts go to `artifacts` (the container's
    `/artifacts` run directory). From `env` it takes `ADAPTER_VERSION` for the header and, when
    set, `ADAPTER_PROXY`, the proxy every request must use, and `ADAPTER_REPLAY`, a file of
    recorded HTTP exchanges to answer requests from instead of the network (for the image's
    smoke test). `fetch`, `trafilatura`, `sleep` and `clock` replace the real ones in tests.

    Raises `WrapperError`, having written no records, when the run can't be done.
    """
    version = adapter_version(env)
    given = read_input(stdin, CONTRACT_VERSION)
    given.require_type("url", f"{NAME} takes URLs")
    subjects = {entity.id: entity.value for entity in given.entities}
    timeout_seconds = parse_timeout(given.settings, DEFAULT_TIMEOUT_SECONDS)
    if fetch is None:
        replay = env.get("ADAPTER_REPLAY")
        if replay is not None:
            recorded = Replay.read(Path(replay))
            trafilatura = recorded.trafilatura

            def fetch(url: str, timeout: float) -> Response:
                del timeout
                return recorded.answer(url)

        else:
            proxy = env.get("ADAPTER_PROXY", "")
            fetch = live_fetch(parse_proxy(proxy) if proxy else None)
    client = _Client(fetch, sleep, clock, deadline=clock() + timeout_seconds)
    reader = _Reader(client, trafilatura or exec_trafilatura)
    files: list[Artifact] = []
    records: list[Record] = []
    limited = False
    for number, (subject, url) in enumerate(subjects.items(), start=1):
        if limited:
            records.append(outcome(subject, "rate_limited"))
            continue
        try:
            read = reader.read(subject, url)
        except _RateLimited as error:
            _note(f"{url}: the Internet Archive kept limiting requests ({error}); stopping")
            limited = True
            records.append(outcome(subject, "rate_limited"))
            continue
        except SubjectFailed as error:
            _note(f"{url}: {error}")
            records.append(outcome(subject, "failed"))
            continue
        files.extend(read.artifacts)
        records.extend(artifact.record() for artifact in read.artifacts)
        if read.capture is not None:
            records.append(_entity(f"u{number}", url, read.capture))
    write_artifacts(artifacts, files)
    write_records(stdout, records, name=NAME, version=version, contract_version=CONTRACT_VERSION)


# --- Reading one URL -------------------------------------------------------------------------


class _RateLimited(Exception):
    """The Internet Archive kept limiting requests."""


@dataclass(frozen=True)
class Capture:
    """One capture as the CDX API lists it."""

    timestamp: str
    """14 digits, `YYYYMMDDhhmmss` in UTC."""
    original: str
    """The URL the Internet Archive captured."""

    def __post_init__(self) -> None:
        try:
            datetime.strptime(self.timestamp, "%Y%m%d%H%M%S")
        except ValueError:
            raise SubjectFailed("invalid capture timestamp") from None

    @property
    def raw_url(self) -> str:
        """The capture as it was recorded, without the Wayback Machine's rewriting."""
        return f"{WAYBACK}{self.timestamp}id_/{self.original}"

    @property
    def wayback_url(self) -> str:
        """The capture as a person views it in the Wayback Machine."""
        return f"{WAYBACK}{self.timestamp}/{self.original}"

    @property
    def captured_at(self) -> str:
        """The capture's time in ISO 8601."""
        moment = datetime.strptime(self.timestamp, "%Y%m%d%H%M%S").replace(tzinfo=UTC)
        return moment.isoformat().replace("+00:00", "Z")


@dataclass(frozen=True)
class _ReadCapture:
    capture: Capture
    title: str | None


@dataclass(frozen=True)
class _Read:
    artifacts: list[Artifact]
    capture: _ReadCapture | None


class _Reader:
    def __init__(self, client: "_Client", trafilatura: Trafilatura) -> None:
        self._client = client
        self._trafilatura = trafilatura

    def read(self, subject: str, url: str) -> _Read:
        """The newest HTML capture of `url`, if any. Raises `SubjectFailed` or `_RateLimited`."""
        if not _is_web_url(url):
            raise SubjectFailed("not an http or https URL")
        answer = self._client.get(cdx_url(url))
        if answer.status != 200:
            raise SubjectFailed(f"the CDX API answered HTTP {answer.status}")
        listing = decode(answer, "the CDX API's answer")
        cdx = Artifact(f"{subject}-cdx.json", "application/json", listing)
        capture = newest_capture(listing)
        if capture is None:
            _note(f"{url}: no capture with status 200 and an HTML type")
            return _Read([cdx], None)
        capture, media_type, page = self._fetch_capture(capture)
        artifacts = [cdx, Artifact(f"{subject}-capture.{_suffix(media_type)}", media_type, page)]
        remaining = self._client.remaining()
        if remaining <= 0:
            raise SubjectFailed("the run's time budget ran out")
        try:
            extracted = extract_text(
                page,
                timeout=min(EXTRACT_TIMEOUT_SECONDS, remaining),
                trafilatura=self._trafilatura,
            )
        except ExtractionError as error:
            raise SubjectFailed(str(error)) from None
        if extracted is None:
            _note(f"{url}: trafilatura found no text in the capture")
            return _Read(artifacts, _ReadCapture(capture, None))
        artifacts.append(Artifact(f"{subject}-trafilatura.json", "application/json", extracted.raw))
        if extracted.text:
            text = Artifact(f"{subject}-text.txt", "text/plain", extracted.text.encode())
            artifacts.append(text)
        return _Read(artifacts, _ReadCapture(capture, extracted.title))

    def _fetch_capture(self, capture: Capture) -> tuple[Capture, str, bytes]:
        """The capture's media type and decoded body, following the Wayback Machine's redirects
        to a nearby capture of the same page."""
        url = capture.raw_url
        for _ in range(MAX_REDIRECTS + 1):
            response = self._client.get(url)
            if response.status in REDIRECT_STATUSES and "location" in response.headers:
                try:
                    url = urljoin(url, response.headers["location"])
                    target = _capture_at(url)
                except ValueError:
                    raise SubjectFailed("invalid capture redirect") from None
                if target.original != capture.original:
                    raise SubjectFailed("the capture redirected to a different page")
                capture = target
                continue
            if response.status != 200:
                raise SubjectFailed(f"the capture answered HTTP {response.status}")
            media_type = media_type_of(response.headers.get("content-type", ""))
            if media_type not in HTML_TYPES:
                raise SubjectFailed(f"the capture is {media_type or 'untyped'}, not HTML")
            return capture, media_type, decode(response, "the capture")
        raise SubjectFailed(f"the capture redirected more than {MAX_REDIRECTS} times")


def cdx_url(url: str) -> str:
    """The CDX API query for the newest capture of `url` with status 200 and an HTML type."""
    types = "|".join(re.escape(media_type) for media_type in HTML_TYPES)
    query = urlencode(
        [
            ("url", url),
            ("output", "json"),
            ("fl", "timestamp,original,mimetype,statuscode,digest,length"),
            ("filter", "statuscode:200"),
            ("filter", f"mimetype:({types})"),
            # A negative limit returns the last, that is newest, matches.
            ("limit", "-1"),
        ]
    )
    return f"{CDX_API}?{query}"


def newest_capture(body: bytes) -> Capture | None:
    """The newest capture in a CDX API JSON answer, or `None` if it lists none.

    Raises `SubjectFailed` for an answer that isn't the CDX API's JSON.
    """
    try:
        rows = json.loads(body) if body.strip() else []
    except ValueError:
        raise SubjectFailed("the CDX API's answer isn't JSON") from None
    if not isinstance(rows, list) or not all(isinstance(row, list) for row in rows):
        raise SubjectFailed("the CDX API's answer isn't a list of rows")
    if not rows:
        return None
    fields, *matches = rows
    if not all(isinstance(key, str) for key in fields) or not {
        "timestamp",
        "original",
        "statuscode",
        "mimetype",
    }.issubset(fields):
        raise SubjectFailed("missing or invalid CDX fields")
    captures = []
    for row in matches:
        values = dict(zip(fields, row, strict=False))
        timestamp, original = values.get("timestamp"), values.get("original")
        # The query filters already; this guards against a server that ignores them.
        if (
            isinstance(timestamp, str)
            and _TIMESTAMP.fullmatch(timestamp)
            and isinstance(original, str)
            and _is_web_url(original)
            and values.get("statuscode") == "200"
            and values.get("mimetype") in HTML_TYPES
        ):
            captures.append(Capture(timestamp, original))
    return max(captures, key=lambda capture: capture.timestamp, default=None)


def _capture_at(url: str) -> Capture:
    """The capture a Wayback Machine redirect points to, which must stay a raw capture."""
    parts = urlsplit(url)
    match = _CAPTURE_PATH.fullmatch(parts.path + (f"?{parts.query}" if parts.query else ""))
    if f"{parts.scheme}://{parts.netloc}/web/" != WAYBACK or match is None:
        raise SubjectFailed("the capture redirected away from the Wayback Machine's raw captures")
    return Capture(match["timestamp"], match["original"])


def _is_web_url(url: str) -> bool:
    if any(char.isspace() or not char.isprintable() for char in url):
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return parts.scheme.lower() in {"http", "https"} and bool(parts.hostname)


def _suffix(media_type: str) -> str:
    return "xhtml" if media_type == "application/xhtml+xml" else "html"


def _entity(ref: str, url: str, read: _ReadCapture) -> Record:
    attributes: dict[str, object] = {
        "archive_timestamp": read.capture.captured_at,
        "archive_url": read.capture.wayback_url,
    }
    if read.title is not None:
        attributes["archive_title"] = read.title
    return {"kind": "entity", "ref": ref, "type": "url", "value": url, "attributes": attributes}


# --- HTTP ------------------------------------------------------------------------------------


class _Client:
    """GETs one URL at a time, retrying limits, 5xx answers and network errors with backoff."""

    def __init__(self, fetch: Fetch, sleep: Sleep, clock: Clock, *, deadline: float) -> None:
        self._fetch = fetch
        self._sleep = sleep
        self._clock = clock
        self._deadline = deadline

    def remaining(self) -> float:
        return self._deadline - self._clock()

    def get(self, url: str) -> Response:
        """The first answer that isn't a limit, a 5xx or a network error.

        Raises `_RateLimited` when the last try was a 429 or 5xx, and `SubjectFailed` when it was
        a network error, or when the run's time budget runs out.
        """
        problem: str | None = None
        limited = False
        for attempt in range(MAX_ATTEMPTS):
            remaining = self.remaining()
            if remaining <= 0:
                after = "" if problem is None else f" after {problem}"
                raise SubjectFailed(f"the run's time budget ran out{after}")
            wait: float | None = None
            try:
                response = self._fetch(url, min(REQUEST_TIMEOUT_SECONDS, remaining))
            except (OSError, http.client.HTTPException) as error:
                problem, limited = describe(error), False
            else:
                if response.status not in LIMIT_STATUSES:
                    return response
                problem = f"HTTP {response.status}"
                limited = True
                wait = retry_after(response.headers)
            if attempt + 1 == MAX_ATTEMPTS:
                break
            delay = BACKOFF_SECONDS[attempt] if wait is None else wait
            if delay > MAX_RETRY_AFTER_SECONDS or delay >= self.remaining():
                break
            _note(f"{problem} from {urlsplit(url).hostname}; retrying in {delay:g}s")
            self._sleep(delay)
        if limited:
            raise _RateLimited(problem)
        raise SubjectFailed(problem or "no answer")


def live_fetch(proxy: Proxy | None) -> Fetch:
    """A `Fetch` over the network, through `proxy` when given. HTTPS only."""

    def fetch(url: str, timeout: float) -> Response:
        parts = urlsplit(url)
        if parts.scheme != "https" or parts.hostname is None or parts.hostname == "":
            raise WrapperError(f"refusing to fetch a non-HTTPS URL: {url}")
        connection = _connection(parts.hostname, parts.port or 443, proxy, timeout)
        target = parts.path or "/"
        if parts.query:
            target += f"?{parts.query}"
        try:
            connection.request(
                "GET",
                target,
                headers={
                    "User-Agent": USER_AGENT,
                    "Accept-Encoding": "gzip",
                    "Connection": "close",
                },
            )
            response = connection.getresponse()
            body = response.read(MAX_BODY_BYTES + 1)
            headers = {name.lower(): value for name, value in response.getheaders()}
            return Response(response.status, headers, body)
        finally:
            connection.close()

    return fetch


def _connection(
    host: str, port: int, proxy: Proxy | None, timeout: float
) -> http.client.HTTPSConnection:
    context = ssl.create_default_context()
    if proxy is None:
        return http.client.HTTPSConnection(host, port, timeout=timeout, context=context)
    if proxy.scheme == "socks5h":
        return _SocksHTTPSConnection(host, port, proxy=proxy, timeout=timeout, context=context)
    return tunnel_connection(proxy, host, port, timeout=timeout, tls=context)


class _SocksHTTPSConnection(http.client.HTTPSConnection):
    """HTTPS through a SOCKS5 proxy that resolves the host name itself (`socks5h`)."""

    def __init__(
        self, host: str, port: int, *, proxy: Proxy, timeout: float, context: ssl.SSLContext
    ) -> None:
        super().__init__(host, port, timeout=timeout, context=context)
        self._proxy = proxy
        self._open_timeout = timeout
        self._tls = context

    @override
    def connect(self) -> None:
        sock = socks_connection(self._proxy, self.host, self.port, self._open_timeout)
        try:
            self.sock = self._tls.wrap_socket(sock, server_hostname=self.host)
        except BaseException:
            sock.close()
            raise


def _note(message: str) -> None:
    note(NAME, message)


def main() -> int:
    """The image's entrypoint: one run on the container's stdio and `/artifacts`."""
    return run_main(NAME, lambda: run(sys.stdin, sys.stdout, env=os.environ, artifacts=ARTIFACTS))


if __name__ == "__main__":
    sys.exit(main())
