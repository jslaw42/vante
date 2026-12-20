"""What the analyst sees of the configured LLM providers, offline (ADR-0028).

`vante providers list` and `vante doctor` describe each provider the same way: its endpoint,
where its key comes from (never the key), how its requests travel and which roles use it.
Nothing here sends a request or imports LangChain (ADR-0005).
"""

import contextlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from vante.config import (
    Config,
    ConfigError,
    ModelRole,
    ProviderSettings,
    parse_model_id,
    setting_source,
)
from vante.keys import provider_key_advice, provider_key_source


@dataclass(frozen=True, kw_only=True)
class ProviderSummary:
    """One configured provider as `vante providers list` shows it."""

    alias: str
    base_url: str
    key: str
    """Where the key comes from, that none is needed, or how to give one; never the key."""
    transport: str
    streaming: bool
    roles: tuple[ModelRole, ...]
    """The roles whose effective model the provider serves."""
    defined_in: str | None
    """The config layer that sets its ``base_url``."""


def provider_summaries(
    config: Config, *, env: Mapping[str, str] | None = None
) -> list[ProviderSummary]:
    """Every provider `config` defines, in alias order.

    `env` is the process environment `config` was loaded from; the real one when `None`.
    """
    return [
        ProviderSummary(
            alias=alias,
            base_url=provider.base_url,
            key=key_description(alias, config, env=env),
            transport=transport_description(provider, config),
            streaming=provider.streaming,
            roles=roles_using(alias, config),
            defined_in=setting_source(f"providers.{alias}.base_url", env=env),
        )
        for alias, provider in sorted(config.providers.items())
    ]


def key_description(alias: str, config: Config, *, env: Mapping[str, str] | None = None) -> str:
    """Where `alias`'s key comes from, or why it has none; never the key."""
    provider = config.providers[alias]
    if not provider.auth:
        return "none (auth = false)"
    source = provider_key_source(alias, config, env=env)
    if source is None:
        return f"missing; {provider_key_advice(alias)}"
    return f"from {source}"


def transport_description(provider: ProviderSettings, config: Config) -> str:
    """How `provider`'s requests travel under `config`, without checking the route."""
    if provider.is_loopback:
        return "on this machine, direct"
    insecure = "" if provider.is_https else " over plain HTTP (allow_insecure)"
    return f"remote{insecure}, through the egress profile {config.llm.egress}"


def roles_using(alias: str, config: Config) -> tuple[ModelRole, ...]:
    """The roles whose effective model `alias` serves."""
    roles = []
    for role in ModelRole:
        with contextlib.suppress(ConfigError, ValueError):
            if parse_model_id(config.models.for_role(role))[0] == alias:
                roles.append(role)
    return tuple(roles)


@dataclass(frozen=True, kw_only=True)
class ModelInUse:
    """One model a session may call, who calls it and the provider that would get the
    requests."""

    spec: str
    """The ``provider:model`` string."""
    users: tuple[str, ...]
    """The roles whose effective model it is, then ``the <name> specialist`` for each
    specialist definition that picks it."""
    alias: str
    provider: ProviderSettings | None
    """`None` when no provider has the alias."""


def models_in_use(config: Config, definitions: Mapping[str, str]) -> list[ModelInUse]:
    """The models `config`'s roles and the specialist `definitions` (name to ``model``) select,
    one entry per ``provider:model`` in role order; empty without a lead model."""
    users: dict[str, list[str]] = {}
    for role in ModelRole:
        with contextlib.suppress(ConfigError):
            users.setdefault(config.models.for_role(role), []).append(role.value)
    if not users:
        return []
    for name, spec in definitions.items():
        users.setdefault(spec, []).append(f"the {name} specialist")
    return [
        ModelInUse(
            spec=spec,
            users=tuple(names),
            alias=spec.partition(":")[0],
            provider=config.providers.get(spec.partition(":")[0]),
        )
        for spec, names in users.items()
    ]


def model_route(model: ModelInUse, config: Config) -> str:
    """How requests to `model` travel, or why they can't."""
    if model.provider is None:
        return f"the provider {model.alias} isn't defined"
    return transport_description(model.provider, config)


def remote_when_mixed(models: Sequence[ModelInUse]) -> list[ModelInUse]:
    """The models on remote providers when `models` also include one on this machine, else
    none: then some of what the session sees leaves the machine and some doesn't."""
    defined = [m for m in models if m.provider is not None]
    remote = [m for m in defined if m.provider is not None and not m.provider.is_loopback]
    return remote if remote and len(remote) < len(defined) else []
