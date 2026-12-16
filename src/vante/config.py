"""vante's configuration: the one place that reads config files and ``VANTE_*`` variables.

`load_config` merges these layers, lowest precedence first (design §6):

1. built-in defaults
2. the global config, ``$XDG_CONFIG_HOME/vante/config.toml`` (``~/.config/vante/config.toml``)
3. the project's ``vante.toml``
4. the investigation's ``vante.toml``
5. ``VANTE_*`` environment variables
6. CLI flags, passed in as overrides

Each config file has its own model that lists exactly the keys allowed at that layer, and every
model forbids unknown keys. That is how secrets are refused in project and investigation configs
(ADR-0014): secret fields exist only in the global model, so a project or investigation
``vante.toml`` that holds one fails to load with an error naming the file and the key.

Environment variables are spelled ``VANTE_<SECTION>__<KEY>``: the ``VANTE_`` prefix, then the
dotted key path upper-cased with ``__`` between levels. ``dns.resolver`` is ``VANTE_DNS__RESOLVER``
and ``tracing.langsmith`` is ``VANTE_TRACING__LANGSMITH``. Every key of the effective config,
secrets included, may come from the environment. An unknown ``VANTE_*`` variable is an error.

CLI overrides map dotted key paths to values, for example ``{"dns.resolver": "https://..."}``.
A ``None`` value means the flag wasn't passed and is skipped.
"""

import os
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any

from pydantic import (
    BaseModel,
    ConfigDict,
    HttpUrl,
    UrlConstraints,
    ValidationError,
    field_validator,
)
from pydantic_core import ErrorDetails

ENV_PREFIX = "VANTE_"
QUAD9_DOH = "https://dns.quad9.net/dns-query"

HttpsUrl = Annotated[HttpUrl, UrlConstraints(allowed_schemes=["https"])]


class _Section(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class DnsSettings(_Section):
    """How vante resolves names: DNS-over-HTTPS through a single resolver."""

    resolver: HttpsUrl = HttpUrl(QUAD9_DOH)


class TracingSettings(_Section):
    """Off-host tracing, which is off unless vante's own config turns it on (ADR-0010)."""

    langsmith: bool = False


class Config(_Section):
    """The effective config: every layer merged and validated."""

    dns: DnsSettings = DnsSettings()
    tracing: TracingSettings = TracingSettings()


# What each config file may hold. Secrets belong only in `_GlobalLayer`.


class _GlobalLayer(_Section):
    dns: DnsSettings = DnsSettings()
    tracing: TracingSettings = TracingSettings()


class _ProjectDnsSettings(DnsSettings):
    @field_validator("resolver")
    @classmethod
    def _refuse_credentials(cls, url: HttpUrl) -> HttpUrl:
        # A URL is the one place a secret could hide inside an allowed key (ADR-0014).
        if url.username is not None or url.password is not None:
            raise ValueError("a URL outside the global config can't carry credentials")
        return url


class _ProjectLayer(_Section):
    dns: _ProjectDnsSettings = _ProjectDnsSettings()


class _InvestigationLayer(_Section):
    """No settings are investigation-level yet, so any key is refused."""


_FILE_LAYERS: dict[str, type[BaseModel]] = {
    "global": _GlobalLayer,
    "project": _ProjectLayer,
    "investigation": _InvestigationLayer,
}


class ConfigError(Exception):
    """A config source holds a key that isn't allowed there, or a value that isn't valid."""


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
    if env is None:
        env = os.environ
    files = {"global": _global_config_path(env)}
    if project_dir is not None:
        files["project"] = project_dir / "vante.toml"
    if investigation_dir is not None:
        files["investigation"] = investigation_dir / "vante.toml"
    layers = [_file_layer(path, kind) for kind, path in files.items()]
    layers.append(_env_layer(env))
    layers.append(_overrides_layer(overrides or {}))
    for layer in layers:
        layer.check()
    return Config.model_validate(_deep_merge([layer.data for layer in layers]))


@dataclass(frozen=True)
class _Layer:
    """One config source, before it is merged with the others."""

    source: str
    model: type[BaseModel]
    data: dict[str, object]
    file_kind: str | None = None
    """For a config file, which kind it is, so errors can say where a key belongs instead."""
    spellings: Mapping[tuple[str, ...], str] = field(default_factory=dict)
    """How this source spells a key, for example ``VANTE_DNS__RESOLVER`` for ``dns.resolver``."""

    def check(self) -> None:
        try:
            self.model.model_validate(self.data)
        except ValidationError as e:
            problems = [problem for error in e.errors() for problem in self._describe(error)]
            lines = "\n".join(f"  - {problem}" for problem in problems)
            raise ConfigError(f"{self.source}:\n{lines}") from None

    def _describe(self, error: ErrorDetails) -> list[str]:
        if error["type"] != "extra_forbidden":
            return [f"{self._spell(error['loc'])}: {error['msg']}"]
        return [self._describe_forbidden(loc) for loc in _leaf_keys(error["loc"], error["input"])]

    def _describe_forbidden(self, loc: tuple[int | str, ...]) -> str:
        key = self._spell(loc)
        allowed = [kind for kind, model in _FILE_LAYERS.items() if _is_setting(model, loc)]
        if self.file_kind is None or not allowed:
            return f"{key} is not a known setting"
        where = " or ".join(allowed)
        return f"{key} can't be set in a {self.file_kind} config; set it in the {where} config"

    def _spell(self, loc: tuple[int | str, ...]) -> str:
        parts = tuple(str(part) for part in loc)
        for end in range(len(parts), 0, -1):
            if parts[:end] in self.spellings:
                return self.spellings[parts[:end]]
        return ".".join(parts)


def _file_layer(path: Path, kind: str) -> _Layer:
    return _Layer(source=str(path), model=_FILE_LAYERS[kind], data=_read_toml(path), file_kind=kind)


def _env_layer(env: Mapping[str, str]) -> _Layer:
    data: dict[str, object] = {}
    spellings: dict[tuple[str, ...], str] = {}
    for name, value in env.items():
        if name.startswith(ENV_PREFIX):
            key = tuple(name.removeprefix(ENV_PREFIX).lower().split("__"))
            data = _deep_merge([data, _nest(key, value)])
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
    return _Layer(source="environment", model=Config, data=data, spellings=spellings)


def _overrides_layer(overrides: Mapping[str, object]) -> _Layer:
    data: dict[str, object] = {}
    for key, value in overrides.items():
        if value is not None:
            data = _deep_merge([data, _nest(tuple(key.split(".")), value)])
    return _Layer(source="command line", model=Config, data=data)


def _nest(key: tuple[str, ...], value: object) -> dict[str, object]:
    head, *rest = key
    return {head: _nest(tuple(rest), value) if rest else value}


def _leaf_keys(loc: tuple[int | str, ...], value: object) -> list[tuple[int | str, ...]]:
    """Expand a forbidden table into the keys inside it, so errors name each setting."""
    if isinstance(value, dict) and value:
        return [leaf for k, v in value.items() for leaf in _leaf_keys((*loc, k), v)]
    return [loc]


def _is_setting(model: type[BaseModel], loc: tuple[int | str, ...]) -> bool:
    for i, part in enumerate(loc):
        info = model.model_fields.get(str(part))
        if info is None:
            return False
        annotation = info.annotation
        if i < len(loc) - 1:
            if not (isinstance(annotation, type) and issubclass(annotation, BaseModel)):
                return False
            model = annotation
    return True


def _global_config_path(env: Mapping[str, str]) -> Path:
    xdg = Path(env.get("XDG_CONFIG_HOME", ""))
    if not xdg.is_absolute():  # the XDG spec says to ignore an unset, empty or relative value
        home = env.get("HOME", "")
        xdg = (Path(home) if home else Path.home()) / ".config"
    return xdg / "vante" / "config.toml"


def _read_toml(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        with path.open("rb") as f:
            return tomllib.load(f)
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path}:\n  - not valid TOML: {e}") from None


def _deep_merge(layers: list[dict[str, object]]) -> dict[str, object]:
    merged: dict[str, object] = {}
    for layer in layers:
        for key, value in layer.items():
            existing = merged.get(key)
            if isinstance(existing, dict) and isinstance(value, dict):
                merged[key] = _deep_merge([existing, value])
            else:
                merged[key] = value
    return merged
