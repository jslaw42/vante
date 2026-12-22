"""`/usage`: LLM calls and tokens, and what the adapters ran."""

from typing import TYPE_CHECKING

from rich.table import Table
from rich.text import Text

from vante.session._command_helpers import lead_in_investigation
from vante.session._rendering import redact
from vante.store import AdapterRun, EvidenceKind
from vante.usage import (
    PARTIAL_NOTE,
    PARTIAL_SUBJECTS_NOTE,
    UsageTotals,
    by_adapter,
    by_model,
    by_role,
    totals,
)

if TYPE_CHECKING:
    from vante.session._session import Session

USAGE_VIEWS = {"models": "Show usage by model", "adapters": "Show usage by adapter"}


async def usage_command(session: "Session", args: list[str]) -> bool:
    if args and args[0].lower() == "adapters":
        await _show_adapter_usage(session)
        return True
    if args and args[0].lower() != "models":
        lead = await lead_in_investigation(session, args[0])
        if lead is None:
            return True
        records = await session.store.list_usage(session.investigation, lead=lead.id)
        if not records:
            session.echo(f"No LLM usage recorded for {lead.id}.")
            return True
        session.echo(f"Usage for {lead.id} · {lead.specialist}", style="bold")
        rows = [([role], sums) for role, sums in by_role(records)]
        _print_usage(session, ["Role"], rows, totals(records))
        return True
    records = await session.store.list_usage(session.investigation)
    if not records:
        session.echo("No LLM usage recorded for this investigation.")
        return True
    if args:
        models = [
            ([key.endpoint, key.model, key.reported_model], sums) for key, sums in by_model(records)
        ]
        _print_usage(session, ["Endpoint", "Model", "Reported model"], models, totals(records))
        return True
    rows = [([role], sums) for role, sums in by_role(records)]
    _print_usage(session, ["Role"], rows, totals(records))
    return True


async def _show_adapter_usage(session: "Session") -> None:
    """Runs, subjects, failed and rate-limited subjects per adapter in this investigation."""
    evidence = await session.store.list_evidence(
        investigation=session.investigation, kind=EvidenceKind.ADAPTER_RUN
    )
    runs = [e.record for e in evidence if isinstance(e.record, AdapterRun)]
    if not runs:
        session.echo("No adapter runs recorded for this investigation.")
        return
    table = Table(show_edge=False)
    table.add_column("Adapter")
    for column in ("Runs", "Subjects", "Failed", "Rate limited"):
        table.add_column(column, justify="right")
    usage_by_adapter = by_adapter(runs)
    for name, usage in usage_by_adapter:
        counts = (
            f"{usage.runs:,}",
            usage.subjects_label,
            f"{len(usage.failed):,}",
            f"{len(usage.rate_limited):,}",
        )
        table.add_row(Text(redact(name)), *(Text(count) for count in counts))
    session.print(table)
    session.echo(
        "Failed and rate limited count subjects an adapter reported so at least once. "
        "Runs that failed as a whole stored nothing and aren't counted.",
        style="dim",
    )
    if any(usage.subjects_unknown for _, usage in usage_by_adapter):
        session.echo(PARTIAL_SUBJECTS_NOTE, style="dim")


def _print_usage(
    session: "Session",
    labels: list[str],
    rows: list[tuple[list[str], UsageTotals]],
    total: UsageTotals,
) -> None:
    """A table of calls and tokens with one row per group and a total row."""
    table = Table(show_edge=False)
    for label in labels:
        table.add_column(label)
    for column in ("Calls", "Input", "Output", "Total"):
        table.add_column(column, justify="right")

    def cells(sums: UsageTotals) -> list[Text]:
        counts = (sums.input, sums.output, sums.total)
        return [Text(f"{sums.calls:,}"), *(Text(str(count)) for count in counts)]

    for names, sums in rows:
        table.add_row(*(Text(redact(name)) for name in names), *cells(sums))
    table.add_section()
    padding = [Text("")] * (len(labels) - 1)
    table.add_row(Text("Total", style="bold"), *padding, *cells(total))
    session.print(table)
    if total.partial:
        session.echo(PARTIAL_NOTE, style="dim")
