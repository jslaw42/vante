"""The session header: the logo with the session's version, project and models beside it."""

from collections.abc import Sequence
from dataclasses import dataclass

from rich.console import Group, RenderableType
from rich.table import Table
from rich.text import Text

_LOGO: tuple[tuple[str, str], ...] = (
    ("    ___     ", "bold cyan"),
    ("   /\\__\\    ", "bold cyan"),
    ("  /:/  /    ", "bold cyan"),
    (" /:/  /     ", "cyan"),
    ("/:/__/  ___ ", "cyan"),
    ("|:|  | /\\__\\", "cyan"),
    ("|:|  |/:/  /", "cyan"),
    ("|:|__/:/  / ", "cyan"),
    (" \\::::/__/  ", "dim cyan"),
    ("  ~~~~      ", "dim cyan"),
)


def _logo() -> Text:
    text = Text()
    for index, (line, style) in enumerate(_LOGO):
        if index:
            text.append("\n")
        text.append(line, style=style)
    return text


@dataclass(frozen=True, kw_only=True)
class SessionHeader:
    """What a session is about: its project and investigation, and the models it may call."""

    version: str
    project: str
    investigation: str
    model: str
    purpose: str = ""
    models: Sequence[str] = ()
    disabled_specialists: int = 0

    def __rich__(self) -> Table:
        """ASCII art on the left with version, project and model beside it."""
        title = Text.assemble(("vante", "bold cyan"), (f" {self.version}", "dim"))
        context = Text.assemble(
            (self.project, "bold"),
            (" / ", "dim"),
            self.investigation,
            (" · ", "dim"),
            (self.model, "dim"),
        )
        right: list[RenderableType] = [title, context]
        details = self._details()
        if details:
            right.append(Text(""))
            right.extend(details)

        grid = Table.grid(padding=(0, 3, 0, 0))
        grid.add_column(no_wrap=True)
        grid.add_column(vertical="middle")
        grid.add_row(_logo(), Group(*right))
        return grid

    def _details(self) -> list[Text]:
        details: list[Text] = []
        if self.purpose:
            details.append(Text.assemble(("Purpose: ", "dim"), self.purpose))
        for index, model_line in enumerate(self.models):
            prefix = "Models: " if index == 0 else " " * 8
            details.append(Text(f"{prefix}{model_line}", style="dim"))
        if self.disabled_specialists:
            noun = "specialist" if self.disabled_specialists == 1 else "specialists"
            line = f"{self.disabled_specialists} {noun} disabled · /status for details"
            details.append(Text(line, style="dim"))
        return details
