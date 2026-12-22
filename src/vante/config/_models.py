"""Which chat model each agent role uses, and how much it thinks (ADR-0025)."""

from enum import StrEnum
from typing import Annotated, Literal

from pydantic import AfterValidator

from vante.config._base import ConfigError, Section
from vante.config._providers import PROVIDER_ALIAS


class ModelRole(StrEnum):
    """The agent roles that select a model from ``[models]`` (ADR-0025)."""

    LEAD = "lead"
    SPECIALIST = "specialist"
    REPORT = "report"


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


def lead_model_advice(where: str = "the global config or VANTE_MODELS__LEAD") -> str:
    """How the analyst configures a lead model, wherever one is missing; `where` names the
    place to set it."""
    return f'run `vante setup`, or set [models] lead = "<provider>:<model>" in {where}'


class NoModelError(ConfigError):
    """No model is configured for a role that needs one."""


ThinkingLevel = Literal["off", "low", "medium", "high"]


class ThinkingSettings(Section):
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


class ModelsSettings(Section):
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
