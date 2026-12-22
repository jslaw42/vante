"""What commands share to talk to the analyst: redacted lines, errors, IDs they pass, and tables."""

from collections.abc import Sequence
from typing import NoReturn

import typer
from rich.console import Console
from rich.table import Table
from rich.text import Text

from vante.doctor import Check, Status
from vante.inspect import InspectOutput, JsonOutput
from vante.redaction import process_redactor
from vante.schema import IdKind, InvalidVanteIdError, VanteId, parse_id
from vante.store import Lead, StoredEntity


def echo(text: str, *, err: bool = False) -> None:
    """Show `text` with every secret the process knows redacted (ADR-0014)."""
    typer.echo(process_redactor().redact_text(text), err=err)


def report_error(message: str) -> None:
    """Print `message` as an ``error:`` line on stderr; every one goes through here."""
    echo(f"error: {message}", err=True)


def fail(message: str) -> NoReturn:
    """Print `message` as an error and exit with status 1."""
    report_error(message)
    raise typer.Exit(1)


def parse_id_argument(text: str, kind: IdKind) -> VanteId:
    """The ID of `kind` an argument names; ends the command if it isn't one."""
    try:
        return parse_id(text, kind)
    except InvalidVanteIdError as error:
        fail(str(error))


def render_output(output: InspectOutput) -> None:
    if isinstance(output, JsonOutput):
        typer.echo(output.text, nl=False)
    else:
        Console().print(output)


def echo_proposals(leads: Sequence[Lead]) -> None:
    """Print the leads the blackboard proposed: ID, specialist, state and rationale."""
    if not leads:
        return
    typer.echo("Proposed leads:")
    rows = [(str(lead.id), lead.specialist, lead.state.value, lead.rationale) for lead in leads]
    widths = [max(len(row[column]) for row in rows) for column in range(3)]
    for lead_id, specialist, state, rationale in rows:
        typer.echo(
            f"{lead_id:<{widths[0]}}  {specialist:<{widths[1]}}  {state:<{widths[2]}}  {rationale}"
        )


def echo_entities(entities: Sequence[StoredEntity], *, normalized: bool = False) -> None:
    """Print entities as aligned columns: ID, type and value (or normalized key)."""
    rows = [
        (str(e.id), e.type.value, (e.normalized_key or e.value) if normalized else e.value)
        for e in entities
    ]
    id_width = max(len(row[0]) for row in rows)
    type_width = max(len(row[1]) for row in rows)
    for entity_id, entity_type, value in rows:
        typer.echo(f"{entity_id:<{id_width}}  {entity_type:<{type_width}}  {value}")


_MARKS = {
    Status.OK: ("✓", "green"),
    Status.WARNING: ("!", "yellow"),
    Status.FAILED: ("✗", "red"),
    Status.SKIPPED: ("-", "dim"),
}


def print_checks(console: Console, title: str | None, checks: Sequence[Check]) -> None:
    """Print `checks` the way `vante doctor` does, under `title` if there is one."""
    if title is not None:
        console.print(Text(title, style="bold"))
    if not checks:
        return
    table = Table.grid(padding=(0, 1))
    table.add_column(no_wrap=True)
    table.add_column(no_wrap=True)
    table.add_column()
    for check in checks:
        mark, style = _MARKS[check.status]
        table.add_row(
            Text(f"  {mark}", style=style),
            Text(check.name),
            Text(process_redactor().redact_text(check.detail)),
        )
    console.print(table)
