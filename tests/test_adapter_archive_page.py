"""The archive-page adapter's wrapper: Internet Archive captures to contract records (ADR-0020).

The wrapper runs inside the image, so these tests call it in-process: recorded CDX and capture
responses are replayed from `tests/fixtures/archive-page/`, fakes stand in for the network and
for trafilatura, and nothing sleeps.
"""

import hashlib
import importlib
import io
import json
import socket
import subprocess
import threading
from collections.abc import AsyncIterator, Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import override

import pytest
from jsonschema import Draft202012Validator

from vante.adapters.base import AdapterScope, InputEntity
from vante.adapters.images import PinnedImage
from vante.adapters.manifest import read_manifest_file
from vante.ingest import AdapterRunMetadata, ingest
from vante.schema import (
    CONTRACT_VERSION,
    AdapterInput,
    ArtifactRecord,
    ContractRecord,
    Entity,
    EntityRecord,
    EntityType,
    HeaderRecord,
    SubjectOutcomeRecord,
    parse_record,
)
from vante.store import AnalystInput, Store

# The directory name has a hyphen, so it can't be imported with an import statement.
wrapper: ModuleType = importlib.import_module("adapters.archive-page.wrapper")

ADAPTER = Path(__file__).parents[1] / "adapters" / "archive-page"
FIXTURES = Path(__file__).parent / "fixtures" / "archive-page"
REPLAY = FIXTURES / "replay.json"
SMOKE = FIXTURES / "smoke.json"
TRAFILATURA_OUTPUT = (FIXTURES / "trafilatura-example.com.json").read_bytes()
SCHEMA = Path(__file__).parents[1] / "src" / "vante" / "schema" / "contract.schema.json"
VERSION = "2.4.0"
IMAGE = PinnedImage(
    repository="ghcr.io/jslaw42/vante-adapter-archive-page",
    tag=f"{VERSION}-0123456789ab",
    digest="sha256:" + "ab" * 32,
)

PAGE = "https://example.com/"
MISSING = "https://example.com/no-such-page"
CAPTURE = "https://web.archive.org/web/20261220040505id_/https://example.com/"
CDX_FOUND = (FIXTURES / "cdx-example.com.json").read_bytes()
CDX_EMPTY = b"[]\n"
HTML = b"<html><head><title>Team</title></head><body><p>Jane Doe runs Acme.</p></body></html>"


def adapter_input(*urls: str, settings: dict[str, object] | None = None) -> str:
    return json.dumps(
        {
            "contract_version": CONTRACT_VERSION,
            "inputs": [
                {"id": f"e{number}", "type": "url", "value": url}
                for number, url in enumerate(urls, start=1)
            ],
            "settings": {} if settings is None else settings,
        }
    )


class FakeTrafilatura:
    """Stands in for the trafilatura command: records each call and prints canned JSON."""

    def __init__(self, stdout: bytes = TRAFILATURA_OUTPUT, *, returncode: int = 0) -> None:
        self.stdout = stdout
        self.returncode = returncode
        self.calls: list[tuple[list[str], bytes, float]] = []

    def __call__(
        self, argv: Sequence[str], page: bytes, timeout: float
    ) -> subprocess.CompletedProcess[bytes]:
        self.calls.append((list(argv), page, timeout))
        return subprocess.CompletedProcess(argv, self.returncode, self.stdout, b"")


type Answer = object
"""A `wrapper.Response`, or an exception to raise."""


class FakeNetwork:
    """Answers each URL from a script of responses, in order, and records the requests."""

    def __init__(self, script: dict[str, list[Answer]]) -> None:
        self.script = {url: list(answers) for url, answers in script.items()}
        self.requests: list[tuple[str, float]] = []

    def __call__(self, url: str, timeout: float) -> object:
        self.requests.append((url, timeout))
        answers = self.script.get(url)
        assert answers is not None, f"unexpected request for {url}"
        answer = answers.pop(0) if len(answers) > 1 else answers[0]
        if isinstance(answer, BaseException):
            raise answer
        return answer

    @property
    def urls(self) -> list[str]:
        return [url for url, _ in self.requests]


def ok(body: bytes, content_type: str = "text/html; charset=utf-8", **headers: str) -> object:
    named = {name.replace("_", "-"): value for name, value in headers.items()}
    return wrapper.Response(200, {"content-type": content_type, **named}, body)


def status(code: int, **headers: str) -> object:
    return wrapper.Response(code, {name.replace("_", "-"): v for name, v in headers.items()}, b"")


def found(url: str = PAGE, capture: str = CAPTURE, page: bytes = HTML) -> dict[str, list[Answer]]:
    return {wrapper.cdx_url(url): [ok(CDX_FOUND, "application/json")], capture: [ok(page)]}


class Clock:
    """A monotonic clock that only moves when the wrapper sleeps."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


def output(
    stdin: str,
    tmp_path: Path,
    *,
    fetch: Callable[[str, float], object] | None = None,
    trafilatura: FakeTrafilatura | None = None,
    clock: Clock | None = None,
    **env: str,
) -> str:
    """What the wrapper prints for `stdin`, with `ADAPTER_VERSION` and `env` set."""
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir(exist_ok=True)
    clock = clock or Clock()
    stdout = io.StringIO()
    wrapper.run(
        io.StringIO(stdin),
        stdout,
        env={"ADAPTER_VERSION": VERSION, **env},
        artifacts=artifacts,
        fetch=fetch,
        trafilatura=trafilatura or FakeTrafilatura(),
        sleep=clock.sleep,
        clock=clock,
    )
    return stdout.getvalue()


def records_of(
    stdin: str,
    tmp_path: Path,
    *,
    fetch: Callable[[str, float], object] | None = None,
    trafilatura: FakeTrafilatura | None = None,
    clock: Clock | None = None,
    **env: str,
) -> list[ContractRecord]:
    printed = output(stdin, tmp_path, fetch=fetch, trafilatura=trafilatura, clock=clock, **env)
    return [parse_record(line) for line in printed.splitlines()]


def replay(stdin: str, tmp_path: Path) -> list[ContractRecord]:
    return records_of(stdin, tmp_path, ADAPTER_REPLAY=str(REPLAY))


def outcomes(records: list[ContractRecord]) -> dict[str, str]:
    return {str(r.subject): r.status for r in records if isinstance(r, SubjectOutcomeRecord)}


def entities(records: list[ContractRecord]) -> list[EntityRecord]:
    return [r for r in records if isinstance(r, EntityRecord)]


# --- Golden tests over recorded responses ----------------------------------------------------


def test_the_output_starts_with_a_header_naming_archive_page_and_the_image_version(
    tmp_path: Path,
) -> None:
    records = replay(adapter_input(PAGE, MISSING), tmp_path)

    assert records[0] == HeaderRecord.model_validate(
        {"contract_version": "1.2", "adapter": {"name": "archive-page", "version": VERSION}}
    )


def test_the_newest_capture_is_recorded_on_the_url_with_its_timestamp_url_and_title(
    tmp_path: Path,
) -> None:
    records = replay(adapter_input(PAGE, MISSING), tmp_path)

    [entity] = entities(records)
    assert (entity.type, entity.value) == (EntityType.URL, PAGE)
    assert entity.attributes == {
        "archive_timestamp": "2026-12-20T04:05:05Z",
        "archive_url": "https://web.archive.org/web/20261220040505/https://example.com/",
        "archive_title": "Example Domain",
    }
    assert outcomes(records) == {}


def test_the_cdx_answer_the_capture_and_its_text_are_kept_as_artifacts(tmp_path: Path) -> None:
    import gzip

    records = replay(adapter_input(PAGE, MISSING), tmp_path)

    artifacts = {r.path: r for r in records if isinstance(r, ArtifactRecord)}
    assert {path: a.media_type for path, a in artifacts.items()} == {
        "e1-cdx.json": "application/json",
        "e1-capture.html": "text/html",
        "e1-trafilatura.json": "application/json",
        "e1-text.txt": "text/plain",
        "e2-cdx.json": "application/json",
    }
    page = gzip.decompress((FIXTURES / "capture-example.com.html.gz").read_bytes())
    text = json.loads(TRAFILATURA_OUTPUT)["text"].encode()
    expected = {
        "e1-cdx.json": CDX_FOUND,
        "e1-capture.html": page,
        "e1-trafilatura.json": TRAFILATURA_OUTPUT,
        "e1-text.txt": text,
        "e2-cdx.json": (FIXTURES / "cdx-missing.json").read_bytes(),
    }
    for path, content in expected.items():
        assert (tmp_path / "artifacts" / path).read_bytes() == content
        assert artifacts[path].sha256 == hashlib.sha256(content).hexdigest()


def test_trafilatura_reads_the_decompressed_capture_as_json_with_metadata(tmp_path: Path) -> None:
    trafilatura = FakeTrafilatura()

    output(adapter_input(PAGE), tmp_path, fetch=FakeNetwork(found()), trafilatura=trafilatura)

    [(argv, page, timeout)] = trafilatura.calls
    assert argv == ["/opt/venv/bin/trafilatura", "--output-format", "json", "--with-metadata"]
    assert page == HTML
    assert timeout == 60


async def test_the_records_pass_ingest_into_a_store(store: Store, tmp_path: Path) -> None:
    inputs = [await seed(store, PAGE), await seed(store, MISSING)]
    stdin = AdapterInput.model_validate(
        {
            "inputs": [{"id": str(i.id), "type": "url", "value": i.value} for i in inputs],
        }
    ).model_dump_json()
    records = replay(stdin, tmp_path)
    now = datetime.now(UTC)
    run = AdapterRunMetadata(
        manifest=read_manifest_file(ADAPTER / "manifest.toml").adapter_manifest(
            "archive-page", IMAGE
        ),
        inputs=inputs,
        investigation="acme",
        started_at=now,
        ended_at=now,
        command="docker run … archive-page",
        egress="direct",
        endpoint=None,
        image_digest=IMAGE.digest,
        exit_status=0,
    )

    summary = await ingest(store, run, records, artifact_dir=tmp_path / "artifacts")

    assert summary.new_entities == ()
    page = await store.get_entity(inputs[0].id)
    assert page.attributes["archive_timestamp"] == "2026-12-20T04:05:05Z"
    assert page.attributes["archive_url"] == (
        "https://web.archive.org/web/20261220040505/https://example.com/"
    )


def test_the_image_smoke_test_replays_into_records_the_committed_schema_accepts(
    tmp_path: Path,
) -> None:
    # .github/workflows/images.yml runs the image on the same fixture and checks the same.
    smoke = json.loads(SMOKE.read_text())
    stdin = AdapterInput.model_validate(smoke["input"]).model_dump_json()

    tool = FakeTrafilatura()
    printed = output(
        stdin, tmp_path, trafilatura=tool, ADAPTER_REPLAY=str(FIXTURES / smoke["replay"])
    )
    assert tool.calls == []

    validator = Draft202012Validator(json.loads(SCHEMA.read_text()))
    lines = [json.loads(line) for line in printed.splitlines()]
    assert [error.message for line in lines for error in validator.iter_errors(line)] == []
    assert [line["kind"] for line in lines].count("entity") == 1
    assert smoke["tool"] == ["/opt/venv/bin/trafilatura", "--version"]


def test_a_request_the_replay_has_no_answer_for_fails_the_run(tmp_path: Path) -> None:
    with pytest.raises(wrapper.WrapperError, match="no recorded answer"):
        replay(adapter_input("https://example.org/"), tmp_path)


def test_a_missing_replay_file_fails_the_run(tmp_path: Path) -> None:
    with pytest.raises(wrapper.WrapperError, match="could not read ADAPTER_REPLAY"):
        records_of(adapter_input(PAGE), tmp_path, ADAPTER_REPLAY=str(tmp_path / "nope.json"))


# --- What the wrapper asks the Internet Archive ----------------------------------------------


def test_the_cdx_query_asks_for_the_newest_capture_with_status_200_and_an_html_type() -> None:
    from urllib.parse import parse_qsl, urlsplit

    url = wrapper.cdx_url("https://acme.example/team?lang=en")

    parts = urlsplit(url)
    assert (
        f"{parts.scheme}://{parts.netloc}{parts.path}" == "https://web.archive.org/cdx/search/cdx"
    )
    assert parse_qsl(parts.query) == [
        ("url", "https://acme.example/team?lang=en"),
        ("output", "json"),
        ("fl", "timestamp,original,mimetype,statuscode,digest,length"),
        ("filter", "statuscode:200"),
        ("filter", r"mimetype:(text/html|application/xhtml\+xml)"),
        ("limit", "-1"),
    ]


def test_urls_are_read_one_request_at_a_time_in_input_order(tmp_path: Path) -> None:
    other = "https://example.org/about"
    other_capture = "https://web.archive.org/web/20250101000000id_/https://example.org/about"
    cdx = json.dumps(
        [
            ["timestamp", "original", "mimetype", "statuscode", "digest", "length"],
            ["20250101000000", other, "text/html", "200", "X", "1"],
        ]
    ).encode()
    network = FakeNetwork(
        {
            **found(),
            wrapper.cdx_url(other): [ok(cdx, "application/json")],
            other_capture: [ok(HTML)],
        }
    )

    output(adapter_input(PAGE, other), tmp_path, fetch=network)

    assert network.urls == [wrapper.cdx_url(PAGE), CAPTURE, wrapper.cdx_url(other), other_capture]
    assert {timeout for _, timeout in network.requests} == {30}


def test_a_compressed_cdx_answer_is_decompressed_and_kept_decompressed(tmp_path: Path) -> None:
    import gzip

    cdx = ok(gzip.compress(CDX_FOUND), "application/json", content_encoding="gzip")
    network = FakeNetwork({**found(), wrapper.cdx_url(PAGE): [cdx]})

    records = records_of(adapter_input(PAGE), tmp_path, fetch=network)

    assert len(entities(records)) == 1
    assert (tmp_path / "artifacts" / "e1-cdx.json").read_bytes() == CDX_FOUND


def test_the_newest_listed_capture_wins_even_when_the_server_lists_several() -> None:
    body = json.dumps(
        [
            ["timestamp", "original", "mimetype", "statuscode"],
            ["20240101000000", PAGE, "text/html", "200"],
            ["20260101000000", PAGE, "text/html", "200"],
            ["20270101000000", PAGE, "image/png", "200"],
            ["20280101000000", PAGE, "text/html", "404"],
            ["20250101000000", PAGE, "application/xhtml+xml", "200"],
        ]
    ).encode()

    assert wrapper.newest_capture(body) == wrapper.Capture("20260101000000", PAGE)


def test_a_url_without_a_capture_keeps_only_the_cdx_answer(tmp_path: Path) -> None:
    network = FakeNetwork({wrapper.cdx_url(PAGE): [ok(CDX_EMPTY, "application/json")]})
    trafilatura = FakeTrafilatura()

    records = records_of(adapter_input(PAGE), tmp_path, fetch=network, trafilatura=trafilatura)

    assert entities(records) == []
    assert outcomes(records) == {}
    assert [r.path for r in records if isinstance(r, ArtifactRecord)] == ["e1-cdx.json"]
    assert trafilatura.calls == []


def test_a_redirect_to_a_nearby_capture_is_followed_and_its_timestamp_recorded(
    tmp_path: Path,
) -> None:
    nearby = "/web/20261220040600id_/https://example.com/"
    network = FakeNetwork(
        {
            **found(),
            CAPTURE: [status(302, location=nearby)],
            f"https://web.archive.org{nearby}": [ok(HTML)],
        }
    )

    records = records_of(adapter_input(PAGE), tmp_path, fetch=network)

    [entity] = entities(records)
    assert entity.attributes["archive_timestamp"] == "2026-12-20T04:06:00Z"
    assert entity.attributes["archive_url"] == (
        "https://web.archive.org/web/20261220040600/https://example.com/"
    )


@pytest.mark.parametrize(
    "location",
    [
        "https://example.com/",
        "/web/20261320040600id_/https://example.com/",
        "/web/20261220040600id_/https://example.org/",
        "/web/20261220040600id_/https://example.com/different",
    ],
)
def test_a_redirect_away_from_the_capture_fails_the_subject(tmp_path: Path, location: str) -> None:
    network = FakeNetwork({**found(), CAPTURE: [status(302, location=location)]})

    records = records_of(adapter_input(PAGE), tmp_path, fetch=network)

    assert outcomes(records) == {"e1": "failed"}
    assert network.urls == [wrapper.cdx_url(PAGE), CAPTURE]


def test_a_capture_that_isnt_html_fails_the_subject(tmp_path: Path) -> None:
    network = FakeNetwork({**found(), CAPTURE: [ok(b"%PDF", "application/pdf")]})

    records = records_of(adapter_input(PAGE), tmp_path, fetch=network)

    assert outcomes(records) == {"e1": "failed"}
    assert [r for r in records if isinstance(r, ArtifactRecord)] == []


def test_an_xhtml_capture_is_kept_as_xhtml(tmp_path: Path) -> None:
    network = FakeNetwork({**found(), CAPTURE: [ok(HTML, "application/xhtml+xml")]})

    records = records_of(adapter_input(PAGE), tmp_path, fetch=network)

    paths = {r.path: r.media_type for r in records if isinstance(r, ArtifactRecord)}
    assert paths["e1-capture.xhtml"] == "application/xhtml+xml"


def test_a_capture_larger_than_5_mb_fails_the_subject(tmp_path: Path) -> None:
    big = b"x" * (wrapper.MAX_BODY_BYTES + 1)
    network = FakeNetwork({**found(), CAPTURE: [ok(big)]})

    records = records_of(adapter_input(PAGE), tmp_path, fetch=network)

    assert outcomes(records) == {"e1": "failed"}


def test_a_capture_that_decompresses_past_5_mb_fails_the_subject(tmp_path: Path) -> None:
    import gzip

    bomb = gzip.compress(b"\0" * (wrapper.MAX_BODY_BYTES + 1))
    network = FakeNetwork({**found(), CAPTURE: [ok(bomb, content_encoding="gzip")]})

    records = records_of(adapter_input(PAGE), tmp_path, fetch=network)

    assert outcomes(records) == {"e1": "failed"}


def test_a_url_that_isnt_http_fails_only_that_subject(tmp_path: Path) -> None:
    network = FakeNetwork(found())

    records = records_of(adapter_input("ftp://example.com/file", PAGE), tmp_path, fetch=network)

    assert outcomes(records) == {"e1": "failed"}
    assert [e.value for e in entities(records)] == [PAGE]


def test_a_page_trafilatura_finds_no_text_in_is_recorded_without_text_or_title(
    tmp_path: Path,
) -> None:
    records = records_of(
        adapter_input(PAGE),
        tmp_path,
        fetch=FakeNetwork(found()),
        trafilatura=FakeTrafilatura(b""),
    )

    [entity] = entities(records)
    assert "archive_title" not in entity.attributes
    paths = [r.path for r in records if isinstance(r, ArtifactRecord)]
    assert paths == ["e1-cdx.json", "e1-capture.html"]


def test_a_trafilatura_failure_fails_the_subject(tmp_path: Path) -> None:
    records = records_of(
        adapter_input(PAGE),
        tmp_path,
        fetch=FakeNetwork(found()),
        trafilatura=FakeTrafilatura(returncode=1),
    )

    assert outcomes(records) == {"e1": "failed"}
    assert entities(records) == []


# --- Text extraction, shared in approach with fetch-page -------------------------------------


def test_extract_text_returns_trafilaturas_text_and_title() -> None:
    extracted = wrapper.extract_text(HTML, timeout=5, trafilatura=FakeTrafilatura())

    assert extracted == wrapper.ExtractedText(
        text=json.loads(TRAFILATURA_OUTPUT)["text"], title="Example Domain", raw=TRAFILATURA_OUTPUT
    )


@pytest.mark.parametrize(
    "stdout",
    [b"", b"  \n", b'{"text": "", "title": "Empty"}'],
)
def test_extract_text_finds_nothing_in_an_empty_result(stdout: bytes) -> None:
    assert wrapper.extract_text(HTML, timeout=5, trafilatura=FakeTrafilatura(stdout)) is None


def test_extract_text_drops_a_blank_title() -> None:
    fake = FakeTrafilatura(b'{"text": "Body", "title": "  "}')

    assert wrapper.extract_text(HTML, timeout=5, trafilatura=fake) == wrapper.ExtractedText(
        text="Body", title=None, raw=b'{"text": "Body", "title": "  "}'
    )


@pytest.mark.parametrize("stdout", [b"not json", b"[]", b'{"title": "x"}'])
def test_extract_text_refuses_output_it_cant_read(stdout: bytes) -> None:
    with pytest.raises(wrapper.ExtractionError):
        wrapper.extract_text(HTML, timeout=5, trafilatura=FakeTrafilatura(stdout))


def test_extract_text_reports_a_timeout() -> None:
    def slow(argv: Sequence[str], page: bytes, timeout: float) -> object:
        raise subprocess.TimeoutExpired(argv, timeout)

    with pytest.raises(wrapper.ExtractionError, match="longer than 5s"):
        wrapper.extract_text(HTML, timeout=5, trafilatura=slow)


# --- Rate limits and retries -----------------------------------------------------------------


def test_a_429_is_retried_after_the_wait_retry_after_asks_for(tmp_path: Path) -> None:
    cdx = wrapper.cdx_url(PAGE)
    network = FakeNetwork(
        {**found(), cdx: [status(429, retry_after="7"), ok(CDX_FOUND, "application/json")]}
    )
    clock = Clock()

    records = records_of(adapter_input(PAGE), tmp_path, fetch=network, clock=clock)

    assert clock.slept == [7.0]
    assert network.urls == [cdx, cdx, CAPTURE]
    assert outcomes(records) == {}
    assert len(entities(records)) == 1


def test_a_retry_after_date_counts_from_the_answers_date() -> None:
    headers = {
        "retry-after": "Sun, 20 Dec 2026 12:00:30 GMT",
        "date": "Sun, 20 Dec 2026 12:00:00 GMT",
    }

    assert wrapper.retry_after(headers) == 30.0
    assert wrapper.retry_after({"retry-after": "Sat, 01 Jan 2000 00:00:00 GMT"}) == 0
    assert wrapper.retry_after({"retry-after": "soon"}) is None


def test_without_retry_after_a_5xx_is_retried_with_growing_backoff(tmp_path: Path) -> None:
    cdx = wrapper.cdx_url(PAGE)
    answers = [status(502), status(500), status(504), ok(CDX_FOUND, "application/json")]
    network = FakeNetwork({**found(), cdx: answers})
    clock = Clock()

    records = records_of(adapter_input(PAGE), tmp_path, fetch=network, clock=clock)

    assert clock.slept == [5.0, 10.0, 20.0]
    assert outcomes(records) == {}


@pytest.mark.parametrize("code", [429, 500, 502, 503, 504, 599])
def test_a_persistent_limit_rate_limits_the_subject_and_every_one_after_it(
    tmp_path: Path,
    code: int,
) -> None:
    other = "https://example.org/"
    network = FakeNetwork(
        {
            wrapper.cdx_url(PAGE): [status(code)],
            wrapper.cdx_url(other): [ok(CDX_EMPTY, "application/json")],
        }
    )
    clock = Clock()

    records = records_of(adapter_input(PAGE, other), tmp_path, fetch=network, clock=clock)

    assert outcomes(records) == {"e1": "rate_limited", "e2": "rate_limited"}
    assert network.urls == [wrapper.cdx_url(PAGE)] * wrapper.MAX_ATTEMPTS
    assert clock.slept == [5.0, 10.0, 20.0]


def test_subjects_read_before_a_persistent_limit_keep_their_records(tmp_path: Path) -> None:
    other = "https://example.org/"
    network = FakeNetwork({**found(), wrapper.cdx_url(other): [status(503)]})

    records = records_of(adapter_input(PAGE, other), tmp_path, fetch=network)

    assert outcomes(records) == {"e2": "rate_limited"}
    assert [e.value for e in entities(records)] == [PAGE]


def test_a_retry_after_beyond_two_minutes_is_a_persistent_limit_without_waiting(
    tmp_path: Path,
) -> None:
    network = FakeNetwork({wrapper.cdx_url(PAGE): [status(429, retry_after="3600")]})
    clock = Clock()

    records = records_of(adapter_input(PAGE), tmp_path, fetch=network, clock=clock)

    assert outcomes(records) == {"e1": "rate_limited"}
    assert clock.slept == []
    assert len(network.requests) == 1


def test_a_limit_on_the_capture_is_a_limit_too(tmp_path: Path) -> None:
    network = FakeNetwork({**found(), CAPTURE: [status(429, retry_after="1")]})

    records = records_of(adapter_input(PAGE), tmp_path, fetch=network)

    assert outcomes(records) == {"e1": "rate_limited"}


def test_network_errors_are_retried_and_then_fail_the_subject(tmp_path: Path) -> None:
    network = FakeNetwork({wrapper.cdx_url(PAGE): [ConnectionResetError("reset")]})
    clock = Clock()

    records = records_of(adapter_input(PAGE), tmp_path, fetch=network, clock=clock)

    assert outcomes(records) == {"e1": "failed"}
    assert len(network.requests) == wrapper.MAX_ATTEMPTS


def test_a_4xx_from_the_cdx_api_fails_the_subject_without_retrying(tmp_path: Path) -> None:
    network = FakeNetwork({wrapper.cdx_url(PAGE): [status(403)]})

    records = records_of(adapter_input(PAGE), tmp_path, fetch=network)

    assert outcomes(records) == {"e1": "failed"}
    assert len(network.requests) == 1


def test_no_wait_runs_past_the_runs_time_budget(tmp_path: Path) -> None:
    network = FakeNetwork({wrapper.cdx_url(PAGE): [status(429, retry_after="20")]})
    clock = Clock()

    records = records_of(
        adapter_input(PAGE, settings={"timeout_seconds": 30}),
        tmp_path,
        fetch=network,
        clock=clock,
    )

    assert outcomes(records) == {"e1": "rate_limited"}
    assert clock.slept == [20.0]


def test_subjects_left_when_the_time_budget_runs_out_fail(tmp_path: Path) -> None:
    clock = Clock()

    class SlowTrafilatura(FakeTrafilatura):
        @override
        def __call__(
            self, argv: Sequence[str], page: bytes, timeout: float
        ) -> subprocess.CompletedProcess[bytes]:
            clock.now += 100
            return super().__call__(argv, page, timeout)

    network = FakeNetwork(found())

    records = records_of(
        adapter_input(PAGE, "https://example.org/", settings={"timeout_seconds": 50}),
        tmp_path,
        fetch=network,
        trafilatura=SlowTrafilatura(),
        clock=clock,
    )

    assert outcomes(records) == {"e2": "failed"}
    assert network.urls == [wrapper.cdx_url(PAGE), CAPTURE]


@pytest.mark.parametrize("value", [0, -1, "60", True, float("inf")])
def test_an_invalid_timeout_setting_fails_the_run(value: object, tmp_path: Path) -> None:
    with pytest.raises(wrapper.WrapperError, match="timeout_seconds"):
        records_of(
            adapter_input(PAGE, settings={"timeout_seconds": value}),
            tmp_path,
            fetch=FakeNetwork({}),
        )


# --- Input, manifest and image ---------------------------------------------------------------


def test_input_that_isnt_a_url_fails_the_run(tmp_path: Path) -> None:
    stdin = json.dumps(
        {
            "contract_version": "1.2",
            "inputs": [{"id": "e1", "type": "domain", "value": "example.com"}],
            "settings": {},
        }
    )

    with pytest.raises(wrapper.WrapperError, match="takes URLs, not domain"):
        records_of(stdin, tmp_path, fetch=FakeNetwork({}))


def test_another_contract_major_fails_the_run(tmp_path: Path) -> None:
    stdin = json.dumps({"contract_version": "2.0", "inputs": [], "settings": {}})

    with pytest.raises(wrapper.WrapperError, match=r"contract version 2\.0"):
        records_of(stdin, tmp_path, fetch=FakeNetwork({}))


def test_the_manifest_takes_urls_to_urls_passively_in_batches_behind_a_proxy() -> None:
    manifest = read_manifest_file(ADAPTER / "manifest.toml")

    assert (manifest.accepts, manifest.produces) == ([EntityType.URL], [EntityType.URL])
    assert (manifest.scope, manifest.batch, manifest.proxy) == (AdapterScope.PASSIVE, True, True)
    assert manifest.required_keys == []


def test_the_dockerfiles_trafilatura_version_is_the_one_requirements_txt_pins() -> None:
    dockerfile = (ADAPTER / "Dockerfile").read_text()
    [version] = [
        line.removeprefix("ARG TOOL_VERSION=")
        for line in dockerfile.splitlines()
        if line.startswith("ARG TOOL_VERSION=")
    ]
    requirements = (ADAPTER / "requirements.txt").read_text().splitlines()

    assert f"trafilatura=={version} \\" in requirements
    assert version == VERSION


# --- Proxies ---------------------------------------------------------------------------------


def test_an_http_proxy_tunnels_to_the_archive_with_its_credentials() -> None:
    proxy = wrapper.parse_proxy("http://us%40er:p%3Ass@10.0.0.2:3128")

    connection = wrapper._connection("web.archive.org", 443, proxy, 30)

    assert (connection.host, connection.port) == ("10.0.0.2", 3128)
    assert (connection._tunnel_host, connection._tunnel_port) == ("web.archive.org", 443)
    assert connection._tunnel_headers["Proxy-Authorization"] == "Basic dXNAZXI6cDpzcw=="


def test_a_socks5h_proxy_gets_the_host_name_to_resolve() -> None:
    proxy = wrapper.parse_proxy("socks5h://10.0.0.2:9050")

    assert proxy == wrapper.Proxy("socks5h", "10.0.0.2", 9050, None, None)
    connection = wrapper._connection("web.archive.org", 443, proxy, 30)
    assert (connection.host, connection.port) == ("web.archive.org", 443)


@pytest.mark.parametrize(
    "value",
    [
        "https://user:hunter2@proxy.example:443",
        "socks5://user:hunter2@proxy.example:1080",
        "user:hunter2@proxy.example",
        "http://user:hunter2@proxy.example:99999",
        "http://user:hunter2@proxy.example\n",
    ],
)
def test_a_proxy_the_wrapper_cant_use_is_refused_without_leaking_credentials(
    value: str, tmp_path: Path
) -> None:
    with pytest.raises(wrapper.WrapperError) as raised:
        records_of(adapter_input(PAGE), tmp_path, ADAPTER_PROXY=value)

    assert "hunter2" not in str(raised.value)
    assert "proxy.example" not in str(raised.value)


class SocksServer:
    """The proxy's end of a socket pair: checks the handshake and answers it."""

    def __init__(self, sock: socket.socket, *, method: int = 0, reply: int = 0) -> None:
        self.sock = sock
        self.method = method
        self.reply = reply
        self.received: list[bytes] = []
        self.thread = threading.Thread(target=self.serve)
        self.thread.start()

    def read(self, size: int) -> bytes:
        data = b""
        while len(data) < size:
            data += self.sock.recv(size - len(data))
        self.received.append(data)
        return data

    def serve(self) -> None:
        _, count = self.read(2)
        self.read(count)
        self.sock.sendall(bytes([5, self.method]))
        if self.method == 2:
            _, user_length = self.read(2)
            self.read(user_length)
            (password_length,) = self.read(1)
            self.read(password_length)
            self.sock.sendall(b"\x01\x00")
        elif self.method == 0xFF:
            return
        *_, length = self.read(5)
        self.read(length + 2)
        self.sock.sendall(bytes([5, self.reply, 0, 1, 10, 0, 0, 2, 0x1F, 0x90]))


def test_socks5_connect_sends_the_host_name_for_the_proxy_to_resolve() -> None:
    client, server = socket.socketpair()
    with client, server:
        proxy = SocksServer(server)
        wrapper.socks5_connect(client, "web.archive.org", 443, None, None)
        proxy.thread.join()

    assert proxy.received == [
        b"\x05\x01",
        b"\x00",
        b"\x05\x01\x00\x03\x0f",
        b"web.archive.org\x01\xbb",
    ]


def test_socks5_connect_authenticates_with_the_proxys_credentials() -> None:
    client, server = socket.socketpair()
    with client, server:
        proxy = SocksServer(server, method=2)
        wrapper.socks5_connect(client, "web.archive.org", 443, "user", "secret")
        proxy.thread.join()

    assert proxy.received[:2] == [b"\x05\x02", b"\x00\x02"]
    assert proxy.received[2:6] == [b"\x01\x04", b"user", b"\x06", b"secret"]


@pytest.mark.parametrize(("method", "reply"), [(0xFF, 0), (0, 5)])
def test_socks5_connect_reports_a_refusal_without_naming_the_proxy(method: int, reply: int) -> None:
    client, server = socket.socketpair()
    with client, server:
        proxy = SocksServer(server, method=method, reply=reply)
        with pytest.raises(wrapper.ProxyError, match="SOCKS proxy") as raised:
            wrapper.socks5_connect(client, "web.archive.org", 443, None, None)
        proxy.thread.join()

    assert isinstance(raised.value, OSError)


# --- Fixtures --------------------------------------------------------------------------------


@pytest.fixture
async def store(tmp_path: Path) -> AsyncIterator[Store]:
    project = tmp_path / "project"
    project.mkdir()
    async with await Store.open(project) as store:
        async with store.write() as tx:
            await tx.add_investigation("acme")
        yield store


async def seed(store: Store, value: str) -> InputEntity:
    async with store.write() as tx:
        evidence = await tx.record_evidence(AnalystInput("acme", f"seed {value}"))
        stored = await tx.upsert_entity(Entity(type=EntityType.URL, value=value), evidence=evidence)
    return InputEntity(id=stored.id, type=EntityType.URL, value=value)
