"""Reading config files and ``VANTE_*`` variables, before anything checks them."""

import tomllib
from collections.abc import Iterator, Mapping
from decimal import Decimal
from pathlib import Path
from typing import Any, NamedTuple

from vante.config._base import ConfigError

ENV_PREFIX = "VANTE_"


def read_toml(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        with path.open("rb") as f:
            return tomllib.load(f, parse_float=Decimal)
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path}:\n  - not valid TOML: {e}") from None


def table(data: Mapping[str, Any], key: str) -> Mapping[str, Any]:
    value = data.get(key)
    return value if isinstance(value, dict) else {}


def nest(key: tuple[str, ...], value: object) -> dict[str, object]:
    head, *rest = key
    return {head: nest(tuple(rest), value) if rest else value}


def deep_merge(layers: list[dict[str, object]]) -> dict[str, object]:
    merged: dict[str, object] = {}
    for layer in layers:
        for key, value in layer.items():
            existing = merged.get(key)
            if isinstance(existing, dict) and isinstance(value, dict):
                merged[key] = deep_merge([existing, value])
            else:
                merged[key] = value
    return merged


def is_set(data: Mapping[str, Any], path: tuple[str, ...]) -> bool:
    head, *rest = path
    if head not in data:
        return False
    return not rest or is_set(table(data, head), tuple(rest))


class EnvironmentVariable(NamedTuple):
    """A ``VANTE_*`` variable."""

    name: str
    key: tuple[str, ...]
    """The path of the setting it sets."""
    value: str


def environment_variables(env: Mapping[str, str]) -> Iterator[EnvironmentVariable]:
    """The ``VANTE_*`` variables in `env`, in its order."""
    for name, value in env.items():
        if name.startswith(ENV_PREFIX):
            key = tuple(name.removeprefix(ENV_PREFIX).lower().split("__"))
            yield EnvironmentVariable(name, key, value)
