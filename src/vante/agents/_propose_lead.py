"""`propose_lead`: how the lead agent asks for a specialist to run (ADR-0022, ADR-0033)."""

from collections.abc import Sequence

from langchain_core.tools import BaseTool, StructuredTool
from pydantic import BaseModel, ConfigDict, Field

from vante.agents.langchain_tools import tool_error, tool_payload
from vante.blackboard import propose_lead as blackboard_propose_lead
from vante.blackboard import scope_refusal
from vante.lead_scope import classify_lead
from vante.schema import IdKind, InvalidVanteIdError, VanteId, parse_id
from vante.specialists import SpecialistCapabilities
from vante.store import Actor, Lead, NewLead, Store, StoredEntity, StoreError, UnknownIdError


class _ProposeLeadArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    specialist: str = Field(
        description="Name of an enabled specialist to run (e.g. 'infra-mapper')."
    )
    subjects: list[str] = Field(
        description=("One or more entity vante IDs (e.g. ['e1']) of types the specialist accepts.")
    )
    rationale: str = Field(
        description="Why this lead is worth running; cite relevant entity, evidence or lead IDs."
    )


def build_propose_lead_tool(
    *,
    store: Store,
    investigation: str,
    capabilities: Sequence[SpecialistCapabilities],
    allow_active: bool,
    recorded: list[Lead],
) -> BaseTool:
    by_name = {cap.specialist.name: cap for cap in capabilities}
    enabled_names = sorted(cap.specialist.name for cap in capabilities if cap.enabled)

    async def propose_lead_tool(specialist: str, subjects: list[str], rationale: str) -> str:
        cap = by_name.get(specialist)
        if cap is None:
            known = ", ".join(enabled_names) if enabled_names else "none"
            raise tool_error(f"unknown specialist {specialist!r}; enabled specialists: {known}")
        if not cap.enabled:
            reason = cap.disabled_reason or "unavailable"
            raise tool_error(f"specialist {specialist!r} is disabled: {reason}")
        cleaned_rationale = rationale.strip()
        if not cleaned_rationale:
            raise tool_error("rationale must not be blank")
        if not subjects:
            raise tool_error("subjects must contain at least one entity ID")

        resolved = await _resolve_propose_subjects(store, subjects, cap)
        prior_leads = await store.list_leads(investigation)
        try:
            async with store.write() as tx:
                # Per adapter and subject, against the subject hosts now (ADR-0033).
                classified = classify_lead(
                    cap.proposal_adapters(allow_active=allow_active),
                    resolved,
                    await tx.subject_hosts(),
                    allow_active=allow_active,
                )
                explanation = classified.explanation()
                if not classified.subjects:
                    raise tool_error(f"no subject is left for {specialist!r}. {explanation}")
                lead = await blackboard_propose_lead(
                    tx,
                    investigation,
                    NewLead(
                        specialist=specialist,
                        subjects=[entity.id for entity in classified.subjects],
                        rationale=(
                            cleaned_rationale
                            if explanation is None
                            else f"{cleaned_rationale} {explanation}"
                        ),
                        scope=classified.scope,
                        proposed_by=Actor.LEAD_AGENT,
                        depth=_proposal_depth(prior_leads, classified.subjects),
                    ),
                    allow_active=allow_active,
                )
        except (StoreError, ValueError) as error:
            raise tool_error(str(error)) from None

        recorded.append(lead)
        payload: dict[str, object] = {
            "id": str(lead.id),
            "specialist": lead.specialist,
            "subjects": [str(eid) for eid in lead.subjects],
            "scope": lead.scope.value,
            "state": lead.state.value,
            "depth": lead.depth,
            "rationale": lead.rationale,
        }
        held = scope_refusal(lead.scope, allow_active=allow_active)
        if held is not None:
            payload["held"] = held
        if explanation is not None:
            payload["left_off"] = explanation
        return tool_payload(payload)

    return StructuredTool.from_function(
        coroutine=propose_lead_tool,
        name="propose_lead",
        description=(
            "Propose a new lead for an enabled specialist against one or more subject entities. "
            "Every lead you propose waits for analyst approval. "
            "Only the lead dispatcher runs approved leads."
        ),
        args_schema=_ProposeLeadArgs,
        handle_tool_error=True,
        handle_validation_error=True,
    )


async def _resolve_propose_subjects(
    store: Store,
    raw_ids: Sequence[str],
    cap: SpecialistCapabilities,
) -> list[StoredEntity]:
    resolved: list[StoredEntity] = []
    seen: set[VanteId] = set()
    accepts = cap.effective_accepts
    accepts_label = ", ".join(sorted(t.value for t in accepts)) or "none"

    for raw in raw_ids:
        try:
            parsed = parse_id(raw, IdKind.ENTITY)
        except InvalidVanteIdError as error:
            raise tool_error(str(error)) from None
        try:
            entity = await store.get_entity(parsed)
        except UnknownIdError:
            raise tool_error(f"unknown entity {raw!r}") from None
        if entity.type not in accepts:
            raise tool_error(
                f"specialist {cap.specialist.name!r} accepts {accepts_label}, "
                f"not {entity.type.value} ({entity.id})"
            )
        if entity.id not in seen:
            seen.add(entity.id)
            resolved.append(entity)
    return resolved


def _proposal_depth(
    leads: Sequence[Lead],
    subjects: Sequence[StoredEntity],
) -> int:
    """Compute hop depth from seeds: 0 for seeds/external entities, or `parent.depth + 1`
    when a subject's earliest evidence came from an existing lead's run (ADR-0023)."""
    run_depth: dict[VanteId, int] = {}
    for lead in leads:
        for ev_id in lead.runs:
            run_depth[ev_id] = lead.depth
    depth = 0
    for entity in subjects:
        if entity.evidence:
            first_ev = min(entity.evidence, key=lambda eid: eid.number)
            parent = run_depth.get(first_ev)
            if parent is not None:
                depth = max(depth, parent + 1)
    return depth
