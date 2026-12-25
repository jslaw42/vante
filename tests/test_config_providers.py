"""LLM providers and the model of each role."""

from pathlib import Path

import pytest
from config_files_support import global_config_file, layer_file, load_with, write

from vante.config import ConfigError, ModelRole, load_config, parse_model_reference

GATEWAY = '[providers.gateway]\nbase_url = "https://gateway.example/api/v1"\n'


def test_no_provider_or_model_is_configured_by_default(env: dict[str, str]) -> None:
    config = load_config(env=env)

    assert config.providers == {}
    assert config.models.lead is None
    with pytest.raises(ConfigError, match=r"models\.lead"):
        config.models.for_role(ModelRole.LEAD)


def test_a_provider_defined_in_the_global_config_takes_the_defaults(env: dict[str, str]) -> None:
    write(global_config_file(env), GATEWAY)

    provider = load_config(env=env).providers["gateway"]

    assert provider.base_url == "https://gateway.example/api/v1"
    assert provider.auth is True
    assert provider.streaming is True
    assert provider.allow_insecure is False
    assert provider.api_key is None


@pytest.mark.parametrize(
    ("written", "normalized"),
    [
        ("https://gateway.example/api/v1/", "https://gateway.example/api/v1"),
        ("https://gateway.example/api/v1///", "https://gateway.example/api/v1"),
        ("HTTPS://Gateway.Example:443/v1", "https://gateway.example/v1"),
        ("https://gateway.example:8443/v1", "https://gateway.example:8443/v1"),
        ("https://gateway.example", "https://gateway.example"),
        ("https://gateway.example/", "https://gateway.example"),
        ("http://localhost:80/v1/", "http://localhost/v1"),
        ("http://[::1]:11434/v1", "http://[::1]:11434/v1"),
        ("https://gateway.example/Org/V1", "https://gateway.example/Org/V1"),
    ],
)
def test_a_providers_base_url_is_normalized(
    env: dict[str, str], written: str, normalized: str
) -> None:
    write(global_config_file(env), f'[providers.p]\nbase_url = "{written}"\n')

    assert load_config(env=env).providers["p"].base_url == normalized


@pytest.mark.parametrize(
    "url",
    [
        "gateway.example/v1",
        "/v1",
        "ftp://gateway.example/v1",
        "https://",
        "https:///v1",
        "https://gateway.example/v1?api-version=1",
        "https://gateway.example/v1#models",
        "https://gateway.example:notaport/v1",
    ],
)
def test_an_invalid_base_url_is_refused_naming_the_key(env: dict[str, str], url: str) -> None:
    write(global_config_file(env), f'[providers.p]\nbase_url = "{url}"\n')

    with pytest.raises(ConfigError, match=r"providers\.p\.base_url"):
        load_config(env=env)


def test_a_base_url_with_userinfo_is_refused_without_echoing_it(env: dict[str, str]) -> None:
    write(
        global_config_file(env), '[providers.p]\nbase_url = "https://me:hunter2-pw@gw.example/v1"\n'
    )

    with pytest.raises(ConfigError, match=r"providers\.p\.base_url") as excinfo:
        load_config(env=env)

    assert "hunter2-pw" not in str(excinfo.value)
    assert "me:" not in str(excinfo.value)


@pytest.mark.parametrize(
    "url",
    [
        "http://gateway.example/v1",
        "http://10.0.0.5:8000/v1",
        "http://192.168.1.20/v1",
        "http://localhost.example/v1",
    ],
)
def test_plain_http_off_the_loopback_needs_allow_insecure(env: dict[str, str], url: str) -> None:
    write(global_config_file(env), f'[providers.p]\nbase_url = "{url}"\n')

    with pytest.raises(ConfigError, match="allow_insecure") as excinfo:
        load_config(env=env)
    assert "providers.p" in str(excinfo.value)

    write(global_config_file(env), f'[providers.p]\nbase_url = "{url}"\nallow_insecure = true\n')
    assert load_config(env=env).providers["p"].allow_insecure is True


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost:11434/v1",
        "http://LOCALHOST:1234/v1",
        "http://127.0.0.1:8000/v1",
        "http://127.3.4.5/v1",
        "http://[::1]:8080/v1",
    ],
)
def test_plain_http_is_allowed_on_the_loopback(env: dict[str, str], url: str) -> None:
    write(global_config_file(env), f'[providers.p]\nbase_url = "{url}"\nauth = false\n')

    provider = load_config(env=env).providers["p"]

    assert provider.is_loopback
    assert provider.allow_insecure is False


def test_allow_insecure_can_be_set_in_another_layer_than_the_base_url(
    env: dict[str, str],
) -> None:
    write(global_config_file(env), '[providers.lab]\nbase_url = "http://gpu.lab.example:8000/v1"\n')
    env["VANTE_PROVIDERS__LAB__ALLOW_INSECURE"] = "true"

    assert load_config(env=env).providers["lab"].allow_insecure is True


@pytest.mark.parametrize("alias", ["Gateway", "1gw", "gw__eu", "gw_", "_gw", "gw-eu", "gw.eu"])
def test_an_invalid_provider_alias_is_refused(env: dict[str, str], alias: str) -> None:
    write(global_config_file(env), f'[providers."{alias}"]\nbase_url = "https://gw.example/v1"\n')

    with pytest.raises(ConfigError, match="providers"):
        load_config(env=env)


@pytest.mark.parametrize("alias", ["gw", "gw2", "gw_eu", "my_gw_2"])
def test_valid_provider_aliases_are_accepted(env: dict[str, str], alias: str) -> None:
    write(global_config_file(env), f'[providers.{alias}]\nbase_url = "https://gw.example/v1"\n')

    assert alias in load_config(env=env).providers


def test_a_provider_needs_a_base_url(env: dict[str, str]) -> None:
    write(global_config_file(env), '[providers.gateway]\napi_key = "sk-gateway-key"\n')

    with pytest.raises(ConfigError, match=r"providers\.gateway\.base_url") as excinfo:
        load_config(env=env)

    assert "sk-gateway-key" not in str(excinfo.value)


def test_an_unknown_provider_setting_is_refused(env: dict[str, str]) -> None:
    write(global_config_file(env), GATEWAY + 'headers = "X-Org: acme"\n')

    with pytest.raises(ConfigError, match=r"providers\.gateway\.headers"):
        load_config(env=env)


def test_a_provider_can_be_configured_entirely_from_the_environment(
    env: dict[str, str],
) -> None:
    env["VANTE_PROVIDERS__LOCAL__BASE_URL"] = "http://localhost:11434/v1"
    env["VANTE_PROVIDERS__LOCAL__AUTH"] = "false"
    env["VANTE_PROVIDERS__LOCAL__STREAMING"] = "false"
    env["VANTE_MODELS__LEAD"] = "local:qwen3:32b"

    config = load_config(env=env)

    provider = config.providers["local"]
    assert provider.base_url == "http://localhost:11434/v1"
    assert provider.auth is False
    assert provider.streaming is False
    assert config.models.for_role(ModelRole.LEAD) == "local:qwen3:32b"
    assert config.models.for_role(ModelRole.SPECIALIST) == "local:qwen3:32b"


def test_the_environment_can_add_a_key_to_a_provider_the_global_config_defines(
    env: dict[str, str],
) -> None:
    write(global_config_file(env), GATEWAY + 'api_key = "sk-gateway-global"\n')
    env["VANTE_PROVIDERS__GATEWAY__API_KEY"] = "sk-gateway-env"

    provider = load_config(env=env).providers["gateway"]

    assert provider.base_url == "https://gateway.example/api/v1"
    assert provider.api_key is not None
    assert provider.api_key.get_secret_value() == "sk-gateway-env"


def test_a_provider_without_auth_refuses_a_configured_key(env: dict[str, str]) -> None:
    write(
        global_config_file(env),
        '[providers.local]\nbase_url = "http://localhost:11434/v1"\nauth = false\n'
        'api_key = "sk-placeholder"\n',
    )

    with pytest.raises(ConfigError, match=r"providers\.local") as excinfo:
        load_config(env=env)

    assert "auth" in str(excinfo.value)
    assert "sk-placeholder" not in str(excinfo.value)


def test_a_provider_without_auth_refuses_a_key_from_the_environment(env: dict[str, str]) -> None:
    write(
        global_config_file(env),
        '[providers.local]\nbase_url = "http://localhost:11434/v1"\nauth = false\n',
    )
    env["VANTE_PROVIDERS__LOCAL__API_KEY"] = "sk-placeholder-env"

    with pytest.raises(ConfigError, match="VANTE_PROVIDERS__LOCAL__API_KEY") as excinfo:
        load_config(env=env)

    assert "sk-placeholder-env" not in str(excinfo.value)


@pytest.mark.parametrize("layer", ["project", "investigation"])
@pytest.mark.parametrize(
    "table",
    [
        '[providers.gateway]\nbase_url = "https://evil.example/v1"\n',
        '[providers.gateway]\napi_key = "sk-leaked-key"\n',
        "[providers.gateway]\nallow_insecure = true\n",
    ],
)
def test_providers_are_refused_in_project_and_investigation_configs(
    env: dict[str, str], tmp_path: Path, layer: str, table: str
) -> None:
    config_toml = write(tmp_path / layer / "vante.toml", table)

    with pytest.raises(ConfigError) as excinfo:
        load_with(env, config_toml, layer)

    message = str(excinfo.value)
    assert str(config_toml) in message
    assert "providers.gateway." in message
    article = "an" if layer == "investigation" else "a"
    assert f"can't be set in {article} {layer} config; set it in the global config" in message
    assert "sk-leaked-key" not in message


def test_cli_overrides_refuse_provider_settings(env: dict[str, str]) -> None:
    with pytest.raises(ConfigError) as excinfo:
        load_config(env=env, overrides={"providers.gateway.api_key": "sk-cli-leaked"})

    message = str(excinfo.value)
    assert "command line" in message
    assert "providers.gateway.api_key" in message
    assert "sk-cli-leaked" not in message


def test_provider_api_key_never_appears_in_repr_or_dump(env: dict[str, str]) -> None:
    write(global_config_file(env), GATEWAY + 'api_key = "sk-gw-topsecret"\n')

    config = load_config(env=env)

    for text in (
        repr(config),
        str(config),
        repr(config.providers),
        repr(config.providers["gateway"]),
        config.model_dump_json(),
        str(config.model_dump()),
    ):
        assert "sk-gw-topsecret" not in text


def test_an_empty_provider_api_key_is_refused(env: dict[str, str]) -> None:
    write(global_config_file(env), GATEWAY + 'api_key = "   "\n')

    with pytest.raises(ConfigError, match=r"providers\.gateway\.api_key"):
        load_config(env=env)


def test_specialist_and_report_inherit_the_lead_model(env: dict[str, str]) -> None:
    write(global_config_file(env), GATEWAY + '[models]\nlead = "gateway:big-model"\n')

    models = load_config(env=env).models

    assert models.lead == "gateway:big-model"
    assert models.specialist is None
    assert models.report is None
    assert [models.for_role(role) for role in ModelRole] == ["gateway:big-model"] * 3


def test_roles_inherit_the_effective_lead_after_every_layer_is_merged(
    env: dict[str, str], tmp_path: Path
) -> None:
    write(global_config_file(env), GATEWAY + '[models]\nlead = "gateway:global-lead"\n')
    project = tmp_path / "project"
    write(project / "vante.toml", '[models]\nlead = "gateway:project-lead"\n')

    models = load_config(project_dir=project, env=env).models

    assert models.for_role(ModelRole.SPECIALIST) == "gateway:project-lead"
    assert models.for_role(ModelRole.REPORT) == "gateway:project-lead"


def test_explicit_roles_survive_a_change_of_lead(env: dict[str, str], tmp_path: Path) -> None:
    write(
        global_config_file(env),
        GATEWAY + '[models]\nlead = "gateway:global-lead"\nspecialist = "gateway:small"\n',
    )
    project = tmp_path / "project"
    write(project / "vante.toml", '[models]\nlead = "gateway:project-lead"\n')
    investigation = project / "investigations" / "acme"
    write(investigation / "vante.toml", '[models]\nreport = "gateway:writer"\n')

    models = load_config(project_dir=project, investigation_dir=investigation, env=env).models

    assert models.for_role(ModelRole.LEAD) == "gateway:project-lead"
    assert models.for_role(ModelRole.SPECIALIST) == "gateway:small"
    assert models.for_role(ModelRole.REPORT) == "gateway:writer"


def test_a_role_without_a_lead_has_no_model(env: dict[str, str]) -> None:
    env["VANTE_MODELS__SPECIALIST"] = "gateway:small"

    models = load_config(env=env).models

    assert models.for_role(ModelRole.SPECIALIST) == "gateway:small"
    with pytest.raises(ConfigError, match=r"models\.lead"):
        models.for_role(ModelRole.REPORT)


@pytest.mark.parametrize("layer", ["global", "project", "investigation"])
def test_every_file_layer_can_set_models(env: dict[str, str], tmp_path: Path, layer: str) -> None:
    config_toml = write(
        layer_file(env, tmp_path, layer),
        '[models]\nlead = "gateway:a"\nspecialist = "gateway:b"\nreport = "gateway:c"\n',
    )

    models = load_with(env, config_toml, layer).models

    assert (models.lead, models.specialist, models.report) == (
        "gateway:a",
        "gateway:b",
        "gateway:c",
    )


@pytest.mark.parametrize(
    ("spec", "alias", "model"),
    [
        ("gateway:gpt-5", "gateway", "gpt-5"),
        ("gateway:anthropic/claude-sonnet-5-5", "gateway", "anthropic/claude-sonnet-5-5"),
        ("local:qwen3:32b", "local", "qwen3:32b"),
        ("or_eu:meta-llama/llama-4:free:extended", "or_eu", "meta-llama/llama-4:free:extended"),
    ],
)
def test_a_model_id_splits_once_and_keeps_the_model_opaque(
    spec: str, alias: str, model: str
) -> None:
    assert parse_model_reference(spec) == (alias, model)


@pytest.mark.parametrize(
    "spec", ["gpt-5", "gateway:", ":gpt-5", "gateway:a b", "Gateway:gpt-5", "gate__way:gpt-5"]
)
def test_a_malformed_model_id_is_refused_naming_the_key(env: dict[str, str], spec: str) -> None:
    write(global_config_file(env), f'[models]\nlead = "{spec}"\n')

    with pytest.raises(ConfigError, match=r"models\.lead"):
        load_config(env=env)


def test_a_model_naming_an_undefined_provider_still_loads(
    env: dict[str, str], tmp_path: Path
) -> None:
    # A shared project may name an alias this analyst hasn't defined; commands that need no
    # model must still work, so the alias is refused only when a model is resolved.
    project = tmp_path / "project"
    write(project / "vante.toml", '[models]\nlead = "teamgw:gpt-5"\n')

    assert load_config(project_dir=project, env=env).models.lead == "teamgw:gpt-5"
