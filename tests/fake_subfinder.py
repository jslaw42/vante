"""A fake subfinder for the wrapper's tests, and the subfinder image replaying recorded output
through its real wrapper."""

import json
import subprocess
from collections.abc import Callable, Sequence
from pathlib import Path

from fake_containers import FakeRun
from fake_registry import REGISTRY_FIXTURES
from wrapper_support import printed

from adapters.subfinder import wrapper
from vante.adapters.registry import Registry, bundled_adapters_dir, load_registry
from vante.schema import (
    CONTRACT_VERSION,
    ContractRecord,
    EntityRecord,
    EntityType,
    IdEndpoint,
    RefEndpoint,
    RelationRecord,
    RelationType,
    parse_record,
)

RECORDED = Path(__file__).parent / "fixtures" / "subfinder" / "example.jsonl"
UNDER_EXAMPLE_COM = b"".join(
    line
    for line in RECORDED.read_bytes().splitlines(keepends=True)
    if json.loads(line)["input"] == "example.com"
)
FOUND_UNDER_EXAMPLE_COM = [
    # The hosts in the recorded output found under example.com, in the order subfinder found them.
    "elgatovsky14.example.com",
    "it-resource.example.com",
    "india20.example.com",
    "test-invalid-ssl.example.com",
    "m.m.m.example.com",
    "xn--90arkcabltj6b.example.com",
    "www.example.com",
    "hpanel.xn--80ajkfspp.xn--p1ai.example.com",
    "mail.example.com",
]


def registry() -> Registry:
    """vante's own adapters, with the images the fixture registry pins."""
    return load_registry(
        adapters_dir=bundled_adapters_dir(), lock=REGISTRY_FIXTURES / "images.lock"
    )


def subfinder_image(tmp: Path) -> Callable[[FakeRun], bytes]:
    """The subfinder image: its wrapper replaying recorded output, with `tmp` as its `/tmp`."""
    replay = tmp / "replay.jsonl"
    replay.write_bytes(UNDER_EXAMPLE_COM)
    env = {"ADAPTER_VERSION": registry().images["subfinder"].version, "ADAPTER_REPLAY": str(replay)}

    def run(run: FakeRun) -> bytes:
        return printed(wrapper.run, run.stdin.decode(), env, tmp, run.run_dir).encode()

    return run


VERSION = "v2.17.0"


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
    return printed(
        lambda container: wrapper.run(container, subfinder=subfinder or FakeSubfinder()),
        stdin,
        {"ADAPTER_VERSION": VERSION, **env},
        tmp_path,
    )


def run_wrapper(
    stdin: str, tmp_path: Path, subfinder: FakeSubfinder, **env: str
) -> list[ContractRecord]:
    """Run the wrapper against a fake subfinder and parse what it printed."""
    return [parse_record(line) for line in output(stdin, tmp_path, subfinder, **env).splitlines()]


def subfinder_output(*results: tuple[str, str]) -> bytes:
    return b"".join(
        json.dumps({"host": host, "input": input_, "source": "crtsh"}).encode() + b"\n"
        for host, input_ in results
    )
