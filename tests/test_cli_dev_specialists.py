"""The hidden `vante dev specialists` command: capabilities table for debugging and tests."""

import os
from pathlib import Path

import pytest
from fake_containers import FakeContainerCli
from typer.testing import CliRunner

from vante import cli
from vante.adapters.registry import load_registry
from vante.cli import app

runner = CliRunner()

REGISTRY_FIXTURES = Path(__file__).parent / "fixtures" / "registry"
SUBFINDER = "ghcr.io/jslaw42/vante-adapter-subfinder@sha256:" + "ab" * 32


@pytest.fixture(autouse=True)
def environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registry_specialists: None
) -> None:
    """No real global config, wide terminal, fixture registry and fake container CLI."""
    for name in list(os.environ):
        if name.startswith("VANTE_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("COLUMNS", "220")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        cli,
        "adapter_registry",
        lambda: load_registry(
            adapters_dir=REGISTRY_FIXTURES / "adapters",
            lock=REGISTRY_FIXTURES / "images.lock",
        ),
    )


@pytest.fixture
def containers(monkeypatch: pytest.MonkeyPatch) -> FakeContainerCli:
    fake = FakeContainerCli()
    monkeypatch.setattr(cli, "container_cli", lambda: fake)
    return fake


def cells(output: str, name: str) -> list[str]:
    """The cells of the row starting with `name`, split on Rich's column rule `│`."""
    for line in output.splitlines():
        if "│" in line:
            parts = [part.strip() for part in line.split("│")]
            if parts and parts[0] == name:
                return parts
    raise AssertionError(f"row {name!r} not found in:\n{output}")


def test_dev_specialists_lists_infra_mapper_when_all_adapters_are_runnable(
    containers: FakeContainerCli,
) -> None:
    result = runner.invoke(app, ["dev", "specialists"])

    assert result.exit_code == 0, result.output
    assert cells(result.stdout, "infra-mapper") == [
        "infra-mapper",
        "enabled",
        "domain, ip",
        "dns, subfinder, crtsh, rdap",
        "dns, subfinder, crtsh, rdap",
        "-",
    ]
    assert containers.pulls == []


def test_dev_specialists_marks_pullable_adapter_as_not_pulled_on_proposing_and_off_runnable(
    containers: FakeContainerCli,
) -> None:
    containers.missing_images.add(SUBFINDER)

    result = runner.invoke(app, ["dev", "specialists"])

    assert result.exit_code == 0, result.output
    assert cells(result.stdout, "infra-mapper") == [
        "infra-mapper",
        "enabled",
        "domain, ip",
        "dns, subfinder (not pulled), crtsh, rdap",
        "dns, crtsh, rdap",
        "-",
    ]
    assert containers.pulls == []


def test_dev_specialists_shows_unavailable_adapter_with_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, containers: FakeContainerCli
) -> None:
    lock = tmp_path / "images.lock"
    lock.write_text("[images]\n", encoding="utf-8")
    monkeypatch.setattr(
        cli,
        "adapter_registry",
        lambda: load_registry(adapters_dir=REGISTRY_FIXTURES / "adapters", lock=lock),
    )

    result = runner.invoke(app, ["dev", "specialists"])

    assert result.exit_code == 0, result.output
    assert "infra-mapper" in result.stdout
    assert "enabled" in result.stdout
    assert "subfinder (images.lock pins no image for it)" in result.stdout


def test_dev_specialists_shows_disabled_specialist_with_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, containers: FakeContainerCli
) -> None:
    specs_dir = tmp_path / "specialists"
    specs_dir.mkdir()
    (specs_dir / "email-recon.md").write_text(
        "+++\n"
        'name = "email-recon"\n'
        'description = "Checks email accounts"\n'
        'accepts = ["email"]\n'
        'adapters = ["holehe"]\n'
        "+++\n"
        "Run holehe and report.\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(cli, "specialists_dir", lambda: specs_dir)

    result = runner.invoke(app, ["dev", "specialists"])

    assert result.exit_code == 0, result.output
    assert "email-recon" in result.stdout
    assert "disabled" in result.stdout
    assert "holehe" in result.stdout


def test_dev_specialists_respects_project_config_specialists_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, containers: FakeContainerCli
) -> None:
    project = tmp_path / "case"
    project.mkdir()
    monkeypatch.chdir(project)
    assert runner.invoke(app, ["init"]).exit_code == 0
    (project / "vante.toml").write_text("specialists = []\n", encoding="utf-8")
    monkeypatch.setenv("COLUMNS", "500")  # room for the path on one line

    result = runner.invoke(app, ["dev", "specialists"])

    assert result.exit_code == 0, result.output
    assert cells(result.stdout, "infra-mapper")[1] == (
        f"disabled (not selected by specialists in project config {project / 'vante.toml'})"
    )


def test_dev_specialists_names_the_environment_variable_that_deselects_a_specialist(
    monkeypatch: pytest.MonkeyPatch, containers: FakeContainerCli
) -> None:
    monkeypatch.setenv("VANTE_SPECIALISTS", "[]")

    result = runner.invoke(app, ["dev", "specialists"])

    assert result.exit_code == 0, result.output
    assert cells(result.stdout, "infra-mapper")[1] == (
        "disabled (not selected by specialists in VANTE_SPECIALISTS)"
    )


def test_dev_specialists_fails_on_unknown_specialist_in_project_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, containers: FakeContainerCli
) -> None:
    project = tmp_path / "case"
    project.mkdir()
    monkeypatch.chdir(project)
    assert runner.invoke(app, ["init"]).exit_code == 0
    (project / "vante.toml").write_text('specialists = ["nope"]\n', encoding="utf-8")

    result = runner.invoke(app, ["dev", "specialists"])

    assert result.exit_code == 1
    assert "nope" in result.stderr
    assert "infra-mapper" in result.stderr


def test_dev_specialists_fails_on_invalid_specialist_definition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, containers: FakeContainerCli
) -> None:
    specs_dir = tmp_path / "specialists"
    specs_dir.mkdir()
    broken = specs_dir / "broken.md"
    broken.write_text("not front matter\n", encoding="utf-8")
    monkeypatch.setattr(cli, "specialists_dir", lambda: specs_dir)

    result = runner.invoke(app, ["dev", "specialists"])

    assert result.exit_code == 1
    assert str(broken) in result.stderr


def test_dev_specialists_is_listed_under_hidden_dev_group() -> None:
    top_help = runner.invoke(app, ["--help"])
    assert top_help.exit_code == 0
    assert "│ specialists " not in top_help.stdout
    assert runner.invoke(app, ["specialists", "--help"]).exit_code != 0

    dev_help = runner.invoke(app, ["dev", "--help"])
    assert dev_help.exit_code == 0
    assert "specialists" in dev_help.stdout
