"""The session's panel without a session behind it, and what one of its widgets shows."""

from collections.abc import Callable

from prompt_toolkit.history import InMemoryHistory
from textual.widgets import Static

from vante.panel import SessionApp
from vante.progress import JobProgress
from vante.session._command_definition import CompletionSnapshot
from vante.session._commands import VanteCompleter


def panel(
    progress: JobProgress | None = None,
    snapshot: CompletionSnapshot | None = None,
    *,
    status: Callable[[], str] = lambda: "",
    completer: VanteCompleter | None = None,
) -> SessionApp:
    return SessionApp(
        history=InMemoryHistory(),
        completer=completer or VanteCompleter(snapshot),
        model="sonnet",
        investigation="acme",
        policy=lambda: "off",
        status=status,
        progress=progress or JobProgress(),
    )


def rows(app: SessionApp, name: str) -> str:
    widget = app.query_one("#" + name, Static)
    strips = widget.render_lines(widget.region.reset_offset)
    return "\n".join(strip.text.rstrip() for strip in strips)
