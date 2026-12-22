"""The values the store takes and returns. None of them knows about SQL."""

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import NamedTuple

from pydantic import JsonValue

from vante.errors import VanteError
from vante.schema import Entity, EntityType, RelationType, Scope, SubjectOutcomeRecord, VanteId


class StoreError(VanteError):
    """A write would break a rule of the knowledge base, or the database can't be used."""


class UnknownIdError(StoreError, LookupError):
    """No entity, evidence, claim, lead or investigation exists under the given ID or name."""


class ArtifactChangedError(StoreError):
    """A file stored as an artifact no longer has the SHA-256 it was checked with."""


class InvalidTransitionError(StoreError):
    """A lead cannot move directly from its current state to the requested state."""


@dataclass(frozen=True, slots=True)
class Investigation:
    """An investigation registered in the store, which evidence can name."""

    name: str
    created_at: datetime
    purpose: str = ""
    brief: str | None = None
    brief_updated_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class AnalystInput:
    """Evidence that the analyst stated something, such as a seed or a confirmation."""

    investigation: str
    description: str


@dataclass(frozen=True, slots=True)
class ArtifactRef:
    """An artifact an adapter run captured: its SHA-256 and media type."""

    sha256: str
    media_type: str


@dataclass(frozen=True, slots=True, kw_only=True)
class AdapterRun:
    """Evidence that one adapter run returned what rests on it (ADR-0016).

    vante, not the adapter, fills this in. `command` describes what ran: the
    `docker run` command line of a container adapter, or the request a native
    adapter made. `egress` names the route its traffic took, such as `direct`
    or a proxy, and must not contain credentials. `endpoint` is the API a
    native adapter queried, if any. Times must carry a time zone.
    """

    investigation: str
    adapter: str
    adapter_version: str
    contract_version: str
    image_digest: str | None
    command: str
    started_at: datetime
    ended_at: datetime
    egress: str
    endpoint: str | None
    exit_status: int
    artifacts: tuple[ArtifactRef, ...] = ()
    outcomes: tuple[SubjectOutcomeRecord, ...] = ()
    """The subjects the run reported as failed, rate limited or incomplete, with the source's
    total when it has more matches than the run read; the others completed."""
    subjects: tuple[VanteId, ...] = ()
    """The input entities the run was asked about; empty for a run recorded before vante
    kept them."""


type EvidenceRecord = AdapterRun | AnalystInput
"""What a piece of evidence records. A third kind, the note, comes later."""


class EvidenceKind(StrEnum):
    """The kinds of evidence record stored in the knowledge base."""

    ADAPTER_RUN = "adapter_run"
    ANALYST_INPUT = "analyst_input"


@dataclass(frozen=True, slots=True)
class Evidence:
    """A stored evidence record and the vante ID it is cited by."""

    id: VanteId
    recorded_at: datetime
    record: EvidenceRecord

    @property
    def kind(self) -> EvidenceKind:
        """`adapter_run` or `analyst_input`."""
        return (
            EvidenceKind.ADAPTER_RUN
            if isinstance(self.record, AdapterRun)
            else EvidenceKind.ANALYST_INPUT
        )


@dataclass(frozen=True, slots=True)
class AttributeSnapshot:
    """The newest answer one adapter gave for an entity's snapshot attributes (ADR-0039).

    `observed_at` is when the adapter run in `evidence` started, so it never makes an
    answer look newer than it is. `names` are all the attributes the run answered for,
    sorted; one the entity doesn't have had no value then. They are empty if the adapter
    stopped naming snapshot attributes in a newer release.
    """

    adapter: str
    observed_at: datetime
    evidence: VanteId
    names: tuple[str, ...]

    @property
    def age_key(self) -> tuple[datetime, int]:
        """Orders snapshots oldest first; of two runs at one time, the later stored is newer."""
        return self.observed_at, self.evidence.number

    def is_newer_than(self, other: "AttributeSnapshot") -> bool:
        """Whether this answer replaces `other`, an earlier one from the same adapter."""
        return self.age_key > other.age_key


@dataclass(frozen=True, slots=True)
class StoredEntity:
    """An entity in the knowledge base, with the evidence it rests on.

    `attributes` include the current snapshot attributes; `snapshots` say which those
    are and when each adapter observed them, oldest first.
    """

    id: VanteId
    type: EntityType
    value: str
    normalized_key: str | None
    attributes: dict[str, JsonValue] = field(hash=False)
    evidence: tuple[VanteId, ...]
    identifiers: tuple[str, ...] = ()
    snapshots: tuple[AttributeSnapshot, ...] = ()


@dataclass(frozen=True, slots=True)
class SeedAddition:
    """What `Transaction.seed` did: the seed's current entity and whether it is new."""

    entity: StoredEntity
    added: bool
    """False when the entity already was a seed of the investigation, so nothing was written."""


@dataclass(frozen=True, slots=True)
class Relation:
    """A relation to store or to claim: `source -[type]-> target`.

    A relation is identified by its type, source and target; storing the
    same three again adds evidence to the stored one.
    """

    type: RelationType
    source: VanteId
    target: VanteId
    attributes: dict[str, JsonValue] = field(default_factory=dict, hash=False)


@dataclass(frozen=True, slots=True)
class StoredRelation:
    """A relation in the knowledge base, with the evidence it rests on."""

    type: RelationType
    source: VanteId
    target: VanteId
    attributes: dict[str, JsonValue] = field(hash=False)
    evidence: tuple[VanteId, ...]


@dataclass(frozen=True, slots=True)
class MergePreview:
    """What confirming the same_as `claim` would do (ADR-0017), for the analyst to approve.

    `survivor` is the older entity, which keeps its ID. `merged` is the entity whose ID
    becomes a redirect to it, or `None` when earlier merges already made them one.
    `evidence` is what the survivor gains: the merged entity's evidence and the claim's.
    `relations` are the merged entity's relations, which move to the survivor.
    Confirming checks this preview against the store and refuses if it changed.
    """

    claim: VanteId
    survivor: StoredEntity
    merged: StoredEntity | None
    evidence: tuple[VanteId, ...]
    relations: tuple[StoredRelation, ...]
    survivor_relations: tuple[StoredRelation, ...] = ()

    @property
    def redirect(self) -> tuple[VanteId, VanteId] | None:
        """The merged-away ID and the surviving ID it will resolve to, if anything merges."""
        return None if self.merged is None else (self.merged.id, self.survivor.id)


class ClaimStatus(StrEnum):
    """Where a claim is in its life: proposed, then confirmed or rejected by the analyst."""

    PROPOSED = "proposed"
    CONFIRMED = "confirmed"
    REJECTED = "rejected"


@dataclass(frozen=True, slots=True)
class Claim:
    """An entity or relation inferred rather than read, which is a fact only once confirmed.

    A claimed relation's endpoints are entity IDs or the IDs of entity claims.
    `fact` is what confirming the claim made: the entity's ID (for `same_as`,
    the surviving entity's), or the stored relation. It is `None` until then.
    `originating_investigation` is the investigation that proposed the claim,
    which need not be one that supplied its evidence; it is `None` for a claim
    stored before vante recorded it, whose origin is unknown. `decided_at` is
    when the analyst confirmed or rejected it, `None` while it is proposed.
    """

    id: VanteId
    asserts: Entity | Relation
    confidence: float
    rationale: str
    evidence: tuple[VanteId, ...]
    status: ClaimStatus
    fact: VanteId | StoredRelation | None
    originating_investigation: str | None
    decided_at: datetime | None
    originating_lead: VanteId | None = None


class ProposalOutcome(StrEnum):
    """What proposing a claim did: stored a new claim, or returned one already stored."""

    NEW = "new"
    """A new proposed claim was stored."""
    RETRY = "retry"
    """The proposal key already named this claim, whatever was decided since."""
    EQUIVALENT = "equivalent"
    """An equivalent claim, proposed or decided, was reused under the new key."""


@dataclass(frozen=True, slots=True)
class ClaimProposal:
    """The claim a proposal returned, as stored, and whether the proposal stored it."""

    claim: Claim
    outcome: ProposalOutcome


class Direction(StrEnum):
    """Which way a neighborhood traversal follows directed relations."""

    OUT = "out"
    IN = "in"
    BOTH = "both"


@dataclass(frozen=True, slots=True)
class Subgraph:
    """The neighborhood reached around one entity (ADR-0012).

    `root` is the resolved starting entity. `entities` and `relations` are
    oldest first; `distances` maps each entity in `entities` to its shortest
    hop count from `root` (`distances[root.id] == 0`).
    """

    root: StoredEntity
    entities: tuple[StoredEntity, ...]
    distances: dict[VanteId, int] = field(hash=False)
    relations: tuple[StoredRelation, ...]


@dataclass(frozen=True, slots=True)
class GraphSnapshot:
    """Current entities and confirmed relations at one moment, oldest first (ADR-0003)."""

    entities: tuple[StoredEntity, ...]
    relations: tuple[StoredRelation, ...]


class Actor(StrEnum):
    """Who performed an audited action in a project (ADR-0001)."""

    ANALYST = "analyst"
    AUTO_APPROVE = "auto_approve"
    LEAD_AGENT = "lead_agent"
    BLACKBOARD = "blackboard"
    SYSTEM = "system"


class LeadState(StrEnum):
    """Where a lead is in its lifecycle (ADR-0007, ADR-0023)."""

    PROPOSED = "proposed"
    APPROVED = "approved"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    DISMISSED = "dismissed"


@dataclass(frozen=True, slots=True, kw_only=True)
class Lead:
    """A proposed or executed specialist step against one or more subject entities (ADR-0023)."""

    id: VanteId
    investigation: str
    specialist: str
    subjects: tuple[VanteId, ...]
    rationale: str
    scope: Scope
    proposed_by: Actor
    depth: int
    state: LeadState
    result_summary: str | None = None
    error: str | None = None
    runs: tuple[VanteId, ...] = ()
    reported_at: datetime | None = None
    created_at: datetime
    updated_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None


CLAIM_CONFIRMED = "claim_confirmed"
"""The audit action of the analyst confirming a claim, in the acting investigation."""
CLAIM_REJECTED = "claim_rejected"
"""The audit action of the analyst rejecting a claim, in the acting investigation."""


@dataclass(frozen=True, slots=True, kw_only=True)
class AuditEntry:
    """One append-only audit log record (ADR-0001)."""

    id: int
    recorded_at: datetime
    investigation: str | None
    actor: Actor
    action: str
    subject: VanteId | None = None
    details: dict[str, JsonValue] = field(default_factory=dict, hash=False)


def is_token_count(value: object) -> bool:
    """Whether `value` is a token count a usage record can hold: a non-negative integer."""
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


@dataclass(frozen=True, slots=True, kw_only=True)
class UsageRecord:
    """One LLM call's token counts recorded against an investigation and optional lead."""

    id: int
    recorded_at: datetime
    investigation: str
    lead: VanteId | None
    role: str
    model: str
    """The configured model the call was sent to."""
    returned_model: str | None
    """The model the provider reported answering with, or `None` if it reported none."""
    endpoint: str | None
    """The provider's normalized ``base_url`` the call went to; `None` when not recorded."""
    input_tokens: int | None
    """`None` when the provider didn't report the count (unknown, not zero)."""
    output_tokens: int | None
    """`None` when the provider didn't report the count (unknown, not zero)."""


@dataclass(frozen=True, slots=True)
class Snapshot:
    """Everything in the knowledge base at one moment, for export.

    `seeds` maps each investigation's name to its seeds' entity IDs in the
    order they were added, following redirects. `entities` holds only current
    entities; `redirects` maps each merged-away entity ID to the entity it was
    merged into. `run_leads` maps adapter run evidence IDs to the IDs of the
    leads that produced them. Every list is oldest first.
    """

    investigations: list[Investigation]
    seeds: dict[str, list[VanteId]]
    entities: list[StoredEntity]
    redirects: dict[VanteId, VanteId]
    relations: list[StoredRelation]
    evidence: list[Evidence]
    run_leads: dict[VanteId, VanteId]
    claims: list[Claim]


class EntityItem(NamedTuple):
    """What completions show of an entity."""

    id: VanteId
    type: EntityType
    value: str


class LeadItem(NamedTuple):
    """What completions show of a lead."""

    id: VanteId
    state: LeadState
    specialist: str


class ClaimItem(NamedTuple):
    """What completions show of a claim."""

    id: VanteId
    status: ClaimStatus


@dataclass(frozen=True, slots=True)
class CompletionItems:
    """What completions offer, oldest first: the project's current entities and its claims, and
    one investigation's leads."""

    entities: tuple[EntityItem, ...]
    leads: tuple[LeadItem, ...]
    claims: tuple[ClaimItem, ...]
