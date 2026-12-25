"""`vante setup`: get this machine ready, asking in the terminal."""

from collections.abc import Sequence
from typing import Annotated

import typer
from rich.console import Console
from rich.text import Text

from vante.cli._dependencies import Dependencies
from vante.cli._output import echo, print_checks
from vante.config import global_config_path, load_config
from vante.doctor import Check
from vante.setup import GlobalConfig, SetupOptions, run_setup


class _TerminalPrompter:
    """`vante setup` talking to the analyst in the terminal; `--yes` gives every yes-or-no
    question its default answer."""

    def __init__(self, *, yes: bool) -> None:
        self._console = Console()
        self._yes = yes

    def report(self, title: str | None, checks: Sequence[Check]) -> None:
        print_checks(self._console, title, checks)

    def say(self, line: str) -> None:
        echo(line)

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


def setup(
    ctx: typer.Context,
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
    dependencies = Dependencies.of(ctx)
    ready = set_up_machine(dependencies, minimal=minimal, test_llm=test_llm, yes=yes)
    if not ready:
        raise typer.Exit(1)


def set_up_machine(
    dependencies: Dependencies, *, minimal: bool = False, test_llm: bool = False, yes: bool = False
) -> bool:
    """Run `vante setup` in the terminal and say whether this machine is ready; raises a
    `VanteError` or an `OSError` when setup can't go on."""
    config = load_config()
    ready = run_setup(
        _TerminalPrompter(yes=yes),
        registry=dependencies.registry(),
        containers=dependencies.containers_for(config),
        global_config=GlobalConfig(config=config, path=global_config_path()),
        options=SetupOptions(minimal=minimal, test_llm=test_llm),
    )
    if ready:
        Console().print(Text("vante is ready.", style="green"))
    else:
        Console().print(Text("Setup isn't finished; see what failed above.", style="red"))
    return ready
