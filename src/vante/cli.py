"""Command-line entry point. It parses arguments and prints; other modules do the work.

`vante.project` creates and finds projects and investigations, `vante.runner`
runs adapters, `vante.inspect` builds read-only inspection views and
`vante.export` writes the knowledge base out.
"""

import asyncio
from collections.abc import Callable, Coroutine, Sequence
from enum import StrEnum
from pathlib import Path
from typing import Annotated, NoReturn

import httpx
import typer
from rich.console import Console

from vante import __version__
from vante.adapters.base import AdapterRunError
from vante.adapters.images import ImagesLockError
from vante.adapters.manifest import ManifestError
from vante.adapters.registry import Registry, bundled_registry
from vante.config import ConfigError
from vante.container_runner import ContainerCli
from vante.export import export_graphml, export_json
from vante.ingest import IngestError
from vante.inspect import (
    InspectOutput,
    JsonOutput,
    render_claims,
    render_entities,
    render_evidence,
    render_graph,
    render_investigations,
)
from vante.project import (
    ProjectError,
    choose_investigation,
    find_project,
    init_project,
    new_investigation,
)
from vante.runner import RunnerError, run_adapter
from vante.schema import EntityType, IdKind, RelationType, VanteId
from vante.store import ClaimStatus, Direction, EvidenceKind, StoredEntity, StoreError
from vante.telemetry import apply_process_tracing

app = typer.Typer(no_args_is_help=True, add_completion=False)
inv = typer.Typer(no_args_is_help=True, help="Create and manage investigations.")
app.add_typer(inv, name="inv")
ls = typer.Typer(help="Inspect entities, investigations, claims and evidence.")
app.add_typer(ls, name="ls")
dev = typer.Typer(no_args_is_help=True, help="Commands for developing vante.")
app.add_typer(dev, name="dev", hidden=True)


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
    apply_process_tracing()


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
        typer.echo("Seeds:")
        _echo_entities(created.seeds, normalized=True)


class ExportFormat(StrEnum):
    """The formats `vante export` writes."""

    JSON = "json"
    GRAPHML = "graphml"


_EXPORTERS: dict[ExportFormat, Callable[[Path], Coroutine[object, object, str]]] = {
    ExportFormat.JSON: export_json,
    ExportFormat.GRAPHML: export_graphml,
}


@app.command()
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
    try:
        project = find_project(Path.cwd())
        text = asyncio.run(_EXPORTERS[export_format](project))
    except (ProjectError, StoreError, OSError) as error:
        _fail(str(error))
    if output is None:
        typer.echo(text, nl=False)
        return
    try:
        output.write_text(text, encoding="utf-8")
    except OSError as error:
        _fail(f"can't write {output}: {error.strerror}")
    typer.echo(f"Exported the knowledge base to {output}")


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


def _render_output(output: InspectOutput) -> None:
    if isinstance(output, JsonOutput):
        typer.echo(output.text, nl=False)
    else:
        Console().print(output)


def _run_ls_entities(
    *,
    entity_type: EntityType | None,
    investigation: str | None,
    query: str | None,
    limit: int | None,
    as_json: bool,
) -> None:
    try:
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
    except (ProjectError, StoreError, ValueError, OSError) as error:
        _fail(str(error))
    _render_output(output)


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
            _fail(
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
    try:
        project = find_project(Path.cwd())
        output = asyncio.run(render_investigations(project, as_json=as_json))
    except (ProjectError, StoreError, OSError) as error:
        _fail(str(error))
    _render_output(output)


@ls.command("claims")
def ls_claims(
    status: Annotated[
        ClaimStatus | None,
        typer.Option("--status", help="Filter claims by status."),
    ] = None,
    as_json: JsonTableOpt = False,
) -> None:
    """List claims in the project's knowledge base."""
    try:
        project = find_project(Path.cwd())
        output = asyncio.run(render_claims(project, status=status, as_json=as_json))
    except (ProjectError, StoreError, OSError) as error:
        _fail(str(error))
    _render_output(output)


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
    try:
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
    except (ProjectError, StoreError, ValueError, OSError) as error:
        _fail(str(error))
    _render_output(output)


@app.command()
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
    entity_id: VanteId | None = None
    if entity is not None:
        entity_id = _entity_id(entity)
    elif depth is not None or direction is not None:
        _fail("--depth and --direction require an entity ID, e.g. `vante graph e1 --depth 2`")
    try:
        project = find_project(Path.cwd())
        output = asyncio.run(
            render_graph(
                project,
                entity=entity_id,
                depth=1 if depth is None else depth,
                direction=Direction.BOTH if direction is None else direction,
                relation_types=relations,
                as_json=as_json,
            )
        )
    except (ProjectError, StoreError, ValueError, OSError) as error:
        _fail(str(error))
    _render_output(output)


def dev_run_transport() -> httpx.AsyncBaseTransport | None:
    """The HTTP transport `vante dev run` gives the runner: `None`, the run's egress.

    This is the one seam for tests, which replace it with a fake transport.
    """
    return None


def dev_run_registry() -> Registry:
    """The adapters `vante dev run` looks the adapter up in: the ones this release ships.

    The seam for tests, which replace it with a fixture registry.
    """
    return bundled_registry()


def dev_run_containers() -> ContainerCli | None:
    """The container CLI `vante dev run` runs container adapters through: `None`, the
    configured `container.cli`.

    The seam for tests, which replace it with a fake that never runs Docker.
    """
    return None


@dev.command("run")
def dev_run(
    adapter: Annotated[str, typer.Argument(help="The adapter to run, e.g. dns or subfinder.")],
    entity: Annotated[
        str, typer.Argument(help="The vante ID of the entity to run it on, e.g. e1.")
    ],
    investigation: Annotated[
        str | None,
        typer.Option(
            "--inv",
            help="The investigation to record the run in. Defaults to the one you are in, "
            "or the project's only one.",
        ),
    ] = None,
) -> None:
    """Run an adapter, native or container, against an entity and store what it returns."""
    entity_id = _entity_id(entity)
    try:
        project = find_project(Path.cwd())
        name = asyncio.run(choose_investigation(project, Path.cwd(), investigation))
        result = asyncio.run(
            run_adapter(
                project,
                adapter,
                entity_id,
                name,
                transport=dev_run_transport(),
                registry=dev_run_registry(),
                containers=dev_run_containers(),
            )
        )
    except (
        ManifestError,
        ImagesLockError,
        ProjectError,
        RunnerError,
        AdapterRunError,
        IngestError,
        ConfigError,
        StoreError,
        OSError,
    ) as error:
        _fail(str(error))
    target = result.input
    typer.echo(
        f"Ran {adapter} on {target.id} ({target.type} {target.value}) in investigation {name}: "
        f"evidence {result.summary.evidence}"
    )
    if result.new_entities:
        typer.echo("New entities:")
        _echo_entities(result.new_entities)
    if result.merged_entities:
        typer.echo("Merged into known entities:")
        _echo_entities(result.merged_entities)
    if not result.new_entities and not result.merged_entities:
        typer.echo("It found no entities.")


def _entity_id(text: str) -> VanteId:
    try:
        entity_id = VanteId.parse(text)
    except ValueError:
        entity_id = None
    if entity_id is None or entity_id.kind is not IdKind.ENTITY:
        _fail(f"{text!r} is not an entity ID; entity IDs look like e42")
    return entity_id


def _echo_entities(entities: Sequence[StoredEntity], *, normalized: bool = False) -> None:
    """Print entities as aligned columns: ID, type and value (or normalized key)."""
    rows = [
        (str(e.id), e.type.value, (e.normalized_key or e.value) if normalized else e.value)
        for e in entities
    ]
    id_width = max(len(row[0]) for row in rows)
    type_width = max(len(row[1]) for row in rows)
    for entity_id, entity_type, value in rows:
        typer.echo(f"{entity_id:<{id_width}}  {entity_type:<{type_width}}  {value}")
