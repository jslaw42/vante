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
and ``tracing.langsmith`` is ``VANTE_TRACING__LANGSMITH``. An unknown ``VANTE_*`` variable is an
error, and so is a leftover ``[pricing]`` table: vante no longer prices usage (ADR-0030).
A list is spelled as a JSON array: ``VANTE_CONTAINER__EXTRA_ARGS='["--runtime", "runsc"]'``.

A table of named entries, such as ``[adapters.<name>]`` or ``[egress.profiles.<name>]``, takes
the name as one more level: ``VANTE_EGRESS__PROFILES__TOR__URL``. Once every layer is read,
an egress choice that names a profile no layer defines is an error naming where it was made.

CLI overrides map dotted key paths to values, for example ``{"dns.resolver": "https://..."}``.
A ``None`` value means the flag wasn't passed and is skipped.
"""

import ipaddress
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
    NonNegativeInt,
    PositiveInt,
    SecretStr,
    StrictBool,
    UrlConstraints,
    ValidationError,
    field_serializer,
    field_validator,
    model_validator,
)
from pydantic_core import ErrorDetails

from vante.config._sections import (
    CompaniesHouseSettings,
    GleifSettings,
    RechercheEntreprisesSettings,
)
from vante.errors import VanteError

ENV_PREFIX = "VANTE_"
QUAD9_DOH = "https://dns.quad9.net/dns-query"

HttpsUrl = Annotated[HttpUrl, UrlConstraints(allowed_schemes=["https"])]


class ConfigError(VanteError):
    """A config source holds a key that isn't allowed there, or a value that isn't valid."""


class _Section(BaseModel):
    # Keep it the same as in `_sections.py`, which says why there are two.
    model_config = ConfigDict(extra="forbid", frozen=True)


class CrtshSettings(_Section):
    """What the crtsh adapter downloads from crt.sh."""

    max_certificates: NonNegativeInt = 20
    """How many of a domain's newest certificates it downloads and records; 0 records names only."""


class DnsSettings(_Section):
    """How vante resolves names: DNS-over-HTTPS through a single resolver."""

    resolver: HttpsUrl = HttpUrl(QUAD9_DOH)


class MaigretSettings(_Section):
    """What the maigret adapter searches a username on."""

    top_sites: PositiveInt = 500
    """How many of the top-ranked sites in maigret's database it checks."""


class SearchSettings(_Section):
    """The analyst's search instance, which the web-search adapter queries.

    Set only in the global config or by ``VANTE_*`` variables, because its URL can carry
    credentials, like a proxy URL (ADR-0014, ADR-0021).
    """

    url: HttpUrl | None = Field(default=None, repr=False, exclude=True)
    """The SearXNG instance, credentials included. Without it, web-search can't run."""

    @field_validator("url")
    @classmethod
    def _refuse_plain_credentials(cls, url: HttpUrl | None) -> HttpUrl | None:
        if url is None or url.scheme == "https" or is_loopback_host(url.host or ""):
            return url
        if url.username is not None or url.password is not None:
            raise ValueError(
                "a search instance off the loopback must use https:// "
                "to carry a user name or password"
            )
        return url


class WebSearchSettings(_Section):
    """What the web-search adapter keeps of each search."""

    results: PositiveInt = 10
    """How many search results it keeps per subject. It reads one page of SearXNG's answer,
    so a larger number keeps no more than that page holds."""


DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/159.0.0.0 Safari/537.36"
)
"""A current desktop browser's User-Agent, which fetch-page sends unless configured otherwise.
The only copy: the wrapper has no default and takes what vante sends it."""


class FetchPageSettings(_Section):
    """How the fetch-page adapter presents itself to the pages it fetches."""

    user_agent: str = Field(
        default=DEFAULT_USER_AGENT, min_length=1, max_length=512, pattern=r"^[ -~]+$"
    )
    """The `User-Agent` header, recorded in each fetch's evidence. Printable ASCII only."""

    @field_validator("user_agent")
    @classmethod
    def _no_padding(cls, value: str) -> str:
        if value.strip() != value:
            raise ValueError("must not start or end with a space")
        return value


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


class ModelRole(StrEnum):
    """The agent roles that select a model from ``[models]`` (ADR-0025)."""

    LEAD = "lead"
    SPECIALIST = "specialist"
    REPORT = "report"


PROVIDER_ALIAS = re.compile(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)*")
"""How a provider is named: a lowercase ASCII letter, then lowercase letters and digits with
single underscores between segments. ``VANTE_*`` reads a double underscore as nesting."""

ProviderAlias = Annotated[str, Field(pattern=f"^{PROVIDER_ALIAS.pattern}$")]


def parse_model_reference(reference: str) -> tuple[str, str]:
    """Split a model reference (``provider:model``) at its first colon into ``(alias, model
    ID)``.

    The model part is opaque: it keeps any slashes and further colons, as gateways and local
    servers spell their models (``openrouter:anthropic/claude-sonnet-5-5``, ``local:qwen3:32b``).
    Only the spelling is checked here; whether a provider has the alias is checked where the
    model is used (`resolve_model`).
    """
    alias, sep, model = reference.partition(":")
    if not sep or not alias or not model or any(ch.isspace() for ch in reference):
        raise ValueError("must be spelled 'provider:model', for example 'openrouter:openai/gpt-5'")
    if not PROVIDER_ALIAS.fullmatch(alias):
        raise ValueError(
            f"{alias!r} isn't a provider name: provider names start with a lowercase letter and "
            "use lowercase letters, digits and single underscores"
        )
    return alias, model


def _validate_model_reference(reference: str) -> str:
    parse_model_reference(reference)
    return reference


ModelReference = Annotated[str, AfterValidator(_validate_model_reference)]
"""A model reference: a provider alias, a colon, then an opaque model ID."""


def define_provider_advice(alias: str) -> str:
    """How the analyst defines the provider `alias`, wherever a setting names it and no
    provider has it."""
    return (
        f"define [providers.{alias}] in the global config or set "
        f"VANTE_PROVIDERS__{alias.upper()}__BASE_URL"
    )


def lead_model_advice(where: str = "the global config or VANTE_MODELS__LEAD") -> str:
    """How the analyst configures a lead model, wherever one is missing; `where` names the
    place to set it."""
    return f'run `vante setup`, or set [models] lead = "<provider>:<model>" in {where}'


class NoModelError(ConfigError):
    """No model is configured for a role that needs one."""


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

    def is_on(self, role: ModelRole) -> bool:
        """Whether `role` asks its provider for reasoning."""
        return self.for_role(role) != "off"


class ModelsSettings(_Section):
    """Which chat model each agent role uses. Allowed in every config layer.

    No role has a default. ``specialist`` and ``report`` left unset use the effective ``lead``
    once every layer is merged, so changing the lead changes them too; a role set explicitly
    keeps its model.
    """

    lead: ModelReference | None = None
    specialist: ModelReference | None = None
    report: ModelReference | None = None

    def explicit(self, role: ModelRole) -> str | None:
        """The model reference set for `role` itself, before an unset role takes the lead."""
        match role:
            case ModelRole.LEAD:
                return self.lead
            case ModelRole.SPECIALIST:
                return self.specialist
            case ModelRole.REPORT:
                return self.report

    def by_role(self) -> dict[ModelRole, str]:
        """Each role's effective model reference, in role order; empty without a lead model."""
        if self.lead is None:
            return {}
        return {role: self.for_role(role) for role in ModelRole}

    def for_role(self, role: ModelRole) -> str:
        """The effective model reference for `role`.

        Raises `NoModelError` when neither `role` nor ``lead`` names a model.
        """
        explicit = self.explicit(role)
        model = explicit if explicit is not None else self.lead
        if model is None:
            raise NoModelError(f"no lead model is configured (models.lead); {lead_model_advice()}")
        return model


def normalize_base_url(url: str) -> str:
    """`url` as one endpoint is spelled everywhere: scheme and host lowercase, the scheme's
    default port dropped, trailing slashes removed. Refuses anything but an absolute HTTP(S)
    URL with a host, an optional port and a path. Never echoes `url`, which may hold
    credentials."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise ValueError("must be an absolute http:// or https:// URL") from None
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https") or parts.hostname is None or not parts.hostname:
        raise ValueError("must be an absolute http:// or https:// URL with a host")
    if parts.username is not None or parts.password is not None:
        raise ValueError(
            "must not carry credentials; give the provider's key as api_key, in "
            "VANTE_PROVIDERS__<NAME>__API_KEY or in the OS keychain"
        )
    if parts.query or url.rstrip("/").endswith("?"):
        raise ValueError("must not have a query string")
    if parts.fragment or "#" in url:
        raise ValueError("must not have a fragment")
    host = parts.hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    default_port = 443 if scheme == "https" else 80
    netloc = host if port is None or port == default_port else f"{host}:{port}"
    return f"{scheme}://{netloc}{parts.path.rstrip('/')}"


def _checked_base_url(url: str) -> str:
    normalize_base_url(url)
    return url


def is_loopback_host(host: str) -> bool:
    """Whether `host` is ``localhost`` or a literal loopback address; a private address isn't."""
    host = host.removeprefix("[").removesuffix("]").lower()
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def is_loopback_url(base_url: str) -> bool:
    """Whether the normalized `base_url` points at ``localhost`` or a literal loopback
    address: reached directly, never through a proxy, and allowed plain HTTP."""
    return is_loopback_host(urlsplit(base_url).hostname or "")


def is_plain_http_off_loopback(base_url: str) -> bool:
    """Whether the normalized `base_url` sends plain HTTP off this machine, which a provider
    may do only with ``allow_insecure``."""
    return not base_url.startswith("https://") and not is_loopback_url(base_url)


def _non_empty_secret(value: SecretStr) -> SecretStr:
    if not value.get_secret_value().strip():
        raise ValueError("must not be empty")
    return value


ProviderKey = Annotated[SecretStr, AfterValidator(_non_empty_secret)] | None


class _ProviderLayer(_Section):
    """What one config layer may say about a provider. Layers merge before the provider as a
    whole is checked (`ProviderSettings`), so the environment can add a key to a provider the
    global config defines."""

    base_url: Annotated[str, AfterValidator(_checked_base_url)] | None = None
    auth: bool | None = None
    api_key: ProviderKey = Field(default=None, repr=False)
    streaming: bool | None = None
    allow_insecure: bool | None = None


class ProviderSettings(_Section):
    """A provider: one OpenAI Chat Completions compatible endpoint, defined only in the global
    config or ``VANTE_*`` (ADR-0014)."""

    base_url: Annotated[str, AfterValidator(normalize_base_url)]
    """The API base including its full prefix (``https://openrouter.ai/api/v1``), normalized.
    vante appends only protocol resource paths such as ``/chat/completions``."""
    auth: bool = True
    """Whether requests carry ``Authorization: Bearer <key>``; `False` sends no such header."""
    api_key: ProviderKey = Field(default=None, repr=False)
    streaming: bool = True
    allow_insecure: bool = False
    """Whether plain ``http://`` may reach a host other than the loopback."""

    @property
    def is_loopback(self) -> bool:
        """Whether the endpoint is ``localhost`` or a literal loopback address: reached
        directly, never through a proxy, and allowed plain HTTP."""
        return is_loopback_url(self.base_url)

    @property
    def is_https(self) -> bool:
        return self.base_url.startswith("https://")

    @model_validator(mode="after")
    def _check(self) -> "ProviderSettings":
        if not self.auth and self.api_key is not None:
            raise ValueError("api_key: a provider with auth = false takes no key; remove it")
        if is_plain_http_off_loopback(self.base_url) and not self.allow_insecure:
            raise ValueError(
                "base_url: plain http:// is allowed only to localhost or a loopback address; "
                "use https://, or set allow_insecure = true to send this provider's traffic "
                "unencrypted"
            )
        return self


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
    """Which new leads approve themselves within the investigation scope (ADR-0023, ADR-0031).

    The policy never widens the investigation scope: a lead it may not run stays proposed.
    Leads carry no cost, so no policy weighs one (ADR-0030).
    """

    OFF = "off"
    """Every lead waits for the analyst."""
    PASSIVE = "passive"
    """A passive lead is approved as soon as it is proposed, whoever proposed it."""
    ON = "on"
    """Every lead the investigation scope permits is approved as soon as it is proposed."""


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


class _Settings(_Section):
    """Every setting but the providers, which a layer spells partially (`_ProviderLayer`) and
    the effective config holds whole (`ProviderSettings`)."""

    companies_house: CompaniesHouseSettings = CompaniesHouseSettings()
    crtsh: CrtshSettings = CrtshSettings()
    dns: DnsSettings = DnsSettings()
    gleif: GleifSettings = GleifSettings()
    recherche_entreprises: RechercheEntreprisesSettings = RechercheEntreprisesSettings()
    maigret: MaigretSettings = MaigretSettings()
    web_search: WebSearchSettings = WebSearchSettings()
    fetch_page: FetchPageSettings = FetchPageSettings()
    tracing: TracingSettings = TracingSettings()
    container: ContainerSettings = ContainerSettings()
    adapters: dict[str, AdapterSettings] = {}
    egress: EgressSettings = EgressSettings()
    llm: LlmSettings = LlmSettings()
    models: ModelsSettings = ModelsSettings()
    thinking: ThinkingSettings = ThinkingSettings()
    keys: AdapterKeys = Field(default={}, repr=False)
    search: SearchSettings = SearchSettings()
    specialists: SpecialistList | None = None
    auto_approve: AutoApprovePolicy = AutoApprovePolicy.OFF
    blackboard: BlackboardSettings = BlackboardSettings()
    concurrency: ConcurrencySettings = ConcurrencySettings()


class _EnvironmentLayer(_Settings):
    providers: dict[ProviderAlias, _ProviderLayer] = {}


class Config(_Settings):
    """The effective config: every layer merged and validated."""

    providers: dict[ProviderAlias, ProviderSettings] = {}
    """The LLM providers by alias: global config and ``VANTE_*`` only (ADR-0014)."""
    allow_active: StrictBool = False
    """Whether the investigation scope includes active collection (ADR-0031). Only the
    investigation's own config can set it, so no default, policy or environment grants it."""
    global_models: ModelsSettings = ModelsSettings()
    """The role models the global config and ``VANTE_*`` alone select, before any project,
    investigation or command-line override: their providers are the trusted ones (ADR-0028).
    `load_config` fills it from the same reads as everything else, so it is part of the
    snapshot."""


@dataclass(frozen=True)
class ModelChoice:
    """The model one role or override uses, and the provider that serves it."""

    reference: str
    """The model reference as configured."""
    alias: str
    model: str
    """The model ID sent to the provider, opaque to vante."""
    provider: ProviderSettings


def resolve_model(config: Config, role: ModelRole, model: str | None = None) -> ModelChoice:
    """The model `role` uses under `config`, or `model` (a model reference override such
    as a specialist definition's) when given, with its provider.

    Raises `ConfigError` when no model is configured, the spelling is wrong, or no provider
    has the alias. Loads nothing but the config, so offline checks can call it.
    """
    reference = model if model is not None else config.models.for_role(role)
    try:
        alias, model_id = parse_model_reference(reference)
    except ValueError as error:
        raise ConfigError(f"invalid model {reference!r}: {error}") from None
    provider = config.providers.get(alias)
    if provider is None:
        raise ConfigError(
            f"the model {reference!r} names the provider {alias!r}, which isn't defined; "
            + define_provider_advice(alias)
        )
    return ModelChoice(reference=reference, alias=alias, model=model_id, provider=provider)


def model_endpoint(config: Config, model: str) -> str | None:
    """The normalized ``base_url`` of the provider the model reference `model` names, or `None`
    when it names no defined provider."""
    try:
        alias, _ = parse_model_reference(model)
    except ValueError:
        return None
    provider = config.providers.get(alias)
    return None if provider is None else provider.base_url


# What each config file may hold. Secrets belong only in `_GlobalLayer`.


class _GlobalLayer(_Section):
    companies_house: CompaniesHouseSettings = CompaniesHouseSettings()
    search: SearchSettings = SearchSettings()
    crtsh: CrtshSettings = CrtshSettings()
    dns: DnsSettings = DnsSettings()
    gleif: GleifSettings = GleifSettings()
    recherche_entreprises: RechercheEntreprisesSettings = RechercheEntreprisesSettings()
    maigret: MaigretSettings = MaigretSettings()
    web_search: WebSearchSettings = WebSearchSettings()
    fetch_page: FetchPageSettings = FetchPageSettings()
    tracing: TracingSettings = TracingSettings()
    container: ContainerSettings = ContainerSettings()
    adapters: dict[str, AdapterSettings] = {}
    egress: _GlobalEgress = _GlobalEgress()
    llm: LlmSettings = LlmSettings()
    models: ModelsSettings = ModelsSettings()
    thinking: ThinkingSettings = ThinkingSettings()
    providers: dict[ProviderAlias, _ProviderLayer] = {}
    keys: AdapterKeys = Field(default={}, repr=False)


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
    companies_house: CompaniesHouseSettings = CompaniesHouseSettings()
    crtsh: CrtshSettings = CrtshSettings()
    dns: _ProjectDnsSettings = _ProjectDnsSettings()
    gleif: GleifSettings = GleifSettings()
    recherche_entreprises: RechercheEntreprisesSettings = RechercheEntreprisesSettings()
    maigret: MaigretSettings = MaigretSettings()
    web_search: WebSearchSettings = WebSearchSettings()
    fetch_page: FetchPageSettings = FetchPageSettings()
    adapters: dict[str, AdapterSettings] = {}
    egress: _ProjectEgress = _ProjectEgress()
    models: ModelsSettings = ModelsSettings()
    thinking: ThinkingSettings = ThinkingSettings()
    specialists: SpecialistList | None = None
    auto_approve: AutoApprovePolicy = AutoApprovePolicy.OFF
    blackboard: BlackboardSettings = BlackboardSettings()
    concurrency: ConcurrencySettings = ConcurrencySettings()


class _InvestigationLayer(_Section):
    allow_active: StrictBool = False
    adapters: dict[str, AdapterSettings] = {}
    egress: _EgressSelection = _EgressSelection()
    models: ModelsSettings = ModelsSettings()
    thinking: ThinkingSettings = ThinkingSettings()
    auto_approve: AutoApprovePolicy = AutoApprovePolicy.OFF


class _OverridesLayer(_Section):
    """Settings CLI flags may override: non-secret settings only (ADR-0014)."""

    companies_house: CompaniesHouseSettings = CompaniesHouseSettings()
    crtsh: CrtshSettings = CrtshSettings()
    dns: _ProjectDnsSettings = _ProjectDnsSettings()
    gleif: GleifSettings = GleifSettings()
    recherche_entreprises: RechercheEntreprisesSettings = RechercheEntreprisesSettings()
    maigret: MaigretSettings = MaigretSettings()
    web_search: WebSearchSettings = WebSearchSettings()
    fetch_page: FetchPageSettings = FetchPageSettings()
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
    merged["global_models"] = _deep_merge(
        [dict(_table(layer.data, "models")) for layer in layers if layer.is_global]
    )
    try:
        config = Config.model_validate(merged)
    except ValidationError as error:
        raise _merged_error(error, layers) from None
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

    @property
    def is_global(self) -> bool:
        """Whether the analyst's own settings for every project: the global config or
        ``VANTE_*``."""
        return self.file_kind == "global" or self.model is _EnvironmentLayer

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


_OBSOLETE_PRICING = "pricing"
"""The offline price table vante dropped (ADR-0030). It is refused like any unknown key, but with
advice on removing it, so an upgrade doesn't leave the analyst guessing."""


def _merged_error(error: ValidationError, layers: list[_Layer]) -> ConfigError:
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
        problems.append(f"{_where(loc, layers)}: {message}")
    lines = "\n".join(f"  - {problem}" for problem in problems)
    return ConfigError(f"effective config:\n{lines}")


def _where(loc: tuple[str, ...], layers: list[_Layer]) -> str:
    """`loc` as the highest layer that sets it (or the nearest table around it) spells it."""
    for end in range(len(loc), 0, -1):
        for layer in reversed(layers):
            if _is_set(layer.data, loc[:end]):
                spelled = layer.spell(loc)
                return spelled if layer.spellings else f"{spelled} ({layer.source})"
    return ".".join(loc)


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


def unvalidated_provider_endpoints(env: Mapping[str, str] | None = None) -> list[tuple[str, str]]:
    """``(alias, base_url)`` for every provider the global config and ``VANTE_*`` define with a
    usable base URL, unvalidated otherwise.

    A global config that fails validation yields no `Config`, yet the keychain keys of its
    providers, which are stored by endpoint, must still be found for the redactor (ADR-0014).
    """
    if env is None:
        env = os.environ
    layers: list[dict[str, object]] = []
    with suppress(ConfigError):
        layers.append(_read_toml(global_config_path(env)))
    for name, value in env.items():
        if name.startswith(ENV_PREFIX):
            layers.append(_nest(tuple(name.removeprefix(ENV_PREFIX).lower().split("__")), value))
    endpoints = []
    for alias, provider in _table(_deep_merge(layers), "providers").items():
        url = provider.get("base_url") if isinstance(provider, dict) else None
        if isinstance(url, str):
            with suppress(ValueError):
                endpoints.append((str(alias), normalize_base_url(url)))
    return endpoints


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


def _xdg_dir(env: Mapping[str, str] | None, variable: str, fallback: str) -> Path:
    if env is None:
        env = os.environ
    xdg = Path(env.get(variable, ""))
    if not xdg.is_absolute():  # the XDG spec says to ignore an unset, empty or relative value
        home = env.get("HOME", "")
        xdg = (Path(home) if home else Path.home()) / fallback
    return xdg / "vante"


def user_cache_dir(env: Mapping[str, str] | None = None) -> Path:
    """vante's user cache directory, ``$XDG_CACHE_HOME/vante`` (``~/.cache/vante``), for
    public data that can be fetched again, such as RDAP bootstrap files; `env` defaults to the
    process environment."""
    return _xdg_dir(env, "XDG_CACHE_HOME", ".cache")


def user_state_dir(env: Mapping[str, str] | None = None) -> Path:
    """vante's user-local state directory, ``$XDG_STATE_HOME/vante`` (``~/.local/state/vante``),
    for what belongs to the analyst and not to a project, such as provider approvals; `env`
    defaults to the process environment."""
    return _xdg_dir(env, "XDG_STATE_HOME", ".local/state")


def global_config_path(env: Mapping[str, str] | None = None) -> Path:
    """The global config file, ``$XDG_CONFIG_HOME/vante/config.toml``; `env` defaults to the
    process environment."""
    return _xdg_dir(env, "XDG_CONFIG_HOME", ".config") / "config.toml"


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
