"""Which config layers accept each setting (design §6, ADR-0014)."""

import json
from collections.abc import Iterator
from pathlib import Path
from typing import get_args, get_origin

import pytest
from pydantic import BaseModel

from vante.config import Config, ConfigError, load_config

LAYERS = ("global", "project", "investigation", "environment", "command line")

ANALYST = {"global", "environment"}
MACHINE = ANALYST | {"command line"}
COLLECTION = MACHINE | {"project"}
EVERY = COLLECTION | {"investigation"}
PROJECT = {"project", "environment"}

SETTINGS: dict[str, tuple[object, set[str]]] = {
    "companies_house.max_matches": (3, COLLECTION),
    "companies_house.max_people": (3, COLLECTION),
    "search.url": ("https://search.example/", ANALYST),
    "crtsh.max_certificates": (3, COLLECTION),
    "dns.resolver": ("https://dns.example/dns-query", COLLECTION),
    "gleif.max_matches": (3, COLLECTION),
    "recherche_entreprises.max_matches": (3, COLLECTION),
    "recherche_entreprises.max_people": (3, COLLECTION),
    "maigret.top_sites": (3, COLLECTION),
    "web_search.results": (3, COLLECTION),
    "fetch_page.user_agent": ("vante-test/1.0", COLLECTION),
    "tracing.langsmith": (True, MACHINE),
    "container.cli": ("podman", MACHINE),
    "container.extra_args": (["--runtime", "runsc"], MACHINE),
    "adapters.<name>.limits.memory": ("512m", EVERY),
    "adapters.<name>.limits.cpus": (1.5, EVERY),
    "adapters.<name>.limits.pids": (3, EVERY),
    "adapters.<name>.limits.tmpfs_size": ("512m", EVERY),
    "adapters.<name>.limits.timeout": (30, EVERY),
    "egress.profile": ("direct", EVERY),
    "egress.profiles.<name>.url": ("socks5h://proxy.example:9050", ANALYST),
    "egress.adapters.<name>": ("direct", {"project", "environment", "command line"}),
    "llm.egress": ("direct", ANALYST),
    "models.lead": ("example:model", EVERY),
    "models.specialist": ("example:model", EVERY),
    "models.report": ("example:model", EVERY),
    "thinking.lead": ("low", EVERY),
    "thinking.specialist": ("low", EVERY),
    "thinking.report": ("low", EVERY),
    "providers.<name>.base_url": ("https://llm.example/v1", ANALYST),
    "providers.<name>.auth": (True, ANALYST),
    "providers.<name>.api_key": ("placeholder-key", ANALYST),
    "providers.<name>.streaming": (False, ANALYST),
    "providers.<name>.allow_insecure": (True, ANALYST),
    "keys.<name>": ("placeholder-key", ANALYST),
    "specialists": (["org-profiler"], {"project", "environment", "command line"}),
    "auto_approve": ("passive", PROJECT | {"investigation"}),
    "blackboard.max_depth": (3, PROJECT),
    "concurrency.specialists": (3, PROJECT),
    "concurrency.containers": (3, PROJECT),
    "allow_active": (True, {"investigation"}),
}
"""Every setting with a valid value and the layers that accept it. `<name>` stands for the
analyst's own name for an entry."""

NAME = "example"


def _settings_in(annotation: object, path: str) -> Iterator[str]:
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        for name, info in annotation.model_fields.items():
            yield from _settings_in(info.annotation, f"{path}.{name}" if path else name)
    elif get_origin(annotation) is dict:
        yield from _settings_in(get_args(annotation)[1], f"{path}.<name>")
    else:
        yield path


def test_the_table_lists_every_setting() -> None:
    settings = {key for key in _settings_in(Config, "") if not key.startswith("global_models.")}

    assert settings == set(SETTINGS)


def _load(tmp_path: Path, layer: str, key: str, value: object) -> Config:
    """Load a config where only `layer` sets `key`, besides a provider to complete."""
    env = {
        "XDG_CONFIG_HOME": str(tmp_path / "xdg"),
        "VANTE_PROVIDERS__EXAMPLE__BASE_URL": "https://llm.example/v1",
    }
    if layer == "command line":
        return load_config(env=env, overrides={key: value})
    if layer == "environment":
        text = value if isinstance(value, str) else json.dumps(value)
        return load_config(env=env | {f"VANTE_{key.upper().replace('.', '__')}": text})
    path = {
        "global": tmp_path / "xdg" / "vante" / "config.toml",
        "project": tmp_path / "project" / "vante.toml",
        "investigation": tmp_path / "investigation" / "vante.toml",
    }[layer]
    path.parent.mkdir(parents=True)
    path.write_text(f"{key} = {json.dumps(value)}\n", encoding="utf-8")
    return load_config(
        project_dir=tmp_path / "project", investigation_dir=tmp_path / "investigation", env=env
    )


@pytest.mark.parametrize("layer", LAYERS)
@pytest.mark.parametrize("setting", SETTINGS)
def test_each_layer_accepts_only_its_own_settings(tmp_path: Path, setting: str, layer: str) -> None:
    value, accepting = SETTINGS[setting]
    key = setting.replace("<name>", NAME)

    if layer in accepting:
        _load(tmp_path, layer, key, value)
    else:
        with pytest.raises(ConfigError, match="can't be set"):
            _load(tmp_path, layer, key, value)


def test_a_project_url_with_credentials_is_refused_but_a_global_one_isnt(tmp_path: Path) -> None:
    url = "https://user:hunter2@dns.example/dns-query"

    _load(tmp_path, "global", "dns.resolver", url)
    for layer in ("project", "command line"):
        with pytest.raises(ConfigError, match="can't carry credentials") as caught:
            _load(tmp_path / layer, layer, "dns.resolver", url)
        assert "hunter2" not in str(caught.value)
