"""Deriving what a config layer may hold from the marks on the settings."""

from typing import Annotated

import pytest
from pydantic import Field, ValidationError, field_validator

from vante.config._base import Section
from vante.config._layers import TRUSTED, CompleteOnceMerged, Layer, SetBy, layer_model

EVERY = SetBy(frozenset(Layer))


class Marked(Section):
    open: int = 0
    guarded: Annotated[int, SetBy(TRUSTED)] = 0


class Validated(Section):
    name: str = ""

    @field_validator("name")
    @classmethod
    def _refuse_blank(cls, name: str) -> str:
        if not name.strip():
            raise ValueError("must not be blank")
        return name


class MarkedAndValidated(Validated):
    guarded: Annotated[int, SetBy(TRUSTED)] = 0


def test_a_setting_without_a_mark_cant_be_set_by_any_layer() -> None:
    class Settings(Section):
        unmarked: int = 0

    for layer in Layer:
        with pytest.raises(ValidationError, match="unmarked"):
            layer_model(Settings, layer).model_validate({"unmarked": 1})


def test_a_mark_inside_a_table_of_named_entries_counts() -> None:
    class Settings(Section):
        entries: Annotated[dict[str, Marked], EVERY] = Field(default={})

    data = {"entries": {"a": {"open": 1, "guarded": 1}}}

    layer_model(Settings, Layer.GLOBAL).model_validate(data)
    with pytest.raises(ValidationError, match=r"entries\.a\.guarded"):
        layer_model(Settings, Layer.PROJECT).model_validate(data)


def test_a_mark_where_it_would_be_ignored_is_refused() -> None:
    class Settings(Section):
        entries: Annotated[tuple[Marked, ...], EVERY] = ()

    with pytest.raises(TypeError, match="can't derive"):
        layer_model(Settings, Layer.PROJECT)


def test_a_section_that_would_lose_its_validators_is_refused() -> None:
    class Rebuilt(Section):
        section: Annotated[MarkedAndValidated, EVERY] = MarkedAndValidated()

    class Partial(Section):
        entries: Annotated[dict[str, Validated], EVERY, CompleteOnceMerged()] = Field(default={})

    for settings in (Rebuilt, Partial):
        with pytest.raises(TypeError, match="annotate its types instead"):
            layer_model(settings, Layer.PROJECT)
