"""The subfinder image, replaying recorded output through its real wrapper."""

import io
import json
from collections.abc import Callable
from pathlib import Path

from fake_containers import FakeRun
from fake_registry import REGISTRY_FIXTURES

from adapters.subfinder import wrapper
from vante.adapters.registry import Registry, bundled_adapters_dir, load_registry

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
        stdout = io.StringIO()
        wrapper.run(
            io.StringIO(run.stdin.decode()), stdout, env=env, artifacts=run.run_dir, tmp=tmp
        )
        return stdout.getvalue().encode()

    return run
