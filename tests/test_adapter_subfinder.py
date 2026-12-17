"""The subfinder adapter's wrapper: subfinder's `-oJ` output to contract records (ADR-0020).

The wrapper runs inside the image, so these tests call it in-process: a fake stands in for
the subfinder binary, and recorded output is replayed from `tests/fixtures/subfinder/`.
"""

import hashlib
import io
import json
import subprocess
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from adapters.subfinder import wrapper
from vante.adapters.base import InputEntity, Scope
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
    IdEndpoint,
    RefEndpoint,
    RelationRecord,
    RelationType,
    parse_record,
)
from vante.store import AnalystInput, Store

FIXTURES = Path(__file__).parent / "fixtures" / "subfinder"
RECORDED = FIXTURES / "example.jsonl"
SMOKE = FIXTURES / "smoke.json"
SCHEMA = Path(__file__).parents[1] / "src" / "vante" / "schema" / "contract.schema.json"
VERSION = "v2.17.0"
MANIFEST = Path(__file__).parents[1] / "adapters" / "subfinder" / "manifest.toml"
IMAGE = PinnedImage(
    repository="ghcr.io/jslaw42/vante-adapter-subfinder",
    tag=f"{VERSION}-0123456789ab",
    digest="sha256:" + "ab" * 32,
)


def adapter_input(*inputs: tuple[str, str]) -> str:
    return json.dumps(
        {
            "contract_version": CONTRACT_VERSION,
            "inputs": [{"id": id_, "type": "domain", "value": value} for id_, value in inputs],
            "settings": {},
        }
    )


def found(records: list[ContractRecord]) -> list[tuple[str, str]]:
    """Each Domain entity's value with the input it is `subdomain_of`, in output order."""
    domains = {
        r.ref: r.value
        for r in records
        if isinstance(r, EntityRecord) and r.type is EntityType.DOMAIN
    }
    pairs = []
    for r in records:
        if isinstance(r, RelationRecord):
            assert r.type is RelationType.SUBDOMAIN_OF
            assert isinstance(r.source, RefEndpoint)
            assert isinstance(r.target, IdEndpoint)
            pairs.append((domains[r.source.ref], str(r.target.id)))
    assert sorted(domains.values()) == sorted({value for value, _ in pairs})
    return pairs


class FakeSubfinder:
    """Stands in for the subfinder binary: records each call and replays canned output."""

    def __init__(self, stdout: bytes = b"", returncode: int = 0) -> None:
        self.stdout = stdout
        self.returncode = returncode
        self.argv: list[str] = []
        self.files: dict[str, str] = {}

    def __call__(self, argv: Sequence[str]) -> subprocess.CompletedProcess[bytes]:
        self.argv = list(argv)
        # Files the wrapper passes by path only exist during the call.
        for flag in ("-dL", "-config"):
            if flag in argv:
                self.files[flag] = Path(argv[argv.index(flag) + 1]).read_text()
        return subprocess.CompletedProcess(argv, self.returncode, self.stdout)


def output(stdin: str, tmp_path: Path, subfinder: FakeSubfinder | None = None, **env: str) -> str:
    """What the wrapper prints for `stdin`, with `ADAPTER_VERSION` and `env` set."""
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir(exist_ok=True)
    stdout = io.StringIO()
    wrapper.run(
        io.StringIO(stdin),
        stdout,
        env={"ADAPTER_VERSION": VERSION, **env},
        artifacts=artifacts,
        tmp=tmp_path,
        subfinder=subfinder or FakeSubfinder(),
    )
    return stdout.getvalue()


def run_wrapper(
    stdin: str, tmp_path: Path, subfinder: FakeSubfinder, **env: str
) -> list[ContractRecord]:
    """Run the wrapper against a fake subfinder and parse what it printed."""
    return [parse_record(line) for line in output(stdin, tmp_path, subfinder, **env).splitlines()]


def replay(stdin: str, tmp_path: Path) -> list[ContractRecord]:
    """Run the wrapper over the recorded subfinder output and parse what it printed."""
    lines = output(stdin, tmp_path, ADAPTER_REPLAY=str(RECORDED)).splitlines()
    return [parse_record(line) for line in lines]


def test_the_output_starts_with_a_header_naming_subfinder_and_the_image_version(
    tmp_path: Path,
) -> None:
    records = replay(adapter_input(("e1", "example.com"), ("e2", "example.net")), tmp_path)

    assert records[0] == HeaderRecord.model_validate(
        {"contract_version": "1.1", "adapter": {"name": "subfinder", "version": VERSION}}
    )


def test_the_raw_output_is_kept_as_an_artifact(tmp_path: Path) -> None:
    records = replay(adapter_input(("e1", "example.com"), ("e2", "example.net")), tmp_path)

    [artifact] = [r for r in records if isinstance(r, ArtifactRecord)]
    raw = RECORDED.read_bytes()
    assert artifact == ArtifactRecord(
        sha256=hashlib.sha256(raw).hexdigest(),
        path="subfinder.jsonl",
        media_type="application/jsonl",
    )
    assert (tmp_path / "artifacts" / "subfinder.jsonl").read_bytes() == raw


def test_each_host_is_a_domain_that_is_a_subdomain_of_the_input_it_was_found_under(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    records = replay(adapter_input(("e1", "example.com"), ("e2", "example.net")), tmp_path)

    # The recorded output's hosts, but for xn--jos-1ea30a.example.net: its label is
    # mojibake that isn't a valid IDNA label, and vante would refuse the whole run for it.
    assert found(records) == [
        ("elgatovsky14.example.com", "e1"),
        ("it-resource.example.com", "e1"),
        ("india20.example.com", "e1"),
        ("test-invalid-ssl.example.com", "e1"),
        ("m.m.m.example.com", "e1"),
        ("xn--90arkcabltj6b.example.com", "e1"),
        ("www.example.com", "e1"),
        ("hpanel.xn--80ajkfspp.xn--p1ai.example.com", "e1"),
        ("mail.example.com", "e1"),
        ("de06.example.net", "e2"),
        ("webdisk.demo.example.net", "e2"),
        ("www.example.net", "e2"),
    ]
    assert "left out xn--jos-1ea30a.example.net" in capsys.readouterr().err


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
        stored = await tx.upsert_entity(
            Entity(type=EntityType.DOMAIN, value=value), evidence=evidence
        )
    return InputEntity(id=stored.id, type=EntityType.DOMAIN, value=value)


async def test_the_records_pass_ingest_into_a_store(store: Store, tmp_path: Path) -> None:
    inputs = [await seed(store, "example.com"), await seed(store, "example.net")]
    records = replay(adapter_input(*((str(i.id), i.value) for i in inputs)), tmp_path)
    now = datetime.now(UTC)
    run = AdapterRunMetadata(
        manifest=read_manifest_file(MANIFEST).adapter_manifest("subfinder", IMAGE),
        inputs=inputs,
        investigation="acme",
        started_at=now,
        ended_at=now,
        command="docker run … subfinder",
        egress="direct",
        endpoint=None,
        image_digest=IMAGE.digest,
        exit_status=0,
    )

    summary = await ingest(store, run, records, artifact_dir=tmp_path / "artifacts")

    assert len(summary.new_entities) == 12
    example_net = inputs[1].id
    subdomains = [
        (await store.get_entity(relation.source)).value
        for relation in await store.relations_of(example_net)
        if relation.type is RelationType.SUBDOMAIN_OF and relation.target == example_net
    ]
    assert sorted(subdomains) == ["de06.example.net", "webdisk.demo.example.net", "www.example.net"]


def test_the_manifest_takes_domains_to_domains_passively_in_batches_behind_a_proxy() -> None:
    manifest = read_manifest_file(MANIFEST)

    assert (manifest.accepts, manifest.produces) == ([EntityType.DOMAIN], [EntityType.DOMAIN])
    assert (manifest.scope, manifest.batch, manifest.proxy) == (Scope.PASSIVE, True, True)
    assert manifest.required_keys == []


def test_subfinder_gets_every_input_domain_at_once_with_its_default_sources(
    tmp_path: Path,
) -> None:
    subfinder = FakeSubfinder(RECORDED.read_bytes())

    records = run_wrapper(
        adapter_input(("e1", "Example.COM."), ("e2", "example.net")), tmp_path, subfinder
    )

    assert subfinder.files["-dL"] == "example.com\nexample.net\n"
    flags = [arg for arg in subfinder.argv[1:] if arg.startswith("-")]
    assert sorted(flags) == ["-dL", "-duc", "-nc", "-oJ", "-silent"]
    assert len(found(records)) == 12


def test_the_proxy_reaches_subfinder_through_its_config_file_never_its_argv(
    tmp_path: Path,
) -> None:
    proxy = "socks5h://user:p%40ss@172.30.0.2:1080"
    subfinder = FakeSubfinder()

    run_wrapper(adapter_input(("e1", "example.com")), tmp_path, subfinder, ADAPTER_PROXY=proxy)

    # subfinder's -config file is YAML; a JSON string is a YAML string too.
    assert subfinder.files["-config"] == f"proxy: {json.dumps(proxy)}\n"
    assert not any("user" in arg for arg in subfinder.argv)


def subfinder_output(*results: tuple[str, str]) -> bytes:
    return b"".join(
        json.dumps({"host": host, "input": input_, "source": "crtsh"}).encode() + b"\n"
        for host, input_ in results
    )


def test_a_host_found_under_two_inputs_is_one_domain_under_both(tmp_path: Path) -> None:
    subfinder = FakeSubfinder(
        subfinder_output(
            ("api.dev.example.com", "example.com"),
            ("api.dev.example.com", "dev.example.com"),
            ("API.dev.example.com.", "example.com"),
            ("dev.example.com", "dev.example.com"),
            ("example.org", "example.com"),
        )
    )

    records = run_wrapper(
        adapter_input(("e1", "example.com"), ("e2", "dev.example.com")), tmp_path, subfinder
    )

    # A host is only ever a strict subdomain of what it was found under.
    assert found(records) == [("api.dev.example.com", "e1"), ("api.dev.example.com", "e2")]


def test_a_failed_subfinder_run_fails_the_wrapper(tmp_path: Path) -> None:
    subfinder = FakeSubfinder(subfinder_output(("www.example.com", "example.com")), returncode=2)

    with pytest.raises(wrapper.WrapperError, match="subfinder exited with status 2"):
        run_wrapper(adapter_input(("e1", "example.com")), tmp_path, subfinder)


@pytest.mark.parametrize(
    ("stdin", "problem"),
    [
        ("not json", "not an AdapterInput"),
        ('{"inputs": []}', "not an AdapterInput"),
        (
            json.dumps({"contract_version": "2.0", "inputs": [], "settings": {}}),
            "contract version 2.0",
        ),
        (
            json.dumps(
                {
                    "contract_version": "1.1",
                    "inputs": [{"id": "e1", "type": "email", "value": "jane@example.com"}],
                    "settings": {},
                }
            ),
            "takes domains, not email",
        ),
    ],
)
def test_input_the_wrapper_cant_take_is_refused_before_subfinder_runs(
    tmp_path: Path, stdin: str, problem: str
) -> None:
    subfinder = FakeSubfinder()

    with pytest.raises(wrapper.WrapperError, match=problem):
        run_wrapper(stdin, tmp_path, subfinder)
    assert subfinder.argv == []


def test_an_internationalized_input_is_searched_by_its_a_label(tmp_path: Path) -> None:
    subfinder = FakeSubfinder(
        subfinder_output(("www.xn--bcher-kva.example", "xn--bcher-kva.example"))
    )

    records = run_wrapper(adapter_input(("e1", "Bücher.example")), tmp_path, subfinder)

    assert subfinder.files["-dL"] == "xn--bcher-kva.example\n"
    assert found(records) == [("www.xn--bcher-kva.example", "e1")]


def test_an_input_the_stdlib_would_encode_differently_from_vante_is_left_out(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Python's IDNA 2003 codec maps ß to ss; vante (IDNA 2008) keeps it as xn--strae-oqa.
    subfinder = FakeSubfinder()

    run_wrapper(adapter_input(("e1", "straße.example"), ("e2", "example.com")), tmp_path, subfinder)

    assert subfinder.files["-dL"] == "example.com\n"
    assert "straße.example" in capsys.readouterr().err


@pytest.mark.parametrize(
    "output",
    [
        b"[INF] Enumerating subdomains for example.com\n",
        b'{"host": "www.example.com"}\n',
        b'{"host": "www.example.org", "input": "example.org", "source": "crtsh"}\n',
    ],
)
def test_output_that_isnt_subfinders_json_lines_fails_the_wrapper(
    tmp_path: Path, output: bytes
) -> None:
    subfinder = FakeSubfinder(output)

    with pytest.raises(wrapper.WrapperError, match="unexpected subfinder output on line 1"):
        run_wrapper(adapter_input(("e1", "example.com")), tmp_path, subfinder)


def test_the_image_smoke_test_replays_into_records_the_committed_schema_accepts(
    tmp_path: Path,
) -> None:
    # .github/workflows/images.yml runs the image on the same fixture and checks the same.
    smoke = json.loads(SMOKE.read_text())
    stdin = AdapterInput.model_validate(smoke["input"]).model_dump_json()

    printed = output(stdin, tmp_path, ADAPTER_REPLAY=str(FIXTURES / smoke["replay"]))

    validator = Draft202012Validator(json.loads(SCHEMA.read_text()))
    lines = [json.loads(line) for line in printed.splitlines()]
    assert [error.message for line in lines for error in validator.iter_errors(line)] == []
    assert [line["kind"] for line in lines].count("entity") == 12
