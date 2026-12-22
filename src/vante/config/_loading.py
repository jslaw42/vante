"""Loading the effective config from its layers."""

import os
from collections.abc import Mapping
from pathlib import Path

from pydantic import ValidationError

from vante.config._base import ConfigError
from vante.config._checks import ConfigSource, merged_error
from vante.config._layers import Layer
from vante.config._paths import global_config_path
from vante.config._sections import Config
from vante.config._sources import (
    deep_merge,
    environment_variables,
    is_set,
    nest,
    read_toml,
    table,
)


def load_config(
    *,
    project_dir: Path | None = None,
    investigation_dir: Path | None = None,
    env: Mapping[str, str] | None = None,
    overrides: Mapping[str, object] | None = None,
) -> Config:
    """Load, merge and validate the effective config.

    ``project_dir`` and ``investigation_dir`` are the directories holding their ``vante.toml``;
    a missing file is an empty layer. ``env`` defaults to the process environment. Raises
    `ConfigError` naming the source and key when any layer holds an unknown, disallowed or
    invalid key.
    """
    sources = _sources(project_dir, investigation_dir, env, overrides)
    for source in sources:
        source.check()
    merged = deep_merge([source.data for source in sources])
    merged["global_models"] = deep_merge(
        [dict(table(source.data, "models")) for source in sources if source.is_global]
    )
    try:
        config = Config.model_validate(merged)
    except ValidationError as error:
        raise merged_error(error, sources) from None
    for source in sources:
        source.check_profiles(config.egress.profiles)
    return config


def check_project_config(project_dir: Path) -> None:
    """Raise `ConfigError` if the project's ``vante.toml`` holds a key it can't, such as a
    secret (ADR-0014), or a value that isn't valid. Checks that file alone, not the global
    config or ``VANTE_*``."""
    _file_source(project_dir / "vante.toml", Layer.PROJECT).check()


def setting_source(
    key: str,
    *,
    project_dir: Path | None = None,
    investigation_dir: Path | None = None,
    env: Mapping[str, str] | None = None,
    overrides: Mapping[str, object] | None = None,
) -> str | None:
    """Which layer the effective value of the dotted `key` comes from, or `None` for none.

    The layer is the highest one that sets `key`: ``<kind> config <path>`` for a config file,
    the variable's name for ``VANTE_*``, or ``command line``. `None` means no layer sets it, so
    the default applies. Takes the same layers as `load_config`, which is what checks them.
    """
    path = tuple(key.split("."))
    for source in reversed(_sources(project_dir, investigation_dir, env, overrides)):
        if is_set(source.data, path):
            if source.file_kind is not None:
                return f"{source.file_kind} config {source.name}"
            # Only the environment spells its keys its own way.
            return source.spell(path) if source.spellings else source.name
    return None


def _sources(
    project_dir: Path | None,
    investigation_dir: Path | None,
    env: Mapping[str, str] | None,
    overrides: Mapping[str, object] | None,
) -> list[ConfigSource]:
    """Every config source, lowest precedence first."""
    if env is None:
        env = os.environ
    files = {Layer.GLOBAL: global_config_path(env)}
    if project_dir is not None:
        files[Layer.PROJECT] = project_dir / "vante.toml"
    if investigation_dir is not None:
        files[Layer.INVESTIGATION] = investigation_dir / "vante.toml"
    sources = [_file_source(path, layer) for layer, path in files.items()]
    sources.append(_env_source(env))
    sources.append(_overrides_source(overrides or {}))
    return sources


def _file_source(path: Path, layer: Layer) -> ConfigSource:
    return ConfigSource(name=str(path), layer=layer, data=read_toml(path))


def _env_source(env: Mapping[str, str]) -> ConfigSource:
    data: dict[str, object] = {}
    spellings: dict[tuple[str, ...], str] = {}
    for name, key, value in environment_variables(env):
        data = deep_merge([data, nest(key, value)])
        spellings[key] = name
    # A variable nested under another one's setting would be lost in the merge, not refused.
    nested = sorted(
        name
        for key, name in spellings.items()
        if any(key[: len(other)] == other for other in spellings if len(other) < len(key))
    )
    if nested:
        lines = "\n".join(f"  - {name} is not a known setting" for name in nested)
        raise ConfigError(f"environment:\n{lines}")
    return ConfigSource(
        name=Layer.ENVIRONMENT.value, layer=Layer.ENVIRONMENT, data=data, spellings=spellings
    )


def _overrides_source(overrides: Mapping[str, object]) -> ConfigSource:
    data: dict[str, object] = {}
    for key, value in overrides.items():
        if value is not None:
            data = deep_merge([data, nest(tuple(key.split(".")), value)])
    return ConfigSource(name=Layer.COMMAND_LINE.value, layer=Layer.COMMAND_LINE, data=data)
