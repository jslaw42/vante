"""What the redactor needs from a global config or ``VANTE_*`` variables that may be invalid."""

import os
from collections.abc import Iterator, Mapping
from contextlib import suppress
from decimal import Decimal
from typing import Any, get_args
from urllib.parse import unquote, urlsplit

from pydantic import SecretStr

from vante.config._base import ConfigError
from vante.config._layers import Layer, annotation_at
from vante.config._paths import global_config_path
from vante.config._providers import normalize_base_url
from vante.config._sections import LAYER_MODELS
from vante.config._sources import deep_merge, environment_variables, nest, read_toml, table


def unvalidated_secrets(env: Mapping[str, str] | None = None) -> list[tuple[str, str]]:
    """``(key, value)`` for every secret in the global config and ``VANTE_*``, unvalidated.

    A config that fails validation yields no `Config` to find its secrets in, yet its
    `ConfigError` must still name the file and the key (ADR-0014). These values let the
    redactor withhold any secret that error would echo: the value at a secret-typed key, such
    as ``keys.<name>``, as text even if TOML read it as a number, and the password of any URL.
    Unreadable sources yield nothing.
    """
    layers = _unvalidated_layers(env)
    return [secret for layer in layers for secret in _secret_leaves(layer, ())]


def unvalidated_provider_endpoints(env: Mapping[str, str] | None = None) -> list[tuple[str, str]]:
    """``(alias, base_url)`` for every provider the global config and ``VANTE_*`` define with a
    usable base URL, unvalidated otherwise.

    A global config that fails validation yields no `Config`, yet the keychain keys of its
    providers, which are stored by endpoint, must still be found for the redactor (ADR-0014).
    """
    endpoints = []
    for alias, provider in table(deep_merge(_unvalidated_layers(env)), "providers").items():
        url = provider.get("base_url") if isinstance(provider, dict) else None
        if isinstance(url, str):
            with suppress(ValueError):
                endpoints.append((str(alias), normalize_base_url(url)))
    return endpoints


def _unvalidated_layers(env: Mapping[str, str] | None) -> list[dict[str, object]]:
    if env is None:
        env = os.environ
    layers: list[dict[str, object]] = []
    with suppress(ConfigError):  # unreadable TOML names no key, so it echoes no value
        layers.append(read_toml(global_config_path(env)))
    layers += [nest(key, value) for _, key, value in environment_variables(env)]
    return layers


def _secret_leaves(data: Mapping[str, Any], path: tuple[str, ...]) -> Iterator[tuple[str, str]]:
    for key, value in data.items():
        loc = (*path, str(key))
        if isinstance(value, dict):
            yield from _secret_leaves(value, loc)
        elif _mentions_secret(annotation_at(LAYER_MODELS[Layer.GLOBAL], loc)):
            # A key written as a TOML number fails validation, and the error may echo it.
            if isinstance(value, (str, int, float, Decimal)) and not isinstance(value, bool):
                yield ".".join(loc), str(value)
        elif isinstance(value, str) and (password := _url_password(value)) is not None:
            yield ".".join(loc), password
            if unquote(password) != password:
                yield ".".join(loc), unquote(password)


def _mentions_secret(annotation: object) -> bool:
    return annotation is SecretStr or any(_mentions_secret(arg) for arg in get_args(annotation))


def _url_password(value: str) -> str | None:
    try:
        return urlsplit(value).password
    except ValueError:
        return None
