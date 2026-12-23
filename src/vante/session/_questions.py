"""Yes/no questions in the bottom panel, and the turns they take there with the input."""

import asyncio
from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager

from vante.adapters.images import download_size
from vante.adapters.registry import Registry
from vante.approvals import ProviderUse, describe_use
from vante.panel import SessionApp
from vante.schema import VanteId
from vante.session._rendering import Display
from vante.tools import format_size


class Questions:
    """Asks the analyst one question at a time, ahead of the input."""

    def __init__(self, panel: SessionApp, display: Display, registry: Registry) -> None:
        self._panel = panel
        self._display = display
        self._registry = registry
        self._terminal = asyncio.Lock()
        self._waiting = 0

    async def ask(self, question: str, *, default: bool, drop_typeahead: bool = False) -> bool:
        """Ask a yes/no question once any streamed reply has finished; Ctrl-D answers no."""
        await self._display.stream_ended()
        async with self._question():
            try:
                return await self._panel.ask(
                    question, default=default, drop_typeahead=drop_typeahead
                )
            except EOFError:
                return False

    async def confirm_pull(self, name: str) -> bool:
        """Ask to pull the image of the adapter `name`."""
        size = download_size(self._registry.images[name])
        detail = "size unknown" if size is None else f"≈{format_size(size)}"
        return await self.ask(
            f"{name}'s image isn't pulled ({detail}). Pull it now? [Y/n] ", default=True
        )

    async def confirm_provider(self, use: ProviderUse) -> bool:
        """Show where `use` would send data and ask for the analyst's affirmative approval."""
        for line in describe_use(use):
            self._display.notice_now(line, style="yellow")
        return await self.ask(
            f"Approve {use.alias} for this project? [y/N] ", default=False, drop_typeahead=True
        )

    async def confirm_quit(self, active: Sequence[VanteId]) -> bool:
        """Ask before cancelling the `active` jobs on exit. Returns `True` when exit is
        confirmed."""
        if not active:
            return True
        ids = ", ".join(str(lid) for lid in active)
        noun = "1 job is" if len(active) == 1 else f"{len(active)} jobs are"
        self._display.notice_now(
            f"{noun} still running ({ids}). Cancel and return leads to approved?",
            style="yellow",
        )
        try:
            async with self._question():
                if await self._panel.ask("Cancel running jobs and quit? [y/N] ", default=False):
                    return True
        except EOFError:
            # Ctrl-D at the question confirms, so Ctrl-D twice quits.
            return True
        self._display.notice_now("Staying in session.")
        return False

    @asynccontextmanager
    async def input(self) -> AsyncGenerator[None]:
        """Hold the bottom panel for the input once no question waits for it.

        A question that arrives while another one shows has no input to pause, so the input
        would otherwise keep it waiting until the analyst's next line.
        """
        while True:
            async with self._terminal:
                if not self._waiting:
                    yield
                    return
            # A cancelled question may still have to leave.
            await asyncio.sleep(0)

    @asynccontextmanager
    async def _question(self) -> AsyncGenerator[None]:
        """Hold the bottom panel for a question, pausing the input if it is being read."""
        self._waiting += 1
        try:
            # Once is enough: a second pause would answer the first question.
            if self._waiting == 1:
                self._panel.pause()
            async with self._terminal:
                yield
        finally:
            self._waiting -= 1
