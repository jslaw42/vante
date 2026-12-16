"""Command-line entry point. It parses arguments and prints; `vante.project` does the work."""

import asyncio
from pathlib import Path
from typing import Annotated, NoReturn

import typer

from vante import __version__
from vante.project import ProjectError, find_project, init_project, new_investigation
from vante.store import StoreError

app = typer.Typer(no_args_is_help=True, add_completion=False)
inv = typer.Typer(no_args_is_help=True, help="Create and manage investigations.")
app.add_typer(inv, name="inv")


def _print_version(value: bool) -> None:
    if value:
        typer.echo(f"vante {__version__}")
        raise typer.Exit


def _fail(message: str) -> NoReturn:
    typer.echo(f"error: {message}", err=True)
    raise typer.Exit(1)


@app.callback()
def main(
    version: Annotated[
        bool,
        typer.Option(
            "--version",
            callback=_print_version,
            is_eager=True,
            help="Show the version and exit.",
        ),
    ] = False,
) -> None:
    """Agent harness for OSINT investigations."""


@app.command()
def init(
    directory: Annotated[
        Path,
        typer.Argument(help="Where to create the project. Defaults to the current directory."),
    ] = Path(),
) -> None:
    """Create a project: its config, knowledge base and artifact store."""
    try:
        project = asyncio.run(init_project(directory))
    except (ProjectError, StoreError, OSError) as error:
        _fail(str(error))
    typer.echo(f"Created a project in {project}")
    typer.echo("Next: vante inv new <name> --seed type:value")


@inv.command("new")
def inv_new(
    name: Annotated[str, typer.Argument(help="A slug naming the investigation, e.g. acme-breach.")],
    seeds: Annotated[
        list[str] | None,
        typer.Option(
            "--seed",
            metavar="TYPE:VALUE",
            help="A typed starting entity, e.g. domain:acme.com. Repeat it for more.",
        ),
    ] = None,
) -> None:
    """Create an investigation in the current project, with its seeds."""
    try:
        project = find_project(Path.cwd())
        created = asyncio.run(new_investigation(project, name, seeds or []))
    except (ProjectError, StoreError, OSError) as error:
        _fail(str(error))
    typer.echo(f"Created investigation {name} in {created.path}")
    if created.seeds:
        rows = [(str(s.id), s.type.value, s.normalized_key or s.value) for s in created.seeds]
        id_width = max(len(row[0]) for row in rows)
        type_width = max(len(row[1]) for row in rows)
        typer.echo("Seeds:")
        for entity_id, entity_type, value in rows:
            typer.echo(f"{entity_id:<{id_width}}  {entity_type:<{type_width}}  {value}")
