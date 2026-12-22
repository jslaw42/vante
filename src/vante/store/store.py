"""The `Store`: a project's knowledge base behind an asyncio API (ADR-0004, ADR-0018)."""

import asyncio
import sqlite3
from collections.abc import AsyncGenerator, Callable, Collection, Mapping, Sequence
from contextlib import asynccontextmanager
from contextvars import ContextVar
from datetime import datetime
from pathlib import Path
from types import TracebackType
from typing import Self

from pydantic import JsonValue

from vante.redaction import Redactor, process_redactor
from vante.schema import (
    Entity,
    EntityRecord,
    EntityType,
    IdKind,
    RelationType,
    Scope,
    SubjectHosts,
    VanteId,
)
from vante.store import _rows, _writes
from vante.store._db import Worker
from vante.store.artifacts import ArtifactDirectory
from vante.store.models import (
    Actor,
    AuditEntry,
    Claim,
    ClaimProposal,
    ClaimStatus,
    Direction,
    Evidence,
    EvidenceKind,
    EvidenceRecord,
    GraphSnapshot,
    Investigation,
    Lead,
    LeadState,
    MergePreview,
    Relation,
    SeedAddition,
    Snapshot,
    StoredEntity,
    StoredRelation,
    StoreError,
    Subgraph,
    UsageRecord,
)

DATABASE_NAME = "vante.db"


class _WriteScope:
    """Marks the tasks inside one `Store.write()` block.

    Tasks started inside the block inherit it with the rest of the context, so it
    is switched off when the block ends: such a task may then start its own write.
    """

    def __init__(self, store: "Store") -> None:
        self.store = store
        self.active = True


_writing: ContextVar[_WriteScope | None] = ContextVar("vante_store_writing", default=None)


class Transaction:
    """A unit of work: every write made through it commits together or not at all.

    Get one from `Store.write()`. It is only usable inside its `async with` block.
    """

    def __init__(self, writer: Worker, artifacts: ArtifactDirectory, redactor: Redactor) -> None:
        self._writer = writer
        self._artifacts = artifacts
        self._redactor = redactor
        self._open = True

    async def add_investigation(self, name: str, *, purpose: str = "") -> Investigation:
        """Register an investigation, so evidence can name it. Names are unique."""
        if self._redactor.redact_text(name) != name:
            raise StoreError("investigation name contains a configured secret")
        purpose = self._redactor.redact_text(purpose)
        return await self._run(lambda conn: _writes.add_investigation(conn, name, purpose=purpose))

    async def set_brief(self, investigation: str, brief: str) -> Investigation:
        """Set or replace an investigation's rolling brief and timestamp the update."""
        brief = self._redactor.redact_text(brief)
        return await self._run(lambda conn: _writes.set_brief(conn, investigation, brief))

    async def add_seed(self, investigation: str, entity: VanteId) -> bool:
        """Make a stored entity a seed of `investigation`. Return False if already linked.

        The entity should rest on the analyst input that gave it as a seed.
        """
        return await self._run(lambda conn: _writes.add_seed(conn, investigation, entity))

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
            lambda conn: _writes.seed(
                conn, self._artifacts, investigation, seed, description, self._redactor
            )
        )

    async def record_evidence(self, record: EvidenceRecord) -> VanteId:
        """Store an evidence record and return its ID, e.g. `v103`.

        An adapter run's artifacts must already be stored with `Store.put_artifact`.
        """
        return await self._run(
            lambda conn: _writes.record_evidence(conn, self._artifacts, record, self._redactor)
        )

    async def record_analyst_message(self, investigation: str, *, key: str, text: str) -> VanteId:
        """Store a supporting message as analyst input and return its evidence ID.

        `key` identifies the message within `investigation`, such as its ID in the
        lead agent's thread: recording it again returns the same evidence, and the
        key can't stand for different text.
        """
        return await self._run(
            lambda conn: _writes.record_analyst_message(
                conn, self._artifacts, investigation, key, text, self._redactor
            )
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
            lambda conn: _writes.upsert_entity(
                conn,
                entity,
                [evidence],
                self._redactor,
                snapshot_attributes=snapshot_attributes,
            )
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
        return await self._run(
            lambda conn: _writes.upsert_registry_entity(
                conn, record, evidence, self._redactor, snapshot_attributes
            )
        )

    async def upsert_relation(self, relation: Relation, *, evidence: VanteId) -> StoredRelation:
        """Store a relation resting on `evidence` and return it as stored.

        Storing a relation that already exists (same type, source and target)
        attaches the evidence to it and adds attributes it doesn't have yet.
        Raises `StoreError` if its entity types aren't allowed for its type.
        """
        return await self._run(
            lambda conn: _writes.upsert_relation(conn, relation, [evidence], self._redactor)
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
        decided, return the stored claim without storing another.
        """
        return await self._run(
            lambda conn: _writes.propose_claim(
                conn,
                asserts,
                investigation,
                confidence,
                rationale,
                evidence,
                proposal_key,
                self._redactor,
                originating_lead,
            )
        )

    async def take_claim_notices(self, lead: VanteId) -> list[Claim]:
        """Consume new proposals once, even if a failed lead is run again.

        Raises `UnknownIdError` if there is no such lead.
        """
        return await self._run(lambda conn: _writes.take_claim_notices(conn, lead))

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
            lambda conn: _writes.confirm_claim(
                conn, self._artifacts, claim, investigation, note, self._redactor, merge
            )
        )

    async def merge_preview(self, claim: VanteId) -> MergePreview:
        """What confirming the proposed same_as `claim` would merge, as this transaction sees it.

        Raises `StoreError` if the claim isn't a proposed same_as or an endpoint's own
        claim isn't confirmed.
        """
        return await self._run(lambda conn: _writes.merge_preview(conn, claim))

    async def reject_claim(
        self, claim: VanteId, *, investigation: str, reason: str | None = None
    ) -> Claim:
        """Reject a proposed claim as the analyst acting in `investigation`.

        The claim keeps its evidence, and blocked claims stay
        proposed: a decision never cascades. The audit entry records the acting
        investigation, the claim's origin and the optional `reason`, redacted.
        """
        return await self._run(
            lambda conn: _writes.reject_claim(conn, claim, investigation, reason, self._redactor)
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
        # An LLM proposal can name the specialist, not just the rationale.
        specialist = self._redactor.redact_text(specialist)
        rationale = self._redactor.redact_text(rationale)
        return await self._run(
            lambda conn: _writes.create_lead(
                conn,
                investigation,
                specialist=specialist,
                subjects=subjects,
                rationale=rationale,
                scope=scope,
                proposed_by=proposed_by,
                depth=depth,
            )
        )

    async def add_lead_run(self, lead: VanteId, evidence: VanteId) -> Lead:
        """Link an adapter run's evidence record to the lead that produced it."""
        return await self._run(lambda conn: _writes.add_lead_run(conn, lead, evidence))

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
        if result_summary is not None:
            result_summary = self._redactor.redact_text(result_summary)
        if error is not None:
            error = self._redactor.redact_text(error)
        if details is not None:
            details = self._redactor.redact_attributes(details)
        return await self._run(
            lambda conn: _writes.transition_lead(
                conn,
                lead,
                to_state,
                actor=actor,
                result_summary=result_summary,
                error=error,
                details=details,
            )
        )

    async def hold_lead(self, lead: VanteId, *, scope: Scope, reason: str) -> Lead:
        """Record `lead`'s current `scope` and leave it for the analyst's fresh review (an
        approved lead goes back to `proposed`), auditing `reason` in the same transaction
        (ADR-0031)."""
        reason = self._redactor.redact_text(reason)
        return await self._run(
            lambda conn: _writes.hold_lead(conn, lead, scope=scope, reason=reason)
        )

    async def mark_lead_reported(
        self, lead: VanteId, *, finished_at: datetime | None = None
    ) -> Lead:
        """Mark the delivered attempt only if its finish time still matches."""
        return await self._run(
            lambda conn: _writes.mark_lead_reported(conn, lead, finished_at=finished_at)
        )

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
        action = self._redactor.redact_text(action)
        if details is not None:
            details = self._redactor.redact_attributes(details)
        return await self._run(
            lambda conn: _writes.append_audit(
                conn,
                investigation,
                actor=actor,
                action=action,
                subject=subject,
                details=details,
            )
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
        role = self._redactor.redact_text(role)
        model = self._redactor.redact_text(model)
        if returned_model is not None:
            returned_model = self._redactor.redact_text(returned_model)
        if endpoint is not None:
            endpoint = self._redactor.redact_text(endpoint)
        return await self._run(
            lambda conn: _writes.record_usage(
                conn,
                investigation,
                role=role,
                model=model,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                returned_model=returned_model,
                endpoint=endpoint,
                lead=lead,
            )
        )

    async def get_entity(self, entity: VanteId) -> StoredEntity:
        """The entity with this ID as this transaction sees it. Raises `UnknownIdError`."""
        row_number = _rows.number(entity, IdKind.ENTITY)
        return await self._run(lambda conn: _rows.entity(conn, row_number))

    async def get_claim(self, claim: VanteId) -> Claim:
        """The claim with this ID as this transaction sees it. Raises `UnknownIdError`."""
        row_number = _rows.number(claim, IdKind.CLAIM)
        return await self._run(lambda conn: _rows.claim(conn, row_number))

    async def get_lead(self, lead: VanteId) -> Lead:
        """The lead with this ID as this transaction sees it. Raises `UnknownIdError`."""
        row_number = _rows.number(lead, IdKind.LEAD)
        return await self._run(lambda conn: _rows.lead(conn, row_number))

    async def lead_subjects_of_specialist(
        self, investigation: str, *, specialist: str
    ) -> set[VanteId]:
        """Every subject of the investigation's leads for `specialist`, in any state.
        Merged-away subjects count as the entity they were merged into."""
        return await self._run(
            lambda conn: _rows.lead_subjects_of_specialist(conn, investigation, specialist)
        )

    async def subject_hosts(self) -> SubjectHosts:
        """The project's subject hosts as this transaction sees them (ADR-0033)."""
        return await self._run(_rows.subject_hosts)

    async def new_entities_of_lead(self, lead: VanteId) -> list[StoredEntity]:
        """The lead's new entities, oldest first: those whose first evidence (lowest evidence
        ID) is a run from any attempt of the lead (ADR-0023). Merges aren't new."""
        row_number = _rows.number(lead, IdKind.LEAD)
        return await self._run(lambda conn: _rows.new_entities_of_lead(conn, row_number))

    async def _run[T](self, work: Callable[[sqlite3.Connection], T]) -> T:
        if not self._open:
            raise StoreError("the transaction has ended; start a new one with Store.write()")
        return await self._writer.run(lambda conn: _atomically(conn, work))

    def _close(self) -> None:
        self._open = False


class Store:
    """A project's knowledge base: `<project>/vante.db` plus `artifacts/`.

    Open it with `Store.open(project_dir)`, which creates and migrates the
    database. All writes go through `write()`, one transaction at a time;
    reads run on their own connection and see only committed writes.
    """

    def __init__(
        self,
        project_dir: Path,
        writer: Worker,
        reader: Worker,
        *,
        redactor: Redactor | None = None,
    ) -> None:
        self._artifacts = ArtifactDirectory(project_dir)
        self._writer = writer
        self._reader = reader
        self._redactor = redactor
        self._write_lock = asyncio.Lock()

    @property
    def redactor(self) -> Redactor:
        """The `Redactor` applied to writes and artifacts on this store."""
        return self._redactor if self._redactor is not None else process_redactor()

    @classmethod
    async def open(cls, project_dir: Path, *, redactor: Redactor | None = None) -> Self:
        """Open the store of the project in `project_dir`, creating or migrating its database."""
        if not project_dir.is_dir():
            raise StoreError(f"not a project directory: {project_dir}")
        path = project_dir / DATABASE_NAME
        writer = Worker(path, "vante-store-writer")
        reader = Worker(path, "vante-store-reader")
        try:
            await writer.start(migrate_schema=True)
            await reader.start(migrate_schema=False)
        except BaseException:
            await writer.stop()
            await reader.stop()
            raise
        return cls(project_dir, writer, reader, redactor=redactor)

    async def close(self) -> None:
        """Close both connections. Waits for a running write to finish first."""
        async with self._write_lock:
            await self._writer.stop()
        await self._reader.stop()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.close()

    @asynccontextmanager
    async def write(self) -> AsyncGenerator[Transaction]:
        """Start a unit of work. It commits when the block ends and rolls back if it raises.

        Writes are serialized: a second `write()` waits until the first has ended.
        Starting one inside another on the same store is an error, not a deadlock.
        """
        scope = _writing.get()
        if scope is not None and scope.active and scope.store is self:
            raise StoreError("a write is already in progress in this task; use its transaction")
        async with self._write_lock:
            try:
                await self._writer.run(_begin)
            except BaseException:
                # A cancelled BEGIN may still run on the writer's thread; undo it there.
                await asyncio.shield(self._writer.run(_rollback))
                raise
            transaction = Transaction(self._writer, self._artifacts, self.redactor)
            scope = _WriteScope(self)
            token = _writing.set(scope)
            try:
                yield transaction
            except BaseException:
                transaction._close()
                await asyncio.shield(self._writer.run(_rollback))
                raise
            else:
                transaction._close()
                await asyncio.shield(self._writer.run(_commit))
            finally:
                scope.active = False
                _writing.reset(token)

    async def put_artifact(self, data: bytes) -> str:
        """Store bytes as an artifact and return their SHA-256. Storing them again is a no-op."""
        redactor = self.redactor
        return await asyncio.to_thread(self._artifacts.put_bytes, data, redactor=redactor)

    async def put_artifact_file(self, path: Path, *, expected_sha256: str | None = None) -> str:
        """Store a copy of a file as an artifact and return its SHA-256."""
        redactor = self.redactor
        return await asyncio.to_thread(
            self._artifacts.put_file, path, redactor=redactor, expected_sha256=expected_sha256
        )

    def artifact_path(self, sha256: str) -> Path:
        """The stored artifact with this SHA-256. Raises `UnknownIdError` if it isn't stored."""
        return self._artifacts.path(sha256)

    async def get_entity(self, entity: VanteId) -> StoredEntity:
        """The entity with this ID. Raises `UnknownIdError` if there is none."""
        row_number = _rows.number(entity, IdKind.ENTITY)
        return await self._read(lambda conn: _rows.entity(conn, row_number))

    async def get_evidence(self, evidence: VanteId) -> Evidence:
        """The evidence record with this ID. Raises `UnknownIdError` if there is none."""
        row_number = _rows.number(evidence, IdKind.EVIDENCE)
        return await self._read(lambda conn: _rows.evidence(conn, row_number))

    async def evidence_for(self, item: VanteId | Relation | StoredRelation) -> list[Evidence]:
        """The evidence an entity (by ID) or a relation rests on, oldest first."""
        return await self._read(lambda conn: _rows.evidence_for(conn, item))

    async def list_evidence(
        self,
        *,
        investigation: str | None = None,
        kind: EvidenceKind | None = None,
        limit: int | None = None,
    ) -> list[Evidence]:
        """Stored evidence records, oldest first, optionally filtered by investigation or kind."""
        return await self._read(
            lambda conn: _rows.list_evidence(
                conn, investigation=investigation, kind=kind, limit=limit
            )
        )

    async def find_entities(self, entity_type: EntityType, value: str) -> list[StoredEntity]:
        """The entities of a type with this value.

        A hard identifier is matched by its normalized key, so any spelling finds
        it, and there is at most one; an invalid one raises
        `InvalidIdentifierError`. A soft type is matched by its exact value and
        may have several entities.
        """
        return await self._read(lambda conn: _rows.find_entities(conn, entity_type, value))

    async def list_entities(
        self,
        *,
        entity_type: EntityType | None = None,
        query: str | None = None,
        investigation: str | None = None,
        limit: int | None = None,
    ) -> list[StoredEntity]:
        """Current entities, oldest first, optionally filtered by type, substring or investigation.

        `investigation` keeps entities resting on at least one piece of evidence
        from that investigation, raising `UnknownIdError` if it doesn't exist.
        `query` is a case-insensitive literal substring match against `value` and
        `normalized_key`.
        """
        return await self._read(
            lambda conn: _rows.list_entities(
                conn,
                entity_type=entity_type,
                query=query,
                investigation=investigation,
                limit=limit,
            )
        )

    async def get_investigation(self, name: str) -> Investigation:
        """The investigation with this name. Raises `UnknownIdError` if there is none."""
        return await self._read(lambda conn: _rows.investigation(conn, name))

    async def investigations(self) -> list[Investigation]:
        """Every investigation in the project, oldest first."""
        return await self._read(_rows.investigations)

    async def subject_hosts(self) -> SubjectHosts:
        """The project's subject hosts: its Domains and IPs, facts and confirmed claims alike,
        since only those are entities (ADR-0033)."""
        return await self._read(_rows.subject_hosts)

    async def seeds(self, investigation: str) -> list[StoredEntity]:
        """The investigation's seeds, in the order they were added.

        Raises `UnknownIdError` if there is no investigation of that name.
        """
        return await self._read(lambda conn: _rows.seeds(conn, investigation))

    async def relations_of(self, entity: VanteId) -> list[StoredRelation]:
        """The relations from or to the entity, oldest first."""
        row_number = _rows.number(entity, IdKind.ENTITY)
        return await self._read(lambda conn: _rows.relations_of(conn, row_number))

    async def neighbors(
        self,
        entity: VanteId,
        *,
        depth: int = 1,
        direction: Direction = Direction.BOTH,
        relation_types: Collection[RelationType] | None = None,
    ) -> Subgraph:
        """The neighborhood reached by BFS from `entity` up to `depth` hops.

        Follows any redirect left by a merge on `entity`. Returns only relations
        traversed while expanding entities at distance `< depth`.
        """
        row_number = _rows.number(entity, IdKind.ENTITY)
        return await self._read(
            lambda conn: _rows.neighbors(
                conn,
                row_number,
                depth=depth,
                direction=direction,
                relation_types=relation_types,
            )
        )

    async def get_claim(self, claim: VanteId) -> Claim:
        """The claim with this ID. Raises `UnknownIdError` if there is none."""
        row_number = _rows.number(claim, IdKind.CLAIM)
        return await self._read(lambda conn: _rows.claim(conn, row_number))

    async def proposed_claim(self, investigation: str, proposal_key: str) -> Claim | None:
        """The claim proposed under `proposal_key` in `investigation`, or `None`."""
        return await self._read(
            lambda conn: _rows.proposed_claim(conn, investigation, proposal_key)
        )

    async def merge_preview(self, claim: VanteId) -> MergePreview:
        """What confirming the proposed same_as `claim` would merge (ADR-0017).

        Show it to the analyst and pass it to `Transaction.confirm_claim` once they
        approve; confirming refuses a preview the store has since moved past. Raises
        `StoreError` if the claim isn't a proposed same_as or an endpoint's own claim
        isn't confirmed.
        """
        return await self._read(lambda conn: _writes.merge_preview(conn, claim))

    async def claim_decision(self, claim: VanteId) -> AuditEntry | None:
        """The audit entry of the analyst's decision on `claim`.

        `None` while the claim is proposed, and for a claim decided before
        vante audited decisions, whose acting investigation is unknown. Raises
        `UnknownIdError` if there is no such claim.
        """
        return await self._read(lambda conn: _rows.claim_decision(conn, claim))

    async def count_claims(self, status: ClaimStatus) -> int:
        """Count project claims in one state without loading their assertions and evidence."""
        return await self._read(lambda conn: _rows.count_claims(conn, status))

    async def claims(self, status: ClaimStatus | None = None) -> list[Claim]:
        """The claims with this status, or all of them, oldest first."""
        return await self._read(lambda conn: _rows.claims(conn, status))

    async def graph_snapshot(
        self, *, relation_types: Collection[RelationType] | None = None
    ) -> GraphSnapshot:
        """Current entities and confirmed relations in one snapshot, without evidence or claims."""
        return await self._read(
            lambda conn: _rows.graph_snapshot(conn, relation_types=relation_types)
        )

    async def get_lead(self, lead: VanteId) -> Lead:
        """The lead with this ID (e.g. `l12`). Raises `UnknownIdError` if there is none."""
        row_number = _rows.number(lead, IdKind.LEAD)
        return await self._read(lambda conn: _rows.lead(conn, row_number))

    async def list_leads(
        self,
        investigation: str,
        *,
        state: LeadState | Collection[LeadState] | None = None,
    ) -> list[Lead]:
        """Leads of `investigation`, oldest first, optionally filtered by state(s)."""
        return await self._read(lambda conn: _rows.list_leads(conn, investigation, state=state))

    async def audit_log(
        self, investigation: str | None = None, *, limit: int | None = None
    ) -> list[AuditEntry]:
        """Audit log entries, oldest first, for `investigation` or the whole project."""
        return await self._read(lambda conn: _rows.audit_log(conn, investigation, limit=limit))

    async def list_usage(
        self, investigation: str, *, lead: VanteId | None = None
    ) -> list[UsageRecord]:
        """LLM token usage records for `investigation`, oldest first, optionally for one `lead`."""
        return await self._read(lambda conn: _rows.list_usage(conn, investigation, lead=lead))

    async def merged_values(self) -> dict[VanteId, str]:
        """Original values of merged-away entities, for reviewing same_as decisions."""
        return await self._read(_rows.merged_values)

    async def snapshot(self) -> Snapshot:
        """Everything in the knowledge base, read in one consistent snapshot, for export."""
        return await self._read(_rows.snapshot)

    async def _read[T](self, work: Callable[[sqlite3.Connection], T]) -> T:
        """Run `work` in a read transaction, so it sees one consistent snapshot."""

        def in_snapshot(conn: sqlite3.Connection) -> T:
            conn.execute("BEGIN")
            try:
                return work(conn)
            finally:
                conn.execute("COMMIT")

        return await self._reader.run(in_snapshot)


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


def _begin(conn: sqlite3.Connection) -> None:
    conn.execute("BEGIN IMMEDIATE")


def _commit(conn: sqlite3.Connection) -> None:
    try:
        conn.execute("COMMIT")
    except BaseException:
        _rollback(conn)
        raise


def _rollback(conn: sqlite3.Connection) -> None:
    if conn.in_transaction:
        conn.execute("ROLLBACK")
