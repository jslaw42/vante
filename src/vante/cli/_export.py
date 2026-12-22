"""`vante export`: write the knowledge base out."""

import asyncio
from collections.abc import Callable, Coroutine
from enum import StrEnum
from pathlib import Path
from typing import Annotated

import typer

from vante.cli._output import fail
from vante.export import export_graphml, export_json
from vante.project import find_project


class ExportFormat(StrEnum):
    """The formats `vante export` writes."""

    JSON = "json"
    GRAPHML = "graphml"


_EXPORTERS: dict[ExportFormat, Callable[[Path], Coroutine[object, object, str]]] = {
    ExportFormat.JSON: export_json,
    ExportFormat.GRAPHML: export_graphml,
}


def export(
    export_format: Annotated[
        ExportFormat, typer.Option("--format", help="The format to write.")
    ] = ExportFormat.JSON,
    output: Annotated[
        Path | None,
        typer.Option("--output", "-o", help="Write to this file instead of standard output."),
    ] = None,
) -> None:
    """Export the project's knowledge base as JSON (full) or GraphML (confirmed graph)."""
    project = find_project(Path.cwd())
    text = asyncio.run(_EXPORTERS[export_format](project))
    if output is None:
        typer.echo(text, nl=False)
        return
    try:
        output.write_text(text, encoding="utf-8")
    except OSError as error:
        fail(f"can't write {output}: {error.strerror}")
    typer.echo(f"Exported the knowledge base to {output}")
