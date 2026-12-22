from datetime import timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

from vante.config import (
    AutoApprovePolicy,
    Config,
    ConfigError,
    ModelRole,
    load_config,
    parse_model_reference,
    setting_source,
)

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


def layer_file(env: dict[str, str], tmp_path: Path, layer: str) -> Path:
    return global_config(env) if layer == "global" else tmp_path / layer / "vante.toml"


def load_with(env: dict[str, str], config_toml: Path, layer: str) -> Config:
    """Load the config with `config_toml` as the global, project or investigation config."""
    return load_config(
        project_dir=config_toml.parent if layer == "project" else None,
        investigation_dir=config_toml.parent if layer == "investigation" else None,
        env=env,
    )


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


@pytest.mark.parametrize("layer", ["global", "project", "investigation", "environment", "cli"])
def test_obsolete_pricing_settings_explain_how_to_remove_them(
    env: dict[str, str], tmp_path: Path, layer: str
) -> None:
    """vante no longer prices usage (ADR-0030): a leftover price table names where it is and
    says to delete it, instead of claiming to be an unknown or misplaced setting."""
    if layer == "environment":
        env["VANTE_PRICING__MODELS__CUSTOM__INPUT"] = "1"
    if layer == "global":
        write(global_config(env), '[pricing.models."custom:small"]\ninput = 1.8\noutput = 9\n')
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


def test_container_cli_defaults_to_docker_and_the_global_config_can_change_it(
    env: dict[str, str],
) -> None:
    assert load_config(env=env).container.cli == "docker"

    write(global_config(env), '[container]\ncli = "podman"\n')

    assert load_config(env=env).container.cli == "podman"


@pytest.mark.parametrize("layer", ["project", "investigation"])
@pytest.mark.parametrize(
    ("toml", "key"),
    [
        ('[container]\ncli = "podman"\n', "container.cli"),
        ('[container]\nextra_args = ["--runtime=runsc"]\n', "container.extra_args"),
    ],
)
def test_container_settings_are_global_only(
    env: dict[str, str], tmp_path: Path, layer: str, toml: str, key: str
) -> None:
    config_toml = write(tmp_path / layer / "vante.toml", toml)

    with pytest.raises(ConfigError) as excinfo:
        load_with(env, config_toml, layer)

    message = str(excinfo.value)
    assert str(config_toml) in message
    article = "an" if layer == "investigation" else "a"
    assert f"{key} can't be set in {article} {layer} config; set it in the global config" in message


def extra_args_config(env: dict[str, str], extra_args: list[str]) -> Config:
    toml_list = ", ".join(f'"{arg}"' for arg in extra_args)
    write(global_config(env), f"[container]\nextra_args = [{toml_list}]\n")
    return load_config(env=env)


@pytest.mark.parametrize(
    "extra_args",
    [
        ["--runtime", "runsc"],
        ["--runtime=runsc"],
        ["--platform", "linux/amd64"],
        ["--platform=linux/arm64"],
        ["--security-opt", "seccomp=/etc/vante/seccomp.json"],
        ["--security-opt=apparmor=vante-adapter"],
        ["--ulimit", "nofile=1024:2048"],
        ["--ulimit=core=0"],
        ["--label", "team=osint"],
        ["--label=team=osint"],
        ["--runtime=runsc", "--label", "a=b", "--ulimit", "core=0"],
    ],
)
def test_extra_args_accepts_allowlisted_flags_in_both_spellings(
    env: dict[str, str], extra_args: list[str]
) -> None:
    config = extra_args_config(env, extra_args)

    assert config.container.extra_args == tuple(extra_args)


@pytest.mark.parametrize(
    ("extra_args", "named"),
    [
        (["--privileged"], "--privileged"),
        (["-v", "/:/host"], "-v"),
        (["--volume=/:/host"], "--volume"),
        (["--cap-add", "NET_ADMIN"], "--cap-add"),
        (["--cap-add=ALL"], "--cap-add"),
        (["--network", "host"], "--network"),
        (["--network=host"], "--network"),
        (["--pid=host"], "--pid"),
        (["--user", "0:0"], "--user"),
        (["--mount", "type=bind,src=/,dst=/host"], "--mount"),
        (["--dns", "1.1.1.1"], "--dns"),
        (["-e", "FOO=bar"], "-e"),
        (["--label", "a=b", "--privileged"], "--privileged"),
        (["--runtime runsc"], "--runtime runsc"),
        (["runsc"], "runsc"),
    ],
)
def test_extra_args_refuses_any_other_flag_naming_it(
    env: dict[str, str], extra_args: list[str], named: str
) -> None:
    with pytest.raises(ConfigError) as excinfo:
        extra_args_config(env, extra_args)

    message = str(excinfo.value)
    assert str(global_config(env)) in message
    assert "container.extra_args" in message
    assert f"{named} is not allowed" in message


@pytest.mark.parametrize(
    "extra_args",
    [
        ["--security-opt", "label=disable"],
        ["--security-opt=no-new-privileges=false"],
        ["--security-opt", "seccomp=unconfined"],
        ["--security-opt=apparmor=unconfined"],
        ["--security-opt", "systempaths=unconfined"],
    ],
)
def test_extra_args_accepts_only_a_seccomp_or_apparmor_profile_as_security_opt(
    env: dict[str, str], extra_args: list[str]
) -> None:
    with pytest.raises(ConfigError, match="only a seccomp=<profile>"):
        extra_args_config(env, extra_args)


@pytest.mark.parametrize(
    "extra_args", [["--runtime"], ["--label", "--privileged"], ["--platform="]]
)
def test_extra_args_refuses_a_flag_without_a_value(
    env: dict[str, str], extra_args: list[str]
) -> None:
    with pytest.raises(ConfigError, match=f"{extra_args[0].rstrip('=')} needs a value"):
        extra_args_config(env, extra_args)


@pytest.mark.parametrize("extra_args", [["--label", "vante.run=abc"], ["--label=vante.x"]])
def test_extra_args_refuses_labels_in_vantes_own_namespace(
    env: dict[str, str], extra_args: list[str]
) -> None:
    with pytest.raises(ConfigError, match="vante\\."):
        extra_args_config(env, extra_args)


def test_extra_args_can_come_from_the_environment(env: dict[str, str]) -> None:
    env["VANTE_CONTAINER__EXTRA_ARGS"] = '["--runtime", "runsc"]'

    config = load_config(env=env)

    assert config.container.extra_args == ("--runtime", "runsc")


def test_adapter_limits_merge_key_by_key_across_every_layer(
    env: dict[str, str], tmp_path: Path
) -> None:
    write(
        global_config(env),
        '[adapters.subfinder.limits]\nmemory = "1g"\ncpus = 2\npids = 512\n',
    )
    project = tmp_path / "project"
    write(project / "vante.toml", '[adapters.subfinder.limits]\ncpus = 0.5\ntmpfs_size = "64m"\n')
    investigation = project / "investigations" / "acme"
    write(investigation / "vante.toml", "[adapters.subfinder.limits]\ntimeout = 600\n")
    env["VANTE_ADAPTERS__SUBFINDER__LIMITS__PIDS"] = "128"

    config = load_config(project_dir=project, investigation_dir=investigation, env=env)

    limits = config.adapters["subfinder"].limits
    assert limits.memory == 2**30
    assert limits.cpus == 0.5
    assert limits.pids == 128
    assert limits.tmpfs_size == 64 * 2**20
    assert limits.timeout == timedelta(minutes=10)


def test_adapter_limits_left_unset_fall_back_to_the_manifest(env: dict[str, str]) -> None:
    write(global_config(env), '[adapters.subfinder.limits]\nmemory = "1g"\n')

    limits = load_config(env=env).adapters["subfinder"].limits

    assert (limits.cpus, limits.pids, limits.tmpfs_size, limits.timeout) == (None,) * 4


@pytest.mark.parametrize(
    ("setting", "value"),
    [
        ("memory", '"lots"'),
        ("memory", "512"),
        ("memory", '"512"'),
        ("tmpfs_size", '"-1m"'),
        ("cpus", "0"),
        ("cpus", "inf"),
        ("timeout", "100000000"),
        ("tmpfs_size", '"64b"'),
        ("memory", '"0m"'),
        ("tmpfs_size", '"0.0k"'),
        ("pids", "-1"),
        ("pids", "1.5"),
        ("timeout", "0"),
        ("burst", "1"),
    ],
)
def test_invalid_adapter_limits_are_refused_naming_the_key(
    env: dict[str, str], tmp_path: Path, setting: str, value: str
) -> None:
    project_toml = write(
        tmp_path / "project" / "vante.toml", f"[adapters.subfinder.limits]\n{setting} = {value}\n"
    )

    with pytest.raises(ConfigError) as excinfo:
        load_config(project_dir=project_toml.parent, env=env)

    message = str(excinfo.value)
    assert str(project_toml) in message
    assert f"adapters.subfinder.limits.{setting}" in message


TOR = "socks5h://127.0.0.1:9050"


def test_egress_defaults_to_the_built_in_direct_profile(env: dict[str, str]) -> None:
    config = load_config(env=env)

    assert config.egress.profile == "direct"
    assert config.egress.profiles == {}
    assert config.egress.adapters == {}


@pytest.mark.parametrize(
    "url", [TOR, "http://proxy.example:3128", "https://analyst:hunter2@proxy.example:8443"]
)
def test_the_global_config_defines_egress_profiles(env: dict[str, str], url: str) -> None:
    write(global_config(env), f'[egress.profiles.tor]\nurl = "{url}"\n')

    config = load_config(env=env)

    assert str(config.egress.profiles["tor"].url).rstrip("/") == url


@pytest.mark.parametrize("layer", ["project", "investigation"])
def test_egress_profiles_are_global_only(env: dict[str, str], tmp_path: Path, layer: str) -> None:
    config_toml = write(
        tmp_path / layer / "vante.toml",
        '[egress.profiles.tor]\nurl = "socks5h://analyst:hunter2@127.0.0.1:9050"\n',
    )

    with pytest.raises(ConfigError) as excinfo:
        load_with(env, config_toml, layer)

    message = str(excinfo.value)
    assert str(config_toml) in message
    assert "egress.profiles.tor.url can't be set in a" in message
    assert "set it in the global config" in message
    assert "hunter2" not in message


def test_a_socks5_profile_is_refused_in_favour_of_socks5h(env: dict[str, str]) -> None:
    write(global_config(env), '[egress.profiles.tor]\nurl = "socks5://127.0.0.1:9050"\n')

    with pytest.raises(ConfigError) as excinfo:
        load_config(env=env)

    message = str(excinfo.value)
    assert "egress.profiles.tor.url" in message
    assert "socks5h://" in message
    assert "resolve" in message


@pytest.mark.parametrize("url", ["ftp://proxy.example", "socks4://127.0.0.1:9050", "127.0.0.1"])
def test_a_profile_with_another_scheme_is_refused(env: dict[str, str], url: str) -> None:
    write(global_config(env), f'[egress.profiles.tor]\nurl = "{url}"\n')

    with pytest.raises(ConfigError, match=r"egress\.profiles\.tor\.url"):
        load_config(env=env)


def test_direct_is_built_in_and_cant_be_defined(env: dict[str, str]) -> None:
    write(global_config(env), f'[egress.profiles.direct]\nurl = "{TOR}"\n')

    with pytest.raises(ConfigError) as excinfo:
        load_config(env=env)

    message = str(excinfo.value)
    assert "egress.profiles" in message
    assert "direct is built in" in message


def test_a_profile_can_come_from_the_environment(env: dict[str, str]) -> None:
    env["VANTE_EGRESS__PROFILES__TOR__URL"] = TOR

    config = load_config(env=env)

    assert str(config.egress.profiles["tor"].url) == TOR


def test_proxy_urls_never_appear_in_the_effective_configs_repr(env: dict[str, str]) -> None:
    write(
        global_config(env),
        '[egress.profiles.tor]\nurl = "socks5h://analyst:hunter2@tor.internal:9050"\n',
    )

    config = load_config(env=env)

    for text in (repr(config), str(config), repr(config.egress), repr(config.egress.profiles)):
        assert "hunter2" not in text
        assert "tor.internal" not in text


def profiles_toml(*names: str) -> str:
    return "".join(f'[egress.profiles.{name}]\nurl = "{TOR}"\n' for name in names)


def define_profiles(env: dict[str, str], *names: str) -> None:
    write(global_config(env), profiles_toml(*names))


@pytest.mark.parametrize("layer", ["global", "project", "investigation"])
def test_every_file_layer_selects_an_egress_profile(
    env: dict[str, str], tmp_path: Path, layer: str
) -> None:
    define_profiles(env, "tor")
    config_toml = layer_file(env, tmp_path, layer)
    selection = '[egress]\nprofile = "tor"\n'
    write(config_toml, selection + profiles_toml("tor") if layer == "global" else selection)

    config = load_with(env, config_toml, layer)

    assert config.egress.profile == "tor"


def test_the_investigations_profile_beats_the_projects(env: dict[str, str], tmp_path: Path) -> None:
    define_profiles(env, "tor", "vpn")
    project = tmp_path / "project"
    write(project / "vante.toml", '[egress]\nprofile = "vpn"\n')
    investigation = project / "investigations" / "acme"
    write(investigation / "vante.toml", '[egress]\nprofile = "tor"\n')

    config = load_config(project_dir=project, investigation_dir=investigation, env=env)

    assert config.egress.profile == "tor"


def test_the_project_overrides_the_profile_per_adapter(env: dict[str, str], tmp_path: Path) -> None:
    define_profiles(env, "tor")
    project = tmp_path / "project"
    write(
        project / "vante.toml",
        '[egress]\nprofile = "tor"\n\n[egress.adapters]\nholehe = "direct"\n',
    )

    config = load_config(project_dir=project, env=env)

    assert config.egress.profile == "tor"
    assert config.egress.adapters == {"holehe": "direct"}


@pytest.mark.parametrize("layer", ["global", "investigation"])
def test_per_adapter_egress_overrides_are_project_only(
    env: dict[str, str], tmp_path: Path, layer: str
) -> None:
    config_toml = write(layer_file(env, tmp_path, layer), '[egress.adapters]\nholehe = "direct"\n')

    with pytest.raises(ConfigError) as excinfo:
        load_with(env, config_toml, layer)

    message = str(excinfo.value)
    assert str(config_toml) in message
    article = "an" if layer == "investigation" else "a"
    assert f"egress.adapters.holehe can't be set in {article} {layer} config" in message
    assert "set it in the project config" in message


@pytest.mark.parametrize(
    ("layer", "toml", "key"),
    [
        ("global", '[egress]\nprofile = "tor"\n', "egress.profile"),
        ("project", '[egress]\nprofile = "tor"\n', "egress.profile"),
        ("investigation", '[egress]\nprofile = "tor"\n', "egress.profile"),
        ("project", '[egress.adapters]\nholehe = "tor"\n', "egress.adapters.holehe"),
    ],
)
def test_naming_an_undefined_profile_is_an_error(
    env: dict[str, str], tmp_path: Path, layer: str, toml: str, key: str
) -> None:
    config_toml = write(layer_file(env, tmp_path, layer), toml)

    with pytest.raises(ConfigError) as excinfo:
        load_with(env, config_toml, layer)

    message = str(excinfo.value)
    assert str(config_toml) in message
    assert f"{key}: no egress profile is named tor" in message
    assert "[egress.profiles.tor]" in message


def test_an_undefined_profile_from_the_environment_names_the_variable(
    env: dict[str, str],
) -> None:
    env["VANTE_EGRESS__PROFILE"] = "tor"

    with pytest.raises(ConfigError, match="VANTE_EGRESS__PROFILE: no egress profile is named tor"):
        load_config(env=env)


def test_a_profile_defined_in_the_environment_can_be_selected_in_a_file(
    env: dict[str, str], tmp_path: Path
) -> None:
    env["VANTE_EGRESS__PROFILES__TOR__URL"] = TOR
    project = tmp_path / "project"
    write(project / "vante.toml", '[egress]\nprofile = "tor"\n')

    assert load_config(project_dir=project, env=env).egress.profile == "tor"


@pytest.mark.parametrize(("value", "seconds"), [("30", 30), ("1.5", 1.5)])
def test_an_adapter_timeout_can_come_from_the_environment_in_seconds(
    env: dict[str, str], value: str, seconds: float
) -> None:
    env["VANTE_ADAPTERS__SUBFINDER__LIMITS__TIMEOUT"] = value

    limits = load_config(env=env).adapters["subfinder"].limits

    assert limits.timeout == timedelta(seconds=seconds)


def test_a_url_given_as_a_profile_name_is_refused_without_echoing_it(
    env: dict[str, str],
) -> None:
    env["VANTE_EGRESS__PROFILE"] = "socks5h://analyst:hunter2@tor.example:9050"

    with pytest.raises(ConfigError) as error:
        load_config(env=env)

    assert "VANTE_EGRESS__PROFILE takes a profile name, not a URL" in str(error.value)
    assert "hunter2" not in str(error.value)


def test_a_proxy_url_is_dumped_without_its_credentials(env: dict[str, str]) -> None:
    write(
        global_config(env),
        '[egress.profiles.tor]\nurl = "socks5h://analyst:hunter2@tor.example:9050"\n',
    )

    config = load_config(env=env)

    assert config.egress.profiles["tor"].url.password == "hunter2"  # noqa: S105
    assert "hunter2" not in config.model_dump_json()
    assert config.model_dump()["egress"]["profiles"]["tor"]["url"] == (
        "socks5h://***@tor.example:9050"
    )


@pytest.mark.parametrize("name", ["Tor", "my_proxy", "-tor"])
def test_egress_profile_names_are_lowercase_slugs(env: dict[str, str], name: str) -> None:
    write(global_config(env), f'[egress.profiles.{name}]\nurl = "socks5h://127.0.0.1:9050"\n')

    with pytest.raises(ConfigError, match="lowercase letters, digits and hyphens"):
        load_config(env=env)


GATEWAY = '[providers.gateway]\nbase_url = "https://gateway.example/api/v1"\n'


def test_no_provider_or_model_is_configured_by_default(env: dict[str, str]) -> None:
    config = load_config(env=env)

    assert config.providers == {}
    assert config.models.lead is None
    with pytest.raises(ConfigError, match=r"models\.lead"):
        config.models.for_role(ModelRole.LEAD)


def test_a_provider_defined_in_the_global_config_takes_the_defaults(env: dict[str, str]) -> None:
    write(global_config(env), GATEWAY)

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
    write(global_config(env), f'[providers.p]\nbase_url = "{written}"\n')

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
    write(global_config(env), f'[providers.p]\nbase_url = "{url}"\n')

    with pytest.raises(ConfigError, match=r"providers\.p\.base_url"):
        load_config(env=env)


def test_a_base_url_with_userinfo_is_refused_without_echoing_it(env: dict[str, str]) -> None:
    write(global_config(env), '[providers.p]\nbase_url = "https://me:hunter2-pw@gw.example/v1"\n')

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
    write(global_config(env), f'[providers.p]\nbase_url = "{url}"\n')

    with pytest.raises(ConfigError, match="allow_insecure") as excinfo:
        load_config(env=env)
    assert "providers.p" in str(excinfo.value)

    write(global_config(env), f'[providers.p]\nbase_url = "{url}"\nallow_insecure = true\n')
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
    write(global_config(env), f'[providers.p]\nbase_url = "{url}"\nauth = false\n')

    provider = load_config(env=env).providers["p"]

    assert provider.is_loopback
    assert provider.allow_insecure is False


def test_allow_insecure_can_be_set_in_another_layer_than_the_base_url(
    env: dict[str, str],
) -> None:
    write(global_config(env), '[providers.lab]\nbase_url = "http://gpu.lab.example:8000/v1"\n')
    env["VANTE_PROVIDERS__LAB__ALLOW_INSECURE"] = "true"

    assert load_config(env=env).providers["lab"].allow_insecure is True


@pytest.mark.parametrize("alias", ["Gateway", "1gw", "gw__eu", "gw_", "_gw", "gw-eu", "gw.eu"])
def test_an_invalid_provider_alias_is_refused(env: dict[str, str], alias: str) -> None:
    write(global_config(env), f'[providers."{alias}"]\nbase_url = "https://gw.example/v1"\n')

    with pytest.raises(ConfigError, match="providers"):
        load_config(env=env)


@pytest.mark.parametrize("alias", ["gw", "gw2", "gw_eu", "my_gw_2"])
def test_valid_provider_aliases_are_accepted(env: dict[str, str], alias: str) -> None:
    write(global_config(env), f'[providers.{alias}]\nbase_url = "https://gw.example/v1"\n')

    assert alias in load_config(env=env).providers


def test_a_provider_needs_a_base_url(env: dict[str, str]) -> None:
    write(global_config(env), '[providers.gateway]\napi_key = "sk-gateway-key"\n')

    with pytest.raises(ConfigError, match=r"providers\.gateway\.base_url") as excinfo:
        load_config(env=env)

    assert "sk-gateway-key" not in str(excinfo.value)


def test_an_unknown_provider_setting_is_refused(env: dict[str, str]) -> None:
    write(global_config(env), GATEWAY + 'headers = "X-Org: acme"\n')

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
    write(global_config(env), GATEWAY + 'api_key = "sk-gateway-global"\n')
    env["VANTE_PROVIDERS__GATEWAY__API_KEY"] = "sk-gateway-env"

    provider = load_config(env=env).providers["gateway"]

    assert provider.base_url == "https://gateway.example/api/v1"
    assert provider.api_key is not None
    assert provider.api_key.get_secret_value() == "sk-gateway-env"


def test_a_provider_without_auth_refuses_a_configured_key(env: dict[str, str]) -> None:
    write(
        global_config(env),
        '[providers.local]\nbase_url = "http://localhost:11434/v1"\nauth = false\n'
        'api_key = "sk-placeholder"\n',
    )

    with pytest.raises(ConfigError, match=r"providers\.local") as excinfo:
        load_config(env=env)

    assert "auth" in str(excinfo.value)
    assert "sk-placeholder" not in str(excinfo.value)


def test_a_provider_without_auth_refuses_a_key_from_the_environment(env: dict[str, str]) -> None:
    write(
        global_config(env),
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
    write(global_config(env), GATEWAY + 'api_key = "sk-gw-topsecret"\n')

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
    write(global_config(env), GATEWAY + 'api_key = "   "\n')

    with pytest.raises(ConfigError, match=r"providers\.gateway\.api_key"):
        load_config(env=env)


def test_specialist_and_report_inherit_the_lead_model(env: dict[str, str]) -> None:
    write(global_config(env), GATEWAY + '[models]\nlead = "gateway:big-model"\n')

    models = load_config(env=env).models

    assert models.lead == "gateway:big-model"
    assert models.specialist is None
    assert models.report is None
    assert [models.for_role(role) for role in ModelRole] == ["gateway:big-model"] * 3


def test_roles_inherit_the_effective_lead_after_every_layer_is_merged(
    env: dict[str, str], tmp_path: Path
) -> None:
    write(global_config(env), GATEWAY + '[models]\nlead = "gateway:global-lead"\n')
    project = tmp_path / "project"
    write(project / "vante.toml", '[models]\nlead = "gateway:project-lead"\n')

    models = load_config(project_dir=project, env=env).models

    assert models.for_role(ModelRole.SPECIALIST) == "gateway:project-lead"
    assert models.for_role(ModelRole.REPORT) == "gateway:project-lead"


def test_explicit_roles_survive_a_change_of_lead(env: dict[str, str], tmp_path: Path) -> None:
    write(
        global_config(env),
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
    write(global_config(env), f'[models]\nlead = "{spec}"\n')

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


def test_adapter_keys_load_from_the_global_config_and_env_beats_it(env: dict[str, str]) -> None:
    assert load_config(env=env).keys == {}

    write(global_config(env), '[keys]\nhibp = "hibp-global-key"\n')
    assert load_config(env=env).keys["hibp"].get_secret_value() == "hibp-global-key"

    env["VANTE_KEYS__HIBP"] = "hibp-env-key"
    assert load_config(env=env).keys["hibp"].get_secret_value() == "hibp-env-key"


@pytest.mark.parametrize("layer", ["project", "investigation"])
def test_adapter_keys_are_refused_in_project_and_investigation_configs(
    env: dict[str, str], tmp_path: Path, layer: str
) -> None:
    config_toml = write(tmp_path / layer / "vante.toml", '[keys]\nhibp = "hibp-leaked-key"\n')

    with pytest.raises(ConfigError) as excinfo:
        load_with(env, config_toml, layer)

    message = str(excinfo.value)
    assert "keys.hibp" in message
    assert "set it in the global config" in message
    assert "hibp-leaked-key" not in message


def test_cli_overrides_refuse_adapter_keys(env: dict[str, str]) -> None:
    with pytest.raises(ConfigError, match=r"keys\.hibp") as excinfo:
        load_config(env=env, overrides={"keys.hibp": "hibp-cli-key"})

    assert "hibp-cli-key" not in str(excinfo.value)


def test_an_adapter_key_name_with_a_double_underscore_is_refused(env: dict[str, str]) -> None:
    # `VANTE_KEYS__FOO__BAR` would be read as a nested key, so it could never be set in env.
    write(global_config(env), '[keys]\nfoo__bar = "a-key"\n')

    with pytest.raises(ConfigError, match=r"keys"):
        load_config(env=env)


def test_an_adapter_key_never_appears_in_repr_or_dump(env: dict[str, str]) -> None:
    write(global_config(env), '[keys]\nhibp = "hibp-topsecret-key"\n')

    config = load_config(env=env)

    for text in (repr(config), str(config), config.model_dump_json(), str(config.model_dump())):
        assert "hibp-topsecret-key" not in text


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
    write(global_config(env), '[adapters.subfinder.limits]\nmemory = "1g"\n')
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


def test_llm_egress_defaults_to_direct_and_can_select_a_global_profile(
    env: dict[str, str],
) -> None:
    assert load_config(env=env).llm.egress == "direct"

    write(global_config(env), '[llm]\negress = "tor"\n' + profiles_toml("tor"))
    assert load_config(env=env).llm.egress == "tor"

    env["VANTE_LLM__EGRESS"] = "direct"
    assert load_config(env=env).llm.egress == "direct"


@pytest.mark.parametrize("layer", ["project", "investigation"])
def test_llm_egress_is_refused_in_project_and_investigation_configs(
    env: dict[str, str], tmp_path: Path, layer: str
) -> None:
    define_profiles(env, "tor")
    config_toml = write(tmp_path / layer / "vante.toml", '[llm]\negress = "tor"\n')

    with pytest.raises(ConfigError) as excinfo:
        load_with(env, config_toml, layer)

    message = str(excinfo.value)
    assert str(config_toml) in message
    article = "an" if layer == "investigation" else "a"
    assert f"llm.egress can't be set in {article} {layer} config; set it in the global config" in (
        message
    )


def test_llm_egress_refuses_an_unknown_profile_in_global_config(env: dict[str, str]) -> None:
    config_toml = write(global_config(env), '[llm]\negress = "corp"\n')

    with pytest.raises(ConfigError) as excinfo:
        load_config(env=env)

    message = str(excinfo.value)
    assert str(config_toml) in message
    assert "llm.egress: no egress profile is named corp" in message
    assert "[egress.profiles.corp]" in message


def test_llm_egress_refuses_an_unknown_profile_in_environment(env: dict[str, str]) -> None:
    env["VANTE_LLM__EGRESS"] = "corp"

    with pytest.raises(ConfigError, match="VANTE_LLM__EGRESS: no egress profile is named corp"):
        load_config(env=env)


def test_llm_egress_refuses_a_url_without_echoing_credentials(env: dict[str, str]) -> None:
    env["VANTE_LLM__EGRESS"] = "socks5h://analyst:hunter2@proxy.example:9050"

    with pytest.raises(ConfigError) as excinfo:
        load_config(env=env)

    assert "VANTE_LLM__EGRESS takes a profile name, not a URL" in str(excinfo.value)
    assert "hunter2" not in str(excinfo.value)


def test_llm_egress_can_select_a_profile_defined_in_the_environment(env: dict[str, str]) -> None:
    env["VANTE_EGRESS__PROFILES__CORP__URL"] = TOR
    write(global_config(env), '[llm]\negress = "corp"\n')

    assert load_config(env=env).llm.egress == "corp"


def test_llm_egress_refuses_command_line_overrides(env: dict[str, str]) -> None:
    write(global_config(env), '[llm]\negress = "tor"\n' + profiles_toml("tor"))

    with pytest.raises(ConfigError, match=r"llm\.egress can't be set on the command line"):
        load_config(env=env, overrides={"llm.egress": "direct"})


@pytest.mark.parametrize("scheme", ["http", "https"])
def test_llm_egress_requires_socks5h_after_merging_profiles(
    env: dict[str, str], scheme: str
) -> None:
    write(global_config(env), '[llm]\negress = "corp"\n' + profiles_toml("corp"))
    env["VANTE_EGRESS__PROFILES__CORP__URL"] = f"{scheme}://user:hunter2@proxy.example"

    with pytest.raises(ConfigError, match=r"llm\.egress.*corp.*socks5h") as error:
        load_config(env=env)
    assert "hunter2" not in str(error.value)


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
    config_toml = write(global_config(env), 'auto_approve = "passive"\n')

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


def test_maigret_checks_the_top_500_sites_unless_configured(
    env: dict[str, str], tmp_path: Path
) -> None:
    assert load_config(env=env).maigret.top_sites == 500

    write(global_config(env), "[maigret]\ntop_sites = 1000\n")
    project = tmp_path / "project"
    write(project / "vante.toml", "[maigret]\ntop_sites = 100\n")

    assert load_config(env=env).maigret.top_sites == 1000
    assert load_config(project_dir=project, env=env).maigret.top_sites == 100
    assert load_config(env={**env, "VANTE_MAIGRET__TOP_SITES": "50"}).maigret.top_sites == 50
    assert load_config(env=env, overrides={"maigret.top_sites": 20}).maigret.top_sites == 20


def test_companies_house_keeps_the_top_5_matches_unless_configured(
    env: dict[str, str], tmp_path: Path
) -> None:
    assert load_config(env=env).companies_house.max_matches == 5

    write(global_config(env), "[companies_house]\nmax_matches = 10\n")
    project = tmp_path / "project"
    write(project / "vante.toml", "[companies_house]\nmax_matches = 2\n")

    assert load_config(env=env).companies_house.max_matches == 10
    assert load_config(project_dir=project, env=env).companies_house.max_matches == 2
    variable = {**env, "VANTE_COMPANIES_HOUSE__MAX_MATCHES": "3"}
    assert load_config(env=variable).companies_house.max_matches == 3
    overridden = load_config(env=env, overrides={"companies_house.max_matches": 1})
    assert overridden.companies_house.max_matches == 1


@pytest.mark.parametrize("value", ["0", "101", '"many"'])
def test_companies_house_max_matches_must_fit_one_search_page(
    env: dict[str, str], value: str
) -> None:
    write(global_config(env), f"[companies_house]\nmax_matches = {value}\n")

    with pytest.raises(ConfigError, match="max_matches"):
        load_config(env=env)


def test_companies_house_keeps_the_top_10_people_unless_configured(
    env: dict[str, str], tmp_path: Path
) -> None:
    assert load_config(env=env).companies_house.max_people == 10

    project = write(tmp_path / "project" / "vante.toml", "[companies_house]\nmax_people = 2\n")

    assert load_config(project_dir=project.parent, env=env).companies_house.max_people == 2


@pytest.mark.parametrize("value", ["0", "101"])
def test_companies_house_max_people_must_fit_one_search_page(
    env: dict[str, str], value: str
) -> None:
    write(global_config(env), f"[companies_house]\nmax_people = {value}\n")

    with pytest.raises(ConfigError, match="max_people"):
        load_config(env=env)


def test_the_companies_house_key_is_refused_in_a_project_config(
    env: dict[str, str], tmp_path: Path
) -> None:
    project = write(tmp_path / "project" / "vante.toml", '[keys]\ncompanies_house = "leak"\n')

    with pytest.raises(ConfigError):
        load_config(project_dir=project.parent, env=env)


@pytest.mark.parametrize("value", ["0", "-5", '"many"'])
def test_maigret_top_sites_must_be_a_positive_integer(env: dict[str, str], value: str) -> None:
    write(global_config(env), f"[maigret]\ntop_sites = {value}\n")

    with pytest.raises(ConfigError, match=r"maigret\.top_sites"):
        load_config(env=env)


def test_the_search_instance_comes_from_the_global_config(env: dict[str, str]) -> None:
    url = "https://user:secretpass@search.example/searx/"
    write(global_config(env), f'[search]\nurl = "{url}"\n')

    config = load_config(env=env)

    assert str(config.search.url) == url
    assert "secretpass" not in repr(config)
    assert "secretpass" not in config.model_dump_json()


def test_the_search_instance_can_come_from_the_environment(env: dict[str, str]) -> None:
    config = load_config(env={**env, "VANTE_SEARCH__URL": "http://127.0.0.1:8888"})

    assert str(config.search.url) == "http://127.0.0.1:8888/"


@pytest.mark.parametrize("layer", ["project", "investigation"])
def test_a_project_or_investigation_config_cant_set_the_search_instance(
    env: dict[str, str], tmp_path: Path, layer: str
) -> None:
    path = write(
        layer_file(env, tmp_path, layer),
        '[search]\nurl = "https://user:secretpass@search.example/"\n',
    )

    with pytest.raises(ConfigError, match=r"search\.url can't be set in an? \w+ config") as error:
        load_with(env, path, layer)
    assert "global config" in str(error.value)
    assert "secretpass" not in str(error.value)


def test_a_remote_search_instance_needs_https_to_carry_a_password(env: dict[str, str]) -> None:
    write(global_config(env), '[search]\nurl = "http://user:secretpass@search.example/"\n')

    with pytest.raises(ConfigError, match=r"search\.url: .*https://") as error:
        load_config(env=env)
    assert "secretpass" not in str(error.value)


@pytest.mark.parametrize(
    "url",
    ["http://user:secretpass@127.0.0.1:8888/", "http://search.lan/", "https://u:p@s.example/"],
)
def test_a_search_instance_may_use_http_on_the_loopback_or_without_credentials(
    env: dict[str, str], url: str
) -> None:
    write(global_config(env), f'[search]\nurl = "{url}"\n')

    assert str(load_config(env=env).search.url) == url


def test_the_command_line_cant_set_the_search_instance(env: dict[str, str]) -> None:
    with pytest.raises(ConfigError, match=r"search\.url can't be set on the command line"):
        load_config(env=env, overrides={"search.url": "https://search.example/"})


def test_web_search_keeps_10_results_unless_configured(env: dict[str, str], tmp_path: Path) -> None:
    assert load_config(env=env).web_search.results == 10

    project = tmp_path / "project"
    write(project / "vante.toml", "[web_search]\nresults = 25\n")

    assert load_config(project_dir=project, env=env).web_search.results == 25
    assert load_config(env=env, overrides={"web_search.results": 5}).web_search.results == 5


@pytest.mark.parametrize("value", ["0", "-1", '"ten"'])
def test_web_search_results_must_be_a_positive_integer(env: dict[str, str], value: str) -> None:
    write(global_config(env), f"[web_search]\nresults = {value}\n")

    with pytest.raises(ConfigError, match=r"web_search\.results"):
        load_config(env=env)


def test_crtsh_downloads_the_newest_20_certificates_unless_configured(
    env: dict[str, str], tmp_path: Path
) -> None:
    assert load_config(env=env).crtsh.max_certificates == 20

    write(global_config(env), "[crtsh]\nmax_certificates = 50\n")
    project = tmp_path / "project"
    write(project / "vante.toml", "[crtsh]\nmax_certificates = 0\n")

    assert load_config(env=env).crtsh.max_certificates == 50
    assert load_config(project_dir=project, env=env).crtsh.max_certificates == 0
    environment = {**env, "VANTE_CRTSH__MAX_CERTIFICATES": "5"}
    assert load_config(env=environment).crtsh.max_certificates == 5
    overrides = {"crtsh.max_certificates": 3}
    assert load_config(env=env, overrides=overrides).crtsh.max_certificates == 3


@pytest.mark.parametrize("value", ["-1", '"all"'])
def test_crtsh_max_certificates_must_not_be_negative(env: dict[str, str], value: str) -> None:
    write(global_config(env), f"[crtsh]\nmax_certificates = {value}\n")

    with pytest.raises(ConfigError, match=r"crtsh\.max_certificates"):
        load_config(env=env)


def test_gleif_keeps_5_matches_unless_configured(env: dict[str, str], tmp_path: Path) -> None:
    assert load_config(env=env).gleif.max_matches == 5

    write(global_config(env), "[gleif]\nmax_matches = 10\n")
    project = tmp_path / "project"
    write(project / "vante.toml", "[gleif]\nmax_matches = 3\n")

    assert load_config(env=env).gleif.max_matches == 10
    assert load_config(project_dir=project, env=env).gleif.max_matches == 3
    assert load_config(env={**env, "VANTE_GLEIF__MAX_MATCHES": "2"}).gleif.max_matches == 2
    assert load_config(env=env, overrides={"gleif.max_matches": 1}).gleif.max_matches == 1


@pytest.mark.parametrize("value", ["0", "21", '"all"'])
def test_gleif_max_matches_is_between_1_and_20(env: dict[str, str], value: str) -> None:
    write(global_config(env), f"[gleif]\nmax_matches = {value}\n")

    with pytest.raises(ConfigError, match=r"gleif\.max_matches"):
        load_config(env=env)


def test_fetch_page_sends_a_desktop_browsers_user_agent_unless_configured(
    env: dict[str, str], tmp_path: Path
) -> None:
    assert load_config(env=env).fetch_page.user_agent.startswith("Mozilla/5.0 (Windows NT 10.0")

    write(global_config(env), '[fetch_page]\nuser_agent = "global/1.0"\n')
    project = tmp_path / "project"
    write(project / "vante.toml", '[fetch_page]\nuser_agent = "project/1.0"\n')

    assert load_config(env=env).fetch_page.user_agent == "global/1.0"
    assert load_config(project_dir=project, env=env).fetch_page.user_agent == "project/1.0"
    with_env = {**env, "VANTE_FETCH_PAGE__USER_AGENT": "env/1.0"}
    assert load_config(env=with_env).fetch_page.user_agent == "env/1.0"
    overridden = load_config(env=env, overrides={"fetch_page.user_agent": "flag/1.0"})
    assert overridden.fetch_page.user_agent == "flag/1.0"


@pytest.mark.parametrize("value", ['""', '" padded"', '"line\\r\\nX-Injected: 1"', '"é"', "1"])
def test_fetch_page_user_agent_must_fit_in_a_header(env: dict[str, str], value: str) -> None:
    write(global_config(env), f"[fetch_page]\nuser_agent = {value}\n")

    with pytest.raises(ConfigError, match=r"fetch_page\.user_agent"):
        load_config(env=env)
