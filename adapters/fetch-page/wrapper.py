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

import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO
from urllib.parse import urlsplit

from adapters.shared.budget import Budget, Clock
from adapters.shared.contract import (
    Artifact,
    Container,
    Record,
    WrapperError,
    adapter_version,
    outcome,
    parse_timeout,
    read_input,
    run_main,
    write_artifacts,
    write_records,
)
from adapters.shared.extraction import Trafilatura, exec_trafilatura
from adapters.shared.proxy import parse_proxy
from adapters.shared.responses import Replay
from fetch_page import NAME, note
from fetch_page.destination import WEB_SCHEMES, Guard, SubjectHosts, checked_host, url_host
from fetch_page.network import Network, live_fetch
from fetch_page.page import Page
from fetch_page.reader import Reader

CONTRACT_VERSION = "1.2"
"""The adapter contract version this wrapper writes. vante takes any 1.x minor up to its own."""
MAX_USER_AGENT_LENGTH = 512
DEFAULT_TIMEOUT_SECONDS = 540.0
"""Default budget for the whole run, leaving headroom under the 600 s manifest timeout."""


@dataclass(frozen=True, kw_only=True)
class _Input:
    subjects: dict[str, str]
    """The input URLs by vante ID."""
    timeout_seconds: float
    user_agent: str
    subject_hosts: SubjectHosts | None


def run(
    container: Container,
    *,
    network: Network | None = None,
    trafilatura: Trafilatura | None = None,
    clock: Clock | None = None,
) -> None:
    """One adapter run: read an `AdapterInput` from `container` and write JSONL to it.

    The exchanges, pages and extracted texts go to its run directory. From its environment it
    takes `ADAPTER_VERSION` for the header and, when set, `ADAPTER_PROXY`, the proxy every
    request must use, and `ADAPTER_REPLAY`, a file of recorded HTTP exchanges, addresses and
    trafilatura output to use instead of the network and trafilatura (for the image's smoke
    test). `network`, `trafilatura` and `clock` replace the real ones in tests.

    Raises `WrapperError`, having written no records, when the run can't be done.
    """
    env = container.env
    version = adapter_version(env)
    given = _read_input(container.stdin)
    replay = env.get("ADAPTER_REPLAY")
    proxy_value = env.get("ADAPTER_PROXY", "")
    proxy = parse_proxy(proxy_value) if proxy_value and replay is None else None
    if replay is not None:
        recorded = Replay.read(Path(replay))
        network = Network(lambda request: recorded.answer(request.url), recorded.resolve)
        trafilatura = recorded.trafilatura
    elif network is None:
        network = Network(live_fetch(proxy))
    guard = Guard(
        proxied=proxy is not None,
        subject_hosts=given.subject_hosts,
        resolve=network.resolve,
    )
    reader = Reader(
        network.fetch,
        guard,
        trafilatura or exec_trafilatura,
        user_agent=given.user_agent,
        budget=Budget(given.timeout_seconds, clock or Clock()),
    )
    files: list[Artifact] = []
    records: list[Record] = []
    limited_hosts: set[str] = set()
    for number, (subject, url) in enumerate(given.subjects.items(), start=1):
        host = url_host(url)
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
    write_artifacts(container.artifacts, files)
    write_records(
        container.stdout, records, name=NAME, version=version, contract_version=CONTRACT_VERSION
    )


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


def _entities(number: int, url: str, page: Page | None, user_agent: str) -> list[Record]:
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
    note(f"left out {page.final_url!r}: vante wouldn't take it as a URL")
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
    host = checked_host(parts.hostname)
    return (
        parts.scheme in WEB_SCHEMES
        and host is not None
        and not any(label.startswith("xn--") for label in host.split("."))
    )


def _entity(ref: str, url: str, attributes: Mapping[str, object]) -> Record:
    return {"kind": "entity", "ref": ref, "type": "url", "value": url, "attributes": attributes}


def main() -> int:
    """The image's entrypoint: one run on the container's stdio and `/artifacts`."""
    return run_main(NAME, lambda: run(Container.current()))


if __name__ == "__main__":
    sys.exit(main())
