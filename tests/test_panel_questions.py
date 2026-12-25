"""Questions in place of the input, and which keys count as their answer."""

import asyncio
import time
from collections.abc import Callable
from functools import partial
from types import SimpleNamespace

import pytest
from panel_support import panel, rows
from rich.console import RenderableType
from rich.text import Text
from textual import events
from textual.pilot import Pilot
from textual.screen import Screen
from textual.widgets import Static

from vante.panel import SessionApp, run_app
from vante.progress import JobProgress
from vante.schema import VanteId


async def test_draft_completion_and_consent() -> None:
    app = panel()
    async with app.run_test() as pilot, asyncio.timeout(5):
        reading = asyncio.create_task(app.read())
        await pilot.press("/", "a", "p")
        assert rows(app, "completions").startswith("› /approve")
        app.pause()
        assert await reading is None
        await pilot.press("y", "enter")
        asking = asyncio.create_task(app.ask("Pull? [Y/n] ", default=True))
        await pilot.pause()
        assert "Pull?" in rows(app, "editor")
        await pilot.press("ctrl+c")
        assert not await asking
        reading = asyncio.create_task(app.read())
        await pilot.press("tab", "enter")
        assert await reading == "/approve "


@pytest.mark.parametrize(
    ("keys", "default", "answer"),
    [
        (["enter"], True, True),
        (["enter"], False, False),
        (["n", "enter"], True, False),
        (["y", "enter"], False, True),
    ],
)
async def test_answers(keys: list[str], default: bool, answer: bool) -> None:
    app = panel()
    async with app.run_test() as pilot, asyncio.timeout(3):
        asking = asyncio.create_task(app.ask("Go on? ", default=default))
        await pilot.pause()
        await pilot.press(*keys)
        assert await asking is answer


async def test_a_question_is_answered_outside_textuals_test_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # `run_test` sets the app's own task, which `run_async` never does (Textual 8.2.8).
    app = panel()
    monkeypatch.setattr(app, "run_async", partial(app.run_async, headless=True, size=(80, 24)))
    answers: list[bool] = []

    async def start() -> None:
        asking = asyncio.create_task(app.ask("Go on? ", default=False))
        app.post_message(events.Key("y", "y"))
        app.post_message(events.Key("enter", "\r"))
        answers.append(await asking)

    async with asyncio.timeout(5):
        await run_app(app, start)
    assert answers == [True]


async def test_an_answer_counts_only_once_the_question_is_painted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = panel()
    monkeypatch.setattr(app, "run_async", partial(app.run_async, headless=True, size=(80, 24)))
    log: list[str] = []

    def accept_from_now() -> float:
        log.append("accepts answers")
        return time.monotonic()

    async def start() -> None:
        display = app._display

        def record(screen: Screen[object], renderable: RenderableType | None) -> None:
            if renderable is not None and "Pull?" in str(app.query_one("#editor", Static).content):
                log.append("painted")
            display(screen, renderable)

        monkeypatch.setattr(app, "_display", record)
        monkeypatch.setattr("vante.panel._app.time", SimpleNamespace(monotonic=accept_from_now))
        # Work already waiting on the screen must not make it report a refresh early.
        app.screen.call_later(lambda: None)
        asking = asyncio.create_task(app.ask("Pull? [Y/n] ", default=True))
        while "accepts answers" not in log:
            await asyncio.sleep(0)
        app.post_message(events.Key("enter", "\r"))
        assert await asking

    async with asyncio.timeout(5):
        await run_app(app, start)
    assert log[0] == "painted"


async def test_disclosures_are_visible_beside_many_jobs() -> None:
    progress = JobProgress()
    app = panel(progress)
    async with app.run_test() as pilot, asyncio.timeout(4):
        reading = asyncio.create_task(app.read())
        for n in range(1, 11):
            progress.queue(VanteId.parse(f"l{n}"))
        app.transcript.header(Text("header\n" * 50))
        await pilot.press("pageup")
        app.pause()
        assert await reading is None
        app.transcript.notice(Text("Provider details"))
        await pilot.pause()
        assert rows(app, "unseen") == "↓ 1 new"
        question = asyncio.create_task(app.ask("Approve?", default=False, drop_typeahead=True))
        await pilot.pause()
        assert app.transcript.scroll_y == app.transcript.max_scroll_y
        assert not app.query_one("#unseen").display
        await pilot.press("n", "enter")
        assert not await question


async def test_an_answer_typed_right_after_the_paint_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = panel()
    async with app.run_test(), asyncio.timeout(4):
        after_refresh = app.call_after_refresh

        def refresh_then_type(callback: Callable[[], None]) -> bool:
            def painted() -> None:
                # The keys come before ask() runs again.
                callback()
                app.post_message(events.Key("y", "y"))
                app.post_message(events.Key("enter", "\r"))

            return after_refresh(painted)

        monkeypatch.setattr(app, "call_after_refresh", refresh_then_type)
        assert await app.ask("Approve?", default=False, drop_typeahead=True)


def watch_input(app: SessionApp, monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    """Record whether the input is mounted, displayed and non-empty, now and in each painted frame.

    Sampling on paint rather than polling keeps the watcher off the CPU between frames: Pilot
    waits for the process to go idle after each key, and a busy poller makes those waits run
    towards their one-second cap.
    """
    editor = app.query_one("#editor", Static)
    seen: list[bool] = []

    def sample() -> None:
        content = editor.content
        shown = isinstance(content, Text) and bool(content.plain.strip())
        seen.append(editor.is_mounted and editor.display and shown)

    display = app._display

    def record(screen: Screen[object], renderable: RenderableType | None) -> None:
        if renderable is not None:
            sample()
        display(screen, renderable)

    # The frame already on screen isn't painted again until something changes.
    sample()
    monkeypatch.setattr(app, "_display", record)
    return seen


async def test_input_stays_on_screen_across_submits_and_questions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = panel()
    async with app.run_test() as pilot, asyncio.timeout(5):
        # A question before the first read, such as an image pull at startup.
        asking = asyncio.create_task(app.ask("Pull? [Y/n] ", default=True))
        await pilot.pause()
        with monkeypatch.context() as patch:
            seen = watch_input(app, patch)
            await submit_and_answer(app, pilot, asking)
        assert seen
        assert all(seen), seen.index(False)


async def submit_and_answer(
    app: SessionApp, pilot: Pilot[None], startup_question: asyncio.Task[bool]
) -> None:
    await pilot.press("enter")
    assert await startup_question
    await pilot.pause()
    for line in ("hello", "/status"):
        reading = asyncio.create_task(app.read())
        await pilot.press(*line, "enter")
        assert await reading == line
        await pilot.pause()
    reading = asyncio.create_task(app.read())
    await pilot.press("d", "r")
    app.pause()
    assert await reading is None
    asking = asyncio.create_task(app.ask("Quit? [y/N] ", default=False))
    await pilot.pause()
    assert "Quit?" in rows(app, "editor")
    await pilot.press("enter")
    assert not await asking
    await pilot.pause()
    assert "❯ dr" in rows(app, "editor")
