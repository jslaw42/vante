"""The M2 walking skeleton: a container adapter end to end, from `vante init` to the export.

The M2 counterpart of #26's walking skeleton (in `test_cli_export.py`): `init`, `inv new`,
`tools pull subfinder`, `dev run subfinder e1`, `export --format json`, all through the CLI.
pytest never runs Docker (ADR-0020), so the container CLI is a fake. Its run executes the real
subfinder wrapper in-process on the stdin vante wrote, over subfinder's recorded output in
`tests/fixtures/subfinder/` (the part of it found under example.com, which is what a run over
example.com alone prints), and writes into the run directory vante mounted. The registry is
vante's own adapters with the fixture `images.lock`, which pins subfinder.

It runs again under a proxy profile (ADR-0021). There the fake's run executes the wrapper's
real path, with a stand-in for the subfinder binary that writes the same recorded output and
keeps the proxy config the wrapper gave it, so `ADAPTER_PROXY` is followed into the tool.
"""

import asyncio
import hashlib
import io
import json
import os
import subprocess
from collections.abc import Callable, Sequence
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


class Subfinder:
    """The subfinder binary: writes the recorded output to its `-o` file and keeps the
    proxy config file the wrapper passed it."""

    def __init__(self) -> None:
        self.configs: list[str] = []

    def __call__(self, argv: Sequence[str], timeout: float) -> subprocess.CompletedProcess[bytes]:
        if "-config" in argv:
            self.configs.append(Path(argv[argv.index("-config") + 1]).read_text())
        Path(argv[argv.index("-o") + 1]).write_bytes(UNDER_EXAMPLE_COM)
        return subprocess.CompletedProcess(argv, 0, b"", b"")


def subfinder_image_running(tmp: Path, subfinder: Subfinder) -> Callable[[FakeRun], bytes]:
    """The subfinder image running its tool, with the environment vante gave the container."""

    def run(run: FakeRun) -> bytes:
        env = {"ADAPTER_VERSION": registry().images["subfinder"].version, **run.env}
        stdout = io.StringIO()
        wrapper.run(
            io.StringIO(run.stdin.decode()),
            stdout,
            env=env,
            artifacts=run.run_dir,
            tmp=tmp,
            subfinder=subfinder,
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


TOR = (
    '[egress]\nprofile = "tor"\n'
    '[egress.profiles.tor]\nurl = "socks5h://tor-user:hunter2@127.0.0.1:9050"\n'
)


def test_the_m2_walking_skeleton_under_a_proxy_profile_goes_through_the_egress_forwarder(
    containers: FakeContainerCli, tmp_path: Path
) -> None:
    global_config = tmp_path / "xdg" / "vante" / "config.toml"
    global_config.parent.mkdir(parents=True)
    global_config.write_text(TOR)
    subfinder = Subfinder()
    containers.stdout = subfinder_image_running(tmp_path, subfinder)
    invoke("init")
    invoke("inv", "new", "acme", "--seed", "domain:example.com")

    pulled = invoke("tools", "pull")
    invoke("dev", "run", "subfinder", "e1")
    exported = invoke("export", "--format", "json")
    document = json.loads(exported)

    assert sorted(containers.pulls) == [FORWARDER, SUBFINDER]
    assert pulled.endswith("2 images, 200.0 MB in total\n")
    [container_run] = containers.runs
    token = container_run.args[container_run.args.index("--name") + 1].removeprefix("vante-")
    network = f"vante-egress-{token}"
    # The tool sits on the egress network, with no DNS of its own and the proxy by name only.
    assert container_run.args[container_run.args.index("--network") + 1] == network
    assert container_run.args[container_run.args.index("--dns") + 1] == "127.0.0.1"
    assert container_run.env == {"ADAPTER_PROXY": "socks5h://tor-user:hunter2@172.30.0.2:1080"}
    # The wrapper handed the forwarder's address, credentials kept, to subfinder's config.
    assert subfinder.configs == ['proxy: "socks5h://tor-user:hunter2@172.30.0.2:1080"\n']
    commands = [" ".join(command[:2]) for command in containers.log]
    assert commands.index("network create") < commands.index("run -d") < len(commands) - 2
    assert containers.log[-1] == ("network", "rm", network)
    values = {entity["id"]: entity["value"] for entity in document["entities"]}
    assert [
        (relation["type"], values[relation["source"]], values[relation["target"]])
        for relation in document["relations"]
    ] == [("subdomain_of", host, "example.com") for host in FOUND_UNDER_EXAMPLE_COM]
    _, run = document["evidence"]
    assert run["egress"] == "tor (socks5h)"
    assert " --network '<egress-network>' --dns 127.0.0.1 " in run["command"]
    assert run["command"].endswith(f" -e ADAPTER_PROXY {SUBFINDER}")
    # Neither the proxy's credentials nor its address are anywhere in the project's export.
    for secret in ("hunter2", "tor-user", "127.0.0.1:9050", "172.30.0.2"):
        assert secret not in exported
    evidence_ids = {evidence["id"] for evidence in document["evidence"]}
    cited = [*document["entities"], *document["relations"]]
    assert all(item["evidence"] and set(item["evidence"]) <= evidence_ids for item in cited)
    assert not list((Path.cwd() / "artifacts" / ".runs").iterdir())
