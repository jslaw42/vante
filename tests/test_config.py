"""The config layers: which one wins, what each refuses, and what set a setting."""

from pathlib import Path

import pytest
from config_files_support import global_config_file, layer_file, load_with, write
from pydantic import ValidationError

from vante.config import ConfigError, load_config, setting_source

QUAD9 = "https://dns.quad9.net/dns-query"


def test_defaults_apply_when_no_config_exists(env: dict[str, str]) -> None:
    config = load_config(env=env)

    assert str(config.dns.resolver) == QUAD9
    assert config.tracing.langsmith is False


def test_global_config_overrides_defaults(env: dict[str, str]) -> None:
    write(global_config_file(env), '[dns]\nresolver = "https://global.example/dns-query"\n')

    config = load_config(env=env)

    assert str(config.dns.resolver) == "https://global.example/dns-query"


def test_project_config_overrides_global_config(env: dict[str, str], tmp_path: Path) -> None:
    write(global_config_file(env), '[dns]\nresolver = "https://global.example/dns-query"\n')
    project = tmp_path / "project"
    write(project / "vante.toml", '[dns]\nresolver = "https://project.example/dns-query"\n')

    config = load_config(project_dir=project, env=env)

    assert str(config.dns.resolver) == "https://project.example/dns-query"


@pytest.mark.parametrize("layer", ["global", "project", "investigation", "environment", "cli"])
def test_obsolete_pricing_settings_explain_how_to_remove_them(
    env: dict[str, str], tmp_path: Path, layer: str
) -> None:
    """vante no longer prices usage (ADR-0030): a leftover price table names where it is and
    says to delete it, instead of claiming to be an unknown or misplaced setting."""
    if layer == "environment":
        env["VANTE_PRICING__MODELS__CUSTOM__INPUT"] = "1"
    if layer == "global":
        write(global_config_file(env), '[pricing.models."custom:small"]\ninput = 1.8\noutput = 9\n')
    if layer in {"project", "investigation"}:
        write(layer_file(env, tmp_path, layer), "[pricing.adapters.sample]\nbatch = 0.02\n")

    with pytest.raises(ConfigError) as excinfo:
        load_config(
            env=env,
            project_dir=tmp_path / "project",
            investigation_dir=tmp_path / "investigation",
            overrides={"pricing.models.custom.input": 1} if layer == "cli" else None,
        )

    message = str(excinfo.value)
    assert "no longer prices usage" in message
    assert "remove" in message
    assert "gateway" in message
    assert "global config" not in message
    assert "not a known setting" not in message
    if layer == "environment":
        assert "VANTE_PRICING__MODELS__CUSTOM__INPUT" in message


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


def test_setting_source_is_none_for_a_setting_no_layer_sets(env: dict[str, str]) -> None:
    assert setting_source("adapters.subfinder.limits.memory", env=env) is None


@pytest.mark.parametrize("layer", ["global", "project", "investigation"])
def test_setting_source_names_the_config_file_that_sets_a_setting(
    env: dict[str, str], tmp_path: Path, layer: str
) -> None:
    path = write(layer_file(env, tmp_path, layer), '[adapters.subfinder.limits]\nmemory = "1g"\n')

    source = setting_source(
        "adapters.subfinder.limits.memory",
        project_dir=tmp_path / "project",
        investigation_dir=tmp_path / "investigation",
        env=env,
    )

    assert source == f"{layer} config {path}"


def test_setting_source_names_the_highest_layer_that_sets_a_setting(
    env: dict[str, str], tmp_path: Path
) -> None:
    write(global_config_file(env), '[adapters.subfinder.limits]\nmemory = "1g"\n')
    project = write(tmp_path / "project" / "vante.toml", "[adapters.subfinder.limits]\ncpus = 2\n")
    sources = {
        key: setting_source(
            f"adapters.subfinder.limits.{key}",
            project_dir=project.parent,
            env={**env, "VANTE_ADAPTERS__SUBFINDER__LIMITS__CPUS": "3"},
            overrides={
                "adapters.subfinder.limits.memory": "2g",
                "adapters.subfinder.limits.pids": None,
            },
        )
        for key in ("memory", "cpus", "pids")
    }

    assert sources == {
        "memory": "command line",
        "cpus": "VANTE_ADAPTERS__SUBFINDER__LIMITS__CPUS",
        "pids": None,
    }


def test_specialists_defaults_to_none_and_loads_from_project_config(
    env: dict[str, str], tmp_path: Path
) -> None:
    assert load_config(env=env).specialists is None

    project = tmp_path / "project"
    write(project / "vante.toml", 'specialists = ["infra-mapper"]\n')

    assert load_config(project_dir=project, env=env).specialists == ("infra-mapper",)


def test_specialists_can_be_explicitly_empty_in_project_config(
    env: dict[str, str], tmp_path: Path
) -> None:
    project = tmp_path / "project"
    write(project / "vante.toml", "specialists = []\n")

    assert load_config(project_dir=project, env=env).specialists == ()


def test_specialists_can_be_set_from_the_environment_as_json_array(env: dict[str, str]) -> None:
    env["VANTE_SPECIALISTS"] = '["infra-mapper", "email-recon"]'

    assert load_config(env=env).specialists == ("infra-mapper", "email-recon")


@pytest.mark.parametrize("layer", ["global", "investigation"])
def test_specialists_is_refused_in_global_and_investigation_configs(
    env: dict[str, str], tmp_path: Path, layer: str
) -> None:
    config_toml = write(layer_file(env, tmp_path, layer), 'specialists = ["infra-mapper"]\n')

    with pytest.raises(ConfigError) as excinfo:
        load_with(env, config_toml, layer)

    message = str(excinfo.value)
    assert str(config_toml) in message
    assert "specialists" in message
    article = "an" if layer == "investigation" else "a"
    assert f"can't be set in {article} {layer} config; set it in the project config" in message


def test_invalid_specialist_name_in_config_is_refused(env: dict[str, str], tmp_path: Path) -> None:
    project_toml = write(tmp_path / "project" / "vante.toml", 'specialists = ["Infra_Mapper"]\n')

    with pytest.raises(ConfigError) as excinfo:
        load_config(project_dir=project_toml.parent, env=env)

    message = str(excinfo.value)
    assert str(project_toml) in message
    assert "specialists" in message


def test_setting_source_names_the_variable_that_sets_an_egress_pin(
    env: dict[str, str],
) -> None:
    source = setting_source(
        "egress.adapters.subfinder",
        env={**env, "VANTE_EGRESS__ADAPTERS__SUBFINDER": "direct"},
    )

    assert source == "VANTE_EGRESS__ADAPTERS__SUBFINDER"
