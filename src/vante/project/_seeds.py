"""Seeds: parsing what the analyst typed, and adding it to an investigation."""

from collections.abc import Sequence
from dataclasses import dataclass

from vante.blackboard import Blackboard
from vante.project._layout import ProjectError
from vante.schema import (
    Entity,
    EntityType,
    IdKind,
    InvalidIdentifierError,
    InvalidVanteIdError,
    VanteId,
    normalized_key,
    parse_id,
)
from vante.store import Actor, ClaimStatus, Lead, StoredEntity, StoreError, Transaction

type SeedTarget = Entity | VanteId
"""What a seed names: a typed entity, or an existing entity by its ID."""


def parse_seeds(seeds: Sequence[str]) -> list[tuple[str, SeedTarget]]:
    """Parse seeds written as `type:value` or as an entity ID, each with the text it came from.

    Raises `ProjectError` listing every seed that isn't valid.
    """
    parsed: list[tuple[str, SeedTarget]] = []
    problems: list[str] = []
    for text in seeds:
        try:
            parsed.append((text, parse_seed(text)))
        except ProjectError as error:
            problems.append(str(error))
    if problems:
        raise ProjectError("\n".join(problems))
    return parsed


def parse_seed(text: str) -> SeedTarget:
    """Parse one seed: an entity ID such as `e42`, or `type:value` split at the first colon,
    so `account:github:12345` works.

    A hard identifier must be valid for its type. A claim ID parses, so that `add_seeds`
    can say what to seed instead. Raises `ProjectError` if the seed isn't valid.
    """
    type_name, colon, value = text.partition(":")
    type_name, value = type_name.strip(), value.strip()
    if not colon:
        try:
            return parse_id(type_name, IdKind.ENTITY, IdKind.CLAIM)
        except InvalidVanteIdError as error:
            if error.found is not None:
                raise ProjectError(
                    f"invalid seed {text!r}: {error.found} is not an entity ID"
                ) from None
    if not colon or not type_name or not value:
        raise ProjectError(
            f"invalid seed {text!r}: write it as type:value, e.g. domain:acme.com, "
            "or as an entity ID, e.g. e42"
        )
    try:
        entity_type = EntityType(type_name)
    except ValueError:
        types = ", ".join(t.value for t in EntityType)
        raise ProjectError(
            f"invalid seed {text!r}: unknown entity type {type_name!r}; use one of {types}"
        ) from None
    try:
        normalized_key(entity_type, value)
    except InvalidIdentifierError as error:
        raise ProjectError(f"invalid seed {text!r}: {error}") from None
    return Entity(type=entity_type, value=value)


@dataclass(frozen=True, slots=True)
class SeedsAdded:
    """What `add_seeds` did."""

    added: list[StoredEntity]
    """The seeds new to the investigation, in the order given."""
    repeated: list[StoredEntity]
    """The seeds the investigation already had, so nothing was written for them."""
    proposals: list[Lead]
    """The leads the blackboard proposed for the added seeds."""


async def add_seeds(
    tx: Transaction,
    investigation: str,
    seeds: Sequence[tuple[str, SeedTarget]],
    blackboard: Blackboard | None,
) -> SeedsAdded:
    """Add parsed seeds to `investigation` in `tx`, as `inv new --seed` and `/seed` do.

    Each new seed rests on new analyst input and gets an audit entry; `blackboard`, if
    given, proposes depth-zero leads for the new ones, even if the project already knew
    them (ADR-0027). A seed the investigation already has, even under an ID merged away
    since, writes nothing. A claim ID is refused with what to seed instead, and an unknown
    entity ID is refused; either raises `ProjectError` so the caller's transaction rolls
    back.
    """
    added: list[StoredEntity] = []
    repeated: list[StoredEntity] = []
    for text, target in seeds:
        if isinstance(target, VanteId) and target.kind is IdKind.CLAIM:
            raise ProjectError(await _claim_seed_refusal(tx, target))
        try:
            addition = await tx.seed(
                investigation, target, description=f"the analyst gave {text} as a seed"
            )
        except StoreError as error:
            raise ProjectError(f"invalid seed {text!r}: {error}") from None
        if not addition.added:
            repeated.append(addition.entity)
            continue
        stored = addition.entity
        added.append(stored)
        await tx.append_audit(
            investigation,
            actor=Actor.ANALYST,
            action="seed_added",
            subject=stored.id,
            details={"seed": text, "type": stored.type.value, "value": stored.value},
        )
    proposals = (
        await blackboard.propose_for_seeds(tx, investigation, added)
        if blackboard is not None and added
        else []
    )
    return SeedsAdded(added, repeated, proposals)


async def _claim_seed_refusal(tx: Transaction, claim_id: VanteId) -> str:
    """Why a claim can't be a seed, and what to seed instead (ADR-0027)."""
    try:
        claim = await tx.get_claim(claim_id)
    except StoreError as error:
        return f"invalid seed {str(claim_id)!r}: {error}"
    if claim.status is ClaimStatus.PROPOSED:
        return f"{claim.id} is still proposed; confirm it, then seed the entity it establishes"
    if claim.status is ClaimStatus.REJECTED:
        return f"{claim.id} was rejected; only a confirmed entity can be a seed"
    if isinstance(claim.fact, VanteId):
        return f"{claim.id} was confirmed as {claim.fact}; seed {claim.fact}"
    return f"{claim.id} confirmed a relation; only an entity can be a seed"
