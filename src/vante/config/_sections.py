"""The effective config: every setting, declared once with the layers that may set it.

To add a section, define its class (an adapter's own goes into `_adapters.py`) and add a field to
`Config`, marked with `SetBy`. To add a setting to a section, add a field to its class. Either way,
list the setting in `tests/test_config_layers.py`.

An empty table is ``Field(default={})`` rather than a bare ``{}``, because ruff doesn't see that
`Section` is a Pydantic model.
"""

from enum import StrEnum
from typing import Annotated

from pydantic import AfterValidator, BeforeValidator, Field, PositiveInt, SecretStr, StrictBool

from vante.config._adapters import (
    CompaniesHouseSettings,
    CrtshSettings,
    DnsSettings,
    FetchPageSettings,
    GleifSettings,
    MaigretSettings,
    RechercheEntreprisesSettings,
    SearchSettings,
    WebSearchSettings,
)
from vante.config._base import Section, parse_json_list
from vante.config._containers import AdapterSettings, ContainerSettings
from vante.config._egress import DIRECT, EgressSettings
from vante.config._layers import TRUSTED, CompleteOnceMerged, Layer, SetBy, layer_model
from vante.config._models import ModelsSettings, ThinkingSettings
from vante.config._providers import (
    ProviderAlias,
    ProviderSettings,
    non_empty_secret,
)


class TracingSettings(Section):
    """Off-host tracing, which is off unless vante's own config turns it on (ADR-0010)."""

    langsmith: bool = False


KeyName = Annotated[str, Field(pattern=r"^[a-z][a-z0-9]*(?:_[a-z0-9]+)*$")]
"""An adapter key's name, as manifests list it in `required_keys`. Words are joined by single
underscores: `VANTE_KEYS__<NAME>` would read a double one as nesting."""

AdapterKeys = dict[KeyName, Annotated[SecretStr, AfterValidator(non_empty_secret)]]
"""The API keys adapters need, by name (`[keys] <name> = "…"`): global-only (ADR-0014)."""

SpecialistName = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9-]*$")]
"""How a specialist is named: a lowercase slug, matching `specialists/<name>.md` (ADR-0024)."""

SpecialistList = Annotated[tuple[SpecialistName, ...], BeforeValidator(parse_json_list)]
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


class BlackboardSettings(Section):
    """How far the blackboard proposes leads on its own (ADR-0023).

    Set in the project config or by ``VANTE_*`` variables only, never in the global or an
    investigation's config.
    """

    max_depth: Annotated[int, Field(ge=0)] = DEFAULT_MAX_DEPTH
    """The deepest lead the blackboard proposes; seeds are depth 0."""


DEFAULT_CONCURRENCY_SPECIALISTS = 3
"""How many specialists the lead dispatcher runs at once by default (ADR-0022)."""

DEFAULT_CONCURRENCY_CONTAINERS = 4
"""How many adapter containers one adapter runner runs at once by default (ADR-0022)."""


class ConcurrencySettings(Section):
    """Concurrency caps for the lead dispatcher and container adapters (ADR-0022).

    Set in the project config or by ``VANTE_*`` variables only, never in the global or an
    investigation's config.
    """

    specialists: PositiveInt = DEFAULT_CONCURRENCY_SPECIALISTS
    """Maximum leads running at once."""
    containers: PositiveInt = DEFAULT_CONCURRENCY_CONTAINERS
    """Maximum adapter containers one adapter runner, such as a session's, runs at once."""


class LlmSettings(Section):
    """How vante reaches LLM providers: its own global-only egress profile (ADR-0025)."""

    egress: str = DIRECT
    """The egress profile LLM calls use: ``direct`` or a profile defined in the global config."""


_EVERY = SetBy(frozenset(Layer))
_TRUSTED = SetBy(TRUSTED)
_MACHINE = SetBy(TRUSTED | {Layer.COMMAND_LINE})
"""How this machine runs vante, which a project can't change."""
_COLLECTION = SetBy(TRUSTED | {Layer.PROJECT, Layer.COMMAND_LINE})
"""What adapters collect, which an investigation can't change."""
_PROJECT = SetBy(frozenset({Layer.PROJECT, Layer.ENVIRONMENT}))


class Config(Section):
    """The effective config: every layer merged and validated."""

    companies_house: Annotated[CompaniesHouseSettings, _COLLECTION] = CompaniesHouseSettings()
    search: Annotated[SearchSettings, _TRUSTED] = SearchSettings()
    crtsh: Annotated[CrtshSettings, _COLLECTION] = CrtshSettings()
    dns: Annotated[DnsSettings, _COLLECTION] = DnsSettings()
    gleif: Annotated[GleifSettings, _COLLECTION] = GleifSettings()
    recherche_entreprises: Annotated[RechercheEntreprisesSettings, _COLLECTION] = (
        RechercheEntreprisesSettings()
    )
    maigret: Annotated[MaigretSettings, _COLLECTION] = MaigretSettings()
    web_search: Annotated[WebSearchSettings, _COLLECTION] = WebSearchSettings()
    fetch_page: Annotated[FetchPageSettings, _COLLECTION] = FetchPageSettings()
    tracing: Annotated[TracingSettings, _MACHINE] = TracingSettings()
    container: Annotated[ContainerSettings, _MACHINE] = ContainerSettings()
    allow_active: Annotated[StrictBool, SetBy(frozenset({Layer.INVESTIGATION}))] = False
    """Whether the investigation scope includes active collection (ADR-0031). Only the
    investigation's own config can set it, so no default, policy or environment grants it."""
    adapters: Annotated[dict[str, AdapterSettings], _EVERY] = Field(default={})
    egress: Annotated[EgressSettings, _EVERY] = EgressSettings()
    llm: Annotated[LlmSettings, _TRUSTED] = LlmSettings()
    models: Annotated[ModelsSettings, _EVERY] = ModelsSettings()
    thinking: Annotated[ThinkingSettings, _EVERY] = ThinkingSettings()
    providers: Annotated[
        dict[ProviderAlias, ProviderSettings],
        _TRUSTED,
        CompleteOnceMerged(),
    ] = Field(default={})
    """The LLM providers by alias: global config and ``VANTE_*`` only (ADR-0014)."""
    keys: Annotated[AdapterKeys, _TRUSTED] = Field(default={}, repr=False)
    specialists: Annotated[
        SpecialistList | None,
        SetBy(frozenset({Layer.PROJECT, Layer.ENVIRONMENT, Layer.COMMAND_LINE})),
    ] = None
    auto_approve: Annotated[
        AutoApprovePolicy,
        SetBy(frozenset({Layer.PROJECT, Layer.INVESTIGATION, Layer.ENVIRONMENT})),
    ] = AutoApprovePolicy.OFF
    blackboard: Annotated[BlackboardSettings, _PROJECT] = BlackboardSettings()
    concurrency: Annotated[ConcurrencySettings, _PROJECT] = ConcurrencySettings()
    global_models: ModelsSettings = ModelsSettings()
    """The role models the global config and ``VANTE_*`` alone select, before any project,
    investigation or command-line override: their providers are the trusted ones (ADR-0028).
    `load_config` fills it from the same reads as everything else, so it is part of the
    snapshot."""


LAYER_MODELS = {layer: layer_model(Config, layer) for layer in Layer}
"""What each layer may hold. Secrets belong only in the `TRUSTED` layers (ADR-0014)."""
