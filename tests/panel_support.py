"""The session's panel without a session behind it, and what one of its widgets shows."""

from collections.abc import Callable
from dataclasses import dataclass

from prompt_toolkit.history import InMemoryHistory
from rich.segment import Segment
from textual.widget import Widget
from textual.widgets import Static

from vante.panel import OpenInvestigation, SessionApp
from vante.progress import JobProgress
from vante.session._command_definition import CompletionSnapshot
from vante.session._commands import VanteCompleter


@dataclass
class FakeActivity:
    """A lead agent that shows `status` and counts as interrupted when `interrupt` says so."""

    status: Callable[[], str]
    interrupt: Callable[[], bool]

    def queued(self) -> str:
        return ""


def panel(
    progress: JobProgress | None = None,
    snapshot: CompletionSnapshot | None = None,
    *,
    status: Callable[[], str] = lambda: "",
    interrupt: Callable[[], bool] = lambda: False,
    completer: VanteCompleter | None = None,
) -> SessionApp:
    return SessionApp(
        history=InMemoryHistory(),
        completer=completer or VanteCompleter(snapshot),
        investigation=OpenInvestigation(name="acme", model="sonnet", policy=lambda: "off"),
        activity=FakeActivity(status, interrupt),
        progress=progress or JobProgress(),
    )


def rows(app: SessionApp, name: str) -> str:
    widget = app.query_one("#" + name, Static)
    strips = widget.render_lines(widget.region.reset_offset)
    return "\n".join(strip.text.rstrip() for strip in strips)


def backgrounds(widget: Widget) -> set[str]:
    """Collect the background colours of every cell, gutter included."""
    colours: set[str] = set()
    for strip in widget.render_lines(widget.region.reset_offset):
        assert strip.cell_length == widget.region.width
        colours.update(background(segment) for segment in strip)
    return colours


CURSOR = "#acb1aa"


def background(segment: Segment) -> str:
    assert segment.style is not None
    assert segment.style.bgcolor is not None
    return segment.style.bgcolor.name


def colours(widget: Widget, y: int) -> list[tuple[str, str]]:
    """Each run of text on row `y` of `widget` with its foreground colour, blanks left out."""
    runs: list[tuple[str, str]] = []
    for segment in widget.render_lines(widget.region.reset_offset)[y]:
        if segment.text.strip():
            assert segment.style is not None
            assert segment.style.color is not None
            runs.append((segment.text.strip(), segment.style.color.name))
    return runs


def marked(entry: Widget, attribute: str) -> list[str]:
    """The text of every rendered cell run in `entry` drawn with `attribute`, such as reverse."""
    runs: list[str] = []
    for y in range(entry.size.height):
        for segment in entry.render_line(y):
            if segment.style is not None and getattr(segment.style, attribute):
                runs.append(segment.text)
    return runs
