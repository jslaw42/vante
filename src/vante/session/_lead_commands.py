"""The commands that list, decide and start leads."""

from typing import TYPE_CHECKING

from rich.table import Table
from rich.text import Text

from vante.blackboard import scope_refusal
from vante.config import AutoApprovePolicy
from vante.lead_scope import lead_scope
from vante.leads import (
    LeadDecisions,
    RunConditions,
    RunRefusedError,
    approve_leads,
    create_manual_run,
    dismiss_leads,
)
from vante.schema import IdKind, Scope
from vante.session._command_helpers import (
    SUBJECT_PREVIEW_LIMIT,
    format_subjects,
    investigation_scope,
    load_entities,
    parse_id_arguments,
)
from vante.session._rendering import redact
from vante.store import Actor, Lead, LeadState

if TYPE_CHECKING:
    from vante.session._session import Session

LEAD_STATE_ORDER = (
    LeadState.PROPOSED,
    LeadState.APPROVED,
    LeadState.RUNNING,
    LeadState.DONE,
    LeadState.FAILED,
    LeadState.DISMISSED,
)
_OPEN_LEAD_STATES = frozenset(
    {LeadState.PROPOSED, LeadState.APPROVED, LeadState.RUNNING, LeadState.FAILED}
)

# The words a command accepts as its argument, with their completion summaries.
LEAD_FILTERS = {
    word: f"Show {word} leads" for word in (*(s.value for s in LEAD_STATE_ORDER), "open", "all")
}
AUTO_POLICIES = {
    AutoApprovePolicy.OFF.value: "Require review",
    AutoApprovePolicy.PASSIVE.value: "Approve passive leads",
    AutoApprovePolicy.ON.value: "Approve every permitted lead",
}


async def leads_command(session: "Session", args: list[str]) -> bool:
    state_filter: LeadState | frozenset[LeadState] | None = None
    label = ""
    if args:
        raw = args[0].lower()
        if raw == "open":
            state_filter = _OPEN_LEAD_STATES
            label = "open "
        elif raw != "all":
            try:
                state_filter = LeadState(raw)
                label = f"{state_filter.value} "
            except ValueError:
                valid = ", ".join(LEAD_FILTERS)
                session.echo(
                    f"Unknown lead state {args[0]!r}; use one of: {valid}",
                    style="red",
                )
                return True
    leads = await session.store.list_leads(session.investigation, state=state_filter)
    if not leads:
        session.echo(f"No {label}leads.")
        return True

    entities = await load_entities(
        session.store, (eid for lead in leads for eid in lead.subjects[:SUBJECT_PREVIEW_LIMIT])
    )

    table = Table(show_edge=False)
    for col in ("ID", "State", "Specialist", "Subjects", "Scope", "Proposed by", "Rationale"):
        table.add_column(col, no_wrap=col in ("ID", "State", "Specialist", "Scope", "Proposed by"))
    for lead in leads:
        table.add_row(
            Text(str(lead.id)),
            Text(lead.state.value),
            Text(lead.specialist),
            Text(redact(format_subjects(lead.subjects, entities))),
            Text(await _scope_label(session, lead)),
            Text(lead.proposed_by.value),
            Text(redact(lead.rationale)),
        )
    session.print(table)
    return True


async def _scope_label(session: "Session", lead: Lead) -> str:
    """A lead's scope now, marked when the investigation scope doesn't permit it or it
    widened since it was proposed or approved (ADR-0031, ADR-0033)."""
    waiting = lead.state in (LeadState.PROPOSED, LeadState.APPROVED, LeadState.FAILED)
    caps = next(
        (c for c in session.state.capabilities if c.specialist.name == lead.specialist), None
    )
    if not waiting or caps is None:
        return lead.scope.value
    allow_active = session.config.allow_active
    if scope_refusal(lead.scope, allow_active=allow_active) is not None:
        return f"{lead.scope.value} (not permitted)"
    current = await lead_scope(
        session.store, caps.adapters, lead.subjects, allow_active=allow_active
    )
    if not current.subjects:
        return f"{current.scope.value} (no adapter left)"
    if current.scope is Scope.ACTIVE and lead.scope is Scope.PASSIVE:
        return "active (widened)"
    return current.scope.value


async def approve_command(session: "Session", args: list[str]) -> bool:
    lead_ids = parse_id_arguments(session, args, IdKind.LEAD)
    if lead_ids is None:
        return True
    # The adapters' scopes come from the manifests, so the session's snapshot is current.
    decisions = await approve_leads(
        session.store,
        session.investigation,
        lead_ids,
        _run_conditions(session),
    )
    for lead in decisions.decided:
        session.dispatcher.start(lead.id)
    _show_lead_decisions(session, "Approved", decisions, style="green")
    return True


async def dismiss_command(session: "Session", args: list[str]) -> bool:
    lead_ids = parse_id_arguments(session, args, IdKind.LEAD)
    if lead_ids is None:
        return True
    decisions = await dismiss_leads(session.store, session.investigation, lead_ids)
    for lead in decisions.decided:
        await session.dispatcher.cancel(lead.id)  # Only a queued lead still has a task.
    _show_lead_decisions(session, "Dismissed", decisions, running_hint=" (use /cancel first)")
    return True


def _run_conditions(session: "Session") -> RunConditions:
    return RunConditions(
        specialists=session.state.capabilities, allow_active=session.config.allow_active
    )


def _show_lead_decisions(
    session: "Session",
    done: str,
    decisions: LeadDecisions,
    *,
    style: str | None = None,
    running_hint: str = "",
) -> None:
    """Show what was `done` to which leads, and why the others were refused."""
    if decisions.decided:
        ids = ", ".join(str(lead.id) for lead in decisions.decided)
        session.echo(f"{done} {ids}.", style=style)
    for refusal in decisions.refused:
        hint = running_hint if refusal.state is LeadState.RUNNING else ""
        session.echo(f"{refusal.lead}: {refusal.reason}{hint}", style="red")


async def auto_command(session: "Session", args: list[str]) -> bool:
    if not args:
        session.echo(f"Auto-approve policy: {session.state.policy.value} (this session)")
        return True
    raw = args[0].lower()
    try:
        new_policy = AutoApprovePolicy(raw)
    except ValueError:
        session.echo(
            f"Unknown auto-approve policy {args[0]!r}; use 'off', 'passive' or 'on'.",
            style="red",
        )
        return True
    previous = session.state.policy
    async with session.store.write() as tx:
        await tx.append_audit(
            session.investigation,
            actor=Actor.ANALYST,
            action="auto_approve_changed",
            details={"from": previous.value, "to": new_policy.value, "scope": "session"},
        )
    session.state.policy = new_policy
    session.echo(f"Auto-approve policy set to {new_policy.value} (this session only).")
    session.echo(
        "It applies to new proposals within the investigation scope "
        f"({investigation_scope(session)}); existing leads are unchanged.",
        style="dim",
    )
    return True


async def run_command(session: "Session", args: list[str]) -> bool:
    entity_ids = parse_id_arguments(session, args[1:], IdKind.ENTITY)
    if entity_ids is None:
        return True
    current = await session.dispatcher.current_capabilities(session.investigation)
    session.state.update_capabilities(current)
    try:
        run = await create_manual_run(
            session.store,
            session.investigation,
            args[0],
            entity_ids,
            _run_conditions(session),
        )
    except RunRefusedError as error:
        session.echo(str(error), style="red")
        return True
    lead = run.lead
    session.dispatcher.start(lead.id)
    if run.explanation is not None:
        session.echo(run.explanation, style="yellow")
    targets = ", ".join(str(eid) for eid in lead.subjects)
    session.echo(f"Created and approved {lead.id} ({lead.specialist} on {targets}).", style="green")
    return True
