"""The subfinder adapter's wrapper: subfinder's `-oJ` output to contract records (ADR-0020).

The wrapper runs inside the image, so these tests call it in-process: a fake stands in for
the subfinder binary, and recorded output is replayed from `tests/fixtures/subfinder/`.
"""

import hashlib
import io
import json
import subprocess
import unicodedata
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime
from pathlib import Path

import idna.core
import idna.idnadata
import idna.intranges
import pytest
from jsonschema import Draft202012Validator

from adapters.subfinder import wrapper
from vante.adapters.base import InputEntity
from vante.adapters.images import PinnedImage
from vante.adapters.manifest import read_manifest_file
from vante.ingest import AdapterRunMetadata, ingest
from vante.schema import (
    CONTRACT_VERSION,
    AdapterInput,
    AdapterScope,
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
from vante.schema.entities import InvalidIdentifierError, normalize_domain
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

ALL_SOURCES_FAILED_STDERR = (
    "[INF] Enumerating subdomains for example.invalid\n"
    "[INF] Found 0 subdomains for example.invalid in 4 milliseconds 551 microseconds\n"
    "[INF] Printing source statistics for example.invalid\n"
    "\n"
    " Source               Duration      Results   Requests     Errors\n"
    "────────────────────────────────────────────────────────────────────\n"
    " anubis               2ms                 0          1          1\n"
    " builtwith            0s                  0          0          0\n"
    " crtname              3ms                 0          1          1\n"
    " crtsh                3ms                 0          1          2\n"
    " driftnet             3ms                 0          4          4\n"
    " virustotal           0s                  0          0          0\n"
    "\n"
    "\n"
    " The following sources were included but skipped...\n"
)

GENUINE_EMPTY_STDERR = (
    "[INF] Enumerating subdomains for quiet.example\n"
    "[INF] Found 0 subdomains for quiet.example in 420 milliseconds\n"
    "[INF] Printing source statistics for quiet.example\n"
    "\n"
    " Source               Duration      Results   Requests     Errors\n"
    "────────────────────────────────────────────────────────────────────\n"
    " anubis               120ms               0          1          0\n"
    " builtwith            0s                  0          0          0\n"
    " crtsh                300ms               0          1          2\n"
    " virustotal           0s                  0          0          0\n"
)


def adapter_input(*inputs: tuple[str, str], settings: dict[str, object] | None = None) -> str:
    return json.dumps(
        {
            "contract_version": CONTRACT_VERSION,
            "inputs": [{"id": id_, "type": "domain", "value": value} for id_, value in inputs],
            "settings": {} if settings is None else settings,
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
    """Stands in for the subfinder binary: records each call and writes canned `-o` output."""

    def __init__(
        self,
        output_bytes: bytes = b"",
        *,
        returncode: int = 0,
        stderr: bytes = b"",
        timed_out: bool = False,
    ) -> None:
        self.output_bytes = output_bytes
        self.returncode = returncode
        self.stderr = stderr
        self.timed_out = timed_out
        self.argv: list[str] = []
        self.timeout: float | None = None
        self.files: dict[str, str] = {}

    def __call__(self, argv: Sequence[str], timeout: float) -> subprocess.CompletedProcess[bytes]:
        self.argv = list(argv)
        self.timeout = timeout
        # Files the wrapper passes by path only exist during the call.
        for flag in ("-dL", "-config"):
            if flag in argv:
                self.files[flag] = Path(argv[argv.index(flag) + 1]).read_text()
        if "-o" in argv:
            Path(argv[argv.index("-o") + 1]).write_bytes(self.output_bytes)
        if self.timed_out:
            raise subprocess.TimeoutExpired(argv, timeout, stderr=self.stderr)
        return subprocess.CompletedProcess(argv, self.returncode, b"", self.stderr)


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
    assert "left out 'xn--jos-1ea30a.example.net'" in capsys.readouterr().err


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
    assert (manifest.scope, manifest.batch, manifest.proxy) == (AdapterScope.PASSIVE, True, True)
    assert manifest.required_keys == []


def test_subfinder_gets_every_input_domain_at_once_with_its_default_sources(tmp_path: Path) -> None:
    subfinder = FakeSubfinder(RECORDED.read_bytes())

    records = run_wrapper(
        adapter_input(("e1", "Example.COM."), ("e2", "example.net")), tmp_path, subfinder
    )

    assert subfinder.files["-dL"] == "example.com\nexample.net\n"
    flags = [arg for arg in subfinder.argv[1:] if arg.startswith("-")]
    assert sorted(flags) == ["-dL", "-duc", "-max-time", "-nc", "-o", "-oJ", "-stats"]
    assert subfinder.timeout == 540
    assert subfinder.argv[subfinder.argv.index("-max-time") + 1] == "9"
    assert len(found(records)) == 12


@pytest.mark.parametrize("scheme", ["http", "https", "socks5", "socks5h"])
def test_the_proxy_reaches_subfinder_through_its_config_file_never_its_argv(
    tmp_path: Path, scheme: str
) -> None:
    proxy = f"{scheme}://proxyuser:p%40ss@172.30.0.2:1080"
    subfinder = FakeSubfinder()

    run_wrapper(adapter_input(("e1", "example.com")), tmp_path, subfinder, ADAPTER_PROXY=proxy)

    # subfinder's -config file is YAML; a JSON string is a YAML string too.
    assert subfinder.files["-config"] == f"proxy: {json.dumps(proxy)}\n"
    for secret in ("proxyuser", "p%40ss", "172.30.0.2"):
        assert not any(secret in arg for arg in subfinder.argv)


@pytest.mark.parametrize(
    "bad_proxy",
    [
        "ftp://proxy.example:21",
        "http://",
        "socks5h://:1080",
        "http://proxy.example:99999",
        "http://secretuser:s3cret@proxy.example:8080\nextra: 1",
        "not a url",
    ],
)
def test_invalid_adapter_proxy_is_refused_without_leaking_credentials(
    tmp_path: Path, bad_proxy: str
) -> None:
    subfinder = FakeSubfinder()

    with pytest.raises(wrapper.WrapperError, match="ADAPTER_PROXY") as caught:
        run_wrapper(
            adapter_input(("e1", "example.com")), tmp_path, subfinder, ADAPTER_PROXY=bad_proxy
        )

    assert subfinder.argv == []
    assert "s3cret" not in str(caught.value)
    assert "secretuser" not in str(caught.value)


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


def test_exit_zero_with_zero_results_and_every_source_failing_fails_the_wrapper(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    subfinder = FakeSubfinder(b"", stderr=ALL_SOURCES_FAILED_STDERR.encode())

    with pytest.raises(wrapper.WrapperError, match="every source failed"):
        run_wrapper(adapter_input(("e1", "example.invalid")), tmp_path, subfinder)

    assert "Printing source statistics for example.invalid" in capsys.readouterr().err


def test_exit_zero_with_zero_results_succeeds_when_at_least_one_source_succeeded(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    subfinder = FakeSubfinder(b"", stderr=GENUINE_EMPTY_STDERR.encode())

    records = run_wrapper(adapter_input(("e1", "quiet.example")), tmp_path, subfinder)

    assert found(records) == []
    assert "Printing source statistics for quiet.example" in capsys.readouterr().err


def test_timeout_seconds_setting_sets_subprocess_timeout_and_max_time(tmp_path: Path) -> None:
    subfinder = FakeSubfinder()

    run_wrapper(
        adapter_input(("e1", "example.com"), settings={"timeout_seconds": 180}),
        tmp_path,
        subfinder,
    )

    assert subfinder.timeout == 180
    assert subfinder.argv[subfinder.argv.index("-max-time") + 1] == "3"


def test_max_time_accounts_for_ten_domain_waves_and_clamps_to_at_least_one_minute(
    tmp_path: Path,
) -> None:
    many = [(f"e{i}", f"d{i}.example.com") for i in range(1, 16)]
    subfinder = FakeSubfinder()

    run_wrapper(adapter_input(*many), tmp_path, subfinder)

    # 15 domains = 2 waves of 10; 540s / 2 waves = 270s -> 4 minutes per wave.
    assert subfinder.timeout == 540
    assert subfinder.argv[subfinder.argv.index("-max-time") + 1] == "4"

    tight = FakeSubfinder()
    run_wrapper(
        adapter_input(("e1", "example.com"), settings={"timeout_seconds": 30.5}),
        tmp_path,
        tight,
    )
    assert tight.timeout == 30.5
    assert tight.argv[tight.argv.index("-max-time") + 1] == "1"


@pytest.mark.parametrize("bad_timeout", [0, -10, "60", True, False, None, [], 10**400, -(10**400)])
def test_invalid_timeout_seconds_is_refused_before_subfinder_runs(
    tmp_path: Path, bad_timeout: object
) -> None:
    subfinder = FakeSubfinder()

    with pytest.raises(wrapper.WrapperError, match="timeout_seconds"):
        run_wrapper(
            adapter_input(("e1", "example.com"), settings={"timeout_seconds": bad_timeout}),
            tmp_path,
            subfinder,
        )

    assert subfinder.argv == []


def test_timeout_with_partial_output_preserves_complete_lines_and_notes_unfinished_domains(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    complete = subfinder_output(("www.example.com", "example.com"))
    truncated = complete + b'{"host":"cut.example.net","input":"exam'
    stderr = b"[INF] Found 1 subdomains for example.com in 500 milliseconds\n"
    subfinder = FakeSubfinder(truncated, stderr=stderr, timed_out=True)

    records = run_wrapper(
        adapter_input(
            ("e1", "example.com"), ("e2", "example.net"), settings={"timeout_seconds": 5}
        ),
        tmp_path,
        subfinder,
    )

    assert found(records) == [("www.example.com", "e1")]
    [artifact] = [r for r in records if isinstance(r, ArtifactRecord)]
    assert artifact.sha256 == hashlib.sha256(complete).hexdigest()
    assert (tmp_path / "artifacts" / "subfinder.jsonl").read_bytes() == complete
    err = capsys.readouterr().err
    assert (
        "subfinder adapter: subfinder timed out after 5s; keeping partial output; "
        "unfinished domains: example.net"
    ) in err.splitlines()


@pytest.mark.parametrize("partial", [b"", b'{"host":"cut.example.com","input":"exam'])
def test_timeout_with_no_complete_output_fails_with_wrapper_error(
    tmp_path: Path, partial: bytes
) -> None:
    subfinder = FakeSubfinder(partial, timed_out=True)

    with pytest.raises(wrapper.WrapperError, match="timed out"):
        run_wrapper(
            adapter_input(("e1", "example.com"), settings={"timeout_seconds": 5}),
            tmp_path,
            subfinder,
        )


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


@pytest.mark.parametrize(
    ("domain", "expected"),
    [
        ("xn--strae-oqa.example.com", True),  # German sharp s
        ("xn--mnchen-3ya.example.com", True),  # German u-umlaut
        ("xn--bcher-kva.example", True),  # German u-umlaut
        ("xn--mgbh0fb.example.com", True),  # Arabic RTL
        ("xn--5dbqzzl.example.com", True),  # Hebrew RTL
        ("xn--1-ymcl5hc.example.com", True),  # Arabic RTL + European digit
        ("xn--mgbh0fb7l.example.com", True),  # Arabic RTL + Arabic-Indic digit
        ("xn--ll-0ea.example.com", True),  # U+00B7 MIDDLE DOT between l and l (CONTEXTO)
        ("xn--wva4j.example.com", True),  # U+0375 GREEK LOWER NUMERAL SIGN before Greek (CONTEXTO)
        ("xn--4db4e.example.com", True),  # U+05F3 HEBREW GERESH after Hebrew (CONTEXTO)
        ("xn--4db6e.example.com", True),  # U+05F4 HEBREW GERSHAYIM after Hebrew (CONTEXTO)
        ("xn--ccke4x.example.com", True),  # U+30FB KATAKANA MIDDLE DOT with Katakana (CONTEXTO)
        ("xn--11ba1o090g.example.com", True),  # U+200D ZWJ after virama (CONTEXTJ)
        ("xn--a-0cg.example.com", True),  # U+0F0B PVALID exception
        ("xn--a-j4t.example.com", True),  # U+3007 PVALID exception
        ("xn--mgb14b.example.com", True),  # U+06FD PVALID exception
        ("_dmarc.example.com", True),  # service label with underscore
        ("xn--pgba0a3c.example.com", False),  # U+0640 ARABIC TATWEEL (RFC 5892 §2.6 DISALLOWED)
        ("xn--al-0ea.example.com", False),  # U+00B7 MIDDLE DOT not between l and l
        ("xn--a-jib.example.com", False),  # U+0375 before non-Greek
        ("xn--a-0jc.example.com", False),  # U+05F3 after non-Hebrew
        ("xn--a-iju.example.com", False),  # U+30FB without Hiragana/Katakana/Han
        ("xn--ab-m1t.example.com", False),  # U+200D ZWJ without virama
        ("xn--a-bqc.example.com", False),  # mixed L + AN (RFC 5893 Bidi violation)
        ("xn--jos-1ea30a.example.net", False),  # mojibake
        ("xn--1-ymcl5hc6o.example.com", False),  # RTL mixing EN + AN
        ("xn--ab--cd-gua.example.com", False),  # hyphens in 3rd/4th position
        ("xn--9hb20a.example.com", False),  # mixed Arabic-Indic + Extended Arabic-Indic
        ("xn--1-zmcl5hc.example.com", False),  # RTL starting with EN
        ("xn----ymcl5hc.example.com", False),  # U-label starting with hyphen
        ("xn--a-ymcl5hc.example.com", False),  # RTL containing L
        ("xn--le-1b1n.example.com", False),  # NFKC-unstable fi ligature
        ("1.2.3.4", False),  # IPv4 address
    ],
)
def test_domain_validation_matches_vante_normalize_domain_on_idna_edge_cases(
    domain: str, expected: bool
) -> None:
    try:
        normalize_domain(domain)
        vante_accepts = True
    except InvalidIdentifierError:
        vante_accepts = False

    assert vante_accepts is expected
    assert wrapper._is_valid_name(domain) is expected


def test_u_label_character_checks_have_zero_false_positives_against_idna() -> None:
    pvalid = idna.idnadata.codepoint_classes["PVALID"]
    scripts = idna.idnadata.scripts

    char_false_positives: list[int] = []
    greek_false_positives: list[int] = []
    hebrew_false_positives: list[int] = []
    cjk_false_positives: list[int] = []
    virama_false_positives: list[int] = []

    for cp in range(0x110000):
        if 0xD800 <= cp <= 0xDFFF:
            continue
        ch = chr(cp)
        is_arabic_indic_digit = (0x0660 <= cp <= 0x0669) or (0x06F0 <= cp <= 0x06F9)
        if wrapper._is_valid_u_label_char(ch) and not (
            idna.intranges.intranges_contain(cp, pvalid) or is_arabic_indic_digit
        ):
            char_false_positives.append(cp)
        if wrapper._is_greek(ch) and not idna.intranges.intranges_contain(cp, scripts["Greek"]):
            greek_false_positives.append(cp)
        if wrapper._is_hebrew(ch) and not idna.intranges.intranges_contain(cp, scripts["Hebrew"]):
            hebrew_false_positives.append(cp)
        if wrapper._is_hiragana_katakana_han(ch) and not (
            idna.intranges.intranges_contain(cp, scripts["Hiragana"])
            or idna.intranges.intranges_contain(cp, scripts["Katakana"])
            or idna.intranges.intranges_contain(cp, scripts["Han"])
        ):
            cjk_false_positives.append(cp)
        if (
            unicodedata.combining(ch) == wrapper._VIRAMA_COMBINING_CLASS
            and idna.core._combining_class(cp) != 9
        ):
            virama_false_positives.append(cp)

    assert char_false_positives == []
    assert greek_false_positives == []
    assert hebrew_false_positives == []
    assert cjk_false_positives == []
    assert virama_false_positives == []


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
            io.StringIO(adapter_input(("e1", "example.com"), ("e2", "example.net"))),
            io.StringIO(),
            env={"ADAPTER_VERSION": VERSION, "ADAPTER_REPLAY": str(RECORDED)},
            artifacts=not_a_dir,
            tmp=tmp_path,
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
