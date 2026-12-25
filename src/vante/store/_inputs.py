"""What a claim, a lead, its transitions and a usage record are written from.

`Transaction` takes these values, redacts them and hands them to the domain modules as they are.
"""

from collections.abc import Mapping, Sequence
from dataclasses import KW_ONLY, dataclass, field

from pydantic import JsonValue

from vante.schema import Entity, Scope, VanteId
from vante.store.models import Actor, LeadState, Relation


@dataclass(frozen=True, slots=True)
class NewClaim:
    """What a claim is created from: that `asserts` is true, resting on `evidence`.

    A claimed relation's endpoints are entity IDs or IDs of entity claims, and its types must
    be allowed in a claim: `same_as` is, between two soft entities of the same type. The
    evidence, at least one piece, may come from any investigation in the project.
    `originating_lead` is the lead whose specialist proposes it, in the originating investigation.
    """

    asserts: Entity | Relation
    confidence: float
    rationale: str
    evidence: Sequence[VanteId]
    _: KW_ONLY
    originating_lead: VanteId | None = None


@dataclass(frozen=True, slots=True)
class NewLead:
    """What a lead is created from, by the blackboard, the lead agent or the analyst."""

    specialist: str
    subjects: Sequence[VanteId]
    rationale: str
    proposed_by: Actor
    _: KW_ONLY
    scope: Scope = Scope.PASSIVE
    depth: int = 0


@dataclass(frozen=True, slots=True)
class LeadTransition:
    """A lead's move to `to_state` by `actor`.

    A lead that is done needs a `result_summary` and a failed one an `error`; no other move
    takes either. `details` go into the audit entry.
    """

    to_state: LeadState
    actor: Actor
    _: KW_ONLY
    result_summary: str | None = None
    error: str | None = None
    details: Mapping[str, JsonValue] | None = field(default=None, hash=False)


@dataclass(frozen=True, slots=True, kw_only=True)
class TokenUsage:
    """What one LLM call used, by the counts its provider reported."""

    role: str
    model: str
    """The configured model the call was sent to."""
    returned_model: str | None = None
    """The model the provider reported answering with, if it reported one."""
    endpoint: str | None = None
    """The provider's normalized ``base_url`` the call went to."""
    input_tokens: int | None
    """`None` when the provider didn't report the count (unknown, not zero)."""
    output_tokens: int | None
    """`None` when the provider didn't report the count (unknown, not zero)."""
