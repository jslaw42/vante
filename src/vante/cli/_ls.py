"""`vante ls`: list what the knowledge base holds."""

import asyncio
from pathlib import Path
from typing import Annotated

import typer

from vante.cli._output import fail, render_output
from vante.inspect import render_claims, render_entities, render_evidence, render_investigations
from vante.project import find_project
from vante.schema import EntityType
from vante.store import ClaimStatus, EvidenceKind

ls = typer.Typer(help="Inspect entities, investigations, claims and evidence.")

EntityTypeOpt = Annotated[
    EntityType | None,
    typer.Option("--type", help="Filter entities by type, e.g. domain."),
]
EntityInvOpt = Annotated[
    str | None,
    typer.Option("--inv", help="Only entities backed by evidence in this investigation."),
]
EntityQueryOpt = Annotated[
    str | None,
    typer.Option("--query", "-q", help="Case-insensitive substring match on entity value."),
]
EntityLimitOpt = Annotated[
    int | None,
    typer.Option("--limit", "-n", min=1, help="Show at most this many entities."),
]
JsonTableOpt = Annotated[
    bool,
    typer.Option("--json", help="Write deterministic JSON instead of a table."),
]


def _run_ls_entities(
    *,
    entity_type: EntityType | None,
    investigation: str | None,
    query: str | None,
    limit: int | None,
    as_json: bool,
) -> None:
    project = find_project(Path.cwd())
    output = asyncio.run(
        render_entities(
            project,
            entity_type=entity_type,
            investigation=investigation,
            query=query,
            limit=limit,
            as_json=as_json,
        )
    )
    render_output(output)


@ls.callback(invoke_without_command=True)
def ls_main(
    ctx: typer.Context,
    entity_type: EntityTypeOpt = None,
    investigation: EntityInvOpt = None,
    query: EntityQueryOpt = None,
    limit: EntityLimitOpt = None,
    as_json: JsonTableOpt = False,
) -> None:
    """List entities in the project (or use a subcommand: entities, inv, claims, evidence)."""
    if ctx.invoked_subcommand is not None:
        if any(opt is not None for opt in (entity_type, investigation, query, limit)) or as_json:
            fail(
                "options before a subcommand are only for bare `vante ls`; "
                f"pass options after `vante ls {ctx.invoked_subcommand}`"
            )
        return
    _run_ls_entities(
        entity_type=entity_type,
        investigation=investigation,
        query=query,
        limit=limit,
        as_json=as_json,
    )


@ls.command("entities")
def ls_entities(
    entity_type: EntityTypeOpt = None,
    investigation: EntityInvOpt = None,
    query: EntityQueryOpt = None,
    limit: EntityLimitOpt = None,
    as_json: JsonTableOpt = False,
) -> None:
    """List entities in the project's knowledge base."""
    _run_ls_entities(
        entity_type=entity_type,
        investigation=investigation,
        query=query,
        limit=limit,
        as_json=as_json,
    )


@ls.command("inv")
def ls_inv(as_json: JsonTableOpt = False) -> None:
    """List investigations in the project."""
    project = find_project(Path.cwd())
    output = asyncio.run(render_investigations(project, as_json=as_json))
    render_output(output)


@ls.command("claims")
def ls_claims(
    status: Annotated[
        ClaimStatus | None,
        typer.Option("--status", help="Filter claims by status."),
    ] = None,
    as_json: JsonTableOpt = False,
) -> None:
    """List claims in the project's knowledge base."""
    project = find_project(Path.cwd())
    output = asyncio.run(render_claims(project, status=status, as_json=as_json))
    render_output(output)


@ls.command("evidence")
def ls_evidence(
    investigation: Annotated[
        str | None,
        typer.Option("--inv", help="Filter evidence to one investigation."),
    ] = None,
    kind: Annotated[
        EvidenceKind | None,
        typer.Option("--kind", help="Filter evidence by kind."),
    ] = None,
    limit: Annotated[
        int | None,
        typer.Option("--limit", "-n", min=1, help="Show at most this many records."),
    ] = None,
    as_json: JsonTableOpt = False,
) -> None:
    """List evidence records in the project's knowledge base."""
    project = find_project(Path.cwd())
    output = asyncio.run(
        render_evidence(
            project,
            investigation=investigation,
            kind=kind,
            limit=limit,
            as_json=as_json,
        )
    )
    render_output(output)
