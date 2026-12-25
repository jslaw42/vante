"""Writes one checked run into the store, in one transaction."""

from vante.ingest._records import RunRecords
from vante.ingest._run import AdapterRunSummary, AfterIngest
from vante.redaction import redact_url
from vante.schema import (
    ClaimedRelationRecord,
    ClaimRecord,
    Entity,
    EntityRecord,
    EntityType,
    HeaderRecord,
    IdEndpoint,
    RefEndpoint,
    RelationRecord,
    RelationType,
    VanteId,
)
from vante.schema.entities import PLATFORM_DISPLAY_NAMES
from vante.store import (
    AdapterRun,
    ArtifactRef,
    NewClaim,
    Relation,
    Store,
    Transaction,
)

type _Endpoint = RefEndpoint | IdEndpoint
type _AnyRelation = RelationRecord | ClaimedRelationRecord


def run_evidence(
    records: RunRecords, header: HeaderRecord, artifacts: tuple[ArtifactRef, ...]
) -> AdapterRun:
    """The adapter run evidence that everything from the run rests on."""
    run = records.run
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
        outcomes=tuple(records.outcomes.values()),
        subjects=tuple(entity.id for entity in run.inputs),
        artifacts=artifacts,
    )


async def write_records(
    store: Store, records: RunRecords, run: AdapterRun, after: AfterIngest | None
) -> AdapterRunSummary:
    """Store the evidence `run` and everything that rests on it in one transaction."""
    async with store.write() as tx:
        evidence = await tx.record_evidence(run)
        writer = _Writer(
            tx, evidence, records.run.investigation, records.run.manifest.snapshot_attributes
        )
        for entity in records.entities:
            await writer.entity(entity)
        for _, relation in records.relations:
            await tx.upsert_relation(writer.relation(relation), evidence=evidence)
        for claim, entity in records.entity_claims:
            await writer.claim(claim, entity)
        for _, claim, relation in records.relation_claims:
            await writer.claim(claim, relation)
        summary = AdapterRunSummary(
            evidence=evidence,
            new_entities=tuple(writer.new),
            merged_entities=tuple(writer.merged),
            claims=tuple(writer.claims),
            outcomes=tuple(records.outcomes.values()),
        )
        if after is not None:
            await after(tx, summary)
    return summary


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
                    NewClaim(
                        asserts=Relation(RelationType.SAME_AS, stored.id, other),
                        confidence=0.5,
                        rationale=(
                            "The registry record links identifiers held by separate entities."
                        ),
                        evidence=[self._evidence],
                    ),
                    investigation=self._investigation,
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
            NewClaim(
                asserts=assertion,
                confidence=claim.confidence,
                rationale=claim.rationale,
                evidence=[self._evidence],
            ),
            investigation=self._investigation,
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
