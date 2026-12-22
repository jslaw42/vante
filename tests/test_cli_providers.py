"""`vante providers`: the configured LLM providers, as the analyst inspects them (ADR-0028).

The OS keychain is an in-memory keyring. Nothing here sends a request: `list` reads config only.
"""

from pathlib import Path

import keyring
import pytest
from cli_support import ACCOUNT, KEY, lines, runner
from fake_provider import FakeEndpoint

from vante.cli import app

pytestmark = pytest.mark.usefixtures("clean_environment", "global_config")


@pytest.fixture(autouse=True)
def environment(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A wide terminal, outside a project."""
    monkeypatch.setenv("COLUMNS", "400")
    monkeypatch.chdir(tmp_path)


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
