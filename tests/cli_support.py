"""Run vante's commands as the analyst does, and read what they print."""

import re

from typer.testing import CliRunner

from vante.cli import app

runner = CliRunner()

KEY = "sk-gw-fake-key-for-tests-0123456789"
LABEL = "providers.gateway.api_key"
ACCOUNT = f"{LABEL}@https://gateway.example/v1"
GLOBAL = (
    '[providers.gateway]\nbase_url = "https://gateway.example/v1"\n'
    '[models]\nlead = "gateway:big-model"\n'
)
"""A global config with one provider, whose key is stored under `ACCOUNT`."""

COMMENTED_SETTING = re.compile(r"^# (\[[a-z_.]+\]|[a-z_]+ = .+)$", re.MULTILINE)
"""A setting that a new config file shows commented out."""


def new_investigation(name: str, *seeds: str, purpose: str = "") -> None:
    args = ["inv", "new", name]
    for seed in seeds:
        args += ["--seed", seed]
    if purpose:
        args += ["--purpose", purpose]
    result = runner.invoke(app, args)
    assert result.exit_code == 0, result.output


def lines(output: str) -> list[str]:
    return [" ".join(line.split()) for line in output.splitlines()]
