"""Egress profiles, who selects one, and the egress LLM requests take."""

from pathlib import Path

import pytest
from config_files_support import global_config_file, layer_file, load_with, write

from vante.config import ConfigError, load_config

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
    write(global_config_file(env), f'[egress.profiles.tor]\nurl = "{url}"\n')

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
    write(global_config_file(env), '[egress.profiles.tor]\nurl = "socks5://127.0.0.1:9050"\n')

    with pytest.raises(ConfigError) as excinfo:
        load_config(env=env)

    message = str(excinfo.value)
    assert "egress.profiles.tor.url" in message
    assert "socks5h://" in message
    assert "resolve" in message


@pytest.mark.parametrize("url", ["ftp://proxy.example", "socks4://127.0.0.1:9050", "127.0.0.1"])
def test_a_profile_with_another_scheme_is_refused(env: dict[str, str], url: str) -> None:
    write(global_config_file(env), f'[egress.profiles.tor]\nurl = "{url}"\n')

    with pytest.raises(ConfigError, match=r"egress\.profiles\.tor\.url"):
        load_config(env=env)


def test_direct_is_built_in_and_cant_be_defined(env: dict[str, str]) -> None:
    write(global_config_file(env), f'[egress.profiles.direct]\nurl = "{TOR}"\n')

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
        global_config_file(env),
        '[egress.profiles.tor]\nurl = "socks5h://analyst:hunter2@tor.internal:9050"\n',
    )

    config = load_config(env=env)

    for text in (repr(config), str(config), repr(config.egress), repr(config.egress.profiles)):
        assert "hunter2" not in text
        assert "tor.internal" not in text


def profiles_toml(*names: str) -> str:
    return "".join(f'[egress.profiles.{name}]\nurl = "{TOR}"\n' for name in names)


def define_profiles(env: dict[str, str], *names: str) -> None:
    write(global_config_file(env), profiles_toml(*names))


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
        global_config_file(env),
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
    write(global_config_file(env), f'[egress.profiles.{name}]\nurl = "socks5h://127.0.0.1:9050"\n')

    with pytest.raises(ConfigError, match="lowercase letters, digits and hyphens"):
        load_config(env=env)


def test_llm_egress_defaults_to_direct_and_can_select_a_global_profile(
    env: dict[str, str],
) -> None:
    assert load_config(env=env).llm.egress == "direct"

    write(global_config_file(env), '[llm]\negress = "tor"\n' + profiles_toml("tor"))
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
    config_toml = write(global_config_file(env), '[llm]\negress = "corp"\n')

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
    write(global_config_file(env), '[llm]\negress = "corp"\n')

    assert load_config(env=env).llm.egress == "corp"


def test_llm_egress_refuses_command_line_overrides(env: dict[str, str]) -> None:
    write(global_config_file(env), '[llm]\negress = "tor"\n' + profiles_toml("tor"))

    with pytest.raises(ConfigError, match=r"llm\.egress can't be set on the command line"):
        load_config(env=env, overrides={"llm.egress": "direct"})


@pytest.mark.parametrize("scheme", ["http", "https"])
def test_llm_egress_requires_socks5h_after_merging_profiles(
    env: dict[str, str], scheme: str
) -> None:
    write(global_config_file(env), '[llm]\negress = "corp"\n' + profiles_toml("corp"))
    env["VANTE_EGRESS__PROFILES__CORP__URL"] = f"{scheme}://user:hunter2@proxy.example"

    with pytest.raises(ConfigError, match=r"llm\.egress.*corp.*socks5h") as error:
        load_config(env=env)
    assert "hunter2" not in str(error.value)
