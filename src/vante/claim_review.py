"""How the session shows project claims for review: assertions, endpoint states and blocks.

Pure formatting over claims and entities the caller has already read, so a
`/claims` view never interleaves with background output and never needs an LLM.
"""

from collections.abc import Mapping

from vante.export import format_timestamp
from vante.schema import Entity, IdKind, VanteId
from vante.store import Claim, ClaimStatus, Relation, StoredEntity

UNKNOWN_ORIGIN = "unknown"
"""Shown for a claim stored before vante recorded its originating investigation."""


def origin(claim: Claim) -> str:
    """The claim's originating investigation, or `unknown` for a historical claim."""
    return claim.originating_investigation or UNKNOWN_ORIGIN


def assertion(
    claim: Claim, claims: Mapping[VanteId, Claim], entities: Mapping[VanteId, StoredEntity]
) -> str:
    """A short assertion: `person: Jane Doe` or `c1 (Jane Doe) employed_by c2 (Acme Corp)`."""
    asserts = claim.asserts
    if isinstance(asserts, Entity):
        return f"{asserts.type.value}: {asserts.value}"
    source = endpoint_label(asserts.source, claims, entities)
    target = endpoint_label(asserts.target, claims, entities)
    return f"{source} {asserts.type.value} {target}"


def endpoint_label(
    endpoint: VanteId, claims: Mapping[VanteId, Claim], entities: Mapping[VanteId, StoredEntity]
) -> str:
    """An endpoint's ID with the value it names, when that is known."""
    value: str | None = None
    if endpoint.kind is IdKind.CLAIM:
        endpoint_claim = claims.get(endpoint)
        if endpoint_claim is not None and isinstance(endpoint_claim.asserts, Entity):
            value = endpoint_claim.asserts.value
    else:
        entity = entities.get(endpoint)
        value = entity.value if entity is not None else None
    return str(endpoint) if value is None else f"{endpoint} ({value})"


def endpoint_state(
    endpoint: VanteId, claims: Mapping[VanteId, Claim], entities: Mapping[VanteId, StoredEntity]
) -> str:
    """Whether an endpoint is a fact, or where its entity claim is in review."""
    if endpoint.kind is not IdKind.CLAIM:
        entity = entities.get(endpoint)
        if entity is None:
            return "unknown entity"
        if entity.id != endpoint:
            return f"entity, merged into {entity.id}"
        return "entity"
    endpoint_claim = claims.get(endpoint)
    if endpoint_claim is None:
        return "unknown claim"
    if endpoint_claim.status is ClaimStatus.CONFIRMED and endpoint_claim.fact is not None:
        return f"confirmed as {endpoint_claim.fact}"
    return endpoint_claim.status.value


def endpoints(claim: Claim) -> tuple[VanteId, ...]:
    """The source and target of a claimed relation; none for an entity claim."""
    asserts = claim.asserts
    return (asserts.source, asserts.target) if isinstance(asserts, Relation) else ()


def rejected_endpoints(claim: Claim, claims: Mapping[VanteId, Claim]) -> list[VanteId]:
    """The rejected entity claims a proposed relation claim depends on.

    Rejecting an endpoint never cascades: the relation claim stays proposed and
    visible, but it can't be confirmed while one of its endpoints is rejected.
    """
    if claim.status is not ClaimStatus.PROPOSED:
        return []
    return [
        endpoint
        for endpoint in endpoints(claim)
        if (dependency := claims.get(endpoint)) is not None
        and dependency.status is ClaimStatus.REJECTED
    ]


def blocked_reason(rejected: list[VanteId]) -> str:
    """Why a proposed relation claim can't be confirmed while these endpoints stay rejected."""
    ids = ", ".join(str(endpoint) for endpoint in rejected)
    noun = "endpoint" if len(rejected) == 1 else "endpoints"
    verb = "was" if len(rejected) == 1 else "were"
    return f"blocked: {noun} {ids} {verb} rejected, so this relation can't be confirmed"


def decision(claim: Claim) -> str:
    """What the analyst decided and when, and the fact a confirmation made."""
    if claim.status is ClaimStatus.PROPOSED or claim.decided_at is None:
        return "none yet"
    text = f"{claim.status.value} at {format_timestamp(claim.decided_at)}"
    fact = claim.fact
    if isinstance(fact, VanteId):
        return f"{text} · fact {fact}"
    if fact is not None:
        return f"{text} · fact {fact.source} {fact.type.value} {fact.target}"
    return text
