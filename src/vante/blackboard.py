"""The blackboard's lead proposals and the auto-approve policy (ADR-0022, ADR-0023, ADR-0027).

The blackboard proposes leads by a fixed rule, with no LLM, at three moments:

- when seeds are added to an investigation (`Blackboard.propose_for_seeds`), for every seed
  new to the investigation, even one the project already knew (ADR-0027);
- after an adapter run outside any lead, such as ``vante dev run``
  (`Blackboard.propose_for_run`), for the entities the run created;
- when a lead finishes, done or failed (`finish_lead`), for the lead's new entities: those
  whose first evidence is a run from any attempt of the lead.

An adapter run inside a lead proposes nothing by itself. Each time, for every enabled
specialist, the entities of the types it accepts for proposing become **one** lead with them
as subjects, leaving out entities that are already subjects of a lead of that specialist in
the investigation, in any state. The lead is classified per adapter and subject
(`vante.lead_scope`, ADR-0033): in an investigation without active scope, a subject left with
no adapter stays out too, and the rationale says why. Nothing is proposed when no subject is
left, or when the lead would be deeper than ``blackboard.max_depth``. So a failed lead that is
retried proposes only what its failed attempt didn't, and a dismissed lead's subjects stay
dismissed.

A specialist's definition can narrow this (ADR-0038). One that is `proposed_for` seeds is proposed
only for new seeds. When a specialist's `results_propose` is false, its finished leads propose
nothing, and neither does a run outside any lead that does what it would do: one of its adapters
on a subject it accepts.

Every lead, whoever proposes it, is created through `propose_lead`, which applies the
auto-approve policy only to blackboard proposals (ADR-0034).
"""

from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass

from vante.config import AutoApprovePolicy, Config
from vante.lead_scope import ALLOW_ACTIVE_HINT, LeadScope, classify_lead
from vante.schema import EntityType, Scope, VanteId
from vante.specialists import (
    AdapterEnvironment,
    Specialist,
    SpecialistCapabilities,
    specialist_capabilities,
)
from vante.store import (
    Actor,
    Claim,
    Lead,
    LeadState,
    LeadTransition,
    NewLead,
    Store,
    StoredEntity,
    Transaction,
)
from vante.tools import SettingSource


def scope_refusal(scope: Scope, *, allow_active: bool) -> str | None:
    """Why the investigation scope doesn't permit a lead of `scope`, or `None` when it does.

    The one place the investigation scope is decided (ADR-0031), for approval by the policy
    or the analyst, manual runs and dispatch alike.
    """
    if scope is Scope.ACTIVE and not allow_active:
        return f"active scope isn't permitted in this investigation ({ALLOW_ACTIVE_HINT})"
    return None


def hold_reason(lead: Lead, current: LeadScope, *, allow_active: bool) -> str | None:
    """Why `lead` must go back for review before it is approved or starts, or `None`.

    `current` is the lead classified now, under `allow_active` (ADR-0033). A lead approved as
    active is held once the investigation no longer permits active scope. A lead approved as
    passive that is active now, because the analyst enabled active scope, an adapter became
    active or a URL's host became a subject host, is held even when the investigation
    permits it: nobody approved the wider collection (ADR-0031). So is a lead with no
    adapter left for any subject.
    """
    if lead.scope is Scope.ACTIVE:
        refusal = scope_refusal(Scope.ACTIVE, allow_active=allow_active)
        if refusal is not None:
            return refusal
    if not current.subjects:
        return f"no adapter is left for its subjects. {current.explanation()}"
    if lead.scope is Scope.PASSIVE and current.scope is Scope.ACTIVE:
        since = "approved" if lead.state is LeadState.APPROVED else "proposed"
        return (
            f"specialist {lead.specialist!r} widened from passive to active scope "
            f"since {lead.id} was {since} "
            f"({current.active_pairs()}); review it again"
        )
    return None


def auto_approves(policy: AutoApprovePolicy, scope: Scope, *, allow_active: bool) -> bool:
    """Whether `policy` approves a lead of `scope` as soon as it is proposed.

    Only blackboard proposals within the investigation scope are eligible.
    """
    if scope_refusal(scope, allow_active=allow_active) is not None:
        return False
    match policy:
        case AutoApprovePolicy.OFF:
            return False
        case AutoApprovePolicy.PASSIVE:
            return scope is Scope.PASSIVE
        case AutoApprovePolicy.ON:
            return True


async def propose_lead(
    tx: Transaction,
    investigation: str,
    lead: NewLead,
    *,
    policy: AutoApprovePolicy = AutoApprovePolicy.OFF,
    allow_active: bool = False,
) -> Lead:
    """Create a proposed lead and, if `policy` approves it, approve it as `auto_approve`.

    `allow_active` is the investigation scope: a lead outside it stays proposed. Both steps
    and their audit entries are written in `tx`.
    """
    proposed = await tx.create_lead(investigation, lead)
    if proposed.proposed_by is not Actor.BLACKBOARD or not auto_approves(
        policy, proposed.scope, allow_active=allow_active
    ):
        return proposed
    return await tx.transition_lead(
        proposed.id,
        LeadTransition(LeadState.APPROVED, Actor.AUTO_APPROVE, details={"policy": policy.value}),
    )


@dataclass(frozen=True, kw_only=True)
class FinishedRun:
    """A stored adapter run outside any lead: what ran on what, and what it created."""

    adapter: str
    subjects: Sequence[StoredEntity]
    evidence: VanteId
    new_entities: Sequence[VanteId]


@dataclass(frozen=True, kw_only=True)
class _Occasion:
    """What the blackboard proposes leads after: the entities it brought, and how far they are
    from the seeds."""

    entities: Sequence[StoredEntity]
    origin: str
    """Where the entities come from, as a lead's rationale names it."""
    depth: int = 0
    from_seeds: bool = False


@dataclass(frozen=True, kw_only=True)
class Blackboard:
    """The blackboard's rule for one investigation's config, specialists and session."""

    specialists: Sequence[SpecialistCapabilities]
    """Every specialist's capabilities; only enabled ones are proposed for."""
    policy: AutoApprovePolicy
    max_depth: int
    """The deepest lead the blackboard proposes; seeds are depth 0."""
    allow_active: bool = False
    """The investigation scope: whether it permits active collection (ADR-0031)."""

    @classmethod
    def from_config(
        cls, config: Config, specialists: Sequence[SpecialistCapabilities]
    ) -> "Blackboard":
        """The blackboard under `config`'s policy and depth cap, for `specialists`."""
        return cls(
            specialists=specialists,
            policy=config.auto_approve,
            max_depth=config.blackboard.max_depth,
            allow_active=config.allow_active,
        )

    async def propose_for_seeds(
        self, tx: Transaction, investigation: str, seeds: Sequence[StoredEntity]
    ) -> list[Lead]:
        """Propose leads at depth 0 for `seeds`, the seeds just added to `investigation`."""
        # A seed is new to the investigation, not always to the project (ADR-0027).
        occasion = _Occasion(entities=seeds, origin="new seeds", from_seeds=True)
        return await self._propose(tx, investigation, occasion)

    async def propose_for_run(
        self, tx: Transaction, investigation: str, run: FinishedRun
    ) -> list[Lead]:
        """Propose leads at depth 0 for what `run`, outside any lead, created."""
        types = {s.type for s in run.subjects}
        if any(run.adapter in s.adapters and types & s.accepts for s in self._without_follow_ups()):
            return []
        entities = [await tx.get_entity(e) for e in run.new_entities]
        occasion = _Occasion(entities=entities, origin=f"{run.adapter} run {run.evidence}")
        return await self._propose(tx, investigation, occasion)

    async def propose_for_lead(self, tx: Transaction, lead: VanteId) -> list[Lead]:
        """Propose leads one hop deeper than `lead` for its new entities, unless its
        specialist's results propose nothing."""
        finished = await tx.get_lead(lead)
        if any(s.name == finished.specialist for s in self._without_follow_ups()):
            return []
        occasion = _Occasion(
            entities=await tx.new_entities_of_lead(lead),
            origin=f"lead {finished.id}",
            depth=finished.depth + 1,
        )
        return await self._propose(tx, finished.investigation, occasion)

    def _without_follow_ups(self) -> list[Specialist]:
        """The specialists whose results propose nothing, enabled or not: being disabled doesn't
        change what their searches find."""
        return [c.specialist for c in self.specialists if not c.specialist.results_propose]

    async def _propose(
        self, tx: Transaction, investigation: str, occasion: _Occasion
    ) -> list[Lead]:
        entities = occasion.entities
        if occasion.depth > self.max_depth or not entities:
            return []
        hosts = await tx.subject_hosts()
        proposed: list[Lead] = []
        for capabilities in self.specialists:
            if not capabilities.enabled:
                continue
            if capabilities.specialist.proposed_for == "seeds" and not occasion.from_seeds:
                continue
            name = capabilities.specialist.name
            accepts = capabilities.effective_accepts
            taken = await tx.lead_subjects_of_specialist(investigation, specialist=name)
            subjects = list(
                {e.id: e for e in entities if e.type in accepts and e.id not in taken}.values()
            )
            classified = classify_lead(
                capabilities.proposal_adapters(allow_active=self.allow_active),
                subjects,
                hosts,
                allow_active=self.allow_active,
            )
            if not classified.subjects:
                continue
            rationale = _rationale(
                classified.subjects, occasion.origin, entities_new=not occasion.from_seeds
            )
            explanation = classified.explanation()
            lead = await propose_lead(
                tx,
                investigation,
                NewLead(
                    specialist=name,
                    subjects=[e.id for e in classified.subjects],
                    rationale=rationale if explanation is None else f"{rationale}. {explanation}",
                    scope=classified.scope,
                    proposed_by=Actor.BLACKBOARD,
                    depth=occasion.depth,
                ),
                policy=self.policy,
                allow_active=self.allow_active,
            )
            proposed.append(lead)
        return proposed


async def load_blackboard(
    environment: AdapterEnvironment,
    *,
    specialists: Mapping[str, Specialist] | None = None,
    source: SettingSource | None = None,
) -> Blackboard:
    """The blackboard under the environment's config, with the specialists' capabilities
    computed now.

    The arguments are `specialist_capabilities`'s. Outside a session nobody has declined a
    pull, so pullable adapters count everywhere (ADR-0023).
    """
    found = await specialist_capabilities(environment, specialists=specialists, source=source)
    return Blackboard.from_config(environment.config, found)


@dataclass(frozen=True, kw_only=True)
class FinishedLead:
    """A lead `finish_lead` marked done or failed, and the leads the blackboard proposed."""

    lead: Lead
    proposals: tuple[Lead, ...]
    claims: tuple[Claim, ...] = ()


async def finish_lead(
    store: Store,
    lead: VanteId,
    blackboard: Blackboard,
    *,
    report: str | None = None,
    error: str | None = None,
) -> FinishedLead:
    """Mark a running lead done with its `report`, or failed with its `error`, as vante
    (`system`), and propose.

    One transaction holds the lead's new state, its report or error, the blackboard's
    proposals from the lead's new entities, their auto-approvals and every audit entry
    (ADR-0022), so a report turn afterwards sees the new leads. Pass exactly one of `report`
    and `error`.
    """
    if (report is None) == (error is None):
        raise ValueError("finishing a lead takes a report or an error, not both or neither")
    state = LeadState.DONE if report is not None else LeadState.FAILED
    async with store.write() as tx:
        finished = await tx.transition_lead(
            lead,
            LeadTransition(state, Actor.SYSTEM, result_summary=report, error=error),
        )
        proposals = await blackboard.propose_for_lead(tx, lead)
        claims = await tx.take_claim_notices(lead)
    return FinishedLead(lead=finished, proposals=tuple(proposals), claims=tuple(claims))


_DISPLAY_NAMES: Mapping[EntityType, str] = {
    EntityType.IP: "IP",
    EntityType.URL: "URL",
}


def _rationale(subjects: Collection[StoredEntity], origin: str, *, entities_new: bool) -> str:
    """A short, rule-based reason, such as "200 new Domains from lead l1", or, when the
    entities aren't all new to the project, "1 Domain from new seeds"."""
    counts = Counter(e.type for e in subjects)
    new = "new " if entities_new else ""
    parts = []
    for entity_type, count in counts.items():
        name = _DISPLAY_NAMES.get(entity_type, entity_type.value.capitalize())
        parts.append(f"{count} {new}{name}{'' if count == 1 else 's'}")
    listed = parts[0] if len(parts) == 1 else f"{', '.join(parts[:-1])} and {parts[-1]}"
    return f"{listed} from {origin}"
