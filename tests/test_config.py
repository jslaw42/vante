from pathlib import Path

import pytest
from pydantic import ValidationError

from vante.config import ConfigError, load_config

QUAD9 = "https://dns.quad9.net/dns-query"


@pytest.fixture
def env(tmp_path: Path) -> dict[str, str]:
    """An environment whose XDG config home is an empty tmp dir, never the real one."""
    return {"XDG_CONFIG_HOME": str(tmp_path / "xdg")}


def test_defaults_apply_when_no_config_exists(env: dict[str, str]) -> None:
    config = load_config(env=env)

    assert str(config.dns.resolver) == QUAD9
    assert config.tracing.langsmith is False


def write(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    return path


def global_config(env: dict[str, str]) -> Path:
    return Path(env["XDG_CONFIG_HOME"]) / "vante" / "config.toml"


def test_global_config_overrides_defaults(env: dict[str, str]) -> None:
    write(global_config(env), '[dns]\nresolver = "https://global.example/dns-query"\n')

    config = load_config(env=env)

    assert str(config.dns.resolver) == "https://global.example/dns-query"


def test_project_config_overrides_global_config(env: dict[str, str], tmp_path: Path) -> None:
    write(global_config(env), '[dns]\nresolver = "https://global.example/dns-query"\n')
    project = tmp_path / "project"
    write(project / "vante.toml", '[dns]\nresolver = "https://project.example/dns-query"\n')

    config = load_config(project_dir=project, env=env)

    assert str(config.dns.resolver) == "https://project.example/dns-query"


def test_project_config_refuses_a_global_only_key(env: dict[str, str], tmp_path: Path) -> None:
    project_toml = write(tmp_path / "project" / "vante.toml", "[tracing]\nlangsmith = true\n")

    with pytest.raises(ConfigError) as excinfo:
        load_config(project_dir=project_toml.parent, env=env)

    message = str(excinfo.value)
    assert str(project_toml) in message
    assert "tracing.langsmith" in message
    assert "global config" in message


def test_project_config_refuses_an_api_key(env: dict[str, str], tmp_path: Path) -> None:
    project_toml = write(tmp_path / "project" / "vante.toml", 'api_key = "sk-leaked"\n')

    with pytest.raises(ConfigError) as excinfo:
        load_config(project_dir=project_toml.parent, env=env)

    message = str(excinfo.value)
    assert str(project_toml) in message
    assert "api_key" in message
    assert "sk-leaked" not in message


def test_investigation_config_refuses_a_project_level_key(
    env: dict[str, str], tmp_path: Path
) -> None:
    investigation_toml = write(
        tmp_path / "project" / "investigations" / "acme" / "vante.toml",
        '[dns]\nresolver = "https://investigation.example/dns-query"\n',
    )

    with pytest.raises(ConfigError) as excinfo:
        load_config(investigation_dir=investigation_toml.parent, env=env)

    message = str(excinfo.value)
    assert str(investigation_toml) in message
    assert "dns.resolver" in message
    assert "global or project config" in message


def test_environment_overrides_config_files(env: dict[str, str], tmp_path: Path) -> None:
    project = tmp_path / "project"
    write(project / "vante.toml", '[dns]\nresolver = "https://project.example/dns-query"\n')
    env["VANTE_DNS__RESOLVER"] = "https://env.example/dns-query"
    env["VANTE_TRACING__LANGSMITH"] = "true"

    config = load_config(project_dir=project, env=env)

    assert str(config.dns.resolver) == "https://env.example/dns-query"
    assert config.tracing.langsmith is True


def test_unknown_environment_variable_is_an_error_naming_it(env: dict[str, str]) -> None:
    env["VANTE_DNS__RESOLVR"] = "https://env.example/dns-query"

    with pytest.raises(ConfigError, match="VANTE_DNS__RESOLVR"):
        load_config(env=env)


def test_cli_overrides_beat_the_environment(env: dict[str, str]) -> None:
    env["VANTE_DNS__RESOLVER"] = "https://env.example/dns-query"

    config = load_config(
        env=env,
        overrides={"dns.resolver": "https://cli.example/dns-query", "tracing.langsmith": None},
    )

    assert str(config.dns.resolver) == "https://cli.example/dns-query"
    assert config.tracing.langsmith is False  # a flag the analyst didn't pass is None


@pytest.mark.parametrize(
    "resolver", ["http://dns.example/dns-query", "dns.example", "9.9.9.9", "ftp://dns.example/"]
)
def test_resolver_must_be_an_https_url(env: dict[str, str], tmp_path: Path, resolver: str) -> None:
    project_toml = write(tmp_path / "project" / "vante.toml", f'[dns]\nresolver = "{resolver}"\n')

    with pytest.raises(ConfigError) as excinfo:
        load_config(project_dir=project_toml.parent, env=env)

    message = str(excinfo.value)
    assert str(project_toml) in message
    assert "dns.resolver" in message


def test_invalid_environment_value_is_an_error_naming_the_variable(env: dict[str, str]) -> None:
    env["VANTE_DNS__RESOLVER"] = "http://plain.example/dns-query"

    with pytest.raises(ConfigError, match="VANTE_DNS__RESOLVER"):
        load_config(env=env)


def test_malformed_toml_is_an_error_naming_the_file(env: dict[str, str], tmp_path: Path) -> None:
    project_toml = write(tmp_path / "project" / "vante.toml", "[dns\nresolver = \n")

    with pytest.raises(ConfigError) as excinfo:
        load_config(project_dir=project_toml.parent, env=env)

    assert str(project_toml) in str(excinfo.value)


@pytest.mark.parametrize("xdg", [None, "", "relative/xdg"])
def test_global_config_falls_back_to_home_dot_config(tmp_path: Path, xdg: str | None) -> None:
    env = {"HOME": str(tmp_path / "home")}
    if xdg is not None:
        env["XDG_CONFIG_HOME"] = xdg
    write(
        tmp_path / "home" / ".config" / "vante" / "config.toml",
        '[dns]\nresolver = "https://home.example/dns-query"\n',
    )

    config = load_config(env=env)

    assert str(config.dns.resolver) == "https://home.example/dns-query"


def test_langsmith_tracing_ignores_langchain_environment_variables(env: dict[str, str]) -> None:
    env |= {"LANGSMITH_TRACING": "true", "LANGCHAIN_TRACING_V2": "true"}

    config = load_config(env=env)

    assert config.tracing.langsmith is False


def test_effective_config_is_immutable(env: dict[str, str]) -> None:
    config = load_config(env=env)

    with pytest.raises(ValidationError):
        config.tracing.langsmith = True  # ty: ignore[invalid-assignment]


def test_project_config_refuses_credentials_in_the_resolver_url(
    env: dict[str, str], tmp_path: Path
) -> None:
    project_toml = write(
        tmp_path / "project" / "vante.toml",
        '[dns]\nresolver = "https://analyst:hunter2@dns.example/dns-query"\n',
    )

    with pytest.raises(ConfigError) as excinfo:
        load_config(project_dir=project_toml.parent, env=env)

    message = str(excinfo.value)
    assert str(project_toml) in message
    assert "dns.resolver" in message
    assert "hunter2" not in message


def test_environment_variable_nested_under_a_setting_is_an_error(env: dict[str, str]) -> None:
    # The nested variable comes first, so a later merge must not overwrite it silently.
    env |= {"VANTE_DNS__RESOLVER__EXTRA": "x", "VANTE_DNS__RESOLVER": QUAD9}

    with pytest.raises(ConfigError, match="VANTE_DNS__RESOLVER__EXTRA"):
        load_config(env=env)
