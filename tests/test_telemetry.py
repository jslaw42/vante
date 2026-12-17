"""LangSmith and LangChain tracing is forced off unless vante's own config enables it (ADR-0010)."""

import os
import subprocess
import sys
from pathlib import Path

import pytest
from langchain_core.callbacks.manager import CallbackManager, _configure
from langchain_core.tracers.langchain import LangChainTracer
from langsmith import utils as langsmith_utils

from vante.telemetry import apply_process_tracing, configure_tracing


def _tracing_env() -> dict[str, str]:
    return {
        "LANGSMITH_TRACING": "true",
        "LANGSMITH_TRACING_V2": "true",
        "LANGSMITH_API_KEY": "lsv2_pt_should_be_dropped",
        "LANGSMITH_ENDPOINT": "https://smith.example",
        "LANGSMITH_PROJECT": "secret-project",
        "LANGSMITH_GATEWAY": "https://gateway.example",
        "LANGSMITH_GATEWAY_API_KEY": "gw-secret",
        "LANGSMITH_OTEL_ENABLED": "true",
        "LANGCHAIN_TRACING_V2": "true",
        "LANGCHAIN_TRACING": "true",
        "LANGCHAIN_HANDLER": "langchain",
        "LANGCHAIN_API_KEY": "ls_legacy_key",
        "LANGCHAIN_ENDPOINT": "https://legacy.example",
        "LANGCHAIN_BASE_URL": "https://legacy-base.example",
        "LANGCHAIN_PROJECT": "legacy-project",
        "UNRELATED_VAR": "keep-me",
    }


def test_configure_tracing_off_forces_flags_off_and_drops_langsmith_and_langchain_vars() -> None:
    env = _tracing_env()

    configure_tracing(enabled=False, env=env)

    assert env == {
        "LANGSMITH_TRACING": "false",
        "LANGCHAIN_TRACING_V2": "false",
        "UNRELATED_VAR": "keep-me",
    }


def test_configure_tracing_off_prevents_langchain_from_configuring_a_tracer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name, value in _tracing_env().items():
        monkeypatch.setenv(name, value)

    configure_tracing(enabled=False)

    assert langsmith_utils.tracing_is_enabled() is False
    manager = _configure(CallbackManager)
    assert not any(isinstance(h, LangChainTracer) for h in manager.handlers)


def test_configure_tracing_on_enables_tracing_even_when_ambient_flags_are_unset_or_false(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import langsmith
    from langchain_core.tracers import langchain as lc_tracer

    monkeypatch.setenv("LANGSMITH_TRACING", "false")
    monkeypatch.setenv("LANGSMITH_API_KEY", "lsv2_pt_allowed")
    monkeypatch.setattr(
        lc_tracer,
        "get_client",
        lambda: langsmith.Client(api_key="lsv2_pt_allowed", auto_batch_tracing=False),
    )

    configure_tracing(enabled=True)

    assert os.environ["LANGSMITH_TRACING"] == "true"
    assert os.environ["LANGCHAIN_TRACING_V2"] == "true"
    assert os.environ["LANGSMITH_API_KEY"] == "lsv2_pt_allowed"
    assert langsmith_utils.tracing_is_enabled() is True
    manager = _configure(CallbackManager)
    assert any(isinstance(h, LangChainTracer) for h in manager.handlers)


def test_configure_tracing_on_sets_flags_when_env_is_empty() -> None:
    env: dict[str, str] = {"LANGSMITH_API_KEY": "lsv2_pt_allowed"}

    configure_tracing(enabled=True, env=env)

    assert env == {
        "LANGSMITH_API_KEY": "lsv2_pt_allowed",
        "LANGSMITH_TRACING": "true",
        "LANGCHAIN_TRACING_V2": "true",
    }


def test_apply_process_tracing_defaults_off_and_honours_global_config(tmp_path: Path) -> None:
    xdg = tmp_path / "xdg"
    env = {"XDG_CONFIG_HOME": str(xdg), **_tracing_env()}

    apply_process_tracing(env=env)

    assert env["LANGSMITH_TRACING"] == "false"
    assert env["LANGCHAIN_TRACING_V2"] == "false"
    assert "LANGSMITH_API_KEY" not in env
    assert "LANGCHAIN_API_KEY" not in env

    config_toml = xdg / "vante" / "config.toml"
    config_toml.parent.mkdir(parents=True)
    config_toml.write_text("[tracing]\nlangsmith = true\n")
    enabled_env = {"XDG_CONFIG_HOME": str(xdg), **_tracing_env()}

    apply_process_tracing(env=enabled_env)

    assert enabled_env["LANGSMITH_TRACING"] == "true"
    assert enabled_env["LANGSMITH_API_KEY"] == "lsv2_pt_should_be_dropped"


def test_apply_process_tracing_honours_vante_env_var(tmp_path: Path) -> None:
    env = {
        "XDG_CONFIG_HOME": str(tmp_path / "xdg"),
        "VANTE_TRACING__LANGSMITH": "true",
        "LANGSMITH_TRACING": "true",
        "LANGSMITH_API_KEY": "lsv2_pt_allowed",
    }

    apply_process_tracing(env=env)

    assert env["LANGSMITH_TRACING"] == "true"
    assert env["LANGSMITH_API_KEY"] == "lsv2_pt_allowed"


def test_apply_process_tracing_fails_closed_when_global_config_is_malformed(tmp_path: Path) -> None:
    xdg = tmp_path / "xdg"
    config_toml = xdg / "vante" / "config.toml"
    config_toml.parent.mkdir(parents=True)
    config_toml.write_text("[tracing\nlangsmith = true\n")
    env = {"XDG_CONFIG_HOME": str(xdg), **_tracing_env()}

    apply_process_tracing(env=env)

    assert env["LANGSMITH_TRACING"] == "false"
    assert "LANGSMITH_API_KEY" not in env


@pytest.mark.parametrize(
    ("vante_tracing", "expected_enabled"),
    [
        (None, False),
        ("false", False),
        ("true", True),
    ],
)
def test_cli_process_start_applies_tracing_before_langchain_is_imported(
    tmp_path: Path, vante_tracing: str | None, expected_enabled: bool
) -> None:
    script = (
        "import os, sys\n"
        "from typer.testing import CliRunner\n"
        "from vante.cli import app\n"
        "assert not any(m.startswith(('langchain', 'langgraph', 'langsmith')) "
        "for m in sys.modules)\n"
        "result = CliRunner().invoke(app, ['init', sys.argv[1]])\n"
        "assert result.exit_code == 0, result.output\n"
        "import langsmith\n"
        "from langsmith import utils as ls_utils\n"
        "from langchain_core.callbacks.manager import CallbackManager, _configure\n"
        "from langchain_core.tracers import langchain as lc_tracer\n"
        "from langchain_core.tracers.langchain import LangChainTracer\n"
        "lc_tracer.get_client = lambda: langsmith.Client("
        "api_key=os.environ.get('LANGSMITH_API_KEY', 'unused'), auto_batch_tracing=False)\n"
        "manager = _configure(CallbackManager)\n"
        "has_tracer = any(isinstance(h, LangChainTracer) for h in manager.handlers)\n"
        "print(ls_utils.tracing_is_enabled(), has_tracer, 'LANGSMITH_API_KEY' in os.environ)\n"
    )
    child_env = {
        "PATH": os.environ.get("PATH", ""),
        "XDG_CONFIG_HOME": str(tmp_path / "xdg"),
        "LANGSMITH_TRACING": "true",
        "LANGSMITH_API_KEY": "lsv2_pt_probe",
    }
    if vante_tracing is not None:
        child_env["VANTE_TRACING__LANGSMITH"] = vante_tracing

    proc = subprocess.run(  # noqa: S603 - our own interpreter on our own script
        [sys.executable, "-c", script, str(tmp_path / "project")],
        env=child_env,
        capture_output=True,
        text=True,
        check=True,
    )

    assert proc.stdout.strip() == f"{expected_enabled} {expected_enabled} {expected_enabled}"
