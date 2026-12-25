"""An entity value, checked and normalized by its type."""

from typing import Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    PrivateAttr,
    field_validator,
    model_validator,
)

from vante.schema.entities._hard_identifiers import normalized_key
from vante.schema.entities._types import EntityType


class Entity(BaseModel):
    """A typed entity value with optional attributes.

    `value` is kept exactly as the source gave it, for display. A
    hard-identifier value must be valid for its type, and its
    `normalized_key` is what the store merges on (ADR-0017).
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    type: EntityType
    value: str = Field(
        min_length=1,
        description="The value as the source gave it, in the format its type describes.",
    )
    attributes: dict[str, JsonValue] = Field(
        default_factory=dict,
        description="Type-specific details the source reported, such as a display name.",
    )

    _normalized_key: str | None = PrivateAttr(default=None)

    @field_validator("value")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("an entity value must not be blank")
        return value

    @model_validator(mode="after")
    def _normalize(self) -> Self:
        self._normalized_key = normalized_key(self.type, self.value)
        return self

    @property
    def normalized_key(self) -> str | None:
        """The merge key of a hard identifier, or `None` for a soft type."""
        return self._normalized_key
