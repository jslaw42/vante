"""`vante open`: the interactive session."""

import asyncio
from pathlib import Path
from typing import Annotated

import typer

from vante.cli._dependencies import Dependencies
from vante.cli._output import fail
from vante.project import find_project
from vante.specialists import load_specialists


def open_session(
    ctx: typer.Context,
    investigation: Annotated[
        str | None,
        typer.Argument(
            help="The investigation to open. Defaults to the one you are in, "
            "or the project's only one."
        ),
    ] = None,
) -> None:
    """Open an interactive investigation session."""
    dependencies = Dependencies.of(ctx)
    if not dependencies.can_run_session():
        fail("vante open requires an interactive terminal. stdin and stdout must both be terminals")
    # Lazy imports keep non-session CLI commands free of LangChain and LangGraph (ADR-0005).
    from vante.agents import Surroundings
    from vante.session import run_session

    try:
        project = find_project(Path.cwd())
        registry = dependencies.registry()
        specialists = load_specialists(dependencies.specialists_dir, registry)
        asyncio.run(
            run_session(
                project,
                investigation,
                cwd=Path.cwd(),
                surroundings=Surroundings(
                    registry=registry,
                    specialists=specialists,
                    containers=dependencies.containers,
                    transport=dependencies.transport,
                    network=dependencies.network,
                ),
            )
        )
    except KeyboardInterrupt:
        return
