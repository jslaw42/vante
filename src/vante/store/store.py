"""The `Store`: a project's knowledge base behind an asyncio API (ADR-0004, ADR-0018)."""

import asyncio
import sqlite3
from collections import Counter
from collections.abc import AsyncGenerator, Callable, Collection
from contextlib import asynccontextmanager
from contextvars import ContextVar
from pathlib import Path
from types import TracebackType
from typing import Concatenate, Self, override

from vante.redaction import Redactor, process_redactor
from vante.schema import EntityType, IdKind, RelationType, VanteId
from vante.store import (
    _audit,
    _claim_decisions,
    _claims,
    _entities,
    _evidence,
    _investigations,
    _leads,
    _relations,
    _snapshot,
    _usage,
    _values,
)
from vante.store._db import Worker
from vante.store._reads import SharedReads
from vante.store._transaction import Transaction
from vante.store.artifacts import ArtifactDirectory
from vante.store.models import (
    AuditEntry,
    Claim,
    ClaimStatus,
    CompletionItems,
    Direction,
    Evidence,
    EvidenceKind,
    GraphSnapshot,
    Investigation,
    Lead,
    LeadState,
    Relation,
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


class Store(SharedReads):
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

    async def get_evidence(self, evidence: VanteId) -> Evidence:
        """The evidence record with this ID. Raises `UnknownIdError` if there is none."""
        return await self._run(_evidence.read_evidence, _values.number(evidence, IdKind.EVIDENCE))

    async def evidence_for(self, item: VanteId | Relation | StoredRelation) -> list[Evidence]:
        """The evidence an entity (by ID) or a relation rests on, oldest first."""
        return await self._run(_snapshot.evidence_for, item)

    async def list_evidence(
        self,
        *,
        investigation: str | None = None,
        kind: EvidenceKind | None = None,
        limit: int | None = None,
    ) -> list[Evidence]:
        """Stored evidence records, oldest first, optionally filtered by investigation or kind."""
        return await self._run(
            _evidence.list_evidence, investigation=investigation, kind=kind, limit=limit
        )

    async def find_entities(self, entity_type: EntityType, value: str) -> list[StoredEntity]:
        """The entities of a type with this value.

        A hard identifier is matched by its normalized key, so any spelling finds
        it, and there is at most one; an invalid one raises
        `InvalidIdentifierError`. A soft type is matched by its exact value and
        may have several entities.
        """
        return await self._run(_entities.find_entities, entity_type, value)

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
        return await self._run(
            _entities.list_entities,
            entity_type=entity_type,
            query=query,
            investigation=investigation,
            limit=limit,
        )

    async def get_investigation(self, name: str) -> Investigation:
        """The investigation with this name. Raises `UnknownIdError` if there is none."""
        return await self._run(_investigations.read_investigation, name)

    async def investigations(self) -> list[Investigation]:
        """Every investigation in the project, oldest first."""
        return await self._run(_investigations.investigations)

    async def seeds(self, investigation: str) -> list[StoredEntity]:
        """The investigation's seeds, in the order they were added.

        Raises `UnknownIdError` if there is no investigation of that name.
        """
        return await self._run(_investigations.seeds, investigation)

    async def relations_of(self, entity: VanteId) -> list[StoredRelation]:
        """The relations from or to the entity, oldest first."""
        return await self._run(_relations.relations_of, _values.number(entity, IdKind.ENTITY))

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
        return await self._run(
            _relations.neighbors,
            _values.number(entity, IdKind.ENTITY),
            depth=depth,
            direction=direction,
            relation_types=relation_types,
        )

    async def proposed_claim(self, investigation: str, proposal_key: str) -> Claim | None:
        """The claim proposed under `proposal_key` in `investigation`, or `None`."""
        return await self._run(_claims.proposed_claim, investigation, proposal_key)

    async def claim_decision(self, claim: VanteId) -> AuditEntry | None:
        """The audit entry of the analyst's decision on `claim`.

        `None` while the claim is proposed, and for a claim decided before
        vante audited decisions, whose acting investigation is unknown. Raises
        `UnknownIdError` if there is no such claim.
        """
        return await self._run(_claim_decisions.claim_decision, claim)

    async def new_claim_decisions(
        self, investigation: str, *, after: int
    ) -> tuple[int, list[AuditEntry]]:
        """The claim decisions audited since the entry `after`, oldest first, and the ID of the
        newest audit entry, to pass as `after` next time.

        Covers decisions made in `investigation` and, wherever they were made, those on claims
        that originate from it.
        """
        return await self._run(_claim_decisions.new_claim_decisions, investigation, after)

    async def count_claims(self, status: ClaimStatus) -> int:
        """Count project claims in one state without loading their assertions and evidence."""
        return await self._run(_claims.count_claims, status)

    async def claims(self, status: ClaimStatus | None = None) -> list[Claim]:
        """The claims with this status, or all of them, oldest first."""
        return await self._run(_claims.claims, status)

    async def graph_snapshot(
        self, *, relation_types: Collection[RelationType] | None = None
    ) -> GraphSnapshot:
        """Current entities and confirmed relations in one snapshot, without evidence or claims."""
        return await self._run(_snapshot.graph_snapshot, relation_types=relation_types)

    async def completion_items(self, investigation: str) -> CompletionItems:
        """What completions show of the project's entities and claims and of the leads of
        `investigation`, in one snapshot and without loading the records themselves."""
        return await self._run(_snapshot.completion_items, investigation)

    async def list_leads(
        self,
        investigation: str,
        *,
        state: LeadState | Collection[LeadState] | None = None,
    ) -> list[Lead]:
        """Leads of `investigation`, oldest first, optionally filtered by state(s)."""
        return await self._run(_leads.list_leads, investigation, state=state)

    async def count_leads(self, investigation: str) -> Counter[LeadState]:
        """How many leads of `investigation` are in each state, without loading them."""
        return await self._run(_leads.count_leads, investigation)

    async def is_retried_lead(self, lead: VanteId) -> bool:
        """Whether the lead's latest approval came after it failed, not after an interruption.

        Raises `UnknownIdError` if there is no such lead.
        """
        return await self._run(_leads.is_retried_lead, _values.number(lead, IdKind.LEAD))

    async def audit_log(
        self, investigation: str | None = None, *, limit: int | None = None
    ) -> list[AuditEntry]:
        """Audit log entries, oldest first, for `investigation` or the whole project."""
        return await self._run(_audit.audit_log, investigation, limit=limit)

    async def list_usage(
        self, investigation: str, *, lead: VanteId | None = None
    ) -> list[UsageRecord]:
        """LLM token usage records for `investigation`, oldest first, optionally for one `lead`."""
        return await self._run(_usage.list_usage, investigation, lead=lead)

    async def latest_usage_outside_leads(
        self, investigation: str, *, role: str
    ) -> UsageRecord | None:
        """The newest usage record of `role` in `investigation` that belongs to no lead."""
        return await self._run(_usage.latest_usage_outside_leads, investigation, role)

    async def merged_values(self) -> dict[VanteId, str]:
        """Original values of merged-away entities, for reviewing same_as decisions."""
        return await self._run(_entities.merged_values)

    async def snapshot(self) -> Snapshot:
        """Everything in the knowledge base, read in one consistent snapshot, for export."""
        return await self._run(_snapshot.snapshot)

    @override
    async def _run[**P, T](
        self,
        work: Callable[Concatenate[sqlite3.Connection, P], T],
        /,
        *args: P.args,
        **kwargs: P.kwargs,
    ) -> T:
        """Run `work` in a read transaction, so it sees one consistent snapshot."""

        def in_snapshot(conn: sqlite3.Connection) -> T:
            conn.execute("BEGIN")
            try:
                return work(conn, *args, **kwargs)
            finally:
                conn.execute("COMMIT")

        return await self._reader.run(in_snapshot)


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
