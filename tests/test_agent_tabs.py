"""The session's agent tabs and agent view, driven headlessly like the rest of the panel."""

import asyncio
from collections.abc import AsyncGenerator, Callable, Generator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import replace
from datetime import UTC, datetime

import pytest
from panel_support import panel, rows
from textual.pilot import Pilot

from vante.agent_tabs import AgentView
from vante.panel import SessionApp
from vante.progress import JobProgress, track_step
from vante.schema import EntityType, Scope, VanteId
from vante.store import Actor, Lead, LeadState, StoredEntity
from vante.transcript import BusyIndicator

NOW = datetime(2026, 12, 22, 9, 30, tzinfo=UTC)


def lead(number: int, specialist: str) -> Lead:
    return Lead(
        id=VanteId.parse(f"l{number}"),
        investigation="acme",
        specialist=specialist,
        subjects=(),
        rationale=f"Why {specialist} should look",
        scope=Scope.PASSIVE,
        proposed_by=Actor.ANALYST,
        depth=0,
        state=LeadState.RUNNING,
        created_at=NOW,
        updated_at=NOW,
        started_at=datetime.now(UTC),
    )


MAPPER = lead(3, "infra-mapper")
PROFILER = lead(4, "org-profiler")
READER = lead(7, "page-reader")
ACME = StoredEntity(
    id=VanteId.parse("e1"),
    type=EntityType.DOMAIN,
    value="acme.example",
    normalized_key="acme.example",
    attributes={},
    evidence=(),
)


def done(job: Lead, error: str | None = None) -> Lead:
    state = LeadState.DONE if error is None else LeadState.FAILED
    return replace(job, state=state, error=error, finished_at=datetime.now(UTC))


@contextmanager
def running(progress: JobProgress, job: Lead) -> Generator[None]:
    progress.queue(job.id)
    with progress.running(job, (ACME,)):
        yield


@asynccontextmanager
async def reading(
    app: SessionApp, width: int = 120, height: int = 24
) -> AsyncGenerator[Pilot[None]]:
    """The app with the input shown, as while the session waits for the analyst."""
    async with app.run_test(size=(width, height)) as pilot, asyncio.timeout(5):
        task = asyncio.create_task(app.read())
        await pilot.pause()
        yield pilot
        if not task.done():
            app.pause()
        await task


def tabs(app: SessionApp) -> str:
    return rows(app, "agents")


def view(app: SessionApp) -> str:
    """What the agent view shows, or nothing while the lead agent's transcript does."""
    widget = app.query_one(AgentView)
    if not widget.display:
        return ""
    content = widget.children[0]
    return "\n".join(
        "".join(segment.text for segment in strip).rstrip()
        for strip in content.render_lines(content.region.reset_offset)
    )


async def test_tabs_name_each_agent_and_mark_its_state() -> None:
    progress = JobProgress()
    app = panel(progress)
    async with reading(app) as pilot:
        assert tabs(app) == ""
        with running(progress, MAPPER), running(progress, PROFILER), track_step("model_call"):
            progress.queue(READER.id)
            progress.describe(READER, ())
            progress.finish(done(MAPPER))
            progress.finish(done(PROFILER, "timed out"))
            await pilot.pause()

            assert tabs(app).strip() == (
                "· lead agent  ✓ l3 infra-mapper  ✗ l4 org-profiler  ○ l7 page-reader"
            )


async def test_running_tab_has_a_spinner_but_not_the_current_step() -> None:
    progress = JobProgress()
    app = panel(progress)
    async with reading(app) as pilot:
        with running(progress, MAPPER), track_step("crtsh"):
            await pilot.pause()
            assert "l3 infra-mapper" in tabs(app)
            assert "crtsh" not in tabs(app)
            before = tabs(app)
            while tabs(app) == before:
                await asyncio.sleep(0.01)


async def test_narrow_tabs_drop_names_and_keep_the_open_one_in_view() -> None:
    progress = JobProgress()
    app = panel(progress)
    async with reading(app, width=40) as pilot:
        for number in range(1, 13):
            progress.queue(VanteId.parse(f"l{number}"))
            progress.describe(lead(number, "infra-mapper"), ())
        await pilot.pause()
        assert "infra-mapper" not in tabs(app)
        assert "l1 " in tabs(app)
        assert "l12" not in tabs(app)
        assert tabs(app).endswith("…")

        await pilot.press("left")
        assert tabs(app).startswith("…")
        assert "l12" in tabs(app)
        assert len(tabs(app)) <= 40


async def test_open_tab_is_one_even_highlight() -> None:
    progress = JobProgress()
    app = panel(progress)
    async with reading(app) as pilot:
        with running(progress, MAPPER):
            await pilot.press("right")
            (strip,) = app.query_one("#agents").render_lines(
                app.query_one("#agents").region.reset_offset
            )
            styles = {
                (s.style.color, s.style.bgcolor)
                for s in strip
                if s.style is not None and s.style.reverse is True
            }
            assert len(styles) == 1


async def test_arrows_on_an_empty_input_walk_the_tabs() -> None:
    progress = JobProgress()
    app = panel(progress)
    async with reading(app) as pilot:
        with running(progress, MAPPER):
            with track_step("run_adapter"), track_step("dns", egress="direct"):
                pass
            await pilot.press("right")
            shown = view(app)
            assert "l3 infra-mapper · running" in shown
            assert "acme.example" in shown
            assert "Why infra-mapper should look" in shown
            assert "✓ dns" in shown
            assert "direct" in shown
            # The tool call that only wrapped the adapter run would repeat it.
            assert "run adapter" not in shown

            await pilot.press("right")
            assert view(app) == ""
            await pilot.press("ctrl+j")
            assert "l3 infra-mapper" in view(app)
            await pilot.press("escape")
            assert view(app) == ""

            # With a draft, the arrows edit it.
            await pilot.press("a", "left", "b")
            assert "❯ ba" in rows(app, "editor")
            assert view(app) == ""


async def test_escape_leaves_the_agent_before_it_interrupts_the_chat() -> None:
    progress = JobProgress()
    app = panel(progress)
    interrupted: list[bool] = []

    def interrupt() -> bool:
        interrupted.append(True)
        return True

    app._interrupt = interrupt
    async with reading(app) as pilot:
        with running(progress, MAPPER):
            await pilot.press("right", "escape")
            assert (view(app), interrupted) == ("", [])
            await pilot.press("escape")
            assert interrupted == [True]


async def test_reasoning_shows_with_its_own_agent() -> None:
    progress = JobProgress()
    app = panel(progress, status=lambda: "✻ Thinking… 1s")
    async with reading(app) as pilot:
        with running(progress, MAPPER), track_step("model_call"):
            app.thinking("l3", "Three hosts share a certificate.")
            await pilot.pause()
            assert str(app.transcript.query_one(BusyIndicator).content) == "✻ Thinking… 1s"
            assert "✻ lead agent" in tabs(app)
            await pilot.press("right")
            assert "thinking" in view(app)
            assert "Three hosts share a certificate." in view(app)


async def test_finished_agent_stays_open_until_the_analyst_leaves_it() -> None:
    progress = JobProgress()
    app = panel(progress)
    async with reading(app) as pilot:
        with running(progress, MAPPER):
            await pilot.press("right")
        progress.finish(done(MAPPER), proposals=2, claims=1)
        await pilot.pause()
        assert "Done · 2 proposals · 1 claim" in view(app)

        progress.reported(progress.finished((MAPPER.id,)))
        await pilot.pause()
        assert "Done · 2 proposals · 1 claim" in view(app)
        assert "l3" in tabs(app)

        await pilot.press("escape")
        assert (view(app), tabs(app)) == ("", "")


async def test_kept_agent_stays_in_its_place_among_the_tabs() -> None:
    progress = JobProgress()
    app = panel(progress)
    async with reading(app) as pilot:
        with running(progress, PROFILER), running(progress, MAPPER):
            await pilot.press("right", "right")
            assert "l3 infra-mapper" in view(app)
            progress.finish(done(MAPPER))
            await pilot.pause()
            progress.reported(progress.finished((MAPPER.id,)))
            await pilot.pause()
            assert tabs(app).index("l4") < tabs(app).index("l3")


async def test_failed_agent_shows_why() -> None:
    progress = JobProgress()
    app = panel(progress)
    async with reading(app) as pilot:
        with running(progress, MAPPER):
            await pilot.press("right")
        progress.finish(done(MAPPER, "no adapters left"))
        await pilot.pause()
        assert "Failed: no adapters left" in view(app)


async def test_cancelled_agent_returns_to_the_lead_agent() -> None:
    progress = JobProgress()
    app = panel(progress)
    async with reading(app) as pilot:
        with running(progress, MAPPER):
            await pilot.press("right")
            assert "running" in view(app)
        progress.remove(MAPPER.id)
        await pilot.pause()
        assert (view(app), tabs(app)) == ("", "")


async def send(app: SessionApp, pilot: Pilot[None]) -> None:
    await pilot.press("h", "i", "enter")


async def search(app: SessionApp, pilot: Pilot[None]) -> None:
    await pilot.press("ctrl+f")


async def question(app: SessionApp, pilot: Pilot[None]) -> None:
    app.pause()
    await pilot.pause()
    asking = asyncio.create_task(app.ask("Pull the image? ", default=False))
    await pilot.pause()
    await pilot.press("enter")
    assert not await asking


@pytest.mark.parametrize("action", [send, search, question])
async def test_transcript_returns_when_the_analyst_needs_it(
    action: Callable[[SessionApp, Pilot[None]], object],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    progress = JobProgress()
    app = panel(progress)
    # The action itself must uncover the transcript, not the next periodic redraw.
    monkeypatch.setattr(app, "set_interval", lambda *_args, **_kwargs: None)
    async with reading(app) as pilot:
        with running(progress, MAPPER):
            await pilot.press("right")
            assert view(app)
            result = action(app, pilot)
            assert asyncio.iscoroutine(result)
            await result
            await pilot.pause()
            assert view(app) == ""


async def test_agent_view_follows_its_newest_step_and_pages_back() -> None:
    progress = JobProgress()
    app = panel(progress)
    async with reading(app, height=16) as pilot:
        with running(progress, MAPPER):
            for number in range(30):
                with track_step(f"step_{number}"):
                    pass
            await pilot.press("right")
            await pilot.pause()
            widget = app.query_one(AgentView)
            assert widget.scroll_y == widget.max_scroll_y > 0
            transcript = app.transcript.scroll_y
            await pilot.press("pageup")
            assert widget.scroll_y < widget.max_scroll_y
            assert app.transcript.scroll_y == transcript
            with track_step("another"):
                await pilot.pause()
                assert widget.scroll_y < widget.max_scroll_y
