"""`vante graph`: the confirmed graph or an entity's neighborhood."""

import asyncio
from pathlib import Path
from typing import Annotated

import typer

from vante.cli._output import fail, parse_id_argument, render_output
from vante.inspect import Neighborhood, render_graph
from vante.project import find_project
from vante.schema import IdKind, RelationType
from vante.store import Direction


def graph(
    entity: Annotated[
        str | None,
        typer.Argument(
            help="Optional entity ID (e.g. e1) to inspect its neighborhood. "
            "Omit to view the whole project graph."
        ),
    ] = None,
    depth: Annotated[
        int | None,
        typer.Option("--depth", "-d", min=1, help="Maximum hops from the entity (default: 1)."),
    ] = None,
    direction: Annotated[
        Direction | None,
        typer.Option(
            "--direction",
            help="Which relation directions to follow from the entity (default: both).",
        ),
    ] = None,
    relations: Annotated[
        list[RelationType] | None,
        typer.Option(
            "--relation",
            "-r",
            help="Filter to these relation types. Repeat for more.",
        ),
    ] = None,
    as_json: Annotated[
        bool,
        typer.Option("--json", help="Write deterministic JSON instead of a tree."),
    ] = False,
) -> None:
    """Inspect confirmed entities and relations as a graph or neighborhood."""
    around: Neighborhood | None = None
    if entity is not None:
        around = Neighborhood(
            entity=parse_id_argument(entity, IdKind.ENTITY),
            depth=1 if depth is None else depth,
            direction=Direction.BOTH if direction is None else direction,
        )
    elif depth is not None or direction is not None:
        fail("--depth and --direction require an entity ID, e.g. `vante graph e1 --depth 2`")
    project = find_project(Path.cwd())
    output = asyncio.run(
        render_graph(
            project,
            around=around,
            relation_types=relations,
            as_json=as_json,
        )
    )
    render_output(output)
