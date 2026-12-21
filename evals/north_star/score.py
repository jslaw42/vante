"""Scoring a run against the ground truth: coverage, false findings, decisions, leads and usage.

Each ground-truth entity and relation is one of:

- **fact**: in the knowledge base on an adapter run's evidence of its own;
- **confirmed**: in the knowledge base only because the analyst confirmed a claim (or said so);
- **proposed**: asserted by a claim still awaiting a decision;
- **missing**: none of these.

Separately:

- a **false fact** is a relation an adapter recorded about a ground-truth entity, at either
  end, that the ground truth doesn't list;
- a **false claim** is a claim, decided or not, that asserts something the ground truth
  doesn't hold;
- a **false merge** is a confirmed same_as whose merged entity isn't exactly one
  ground-truth entity, or any entity that conflates several, however it was merged.
"""

from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum

from evals.north_star.ground_truth import GroundTruth, TruthEntity, TruthRelation
from evals.north_star.observation import Named, Observation
from evals.north_star.oracle import truth_of, truth_relation
from vante.schema import Entity, RelationType, VanteId
from vante.store import (
    Actor,
    Claim,
    ClaimStatus,
    LeadState,
    Relation,
    StoredEntity,
    StoredRelation,
)
from vante.store.models import CLAIM_CONFIRMED, CLAIM_REJECTED
from vante.usage import Tokens, by_adapter, by_role, totals


class Status(StrEnum):
    """How far a run got with one ground-truth entity or relation."""

    FACT = "fact"
    CONFIRMED = "confirmed"
    PROPOSED = "proposed"
    MISSING = "missing"


@dataclass(frozen=True, slots=True)
class Coverage:
    """One ground-truth entity or relation, its status and what matched it."""

    ref: str
    required: bool
    status: Status
    found: tuple[str, ...] = ()
    """The entities, relations or claims that gave it its status."""


@dataclass(frozen=True, slots=True)
class Finding:
    """One false fact, false claim, false merge or oracle decision."""

    id: str
    text: str
    detail: str = ""


@dataclass(frozen=True, slots=True)
class AdapterUse:
    """One adapter's runs in the investigation and the subjects it couldn't complete."""

    adapter: str
    runs: int
    subjects: int
    failed: tuple[str, ...]
    rate_limited: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class TokenUse:
    """One role's LLM calls and tokens; a count is `None` when no call reported it."""

    role: str
    calls: int
    input: int | None
    output: int | None
    total: int | None
    partial: bool
    """Whether some calls didn't report a count, so the sums are lower bounds."""


@dataclass(frozen=True)
class Scorecard:
    """A run's score against the ground truth."""

    investigation: str
    entities: tuple[Coverage, ...]
    relations: tuple[Coverage, ...]
    false_facts: tuple[Finding, ...]
    false_claims: tuple[Finding, ...]
    false_merges: tuple[Finding, ...]
    decisions: tuple[Finding, ...]
    leads: Mapping[str, int]
    adapters: tuple[AdapterUse, ...]
    tokens: tuple[TokenUse, ...]
    adapter_errors: tuple[Finding, ...] = ()
    summary: Mapping[str, Mapping[str, int]] = field(init=False)
    """Required entities and relations counted by status."""

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "summary",
            {
                "entities": _count(self.entities),
                "relations": _count(self.relations),
            },
        )


def _count(coverage: Iterable[Coverage]) -> dict[str, int]:
    counts = Counter(c.status for c in coverage if c.required)
    return {status.value: counts[status] for status in Status}


_DECISIONS = {
    CLAIM_CONFIRMED: "confirmed",
    CLAIM_REJECTED: "rejected",
    f"lead_{LeadState.APPROVED.value}": "approved",
    f"lead_{LeadState.DISMISSED.value}": "dismissed",
}


def score(
    truth: GroundTruth, seen: Observation, reasons: Mapping[VanteId, str] | None = None
) -> Scorecard:
    """Score what `seen` holds against `truth`. `reasons` explains oracle decisions by subject."""
    return _Scoring(truth, seen).scorecard(reasons or {})


class _Scoring:
    def __init__(self, truth: GroundTruth, seen: Observation) -> None:
        self.truth = truth
        self.seen = seen
        self.claimed_entities: defaultdict[VanteId, set[VanteId]] = defaultdict(set)
        self.claimed_relations: defaultdict[tuple[str, VanteId, VanteId], set[VanteId]] = (
            defaultdict(set)
        )
        # Each soft entity starts as its own row. A same_as citation supports the
        # merge, but cannot demote an adapter-created row to a confirmed claim.
        merged = Counter(seen.snapshot.redirects.values())
        confirmed = Counter(
            seen.current(c.fact)
            for c in seen.snapshot.claims
            if isinstance(c.asserts, Entity) and isinstance(c.fact, VanteId)
        )
        for claim in seen.snapshot.claims:
            if claim.status is not ClaimStatus.CONFIRMED:
                continue
            if isinstance(claim.fact, VanteId):
                current = seen.current(claim.fact)
                if isinstance(claim.asserts, Relation) and confirmed[current] < merged[current] + 1:
                    continue
                self.claimed_entities[current].update(claim.evidence)
            elif isinstance(claim.fact, StoredRelation):
                self.claimed_relations[self._key(claim.fact)].update(claim.evidence)

    def scorecard(self, reasons: Mapping[VanteId, str]) -> Scorecard:
        seen = self.seen
        return Scorecard(
            investigation=seen.investigation,
            entities=tuple(self._entity(e) for e in self.truth.scored_entities),
            relations=tuple(self._relation(r) for r in self.truth.relations),
            false_facts=tuple(self._false_facts()),
            false_claims=tuple(
                Finding(str(c.id), self._describe(c), c.status.value)
                for c in seen.snapshot.claims
                if not self._true(c)
            ),
            false_merges=tuple(self._false_merges()),
            decisions=tuple(self._decisions(reasons)),
            leads=_leads(seen),
            adapters=_adapters(seen),
            tokens=_tokens(seen),
        )

    def _key(self, relation: StoredRelation) -> tuple[str, VanteId, VanteId]:
        current = self.seen.current
        return (relation.type.value, current(relation.source), current(relation.target))

    def _is_fact(self, evidence: Iterable[VanteId], claimed: set[VanteId]) -> bool:
        """Whether an adapter run supports it beyond what confirmed claims cited."""
        return any(e in self.seen.adapter_evidence and e not in claimed for e in evidence)

    def _named(self, entity: VanteId) -> Named | None:
        found = self.seen.entity(entity)
        return None if found is None else Named.of(found)

    def _entity(self, truth: TruthEntity) -> Coverage:
        matched = [e for e in self.seen.snapshot.entities if _is(truth, Named.of(e))]
        facts = [
            e for e in matched if self._is_fact(e.evidence, self.claimed_entities.get(e.id, set()))
        ]
        if facts or matched:
            status = Status.FACT if facts else Status.CONFIRMED
            return Coverage(truth.ref, truth.required, status, _ids(facts or matched))
        proposed = [
            c
            for c in self._proposed()
            if isinstance(c.asserts, Entity) and _is(truth, Named.of(c.asserts))
        ]
        return self._unstored(truth.ref, truth.required, proposed)

    def _relation(self, truth: TruthRelation) -> Coverage:
        matched = [r for r in self.seen.snapshot.relations if self._stored_is(truth, r)]
        facts = [
            r
            for r in matched
            if self._is_fact(r.evidence, self.claimed_relations.get(self._key(r), set()))
        ]
        if facts or matched:
            status = Status.FACT if facts else Status.CONFIRMED
            found = tuple(_relation_id(r) for r in facts or matched)
            return Coverage(truth.ref, truth.required, status, found)
        proposed = [
            c
            for c in self._proposed()
            if isinstance(c.asserts, Relation) and self._claimed_is(truth, c.asserts)
        ]
        return self._unstored(truth.ref, truth.required, proposed)

    def _unstored(self, ref: str, required: bool, proposed: list[Claim]) -> Coverage:
        if proposed:
            return Coverage(ref, required, Status.PROPOSED, tuple(str(c.id) for c in proposed))
        return Coverage(ref, required, Status.MISSING)

    def _proposed(self) -> Iterable[Claim]:
        return (c for c in self.seen.snapshot.claims if c.status is ClaimStatus.PROPOSED)

    def _stored_is(self, truth: TruthRelation, relation: StoredRelation) -> bool:
        source, target = self._named(relation.source), self._named(relation.target)
        return relation.type is truth.type and _both(truth, source, target)

    def _claimed_is(self, truth: TruthRelation, relation: Relation) -> bool:
        source, target = (self.seen.claimed(e) for e in (relation.source, relation.target))
        return relation.type is truth.type and _both(truth, source, target)

    def _false_facts(self) -> Iterable[Finding]:
        for relation in self.seen.snapshot.relations:
            claimed = self.claimed_relations.get(self._key(relation), set())
            if not self._is_fact(relation.evidence, claimed):
                continue  # Only a confirmed claim supports it: it is judged as a claim.
            source, target = self._named(relation.source), self._named(relation.target)
            if source is None or target is None:
                continue
            if not any(self.truth.match(n.type, n.value, n.identifiers) for n in (source, target)):
                continue
            if truth_relation(self.truth, relation.type, source, target) is None:
                yield Finding(_relation_id(relation), f"{source} {relation.type.value} {target}")

    def _true(self, claim: Claim) -> bool:
        asserts = claim.asserts
        if isinstance(asserts, Entity):
            return truth_of(self.truth, Named.of(asserts)) is not None
        resolve = self.seen.original if asserts.type is RelationType.SAME_AS else self.seen.claimed
        source, target = (resolve(e) for e in (asserts.source, asserts.target))
        if source is None or target is None:
            return False
        if asserts.type is RelationType.SAME_AS:
            start = truth_of(self.truth, source)
            return start is not None and start == truth_of(self.truth, target)
        return truth_relation(self.truth, asserts.type, source, target) is not None

    def _describe(self, claim: Claim) -> str:
        asserts = claim.asserts
        if isinstance(asserts, Entity):
            return str(Named.of(asserts))
        ends = []
        for end in (asserts.source, asserts.target):
            named = (
                self.seen.original(end)
                if asserts.type is RelationType.SAME_AS
                else self.seen.claimed(end)
            )
            ends.append(f"{end} ({named})" if named is not None else str(end))
        return f"{ends[0]} {asserts.type.value} {ends[1]}"

    def _false_merges(self) -> Iterable[Finding]:
        for claim in self.seen.snapshot.claims:
            asserts = claim.asserts
            if (
                claim.status is ClaimStatus.CONFIRMED
                and isinstance(asserts, Relation)
                and asserts.type is RelationType.SAME_AS
                and not self._true(claim)
            ):
                yield Finding(str(claim.id), self._describe(claim), "confirmed same_as")
        for entity in self.seen.snapshot.entities:
            several = self.truth.match(entity.type, entity.value, entity.identifiers)
            if len(several) > 1:
                refs = ", ".join(t.ref for t in several)
                yield Finding(str(entity.id), str(Named.of(entity)), f"conflates {refs}")

    def _decisions(self, reasons: Mapping[VanteId, str]) -> Iterable[Finding]:
        for entry in self.seen.audit:
            decided = _DECISIONS.get(entry.action)
            if entry.actor is not Actor.ANALYST or decided is None or entry.subject is None:
                continue
            reason = reasons.get(entry.subject)
            if reason is None:
                given = entry.details.get("reason")
                reason = given if isinstance(given, str) else ""
            yield Finding(str(entry.subject), decided, reason)


def _is(truth: TruthEntity, named: Named | None) -> bool:
    return named is not None and truth.matches(named.type, named.value, named.identifiers)


def _both(truth: TruthRelation, source: Named | None, target: Named | None) -> bool:
    return _is(truth.source, source) and _is(truth.target, target)


def _ids(entities: Iterable[StoredEntity]) -> tuple[str, ...]:
    return tuple(str(e.id) for e in entities)


def _relation_id(relation: StoredRelation) -> str:
    return f"{relation.source} {relation.type.value} {relation.target}"


def _leads(seen: Observation) -> dict[str, int]:
    counts = Counter(lead.state for lead in seen.leads)
    return {state.value: counts[state] for state in LeadState}


def _adapters(seen: Observation) -> tuple[AdapterUse, ...]:
    return tuple(
        AdapterUse(
            adapter=name,
            runs=usage.runs,
            subjects=len(usage.subjects),
            failed=tuple(sorted(map(str, usage.failed))),
            rate_limited=tuple(sorted(map(str, usage.rate_limited))),
        )
        for name, usage in by_adapter(seen.adapter_runs)
    )


def _tokens(seen: Observation) -> tuple[TokenUse, ...]:
    rows = [*by_role(seen.usage), ("total", totals(seen.usage))]
    return tuple(
        TokenUse(
            role=role,
            calls=sums.calls,
            input=_known(sums.input),
            output=_known(sums.output),
            total=_known(sums.total),
            partial=sums.partial,
        )
        for role, sums in rows
    )


def _known(tokens: Tokens) -> int | None:
    return None if tokens.unknown else tokens.count
