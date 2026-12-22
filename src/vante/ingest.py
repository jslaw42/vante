"""Ingest: one adapter run's contract records into the store, all or nothing (ADR-0016).

This is the one place adapter output enters the knowledge base, so the
provenance rule (ADR-0003) is enforced here and nowhere else. Every record is
read and checked before anything is written; then the whole adapter run is
written in one store transaction, and every entity, relation and claim from
it rests on one adapter run evidence record that vante builds itself.

The rules, in the order the records meet them:

- The first record is the only header. Its contract version has vante's
  major (ADR-0016), and it names the manifest's adapter and version.
- An entity record's ref is unique in the run, whether it is a fact or a
  claimed entity, and its type is one the manifest produces.
- A snapshot attribute is written only by the adapter whose manifest names it,
  and only as a fact (ADR-0039).
- A relation endpoint is a ref defined anywhere in the run, earlier or later,
  or the vante ID of one of the run's input entities. Any other vante ID is
  refused, so an adapter can't write onto arbitrary entities in the project.
  A fact relation can't point to a claimed entity: a fact can't rest on a
  claim. The relation's entity types must be allowed for its type, as a
  claim for a claimed relation.
- An artifact's file is under the artifact directory, also after following
  symlinks, and its SHA-256 is the declared one.

Artifacts vante captured itself, such as a container adapter's stderr, come
with the run metadata (`RunnerArtifact`). No record declares them, so they are
stored as they are and listed on the evidence after the adapter's own.

A hard identifier that is already known is upserted onto the known entity,
which is the automatic merge of ADR-0008 and ADR-0017.
"""

import asyncio
import hashlib
from collections.abc import (
    AsyncGenerator,
    AsyncIterable,
    Awaitable,
    Callable,
    Iterable,
    Mapping,
    Sequence,
)
from contextlib import aclosing
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from vante.adapters.base import AdapterManifest, InputEntity, redact_url
from vante.errors import VanteError
from vante.redaction import Redactor
from vante.schema import (
    CONTRACT_VERSION,
    ArtifactRecord,
    ClaimedRelationRecord,
    ClaimRecord,
    ContractRecord,
    Entity,
    EntityRecord,
    EntityType,
    HeaderRecord,
    IdEndpoint,
    RefEndpoint,
    RelationRecord,
    RelationType,
    SubjectOutcomeRecord,
    VanteId,
    is_allowed_relation,
)
from vante.schema.entities import PLATFORM_DISPLAY_NAMES
from vante.store import (
    AdapterRun,
    ArtifactChangedError,
    ArtifactRef,
    Relation,
    Store,
    Transaction,
    UnknownIdError,
)

type _Endpoint = RefEndpoint | IdEndpoint
type _AnyRelation = RelationRecord | ClaimedRelationRecord


class IngestError(VanteError):
    """An adapter run's records were refused, so nothing from the run was stored.

    `line` is the 1-based position of the record that broke a rule, which is
    its line in the JSONL output. When the record stream itself failed, it is
    the line the next record would have had.
    """

    def __init__(self, line: int, message: str) -> None:
        super().__init__(f"line {line}: {message}")
        self.line = line
        self.message = message


_REFUSED_WITH_A_SECRET = frozenset({EntityType.PLATFORM, EntityType.ACCOUNT, EntityType.BREACH})
"""Hard types refused, not redacted, when the value holds a configured secret. A redacted
breach name would still be a valid name, so unrelated breaches would merge on it."""


@dataclass(frozen=True, kw_only=True)
class RunnerArtifact:
    """An artifact vante itself captured from an adapter run, such as a container's stderr.

    The adapter didn't declare it, so ingest doesn't check it against a record: it is
    stored as it is and listed on the run's evidence after the adapter's own artifacts.
    """

    content: bytes
    media_type: str

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.content).hexdigest()


@dataclass(frozen=True, kw_only=True)
class AdapterRunMetadata:
    """What the runner knows about one adapter run, beyond the records it returned.

    With the header record it becomes the run's adapter run evidence.
    `command` is the `docker run` command line of a container adapter or the
    request a native adapter made, and must not contain credentials. `endpoint`
    is the API a native adapter queried; ingest redacts its userinfo and query
    string before storing it (ADR-0014). `image_digest` is `None` for a native
    adapter. `artifacts` are the ones vante captured itself (`RunnerArtifact`).
    `snapshot_owners` are other adapters' snapshot attributes, by entity type and
    name, with the adapter that owns each: a run that returns one is refused.
    """

    manifest: AdapterManifest
    inputs: Sequence[InputEntity]
    investigation: str
    started_at: datetime
    ended_at: datetime
    command: str
    egress: str
    endpoint: str | None
    image_digest: str | None
    exit_status: int
    artifacts: Sequence[RunnerArtifact] = ()
    snapshot_owners: Mapping[tuple[EntityType, str], str] = field(default_factory=dict)


@dataclass(frozen=True, kw_only=True)
class AdapterRunSummary:
    """What one ingested adapter run added to the knowledge base.

    `new_entities` were created by the run. `merged_entities` already existed:
    a hard identifier the run returned was merged into them. Both are in the
    order the run first returned them. `claims` are the claims it proposed,
    including identity conflicts between registry matches.
    """

    evidence: VanteId
    new_entities: tuple[VanteId, ...]
    merged_entities: tuple[VanteId, ...]
    claims: tuple[VanteId, ...]
    outcomes: tuple[SubjectOutcomeRecord, ...] = ()


type AfterIngest = Callable[[Transaction, AdapterRunSummary], Awaitable[None]]
"""More writes that belong with an ingested run, such as the blackboard's proposals."""


async def ingest(
    store: Store,
    run: AdapterRunMetadata,
    records: AsyncIterable[ContractRecord] | Iterable[ContractRecord],
    *,
    artifact_dir: Path,
    after: AfterIngest | None = None,
) -> AdapterRunSummary:
    """Check one adapter run's records, then store them with the run's evidence in one go.

    `records` is what the adapter returned, header first, and `artifact_dir`
    is the directory it wrote its artifacts to. Raises `IngestError`, having
    written nothing, if the record stream fails or any record breaks a rule.
    Stored artifact files are content-addressed and may outlive a transaction
    that fails after them, but nothing in the database refers to them then.
    `after`, if given, runs in the same transaction once the run is stored, so
    its writes commit or roll back with the run's. Ingest itself proposes no leads.
    """
    try:
        batch = _Batch(run, store.redactor)
        async with aclosing(_numbered(records)) as numbered:
            async for line, record in numbered:
                batch.add(line, record)
        if batch.header is None:
            raise IngestError(1, "no records; the output must start with a header record")
        await batch.check_relations(store)
        files = await asyncio.to_thread(batch.check_artifacts, artifact_dir)
        return await batch.write(store, batch.header, files, after)
    except IngestError as error:
        redacted = store.redactor.redact_text(error.message)
        if redacted != error.message:
            raise IngestError(error.line, redacted) from None
        raise


async def _numbered(
    records: AsyncIterable[ContractRecord] | Iterable[ContractRecord],
) -> AsyncGenerator[tuple[int, ContractRecord]]:
    """Each record with its line number. A stream that fails raises `IngestError`.

    An async generator that ingest stops reading early, because a record broke
    a rule, is closed so the adapter run stops too.
    """
    line = 0
    stream: AsyncIterable[ContractRecord] = (
        records if isinstance(records, AsyncIterable) else _async(records)
    )
    try:
        async for record in stream:
            line += 1
            yield line, record
    except Exception as error:  # chained, not logged: vante's own runs pass finished records
        raise IngestError(line + 1, f"the adapter run failed: {error}") from error
    finally:
        if isinstance(stream, AsyncGenerator):
            await stream.aclose()


async def _async(records: Iterable[ContractRecord]) -> AsyncGenerator[ContractRecord]:
    for record in records:
        yield record


@dataclass(frozen=True)
class _Ref:
    """Where a ref is defined and what it names."""

    line: int
    type: EntityType
    claimed: bool
    key: str | None
    """The entity's normalized key, `None` for a soft type."""


@dataclass
class _Batch:
    """One adapter run's records: checked as they are added, then written together."""

    run: AdapterRunMetadata
    redactor: Redactor
    header: HeaderRecord | None = None
    outcomes: dict[VanteId, SubjectOutcomeRecord] = field(default_factory=dict)
    refs: dict[str, _Ref] = field(default_factory=dict)
    entities: list[EntityRecord] = field(default_factory=list)
    relations: list[tuple[int, RelationRecord]] = field(default_factory=list)
    entity_claims: list[tuple[ClaimRecord, EntityRecord]] = field(default_factory=list)
    relation_claims: list[tuple[int, ClaimRecord, ClaimedRelationRecord]] = field(
        default_factory=list
    )
    artifacts: list[tuple[int, ArtifactRecord]] = field(default_factory=list)

    def add(self, line: int, record: ContractRecord) -> None:
        """Take the next record, checking what can be checked without the rest of the run."""
        if line == 1 and not isinstance(record, HeaderRecord):
            raise IngestError(line, f"the first record must be a header record, not {record.kind}")
        match record:
            case HeaderRecord():
                if self.header is not None:
                    raise IngestError(line, "a second header record; a run has exactly one")
                self._check_header(line, record)
                self.header = record
            case EntityRecord():
                self._define(line, record, claimed=False)
                self.entities.append(record)
            case RelationRecord():
                self.relations.append((line, record))
            case ClaimRecord():
                match record.asserts:
                    case EntityRecord() as entity:
                        self._define(line, entity, claimed=True)
                        self.entity_claims.append((record, entity))
                    case ClaimedRelationRecord() as relation:
                        self.relation_claims.append((line, record, relation))
            case SubjectOutcomeRecord():
                if record.subject not in {e.id for e in self.run.inputs}:
                    raise IngestError(line, f"{record.subject} is not an input entity of this run")
                if record.subject in self.outcomes:
                    raise IngestError(line, f"duplicate outcome for {record.subject}")
                self.outcomes[record.subject] = record
            case ArtifactRecord():
                self.artifacts.append((line, record))

    def _check_header(self, line: int, header: HeaderRecord) -> None:
        # Only the major version decides (ADR-0016). A newer minor that uses a
        # record or field this vante doesn't know already failed validation.
        major, _ = _version(header.contract_version)
        ours_major, _ = _version(CONTRACT_VERSION)
        if major != ours_major:
            raise IngestError(
                line,
                f"contract version {header.contract_version} is not supported; "
                f"this vante reads contract version {ours_major}.x",
            )
        manifest = self.run.manifest
        if (header.adapter.name, header.adapter.version) != (manifest.name, manifest.version):
            raise IngestError(
                line,
                f"the header names adapter {header.adapter.name} {header.adapter.version}, "
                f"but the manifest is {manifest.name} {manifest.version}",
            )

    def _define(self, line: int, entity: EntityRecord, *, claimed: bool) -> None:
        if entity.type in _REFUSED_WITH_A_SECRET or entity.identifiers:
            # Case folding can hide an echoed secret from the store's redactor.
            values = (
                (*entity.identifiers, *entity.normalized_identifiers)
                if entity.identifiers
                else (entity.value, entity.normalized_key or "")
            )
            if any(self.redactor.redact_text(v) != v for v in values):
                raise IngestError(line, "an identifier contains a configured secret")
        if entity.ref in self.refs:
            raise IngestError(
                line,
                f"the ref {entity.ref!r} is already defined on line {self.refs[entity.ref].line}",
            )
        manifest = self.run.manifest
        if entity.type not in manifest.produces:
            raise IngestError(
                line,
                f"the {manifest.name} adapter's manifest doesn't produce {entity.type} entities",
            )
        for name in entity.attributes:
            owner = self.run.snapshot_owners.get((entity.type, name))
            if owner is not None:
                raise IngestError(
                    line,
                    f"{name!r} is a snapshot attribute of the {owner} adapter; "
                    "no other adapter may write it",
                )
            if claimed and name in manifest.snapshot_attributes:
                # Confirming the claim would store the value where no later run replaces it.
                raise IngestError(line, f"{name!r} is a snapshot attribute, so it can't be claimed")
        self.refs[entity.ref] = _Ref(line, entity.type, claimed, entity.normalized_key)

    async def check_relations(self, store: Store) -> None:
        """Check every relation's endpoints and types, now that every ref is known."""
        inputs = {entity.id for entity in self.run.inputs}

        async def endpoint(
            line: int, endpoint: _Endpoint, *, in_claim: bool
        ) -> tuple[EntityType, str | None]:
            """The endpoint's entity type and normalized key."""
            if isinstance(endpoint, IdEndpoint):
                if endpoint.id not in inputs:
                    raise IngestError(
                        line, f"{endpoint.id} is not an input entity of this adapter run"
                    )
                try:
                    stored = await store.get_entity(endpoint.id)
                    return stored.type, stored.normalized_key
                except UnknownIdError:
                    raise IngestError(
                        line, f"input entity {endpoint.id} is not in the store"
                    ) from None
            defined = self.refs.get(endpoint.ref)
            if defined is None:
                raise IngestError(line, f"no entity record has the ref {endpoint.ref!r}")
            if defined.claimed and not in_claim:
                raise IngestError(
                    line,
                    f"{endpoint.ref!r} is a claimed entity (line {defined.line}); "
                    "a fact can't rest on a claim",
                )
            return defined.type, defined.key

        relations: list[tuple[int, _AnyRelation, bool]] = [
            (line, relation, False) for line, relation in self.relations
        ]
        relations += [(line, relation, True) for line, _, relation in self.relation_claims]
        for line, relation, in_claim in relations:
            source, source_key = await endpoint(line, relation.source, in_claim=in_claim)
            target, target_key = await endpoint(line, relation.target, in_claim=in_claim)
            if not is_allowed_relation(relation.type, source, target, in_claim=in_claim):
                raise IngestError(line, f"{relation.type} is not allowed from {source} to {target}")
            if relation.type is RelationType.SAME_AS and relation.source == relation.target:
                raise IngestError(line, "same_as needs two different entities")
            if relation.type is RelationType.SUBDOMAIN_OF and not _is_under(source_key, target_key):
                # Unlike resolves_to, the meaning is in the names, so check it.
                raise IngestError(line, f"{source_key} is not a name under {target_key}")

    def check_artifacts(self, artifact_dir: Path) -> list[Path]:
        """The file of each artifact record, checked against its declared SHA-256."""
        root = artifact_dir.resolve()
        files: list[Path] = []
        for line, artifact in self.artifacts:
            file = (root / artifact.path).resolve()
            if not file.is_relative_to(root):
                raise IngestError(
                    line, f"artifact {artifact.path!r} is outside the artifact directory"
                )
            if not file.is_file():
                raise IngestError(
                    line, f"artifact {artifact.path!r} is not a file in the artifact directory"
                )
            actual = _sha256(file)
            if actual != artifact.sha256:
                raise IngestError(
                    line,
                    f"the SHA-256 of artifact {artifact.path!r} is {actual}, "
                    f"not {artifact.sha256} as declared",
                )
            files.append(file)
        return files

    async def write(
        self, store: Store, header: HeaderRecord, files: list[Path], after: AfterIngest | None
    ) -> AdapterRunSummary:
        """Store the artifacts, then everything else in one transaction."""
        # One artifact per stored content: two files with the same bytes (before or after
        # redaction) become one artifact reference (ADR-0014).
        stored_artifacts: dict[str, ArtifactRef] = {}
        for (line, artifact), file in zip(self.artifacts, files, strict=True):
            try:
                stored_sha = await store.put_artifact_file(file, expected_sha256=artifact.sha256)
            except ArtifactChangedError as error:
                raise IngestError(
                    line, f"artifact {artifact.path!r} changed while it was stored"
                ) from error
            stored_artifacts.setdefault(stored_sha, ArtifactRef(stored_sha, artifact.media_type))
        for artifact in self.run.artifacts:
            stored_sha = await store.put_artifact(artifact.content)
            stored_artifacts.setdefault(stored_sha, ArtifactRef(stored_sha, artifact.media_type))
        async with store.write() as tx:
            evidence = await tx.record_evidence(
                self._evidence(header, tuple(stored_artifacts.values()))
            )
            writer = _Writer(
                tx, evidence, self.run.investigation, self.run.manifest.snapshot_attributes
            )
            for entity in self.entities:
                await writer.entity(entity)
            for _, relation in self.relations:
                await tx.upsert_relation(writer.relation(relation), evidence=evidence)
            for claim, entity in self.entity_claims:
                await writer.claim(claim, entity)
            for _, claim, relation in self.relation_claims:
                await writer.claim(claim, relation)
            summary = AdapterRunSummary(
                evidence=evidence,
                new_entities=tuple(writer.new),
                merged_entities=tuple(writer.merged),
                claims=tuple(writer.claims),
                outcomes=tuple(self.outcomes.values()),
            )
            if after is not None:
                await after(tx, summary)
        return summary

    def _evidence(self, header: HeaderRecord, artifacts: tuple[ArtifactRef, ...]) -> AdapterRun:
        run = self.run
        return AdapterRun(
            investigation=run.investigation,
            adapter=header.adapter.name,
            adapter_version=header.adapter.version,
            contract_version=header.contract_version,
            image_digest=run.image_digest,
            command=run.command,
            started_at=run.started_at,
            ended_at=run.ended_at,
            egress=run.egress,
            endpoint=None if run.endpoint is None else redact_url(run.endpoint),
            exit_status=run.exit_status,
            outcomes=tuple(self.outcomes.values()),
            subjects=tuple(entity.id for entity in run.inputs),
            artifacts=artifacts,
        )


class _Writer:
    """Writes one adapter run's knowledge on its evidence, resolving refs as it goes."""

    def __init__(
        self,
        tx: Transaction,
        evidence: VanteId,
        investigation: str,
        snapshot_attributes: frozenset[str],
    ) -> None:
        self._tx = tx
        self._evidence = evidence
        self._investigation = investigation
        self._snapshot_attributes = snapshot_attributes
        self._ids: dict[str, VanteId] = {}
        self.new: dict[VanteId, None] = {}
        self.merged: dict[VanteId, None] = {}
        self.claims: list[VanteId] = []

    async def entity(self, record: EntityRecord) -> None:
        if record.identifiers:
            stored, conflicts = await self._tx.upsert_registry_entity(
                record, evidence=self._evidence, snapshot_attributes=self._snapshot_attributes
            )
            for other in conflicts:
                claim = await self._tx.propose_claim(
                    Relation(RelationType.SAME_AS, stored.id, other),
                    investigation=self._investigation,
                    confidence=0.5,
                    rationale="The registry record links identifiers held by separate entities.",
                    evidence=[self._evidence],
                )
                if claim.id not in self.claims:
                    self.claims.append(claim.id)
        else:
            stored = await self._tx.upsert_entity(
                _entity(record),
                evidence=self._evidence,
                snapshot_attributes=self._snapshot_attributes,
            )
        self._ids[record.ref] = stored.id
        if stored.id not in self.new and stored.id not in self.merged:
            # The run's evidence was recorded in this transaction, so an entity
            # resting on nothing else was created by this upsert.
            known = stored.evidence != (self._evidence,)
            (self.merged if known else self.new)[stored.id] = None

    def relation(self, record: _AnyRelation) -> Relation:
        """The relation a record names, with refs resolved to entity or claim IDs."""
        return Relation(
            record.type,
            self._resolve(record.source),
            self._resolve(record.target),
            record.attributes,
        )

    async def claim(
        self, claim: ClaimRecord, asserts: EntityRecord | ClaimedRelationRecord
    ) -> None:
        assertion = (
            _entity(asserts) if isinstance(asserts, EntityRecord) else self.relation(asserts)
        )
        if (
            isinstance(assertion, Relation)
            and assertion.type is RelationType.SAME_AS
            and assertion.source == assertion.target
        ):
            # Two distinct refs can now resolve to one registry owner.
            return
        proposed = await self._tx.propose_claim(
            assertion,
            investigation=self._investigation,
            confidence=claim.confidence,
            rationale=claim.rationale,
            evidence=[self._evidence],
        )
        if isinstance(asserts, EntityRecord):
            self._ids[asserts.ref] = proposed.id
        self.claims.append(proposed.id)

    def _resolve(self, endpoint: _Endpoint) -> VanteId:
        return endpoint.id if isinstance(endpoint, IdEndpoint) else self._ids[endpoint.ref]


def _entity(record: EntityRecord) -> Entity:
    """The entity an entity record names, without its ref."""
    value, attributes = record.value, record.attributes
    if record.type in (EntityType.PLATFORM, EntityType.ACCOUNT):
        value = record.normalized_key or value
        if record.type is EntityType.PLATFORM and value in PLATFORM_DISPLAY_NAMES:
            attributes = {**attributes, "display_name": PLATFORM_DISPLAY_NAMES[value]}
    return Entity(type=record.type, value=value, attributes=attributes)


def _sha256(file: Path) -> str:
    with file.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _version(text: str) -> tuple[int, int]:
    major, _, minor = text.partition(".")
    return int(major), int(minor)


def _is_under(name: str | None, parent: str | None) -> bool:
    """Whether the domain `name` is a strict subdomain of `parent`, at any depth."""
    return name is not None and parent is not None and name.endswith(f".{parent}")
