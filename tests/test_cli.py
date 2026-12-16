from typer.testing import CliRunner

from vante import __version__
from vante.cli import app

runner = CliRunner()


def test_version_flag_prints_installed_version() -> None:
    result = runner.invoke(app, ["--version"])

    assert result.exit_code == 0
    assert result.stdout == f"vante {__version__}\n"
