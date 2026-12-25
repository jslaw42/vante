"""`vante init` offers setup, and creates the project whatever becomes of it.

The container CLI is a fake that never runs Docker, the OS keychain is an in-memory keyring,
and the LLM provider is the real client over a fake transport.
"""

import tomllib
from pathlib import Path
from typing import Any, override

import keyring
import pytest
import typer
from cli_support import ACCOUNT, KEY, lines, replace_dependencies, runner
from fake_containers import FakeContainerCli
from fake_provider import FakeEndpoint
from setup_support import FileKeyring

from vante.adapters.images import ImagesLockError
from vante.adapters.manifest import ManifestError
from vante.adapters.registry import Registry
from vante.cli import app
from vante.config import ConfigError

pytestmark = pytest.mark.usefixtures("setup_environment")


@pytest.fixture
def interactive(monkeypatch: pytest.MonkeyPatch) -> None:
    replace_dependencies(monkeypatch, can_ask=lambda: True)


@pytest.mark.usefixtures("interactive")
def test_init_offers_setup_when_no_key_resolves_and_then_creates_the_project(
    containers: FakeContainerCli, provider: FakeEndpoint, tmp_path: Path
) -> None:
    result = runner.invoke(app, ["init", "case"], input=f"y\ny\n{KEY}\n\n")

    assert result.exit_code == 0, result.output
    assert "No LLM provider key is configured. Run `vante setup` first? [Y/n]: y" in result.output
    assert "vante is ready." in result.output
    assert keyring.get_password("vante", ACCOUNT) == KEY
    assert (tmp_path / "case" / "vante.db").is_file()


@pytest.mark.usefixtures("interactive")
def test_init_creates_the_project_when_setup_is_declined(
    containers: FakeContainerCli, provider: FakeEndpoint, tmp_path: Path
) -> None:
    result = runner.invoke(app, ["init", "case"], input="n\n")

    assert result.exit_code == 0, result.output
    assert "vante is ready." not in result.output
    assert containers.log == []
    assert (tmp_path / "case" / "vante.db").is_file()


@pytest.mark.usefixtures("interactive")
def test_init_doesnt_offer_setup_when_a_key_resolves(
    containers: FakeContainerCli, provider: FakeEndpoint, tmp_path: Path
) -> None:
    keyring.set_password("vante", ACCOUNT, KEY)

    result = runner.invoke(app, ["init", "case"], input="")

    assert result.exit_code == 0, result.output
    assert "vante setup" not in result.output
    assert (tmp_path / "case" / "vante.db").is_file()


def test_init_without_a_terminal_only_hints_at_setup(
    containers: FakeContainerCli, provider: FakeEndpoint, tmp_path: Path
) -> None:
    result = runner.invoke(app, ["init", "case"], input="")

    assert result.exit_code == 0, result.output
    assert (
        "No API key is configured for the provider gateway, so sessions can't start; run "
        "`vante setup` to store one in the OS keychain, or set VANTE_PROVIDERS__GATEWAY__API_KEY"
    ) in lines(result.output)
    assert containers.log == []
    assert (tmp_path / "case" / "vante.db").is_file()


@pytest.mark.usefixtures("interactive")
def test_init_offers_setup_when_no_lead_model_is_configured(
    containers: FakeContainerCli, provider: FakeEndpoint, global_config: Path, tmp_path: Path
) -> None:
    global_config.write_text("")
    answers = ["y", "n", "ollama", "http://localhost:11434/v1", "n", "qwen3:32b", "n"]

    result = runner.invoke(app, ["init", "case"], input="\n".join(answers) + "\n")

    assert result.exit_code == 0, result.output
    assert "No lead model is configured. Run `vante setup` first? [Y/n]: y" in result.output
    assert "vante is ready." in result.output
    assert tomllib.loads(global_config.read_text())["models"] == {"lead": "ollama:qwen3:32b"}
    assert (tmp_path / "case" / "vante.db").is_file()


def test_init_without_a_terminal_or_a_lead_model_only_hints_at_setup(
    containers: FakeContainerCli, provider: FakeEndpoint, global_config: Path, tmp_path: Path
) -> None:
    global_config.write_text("")

    result = runner.invoke(app, ["init", "case"], input="")

    assert result.exit_code == 0, result.output
    assert (
        "No lead model is configured, so sessions can't start; run `vante setup`, or set "
        f'[models] lead = "<provider>:<model>" in {global_config}'
    ) in lines(result.output)
    assert containers.log == []
    assert (tmp_path / "case" / "vante.db").is_file()


@pytest.mark.usefixtures("interactive")
def test_init_in_an_existing_project_fails_before_offering_setup(
    containers: FakeContainerCli, provider: FakeEndpoint, tmp_path: Path
) -> None:
    keyring.set_password("vante", ACCOUNT, KEY)
    assert runner.invoke(app, ["init", "case"]).exit_code == 0
    keyring.get_keyring().delete_password("vante", ACCOUNT)

    result = runner.invoke(app, ["init", "case"], input="y\ny\n")

    assert result.exit_code == 1, result.output
    assert "already holds a project: vante.toml exists" in result.output
    assert "vante setup" not in result.output
    assert containers.log == []


@pytest.mark.usefixtures("interactive", "containers", "provider")
@pytest.mark.parametrize(
    ("error", "shown_as"),
    [
        (
            ManifestError("adapters/subfinder/manifest.toml: timeout must be positive"),
            "error: adapters/subfinder/manifest.toml: timeout must be positive",
        ),
        (
            ImagesLockError("images.lock: [images] subfinder has no digest"),
            "error: images.lock: [images] subfinder has no digest",
        ),
        (
            ConfigError("config.toml: container.cli: String should have at least 1 character"),
            "error: config.toml: container.cli: String should have at least 1 character",
        ),
        (
            PermissionError(13, "Permission denied", "/opt/vante/adapters"),
            "error: [Errno 13] Permission denied: '/opt/vante/adapters'",
        ),
        (
            RuntimeError("the keychain's helper crashed"),
            "error: RuntimeError: the keychain's helper crashed",
        ),
    ],
    ids=["manifest", "images-lock", "config", "os", "anything-else"],
)
def test_init_creates_the_project_when_setup_fails_with_an_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
    shown_as: str,
) -> None:
    def broken() -> Registry:
        raise error

    replace_dependencies(monkeypatch, registry=broken)

    result = runner.invoke(app, ["init", "case"], input="y\n")

    assert result.exit_code == 0, result.output
    shown = lines(result.output)
    assert shown_as in shown
    assert "Setup stopped; creating the project anyway. Run `vante setup` to finish it." in shown
    assert (tmp_path / "case" / "vante.db").is_file()


@pytest.mark.usefixtures("interactive")
def test_init_creates_the_project_when_the_keychain_fails_while_looking_for_a_key(
    containers: FakeContainerCli, provider: FakeEndpoint, tmp_path: Path
) -> None:
    class CrashingKeychain(FileKeyring):
        priority = 5

        @override
        def get_password(self, service: str, username: str) -> str | None:
            raise RuntimeError("the keychain's helper crashed")

    keyring.set_keyring(CrashingKeychain())

    result = runner.invoke(app, ["init", "case"], input="y\n")

    assert result.exit_code == 0, result.output
    shown = lines(result.output)
    assert "error: RuntimeError: the keychain's helper crashed" in shown
    assert "Setup stopped; creating the project anyway. Run `vante setup` to finish it." in shown
    assert (tmp_path / "case" / "vante.db").is_file()


@pytest.mark.usefixtures("interactive")
def test_init_creates_the_project_when_input_ends_at_the_setup_question(
    containers: FakeContainerCli, provider: FakeEndpoint, tmp_path: Path
) -> None:
    result = runner.invoke(app, ["init", "case"], input="")  # Ctrl-D

    assert result.exit_code == 0, result.output
    assert "Setup stopped; creating the project anyway. Run `vante setup` to finish it." in lines(
        result.output
    )
    assert containers.log == []
    assert (tmp_path / "case" / "vante.db").is_file()


@pytest.mark.usefixtures("interactive")
def test_init_creates_the_project_when_the_setup_question_is_interrupted_with_ctrl_c(
    containers: FakeContainerCli,
    provider: FakeEndpoint,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def interrupted(*args: Any, **kwargs: Any) -> bool:
        raise KeyboardInterrupt

    monkeypatch.setattr(typer, "confirm", interrupted)

    result = runner.invoke(app, ["init", "case"])

    assert result.exit_code == 0, result.output
    assert "Setup stopped; creating the project anyway. Run `vante setup` to finish it." in lines(
        result.output
    )
    assert containers.log == []
    assert (tmp_path / "case" / "vante.db").is_file()


@pytest.mark.usefixtures("interactive")
def test_init_creates_the_project_when_the_key_prompt_is_ended_with_ctrl_d(
    containers: FakeContainerCli, provider: FakeEndpoint, tmp_path: Path
) -> None:
    result = runner.invoke(app, ["init", "case"], input="y\ny\n")  # then end of input

    assert result.exit_code == 0, result.output
    assert "Setup stopped; creating the project anyway. Run `vante setup` to finish it." in lines(
        result.output
    )
    assert keyring.get_password("vante", ACCOUNT) is None
    assert (tmp_path / "case" / "vante.db").is_file()


@pytest.mark.usefixtures("interactive")
def test_init_creates_the_project_when_setup_is_interrupted_with_ctrl_c(
    containers: FakeContainerCli,
    provider: FakeEndpoint,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def interrupted(reference: str, **kwargs: Any) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(containers, "pull", interrupted)

    result = runner.invoke(app, ["init", "case"], input="y\ny\n")

    assert result.exit_code == 0, result.output
    assert "Setup stopped; creating the project anyway. Run `vante setup` to finish it." in lines(
        result.output
    )
    assert (tmp_path / "case" / "vante.db").is_file()
