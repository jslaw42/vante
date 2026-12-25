"""`vante ls`: list what the knowledge base holds."""

import asyncio
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, override

import typer
from typer.core import TyperGroup

from vante.cli._output import fail, render_output
from vante.inspect import (
    EntityFilter,
    render_claims,
    render_entities,
    render_evidence,
    render_investigations,
)
from vante.project import find_project
from vante.schema import EntityType
from vante.store import ClaimStatus, EvidenceKind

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


@dataclass(frozen=True, kw_only=True)
class _EntityListing:
    """The entities a command lists, and how."""

    matching: EntityFilter
    as_json: bool

    def show(self) -> None:
        project = find_project(Path.cwd())
        render_output(
            asyncio.run(render_entities(project, matching=self.matching, as_json=self.as_json))
        )


class _LsGroup(TyperGroup):
    """`vante ls`: without a subcommand it lists entities, and with one it takes no options
    of its own.

    Its methods take Click's base context, which Typer gives no public name, hence `Any`.
    """

    @override
    def resolve_command(self, ctx: Any, args: list[str]) -> Any:
        resolved = super().resolve_command(ctx, args)
        if any(value is not None and value is not False for value in ctx.params.values()):
            fail(
                "options before a subcommand are only for bare `vante ls`; "
                f"pass options after `vante ls {resolved[0]}`"
            )
        return resolved

    @override
    def invoke(self, ctx: Any) -> Any:
        # Without a subcommand this is the listing `ls_main` returns; Click drops it otherwise.
        result = super().invoke(ctx)
        if isinstance(result, _EntityListing):
            result.show()
        return None


ls = typer.Typer(cls=_LsGroup, help="Inspect entities, investigations, claims and evidence.")


@ls.callback(invoke_without_command=True)
def ls_main(
    entity_type: EntityTypeOpt = None,
    investigation: EntityInvOpt = None,
    query: EntityQueryOpt = None,
    limit: EntityLimitOpt = None,
    as_json: JsonTableOpt = False,
) -> _EntityListing:
    """List entities in the project (or use a subcommand: entities, inv, claims, evidence)."""
    return _EntityListing(
        matching=EntityFilter(
            entity_type=entity_type, investigation=investigation, query=query, limit=limit
        ),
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
    matching = EntityFilter(
        entity_type=entity_type, investigation=investigation, query=query, limit=limit
    )
    _EntityListing(matching=matching, as_json=as_json).show()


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
