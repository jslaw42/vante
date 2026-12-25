"""The LLM configuration: its egress, models, providers and keys, and what a probe found."""

import os
from collections.abc import Mapping
from pathlib import Path

from vante.approvals import ApprovalError, Clearance, ProviderGate, trusted_providers
from vante.config import Config, ModelRole, define_provider_advice, lead_model_advice
from vante.doctor._checks import Check, Status
from vante.doctor._egress import Profile
from vante.doctor._surroundings import EffectiveConfig
from vante.egress import EgressError, resolve_llm_egress
from vante.keys import (
    IgnoredVariable,
    configured_providers,
    ignored_variables_in,
    provider_key_advice,
    provider_key_source,
)
from vante.llm_transport import ProbeResult, ProbeStatus, probe_provider
from vante.providers import transport_description
from vante.tools import SettingSource


def llm_checks(
    effective: EffectiveConfig,
    profiles: Mapping[str, Profile] | None,
    env: Mapping[str, str] | None,
) -> tuple[Check, ...]:
    """The LLM configuration, offline. `profiles` is what the egress checks found, or `None`
    when no LLM request takes ``llm.egress``."""
    config = effective.config
    return (
        _llm_egress_unused(config) if profiles is None else _llm_egress(config, profiles),
        *_model_checks(config, effective.source),
        *(provider_check(alias, config, env) for alias in configured_providers(config)),
        *ignored_variables(env),
    )


def connection_checks(config: Config, project: Path | None) -> tuple[Check, ...]:
    """Probe each defined provider the roles use (ADR-0028)."""
    return tuple(
        _connection_check(alias, config, project)
        for alias in configured_providers(config)
        if alias in config.providers
    )


def llm_egress_used(config: Config) -> bool:
    """Whether LLM requests may take ``llm.egress``: unless every provider the roles use is
    defined and on the loopback, which is reached directly (ADR-0028)."""
    used = [config.providers.get(alias) for alias in configured_providers(config)]
    return not used or any(provider is None or not provider.is_loopback for provider in used)


def _llm_egress_unused(config: Config) -> Check:
    return Check(
        name="egress",
        status=Status.SKIPPED,
        detail=f"{config.llm.egress}: not used; every provider in use is on this machine and is "
        "reached directly",
    )


def _llm_egress(config: Config, profiles: Mapping[str, Profile]) -> Check:
    """Whether the configured LLM egress profile can be used from the host."""
    try:
        route = resolve_llm_egress(config)
    except EgressError as error:
        return Check(name="egress", status=Status.FAILED, detail=str(error))
    profile = profiles[route.profile]
    if profile.host_error is not None:
        return Check(
            name="egress", status=Status.FAILED, detail=f"{profile.name}: {profile.host_error}"
        )
    if profile.shown is None:
        return Check(name="egress", status=Status.OK, detail=f"{profile.name}: no proxy")
    return Check(
        name="egress",
        status=Status.OK,
        detail=f"{profile.name}: {profile.shown} is reachable from the host",
    )


def ignored_variables(env: Mapping[str, str] | None = None) -> tuple[Check, ...]:
    """A warning for each OpenAI SDK or LangChain variable that is set, since vante ignores it."""
    replacements = {
        IgnoredVariable.KEY: "a provider's key comes only from VANTE_PROVIDERS__<NAME>__API_KEY, "
        "the global config or the OS keychain",
        IgnoredVariable.ENDPOINT: "LLM calls go only to each provider's base_url",
        IgnoredVariable.PROXY: "LLM calls to a remote provider go out through the egress "
        "profile llm.egress names in the global config",
        IgnoredVariable.ROUTING: "vante sends no organization, project or extra headers",
    }
    ignored = ignored_variables_in(os.environ if env is None else env)
    return tuple(
        Check(
            name=variable,
            status=Status.WARNING,
            detail=f"is set, but vante ignores it: {replacements[kind]}",
        )
        for variable, kind in ignored.items()
    )


def _model_checks(config: Config, source: SettingSource | None) -> tuple[Check, ...]:
    """The effective model of each role and the config layer that sets it, offline.

    A missing ``lead`` is a warning, not a failure: commands that run no LLM work without one,
    and only sessions need it. `source` names the layer that sets a key, if given.
    """
    lead = config.models.lead
    if lead is None:
        detail = "no lead model is configured, so sessions can't start; " + lead_model_advice()
        return (Check(name="models.lead", status=Status.WARNING, detail=detail),)
    checks = []
    for role in ModelRole:
        explicit = config.models.explicit(role)
        if explicit is None:
            detail = f"{lead}, the lead model"
        else:
            layer = None if source is None else source(f"models.{role.value}")
            detail = explicit if layer is None else f"{explicit}, from {layer}"
        checks.append(Check(name=f"models.{role.value}", status=Status.OK, detail=detail))
    return tuple(checks)


_PROBE_STATUSES = {
    ProbeStatus.CONNECTED: Status.OK,
    ProbeStatus.INCONCLUSIVE: Status.WARNING,
    ProbeStatus.AUTH_REJECTED: Status.FAILED,
    ProbeStatus.UNREACHABLE: Status.FAILED,
    ProbeStatus.REFUSED: Status.FAILED,
}


def _connection_check(alias: str, config: Config, project: Path | None) -> Check:
    """Probe `alias` only when it may receive requests: a trusted provider, or one approved
    for `project`. Doctor never asks, so it reports any other provider instead of probing it
    (ADR-0028)."""
    endpoint = config.providers[alias].base_url
    trusted = trusted_providers(config)
    try:
        cleared = (alias, endpoint) in trusted or (
            project is not None
            and ProviderGate(project, trusted=trusted).clearance(alias, endpoint)
            is Clearance.APPROVED
        )
    except ApprovalError as error:
        return Check(name=alias, status=Status.WARNING, detail=f"not probed: {error}")
    if not cleared:
        return Check(
            name=alias,
            status=Status.WARNING,
            detail="not probed: needs approval for this project; run `vante providers approve "
            f"{alias}` first",
        )
    return probe_check(alias, probe_provider(alias, config))


def probe_check(alias: str, result: ProbeResult) -> Check:
    """What probing `alias` found, without claiming more than HTTP connectivity."""
    detail = result.detail
    if result.status is ProbeStatus.CONNECTED:
        detail += (
            ": the endpoint is reachable over HTTP; that doesn't show that a model is available "
            "or supports tool calling"
        )
    return Check(name=alias, status=_PROBE_STATUSES[result.status], detail=detail)


def provider_check(alias: str, config: Config, env: Mapping[str, str] | None = None) -> Check:
    """Whether provider `alias` is defined and has the key it needs, its endpoint and how its
    requests travel, offline; never the key.

    A missing key is a warning, not a failure: adapters and the ``dev`` commands run without
    one, and only sessions need it.
    """
    provider = config.providers.get(alias)
    if provider is None:
        return Check(
            name=alias,
            status=Status.WARNING,
            detail=f"no provider is named {alias}, so sessions can't start; "
            + define_provider_advice(alias),
        )
    auth = "without authentication"
    if provider.auth:
        source = provider_key_source(alias, config, env=env)
        if source is None:
            return Check(
                name=alias,
                status=Status.WARNING,
                detail="no key is configured, so sessions can't start; "
                + provider_key_advice(alias),
            )
        auth = f"key from {source}"
    streaming = "" if provider.streaming else "; streaming off"
    detail = f"{provider.base_url}, {transport_description(provider, config)}; {auth}{streaming}"
    return Check(name=alias, status=Status.OK, detail=detail)
