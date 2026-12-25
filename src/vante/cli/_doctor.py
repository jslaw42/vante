"""`vante doctor`: check what can run here."""

import asyncio
from typing import Annotated

import typer
from rich.console import Console
from rich.text import Text

from vante.cli._configuration import config_dirs
from vante.cli._dependencies import Dependencies
from vante.cli._output import print_checks
from vante.config import load_config, setting_source
from vante.doctor import EffectiveConfig, Machine, diagnose
from vante.specialists import load_specialists


def doctor(
    ctx: typer.Context,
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
    dependencies = Dependencies.of(ctx)
    project, investigation = config_dirs()
    config = load_config(project_dir=project, investigation_dir=investigation)
    registry = dependencies.registry()
    specialists = load_specialists(dependencies.specialists_dir, registry)
    report = asyncio.run(
        diagnose(
            registry,
            Machine(containers=dependencies.containers_for(config), network=dependencies.network),
            EffectiveConfig(
                config=config,
                project=project,
                source=lambda key: setting_source(
                    key, project_dir=project, investigation_dir=investigation
                ),
            ),
            specialists=specialists,
            test_llm=test_llm,
        )
    )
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
            print_checks(console, title, checks)
    if report.ok:
        console.print(Text("Everything selected can run.", style="green"))
        return
    console.print(Text("Something selected can't run.", style="red"))
    raise typer.Exit(1)
