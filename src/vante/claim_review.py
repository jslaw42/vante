"""How the session shows project claims for review: assertions, endpoint states and blocks.

Pure formatting over claims and entities the caller has already read, so a
`/claims` view never interleaves with background output and never needs an LLM.
"""

from collections.abc import Mapping

from vante.export import format_timestamp
from vante.schema import Entity, IdKind, VanteId
from vante.store import AuditEntry, Claim, ClaimStatus, Relation, StoredEntity

UNKNOWN_ORIGIN = "unknown"
"""Shown for a claim stored before vante recorded its originating investigation."""

UNKNOWN_ACTING_INVESTIGATION = "unknown (decided before vante audited decisions)"
"""Shown as the acting investigation of a claim decided before vante audited decisions."""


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


def decision(claim: Claim, audit: AuditEntry | None) -> str:
    """What the analyst decided, when and in which acting investigation, and what it made.

    `audit` is the decision's audit entry. A claim decided before vante
    audited decisions has none, so its acting investigation is unknown.
    """
    if claim.status is ClaimStatus.PROPOSED or claim.decided_at is None:
        return "none yet"
    text = f"{claim.status.value} at {format_timestamp(claim.decided_at)}"
    if audit is not None and audit.investigation is not None:
        text += f" in {audit.investigation}"
    else:
        text += f" · acting investigation {UNKNOWN_ACTING_INVESTIGATION}"
    if claim.fact is not None:
        text += f" · {fact_label(claim)}"
    reason = audit.details.get("reason") if audit is not None else None
    if isinstance(reason, str) and reason:
        text += f" · reason: {reason}"
    return text


def fact_label(claim: Claim) -> str:
    """The fact a confirmation made: `fact e3` or `fact e3 employed_by e4`; `no fact` otherwise."""
    fact = claim.fact
    if isinstance(fact, VanteId):
        return f"fact {fact}"
    if fact is not None:
        return f"fact {fact.source} {fact.type.value} {fact.target}"
    return "no fact"


def blocked_claims(claim: VanteId, claims: Mapping[VanteId, Claim]) -> list[VanteId]:
    """The proposed relation claims that name `claim` as an endpoint, oldest first."""
    return [
        other.id
        for other in claims.values()
        if other.status is ClaimStatus.PROPOSED and claim in endpoints(other)
    ]
