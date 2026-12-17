"""`vante doctor`: what can run here, and why not, as the analyst reads it.

The command runs against the fixture registry without holehe, the container CLI is a fake
that never runs Docker, and proxies are fake networks.
"""

import os
from pathlib import Path

import httpx
import pytest
from fake_containers import FakeContainerCli
from fake_proxy import FakeProxy
from typer.testing import CliRunner

from vante import cli
from vante.adapters.registry import Registry, load_registry
from vante.cli import app

runner = CliRunner()

REGISTRY_FIXTURES = Path(__file__).parent / "fixtures" / "registry"
SUBFINDER = "ghcr.io/jslaw42/vante-adapter-subfinder@sha256:" + "ab" * 32


def pinned_registry() -> Registry:
    registry = load_registry(
        adapters_dir=REGISTRY_FIXTURES / "adapters", lock=REGISTRY_FIXTURES / "images.lock"
    )
    adapters = {name: a for name, a in registry.adapters.items() if name != "holehe"}
    return Registry(adapters, registry.images)


@pytest.fixture(autouse=True)
def environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """No real global config or `VANTE_*` variables, the fixture registry and a wide table."""
    for name in list(os.environ):
        if name.startswith("VANTE_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("COLUMNS", "200")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "adapter_registry", pinned_registry)


@pytest.fixture
def containers(monkeypatch: pytest.MonkeyPatch) -> FakeContainerCli:
    fake = FakeContainerCli()
    monkeypatch.setattr(cli, "container_cli", lambda: fake)
    return fake


@pytest.fixture
def network(monkeypatch: pytest.MonkeyPatch) -> FakeProxy:
    fake = FakeProxy(handler=lambda request: httpx.Response(200), protocol="http")
    monkeypatch.setattr(cli, "egress_network", lambda: fake)
    return fake


def lines(output: str) -> list[str]:
    return [" ".join(line.split()) for line in output.splitlines()]


def test_doctor_says_what_can_run_section_by_section_and_exits_0(
    containers: FakeContainerCli,
) -> None:
    result = runner.invoke(app, ["doctor"])

    assert result.exit_code == 0, result.output
    shown = lines(result.stdout)
    for line in (
        "Container runtime",
        "✓ docker found; the daemon answers (OrbStack, version 29.8.2)",
        "✓ context local (unix:///var/run/docker.sock)",
        "✓ rootless no",
        "Project",
        "- mount not checked: not in a project",
        "Images",
        "✓ egress-forwarder present",
        "✓ subfinder present",
        "Egress profiles",
        "✓ direct selected; no proxy",
        "Leftovers",
        "✓ leftovers none",
        "LLM",
        "✓ egress direct: no proxy",
        "Adapters, under the egress profile direct (the default)",
        "✓ dns can run",
        "✓ subfinder can run",
        "Everything selected can run.",
    ):
        assert line in shown, line
    assert containers.pulls == []


def test_doctor_exits_1_and_says_why_when_an_adapter_cant_run(
    containers: FakeContainerCli,
) -> None:
    containers.missing_images = {SUBFINDER}

    result = runner.invoke(app, ["doctor"])

    assert result.exit_code == 1, result.output
    shown = lines(result.stdout)
    assert "✗ subfinder missing; run `vante tools pull subfinder`" in shown
    assert (
        "✗ subfinder can't run: its image isn't pulled; run `vante tools pull subfinder`" in shown
    )
    assert "Something selected can't run." in shown


def test_doctor_checks_the_current_project_and_shows_the_selected_profile_and_pins(
    containers: FakeContainerCli, network: FakeProxy, tmp_path: Path
) -> None:
    global_toml = tmp_path / "xdg" / "vante" / "config.toml"
    global_toml.parent.mkdir(parents=True)
    global_toml.write_text(
        '[egress]\nprofile = "local"\n'
        '[egress.profiles.local]\nurl = "http://analyst:s3cret-pass@127.0.0.1:3128"\n'
    )
    assert runner.invoke(app, ["init", "demo"]).exit_code == 0
    (tmp_path / "demo" / "vante.toml").write_text('[egress.adapters]\ndns = "direct"\n')
    os.chdir(tmp_path / "demo")

    result = runner.invoke(app, ["doctor"])

    assert result.exit_code == 0, result.output
    shown = lines(result.stdout)
    assert f"✓ {tmp_path / 'demo'} the container runtime can mount it" in shown
    assert (
        f"Adapters, under the egress profile local (selected by global config {global_toml})"
        in " ".join(result.stdout.split())
    )
    assert "✓ dns can run, pinned to direct" in shown
    assert "✓ subfinder can run" in shown
    assert "s3cret-pass" not in result.output
    assert network.tcp_connects == [("127.0.0.1", 3128)]


def test_doctor_shows_llm_egress_profile_and_exits_1_when_unreachable(
    containers: FakeContainerCli, network: FakeProxy, tmp_path: Path
) -> None:
    global_toml = tmp_path / "xdg" / "vante" / "config.toml"
    global_toml.parent.mkdir(parents=True)
    global_toml.write_text(
        '[llm]\negress = "corp"\n'
        '[egress.profiles.corp]\nurl = "socks5h://analyst:s3cret-pass@127.0.0.1:3128"\n'
    )

    ok_result = runner.invoke(app, ["doctor"])
    assert ok_result.exit_code == 0, ok_result.output
    ok_shown = lines(ok_result.stdout)
    assert "LLM" in ok_shown
    assert "✓ egress corp: socks5h://***@127.0.0.1:3128 is reachable from the host" in ok_shown
    assert "s3cret-pass" not in ok_result.output

    network.reachable = False
    fail_result = runner.invoke(app, ["doctor"])
    assert fail_result.exit_code == 1, fail_result.output
    fail_shown = lines(fail_result.stdout)
    assert any(
        line.startswith("✗ egress corp: the egress profile corp can't reach its proxy")
        for line in fail_shown
    )
    assert "s3cret-pass" not in fail_result.output
    assert "Something selected can't run." in fail_shown
