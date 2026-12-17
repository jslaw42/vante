"""Specialist definitions: Markdown files with TOML front matter (ADR-0024).

A specialist definition is one file, ``specialists/<name>.md``: TOML front matter between
``+++`` lines, followed by the specialist's prompt as the Markdown body::

    +++
    name = "infra-mapper"
    description = "Maps a domain's DNS records and subdomains"
    accepts = ["domain"]
    adapters = ["dns", "subfinder"]
    # model = "anthropic:…"   optional, overrides the specialist role's model
    # max_steps = 20          optional, the agent's step limit (default 20)
    +++
    You map infrastructure…

The front matter is validated by a strict Pydantic model: unknown keys, unknown entity types
(ADR-0017), unknown adapters and ``accepts`` entries no allowlisted adapter takes are errors
that name the file and the offending key or type.
"""

import tomllib
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, Strict, ValidationError, field_validator
from pydantic_core import ErrorDetails, PydanticCustomError

from vante.adapters.registry import ContainerAdapter, RegisteredAdapter, Registry
from vante.config import ModelId, SpecialistName
from vante.schema import EntityType

DEFAULT_MAX_STEPS = 20
"""Default step limit for a specialist run when its definition omits ``max_steps``."""

_DELIMITER = "+++"

# Enums are matched by value, which strict mode would refuse for a plain string.
_EntityTypes = Annotated[list[Annotated[EntityType, Strict(False)]], Field(min_length=1)]


class SpecialistError(Exception):
    """A specialist definition file is malformed, missing a key, or fails validation."""


class UnknownSpecialistError(LookupError):
    """No specialist has the name that was asked for."""


class _FrontMatter(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    name: SpecialistName
    description: str
    accepts: _EntityTypes
    adapters: Annotated[list[str], Field(min_length=1)]
    model: ModelId | None = None
    max_steps: Annotated[int, Field(gt=0)] = DEFAULT_MAX_STEPS

    @field_validator("description")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise PydanticCustomError("blank_description", "must not be blank")
        return stripped


@dataclass(frozen=True, kw_only=True)
class Specialist:
    """A validated specialist definition: its metadata, allowlist and prompt."""

    name: str
    description: str
    accepts: frozenset[EntityType]
    adapters: tuple[str, ...]
    model: str | None = None
    max_steps: int = DEFAULT_MAX_STEPS
    prompt: str


def bundled_specialists_dir() -> Path:
    """Where the built-in specialist definitions ship as package data (`vante/specialists/`)."""
    return Path(__file__).resolve().parent


def read_specialist_file(path: Path, registry: Registry) -> Specialist:
    """Read and validate one specialist definition at `path` against `registry`.

    Raises `SpecialistError` naming `path` and every invalid key, adapter or entity type.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError as error:
        raise SpecialistError(f"{path}:\n  - not valid UTF-8: {error}") from None

    toml_block, body = _split_front_matter(path, text)
    try:
        data = tomllib.loads(toml_block)
    except tomllib.TOMLDecodeError as error:
        raise SpecialistError(f"{path}:\n  - not valid TOML: {error}") from None

    try:
        front = _FrontMatter.model_validate(data)
    except ValidationError as error:
        lines = "\n".join(f"  - {_describe(e)}" for e in error.errors())
        raise SpecialistError(f"{path}:\n{lines}") from None

    problems = _validate_against_registry(front, registry)
    prompt = body.strip()
    if not prompt:
        problems.append("prompt: must not be empty")
    if problems:
        lines = "\n".join(f"  - {problem}" for problem in problems)
        raise SpecialistError(f"{path}:\n{lines}")

    return Specialist(
        name=front.name,
        description=front.description,
        accepts=frozenset(front.accepts),
        adapters=tuple(dict.fromkeys(front.adapters)),
        model=front.model,
        max_steps=front.max_steps,
        prompt=prompt,
    )


def load_specialists(specialists_dir: Path, registry: Registry) -> Mapping[str, Specialist]:
    """Load every ``<name>.md`` specialist definition in `specialists_dir`, keyed by name.

    Each file's stem must match its ``name`` field so files and names can't drift apart.
    """
    specialists: dict[str, Specialist] = {}
    for path in sorted(specialists_dir.glob("*.md")):
        specialist = read_specialist_file(path, registry)
        if specialist.name != path.stem:
            raise SpecialistError(
                f"{path}:\n  - name: {specialist.name!r} does not match filename {path.stem!r}"
            )
        specialists[specialist.name] = specialist
    return specialists


def bundled_specialists(registry: Registry) -> Mapping[str, Specialist]:
    """The built-in specialists this vante release ships, validated against `registry`."""
    return load_specialists(bundled_specialists_dir(), registry)


def adapter_accepts(adapter: RegisteredAdapter) -> Collection[EntityType]:
    """The entity types `adapter` takes, even when a container adapter isn't pinned yet."""
    if isinstance(adapter, ContainerAdapter):
        return adapter.manifest_file.accepts
    return adapter.manifest.accepts


def _split_front_matter(path: Path, text: str) -> tuple[str, str]:
    lines = text.splitlines()
    if not lines or lines[0] != _DELIMITER:
        raise SpecialistError(
            f"{path}:\n  - missing TOML front matter delimited by {_DELIMITER} lines"
        )
    try:
        closing = lines.index(_DELIMITER, 1)
    except ValueError:
        raise SpecialistError(
            f"{path}:\n  - unclosed TOML front matter; expected a closing {_DELIMITER} line"
        ) from None
    return "\n".join(lines[1:closing]), "\n".join(lines[closing + 1 :])


def _validate_against_registry(front: _FrontMatter, registry: Registry) -> list[str]:
    known = ", ".join(sorted(registry.adapters))
    unknown = [
        f"adapters[{index}]: unknown adapter {name!r}; known adapters: {known}"
        for index, name in enumerate(front.adapters)
        if name not in registry.adapters
    ]
    if unknown:
        return unknown
    covered: set[EntityType] = set()
    for name in front.adapters:
        covered.update(adapter_accepts(registry.adapters[name]))
    allowlist = ", ".join(dict.fromkeys(front.adapters))
    return [
        f"accepts[{index}]: entity type {entity_type.value!r} is not accepted by any "
        f"allowlisted adapter ({allowlist})"
        for index, entity_type in enumerate(front.accepts)
        if entity_type not in covered
    ]


def _describe(error: ErrorDetails) -> str:
    key = _key(error["loc"])
    match error["type"]:
        case "extra_forbidden":
            return f"{key}: unknown key"
        case "missing":
            return f"{key}: missing key"
        case "enum":
            expected = _ctx(error).get("expected", "")
            return f"{key}: {error['input']!r} isn't one of {expected}"
        case _:
            return f"{key}: {error['msg']}"


def _ctx(error: ErrorDetails) -> dict[str, Any]:
    return dict(error.get("ctx") or {})


def _key(loc: tuple[int | str, ...]) -> str:
    key = ""
    for part in loc:
        key += f"[{part}]" if isinstance(part, int) else f".{part}" if key else part
    return key
