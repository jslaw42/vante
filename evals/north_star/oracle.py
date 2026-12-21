"""The oracle analyst: the eval's stand-in for the analyst, deciding from the ground truth.

It confirms a claim that matches the ground truth and rejects the rest. It approves a
proposed lead whose subjects are all in the ground truth and dismisses the rest, including
one the investigation scope doesn't permit. A claim about another claim waits until that
claim is decided.
"""

from dataclasses import dataclass
from enum import StrEnum

from evals.north_star.ground_truth import GroundTruth, TruthEntity, TruthRelation
from evals.north_star.observation import Named, Observation, Unresolved
from vante.blackboard import scope_refusal
from vante.schema import Entity, RelationType, VanteId
from vante.store import Claim, ClaimStatus, Lead, LeadState


class Action(StrEnum):
    """What the oracle does with a claim or a lead: the session command it types."""

    CONFIRM = "confirm"
    REJECT = "reject"
    APPROVE = "approve"
    DISMISS = "dismiss"


@dataclass(frozen=True, slots=True)
class Decision:
    """One oracle decision on a claim or a lead, and why."""

    action: Action
    subject: VanteId
    reason: str

    @property
    def command(self) -> str:
        """The session command that carries the decision out, as the analyst would type it."""
        if self.action is Action.REJECT:
            return f"/reject {self.subject} -- {self.reason}"
        return f"/{self.action.value} {self.subject}"


def truth_of(truth: GroundTruth, named: Named) -> TruthEntity | None:
    """The one ground-truth entity `named` is, or `None` when it is none or several."""
    found = truth.match(named.type, named.value, named.identifiers)
    return found[0] if len(found) == 1 else None


def truth_relation(
    truth: GroundTruth, relation_type: RelationType, source: Named, target: Named
) -> TruthRelation | None:
    """The ground-truth relation `source -[relation_type]-> target` is, if any."""
    for start in truth.match(source.type, source.value, source.identifiers):
        for end in truth.match(target.type, target.value, target.identifiers):
            found = truth.relation(relation_type, start, end)
            if found is not None:
                return found
    return None


def claim_match(
    truth: GroundTruth, claim: Claim, seen: Observation
) -> TruthEntity | TruthRelation | None:
    """Match the assertion independently of whether it is ready for review."""
    asserts = claim.asserts
    if isinstance(asserts, Entity):
        return truth_of(truth, Named.of(asserts))
    merge = asserts.type is RelationType.SAME_AS

    def resolve(end: VanteId) -> Named | None:
        if merge and claim.status is ClaimStatus.CONFIRMED:
            original = seen.original(end, claim.id)
            entry = seen.confirmations.get(claim.id)
            if (
                original is not None
                and end in seen.merged_values
                and (entry is None or "identifiers" not in entry.details)
                and not truth.match(original.type, original.value, ())
            ):
                # Before the audit retained identifiers per endpoint, a registry
                # name absent from the ground truth could only match by moved ID.
                survivor = seen.entity(end)
                if survivor is not None:
                    return Named(original.type, original.value, survivor.identifiers)
            return original
        return seen.claimed(end)

    source, target = resolve(asserts.source), resolve(asserts.target)
    if source is None or target is None:
        return None
    if merge:
        start = truth_of(truth, source)
        return start if start == truth_of(truth, target) else None
    return truth_relation(truth, asserts.type, source, target)


@dataclass(frozen=True, slots=True)
class Oracle:
    """Decides claims and proposed leads against `truth`."""

    truth: GroundTruth

    def decide_claim(self, claim: Claim, seen: Observation) -> Decision | None:
        """Confirm or reject a proposed claim; `None` while it must wait, or once decided."""
        if claim.status is not ClaimStatus.PROPOSED:
            return None
        asserts = claim.asserts
        if not isinstance(asserts, Entity):
            ends = [seen.endpoint(end) for end in (asserts.source, asserts.target)]
            if Unresolved.PENDING in ends:
                return None
            if Unresolved.REJECTED in ends:
                return Decision(Action.REJECT, claim.id, "an endpoint was rejected")
        match = claim_match(self.truth, claim, seen)
        merge = asserts.type is RelationType.SAME_AS
        if match is None:
            reason = "not one entity of the ground truth" if merge else "not in the ground truth"
            return Decision(Action.REJECT, claim.id, reason)
        verb = "both are" if merge else "is"
        return Decision(Action.CONFIRM, claim.id, f"{verb} {match.ref}")

    def decide_lead(self, lead: Lead, seen: Observation, *, allow_active: bool) -> Decision | None:
        """Approve or dismiss a proposed lead; `None` for a lead in any other state."""
        if lead.state is not LeadState.PROPOSED:
            return None
        refusal = scope_refusal(lead.scope, allow_active=allow_active)
        if refusal is not None:
            return Decision(Action.DISMISS, lead.id, refusal)
        outside = [str(s) for s in lead.subjects if not self._known(seen, s)]
        if outside:
            return Decision(
                Action.DISMISS, lead.id, f"not in the ground truth: {', '.join(outside)}"
            )
        return Decision(Action.APPROVE, lead.id, "every subject is in the ground truth")

    def _known(self, seen: Observation, subject: VanteId) -> bool:
        entity = seen.entity(subject)
        if entity is None:
            return False
        return bool(self.truth.match(entity.type, entity.value, entity.identifiers))
