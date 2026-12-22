"""`vante init`: create a project, offering `vante setup` first."""

import asyncio
import logging
from collections.abc import Sequence
from pathlib import Path
from typing import Annotated

import typer

from vante.cli._dependencies import Dependencies
from vante.cli._output import report_error
from vante.cli._setup import set_up_machine
from vante.config import ConfigError, global_config_path, lead_model_advice, load_config
from vante.errors import VanteError
from vante.keys import provider_key_advice, providers_without_key
from vante.project import check_project_target, init_project

_logger = logging.getLogger(__name__)


def init(
    ctx: typer.Context,
    directory: Annotated[
        Path,
        typer.Argument(help="Where to create the project. Defaults to the current directory."),
    ] = Path(),
) -> None:
    """Create a project: its config, knowledge base and artifact store. Offers to run
    `vante setup` first when no lead model or no LLM provider key is configured."""
    dependencies = Dependencies.of(ctx)
    check_project_target(directory)
    _offer_setup(dependencies)
    project = asyncio.run(init_project(directory))
    typer.echo(f"Created a project in {project}")
    typer.echo("Next: vante inv new <name> --seed type:value")


def _offer_setup(dependencies: Dependencies) -> None:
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
        if not dependencies.can_ask():
            _advise(no_lead=no_lead, missing=missing)
            return
        question = (
            "No lead model is configured." if no_lead else "No LLM provider key is configured."
        )
        if typer.confirm(f"{question} Run `vante setup` first?", default=True):
            set_up_machine(dependencies)
        return
    except (VanteError, OSError) as error:
        report_error(str(error))
    except (typer.Abort, KeyboardInterrupt):  # Ctrl-D or Ctrl-C
        typer.echo()
    except typer.Exit:
        raise  # a deliberate exit, not a surprise to report
    except Exception as error:  # a keychain backend's or the provider client's own surprise
        _logger.exception("vante setup, offered by vante init, failed")
        report_error(f"{type(error).__name__}: {error}")
    typer.echo("Setup stopped; creating the project anyway. Run `vante setup` to finish it.")


def _advise(*, no_lead: bool, missing: Sequence[str]) -> None:
    """Say what a session still needs and how to configure it."""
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
