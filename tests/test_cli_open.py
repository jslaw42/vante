"""The `vante open` CLI command: launching the interactive session and lock contention."""

import asyncio
import io
import os
from pathlib import Path

import httpx
import pytest
from fake_containers import FakeContainerCli
from fake_llm import FAKE_LEAD, ScriptedCall, ScriptedChatModel, ScriptedTurn
from fake_terminal import PanelOutput, scripted_input
from rich.console import Console
from test_adapters_dns import RESOLVER, replay_fixtures
from test_container_runner import FOUND_WWW, REGISTRY_FIXTURES
from typer.testing import CliRunner

from vante import cli, llm
from vante.adapters.registry import load_registry
from vante.cli import app
from vante.project import project_lock
from vante.schema import VanteId
from vante.store import LeadState, Store

runner = CliRunner()


@pytest.fixture(autouse=True)
def environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith("VANTE_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("VANTE_DNS__RESOLVER", RESOLVER)
    monkeypatch.setenv("VANTE_MODELS__LEAD", FAKE_LEAD)
    monkeypatch.setattr(cli, "dev_run_transport", lambda: httpx.MockTransport(replay_fixtures))
    monkeypatch.setattr(
        cli,
        "adapter_registry",
        lambda: load_registry(
            adapters_dir=REGISTRY_FIXTURES / "adapters",
            lock=REGISTRY_FIXTURES / "images.lock",
        ),
    )


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(cli, "interactive_terminal", lambda: True)
    directory = tmp_path / "case"
    directory.mkdir()
    monkeypatch.chdir(directory)
    assert runner.invoke(app, ["init"]).exit_code == 0
    return directory


def new_investigation(name: str, *seeds: str, purpose: str = "") -> None:
    args = ["inv", "new", name]
    for seed in seeds:
        args += ["--seed", seed]
    if purpose:
        args += ["--purpose", purpose]
    result = runner.invoke(app, args)
    assert result.exit_code == 0, result.output


def test_vante_open_help() -> None:
    result = runner.invoke(app, ["open", "--help"])
    assert result.exit_code == 0
    assert "session" in result.output.lower()


def test_vante_open_runs_scripted_session_and_defaults_to_only_investigation(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    containers = FakeContainerCli(stdout=FOUND_WWW)
    monkeypatch.setattr(cli, "container_cli", lambda: containers)
    fake = ScriptedChatModel(
        script=[
            ScriptedTurn(
                tool_calls=(
                    ScriptedCall("run_adapter", {"name": "subfinder", "entity_ids": ["e1"]}),
                )
            ),
            ScriptedTurn(
                tool_calls=(ScriptedCall("finish", {"report": "Found www.example.com."}),)
            ),
        ]
    )
    monkeypatch.setattr(llm, "test_chat_model", lambda *_: fake)
    monkeypatch.setenv("VANTE_MODELS__LEAD", FAKE_LEAD)
    new_investigation("acme", "domain:example.com", purpose="CLI session test")

    buf = io.StringIO()
    console = Console(file=buf, width=120, no_color=True, highlight=False)
    with scripted_input() as pipe:
        monkeypatch.setattr("vante.session.run_app", pipe.drive(PanelOutput(), console))
        pipe.send_text("/leads\n/status\n/quit\n")
        # Omit investigation name: defaults to the project's only investigation.
        result = runner.invoke(app, ["open"])

    assert result.exit_code == 0, result.output
    out = buf.getvalue()
    assert "Investigation: acme" in out
    assert "CLI session test" in out
    assert "infra-mapper" in out
    assert "l1" in out

    # Also verify explicit investigation name works and approves/runs a lead.
    buf2 = io.StringIO()
    console2 = Console(file=buf2, width=120, no_color=True, highlight=False)
    with scripted_input() as pipe2:
        monkeypatch.setattr("vante.session.run_app", pipe2.drive(PanelOutput(), console2))
        pipe2.send_text("/run infra-mapper e1\n/quit\ny\n")
        result2 = runner.invoke(app, ["open", "acme"])

    assert result2.exit_code == 0, result2.output
    assert "l2" in buf2.getvalue()

    async def inspect() -> None:
        async with await Store.open(project) as store:
            l2 = await store.get_lead(VanteId.parse("l2"))
            assert l2.state in (LeadState.APPROVED, LeadState.DONE)

    asyncio.run(inspect())


async def test_vante_open_fails_when_project_is_locked_by_another_session(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC #3: a second `vante open` on the same project fails with a lock error."""
    monkeypatch.setattr(cli, "container_cli", lambda: FakeContainerCli())
    await asyncio.to_thread(new_investigation, "acme", "domain:example.com")

    async with project_lock(project):
        result = await asyncio.to_thread(runner.invoke, app, ["open", "acme"])

    assert result.exit_code == 1
    assert "open in another session" in result.output


def test_vante_open_fails_for_unknown_investigation_and_outside_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli, "interactive_terminal", lambda: True)
    outside = tmp_path / "empty"
    outside.mkdir()
    monkeypatch.chdir(outside)
    result = runner.invoke(app, ["open", "acme"])
    assert result.exit_code == 1
    assert "no vante project" in result.output

    case = tmp_path / "case"
    case.mkdir()
    monkeypatch.chdir(case)
    assert runner.invoke(app, ["init"]).exit_code == 0
    monkeypatch.setattr(cli, "container_cli", lambda: FakeContainerCli())
    missing = runner.invoke(app, ["open", "does-not-exist"])
    assert missing.exit_code == 1
    assert "does-not-exist" in missing.output


def test_vante_open_multi_investigation_hint_names_positional_arg(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli, "container_cli", lambda: FakeContainerCli())
    new_investigation("acme", "domain:example.com")
    new_investigation("beta", "domain:example.org")

    result = runner.invoke(app, ["open"])

    assert result.exit_code == 1
    assert "acme" in result.output
    assert "beta" in result.output
    assert "vante open <name>" in result.output
    assert "--inv" not in result.output


def test_vante_open_handles_keyboard_interrupt_without_traceback(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import vante.session as session_mod

    monkeypatch.setattr(cli, "container_cli", lambda: FakeContainerCli())
    new_investigation("acme", "domain:example.com")

    async def _interrupted(*_args: object, **_kwargs: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(session_mod, "run_session", _interrupted)
    result = runner.invoke(app, ["open", "acme"])

    assert result.exit_code == 0
    assert "Traceback" not in result.output


def test_open_requires_a_terminal() -> None:
    result = runner.invoke(app, ["open"])
    assert result.exit_code != 0
    assert "stdin and stdout must both be terminals" in result.output
