"""The `Transaction`: one unit of work on the store's writer connection."""

import sqlite3
from collections.abc import Callable, Collection, Mapping, Sequence
from datetime import datetime
from typing import Concatenate, override

from pydantic import JsonValue

from vante.redaction import Redactor
from vante.schema import Entity, EntityRecord, IdKind, Scope, VanteId
from vante.store import (
    _audit,
    _claim_decisions,
    _claims,
    _entities,
    _evidence,
    _investigations,
    _leads,
    _relations,
    _usage,
    _values,
)
from vante.store._db import Worker
from vante.store._reads import SharedReads
from vante.store._redaction import WriteRedaction
from vante.store.artifacts import ArtifactDirectory
from vante.store.models import (
    Actor,
    AuditEntry,
    Claim,
    ClaimProposal,
    EvidenceRecord,
    Investigation,
    Lead,
    LeadState,
    MergePreview,
    Relation,
    SeedAddition,
    StoredEntity,
    StoredRelation,
    StoreError,
    UsageRecord,
)


class Transaction(SharedReads):
    """A unit of work: every write made through it commits together or not at all.

    Get one from `Store.write()`. It is only usable inside its `async with` block.

    This is the one layer that redacts what is written (ADR-0014): each method passes the text
    it is given through `self._redaction`. An investigation is the exception, since its name is only
    looked up.
    """

    def __init__(self, writer: Worker, artifacts: ArtifactDirectory, redactor: Redactor) -> None:
        self._writer = writer
        self._artifacts = artifacts
        self._redaction = WriteRedaction(redactor)
        self._open = True

    async def add_investigation(self, name: str, *, purpose: str = "") -> Investigation:
        """Register an investigation, so evidence can name it. Names are unique."""
        self._redaction.refuse_secret("investigation name", name)
        return await self._run(
            _investigations.add_investigation, name, purpose=self._redaction.text(purpose)
        )

    async def set_brief(self, investigation: str, brief: str) -> Investigation:
        """Set or replace an investigation's rolling brief and timestamp the update."""
        return await self._run(
            _investigations.set_brief, investigation, self._redaction.text(brief)
        )

    async def add_seed(self, investigation: str, entity: VanteId) -> bool:
        """Make a stored entity a seed of `investigation`. Return False if already linked.

        The entity should rest on the analyst input that gave it as a seed.
        """
        return await self._run(_investigations.add_seed, investigation, entity)

    async def seed(
        self, investigation: str, seed: Entity | VanteId, *, description: str
    ) -> SeedAddition:
        """Add a seed resting on new analyst input described by `description`.

        `seed` is a typed entity or an existing entity's ID. If the entity already is a
        seed of `investigation`, even under an ID merged away since, nothing is written
        and `added` is False. A hard identifier names its existing entity; a soft type
        always names a new one (ADR-0017). An unknown entity ID raises `UnknownIdError`.
        """
        return await self._run(
            _investigations.seed,
            self._artifacts,
            investigation,
            self._redaction.entity(seed) if isinstance(seed, Entity) else seed,
            self._redaction.text(description),
        )

    async def record_evidence(self, record: EvidenceRecord) -> VanteId:
        """Store an evidence record and return its ID, e.g. `v103`.

        An adapter run's artifacts must already be stored with `Store.put_artifact`.
        """
        return await self._run(
            _evidence.record_evidence, self._artifacts, self._redaction.evidence(record)
        )

    async def record_analyst_message(self, investigation: str, *, key: str, text: str) -> VanteId:
        """Store a supporting message as analyst input and return its evidence ID.

        `key` identifies the message within `investigation`, such as its ID in the
        lead agent's thread: recording it again returns the same evidence, and the
        key can't stand for different text. A key holding a configured secret is refused.
        """
        self._redaction.refuse_secret("message key", key)
        return await self._run(
            _evidence.record_analyst_message,
            self._artifacts,
            investigation,
            key,
            self._redaction.text(text),
        )

    async def upsert_entity(
        self,
        entity: Entity,
        *,
        evidence: VanteId,
        snapshot_attributes: Collection[str] | None = None,
    ) -> StoredEntity:
        """Store an entity resting on `evidence` and return it as stored.

        An entity already known keeps its attribute values. `snapshot_attributes` are the
        exception: they belong to the adapter whose run is the `evidence`, and that run's
        values, also when absent, replace the adapter's earlier ones (ADR-0039). Pass an
        empty collection for an adapter that has none, and leave it out for other writes.
        """
        return await self._run(
            _entities.upsert_entity,
            self._redaction.entity(entity),
            [evidence],
            snapshot_attributes=self._redaction.names(snapshot_attributes),
        )

    async def upsert_registry_entity(
        self,
        record: EntityRecord,
        *,
        evidence: VanteId,
        snapshot_attributes: Collection[str] | None = None,
    ) -> tuple[StoredEntity, tuple[VanteId, ...]]:
        """Attach a registry fact to its oldest match and return other matches for review.

        `snapshot_attributes` work as in `upsert_entity`.
        """
        identifiers = record.normalized_identifiers
        self._redaction.refuse_secret("registry identifier", *record.identifiers, *identifiers)
        return await self._run(
            _entities.upsert_registry_entity,
            self._redaction.entity(record),
            identifiers,
            evidence,
            self._redaction.names(snapshot_attributes),
        )

    async def upsert_relation(self, relation: Relation, *, evidence: VanteId) -> StoredRelation:
        """Store a relation resting on `evidence` and return it as stored.

        Storing a relation that already exists (same type, source and target)
        attaches the evidence to it and adds attributes it doesn't have yet.
        Raises `StoreError` if its entity types aren't allowed for its type.
        """
        return await self._run(
            _relations.upsert_relation, self._redaction.relation(relation), [evidence]
        )

    async def propose_claim(
        self,
        asserts: Entity | Relation,
        *,
        investigation: str,
        confidence: float,
        rationale: str,
        evidence: Sequence[VanteId],
        proposal_key: str | None = None,
    ) -> Claim:
        """Store a claim that `asserts` is true, resting on at least one piece of evidence.

        `investigation` is the originating investigation; the evidence may come
        from any investigation in the project.

        A claimed relation's endpoints are entity IDs or IDs of entity claims,
        and its types must be allowed in a claim: `same_as` is, between two
        soft entities of the same type.
        """
        proposal = await self.propose_claim_with_outcome(
            asserts,
            investigation=investigation,
            confidence=confidence,
            rationale=rationale,
            evidence=evidence,
            proposal_key=proposal_key,
        )
        return proposal.claim

    async def propose_claim_with_outcome(
        self,
        asserts: Entity | Relation,
        *,
        investigation: str,
        confidence: float,
        rationale: str,
        evidence: Sequence[VanteId],
        proposal_key: str | None = None,
        originating_lead: VanteId | None = None,
    ) -> ClaimProposal:
        """`propose_claim`, also saying whether it stored a new claim.

        A retry under the same `proposal_key` and an equivalent claim, proposed or
        decided, return the stored claim without storing another. A `proposal_key`
        holding a configured secret is refused.
        """
        self._redaction.refuse_secret("proposal key", proposal_key)
        return await self._run(
            _claims.propose_claim,
            self._redaction.assertion(asserts),
            investigation,
            confidence,
            self._redaction.text(rationale),
            evidence,
            proposal_key,
            originating_lead,
            as_written_now=self._redaction.assertion,
        )

    async def take_claim_notices(self, lead: VanteId) -> list[Claim]:
        """Consume new proposals once, even if a failed lead is run again.

        Raises `UnknownIdError` if there is no such lead.
        """
        return await self._run(_claims.take_claim_notices, lead)

    async def confirm_claim(
        self,
        claim: VanteId,
        *,
        investigation: str,
        note: str | None = None,
        merge: MergePreview | None = None,
    ) -> Claim:
        """Confirm a proposed claim, making what it asserts a fact. Returns the confirmed claim.

        The fact rests on the claim's evidence plus a new analyst input for the
        confirmation, recorded in `investigation` with the optional `note`. A
        claimed hard identifier that is already known merges into the known
        entity. A claimed relation needs any claimed endpoints confirmed first.
        Confirming `same_as` merges the two entities; the older one survives
        and the other's ID redirects to it. It needs `merge`, the `merge_preview`
        the analyst explicitly approved, and fails without writing unless that
        preview still matches the store. Any other claim takes no `merge`.
        """
        return await self._run(
            _claim_decisions.confirm_claim,
            self._artifacts,
            claim,
            investigation,
            self._redaction.text(note),
            merge,
            as_written_now=self._redaction.assertion,
        )

    async def reject_claim(
        self, claim: VanteId, *, investigation: str, reason: str | None = None
    ) -> Claim:
        """Reject a proposed claim as the analyst acting in `investigation`.

        The claim keeps its evidence, and blocked claims stay
        proposed: a decision never cascades. The audit entry records the acting
        investigation, the claim's origin and the optional `reason`, redacted.
        """
        return await self._run(
            _claim_decisions.reject_claim, claim, investigation, self._redaction.text(reason)
        )

    async def create_lead(
        self,
        investigation: str,
        *,
        specialist: str,
        subjects: Sequence[VanteId],
        rationale: str,
        scope: Scope = Scope.PASSIVE,
        proposed_by: Actor,
        depth: int = 0,
    ) -> Lead:
        """Create a proposed lead with its subject entities and audit its proposal."""
        return await self._run(
            _leads.create_lead,
            investigation,
            # An LLM proposal can name the specialist, not just the rationale.
            specialist=self._redaction.text(specialist),
            subjects=subjects,
            rationale=self._redaction.text(rationale),
            scope=scope,
            proposed_by=proposed_by,
            depth=depth,
        )

    async def add_lead_run(self, lead: VanteId, evidence: VanteId) -> Lead:
        """Link an adapter run's evidence record to the lead that produced it."""
        return await self._run(_leads.add_lead_run, lead, evidence)

    async def transition_lead(
        self,
        lead: VanteId,
        to_state: LeadState,
        *,
        actor: Actor,
        result_summary: str | None = None,
        error: str | None = None,
        details: Mapping[str, JsonValue] | None = None,
    ) -> Lead:
        """Apply a valid lifecycle transition to `lead` and audit it in the same transaction."""
        return await self._run(
            _leads.transition_lead,
            lead,
            to_state,
            actor=actor,
            result_summary=self._redaction.text(result_summary),
            error=self._redaction.text(error),
            details=self._redaction.attributes(details),
        )

    async def hold_lead(self, lead: VanteId, *, scope: Scope, reason: str) -> Lead:
        """Record `lead`'s current `scope` and leave it for the analyst's fresh review (an
        approved lead goes back to `proposed`), auditing `reason` in the same transaction
        (ADR-0031)."""
        return await self._run(
            _leads.hold_lead, lead, scope=scope, reason=self._redaction.text(reason)
        )

    async def mark_lead_reported(
        self, lead: VanteId, *, finished_at: datetime | None = None
    ) -> Lead:
        """Mark the delivered attempt only if its finish time still matches."""
        return await self._run(_leads.mark_lead_reported, lead, finished_at=finished_at)

    async def append_audit(
        self,
        investigation: str | None = None,
        *,
        actor: Actor,
        action: str,
        subject: VanteId | None = None,
        details: Mapping[str, JsonValue] | None = None,
    ) -> AuditEntry:
        """Append an audit record for `investigation` or the project (ADR-0001)."""
        return await self._run(
            _audit.append_audit,
            investigation,
            actor=actor,
            action=self._redaction.text(action),
            subject=subject,
            details=self._redaction.attributes(details),
        )

    async def record_usage(
        self,
        investigation: str,
        *,
        role: str,
        model: str,
        input_tokens: int | None,
        output_tokens: int | None,
        returned_model: str | None = None,
        endpoint: str | None = None,
        lead: VanteId | None = None,
    ) -> UsageRecord:
        """Record one LLM call's token counts for `investigation` and an optional `lead`.

        `model` is the configured model and `returned_model` the one the provider reported,
        if it reported one; `endpoint` is the provider's normalized ``base_url``. A `None` count
        is unknown: the provider didn't report it.
        """
        return await self._run(
            _usage.record_usage,
            investigation,
            role=self._redaction.text(role),
            model=self._redaction.text(model),
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            returned_model=self._redaction.text(returned_model),
            endpoint=self._redaction.text(endpoint),
            lead=lead,
        )

    async def lead_subjects_of_specialist(
        self, investigation: str, *, specialist: str
    ) -> set[VanteId]:
        """Every subject of the investigation's leads for `specialist`, in any state.
        Merged-away subjects count as the entity they were merged into."""
        return await self._run(_leads.lead_subjects_of_specialist, investigation, specialist)

    async def new_entities_of_lead(self, lead: VanteId) -> list[StoredEntity]:
        """The lead's new entities, oldest first: those whose first evidence (lowest evidence
        ID) is a run from any attempt of the lead (ADR-0023). Merges aren't new."""
        return await self._run(_leads.new_entities_of_lead, _values.number(lead, IdKind.LEAD))

    @override
    async def _run[**P, T](
        self,
        work: Callable[Concatenate[sqlite3.Connection, P], T],
        /,
        *args: P.args,
        **kwargs: P.kwargs,
    ) -> T:
        if not self._open:
            raise StoreError("the transaction has ended; start a new one with Store.write()")
        return await self._writer.run(
            lambda conn: _atomically(conn, lambda c: work(c, *args, **kwargs))
        )

    def _close(self) -> None:
        self._open = False


def _atomically[T](conn: sqlite3.Connection, work: Callable[[sqlite3.Connection], T]) -> T:
    """Run one operation so that, if it fails, none of its writes stay in the transaction."""
    conn.execute("SAVEPOINT operation")
    try:
        result = work(conn)
    except BaseException:
        conn.execute("ROLLBACK TO operation")
        conn.execute("RELEASE operation")
        raise
    conn.execute("RELEASE operation")
    return result
