"""How far agents may go: auto-approval, depth, concurrency, thinking and scope."""

from pathlib import Path

import pytest
from config_files_support import global_config_file, layer_file, load_with, write

from vante.config import AutoApprovePolicy, ConfigError, load_config


def test_auto_approve_defaults_to_off_and_max_depth_to_two(env: dict[str, str]) -> None:
    config = load_config(env=env)

    assert config.auto_approve is AutoApprovePolicy.OFF
    assert config.blackboard.max_depth == 2


def test_the_investigation_auto_approve_policy_wins_over_the_projects(
    env: dict[str, str], tmp_path: Path
) -> None:
    project = write(tmp_path / "project" / "vante.toml", 'auto_approve = "passive"\n').parent
    assert load_config(project_dir=project, env=env).auto_approve is AutoApprovePolicy.PASSIVE

    investigation = write(tmp_path / "inv" / "vante.toml", 'auto_approve = "off"\n').parent
    config = load_config(project_dir=project, investigation_dir=investigation, env=env)

    assert config.auto_approve is AutoApprovePolicy.OFF


def test_an_unknown_auto_approve_policy_is_refused(env: dict[str, str], tmp_path: Path) -> None:
    project_toml = write(tmp_path / "project" / "vante.toml", 'auto_approve = "everything"\n')

    with pytest.raises(ConfigError) as excinfo:
        load_config(project_dir=project_toml.parent, env=env)

    assert "auto_approve" in str(excinfo.value)


def test_auto_approve_is_refused_in_the_global_config(env: dict[str, str], tmp_path: Path) -> None:
    config_toml = write(global_config_file(env), 'auto_approve = "passive"\n')

    with pytest.raises(ConfigError) as excinfo:
        load_with(env, config_toml, "global")

    assert "auto_approve" in str(excinfo.value)


def test_the_project_config_sets_the_blackboards_depth_cap(
    env: dict[str, str], tmp_path: Path
) -> None:
    project = write(tmp_path / "project" / "vante.toml", "[blackboard]\nmax_depth = 0\n").parent

    assert load_config(project_dir=project, env=env).blackboard.max_depth == 0


@pytest.mark.parametrize("layer", ["global", "investigation"])
def test_the_blackboards_depth_cap_is_refused_outside_the_project_config(
    env: dict[str, str], tmp_path: Path, layer: str
) -> None:
    config_toml = write(layer_file(env, tmp_path, layer), "[blackboard]\nmax_depth = 5\n")

    with pytest.raises(ConfigError) as excinfo:
        load_with(env, config_toml, layer)

    assert "blackboard" in str(excinfo.value)


def test_a_negative_depth_cap_is_refused(env: dict[str, str], tmp_path: Path) -> None:
    project_toml = write(tmp_path / "project" / "vante.toml", "[blackboard]\nmax_depth = -1\n")

    with pytest.raises(ConfigError) as excinfo:
        load_config(project_dir=project_toml.parent, env=env)

    assert "max_depth" in str(excinfo.value)


def test_concurrency_defaults_to_three_specialists_and_four_containers(
    env: dict[str, str],
) -> None:
    config = load_config(env=env)

    assert config.concurrency.specialists == 3
    assert config.concurrency.containers == 4


def test_project_config_and_env_set_concurrency_caps(env: dict[str, str], tmp_path: Path) -> None:
    project = write(
        tmp_path / "project" / "vante.toml",
        "[concurrency]\nspecialists = 2\ncontainers = 6\n",
    ).parent

    from_project = load_config(project_dir=project, env=env)
    assert from_project.concurrency.specialists == 2
    assert from_project.concurrency.containers == 6

    env["VANTE_CONCURRENCY__SPECIALISTS"] = "5"
    env["VANTE_CONCURRENCY__CONTAINERS"] = "2"
    from_env = load_config(project_dir=project, env=env)
    assert from_env.concurrency.specialists == 5
    assert from_env.concurrency.containers == 2


@pytest.mark.parametrize("layer", ["global", "investigation"])
def test_concurrency_is_refused_outside_the_project_config(
    env: dict[str, str], tmp_path: Path, layer: str
) -> None:
    config_toml = write(layer_file(env, tmp_path, layer), "[concurrency]\nspecialists = 2\n")

    with pytest.raises(ConfigError) as excinfo:
        load_with(env, config_toml, layer)

    message = str(excinfo.value)
    assert str(config_toml) in message
    assert "concurrency.specialists" in message
    assert "set it in the project config" in message


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("specialists", "0"),
        ("specialists", "-1"),
        ("specialists", "1.5"),
        ("containers", "0"),
        ("containers", "-2"),
        ("containers", '"many"'),
    ],
)
def test_invalid_concurrency_cap_is_refused_naming_the_key(
    env: dict[str, str], tmp_path: Path, key: str, value: str
) -> None:
    project_toml = write(
        tmp_path / "project" / "vante.toml",
        f"[concurrency]\n{key} = {value}\n",
    )

    with pytest.raises(ConfigError) as excinfo:
        load_config(project_dir=project_toml.parent, env=env)

    assert f"concurrency.{key}" in str(excinfo.value)


def test_thinking_rejects_unknown_effort(env: dict[str, str]) -> None:
    env["VANTE_THINKING__LEAD"] = "max"
    with pytest.raises(ConfigError, match="VANTE_THINKING__LEAD"):
        load_config(env=env)


def test_investigation_scope_is_passive_unless_its_own_config_allows_active(
    env: dict[str, str], tmp_path: Path
) -> None:
    assert load_config(env=env).allow_active is False

    investigation = write(tmp_path / "inv" / "vante.toml", "allow_active = true\n").parent
    config = load_config(investigation_dir=investigation, env=env)

    assert config.allow_active is True


@pytest.mark.parametrize("layer", ["global", "project", "environment", "cli"])
def test_allow_active_is_refused_outside_the_investigation_config(
    env: dict[str, str], tmp_path: Path, layer: str
) -> None:
    if layer == "environment":
        env["VANTE_ALLOW_ACTIVE"] = "true"
    if layer in {"global", "project"}:
        write(layer_file(env, tmp_path, layer), "allow_active = true\n")

    with pytest.raises(ConfigError, match=r"(?i)allow_active.*investigation config"):
        load_config(
            env=env,
            project_dir=tmp_path / "project",
            overrides={"allow_active": True} if layer == "cli" else None,
        )


def test_allow_active_must_be_an_explicit_boolean(env: dict[str, str], tmp_path: Path) -> None:
    investigation = write(tmp_path / "inv" / "vante.toml", 'allow_active = "yes"\n').parent

    with pytest.raises(ConfigError, match="allow_active"):
        load_config(investigation_dir=investigation, env=env)


def test_auto_approve_accepts_on(env: dict[str, str], tmp_path: Path) -> None:
    project = write(tmp_path / "project" / "vante.toml", 'auto_approve = "on"\n').parent

    assert load_config(project_dir=project, env=env).auto_approve is AutoApprovePolicy.ON
