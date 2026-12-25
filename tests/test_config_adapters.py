"""Adapter limits, keys and each adapter's own settings."""

from datetime import timedelta
from pathlib import Path

import pytest
from config_files_support import global_config_file, layer_file, load_with, write

from vante.config import ConfigError, load_config


def test_adapter_limits_merge_key_by_key_across_every_layer(
    env: dict[str, str], tmp_path: Path
) -> None:
    write(
        global_config_file(env),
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
    write(global_config_file(env), '[adapters.subfinder.limits]\nmemory = "1g"\n')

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


@pytest.mark.parametrize(("value", "seconds"), [("30", 30), ("1.5", 1.5)])
def test_an_adapter_timeout_can_come_from_the_environment_in_seconds(
    env: dict[str, str], value: str, seconds: float
) -> None:
    env["VANTE_ADAPTERS__SUBFINDER__LIMITS__TIMEOUT"] = value

    limits = load_config(env=env).adapters["subfinder"].limits

    assert limits.timeout == timedelta(seconds=seconds)


def test_adapter_keys_load_from_the_global_config_and_env_beats_it(env: dict[str, str]) -> None:
    assert load_config(env=env).keys == {}

    write(global_config_file(env), '[keys]\nhibp = "hibp-global-key"\n')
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
    write(global_config_file(env), '[keys]\nfoo__bar = "a-key"\n')

    with pytest.raises(ConfigError, match=r"keys"):
        load_config(env=env)


def test_an_adapter_key_never_appears_in_repr_or_dump(env: dict[str, str]) -> None:
    write(global_config_file(env), '[keys]\nhibp = "hibp-topsecret-key"\n')

    config = load_config(env=env)

    for text in (repr(config), str(config), config.model_dump_json(), str(config.model_dump())):
        assert "hibp-topsecret-key" not in text


def test_maigret_checks_the_top_500_sites_unless_configured(
    env: dict[str, str], tmp_path: Path
) -> None:
    assert load_config(env=env).maigret.top_sites == 500

    write(global_config_file(env), "[maigret]\ntop_sites = 1000\n")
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

    write(global_config_file(env), "[companies_house]\nmax_matches = 10\n")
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
    write(global_config_file(env), f"[companies_house]\nmax_matches = {value}\n")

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
    write(global_config_file(env), f"[companies_house]\nmax_people = {value}\n")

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
    write(global_config_file(env), f"[maigret]\ntop_sites = {value}\n")

    with pytest.raises(ConfigError, match=r"maigret\.top_sites"):
        load_config(env=env)


def test_the_search_instance_comes_from_the_global_config(env: dict[str, str]) -> None:
    url = "https://user:secretpass@search.example/searx/"
    write(global_config_file(env), f'[search]\nurl = "{url}"\n')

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
    write(global_config_file(env), '[search]\nurl = "http://user:secretpass@search.example/"\n')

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
    write(global_config_file(env), f'[search]\nurl = "{url}"\n')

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
    write(global_config_file(env), f"[web_search]\nresults = {value}\n")

    with pytest.raises(ConfigError, match=r"web_search\.results"):
        load_config(env=env)


def test_crtsh_downloads_the_newest_20_certificates_unless_configured(
    env: dict[str, str], tmp_path: Path
) -> None:
    assert load_config(env=env).crtsh.max_certificates == 20

    write(global_config_file(env), "[crtsh]\nmax_certificates = 50\n")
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
    write(global_config_file(env), f"[crtsh]\nmax_certificates = {value}\n")

    with pytest.raises(ConfigError, match=r"crtsh\.max_certificates"):
        load_config(env=env)


def test_gleif_keeps_5_matches_unless_configured(env: dict[str, str], tmp_path: Path) -> None:
    assert load_config(env=env).gleif.max_matches == 5

    write(global_config_file(env), "[gleif]\nmax_matches = 10\n")
    project = tmp_path / "project"
    write(project / "vante.toml", "[gleif]\nmax_matches = 3\n")

    assert load_config(env=env).gleif.max_matches == 10
    assert load_config(project_dir=project, env=env).gleif.max_matches == 3
    assert load_config(env={**env, "VANTE_GLEIF__MAX_MATCHES": "2"}).gleif.max_matches == 2
    assert load_config(env=env, overrides={"gleif.max_matches": 1}).gleif.max_matches == 1


@pytest.mark.parametrize("value", ["0", "21", '"all"'])
def test_gleif_max_matches_is_between_1_and_20(env: dict[str, str], value: str) -> None:
    write(global_config_file(env), f"[gleif]\nmax_matches = {value}\n")

    with pytest.raises(ConfigError, match=r"gleif\.max_matches"):
        load_config(env=env)


def test_fetch_page_sends_a_desktop_browsers_user_agent_unless_configured(
    env: dict[str, str], tmp_path: Path
) -> None:
    assert load_config(env=env).fetch_page.user_agent.startswith("Mozilla/5.0 (Windows NT 10.0")

    write(global_config_file(env), '[fetch_page]\nuser_agent = "global/1.0"\n')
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
    write(global_config_file(env), f"[fetch_page]\nuser_agent = {value}\n")

    with pytest.raises(ConfigError, match=r"fetch_page\.user_agent"):
        load_config(env=env)
