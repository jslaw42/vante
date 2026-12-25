"""Entity types and the normalization of hard identifiers (ADR-0008, ADR-0017).

Each hard-identifier type has a pure function that turns a raw value into its
`normalized_key`. Two entities of the same type with the same key are the same
entity, so the store merges them automatically. The rules are deliberately
conservative: a missed merge can be fixed with a claim, a wrong merge silently
spreads through every later pivot.

Every function raises `InvalidIdentifierError` (a `ValueError`) for a value
that isn't a valid identifier of its type, so inside a Pydantic model it surfaces
as a validation error.
"""

from vante.schema.entities._entity import (
    Entity,
)
from vante.schema.entities._hard_identifiers import (
    HARD_IDENTIFIER_TYPES,
    PLATFORM_DISPLAY_NAMES,
    normalize_account,
    normalize_breach,
    normalize_certificate,
    normalize_domain,
    normalize_email,
    normalize_ip,
    normalize_netblock,
    normalize_phone,
    normalize_platform,
    normalize_url,
    normalize_username,
    normalized_key,
)
from vante.schema.entities._registry_identifiers import (
    REGISTRY_IDENTIFIER_PATTERN,
    normalize_registry_identifier,
)
from vante.schema.entities._types import (
    EntityType,
    InvalidIdentifierError,
)

__all__ = [
    "HARD_IDENTIFIER_TYPES",
    "PLATFORM_DISPLAY_NAMES",
    "REGISTRY_IDENTIFIER_PATTERN",
    "Entity",
    "EntityType",
    "InvalidIdentifierError",
    "normalize_account",
    "normalize_breach",
    "normalize_certificate",
    "normalize_domain",
    "normalize_email",
    "normalize_ip",
    "normalize_netblock",
    "normalize_phone",
    "normalize_platform",
    "normalize_registry_identifier",
    "normalize_url",
    "normalize_username",
    "normalized_key",
]
