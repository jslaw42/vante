"""`vante inv`: create investigations."""

import asyncio
from pathlib import Path
from typing import Annotated

import typer

from vante.cli._configuration import load_blackboard
from vante.cli._dependencies import Dependencies
from vante.cli._output import echo_entities, echo_proposals
from vante.config import check_project_config
from vante.project import NewInvestigation, find_project, new_investigation, project_lock

inv = typer.Typer(no_args_is_help=True, help="Create and manage investigations.")


@inv.command("new")
def inv_new(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="A slug naming the investigation, e.g. acme-breach.")],
    seeds: Annotated[
        list[str] | None,
        typer.Option(
            "--seed",
            metavar="TYPE:VALUE|ID",
            help=(
                "A typed starting entity, e.g. domain:acme.com, or a confirmed entity's ID, "
                "e.g. e42. Repeat it for more."
            ),
        ),
    ] = None,
    purpose: Annotated[
        str,
        typer.Option(
            "--purpose",
            metavar="TEXT",
            help="Why this investigation exists. Recorded in the store and audit log.",
        ),
    ] = "",
) -> None:
    """Create an investigation in the current project, with its seeds and optional purpose."""
    dependencies = Dependencies.of(ctx)
    project = find_project(Path.cwd())
    check_project_config(project)

    async def _create() -> NewInvestigation:
        async with project_lock(project):
            # New seeds propose leads (ADR-0027). The new investigation's own config is all
            # commented out, so the project's config is the one that applies.
            return await new_investigation(
                project,
                name,
                seeds or [],
                purpose=purpose,
                blackboard=lambda: load_blackboard(
                    dependencies, dependencies.registry(), project, None
                ),
            )

    created = asyncio.run(_create())
    typer.echo(f"Created investigation {name} in {created.path}")
    if created.purpose:
        typer.echo(f"Purpose: {created.purpose}")
    if created.seeds:
        typer.echo("Seeds:")
        echo_entities(created.seeds, normalized=True)
    echo_proposals(created.proposals)
