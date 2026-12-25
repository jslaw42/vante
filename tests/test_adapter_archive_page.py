"""The archive-page adapter's wrapper: Internet Archive captures to contract records (ADR-0020).

The wrapper runs inside the image, so these tests call it in-process: recorded CDX and capture
responses are replayed from `tests/fixtures/archive-page/`, fakes stand in for the network and
for trafilatura, and nothing sleeps.
"""

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fake_archive_page import (
    CAPTURE,
    CDX_EMPTY,
    CDX_FOUND,
    FIXTURES,
    HTML,
    PAGE,
    REPLAY,
    TRAFILATURA_OUTPUT,
    VERSION,
    FakeNetwork,
    FakeTrafilatura,
    adapter_input,
    found,
    ok,
    output,
    records_of,
)
from jsonschema import Draft202012Validator
from wrapper_support import entities, outcomes, status

from adapters.shared.contract import WrapperError
from adapters.shared.responses import MAX_BODY_BYTES
from archive_page.captures import Capture, cdx_url, newest_capture
from vante.adapters.base import AdapterScope, InputEntity
from vante.adapters.images import PinnedImage
from vante.adapters.manifest import read_manifest_file
from vante.ingest import AdapterRunMetadata, ingest
from vante.schema import (
    AdapterInput,
    ArtifactRecord,
    ContractRecord,
    Entity,
    EntityType,
    HeaderRecord,
)
from vante.store import AnalystInput, Store

ADAPTER = Path(__file__).parents[1] / "adapters" / "archive-page"
SMOKE = FIXTURES / "smoke.json"
SCHEMA = Path(__file__).parents[1] / "src" / "vante" / "schema" / "contract.schema.json"
IMAGE = PinnedImage(
    repository="ghcr.io/jslaw42/vante-adapter-archive-page",
    tag=f"{VERSION}-0123456789ab",
    digest="sha256:" + "ab" * 32,
)
MISSING = "https://example.com/no-such-page"


def replay(stdin: str, tmp_path: Path) -> list[ContractRecord]:
    return records_of(stdin, tmp_path, ADAPTER_REPLAY=str(REPLAY))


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
    with pytest.raises(WrapperError, match="no recorded answer"):
        replay(adapter_input("https://example.org/"), tmp_path)


def test_a_missing_replay_file_fails_the_run(tmp_path: Path) -> None:
    with pytest.raises(WrapperError, match="could not read ADAPTER_REPLAY"):
        records_of(adapter_input(PAGE), tmp_path, ADAPTER_REPLAY=str(tmp_path / "nope.json"))


def test_the_cdx_query_asks_for_the_newest_capture_with_status_200_and_an_html_type() -> None:
    from urllib.parse import parse_qsl, urlsplit

    url = cdx_url("https://acme.example/team?lang=en")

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
            cdx_url(other): [ok(cdx, "application/json")],
            other_capture: [ok(HTML)],
        }
    )

    output(adapter_input(PAGE, other), tmp_path, fetch=network)

    assert network.urls == [cdx_url(PAGE), CAPTURE, cdx_url(other), other_capture]
    assert {timeout for _, timeout in network.requests} == {30}


def test_a_compressed_cdx_answer_is_decompressed_and_kept_decompressed(tmp_path: Path) -> None:
    import gzip

    cdx = ok(gzip.compress(CDX_FOUND), "application/json", content_encoding="gzip")
    network = FakeNetwork({**found(), cdx_url(PAGE): [cdx]})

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

    assert newest_capture(body) == Capture("20260101000000", PAGE)


def test_a_url_without_a_capture_keeps_only_the_cdx_answer(tmp_path: Path) -> None:
    network = FakeNetwork({cdx_url(PAGE): [ok(CDX_EMPTY, "application/json")]})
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
    assert network.urls == [cdx_url(PAGE), CAPTURE]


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
    big = b"x" * (MAX_BODY_BYTES + 1)
    network = FakeNetwork({**found(), CAPTURE: [ok(big)]})

    records = records_of(adapter_input(PAGE), tmp_path, fetch=network)

    assert outcomes(records) == {"e1": "failed"}


def test_a_capture_that_decompresses_past_5_mb_fails_the_subject(tmp_path: Path) -> None:
    import gzip

    bomb = gzip.compress(b"\0" * (MAX_BODY_BYTES + 1))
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


@pytest.mark.parametrize("value", [0, -1, "60", True, float("inf")])
def test_an_invalid_timeout_setting_fails_the_run(value: object, tmp_path: Path) -> None:
    with pytest.raises(WrapperError, match="timeout_seconds"):
        records_of(
            adapter_input(PAGE, settings={"timeout_seconds": value}),
            tmp_path,
            fetch=FakeNetwork({}),
        )


def test_input_that_isnt_a_url_fails_the_run(tmp_path: Path) -> None:
    stdin = json.dumps(
        {
            "contract_version": "1.2",
            "inputs": [{"id": "e1", "type": "domain", "value": "example.com"}],
            "settings": {},
        }
    )

    with pytest.raises(WrapperError, match="takes URLs, not domain"):
        records_of(stdin, tmp_path, fetch=FakeNetwork({}))


def test_another_contract_major_fails_the_run(tmp_path: Path) -> None:
    stdin = json.dumps({"contract_version": "2.0", "inputs": [], "settings": {}})

    with pytest.raises(WrapperError, match=r"contract version 2\.0"):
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


async def seed(store: Store, value: str) -> InputEntity:
    async with store.write() as tx:
        evidence = await tx.record_evidence(AnalystInput("acme", f"seed {value}"))
        stored = await tx.upsert_entity(Entity(type=EntityType.URL, value=value), evidence=evidence)
    return InputEntity(id=stored.id, type=EntityType.URL, value=value)
