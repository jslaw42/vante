"""`/status`: the investigation, its models, specialists, leads, usage and claims."""

from collections import Counter
from typing import TYPE_CHECKING

from vante.session._command_helpers import investigation_scope
from vante.session._lead_commands import LEAD_STATE_ORDER
from vante.session._model_notices import show_endpoints
from vante.specialists import AdapterState
from vante.store import ClaimStatus, Investigation, Lead, StoredEntity
from vante.usage import UsageTotals, totals

if TYPE_CHECKING:
    from vante.session._session import Session


async def status_command(session: "Session", args: list[str]) -> bool:
    inv = await session.store.get_investigation(session.investigation)
    seeds = await session.store.seeds(session.investigation)
    leads = await session.store.list_leads(session.investigation)
    entities = await session.store.list_entities(investigation=session.investigation)

    session.echo(f"Investigation: {inv.name}", style="bold")
    if inv.purpose:
        session.echo(f"Purpose: {inv.purpose}")
    policy_note = (
        f"this session (config: {session.config.auto_approve.value})"
        if session.state.policy is not session.config.auto_approve
        else "from config"
    )
    session.echo(f"Auto-approve policy: {session.state.policy.value} ({policy_note})")
    session.echo(f"Investigation scope: {investigation_scope(session)}")
    show_endpoints(session.models, session.display)
    session.echo(f"Entities: {len(entities)} ({len(seeds)} seeds)")
    _show_brief(session, inv, seeds)
    _show_specialists(session)
    _show_lead_counts(session, leads)
    session.echo(_usage_line(totals(await session.store.list_usage(session.investigation))))
    session.echo(_claims_line(await session.store.count_claims(ClaimStatus.PROPOSED)))
    active = session.dispatcher.active_leads()
    if active:
        ids = ", ".join(str(lid) for lid in active)
        session.echo(f"Active jobs: {len(active)} ({ids})")
    else:
        session.echo("Active jobs: none")
    return True


def _show_brief(session: "Session", inv: Investigation, seeds: list[StoredEntity]) -> None:
    if inv.brief is not None and inv.brief:
        session.echo("Brief:", style="bold")
        for line in inv.brief.splitlines():
            session.echo(f"  {line}" if line else "")
        return
    if seeds:
        seed_list = ", ".join(f"{s.id} ({s.type.value}: {s.value})" for s in seeds)
        session.echo(f"Seeds: {seed_list}")
    else:
        session.echo("Seeds: none")


def _show_specialists(session: "Session") -> None:
    enabled = [c for c in session.state.capabilities if c.enabled]
    disabled = [c for c in session.state.capabilities if not c.enabled]
    if enabled:
        parts: list[str] = []
        for caps in enabled:
            adapters = ", ".join(
                f"{a.name} (not pulled)" if a.state is AdapterState.PULLABLE else a.name
                for a in caps.proposing_allowlist
            )
            parts.append(f"{caps.specialist.name} [{adapters}]")
        session.echo(f"Specialists: {'; '.join(parts)}")
    else:
        session.echo("Specialists: none enabled", style="yellow")
    for caps in disabled:
        reason = caps.disabled_reason or "unavailable"
        session.echo(f"Disabled specialist: {caps.specialist.name} ({reason})", style="yellow")


def _show_lead_counts(session: "Session", leads: list[Lead]) -> None:
    if not leads:
        session.echo("Leads: none")
        return
    counts = Counter(lead.state for lead in leads)
    summary = ", ".join(
        f"{counts[state]} {state.value}" for state in LEAD_STATE_ORDER if counts[state]
    )
    session.echo(f"Leads: {summary}")


def _usage_line(sums: UsageTotals) -> str:
    """The investigation's cumulative LLM usage across sessions, on one `/status` line."""
    if not sums.calls:
        return "LLM usage: none recorded"
    calls = "1 call" if sums.calls == 1 else f"{sums.calls:,} calls"
    return (
        f"LLM usage: {calls} · input {sums.input} · output {sums.output} · "
        f"total {sums.total} tokens · /usage for details"
    )


def _claims_line(outstanding: int) -> str:
    """The project's proposed claims awaiting the analyst, on one `/status` line."""
    if not outstanding:
        return "Claims: none awaiting review"
    return f"Claims: {outstanding:,} proposed in this project · /claims to review"
