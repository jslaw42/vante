"""The model and provider a role uses under a config."""

from dataclasses import dataclass

from vante.config._base import ConfigError
from vante.config._models import ModelRole, parse_model_reference
from vante.config._providers import ProviderSettings, define_provider_advice
from vante.config._sections import Config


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
