"""The container settings, and the few extra flags they allow."""

from pathlib import Path

import pytest
from config_files_support import global_config_file, load_with, write

from vante.config import Config, ConfigError, load_config


def test_container_cli_defaults_to_docker_and_the_global_config_can_change_it(
    env: dict[str, str],
) -> None:
    assert load_config(env=env).container.cli == "docker"

    write(global_config_file(env), '[container]\ncli = "podman"\n')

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
    write(global_config_file(env), f"[container]\nextra_args = [{toml_list}]\n")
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
    assert str(global_config_file(env)) in message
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
