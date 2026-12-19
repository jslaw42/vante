"""What the analyst sees of the configured LLM providers, offline (ADR-0028).

`vante providers list` and `vante doctor` describe each provider the same way: its endpoint,
where its key comes from (never the key), how its requests travel and which roles use it.
Nothing here sends a request or imports LangChain (ADR-0005).
"""

import contextlib
from collections.abc import Mapping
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
