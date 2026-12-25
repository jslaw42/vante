"""Searching the transcript with Ctrl-F."""

import asyncio

import pytest
from panel_support import marked, panel, rows
from rich.text import Text
from textual import events
from textual.widget import Widget

from vante.panel import SessionApp
from vante.transcript import BusyIndicator, Reply, reply_markdown


async def test_a_phrase_wrapped_in_a_message_is_found() -> None:
    app = panel()
    async with app.run_test(size=(20, 14)) as pilot, asyncio.timeout(5):
        app.transcript.analyst_message(Text("x" * 14 + " Jane " + "y" * 30))
        reading = asyncio.create_task(app.read())
        await pilot.press("ctrl+f")
        app.post_message(events.Paste("jane " + "y" * 30))
        await pilot.pause()
        assert "match 1 of 1" in rows(app, "footer")
        await pilot.press("escape")
        app.pause()
        assert await reading is None


def in_view(app: SessionApp, entry: Widget) -> bool:
    view = app.transcript
    top = view.scroll_y
    return top <= entry.virtual_region.y < top + view.scrollable_content_region.height


async def test_ctrl_f_steps_through_matches_and_esc_restores_the_draft() -> None:
    app = panel()
    async with app.run_test(size=(40, 12)) as pilot, asyncio.timeout(5):
        view = app.transcript
        view.notice(Text("Alpha host"))
        view.notice(Text("line\n" * 30))
        view.notice(Text("alpha again"))
        view.notice(Text("line\n" * 30))
        await pilot.pause()
        first, second = view.children[0], view.children[2]
        reading = asyncio.create_task(app.read())
        await pilot.press("d", "r", "ctrl+f", *"ALPHA")
        assert "find: ALPHA" in rows(app, "editor")
        assert "match 2 of 2" in rows(app, "footer")
        assert in_view(app, second)
        await pilot.press("up")
        assert "match 1 of 2" in rows(app, "footer")
        assert in_view(app, first)
        await pilot.press("enter")
        assert "match 2 of 2" in rows(app, "footer")
        assert in_view(app, second)
        await pilot.press("down")
        assert "match 1 of 2" in rows(app, "footer")
        await pilot.press("escape")
        assert "❯ dr" in rows(app, "editor")
        assert "match" not in rows(app, "footer")
        await pilot.press("enter")
        assert await reading == "dr"


@pytest.mark.parametrize("no_color", ["", "1"])
async def test_current_match_is_reverse_video_and_reflows(
    monkeypatch: pytest.MonkeyPatch, no_color: str
) -> None:
    monkeypatch.setenv("NO_COLOR", no_color)
    app = panel()
    async with app.run_test(size=(80, 16)) as pilot, asyncio.timeout(5):
        view = app.transcript
        reply = Reply(view)
        reply.feed("filler " * 60 + "Needle here, and another needle.\n\n")
        reply.flush()
        await pilot.pause()
        entry = view.entries[0]
        original = entry.content
        reading = asyncio.create_task(app.read())
        await pilot.press("ctrl+f", *"needle")
        await pilot.pause()
        assert "match 2 of 2" in rows(app, "footer")
        assert marked(entry, "reverse") == ["needle"]
        assert marked(entry, "underline") == ["Needle"]
        height = entry.size.height
        await pilot.resize_terminal(30, 16)
        await pilot.pause()
        assert entry.size.height > height
        assert marked(entry, "reverse") == ["needle"]
        assert "match 2 of 2" in rows(app, "footer")
        await pilot.press("escape")
        await pilot.pause()
        assert entry.content is original
        assert not marked(entry, "reverse")
        app.pause()
        assert await reading is None


@pytest.mark.parametrize("reply", [False, True])
async def test_search_finds_a_long_id_across_folds_on_resize(reply: bool) -> None:
    app = panel()
    identifier = "0123456789abcdef0123456789abcdef"
    async with app.run_test(size=(16, 16)) as pilot:
        view = app.transcript
        if reply:
            view.reply_block(reply_markdown(identifier), first=True)
        else:
            view.notice(Text(identifier))
        await pilot.pause()
        reading = asyncio.create_task(app.read())
        await pilot.press("ctrl+f")
        app.post_message(events.Paste(identifier))
        await pilot.pause()
        for width in (16, 22, 60):
            await pilot.resize_terminal(width, 16)
            await pilot.pause()
            assert "match 1 of 1" in rows(app, "footer")
            assert "".join(marked(view.entries[0], "reverse")).replace(" ", "") == identifier
        app.pause()
        assert await reading is None


async def test_a_phrase_matches_across_a_line_wrap() -> None:
    app = panel()
    async with app.run_test(size=(20, 12)) as pilot, asyncio.timeout(5):
        view = app.transcript
        view.notice(Text("x" * 14 + " Jane Doe"))
        await pilot.pause()
        entry = view.entries[0]
        assert entry.size.height == 2
        reading = asyncio.create_task(app.read())
        await pilot.press("ctrl+f", *"jane doe")
        await pilot.pause()
        assert "match 1 of 1" in rows(app, "footer")
        assert "".join(marked(entry, "reverse")).split() == ["Jane", "Doe"]
        app.pause()
        assert await reading is None


async def test_the_busy_indicator_is_never_searched() -> None:
    app = panel(status=lambda: "needle check · 3s")
    async with app.run_test(size=(80, 16)) as pilot, asyncio.timeout(5):
        view = app.transcript
        view.notice(Text("one needle"))
        app.thinking("lead", "a needle in the reasoning")
        await pilot.pause()
        busy = app.query_one(BusyIndicator)
        reading = asyncio.create_task(app.read())
        await pilot.press("ctrl+f", *"needle")
        await pilot.pause()
        assert "match 1 of 1" in rows(app, "footer")
        assert not marked(busy, "reverse")
        assert not marked(busy, "underline")
        app.pause()
        assert await reading is None


async def test_trimmed_entries_are_reported_as_not_searchable() -> None:
    app = panel()
    async with app.run_test(size=(80, 12)) as pilot, asyncio.timeout(10):
        view = app.transcript
        view.notice(Text("entry kept"))
        await pilot.pause()
        reading = asyncio.create_task(app.read())
        await pilot.press("ctrl+f", *"entry 0")
        assert "no matches" in rows(app, "footer")
        assert "trimmed" not in rows(app, "footer")
        await pilot.press("escape", "enter")
        assert await reading == ""
        for number in range(501):
            view.notice(Text(f"entry {number}"))
        await pilot.pause()
        reading = asyncio.create_task(app.read())
        await pilot.press("ctrl+f", *"entry 0")
        await pilot.resize_terminal(40, 12)
        await pilot.pause()
        footer = rows(app, "footer")
        assert "no matches" in footer
        assert "trimmed" in footer
        assert "not searched" in footer
        app.pause()
        assert await reading is None


async def test_entries_that_arrive_during_a_search_are_found_on_the_next_step() -> None:
    app = panel()
    async with app.run_test(size=(80, 12)) as pilot, asyncio.timeout(5):
        view = app.transcript
        reading = asyncio.create_task(app.read())
        await pilot.press("ctrl+f", *"late")
        assert "no matches" in rows(app, "footer")
        view.notice(Text("a late entry"))
        await pilot.pause()
        await pilot.press("down")
        assert "match 1 of 1" in rows(app, "footer")
        app.pause()
        assert await reading is None
