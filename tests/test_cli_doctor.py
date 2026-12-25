"""`vante doctor`: what can run here, and why not, as the analyst reads it.

The command runs against the fixture registry without holehe, the container CLI is a fake
that never runs Docker, and proxies are fake networks.
"""

import os
from pathlib import Path

import pytest
from cli_support import GLOBAL, lines, replace_dependencies, runner
from fake_containers import DAEMON_DOWN, FakeContainerCli
from fake_proxy import FakeProxy
from fake_registry import REGISTRY_FIXTURES
from fake_registry import SUBFINDER_IMAGE as SUBFINDER

from vante.cli import app
from vante.container_runner import Completed

pytestmark = pytest.mark.usefixtures("registry_specialists", "provider_key", "doctor_environment")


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
        "✓ companies-house can run",
        "✓ dns can run",
        "✓ subfinder can run",
        "Specialists",
        "✓ infra-mapper enabled (adapters: dns, subfinder, crtsh, rdap)",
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
    global_toml.write_text(
        GLOBAL + '[egress]\nprofile = "local"\n'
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


def specialists_with_container_only(tmp_path: Path) -> Path:
    """A specialists directory with built-in infra-mapper and a container-only specialist."""
    directory = tmp_path / "specialists"
    directory.mkdir()
    for path in (REGISTRY_FIXTURES / "specialists").glob("*.md"):
        (directory / path.name).write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
    (directory / "sub-only.md").write_text(
        "+++\n"
        'name = "sub-only"\n'
        'description = "Enumerates subdomains with subfinder"\n'
        'accepts = ["domain"]\n'
        'adapters = ["subfinder"]\n'
        "+++\n"
        "Run subfinder and report.\n",
        encoding="utf-8",
    )
    return directory


@pytest.mark.parametrize(
    ("fake_cli", "expected_reason"),
    [
        (
            FakeContainerCli(
                results={"info": Completed(exit_status=1, stdout="", stderr=f"{DAEMON_DOWN}\n")},
                missing_images={SUBFINDER},
            ),
            f"docker's daemon doesn't answer: {DAEMON_DOWN}",
        ),
        (
            FakeContainerCli(not_installed=True, missing_images={SUBFINDER}),
            "the container CLI 'docker' isn't installed or isn't on PATH; "
            "install Docker, OrbStack, Colima or Podman, or set container.cli",
        ),
    ],
    ids=["daemon-not-running", "cli-missing"],
)
def test_doctor_reports_disabled_container_only_specialist_when_runtime_is_unavailable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_cli: FakeContainerCli,
    expected_reason: str,
) -> None:
    monkeypatch.setenv("COLUMNS", "500")
    replace_dependencies(
        monkeypatch, containers=fake_cli, specialists_dir=specialists_with_container_only(tmp_path)
    )

    result = runner.invoke(app, ["doctor"])

    assert result.exit_code == 1, result.output
    shown = lines(result.stdout)
    assert "Specialists" in shown
    assert (
        "! infra-mapper enabled (adapters: dns, crtsh, rdap; "
        f"unavailable: subfinder: {expected_reason})"
    ) in shown
    assert (
        "! sub-only disabled, proposes nothing: no runnable or pullable adapters "
        f"(subfinder: {expected_reason})"
    ) in shown
    assert "Something selected can't run." in shown


def test_doctor_reports_container_only_specialist_enabled_when_runtime_is_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, containers: FakeContainerCli
) -> None:
    replace_dependencies(monkeypatch, specialists_dir=specialists_with_container_only(tmp_path))

    result = runner.invoke(app, ["doctor"])

    assert result.exit_code == 0, result.output
    shown = lines(result.stdout)
    assert "Specialists" in shown
    assert "✓ infra-mapper enabled (adapters: dns, subfinder, crtsh, rdap)" in shown
    assert "✓ sub-only enabled (adapters: subfinder)" in shown
    assert "Everything selected can run." in shown


def test_doctor_honors_project_specialists_config_and_fails_on_unknown_specialist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, containers: FakeContainerCli
) -> None:
    monkeypatch.setenv("COLUMNS", "500")
    specs = specialists_with_container_only(tmp_path)
    replace_dependencies(monkeypatch, specialists_dir=specs)
    assert runner.invoke(app, ["init", "case"]).exit_code == 0
    project_toml = tmp_path / "case" / "vante.toml"
    project_toml.write_text('specialists = ["infra-mapper"]\n', encoding="utf-8")
    monkeypatch.chdir(tmp_path / "case")

    ok = runner.invoke(app, ["doctor"])

    assert ok.exit_code == 0, ok.output
    shown = lines(ok.stdout)
    assert "✓ infra-mapper enabled (adapters: dns, subfinder, crtsh, rdap)" in shown
    assert (
        f"- sub-only disabled: not selected by specialists in project config {project_toml}"
    ) in shown
    assert "Everything selected can run." in shown

    project_toml.write_text('specialists = ["unknown-specialist"]\n', encoding="utf-8")
    bad = runner.invoke(app, ["doctor"])

    assert bad.exit_code == 1
    assert "unknown-specialist" in bad.stderr
    assert "infra-mapper" in bad.stderr


def test_doctor_reports_leftover_run_directories_without_removing_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, containers: FakeContainerCli
) -> None:
    monkeypatch.setenv("COLUMNS", "300")
    assert runner.invoke(app, ["init", "case"]).exit_code == 0
    project = tmp_path / "case"
    leftover = project / "artifacts" / ".runs" / "deadbeef"
    leftover.mkdir(parents=True)
    raw = leftover / "raw.txt"
    raw.write_text("raw", encoding="utf-8")
    monkeypatch.chdir(project)

    result = runner.invoke(app, ["doctor"])

    assert result.exit_code == 0, result.output
    shown = lines(result.stdout)
    assert "Leftovers" in shown
    assert (
        "! run directory deadbeef left alone under artifacts/.runs: a live run may still use "
        "it, or a killed run left it behind; the next writing command removes it"
    ) in shown
    assert "✓ leftovers none" not in shown
    assert raw.read_text(encoding="utf-8") == "raw"
