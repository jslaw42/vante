"""What the store holds after (or during) a run, read in one snapshot for the oracle and scoring."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import Enum
from functools import cached_property
from typing import override

from vante.schema import Entity, EntityType, IdKind, VanteId
from vante.store import (
    AdapterRun,
    AuditEntry,
    Claim,
    ClaimStatus,
    Lead,
    Snapshot,
    Store,
    StoredEntity,
    UsageRecord,
)
from vante.store.models import CLAIM_CONFIRMED


@dataclass(frozen=True, slots=True)
class Named:
    """An entity as the ground truth matches it: a stored entity or one a claim asserts."""

    type: EntityType
    value: str
    identifiers: tuple[str, ...] = ()

    @classmethod
    def of(cls, entity: StoredEntity | Entity) -> "Named":
        identifiers = entity.identifiers if isinstance(entity, StoredEntity) else ()
        return cls(entity.type, entity.value, identifiers)

    @override
    def __str__(self) -> str:
        return f"{self.type.value}: {self.value}"


class Unresolved(Enum):
    """A claimed relation's endpoint the oracle can't decide on yet, or at all."""

    PENDING = "a claim still awaiting a decision"
    REJECTED = "a rejected claim, or an ID the store doesn't know"


type Endpoint = Named | Unresolved


@dataclass(frozen=True)
class Observation:
    """One investigation's knowledge base, leads, usage and audit log at one moment."""

    investigation: str
    snapshot: Snapshot
    leads: tuple[Lead, ...] = ()
    usage: tuple[UsageRecord, ...] = ()
    audit: tuple[AuditEntry, ...] = ()
    merged_values: Mapping[VanteId, str] = field(default_factory=dict)

    @classmethod
    async def read(cls, store: Store, investigation: str) -> "Observation":
        return cls(
            investigation=investigation,
            snapshot=await store.snapshot(),
            merged_values=await store.merged_values(),
            leads=tuple(await store.list_leads(investigation)),
            usage=tuple(await store.list_usage(investigation)),
            audit=tuple(await store.audit_log(investigation)),
        )

    @cached_property
    def entities(self) -> Mapping[VanteId, StoredEntity]:
        return {e.id: e for e in self.snapshot.entities}

    @cached_property
    def claims(self) -> Mapping[VanteId, Claim]:
        return {c.id: c for c in self.snapshot.claims}

    @cached_property
    def adapter_evidence(self) -> frozenset[VanteId]:
        """The evidence IDs that are adapter runs."""
        return frozenset(e.id for e in self.snapshot.evidence if isinstance(e.record, AdapterRun))

    @cached_property
    def adapter_runs(self) -> tuple[AdapterRun, ...]:
        """The investigation's adapter runs, oldest first."""
        return tuple(
            e.record
            for e in self.snapshot.evidence
            if isinstance(e.record, AdapterRun) and e.record.investigation == self.investigation
        )

    def current(self, entity: VanteId) -> VanteId:
        """`entity`, or the entity a merge redirected it to."""
        seen: set[VanteId] = set()
        while entity in self.snapshot.redirects and entity not in seen:
            seen.add(entity)
            entity = self.snapshot.redirects[entity]
        return entity

    def entity(self, entity: VanteId) -> StoredEntity | None:
        """The current entity `entity` names, following redirects."""
        return self.entities.get(self.current(entity))

    def endpoint(self, endpoint: VanteId) -> Endpoint:
        """What a claimed relation's endpoint is for deciding on it: an entity, a confirmed
        entity claim's entity, or why it can't be decided."""
        claim = self.claims.get(endpoint) if endpoint.kind is IdKind.CLAIM else None
        if claim is not None and claim.status is ClaimStatus.PROPOSED:
            return Unresolved.PENDING
        if claim is not None and claim.status is ClaimStatus.REJECTED:
            return Unresolved.REJECTED
        named = self.claimed(endpoint)
        return Unresolved.REJECTED if named is None else named

    @cached_property
    def confirmations(self) -> Mapping[VanteId, AuditEntry]:
        return {
            entry.subject: entry
            for entry in self.audit
            if entry.action == CLAIM_CONFIRMED and entry.subject is not None
        }

    def original(self, endpoint: VanteId, merge: VanteId) -> Named | None:
        """A merge must be judged against the names before it redirected both IDs."""
        claim = self.claims.get(endpoint)
        if claim is not None and isinstance(claim.asserts, Entity):
            return Named.of(claim.asserts)
        entity = self.entity(endpoint)
        if entity is None:
            return None
        value = self.merged_values.get(endpoint, entity.value)
        entry = self.confirmations.get(merge)
        if entry is not None and "identifiers" in entry.details:
            by_entity = entry.details["identifiers"]
            if isinstance(by_entity, dict):
                ids = by_entity.get(str(endpoint), [])
                if isinstance(ids, list):
                    return Named(entity.type, value, tuple(i for i in ids if isinstance(i, str)))
        # Older confirmations only retained identifiers on the survivor.
        return Named(
            entity.type, value, () if endpoint in self.merged_values else entity.identifiers
        )

    def claimed(self, endpoint: VanteId) -> Named | None:
        """A claimed relation's endpoint as named so far, decided or not."""
        if endpoint.kind is IdKind.CLAIM:
            claim = self.claims.get(endpoint)
            if claim is None or not isinstance(claim.asserts, Entity):
                return None
            if isinstance(claim.fact, VanteId):
                found = self.entity(claim.fact)
                if found is not None:
                    return Named.of(found)
            return Named.of(claim.asserts)
        found = self.entity(endpoint)
        return None if found is None else Named.of(found)
