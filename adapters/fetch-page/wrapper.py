"""The fetch-page adapter's wrapper: one web page per URL, fetched without JavaScript (ADR-0020).

The image runs `main()`, which reads an `AdapterInput` of URLs on stdin and fetches them one
after another. Each fetch follows at most `MAX_REDIRECTS` redirects, takes at most
`FETCH_TIMEOUT_SECONDS` and reads at most `MAX_BODY_BYTES`, and only an HTML, XHTML or plain-text
page is kept. HTML and XHTML go through trafilatura for their main text and title; a plain-text
page is its own text. The wrapper writes contract records on stdout: the header, then per URL the
exchange (every hop's URL, status and headers, and the request headers, User-Agent included),
the page and its extracted text as artifacts, and the final URL as a URL entity with the status,
content type, title and User-Agent as attributes. When the page was reached through a redirect,
the input URL gets the final URL as an attribute too.

Every hop passes a **destination check** before anything is sent:

- Only `http` and `https`.
- Under `direct`, the wrapper resolves the host itself, refuses it when any address is loopback,
  private, link-local, multicast or otherwise not global, and connects only to the addresses it
  checked, so a second lookup can't answer differently.
- Behind a proxy, which resolves names itself, it refuses such IP literals and `localhost`.
- A passive run receives the project's subject hosts (contract 1.2) and refuses any hop to one,
  reporting it (ADR-0033). The page was classified passive because its host isn't one.

A refused or failed fetch keeps its exchange as an artifact and gets a `failed` subject outcome;
the other URLs go on. A 429 or 5xx is retried after `Retry-After` or a backoff a bounded number
of times; when it persists the URL is `rate_limited`, and so is every later URL on that host,
without asking again. The wrapper sends no cookies and keeps none, and doesn't read `robots.txt`:
each fetch is one page the analyst approved, not a crawl.

Stdlib-only, with the shared wrapper code from `adapters.shared` (ADR-0040), so it runs on the
shared Python base as is; trafilatura runs as its own command. Importing it has no side effects:
host pytest imports it for the golden tests.
"""

import codecs
import contextlib
import http.client
import ipaddress
import json
import os
import re
import socket
import ssl
import sys
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, TextIO, override
from urllib.parse import SplitResult, urldefrag, urljoin, urlsplit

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
from adapters.shared.extraction import (
    EXTRACT_TIMEOUT_SECONDS,
    ExtractionError,
    Trafilatura,
    exec_trafilatura,
    extract_text,
)
from adapters.shared.proxy import (
    Proxy,
    parse_proxy,
    proxy_authorization,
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

CONTRACT_VERSION = "1.2"
"""The adapter contract version this wrapper writes. vante takes any 1.x minor up to its own."""

NAME = "fetch-page"
MAX_USER_AGENT_LENGTH = 512

PAGE_TYPES = {"text/html": "html", "application/xhtml+xml": "xhtml", "text/plain": "txt"}
"""The media types a page may have, with the suffix its artifact gets."""
HTML_TYPES = frozenset({"text/html", "application/xhtml+xml"})
"""The page types trafilatura reads."""

DEFAULT_TIMEOUT_SECONDS = 540.0
"""Default budget for the whole run, leaving headroom under the 600 s manifest timeout."""
FETCH_TIMEOUT_SECONDS = 30.0
"""The most one fetch may take by the wall clock, every lookup, redirect and the whole body
included. A rate-limited fetch that is retried gets the time again for each attempt."""
RESOLVE_TIMEOUT_SECONDS = 10.0
"""The most one host name lookup under `direct` may take."""

MAX_ATTEMPTS = 3
"""Fetches per URL while the answer is a limit: the first and two retries."""
BACKOFF_SECONDS = (5.0, 15.0)
"""Waits before each retry when the answer gives no usable `Retry-After`."""
MAX_RETRY_AFTER_SECONDS = 60.0
"""A longer `Retry-After` is a persistent limit: the wrapper stops instead of waiting."""

_WEB_SCHEMES = frozenset({"http", "https"})
_DEFAULT_PORTS = {"http": 80, "https": 443}
_DNS_LABEL = re.compile(r"[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?")
"""A host name label as vante takes it (`vante.schema.entities`), ASCII only."""
_NUMERIC_LABEL = re.compile(r"0x[0-9a-f]*|[0-9]+")
"""A label of a legacy IPv4 form such as `2130706433` or `0x7f.1`, which resolvers accept."""
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_IPV4_COMPATIBLE = ipaddress.ip_network("::/96")
_MAX_HOST_LENGTH = 253
_CHUNK = 64 * 1024

type Address = ipaddress.IPv4Address | ipaddress.IPv6Address


@dataclass(frozen=True)
class Request:
    """One GET: the URL, the headers to send, and where to connect."""

    url: str
    headers: Mapping[str, str]
    addresses: tuple[str, ...] | None
    """Under `direct`, the checked addresses of the URL's host, the only ones to connect to.
    `None` behind a proxy, which resolves the name itself."""
    timeout: float
    """Seconds the request may take, its body included."""


type Fetch = Callable[[Request], Response]
"""Sends a request. Raises `OSError` or `http.client.HTTPException`."""

type Resolve = Callable[[str, int], Sequence[str]]
"""The addresses a host name resolves to, for a port. Raises `OSError`."""

type Sleep = Callable[[float], None]
type Clock = Callable[[], float]
"""Monotonic seconds."""


@dataclass(frozen=True, kw_only=True)
class _Input:
    subjects: dict[str, str]
    """The input URLs by vante ID."""
    timeout_seconds: float
    user_agent: str
    subject_hosts: "SubjectHosts | None"


def run(
    stdin: TextIO,
    stdout: TextIO,
    *,
    env: Mapping[str, str],
    artifacts: Path,
    fetch: Fetch | None = None,
    resolve: Resolve | None = None,
    trafilatura: Trafilatura | None = None,
    sleep: Sleep = time.sleep,
    clock: Clock = time.monotonic,
) -> None:
    """One adapter run: read an `AdapterInput` from `stdin` and write JSONL to `stdout`.

    The exchanges, pages and extracted texts go to `artifacts` (the container's `/artifacts`
    run directory). From `env` it takes `ADAPTER_VERSION` for the header and, when set,
    `ADAPTER_PROXY`, the proxy every request must use, and `ADAPTER_REPLAY`, a file of recorded
    HTTP exchanges, addresses and trafilatura output to use instead of the network and
    trafilatura (for the image's smoke test). `fetch`, `resolve`, `trafilatura`, `sleep` and
    `clock` replace the real ones in tests.

    Raises `WrapperError`, having written no records, when the run can't be done.
    """
    version = adapter_version(env)
    given = _read_input(stdin)
    replay = env.get("ADAPTER_REPLAY")
    proxy_value = env.get("ADAPTER_PROXY", "")
    proxy = parse_proxy(proxy_value) if proxy_value and replay is None else None
    if replay is not None:
        recorded = Replay.read(Path(replay))
        resolve, trafilatura = recorded.resolve, recorded.trafilatura

        def fetch(request: Request) -> Response:
            return recorded.answer(request.url)

    elif fetch is None:
        fetch = live_fetch(proxy)
    guard = _Guard(
        proxied=proxy is not None,
        subject_hosts=given.subject_hosts,
        resolve=resolve or system_resolve,
    )
    reader = _Reader(
        fetch,
        guard,
        trafilatura or exec_trafilatura,
        user_agent=given.user_agent,
        sleep=sleep,
        clock=clock,
        deadline=clock() + given.timeout_seconds,
    )
    files: list[Artifact] = []
    records: list[Record] = []
    limited_hosts: set[str] = set()
    for number, (subject, url) in enumerate(given.subjects.items(), start=1):
        host = _url_host(url)
        if host is not None and host in limited_hosts:
            records.append(outcome(subject, "rate_limited"))
            continue
        read = reader.read(subject, url)
        files.extend(read.artifacts)
        records.extend(artifact.record() for artifact in read.artifacts)
        if read.limited_host is not None:
            limited_hosts.add(read.limited_host)
        if read.outcome is not None:
            records.append(outcome(subject, read.outcome))
        records.extend(_entities(number, url, read.page, given.user_agent))
    write_artifacts(artifacts, files)
    write_records(stdout, records, name=NAME, version=version, contract_version=CONTRACT_VERSION)


def _read_input(stdin: TextIO) -> _Input:
    """The input URLs by vante ID, the run's time budget, User-Agent and subject hosts."""
    given = read_input(stdin, CONTRACT_VERSION)
    given.require_type("url", f"{NAME} takes URLs")
    hosts = given.subject_hosts
    return _Input(
        subjects={entity.id: entity.value for entity in given.entities},
        timeout_seconds=parse_timeout(given.settings, DEFAULT_TIMEOUT_SECONDS),
        user_agent=_parse_user_agent(given.settings),
        subject_hosts=None if hosts is None else SubjectHosts.of(hosts),
    )


def _parse_user_agent(settings: Mapping[str, object]) -> str:
    """The User-Agent to send. It has no default here: vante always sends its config's."""
    value = settings.get("user_agent")
    if not isinstance(value, str) or not is_valid_user_agent(value):
        raise WrapperError(
            "settings.user_agent is required and must be printable ASCII of at most "
            f"{MAX_USER_AGENT_LENGTH} characters"
        )
    return value


def is_valid_user_agent(value: str) -> bool:
    """Whether `value` can go in a `User-Agent` header as is: printable ASCII, not blank."""
    return (
        0 < len(value) <= MAX_USER_AGENT_LENGTH
        and value.strip() == value
        and all(" " <= char <= "~" for char in value)
    )


# --- The destination check -------------------------------------------------------------------


class _Refused(SubjectFailed):
    """The destination check refused a hop."""


class _Limited(Exception):
    """The page's server kept limiting requests."""

    def __init__(self, problem: str, host: str) -> None:
        super().__init__(problem)
        self.host = host


@dataclass(frozen=True)
class SubjectHosts:
    """The project's subject hosts, as a passive run receives them (ADR-0033): normalized
    Domains, which cover every host under them, and IPs."""

    domains: frozenset[str]
    ips: frozenset[str]

    @classmethod
    def of(cls, values: Iterable[str]) -> "SubjectHosts":
        domains: set[str] = set()
        ips: set[str] = set()
        for value in values:
            text = value.strip().lower().removesuffix(".")
            try:
                ips.add(str(ipaddress.ip_address(text)))
            except ValueError:
                domains.add(text)
        return cls(frozenset(domains), frozenset(ips))

    def covering(self, host: str) -> str | None:
        """The subject host that `host` equals or falls under, or `None`. An IPv6 literal that
        carries an IPv4 address covers that address too, since it reaches the same server."""
        address = _ip_literal(host)
        if address is not None:
            for candidate in (address, _embedded_ipv4(address)):
                if candidate is not None and str(candidate) in self.ips:
                    return str(candidate)
            return None
        labels = host.split(".")
        for start in range(len(labels)):
            candidate = ".".join(labels[start:])
            if candidate in self.domains:
                return candidate
        return None


class _Guard:
    """The destination check every hop passes before the wrapper sends anything."""

    def __init__(
        self, *, proxied: bool, subject_hosts: SubjectHosts | None, resolve: Resolve
    ) -> None:
        self._proxied = proxied
        self._subject_hosts = subject_hosts
        self._resolve = resolve

    def check(self, url: str) -> tuple[str, ...] | None:
        """Where a request for `url` may connect: the checked addresses under `direct`, `None`
        behind a proxy. Raises `_Refused` for a destination the wrapper doesn't fetch."""
        parts = urlsplit(url)
        if parts.scheme not in _WEB_SCHEMES:
            raise _Refused(f"{url} isn't an http or https URL")
        host = _host(parts.hostname)
        if host is None:
            raise _Refused(f"{url} has no host the wrapper can check")
        if self._subject_hosts is not None:
            covering = self._subject_hosts.covering(host)
            if covering is not None:
                raise _Refused(f"{url} is on the subject host {covering}, and this run is passive")
        address = _ip_literal(host)
        if address is not None:
            _refuse_address(host, address)
            return None if self._proxied else (str(address),)
        if self._proxied:
            if host == "localhost" or host.endswith(".localhost"):
                raise _Refused(f"{host} is the proxy's own host")
            return None
        port = _port(parts)
        try:
            found = tuple(dict.fromkeys(self._resolve(host, port)))
        except OSError:
            raise SubjectFailed(f"{host} doesn't resolve") from None
        if not found:
            raise SubjectFailed(f"{host} doesn't resolve")
        for text in found:
            try:
                resolved = ipaddress.ip_address(text)
            except ValueError:
                raise SubjectFailed(f"{host} resolved to something that isn't an address") from None
            _refuse_address(host, resolved)
        return found


def _refuse_address(host: str, address: Address) -> None:
    kind = forbidden_kind(address)
    if kind is not None:
        shown = host if host == str(address) else f"{host} ({address})"
        raise _Refused(f"{shown} is a {kind} address")


def forbidden_kind(address: Address) -> str | None:
    """Why the wrapper never connects to `address`, or `None` for a global address.

    An IPv6 address that carries an IPv4 one (`_embedded_ipv4`) is judged by that address.
    """
    if address.is_loopback:
        return "loopback"
    embedded = _embedded_ipv4(address)
    if embedded is not None:
        return forbidden_kind(embedded)
    if address.is_link_local:
        return "link-local"
    if address.is_multicast:
        return "multicast"
    if address.is_private:
        return "private"
    if not address.is_global:
        return "non-global"
    return None


def _embedded_ipv4(address: Address) -> ipaddress.IPv4Address | None:
    """The IPv4 address an IPv6 one carries and reaches: IPv4-mapped, 6to4, NAT64 or the
    deprecated IPv4-compatible form (`::a.b.c.d`)."""
    if not isinstance(address, ipaddress.IPv6Address):
        return None
    embedded = address.ipv4_mapped or address.sixtofour
    if embedded is None and (address in _NAT64 or address in _IPV4_COMPATIBLE):
        embedded = ipaddress.IPv4Address(int(address) & 0xFFFFFFFF)
    return embedded


def _host(hostname: str | None) -> str | None:
    """A URL's host as the wrapper checks it: lowercase, without a final dot, and either an IP
    literal or an ASCII host name. `None` for anything else, such as a non-ASCII name."""
    if hostname is None or hostname == "":
        return None
    host = hostname.lower().removesuffix(".")
    if ":" in host:
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            return None
        if isinstance(address, ipaddress.IPv6Address) and address.scope_id is not None:
            return None
        return str(address)
    if not host.isascii() or len(host) > _MAX_HOST_LENGTH:
        return None
    if not all(_DNS_LABEL.fullmatch(label) for label in host.split(".")):
        return None
    return host


def _ip_literal(host: str) -> Address | None:
    """`host` as an address when it is one, including legacy IPv4 forms a resolver accepts."""
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        pass
    if all(_NUMERIC_LABEL.fullmatch(label) for label in host.split(".")):
        try:
            return ipaddress.IPv4Address(socket.inet_aton(host))
        except OSError:
            return None
    return None


def _port(parts: SplitResult) -> int:
    try:
        port = parts.port
    except ValueError:
        raise _Refused("the URL has an invalid port") from None
    return port if port is not None else _DEFAULT_PORTS[parts.scheme]


def _url_host(url: str) -> str | None:
    try:
        return _host(urlsplit(url).hostname)
    except ValueError:
        return None


def system_resolve(host: str, port: int) -> list[str]:
    """`host`'s addresses through the container's resolver, within `RESOLVE_TIMEOUT_SECONDS`.
    Raises `OSError` (`TimeoutError` when the resolver takes too long)."""

    def lookup() -> list[str]:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        return [str(info[4][0]) for info in infos]

    return _within(RESOLVE_TIMEOUT_SECONDS, lookup, lambda: None)


# --- Fetching one URL ------------------------------------------------------------------------


@dataclass(frozen=True)
class _Page:
    final_url: str
    status: int
    media_type: str
    title: str | None


@dataclass(frozen=True)
class _Read:
    artifacts: list[Artifact]
    page: _Page | None = None
    outcome: Literal["failed", "rate_limited"] | None = None
    limited_host: str | None = None


@dataclass
class _Exchange:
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


class _Reader:
    def __init__(
        self,
        fetch: Fetch,
        guard: _Guard,
        trafilatura: Trafilatura,
        *,
        user_agent: str,
        sleep: Sleep,
        clock: Clock,
        deadline: float,
    ) -> None:
        self._fetch = fetch
        self._guard = guard
        self._trafilatura = trafilatura
        self._sleep = sleep
        self._clock = clock
        self._deadline = deadline
        # No Cookie header, ever: the wrapper keeps no cookies between hops or pages.
        self._headers = {
            "User-Agent": user_agent,
            "Accept": "text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.1",
            "Accept-Encoding": "gzip",
            "Connection": "close",
        }

    def read(self, subject: str, url: str) -> _Read:
        """The page at `url` with its exchange and text, or the subject's outcome."""
        exchange = _Exchange(url, self._headers)
        try:
            final_url, response = self._fetch_retrying(url, exchange)
            artifacts, page = self._keep(subject, final_url, response)
        except _Limited as error:
            _note(f"{url}: {error.host} kept limiting requests ({error}); giving up")
            return _Read(
                [exchange.artifact(subject)], outcome="rate_limited", limited_host=error.host
            )
        except _Refused as error:
            exchange.refused = str(error)
            _note(f"{url}: refused: {error}")
            return _Read([exchange.artifact(subject)], outcome="failed")
        except SubjectFailed as error:
            _note(f"{url}: {error}")
            kept = [exchange.artifact(subject)] if exchange.hops else []
            return _Read(kept, outcome="failed")
        return _Read([exchange.artifact(subject), *artifacts], page)

    def _remaining(self) -> float:
        return self._deadline - self._clock()

    def _fetch_retrying(self, url: str, exchange: _Exchange) -> tuple[str, Response]:
        """The final URL and answer, once it isn't a limit. Raises `_Limited` when it stays one."""
        for attempt in range(MAX_ATTEMPTS):
            final_url, response = self._follow(url, exchange)
            if response.status not in LIMIT_STATUSES:
                return final_url, response
            problem = f"HTTP {response.status}"
            host = _url_host(final_url) or final_url
            if attempt + 1 == MAX_ATTEMPTS:
                raise _Limited(problem, host)
            wait = retry_after(response.headers)
            delay = BACKOFF_SECONDS[attempt] if wait is None else wait
            if delay > MAX_RETRY_AFTER_SECONDS or delay >= self._remaining():
                raise _Limited(problem, host)
            _note(f"{problem} from {host}; retrying in {delay:g}s")
            self._sleep(delay)
        raise AssertionError("unreachable")  # pragma: no cover

    def _follow(self, url: str, exchange: _Exchange) -> tuple[str, Response]:
        """The first answer that isn't a redirect, and its URL, checking every hop first."""
        deadline = min(self._deadline, self._clock() + FETCH_TIMEOUT_SECONDS)
        current = url
        for hop in range(MAX_REDIRECTS + 1):
            addresses = self._guard.check(current)
            remaining = deadline - self._clock()
            if remaining <= 0:
                if self._remaining() <= 0:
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
    ) -> tuple[list[Artifact], _Page]:
        """The page's artifacts and what the URL entity records about it."""
        content_type = response.headers.get("content-type", "")
        media_type = media_type_of(content_type)
        if media_type not in PAGE_TYPES:
            raise SubjectFailed(
                f"the page is {media_type or 'untyped'}, not HTML, XHTML or plain text"
            )
        if _too_long(response.headers):
            raise SubjectFailed(f"the page is larger than {MAX_BODY_BYTES} bytes")
        body = decode(response, "the page")
        name = f"{subject}-page.{PAGE_TYPES[media_type]}"
        if media_type not in HTML_TYPES:
            # A plain-text page is its own text. Kept as text/plain only when it is UTF-8, so
            # every text/plain artifact is text an agent can read (ADR-0034).
            try:
                text = body.decode(_charset(content_type), errors="replace").encode()
            except (UnicodeError, LookupError):
                # A codec that decodes no text, such as `idna`, `undefined` or `base64`.
                text = body.decode("utf-8", errors="replace").encode()
            if text == body:
                return [Artifact(name, "text/plain", body)], _Page(
                    final_url, response.status, media_type, None
                )
            artifacts = [
                Artifact(name, "application/octet-stream", body),
                Artifact(f"{subject}-text.txt", "text/plain", text),
            ]
            return artifacts, _Page(final_url, response.status, media_type, None)
        artifacts = [Artifact(name, media_type, body)]
        remaining = self._remaining()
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
            _note(f"{final_url}: trafilatura found no text in the page")
            return artifacts, _Page(final_url, response.status, media_type, None)
        artifacts.append(Artifact(f"{subject}-trafilatura.json", "application/json", extracted.raw))
        artifacts.append(Artifact(f"{subject}-text.txt", "text/plain", extracted.text.encode()))
        return artifacts, _Page(final_url, response.status, media_type, extracted.title)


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


def wants_body(status: int, headers: Mapping[str, str]) -> bool:
    """Whether the wrapper reads an answer's body: only a page it may keep."""
    return (
        status not in REDIRECT_STATUSES
        and status not in LIMIT_STATUSES
        and media_type_of(headers.get("content-type", "")) in PAGE_TYPES
        and not _too_long(headers)
    )


def _too_long(headers: Mapping[str, str]) -> bool:
    length = headers.get("content-length", "").strip()
    return length.isascii() and length.isdigit() and int(length) > MAX_BODY_BYTES


def _charset(content_type: str) -> str:
    for parameter in content_type.split(";")[1:]:
        key, _, value = parameter.partition("=")
        if key.strip().lower() == "charset":
            name = value.strip().strip('"').lower()
            try:
                return codecs.lookup(name).name
            except LookupError:
                return "utf-8"
    return "utf-8"


def _entities(number: int, url: str, page: _Page | None, user_agent: str) -> list[Record]:
    """The final URL with what the fetch found, and the input URL's redirect, if any."""
    if page is None:
        return []
    attributes: dict[str, object] = {
        "fetch_status": page.status,
        "fetch_content_type": page.media_type,
        "fetch_user_agent": user_agent,
    }
    if page.title is not None:
        attributes["fetch_title"] = page.title
    if page.final_url == url:
        return [_entity(f"u{number}", url, attributes)]
    redirected: dict[str, object] = {"fetch_redirected_to": page.final_url}
    if is_recordable_url(page.final_url):
        return [
            _entity(f"u{number}", url, redirected),
            _entity(f"u{number}r", page.final_url, attributes),
        ]
    # vante refuses a whole run for one entity it can't take, so what the fetch found goes on
    # the input URL instead.
    _note(f"left out {page.final_url!r}: vante wouldn't take it as a URL")
    return [_entity(f"u{number}", url, {**redirected, **attributes})]


def is_recordable_url(url: str) -> bool:
    """Whether vante takes `url` as a URL entity, judged conservatively with the stdlib: an
    http(s) URL of printable ASCII whose host is an IP or an ASCII name without A-labels."""
    if not url.isascii() or any(char.isspace() or not char.isprintable() for char in url):
        return False
    try:
        parts = urlsplit(url)
        _ = parts.port
    except ValueError:
        return False
    host = _host(parts.hostname)
    return (
        parts.scheme in _WEB_SCHEMES
        and host is not None
        and not any(label.startswith("xn--") for label in host.split("."))
    )


def _entity(ref: str, url: str, attributes: Mapping[str, object]) -> Record:
    return {"kind": "entity", "ref": ref, "type": "url", "value": url, "attributes": attributes}


# --- HTTP ------------------------------------------------------------------------------------


def live_fetch(proxy: Proxy | None) -> Fetch:
    """A `Fetch` over the network: to the checked addresses under `direct`, else through
    `proxy`. The whole request, connecting and the body included, takes at most the request's
    timeout by the wall clock: a server that answers a byte at a time can't stretch it."""

    def fetch(request: Request) -> Response:
        deadline = time.monotonic() + request.timeout
        parts = urlsplit(request.url)
        scheme, host = parts.scheme, parts.hostname or ""
        port = parts.port or _DEFAULT_PORTS[scheme]
        target = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        headers = dict(request.headers)
        if proxy is not None and proxy.scheme == "http" and scheme == "http":
            # A plain-HTTP request goes to an HTTP proxy in absolute form, without userinfo.
            target = f"http://{_authority(host, port, 80)}{target}"
            headers.update(proxy_authorization(proxy))
        connection = _connection(scheme, host, port, proxy, request.addresses, request.timeout)
        opened: list[socket.socket] = []

        def exchange() -> Response:
            try:
                connection.connect()
                sock = connection.sock
                if sock is not None:
                    opened.append(sock)
                _settimeout(sock, deadline)
                connection.request("GET", target, headers=headers)
                response = connection.getresponse()
                names = {name.lower(): value for name, value in response.getheaders()}
                body = b""
                if wants_body(response.status, names):
                    body = _read_body(response, sock, deadline)
                return Response(response.status, names, body)
            finally:
                connection.close()

        def abort() -> None:
            for sock in opened:
                with contextlib.suppress(OSError):
                    sock.shutdown(socket.SHUT_RDWR)

        return _within(request.timeout, exchange, abort)

    return fetch


def _within[T](seconds: float, work: Callable[[], T], abort: Callable[[], None]) -> T:
    """`work()`'s result, or `TimeoutError` once `seconds` have passed, after calling `abort`
    to make the abandoned `work` give up. Socket timeouts bound each call, not their sum."""
    results: list[T] = []
    errors: list[BaseException] = []

    def target() -> None:
        try:
            results.append(work())
        except BaseException as error:  # handed to the waiting thread
            errors.append(error)

    worker = threading.Thread(target=target, daemon=True)
    worker.start()
    worker.join(seconds)
    if worker.is_alive():
        abort()
        raise TimeoutError
    if errors:
        raise errors[0]
    return results[0]


def _settimeout(sock: socket.socket | None, deadline: float) -> None:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError
    if sock is not None:
        sock.settimeout(remaining)


def _read_body(
    response: http.client.HTTPResponse, sock: socket.socket | None, deadline: float
) -> bytes:
    """At most `MAX_BODY_BYTES + 1` bytes of the body, before `deadline`."""
    chunks: list[bytes] = []
    size = 0
    # http.client closes the socket once the body is complete, so check before touching it.
    while size <= MAX_BODY_BYTES and not response.isclosed():
        _settimeout(sock, deadline)
        chunk = response.read(min(_CHUNK, MAX_BODY_BYTES + 1 - size))
        if not chunk:
            break
        chunks.append(chunk)
        size += len(chunk)
    return b"".join(chunks)


def _authority(host: str, port: int, default: int) -> str:
    name = f"[{host}]" if ":" in host else host
    return name if port == default else f"{name}:{port}"


def _connection(
    scheme: str,
    host: str,
    port: int,
    proxy: Proxy | None,
    addresses: tuple[str, ...] | None,
    timeout: float,
) -> http.client.HTTPConnection:
    tls = ssl.create_default_context() if scheme == "https" else None
    if proxy is None:
        if addresses is None or len(addresses) == 0:
            raise _Refused(f"{host} has no checked address")
        checked = addresses
        return _Connection(
            host, port, timeout=timeout, tls=tls, opener=lambda t: _connect_any(checked, port, t)
        )
    if proxy.scheme == "socks5h":
        return _Connection(
            host,
            port,
            timeout=timeout,
            tls=tls,
            opener=lambda t: socks_connection(proxy, host, port, t),
        )
    if tls is None:
        # Plain HTTP through an HTTP proxy: the request goes to the proxy, in absolute form.
        return _Connection(
            host,
            port,
            timeout=timeout,
            tls=None,
            opener=lambda t: socket.create_connection((proxy.host, proxy.port), t),
        )
    return tunnel_connection(proxy, host, port, timeout=timeout, tls=tls)


class _Connection(http.client.HTTPConnection):
    """HTTP or HTTPS to `host` over a socket `opener` makes: to checked addresses, or through
    a SOCKS proxy. The `Host` header and the TLS server name are `host` itself."""

    def __init__(
        self,
        host: str,
        port: int,
        *,
        timeout: float,
        tls: ssl.SSLContext | None,
        opener: Callable[[float], socket.socket],
    ) -> None:
        super().__init__(host, port, timeout=timeout)
        self._open_timeout = timeout
        self._tls = tls
        self._opener = opener

    @override
    def connect(self) -> None:
        sock = self._opener(self._open_timeout)
        if self._tls is not None:
            try:
                sock = self._tls.wrap_socket(sock, server_hostname=self.host)
            except BaseException:
                sock.close()
                raise
        self.sock = sock


def _connect_any(addresses: Sequence[str], port: int, timeout: float) -> socket.socket:
    """A connection to the first of `addresses` that answers, all of them within `timeout`."""
    deadline = time.monotonic() + timeout
    failure: OSError | None = None
    for address in addresses:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        try:
            return socket.create_connection((address, port), remaining)
        except OSError as error:
            failure = error
    raise failure or OSError("no address to connect to")


def _note(message: str) -> None:
    note(NAME, message)


def main() -> int:
    """The image's entrypoint: one run on the container's stdio and `/artifacts`."""
    return run_main(NAME, lambda: run(sys.stdin, sys.stdout, env=os.environ, artifacts=ARTIFACTS))


if __name__ == "__main__":
    sys.exit(main())
