"""How the session shows project claims for review: assertions, endpoint states and blocks.

Pure formatting over claims and entities the caller has already read, so a
`/claims` view never interleaves with background output and never needs an LLM.
"""

from collections.abc import Mapping

from vante.export import format_timestamp
from vante.schema import Entity, IdKind, VanteId
from vante.store import AuditEntry, Claim, ClaimStatus, MergePreview, Relation, StoredEntity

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


def merge_preview_lines(claim: Claim, preview: MergePreview) -> list[str]:
    """What confirming a same_as claim would merge, one line per effect (ADR-0017)."""
    asserts = claim.asserts
    if not isinstance(asserts, Relation):
        raise TypeError(f"{claim.id} claims an entity; only a same_as claim has a merge preview")
    survivor = preview.survivor
    lines = [f"{claim.id} asserts {asserts.source} same_as {asserts.target}. Confirming it:"]
    lines.append(f"  Adds your confirmation as evidence for {survivor.id}")
    if preview.merged is None:
        if preview.evidence:
            lines.append(
                f"  Evidence {survivor.id} gains: " + ", ".join(map(str, preview.evidence))
            )
        lines.append(f"  Nothing to merge: both are already {_entity_label(survivor)}")
        return lines
    merged = preview.merged
    lines += [
        f"  Keeps {_entity_label(survivor)}, the oldest ID",
        f"  Merges {_entity_label(merged)}; {merged.id} will redirect to {survivor.id}",
        f"  Evidence {survivor.id} gains: " + (", ".join(map(str, preview.evidence)) or "none"),
    ]
    remaining = {
        s.adapter: s for s in sorted(survivor.snapshots + merged.snapshots, key=lambda s: s.age_key)
    }
    answered = {name for snapshot in remaining.values() for name in snapshot.names}
    survivors = _ordinary_names(survivor)
    copied = _ordinary_names(merged) - answered
    if added := sorted(copied - survivors):
        lines.append("  Copies attributes: " + ", ".join(added))
    if kept := sorted(copied & survivors):
        lines.append("  Keeps existing values for: " + ", ".join(kept))
    lines += _snapshot_lines(survivor, merged)
    existing = {(r.type, r.source, r.target) for r in preview.survivor_relations}
    for relation in preview.relations:
        source = survivor.id if relation.source == merged.id else relation.source
        target = survivor.id if relation.target == merged.id else relation.target
        kind = relation.type.value
        before = f"{relation.source} {kind} {relation.target}"
        key = (relation.type, source, target)
        change = "combines evidence with existing" if key in existing else "becomes"
        loop = " (self-loop)" if source == target else ""
        lines.append(f"  Relation {before} {change} {source} {kind} {target}{loop}")
        existing.add(key)
    if not preview.relations:
        lines.append(f"  No relations of {merged.id} move")
    return lines


def _ordinary_names(entity: StoredEntity) -> set[str]:
    """The entity's attributes that no attribute snapshot answers for."""
    return entity.attributes.keys() - {n for s in entity.snapshots for n in s.names}


def _snapshot_lines(survivor: StoredEntity, merged: StoredEntity) -> list[str]:
    """Which adapter's snapshot attributes the survivor ends up with (ADR-0039)."""
    current = {snapshot.adapter: snapshot for snapshot in survivor.snapshots}
    lines = []
    for theirs in merged.snapshots:
        ours = current.get(theirs.adapter)
        if not theirs.names and (ours is None or not ours.names):
            continue
        stays = theirs
        if ours is None:
            effect = f"Takes the {theirs.adapter} snapshot"
        elif ours.evidence == theirs.evidence:
            effect = f"Combines the {theirs.adapter} snapshots"
        elif theirs.is_newer_than(ours):
            effect = f"Takes the newer {theirs.adapter} snapshot"
        else:
            effect = f"Keeps the newer {ours.adapter} snapshot"
            stays = ours
        observed_at = format_timestamp(stays.observed_at)
        lines.append(f"  {effect} ({observed_at}) of: {', '.join(stays.names) or 'none'}")
    return lines


def merge_question(claim: Claim, preview: MergePreview) -> str:
    """The yes/no question that confirms a previewed merge."""
    if preview.merged is None:
        return f"Confirm {claim.id}? [y/N] "
    return f"Merge {preview.merged.id} into {preview.survivor.id} and confirm {claim.id}? [y/N] "


def merge_outcome(preview: MergePreview) -> str:
    """What a confirmed merge did to entity IDs."""
    if preview.merged is None:
        return f"nothing left to merge, fact {preview.survivor.id}"
    merged, survivor = preview.merged.id, preview.survivor.id
    return f"merged {merged} into {survivor}; {merged} now redirects to {survivor}"


def _entity_label(entity: StoredEntity) -> str:
    return f"{entity.id} ({entity.type.value}: {entity.value})"
