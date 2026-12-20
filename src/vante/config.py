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
and ``tracing.langsmith`` is ``VANTE_TRACING__LANGSMITH``. Negotiated prices belong only in the
global file. An unknown ``VANTE_*`` variable is an error.
A list is spelled as a JSON array: ``VANTE_CONTAINER__EXTRA_ARGS='["--runtime", "runsc"]'``.

A table of named entries, such as ``[adapters.<name>]`` or ``[egress.profiles.<name>]``, takes
the name as one more level: ``VANTE_EGRESS__PROFILES__TOR__URL``. Once every layer is read,
an egress choice that names a profile no layer defines is an error naming where it was made.

CLI overrides map dotted key paths to values, for example ``{"dns.resolver": "https://..."}``.
A ``None`` value means the flag wasn't passed and is skipped.
"""

import json
import os
import re
import tomllib
from collections.abc import Iterator, Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any, Literal, get_args, get_origin
from urllib.parse import unquote, urlsplit

from pydantic import (
    AfterValidator,
    AnyUrl,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    HttpUrl,
    PositiveInt,
    SecretStr,
    UrlConstraints,
    ValidationError,
    field_serializer,
    field_validator,
)
from pydantic_core import ErrorDetails

from vante.pricing import Pricing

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


class ContainerSettings(_Section):
    """How vante calls the container CLI to run container adapters (ADR-0020)."""

    cli: str = Field(default="docker", min_length=1)
    extra_args: tuple[str, ...] = ()
    """Flags added to every ``docker run``, limited to `EXTRA_ARGS_ALLOWED`."""

    @field_validator("extra_args", mode="before")
    @classmethod
    def _parse_json_list(cls, value: object) -> object:
        return _parse_json_list(value)

    @field_validator("extra_args")
    @classmethod
    def _allow_only_harmless_flags(cls, args: tuple[str, ...]) -> tuple[str, ...]:
        remaining = list(args)
        while remaining:
            flag, has_value, value = remaining.pop(0).partition("=")
            if flag not in EXTRA_ARGS_ALLOWED:
                allowed = ", ".join(EXTRA_ARGS_ALLOWED)
                raise ValueError(f"{flag} is not allowed; extra_args accepts only {allowed}")
            if not has_value:
                value = remaining.pop(0) if remaining else ""
                has_value = not value.startswith("-")
            if not value or not has_value:
                raise ValueError(f"{flag} needs a value")
            _check_extra_arg_value(flag, value)
        return args

    @property
    def platform(self) -> str | None:
        """The ``--platform`` `extra_args` gives container runs, which their image must be
        pulled for; `None` for the host's own."""
        platform = None
        remaining = list(self.extra_args)
        while remaining:
            flag, has_value, value = remaining.pop(0).partition("=")
            if not has_value:
                value = remaining.pop(0) if remaining else ""
            if flag == "--platform":
                platform = value
        return platform


EXTRA_ARGS_ALLOWED = ("--runtime", "--platform", "--security-opt", "--ulimit", "--label")
"""The ``docker run`` flags `ContainerSettings.extra_args` accepts: none can weaken the hardening
(ADR-0020). Each is spelled ``--flag value`` or ``--flag=value``."""


def _check_extra_arg_value(flag: str, value: str) -> None:
    if flag == "--security-opt":
        kind, _, profile = value.partition("=")
        if kind not in ("seccomp", "apparmor") or not profile or profile == "unconfined":
            raise ValueError(
                f"--security-opt {value} is not allowed; only a seccomp=<profile> or "
                "apparmor=<profile> other than unconfined can be added"
            )
    if flag == "--label" and value.startswith("vante."):
        raise ValueError(f"--label {value} is not allowed; vante.* labels are vante's own")


_BYTE_SIZE = re.compile(r"([0-9]+(?:\.[0-9]+)?)([kmg])", re.IGNORECASE)
_UNITS = {"k": 2**10, "m": 2**20, "g": 2**30}


def _byte_size(value: object) -> object:
    """``512m`` or ``1.5g`` as a whole number of bytes, which both ``--memory`` and tmpfs take."""
    # A bare number is refused too: without a unit it's ambiguous, and Docker reads it as bytes.
    match = _BYTE_SIZE.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise ValueError("must be a size with a unit of k, m or g, such as 512m or 1.5g")
    size = int(float(match[1]) * _UNITS[match[2].lower()])
    if size <= 0:
        # Docker reads a zero memory or tmpfs size as "no limit".
        raise ValueError("must be larger than zero")
    return size


ByteSize = Annotated[int, BeforeValidator(_byte_size), Field(gt=0)]
"""A size written with a unit (``512m``, ``1.5g``), held as a whole number of bytes.

Container adapter manifests and config limits share it (ADR-0020)."""

Cpus = Annotated[float, Field(gt=0, allow_inf_nan=False)]
"""A number of CPUs for ``docker run --cpus``: positive and finite."""

MAX_TIMEOUT = timedelta(days=1)


def _seconds(value: object) -> object:
    """A plain number of seconds, also as the string a `VANTE_*` variable gives."""
    if isinstance(value, str):
        try:
            return timedelta(seconds=float(value))
        except (ValueError, OverflowError):
            return value
    return value


def _positive(value: timedelta) -> timedelta:
    if value <= timedelta(0):
        raise ValueError("must be longer than zero")
    if value > MAX_TIMEOUT:
        raise ValueError("must be at most a day")
    return value


Seconds = Annotated[timedelta, BeforeValidator(_seconds), AfterValidator(_positive)]
"""A positive duration of at most a day, written as a number of seconds (``30``, ``1.5``)."""


class AdapterLimits(_Section):
    """Resource limits for one adapter's runs. A limit left unset keeps the manifest's default."""

    memory: ByteSize | None = None
    cpus: Cpus | None = None
    pids: PositiveInt | None = None
    tmpfs_size: ByteSize | None = None
    timeout: Seconds | None = None


class AdapterSettings(_Section):
    """Settings for one adapter, under ``[adapters.<name>]``."""

    limits: AdapterLimits = AdapterLimits()


DIRECT = "direct"
"""The built-in egress profile: no proxy."""

ProxyUrl = Annotated[
    AnyUrl, UrlConstraints(allowed_schemes=["http", "https", "socks5h"], host_required=True)
]


class EgressProfile(_Section):
    """A named route through a proxy, defined in the global config (ADR-0021)."""

    url: ProxyUrl = Field(repr=False)
    """The proxy, credentials included. Kept out of the repr so it doesn't end up in logs."""

    def llm_error(self, name: str) -> str | None:
        if self.url.scheme != "socks5h":
            return f"profile {name} uses {self.url.scheme}; LLM proxies require socks5h"
        return None

    @field_validator("url", mode="before")
    @classmethod
    def _refuse_socks5(cls, url: object) -> object:
        if isinstance(url, str) and url.lower().startswith("socks5://"):
            raise ValueError(
                "socks5:// would resolve names locally and leak them; use socks5h://, "
                "which has the proxy resolve them"
            )
        return url

    @field_serializer("url")
    def _without_credentials(self, url: AnyUrl) -> str:
        # Dumps may end up in logs or `vante config` output; the URL's userinfo is a secret.
        userinfo = "" if url.username is None and url.password is None else "***@"
        port = f":{url.port}" if url.port is not None else ""
        return f"{url.scheme}://{userinfo}{url.host}{port}{url.path or ''}".rstrip("/")


PROFILE_NAME = re.compile(r"[a-z0-9][a-z0-9-]*")
"""How an egress profile is named: a lowercase slug, the same in a file and in `VANTE_*`."""


class _EgressSelection(_Section):
    profile: str = DIRECT
    """The egress profile adapter runs use: ``direct`` or a profile defined in the global config."""


class _GlobalEgress(_EgressSelection):
    profiles: dict[str, EgressProfile] = {}

    @field_validator("profiles")
    @classmethod
    def _refuse_direct(cls, profiles: dict[str, EgressProfile]) -> dict[str, EgressProfile]:
        if DIRECT in profiles:
            raise ValueError(f"{DIRECT} is built in and can't be defined")
        bad = [name for name in profiles if not PROFILE_NAME.fullmatch(name)]
        if bad:
            raise ValueError(
                f"profile names use lowercase letters, digits and hyphens: {', '.join(bad)}"
            )
        return profiles


class EgressSettings(_GlobalEgress):
    """Which egress adapter runs take, and the profiles to choose from (ADR-0021)."""

    adapters: dict[str, str] = {}
    """Per-adapter egress pins, set in the project config; a pin wins over `profile` (ADR-0021)."""


KEYRING_SERVICE = "vante"
"""The OS keychain service name vante stores provider and adapter keys under."""

KNOWN_PROVIDERS = ("anthropic",)
"""LLM providers this release of vante supports (ADR-0025)."""

DEFAULT_LEAD_MODEL = "anthropic:claude-sonnet-5-5"
DEFAULT_SPECIALIST_MODEL = "anthropic:claude-haiku-5-5"
DEFAULT_REPORT_MODEL = "anthropic:claude-sonnet-5-5"


class ModelRole(StrEnum):
    """The agent roles that select a model from ``[models]`` (ADR-0025)."""

    LEAD = "lead"
    SPECIALIST = "specialist"
    REPORT = "report"


def parse_model_id(spec: str) -> tuple[str, str]:
    """Split a ``provider:model`` string into ``(provider, model)`` and check the provider."""
    provider, sep, model = spec.partition(":")
    if not sep or not provider or not model or any(ch.isspace() for ch in spec):
        raise ValueError(
            "must be spelled 'provider:model', for example 'anthropic:claude-sonnet-5-5'"
        )
    if provider not in KNOWN_PROVIDERS:
        known = ", ".join(KNOWN_PROVIDERS)
        raise ValueError(f"unknown provider {provider!r}; supported providers: {known}")
    return provider, model


def _validate_model_id(spec: str) -> str:
    parse_model_id(spec)
    return spec


ModelId = Annotated[str, AfterValidator(_validate_model_id)]
"""A ``provider:model`` string naming a supported provider (ADR-0025)."""


ThinkingLevel = Literal["off", "low", "medium", "high"]


class ThinkingSettings(_Section):
    lead: ThinkingLevel = "off"
    specialist: ThinkingLevel = "off"
    report: ThinkingLevel = "off"

    def for_role(self, role: ModelRole) -> ThinkingLevel:
        match role:
            case ModelRole.LEAD:
                return self.lead
            case ModelRole.SPECIALIST:
                return self.specialist
            case ModelRole.REPORT:
                return self.report


class ModelsSettings(_Section):
    """Which chat model each agent role uses (ADR-0025). Allowed in every config layer."""

    lead: ModelId = DEFAULT_LEAD_MODEL
    specialist: ModelId = DEFAULT_SPECIALIST_MODEL
    report: ModelId = DEFAULT_REPORT_MODEL

    def for_role(self, role: ModelRole) -> str:
        """The configured ``provider:model`` string for `role`."""
        match role:
            case ModelRole.LEAD:
                return self.lead
            case ModelRole.SPECIALIST:
                return self.specialist
            case ModelRole.REPORT:
                return self.report


class AnthropicProviderSettings(_Section):
    """Anthropic credentials, allowed only in the global config or ``VANTE_*`` (ADR-0014)."""

    api_key: SecretStr | None = Field(default=None, repr=False)

    @field_validator("api_key")
    @classmethod
    def _non_empty(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None and not value.get_secret_value().strip():
            raise ValueError("must not be empty")
        return value


class ProvidersSettings(_Section):
    """LLM provider credentials, global-only (ADR-0014, ADR-0025)."""

    anthropic: AnthropicProviderSettings = AnthropicProviderSettings()


def _non_empty_secret(value: SecretStr) -> SecretStr:
    if not value.get_secret_value().strip():
        raise ValueError("must not be empty")
    return value


KeyName = Annotated[str, Field(pattern=r"^[a-z][a-z0-9]*(?:_[a-z0-9]+)*$")]
"""An adapter key's name, as manifests list it in `required_keys`. Words are joined by single
underscores: `VANTE_KEYS__<NAME>` would read a double one as nesting."""

AdapterKeys = dict[KeyName, Annotated[SecretStr, AfterValidator(_non_empty_secret)]]
"""The API keys adapters need, by name (`[keys] <name> = "…"`): global-only (ADR-0014)."""

SpecialistName = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9-]*$")]
"""How a specialist is named: a lowercase slug, matching `specialists/<name>.md` (ADR-0024)."""


def _parse_json_list(value: object) -> object:
    # An environment variable can only spell a list as JSON.
    if not isinstance(value, str):
        return value
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        raise ValueError("must be a list, spelled as a JSON array in the environment") from None


SpecialistList = Annotated[tuple[SpecialistName, ...], BeforeValidator(_parse_json_list)]
"""Enabled specialist names in a project config (`None` defaults to all built-in, ADR-0024)."""


class AutoApprovePolicy(StrEnum):
    """Which proposed leads approve themselves without the analyst (ADR-0023).

    M3 knows ``off`` and ``passive``; M4 adds cost thresholds once budgets exist.
    """

    OFF = "off"
    """Every lead waits for the analyst."""
    PASSIVE = "passive"
    """A passive lead is approved as soon as it is proposed, whoever proposed it."""


DEFAULT_MAX_DEPTH = 2
"""How many hops from a seed the blackboard proposes leads by default (ADR-0023)."""


class BlackboardSettings(_Section):
    """How far the blackboard proposes leads on its own (ADR-0023).

    Set in the project config or by ``VANTE_*`` variables only, never in the global or an
    investigation's config.
    """

    max_depth: Annotated[int, Field(ge=0)] = DEFAULT_MAX_DEPTH
    """The deepest lead the blackboard proposes; seeds are depth 0."""


DEFAULT_CONCURRENCY_SPECIALISTS = 3
"""How many specialists the lead dispatcher runs at once by default (ADR-0022)."""

DEFAULT_CONCURRENCY_CONTAINERS = 4
"""How many adapter containers run at once across the process by default (ADR-0022)."""


class ConcurrencySettings(_Section):
    """Concurrency caps for the lead dispatcher and container adapters (ADR-0022).

    Set in the project config or by ``VANTE_*`` variables only, never in the global or an
    investigation's config.
    """

    specialists: PositiveInt = DEFAULT_CONCURRENCY_SPECIALISTS
    """Maximum leads running at once."""
    containers: PositiveInt = DEFAULT_CONCURRENCY_CONTAINERS
    """Maximum adapter containers running at once across the process."""


class LlmSettings(_Section):
    """How vante reaches LLM providers: its own global-only egress profile (ADR-0025)."""

    egress: str = DIRECT
    """The egress profile LLM calls use: ``direct`` or a profile defined in the global config."""


class _EnvironmentLayer(_Section):
    dns: DnsSettings = DnsSettings()
    tracing: TracingSettings = TracingSettings()
    container: ContainerSettings = ContainerSettings()
    adapters: dict[str, AdapterSettings] = {}
    egress: EgressSettings = EgressSettings()
    llm: LlmSettings = LlmSettings()
    models: ModelsSettings = ModelsSettings()
    thinking: ThinkingSettings = ThinkingSettings()
    providers: ProvidersSettings = ProvidersSettings()
    keys: AdapterKeys = Field(default={}, repr=False)
    specialists: SpecialistList | None = None
    auto_approve: AutoApprovePolicy = AutoApprovePolicy.OFF
    blackboard: BlackboardSettings = BlackboardSettings()
    concurrency: ConcurrencySettings = ConcurrencySettings()


class Config(_EnvironmentLayer):
    """The effective config: every layer merged and validated."""

    pricing: Pricing = Pricing()


# What each config file may hold. Secrets belong only in `_GlobalLayer`.


class _GlobalLayer(_Section):
    dns: DnsSettings = DnsSettings()
    tracing: TracingSettings = TracingSettings()
    container: ContainerSettings = ContainerSettings()
    adapters: dict[str, AdapterSettings] = {}
    egress: _GlobalEgress = _GlobalEgress()
    llm: LlmSettings = LlmSettings()
    models: ModelsSettings = ModelsSettings()
    thinking: ThinkingSettings = ThinkingSettings()
    providers: ProvidersSettings = ProvidersSettings()
    keys: AdapterKeys = Field(default={}, repr=False)
    pricing: Pricing = Pricing()


class _ProjectDnsSettings(DnsSettings):
    @field_validator("resolver")
    @classmethod
    def _refuse_credentials(cls, url: HttpUrl) -> HttpUrl:
        # A URL is the one place a secret could hide inside an allowed key (ADR-0014).
        if url.username is not None or url.password is not None:
            raise ValueError("a URL outside the global config can't carry credentials")
        return url


class _ProjectEgress(_EgressSelection):
    adapters: dict[str, str] = {}


class _ProjectLayer(_Section):
    dns: _ProjectDnsSettings = _ProjectDnsSettings()
    adapters: dict[str, AdapterSettings] = {}
    egress: _ProjectEgress = _ProjectEgress()
    models: ModelsSettings = ModelsSettings()
    thinking: ThinkingSettings = ThinkingSettings()
    specialists: SpecialistList | None = None
    auto_approve: AutoApprovePolicy = AutoApprovePolicy.OFF
    blackboard: BlackboardSettings = BlackboardSettings()
    concurrency: ConcurrencySettings = ConcurrencySettings()


class _InvestigationLayer(_Section):
    adapters: dict[str, AdapterSettings] = {}
    egress: _EgressSelection = _EgressSelection()
    models: ModelsSettings = ModelsSettings()
    thinking: ThinkingSettings = ThinkingSettings()
    auto_approve: AutoApprovePolicy = AutoApprovePolicy.OFF


class _OverridesLayer(_Section):
    """Settings CLI flags may override: non-secret settings only (ADR-0014)."""

    dns: _ProjectDnsSettings = _ProjectDnsSettings()
    tracing: TracingSettings = TracingSettings()
    container: ContainerSettings = ContainerSettings()
    adapters: dict[str, AdapterSettings] = {}
    egress: _ProjectEgress = _ProjectEgress()
    models: ModelsSettings = ModelsSettings()
    thinking: ThinkingSettings = ThinkingSettings()
    specialists: SpecialistList | None = None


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
    layers = _layers(project_dir, investigation_dir, env, overrides)
    for layer in layers:
        layer.check()
    merged = _deep_merge([layer.data for layer in layers])
    config = Config.model_validate(merged)
    for layer in layers:
        layer.check_profiles(config.egress.profiles)
    return config


def check_project_config(project_dir: Path) -> None:
    """Raise `ConfigError` if the project's ``vante.toml`` holds a key it can't, such as a
    secret (ADR-0014), or a value that isn't valid. Checks that file alone, not the global
    config or ``VANTE_*``."""
    _file_layer(project_dir / "vante.toml", "project").check()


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
    for layer in reversed(_layers(project_dir, investigation_dir, env, overrides)):
        if _is_set(layer.data, path):
            if layer.file_kind is not None:
                return f"{layer.file_kind} config {layer.source}"
            # Only the environment spells its keys its own way.
            return layer.spell(path) if layer.spellings else layer.source
    return None


def _is_set(data: Mapping[str, Any], path: tuple[str, ...]) -> bool:
    head, *rest = path
    if head not in data:
        return False
    return not rest or _is_set(_table(data, head), tuple(rest))


def _layers(
    project_dir: Path | None,
    investigation_dir: Path | None,
    env: Mapping[str, str] | None,
    overrides: Mapping[str, object] | None,
) -> list["_Layer"]:
    """Every config source, lowest precedence first."""
    if env is None:
        env = os.environ
    files = {"global": global_config_path(env)}
    if project_dir is not None:
        files["project"] = project_dir / "vante.toml"
    if investigation_dir is not None:
        files["investigation"] = investigation_dir / "vante.toml"
    layers = [_file_layer(path, kind) for kind, path in files.items()]
    layers.append(_env_layer(env))
    layers.append(_overrides_layer(overrides or {}))
    return layers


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

    def check_profiles(self, defined: Mapping[str, EgressProfile]) -> None:
        """Check selections and pins against the merged profiles."""
        egress = _table(self.data, "egress")
        llm = _table(self.data, "llm")
        choices: list[tuple[tuple[str, ...], object]] = [
            (("egress", "profile"), egress.get("profile")),
            (("llm", "egress"), llm.get("egress")),
        ]
        choices += [(("egress", "adapters", k), v) for k, v in _table(egress, "adapters").items()]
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
            raise ConfigError(f"{self.source}:\n{lines}")

    def _describe(self, error: ErrorDetails) -> list[str]:
        if error["type"] != "extra_forbidden":
            return [f"{self.spell(error['loc'])}: {error['msg']}"]
        return [self._describe_forbidden(loc) for loc in _leaf_keys(error["loc"], error["input"])]

    def _describe_forbidden(self, loc: tuple[int | str, ...]) -> str:
        key = self.spell(loc)
        allowed = [kind for kind, model in _FILE_LAYERS.items() if _is_setting(model, loc)]
        if not allowed:
            return f"{key} is not a known setting"
        where = " or ".join(allowed)
        if self.file_kind is None:
            return f"{key} can't be set on the {self.source}; set it in the {where} config"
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


def _unknown_profile(key: str, name: object) -> str:
    if not isinstance(name, str) or not PROFILE_NAME.fullmatch(name):
        # Never echo it: a URL put here by mistake may carry credentials.
        return f"{key} takes a profile name, not a URL; define the proxy under [egress.profiles]"
    return (
        f"{key}: no egress profile is named {name}; define it under "
        f"[egress.profiles.{name}] in the global config, or choose {DIRECT}"
    )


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
    return _Layer(source="environment", model=_EnvironmentLayer, data=data, spellings=spellings)


def _overrides_layer(overrides: Mapping[str, object]) -> _Layer:
    data: dict[str, object] = {}
    for key, value in overrides.items():
        if value is not None:
            data = _deep_merge([data, _nest(tuple(key.split(".")), value)])
    return _Layer(source="command line", model=_OverridesLayer, data=data)


def _table(data: Mapping[str, Any], key: str) -> Mapping[str, Any]:
    value = data.get(key)
    return value if isinstance(value, dict) else {}


def _nest(key: tuple[str, ...], value: object) -> dict[str, object]:
    head, *rest = key
    return {head: _nest(tuple(rest), value) if rest else value}


def _leaf_keys(loc: tuple[int | str, ...], value: object) -> list[tuple[int | str, ...]]:
    """Expand a forbidden table into the keys inside it, so errors name each setting."""
    if isinstance(value, dict) and value:
        return [leaf for k, v in value.items() for leaf in _leaf_keys((*loc, k), v)]
    return [loc]


def _is_setting(model: type[BaseModel], loc: tuple[int | str, ...]) -> bool:
    return _annotation_at(model, loc) is not _NOT_A_SETTING


_NOT_A_SETTING = object()


def _annotation_at(model: type[BaseModel], loc: tuple[int | str, ...]) -> object:
    """The type annotation of the setting at `loc` in `model`, or `_NOT_A_SETTING`."""
    annotation: object = model
    for part in loc:
        if get_origin(annotation) is dict:  # a table of named entries, such as [adapters.<name>]
            annotation = get_args(annotation)[1]
        elif isinstance(annotation, type) and issubclass(annotation, BaseModel):
            info = annotation.model_fields.get(str(part))
            if info is None:
                return _NOT_A_SETTING
            annotation = info.annotation
        else:
            return _NOT_A_SETTING
    return annotation


def unvalidated_secrets(env: Mapping[str, str] | None = None) -> list[tuple[str, str]]:
    """``(key, value)`` for every secret in the global config and ``VANTE_*``, unvalidated.

    A config that fails validation yields no `Config` to find its secrets in, yet its
    `ConfigError` must still name the file and the key (ADR-0014). These values let the
    redactor withhold any secret that error would echo: the value at a secret-typed key, such
    as ``keys.<name>``, as text even if TOML read it as a number, and the password of any URL.
    Unreadable sources yield nothing.
    """
    if env is None:
        env = os.environ
    layers: list[Mapping[str, Any]] = []
    with suppress(ConfigError):  # unreadable TOML names no key, so it echoes no value
        layers.append(_read_toml(global_config_path(env)))
    for name, value in env.items():
        if name.startswith(ENV_PREFIX):
            layers.append(_nest(tuple(name.removeprefix(ENV_PREFIX).lower().split("__")), value))
    return [secret for layer in layers for secret in _secret_leaves(layer, ())]


def _secret_leaves(data: Mapping[str, Any], path: tuple[str, ...]) -> Iterator[tuple[str, str]]:
    for key, value in data.items():
        loc = (*path, str(key))
        if isinstance(value, dict):
            yield from _secret_leaves(value, loc)
        elif _mentions_secret(_annotation_at(_GlobalLayer, loc)):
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


def global_config_path(env: Mapping[str, str] | None = None) -> Path:
    """The global config file, ``$XDG_CONFIG_HOME/vante/config.toml``; `env` defaults to the
    process environment."""
    if env is None:
        env = os.environ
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
            return tomllib.load(f, parse_float=Decimal)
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
