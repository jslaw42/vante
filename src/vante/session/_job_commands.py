"""The commands that show and cancel jobs."""

from typing import TYPE_CHECKING

from rich.table import Table
from rich.text import Text

from vante.progress import job_detail
from vante.session._command_helpers import (
    SUBJECT_PREVIEW_LIMIT,
    format_subjects,
    lead_in_investigation,
    load_entities,
)
from vante.session._rendering import redact
from vante.store import Lead, LeadState, UnknownIdError

if TYPE_CHECKING:
    from vante.session._session import Session


async def jobs_command(session: "Session", args: list[str]) -> bool:
    if args:
        lead = await lead_in_investigation(session, args[0])
        if lead is not None:
            session.echo(await job_detail(session.store, lead, session.dispatcher.progress))
        return True
    active_ids = session.dispatcher.active_leads()
    if not active_ids:
        session.echo("No jobs running.")
        return True
    leads: list[Lead] = []
    for lead_id in active_ids:
        try:
            lead = await session.store.get_lead(lead_id)
        except UnknownIdError:
            continue
        if lead.investigation == session.investigation:
            leads.append(lead)
    if not leads:
        session.echo("No jobs running.")
        return True

    entities = await load_entities(
        session.store, (eid for lead in leads for eid in lead.subjects[:SUBJECT_PREVIEW_LIMIT])
    )

    table = Table(show_edge=False)
    for col in ("ID", "State", "Specialist", "Subjects", "Started"):
        table.add_column(col, no_wrap=col != "Subjects")
    for lead in leads:
        status = "running" if lead.state is LeadState.RUNNING else "queued"
        started = (
            lead.started_at.strftime("%Y-%m-%d %H:%M:%S UTC")
            if lead.started_at is not None
            else "-"
        )
        table.add_row(
            Text(str(lead.id)),
            Text(status),
            Text(lead.specialist),
            Text(redact(format_subjects(lead.subjects, entities))),
            Text(started),
        )
    session.print(table)
    return True


async def cancel_command(session: "Session", args: list[str]) -> bool:
    lead = await lead_in_investigation(session, args[0])
    if lead is None:
        return True
    lead_id = lead.id
    if lead_id not in session.dispatcher.active_leads():
        session.echo(f"Lead {lead_id} is not running (currently {lead.state.value}).")
        return True
    if await session.dispatcher.cancel_as_analyst(lead_id):
        session.echo(f"Cancelled {lead_id} (returned to approved).", style="yellow")
    else:
        session.echo(f"Lead {lead_id} already finished.")
    return True
