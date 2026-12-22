"""Command-line entry point. It parses arguments and prints; other modules do the work.

`vante.project` creates and finds projects and investigations, `vante.session`
runs the interactive investigation session, `vante.runner`
runs adapters, `vante.tools` describes adapters and pulls their images,
`vante.inspect` builds read-only inspection views, `vante.export` writes the
knowledge base out, `vante.doctor` checks what can run and `vante.setup` gets
the machine ready.
"""

import asyncio
import sys
from collections.abc import Callable, Coroutine, Generator, Sequence
from contextlib import contextmanager
from enum import StrEnum
from functools import partial
from pathlib import Path
from typing import Annotated, Any, NoReturn, override

import httpcore
import httpx
import typer
from rich.console import Console
from rich.table import Table
from rich.text import Text
from typer.core import TyperGroup

from vante import __version__
from vante.adapters.base import AdapterRunError
from vante.adapters.images import ImagesLockError
from vante.adapters.manifest import ManifestError
from vante.adapters.registry import Registry, UnknownAdapterError, bundled_registry
from vante.approvals import (
    LEAD_AGENT,
    ApprovalError,
    Approvals,
    ProviderGate,
    ProviderNotApproved,
    provider_use,
    sharing_warning,
    trusted_providers,
)
from vante.blackboard import Blackboard, FinishedLead
from vante.config import (
    Config,
    ConfigError,
    ModelRole,
    check_project_config,
    define_provider_advice,
    global_config_path,
    lead_model_advice,
    load_config,
    setting_source,
)
from vante.container_runner import ContainerCli, DockerCli, PullError
from vante.doctor import Check, Status, diagnose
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
from vante.keys import (
    provider_key_advice,
    providers_without_key,
    register_process_secrets,
)
from vante.project import (
    CONFIG_NAME,
    INVESTIGATIONS_DIR,
    NewInvestigation,
    ProjectError,
    check_project_target,
    choose_investigation,
    find_project,
    init_project,
    investigation_containing,
    new_investigation,
    project_lock,
)
from vante.providers import provider_summaries
from vante.redaction import process_redactor, redact_exception, redacting_errors
from vante.runner import AdapterRunResult, RunnerError, run_adapter
from vante.schema import EntityType, IdKind, RelationType, VanteId
from vante.setup import run_setup
from vante.specialists import (
    AdapterState,
    SpecialistCapabilities,
    SpecialistError,
    UnknownSpecialistError,
    bundled_specialists_dir,
    load_specialists,
    specialist_capabilities,
)
from vante.store import (
    ClaimStatus,
    Direction,
    EvidenceKind,
    Lead,
    LeadState,
    Store,
    StoredEntity,
    StoreError,
)
from vante.telemetry import apply_process_tracing
from vante.tools import (
    Pulled,
    ToolInfo,
    UnknownToolError,
    format_size,
    list_tools,
    pull_image,
    pull_plan,
    tool_info,
)


@contextmanager
def _redacted_usage_errors(ctx: typer.Context) -> Generator[None]:
    """Redact the arguments a usage error quotes before Typer shows it (ADR-0014)."""
    try:
        yield
    except typer.TyperException as error:  # Click's usage errors, which Typer shows itself
        # Root parsing and command lookup can fail before the app callback runs.
        if ctx.invoked_subcommand is None:
            register_process_secrets(registry=adapter_registry)
        redact_exception(error)
        raise


class _RedactingGroup(TyperGroup):
    """The root group: redacts usage errors and every error that escapes a command.

    Its methods take Click's base context, which Typer gives no public name, hence `Any`.
    """

    @override
    def main(self, *args: Any, **kwargs: Any) -> Any:
        # The one place an unexpected error is redacted before Typer prints its traceback.
        with redacting_errors():
            return super().main(*args, **kwargs)

    @override
    def parse_args(self, ctx: Any, args: list[str]) -> list[str]:
        with _redacted_usage_errors(ctx):
            return super().parse_args(ctx, args)

    @override
    def invoke(self, ctx: Any) -> Any:
        with _redacted_usage_errors(ctx):
            return super().invoke(ctx)


app = typer.Typer(
    cls=_RedactingGroup,
    no_args_is_help=True,
    add_completion=False,
    # A traceback's locals can hold a secret that no message shows (ADR-0014).
    pretty_exceptions_show_locals=False,
)
inv = typer.Typer(no_args_is_help=True, help="Create and manage investigations.")
app.add_typer(inv, name="inv")
ls = typer.Typer(help="Inspect entities, investigations, claims and evidence.")
app.add_typer(ls, name="ls")
tools = typer.Typer(no_args_is_help=True, help="List adapters, pull their images, show details.")
app.add_typer(tools, name="tools")
providers = typer.Typer(
    no_args_is_help=True, help="Show LLM providers and approve them for the current project."
)
app.add_typer(providers, name="providers")
dev = typer.Typer(no_args_is_help=True, help="Commands for developing vante.")
app.add_typer(dev, name="dev", hidden=True)


def _print_version(value: bool) -> None:
    if value:
        typer.echo(f"vante {__version__}")
        raise typer.Exit


def _echo(text: str, *, err: bool = False) -> None:
    """Show `text` with every secret the process knows redacted (ADR-0014)."""
    typer.echo(process_redactor().redact_text(text), err=err)


def _error(message: str) -> None:
    """Print `message` as an ``error:`` line on stderr; every one goes through here."""
    _echo(f"error: {message}", err=True)


def _fail(message: str) -> NoReturn:
    _error(message)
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
    register_process_secrets(registry=adapter_registry)


@app.command()
def init(
    directory: Annotated[
        Path,
        typer.Argument(help="Where to create the project. Defaults to the current directory."),
    ] = Path(),
) -> None:
    """Create a project: its config, knowledge base and artifact store. Offers to run
    `vante setup` first when no lead model or no LLM provider key is configured."""
    try:
        check_project_target(directory)
    except ProjectError as error:
        _fail(str(error))
    _offer_setup()
    try:
        project = asyncio.run(init_project(directory))
    except (ProjectError, StoreError, OSError) as error:
        _fail(str(error))
    typer.echo(f"Created a project in {project}")
    typer.echo("Next: vante inv new <name> --seed type:value")


def interactive() -> bool:
    """Whether someone at a terminal can answer questions: the seam for tests."""
    return bool(sys.stdin.isatty())


_SETUP_ERRORS = (ManifestError, ImagesLockError, ConfigError, OSError)
"""What stops `vante setup` before it finishes, other than the analyst."""


def _offer_setup() -> None:
    """Offer to run `vante setup` when no lead model is configured, or no key resolves for a
    configured model's provider."""
    try:
        config = load_config()
    except ConfigError:
        return  # `vante setup` and `vante doctor` say what is wrong with it
    # Nothing in the offer stops `init`: it needs neither the model, the key nor the images.
    try:
        no_lead = config.models.lead is None
        missing = [] if no_lead else providers_without_key(config)
        if not no_lead and not missing:
            return
        if not interactive():
            if no_lead:
                typer.echo(
                    "No lead model is configured, so sessions can't start; "
                    + lead_model_advice(str(global_config_path()))
                )
            for alias in missing:
                typer.echo(
                    f"No API key is configured for the provider {alias}, so sessions can't "
                    f"start; {provider_key_advice(alias)}"
                )
            return
        question = (
            "No lead model is configured." if no_lead else "No LLM provider key is configured."
        )
        if typer.confirm(f"{question} Run `vante setup` first?", default=True):
            _run_setup()
        return
    except _SETUP_ERRORS as error:
        _error(str(error))
    except (typer.Abort, KeyboardInterrupt):  # Ctrl-D or Ctrl-C
        typer.echo()
    except typer.Exit:
        raise  # a deliberate exit, not a surprise to report
    except Exception as error:  # a keychain backend's or the provider client's own surprise
        _error(f"{type(error).__name__}: {error}")
    typer.echo("Setup stopped; creating the project anyway. Run `vante setup` to finish it.")


@inv.command("new")
def inv_new(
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
    try:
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
                    blackboard=lambda: _blackboard(project, None, adapter_registry()),
                )

        created = asyncio.run(_create())
    except (
        ProjectError,
        StoreError,
        SpecialistError,
        UnknownSpecialistError,
        ManifestError,
        ImagesLockError,
        ConfigError,
        RunnerError,
        OSError,
    ) as error:
        _fail(str(error))
    typer.echo(f"Created investigation {name} in {created.path}")
    if created.purpose:
        typer.echo(f"Purpose: {created.purpose}")
    if created.seeds:
        typer.echo("Seeds:")
        _echo_entities(created.seeds, normalized=True)
    _echo_proposals(created.proposals)


def interactive_terminal() -> bool:
    return bool(sys.stdin.isatty() and sys.stdout.isatty())


@app.command("open")
def open_session(
    investigation: Annotated[
        str | None,
        typer.Argument(
            help="The investigation to open. Defaults to the one you are in, "
            "or the project's only one."
        ),
    ] = None,
) -> None:
    """Open an interactive investigation session."""
    if not interactive_terminal():
        _fail(
            "vante open requires an interactive terminal. stdin and stdout must both be terminals"
        )
    # Lazy imports keep non-session CLI commands free of LangChain and LangGraph (ADR-0005).
    from vante.agents import LeadDispatchError
    from vante.session import run_session

    try:
        project = find_project(Path.cwd())
        registry = adapter_registry()
        specialists = load_specialists(specialists_dir(), registry)
        asyncio.run(
            run_session(
                project,
                investigation,
                cwd=Path.cwd(),
                registry=registry,
                containers=container_cli(),
                specialists=specialists,
                transport=dev_run_transport(),
                network=egress_network(),
            )
        )
    except KeyboardInterrupt:
        return
    except (
        LeadDispatchError,
        SpecialistError,
        UnknownSpecialistError,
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


def adapter_registry() -> Registry:
    """The adapters `vante tools` and `vante dev run` know: the ones this release ships.

    The seam for tests, which replace it with a fixture registry.
    """
    return bundled_registry()


def container_cli() -> ContainerCli | None:
    """The container CLI `vante tools` and `vante dev run` use: `None`, the configured
    `container.cli`.

    The seam for tests, which replace it with a fake that never runs Docker.
    """
    return None


def _config_dirs() -> tuple[Path | None, Path | None]:
    """The project and investigation directories whose config applies here, if any: the
    project the current directory is in, and the investigation directory it is in."""
    cwd = Path.cwd()
    try:
        project = find_project(cwd)
    except ProjectError:
        return None, None
    investigation = investigation_containing(project, cwd)
    if investigation is None:
        return project, None
    return project, project / INVESTIGATIONS_DIR / investigation


def _tools_config() -> Config:
    project, investigation = _config_dirs()
    return load_config(project_dir=project, investigation_dir=investigation)


def _containers(config: Config) -> ContainerCli:
    containers = container_cli()
    return DockerCli(config.container.cli) if containers is None else containers


@tools.command("list")
def tools_list() -> None:
    """List every adapter: its kind, scope, entity types, pull status and download size."""
    try:
        config = _tools_config()
        found = asyncio.run(list_tools(adapter_registry(), _containers(config)))
    except (ManifestError, ImagesLockError, ConfigError, RunnerError, OSError) as error:
        _fail(str(error))
    table = Table(show_edge=False)
    for column in ("Name", "Kind", "Scope", "Accepts → Produces", "Pulled", "Size"):
        table.add_column(column, no_wrap=column != "Accepts → Produces")
    for row in found:
        types = f"{', '.join(row.accepts)} → {', '.join(row.produces)}"
        if row.pulled in (Pulled.BUILT_IN, Pulled.NOT_PINNED):
            size = "-"
        elif row.download_size is None:
            size = "size unknown"
        else:
            size = format_size(row.download_size)
        table.add_row(
            Text(row.name),
            Text(row.kind),
            Text(row.scope),
            Text(types),
            Text(row.pulled),
            Text(size),
        )
    Console().print(table)


@providers.command("list")
def providers_list() -> None:
    """List the configured LLM providers: endpoint, where the key comes from (never the key),
    transport, streaming, the roles that use each and where it is defined. Sends nothing."""
    try:
        config = _tools_config()
    except ConfigError as error:
        _fail(str(error))
    summaries = provider_summaries(config)
    if not summaries:
        _echo(
            "No providers are configured; run `vante setup`, or define [providers.<alias>] in "
            f"{global_config_path()}"
        )
        return
    for summary in summaries:
        roles = ", ".join(summary.roles) or "no role"
        _echo(f"{summary.alias}  {summary.base_url}")
        _echo(f"  key: {summary.key}")
        _echo(f"  transport: {summary.transport}")
        _echo(f"  streaming: {'on' if summary.streaming else 'off'}")
        _echo(f"  used by: {roles}")
        _echo(f"  defined in: {summary.defined_in or 'unknown'}")


@tools.command("pull")
def tools_pull(
    names: Annotated[
        list[str] | None,
        typer.Argument(
            help="The adapters or images to pull, e.g. subfinder. Defaults to every pinned image."
        ),
    ] = None,
) -> None:
    """Pull adapter images by their pinned digest. Only this and `vante setup` touch the
    registry."""
    names = names or []
    try:
        config = _tools_config()
        plan = pull_plan(adapter_registry(), names)
        containers = _containers(config)
    except (ManifestError, ImagesLockError, ConfigError, UnknownToolError, OSError) as error:
        _fail(str(error))
    failed = False
    for name in plan.native:
        typer.echo(f"{name}: a native adapter, built into vante, so there is nothing to pull")
    count, total = 0, 0
    for name, image in plan.images:
        try:
            pulled = asyncio.run(
                pull_image(
                    containers,
                    image,
                    platform=config.container.platform,
                    pulling=partial(typer.echo, f"{name}: pulling {image.by_digest}"),
                    progress=lambda line: _echo(f"  {line}"),
                )
            )
        except PullError as error:
            _echo(f"error: {name}: {error}", err=True)
            failed = True
            continue
        except RunnerError as error:
            _fail(str(error))
        size = "size unknown" if pulled.size is None else format_size(pulled.size)
        typer.echo(f"{name}: {'already pulled' if pulled.already_pulled else 'pulled'}, {size}")
        count += 1
        total += pulled.size or 0
    for name in plan.unpinned:
        message = f"{name}: images.lock pins no image for it yet, so there is nothing to pull"
        if names:
            _echo(f"error: {message}", err=True)
            failed = True
        else:
            typer.echo(message)
    if count:
        typer.echo(f"{count} image{'s' if count > 1 else ''}, {format_size(total)} in total")
    if failed:
        raise typer.Exit(1)


@tools.command("info")
def tools_info(
    name: Annotated[str, typer.Argument(help="The adapter to describe, e.g. subfinder.")],
) -> None:
    """Show an adapter's manifest, pinned image, effective limits and hardening exceptions."""
    try:
        project, investigation = _config_dirs()
        config = load_config(project_dir=project, investigation_dir=investigation)
        info = tool_info(
            adapter_registry(),
            name,
            config,
            lambda key: setting_source(key, project_dir=project, investigation_dir=investigation),
        )
    except (ManifestError, ImagesLockError, ConfigError, UnknownAdapterError, OSError) as error:
        _fail(str(error))
    _echo_tool_info(info)
    if project is not None and investigation is None and (names := _investigations(project)):
        typer.echo(
            f"Investigation configs aren't applied here; run it inside {INVESTIGATIONS_DIR}/"
            f"<name> to include one (investigations: {', '.join(names)})"
        )


def _investigations(project: Path) -> list[str]:
    """The names of the project's investigations, which have a config of their own."""
    directory = project / INVESTIGATIONS_DIR
    if not directory.is_dir():
        return []
    return sorted(path.parent.name for path in directory.glob(f"*/{CONFIG_NAME}"))


def _echo_tool_info(info: ToolInfo) -> None:
    def names(items: Sequence[str]) -> str:
        return ", ".join(items) or "none"

    kind = "a container adapter" if info.container else "a native adapter, built into vante"
    fields = {
        "version": info.version or "unknown",
        "scope": info.scope,
        "accepts": names(info.accepts),
        "produces": names(info.produces),
        "batch": "yes" if info.batch else "no",
        "proxy": "yes" if info.proxy else "no",
        "required keys": names(info.required_keys),
    }
    if info.terms is not None:
        fields["terms"] = info.terms
    if info.container:
        if info.image is not None:
            fields["image"] = str(info.image)
            fields["download size"] = (
                "size unknown" if info.download_size is None else format_size(info.download_size)
            )
        else:
            fields["image"] = "none: images.lock pins no image for it yet, so it can't run"
    else:
        fields["timeout"] = f"{info.timeout.total_seconds():g} s"
    if not info.network:
        fields["egress"] = f"{info.egress}: it sends no network traffic"
    elif info.egress_source is None:
        fields["egress"] = f"{info.egress}, the default"
    else:
        how = "pinned" if info.egress_pinned else "selected"
        fields["egress"] = f"{info.egress}, {how} by {info.egress_source}"
    typer.echo(f"{info.name}: {kind}")
    width = max(len(label) for label in fields)
    for label, value in fields.items():
        typer.echo(f"  {label:<{width}}  {value}")
    if not info.container:
        return
    typer.echo("Limits:")
    name_width = max(len(limit.name) for limit in info.limits)
    value_width = max(len(limit.value) for limit in info.limits)
    for limit in info.limits:
        source = "manifest default" if limit.source is None else f"set by {limit.source}"
        typer.echo(f"  {limit.name:<{name_width}}  {limit.value:<{value_width}}  {source}")
    typer.echo(f"Hardening exceptions: {names(info.hardening_exceptions)}")


def egress_network() -> httpcore.AsyncNetworkBackend | None:
    """The network `vante doctor` checks proxies over from the host: `None`, the real one.

    The seam for tests, which replace it with a fake proxy.
    """
    return None


_MARKS = {
    Status.OK: ("✓", "green"),
    Status.WARNING: ("!", "yellow"),
    Status.FAILED: ("✗", "red"),
    Status.SKIPPED: ("-", "dim"),
}


@app.command()
def doctor(
    test_llm: Annotated[
        bool,
        typer.Option(
            "--test-llm",
            help="Also send each LLM provider in use one GET of its models list, to check the "
            "endpoint is reachable and accepts the key. Never requests inference.",
        ),
    ] = False,
) -> None:
    """Check what can run here, and why not: the container runtime, the project's mount,
    images, egress profiles, the LLM configuration, adapters and specialists. Sends nothing to
    an LLM provider unless --test-llm is given. Removes stale leftovers of earlier runs."""
    try:
        project, investigation = _config_dirs()
        config = load_config(project_dir=project, investigation_dir=investigation)
        registry = adapter_registry()
        specialists = load_specialists(specialists_dir(), registry)
        report = asyncio.run(
            diagnose(
                registry,
                _containers(config),
                config,
                project=project,
                network=egress_network(),
                specialists=specialists,
                source=lambda key: setting_source(
                    key, project_dir=project, investigation_dir=investigation
                ),
                test_llm=test_llm,
            )
        )
    except (
        ManifestError,
        ImagesLockError,
        SpecialistError,
        UnknownSpecialistError,
        ConfigError,
        OSError,
    ) as error:
        _fail(str(error))
    source = setting_source("egress.profile", project_dir=project, investigation_dir=investigation)
    selected = "the default" if source is None else f"selected by {source}"
    sections = (
        ("Container runtime", report.runtime),
        ("Project", report.project),
        ("Images", report.images),
        ("Egress profiles", report.egress),
        ("Leftovers", report.leftovers),
        ("LLM", report.llm),
        ("LLM connection (--test-llm)", report.llm_connection),
        (
            f"Adapters, under the egress profile {config.egress.profile} ({selected})",
            report.adapters,
        ),
        ("Specialists", report.specialists),
    )
    console = Console()
    for title, checks in sections:
        if checks:
            _print_checks(console, title, checks)
    if report.ok:
        console.print(Text("Everything selected can run.", style="green"))
        return
    console.print(Text("Something selected can't run.", style="red"))
    raise typer.Exit(1)


def _print_checks(console: Console, title: str | None, checks: Sequence[Check]) -> None:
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


class _TerminalPrompter:
    """`vante setup` talking to the analyst in the terminal; `--yes` gives every yes-or-no
    question its default answer."""

    def __init__(self, *, yes: bool) -> None:
        self._console = Console()
        self._yes = yes

    def report(self, title: str | None, checks: Sequence[Check]) -> None:
        _print_checks(self._console, title, checks)

    def say(self, line: str) -> None:
        _echo(line)

    def ask(self, question: str) -> str:
        return str(typer.prompt(question))

    def confirm(self, question: str, *, default: bool = True) -> bool:
        if self._yes:
            typer.echo(
                f"{question} [{'Y/n' if default else 'y/N'}]: {'y' if default else 'n'} (--yes)"
            )
            return default
        return typer.confirm(question, default=default)

    def secret(self, question: str) -> str:
        return str(typer.prompt(question, hide_input=True))


@app.command()
def setup(
    minimal: Annotated[
        bool, typer.Option("--minimal", help="Skip pulling the adapter images.")
    ] = False,
    test_llm: Annotated[
        bool,
        typer.Option(
            "--test-llm",
            help="Check the connection to each LLM provider in use without asking: one GET of "
            "its models list, never a prompt. Setup saves the settings whatever it finds.",
        ),
    ] = False,
    yes: Annotated[
        bool,
        typer.Option(
            "--yes",
            "-y",
            help="Give every yes-or-no question its default answer, for scripts; that never "
            "opts into the connection check. It still asks at the terminal for a provider, "
            "model or key that isn't configured; to script them, set VANTE_PROVIDERS__<ALIAS>__"
            "BASE_URL, VANTE_PROVIDERS__<ALIAS>__API_KEY and VANTE_MODELS__LEAD instead.",
        ),
    ] = False,
) -> None:
    """Get this machine ready: check the container runtime, pull the adapter images, configure
    an LLM provider and the lead model if none is configured, and store the provider's API key
    in the OS keychain. Safe to run again: it only asks about what isn't done yet."""
    try:
        ready = _run_setup(minimal=minimal, test_llm=test_llm, yes=yes)
    except _SETUP_ERRORS as error:
        _fail(str(error))
    if not ready:
        raise typer.Exit(1)


def _run_setup(*, minimal: bool = False, test_llm: bool = False, yes: bool = False) -> bool:
    """Run `vante setup` in the terminal and say whether this machine is ready; raises one of
    `_SETUP_ERRORS` when setup can't go on."""
    config = load_config()
    ready = run_setup(
        _TerminalPrompter(yes=yes),
        registry=adapter_registry(),
        containers=_containers(config),
        config=config,
        global_config=global_config_path(),
        minimal=minimal,
        test_llm=test_llm,
    )
    if ready:
        Console().print(Text("vante is ready.", style="green"))
    else:
        Console().print(Text("Setup isn't finished; see what failed above.", style="red"))
    return ready


@providers.command("approvals")
def providers_approvals() -> None:
    """List the provider approvals of the current project."""
    try:
        project = find_project(Path.cwd())
        config = load_config(project_dir=project)
        approvals = Approvals().for_project(project)
    except (ProjectError, ConfigError, ApprovalError) as error:
        _fail(str(error))
    if not approvals:
        _echo(f"No provider approvals for the project {project}.")
        return
    _echo(f"Provider approvals for the project {project}:")
    for approval in approvals:
        provider = config.providers.get(approval.alias)
        note = ""
        if provider is None:
            note = " (no longer defined)"
        elif provider.base_url != approval.endpoint:
            note = f" (now points to {provider.base_url}, so vante asks again)"
        _echo(f"  {approval.alias}  {approval.endpoint}  approved {approval.approved_at}{note}")


@providers.command("approve")
def providers_approve(
    name: Annotated[str, typer.Argument(help="The provider alias to approve, e.g. openrouter.")],
) -> None:
    """Approve one provider for the current project, for example ahead of unattended work."""
    try:
        project = find_project(Path.cwd())
        config = load_config(project_dir=project)
        provider = config.providers.get(name)
        if provider is None:
            _fail(f"no provider named {name!r} is defined; {define_provider_advice(name)}")
        if (name, provider.base_url) in trusted_providers(config):
            _echo(
                f"{name} ({provider.base_url}) is a trusted provider: your global role "
                "defaults select it, so it needs no approval."
            )
            return
        Approvals().approve(project, name, provider.base_url)
    except (ProjectError, ConfigError, ApprovalError) as error:
        _fail(str(error))
    _echo(f"Approved {name} ({provider.base_url}) for the project {project}.")
    _echo(sharing_warning())
    _echo(f"To withdraw it, run `vante providers revoke {name}`.")


@providers.command("revoke")
def providers_revoke(
    name: Annotated[str, typer.Argument(help="The provider alias to revoke, e.g. openrouter.")],
) -> None:
    """Withdraw the current project's approval of one provider."""
    try:
        project = find_project(Path.cwd())
        removed = Approvals().revoke(project, name)
    except (ProjectError, ApprovalError) as error:
        _fail(str(error))
    if removed:
        _echo(f"Revoked the approval of {name} for the project {project}.")
    else:
        _echo(f"{name} has no approval for the project {project}; nothing to revoke.")


def dev_run_transport() -> httpx.AsyncBaseTransport | None:
    """The HTTP transport `vante dev run` gives the runner: `None`, the run's egress.

    The seam for tests, which replace it with a fake transport.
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

        async def _run() -> tuple[str, AdapterRunResult]:
            async with project_lock(project):
                name = await choose_investigation(project, Path.cwd(), investigation)
                registry = adapter_registry()
                # A run outside any lead proposes leads for what it created (ADR-0023).
                blackboard = await _blackboard(
                    project, project / INVESTIGATIONS_DIR / name, registry
                )
                result = await run_adapter(
                    project,
                    adapter,
                    entity_id,
                    name,
                    transport=dev_run_transport(),
                    registry=registry,
                    containers=container_cli(),
                    blackboard=blackboard,
                )
                return name, result

        name, result = asyncio.run(_run())
    except (
        SpecialistError,
        UnknownSpecialistError,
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
    for outcome in result.summary.outcomes:
        if outcome.total is not None:
            typer.echo(
                f"The list for {outcome.subject} is incomplete: the source has "
                f"{outcome.total:,} matches."
            )
    _echo_proposals(result.proposals)


def specialists_dir() -> Path:
    """Where specialist definitions live: the built-ins this release ships.

    The seam for tests, which replace it with a fixture directory.
    """
    return bundled_specialists_dir()


@dev.command("specialists")
def dev_specialists() -> None:
    """Print each specialist's status, effective allowlists and unavailable adapters."""
    try:
        project, investigation = _config_dirs()
        _, found = asyncio.run(_capabilities(project, investigation, adapter_registry()))
    except (
        SpecialistError,
        UnknownSpecialistError,
        ManifestError,
        ImagesLockError,
        ConfigError,
        RunnerError,
        OSError,
    ) as error:
        _fail(str(error))

    table = Table(show_edge=False)
    for column in ("Specialist", "Status", "Accepts", "Proposing", "Runnable", "Unavailable"):
        table.add_column(column, no_wrap=column == "Specialist")

    for entry in found:
        status = (
            "enabled" if entry.enabled else f"disabled ({entry.disabled_reason or 'unavailable'})"
        )
        accepts = ", ".join(sorted(t.value for t in entry.effective_accepts)) or "-"
        proposing = (
            ", ".join(
                f"{a.name} (not pulled)" if a.state is AdapterState.PULLABLE else a.name
                for a in entry.proposing_allowlist
            )
            or "-"
        )
        # Outside a session, the allowlist for starting is the runnable adapters.
        runnable = ", ".join(a.name for a in entry.starting_allowlist) or "-"
        unavailable = (
            "; ".join(
                f"{a.name} ({a.reason})"
                for a in entry.adapters
                if a.state is AdapterState.UNAVAILABLE
            )
            or "-"
        )
        table.add_row(
            Text(entry.specialist.name),
            Text(status),
            Text(accepts),
            Text(proposing),
            Text(runnable),
            Text(unavailable),
        )
    Console().print(table)


@dev.command("lead")
def dev_lead(
    lead: Annotated[
        str,
        typer.Argument(help="The vante ID of an approved lead to run, e.g. l1."),
    ],
) -> None:
    """Run one approved lead to completion and print its specialist report."""
    # Lazy import keeps non-agent CLI commands free of LangChain and LangGraph (ADR-0005).
    from vante.agents import LeadDispatcher, LeadDispatchError, open_checkpointer

    lead_id = _lead_id(lead)
    try:
        project = find_project(Path.cwd())

        async def _run() -> FinishedLead:
            async with (
                project_lock(project),
                await Store.open(project) as store,
                open_checkpointer(project) as checkpointer,
            ):
                registry = adapter_registry()
                specialists = load_specialists(specialists_dir(), registry)
                dispatcher = LeadDispatcher(
                    project=project,
                    store=store,
                    checkpointer=checkpointer,
                    registry=registry,
                    containers=container_cli(),
                    specialists=specialists,
                    session_pulls=None,
                    transport=dev_run_transport(),
                    network=egress_network(),
                )
                return await dispatcher.run_lead(lead_id)

        finished = asyncio.run(_run())
    except (
        LeadDispatchError,
        SpecialistError,
        UnknownSpecialistError,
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

    if finished.lead.state is LeadState.FAILED:
        _echo_proposals(finished.proposals)
        _fail(finished.lead.error or f"lead {lead_id} failed")
    if finished.lead.result_summary is not None and finished.lead.result_summary:
        _echo(finished.lead.result_summary)
    _echo_proposals(finished.proposals)


@dev.command("chat")
def dev_chat(
    investigation: Annotated[
        str,
        typer.Argument(help="The investigation to chat in, e.g. acme."),
    ],
    text: Annotated[
        str,
        typer.Argument(help="The message to send to the lead agent."),
    ],
) -> None:
    """Run one lead-agent chat turn in `investigation` and print the reply."""
    # Lazy imports keep non-agent CLI commands free of LangChain and LangGraph (ADR-0005).
    from vante.agents import (
        ChatTurnResult,
        LeadAgentError,
        ReportTurnResult,
        chat_turn,
        open_checkpointer,
    )
    from vante.llm import LlmError

    if not text.strip():
        _fail("chat message must not be blank")

    streamed = False
    ends_with_newline = False

    def on_report(report: ReportTurnResult) -> None:
        if report.summary:
            _echo(report.summary)
        _echo_proposals(report.proposed_leads)

    def on_text(chunk: str) -> None:
        nonlocal streamed, ends_with_newline
        if chunk:
            typer.echo(chunk, nl=False)
            streamed = True
            ends_with_newline = chunk.endswith("\n")

    try:
        project = find_project(Path.cwd())

        async def _run() -> ChatTurnResult:
            async with (
                project_lock(project),
                await Store.open(project) as store,
                open_checkpointer(project) as checkpointer,
            ):
                await store.get_investigation(investigation)
                inv_dir = project / INVESTIGATIONS_DIR / investigation
                config, capabilities = await _capabilities(project, inv_dir, adapter_registry())
                # Unattended: no one can approve a provider here, so the gate fails closed.
                await ProviderGate(project, trusted=trusted_providers(config)).clear(
                    provider_use(
                        config,
                        ModelRole.LEAD,
                        purpose=LEAD_AGENT,
                        source=lambda key: setting_source(
                            key, project_dir=project, investigation_dir=inv_dir
                        ),
                    )
                )
                return await chat_turn(
                    store=store,
                    investigation=investigation,
                    text=text,
                    capabilities=capabilities,
                    config=config,
                    checkpointer=checkpointer,
                    on_text=on_text,
                    on_report=on_report,
                )

        result = asyncio.run(_run())
    except (
        LeadAgentError,
        LlmError,
        ProviderNotApproved,
        ApprovalError,
        SpecialistError,
        UnknownSpecialistError,
        ManifestError,
        ImagesLockError,
        ProjectError,
        RunnerError,
        ConfigError,
        StoreError,
        ValueError,
        OSError,
    ) as error:
        if streamed and not ends_with_newline:
            typer.echo()
        _fail(str(error))

    if streamed:
        if not ends_with_newline:
            typer.echo()
    elif result.reply:
        _echo(result.reply)
    _echo_proposals(result.proposed_leads)


def _entity_id(text: str) -> VanteId:
    try:
        entity_id = VanteId.parse(text)
    except ValueError:
        entity_id = None
    if entity_id is None or entity_id.kind is not IdKind.ENTITY:
        _fail(f"{text!r} is not an entity ID; entity IDs look like e42")
    return entity_id


def _lead_id(text: str) -> VanteId:
    try:
        lead_id = VanteId.parse(text)
    except ValueError:
        lead_id = None
    if lead_id is None or lead_id.kind is not IdKind.LEAD:
        _fail(f"{text!r} is not a lead ID; lead IDs look like l1")
    return lead_id


async def _capabilities(
    project: Path | None, investigation_dir: Path | None, registry: Registry
) -> tuple[Config, tuple[SpecialistCapabilities, ...]]:
    """The config of `project` and `investigation_dir` (each optional), and every specialist's
    capabilities under it, asking the configured container CLI."""
    config = load_config(project_dir=project, investigation_dir=investigation_dir)
    found = await specialist_capabilities(
        config,
        registry,
        _containers(config),
        specialists=load_specialists(specialists_dir(), registry),
        source=lambda key: setting_source(
            key, project_dir=project, investigation_dir=investigation_dir
        ),
    )
    return config, found


async def _blackboard(
    project: Path, investigation_dir: Path | None, registry: Registry
) -> Blackboard:
    """The blackboard under the config of `project` and, if given, an investigation in it."""
    config, found = await _capabilities(project, investigation_dir, registry)
    return Blackboard.from_config(config, found)


def _echo_proposals(leads: Sequence[Lead]) -> None:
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
