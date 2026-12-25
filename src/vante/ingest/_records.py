"""The records of one adapter run, checked one by one as they arrive."""

from dataclasses import dataclass, field

from vante.ingest._run import AdapterRunMetadata, IngestError
from vante.redaction import Redactor
from vante.schema import (
    CONTRACT_VERSION,
    ArtifactRecord,
    ClaimedRelationRecord,
    ClaimRecord,
    ContractRecord,
    EntityRecord,
    EntityType,
    HeaderRecord,
    RelationRecord,
    SubjectOutcomeRecord,
    VanteId,
)

_REFUSED_WITH_A_SECRET = frozenset({EntityType.PLATFORM, EntityType.ACCOUNT, EntityType.BREACH})
"""Hard types refused, not redacted, when the value holds a configured secret. A redacted
breach name would still be a valid name, so unrelated breaches would merge on it."""


@dataclass(frozen=True)
class DefinedRef:
    """Where a ref is defined and what it names."""

    line: int
    type: EntityType
    claimed: bool
    key: str | None
    """The entity's normalized key, `None` for a soft type."""


@dataclass
class RunRecords:
    """One adapter run's records, each checked as it is added as far as it can be on its own."""

    run: AdapterRunMetadata
    redactor: Redactor
    header: HeaderRecord | None = None
    outcomes: dict[VanteId, SubjectOutcomeRecord] = field(default_factory=dict)
    refs: dict[str, DefinedRef] = field(default_factory=dict)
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
                self._add_header(line, record)
            case EntityRecord():
                self._define(line, record, claimed=False)
                self.entities.append(record)
            case RelationRecord():
                self.relations.append((line, record))
            case ClaimRecord():
                self._add_claim(line, record)
            case SubjectOutcomeRecord():
                self._add_outcome(line, record)
            case ArtifactRecord():
                self.artifacts.append((line, record))

    def _add_header(self, line: int, header: HeaderRecord) -> None:
        if self.header is not None:
            raise IngestError(line, "a second header record; a run has exactly one")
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
        self.header = header

    def _add_claim(self, line: int, claim: ClaimRecord) -> None:
        match claim.asserts:
            case EntityRecord() as entity:
                self._define(line, entity, claimed=True)
                self.entity_claims.append((claim, entity))
            case ClaimedRelationRecord() as relation:
                self.relation_claims.append((line, claim, relation))

    def _add_outcome(self, line: int, outcome: SubjectOutcomeRecord) -> None:
        if outcome.subject not in {e.id for e in self.run.inputs}:
            raise IngestError(line, f"{outcome.subject} is not an input entity of this run")
        if outcome.subject in self.outcomes:
            raise IngestError(line, f"duplicate outcome for {outcome.subject}")
        self.outcomes[outcome.subject] = outcome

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
        self.refs[entity.ref] = DefinedRef(line, entity.type, claimed, entity.normalized_key)


def _version(text: str) -> tuple[int, int]:
    major, _, minor = text.partition(".")
    return int(major), int(minor)
