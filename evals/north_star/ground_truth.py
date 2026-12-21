"""The test persona's ground truth, and how vante's entities are matched against it.

The ground truth is a TOML file kept outside the repository; `evals/README.md` gives its
format. It names the seeds, the entities and the relations a run should find. Each entity
is matched the way vante would merge it: a hard identifier by its normalized key, a
Person or Organization by a registry identifier or, failing one, by name (ADR-0035).
"""

import tomllib
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Self

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from vante.schema import EntityType, RelationType
from vante.schema.entities import (
    HARD_IDENTIFIER_TYPES,
    InvalidIdentifierError,
    normalize_registry_identifier,
    normalized_key,
)
from vante.schema.relations import is_allowed_relation

_REGISTRY_TYPES = frozenset({EntityType.PERSON, EntityType.ORGANIZATION})


class GroundTruthError(Exception):
    """The ground truth file can't be read or doesn't follow the format."""


def name_key(value: str) -> str:
    """How a soft entity's name is compared: case-folded, with whitespace collapsed."""
    return " ".join(value.casefold().split())


def entity_key(entity_type: EntityType, value: str) -> str | None:
    """The key a value of `entity_type` matches on, or `None` for an invalid hard identifier."""
    if entity_type not in HARD_IDENTIFIER_TYPES:
        return name_key(value)
    try:
        return normalized_key(entity_type, value)
    except InvalidIdentifierError:
        return None


def _scheme(identifier: str) -> str:
    return identifier.partition(":")[0]


@dataclass(frozen=True, slots=True)
class TruthEntity:
    """One entity of the ground truth."""

    type: EntityType
    value: str
    aliases: tuple[str, ...] = ()
    """Other values that name the same entity, such as a registry's spelling of a name."""
    identifiers: frozenset[str] = frozenset()
    """Normalized registry identifiers, such as `lei:…` (Person and Organization only)."""
    required: bool = True
    """Whether a run should find it. An entity that isn't required is still true."""
    seed: bool = False
    """Whether the eval seeds it. Seeds are true but not scored."""
    keys: frozenset[str] = field(init=False, compare=False)

    def __post_init__(self) -> None:
        keys = {entity_key(self.type, v) for v in (self.value, *self.aliases)}
        object.__setattr__(self, "keys", frozenset(k for k in keys if k is not None))

    @property
    def ref(self) -> str:
        """`type:value`, as the ground truth and seeds write it."""
        return f"{self.type.value}:{self.value}"

    def matches(self, entity_type: EntityType, value: str, identifiers: Collection[str]) -> bool:
        """Whether an entity of `entity_type` with `value` and `identifiers` is this one.

        A shared registry identifier matches. A different identifier in a scheme both have
        rules a match out, whatever the name says. Otherwise the value decides.
        """
        if entity_type is not self.type:
            return False
        if self.identifiers and identifiers:
            if self.identifiers.intersection(identifiers):
                return True
            ours = {_scheme(i) for i in self.identifiers}
            if ours.intersection(_scheme(i) for i in identifiers):
                return False
        key = entity_key(entity_type, value)
        return key is not None and key in self.keys


@dataclass(frozen=True, slots=True)
class TruthRelation:
    """One relation of the ground truth, between two of its entities."""

    source: TruthEntity
    type: RelationType
    target: TruthEntity
    required: bool = True

    @property
    def ref(self) -> str:
        return f"{self.source.ref} {self.type.value} {self.target.ref}"


@dataclass(frozen=True, slots=True)
class GroundTruth:
    """The test persona's seeds, entities and relations."""

    entities: tuple[TruthEntity, ...]
    """Every entity, seeds first."""
    relations: tuple[TruthRelation, ...] = ()
    purpose: str = ""

    @property
    def seeds(self) -> tuple[TruthEntity, ...]:
        return tuple(e for e in self.entities if e.seed)

    @property
    def scored_entities(self) -> tuple[TruthEntity, ...]:
        """The entities a run is scored on: every one but the seeds."""
        return tuple(e for e in self.entities if not e.seed)

    def match(
        self, entity_type: EntityType, value: str, identifiers: Collection[str] = ()
    ) -> tuple[TruthEntity, ...]:
        """The ground-truth entities an entity with these properties is; more than one means
        it conflates them."""
        return tuple(e for e in self.entities if e.matches(entity_type, value, identifiers))

    def relation(
        self, relation_type: RelationType, source: TruthEntity, target: TruthEntity
    ) -> TruthRelation | None:
        """The ground-truth relation `source -[relation_type]-> target`, if it is one."""
        for relation in self.relations:
            if (relation.type, relation.source, relation.target) == (relation_type, source, target):
                return relation
        return None


class _Entity(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    type: EntityType
    value: Annotated[str, Field(min_length=1)]
    aliases: tuple[Annotated[str, Field(min_length=1)], ...] = ()
    identifiers: tuple[str, ...] = ()
    required: bool = True

    @model_validator(mode="after")
    def _check(self) -> Self:
        for value in (self.value, *self.aliases):
            if entity_key(self.type, value) is None:
                raise ValueError(f"{value!r} is not a valid {self.type.value}")
        if self.identifiers and self.type not in _REGISTRY_TYPES:
            raise ValueError("only a person or an organization has registry identifiers")
        for identifier in self.identifiers:
            normalize_registry_identifier(identifier)
        return self


class _Relation(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    source: str
    type: RelationType
    target: str
    required: bool = True


class _File(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    purpose: str = ""
    seeds: Annotated[tuple[str, ...], Field(min_length=1)]
    entities: tuple[_Entity, ...] = ()
    relations: tuple[_Relation, ...] = ()


def load_ground_truth(path: Path) -> GroundTruth:
    """Read and check the ground truth at `path`. Raises `GroundTruthError`."""
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise GroundTruthError(f"can't read the ground truth {path}: {error}") from None
    try:
        parsed = _File.model_validate(data)
    except ValidationError as error:
        problems = "; ".join(
            f"{'.'.join(map(str, e['loc'])) or 'file'}: {e['msg']}" for e in error.errors()
        )
        raise GroundTruthError(f"the ground truth {path} is invalid: {problems}") from None
    return _ground_truth(parsed)


def _ground_truth(parsed: _File) -> GroundTruth:
    listed = [
        TruthEntity(
            type=e.type,
            value=e.value,
            aliases=e.aliases,
            identifiers=frozenset(normalize_registry_identifier(i) for i in e.identifiers),
            required=e.required,
        )
        for e in parsed.entities
    ]
    _check_unique(listed)
    seeds = [_seed(text) for text in parsed.seeds]
    entities: list[TruthEntity] = []
    for seed in seeds:
        known = _find(listed, seed.type, seed.value)
        entities.append(seed if known is None else _as_seed(known))
    entities += [e for e in listed if _find(entities, e.type, e.value) is None]
    _check_unique(entities)
    truth = GroundTruth(entities=tuple(entities), purpose=parsed.purpose)
    relations = [_relation(truth, r) for r in parsed.relations]
    if len({(r.source, r.type, r.target) for r in relations}) != len(relations):
        raise GroundTruthError("the ground truth lists a relation twice")
    return GroundTruth(entities=truth.entities, relations=tuple(relations), purpose=parsed.purpose)


def _seed(text: str) -> TruthEntity:
    type_name, colon, value = text.partition(":")
    try:
        entity_type = EntityType(type_name.strip().lower())
    except ValueError:
        entity_type = None
    if not colon or entity_type is None or entity_key(entity_type, value.strip()) is None:
        raise GroundTruthError(f"seed {text!r} isn't a valid type:value, e.g. email:a@b.example")
    return TruthEntity(type=entity_type, value=value.strip(), seed=True)


def _as_seed(entity: TruthEntity) -> TruthEntity:
    return TruthEntity(
        type=entity.type,
        value=entity.value,
        aliases=entity.aliases,
        identifiers=entity.identifiers,
        required=entity.required,
        seed=True,
    )


def _find(
    entities: Iterable[TruthEntity], entity_type: EntityType, value: str
) -> TruthEntity | None:
    key = entity_key(entity_type, value)
    return next((e for e in entities if e.type is entity_type and key in e.keys), None)


def _check_unique(entities: Sequence[TruthEntity]) -> None:
    for index, entity in enumerate(entities):
        for other in entities[index + 1 :]:
            if other.type is entity.type and entity.keys & other.keys:
                raise GroundTruthError(f"{entity.ref} and {other.ref} name the same entity")


def _relation(truth: GroundTruth, relation: _Relation) -> TruthRelation:
    source, target = (_endpoint(truth, ref) for ref in (relation.source, relation.target))
    if relation.type is RelationType.SAME_AS:
        raise GroundTruthError(
            f"{source.ref} same_as {target.ref}: list one entity with aliases or identifiers"
        )
    if not is_allowed_relation(relation.type, source.type, target.type):
        raise GroundTruthError(
            f"{source.ref} {relation.type.value} {target.ref}: vante doesn't allow "
            f"{relation.type.value} from a {source.type.value} to a {target.type.value}"
        )
    return TruthRelation(
        source=source, type=relation.type, target=target, required=relation.required
    )


def _endpoint(truth: GroundTruth, ref: str) -> TruthEntity:
    type_name, _, value = ref.partition(":")
    try:
        entity_type = EntityType(type_name.strip().lower())
    except ValueError:
        raise GroundTruthError(f"relation endpoint {ref!r} has no entity type") from None
    found = _find(truth.entities, entity_type, value.strip())
    if found is None:
        raise GroundTruthError(f"relation endpoint {ref!r} is neither a seed nor an entity")
    return found
