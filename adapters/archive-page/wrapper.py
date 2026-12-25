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

Stdlib-only, with the shared wrapper code from `adapters.shared` (ADR-0040), so it runs on the
shared Python base as is; trafilatura runs as its own command. Importing it has no side effects:
host pytest imports it for the golden tests.
"""

import sys
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urljoin

from adapters.shared.budget import Budget, Clock
from adapters.shared.contract import (
    Artifact,
    Container,
    Record,
    SubjectFailed,
    adapter_version,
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
from adapters.shared.proxy import parse_proxy
from adapters.shared.responses import (
    MAX_REDIRECTS,
    REDIRECT_STATUSES,
    Replay,
    Response,
    decode,
    media_type_of,
)
from archive_page import NAME, note
from archive_page.captures import (
    HTML_TYPES,
    Capture,
    capture_at,
    cdx_url,
    is_web_url,
    newest_capture,
)
from archive_page.client import Client, Fetch, RateLimited, live_fetch

CONTRACT_VERSION = "1.2"
"""The adapter contract version this wrapper writes. vante takes any 1.x minor up to its own."""
DEFAULT_TIMEOUT_SECONDS = 540.0
"""Default budget for the whole run, leaving headroom under the 600 s manifest timeout."""


def run(
    container: Container,
    *,
    fetch: Fetch | None = None,
    trafilatura: Trafilatura | None = None,
    clock: Clock | None = None,
) -> None:
    """One adapter run: read an `AdapterInput` from `container` and write JSONL to it.

    The CDX responses, captures and extracted texts go to its run directory. From its environment
    it takes `ADAPTER_VERSION` for the header and, when set, `ADAPTER_PROXY`, the proxy every
    request must use, and `ADAPTER_REPLAY`, a file of recorded HTTP exchanges to answer requests
    from instead of the network (for the image's smoke test). `fetch`, `trafilatura` and `clock`
    replace the real ones in tests.

    Raises `WrapperError`, having written no records, when the run can't be done.
    """
    env = container.env
    version = adapter_version(env)
    given = read_input(container.stdin, CONTRACT_VERSION)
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
    client = Client(fetch, Budget(timeout_seconds, clock or Clock()))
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
        except RateLimited as error:
            note(f"{url}: the Internet Archive kept limiting requests ({error}); stopping")
            limited = True
            records.append(outcome(subject, "rate_limited"))
            continue
        except SubjectFailed as error:
            note(f"{url}: {error}")
            records.append(outcome(subject, "failed"))
            continue
        files.extend(read.artifacts)
        records.extend(artifact.record() for artifact in read.artifacts)
        if read.capture is not None:
            records.append(_entity(f"u{number}", url, read.capture))
    write_artifacts(container.artifacts, files)
    write_records(
        container.stdout, records, name=NAME, version=version, contract_version=CONTRACT_VERSION
    )


@dataclass(frozen=True)
class _ReadCapture:
    capture: Capture
    title: str | None


@dataclass(frozen=True)
class _Read:
    artifacts: list[Artifact]
    capture: _ReadCapture | None


class _Reader:
    def __init__(self, client: Client, trafilatura: Trafilatura) -> None:
        self._client = client
        self._trafilatura = trafilatura

    def read(self, subject: str, url: str) -> _Read:
        """The newest HTML capture of `url`, if any. Raises `SubjectFailed` or `RateLimited`."""
        if not is_web_url(url):
            raise SubjectFailed("not an http or https URL")
        answer = self._client.get(cdx_url(url))
        if answer.status != 200:
            raise SubjectFailed(f"the CDX API answered HTTP {answer.status}")
        listing = decode(answer, "the CDX API's answer")
        cdx = Artifact(f"{subject}-cdx.json", "application/json", listing)
        capture = newest_capture(listing)
        if capture is None:
            note(f"{url}: no capture with status 200 and an HTML type")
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
            note(f"{url}: trafilatura found no text in the capture")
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
                    target = capture_at(url)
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


def main() -> int:
    """The image's entrypoint: one run on the container's stdio and `/artifacts`."""
    return run_main(NAME, lambda: run(Container.current()))


if __name__ == "__main__":
    sys.exit(main())
