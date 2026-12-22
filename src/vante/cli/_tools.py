"""`vante tools`: the adapters and their images."""

import asyncio
from collections.abc import Sequence
from functools import partial
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.table import Table
from rich.text import Text

from vante.cli._configuration import config_dirs, current_config
from vante.cli._dependencies import Dependencies
from vante.cli._output import echo, report_error
from vante.config import load_config, setting_source
from vante.container_runner import PullError
from vante.project import CONFIG_NAME, INVESTIGATIONS_DIR
from vante.tools import Pulled, ToolInfo, format_size, list_tools, pull_image, pull_plan, tool_info

tools = typer.Typer(no_args_is_help=True, help="List adapters, pull their images, show details.")


@tools.command("list")
def tools_list(ctx: typer.Context) -> None:
    """List every adapter: its kind, scope, entity types, pull status and download size."""
    dependencies = Dependencies.of(ctx)
    config = current_config()
    found = asyncio.run(list_tools(dependencies.registry(), dependencies.containers_for(config)))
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


@tools.command("pull")
def tools_pull(
    ctx: typer.Context,
    names: Annotated[
        list[str] | None,
        typer.Argument(
            help="The adapters or images to pull, e.g. subfinder. Defaults to every pinned image."
        ),
    ] = None,
) -> None:
    """Pull adapter images by their pinned digest. Only this and `vante setup` touch the
    registry."""
    dependencies = Dependencies.of(ctx)
    names = names or []
    config = current_config()
    plan = pull_plan(dependencies.registry(), names)
    containers = dependencies.containers_for(config)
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
                    progress=lambda line: echo(f"  {line}"),
                )
            )
        except PullError as error:
            report_error(f"{name}: {error}")
            failed = True
            continue
        size = "size unknown" if pulled.size is None else format_size(pulled.size)
        typer.echo(f"{name}: {'already pulled' if pulled.already_pulled else 'pulled'}, {size}")
        count += 1
        total += pulled.size or 0
    for name in plan.unpinned:
        message = f"{name}: images.lock pins no image for it yet, so there is nothing to pull"
        if names:
            report_error(message)
            failed = True
        else:
            typer.echo(message)
    if count:
        typer.echo(f"{count} image{'s' if count > 1 else ''}, {format_size(total)} in total")
    if failed:
        raise typer.Exit(1)


@tools.command("info")
def tools_info(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="The adapter to describe, e.g. subfinder.")],
) -> None:
    """Show an adapter's manifest, pinned image, effective limits and hardening exceptions."""
    dependencies = Dependencies.of(ctx)
    project, investigation = config_dirs()
    config = load_config(project_dir=project, investigation_dir=investigation)
    info = tool_info(
        dependencies.registry(),
        name,
        config,
        lambda key: setting_source(key, project_dir=project, investigation_dir=investigation),
    )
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
