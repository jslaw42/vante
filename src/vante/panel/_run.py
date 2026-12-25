"""Running the session inside the Textual app."""

import asyncio
from collections.abc import Awaitable, Callable

from vante.panel._app import SessionApp

type SessionDriver = Callable[[SessionApp, Callable[[], Awaitable[None]]], Awaitable[None]]


async def run_app(panel: SessionApp, start: Callable[[], Awaitable[None]]) -> None:
    """Run the session in Textual's context and propagate failures after terminal cleanup."""

    async def session() -> None:
        try:
            await start()
        finally:
            panel.exit()

    task: asyncio.Task[None] | None = None

    def launch() -> None:
        nonlocal task
        task = asyncio.create_task(session())

    panel.call_after_refresh(launch)
    try:
        await panel.run_async()
    finally:
        if task is not None:
            if not task.done():
                task.cancel()
            await task
