from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

from vante.config import AutoApprovePolicy, Config, ConfigError, load_config, setting_source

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


def test_global_model_rates_round_once_for_the_whole_call(env: dict[str, str]) -> None:
    write(
        global_config(env),
        '[pricing.models."custom:small"]\ninput = 0.0004\noutput = 0.00060000000000000001\n',
    )
    pricing = load_config(env=env).pricing
    charge = pricing.llm("custom:small", input_tokens=1, output_tokens=1)
    assert charge.items[1].usd == Decimal("0.00060000000000000001")
    assert charge.nanodollars == 2
    assert pricing.llm("custom:small", input_tokens=2, output_tokens=0).nanodollars == 1
    cached = pricing.llm("custom:small", input_tokens=1, output_tokens=1, cache_read=1)
    assert cached.nanodollars is None


@pytest.mark.parametrize("rate", ["-0.01", "inf", "nan", "true"])
def test_invalid_negotiated_rate_names_the_key(env: dict[str, str], rate: str) -> None:
    write(global_config(env), f'[pricing.models."custom:small"]\ninput = {rate}\noutput = 0')
    with pytest.raises(ConfigError, match=r"pricing\.models\.custom:small\.input"):
        load_config(env=env)


def test_project_config_overrides_global_config(env: dict[str, str], tmp_path: Path) -> None:
    write(global_config(env), '[dns]\nresolver = "https://global.example/dns-query"\n')
    project = tmp_path / "project"
    write(project / "vante.toml", '[dns]\nresolver = "https://project.example/dns-query"\n')

    config = load_config(project_dir=project, env=env)

    assert str(config.dns.resolver) == "https://project.example/dns-query"


def test_one_batch_and_metered_units_round_together(env: dict[str, str]) -> None:
    write(
        global_config(env),
        "[pricing.adapters.sample]\nbatch = 0.0200000001\napi_unit = 0.0000000003",
    )
    pricing = load_config(env=env).pricing
    charge = pricing.adapter("sample", api_units=3)
    assert charge.nanodollars == 20_000_001
    assert [item.quantity for item in charge.items] == [1, 3]
    assert pricing.adapter("dns", api_units=1).nanodollars is None


def test_bundled_units_are_recorded_without_double_charging(env: dict[str, str]) -> None:
    write(global_config(env), '[pricing.adapters.sample]\nbatch = 0.02\napi_unit = "included"')
    charge = load_config(env=env).pricing.adapter("sample", api_units=25)
    assert charge.nanodollars == 20_000_000
    assert charge.items[1].quantity == 25


@pytest.mark.parametrize("layer", ["project", "investigation", "environment", "cli"])
def test_pricing_only_comes_from_global_config(
    env: dict[str, str], tmp_path: Path, layer: str
) -> None:
    if layer == "environment":
        env["VANTE_PRICING__MODELS__CUSTOM__INPUT"] = "1"
    if layer in {"project", "investigation"}:
        write(layer_file(env, tmp_path, layer), "[pricing.models.custom]\ninput = 1")
    with pytest.raises(ConfigError, match="global config"):
        load_config(
            env=env,
            project_dir=tmp_path / "project",
            investigation_dir=tmp_path / "investigation",
            overrides={"pricing.models.custom.input": 1} if layer == "cli" else None,
        )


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


def test_thinking_rejects_unknown_effort(env: dict[str, str]) -> None:
    env["VANTE_THINKING__LEAD"] = "max"
    with pytest.raises(ConfigError, match="VANTE_THINKING__LEAD"):
        load_config(env=env)


def test_default_models_put_lead_on_a_stronger_model_than_specialists(env: dict[str, str]) -> None:
    config = load_config(env=env)

    assert config.models.lead == "anthropic:claude-sonnet-5-5"
    assert config.models.specialist == "anthropic:claude-haiku-5-5"
    assert config.models.report == "anthropic:claude-sonnet-5-5"
    assert config.models.lead != config.models.specialist


@pytest.mark.parametrize("layer", ["global", "project", "investigation"])
def test_every_file_layer_can_override_models(
    env: dict[str, str], tmp_path: Path, layer: str
) -> None:
    config_toml = write(
        layer_file(env, tmp_path, layer),
        '[models]\nlead = "anthropic:claude-opus-5-5"\n'
        'specialist = "anthropic:claude-sonnet-5-5"\n'
        'report = "anthropic:claude-opus-5-5"\n',
    )

    config = load_with(env, config_toml, layer)

    assert config.models.lead == "anthropic:claude-opus-5-5"
    assert config.models.specialist == "anthropic:claude-sonnet-5-5"
    assert config.models.report == "anthropic:claude-opus-5-5"


def test_models_precedence_across_all_layers(env: dict[str, str], tmp_path: Path) -> None:
    write(
        global_config(env),
        '[models]\nlead = "anthropic:claude-opus-5-5"\n'
        'specialist = "anthropic:claude-haiku-5-5"\n'
        'report = "anthropic:claude-haiku-5-5"\n',
    )
    project = tmp_path / "project"
    write(project / "vante.toml", '[models]\nlead = "anthropic:claude-sonnet-5-5"\n')
    investigation = project / "investigations" / "acme"
    write(investigation / "vante.toml", '[models]\nreport = "anthropic:claude-opus-5-5"\n')
    env["VANTE_MODELS__SPECIALIST"] = "anthropic:claude-sonnet-5-5"

    config = load_config(project_dir=project, investigation_dir=investigation, env=env)

    assert config.models.lead == "anthropic:claude-sonnet-5-5"
    assert config.models.specialist == "anthropic:claude-sonnet-5-5"
    assert config.models.report == "anthropic:claude-opus-5-5"


@pytest.mark.parametrize("role", ["lead", "specialist", "report"])
def test_unknown_provider_in_models_is_refused_naming_the_key(
    env: dict[str, str], tmp_path: Path, role: str
) -> None:
    project_toml = write(
        tmp_path / "project" / "vante.toml", f'[models]\n{role} = "openai:gpt-5"\n'
    )

    with pytest.raises(ConfigError) as excinfo:
        load_config(project_dir=project_toml.parent, env=env)

    message = str(excinfo.value)
    assert str(project_toml) in message
    assert f"models.{role}" in message
    assert "openai" in message


def test_unknown_provider_in_models_env_var_names_the_variable(env: dict[str, str]) -> None:
    env["VANTE_MODELS__LEAD"] = "openai:gpt-5"

    with pytest.raises(ConfigError) as excinfo:
        load_config(env=env)

    message = str(excinfo.value)
    assert "VANTE_MODELS__LEAD" in message
    assert "openai" in message


@pytest.mark.parametrize("spec", ["claude-sonnet-5-5", "anthropic:", ":claude", "anthropic:a b"])
def test_malformed_model_spec_is_refused_naming_the_key(env: dict[str, str], spec: str) -> None:
    write(global_config(env), f'[models]\nlead = "{spec}"\n')

    with pytest.raises(ConfigError, match=r"models\.lead"):
        load_config(env=env)


def test_unknown_provider_table_is_refused_naming_the_key(env: dict[str, str]) -> None:
    config_toml = write(global_config(env), '[providers.openai]\napi_key = "sk-secret"\n')

    with pytest.raises(ConfigError) as excinfo:
        load_config(env=env)

    message = str(excinfo.value)
    assert str(config_toml) in message
    assert "providers.openai.api_key" in message
    assert "sk-secret" not in message


def test_anthropic_api_key_loads_from_global_config_and_env_beats_it(env: dict[str, str]) -> None:
    assert load_config(env=env).providers.anthropic.api_key is None

    write(global_config(env), '[providers.anthropic]\napi_key = "sk-ant-global"\n')
    from_global = load_config(env=env)
    assert from_global.providers.anthropic.api_key is not None
    assert from_global.providers.anthropic.api_key.get_secret_value() == "sk-ant-global"

    env["VANTE_PROVIDERS__ANTHROPIC__API_KEY"] = "sk-ant-env"
    from_env = load_config(env=env)
    assert from_env.providers.anthropic.api_key is not None
    assert from_env.providers.anthropic.api_key.get_secret_value() == "sk-ant-env"


@pytest.mark.parametrize("layer", ["project", "investigation"])
def test_providers_anthropic_is_refused_in_project_and_investigation_configs(
    env: dict[str, str], tmp_path: Path, layer: str
) -> None:
    config_toml = write(
        tmp_path / layer / "vante.toml", '[providers.anthropic]\napi_key = "sk-ant-leaked"\n'
    )

    with pytest.raises(ConfigError) as excinfo:
        load_with(env, config_toml, layer)

    message = str(excinfo.value)
    assert str(config_toml) in message
    assert "providers.anthropic.api_key" in message
    article = "an" if layer == "investigation" else "a"
    assert f"can't be set in {article} {layer} config; set it in the global config" in message
    assert "sk-ant-leaked" not in message


def test_provider_api_key_never_appears_in_repr_or_dump(env: dict[str, str]) -> None:
    write(global_config(env), '[providers.anthropic]\napi_key = "sk-ant-topsecret"\n')

    config = load_config(env=env)

    for text in (
        repr(config),
        str(config),
        repr(config.providers),
        repr(config.providers.anthropic),
        config.model_dump_json(),
        str(config.model_dump()),
    ):
        assert "sk-ant-topsecret" not in text


def test_empty_anthropic_api_key_is_refused(env: dict[str, str]) -> None:
    write(global_config(env), '[providers.anthropic]\napi_key = "   "\n')

    with pytest.raises(ConfigError, match=r"providers\.anthropic\.api_key"):
        load_config(env=env)


def test_cli_overrides_refuse_provider_secrets(env: dict[str, str]) -> None:
    with pytest.raises(ConfigError) as excinfo:
        load_config(env=env, overrides={"providers.anthropic.api_key": "sk-cli-leaked"})

    message = str(excinfo.value)
    assert "command line" in message
    assert "providers.anthropic.api_key" in message
    assert "sk-cli-leaked" not in message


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
