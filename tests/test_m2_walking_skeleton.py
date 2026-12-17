"""The M2 walking skeleton: a container adapter end to end, from `vante init` to the export.

The M2 counterpart of #26's walking skeleton (in `test_cli_export.py`): `init`, `inv new`,
`tools pull subfinder`, `dev run subfinder e1`, `export --format json`, all through the CLI.
pytest never runs Docker (ADR-0020), so the container CLI is a fake. Its run executes the real
subfinder wrapper in-process on the stdin vante wrote, over subfinder's recorded output in
`tests/fixtures/subfinder/` (the part of it found under example.com, which is what a run over
example.com alone prints), and writes into the run directory vante mounted. The registry is
vante's own adapters with the fixture `images.lock`, which pins subfinder.
"""

import asyncio
import hashlib
import io
import json
import os
from collections.abc import Callable
from pathlib import Path

import pytest
from fake_containers import FakeContainerCli, FakeRun
from typer.testing import CliRunner

from adapters.subfinder import wrapper
from vante import cli
from vante.adapters.registry import Registry, bundled_adapters_dir, load_registry
from vante.cli import app
from vante.store import Store

runner = CliRunner()

LOCK = Path(__file__).parent / "fixtures" / "registry" / "images.lock"
RECORDED = Path(__file__).parent / "fixtures" / "subfinder" / "example.jsonl"
UNDER_EXAMPLE_COM = b"".join(
    line
    for line in RECORDED.read_bytes().splitlines(keepends=True)
    if json.loads(line)["input"] == "example.com"
)
SUBFINDER = "ghcr.io/jslaw42/vante-adapter-subfinder@sha256:" + "ab" * 32
FORWARDER = "ghcr.io/jslaw42/vante-adapter-egress-forwarder@sha256:" + "1" * 64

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
    return load_registry(adapters_dir=bundled_adapters_dir(), lock=LOCK)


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


@pytest.fixture
def containers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeContainerCli:
    """A clean environment, and a container CLI that has none of the pinned images yet."""
    for name in list(os.environ):
        if name.startswith("VANTE_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    image = subfinder_image(tmp_path)
    fake = FakeContainerCli(stdout=image, missing_images={SUBFINDER, FORWARDER})
    for seam in ("tools_registry", "dev_run_registry"):
        monkeypatch.setattr(cli, seam, registry)
    for seam in ("tools_containers", "dev_run_containers"):
        monkeypatch.setattr(cli, seam, lambda: fake)
    project = tmp_path / "case"
    project.mkdir()
    monkeypatch.chdir(project)
    return fake


def invoke(*args: str) -> str:
    result = runner.invoke(app, list(args))
    assert result.exit_code == 0, result.output
    return result.stdout


def artifact(sha256: str) -> bytes:
    async def read() -> bytes:
        async with await Store.open(Path.cwd()) as store:
            return store.artifact_path(sha256).read_bytes()

    return asyncio.run(read())


def test_the_m2_walking_skeleton_from_init_through_a_container_adapter_to_export(
    containers: FakeContainerCli,
) -> None:
    invoke("init")
    invoke("inv", "new", "acme", "--seed", "domain:example.com")
    not_pulled = runner.invoke(app, ["dev", "run", "subfinder", "e1"])
    assert not_pulled.exit_code == 1
    assert "run `vante tools pull subfinder`" in not_pulled.stderr

    pulled = invoke("tools", "pull", "subfinder")
    ran = invoke("dev", "run", "subfinder", "e1")
    document = json.loads(invoke("export", "--format", "json"))

    assert containers.pulls == [SUBFINDER]
    assert pulled.endswith("subfinder: pulled, 100.0 MB\n1 image, 100.0 MB in total\n")
    assert ran.startswith("Ran subfinder on e1 (domain example.com) in investigation acme: ")
    [container_run] = containers.runs
    assert container_run.args[-1] == SUBFINDER
    values = {entity["id"]: entity["value"] for entity in document["entities"]}
    assert [
        (relation["type"], values[relation["source"]], values[relation["target"]])
        for relation in document["relations"]
    ] == [("subdomain_of", host, "example.com") for host in FOUND_UNDER_EXAMPLE_COM]
    seed_input, run = document["evidence"]
    assert seed_input["kind"] == "analyst_input"
    assert run["kind"] == "adapter_run"
    assert run["adapter"] == "subfinder"
    assert run["adapter_version"] == "2.6.7"
    assert run["image_digest"] == "sha256:" + "ab" * 32
    assert run["egress"] == "direct"
    assert run["endpoint"] is None
    assert run["exit_status"] == 0
    command = run["command"]
    assert command.startswith("docker run --rm -i --pull never --name vante-")
    assert "--read-only" in command
    assert "--cap-drop ALL" in command
    assert "--user '<uid>:<gid>'" in command
    assert "src=<artifacts>" in command
    assert str(Path.cwd()) not in command
    assert command.endswith(f" {SUBFINDER}")
    [raw_output] = run["artifacts"]
    assert raw_output["media_type"] == "application/jsonl"
    assert artifact(raw_output["sha256"]) == UNDER_EXAMPLE_COM
    assert hashlib.sha256(UNDER_EXAMPLE_COM).hexdigest() == raw_output["sha256"]
    evidence_ids = {evidence["id"] for evidence in document["evidence"]}
    cited = [*document["entities"], *document["relations"]]
    assert all(item["evidence"] and set(item["evidence"]) <= evidence_ids for item in cited)
    assert not list((Path.cwd() / "artifacts" / ".runs").iterdir())
