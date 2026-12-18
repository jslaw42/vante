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
as subjects, unless the investigation already has a lead with that specialist and subject set
in any state, or the lead would be deeper than ``blackboard.max_depth``.

Every lead, whoever proposes it, is created through `propose_lead`, which applies the
auto-approve policy in the same transaction.
"""

from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass

from vante.adapters.registry import Registry
from vante.config import AutoApprovePolicy, Config
from vante.container_runner import ContainerCli
from vante.schema import EntityType, Scope, VanteId
from vante.specialists import Specialist, SpecialistCapabilities, specialist_capabilities
from vante.store import Actor, Lead, LeadState, Store, StoredEntity, Transaction
from vante.tools import SettingSource


def auto_approves(policy: AutoApprovePolicy, scope: Scope) -> bool:
    """Whether `policy` approves a lead of `scope` as soon as it is proposed.

    The one place the decision is made, for leads from the blackboard, the lead agent and
    the analyst alike.
    """
    match policy:
        case AutoApprovePolicy.OFF:
            return False
        case AutoApprovePolicy.PASSIVE:
            return scope is Scope.PASSIVE


async def propose_lead(
    tx: Transaction,
    investigation: str,
    *,
    specialist: str,
    subjects: Sequence[VanteId],
    rationale: str,
    scope: Scope,
    proposed_by: Actor,
    depth: int,
    policy: AutoApprovePolicy,
) -> Lead:
    """Create a proposed lead and, if `policy` approves it, approve it as `auto_approve`.

    Both steps and their audit entries are written in `tx`.
    """
    lead = await tx.create_lead(
        investigation,
        specialist=specialist,
        subjects=subjects,
        rationale=rationale,
        scope=scope,
        proposed_by=proposed_by,
        depth=depth,
    )
    if not auto_approves(policy, lead.scope):
        return lead
    return await tx.transition_lead(
        lead.id, LeadState.APPROVED, actor=Actor.AUTO_APPROVE, details={"policy": policy.value}
    )


@dataclass(frozen=True, kw_only=True)
class Blackboard:
    """The blackboard's rule for one investigation's config, specialists and session."""

    specialists: Sequence[SpecialistCapabilities]
    """Every specialist's capabilities; only enabled ones are proposed for."""
    policy: AutoApprovePolicy = AutoApprovePolicy.OFF
    max_depth: int
    """The deepest lead the blackboard proposes; seeds are depth 0."""

    async def propose_for_seeds(
        self, tx: Transaction, investigation: str, seeds: Sequence[StoredEntity]
    ) -> list[Lead]:
        """Propose leads at depth 0 for `seeds`, the seeds just added to `investigation`."""
        return await self._propose(tx, investigation, seeds, depth=0, origin="seeds")

    async def propose_for_run(
        self,
        tx: Transaction,
        investigation: str,
        *,
        adapter: str,
        evidence: VanteId,
        new_entities: Sequence[VanteId],
    ) -> list[Lead]:
        """Propose leads at depth 0 for what an adapter run outside any lead created."""
        entities = [await tx.get_entity(e) for e in new_entities]
        origin = f"{adapter} run {evidence}"
        return await self._propose(tx, investigation, entities, depth=0, origin=origin)

    async def propose_for_lead(self, tx: Transaction, lead: VanteId) -> list[Lead]:
        """Propose leads one hop deeper than `lead` for its new entities."""
        finished = await tx.get_lead(lead)
        entities = await tx.new_entities(lead)
        return await self._propose(
            tx,
            finished.investigation,
            entities,
            depth=finished.depth + 1,
            origin=f"lead {finished.id}",
        )

    async def _propose(
        self,
        tx: Transaction,
        investigation: str,
        entities: Sequence[StoredEntity],
        *,
        depth: int,
        origin: str,
    ) -> list[Lead]:
        if depth > self.max_depth or not entities:
            return []
        proposed: list[Lead] = []
        for capabilities in self.specialists:
            if not capabilities.enabled:
                continue
            accepts = capabilities.effective_accepts
            subjects = list(dict.fromkeys(e for e in entities if e.type in accepts))
            if not subjects:
                continue
            name = capabilities.specialist.name
            ids = [e.id for e in subjects]
            if await tx.leads_with_subjects(investigation, specialist=name, subjects=ids):
                continue
            lead = await propose_lead(
                tx,
                investigation,
                specialist=name,
                subjects=ids,
                rationale=_rationale(subjects, origin),
                scope=capabilities.scope,
                proposed_by=Actor.BLACKBOARD,
                depth=depth,
                policy=self.policy,
            )
            proposed.append(lead)
        return proposed


async def load_blackboard(
    config: Config,
    registry: Registry,
    cli: ContainerCli,
    *,
    specialists: Mapping[str, Specialist] | None = None,
    source: SettingSource | None = None,
    env: Mapping[str, str] | None = None,
    uid: int | None = None,
) -> Blackboard:
    """The blackboard under `config`, with the specialists' capabilities computed now.

    The arguments are `specialist_capabilities`'s. Outside a session nobody has declined a
    pull, so pullable adapters count everywhere (ADR-0023).
    """
    found = await specialist_capabilities(
        config, registry, cli, specialists=specialists, source=source, env=env, uid=uid
    )
    return Blackboard(
        specialists=found,
        policy=config.auto_approve,
        max_depth=config.blackboard.max_depth,
    )


@dataclass(frozen=True, kw_only=True)
class FinishedLead:
    """A lead `finish_lead` marked done or failed, and the leads the blackboard proposed."""

    lead: Lead
    proposals: tuple[Lead, ...]


async def finish_lead(
    store: Store,
    lead: VanteId,
    blackboard: Blackboard,
    *,
    report: str | None = None,
    error: str | None = None,
    actor: Actor = Actor.SYSTEM,
) -> FinishedLead:
    """Mark a running lead done with its `report`, or failed with its `error`, and propose.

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
            lead, state, actor=actor, result_summary=report, error=error
        )
        proposals = await blackboard.propose_for_lead(tx, lead)
    return FinishedLead(lead=finished, proposals=tuple(proposals))


_DISPLAY_NAMES: Mapping[EntityType, str] = {
    EntityType.IP: "IP",
    EntityType.URL: "URL",
}


def _rationale(subjects: Collection[StoredEntity], origin: str) -> str:
    """A short, rule-based reason, such as "200 new Domains from lead l1"."""
    counts = Counter(e.type for e in subjects)
    parts = []
    for entity_type, count in counts.items():
        name = _DISPLAY_NAMES.get(entity_type, entity_type.value.capitalize())
        parts.append(f"{count} new {name}{'' if count == 1 else 's'}")
    listed = parts[0] if len(parts) == 1 else f"{', '.join(parts[:-1])} and {parts[-1]}"
    return f"{listed} from {origin}"
