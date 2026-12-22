"""The config layers, and what each may set.

A setting is declared once, in the effective config, and marked with the layers that may set it.
`layer_model` derives from that the model that checks one layer.
"""

from collections.abc import Iterator
from dataclasses import dataclass
from enum import StrEnum
from types import GenericAlias
from typing import Annotated, Any, get_args, get_origin

from pydantic import AfterValidator, BaseModel, create_model
from pydantic.fields import FieldInfo

from vante.config._base import Section


class Layer(StrEnum):
    """A config source, spelled as errors name it."""

    GLOBAL = "global"
    PROJECT = "project"
    INVESTIGATION = "investigation"
    ENVIRONMENT = "environment"
    COMMAND_LINE = "command line"


FILE_LAYERS = (Layer.GLOBAL, Layer.PROJECT, Layer.INVESTIGATION)
"""The layers that are config files."""

TRUSTED = frozenset({Layer.GLOBAL, Layer.ENVIRONMENT})
"""The analyst's own settings for every project: the only layers that may hold secrets
(ADR-0014)."""

UNTRUSTED = frozenset(Layer) - TRUSTED


@dataclass(frozen=True)
class SetBy:
    """Marks a setting with the layers that may set it.

    A field of `Config` without this mark can't be set by any layer. In a section, a field
    without it can be set by every layer that may set the section.
    """

    layers: frozenset[Layer]


@dataclass(frozen=True)
class CheckedIn:
    """Marks a setting with a check that only some layers make."""

    layers: frozenset[Layer]
    check: AfterValidator


@dataclass(frozen=True)
class CompleteOnceMerged:
    """Marks a table of named sections that several layers may complete together.

    A layer may leave out any field, and the section's model validators run only on the merged
    config. So the environment can add a key to a provider the global config defines.
    """


_MARKS = (SetBy, CheckedIn, CompleteOnceMerged)


def layer_model(config: type[Section], layer: Layer) -> type[Section]:
    """The model of what `layer` may hold. It only checks: its values are never used."""
    return _derive(config, layer, unmarked=False)


def _derive(section: type[Section], layer: Layer, *, unmarked: bool) -> type[Section]:
    """`section` with the fields `layer` may set; `unmarked` says whether that includes
    fields without `SetBy`."""
    decorators = section.__pydantic_decorators__
    if decorators.field_validators or decorators.model_validators:
        # The derived model wouldn't have them, so the layer would accept what they refuse.
        raise TypeError(f"{section.__name__} has marked fields, so annotate its types instead")
    fields: dict[str, Any] = {
        name: (_layer_type(info, layer), None)
        for name, info in section.model_fields.items()
        if _may_set(info, layer, unmarked=unmarked)
    }
    # The section's own name, because errors about a value that isn't a table quote it.
    return create_model(section.__name__, __base__=Section, **fields)


def _may_set(info: FieldInfo, layer: Layer, *, unmarked: bool) -> bool:
    marks = [mark for mark in info.metadata if isinstance(mark, SetBy)]
    return all(layer in mark.layers for mark in marks) if marks else unmarked


def _layer_type(info: FieldInfo, layer: Layer) -> Any:
    """The type `layer` checks the field `info` as."""
    result = _in_layer(info.annotation, layer)
    for mark in info.metadata:
        if isinstance(mark, CompleteOnceMerged):
            name, entry = get_args(result)
            result = _table_type(name, _partial(entry))
        elif isinstance(mark, CheckedIn):
            if layer in mark.layers:
                result = Annotated[result, mark.check]
        elif not isinstance(mark, SetBy):
            result = Annotated[result, mark]
    return result


def _in_layer(annotation: Any, layer: Layer) -> Any:
    if not any(_is_marked(section) for section in _sections_in(annotation)):
        return annotation
    if get_origin(annotation) is dict:
        name, entry = get_args(annotation)
        return _table_type(name, _in_layer(entry, layer))
    if isinstance(annotation, type) and issubclass(annotation, Section):
        return _derive(annotation, layer, unmarked=True)
    raise TypeError(f"can't derive what a layer may hold from {annotation}")


def _table_type(name: Any, entry: Any) -> Any:
    """``dict[name, entry]``, for types known only at run time."""
    return GenericAlias(dict, (name, entry))


def _partial(section: type[Section]) -> type[Section]:
    """`section` with every field optional and without its model validators."""
    if section.__pydantic_decorators__.field_validators:
        raise TypeError(f"{section.__name__} is partial in a layer, so annotate its types instead")
    fields: dict[str, Any] = {}
    for name, info in section.model_fields.items():
        annotation: Any = info.annotation
        for mark in info.metadata:
            annotation = Annotated[annotation, mark]
        fields[name] = (annotation | None, None)
    return create_model(section.__name__, __base__=Section, **fields)


def _is_marked(section: type[Section]) -> bool:
    return any(isinstance(m, _MARKS) for f in section.model_fields.values() for m in f.metadata)


def _sections_in(annotation: Any) -> Iterator[type[Section]]:
    """The sections in `annotation`, nested ones included."""
    if isinstance(annotation, type) and issubclass(annotation, Section):
        yield annotation
        for info in annotation.model_fields.values():
            yield from _sections_in(info.annotation)
    for argument in get_args(annotation):
        yield from _sections_in(argument)


_NOT_A_SETTING = object()


def annotation_at(model: type[BaseModel], loc: tuple[int | str, ...]) -> object:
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


def is_setting(model: type[BaseModel], loc: tuple[int | str, ...]) -> bool:
    return annotation_at(model, loc) is not _NOT_A_SETTING
