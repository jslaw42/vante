"""Commands show no configured secret, not even from an invalid global config (ADR-0014)."""

# ruff: noqa: S105 -- all keys in these tests are deliberately fake.

# ruff: noqa: S105 -- all keys in these tests are deliberately fake.

import traceback
from pathlib import Path

import pytest
from redaction_support import fake_container_registry, isolated_global_config

from vante.adapters.registry import Registry


def test_cli_redacts_secrets_from_error_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    import os

    from cli_support import replace_dependencies, runner
    from fake_containers import FakeContainerCli

    from vante.cli import app
    from vante.project import init_project, new_investigation

    for name in list(os.environ):
        if name.startswith("VANTE_"):
            monkeypatch.delenv(name)

    secret = "shodan-cli-secret-3333"
    xdg = tmp_path / "xdg"
    config_file = xdg / "vante" / "config.toml"
    config_file.parent.mkdir(parents=True)
    config_file.write_text(f'[keys]\nshodan = "{secret}"\n', encoding="utf-8")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))

    project = asyncio.run(init_project(tmp_path / "case"))
    asyncio.run(new_investigation(project, "inv-1", ["domain:example.com"]))
    monkeypatch.chdir(project)

    registry = fake_container_registry()
    assert isinstance(registry, Registry)
    failing_cli = FakeContainerCli(
        exit_status=2,
        stderr=f"boom: {secret}\n".encode(),
    )
    replace_dependencies(monkeypatch, registry=lambda: registry, containers=failing_cli)
    # The built-in specialists name adapters this fake registry lacks; `dev run`'s blackboard
    # (ADR-0023) would refuse them before the run.
    no_specialists = tmp_path / "specialists"
    no_specialists.mkdir()
    replace_dependencies(monkeypatch, specialists_dir=no_specialists)

    result = runner.invoke(app, ["dev", "run", "leaky-tool", "e1"])

    assert result.exit_code == 1
    assert secret not in result.output
    assert "[REDACTED:keys.shodan]" in result.output


@pytest.mark.usefixtures("containers")
@pytest.mark.parametrize(
    ("invalid_config", "refusal"),
    [
        (False, "invalid seed 'domain:[REDACTED:keys.demo].example'"),
        # The config is checked first, so this error names the setting and not the seed.
        (True, "VANTE_EGRESS__PROFILE: no egress profile is named [REDACTED:keys.demo]"),
    ],
    ids=["valid config", "invalid config"],
)
def test_inv_new_neither_shows_nor_stores_a_secret_that_a_seed_quotes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, invalid_config: bool, refusal: str
) -> None:
    from cli_support import runner

    from vante.cli import app

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    assert runner.invoke(app, ["init"]).exit_code == 0
    secret = "sample-secret-812"
    monkeypatch.setenv("VANTE_KEYS__DEMO", secret)
    if invalid_config:
        monkeypatch.setenv("VANTE_EGRESS__PROFILE", secret)
    result = runner.invoke(app, ["inv", "new", "case", "--seed", f"domain:{secret}.example"])
    assert result.exit_code == 1
    assert refusal in result.output
    assert secret not in result.output
    assert not (tmp_path / "investigations" / "case").exists()
    assert secret.encode() not in (tmp_path / "vante.db").read_bytes()


@pytest.mark.parametrize("source", ["name", "project"])
def test_inv_new_refuses_secret_names_and_forbidden_project_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    from typer.testing import CliRunner

    from vante.cli import app

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    runner = CliRunner()
    assert runner.invoke(app, ["init"]).exit_code == 0
    marker = "demo-slug-812"
    if source == "name":
        monkeypatch.setenv("VANTE_KEYS__DEMO", marker)
        name = f"case-{marker}"
    else:
        (tmp_path / "vante.toml").write_text(f'[keys]\ndemo = "{marker}"\n')
        name = "case"
    result = runner.invoke(app, ["inv", "new", name])
    assert result.exit_code == 1
    assert marker not in result.output
    assert not (tmp_path / "investigations" / name).exists()
    assert marker.encode() not in (tmp_path / "vante.db").read_bytes()


@pytest.mark.usefixtures("containers")
def test_seed_normalization_cannot_reveal_a_configured_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cli_support import runner

    from vante.cli import app

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("VANTE_KEYS__DEMO", "Fixture-Marker")
    assert runner.invoke(app, ["init"]).exit_code == 0
    result = runner.invoke(app, ["inv", "new", "case", "--seed", "domain:Fixture-Marker.example"])
    assert "fixture-marker" not in result.output.lower()
    assert result.exit_code == 1
    assert "invalid seed 'domain:[REDACTED:keys.demo].example'" in result.output
    assert not (tmp_path / "investigations" / "case").exists()
    assert b"fixture-marker" not in (tmp_path / "vante.db").read_bytes().lower()


@pytest.mark.parametrize(
    ("args", "hint"),
    [
        (["export", "--format", "fixture-marker"], "--format"),
        (["fixture-marker"], "command"),
        (["--fixture-marker"], "option"),
    ],
)
def test_argument_validation_redacts_invalid_choice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, args: list[str], hint: str
) -> None:
    from rich.text import Text
    from typer.testing import CliRunner

    from vante.cli import app

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("VANTE_KEYS__DEMO", "fixture-marker")
    result = CliRunner().invoke(app, args, color=True)
    assert result.exit_code == 2
    rendered = Text.from_ansi(result.output).plain
    assert "fixture-marker" not in rendered
    assert hint in rendered


def test_inv_new_stores_and_echoes_a_redacted_purpose(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from typer.testing import CliRunner

    from vante.cli import app

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    runner = CliRunner()
    assert runner.invoke(app, ["init"]).exit_code == 0
    secret = "sample-purpose-812"
    monkeypatch.setenv("VANTE_KEYS__DEMO", secret)
    result = runner.invoke(app, ["inv", "new", "case", "--purpose", f"check {secret} exposure"])
    assert result.exit_code == 0, result.output
    assert secret not in result.output
    assert "Purpose: check [REDACTED:keys.demo] exposure" in result.output
    for db_file in tmp_path.glob("vante.db*"):
        assert secret.encode() not in db_file.read_bytes()


def test_invalid_global_config_names_the_file_and_every_bad_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from typer.testing import CliRunner

    from vante.cli import app

    config_file = isolated_global_config(
        tmp_path, monkeypatch, "[container]\ncli = 42\n[bogus]\nx = 1\n"
    )

    result = CliRunner().invoke(app, ["doctor"])

    assert result.exit_code == 1
    assert f"error: {config_file}:" in result.output
    assert "container.cli: Input should be a valid string" in result.output
    assert "bogus.x is not a known setting" in result.output


def test_invalid_global_config_withholds_secret_values_its_errors_would_echo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from typer.testing import CliRunner

    from vante.cli import app

    secret = "fixture-global-secret-77"
    isolated_global_config(
        tmp_path,
        monkeypatch,
        f'[keys]\nhibp = "{secret}"\n[container]\nextra_args = ["{secret}"]\n',
    )

    result = CliRunner().invoke(app, ["doctor"])

    assert result.exit_code == 1
    assert secret not in result.output
    assert "container.extra_args: Value error, [REDACTED:keys.hibp] is not allowed" in (
        result.output
    )


@pytest.mark.parametrize(
    ("args", "usage_error"),
    [
        (["tool", "list"], "No such command 'tool'"),
        (["tools", "lst"], "No such command 'lst'"),
        (["doctor", "--bogus"], "No such option: --bogus"),
        (["inv", "new"], "Missing argument"),
    ],
)
def test_usage_errors_win_over_an_invalid_global_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, args: list[str], usage_error: str
) -> None:
    from rich.text import Text
    from typer.testing import CliRunner

    from vante.cli import app

    isolated_global_config(tmp_path, monkeypatch, "[container]\ncli = 42\n")

    result = CliRunner().invoke(app, args)

    assert result.exit_code == 2
    # Rich colours the usage error when it detects CI, splitting the text with ANSI codes.
    rendered = Text.from_ansi(result.output).plain
    assert usage_error in rendered
    assert "container.cli" not in rendered


def test_help_wins_over_an_invalid_global_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from typer.testing import CliRunner

    from vante.cli import app

    isolated_global_config(tmp_path, monkeypatch, "[container]\ncli = 42\n")

    result = CliRunner().invoke(app, ["tools", "info", "--help"])

    assert result.exit_code == 0
    assert "Show an adapter's manifest" in result.output


def test_usage_errors_redact_secrets_from_an_invalid_global_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from typer.testing import CliRunner

    from vante.cli import app

    secret = "fixture-global-secret-78"
    isolated_global_config(
        tmp_path, monkeypatch, f'[keys]\nhibp = "{secret}"\n[container]\ncli = 42\n'
    )

    result = CliRunner().invoke(app, [secret])

    assert result.exit_code == 2
    assert secret not in result.output
    assert "No such command" in result.output


def test_unexpected_cli_errors_reach_the_traceback_redacted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:

    from cli_support import replace_dependencies, runner

    from vante.cli import app

    secret = "fixture-unexpected-secret-1"
    isolated_global_config(tmp_path, monkeypatch, f'[keys]\nhibp = "{secret}"\n')

    def explode(*_args: object, **_kwargs: object) -> None:
        try:
            raise LookupError(f"inner {secret}")
        except LookupError as inner:
            raise ValueError(f"outer {secret}") from inner

    replace_dependencies(monkeypatch, registry=explode)

    result = runner.invoke(app, ["doctor"])

    assert isinstance(result.exception, ValueError)
    shown = "".join(traceback.format_exception(result.exception))
    assert secret not in shown
    assert "outer [REDACTED:keys.hibp]" in shown
    assert secret not in result.output


@pytest.mark.parametrize(
    "args",
    [["init", "other"], ["ls"], ["graph"], ["export"], ["inv", "new", "case"]],
)
def test_commands_that_need_no_global_config_run_with_an_invalid_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, args: list[str]
) -> None:
    from typer.testing import CliRunner

    from vante.cli import app

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    runner = CliRunner()
    assert runner.invoke(app, ["init"]).exit_code == 0
    isolated_global_config(tmp_path, monkeypatch, "[container]\ncli = 42\n")

    result = runner.invoke(app, args)

    assert result.exit_code == 0, result.output
    assert "container.cli" not in result.output


def test_an_invalid_global_config_withholds_a_key_written_as_a_number(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from typer.testing import CliRunner

    from vante.cli import app

    isolated_global_config(
        tmp_path,
        monkeypatch,
        '[keys]\nhibp = 12345678901\n[container]\nextra_args = ["12345678901"]\n',
    )

    result = CliRunner().invoke(app, ["doctor"])

    assert result.exit_code == 1
    assert "12345678901" not in result.output
    assert "[REDACTED:keys.hibp]" in result.output
