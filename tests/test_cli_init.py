import asyncio
import re
from pathlib import Path

import pytest
from typer.testing import CliRunner

from vante.cli import app
from vante.config import Config, load_config
from vante.store import Store, StoreError

runner = CliRunner()

_COMMENTED_SETTING = re.compile(r"^# (\[[a-z_.]+\]|[a-z_]+ = .+)$", re.MULTILINE)


@pytest.fixture
def cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    directory = tmp_path / "case"
    directory.mkdir()
    monkeypatch.chdir(directory)
    return directory


def test_init_creates_a_project_in_the_current_directory(cwd: Path, tmp_path: Path) -> None:
    result = runner.invoke(app, ["init"])

    assert result.exit_code == 0, result.output
    assert (cwd / "vante.db").is_file()
    assert (cwd / "artifacts").is_dir()
    config = load_config(project_dir=cwd, env={"XDG_CONFIG_HOME": str(tmp_path / "xdg")})
    assert config == Config()
    assert str(cwd) in result.output


@pytest.mark.parametrize("existing", ["vante.toml", "vante.db"])
def test_init_refuses_a_directory_that_already_holds_a_project(cwd: Path, existing: str) -> None:
    (cwd / existing).write_text("keep me", encoding="utf-8")

    result = runner.invoke(app, ["init"])

    assert result.exit_code == 1
    assert f"{existing} exists" in result.stderr
    assert (cwd / existing).read_text(encoding="utf-8") == "keep me"
    assert sorted(p.name for p in cwd.iterdir()) == [existing]


def test_init_twice_refuses_the_second_time(cwd: Path) -> None:
    assert runner.invoke(app, ["init"]).exit_code == 0

    result = runner.invoke(app, ["init"])

    assert result.exit_code == 1
    assert "already holds a project" in result.stderr


def test_init_creates_the_project_in_a_given_directory(cwd: Path) -> None:
    result = runner.invoke(app, ["init", "sub/case"])

    assert result.exit_code == 0, result.output
    assert (cwd / "sub" / "case" / "vante.toml").is_file()
    assert (cwd / "sub" / "case" / "vante.db").is_file()
    assert not (cwd / "vante.toml").exists()


def test_the_project_store_opens_empty_after_init(cwd: Path) -> None:
    runner.invoke(app, ["init"])

    async def investigations() -> list[str]:
        async with await Store.open(cwd) as store:
            return [i.name for i in (await store.snapshot()).investigations]

    assert asyncio.run(investigations()) == []


def test_the_commented_out_settings_in_the_project_config_are_valid(
    cwd: Path, tmp_path: Path
) -> None:
    runner.invoke(app, ["init"])
    config_file = cwd / "vante.toml"
    text = config_file.read_text(encoding="utf-8")
    config_file.write_text(_COMMENTED_SETTING.sub(r"\1", text), encoding="utf-8")

    config = load_config(project_dir=cwd, env={"XDG_CONFIG_HOME": str(tmp_path / "xdg")})

    assert config.dns == Config().dns
    assert config.egress.profile == "direct"
    assert config.egress.adapters == {"subfinder": "direct"}
    limits = config.adapters["subfinder"].limits
    assert None not in (limits.memory, limits.cpus, limits.pids, limits.tmpfs_size, limits.timeout)


def test_init_cleans_up_when_the_store_cant_be_created(
    cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def refuse(project_dir: Path) -> Store:
        (project_dir / "vante.db").touch()
        raise StoreError("vante.db can't use WAL journaling")

    monkeypatch.setattr(Store, "open", refuse)

    result = runner.invoke(app, ["init"])

    assert result.exit_code == 1
    assert "can't use WAL journaling" in result.stderr
    assert not (cwd / "vante.toml").exists()
    assert not (cwd / "vante.db").exists()
