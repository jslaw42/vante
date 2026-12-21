"""The fetch-page adapter's wrapper: web pages to contract records (ADR-0020, ADR-0033).

The wrapper runs inside the image, so these tests call it in-process: recorded responses are
replayed from `tests/fixtures/fetch-page/`, fakes stand in for the network, the resolver and
trafilatura, and nothing sleeps. The few tests of the wrapper's own HTTP client talk to a
server on the other end of a socket pair.
"""

import gzip
import hashlib
import importlib
import io
import itertools
import json
import socket
import subprocess
import threading
from collections.abc import AsyncIterator, Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from jsonschema import Draft202012Validator

from vante.adapters.base import AdapterScope, InputEntity
from vante.adapters.images import PinnedImage
from vante.adapters.manifest import read_manifest_file
from vante.config import FetchPageSettings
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
wrapper: ModuleType = importlib.import_module("adapters.fetch-page.wrapper")

ADAPTER = Path(__file__).parents[1] / "adapters" / "fetch-page"
FIXTURES = Path(__file__).parent / "fixtures" / "fetch-page"
REPLAY = FIXTURES / "replay.json"
SMOKE = FIXTURES / "smoke.json"
TRAFILATURA_OUTPUT = (FIXTURES / "trafilatura-example.com.json").read_bytes()
SCHEMA = Path(__file__).parents[1] / "src" / "vante" / "schema" / "contract.schema.json"
VERSION = "2.4.0"
IMAGE = PinnedImage(
    repository="ghcr.io/jslaw42/vante-adapter-fetch-page",
    tag=f"{VERSION}-0123456789ab",
    digest="sha256:" + "ab" * 32,
)

PAGE = "https://example.com/"
REDIRECTING = "http://iana.org/"
IANA = "https://www.iana.org/"
TEAM = "https://acme.example/team"
PUBLIC = "93.184.215.14"
HTML = b"<html><head><title>Team</title></head><body><p>Jane Doe runs Acme.</p></body></html>"


def adapter_input(
    *urls: str,
    settings: dict[str, object] | None = None,
    subject_hosts: list[str] | None = None,
) -> str:
    data: dict[str, object] = {
        "contract_version": CONTRACT_VERSION,
        "inputs": [
            {"id": f"e{number}", "type": "url", "value": url}
            for number, url in enumerate(urls, start=1)
        ],
        "settings": {} if settings is None else settings,
    }
    if subject_hosts is not None:
        data["subject_hosts"] = subject_hosts
    return json.dumps(data)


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


class Clock:
    """A monotonic clock that only moves when the wrapper sleeps or a fake says so."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


type Answer = object
"""A `wrapper.Response`, or an exception to raise."""


class FakeNetwork:
    """Answers each URL from a script of responses, in order, and records the requests."""

    def __init__(
        self,
        script: dict[str, list[Answer]],
        *,
        clock: Clock | None = None,
        takes: float = 0.0,
    ) -> None:
        self.script = {url: list(answers) for url, answers in script.items()}
        self.requests: list[Any] = []
        self.clock = clock
        self.takes = takes

    def __call__(self, request: Any) -> object:
        self.requests.append(request)
        if self.clock is not None:
            self.clock.now += self.takes
        answers = self.script.get(request.url)
        assert answers is not None, f"unexpected request for {request.url}"
        answer = answers.pop(0) if len(answers) > 1 else answers[0]
        if isinstance(answer, BaseException):
            raise answer
        return answer

    @property
    def urls(self) -> list[str]:
        return [request.url for request in self.requests]


class FakeResolver:
    """Answers host names from a table, and records the lookups."""

    def __init__(self, table: dict[str, list[str]] | None = None) -> None:
        self.table = table or {}
        self.lookups: list[str] = []

    def __call__(self, host: str, port: int) -> list[str]:
        del port
        self.lookups.append(host)
        if host not in self.table:
            raise OSError("no such host")
        return self.table[host]


def public(*hosts: str) -> FakeResolver:
    """Every host in `hosts` resolves to one public address."""
    return FakeResolver({host: [PUBLIC] for host in hosts})


def page(
    body: bytes = HTML, content_type: str = "text/html; charset=utf-8", **headers: str
) -> object:
    named = {name.replace("_", "-"): value for name, value in headers.items()}
    return wrapper.Response(200, {"content-type": content_type, **named}, body)


def status(code: int, **headers: str) -> object:
    return wrapper.Response(code, {name.replace("_", "-"): v for name, v in headers.items()}, b"")


def redirect(location: str, code: int = 302, **headers: str) -> object:
    return status(code, location=location, **headers)


def run_wrapper(
    stdin: str,
    tmp_path: Path,
    *,
    fetch: Callable[[object], object] | None = None,
    resolve: Callable[[str, int], list[str]] | None = None,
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
        resolve=resolve,
        trafilatura=trafilatura or FakeTrafilatura(),
        sleep=clock.sleep,
        clock=clock,
    )
    return stdout.getvalue()


def records_of(
    stdin: str,
    tmp_path: Path,
    *,
    fetch: Callable[[object], object] | None = None,
    resolve: Callable[[str, int], list[str]] | None = None,
    trafilatura: FakeTrafilatura | None = None,
    clock: Clock | None = None,
    **env: str,
) -> list[ContractRecord]:
    printed = run_wrapper(
        stdin,
        tmp_path,
        fetch=fetch,
        resolve=resolve,
        trafilatura=trafilatura,
        clock=clock,
        **env,
    )
    return [parse_record(line) for line in printed.splitlines()]


def replay(stdin: str, tmp_path: Path) -> list[ContractRecord]:
    return records_of(stdin, tmp_path, ADAPTER_REPLAY=str(REPLAY))


def outcomes(records: list[ContractRecord]) -> dict[str, str]:
    return {str(r.subject): r.status for r in records if isinstance(r, SubjectOutcomeRecord)}


def entities(records: list[ContractRecord]) -> list[EntityRecord]:
    return [r for r in records if isinstance(r, EntityRecord)]


def artifacts_of(records: list[ContractRecord]) -> dict[str, str]:
    return {r.path: r.media_type for r in records if isinstance(r, ArtifactRecord)}


def exchange(tmp_path: Path, subject: str = "e1") -> dict[str, Any]:
    return json.loads((tmp_path / "artifacts" / f"{subject}-exchange.json").read_text())


# --- Golden tests over recorded responses ----------------------------------------------------


def test_the_output_starts_with_a_header_naming_fetch_page_and_the_image_version(
    tmp_path: Path,
) -> None:
    records = replay(adapter_input(PAGE, REDIRECTING), tmp_path)

    assert records[0] == HeaderRecord.model_validate(
        {"contract_version": "1.2", "adapter": {"name": "fetch-page", "version": VERSION}}
    )


def test_the_page_is_recorded_on_its_url_with_status_content_type_title_and_user_agent(
    tmp_path: Path,
) -> None:
    records = replay(adapter_input(PAGE), tmp_path)

    [entity] = entities(records)
    assert (entity.type, entity.value) == (EntityType.URL, PAGE)
    assert entity.attributes == {
        "fetch_status": 200,
        "fetch_content_type": "text/html",
        "fetch_title": "Example Domain",
        "fetch_user_agent": wrapper.DEFAULT_USER_AGENT,
    }
    assert outcomes(records) == {}


def test_the_exchange_the_page_and_its_text_are_kept_as_artifacts(tmp_path: Path) -> None:
    records = replay(adapter_input(PAGE), tmp_path)

    artifacts = {r.path: r for r in records if isinstance(r, ArtifactRecord)}
    assert {path: a.media_type for path, a in artifacts.items()} == {
        "e1-exchange.json": "application/json",
        "e1-page.html": "text/html",
        "e1-trafilatura.json": "application/json",
        "e1-text.txt": "text/plain",
    }
    expected = {
        "e1-page.html": gzip.decompress((FIXTURES / "example.com.html.gz").read_bytes()),
        "e1-trafilatura.json": TRAFILATURA_OUTPUT,
        "e1-text.txt": json.loads(TRAFILATURA_OUTPUT)["text"].encode(),
    }
    for path, content in expected.items():
        assert (tmp_path / "artifacts" / path).read_bytes() == content
    for path, artifact in artifacts.items():
        content = (tmp_path / "artifacts" / path).read_bytes()
        assert artifact.sha256 == hashlib.sha256(content).hexdigest()


def test_the_exchange_records_the_user_agent_and_every_hop(tmp_path: Path) -> None:
    replay(adapter_input(REDIRECTING), tmp_path)

    recorded = exchange(tmp_path)
    assert recorded["url"] == REDIRECTING
    assert recorded["request_headers"] == {
        "User-Agent": wrapper.DEFAULT_USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.1",
        "Accept-Encoding": "gzip",
        "Connection": "close",
    }
    hops = recorded["hops"]
    assert isinstance(hops, list)
    assert [(hop["url"], hop["status"]) for hop in hops] == [(REDIRECTING, 301), (IANA, 200)]
    assert hops[0]["headers"]["location"] == IANA
    assert "refused" not in recorded


def test_a_redirected_page_is_recorded_on_its_final_url_and_named_on_the_input(
    tmp_path: Path,
) -> None:
    records = replay(adapter_input(REDIRECTING), tmp_path)

    [asked, final] = entities(records)
    assert (asked.value, asked.attributes) == (REDIRECTING, {"fetch_redirected_to": IANA})
    assert final.value == IANA
    assert final.attributes == {
        "fetch_status": 200,
        "fetch_content_type": "text/html",
        "fetch_title": "Internet Assigned Numbers Authority",
        "fetch_user_agent": wrapper.DEFAULT_USER_AGENT,
    }


def test_trafilatura_reads_the_decompressed_page_as_json_with_metadata(tmp_path: Path) -> None:
    trafilatura = FakeTrafilatura()

    run_wrapper(
        adapter_input(TEAM),
        tmp_path,
        fetch=FakeNetwork({TEAM: [page(gzip.compress(HTML), content_encoding="gzip")]}),
        resolve=public("acme.example"),
        trafilatura=trafilatura,
    )

    [(argv, given, timeout)] = trafilatura.calls
    assert argv == ["/opt/venv/bin/trafilatura", "--output-format", "json", "--with-metadata"]
    assert given == HTML
    assert timeout == 60


async def test_the_records_pass_ingest_into_a_store(store: Store, tmp_path: Path) -> None:
    inputs = [await seed(store, PAGE), await seed(store, REDIRECTING)]
    stdin = AdapterInput.model_validate(
        {"inputs": [{"id": str(i.id), "type": "url", "value": i.value} for i in inputs]}
    ).model_dump_json()
    records = replay(stdin, tmp_path)
    now = datetime.now(UTC)
    run = AdapterRunMetadata(
        manifest=read_manifest_file(ADAPTER / "manifest.toml").adapter_manifest(
            "fetch-page", IMAGE
        ),
        inputs=inputs,
        investigation="acme",
        started_at=now,
        ended_at=now,
        command="docker run … fetch-page",
        egress="direct",
        endpoint=None,
        image_digest=IMAGE.digest,
        exit_status=0,
    )

    summary = await ingest(store, run, records, artifact_dir=tmp_path / "artifacts")

    example = await store.get_entity(inputs[0].id)
    assert example.attributes["fetch_title"] == "Example Domain"
    assert (await store.get_entity(inputs[1].id)).attributes == {"fetch_redirected_to": IANA}
    [new] = [await store.get_entity(e) for e in summary.new_entities]
    assert (new.value, new.attributes["fetch_status"]) == (IANA, 200)


def test_the_image_smoke_test_replays_into_records_the_committed_schema_accepts(
    tmp_path: Path,
) -> None:
    # .github/workflows/images.yml runs the image on the same fixture and checks the same.
    smoke = json.loads(SMOKE.read_text())
    stdin = AdapterInput.model_validate(smoke["input"]).model_dump_json()

    tool = FakeTrafilatura()
    printed = run_wrapper(
        stdin, tmp_path, trafilatura=tool, ADAPTER_REPLAY=str(FIXTURES / smoke["replay"])
    )
    assert tool.calls == []

    validator = Draft202012Validator(json.loads(SCHEMA.read_text()))
    lines = [json.loads(line) for line in printed.splitlines()]
    assert [error.message for line in lines for error in validator.iter_errors(line)] == []
    assert [line["kind"] for line in lines].count("entity") == 3
    assert smoke["tool"] == ["/opt/venv/bin/trafilatura", "--version"]


def test_a_request_the_replay_has_no_answer_for_fails_the_run(tmp_path: Path) -> None:
    with pytest.raises(wrapper.WrapperError, match="no recorded answer"):
        replay(adapter_input("https://example.com/other"), tmp_path)


def test_a_host_the_replay_has_no_addresses_for_fails_the_run(tmp_path: Path) -> None:
    with pytest.raises(wrapper.WrapperError, match=r"no recorded addresses for example\.org"):
        replay(adapter_input("https://example.org/"), tmp_path)


def test_a_missing_replay_file_fails_the_run(tmp_path: Path) -> None:
    with pytest.raises(wrapper.WrapperError, match="could not read ADAPTER_REPLAY"):
        records_of(adapter_input(PAGE), tmp_path, ADAPTER_REPLAY=str(tmp_path / "nope.json"))


# --- Redirects, size, time and types ---------------------------------------------------------


def chain(length: int) -> dict[str, list[Answer]]:
    """A chain of `length` redirects from TEAM, ending in a page."""
    urls = [TEAM, *(f"https://acme.example/{hop}" for hop in range(1, length + 1))]
    script: dict[str, list[Answer]] = {
        url: [redirect(target)] for url, target in itertools.pairwise(urls)
    }
    script[urls[-1]] = [page()]
    return script


def test_five_redirects_are_followed(tmp_path: Path) -> None:
    network = FakeNetwork(chain(5))

    records = records_of(
        adapter_input(TEAM), tmp_path, fetch=network, resolve=public("acme.example")
    )

    assert outcomes(records) == {}
    assert len(network.urls) == 6
    assert entities(records)[-1].value == "https://acme.example/5"


def test_a_sixth_redirect_fails_the_subject(tmp_path: Path) -> None:
    network = FakeNetwork(chain(6))

    records = records_of(
        adapter_input(TEAM), tmp_path, fetch=network, resolve=public("acme.example")
    )

    assert outcomes(records) == {"e1": "failed"}
    assert entities(records) == []
    assert len(network.urls) == 6
    assert len(exchange(tmp_path)["hops"]) == 6


def test_a_relative_redirect_is_resolved_against_the_url_and_loses_its_fragment(
    tmp_path: Path,
) -> None:
    network = FakeNetwork(
        {TEAM: [redirect("../about?x=1#top")], "https://acme.example/about?x=1": [page()]}
    )

    records = records_of(
        adapter_input(TEAM), tmp_path, fetch=network, resolve=public("acme.example")
    )

    assert entities(records)[-1].value == "https://acme.example/about?x=1"


@pytest.mark.parametrize(
    "location", ["ftp://acme.example/team", "file:///etc/passwd", "javascript:alert(1)"]
)
def test_a_redirect_to_anything_but_http_or_https_is_refused(location: str, tmp_path: Path) -> None:
    network = FakeNetwork({TEAM: [redirect(location)]})

    records = records_of(
        adapter_input(TEAM), tmp_path, fetch=network, resolve=public("acme.example")
    )

    assert outcomes(records) == {"e1": "failed"}
    assert network.urls == [TEAM]
    assert "isn't an http or https URL" in str(exchange(tmp_path)["refused"])


def test_a_url_that_isnt_http_fails_only_that_subject(tmp_path: Path) -> None:
    network = FakeNetwork({TEAM: [page()]})

    records = records_of(
        adapter_input("ftp://acme.example/", TEAM),
        tmp_path,
        fetch=network,
        resolve=public("acme.example"),
    )

    assert outcomes(records) == {"e1": "failed"}
    assert [e.value for e in entities(records)] == [TEAM]


@pytest.mark.parametrize(
    "answer",
    [
        page(b"x" * (5 * 1024 * 1024 + 1)),
        page(b"", content_length=str(5 * 1024 * 1024 + 1)),
        page(gzip.compress(b"x" * (5 * 1024 * 1024 + 1)), content_encoding="gzip"),
    ],
    ids=["body", "content-length", "decompressed"],
)
def test_a_page_larger_than_5_mb_fails_the_subject(answer: object, tmp_path: Path) -> None:
    trafilatura = FakeTrafilatura()

    records = records_of(
        adapter_input(TEAM),
        tmp_path,
        fetch=FakeNetwork({TEAM: [answer]}),
        resolve=public("acme.example"),
        trafilatura=trafilatura,
    )

    assert outcomes(records) == {"e1": "failed"}
    assert list(artifacts_of(records)) == ["e1-exchange.json"]
    assert trafilatura.calls == []


def test_each_request_gets_what_is_left_of_the_fetchs_30_seconds(tmp_path: Path) -> None:
    clock = Clock()
    network = FakeNetwork(chain(2), clock=clock, takes=10)

    records_of(
        adapter_input(TEAM), tmp_path, fetch=network, resolve=public("acme.example"), clock=clock
    )

    assert [request.timeout for request in network.requests] == [30, 20, 10]


def test_a_fetch_that_takes_longer_than_30_seconds_fails_the_subject(tmp_path: Path) -> None:
    clock = Clock()
    network = FakeNetwork(chain(3), clock=clock, takes=10)

    records = records_of(
        adapter_input(TEAM), tmp_path, fetch=network, resolve=public("acme.example"), clock=clock
    )

    assert outcomes(records) == {"e1": "failed"}
    assert len(network.urls) == 3


@pytest.mark.parametrize("content_type", ["image/png", "application/pdf", "application/json", ""])
def test_a_page_that_isnt_html_xhtml_or_plain_text_fails_the_subject(
    content_type: str, tmp_path: Path
) -> None:
    records = records_of(
        adapter_input(TEAM),
        tmp_path,
        fetch=FakeNetwork({TEAM: [page(b"\x89PNG", content_type)]}),
        resolve=public("acme.example"),
    )

    assert outcomes(records) == {"e1": "failed"}
    assert entities(records) == []


def test_an_xhtml_page_is_kept_as_xhtml(tmp_path: Path) -> None:
    records = records_of(
        adapter_input(TEAM),
        tmp_path,
        fetch=FakeNetwork({TEAM: [page(HTML, "application/xhtml+xml")]}),
        resolve=public("acme.example"),
    )

    assert artifacts_of(records)["e1-page.xhtml"] == "application/xhtml+xml"
    assert entities(records)[0].attributes["fetch_content_type"] == "application/xhtml+xml"


def test_a_utf_8_plain_text_page_is_its_own_text(tmp_path: Path) -> None:
    trafilatura = FakeTrafilatura()
    text = "Jane Doe — Acme\n".encode()

    records = records_of(
        adapter_input(TEAM),
        tmp_path,
        fetch=FakeNetwork({TEAM: [page(text, "text/plain; charset=utf-8")]}),
        resolve=public("acme.example"),
        trafilatura=trafilatura,
    )

    assert artifacts_of(records) == {
        "e1-exchange.json": "application/json",
        "e1-page.txt": "text/plain",
    }
    assert (tmp_path / "artifacts" / "e1-page.txt").read_bytes() == text
    assert trafilatura.calls == []
    [entity] = entities(records)
    assert entity.attributes["fetch_content_type"] == "text/plain"
    assert "fetch_title" not in entity.attributes


def test_a_plain_text_page_in_another_charset_gets_its_text_as_utf_8(tmp_path: Path) -> None:
    raw = "Jürgen\n".encode("latin-1")

    records = records_of(
        adapter_input(TEAM),
        tmp_path,
        fetch=FakeNetwork({TEAM: [page(raw, "text/plain; charset=ISO-8859-1")]}),
        resolve=public("acme.example"),
    )

    assert artifacts_of(records) == {
        "e1-exchange.json": "application/json",
        "e1-page.txt": "application/octet-stream",
        "e1-text.txt": "text/plain",
    }
    assert (tmp_path / "artifacts" / "e1-page.txt").read_bytes() == raw
    assert (tmp_path / "artifacts" / "e1-text.txt").read_text() == "Jürgen\n"


@pytest.mark.parametrize("charset", ["idna", "undefined", "no-such-charset", "punycode"])
def test_a_plain_text_page_in_a_charset_that_cant_decode_text_is_read_as_utf_8(
    charset: str, tmp_path: Path
) -> None:
    records = records_of(
        adapter_input(TEAM),
        tmp_path,
        fetch=FakeNetwork({TEAM: [page(b"Jane\n", f"text/plain; charset={charset}")]}),
        resolve=public("acme.example"),
    )

    assert outcomes(records) == {}
    assert (tmp_path / "artifacts" / "e1-page.txt").read_bytes() == b"Jane\n"


def test_an_error_page_is_recorded_with_its_status(tmp_path: Path) -> None:
    missing = wrapper.Response(404, {"content-type": "text/html"}, HTML)

    records = records_of(
        adapter_input(TEAM),
        tmp_path,
        fetch=FakeNetwork({TEAM: [missing]}),
        resolve=public("acme.example"),
    )

    assert outcomes(records) == {}
    assert entities(records)[0].attributes["fetch_status"] == 404


def test_a_page_trafilatura_finds_no_text_in_is_recorded_without_text_or_title(
    tmp_path: Path,
) -> None:
    records = records_of(
        adapter_input(TEAM),
        tmp_path,
        fetch=FakeNetwork({TEAM: [page()]}),
        resolve=public("acme.example"),
        trafilatura=FakeTrafilatura(b""),
    )

    assert list(artifacts_of(records)) == ["e1-exchange.json", "e1-page.html"]
    [entity] = entities(records)
    assert "fetch_title" not in entity.attributes


def test_a_trafilatura_failure_fails_the_subject(tmp_path: Path) -> None:
    records = records_of(
        adapter_input(TEAM),
        tmp_path,
        fetch=FakeNetwork({TEAM: [page()]}),
        resolve=public("acme.example"),
        trafilatura=FakeTrafilatura(returncode=1),
    )

    assert outcomes(records) == {"e1": "failed"}
    assert entities(records) == []


def test_a_network_error_fails_only_that_subject(tmp_path: Path) -> None:
    other = "https://example.org/"
    network = FakeNetwork({TEAM: [ConnectionRefusedError()], other: [page()]})

    records = records_of(
        adapter_input(TEAM, other),
        tmp_path,
        fetch=network,
        resolve=public("acme.example", "example.org"),
    )

    assert outcomes(records) == {"e1": "failed"}
    assert [e.value for e in entities(records)] == [other]


def test_a_final_url_vante_wouldnt_take_is_left_out_and_its_page_recorded_on_the_input(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    final = "https://xn--zz.example/"
    network = FakeNetwork({TEAM: [redirect(final)], final: [page()]})

    records = records_of(
        adapter_input(TEAM),
        tmp_path,
        fetch=network,
        resolve=public("acme.example", "xn--zz.example"),
    )

    [asked] = entities(records)
    assert asked.attributes == {
        "fetch_redirected_to": final,
        "fetch_status": 200,
        "fetch_content_type": "text/html",
        "fetch_title": "Example Domain",
        "fetch_user_agent": wrapper.DEFAULT_USER_AGENT,
    }
    assert "vante wouldn't take it as a URL" in capsys.readouterr().err


# --- The destination check -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("address", "kind"),
    [
        ("127.0.0.1", "loopback"),
        ("::1", "loopback"),
        ("10.1.2.3", "private"),
        ("172.16.0.1", "private"),
        ("192.168.1.1", "private"),
        ("fc00::1", "private"),
        ("169.254.169.254", "link-local"),
        ("fe80::1", "link-local"),
        ("224.0.0.251", "multicast"),
        ("ff02::1", "multicast"),
        ("0.0.0.0", "private"),  # noqa: S104 - the address under test
        ("100.64.0.1", "non-global"),
        ("::ffff:10.0.0.1", "private"),
        ("64:ff9b::7f00:1", "loopback"),
        ("2002:a00:1::", "private"),
    ],
)
def test_under_direct_a_host_resolving_to_a_forbidden_address_is_refused(
    address: str, kind: str, tmp_path: Path
) -> None:
    network = FakeNetwork({})

    records = records_of(
        adapter_input(TEAM),
        tmp_path,
        fetch=network,
        resolve=FakeResolver({"acme.example": [address]}),
    )

    assert outcomes(records) == {"e1": "failed"}
    assert network.requests == []
    assert exchange(tmp_path)["refused"] == f"acme.example ({address}) is a {kind} address"


def test_under_direct_one_forbidden_address_among_public_ones_refuses_the_host(
    tmp_path: Path,
) -> None:
    network = FakeNetwork({})

    records = records_of(
        adapter_input(TEAM),
        tmp_path,
        fetch=network,
        resolve=FakeResolver({"acme.example": [PUBLIC, "10.0.0.1"]}),
    )

    assert outcomes(records) == {"e1": "failed"}
    assert network.requests == []


def test_under_direct_every_hop_is_checked(tmp_path: Path) -> None:
    internal = "http://intranet.acme.example/admin"
    network = FakeNetwork({TEAM: [redirect(internal)]})
    resolver = FakeResolver({"acme.example": [PUBLIC], "intranet.acme.example": ["10.0.0.5"]})

    records = records_of(adapter_input(TEAM), tmp_path, fetch=network, resolve=resolver)

    assert outcomes(records) == {"e1": "failed"}
    assert network.urls == [TEAM]
    assert resolver.lookups == ["acme.example", "intranet.acme.example"]
    assert exchange(tmp_path)["refused"] == (
        "intranet.acme.example (10.0.0.5) is a private address"
    )


def test_under_direct_the_request_connects_only_to_the_checked_addresses(tmp_path: Path) -> None:
    network = FakeNetwork({TEAM: [page()]})

    records_of(
        adapter_input(TEAM),
        tmp_path,
        fetch=network,
        resolve=FakeResolver({"acme.example": [PUBLIC, "2606:2800:220:1::1", PUBLIC]}),
    )

    [request] = network.requests
    assert request.addresses == (PUBLIC, "2606:2800:220:1::1")


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/",
        "http://[::1]:8080/",
        "http://169.254.169.254/latest/meta-data/",
        "http://2130706433/",
        "http://0x7f.1/",
        "http://127.1/",
    ],
)
@pytest.mark.parametrize("proxied", [False, True], ids=["direct", "proxy"])
def test_a_forbidden_ip_literal_is_refused_without_a_lookup(
    url: str, proxied: bool, tmp_path: Path
) -> None:
    network = FakeNetwork({})
    resolver = FakeResolver()
    proxy = "socks5h://10.0.0.2:1080" if proxied else ""

    records = records_of(
        adapter_input(url), tmp_path, fetch=network, resolve=resolver, ADAPTER_PROXY=proxy
    )

    assert outcomes(records) == {"e1": "failed"}
    assert network.requests == []
    assert resolver.lookups == []


def test_under_direct_a_host_that_doesnt_resolve_fails_the_subject(tmp_path: Path) -> None:
    records = records_of(
        adapter_input(TEAM), tmp_path, fetch=FakeNetwork({}), resolve=FakeResolver()
    )

    assert outcomes(records) == {"e1": "failed"}
    assert artifacts_of(records) == {}


@pytest.mark.parametrize("host", ["localhost", "LOCALHOST.", "api.localhost"])
def test_behind_a_proxy_localhost_is_refused(host: str, tmp_path: Path) -> None:
    network = FakeNetwork({})

    records = records_of(
        adapter_input(f"http://{host}:8080/"),
        tmp_path,
        fetch=network,
        ADAPTER_PROXY="http://10.0.0.2:3128",
    )

    assert outcomes(records) == {"e1": "failed"}
    assert network.requests == []


def test_behind_a_proxy_names_are_left_to_the_proxy_to_resolve(tmp_path: Path) -> None:
    network = FakeNetwork({TEAM: [page()], f"http://{PUBLIC}/": [page()]})
    resolver = FakeResolver()

    records = records_of(
        adapter_input(TEAM, f"http://{PUBLIC}/"),
        tmp_path,
        fetch=network,
        resolve=resolver,
        ADAPTER_PROXY="socks5h://10.0.0.2:1080",
    )

    assert outcomes(records) == {}
    assert resolver.lookups == []
    assert [r.addresses for r in network.requests] == [None, None]


@pytest.mark.parametrize(
    "location",
    [
        "https://acme.com/team",
        "https://www.acme.com/team",
        "http://WWW.ACME.COM./team",
        "http://192.0.2.10/",
        "http://3221225994/",
        "http://[::ffff:192.0.2.10]/",
        "http://[64:ff9b::c000:20a]/",
        "http://[2002:c000:20a::]/",
    ],
)
def test_a_passive_run_refuses_and_reports_a_redirect_into_a_subject_host(
    location: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    news = "https://news.example/story"
    network = FakeNetwork({news: [redirect(location)]})

    records = records_of(
        adapter_input(news, subject_hosts=["acme.com", "192.0.2.10"]),
        tmp_path,
        fetch=network,
        resolve=FakeResolver(
            {"news.example": [PUBLIC], "acme.com": ["192.0.2.10"], "www.acme.com": [PUBLIC]}
        ),
    )

    assert outcomes(records) == {"e1": "failed"}
    assert entities(records) == []
    assert network.urls == [news]
    refused = str(exchange(tmp_path)["refused"])
    assert "is on the subject host" in refused
    assert "this run is passive" in refused
    assert f"{news}: refused: " in capsys.readouterr().err


def test_a_passive_run_refuses_a_url_on_a_subject_host(tmp_path: Path) -> None:
    network = FakeNetwork({})

    records = records_of(
        adapter_input("https://acme.com/", subject_hosts=["acme.com"]),
        tmp_path,
        fetch=network,
        resolve=public("acme.com"),
    )

    assert outcomes(records) == {"e1": "failed"}
    assert network.requests == []


def test_a_passive_run_follows_redirects_to_hosts_that_arent_subject_hosts(
    tmp_path: Path,
) -> None:
    network = FakeNetwork(
        {
            "https://news.example/a": [redirect("https://notacme.com/a")],
            "https://notacme.com/a": [page()],
        }
    )

    records = records_of(
        adapter_input("https://news.example/a", subject_hosts=["acme.com"]),
        tmp_path,
        fetch=network,
        resolve=public("news.example", "notacme.com"),
    )

    assert outcomes(records) == {}


def test_an_active_run_gets_no_subject_hosts_and_follows_a_redirect_into_one(
    tmp_path: Path,
) -> None:
    network = FakeNetwork(
        {
            "https://acme.com/": [redirect("https://www.acme.com/")],
            "https://www.acme.com/": [page()],
        }
    )

    records = records_of(
        adapter_input("https://acme.com/"),
        tmp_path,
        fetch=network,
        resolve=public("acme.com", "www.acme.com"),
    )

    assert outcomes(records) == {}
    assert network.urls == ["https://acme.com/", "https://www.acme.com/"]


@pytest.mark.parametrize(
    ("address", "kind"),
    [
        ("93.184.215.14", None),
        ("8.8.8.8", None),
        ("2606:4700::1111", None),
        ("10.0.0.1", "private"),
        ("::ffff:127.0.0.1", "loopback"),
        ("::7f00:1", "loopback"),
        ("::", "private"),
    ],
)
def test_forbidden_kind_names_why_an_address_is_never_fetched(
    address: str, kind: str | None
) -> None:
    import ipaddress

    assert wrapper.forbidden_kind(ipaddress.ip_address(address)) == kind


# --- User-Agent, cookies and robots.txt ------------------------------------------------------


def test_the_configured_user_agent_is_sent_and_recorded(tmp_path: Path) -> None:
    agent = "vante-test/1.0 (+https://example.org/contact)"
    network = FakeNetwork({TEAM: [page()]})

    records = records_of(
        adapter_input(TEAM, settings={"user_agent": agent}),
        tmp_path,
        fetch=network,
        resolve=public("acme.example"),
    )

    [request] = network.requests
    assert request.headers["User-Agent"] == agent
    assert exchange(tmp_path)["request_headers"]["User-Agent"] == agent
    assert entities(records)[0].attributes["fetch_user_agent"] == agent


@pytest.mark.parametrize("agent", ["", " padded", "line\r\nX-Injected: 1", "é", 42, "x" * 513])
def test_a_user_agent_that_cant_be_a_header_fails_the_run(agent: object, tmp_path: Path) -> None:
    with pytest.raises(wrapper.WrapperError, match="user_agent"):
        records_of(
            adapter_input(TEAM, settings={"user_agent": agent}), tmp_path, fetch=FakeNetwork({})
        )


def test_vantes_default_user_agent_is_the_wrappers() -> None:
    assert FetchPageSettings().user_agent == wrapper.DEFAULT_USER_AGENT


def test_no_cookie_is_sent_even_after_a_hop_sets_one(tmp_path: Path) -> None:
    network = FakeNetwork(
        {
            TEAM: [redirect("https://acme.example/home", set_cookie="session=abc; Path=/")],
            "https://acme.example/home": [page()],
        }
    )

    records_of(adapter_input(TEAM), tmp_path, fetch=network, resolve=public("acme.example"))

    assert all(
        "cookie" not in {name.lower() for name in request.headers} for request in network.requests
    )


def test_robots_txt_isnt_consulted(tmp_path: Path) -> None:
    network = FakeNetwork({TEAM: [page()]})

    records_of(adapter_input(TEAM), tmp_path, fetch=network, resolve=public("acme.example"))

    assert network.urls == [TEAM]


# --- Rate limits -----------------------------------------------------------------------------


def test_a_429_is_retried_after_the_wait_retry_after_asks_for(tmp_path: Path) -> None:
    clock = Clock()
    network = FakeNetwork({TEAM: [status(429, retry_after="7"), page()]})

    records = records_of(
        adapter_input(TEAM), tmp_path, fetch=network, resolve=public("acme.example"), clock=clock
    )

    assert outcomes(records) == {}
    assert clock.slept == [7]
    assert len(network.urls) == 2


def test_without_retry_after_a_5xx_is_retried_with_growing_backoff(tmp_path: Path) -> None:
    clock = Clock()
    network = FakeNetwork({TEAM: [status(503), status(502), page()]})

    records = records_of(
        adapter_input(TEAM), tmp_path, fetch=network, resolve=public("acme.example"), clock=clock
    )

    assert outcomes(records) == {}
    assert clock.slept == [5, 15]


def test_a_persistent_limit_rate_limits_every_url_on_that_host_without_asking_again(
    tmp_path: Path,
) -> None:
    clock = Clock()
    other = "https://example.org/"
    network = FakeNetwork({TEAM: [status(429)], other: [page()]})

    records = records_of(
        adapter_input(TEAM, "https://acme.example/about", other),
        tmp_path,
        fetch=network,
        resolve=public("acme.example", "example.org"),
        clock=clock,
    )

    assert outcomes(records) == {"e1": "rate_limited", "e2": "rate_limited"}
    assert network.urls == [TEAM, TEAM, TEAM, other]
    assert [e.value for e in entities(records)] == [other]


def test_a_limit_from_a_redirect_target_limits_only_that_host(tmp_path: Path) -> None:
    cdn = "https://cdn.example/team"
    about = "https://acme.example/about"
    network = FakeNetwork({TEAM: [redirect(cdn)], cdn: [status(503)], about: [page()]})

    records = records_of(
        adapter_input(TEAM, about),
        tmp_path,
        fetch=network,
        resolve=public("acme.example", "cdn.example"),
    )

    assert outcomes(records) == {"e1": "rate_limited"}
    assert network.urls[-1] == about


def test_a_retry_after_beyond_a_minute_is_a_persistent_limit_without_waiting(
    tmp_path: Path,
) -> None:
    clock = Clock()
    network = FakeNetwork({TEAM: [status(429, retry_after="3600")]})

    records = records_of(
        adapter_input(TEAM), tmp_path, fetch=network, resolve=public("acme.example"), clock=clock
    )

    assert outcomes(records) == {"e1": "rate_limited"}
    assert clock.slept == []


def test_a_retry_after_date_counts_from_the_answers_date() -> None:
    headers = {
        "retry-after": "Mon, 21 Dec 2026 10:00:30 GMT",
        "date": "Mon, 21 Dec 2026 10:00:00 GMT",
    }

    assert wrapper.retry_after(headers) == 30


def test_subjects_left_when_the_time_budget_runs_out_fail(tmp_path: Path) -> None:
    clock = Clock()
    other = "https://example.org/"
    network = FakeNetwork({TEAM: [page()], other: [page()]}, clock=clock, takes=60)

    records = records_of(
        adapter_input(TEAM, other, settings={"timeout_seconds": 50}),
        tmp_path,
        fetch=network,
        resolve=public("acme.example", "example.org"),
        clock=clock,
    )

    assert outcomes(records) == {"e1": "failed", "e2": "failed"}
    assert network.urls == [TEAM]


@pytest.mark.parametrize("value", [0, -1, "60", True, float("inf")])
def test_an_invalid_timeout_setting_fails_the_run(value: object, tmp_path: Path) -> None:
    with pytest.raises(wrapper.WrapperError, match="timeout_seconds"):
        records_of(
            adapter_input(TEAM, settings={"timeout_seconds": value}),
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


@pytest.mark.parametrize("hosts", ["acme.com", [1], {"acme.com": True}])
def test_subject_hosts_that_arent_a_list_of_strings_fail_the_run(
    hosts: object, tmp_path: Path
) -> None:
    stdin = json.loads(adapter_input(TEAM))
    stdin["subject_hosts"] = hosts

    with pytest.raises(wrapper.WrapperError, match="not an AdapterInput"):
        records_of(json.dumps(stdin), tmp_path, fetch=FakeNetwork({}))


def test_another_contract_major_fails_the_run(tmp_path: Path) -> None:
    stdin = json.dumps({"contract_version": "2.0", "inputs": [], "settings": {}})

    with pytest.raises(wrapper.WrapperError, match=r"contract version 2\.0"):
        records_of(stdin, tmp_path, fetch=FakeNetwork({}))


def test_the_manifest_takes_urls_to_urls_per_host_in_batches_behind_a_proxy() -> None:
    manifest = read_manifest_file(ADAPTER / "manifest.toml")

    assert (manifest.accepts, manifest.produces) == ([EntityType.URL], [EntityType.URL])
    assert (manifest.scope, manifest.batch, manifest.proxy) == (AdapterScope.PER_HOST, True, True)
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


# --- The wrapper's HTTP client ---------------------------------------------------------------


class HttpServer:
    """The server's end of a socket pair: reads one request and sends a canned answer."""

    def __init__(self, sock: socket.socket, answer: bytes) -> None:
        self.sock = sock
        self.answer = answer
        self.request = b""
        self.thread = threading.Thread(target=self.serve)
        self.thread.start()

    def serve(self) -> None:
        with self.sock:
            while b"\r\n\r\n" not in self.request:
                chunk = self.sock.recv(4096)
                if not chunk:
                    break
                self.request += chunk
            self.sock.sendall(self.answer)

    @property
    def head(self) -> list[str]:
        return self.request.decode().split("\r\n\r\n")[0].split("\r\n")


def serve(monkeypatch: pytest.MonkeyPatch, answer: bytes) -> tuple[HttpServer, list[object]]:
    """Connections the wrapper opens reach an `HttpServer`; returns it and what was dialled."""
    client, server = socket.socketpair()
    dialled: list[object] = []

    def connect(target: object, timeout: float | None = None, *args: object) -> socket.socket:
        dialled.append(target)
        return client

    monkeypatch.setattr(socket, "create_connection", connect)
    return HttpServer(server, answer), dialled


def answer(status_line: str, headers: dict[str, str], body: bytes = b"") -> bytes:
    lines = [status_line, *(f"{name}: {value}" for name, value in headers.items())]
    return ("\r\n".join(lines) + "\r\n\r\n").encode() + body


def test_a_direct_request_dials_the_checked_address_and_names_the_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server, dialled = serve(
        monkeypatch,
        answer("HTTP/1.1 200 OK", {"Content-Type": "text/html", "Content-Length": "5"}, b"hello"),
    )
    request = wrapper.Request("http://acme.example/team?x=1", {"User-Agent": "ua"}, (PUBLIC,), 30)

    response = wrapper.live_fetch(None)(request)
    server.thread.join()

    assert dialled == [(PUBLIC, 80)]
    assert server.head[0] == "GET /team?x=1 HTTP/1.1"
    assert "Host: acme.example" in server.head
    assert "User-Agent: ua" in server.head
    assert (response.status, response.body) == (200, b"hello")


def test_a_chunked_body_is_read_to_its_end(monkeypatch: pytest.MonkeyPatch) -> None:
    # http.client closes the socket once the last chunk is in.
    chunks = b"5\r\nhello\r\n6\r\n world\r\n0\r\n\r\n"
    server, _ = serve(
        monkeypatch,
        answer("HTTP/1.1 200 OK", {"Content-Type": "text/plain", "Transfer-Encoding": "chunked"})
        + chunks,
    )
    request = wrapper.Request("http://acme.example/notes.txt", {}, (PUBLIC,), 30)

    response = wrapper.live_fetch(None)(request)
    server.thread.join()

    assert response.body == b"hello world"


class StallingServer:
    """The server's end of a socket pair: reads the request, sends `head`, then trickles a
    byte every 50 ms until the client hangs up or the test ends."""

    def __init__(self, sock: socket.socket, head: bytes = b"") -> None:
        self.sock = sock
        self.head = head
        self.done = threading.Event()
        self.thread = threading.Thread(target=self.serve)
        self.thread.start()

    def serve(self) -> None:
        with self.sock:
            request = b""
            while b"\r\n\r\n" not in request:
                request += self.sock.recv(4096)
            try:
                self.sock.sendall(self.head)
                while not self.done.wait(0.05):
                    self.sock.sendall(b"x")
            except OSError:
                pass


@pytest.mark.parametrize(
    "head",
    [
        b"",
        b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Length: 100000\r\n\r\n",
    ],
    ids=["headers", "body"],
)
def test_a_server_that_trickles_cant_stretch_a_request_past_its_timeout(
    head: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    client, server_end = socket.socketpair()
    monkeypatch.setattr(socket, "create_connection", lambda *args, **kwargs: client)
    server = StallingServer(server_end, head)
    request = wrapper.Request("http://acme.example/", {}, (PUBLIC,), 0.3)

    started = time.monotonic()
    try:
        with pytest.raises(TimeoutError):
            wrapper.live_fetch(None)(request)
    finally:
        server.done.set()
        server.thread.join()

    assert time.monotonic() - started < 2


def test_every_checked_address_shares_one_connect_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time

    timeouts: list[float] = []

    def blackholed(target: object, timeout: float) -> socket.socket:
        timeouts.append(timeout)
        time.sleep(0.1)
        raise TimeoutError

    monkeypatch.setattr(socket, "create_connection", blackholed)

    with pytest.raises(TimeoutError):
        wrapper._connect_any([PUBLIC, "93.184.215.15", "93.184.215.16"], 80, 0.15)

    assert timeouts[0] == pytest.approx(0.15, abs=0.01)
    assert len(timeouts) == 2
    assert timeouts[1] < 0.06


def test_the_body_of_an_answer_the_wrapper_wont_keep_isnt_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server, _ = serve(
        monkeypatch,
        answer("HTTP/1.1 200 OK", {"Content-Type": "image/png", "Content-Length": "4"}, b"\x89PNG"),
    )
    request = wrapper.Request("http://acme.example/logo", {}, (PUBLIC,), 30)

    response = wrapper.live_fetch(None)(request)
    server.thread.join()

    assert (response.headers["content-type"], response.body) == ("image/png", b"")


def test_a_plain_http_request_goes_to_an_http_proxy_in_absolute_form_with_its_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server, dialled = serve(
        monkeypatch, answer("HTTP/1.1 200 OK", {"Content-Type": "text/html"}, b"hi")
    )
    proxy = wrapper.parse_proxy("http://us%40er:p%3Ass@10.0.0.2:3128")
    request = wrapper.Request("http://acme.example:8080/team", {}, None, 30)

    wrapper.live_fetch(proxy)(request)
    server.thread.join()

    assert dialled == [("10.0.0.2", 3128)]
    assert server.head[0] == "GET http://acme.example:8080/team HTTP/1.1"
    assert "Host: acme.example:8080" in server.head
    assert "Proxy-Authorization: Basic dXNAZXI6cDpzcw==" in server.head


def test_an_https_request_tunnels_through_an_http_proxy_with_its_credentials() -> None:
    proxy = wrapper.parse_proxy("http://us%40er:p%3Ass@10.0.0.2:3128")

    connection = wrapper._connection("https", "acme.example", 443, proxy, None, 30)

    assert (connection.host, connection.port) == ("10.0.0.2", 3128)
    assert (connection._tunnel_host, connection._tunnel_port) == ("acme.example", 443)
    assert connection._tunnel_headers["Proxy-Authorization"] == "Basic dXNAZXI6cDpzcw=="


def test_a_socks5h_proxy_gets_the_host_name_to_resolve() -> None:
    proxy = wrapper.parse_proxy("socks5h://10.0.0.2:9050")

    assert proxy == wrapper.Proxy("socks5h", "10.0.0.2", 9050, None, None)
    connection = wrapper._connection("https", "acme.example", 443, proxy, None, 30)
    assert (connection.host, connection.port) == ("acme.example", 443)


def test_a_direct_connection_without_checked_addresses_is_refused() -> None:
    with pytest.raises(wrapper._Refused):
        wrapper._connection("https", "acme.example", 443, None, None, 30)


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
        records_of(adapter_input(TEAM), tmp_path, ADAPTER_PROXY=value)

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
        wrapper.socks5_connect(client, "acme.example", 443, None, None)
        proxy.thread.join()

    assert proxy.received == [
        b"\x05\x01",
        b"\x00",
        b"\x05\x01\x00\x03\x0c",
        b"acme.example\x01\xbb",
    ]


def test_socks5_connect_authenticates_with_the_proxys_credentials() -> None:
    client, server = socket.socketpair()
    with client, server:
        proxy = SocksServer(server, method=2)
        wrapper.socks5_connect(client, "acme.example", 443, "user", "secret")
        proxy.thread.join()

    assert proxy.received[:2] == [b"\x05\x02", b"\x00\x02"]
    assert proxy.received[2:6] == [b"\x01\x04", b"user", b"\x06", b"secret"]


@pytest.mark.parametrize(("method", "reply"), [(0xFF, 0), (0, 5)])
def test_socks5_connect_reports_a_refusal_without_naming_the_proxy(method: int, reply: int) -> None:
    client, server = socket.socketpair()
    with client, server:
        proxy = SocksServer(server, method=method, reply=reply)
        with pytest.raises(wrapper.ProxyError, match="SOCKS proxy") as raised:
            wrapper.socks5_connect(client, "acme.example", 443, None, None)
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
