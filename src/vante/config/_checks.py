"""Checking config sources, and saying what is wrong with them in the analyst's terms."""

from collections.abc import Mapping
from dataclasses import dataclass, field

from pydantic import ValidationError
from pydantic_core import ErrorDetails

from vante.config._base import ConfigError
from vante.config._egress import DIRECT, PROFILE_NAME, EgressProfile
from vante.config._layers import FILE_LAYERS, TRUSTED, Layer, is_setting
from vante.config._providers import ProviderSettings
from vante.config._sections import LAYER_MODELS
from vante.config._sources import is_set, table

_OBSOLETE_PRICING = "pricing"
"""The offline price table vante dropped (ADR-0030). It is refused like any unknown key, but with
advice on removing it, so an upgrade doesn't leave the analyst guessing."""


@dataclass(frozen=True)
class ConfigSource:
    """One config source, before it is merged with the others."""

    name: str
    """How errors name it: a config file's path, ``environment`` or ``command line``."""
    layer: Layer
    data: dict[str, object]
    spellings: Mapping[tuple[str, ...], str] = field(default_factory=dict)
    """How this source spells a key, for example ``VANTE_DNS__RESOLVER`` for ``dns.resolver``."""

    @property
    def file_kind(self) -> str | None:
        """For a config file, which kind it is, so errors can say where a key belongs instead."""
        return self.layer.value if self.layer in FILE_LAYERS else None

    @property
    def is_global(self) -> bool:
        """Whether the analyst's own settings for every project: the global config or
        ``VANTE_*``."""
        return self.layer in TRUSTED

    def check(self) -> None:
        try:
            LAYER_MODELS[self.layer].model_validate(self.data)
        except ValidationError as e:
            problems = [problem for error in e.errors() for problem in self._describe(error)]
            lines = "\n".join(f"  - {problem}" for problem in problems)
            raise ConfigError(f"{self.name}:\n{lines}") from None

    def check_profiles(self, defined: Mapping[str, EgressProfile]) -> None:
        """Check selections and pins against the merged profiles."""
        egress = table(self.data, "egress")
        llm = table(self.data, "llm")
        choices: list[tuple[tuple[str, ...], object]] = [
            (("egress", "profile"), egress.get("profile")),
            (("llm", "egress"), llm.get("egress")),
        ]
        choices += [(("egress", "adapters", k), v) for k, v in table(egress, "adapters").items()]
        problems = [
            _unknown_profile(self.spell(loc), name)
            for loc, name in choices
            if name is not None and name != DIRECT and name not in defined
        ]
        name = llm.get("egress")
        if (
            isinstance(name, str)
            and name in defined
            and (error := defined[name].llm_error(name)) is not None
        ):
            problems.append(f"{self.spell(('llm', 'egress'))}: {error}")
        if problems:
            lines = "\n".join(f"  - {problem}" for problem in problems)
            raise ConfigError(f"{self.name}:\n{lines}")

    def _describe(self, error: ErrorDetails) -> list[str]:
        if error["type"] != "extra_forbidden":
            return [f"{self.spell(error['loc'])}: {error['msg']}"]
        if error["loc"][:1] == (_OBSOLETE_PRICING,):
            return [self._describe_obsolete_pricing(error["loc"], error["input"])]
        return [self._describe_forbidden(loc) for loc in _leaf_keys(error["loc"], error["input"])]

    def _describe_obsolete_pricing(self, loc: tuple[int | str, ...], value: object) -> str:
        keys = ", ".join(self.spell(leaf) for leaf in _leaf_keys(loc, value))
        if self.file_kind is not None:
            how = "remove the [pricing] table from this file"
        elif self.spellings:
            how = "remove these variables from the environment"
        else:
            how = "remove this option"
        return (
            f"{keys}: vante no longer prices usage (ADR-0030); {how} and manage charges and "
            "spending limits with your gateway, provider or API service"
        )

    def _describe_forbidden(self, loc: tuple[int | str, ...]) -> str:
        key = self.spell(loc)
        allowed = [kind for kind in FILE_LAYERS if is_setting(LAYER_MODELS[kind], loc)]
        if not allowed:
            return f"{key} is not a known setting"
        where = " or ".join(allowed)
        if self.file_kind is None:
            return f"{key} can't be set on the {self.name}; set it in the {where} config"
        article = "an" if self.file_kind == "investigation" else "a"
        return (
            f"{key} can't be set in {article} {self.file_kind} config; set it in the {where} config"
        )

    def spell(self, loc: tuple[int | str, ...]) -> str:
        parts = tuple(str(part) for part in loc)
        for end in range(len(parts), 0, -1):
            if parts[:end] in self.spellings:
                return self.spellings[parts[:end]]
        return ".".join(parts)


def _leaf_keys(loc: tuple[int | str, ...], value: object) -> list[tuple[int | str, ...]]:
    """Expand a forbidden table into the keys inside it, so errors name each setting."""
    if isinstance(value, dict) and value:
        return [leaf for k, v in value.items() for leaf in _leaf_keys((*loc, k), v)]
    return [loc]


def merged_error(error: ValidationError, sources: list[ConfigSource]) -> ConfigError:
    """Say what is wrong with settings that are valid in each layer but not once merged, such
    as a provider whose base URL and key come from different layers, naming where each
    offending key is set."""
    problems = []
    for detail in error.errors():
        loc = tuple(str(part) for part in detail["loc"])
        message = str(detail["msg"]).removeprefix("Value error, ")
        # A provider's own check names the key it is about: `api_key: ...`.
        key, sep, rest = message.partition(": ")
        if sep and key in ProviderSettings.model_fields:
            loc, message = (*loc, key), rest
        problems.append(f"{_where(loc, sources)}: {message}")
    lines = "\n".join(f"  - {problem}" for problem in problems)
    return ConfigError(f"effective config:\n{lines}")


def _where(loc: tuple[str, ...], sources: list[ConfigSource]) -> str:
    """`loc` as the highest layer that sets it (or the nearest table around it) spells it."""
    for end in range(len(loc), 0, -1):
        for source in reversed(sources):
            if is_set(source.data, loc[:end]):
                spelled = source.spell(loc)
                return spelled if source.spellings else f"{spelled} ({source.name})"
    return ".".join(loc)


def _unknown_profile(key: str, name: object) -> str:
    if not isinstance(name, str) or not PROFILE_NAME.fullmatch(name):
        # Never echo it: a URL put here by mistake may carry credentials.
        return f"{key} takes a profile name, not a URL; define the proxy under [egress.profiles]"
    return (
        f"{key}: no egress profile is named {name}; define it under "
        f"[egress.profiles.{name}] in the global config, or choose {DIRECT}"
    )
