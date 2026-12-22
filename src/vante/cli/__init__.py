"""Command-line entry point: it assembles the commands and exports `app`.

Each command group has a module, and so has each top-level command. They parse arguments and
print; the other areas do the work. What a command uses from outside vante is passed to it as
`Dependencies`, in the context object.
"""

import typer

from vante.cli._dev import dev
from vante.cli._doctor import doctor
from vante.cli._export import export
from vante.cli._graph import graph
from vante.cli._init import init
from vante.cli._inv import inv
from vante.cli._ls import ls
from vante.cli._open import open_session
from vante.cli._providers import providers
from vante.cli._root import RootGroup, main
from vante.cli._setup import setup
from vante.cli._tools import tools

__all__ = ["app"]

app = typer.Typer(
    cls=RootGroup,
    no_args_is_help=True,
    add_completion=False,
    # A traceback's locals can hold a secret that no message shows (ADR-0014).
    pretty_exceptions_show_locals=False,
)
app.callback()(main)

# `vante --help` lists the commands and the groups in this order.
app.command()(init)
app.command("open")(open_session)
app.command()(export)
app.command()(graph)
app.command()(doctor)
app.command()(setup)

app.add_typer(inv, name="inv")
app.add_typer(ls, name="ls")
app.add_typer(tools, name="tools")
app.add_typer(providers, name="providers")
app.add_typer(dev, name="dev", hidden=True)
