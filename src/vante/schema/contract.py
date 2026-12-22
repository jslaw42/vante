"""Adapter contract records: the JSONL every adapter run returns (ADR-0002, ADR-0016).

An adapter writes one JSON object per line, discriminated by `kind`:

- `header`: the contract version and the adapter's name and version. It must
  be the first record; ingest rejects a stream that doesn't start with one.
- `entity`: an entity the adapter found, named by a batch-local `ref`.
- `relation`: a relation between two entities, each given as `{"ref": ...}`
  for an entity in the same output or `{"id": "e42"}` for an input entity.
  Ingest checks that the pair of entity types is allowed for the relation.
- `claim`: an entity or relation the adapter inferred rather than read from a
  structured source, such as an entity extracted from page text, with a
  confidence and a rationale. It becomes a fact only when the analyst confirms
  it (ADR-0003). `same_as` is valid only here.
- `outcome`: an input subject failed, remained rate limited, or has more matches at the
  source than the run returned.
- `artifact`: a raw capture the adapter wrote to the run's artifact directory,
  such as the tool's raw output, by its SHA-256 and relative path.

Adapters don't write the adapter run's evidence record: vante builds it at
ingest, because only vante knows the egress, the image digest and the command.

A container adapter reads its input from stdin as one `AdapterInput`: the
contract version, the input entities with their vante IDs, and the adapter's
non-secret settings (ADR-0020). It carries the same contract version as the
header, so a minor bump covers additions to the input as well as to the records.

`contract.schema.json` next to this module is generated from these models by
`python -m vante.schema`, so wrappers in any language can check their input
and output.
"""

import json
import re
from typing import Annotated, Any, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    PlainSerializer,
    PlainValidator,
    PrivateAttr,
    TypeAdapter,
    WithJsonSchema,
    field_validator,
    model_validator,
)
from pydantic.json_schema import JsonSchemaMode

from vante.schema.entities import (
    REGISTRY_IDENTIFIER_PATTERN,
    Entity,
    EntityType,
    normalize_registry_identifier,
)
from vante.schema.ids import IdKind, VanteId
from vante.schema.relations import RelationType

CONTRACT_VERSION = "1.3"
"""The contract version this vante writes and reads, as `MAJOR.MINOR`."""


def _require_kind(schema: dict[str, Any]) -> None:
    # `kind` has a default for Python callers, but on the wire it is required.
    if "kind" in schema.get("properties", {}):
        required = schema.setdefault("required", [])
        if "kind" not in required:
            required.insert(0, "kind")


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", json_schema_extra=_require_kind)


class AdapterInfo(_Model):
    """The adapter that produced a stream of contract records."""

    name: str = Field(pattern=r"^[a-z0-9][a-z0-9-]*$", description="The adapter's name.")
    version: str = Field(min_length=1, description="The adapter's version, e.g. its image tag.")


ContractVersion = Annotated[
    str,
    Field(
        pattern=r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$",
        description="An adapter contract version, as MAJOR.MINOR.",
    ),
]


class HeaderRecord(_Model):
    """The first record of every adapter run's output."""

    kind: Literal["header"] = "header"
    contract_version: ContractVersion = Field(
        description="The adapter contract version the records follow, as MAJOR.MINOR."
    )
    adapter: AdapterInfo


Ref = Annotated[
    str,
    Field(
        pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$",
        description="A batch-local name for an entity, unique within one adapter run's output.",
    ),
]


class _EntityRecordHead(_Model):
    kind: Literal["entity"] = "entity"
    ref: Ref


# _EntityRecordHead comes last among the bases so that its fields come first.
class EntityRecord(Entity, _EntityRecordHead):
    """An entity the adapter found.

    Relations and claims in the same output point to it by its `ref`. The
    `value` of a hard-identifier type must be valid for the type; vante
    computes the `normalized_key`, adapters don't send it.
    """

    identifiers: tuple[Annotated[str, Field(pattern=REGISTRY_IDENTIFIER_PATTERN)], ...] = Field(
        default=(), exclude_if=lambda ids: not ids
    )

    _normalized_identifiers: tuple[str, ...] = PrivateAttr(default=())

    @model_validator(mode="after")
    def _registry_ids(self) -> Self:
        if self.identifiers and self.type not in (EntityType.PERSON, EntityType.ORGANIZATION):
            raise ValueError("only a Person or Organization can carry registry identifiers")
        self._normalized_identifiers = tuple(
            dict.fromkeys(map(normalize_registry_identifier, self.identifiers))
        )
        return self

    @property
    def normalized_identifiers(self) -> tuple[str, ...]:
        """Registry keys for matching. Preserve the originals for redaction."""
        return self._normalized_identifiers


def _parse_entity_id(value: object) -> VanteId:
    if isinstance(value, VanteId):
        vante_id = value
    elif isinstance(value, str):
        vante_id = VanteId.parse(value)
    else:
        raise ValueError(f"an entity ID is a string such as 'e42', got {value!r}")
    if vante_id.kind is not IdKind.ENTITY:
        raise ValueError(f"not an entity ID: {value!r}")
    return vante_id


EntityId = Annotated[
    VanteId,
    PlainValidator(_parse_entity_id),
    PlainSerializer(str, return_type=str),
    WithJsonSchema(
        {
            "type": "string",
            "pattern": "^e[1-9][0-9]*$",
            "description": "The vante ID of an input entity, e.g. e42.",
        }
    ),
]


SubjectStatus = Literal["failed", "rate_limited", "incomplete"]
"""Why an input subject's results aren't complete: it failed, its source stayed rate limited, or
everything went well but the source has more matches than the adapter keeps."""


class SubjectOutcomeRecord(_Model):
    """One input subject whose results aren't complete. Other subjects may succeed.

    `total` is how many matches the source reports for the subject when that is more than the
    run read. It goes with any status, because a search can be cut short and fail as well.
    `incomplete` requires it.
    """

    kind: Literal["outcome"] = "outcome"
    subject: EntityId
    status: SubjectStatus
    total: int | None = Field(
        default=None,
        ge=1,
        exclude_if=lambda total: total is None,
        description="How many matches the source has, when the run read fewer.",
    )

    @model_validator(mode="after")
    def _incomplete_has_a_total(self) -> Self:
        if self.status == "incomplete" and self.total is None:
            raise ValueError("an incomplete outcome needs the source's total")
        return self


class RefEndpoint(_Model):
    """A relation endpoint that is an entity record in the same output."""

    ref: Ref


class IdEndpoint(_Model):
    """A relation endpoint that is an input entity, by its vante ID."""

    id: EntityId


Endpoint = RefEndpoint | IdEndpoint


class AdapterInputEntity(_Model):
    """An input entity of an adapter run, as the adapter receives it."""

    id: EntityId
    type: EntityType
    value: str = Field(min_length=1, description="The entity's value as stored, e.g. example.com.")


class AdapterInput(_Model):
    """What a container adapter reads on stdin: the run's input entities and its settings.

    Records point to an input entity as `{"id": ...}`. `settings` holds the
    adapter's non-secret settings; secrets never travel on stdin (ADR-0020).
    """

    # vante writes this and wrappers read it, so its JSON Schema is the
    # serialization schema, where every field vante always writes is required.
    model_config = ConfigDict(
        json_schema_extra={"required": ["contract_version", "inputs", "settings"]}
    )

    contract_version: ContractVersion = Field(
        default=CONTRACT_VERSION,
        description="The adapter contract version vante speaks, as MAJOR.MINOR.",
    )
    inputs: tuple[AdapterInputEntity, ...] = Field(
        min_length=1, description="The entities the adapter run is asked about."
    )
    settings: dict[str, JsonValue] = Field(
        default_factory=dict, description="The adapter's non-secret settings."
    )

    subject_hosts: tuple[str, ...] | None = Field(
        default=None,
        exclude_if=lambda hosts: hosts is None,
        description="Project domains and IPs a passive fetch must avoid, including on redirects.",
    )


class _RelationRecordBase(_Model):
    kind: Literal["relation"] = "relation"
    type: RelationType
    source: Endpoint
    target: Endpoint
    attributes: dict[str, JsonValue] = Field(
        default_factory=dict,
        description="Details the source reported about the relation, such as a DNS TTL.",
    )


class RelationRecord(_RelationRecordBase):
    """A relation the adapter found: `source -[type]-> target`.

    `same_as` is not allowed here: it is only ever asserted by a claim.
    """

    type: RelationType = Field(json_schema_extra={"not": {"const": "same_as"}})

    @field_validator("type")
    @classmethod
    def _not_same_as(cls, value: RelationType) -> RelationType:
        if value is RelationType.SAME_AS:
            raise ValueError("same_as is allowed only inside a claim, never as a relation record")
        return value


class ClaimedRelationRecord(_RelationRecordBase):
    """A relation asserted by a claim. Unlike a relation record it may be `same_as`."""


class ClaimRecord(_Model):
    """An inference: an entity or relation that is a claim until the analyst confirms it.

    A claimed entity has a `ref` like any entity record, so a claimed
    relation in the same output can point to it.
    """

    kind: Literal["claim"] = "claim"
    asserts: Annotated[EntityRecord | ClaimedRelationRecord, Field(discriminator="kind")]
    confidence: float = Field(
        ge=0, le=1, description="How likely the claim is to be true, from 0 to 1."
    )
    rationale: str = Field(
        min_length=1, pattern=r"\S", description="Why the adapter makes this claim."
    )

    @field_validator("asserts")
    @classmethod
    def _no_inferred_identifiers(
        cls, value: EntityRecord | ClaimedRelationRecord
    ) -> EntityRecord | ClaimedRelationRecord:
        if isinstance(value, EntityRecord) and value.identifiers:
            raise ValueError("registry identifiers require a registry fact")
        return value

    @field_validator("rationale")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("a claim's rationale must not be blank")
        return value


# Empty, "." and ".." segments, which includes absolute paths and a trailing "/".
_BAD_PATH_SEGMENT = r"(^|/)(\.{1,2})?(/|$)"


class ArtifactRecord(_Model):
    """A raw capture the adapter wrote to the adapter run's artifact directory.

    vante checks the file against `sha256` and stores it content-addressed;
    the adapter run's evidence record lists it.
    """

    kind: Literal["artifact"] = "artifact"
    sha256: str = Field(
        pattern=r"^[0-9a-f]{64}$", description="SHA-256 of the file, lowercase hex."
    )
    path: str = Field(
        pattern=r"^[^\\\x00]+$",
        json_schema_extra={"not": {"pattern": _BAD_PATH_SEGMENT}},
        description=(
            "Path of the file relative to the artifact directory, with / as separator "
            "and no empty, '.' or '..' segments."
        ),
    )
    media_type: str = Field(
        pattern=r"^[a-z0-9][a-z0-9!#$&^_.+-]*/[a-z0-9][a-z0-9!#$&^_.+-]*$",
        description="The file's media type without parameters, e.g. application/json.",
    )

    @field_validator("path")
    @classmethod
    def _relative_without_dot_segments(cls, value: str) -> str:
        if re.search(_BAD_PATH_SEGMENT, value):
            raise ValueError(f"not a plain relative path: {value!r}")
        return value


type ContractRecord = Annotated[
    HeaderRecord
    | EntityRecord
    | RelationRecord
    | ClaimRecord
    | ArtifactRecord
    | SubjectOutcomeRecord,
    Field(discriminator="kind"),
]

_RECORD: TypeAdapter[ContractRecord] = TypeAdapter(ContractRecord)
_INPUT: TypeAdapter[AdapterInput] = TypeAdapter(AdapterInput)


def parse_record(line: str) -> ContractRecord:
    """Parse one JSONL line into a contract record.

    Raises `pydantic.ValidationError` for malformed JSON or an invalid record.
    """
    return _RECORD.validate_json(line)


def serialize_record(record: ContractRecord) -> str:
    """Serialize a contract record to one JSONL line, without the newline."""
    return _RECORD.dump_json(record).decode()


def contract_json_schema() -> str:
    """Render the contract's JSON Schema, as written to `contract.schema.json`.

    The schema itself checks one contract record; `#/$defs/AdapterInput` checks
    what a container adapter reads on stdin.
    """
    # vante reads records and writes the input, hence the two modes.
    schemas: list[tuple[str, JsonSchemaMode, TypeAdapter[Any]]] = [
        ("record", "validation", _RECORD),
        ("input", "serialization", _INPUT),
    ]
    _, definitions = TypeAdapter.json_schemas(schemas)
    # ContractRecord, a type alias, comes back as a definition; it is the top level.
    record = definitions["$defs"].pop("ContractRecord")
    schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "title": "vante adapter contract record",
        "description": (
            f"One line of an adapter run's JSONL output, adapter contract version "
            f"{CONTRACT_VERSION}. The first line is a header record. This schema checks "
            "structure only: at ingest vante also normalizes each entity value by its type's "
            "rules, so a record can pass this schema and still be rejected. What a container "
            "adapter reads on stdin is checked by #/$defs/AdapterInput. Generated from "
            "src/vante/schema/contract.py by `python -m vante.schema`; don't edit by hand."
        ),
        **record,
        **definitions,
    }
    return json.dumps(schema, indent=2) + "\n"
