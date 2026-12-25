"""The fetch-page adapter's wrapper: web pages to contract records (ADR-0020, ADR-0033).

The wrapper runs inside the image, so these tests call it in-process: recorded responses are
replayed from `tests/fixtures/fetch-page/`, fakes stand in for the network, the resolver and
trafilatura, and nothing sleeps.
"""

import gzip
import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fake_fetch_page import (
    FIXTURES,
    HTML,
    PAGE,
    TEAM,
    TRAFILATURA_OUTPUT,
    USER_AGENT,
    VERSION,
    FakeNetwork,
    FakeTrafilatura,
    adapter_input,
    exchange,
    page,
    public,
    records_of,
    redirect,
    run_wrapper,
)
from jsonschema import Draft202012Validator
from wrapper_support import entities, outcomes

from adapters.shared.contract import WrapperError
from fetch_page.network import Network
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

ADAPTER = Path(__file__).parents[1] / "adapters" / "fetch-page"
REPLAY = FIXTURES / "replay.json"
SMOKE = FIXTURES / "smoke.json"
SCHEMA = Path(__file__).parents[1] / "src" / "vante" / "schema" / "contract.schema.json"
IMAGE = PinnedImage(
    repository="ghcr.io/jslaw42/vante-adapter-fetch-page",
    tag=f"{VERSION}-0123456789ab",
    digest="sha256:" + "ab" * 32,
)
REDIRECTING = "http://iana.org/"
IANA = "https://www.iana.org/"


def replay(stdin: str, tmp_path: Path) -> list[ContractRecord]:
    return records_of(stdin, tmp_path, ADAPTER_REPLAY=str(REPLAY))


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
        "fetch_user_agent": USER_AGENT,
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
        "User-Agent": USER_AGENT,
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
        "fetch_user_agent": USER_AGENT,
    }


def test_trafilatura_reads_the_decompressed_page_as_json_with_metadata(tmp_path: Path) -> None:
    trafilatura = FakeTrafilatura()

    run_wrapper(
        adapter_input(TEAM),
        tmp_path,
        network=Network(
            FakeNetwork({TEAM: [page(gzip.compress(HTML), content_encoding="gzip")]}),
            public("acme.example"),
        ),
        trafilatura=trafilatura,
    )

    [(argv, given, timeout)] = trafilatura.calls
    assert argv == ["/opt/venv/bin/trafilatura", "--output-format", "json", "--with-metadata"]
    assert given == HTML
    assert timeout == 60


async def test_the_records_pass_ingest_into_a_store(store: Store, tmp_path: Path) -> None:
    inputs = [await seed(store, PAGE), await seed(store, REDIRECTING)]
    stdin = AdapterInput.model_validate(
        {
            "inputs": [{"id": str(i.id), "type": "url", "value": i.value} for i in inputs],
            "settings": {"user_agent": USER_AGENT},
        }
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
    with pytest.raises(WrapperError, match="no recorded answer"):
        replay(adapter_input("https://example.com/other"), tmp_path)


def test_a_host_the_replay_has_no_addresses_for_fails_the_run(tmp_path: Path) -> None:
    with pytest.raises(WrapperError, match=r"no recorded addresses for example\.org"):
        replay(adapter_input("https://example.org/"), tmp_path)


def test_a_missing_replay_file_fails_the_run(tmp_path: Path) -> None:
    with pytest.raises(WrapperError, match="could not read ADAPTER_REPLAY"):
        records_of(adapter_input(PAGE), tmp_path, ADAPTER_REPLAY=str(tmp_path / "nope.json"))


def test_the_configured_user_agent_is_sent_and_recorded(tmp_path: Path) -> None:
    agent = "vante-test/1.0 (+https://example.org/contact)"
    network = FakeNetwork({TEAM: [page()]})

    records = records_of(
        adapter_input(TEAM, settings={"user_agent": agent}),
        tmp_path,
        network=Network(network, public("acme.example")),
    )

    [request] = network.requests
    assert request.headers["User-Agent"] == agent
    assert exchange(tmp_path)["request_headers"]["User-Agent"] == agent
    assert entities(records)[0].attributes["fetch_user_agent"] == agent


@pytest.mark.parametrize("agent", ["", " padded", "line\r\nX-Injected: 1", "é", 42, "x" * 513])
def test_a_user_agent_that_cant_be_a_header_fails_the_run(agent: object, tmp_path: Path) -> None:
    with pytest.raises(WrapperError, match="user_agent"):
        records_of(
            adapter_input(TEAM, settings={"user_agent": agent}),
            tmp_path,
            network=Network(FakeNetwork({})),
        )


def test_without_a_user_agent_the_run_fails_since_only_vante_has_the_default(
    tmp_path: Path,
) -> None:
    stdin = json.loads(adapter_input(TEAM))
    del stdin["settings"]["user_agent"]

    with pytest.raises(WrapperError, match="user_agent"):
        records_of(json.dumps(stdin), tmp_path, network=Network(FakeNetwork({})))


def test_no_cookie_is_sent_even_after_a_hop_sets_one(tmp_path: Path) -> None:
    network = FakeNetwork(
        {
            TEAM: [redirect("https://acme.example/home", set_cookie="session=abc; Path=/")],
            "https://acme.example/home": [page()],
        }
    )

    records_of(adapter_input(TEAM), tmp_path, network=Network(network, public("acme.example")))

    assert all(
        "cookie" not in {name.lower() for name in request.headers} for request in network.requests
    )


def test_robots_txt_isnt_consulted(tmp_path: Path) -> None:
    network = FakeNetwork({TEAM: [page()]})

    records_of(adapter_input(TEAM), tmp_path, network=Network(network, public("acme.example")))

    assert network.urls == [TEAM]


def test_input_that_isnt_a_url_fails_the_run(tmp_path: Path) -> None:
    stdin = json.dumps(
        {
            "contract_version": "1.2",
            "inputs": [{"id": "e1", "type": "domain", "value": "example.com"}],
            "settings": {},
        }
    )

    with pytest.raises(WrapperError, match="takes URLs, not domain"):
        records_of(stdin, tmp_path, network=Network(FakeNetwork({})))


@pytest.mark.parametrize("hosts", ["acme.com", [1], {"acme.com": True}])
def test_subject_hosts_that_arent_a_list_of_strings_fail_the_run(
    hosts: object, tmp_path: Path
) -> None:
    stdin = json.loads(adapter_input(TEAM))
    stdin["subject_hosts"] = hosts

    with pytest.raises(WrapperError, match="not an AdapterInput"):
        records_of(json.dumps(stdin), tmp_path, network=Network(FakeNetwork({})))


def test_another_contract_major_fails_the_run(tmp_path: Path) -> None:
    stdin = json.dumps({"contract_version": "2.0", "inputs": [], "settings": {}})

    with pytest.raises(WrapperError, match=r"contract version 2\.0"):
        records_of(stdin, tmp_path, network=Network(FakeNetwork({})))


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


async def seed(store: Store, value: str) -> InputEntity:
    async with store.write() as tx:
        evidence = await tx.record_evidence(AnalystInput("acme", f"seed {value}"))
        stored = await tx.upsert_entity(Entity(type=EntityType.URL, value=value), evidence=evidence)
    return InputEntity(id=stored.id, type=EntityType.URL, value=value)
