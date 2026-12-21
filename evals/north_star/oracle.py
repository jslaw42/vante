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


@dataclass(frozen=True, slots=True)
class Oracle:
    """Decides claims and proposed leads against `truth`."""

    truth: GroundTruth

    def decide_claim(self, claim: Claim, seen: Observation) -> Decision | None:
        """Confirm or reject a proposed claim; `None` while it must wait, or once decided."""
        if claim.status is not ClaimStatus.PROPOSED:
            return None
        asserts = claim.asserts
        if isinstance(asserts, Entity):
            found = truth_of(self.truth, Named.of(asserts))
            if found is None:
                return Decision(Action.REJECT, claim.id, "not in the ground truth")
            return Decision(Action.CONFIRM, claim.id, f"is {found.ref}")
        source, target = (seen.endpoint(end) for end in (asserts.source, asserts.target))
        if Unresolved.PENDING in (source, target):
            return None
        if not isinstance(source, Named) or not isinstance(target, Named):
            return Decision(Action.REJECT, claim.id, "an endpoint was rejected")
        if asserts.type is RelationType.SAME_AS:
            start, end = truth_of(self.truth, source), truth_of(self.truth, target)
            if start is None or start != end:
                return Decision(Action.REJECT, claim.id, "not one entity of the ground truth")
            return Decision(Action.CONFIRM, claim.id, f"both are {start.ref}")
        found = truth_relation(self.truth, asserts.type, source, target)
        if found is None:
            return Decision(Action.REJECT, claim.id, "not in the ground truth")
        return Decision(Action.CONFIRM, claim.id, f"is {found.ref}")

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
