"""The root command: its options, what happens before any command, and how errors are shown."""

import errno
from collections.abc import Generator
from contextlib import contextmanager
from typing import Annotated, Any, override

import typer
from typer.core import TyperGroup

from vante import __version__
from vante.cli._dependencies import Dependencies
from vante.cli._output import fail
from vante.error_log import install_error_log
from vante.errors import VanteError
from vante.keys import register_process_secrets
from vante.redaction import redact_exception, redacting_errors
from vante.telemetry import apply_process_tracing


def _required_keys(dependencies: Dependencies) -> frozenset[str]:
    """The adapter keys the known adapters need; none if the registry fails to load, which the
    command that uses it reports."""
    try:
        return dependencies.registry().required_keys
    except Exception:  # noqa: BLE001 - the command that uses the registry reports it
        return frozenset()


@contextmanager
def _redacted_usage_errors(ctx: typer.Context) -> Generator[None]:
    """Redact the arguments a usage error quotes before Typer shows it (ADR-0014)."""
    try:
        yield
    except typer.TyperException as error:  # Click's usage errors, which Typer shows itself
        # Root parsing and command lookup can fail before the app callback runs.
        if ctx.invoked_subcommand is None:
            register_process_secrets(required_keys=_required_keys(Dependencies.of(ctx)))
        redact_exception(error)
        raise


@contextmanager
def _reported_failures() -> Generator[None]:
    """Show an error meant for the analyst as a message and exit with status 1.

    Commands let these errors through unless they have something to add, such as which file
    couldn't be written. Any other error is a bug in vante and keeps its traceback.
    """
    try:
        yield
    # These two are the analyst's to fix as well: a directory they can't write, or text that
    # can't be encoded, from an argument that isn't UTF-8 or for a terminal that isn't.
    except (VanteError, OSError, UnicodeEncodeError) as error:
        if isinstance(error, OSError) and error.errno == errno.EPIPE:
            raise  # Typer exits quietly when the reader of the output is gone
        fail(str(error))


class RootGroup(TyperGroup):
    """The root group: reports failures, and redacts usage errors and every error that escapes
    a command.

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
        with _reported_failures(), _redacted_usage_errors(ctx):
            return super().invoke(ctx)


def _print_version(value: bool) -> None:
    if value:
        typer.echo(f"vante {__version__}")
        raise typer.Exit


def main(
    ctx: typer.Context,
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
    dependencies = Dependencies.of(ctx)
    apply_process_tracing()
    register_process_secrets(required_keys=_required_keys(dependencies))
    install_error_log()  # after the secrets, so that nothing reaches it unredacted
