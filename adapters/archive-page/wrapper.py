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

Stdlib-only, so it runs on the shared Python base as is; trafilatura runs as its own command.
Importing it has no side effects: host pytest imports it for the golden tests.
"""

import base64
import hashlib
import http.client
import ipaddress
import json
import math
import os
import re
import socket
import ssl
import subprocess
import sys
import time
import zlib
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import NamedTuple, TextIO, override
from urllib.parse import unquote, urlencode, urljoin, urlsplit

CONTRACT_VERSION = "1.2"
"""The adapter contract version this wrapper writes. vante takes any 1.x minor up to its own."""

NAME = "archive-page"
TRAFILATURA = "/opt/venv/bin/trafilatura"
USER_AGENT = "vante-archive-page (+https://github.com/jslaw42/vante)"

CDX_API = "https://web.archive.org/cdx/search/cdx"
WAYBACK = "https://web.archive.org/web/"
HTML_TYPES = ("text/html", "application/xhtml+xml")
"""The media types a capture may have: what trafilatura reads as a page."""

DEFAULT_TIMEOUT_SECONDS = 540.0
"""Default budget for the whole run, leaving headroom under the 600 s manifest timeout."""
REQUEST_TIMEOUT_SECONDS = 30.0
EXTRACT_TIMEOUT_SECONDS = 60.0
MAX_BODY_BYTES = 5 * 1024 * 1024
"""The most of a response, and of a decompressed capture, the wrapper reads."""
MAX_REDIRECTS = 5

MAX_ATTEMPTS = 4
"""Tries per request: the first and three retries."""
BACKOFF_SECONDS = (5.0, 10.0, 20.0)
"""Waits before each retry when the answer gives no usable `Retry-After`."""
MAX_RETRY_AFTER_SECONDS = 120.0
"""A longer `Retry-After` is a persistent limit: the wrapper stops instead of waiting."""
LIMIT_STATUSES = frozenset({429, *range(500, 600)})
"""Answers that ask the client to slow down. When they persist, the subject is rate limited."""

_PROXY_SCHEMES = frozenset({"http", "socks5h"})
_TIMESTAMP = re.compile(r"[0-9]{14}")
_CAPTURE_PATH = re.compile(r"/web/(?P<timestamp>[0-9]{14})id_/(?P<original>.+)", re.DOTALL)
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})

type Record = dict[str, object]


@dataclass(frozen=True)
class Response:
    """An HTTP response, its body cut off after `MAX_BODY_BYTES + 1` bytes."""

    status: int
    headers: Mapping[str, str] = field(default_factory=dict)
    """Header names in lowercase."""
    body: bytes = b""


type Fetch = Callable[[str, float], Response]
"""GETs a URL with a timeout (seconds). Raises `OSError` or `http.client.HTTPException`."""

type Sleep = Callable[[float], None]
type Clock = Callable[[], float]
"""Monotonic seconds."""

type Trafilatura = Callable[[Sequence[str], bytes, float], subprocess.CompletedProcess[bytes]]
"""Runs trafilatura with an argv, the page on stdin and a timeout, returning its output."""


class WrapperError(Exception):
    """The adapter run failed. `main()` reports it on stderr and exits non-zero."""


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
    version = env.get("ADAPTER_VERSION", "")
    if not version:
        raise WrapperError("ADAPTER_VERSION isn't set")
    subjects, timeout_seconds = _read_input(stdin)
    if fetch is None:
        replay = env.get("ADAPTER_REPLAY")
        if replay is not None:
            fetch, trafilatura = replay_tools(Path(replay))
        else:
            proxy = env.get("ADAPTER_PROXY", "")
            fetch = live_fetch(parse_proxy(proxy) if proxy else None)
    client = _Client(fetch, sleep, clock, deadline=clock() + timeout_seconds)
    reader = _Reader(client, trafilatura or _exec_trafilatura)
    files: dict[str, bytes] = {}
    records: list[Record] = []
    limited = False
    for number, (subject, url) in enumerate(subjects.items(), start=1):
        if limited:
            records.append(_outcome(subject, "rate_limited"))
            continue
        try:
            read = reader.read(subject, url)
        except _RateLimited as error:
            _note(f"{url}: the Internet Archive kept limiting requests ({error}); stopping")
            limited = True
            records.append(_outcome(subject, "rate_limited"))
            continue
        except _Failed as error:
            _note(f"{url}: {error}")
            records.append(_outcome(subject, "failed"))
            continue
        for artifact in read.artifacts:
            files[artifact.path] = artifact.content
            records.append(artifact.record())
        if read.capture is not None:
            records.append(_entity(f"u{number}", url, read.capture))
    try:
        for path, content in files.items():
            (artifacts / path).write_bytes(content)
    except OSError as error:
        raise WrapperError(f"could not write to /artifacts: {error}") from None
    header: Record = {
        "kind": "header",
        "contract_version": CONTRACT_VERSION,
        "adapter": {"name": NAME, "version": version},
    }
    for record in [header, *records]:
        stdout.write(json.dumps(record, separators=(",", ":")) + "\n")


def _read_input(stdin: TextIO) -> tuple[dict[str, str], float]:
    """The input URLs by vante ID, and the run's time budget."""
    try:
        data = json.load(stdin)
    except ValueError as error:
        raise WrapperError(f"stdin is not an AdapterInput: {error}") from None
    version = data.get("contract_version") if isinstance(data, dict) else None
    entities = data.get("inputs") if isinstance(data, dict) else None
    settings = data.get("settings", {}) if isinstance(data, dict) else None
    if (
        not isinstance(version, str)
        or not isinstance(entities, list)
        or not isinstance(settings, dict)
        or not all(_is_input_entity(entity) for entity in entities)
    ):
        raise WrapperError("stdin is not an AdapterInput")
    if version.partition(".")[0] != CONTRACT_VERSION.partition(".")[0]:
        raise WrapperError(
            f"contract version {version} isn't supported; this wrapper speaks {CONTRACT_VERSION}"
        )
    subjects: dict[str, str] = {}
    for entity in entities:
        if entity["type"] != "url":
            raise WrapperError(f"archive-page takes URLs, not {entity['type']}")
        subjects[entity["id"]] = entity["value"]
    return subjects, _parse_timeout(settings)


def _is_input_entity(entity: object) -> bool:
    return isinstance(entity, dict) and all(
        isinstance(entity.get(key), str) for key in ("id", "type", "value")
    )


def _parse_timeout(settings: Mapping[str, object]) -> float:
    if "timeout_seconds" not in settings:
        return DEFAULT_TIMEOUT_SECONDS
    raw = settings["timeout_seconds"]
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise WrapperError("settings.timeout_seconds must be a positive number")
    try:
        value = float(raw)
    except OverflowError:
        raise WrapperError("settings.timeout_seconds must be a positive number") from None
    if not math.isfinite(value) or value <= 0:
        raise WrapperError("settings.timeout_seconds must be a positive number")
    return value


# --- Reading one URL -------------------------------------------------------------------------


class _Failed(Exception):
    """This subject can't be read. The message says why; it never carries proxy credentials."""


class _RateLimited(Exception):
    """The Internet Archive kept limiting requests."""


@dataclass(frozen=True)
class _Artifact:
    path: str
    media_type: str
    content: bytes

    def record(self) -> Record:
        return {
            "kind": "artifact",
            "sha256": _sha256(self.content),
            "path": self.path,
            "media_type": self.media_type,
        }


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
            raise _Failed("invalid capture timestamp") from None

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
    artifacts: list[_Artifact]
    capture: _ReadCapture | None


class _Reader:
    def __init__(self, client: "_Client", trafilatura: Trafilatura) -> None:
        self._client = client
        self._trafilatura = trafilatura

    def read(self, subject: str, url: str) -> _Read:
        """The newest HTML capture of `url`, if any. Raises `_Failed` or `_RateLimited`."""
        if not _is_web_url(url):
            raise _Failed("not an http or https URL")
        answer = self._client.get(cdx_url(url))
        if answer.status != 200:
            raise _Failed(f"the CDX API answered HTTP {answer.status}")
        listing = _decode(answer, "the CDX API's answer")
        cdx = _Artifact(f"{subject}-cdx.json", "application/json", listing)
        capture = newest_capture(listing)
        if capture is None:
            _note(f"{url}: no capture with status 200 and an HTML type")
            return _Read([cdx], None)
        capture, media_type, page = self._fetch_capture(capture)
        artifacts = [cdx, _Artifact(f"{subject}-capture.{_suffix(media_type)}", media_type, page)]
        remaining = self._client.remaining()
        if remaining <= 0:
            raise _Failed("the run's time budget ran out")
        try:
            extracted = extract_text(
                page,
                timeout=min(EXTRACT_TIMEOUT_SECONDS, remaining),
                trafilatura=self._trafilatura,
            )
        except ExtractionError as error:
            raise _Failed(str(error)) from None
        if extracted is None:
            _note(f"{url}: trafilatura found no text in the capture")
            return _Read(artifacts, _ReadCapture(capture, None))
        artifacts.append(
            _Artifact(f"{subject}-trafilatura.json", "application/json", extracted.raw)
        )
        if extracted.text:
            text = _Artifact(f"{subject}-text.txt", "text/plain", extracted.text.encode())
            artifacts.append(text)
        return _Read(artifacts, _ReadCapture(capture, extracted.title))

    def _fetch_capture(self, capture: Capture) -> tuple[Capture, str, bytes]:
        """The capture's media type and decoded body, following the Wayback Machine's redirects
        to a nearby capture of the same page."""
        url = capture.raw_url
        for _ in range(MAX_REDIRECTS + 1):
            response = self._client.get(url)
            if response.status in _REDIRECT_STATUSES and "location" in response.headers:
                try:
                    url = urljoin(url, response.headers["location"])
                    target = _capture_at(url)
                except ValueError:
                    raise _Failed("invalid capture redirect") from None
                if target.original != capture.original:
                    raise _Failed("the capture redirected to a different page")
                capture = target
                continue
            if response.status != 200:
                raise _Failed(f"the capture answered HTTP {response.status}")
            media_type = _media_type(response.headers.get("content-type", ""))
            if media_type not in HTML_TYPES:
                raise _Failed(f"the capture is {media_type or 'untyped'}, not HTML")
            return capture, media_type, _decode(response, "the capture")
        raise _Failed(f"the capture redirected more than {MAX_REDIRECTS} times")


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

    Raises `_Failed` for an answer that isn't the CDX API's JSON.
    """
    try:
        rows = json.loads(body) if body.strip() else []
    except ValueError:
        raise _Failed("the CDX API's answer isn't JSON") from None
    if not isinstance(rows, list) or not all(isinstance(row, list) for row in rows):
        raise _Failed("the CDX API's answer isn't a list of rows")
    if not rows:
        return None
    fields, *matches = rows
    if not all(isinstance(key, str) for key in fields) or not {
        "timestamp",
        "original",
        "statuscode",
        "mimetype",
    }.issubset(fields):
        raise _Failed("missing or invalid CDX fields")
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
        raise _Failed("the capture redirected away from the Wayback Machine's raw captures")
    return Capture(match["timestamp"], match["original"])


def _is_web_url(url: str) -> bool:
    if any(char.isspace() or not char.isprintable() for char in url):
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return parts.scheme.lower() in {"http", "https"} and bool(parts.hostname)


def _media_type(content_type: str) -> str:
    return content_type.partition(";")[0].strip().lower()


def _suffix(media_type: str) -> str:
    return "xhtml" if media_type == "application/xhtml+xml" else "html"


def _decode(response: Response, what: str) -> bytes:
    """The body without its content encoding, at most `MAX_BODY_BYTES`. `what` names it."""
    if len(response.body) > MAX_BODY_BYTES:
        raise _Failed(f"{what} is larger than {MAX_BODY_BYTES} bytes")
    encoding = response.headers.get("content-encoding", "identity").strip().lower()
    if encoding in {"", "identity"}:
        return response.body
    if encoding in {"gzip", "x-gzip"}:
        wbits = 16 + zlib.MAX_WBITS
    elif encoding == "deflate":
        wbits = zlib.MAX_WBITS
    else:
        raise _Failed(f"{what} has an unsupported content encoding {encoding!r}")
    decompressor = zlib.decompressobj(wbits)
    try:
        page = decompressor.decompress(response.body, MAX_BODY_BYTES + 1)
    except zlib.error:
        raise _Failed(f"{what} isn't valid {encoding}") from None
    if len(page) > MAX_BODY_BYTES:
        raise _Failed(f"{what} is larger than {MAX_BODY_BYTES} bytes decompressed")
    return page


def _entity(ref: str, url: str, read: _ReadCapture) -> Record:
    attributes: dict[str, object] = {
        "archive_timestamp": read.capture.captured_at,
        "archive_url": read.capture.wayback_url,
    }
    if read.title is not None:
        attributes["archive_title"] = read.title
    return {"kind": "entity", "ref": ref, "type": "url", "value": url, "attributes": attributes}


def _outcome(subject: str, status: str) -> Record:
    return {"kind": "outcome", "subject": subject, "status": status}


def _sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


# --- Text extraction -------------------------------------------------------------------------
# fetch-page extracts text the same way; keep this part free of anything archive-specific.


@dataclass(frozen=True)
class ExtractedText:
    """What trafilatura takes from a page: its main text and, if it finds one, its title."""

    text: str
    title: str | None
    raw: bytes


class ExtractionError(Exception):
    """trafilatura failed on a page."""


def extract_text(page: bytes, *, timeout: float, trafilatura: Trafilatura) -> ExtractedText | None:
    """The main text and title of an HTML page, or `None` when trafilatura finds no text.

    trafilatura runs as its own command with the page on stdin, so it reads no file and fetches
    nothing, and detects the page's character set itself. `trafilatura` runs it, given the
    argv, the page and `timeout`. Raises `ExtractionError` when it fails or times out.
    """
    argv = [TRAFILATURA, "--output-format", "json", "--with-metadata"]
    try:
        result = trafilatura(argv, page, timeout)
    except subprocess.TimeoutExpired:
        raise ExtractionError(f"trafilatura took longer than {timeout:g}s") from None
    except OSError as error:
        raise ExtractionError(f"trafilatura didn't run: {error}") from None
    if result.returncode != 0:
        raise ExtractionError(f"trafilatura exited with status {result.returncode}")
    output = result.stdout.strip()
    if not output:
        return None
    try:
        data = json.loads(output)
    except ValueError:
        raise ExtractionError("trafilatura's output isn't JSON") from None
    text = data.get("text") if isinstance(data, dict) else None
    title = data.get("title") if isinstance(data, dict) else None
    if not isinstance(text, str):
        raise ExtractionError("trafilatura's output has no text")
    if not text.strip():
        return None
    if not isinstance(title, str) or not title.strip():
        title = None
    return ExtractedText(text=text, title=title, raw=result.stdout)


def _exec_trafilatura(
    argv: Sequence[str], page: bytes, timeout: float
) -> subprocess.CompletedProcess[bytes]:
    # trafilatura's stderr (warnings, "file size" notes) goes to the wrapper's stderr, which vante
    # keeps as an artifact; its stdout is the JSON the wrapper reads. It gets a minimal
    # environment: it fetches nothing, so it has no use for ADAPTER_PROXY. urllib3, which it
    # imports but doesn't use here, warns about its missing SOCKS support on every start.
    env = {
        "HOME": os.environ.get("HOME", "/tmp"),  # noqa: S108 - the container's own tmpfs
        "PYTHONWARNINGS": "ignore::Warning:urllib3.contrib.socks",
    }
    return subprocess.run(  # noqa: S603 - a fixed argv, the page goes on stdin
        argv, input=page, stdout=subprocess.PIPE, env=env, timeout=timeout, check=False
    )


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

        Raises `_RateLimited` when the last try was a 429 or 5xx, and `_Failed` when it was
        a network error, or when the run's time budget runs out.
        """
        problem: str | None = None
        limited = False
        for attempt in range(MAX_ATTEMPTS):
            remaining = self.remaining()
            if remaining <= 0:
                after = "" if problem is None else f" after {problem}"
                raise _Failed(f"the run's time budget ran out{after}")
            wait: float | None = None
            try:
                response = self._fetch(url, min(REQUEST_TIMEOUT_SECONDS, remaining))
            except (OSError, http.client.HTTPException) as error:
                problem, limited = _describe(error), False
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
        raise _Failed(problem or "no answer")


def retry_after(headers: Mapping[str, str]) -> float | None:
    """The wait `Retry-After` asks for, in seconds, or `None` without a usable one.

    An HTTP date counts from the answer's `Date`, so a skewed local clock doesn't matter.
    """
    value = headers.get("retry-after", "").strip()
    if not value:
        return None
    if value.isascii() and value.isdigit():
        return float(value)
    try:
        until = parsedate_to_datetime(value)
    except (TypeError, ValueError, OverflowError):
        return None
    try:
        now = parsedate_to_datetime(headers.get("date", ""))
    except (TypeError, ValueError, OverflowError):
        now = datetime.now(UTC)
    if until.tzinfo is None:
        until = until.replace(tzinfo=UTC)
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    return max(0.0, (until - now).total_seconds())


def _describe(error: BaseException) -> str:
    # Never the error's arguments: a proxy error could carry the proxy's address.
    if isinstance(error, TimeoutError):
        return "the request timed out"
    if isinstance(error, ProxyError):
        return str(error)
    if isinstance(error, ssl.SSLError):
        return "TLS failed"
    return f"network error ({type(error).__name__})"


class Proxy(NamedTuple):
    """`ADAPTER_PROXY`, parsed."""

    scheme: str
    host: str
    port: int
    username: str | None
    password: str | None


class ProxyError(OSError):
    """The proxy refused or broke the connection. The message never names the proxy."""


def parse_proxy(value: str) -> Proxy:
    """`ADAPTER_PROXY` as the wrapper uses it: an `http` or `socks5h` proxy.

    vante refuses `https` proxies for container adapters (ADR-0021), and `socks5` would resolve
    names locally. Errors never repeat the value, which may carry credentials.
    """
    if any(char.isspace() or not char.isprintable() for char in value):
        raise WrapperError("ADAPTER_PROXY is not a valid proxy URL")
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        raise WrapperError("ADAPTER_PROXY is not a valid proxy URL") from None
    scheme = parts.scheme.lower()
    if parts.hostname is None or parts.hostname == "":
        raise WrapperError("ADAPTER_PROXY is not a valid proxy URL")
    if scheme not in _PROXY_SCHEMES:
        raise WrapperError(f"ADAPTER_PROXY's scheme {scheme or '(none)'!r} isn't supported")
    return Proxy(
        scheme=scheme,
        host=parts.hostname,
        port=port if port is not None else (8080 if scheme == "http" else 1080),
        username=None if parts.username is None else unquote(parts.username),
        password=None if parts.password is None else unquote(parts.password),
    )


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
    # An HTTP proxy: CONNECT through it, then TLS to the host inside the tunnel.
    connection = http.client.HTTPSConnection(
        proxy.host, proxy.port, timeout=timeout, context=context
    )
    headers = {}
    if proxy.username is not None or proxy.password is not None:
        credentials = f"{proxy.username or ''}:{proxy.password or ''}".encode()
        headers["Proxy-Authorization"] = "Basic " + base64.b64encode(credentials).decode()
    connection.set_tunnel(host, port, headers=headers)
    return connection


class _SocksHTTPSConnection(http.client.HTTPSConnection):
    """HTTPS through a SOCKS5 proxy that resolves the host name itself (`socks5h`)."""

    def __init__(
        self, host: str, port: int, *, proxy: Proxy, timeout: float, context: ssl.SSLContext
    ) -> None:
        super().__init__(host, port, timeout=timeout, context=context)
        self._proxy = proxy
        self._tls = context

    @override
    def connect(self) -> None:
        sock = socket.create_connection((self._proxy.host, self._proxy.port), self.timeout)
        try:
            socks5_connect(sock, self.host, self.port, self._proxy.username, self._proxy.password)
            self.sock = self._tls.wrap_socket(sock, server_hostname=self.host)
        except BaseException:
            sock.close()
            raise


_SOCKS_REPLIES = {
    1: "general failure",
    2: "connection not allowed",
    3: "network unreachable",
    4: "host unreachable",
    5: "connection refused",
    6: "TTL expired",
    7: "command not supported",
    8: "address type not supported",
}


def socks5_connect(
    sock: socket.socket, host: str, port: int, username: str | None, password: str | None
) -> None:
    """Ask the SOCKS5 proxy on `sock` to connect to `host`:`port` by name (RFC 1928, 1929)."""
    auth = username is not None or password is not None
    sock.sendall(b"\x05\x02\x00\x02" if auth else b"\x05\x01\x00")
    version, method = _receive(sock, 2)
    if version != 5:
        raise ProxyError("the SOCKS proxy doesn't speak SOCKS5")
    if method == 2 and auth:
        user = (username or "").encode()
        secret = (password or "").encode()
        if len(user) > 255 or len(secret) > 255:
            raise ProxyError("the SOCKS proxy's credentials are too long")
        sock.sendall(b"\x01" + bytes([len(user)]) + user + bytes([len(secret)]) + secret)
        if _receive(sock, 2)[1] != 0:
            raise ProxyError("the SOCKS proxy refused the credentials")
    elif method != 0:
        raise ProxyError("the SOCKS proxy accepts none of the offered authentication methods")
    name = host.encode("idna")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        address = b"\x03" + bytes([len(name)]) + name
    else:
        packed = ipaddress.ip_address(host).packed
        address = (b"\x01" if len(packed) == 4 else b"\x04") + packed
    sock.sendall(b"\x05\x01\x00" + address + port.to_bytes(2, "big"))
    version, reply, _, kind = _receive(sock, 4)
    if version != 5:
        raise ProxyError("the SOCKS proxy doesn't speak SOCKS5")
    if reply != 0:
        raise ProxyError(f"the SOCKS proxy couldn't connect: {_SOCKS_REPLIES.get(reply, reply)}")
    if kind == 1:
        _receive(sock, 4 + 2)
    elif kind == 4:
        _receive(sock, 16 + 2)
    elif kind == 3:
        _receive(sock, _receive(sock, 1)[0] + 2)
    else:
        raise ProxyError("the SOCKS proxy sent an unknown address type")


def _receive(sock: socket.socket, size: int) -> bytes:
    data = b""
    while len(data) < size:
        chunk = sock.recv(size - len(data))
        if not chunk:
            raise ProxyError("the SOCKS proxy closed the connection")
        data += chunk
    return data


def replay_tools(path: Path) -> tuple[Fetch, Trafilatura]:
    """Replay HTTP exchanges and trafilatura stdout keyed by the decoded page digest.

    The file is JSON, `{"exchanges": [{"url", "status", "headers", "body"}]}`, where `body`
    names a file next to it holding the recorded body as it came over the wire. A URL recorded
    more than once gets its answers in order. A request with no recorded answer left fails
    the run, so a replay can't silently drift from what the wrapper asks.
    """
    try:
        recorded = json.loads(path.read_text())
        outputs = {
            digest: (path.parent / filename).read_bytes()
            for digest, filename in recorded["trafilatura"].items()
        }
        answers: dict[str, deque[Response]] = {}
        for exchange in recorded["exchanges"]:
            body = (path.parent / exchange["body"]).read_bytes() if exchange.get("body") else b""
            headers = {name.lower(): value for name, value in exchange.get("headers", {}).items()}
            response = Response(int(exchange["status"]), headers, body)
            answers.setdefault(exchange["url"], deque()).append(response)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        raise WrapperError(f"could not read ADAPTER_REPLAY {str(path)!r}: {error}") from None

    def fetch(url: str, timeout: float) -> Response:
        del timeout
        queue = answers.get(url)
        if queue is None or len(queue) == 0:
            raise WrapperError(f"ADAPTER_REPLAY has no recorded answer for {url}")
        return queue.popleft()

    def extract(
        argv: Sequence[str], page: bytes, timeout: float
    ) -> subprocess.CompletedProcess[bytes]:
        del timeout
        try:
            output = outputs[_sha256(page)]
        except KeyError:
            raise WrapperError("no recorded trafilatura output for this capture") from None
        return subprocess.CompletedProcess(argv, 0, stdout=output)

    return fetch, extract


def _note(message: str) -> None:
    print(f"archive-page adapter: {message}", file=sys.stderr)


def main() -> int:
    """The image's entrypoint: one run on the container's stdio and `/artifacts`."""
    try:
        run(sys.stdin, sys.stdout, env=os.environ, artifacts=Path("/artifacts"))
    except WrapperError as error:
        _note(str(error))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
