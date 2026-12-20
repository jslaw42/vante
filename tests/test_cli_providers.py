"""`vante providers`: the configured LLM providers, as the analyst inspects them (ADR-0028).

The OS keychain is an in-memory keyring. Nothing here sends a request: `list` reads config only.
"""

import os
from pathlib import Path

import keyring
import pytest
from fake_provider import FakeEndpoint
from typer.testing import CliRunner

from vante.cli import app

runner = CliRunner()

KEY = "sk-gw-fake-key-for-tests-0123456789"
ACCOUNT = "providers.gateway.api_key@https://gateway.example/v1"


@pytest.fixture(autouse=True)
def environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """No real global config or `VANTE_*` variables, and a wide terminal."""
    for name in list(os.environ):
        if name.startswith(("VANTE_", "OPENAI_")):
            monkeypatch.delenv(name)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    (tmp_path / "xdg" / "vante").mkdir(parents=True)
    monkeypatch.setenv("COLUMNS", "400")
    monkeypatch.chdir(tmp_path)


@pytest.fixture
def global_config(tmp_path: Path) -> Path:
    return tmp_path / "xdg" / "vante" / "config.toml"


@pytest.fixture
def endpoint(monkeypatch: pytest.MonkeyPatch) -> FakeEndpoint:
    """An endpoint every LLM request would reach, to show that none does."""
    fake = FakeEndpoint()
    fake.install(monkeypatch)
    return fake


def lines(output: str) -> list[str]:
    return [" ".join(line.split()) for line in output.splitlines()]


def test_list_shows_each_provider_with_where_its_key_comes_from_but_never_the_key(
    global_config: Path, endpoint: FakeEndpoint
) -> None:
    global_config.write_text(
        '[providers.gateway]\nbase_url = "https://Gateway.example/v1/"\n'
        '[providers.ollama]\nbase_url = "http://localhost:11434/v1"\nauth = false\n'
        "streaming = false\n"
        '[models]\nlead = "gateway:big-model"\nreport = "ollama:qwen3:32b"\n'
    )
    keyring.set_password("vante", ACCOUNT, KEY)

    result = runner.invoke(app, ["providers", "list"])

    assert result.exit_code == 0, result.output
    assert lines(result.output) == [
        "gateway https://gateway.example/v1",
        f"key: from the OS keychain (service vante, account {ACCOUNT})",
        "transport: remote, through the egress profile direct",
        "streaming: on",
        "used by: lead, specialist",
        f"defined in: global config {global_config}",
        "ollama http://localhost:11434/v1",
        "key: none (auth = false)",
        "transport: on this machine, direct",
        "streaming: off",
        "used by: report",
        f"defined in: global config {global_config}",
    ]
    assert KEY not in result.output
    assert endpoint.requests == []
    assert endpoint.connects == []


def test_list_without_any_provider_says_how_to_configure_one(global_config: Path) -> None:
    result = runner.invoke(app, ["providers", "list"])

    assert result.exit_code == 0, result.output
    assert lines(result.output) == [
        "No providers are configured; run `vante setup`, or define [providers.<alias>] in "
        f"{global_config}"
    ]


def test_list_names_the_variables_of_an_environment_only_provider_and_a_missing_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("VANTE_PROVIDERS__WORK_GW__BASE_URL", "http://10.0.0.5:8000/v1")
    monkeypatch.setenv("VANTE_PROVIDERS__WORK_GW__ALLOW_INSECURE", "true")
    monkeypatch.setenv("VANTE_LLM__EGRESS", "direct")

    result = runner.invoke(app, ["providers", "list"])

    assert result.exit_code == 0, result.output
    assert lines(result.output) == [
        "work_gw http://10.0.0.5:8000/v1",
        "key: missing; run `vante setup` to store one in the OS keychain, or set "
        "VANTE_PROVIDERS__WORK_GW__API_KEY",
        "transport: remote over plain HTTP (allow_insecure), through the egress profile direct",
        "streaming: on",
        "used by: no role",
        "defined in: VANTE_PROVIDERS__WORK_GW__BASE_URL",
    ]


def test_list_shows_the_roles_the_current_projects_models_give_each_provider(
    tmp_path: Path, global_config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    global_config.write_text(
        '[providers.gateway]\nbase_url = "https://gateway.example/v1"\napi_key = "' + KEY + '"\n'
        '[providers.ollama]\nbase_url = "http://127.0.0.1:11434/v1"\nauth = false\n'
        '[models]\nlead = "gateway:big-model"\n'
    )
    assert runner.invoke(app, ["init", "case"]).exit_code == 0
    project = tmp_path / "case"
    with (project / "vante.toml").open("a") as config:
        config.write('\n[models]\nspecialist = "ollama:qwen3:32b"\n')
    monkeypatch.chdir(project)

    result = runner.invoke(app, ["providers", "list"])

    assert result.exit_code == 0, result.output
    shown = lines(result.output)
    assert f"key: from global config {global_config}" in shown
    assert [line for line in shown if line.startswith("used by:")] == [
        "used by: lead, report",
        "used by: specialist",
    ]
    assert KEY not in result.output
