"""The transcript above the bottom panel: following, scrolling, trimming and its entries' looks."""

import asyncio

import pytest
from panel_support import backgrounds, colours, panel, rows
from rich.text import Text
from textual import events
from textual.widgets import Static

from vante.panel import SessionApp
from vante.transcript import Reply, reply_markdown


async def test_transcript_reflows_and_follows_only_at_bottom() -> None:
    app = panel()
    async with app.run_test(size=(80, 16)) as pilot:
        view = app.transcript
        view.header(Text("Header"))
        reply = Reply(view)
        reply.feed("**word** " * 120)
        reply.flush()
        await pilot.pause()
        assert len(view.children) == 2
        height = view.children[1].size.height
        await pilot.resize_terminal(30, 16)
        await pilot.pause()
        assert view.children[1].size.height > height
        assert view.scroll_y == view.max_scroll_y > 0
        await pilot.press("pageup")
        position = view.scroll_y
        assert position < view.max_scroll_y
        view.notice(Text("more"))
        await pilot.pause()
        assert view.scroll_y == position
        await pilot.press("pagedown", "pagedown")
        view.notice(Text("last"))
        await pilot.pause()
        assert view.scroll_y == view.max_scroll_y


@pytest.mark.parametrize("reply", [True, False])
async def test_turn_timing_sits_one_blank_row_below_the_turn(reply: bool) -> None:
    app = panel()
    async with app.run_test(size=(80, 16)) as pilot, asyncio.timeout(5):
        view = app.transcript
        view.analyst_message(Text("question"))
        if reply:
            view.reply_block(reply_markdown("Done"), first=True)
        view.turn_timing(Text("  Worked for 3s · 12:00"))
        await pilot.pause()
        above, timing = view.children[-2], view.children[-1]
        assert timing.region.y == above.region.bottom + 1
        assert timing.region.height == 1


async def test_new_entries_below_a_held_view_are_counted_until_the_analyst_returns() -> None:
    app = panel()
    async with app.run_test(size=(40, 12)) as pilot:
        view = app.transcript
        view.notice(Text("line\n" * 30))
        await pilot.pause()
        assert not app.query_one("#unseen").display
        await pilot.press("pageup")
        position = view.scroll_y
        view.notice(Text("one"))
        view.reply_block(reply_markdown("two"), first=True)
        await pilot.pause()
        assert view.scroll_y == position
        assert rows(app, "unseen") == "↓ 2 new"
        await pilot.press("pagedown", "pagedown", "pagedown")
        await pilot.pause()
        assert view.scroll_y == view.max_scroll_y
        assert not app.query_one("#unseen").display
        view.notice(Text("three"))
        await pilot.pause()
        assert view.scroll_y == view.max_scroll_y
        assert not app.query_one("#unseen").display


async def test_sending_a_message_jumps_to_the_newest_entry() -> None:
    app = panel()
    async with app.run_test(size=(40, 12)) as pilot, asyncio.timeout(3):
        view = app.transcript
        view.notice(Text("line\n" * 30))
        reading = asyncio.create_task(app.read())
        await pilot.press("pageup", "pageup")
        view.notice(Text("unread"))
        await pilot.pause()
        assert rows(app, "unseen") == "↓ 1 new"
        await pilot.press("enter")
        assert await reading == ""
        await pilot.pause()
        assert view.scroll_y < view.max_scroll_y
        reading = asyncio.create_task(app.read())
        await pilot.press("h", "i", "enter")
        assert await reading == "hi"
        await pilot.pause()
        assert view.scroll_y == view.max_scroll_y
        assert not app.query_one("#unseen").display


async def test_scrolling_up_while_everything_fits_keeps_following() -> None:
    app = panel()
    async with app.run_test(size=(40, 12)) as pilot:
        view = app.transcript
        view.notice(Text("short"))
        await pilot.press("pageup")
        view.notice(Text("line\n" * 30))
        await pilot.pause()
        assert view.scroll_y == view.max_scroll_y > 0
        assert not app.query_one("#unseen").display


def mounted(app: SessionApp) -> list[str]:
    return [str(entry.content) for entry in app.transcript.query(Static)]


async def test_only_the_most_recent_entries_stay_mounted() -> None:
    app = panel()
    async with app.run_test(size=(40, 12)) as pilot:
        view = app.transcript
        for number in range(501):
            view.notice(Text(f"entry {number}"))
        await pilot.pause()
        entries = mounted(app)
        assert entries[:2] == ["earlier messages trimmed", "entry 1"]
        assert entries[-1] == "entry 500"
        assert len(entries) == 501
        view.notice(Text("entry 501"))
        await pilot.pause()
        assert mounted(app)[:2] == ["earlier messages trimmed", "entry 2"]
        assert view.scroll_y == view.max_scroll_y


async def test_entries_above_a_held_view_are_trimmed_once_the_analyst_returns() -> None:
    app = panel()
    async with app.run_test(size=(40, 12)) as pilot:
        view = app.transcript
        for number in range(500):
            view.notice(Text(f"entry {number}"))
        await pilot.pause()
        await pilot.press("pageup")
        position = view.scroll_y
        for number in range(500, 510):
            view.notice(Text(f"entry {number}"))
        await pilot.pause()
        assert view.scroll_y == position
        assert mounted(app)[0] == "entry 0"
        assert rows(app, "unseen") == "↓ 10 new"
        view.follow()
        await pilot.pause()
        assert mounted(app)[:2] == ["earlier messages trimmed", "entry 10"]
        assert view.scroll_y == view.max_scroll_y


async def test_turn_progress_precedes_the_streamed_reply() -> None:
    activity = ""
    app = panel(status=lambda: activity)
    async with app.run_test() as pilot:
        view = app.transcript
        view.analyst_message(Text("hello"))
        activity = "✻ Thinking… 1s"
        app.thinking("lead", "temporary")
        view.reply_block(reply_markdown("answer"), first=True)
        await pilot.pause()
        assert len(view.children) == 3
        assert view.children[1].render_line(0).text.strip() == "✻ Thinking… 1s"
        assert view.children[1].render_line(1).text.strip() == "temporary"
        assert view.following
        activity = ""
        app.thinking("lead", None)
        await pilot.pause()
        assert len(view.children) == 2


async def test_transcript_entries_use_the_gray_palette() -> None:
    app = panel()
    async with app.run_test() as pilot, asyncio.timeout(5):
        view = app.transcript
        view.analyst_message(Text("hello"))
        view.reply_block(reply_markdown("Found `e1` here"), first=True)
        view.notice(Text("Proposed c7 for review"))
        view.notice(Text("careful", style="yellow"))
        view.turn_timing(Text("  Worked for 3s · 12:00"))
        await pilot.pause()
        message, reply, notice, warning, timing = view.entries
        assert message.region.height == 3
        assert backgrounds(message) == {"#363636"}
        assert colours(message, 1) == [("›", "#969696"), ("hello", "#ffffff")]
        assert colours(reply, 0) == [
            ("•", "#888888"),
            ("Found", "#ffffff"),
            ("e1", "#ffffff"),
            ("here", "#ffffff"),
        ]
        assert colours(notice, 0) == [("Proposed c7 for review", "#888888")]
        assert colours(warning, 0) == [("careful", "#ffff00")]
        assert colours(timing, 0) == [("Worked for 3s · 12:00", "#888888")]


async def test_a_blank_row_separates_the_transcript_from_the_input() -> None:
    app = panel()
    async with app.run_test(size=(40, 20)) as pilot, asyncio.timeout(5):
        view = app.transcript
        reading = asyncio.create_task(app.read())
        view.notice(Text("line\n" * 40 + "last"))
        await pilot.pause()
        editor = app.query_one("#editor")
        assert view.entries[-1].region.bottom == editor.region.y - 1
        await pilot.press("pageup")
        assert view.region.bottom == editor.region.y - 1
        await pilot.resize_terminal(40, 6)
        await pilot.pause()
        assert view.region.bottom == editor.region.y - 1
        app.pause()
        assert await reading is None


async def test_a_command_result_sits_one_blank_row_below_the_command() -> None:
    app = panel()
    async with app.run_test() as pilot, asyncio.timeout(5):
        view = app.transcript
        view.analyst_message(Text("/claims"))
        view.command_output(Text("c7  proposed"))
        await pilot.pause()
        command, result = view.entries
        assert result.region.y == command.region.bottom + 1


async def test_short_transcript_starts_at_the_top_of_the_screen() -> None:
    app = panel()
    async with app.run_test(size=(50, 20)) as pilot:
        view = app.transcript
        view.header(Text("banner\nmodel"))
        await pilot.pause()
        assert view.children[0].region.y == 0
        view.notice(Text("first message"))
        await pilot.pause()
        header, message = view.children
        assert header.region.y == 0
        assert message.region.y == 2


async def test_mouse_wheel_stops_at_header() -> None:
    app = panel()
    async with app.run_test(size=(50, 10)) as pilot:
        view = app.transcript
        view.header(Text("header"))
        view.notice(Text("line\n" * 12))
        await pilot.pause()
        assert view.scroll_y > 0
        for _ in range(4):
            view.post_message(events.MouseScrollUp(view, 1, 1, 0, -1, 0, False, False, False))
        await pilot.pause()
        assert view.scroll_y == 0
        assert view.children[0].region.y == 0


async def test_claim_notice_uses_current_width() -> None:
    from vante.transcript import ClaimNotice

    app = panel()
    async with app.run_test(size=(18, 12)) as pilot:
        app.transcript.notice(ClaimNotice("c1", "organization: Example"))
        await pilot.pause()
        entry = app.transcript.query_one(Static)
        assert entry.size.height == 1
        assert entry.render_line(0).text.startswith("c1:")
        await pilot.resize_terminal(80, 12)
        await pilot.pause()
        assert "Proposed c1 for review: organization: Example" in entry.render_line(0).text
