"""Settings sections of the config model that depend on nothing else in `vante.config`.

Import them from `vante.config`, which builds every layer from them.
"""

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, PositiveInt


class _Section(BaseModel):
    # `vante.config` has its own: ruff only knows a Pydantic model whose base is in the same file.
    model_config = ConfigDict(extra="forbid", frozen=True)


class CompaniesHouseSettings(_Section):
    """How many UK companies to look up per organization name, and officers per person's."""

    max_matches: int = Field(default=5, ge=1, le=100)
    """How many of the search's top matches it reads profiles and officers for; the API
    returns at most 100 per search page."""
    max_people: int = Field(default=10, ge=1, le=100)
    """How many of the officer search's top matches it reads appointments for."""


class GleifSettings(_Section):
    """What the gleif adapter keeps of a search for an Organization's name."""

    max_matches: Annotated[PositiveInt, Field(le=20)] = 5
    """How many of the best-matching LEI records it keeps, at most 20 to bound a run."""


class RechercheEntreprisesSettings(_Section):
    """How many French companies to keep per organization name, and officers per person's."""

    max_matches: int = Field(default=5, ge=1, le=25)
    """How many of the search's top matches it records; the API returns at most 25 a page."""
    max_people: int = Field(default=10, ge=1, le=25)
    """How many officers with a person's name it records, and how many companies it reads for
    each split of the name; the API returns at most 25 a page."""
