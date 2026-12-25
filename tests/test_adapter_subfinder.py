"""The subfinder adapter's wrapper: subfinder's `-oJ` output to contract records (ADR-0020).

The wrapper runs inside the image, so these tests call it in-process: a fake stands in for
the subfinder binary, and recorded output is replayed from `tests/fixtures/subfinder/`.
"""

import hashlib
import io
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fake_subfinder import (
    RECORDED,
    VERSION,
    FakeSubfinder,
    adapter_input,
    found,
    output,
    run_wrapper,
    subfinder_output,
)
from jsonschema import Draft202012Validator

from adapters.shared.contract import Container
from adapters.subfinder import wrapper
from vante.adapters.base import InputEntity
from vante.adapters.images import PinnedImage
from vante.adapters.manifest import read_manifest_file
from vante.ingest import AdapterRunMetadata, ingest
from vante.schema import (
    AdapterInput,
    AdapterScope,
    ArtifactRecord,
    ContractRecord,
    Entity,
    EntityType,
    HeaderRecord,
    RelationType,
    parse_record,
)
from vante.store import AnalystInput, Store

FIXTURES = Path(__file__).parent / "fixtures" / "subfinder"
SMOKE = FIXTURES / "smoke.json"
SCHEMA = Path(__file__).parents[1] / "src" / "vante" / "schema" / "contract.schema.json"
MANIFEST = Path(__file__).parents[1] / "adapters" / "subfinder" / "manifest.toml"
IMAGE = PinnedImage(
    repository="ghcr.io/jslaw42/vante-adapter-subfinder",
    tag=f"{VERSION}-0123456789ab",
    digest="sha256:" + "ab" * 32,
)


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
    assert "left out 'xn--jos-1ea30a.example.net'" in capsys.readouterr().err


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
    assert (manifest.scope, manifest.batch, manifest.proxy) == (AdapterScope.PASSIVE, True, True)
    assert manifest.required_keys == []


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
        (
            adapter_input(("e1", "straße.example")),
            "invalid input domain",
        ),
        (
            adapter_input(("e1", "example.com\nevil.com")),
            "invalid input domain",
        ),
        (
            adapter_input(("e1", "-bad.example.com")),
            "invalid input domain",
        ),
        (
            adapter_input(("e1", "1.2.3.4")),
            "invalid input domain",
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


def test_valid_a_label_inputs_are_passed_to_subfinder(tmp_path: Path) -> None:
    subfinder = FakeSubfinder(
        subfinder_output(
            ("www.xn--strae-oqa.example", "xn--strae-oqa.example"),
            ("www.xn--bcher-kva.example", "xn--bcher-kva.example"),
            ("www.xn--ll-0ea.example", "xn--ll-0ea.example"),
            ("www.xn--mgbb899q.example", "xn--mgbb899q.example"),
        )
    )

    records = run_wrapper(
        adapter_input(
            ("e1", "xn--strae-oqa.example"),
            ("e2", "xn--bcher-kva.example"),
            ("e3", "xn--ll-0ea.example"),
            ("e4", "xn--mgbb899q.example"),  # Arabic joining ZWNJ (valid in vante/idna)
        ),
        tmp_path,
        subfinder,
    )

    assert subfinder.files["-dL"] == (
        "xn--strae-oqa.example\nxn--bcher-kva.example\nxn--ll-0ea.example\nxn--mgbb899q.example\n"
    )
    assert found(records) == [
        ("www.xn--strae-oqa.example", "e1"),
        ("www.xn--bcher-kva.example", "e2"),
        ("www.xn--ll-0ea.example", "e3"),
        ("www.xn--mgbb899q.example", "e4"),
    ]


def test_disallowed_idna_output_is_dropped_while_valid_contexto_output_is_kept(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    subfinder = FakeSubfinder(
        subfinder_output(
            ("xn--pgba0a3c.example.com", "example.com"),  # U+0640 ARABIC TATWEEL (DISALLOWED)
            ("xn--ll-0ea.example.com", "example.com"),  # l·l (CONTEXTO U+00B7)
        )
    )

    records = run_wrapper(adapter_input(("e1", "example.com")), tmp_path, subfinder)

    assert found(records) == [("xn--ll-0ea.example.com", "e1")]
    assert "left out 'xn--pgba0a3c.example.com'" in capsys.readouterr().err


def test_dropped_host_with_control_chars_is_repr_escaped_on_stderr(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bad_host = "\x1b[31mevil\x1b[0m.example.com"
    subfinder = FakeSubfinder(
        subfinder_output(
            (bad_host, "example.com"),
            ("xn--a-bqc.example.com", "example.com"),
            ("xn--strae-oqa.example.com", "example.com"),
        )
    )

    records = run_wrapper(adapter_input(("e1", "example.com")), tmp_path, subfinder)

    assert found(records) == [("xn--strae-oqa.example.com", "e1")]
    err = capsys.readouterr().err
    assert "\x1b" not in err
    assert repr(bad_host) in err
    assert "'xn--a-bqc.example.com'" in err


def test_missing_replay_file_raises_wrapper_error(tmp_path: Path) -> None:
    missing = tmp_path / "does-not-exist.jsonl"

    with pytest.raises(wrapper.WrapperError, match="ADAPTER_REPLAY"):
        output(
            adapter_input(("e1", "example.com")),
            tmp_path,
            ADAPTER_REPLAY=str(missing),
        )


def test_unwritable_artifacts_path_raises_wrapper_error(tmp_path: Path) -> None:
    not_a_dir = tmp_path / "artifacts-file"
    not_a_dir.write_text("occupied")

    with pytest.raises(wrapper.WrapperError, match="/artifacts"):
        wrapper.run(
            Container(
                io.StringIO(adapter_input(("e1", "example.com"), ("e2", "example.net"))),
                io.StringIO(),
                {"ADAPTER_VERSION": VERSION, "ADAPTER_REPLAY": str(RECORDED)},
                not_a_dir,
                tmp_path,
            )
        )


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
